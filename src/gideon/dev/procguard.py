# -*- coding: utf-8 -*-
"""Per-tick entry of the shared process cleanup (takes over dev-harness's reaper / pm2 leak-reaper / pm2-node-auto / pm2-dupes once it stops on 12-31).

One `tick`: ① find orphans / test leftovers / one-off pm2 daemons / duplicate pm2 processes (criteria in procjudge.py, pure functions); ② whether
the pm2 daemon keeps up with Node (pm2swap.py, a LangGraph graph); ③ daily digest when due. **Report first, no killing**: until the
`mode.enforce` conditions are all met (see config/procguard.toml), only "who would be handled" goes to events.jsonl and the digest; signals are sent
only after that. Handling is by pid only: SIGTERM → wait term_wait_s → SIGKILL only if still there with the same identity,
⛔ never by name or process group; right before acting, re-read this pid's command line / orphan status and judge again (pids get reused).
Entry `bin/gideon-procguard tick|status|digest|fleet`. No graph here: scan → judge → handle one by one has no branches or retries (the branching daemon swap in pm2swap uses one).
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
from datetime import date, datetime
from pathlib import Path

from . import pm2swap as PS
from . import procjudge as J

CONFIG = Path(__file__).resolve().parents[3] / "config" / "procguard.toml"
_PS_LINE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(.*)$")
_CPU = re.compile(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)(?:\.(\d+))?$")
DIGEST_CATEGORY = "shared.upgrade"
_ENV_KEYS = ("GIDEON_DISPATCH_SESSION", "XPC_SERVICE_NAME", "INVOCATION_ID")


def load_cfg(path: Path | None = None) -> dict:
    return tomllib.loads((path or CONFIG).read_text(encoding="utf-8"))


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "procguard"


def _jload(p: Path) -> dict:
    try:
        v = json.loads(p.read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _jsave(p: Path, v: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(v, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _update(d: Path, fn) -> None:
    """Mutex for read-modify-write of state.json (tick and digest may run together): re-read inside the lock, change only own keys, write back."""
    d.mkdir(parents=True, exist_ok=True)
    with (d / "state.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            cur = _jload(d / "state.json")
            fn(cur)
            _jsave(d / "state.json", cur)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# Credential spellings can't be enumerated → invert it: keep only recognisably harmless words (option names, plain words, short words, digits, UUIDs, paths, URL hosts), everything else ***
_SENSITIVE = re.compile(r"(?i)token|secret|passw|passphrase|api[-_]?key|auth|bearer|credential|cookie|signature|(?<![a-z])(?:key|pwd|sig)(?![a-z])")
_HEADER = re.compile(r"(?i)^[\"']?(?:proxy-)?(?:authorization|set-cookie|cookie):")
_KEYLIKE = re.compile(r"(?<![A-Za-z0-9])(?:sk|rk|ghp|gho|ghs|github_pat|glpat|xox[abposr]|AKIA|ASIA|AIza|eyJ)[-_A-Za-z0-9.]{8,}")
_UUID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")


def _word(t: str) -> str:
    """Can a word stay as is: URLs keep only scheme and host; the rest is split on `-_./:,` and masked whole if any part looks random (long alphanumeric mix)."""
    if "://" in t:
        scheme, rest = t.split("://", 1)
        if "@" in rest:                                         # user:password@: passwords may contain / @, can't tell where the host is, drop it all
            return f"{scheme}://***"
        host = re.match(r"[A-Za-z0-9.\-\[\]:]*", rest)[0]
        return f"{scheme}://{host}" + ("/***" if len(rest) > len(host) else "")
    if _KEYLIKE.search(t) or "@" in t and ":" in t:
        return "***"
    if _UUID.match(t):
        return t
    for part in re.split(r"[-_./:,()\[\]]+", t):
        if _UUID.match(part) or part.isdigit() and len(part) <= 10:
            continue
        if re.search(r"[0-9=+{}\\\"']", part):
            if len(part) > 11:
                return "***"
        elif len(part) >= 24 and part.isascii() and part != part.lower() and part != part.upper():
            return "***"
    return t


def redact(cmd: str, n: int = 120) -> str:
    """Redact a command line before it goes to events / JSON / logs (masked by default, see above), then truncate."""
    out: list[str] = []
    hide = ""      # what to do with the next word: one masks only it / rest drops everything from it (passwords may contain spaces) / ":" "=" drops all only if it contains that char
    for t in cmd.split():
        if hide == "rest":                                      # a password may start with -
            out.append("***")
            break
        if hide and not t.startswith("-"):
            if hide in t:
                out.append("***")
                break
            if hide == "one":
                out.append("***")
                hide = ""
                continue
        hide = ""
        if "-----BEGIN" in t:
            out.append("***")
            break
        if _HEADER.match(t):                                    # auth header / cookie: keep nothing after it
            out.append(t.split(":", 1)[0] + ": ***")
            break
        head = re.match(r"[\"']?([A-Za-z][\w-]*):(?!//)(?=.)", t)
        if head and _SENSITIVE.search(head[1]):                 # `X-API-Key:value`, value right after the colon
            out.append(f"{head[1]}:***")
            break
        name, eq, val = t.partition("=")
        if eq and re.fullmatch(r"-{0,2}[A-Za-z_][\w.-]*", name):
            if _SENSITIVE.search(name) or name in ("-u", "--user") and ":" in val:
                out.append(f"{name}=***")
                break
            out.append(f"{name}={_word(val)}")
        elif re.fullmatch(r"-[pu].+", t):                       # mysql -pPASSWORD / curl -uuser:pass
            out.append(t[:2] + "***")
            break
        elif re.fullmatch(r"-{1,2}[A-Za-z][\w-]{0,40}", t):
            out.append(t)
            if _SENSITIVE.search(t):
                hide = "rest"
            elif t == "-p":                                     # claude -p is the prompt switch; for sshpass / mysql it is the password
                hide = "rest" if any(os.path.basename(x) in ("sshpass", "mysql", "mysqldump") for x in out) else "one"
            else:
                hide = {"-u": ":", "--user": ":", "-b": "="}.get(t, "")
        elif t.lower() in ("bearer", "basic", "password", "passwd", "token", "secret", "apikey") or t.endswith(":") and _SENSITIVE.search(t):
            out.append(t)
            hide = "rest"
        else:
            out.append(_word(t))
    return " ".join(out)[:n]


# ---------- Mode: report only first, act once the conditions are met ----------
def decide_mode(cfg: dict, st: dict, today: date, now: float, dev_harness_stopped: bool) -> tuple[bool, str]:
    m = cfg["mode"]
    if not m.get("enforce"):
        return False, "master switch enforce = false, report only"
    after = date.fromisoformat(m["enforce_after"])
    if today < after:
        return False, f"report only, no killing before {after}"
    first = st.get("first_observe")
    need = float(m["observe_days"]) * 86400
    if first is None or now - float(first) < need:
        return False, f"observed for less than {m['observe_days']} days"
    if not (m.get("dev_harness_stopped") or dev_harness_stopped):
        return False, "dev-harness has not stopped its copy yet (⛔ both acting at once), report only"
    return True, "all conditions met, acting is on"


def dev_harness_stopped() -> bool:
    from .. import devharnesscut
    from .swscan import load_config
    try:
        return devharnesscut.is_dormant(load_config(), real=True)
    except (OSError, ValueError):
        return False


# ---------- Collection ----------
def sh(argv: list[str], timeout: float = 30) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as e:
        return 127, str(e)
    return p.returncode, p.stdout or ""


def parse_etime(s: str) -> float | None:
    m = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)", s.strip())
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return float(((d * 24 + h) * 60 + mi) * 60 + se)


def parse_cpu(s: str) -> float | None:
    """ps time= (accumulated CPU): mm:ss[.cc] / hh:mm:ss / d-hh:mm:ss."""
    m = _CPU.match(s.strip())
    if not m:
        return None
    d, h, mi, se, fr = m.groups()
    return float(((int(d or 0) * 24 + int(h or 0)) * 60 + int(mi)) * 60 + int(se)) + (float("0." + fr) if fr else 0.0)


def ps_rows(run=sh) -> list[dict] | None:
    """Machine-wide process table; ps failing = None (⛔ not an empty table: a tick seeing "no processes" would advance the observation period and drop samples)."""
    rc, out = run(["ps", "-axo", "pid=,ppid=,uid=,tty=,etime=,time=,args="], 30)
    if rc != 0:
        return None
    rows = []
    for ln in out.splitlines():
        m = _PS_LINE.match(ln)
        if m:
            rows.append({"pid": int(m[1]), "ppid": int(m[2]), "uid": int(m[3]), "tty": m[4], "age": parse_etime(m[5]), "cpu": parse_cpu(m[6]), "cmd": m[7]})
    return rows


def _proc_fs() -> bool:
    return Path("/proc/self").exists()


def _unlinked(link: str) -> bool:
    try:
        return os.stat(link).st_nlink == 0
    except OSError:
        return False


def read_cwds(pids: list[int], run=sh) -> dict[int, str]:
    out: dict[int, str] = {}
    if not pids:
        return out
    if _proc_fs():
        for p in pids:
            try:
                t = os.readlink(f"/proc/{p}/cwd")
            except OSError:
                continue
            # directory deleted: the kernel appends ` (deleted)` to the path and the link count is 0; a directory really named so has a non-zero count
            if t.endswith(" (deleted)") and _unlinked(f"/proc/{p}/cwd"):
                t = t.removesuffix(" (deleted)")
            out[p] = t
        return out
    for i in range(0, len(pids), 150):
        rc, text = run(["lsof", "-a", "-d", "cwd", "-p", ",".join(map(str, pids[i:i + 150])), "-Fpn"], 40)
        cur = 0
        for ln in text.splitlines():
            if ln.startswith("p"):
                cur = int(ln[1:] or 0)
            elif ln.startswith("n") and cur:
                out[cur] = ln[1:]
    return out


def read_env(pid: int, keys: tuple[str, ...], run=sh) -> dict | None:
    """A few keys from the process environment; environment unreadable = None (⛔ not "marker absent")."""
    try:
        if _proc_fs():
            kv = dict(x.split(b"=", 1) for x in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0") if b"=" in x)
            return {k: kv[k.encode()].decode("utf-8", "replace") for k in keys if k.encode() in kv}
    except OSError:
        return None
    rc, text = run(["ps", "eww", "-p", str(pid), "-o", "command="], 10)
    if rc != 0 or not re.search(r"(?:^|\s)(?:PATH|HOME)=", text):     # no environment variable seen = environment not exposed, not "no marker"
        return None
    out = {}
    for k in keys:
        ms = re.findall(rf"(?:^|\s){re.escape(k)}=(\S+)", text)
        if len(ms) > 1:
            return None                                   # the command line also has KEY=…: can't tell which is the real environment, treat as unreadable
        if ms:
            out[k] = ms[0]
    return out


def read_argv(pid: int) -> tuple | None:
    """argv with real argument boundaries, only /proc gives it (mac ps flattens it into one string); unreadable = None."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return tuple(x.decode("utf-8", "surrogateescape") for x in raw.removesuffix(b"\0").split(b"\0")) if raw else None


def read_pm2_env(pid: int) -> dict | None:
    """Keys pm2 injects into a stray process; /proc only: mac `ps eww` mixes command line and env values, so `name=…` inside another value would be believed."""
    return read_env(pid, J.PM2_ENV_KEYS) if _proc_fs() else None


def dispatch_live(sid: str, now: float | None = None, window_s: float = 6 * 3600) -> bool | None:
    """Is session sid a running dispatch session: True (relay lock held / session dir active within 6h) / False (done / blocked closed, or long idle) / None (no such session dir, can't tell)."""
    try:
        from . import relay as R
        from . import relaystate as RS
        sdir = R.session_dir(sid)
    except (ImportError, ValueError):
        return None
    if not sdir.is_dir():
        return None
    try:
        if R.lock_held(sdir):
            return True
        if RS.marker(sdir):
            return False
        ev = sdir / "events.jsonl"
        return bool(ev.exists() and (now or time.time()) - ev.stat().st_mtime < window_s)
    except OSError:
        return None


def make_idle(st: dict, r: dict, now: float):
    """Is the agent "still working": idle only if two accumulated-CPU readings of the same process (identified by start time, re-recorded on pid reuse)
    ≥ cpu_sample_min_s apart differ by < cpu_idle_max_s. First sight = None (wait silently for the next tick); samples live in st["cpu"], tick drops pids gone from ps."""
    samples = st.setdefault("cpu", {})
    gap, thr = float(r.get("cpu_sample_min_s", 1800)), float(r.get("cpu_idle_max_s", 30))

    def idle(p: J.Proc) -> bool | None:
        if p.cpu_s is None or p.age_s is None:
            return None
        start, s = now - p.age_s, samples.get(str(p.pid))
        if not s or abs(float(s["start"]) - start) > 120 or p.cpu_s < float(s["cpu"]):
            samples[str(p.pid)] = {"start": start, "t": now, "cpu": p.cpu_s, "idle": None}
            return None
        if now - float(s["t"]) >= gap:
            s.update(idle=(p.cpu_s - float(s["cpu"])) < thr, t=now, cpu=p.cpu_s)
        elif s["idle"] and p.cpu_s - float(s["cpu"]) >= thr:
            return False                        # judged idle last time, next sample not due, but CPU already past the threshold: working again
        return s["idle"]
    return idle


def make_policy(cfg: dict, rows: list[dict], idle=None) -> J.Policy:
    r = cfg["reap"]
    by = {x["pid"]: x for x in rows}
    prot, cur = set(), os.getpid()
    while cur and cur not in prot:
        prot.add(cur)
        cur = by.get(cur, {}).get("ppid", 0)

    def alive(pid: int) -> bool | None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return None
        return True
    home = os.environ.get("PM2_HOME") or "~/.pm2"
    ex = lambda xs: [os.path.expanduser(x) for x in xs]
    return J.Policy(me_uid=os.getuid(), agent_min_age_s=r["agent_min_age_s"], test_min_age_s=r["test_min_age_s"],
                    scratch_pm2_min_age_s=r["scratch_pm2_min_age_s"], dupe_min_age_s=r["dupe_min_age_s"],
                    company_markers=r["company_markers"], scratch_markers=r["scratch_markers"],
                    real_pm2_homes=ex([home, "~/.pm2"]), owned_roots=ex(r["owned_roots"]),
                    protected_pids=frozenset(prot), pid_alive=alive, dispatch_live=dispatch_live, **({"idle": idle} if idle else {}))


def _names(rows: list[dict]) -> dict[int, str]:
    """pid → command name. A process can rename itself: one called launchd / systemd / init whose parent is not 1 / 0 is not the orphan adopter."""
    out = {}
    for x in rows:
        n = os.path.basename(x["cmd"].split(" ")[0])
        out[x["pid"]] = f"{n}(impostor)" if n in J.ORPHAN_PARENTS and x["ppid"] > 1 else n
    return out


def _proc(x: dict, names: dict, cwd: str | None = None, env: dict | None = None, exact: tuple | None = None) -> J.Proc:
    return J.Proc(x["pid"], x["ppid"], x["uid"], x["tty"], x["age"], x["cmd"], cwd, names.get(x["ppid"], ""), env or {}, x.get("cpu"), exact)


def _agent_env(p: J.Proc, cwd: str | None, run=sh) -> dict:
    """Read the environment only for agents with a readable cwd; mark unreadable ones (⛔ not "marker absent")."""
    if cwd is None or not J.is_agent(p):
        return {}
    got = read_env(p.pid, _ENV_KEYS, run)
    return {J.ENV_UNREADABLE: "1"} if got is None else got


def to_procs(rows: list[dict], pol: J.Policy, run=sh) -> list[J.Proc]:
    """Each row → Proc. cwd / env are filled only for what may be ours (don't run lsof once for each of hundreds of processes).
    Orphans are not picked by program path: /bin/sh, sleep leftovers from test dirs have only the cwd as ownership evidence."""
    names = _names(rows)
    ours, orphans = [], []
    for x in rows:
        if x["uid"] != pol.me_uid:
            continue
        p = _proc(x, names)
        if J.is_agent(p) or J.pm2_home_of(p) or J.run_dir_pid(p):
            ours.append(x["pid"])
        elif J.is_orphan(p) and (x["age"] or 0) >= pol.test_min_age_s:
            orphans.append(x["pid"])
    cwds = read_cwds(ours + orphans, run)
    out = []
    for x in rows:
        cwd = cwds.get(x["pid"])
        out.append(_proc(x, names, cwd, _agent_env(_proc(x, names), cwd, run)))
    return out


# ---------- Handling ----------
class PsError(RuntimeError):
    """ps could not read the process table (⛔ not the same as "process is gone")."""


class PeerGone(RuntimeError):
    """Before acting on a duplicate: the copy pm2 knows is gone, this one may be the only one running."""


def _identity(pid: int, run=sh, need: list[tuple[int, str, int]] | None = None) -> J.Proc | None:
    """This process right now (command line, parent name, age, CPU from the same ps: a pid can change hands between queries); gone = None.
    need = [(pid, cmdline, ppid)…]: this chain must still be intact in the same table (the duplicate's reference copy, all the way to the daemon's child;
    if any of them exits, those below are reparented and pm2 no longer manages them), else PeerGone."""
    rows = ps_rows(run)
    if not rows:
        raise PsError("ps could not read the process table")
    if need and not set(need) <= {(r["pid"], r["cmd"], r["ppid"]) for r in rows}:
        raise PeerGone("the copy pm2 knows just exited / was replaced")
    x = next((r for r in rows if r["pid"] == pid), None)
    return _proc(x, _names(rows)) if x else None


def _same(cur: J.Proc, v: J.Verdict) -> bool:
    """Still the process that was judged: same full command line and not younger (a new process reusing the pid has a smaller etime; 5s rounding slack)."""
    if cur.cmdline != v.cmdline:
        return False
    return v.age_s is None or (cur.age_s is not None and cur.age_s + 5 >= v.age_s)


def _still_idle(cur: J.Proc, v: J.Verdict, cpu_max_s: float) -> bool | None:
    """CPU used since the verdict < cpu_max_s; unreadable = None (⛔ not idle)."""
    if cur.cpu_s is None or v.cpu_s is None:
        return None
    return cur.cpu_s - v.cpu_s < cpu_max_s


def reap_one(v: J.Verdict, term_wait_s: float, *, run=sh, kill=os.kill, sleep=time.sleep, clock=time.monotonic,
             recheck=None, recheck_kill=None, cpu_max_s: float | None = None) -> dict:
    """By pid only. Re-read identity before acting: command line / age changed (pid reused) / no longer an orphan / recheck (re-judges everything) says no → leave it.
    SIGTERM → wait → SIGKILL only if still there with the same identity (after one more recheck_kill, default recheck)."""
    def same_now() -> bool:
        cur = _identity(v.pid, run)
        return cur is not None and _same(cur, v)

    try:
        cur = _identity(v.pid, run)
        if cur is None:
            return {"result": "gone"}
        if not _same(cur, v):
            return {"result": "changed", "detail": "command line / age differ from the verdict (pid reused), left alone"}
        if v.kind != "pm2_dupe" and not J.is_orphan(cur):
            return {"result": "changed", "detail": "no longer an orphan (has a new parent), left alone"}
        if recheck:
            bad = recheck(v, cur)
            if bad:
                return {"result": "changed", "detail": bad}
            # the recheck reads cwd / env / pm2 (may block tens of seconds): verify identity again right before the signal
            after = _identity(v.pid, run, getattr(recheck, "need", None))
            if after is None or not _same(after, v) or after.ppid != cur.ppid:
                return {"result": "changed", "detail": "process changed during the recheck, left alone"}
            if cpu_max_s is not None and not _still_idle(after, v, cpu_max_s):
                return {"result": "changed", "detail": "CPU rose again during the recheck (working again), left alone"}
    except PsError as e:
        return {"result": "skipped", "detail": f"{e}, left alone"}
    except PeerGone as e:
        return {"result": "changed", "detail": f"{e}, left alone"}
    try:
        kill(v.pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"result": "gone"}
    except OSError as e:
        return {"result": "failed", "detail": f"SIGTERM:{e}"}
    try:
        end = clock() + term_wait_s
        while clock() < end:
            sleep(0.5)
            if not same_now():
                return {"result": "terminated"}
        cur = _identity(v.pid, run)
        if cur is None or not _same(cur, v):
            return {"result": "terminated"}
        ppid = cur.ppid
        check = recheck_kill or recheck
        if check:
            bad = check(v, cur)
            if bad:
                return {"result": "survived", "detail": f"still alive after TERM, but {bad}, no KILL sent"}
            cur = _identity(v.pid, run, getattr(check, "need", None))
            if cur is None or not _same(cur, v):
                return {"result": "terminated"}
            if cur.ppid != ppid:                    # e.g. the daemon just exited: the parent/child relation behind the verdict is gone
                return {"result": "survived", "detail": "still alive after TERM, but the parent changed, no KILL sent"}
        try:
            kill(v.pid, signal.SIGKILL)
        except ProcessLookupError:
            return {"result": "terminated"}
        except OSError as e:
            return {"result": "failed", "detail": f"SIGKILL:{e}"}
        sleep(1.5)
        return {"result": "killed" if _identity(v.pid, run) is None else "survived"}
    except PsError as e:
        return {"result": "unknown", "detail": f"signal sent, afterwards {e}"}
    except PeerGone as e:
        return {"result": "survived", "detail": f"still alive after TERM, but {e}, no KILL sent"}


def reap_recheck(pol: J.Policy, cpu_max_s: float, run=sh, *, after_term: bool = False):
    """Full re-judgement right before acting on agent / test leftover / one-off daemon: re-read cwd / env / CPU / dispatch state and run J.judge again; anything that changed while queued is spared.
    CPU: ≥ cpu_max_s used since the verdict = working again; no CPU comparison after TERM (shutting down costs CPU)."""
    def check(v: J.Verdict, cur: J.Proc) -> str | None:
        cwd = read_cwds([v.pid], run).get(v.pid)
        p = dataclasses.replace(cur, cwd=cwd, env=_agent_env(cur, cwd, run))

        nv = J.judge(p, dataclasses.replace(pol, idle=lambda q: True if after_term else _still_idle(q, v, cpu_max_s)))
        if nv.verdict == J.REAP and nv.kind == v.kind:
            return None
        return f"recheck says it should no longer be reaped ({nv.why}: {nv.detail})"
    return check


def _dupe_procs(daemon_pid: int, apps: list[dict], pol: J.Policy, run=sh) -> list[J.Proc] | None:
    """Process table for the duplicate criteria: daemon children (candidates) get a cwd (a company marker may only be there); stray candidates also get pm2's injected env (which app they belong to).
    ps unreadable = None. Reading cwds can be slow, so re-read the table afterwards: the copy pm2 knows must still be alive at read time."""
    rows = ps_rows(run)
    if not rows:
        return None
    names = _names(rows)
    loose = [x["pid"] for x in rows if x["uid"] == pol.me_uid and J.orphan_apps(_proc(x, names), apps, pol)]
    cwds = read_cwds([x["pid"] for x in rows if x["ppid"] == daemon_pid] + loose, run)
    envs = {}
    for pid in loose:
        got = read_pm2_env(pid)
        envs[pid] = {J.ENV_UNREADABLE: "1"} if got is None else got
    under = {daemon_pid}                              # the daemon's descendants (reference copies come from these)
    while loose and (more := {x["pid"] for x in rows if x["ppid"] in under} - under):
        under |= more
    exact = {pid: read_argv(pid) for pid in set(loose) | (under - {daemon_pid})} if loose else {}
    rows = ps_rows(run)
    if not rows:
        return None
    names = _names(rows)
    return [_proc(x, names, cwds.get(x["pid"]), envs.get(x["pid"]), exact.get(x["pid"])) for x in rows]


def dupe_recheck(swap_io, pol: J.Policy, daemon_pid: int, run=sh):
    """Re-read before acting on a duplicate pm2 process: same daemon, table readable, pm2 still doesn't know this pid, still judged "duplicate" (fresh table)."""
    def check(v: J.Verdict, cur: J.Proc) -> str | None:
        dm = swap_io.daemon()
        if not dm or dm["pid"] != daemon_pid:
            return "the pm2 daemon changed"
        apps = PS.summarize_apps(swap_io.jlist())
        if apps is None:
            return "process table unreadable"
        procs = _dupe_procs(daemon_pid, apps, pol, run)    # after jlist: the copy pm2 knows must be checked against this table's command line
        if procs is None:
            return "ps could not read the process table"
        now = next((x for x in J.judge_dupes(procs, apps, daemon_pid, pol) if x.pid == v.pid and x.verdict == J.REAP), None)
        if now is None:
            return "pm2 now knows it / it is no longer a duplicate"
        by_pid = {p.pid: p for p in procs}
        chain, q = [], by_pid.get(now.peer)
        while q is not None and q.pid != daemon_pid and len(chain) < 16:
            chain.append((q.pid, q.cmdline, q.ppid))
            q = by_pid.get(q.ppid)
        check.need = chain                                   # this chain must still be intact in the last ps before the signal
        return None
    return check


def _event(d: Path, host: str, **kw) -> None:
    d.mkdir(parents=True, exist_ok=True)
    with (d / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": round(time.time(), 3), "host": host, "type": "proc", **kw}, ensure_ascii=False) + "\n")


def _fresh(st: dict, key: str, now: float, ttl: float = 86400) -> bool:
    """The same item (pid + reason) is recorded once a day, not one line per tick."""
    seen = st.setdefault("seen", {})
    if now - float(seen.get(key, 0)) < ttl:
        return False
    seen[key] = now
    for k in [k for k, t in seen.items() if now - float(t) > 2 * ttl]:
        seen.pop(k)
    return True


def tick(cfg: dict, host: str, *, d: Path | None = None, dry: bool = False, **kw) -> dict:
    """One tick. dry = look only (no state / events written, no signals, no swap). Returns a report dict.
    Only one tick may act on a machine at a time (manual + timer concurrently would signal the same pid twice): no lock = do nothing this tick."""
    d = d or state_dir()
    if dry:
        return _tick(cfg, host, d=d, dry=True, **kw)
    d.mkdir(parents=True, exist_ok=True)
    with (d / "tick.lock").open("a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"host": host, "mode": "busy", "why": "another tick is running, nothing done this time", "reaped": [], "would_reap": [], "unjudged": [], "pm2swap": {}}
        try:
            return _tick(cfg, host, d=d, dry=False, **kw)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _tick(cfg: dict, host: str, *, d: Path, run=sh, enforce_override: bool | None = None, dry: bool = False,
          swap_io=None, push=None, now: float | None = None, kill=os.kill, sleep=time.sleep, clock=time.monotonic, out=print) -> dict:
    now = time.time() if now is None else now
    st = _jload(d / "state.json")
    st.setdefault("first_observe", now)
    enforce, why = decide_mode(cfg, st, datetime.fromtimestamp(now).date(), now, dev_harness_stopped() if enforce_override is None else enforce_override)
    if dry:
        enforce = False
    rows = ps_rows(run)
    if not rows:
        return {"host": host, "mode": "error", "why": "ps could not read the process table, nothing done this tick (observation period not advanced)", "error": "ps_failed",
                "reaped": [], "would_reap": [], "unjudged": [], "pm2swap": {}}
    pol = make_policy(cfg, rows, make_idle(st, cfg["reap"], now))
    procs = to_procs(rows, pol, run)
    live = {str(x["pid"]) for x in rows}
    st["cpu"] = {k: v for k, v in st.get("cpu", {}).items() if k in live}
    verdicts = J.sweep(procs, pol)
    swap_io = swap_io or PS.RealIO(host, cfg["pm2swap"])
    dm = swap_io.daemon()
    recheck_dupe = None
    if dm:
        apps = PS.summarize_apps(swap_io.jlist())
        fresh = _dupe_procs(dm["pid"], apps, pol, run) if apps is not None else None      # read again after jlist: the copy pm2 knows is checked by command line
        if fresh is not None:
            verdicts += J.judge_dupes(fresh, apps, dm["pid"], pol)
            recheck_dupe = dupe_recheck(swap_io, pol, dm["pid"], run)
    cpu_max = float(cfg["reap"]["cpu_recheck_max_s"])
    check, check_kill = reap_recheck(pol, cpu_max, run), reap_recheck(pol, cpu_max, run, after_term=True)
    rep: dict = {"host": host, "mode": "enforce" if enforce else "observe", "why": why, "reaped": [], "would_reap": [], "unjudged": []}
    limit = int(cfg["reap"]["max_per_tick"])
    for v in verdicts:
        rec = {"pid": v.pid, "kind": v.kind, "why": v.why, "detail": v.detail, "cmd": redact(v.cmdline), "age_s": v.age_s}
        if v.verdict != J.REAP:
            rep["unjudged"].append(rec)
            if not dry and _fresh(st, f"{v.pid}:{v.why}", now):
                _event(d, host, event="unjudged", **rec)
        elif enforce and len(rep["reaped"]) < limit:
            res = reap_one(v, float(cfg["reap"]["term_wait_s"]), run=run, kill=kill, sleep=sleep, clock=clock,
                           recheck=recheck_dupe if v.kind == "pm2_dupe" else check,
                           recheck_kill=None if v.kind == "pm2_dupe" else check_kill,
                           cpu_max_s=cpu_max if v.kind == "agent" else None)
            rep["reaped"].append({**rec, **res})
            _event(d, host, **{**rec, **res, "event": "reaped"})        # res may also carry detail: merge, don't double-splat (duplicate keywords would kill the tick)
        else:
            rep["would_reap"].append(rec)
            if not dry and _fresh(st, f"{v.pid}:{v.why}", now):
                _event(d, host, event="would_reap", **rec)
    rep["pm2swap"] = PS.run_swap(swap_io, cfg["pm2swap"], d, push=push, act=enforce, persist=not dry, out=out)
    if not dry:
        mine = {"cpu": st.get("cpu", {}), "seen": st.get("seen", {}), "last_tick": now}
        _update(d, lambda cur: (cur.update(mine), cur.setdefault("first_observe", st["first_observe"])))
    return rep


# ---------- Daily digest ----------
def digest_text(events: list[dict], rep_mode: str, why: str, host: str) -> tuple[str, str] | None:
    """Last day's events → (title, body); nothing worth saying = None (⛔ no "all is well" message)."""
    pr = [e for e in events if e.get("type") == "proc"]
    sw = [e for e in events if e.get("type") == "pm2swap"]
    reaped = [e for e in pr if e.get("event") == "reaped"]
    would = [e for e in pr if e.get("event") == "would_reap"]
    unj = [e for e in pr if e.get("event") == "unjudged"]
    if not (reaped or would or unj or sw):
        return None
    lines = [f"Mode: {'acting' if rep_mode == 'enforce' else 'report only'} ({why})"]
    for e in reaped:
        lines.append(f"[handled] pid {e['pid']} {e['kind']} → {e.get('result')}: {e.get('detail', '')[:90]}")
    for e in would[:6]:
        lines.append(f"[would handle] pid {e['pid']} {e['kind']}: {e.get('detail', '')[:90]}")
    if len(would) > 6:
        lines.append(f"…{len(would) - 6} more \"would handle\" in events.jsonl")
    for e in unj[:4]:
        lines.append(f"[undecided] pid {e['pid']} {e['why']}: {e.get('detail', '')[:80]}")
    for e in sw:
        lines.append(f"[pm2 Node swap] {e.get('status')} {e.get('from', '')}→{e.get('to', '')}: {e.get('detail', '')[:100]}")
    return f"Process cleanup digest [{host}]: handled {len(reaped)} / would handle {len(would)} / undecided {len(unj)} / daemon swaps {len(sw)}", "\n".join(lines)


def digest_due(st: dict, cfg: dict, now: float) -> bool:
    lt = datetime.fromtimestamp(now)
    return lt.hour >= int(cfg.get("digest", {}).get("hour", 9)) and st.get("digest_day") != lt.strftime("%Y-%m-%d")


def read_events(d: Path, since: float) -> list[dict]:
    out = []
    try:
        for ln in (d / "events.jsonl").read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(ln)
            except ValueError:
                continue
            if float(e.get("ts", 0)) >= since:
                out.append(e)
    except OSError:
        pass
    return out


def run_digest(cfg: dict, host: str, rep_mode: str, why: str, *, d: Path | None = None, push=None, now: float | None = None, force: bool = False) -> str:
    """Send once when due (first tick after digest.hour local time); mark today as sent only if pushed (incl. unknown result); nothing to say = mark today done, no push. Returns sent / quiet / not_due / failed."""
    d = d or state_dir()
    now = time.time() if now is None else now
    st = _jload(d / "state.json")
    if not force and not digest_due(st, cfg, now):
        return "not_due"
    since = float(st.get("digest_ts") or now - 86400)
    txt = digest_text(read_events(d, since), rep_mode, why, host)
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if txt is not None:
        if push is None:
            return "failed"
        tries = int((st.get("digest_try") or {}).get(day, 0))      # the executor replays a failed receipt for the same request ID and rejects a changed body: new suffix on retry
        failed = False
        try:
            res = push(txt[0], txt[1], DIGEST_CATEGORY, f"procguard-digest-{host}-{day}" + (f"-r{tries}" if tries else ""))
            failed = res not in ("succeeded", "unknown")
        except Exception:
            failed = True
        if failed:
            _update(d, lambda cur: cur.update(digest_try={day: tries + 1}))
            return "failed"
    _update(d, lambda cur: cur.update(digest_day=day, digest_ts=now, digest_try={}))
    return "sent" if txt is not None else "quiet"


def swap_after_node(host: str, *, cfg: dict | None = None, d: Path | None = None, push=None, io=None, out=print) -> dict:
    """After node is upgraded (called by swscan_global), move the pm2 daemon to the new node in the same round; if acting is off (mode conditions unmet) only record "would swap". Returns the pm2swap result."""
    cfg = cfg or load_cfg()
    d = d or state_dir()
    now = time.time()
    enforce, _ = decide_mode(cfg, _jload(d / "state.json"), datetime.fromtimestamp(now).date(), now, dev_harness_stopped())
    return PS.run_swap(io or PS.RealIO(host, cfg["pm2swap"]), cfg["pm2swap"], d, push=push or real_push, act=enforce, out=out)


def real_push(title: str, body: str, category: str, rid: str) -> str:
    from .. import notifyclient
    with contextlib.redirect_stdout(sys.stderr):      # the notify client prints refusal text to stdout: ⛔ must not mix into --json / swscan JSON
        return notifyclient.push(title, body, category, rid)


# ---------- CLI ----------
def fleet_remote(cfg: dict, run=sh, dry: bool = False) -> list[dict]:
    f = cfg.get("fleet", {})
    out = []
    for h in f.get("remote", []):
        rc, text = run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", h, f"cd {f.get('repo', '~/Personal/Gideon')} && bin/gideon-procguard tick --json{' --dry-run' if dry else ''}"], 600)
        try:
            out.append(json.loads(text[text.index("{"):]) if rc == 0 else {"host": h, "error": f"ssh rc={rc}"})
        except ValueError:
            out.append({"host": h, "error": f"could not read result rc={rc}"})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gideon-procguard", description="Shared process cleanup (orphans / test leftovers / duplicate pm2 processes / pm2 Node swap); report only at first")
    ap.add_argument("cmd", choices=["tick", "status", "digest", "fleet"])
    ap.add_argument("--dry-run", action="store_true", help="look only: no state / events written, no signals, no swap")
    ap.add_argument("--json", action="store_true", help="print result as JSON (for fleet / scripts)")
    a = ap.parse_args(argv)
    cfg = load_cfg()
    from ..hostid import host_id
    host = host_id()
    d = state_dir()
    if a.cmd == "status":
        st = _jload(d / "state.json")
        ok, why = decide_mode(cfg, st, date.today(), time.time(), dev_harness_stopped())
        print(json.dumps({"host": host, "enforce": ok, "why": why, "first_observe": st.get("first_observe"), "last_tick": st.get("last_tick"),
                          "digest_day": st.get("digest_day"), "swap": _jload(d / "pm2swap.json").get("last")}, ensure_ascii=False, indent=1))
        return 0
    if a.cmd == "digest":
        st = _jload(d / "state.json")
        ok, why = decide_mode(cfg, st, date.today(), time.time(), dev_harness_stopped())
        if a.dry_run:                                   # look only: print what would be sent, ⛔ no push, not marked sent
            txt = digest_text(read_events(d, float(st.get("digest_ts") or time.time() - 86400)), "enforce" if ok else "observe", why, host)
            print("quiet (nothing to say)" if txt is None else f"{txt[0]}\n{txt[1]}")
            return 0
        print(run_digest(cfg, host, "enforce" if ok else "observe", why, push=real_push, force=True))
        return 0
    def progress(*x):          # daemon swap progress goes to stderr, ⛔ keep --json stdout clean
        print(*x, file=sys.stderr)
    rep = tick(cfg, host, dry=a.dry_run, push=None if a.dry_run else real_push, out=progress)
    if not a.dry_run:
        run_digest(cfg, host, rep["mode"], rep["why"], push=real_push)
    if a.cmd == "fleet":
        rep = {"local": rep, "remote": fleet_remote(cfg, dry=a.dry_run)}
    print(json.dumps(rep, ensure_ascii=False) if a.json else json.dumps(rep, ensure_ascii=False, indent=1))
    # remote unreachable / unreadable = non-zero (this timer is rusty's only entry, a persistent outage must not look like success to the exit0 health check)
    local = rep["local"] if a.cmd == "fleet" else rep
    return 1 if local.get("error") or (a.cmd == "fleet" and any("error" in r or r.get("error") for r in rep["remote"])) else 0


if __name__ == "__main__":
    sys.exit(main())
