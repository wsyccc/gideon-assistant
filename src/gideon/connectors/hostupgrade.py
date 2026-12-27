# -*- coding: utf-8 -*-
"""hosts.pkg_upgrade: upgrade an **already installed** package on a host and read the version back; whether a human is
needed is decided by this code, not guessed by the calling session.

Why: a dev session once stalled on an outdated note ("brew over ssh on rusty / macOS 27 hangs") and asked the owner to
run it in rusty's GUI terminal, while `ssh rusty brew upgrade gh` actually works (swscan upgrades brew over ssh daily).
=> Every upgrade first runs for real through here; only a **real** keychain / sudo-password / GUI-authorization error,
or a real hang in brew's sandboxed extraction, goes to a human.

- rusty (brew, runs `node/brew_upgrade.py` over ssh): plan (installed version / `brew update` / outdated / in use)
  -> severity -> apply -> read back.
- server (apt, local): dpkg installed version / apt-cache candidate -> severity -> only for whitelisted packages, with
  the owner-installed passwordless sudoers entry (`SUDOERS_FILE`) present and that exact command actually listed by
  `sudo -n -l`, run `sudo -n apt-get install --only-upgrade -y <pkg>`; otherwise -> "needs a human" with the exact
  command (docs/design/host-upgrade-apt.md).
- Severity: crossing a major version requires `allow_major=true` (minor versions automatic, majors need approval);
  with a target and installed >= target = already done, no action.
- Failure semantics: any refusal / unreadable state before acting -> BeforeEffectError (failed, nothing changed);
  problems after acting go to verify's read-back, unconfirmed = unknown, ⛔ never rerun.
- Unknown-result hold: before acting, persist `held` per host + package (including dependencies upgraded along);
  verify removes it only when the read-back confirms, otherwise records the read-back as the baseline. A later call
  for the same package (even with a new request_id) first reads the version: still the baseline = "needs a human" to
  check; changed (a human handled it) = released. Same rule as swscan's `held`.
"""
from __future__ import annotations

import fcntl
import fnmatch
import json
import os
import re
import tomllib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .. import devharnesscut
from ..core.executor import BeforeEffectError
from ..dev.logship import state_root
from ..dev.swscan import load_config
from ..dev.swscan_brew import bkey, bmajor
from ..dev.swscan_global import DEV_HARNESS_OWNED, HANDOFF_DETAIL
from ._remote import RemoteOutcomeUnknown, run_node_script

OWNER = "alex"
SCRIPT = "brew_upgrade.py"
TIMEOUT = 420                     # total apply budget in seconds (the node script deducts pre-checks too); whole call < 8 min (Bash tool limit 10 min)
APPLY_SLACK = 120                 # beyond the budget: ssh connect + version read-back after the upgrade
PLAN_TIMEOUT = 420                # plan includes brew update
HUMAN = "needs a human"           # every handoff-to-human message starts with this (usage card / design docs rely on it)
PKG_RE = re.compile(r"^[a-z0-9][a-z0-9@._+-]{0,63}$")
SWSCAN = Path(__file__).resolve().parents[3] / "config" / "swscan.toml"

#: Errors that really need the owner. All other failures are reported as-is (rc / log); ⛔ never suggest a GUI
#: terminal (that advice once came from an outdated note).
HUMAN_SIGNS = (
    ("keychain", re.compile(r"User interaction is not allowed|errSecInteractionNotAllowed|"
                            r"keychain[^\n]{0,80}(locked|denied|not allowed|cannot be|could not be)", re.I)),
    ("sudo password", re.compile(r"sudo: (a terminal is required|a password is required|no tty present)", re.I)),
    ("GUI authorization", re.compile(r"(Operation not permitted|Permission denied)[^\n]{0,200}/Applications/|"
                                     r"/Applications/[^\n]{0,200}(Operation not permitted|Permission denied)", re.I)),
)

# ---------------- server apt: one-time authorization (docs/design/host-upgrade-apt.md) ----------------
SUDOERS_FILE = "/etc/sudoers.d/gideon-apt-upgrade"
APT_PACKAGES = ("gh",)            # one-to-one with the sudoers file; adding a package = add on both sides (owner runs sudo once)
SUDO_USER = "alex"
_SUDO_REFUSED = re.compile(r"sudo: (a password is required|a terminal is required|no tty present)|"
                           r"is not allowed to execute|may not run sudo", re.I)
_DPKG_LOCK = re.compile(r"Could not get lock|Unable to acquire the dpkg frontend lock", re.I)
#: One grant in the `sudo -l` listing: "    (runas) NOPASSWD: /cmd args, PASSWD: /cmd2", in sudoers order; runas only
#: at line start (a new runas starts a new line, sudo 1.9.15 display.c); commas inside it (`(root, www-data)`) are not split.
_ENTRY_RE = re.compile(r"^[ \t]+\(([^)\n]*)\)([^\n]*)$", re.M)
#: A line is split on **every** comma (a wrong split only yields fragments, which `_unsure` catches; ⛔ do not merge to
#: protect an escaped `\,` / brackets -- merging would hide the following command).
#: One chunk: [(runas)] [OPTION=value ...] [TAG: ...] command; sudo prints options (CWD= CHROOT= TIMEOUT= NOTBEFORE= ...)
#: and tags only when they change, later commands inherit them (fmtsudoers.c / gram.y).
_CHUNK_RE = re.compile(r'[ \t]*(?:\(([^)]*)\)[ \t]*)?((?:[A-Z_]+=(?:"[^"]*"|\S*)[ \t]+)*)((?:[A-Z_]+:[ \t]*)*)(.*)', re.S)
_OPT_RE = re.compile(r'([A-Z_]+)=("[^"]*"|\S*)')
#: Options whose values have a fixed format without spaces (TIMEOUT integer, NOTBEFORE / NOTAFTER YYYYmmddHHMMSSZ);
#: others (CWD / CHROOT / ROLE / TYPE / APPARMOR_PROFILE ...) are printed raw with %s, so in
#: `CWD=/srv/a /b /usr/bin/apt-get` the end of the value is ambiguous.
_FIXED_OPTS = ("TIMEOUT", "NOTBEFORE", "NOTAFTER")
#: Command prefixes: digests (`sha256:<value> `, comma-separated when several) and negation `!` (a negated match
#: still counts as a match: matching means deny).
_PREFIX_RE = re.compile(r"!|sha(?:224|256|384|512):\S*")
_PSEUDO = ("sudoedit", "list")    # the only pseudo-commands not starting with / that sudo knows (match_command.c); neither is apt-get
_META = re.compile(r"[*?\[\]]")
_PLAIN_USER = re.compile(r"[a-z_][a-z0-9_.-]*")


def apt_argv(pkg: str) -> list[str]:
    """sudoers matches arguments verbatim: this argv must be identical to `sudoers_text()`."""
    return ["/usr/bin/apt-get", "install", "--only-upgrade", "-y", pkg]


def grant_line(pkg: str) -> str:
    """How this grant looks in `sudo -n -l` when effective (the owner's read-back command in the design doc greps it;
    reconciled by tests)."""
    return f"(root) NOPASSWD: {' '.join(apt_argv(pkg))}"


def _runas_may_be_root(runas: str) -> bool:
    """The runas user part may include root: root itself, or anything that is not a plain lowercase user name
    (ALL / %group / #uid / alias); only an explicitly named other user does not. Over-counting only makes it stricter."""
    users = [u.strip() for u in runas.split(":")[0].split(",")]
    return any(u == "root" or not _PLAIN_USER.fullmatch(u) for u in users)


def _canon(path: str) -> str:
    """sudo runs canon_path before comparing directories (resolves symlinks; server is usrmerge, /bin -> /usr/bin).
    _granted runs on server itself, same filesystem."""
    return os.path.realpath(path)


def _bare(cmd: str) -> str:
    c = cmd.strip()
    while m := _PREFIX_RE.match(c):
        c = c[m.end():].lstrip()
    return c


def _shape(cmd: str) -> str:
    """Shape of one command chunk: empty (digest only, command in the next chunk) / all / regex / pseudo / dir / file /
    odd (not understood).
    odd: contains `\\` (cannot tell whether `\\,` is an escaped comma or a trailing backslash + split), a bare `:` / `=`
    (sudo escapes `: , = #` with `\\` when printing non-regex commands, so a bare one means misparsing, e.g. a `CWD=`
    value with spaces), or anything else not starting with /. odd is checked before pseudo so that
    `sudoedit ...\\, /usr/bin/apt-get` is not missed."""
    c = _bare(cmd)
    if not c:
        return "empty"
    if c == "ALL":
        return "all"
    if c[0] == "^":
        return "regex"
    if c[0] != "/" and c.split(" ", 1)[0] not in _PSEUDO or re.search(r"[\\:=]", c):
        return "odd"
    if c.split(" ", 1)[0] in _PSEUDO:
        return "pseudo"
    return "dir" if c.split(" ", 1)[0].endswith("/") else "file"


def _unsure(cmd: str) -> bool:
    """The rest of this line can no longer be read reliably: an odd shape, or a regex (`^`; regexes are printed raw and
    their commas split them into command-like fragments)."""
    return _shape(cmd) == "odd" or "^" in cmd


def _cmd_may_match(cmd: str, argv: list[str]) -> bool:
    """A sudoers command may match argv; over-count (over-counting only makes it stricter). Follows sudo 1.9.15
    match_command.c:
    - ALL, regex (command or args starting with ^, 1.9.10+), odd shapes -> match; pseudo-commands sudoedit / list and
      digest-only empty chunks -> no match;
    - directory (ends with / = any command directly in it, args ignored; neither build variant includes
      subdirectories): rule dir = argv's dir, compared raw or after canon_path (usrmerge: /bin/ is /usr/bin/);
      wildcards -> match;
    - file: sudo compares the basename first, then the resolved parent dir and inode (/bin/apt-get is the same file on
      usrmerge) -- here only the basename is compared; no args = any, `""` = none allowed; brackets (C fnmatch supports
      `[^...]` negation, Python does not) -> match, otherwise fnmatch."""
    kind, c = _shape(cmd), _bare(cmd)
    if kind in ("empty", "pseudo"):
        return False
    if kind in ("all", "regex", "odd"):
        return True
    path, _, args = c.partition(" ")
    if kind == "dir":
        here = os.path.dirname(argv[0])
        return bool(_META.search(path)) or (path.rstrip("/") or "/") == here or _canon(path) == _canon(here)
    base, args = path.rsplit("/", 1)[1], args.strip()
    if "[" not in base and not fnmatch.fnmatchcase(os.path.basename(argv[0]), base):
        return False
    return not args or args[0] == "^" or "[" in args or fnmatch.fnmatchcase(" ".join(argv[1:]), args)


def _granted(ctx, pkg: str) -> str:
    """Grant read-back -> "" (effective) or the reason it is not. Later sudoers entries override earlier ones: the
    **last** entry in the full `sudo -n -l` listing that may match this command must be exactly runas root, no options
    (CWD= etc.), tags exactly NOPASSWD (extra tags like SETENV widen the approved grant: with env_reset off APT_CONFIG
    could be injected), and the command verbatim = apt_argv (a digest also disqualifies it). alex's `(ALL : ALL) ALL`
    comes first (sudoers.d is included at the end of the main file); if it came later it would override to
    password-required; later dir / regex / same-name path rules likewise (`_cmd_may_match`).
    ⛔ Do not use `sudo -l <command>`: alex has (ALL : ALL) ALL, so it prints any command with rc 0 and cannot tell
    whether it is passwordless (verified: curl / true both print).
    When stdout is a pipe sudo does not wrap to terminal width (display.c: FIFO stdout -> cols = 0), so one grant is one line.
    Only call when SUDOERS_FILE exists: with no NOPASSWD entry at all, `sudo -n -l` itself needs a password (and leaves
    a failure in auth.log)."""
    rc, out, err = ctx.run(["sudo", "-n", "-l"], timeout=30)
    if rc != 0:
        return f"sudo -n -l unreadable (rc={rc}): {(err or out or '').strip()[:160]}"
    argv, want = apt_argv(pkg), " ".join(apt_argv(pkg))
    last = None
    for runas, rest in _ENTRY_RE.findall(out or ""):
        runas, tags, opts, unsure = runas.strip(), frozenset(), {}, False
        for chunk in rest.split(","):
            m = _CHUNK_RE.match(chunk)
            if m.group(1) is not None:
                runas = m.group(1).strip()
            new = _OPT_RE.findall(m.group(2))
            opts.update(new)
            for t in re.findall(r"[A-Z_]+", m.group(3)):          # NOPASSWD replaces PASSWD and vice versa; other tags accumulate
                tags = (tags - {t[2:] if t.startswith("NO") else f"NO{t}"}) | {t}
            cmd = m.group(4).strip()
            if unsure:                                            # an unreadable chunk earlier: inherited runas / options / tags are untrusted
                runas, opts["?"] = "?", "unparsed"
            loose = any(k not in _FIXED_OPTS for k, _ in new)     # option value may contain spaces: command start unclear, chunk may match
            unsure = unsure or loose or _unsure(cmd)
            if _runas_may_be_root(runas) and (loose or _cmd_may_match(cmd, argv)):
                last = (runas, "".join(f"{k}={v} " for k, v in sorted(opts.items())), tags, cmd)
    if last == ("root", "", frozenset({"NOPASSWD"}), want):
        return ""
    seen = (f"last entry matching this command is \"({last[0]}) {last[1]}"
            f"{''.join(t + ': ' for t in sorted(last[2]))}{last[3]}\""
            if last else "no matching entry")
    return f"no effective \"{grant_line(pkg)}\" in the listing ({seen})"


def sudoers_text() -> str:
    # ASCII-only comments (sudoers is parsed as bytes; `#` followed by a digit is read as a uid, here `#` is followed by a space)
    lines = ["# Gideon hosts.pkg_upgrade: passwordless ONLY for upgrading these installed packages; "
             "args must match exactly; any change needs Alex's approval",
             *(f"{SUDO_USER} ALL=(root) NOPASSWD: {' '.join(apt_argv(p))}" for p in APT_PACKAGES)]
    return "\n".join(lines) + "\n"


WHERE = {"rusty": "a GUI terminal on rusty", "server": "a terminal on server (sudo)"}


def needs_human(text: str, *, hang: bool = False, machine: str = "rusty", pid=None, started: str = "", pkg: str = "") -> str:
    """-> "needs a human ..." (really needs one) or "" (does not: report the failure as-is, do not send the owner to a
    GUI terminal). hang is decided only by the node script from this brew's process tree (`brew_upgrade.tree_hang`);
    pid / started (rusty local time) / pkg = this brew run, so the human can confirm the pid was not reused."""
    if hang:
        p = pid or "<brew pid>"
        return (f"{HUMAN} (brew likely hung): at timeout, this brew's sandboxed extraction child (sandbox_operation.rb) "
                f"had been alive >= 5 minutes -- first check with ps -o lstart=,command= -p {p} that it is still this "
                f"run: start time ≈ {started or 'receipt time'}, command Homebrew/brew.rb upgrade … {pkg or '<pkg>'} "
                f"(PIDs get reused; if it does not match, do not kill), and the log has stopped growing; "
                f"then killtree {p} on rusty and ask Alex to run the same brew upgrade in a GUI terminal on rusty")
    for kind, rx in HUMAN_SIGNS:
        m = rx.search(text or "")
        if m:
            return (f"{HUMAN} ({kind}): error \"{m.group(0)[:160]}\" -- ask Alex to run the same upgrade command in "
                    f"{WHERE.get(machine, machine)}")
    return ""


def dev_harness_owned(name: str, cfg: dict | None = None) -> bool:
    """node / node@N / pm2 (same rule as swscan): the pm2 daemon is shared; while dev-harness is awake only its pm2-node-migrate upgrades it.
    Once dev-harness is dormant nobody takes it -> no longer its own, rated / in-use as an ordinary package. Same dormancy rule as swscan (including retire_after expiry:
    if dev-harness stops later, move that date back; the manual switch / pinned variable count too); here a real upgrade is about to happen, the drill switch doesn't count (real=True).
    swscan.toml unreadable / wrong field types = treated as awake. cfg not given = read now."""
    if name.split("@")[0] not in DEV_HARNESS_OWNED:
        return False
    try:
        return not devharnesscut.is_dormant(load_config(SWSCAN) if cfg is None else cfg, real=True)
    except Exception:            # only deciding ownership, nothing done yet: if unsure treat as its own (refuse before acting, ⛔ not leaked into unknown)
        return True


def _check_owned(pkg: str, cfg: dict | None = None) -> None:
    if dev_harness_owned(pkg, cfg):
        raise BeforeEffectError(f"{pkg} is not upgraded here: {HANDOFF_DETAIL}; hand the upgrade task back to dev-harness per its note")


def _recheck_owned(names) -> list[str]:
    """plan takes minutes: afterwards re-check ownership of the packages that would be touched (target + deps; config read once). -> dev-harness marker paths rusty must
    re-check itself before starting brew (server and rusty each read their own, brain-sync has a lag); config switch / retire_after already dormant = markers don't count, []."""
    if not (owned := [n for n in names if n.split("@")[0] in DEV_HARNESS_OWNED]):
        return []
    try:
        cfg = load_config(SWSCAN)
        for name in owned:
            _check_owned(name, cfg)
        ac = cfg.get("devharness") or {}
        if devharnesscut.is_dormant({**cfg, "devharness": {**ac, "marker_files": []}}, real=True, env={}):
            return []
        return [str(p) for p in ac.get("marker_files") or ()]
    except BeforeEffectError:
        raise
    except Exception as e:       # nothing done yet: unreadable = don't upgrade this time
        raise BeforeEffectError(f"can't tell whether {', '.join(owned)} belongs to dev-harness (swscan.toml: {e}), not upgraded this time") from e


def _owner(ctx) -> None:
    if ctx.actor != OWNER:
        raise BeforeEffectError("only Alex may upgrade software on hosts")


def _busy_groups(path: Path = SWSCAN) -> list[dict]:
    """All in-use check groups from config/swscan.toml `[[brew.busy]]` (colima / docker / tmux ..., same list as swscan
    auto-upgrades); on rusty the groups to run are picked by "target + outdated dependencies upgraded along" (a busy
    dependency would be upgraded along just the same)."""
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise BeforeEffectError(f"in-use check registry unreadable ({path.name}): {e}") from e
    return [{"pkgs": list(g.get("pkgs", [])), "cmd": list(g.get("cmd", [])), "why": g.get("why", "")}
            for g in cfg.get("brew", {}).get("busy", [])]


def _busy_why(busy: list[dict]) -> str:
    """Same rule as swscan_brew._busy: rc=1 / rc=0 with no output = confirmed idle; rc=0 with output = in use; any other
    rc = cannot confirm, treated as in use."""
    for b in busy:
        rc, out = b.get("rc"), str(b.get("out") or "").strip()
        if rc == 1 or (rc == 0 and not out):
            continue
        who = ", ".join(b.get("pkgs") or [])
        return (f"{who}: {b.get('why') or 'in use'}" if rc == 0
                else f"{who}: cannot confirm whether in use ({' '.join(b.get('cmd') or [])[-40:]} rc={rc})")
    return ""


def _top(versions: list[str]) -> str:
    return max(versions, key=bkey) if versions else ""


def _active(inst: dict) -> str:
    """Version in use: for a formula, the keg the opt link points to (`brew list --versions` also lists unlinked kegs);
    unreadable -> fall back to the highest."""
    return str(inst.get("active") or "") or _top(inst.get("versions") or [])


def _check_major(before: str, to: str, allow_major: bool, major) -> None:
    if not allow_major and major(before) != major(to):
        raise BeforeEffectError(f"{before} → {to} crosses a major version: retry with allow_major=true once Alex approves "
                                f"(minor versions are automatic, majors need approval)")


# ---------------- unknown-result hold (same rule as swscan_global's held) ----------------

#: Fields of one hold entry, all strings: baseline = version read back after that run ("" = not read yet; next call
#: adopts whatever is installed then); to = version that run was upgrading to (for humans); via = which package it was
#: a dependency of / touched unplanned by ("" = this package itself); inflight = "y": that upgrade may still be running
#: in the background (process gone after acting / brew timeout / apt killed by run_cmd timeout 124), so the first
#: version change seen afterwards is attributed to it (⛔ not counted as human-handled, becomes the new baseline);
#: only a further change releases the hold.
HELD_FIELDS = ("baseline", "to", "request_id", "at", "via", "inflight")


def held_file() -> Path:
    """{"host|pkg": {HELD_FIELDS}}. Code releases an entry only on seeing a human handled it (version changed); if the
    owner has checked and wants to upgrade again with the version unchanged, he runs `release_held`
    (docs/design/host-upgrade-held.md)."""
    return state_root() / "hostupgrade" / "held.json"


@contextmanager
def _held_txn():
    """Read-modify-write under a lock (separate from the executor's capability lock; the owner's manual release_held
    takes it too): yields the table read, writes back on exit."""
    p = held_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p.parent / "held.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        held = _load_held()
        before = json.dumps(held, sort_keys=True)
        yield held
        if json.dumps(held, sort_keys=True) != before:
            _save_held(held)


def release_held(machine: str, pkg: str) -> dict | None:
    """⛔ Only for the owner after checking (sessions must not call it): remove one hold, return the removed entry (None if absent)."""
    with _held_txn() as held:
        return held.pop(_hkey(machine, pkg), None)


def _hkey(machine: str, pkg: str) -> str:
    return f"{machine}|{pkg}"


BREW_UPDATE = "@brew-update"      # "package name" of the whole-host hold (fails PKG_RE, never collides): plan's brew update unknown / changed installed packages
RELEASE_UPDATE = ("bin/gideon-python -c 'from gideon.connectors.hostupgrade import release_held as r; "
                  f"print(r(\"rusty\", \"{BREW_UPDATE}\"))'")


def _hold_brew_update(ctx, why: str) -> str:
    """plan's brew update had an unknown result / changed installed packages: we do not know what changed, so all brew
    upgrades on rusty are held until the owner checks; only his release_held lifts it (no "version changed -> auto
    release"). Written right here in the handler (⛔ do not wait for verify: a read-back exception would skip it).
    Write failure -> returns a note (caller still records unknown)."""
    now = getattr(ctx, "now", None)
    at = (now() if now else datetime.now(timezone.utc)).isoformat(timespec="seconds")
    try:
        with _held_txn() as held:
            held[_hkey("rusty", BREW_UPDATE)] = {"baseline": "", "to": "", "request_id": getattr(ctx, "request_id", "") or "",
                                                 "at": at, "via": "", "inflight": "", "why": why[:300]}
        return ""
    except (OSError, ValueError) as e:
        return f" (whole-host hold could not be written: {held_file()}: {e})"


def _load_held() -> dict:
    """Unreadable / malformed (including non-string fields) -> ValueError / OSError (callers fail closed: if the hold
    cannot be judged, do not act)."""
    p = held_file()
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict) or not all(
            isinstance(v, dict) and all(isinstance(v.get(f, ""), str) for f in HELD_FIELDS) for v in data.values()):
        raise ValueError(f"{p} is malformed")
    return data


def _save_held(held: dict) -> None:
    """Atomic replace + fsync (file and directory): a hold must survive a server power loss after the remote upgrade was sent."""
    p = held_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(held, ensure_ascii=False, indent=1))
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(p)
    fd = os.open(p.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _held_or_fail(what: str) -> dict:
    try:
        return _load_held()
    except (OSError, ValueError) as e:
        raise BeforeEffectError(f"unknown-result hold record unreadable ({held_file()}: {e}); cannot tell whether "
                                f"{what} may be upgraded, not upgraded") from e


def _last(h: dict) -> str:
    via = f"upgraded along as a dependency of {h['via']}, " if h.get("via") else ""
    return f"last upgrade ({via}{h.get('request_id') or '?'}, {h.get('at') or '?'}) has an unknown result"


def _look(machine: str) -> str:
    return (f"Alex must check manually: that receipt (bin/gideon receipts) and log, read-only read-back "
            f"{READBACK_HINT['brew' if machine == 'rusty' else 'apt']}; released automatically only once a human "
            f"has handled it (version changed)")


def _check_held(params: dict, ctx) -> None:
    """Runs before plan / dpkg (rusty's plan does brew update): if this host + package has an open unknown result ->
    read the version read-only: still the baseline = refuse; changed but that upgrade may still be running (inflight) =
    attribute it to that run, record new baseline, clear inflight, still refuse; changed and not inflight = a human
    handled it, release and proceed. Hold record unreadable / installed version unreadable / write failure = cannot
    judge, do not act."""
    machine, pkg = params["machine"], str(params["package"]).strip()
    key = _hkey(machine, pkg)
    table = _held_or_fail(pkg)
    if machine == "rusty" and (u := table.get(_hkey("rusty", BREW_UPDATE))) is not None:
        raise BeforeEffectError(f"{HUMAN} (last plan's brew update had an unknown result / changed installed packages): "
                                f"{str(u.get('why') or '')[:200]} ({u.get('request_id') or '?'}, {u.get('at') or '?'}) "
                                f"-- all brew upgrades on rusty are held, ⛔ no more upgrades (not with a new request_id, "
                                f"not for another package); Alex must check installed packages, then release on "
                                f"server: {RELEASE_UPDATE}")
    h = table.get(key)
    if h is None:
        return
    try:                           # remote read-back outside the lock (up to 90 s); decide under the lock on the latest record
        cur, err = _readback(params, ctx), "empty read-back"
    except BeforeEffectError as e:
        cur, err = "", str(e)
    if not cur:
        raise BeforeEffectError(f"{HUMAN} (last result unknown): {pkg} on {machine}: {_last(h)}; cannot read the "
                                f"installed version now ({err[:160]}), cannot tell whether it was handled, not "
                                f"upgraded; {_look(machine)}")
    why = ""
    try:
        with _held_txn() as held:
            h = held.get(key)
            if h is None:          # released by the owner's release_held during the read-back
                return
            base = h.get("baseline") or ""
            if not base:           # that run's read-back failed: adopt current as baseline, ⛔ never treat that run's change as human-handled
                h["baseline"], why = cur, f"installed {cur} (that run had no read-back; adopting the current one as baseline)"
            elif cur == base:
                why = f"installed {cur} is still the version read back after that run"
            elif h.get("inflight"):
                h.update(baseline=cur, inflight="")
                why = (f"installed {cur} differs from {base} read back after that run, but that upgrade may still have "
                       f"been running in the background (timeout / interrupted process); this change is attributed to "
                       f"it, ⛔ not counted as human-handled; {cur} is the new baseline")
            else:
                held.pop(key)      # release only on seeing a version change that cannot have come from that upgrade itself
    except (OSError, ValueError) as e:
        raise BeforeEffectError(f"unknown-result hold record not writable ({held_file()}: {e}); hold for {pkg} not "
                                f"updated, not upgraded") from e
    if why:
        raise BeforeEffectError(f"{HUMAN} (last result unknown): {pkg} on {machine}: {_last(h)}; {why} -- "
                                f"held by host + package, ⛔ no more upgrades (not even with a new request_id); "
                                f"{_look(machine)}")


def _check_deps_held(machine: str, pkg: str, deps) -> None:
    """A dependency that would be upgraded / newly installed along is held = do not upgrade (brew upgrade would retry
    that unknown side effect); the hold on a dependency is only judged for release when it is called on its own."""
    held = _held_or_fail(pkg)
    if bad := [f"{d} ({_last(held[_hkey(machine, d)])})" for d in sorted(deps) if _hkey(machine, d) in held]:
        raise BeforeEffectError(f"{HUMAN} (last result unknown): upgrading {pkg} would also touch {', '.join(bad)}, "
                                f"held by host + package, not upgraded; {_look(machine)}")


def _arm(machine: str, todo: dict, ctx, pkg: str) -> None:
    """Persist holds {pkg: version to upgrade to} before acting (target + dependencies upgraded / newly installed along,
    empty baseline, inflight): if the process is killed after acting / the handler raises / verify's read-back raises,
    the next call is still blocked. Write failure = do not act."""
    now = getattr(ctx, "now", None)
    at = (now() if now else datetime.now(timezone.utc)).isoformat(timespec="seconds")
    rid = getattr(ctx, "request_id", "") or ""
    try:
        with _held_txn() as held:
            for p, to in todo.items():
                held[_hkey(machine, p)] = {"baseline": "", "to": str(to or ""), "request_id": rid, "at": at,
                                           "via": "" if p == pkg else pkg, "inflight": "y"}
    except (OSError, ValueError) as e:
        raise BeforeEffectError(f"unknown-result hold record not writable ({held_file()}: {e}), not upgraded") from e


def _disarm(machine: str, pkgs) -> None:
    with _held_txn() as held:
        for p in pkgs:
            held.pop(_hkey(machine, p), None)


def _finished(machine: str, pkgs) -> None:
    """The command finished (rc known, no timeout): clear inflight, later version changes cannot come from it. If this
    cannot be recorded, leave it (block once more rather than once less)."""
    try:
        with _held_txn() as held:
            for p in pkgs:
                if _hkey(machine, p) in held:
                    held[_hkey(machine, p)]["inflight"] = ""
    except (OSError, ValueError):
        pass


def _not_done(machine: str, pkgs, e: BeforeEffectError) -> BeforeEffectError:
    """Confirmed nothing was done after arming (node's fresh read changed / ssh never connected / sudo refused on the
    spot / dpkg lock unavailable): remove the holds; if that fails, leave them (block once more rather than once less)."""
    try:
        _disarm(machine, pkgs)
    except (OSError, ValueError):
        pass
    return e


def _settle(params: dict, result: dict, ok: bool, now: str, ctx) -> None:
    """verify wrap-up (only when we acted): confirmed -> remove holds (target + dependencies upgraded / newly installed
    along); not confirmed -> target baseline = this read-back (empty read-back stays "", next call adopts what is
    installed then), others (dependencies, apt's unplanned extras) keep an empty baseline (they were not read).
    Command finished (rc known) -> clear inflight; brew timeout / apt killed by run_cmd timeout (124 kills sudo, apt may
    still run) -> keep it."""
    machine, pkg = params["machine"], str(params["package"]).strip()
    others = {d: (v[1] if isinstance(v, (list, tuple)) and len(v) > 1 else "") for d, v in (result.get("deps") or {}).items()}
    others.update({str(d): "" for d in [*(result.get("new_deps") or []), *(result.get("extra") or [])] if d not in others})
    if ok:
        _disarm(machine, [pkg, *others])
        return
    inflight = "y" if result.get("action") == "timeout" or (result.get("manager") == "apt" and result.get("rc") == 124) else ""
    rid = getattr(ctx, "request_id", "") or ""
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with _held_txn() as held:
        for p, to in {pkg: result.get("to") or "", **others}.items():
            key = _hkey(machine, p)
            h = held.get(key) or {"baseline": "", "to": str(to or ""), "request_id": rid, "at": at,
                                  "via": "" if p == pkg else pkg}
            held[key] = {**h, "baseline": now if p == pkg else h.get("baseline", ""), "inflight": inflight}


# ---------------- rusty: brew ----------------

def _dep_in_use(e: dict) -> list[str]:
    """Version(s) in use of a dependency to be upgraded along: node read the opt link (and it is an installed keg) ->
    just that one; unreadable (cask / broken link / misread) -> all installed (each must pass severity). ⛔ Do not take
    the highest: outdated's installed_versions includes unlinked kegs; with 1.x in use, 2.0 kept and formula 2.1, brew
    installs 2.1 and links it = the in-use version crosses a major."""
    vs = [str(v) for v in e.get("installed_versions") or []]
    act = str(e.get("active") or "")
    return [act] if act and act in vs else vs


def _dep_problems(deps: dict) -> list[str]:
    """Outdated dependencies `brew upgrade` would pull along that must not ride along: pinned, in-use version crosses a
    major, formula older than installed (would be swapped for an older version). allow_major covers only the target,
    ⛔ never dependencies."""
    bad = []
    for d, e in sorted(deps.items()):
        use, new = _dep_in_use(e), str(e.get("current_version") or "")
        top = _top(e.get("installed_versions") or [])
        if dev_harness_owned(d):
            bad.append(f"{d} is upgraded by dev-harness")
        elif e.get("pinned"):
            bad.append(f"{d} is pinned")
        elif not use or not new or any(bmajor(v) != bmajor(new) for v in use):
            now = ("?" if not use else f"in use {use[0]}" if e.get("active") == use[0] else use[0] if len(use) == 1
                   else f"active version unreadable (installed: {', '.join(use)})")
            bad.append(f"{d} {now} → {new or '?'} crosses a major version")
        elif bkey(new) < bkey(top):
            bad.append(f"{d} formula {new} is older than installed {top}")
    return bad


def _check_source(plan: dict, pkg: str) -> None:
    """`brew deps` excludes build dependencies by default; if a formula to be touched needs a source build, unchecked
    build dependencies get installed / upgraded along -> hand to the owner. The node script always returns source;
    missing / unreadable (source_error) = cannot judge, ⛔ never assume a bottle."""
    src, err = plan.get("source"), str(plan.get("source_error") or "")
    if not isinstance(src, list) or err:
        raise BeforeEffectError(f"cannot confirm whether it would build from source "
                                f"({err[:200] or 'plan has no bottle check result'}), not upgraded; retry with a new request_id")
    if src:
        raise BeforeEffectError(
            f"{HUMAN} (rusty source build): brew upgrade {pkg} would build {', '.join(str(x) for x in src)} from source "
            f"(no applicable bottle, or installed with options / not from a bottle), which would install / upgrade build "
            f"dependencies that skipped the ownership / in-use / severity checks and may far exceed the unattended time "
            f"budget; not upgraded; to upgrade, Alex runs brew upgrade {pkg} in a terminal on rusty himself")


def _ssh(ctx, machine: str) -> str:
    m = ctx.registry.machine(machine)
    if m is None or not m.ssh:
        raise BeforeEffectError(f"machine registry has no ssh route for {machine}")
    return m.ssh


def _brew_upgrade(ctx, pkg: str, target: str, allow_major: bool) -> dict:
    ssh = _ssh(ctx, "rusty")
    # plan runs brew update: call it as side-effecting (disconnect / timeout / unexpected script error after connecting =
    # unknown); errors the node script detects itself (before update, or after update with the inventory verified
    # unchanged) come back as plan_error = installed packages confirmed untouched -> failed
    try:
        plan = run_node_script(ctx, ssh, SCRIPT, {"op": "plan", "pkg": pkg, "busy": _busy_groups()},
                               timeout=PLAN_TIMEOUT, side_effect=True)
    except RemoteOutcomeUnknown as e:              # unknown whether / what brew update changed: whole-host hold, then report unknown
        _hold_brew_update(ctx, f"plan result unknown: {str(e)[:200]}")
        raise
    if plan.get("plan_error"):
        raise BeforeEffectError(f"{SCRIPT}: {plan['plan_error']}")
    if not plan.get("kind"):
        raise BeforeEffectError(f"{pkg} is not installed on rusty (only installed packages are upgraded, never installed new)")
    before = _active(plan)
    base = {"machine": "rusty", "manager": "brew", "package": pkg, "kind": plan["kind"], "before": before,
            "target": target}
    if plan.get("running"):      # swscan / another session / an unfinished brew from a previous timeout (version may be written, wrap-up not done): checked before "already"
        raise BeforeEffectError(f"another brew is running on rusty ({plan['running'][0][:120]}), not upgraded; "
                                f"retry with a new request_id after it finishes")
    if changed := str(plan.get("update_changed") or ""):   # plan's brew update changed installed packages: not upgraded, but the host changed -> unknown, to a human
        miss = _hold_brew_update(ctx, f"brew update changed installed packages: {changed[:240]}")
        return {**base, "action": "update_changed", "to": "", "changed": changed[:600],
                "touched": sorted(str(x) for x in plan.get("update_touched") or []),
                "needs_human": (f"{HUMAN} (rusty brew update changed installed packages): {changed[:300]} -- not "
                                f"upgraded; all brew upgrades on rusty are now held (whole-host hold){miss}; Alex must "
                                f"check (most likely a Homebrew rename / migration), then release on server: "
                                f"{RELEASE_UPDATE}")}
    if target and bkey(before) >= bkey(target):
        return {**base, "action": "already", "to": before}
    out = plan.get("outdated")
    to = str((out or {}).get("current_version") or "")
    if not out or bkey(to) <= bkey(before):          # not outdated; or formula older than installed (openssl@3 3.6.4 vs 3.5.9)
        if target:
            raise BeforeEffectError(f"brew formula is not yet at target {target} (rusty has {before}, already the newest "
                                    f"formula): wait for the upstream formula to update")
        return {**base, "action": "already", "to": before}
    if out.get("pinned"):
        raise BeforeEffectError(f"{pkg} is pinned by brew on rusty, not upgraded (brew unpin first; ask Alex)")
    if target and bkey(to) < bkey(target):
        raise BeforeEffectError(f"newest brew formula is {to}, not yet at target {target}: wait for the upstream formula to update")
    _check_major(before, to, allow_major, bmajor)
    deps = plan.get("deps") or {}
    new_deps = [str(d) for d in plan.get("new_deps") or []]
    if owned := [d for d in new_deps if dev_harness_owned(d)]:
        raise BeforeEffectError(f"brew upgrade {pkg} would also newly install {', '.join(owned)} (upgraded by "
                                f"dev-harness), not upgraded; ask Alex")
    if bad := _dep_problems(deps):
        raise BeforeEffectError(f"brew upgrade {pkg} would upgrade outdated dependencies along, including: "
                                f"{'; '.join(bad)}; not upgraded (handle the dependencies separately first; ask Alex)")
    if why := _busy_why(plan.get("busy") or []):
        raise BeforeEffectError(f"in use ({why}), not upgraded; retry with a new request_id when idle")
    expect = {pkg: to, **{d: str(e.get("current_version") or "") for d, e in deps.items()}}
    kegs = {d: {"active": str(e.get("active") or ""), "installed": [str(v) for v in e.get("installed_versions") or []]}
            for d, e in deps.items()}            # basis for severity (_dep_in_use): apply's fresh read must match, else no action
    markers = _recheck_owned([pkg, *deps, *new_deps])   # before handing over to a human run (source build)
    _check_deps_held("rusty", pkg, [*deps, *new_deps])
    _check_source(plan, pkg)                         # after the other refusals: when handing to a human, other blockers are already cleared
    busy = _busy_groups()
    _arm("rusty", {**{d: "" for d in new_deps}, **expect}, ctx, pkg)
    try:
        res = run_node_script(ctx, ssh, SCRIPT, {"op": "apply", "pkg": pkg, "cask": plan["kind"] == "cask",
                                                "timeout": TIMEOUT, "expect": expect, "expect_new": new_deps,
                                                "expect_kegs": kegs, "busy": busy,
                                                **({"dev_harness_markers": markers} if markers else {})},
                              timeout=TIMEOUT + APPLY_SLACK, side_effect=True)
    except BeforeEffectError as e:                   # ssh never connected
        raise _not_done("rusty", [*expect, *new_deps], e)
    if res.get("changed"):                           # formula changed on fresh read / another brew started: node did not run upgrade
        raise _not_done("rusty", [*expect, *new_deps], BeforeEffectError(
            f"changed between plan and apply ({res['changed']}), not upgraded; retry with a new request_id to re-plan"))
    if not res.get("timed_out"):                     # brew finished (rc known)
        _finished("rusty", [*expect, *new_deps])
    tail = str(res.get("log_tail") or "")
    return {**base, "action": "timeout" if res.get("timed_out") else "upgraded", "to": to, "rc": res.get("rc"),
            "deps": {d: [_top(_dep_in_use(e)), e.get("current_version")] for d, e in deps.items()},
            "new_deps": new_deps, "after": _active(res.get("after") or {}), "log_tail": tail[-1500:],
            "running": res.get("running") or [], "log": res.get("log") or "", "pid": res.get("pid"),
            "needs_human": needs_human(tail, hang=bool(res.get("hang")), pid=res.get("pid"),
                                       started=str(res.get("started") or ""), pkg=pkg)}


# ---------------- server: apt ----------------

def _dpkg_version(ctx, pkg: str) -> str:
    rc, out, _ = ctx.run(["dpkg-query", "-W", "-f=${db:Status-Abbrev}|${Version}", pkg], timeout=30)
    st, _, ver = (out or "").strip().partition("|")
    return ver.strip() if rc == 0 and st.startswith("ii") else ""


def _dpkg_ge(ctx, a: str, b: str) -> bool:
    rc, _, err = ctx.run(["dpkg", "--compare-versions", a, "ge", b], timeout=30)
    if rc not in (0, 1):
        raise BeforeEffectError(f"dpkg cannot compare versions {a} / {b}: {err.strip()[:200]}")
    return rc == 0


def deb_major(v: str) -> int | None:
    m = re.match(r"^(?:\d+:)?(\d+)", v or "")
    return int(m.group(1)) if m else None


#: apt-get output of a real run: which packages were touched (the package lists may be refreshed after the
#: simulation; what was actually touched is taken from this)
_APT_TOUCH_RE = re.compile(r"^(?:Unpacking|Removing|Purging|Setting up) (\S+)", re.M)
#: dpkg triggers (man-db etc., run as root): not listed by `apt-get -s`, part of this command itself (the one sudoers
#: allows); listed in the receipt as-is, not counted as unplanned
_APT_TRIGGER_RE = re.compile(r"^Processing triggers for (\S+)", re.M)
#: Conf counts too: if other packages are pending configuration, apt runs their maintainer scripts (as root) along,
#: which is also outside the whitelist
_SIM_RE = re.compile(r"^(Inst|Remv|Purg|Conf)\s+(\S+)(?:\s+\[[^\]]*\])?(?:\s+\((\S+))?", re.M)


def _apt_simulate(ctx, pkg: str, cand: str, manual: str) -> None:
    """`apt-get -s` (simulation only, no root): which other packages this upgrade would touch. Installing / upgrading /
    removing / configuring anything besides the target = outside the whitelist, to a human; target version to install
    != the candidate just read = package lists are changing, do nothing this time. The lists may still be refreshed
    while apt-get runs (verbatim sudoers matching cannot pin the version); that window is covered by verify's read-back
    (crossing a major = unknown)."""
    rc, out, err = ctx.run(["apt-get", "-s", "install", "--only-upgrade", pkg], timeout=120)
    if rc != 0:
        raise BeforeEffectError(f"apt-get simulation failed (rc={rc}): {(err or out).strip()[-200:]}")
    acts = _SIM_RE.findall(out or "")
    others = sorted({f"{a} {n}" for a, n, _ in acts if n.split(":")[0] != pkg})
    if others:
        raise BeforeEffectError(f"{HUMAN} (server sudo): upgrading {pkg} would also touch {', '.join(others)}, outside "
                                f"the passwordless whitelist; {manual}")
    mine = [v for a, n, v in acts if a == "Inst" and n.split(":")[0] == pkg]
    if mine != [cand]:
        raise BeforeEffectError(f"apt simulation would install {pkg} {mine or 'nothing'}, which does not match candidate "
                                f"{cand}: package lists are changing, not upgraded; retry later with a new request_id")


def _apt_upgrade(ctx, pkg: str, target: str, allow_major: bool, exists=None) -> dict:
    before = _dpkg_version(ctx, pkg)
    if not before:
        raise BeforeEffectError(f"{pkg} is not installed on server (dpkg has nothing; only installed packages are "
                                f"upgraded, never installed new)")
    base = {"machine": "server", "manager": "apt", "package": pkg, "before": before, "target": target}
    if target and _dpkg_ge(ctx, before, target):
        return {**base, "action": "already", "to": before}
    rc, out, err = ctx.run(["apt-cache", "policy", pkg], timeout=60)
    m = re.search(r"Candidate:\s*(\S+)", out or "") if rc == 0 else None
    cand = m.group(1) if m and m.group(1) != "(none)" else ""
    if not cand:
        raise BeforeEffectError(f"apt-cache cannot read the candidate version of {pkg} (rc={rc}): {(err or out).strip()[:200]}")
    if cand == before or _dpkg_ge(ctx, before, cand):
        if target:
            raise BeforeEffectError(f"apt candidate {cand} is not yet at target {target}: wait for apt-daily to refresh "
                                    f"the package lists (refreshing needs root)")
        return {**base, "action": "already", "to": before}
    if target and not _dpkg_ge(ctx, cand, target):
        raise BeforeEffectError(f"apt candidate {cand} is not yet at target {target}: wait for apt-daily to refresh the package lists")
    _check_major(before, cand, allow_major, deb_major)
    manual = f"ask Alex to run on server: sudo {' '.join(apt_argv(pkg))}"
    _apt_simulate(ctx, pkg, cand, manual)
    if pkg not in APT_PACKAGES:
        raise BeforeEffectError(f"{HUMAN} (server sudo): {pkg} is not in the passwordless-upgrade whitelist "
                                f"{list(APT_PACKAGES)}; {manual}")
    if not (exists or os.path.exists)(SUDOERS_FILE):     # looked up at call time so tests can replace it
        raise BeforeEffectError(f"{HUMAN} (server sudo): Gideon has no passwordless-upgrade grant yet ({SUDOERS_FILE} "
                                f"missing; one-time setup in docs/design/host-upgrade-apt.md); {manual}")
    why = _granted(ctx, pkg)                              # file present != entry matches (package added without reinstall, file edited)
    if why:
        raise BeforeEffectError(f"{HUMAN} (server sudo): {SUDOERS_FILE} exists but the passwordless entry is not "
                                f"effective ({why}; if the whitelist changed, reinstall per "
                                f"docs/design/host-upgrade-apt.md); {manual}")
    _arm("server", {pkg: cand}, ctx, pkg)
    rc, out, err = ctx.run(["sudo", "-n", *apt_argv(pkg)], timeout=TIMEOUT)
    text = f"{out or ''}\n{err or ''}"
    if rc != 124:                                             # 124 = run_cmd timeout killed sudo, apt may still be running
        _finished("server", [pkg])
    # sudo refused on the spot = apt never ran: apt-get prints "Reading package lists..." to stdout immediately, so stdout
    # must be empty; with output, sudo text in stderr may come from an already-running maintainer script -> read-back
    if rc != 0 and not (out or "").strip() and _SUDO_REFUSED.search(err or ""):
        raise _not_done("server", [pkg], BeforeEffectError(
            f"{HUMAN} (server sudo): sudo refused passwordless run ({(err or '').strip()[:160]}); {manual}"))
    touched = {n.split(":")[0] for n in _APT_TOUCH_RE.findall(text)}
    if rc != 0 and _DPKG_LOCK.search(text) and not touched:  # no lock and nothing touched = not installed (apt auto-update running); anything touched -> read-back
        raise _not_done("server", [pkg], BeforeEffectError(
            "dpkg lock is held (apt auto-update may be running), not upgraded; retry in a few minutes with a new request_id"))
    return {**base, "action": "upgraded", "to": cand, "rc": rc, "log_tail": text.strip()[-1500:],
            "extra": sorted(touched - {pkg}), "triggers": sorted({n.split(":")[0] for n in _APT_TRIGGER_RE.findall(text)}),
            "needs_human": needs_human(text, machine="server")}


# ---------------- capability entry points ----------------

def pkg_upgrade(params: dict, ctx, exists=None) -> dict:
    _owner(ctx)
    pkg = str(params["package"]).strip()
    if not PKG_RE.match(pkg):
        raise BeforeEffectError(f"invalid package name: {pkg[:80]!r}")
    _check_owned(pkg)
    target = str(params.get("target") or "").strip()
    allow_major = bool(params.get("allow_major"))
    if params["machine"] not in ("rusty", "server"):
        raise BeforeEffectError(f"unsupported machine {params['machine']} (only rusty / server)")
    _check_held(params, ctx)          # before "already": after an unknown result, already would report a half-done state as done
    if params["machine"] == "rusty":
        return _brew_upgrade(ctx, pkg, target, allow_major)
    return _apt_upgrade(ctx, pkg, target, allow_major, exists=exists)


READBACK_HINT = {"brew": "ssh rusty '/opt/homebrew/bin/brew list --versions <pkg>'", "apt": "dpkg-query -W <pkg>"}


def _readback(params: dict, ctx) -> str:
    pkg = str(params["package"]).strip()
    if params["machine"] == "rusty":
        r = run_node_script(ctx, _ssh(ctx, "rusty"), SCRIPT, {"op": "read", "pkg": pkg}, timeout=90)
        return _active(r.get("installed") or {})
    return _dpkg_version(ctx, pkg)


def verify_pkg_upgrade(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Success only if read-back >= target; these do not count even if the version is there: brew still running at
    timeout (wrap-up unfinished, may still fail), read-back crossed an unapproved major (package lists refreshed
    between plan and apply), plan's brew update changed installed packages (update_changed: not upgraded but the host
    changed, to a human)."""
    now = _readback(params, ctx)
    apt = result.get("manager") == "apt"
    want = result.get("target") or result.get("to") or result.get("before") or ""
    if not now or not want:
        ok = False
    elif apt:
        ok = _dpkg_ge(ctx, now, want)
    else:
        ok = bkey(now) >= bkey(want)
    major = deb_major if apt else bmajor
    before = str(result.get("before") or "")
    jumped = bool(now and before and not params.get("allow_major") and major(now) != major(before))
    still = result.get("action") == "timeout"
    stray = result.get("action") == "update_changed"           # not upgraded, but plan's brew update changed installed packages: never success
    bad_rc = ok and result.get("action") == "upgraded" and result.get("rc") not in (0, None)   # version reached, wrap-up failed
    extra = list(result.get("extra") or [])
    ok = ok and not jumped and not still and not bad_rc and not extra and not stray
    acted = result.get("action") in ("upgraded", "timeout")     # acted (already did nothing, no hold; update_changed already got a whole-host hold in the handler)
    if acted:
        _settle(params, result, ok, now, ctx)
    human = "" if ok else str(result.get("needs_human") or "")
    if ok:
        nxt = f"done: read back {now}; for an upgrade task, file the upgrade-handoff notify receipt per the backlog note, --to {now}"
    elif stray:
        nxt = f"{human}; ⛔ do not rerun, show the receipt (changed) to Alex"
    elif jumped:
        nxt = f"read back {now} crossed an unapproved major version (was {before}): unplanned, ⛔ touch nothing more, show the receipt to Alex"
    elif extra:
        nxt = f"apt also touched {', '.join(extra)} (absent from the simulation, unplanned): ⛔ touch nothing more, show the receipt to Alex"
    elif human:
        nxt = human
    elif bad_rc and not human:
        nxt = (f"read back {now} reached, but the command rc={result.get('rc')}: wrap-up may be incomplete; report "
               "log_tail to Alex as-is, ⛔ do not rerun (not even with a new request_id), ⛔ do not send him to a GUI terminal")
    elif still:
        nxt = (f"brew was still running at timeout ({(result.get('running') or ['?'])[0][:120]}), result pending: "
               f"⛔ do not rerun; in a few minutes read back read-only: {READBACK_HINT['brew']}, log {result.get('log') or '(none)'}")
    else:
        nxt = ("upgrade not confirmed, but not an error that needs human authorization: report rc / log_tail to Alex "
               "as-is, ⛔ do not rerun (not even with a new request_id), ⛔ do not send him to a GUI terminal; if still "
               f"running (timeout), read back read-only in a few minutes: {READBACK_HINT[result.get('manager', 'brew')]}")
    if acted and not ok:
        nxt += (f"; held by host + package (baseline {now or 'pending next read-back'}): further calls for the same "
                "package are refused (even with a new request_id); released only once a human has handled it (version changed)")
    return ok, {"installed": now, "want": want, "needs_human": human, "next": nxt}
