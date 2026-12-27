# -*- coding: utf-8 -*-
"""Criteria for shared process cleanup (pure functions, no system access; IO in procguard.py, design: docs/design/procguard.md).

Kinds handled, **all handled by pid only, ⛔ killed by name**; each fails towards "leave it" (a miss is collected next tick, a wrong kill is an incident):
1. `agent`   claude / codex detached from a terminal: no controlling tty + orphan (parent dead, adopted by launchd / systemd) + older than agent_min_age_s,
             and not a running dispatch session (relay lock held / session dir recently active), not the company's (company path in cwd / command line);
2. `test_leak` processes leaked by tests: cwd or command line in a `gideon-run-<pid>-<time>` private dir whose pid is **confirmed dead** (the dir name carries the ownership evidence),
             orphaned and older than test_min_age_s;
3. `pm2_scratch` God Daemon in a throwaway PM2_HOME (test temporaries): orphan + older than scratch_pm2_min_age_s; a real person's `~/.pm2` is never collected;
4. `pm2_dupe` duplicate pm2 processes running one of **Gideon's own** apps (script position, or the `python -m <module>` a bin wrapper becomes), two origins:
             a direct child of the real daemon whose pid jlist lacks, same args as the app; or detached into an orphan (daemon replaced / left by a crashed app),
             with the pm2-injected env proving that app started it. Both require the copy pm2 knows (or its child) to be running an identical one now, else it may be the only one: not collected;
             company services / tunnels silently skipped.
Age alone doesn't discriminate (a 5-day-old MCP reviewer's parent may be a 5-day-old session); "ownership" and "parent dead" carry the weight.
Can't tell (cwd / age / dispatch state unreadable) = keep + speak up (UNJUDGED); company / others' / out of scope = silent (SKIP), ⛔ counted as "can't tell".
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Mapping, Sequence

REAP, KEEP, SKIP = "reap", "keep", "skip"
# reason codes (keep / skip / reap each carry one; tests assert on them)
OK_AGENT, OK_TEST, OK_SCRATCH, OK_DUPE = "agent_orphan", "test_leak", "pm2_scratch", "pm2_dupe"
NOT_MINE, COMPANY, NO_SCOPE = "other_user", "company", "out_of_scope"
INTERACTIVE, HAS_PARENT, YOUNG, UNJUDGED = "interactive", "has_parent", "young", "unjudged"
ENV_UNREADABLE = "_env_unreadable"      # marker in Proc.env: the process env can't be read (dispatch marker / service manager unrecognizable)
BUSY, WATCHING, MANAGED = "busy", "watching", "managed"      # still working (CPU rising) / not yet two samples (silently wait for next tick)
DISPATCH_LIVE, SELF = "dispatch_live", "self_or_ancestor"
OWNER_ALIVE, REAL_PM2, CRON_APP, SOLE_COPY = "owner_alive", "real_pm2", "cron_app", "sole_copy"
UNJUDGED_WHYS = frozenset({UNJUDGED, SOLE_COPY})        # these speak up (into the daily digest); other keep / skip are quiet

NO_TTY = {"", "?", "??", "-"}
ORPHAN_PARENTS = {"launchd", "systemd", "init"}          # who adopts orphans: mac launchd, Linux init / systemd --user
AGENT_NAMES = {"claude", "codex"}
_RUN_DIR = re.compile(r"(?:^|/)gideon-run-(\d+)-\d+(?=/|$)")      # a whole path segment (⛔ not backup-gideon-run-4242-1)
_INTERPRETER = re.compile(r"(?i)^(node|nodejs|bun|deno|python[\d.]*|bash|sh|zsh|dash|ruby|perl)$")
# after the interpreter skip only switches known to take no value and not change what runs; others (-m / -c / -e / --eval=… etc.) = no script position = leave it
_PLAIN_FLAGS = (("python", re.compile(r"-[uOBEIsSbqP]+")),
                ("node", re.compile(r"--(?:enable-source-maps|expose-gc|no-warnings|trace-warnings|max-(?:old|semi)-space-size=\d+)")),
                ("sh", re.compile(r"-[euxl]+")))
_MAX_PID = 4_194_304                                                  # Linux pid_max ceiling; bigger numbers aren't pids (os.kill raises OverflowError)
_PM2_TITLE = re.compile(r"^PM2 v[\d.]+: God Daemon \((.+)\)\s*$")
PM2_ENV_KEYS = ("PM2_HOME", "name", "pm_exec_path")     # injected by pm2 into processes it starts (and children); tells which app a stray copy belongs to
# last line of a bin/gideon-* wrapper: `exec "…/gideon-python" -m <module> "$@"` (only recognized when args pass through unchanged)
_EXEC_MODULE = re.compile(r'''^exec\s+"?[^\s"]*gideon-python"?\s+-m\s+([A-Za-z_][\w.]*)\s+"\$@"\s*$''')
_SID_FLAGS = ("--session-id", "--resume", "-r", "--session")


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    uid: int
    tty: str
    age_s: float | None            # seconds running; unreadable = None
    cmdline: str
    cwd: str | None = None         # unreadable = None
    parent: str = ""               # parent command name (basename); parent gone = ""
    env: Mapping[str, str] = field(default_factory=dict)   # only keys the criteria use (GIDEON_DISPATCH_SESSION)
    cpu_s: float | None = None     # cumulative CPU seconds (ps time=); for "still working?"
    exact: tuple | None = None     # argv with real boundaries from /proc (only for stray copies and their reference; unreadable = None)

    @property
    def argv(self) -> list[str]:
        return self.cmdline.split()


@dataclass(frozen=True)
class Verdict:
    pid: int
    kind: str                      # agent / test_leak / pm2_scratch / pm2_dupe / ""
    verdict: str                   # reap / keep / skip
    why: str
    detail: str = ""
    cmdline: str = ""              # full command line (re-judged before acting)
    age_s: float | None = None     # age at verdict (checked before acting: the same process only gets older)
    cpu_s: float | None = None     # cumulative CPU at verdict (rechecked before acting: rose again = working again)
    peer: int = 0                  # pm2_dupe: the copy that stays and works (must still be there before signalling)


def wrapper_module(path: str) -> str | None:
    """When pm2 registers a shell wrapper, which module it actually execs (ps shows only `python -m <module>`, script path gone).
    Unreadable / not this shape (several execs, args not passed as is, node script…) = None."""
    try:
        with open(path, "rb") as fh:
            text = fh.read(8192).decode("utf-8", "replace")
    except OSError:
        return None
    execs = [ln.strip() for ln in text.splitlines() if re.match(r"\s*exec\s", ln)]
    m = _EXEC_MODULE.match(execs[0]) if len(execs) == 1 else None
    return m.group(1) if m else None


@dataclass
class Policy:
    me_uid: int
    agent_min_age_s: float = 10800
    test_min_age_s: float = 600
    scratch_pm2_min_age_s: float = 3600
    dupe_min_age_s: float = 120
    cron_sole_grace_s: float = 86400        # cron app with no reference process: how long this tick's run still counts as running (then speak up)
    company_markers: Sequence[str] = ()
    scratch_markers: Sequence[str] = ()
    real_pm2_homes: Sequence[str] = ()
    owned_roots: Sequence[str] = ()
    protected_pids: frozenset = frozenset()
    pid_alive: Callable[[int], bool | None] = lambda pid: None          # True / False / None=can't tell
    dispatch_live: Callable[[str], bool | None] = lambda sid: None      # session id → running / ended / can't tell
    idle: Callable[["Proc"], bool | None] = lambda p: True              # is the process idle: True idle / False working / None not yet two samples
    realpath: Callable[[str], str] = os.path.realpath
    module_of: Callable[[str], str | None] = wrapper_module


def _base(s: str) -> str:
    return os.path.basename(s.rstrip("/"))


def is_agent(p: Proc) -> bool:
    a = p.argv
    if not a:
        return False
    if _base(a[0]) in AGENT_NAMES:
        return True
    return _base(a[0]) in ("node", "bun") and any("@anthropic-ai/claude-code" in x or "@openai/codex" in x for x in a[1:3])


def pm2_home_of(p: Proc) -> str | None:
    m = _PM2_TITLE.match(p.cmdline.strip())
    return m.group(1) if m else None


def session_ids(p: Proc) -> list[str]:
    """Session id in the command line + dispatch marker in the env, both checked (with --resume of an old session, the env one is the current dispatch)."""
    a, out = p.argv, []
    for i, x in enumerate(a[:-1]):
        if x in _SID_FLAGS:
            out.append(a[i + 1])
    for x in a:
        for f in _SID_FLAGS:
            if x.startswith(f + "="):
                out.append(x.split("=", 1)[1])
    env = str(p.env.get("GIDEON_DISPATCH_SESSION") or "")
    return list(dict.fromkeys(out + ([env] if env else [])))


def has_tty(p: Proc) -> bool:
    return p.tty not in NO_TTY


def is_orphan(p: Proc) -> bool:
    return p.ppid == 1 or _base(p.parent) in ORPHAN_PARENTS


def _hit(markers: Iterable[str], *texts: str | None) -> bool:
    return any(m and m in t for t in texts if t for m in markers)


def run_dir_pid(p: Proc) -> int | None:
    """`gideon-run-<pid>-<time>` in cwd / executable path: that pid = the pytest process that created those test temporaries.
    Only cwd and argv[0]; a dir merely mentioned in args (script position included) isn't ownership evidence (an editor opening an old test file doesn't count)."""
    a = p.argv
    for t in (p.cwd or "", a[0] if a else ""):
        m = _RUN_DIR.search(t)
        if m and int(m.group(1)) <= _MAX_PID:
            return int(m.group(1))
    return None


def _v(p: Proc, kind: str, verdict: str, why: str, detail: str = "", peer: int = 0) -> Verdict:
    return Verdict(p.pid, kind, verdict, why, detail, p.cmdline, p.age_s, p.cpu_s, peer)


def _agent(p: Proc, pol: Policy) -> Verdict:
    if has_tty(p):
        return _v(p, "agent", KEEP, INTERACTIVE, f"tty {p.tty}")
    if not is_orphan(p):
        return _v(p, "agent", KEEP, HAS_PARENT, f"parent {p.ppid} ({p.parent or '?'})")
    if p.age_s is None:
        return _v(p, "agent", KEEP, UNJUDGED, "can't read running time")
    if p.age_s < pol.agent_min_age_s:
        return _v(p, "agent", KEEP, YOUNG, f"only ran {int(p.age_s)} s")
    if p.cwd is None:
        return _v(p, "agent", KEEP, UNJUDGED, "can't read cwd (ownership unknown)")
    if p.env.get(ENV_UNREADABLE):
        return _v(p, "agent", KEEP, UNJUDGED, "can't read env (dispatch marker / service-manager start unknown)")
    if (p.env.get("XPC_SERVICE_NAME") or "0") != "0" or p.env.get("INVOCATION_ID"):
        return _v(p, "agent", KEEP, MANAGED, "service managed by launchd / systemd (parent 1 isn't an orphan)")
    idle = pol.idle(p)
    if idle is None:
        return _v(p, "agent", KEEP, WATCHING, "not yet two CPU samples")
    if not idle:
        return _v(p, "agent", KEEP, BUSY, "CPU still rising, working (may be a resident started by a service manager)")
    lives = {sid: pol.dispatch_live(sid) for sid in session_ids(p)}
    for sid, live in lives.items():
        if live:
            return _v(p, "agent", KEEP, DISPATCH_LIVE, f"session {sid}")
    for sid, live in lives.items():
        if live is None and sid == p.env.get("GIDEON_DISPATCH_SESSION"):
            return _v(p, "agent", KEEP, UNJUDGED, f"can't read the state of dispatch session {sid}")
    return _v(p, "agent", REAP, OK_AGENT, f"detached orphan, ran {int(p.age_s // 3600)} h, cwd {p.cwd}")


def _test_leak(p: Proc, owner: int, pol: Policy) -> Verdict:
    if has_tty(p):
        return _v(p, "test_leak", KEEP, INTERACTIVE, f"tty {p.tty}")
    alive = pol.pid_alive(owner)
    if alive is None:
        return _v(p, "test_leak", KEEP, UNJUDGED, f"can't tell whether test process {owner} is dead")
    if alive:
        return _v(p, "test_leak", KEEP, OWNER_ALIVE, f"test process {owner} still alive")
    if not is_orphan(p):
        return _v(p, "test_leak", KEEP, HAS_PARENT, f"parent {p.ppid} ({p.parent or '?'})")
    if p.age_s is None:
        return _v(p, "test_leak", KEEP, UNJUDGED, "can't read running time")
    if p.age_s < pol.test_min_age_s:
        return _v(p, "test_leak", KEEP, YOUNG, f"only ran {int(p.age_s)} s")
    return _v(p, "test_leak", REAP, OK_TEST, f"belongs to dead test process {owner}, orphan, ran {int(p.age_s // 60)} min")


def _scratch_home(home: str, pol: Policy) -> bool:
    """PM2_HOME in a throwaway dir: markers starting with `/` (/tmp/ /var/folders/) must be a path prefix (⛔ not `/srv/app/tmp/pm2`), others (gideon-run- pytest-of-) are fragments."""
    for m in pol.scratch_markers:
        if m.startswith("/"):
            if any(h.startswith(m) or h.startswith("/private" + m) for h in (home, pol.realpath(home))):
                return True
        elif m and m in home:
            return True
    return False


def _scratch_pm2(p: Proc, home: str, pol: Policy) -> Verdict:
    real = {pol.realpath(h) for h in pol.real_pm2_homes} | set(pol.real_pm2_homes)
    if home in real or pol.realpath(home) in real:
        return _v(p, "pm2_scratch", SKIP, REAL_PM2)
    if not _scratch_home(home, pol):
        return _v(p, "pm2_scratch", KEEP, UNJUDGED, f"PM2_HOME {home} is neither a real daemon nor in a throwaway dir")
    m = _RUN_DIR.search(home)
    if m and int(m.group(1)) <= _MAX_PID:          # the PM2 daemon detaches from its parent anyway (ppid 1): not left over while its test process lives
        alive = pol.pid_alive(int(m.group(1)))
        if alive is None:
            return _v(p, "pm2_scratch", KEEP, UNJUDGED, f"can't tell whether test process {m.group(1)} is dead")
        if alive:
            return _v(p, "pm2_scratch", KEEP, OWNER_ALIVE, f"test process {m.group(1)} still alive")
    if not is_orphan(p):
        return _v(p, "pm2_scratch", KEEP, HAS_PARENT, f"parent {p.ppid} ({p.parent or '?'})")
    if p.age_s is None:
        return _v(p, "pm2_scratch", KEEP, UNJUDGED, "can't read running time")
    if p.age_s < pol.scratch_pm2_min_age_s:
        return _v(p, "pm2_scratch", KEEP, YOUNG, f"only ran {int(p.age_s)} s")
    return _v(p, "pm2_scratch", REAP, OK_SCRATCH, f"daemon in throwaway PM2_HOME {home}, orphan, ran {int(p.age_s // 3600)} h")


def judge(p: Proc, pol: Policy) -> Verdict:
    """Verdict on one process (agent / test_leak / pm2_scratch; pm2 duplicates need jlist, see judge_dupes)."""
    if p.uid != pol.me_uid:
        return _v(p, "", SKIP, NOT_MINE)
    if p.pid in pol.protected_pids:
        return _v(p, "", KEEP, SELF)
    home = pm2_home_of(p)
    owner = run_dir_pid(p)
    if home is None and owner is None and not is_agent(p):
        return _v(p, "", SKIP, NO_SCOPE)
    if _hit(pol.company_markers, home, *(() if home else (p.cwd, p.cmdline))):     # company's: silent (a pm2 daemon is judged by PM2_HOME, not cwd)
        return _v(p, "", SKIP, COMPANY)
    if home is not None:
        return _scratch_pm2(p, home, pol)
    if owner is not None and not is_agent(p):       # claude / codex get all agent protections (dispatch / service manager / CPU) even with cwd in an old test dir
        return _test_leak(p, owner, pol)
    return _agent(p, pol)


def _same(a: str, b: str, pol: Policy) -> bool:
    return a == b or pol.realpath(a) == pol.realpath(b)


def _owned(path: str, pol: Policy) -> bool:
    """Both the raw path and the symlink-resolved path must be inside Gideon dirs (an in-repo symlink to a company service doesn't count)."""
    roots = [x.rstrip("/") + "/" for r in pol.owned_roots for x in (r, pol.realpath(r))]
    return path.startswith(tuple(roots)) and pol.realpath(path).startswith(tuple(roots))


def _script_args(p: Proc, exec_path: str, pol: Policy) -> list[str] | None:
    """Args after exec_path when it is in script position, else None. Script position = argv[0] itself, or the first non-`-` word after the interpreter;
    when exec_path is a `python -m` wrapper, `python -m <its module>` counts too (args follow the module)."""
    a = p.argv
    if not a:
        return None
    at = lambda t: t.startswith("/") and _same(t, exec_path, pol)     # a relative path is relative to that process's dir, unresolvable here
    if at(a[0]):
        return a[1:]
    name = _base(a[0]).lower()
    if not _INTERPRETER.match(name):
        return None
    plain = next((rx for kind, rx in _PLAIN_FLAGS if name.startswith(kind) or name.endswith(kind)), None)
    for i in range(1, len(a)):
        if not a[i].startswith("-"):
            return a[i + 1:] if at(a[i]) else None
        if a[i] == "-m" and name.startswith("python"):
            mod = pol.module_of(exec_path)
            return a[i + 2:] if mod and a[i + 1:i + 2] == [mod] else None
        if not (plain and plain.fullmatch(a[i])):
            return None
    return None


def _match_app(p: Proc, apps: Sequence[Mapping], pol: Policy) -> tuple[list[Mapping], list[Mapping]]:
    """(apps matching script position and args, apps whose args are invisible). pm2 rewrites a node service's process title to `node <script>` (args lost):
    if any app with args is under that script, a bare title can't be told apart, so none match."""
    scr = [(a, rest) for a in apps if a.get("exec_path") and (rest := _script_args(p, a["exec_path"], pol)) is not None]
    raw = lambda a: [str(x) for x in a.get("args") or []]
    args = lambda a: " ".join(raw(a)).split()
    if len(p.argv) == 2 and p.argv[0] == "node" and any(args(a) for a, _ in scr):
        return [], [a for a, _ in scr]
    # args with whitespace / empty strings have no boundaries in ps (one "blue green" looks like two): a match isn't counted as verified
    vague = [a for a, rest in scr if rest == args(a) and args(a) != raw(a)]
    if vague:
        return [], vague
    return [a for a, rest in scr if rest == args(a)], []


def _ours_app(p: Proc, app: Mapping, pol: Policy) -> bool:
    """The app is Gideon's own service, and neither path (incl. symlink target) nor process has company traits."""
    return _owned(app["exec_path"], pol) and not _hit(pol.company_markers, app["exec_path"], pol.realpath(app["exec_path"]), p.cmdline, p.cwd)


def orphan_apps(p: Proc, apps: Sequence[Mapping], pol: Policy) -> list[Mapping]:
    """Which Gideon apps a stray (tty-less orphan) process's script position matches; args aren't checked here (must equal the reference exactly, see _orphan_dupe).
    The collection layer uses it to decide whose pm2-injected env to read."""
    if has_tty(p) or not is_orphan(p):
        return []
    return [a for a in apps if a.get("exec_path") and _script_args(p, a["exec_path"], pol) is not None and _ours_app(p, a, pol)]


def _live_tree(app: Mapping, apps: Sequence[Mapping], procs: Sequence[Proc], daemon_pid: int, pol: Policy) -> list[Proc]:
    """The copy pm2 knows that is really running now + its descendants. The command line is checked: by pid alone a zombie / reused pid would pass."""
    by_pid = {p.pid: p for p in procs}
    live = by_pid.get(int(app.get("pid") or 0))
    if not (app.get("status") == "online" and live and live.uid == pol.me_uid and live.ppid == daemon_pid
            and app in _match_app(live, apps, pol)[0]):
        return []
    tree, seen = [live], {live.pid}
    for q in tree:
        for c in procs:
            if c.ppid == q.pid and c.pid not in seen and c.uid == pol.me_uid:
                seen.add(c.pid)
                tree.append(c)
    return tree


def _dupe_verdict(p: Proc, app: Mapping, peer: Proc | None, pol: Policy) -> Verdict:
    """Common part after ownership is settled: cwd / age / is there a copy that carries on."""
    name = app["name"]
    if p.cwd is None:                        # company traits may only be in cwd: unreadable = ownership unknown
        return _v(p, "pm2_dupe", KEEP, UNJUDGED, f"{name}: can't read cwd (ownership unknown)")
    if p.age_s is None:
        return _v(p, "pm2_dupe", KEEP, UNJUDGED, f"{name}: can't read running time")
    if p.age_s < pol.dupe_min_age_s:
        return _v(p, "pm2_dupe", KEEP, YOUNG, name)
    if peer is not None and (peer.age_s or 0) >= pol.dupe_min_age_s:     # a just-started reference doesn't count: it may be crash-looping with this copy holding the port
        return _v(p, "pm2_dupe", REAP, OK_DUPE, f"{name}: pid {peer.pid} carries on in pm2; pm2 doesn't know this copy", peer.pid)
    if app.get("cron") and p.age_s < pol.cron_sole_grace_s:          # cron-restarted: this tick's run is still going and exits by itself
        return _v(p, "pm2_dupe", SKIP, CRON_APP, name)
    return _v(p, "pm2_dupe", KEEP, SOLE_COPY, f"{name} is offline in pm2 / no identical settled one is running: this may be the only copy, not auto-collected")


def _orphan_dupe(p: Proc, apps: Sequence[Mapping], procs: Sequence[Proc], daemon_pid: int, home: str | None, pol: Policy) -> Verdict | None:
    """A stray copy not under the daemon. Ownership accepts only pm2-injected env (PM2_HOME = this daemon's, name and pm_exec_path = that app):
    the same command started by hand lacks it and isn't claimed."""
    cands = orphan_apps(p, apps, pol)
    if not cands:
        return None
    if p.env.get(ENV_UNREADABLE):
        return _v(p, "pm2_dupe", KEEP, UNJUDGED, f"{cands[0]['name']}: can't read the stray process's env (pm2-started or not unknown)")
    at = p.env.get("pm_exec_path") or ""
    hit = [a for a in cands if p.env.get("name") == a["name"] and at and _same(at, a["exec_path"], pol)]
    env_home = p.env.get("PM2_HOME") or ""
    owners = {(a.get("ns") or "default", a["name"]) for a in hit}     # same-name apps in different namespaces are indistinguishable = not claimed
    if len(owners) != 1 or not (home and env_home and _same(env_home, home, pol)):
        return None
    # ps flattens args, "one arg with a space" and two args look the same: require /proc's exact argv to match; with several references take the oldest
    twins = [q for a in hit for q in _live_tree(a, apps, procs, daemon_pid, pol) if p.exact and q.exact == p.exact]
    peer = max(twins, key=lambda q: q.age_s or 0, default=None)
    return _dupe_verdict(p, hit[0], peer, pol)


def judge_dupes(procs: Iterable[Proc], apps: Sequence[Mapping], daemon_pid: int, pol: Policy) -> list[Verdict]:
    """A process pm2 doesn't know but belonging to one of Gideon's apps: a direct child of the daemon (script position + args match), or a detached orphan (see _orphan_dupe).
    apps = jlist summary: {name, pid, status, exec_path, args[list], cron(bool)}; procs = whole process table (daemon and pm2's copies found there too).
    Returns only those with something to say (reap / a speaking keep); others silent."""
    procs = list(procs)
    tracked = {int(a["pid"]) for a in apps if a.get("pid")} | {daemon_pid}
    home = next((pm2_home_of(p) for p in procs if p.pid == daemon_pid), None)
    out: list[Verdict] = []
    for p in procs:
        if p.uid != pol.me_uid or p.pid in tracked or p.pid in pol.protected_pids:
            continue
        if p.ppid != daemon_pid:
            v = _orphan_dupe(p, apps, procs, daemon_pid, home, pol)
            if v:
                out.append(v)
            continue
        hit, blind = _match_app(p, apps, pol)
        if blind and all(_ours_app(p, a, pol) for a in blind):
            out.append(_v(p, "pm2_dupe", KEEP, UNJUDGED, f"{blind[0]['name']}: args can't be checked from the command line, unsure whether it is its copy"))
        if len(hit) != 1 or not _ours_app(p, hit[0], pol):
            continue                               # unrecognized / not Gideon's service (company services, tunnels): silent
        tree = _live_tree(hit[0], apps, procs, daemon_pid, pol)
        out.append(_dupe_verdict(p, hit[0], tree[0] if tree else None, pol))
    return [v for v in out if v.verdict == REAP or v.why in UNJUDGED_WHYS]


def sweep(procs: Iterable[Proc], pol: Policy) -> list[Verdict]:
    """judge each of a batch, keep only those with something to say: reap, and speaking keeps (can't tell). SKIP / plain keep are quiet."""
    out = []
    for p in procs:
        v = judge(p, pol)
        if v.verdict == REAP or (v.verdict == KEEP and v.why in UNJUDGED_WHYS):
            out.append(v)
    return out
