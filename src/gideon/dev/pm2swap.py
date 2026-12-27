# -*- coding: utf-8 -*-
"""After a Node upgrade, move the pm2 daemon (God Daemon) onto the new Node (LangGraph graph `pm2-swap`, doc: docs/design/procguard.md).

One flow with the node / pm2 upgrade: once swscan's node upgrade (nvm installs the new version → same pm2 version into the new prefix → change nvm default →
repoint the ~/.local/bin symlinks → read back the version) is done, this module runs in the same round; every tick calls it too (a Node change from other causes is
also noticed: daemon's node ≠ node the symlink points at → swap). Graph:

  observe (which node the daemon runs on, where the symlink points) → archive (pm2 save + keep dump and process table) → swap (under lock, time-limited)
  → verify (every previously online service back online, same pid after settle_s) → record if passed; else → recover (restore from the archive) → record

⛔ No killing by name, no pm2 kill / delete of single services, nothing else in the process table is touched (company services are restarted by the daemon swap too, but only read back);
the whole thing holds the pm2 mutation lock (pm2lock); no lock / unreadable jlist / failed archive = nothing done (before_effect), retry next tick;
after max_fails consecutive failures of the same old→new it stops retrying (one DM, then waits for a human). Facts observed before a real swap go to events.jsonl.

The `why` / `detail` texts and alert titles are pushed to the owner's phone: Chinese by design.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Callable, TypedDict

from . import pm2lock
from .swscan import vkey

FLOW = "pm2-swap"
CATEGORY_FAIL = "shared.ops"
_NODE_VER = re.compile(r"/versions/node/v(\d+\.\d+\.\d+)/")
_TITLE = re.compile(r"PM2 v(\d+\.\d+\.\d+): God Daemon \((.+)\)")
ALERTING = ("failed", "recovered", "human", "gave_up")
Push = Callable[[str, str, str, str], str]      # (title, body, category, request_id) -> status


class SwapState(TypedDict, total=False):
    f: dict          # observed: {host, daemon, target}
    d: dict          # decision: {code, why}
    pre: dict        # archive: {dir, want{name: online instances}, names}
    sw: dict         # swap step: {rc, out}
    vf: dict         # read-back: {ok, detail, bad}
    rc: dict         # recovery: {steps[], via}
    result: dict


# ---------- pure decisions ----------
def major(v: str) -> int:
    return int(v.split(".")[0])


def decide(f: dict, cfg: dict, st: dict, hour: int, now: float) -> dict:
    """{code, why}. code: swap (act) / ok (aligned) / no_pm2 / no_daemon / blocked / human (major version, wait for Alex) / gave_up / cooldown / window."""
    d, t = f.get("daemon"), f.get("target")
    if not f.get("method"):
        return {"code": "no_pm2", "why": "这台机器没登记换守护进程的办法"}
    if d is None:
        return {"code": "no_daemon", "why": "pm2 守护进程没在跑,没有要换的"}
    if t is None:
        return {"code": "blocked", "why": "读不出目标 node(~/.local/bin/node 软链断了或指向的目录没了)"}
    if not d.get("node_ver"):
        return {"code": "blocked", "why": "读不出守护进程跑在哪个 node 上"}
    if d["node_ver"] == t["version"]:
        return {"code": "ok", "why": ""}
    key = f"{d['node_ver']}->{t['version']}"
    if major(d["node_ver"]) != major(t["version"]):
        return {"code": "human", "why": f"node 大版本变了({key}),守护进程不自动换,等 Alex", "key": key}
    if not t.get("pm2_ver"):
        return {"code": "blocked", "why": f"目标 node 前缀 {t['prefix']} 没装 pm2,先让 node 升级把 pm2 装进去", "key": key}
    if vkey(t["pm2_ver"]) < vkey(d["pm2_ver"]):
        return {"code": "blocked", "why": f"目标前缀的 pm2 {t['pm2_ver']} 比守护进程的 {d['pm2_ver']} 旧,⛔ 不降版本", "key": key}
    ent = (st.get("tries") or {}).get(key) or {}
    if int(ent.get("fails", 0)) >= int(cfg["max_fails"]):
        return {"code": "gave_up", "why": f"{key} 已连着失败 {ent['fails']} 次,不再自动试,等人", "key": key}
    if ent.get("last_fail") and now - float(ent["last_fail"]) < float(cfg["retry_after_s"]):
        return {"code": "cooldown", "why": f"{key} 上次失败还不到 {int(cfg['retry_after_s'] // 3600)} 小时", "key": key}
    w = f.get("window")
    if w and not (int(w[0]) <= hour < int(w[1])):
        return {"code": "window", "why": f"现在 {hour} 点,不在换守护进程的窗口 {w[0]}–{w[1]} 点", "key": key}
    return {"code": "swap", "why": key, "key": key}


def akey(a: dict) -> str:
    """Service identity = namespace + name (namespaces may hold same-named services; default namespace writes the name only)."""
    ns = a.get("ns") or a.get("namespace") or "default"
    return a["name"] if ns == "default" else f"{ns}/{a['name']}"


def summarize_apps(jl: list[dict] | None) -> list[dict] | None:
    """jlist → [{name, ns, pm_id, pid, status, restarts, exec_path, args, cron}]; unreadable = None (⛔ not an empty table)."""
    if jl is None:
        return None
    out = []
    for a in jl:
        e = a.get("pm2_env") or {}
        args = e.get("args")
        out.append({"name": a.get("name", ""), "ns": e.get("namespace") or "default", "pm_id": e.get("pm_id", a.get("pm_id")),
                    "pid": int(a.get("pid") or 0), "status": e.get("status", ""),
                    "restarts": int(e.get("restart_time") or 0), "exec_path": e.get("pm_exec_path", ""),
                    "args": args if isinstance(args, list) else ([args] if args else []),
                    "cron": bool(e.get("cron_restart"))})
    return out


def online_counts(apps: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for a in apps:
        if a["status"] == "online" and a["pid"] > 0:
            out[akey(a)] = out.get(akey(a), 0) + 1
    return out


def missing(want: dict[str, int], apps: list[dict] | None) -> list[str]:
    """Which previously online services are missing now (instance counts too). apps unreadable = all count as not read."""
    if apps is None:
        return sorted(want)
    now = online_counts(apps)
    return sorted(n for n, c in want.items() if now.get(n, 0) < c)


def stable(a: list[dict], b: list[dict], want: dict[str, int]) -> bool:
    """Across two reads the original services have the same pid set and no more restarts (not crash-looping)."""
    def snap(apps):
        return {n: (sorted(x["pid"] for x in apps if akey(x) == n and x["status"] == "online"),
                    max((x["restarts"] for x in apps if akey(x) == n), default=0)) for n in want}
    return snap(a) == snap(b)


def dump_keys(dump: list) -> list[str]:
    """dump.pm2 (app config list) → one key per instance (count shows as repetition); unreadable entries skipped."""
    out = []
    for a in dump:
        if isinstance(a, dict) and a.get("name"):
            out.append(akey(a))          # pm2 save writes one entry per process (every cluster entry carries the same instances), ⛔ multiplying by instances double counts
    return out


def covers(have: list[str], want: dict[str, int]) -> list[str]:
    """What is missing from have (with duplicates): a key with too few instances compared to want counts as missing."""
    return sorted(k for k, c in want.items() if have.count(k) < c)


def parse_jlist(text: str) -> list[dict] | None:
    dec, i = json.JSONDecoder(), text.find("[")
    while i >= 0:                      # there may be "[PM2] …" warning lines first: try each [ and take the first that parses as a process table
        try:
            v, end = dec.raw_decode(text[i:])
            if isinstance(v, list) and all(isinstance(x, dict) for x in v) and not text[i + end:].strip():     # must parse to the very end: a broken outer list leaving an inner `[]` is not an empty table
                return v
        except ValueError:
            pass
        i = text.find("[", i + 1)
    return None


# ---------- graph ----------
class Pm2Swap:
    """All IO goes through `io` (RealIO / a fake in tests); graph nodes only call it, never the system."""

    def __init__(self, io, cfg: dict, d: Path, push: Push | None = None, act: bool = True, persist: bool = True, out=print):
        """act = False: look only (observation period / --dry-run: records would_swap, no archive, swap or push); persist = False: no state or events written either."""
        self.io, self.cfg, self.d, self.push, self.act, self.persist, self.out = io, cfg, d, push, act, persist, out

    # -- state --
    def _st(self) -> dict:
        try:
            v = json.loads((self.d / "pm2swap.json").read_text(encoding="utf-8"))
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, st: dict) -> None:
        self.d.mkdir(parents=True, exist_ok=True)
        tmp = self.d / f"pm2swap.json.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.d / "pm2swap.json")

    def _event(self, **kw) -> None:
        self.d.mkdir(parents=True, exist_ok=True)
        with (self.d / "events.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": round(self.io.now(), 3), "host": self.io.host, "type": "pm2swap", **kw}, ensure_ascii=False) + "\n")

    # -- nodes --
    def observe(self, s: SwapState) -> SwapState:
        self.io.refresh()                        # re-read under the lock: the symlink may have changed while waiting
        f = {"host": self.io.host, "method": self.io.method(), "daemon": self.io.daemon(), "target": self.io.target(),
             "window": self.io.window()}
        return {"f": f, "d": decide(f, self.cfg, self._st(), self.io.hour(), self.io.now())}

    def archive(self, s: SwapState) -> SwapState:
        """Under lock: read jlist (unreadable = nothing done) → pm2 save only if services are online (saving an empty table wipes the dump) → archive dump and process table."""
        apps = summarize_apps(self.io.jlist())
        if apps is None:
            return {"d": {**s["d"], "code": "before_effect", "why": "读不出 pm2 进程表(jlist),没动手"}}
        want = online_counts(apps)
        dest = self.d / "pm2swap" / time.strftime("%Y%m%d-%H%M%S", time.gmtime(self.io.now()))
        ok, why, names = self.io.archive(dest, apps, save=bool(want))
        if not ok:
            return {"d": {**s["d"], "code": "before_effect", "why": f"存档失败:{why},没动手"}}
        if covers(names, want):
            return {"d": {**s["d"], "code": "before_effect", "why": f"dump 里缺在线服务(名字 / 命名空间 / 份数){covers(names, want)},没动手"}}
        self.io.prune_archives(self.d / "pm2swap", int(self.cfg["keep_archives"]))
        return {"pre": {"dir": str(dest), "want": want, "names": names}}

    def swap(self, s: SwapState) -> SwapState:
        rc, out = self.io.swap(int(self.cfg["swap_timeout_s"]))
        self.out(f"swapping daemon rc={rc} {out[-160:]}")
        return {"sw": {"rc": rc, "out": out[-300:]}}

    def _verify(self, want: dict[str, int], expect_ver: str | None, budget: float) -> dict:
        end = self.io.clock() + budget
        why = "没读到"
        while True:
            d = self.io.daemon()
            apps = summarize_apps(self.io.jlist()) if d else None
            bad = missing(want, apps)
            if d is None:
                why = "守护进程没起来"
            elif expect_ver and d.get("node_ver") != expect_ver:
                why = f"守护进程跑在 node {d.get('node_ver') or '?'},要 {expect_ver}"
            elif not want:
                return {"ok": True, "detail": "守护进程在新 node 上起来了(换之前没有在线服务)", "bad": []}
            elif bad:
                why = f"没回到 online:{','.join(bad)}"
            else:
                self.io.sleep(float(self.cfg["settle_s"]))
                again = summarize_apps(self.io.jlist())
                if again is not None and not missing(want, again) and stable(apps, again, want):
                    return {"ok": True, "detail": f"{len(want)} 个在线服务全回来了", "bad": []}
                why = "复看时服务在变(pid 换了 / 重启次数涨了)"
            if self.io.clock() >= end:
                return {"ok": False, "detail": why, "bad": bad}
            self.io.sleep(3)

    def verify(self, s: SwapState) -> SwapState:
        return {"vf": self._verify(s["pre"]["want"], s["f"]["target"]["version"], float(self.cfg["verify_s"]))}

    def recover(self, s: SwapState) -> SwapState:
        """Not read back → restore from the archive: only resurrect (daemon gone, or table has none of them) / only restart those listed but not online;
        if the target node won't start, use the old node (the one the archived daemon ran on). ⛔ No kill / delete / touching healthy services."""
        pre, steps = s["pre"], []
        half = float(self.cfg["verify_s"]) / 2
        for via in ("target", "previous"):
            exs = self.io.recover(pre["dir"], pre["want"], via)
            steps += [f"{via}:{x}" for x in exs]
            vf = self._verify(pre["want"], s["f"]["target"]["version"] if via == "target" else None, half)
            if vf["ok"]:
                return {"rc": {"steps": steps, "via": via}, "vf": vf}
        return {"rc": {"steps": steps, "via": ""}, "vf": vf}

    @contextlib.contextmanager
    def _statelock(self):
        """Mutual exclusion for pm2swap.json read-modify-write (an idle tick outside the lock and a swapping one inside may write it together)."""
        self.d.mkdir(parents=True, exist_ok=True)
        with (self.d / "pm2swap.lock").open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def record(self, s: SwapState) -> SwapState:
        if not self.persist:
            return self._record(s)
        with self._statelock():
            return self._record(s)

    def _record(self, s: SwapState) -> SwapState:
        res = self._result(s)
        st = self._st()
        key = (s.get("d") or {}).get("key", "")
        if key and res["status"] in ("swapped",):
            (st.setdefault("tries", {})).pop(key, None)
            st["alerted"] = [k for k in st.get("alerted", []) if not k.endswith("|" + key)]
        elif key and res["status"] in ("failed", "recovered"):
            ent = st.setdefault("tries", {}).setdefault(key, {"fails": 0})
            ent.update(fails=int(ent["fails"]) + 1, last_fail=self.io.now())
        prev = st.get("last") or {}
        repeat = prev.get("status") == res["status"] and prev.get("detail") == res["detail"] and self.io.now() - float(prev.get("at", 0)) < 86400
        st["last"] = {"at": int(self.io.now()), **res} if not repeat else prev
        if res["status"] in ALERTING and res.get("key"):
            st["pending"] = res                  # remember what to alert first; cleared only once pushed (failed push is retried next tick, ⛔ lost because versions now match)
        elif res["status"] == "swapped":
            st.pop("pending", None)
        pend = st.get("pending")
        ak = f"{pend['status']}|{pend['key']}" if pend else ""       # dedup key includes status: for one version pair "recovered" must not suppress a later "not fully recovered"
        if pend and ak not in st.setdefault("alerted", []):
            st["alert_seq"] = seq = int(st.get("alert_seq", 0)) + 1  # new request ID per push (the executor replays a failed receipt verbatim and rejects a changed body)
            if self._alert(pend, pend["key"], seq):
                st["alerted"].append(ak)
                st.pop("pending", None)
        elif pend:
            st.pop("pending", None)
        if self.persist and not repeat and res["status"] not in ("ok", "no_pm2", "no_daemon", "window", "cooldown"):
            self._event(**{k: res[k] for k in ("status", "detail", "from", "to") if k in res})
        if self.persist:
            self._save(st)
        return {"result": res}

    def _result(self, s: SwapState) -> dict:
        d, f = s.get("d") or {}, s.get("f") or {}
        code = d.get("code", "")
        frm = ((f.get("daemon") or {}).get("node_ver")) or ""
        to = ((f.get("target") or {}).get("version")) or ""
        base = {"from": frm, "to": to, "key": d.get("key", "")}
        if code != "swap" or not s.get("sw"):
            status = {"before_effect": "skipped", "swap": "would_swap"}.get(code, code)
            return {**base, "status": status, "detail": d.get("why", "")}
        vf = s.get("vf") or {}
        if (s.get("rc") or {}).get("via") == "target" or (not s.get("rc") and vf.get("ok")):
            ok_msg = vf.get("detail", "") + ((";换的那一下没一次过,用存档恢复后回到目标 node" if s.get("rc") else ""))
            return {**base, "status": "swapped", "detail": ok_msg}
        if vf.get("ok"):
            return {**base, "status": "recovered", "detail": f"没换成目标 node,已用存档把服务恢复({s['rc']['via']} node):{vf['detail']};换的输出:{s['sw']['out'][-120:]}"}
        return {**base, "status": "failed", "detail": f"恢复也没成:{vf.get('detail')};存档在 {s['pre']['dir']}"}

    def _alert(self, res: dict, key: str, seq: int = 0) -> bool:
        if self.push is None or not self.act:
            return False
        title = {"failed": "pm2 换 Node 失败,服务没全恢复,要人看", "recovered": "pm2 换 Node 没成,服务已恢复",
                 "human": "pm2 守护进程要换大版本 Node,等你拍板", "gave_up": "pm2 换 Node 连着失败,不再自动试"}[res["status"]]
        body = f"{self.io.host}:{key}\n{res['detail']}"
        try:
            st = self.push(f"{title}[{self.io.host}]", body, CATEGORY_FAIL, f"pm2swap-{self.io.host}-{res['status']}-{key}-{seq}")
        except Exception:   # a failed push must not break the tick; not marked alerted, so pushed again next tick
            return False
        return st in ("succeeded", "unknown")

    # -- routing --
    def after_observe(self, s: SwapState) -> str:
        return "go" if s["d"]["code"] == "swap" else "stop"

    def after_archive(self, s: SwapState) -> str:
        return "go" if s.get("pre") else "stop"

    def after_verify(self, s: SwapState) -> str:
        return "ok" if s["vf"]["ok"] else "bad"

    def build(self):
        from ..adapters import flowgraph as FG
        nodes = {"observe": self.observe, "archive": self.archive, "swap": self.swap, "verify": self.verify,
                 "recover": self.recover, "record": self.record}
        return FG.build(SwapState, nodes, entry="observe", name=FLOW, edges=[("swap", "verify"), ("recover", "record"), ("record", FG.END)],
                        branches={"observe": (self.after_observe, {"go": "archive", "stop": "record"}),
                                  "archive": (self.after_archive, {"go": "swap", "stop": "record"}),
                                  "verify": (self.after_verify, {"ok": "record", "bad": "recover"})})


def run_swap(io, cfg: dict, d: Path, *, push: Push | None = None, act: bool = True, persist: bool = True, lock=None, out=print) -> dict:
    """One tick: look without the lock first (nothing to swap or look-only = don't touch the pm2 lock); to swap, take the pm2 mutation lock and the graph re-reads facts inside it. Returns result."""
    g = Pm2Swap(io, cfg, d, push, act, persist, out)
    first = g.observe({})
    if first["d"]["code"] != "swap" or not act:
        return g.record({**first})["result"]
    try:
        with (lock or pm2lock.mutate_lock)(wait_s=float(cfg["lock_wait_s"]), why="pm2swap") as got:
            if not got:
                return {"status": "busy", "detail": f"{pm2lock.BUSY_TEXT},这拍没换,下拍再来", "from": "", "to": ""}
            return g.build().invoke({})["result"]
    except pm2lock.LockError as e:
        return {"status": "skipped", "detail": f"pm2 改动锁打不开,没动手:{e}"[:200], "from": "", "to": ""}


# ---------- real IO ----------
class RealIO:
    """Real implementation for this host: reads ps / pid file / lsof, runs subprocesses; all with hard timeouts. Tests inject a fake IO instead."""

    def __init__(self, host: str, cfg: dict, home: Path | None = None, node_link: str = "~/.local/bin/node", run=None):
        self.host, self.cfg = host, cfg
        self.home = Path(home or os.environ.get("PM2_HOME") or "~/.pm2").expanduser()
        self.node_link = Path(node_link).expanduser()
        self._run = run or _sh_run
        self._target: dict | None = None
        self._prev: dict | None = None

    # clock
    def now(self) -> float:
        return time.time()

    def clock(self) -> float:
        return time.monotonic()

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def hour(self) -> int:
        return time.localtime().tm_hour

    def refresh(self) -> None:
        self._target = None

    def method(self) -> str:
        return (self.cfg.get("host", {}).get(self.host) or {}).get("method", "")

    def window(self):
        return (self.cfg.get("host", {}).get(self.host) or {}).get("window")

    def run(self, argv: list[str], timeout: float, env: dict | None = None) -> tuple[int, str]:
        return self._run(argv, timeout, env)

    # facts
    def daemon(self) -> dict | None:
        try:
            pid = int((self.home / "pm2.pid").read_text().strip())
            os.kill(pid, 0)
        except (OSError, ValueError):
            return None
        rc, title = self.run(["ps", "-p", str(pid), "-o", "args="], 10)
        m = _TITLE.search(title) if rc == 0 else None
        if not m or os.path.realpath(os.path.expanduser(m.group(2))) != os.path.realpath(self.home):
            return None                          # pid file stale / pid reused by another process / PM2_HOME in the title isn't the one we manage
        exe = self._exe(pid)
        ver = (_NODE_VER.search(exe).group(1) if exe and _NODE_VER.search(exe) else self._node_version(exe))
        return {"pid": pid, "pm2_ver": m.group(1), "home": m.group(2), "node_ver": ver, "exe": exe}

    def _exe(self, pid: int) -> str:
        if Path("/proc/self").exists():
            try:
                return os.readlink(f"/proc/{pid}/exe")
            except OSError:
                return ""
        rc, out = self.run(["lsof", "-p", str(pid), "-a", "-d", "txt", "-Fn"], 20)
        for ln in out.splitlines() if rc == 0 else []:
            if ln.startswith("n") and ln.rstrip().endswith("/node"):
                return ln[1:].strip()
        return ""

    def _node_version(self, exe: str) -> str:
        if not exe:
            return ""
        rc, out = self.run([exe, "--version"], 15)
        m = re.search(r"v(\d+\.\d+\.\d+)", out) if rc == 0 else None
        return m.group(1) if m else ""

    def target(self) -> dict | None:
        if self._target is None:
            try:
                real = os.path.realpath(self.node_link)
            except OSError:
                return None
            if not os.path.isfile(real):
                return None
            prefix = os.path.dirname(os.path.dirname(real))
            m = _NODE_VER.search(real + "/")
            ver = m.group(1) if m else self._node_version(real)
            js = os.path.join(prefix, "lib", "node_modules", "pm2", "bin", "pm2")
            pm2_ver = ""
            try:
                pm2_ver = json.loads(Path(prefix, "lib", "node_modules", "pm2", "package.json").read_text())["version"]
            except (OSError, ValueError, KeyError):
                js = ""
            self._target = {"node": real, "prefix": prefix, "version": ver, "pm2_js": js, "pm2_ver": pm2_ver} if ver else None
        return self._target

    def _penv(self, via: str = "target") -> dict:
        t = self.target() or {}
        prefix = t.get("prefix", "")
        return {"PATH": f"{prefix}/bin:{os.environ.get('PATH', '')}", "PM2_HOME": str(self.home)}

    def _pm2(self, args: list[str], timeout: float, via: str = "target") -> tuple[int, str]:
        t = self.target() if via == "target" else self._previous()
        if not t or not t.get("pm2_js"):
            return 127, f"{via} node 没有可用的 pm2"
        return self.run([t["node"], t["pm2_js"], *args], timeout, {"PATH": f"{t['prefix']}/bin:{os.environ.get('PATH', '')}", "PM2_HOME": str(self.home)})

    def _previous(self) -> dict | None:
        """The node the daemon used before the swap (from daemon()'s exe; counts only if its prefix still exists)."""
        if self._prev is None:
            exe = getattr(self, "_prev_exe", "")
            prefix = os.path.dirname(os.path.dirname(exe)) if exe else ""
            js = os.path.join(prefix, "lib", "node_modules", "pm2", "bin", "pm2") if prefix else ""
            self._prev = {"node": exe, "prefix": prefix, "pm2_js": js} if exe and os.path.isfile(exe) and os.path.isfile(js) else {}
        return self._prev or None

    def jlist(self) -> list[dict] | None:
        d = self.daemon()
        if d is None:
            return None                          # ⛔ jlist spawns an empty daemon if none is running: don't call it
        self._prev_exe = getattr(self, "_prev_exe", "") or d.get("exe", "")
        rc, out = self._pm2(["jlist"], 40)
        return parse_jlist(out) if rc == 0 else None

    # actions
    def archive(self, dest: Path, apps: list[dict], save: bool) -> tuple[bool, str, list[str]]:
        dest.mkdir(parents=True, exist_ok=True)
        for q in (dest.parent, dest):               # the dump holds services' environment variables (may contain credentials): archive dir is owner-only
            with contextlib.suppress(OSError):
                q.chmod(0o700)
        if save:
            rc, out = self._pm2(["save", "--force"], 60)
            if rc != 0:
                return False, f"pm2 save rc={rc} {out[-100:]}", []
        dump = self.home / "dump.pm2"
        try:
            if dump.exists():
                shutil.copy2(dump, dest / "dump.pm2")
                (dest / "dump.pm2").chmod(0o600)
            (dest / "apps.json").write_text(json.dumps(apps, ensure_ascii=False, indent=1), encoding="utf-8")
            (dest / "apps.json").chmod(0o600)
            names = dump_keys(json.loads((dest / "dump.pm2").read_text())) if (dest / "dump.pm2").exists() else []
        except (OSError, ValueError) as e:
            return False, str(e)[:100], []
        d = self.daemon()
        self._prev_exe = (d or {}).get("exe", "") or getattr(self, "_prev_exe", "")
        return True, "", names

    def prune_archives(self, root: Path, keep: int) -> None:
        try:
            dirs = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            return
        for p in dirs[:-keep] if keep > 0 else []:
            shutil.rmtree(p, ignore_errors=True)

    def swap(self, timeout: int) -> tuple[int, str]:
        m = (self.cfg.get("host", {}).get(self.host) or {})
        if m.get("method") == "systemd-user":
            uid = os.getuid()
            rc, out = self.run(["systemctl", "--user", "restart", m["unit"]], timeout,
                               {"XDG_RUNTIME_DIR": f"/run/user/{uid}", "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"})
        else:
            rc, out = self._pm2(["update"], timeout)
        self._swap_timed_out = rc == 124
        return rc, out

    def _dump_keys(self, p: Path) -> list[str] | None:
        try:
            v = json.loads(p.read_text())
        except (OSError, ValueError):
            return None
        return dump_keys(v) if isinstance(v, list) else None

    def _settle_unit(self, unit: str, budget: float = 60.0) -> tuple[bool, str]:
        """A timed-out systemctl restart only kills the client; the restart job may still run: wait until the unit leaves activating / deactivating (⛔ resurrect alongside it).
        Not settled within budget = (False, …); the caller does nothing."""
        uid = os.getuid()
        env = {"XDG_RUNTIME_DIR": f"/run/user/{uid}", "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{uid}/bus"}
        end = self.clock() + budget
        while True:
            rc, out = self.run(["systemctl", "--user", "is-active", unit], 15, env)
            state = out.strip()
            if rc in (0, 3) and state in ("active", "inactive", "failed"):         # the query itself timing out / no bus (no definite state) is not settled
                return True, f"单元状态 {state}"
            if self.clock() >= end:
                return False, f"单元状态 {state},等了 {int(budget)}s 还没落定"
            self.sleep(3)

    def _restore_dump(self, arch: str) -> list[str]:
        """Current dump lacks archived services (overwritten by an empty table) → put the archive back, then resurrect."""
        dump, saved = self.home / "dump.pm2", Path(arch) / "dump.pm2"
        want_keys = self._dump_keys(saved)
        if want_keys is None:
            return []
        live = self._dump_keys(dump)
        if live is not None and not covers(live, {k: want_keys.count(k) for k in set(want_keys)}):
            return []
        try:
            shutil.copy2(saved, dump)
        except OSError as e:
            return [f"放回 dump 失败 {e}"]
        return ["现有 dump 与存档对不上,存档放回去"]

    def recover(self, arch: str, want: dict[str, int], via: str) -> list[str]:
        out: list[str] = []
        if via == "previous" and not self._previous():
            return ["旧 node 不可用,跳过"]
        m = self.cfg.get("host", {}).get(self.host) or {}
        if getattr(self, "_swap_timed_out", False) and m.get("method") == "systemd-user":
            ok, text = self._settle_unit(m["unit"])
            out.append(text)
            if not ok:
                return out + ["systemd 的重启作业还没结束,这拍不动(⛔ 与它抢同一个守护进程)"]
        if self.daemon() is None:
            out += self._restore_dump(arch)
            rc, o = self._pm2(["resurrect"], 120, via)
            return out + [f"resurrect rc={rc}"]
        apps = summarize_apps(self.jlist())
        if apps is None:
            return out + ["进程表(jlist)读不出,内容不明,不动(⛔ 不在未知的表上 resurrect / restart)"]
        if not (set(want) & {akey(a) for a in apps}):
            out += self._restore_dump(arch)
            rc, o = self._pm2(["resurrect"], 120, via)
            return out + [f"表里一个都不在,resurrect rc={rc}"]
        have = online_counts(apps)
        for a in apps:                      # restart only offline instances (by pm_id), only to fill the count gap (⛔ by name: restarts same-named online copies; deliberately stopped extras stay down)
            k = akey(a)
            if k in want and have.get(k, 0) < want[k] and not (a["status"] == "online" and a["pid"] > 0) and a.get("pm_id") is not None:
                rc, o = self._pm2(["restart", str(a["pm_id"])], 60, via)
                have[k] = have.get(k, 0) + 1
                out.append(f"restart {k}(id {a['pm_id']}) rc={rc}")
        for k in missing(want, summarize_apps(self.jlist())):
            if not any(akey(a) == k and a["status"] != "online" for a in apps):
                out.append(f"{k} 实例不在进程表里 / 份数不够,需人看(⛔ 不自动重建单个)")
        return out


def _sh_run(argv: list[str], timeout: float, env: dict | None = None) -> tuple[int, str]:
    import subprocess
    full = {**os.environ, **(env or {})}
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=full, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except OSError as e:
        return 127, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")
