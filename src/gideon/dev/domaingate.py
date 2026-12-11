# -*- coding: utf-8 -*-
"""Domain coordination gate: the main session (agent_type not a registered expert), or a session running another
expert's domain, calling a write capability directly (`bin/gideon run`) or making non-read-only changes over SSH on a
managed host -> blocked, pointing to `bin/gideon-dev ask <expert>`.

## Why
Design decision: the owner talks to a session, but the work is done by Gideon's domain experts. Once, for a calendar
sign-up reminder, the main session (no `--agent`) almost edited the calendar itself instead of letting
`gideon-calendar` do it. The existing "main session only coordinates" gate (`hooks.coord_gate`) only covers editing
repo code files, not "calling a domain capability / SSH to a managed host", which writes no repo file.

The command-shape parsing (`statements`/`tokens`/`capability_id`/`ssh_target`/`MACHINE_EXPERT`) is public;
`expertgate.py` (expert required-reading gate) reuses the same recognition of "is this `gideon run <capability>` /
`ssh managed-host`" instead of parsing the shell again.

## Rules

- Only two command shapes: `bin/gideon run <capability>` (basename exactly `gideon`, not `gideon-dev` — `dispatch run <id>`
  isn't this gate's business) and `ssh <managed-host alias> …`. Other commands aren't covered (this is not a write gate;
  repo file writes are handled by `bashwrite.py`).
- **Capabilities**: `kind=read` always passes (status queries, anyone may look); for `kind=write` the calling session
  must be the capability's registered `expert`, otherwise blocked — the message points to `bin/gideon-dev ask <expert>`.
  Exception: `gideon` (the daily butler, mode=daily) exists to call registered capabilities on the owner's behalf
  (`gideon`'s `not_owns` in `experts.toml` says "direct SSH / hand-built commands" are not its job, but calling
  capabilities is), so its write capabilities pass.
- **SSH**: only the managed hosts named in `MACHINE_EXPERT` (HA / NAS / Rusty / server); blocked only when the remote
  command looks like a write (heuristic `looks_like_write`: common mutating verbs `rm`/`mv`/`sed -i`/`systemctl
  restart`/redirects…; best effort, not a shell implementation, same style as `bashwrite.py`; rather miss than pretend
  to be complete); pure queries (`cat`/`ls`/`systemctl status`/`ha core check`…) pass. The `gideon` exception does
  **not** apply — it should never SSH directly.
- **Dev sessions (`hooks.is_dev_session`) are entirely exempt**: live verification of new capabilities and deployment ops
  are their job (`docs/dev/workflow.md` requires a real run; DoD item 3 in `REVIEW_GUIDE.md`: "new capability: enabled
  only after live verification"), so this gate must not block the dev workflow — the caller (`hooks.bash_violation`)
  excludes dev sessions before calling, and this module doesn't re-check.
- No `gideon run` / `ssh managed-host` shape in the command, or a capability id not in the registry (misspelt / not yet
  registered) -> pass; not this gate's business, consistent with `docs/dev/agents.md` ("unrecognized means not blocked, not pretending to block").
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from .. import config as C

#: `gideon` (daily butler, mode=daily): its job is calling registered capabilities, so write capabilities pass for it; SSH is still blocked (not_owns).
DAILY_AGENT = "gideon"

#: Managed hosts covered (ssh alias / `ssh` field in `config/machines.toml` -> registered machine id -> which expert owns
#: "changes" on that machine). Only these are covered for now; other machines (ubuntu4 / unraid) are not handled by this
#: gate yet — add them when needed; better to block less than to point people the wrong way before ownership is clear.
MACHINE_EXPERT = {"ha": "gideon-ha", "nas": "gideon-nas", "rusty": "gideon-hosts", "server": "gideon-ubuntu"}

#: Devices an expert operates on someone else's machine (not a services dir): adb drives gideon-android's phone.
EXPERT_DEVICES = {"gideon-android": ("adb",)}

_SVC_DIR_RE = re.compile(r"services/([\w-]+)")


def _svc_dirs(text: str) -> set[str]:
    """`services/<dir>` occurrences in the text (`_` and `-` are equivalent: android_checkin = android-checkin)."""
    return {m.replace("_", "-").lower() for m in _SVC_DIR_RE.findall(text)}


def owned_dirs(expert: str | None, host_id: str, services=None) -> set[str]:
    """services dirs referenced by command / log of services in config/services.toml with owner=expert and host=this machine."""
    if not expert:
        return set()
    if services is None:
        try:
            from . import deploy
            services = deploy.load_services()
        except Exception:      # registry unreadable -> no relaxation (still blocked by whole-machine ownership)
            return set()
    out: set[str] = set()
    for sv in services:
        if sv.owner == expert and sv.host == host_id:
            out |= _svc_dirs(sv.command + " " + sv.log)
    return out


def in_own_territory(remote_cmd: str, expert: str | None, host_id: str, services=None) -> bool:
    """The remote command stays within the expert's own service dirs / devices and touches no other service dir -> True."""
    mentioned = _svc_dirs(remote_cmd)
    owned = owned_dirs(expert, host_id, services)
    if mentioned - owned:
        return False
    if mentioned:
        return True
    return any(re.search(rf"(?:^|[\s;&|/]){re.escape(d)}\b", remote_cmd) for d in EXPERT_DEVICES.get(expert or "", ()))


#: Segmentation: each segment separated by `&&`/`||`/`;`/`|` is judged separately, so an unrelated earlier command
#: (e.g. `cd /tmp && ssh nas 'rm -rf x'`) doesn't skew it. The whole command is shlex-tokenized first (respecting quotes)
#: and then split on these **tokens**, not by regex on the raw string — otherwise a remote command with `&&` inside quotes,
#: like `ssh nas 'cd /x && rm y'`, would be split apart and `rm` missed (the dead-command gate in `hooks.bash_violation`
#: splits the raw string for simplicity; quoted remote commands are common enough here that missing them costs more).
_SEG_OPS = frozenset({"&&", "||", ";", "|"})

#: These verbs / shapes in an ssh remote command -> treated as "not read-only" (heuristic, not a shell implementation; rather miss than pretend to be complete).
_WRITE_RE = re.compile(
    r"(?:^|[\s;&|`])(?:sudo\s+)?(?:rm|mv|cp|touch|mkdir|rmdir|chmod|chown|kill|pkill|reboot|shutdown|"
    r"crontab\s+-[er]|tee|dd\s|sed\s+-i|perl\s+-i|"
    r"systemctl\s+(?:restart|stop|start|enable|disable|reload|kill)|"
    r"service\s+\S+\s+(?:restart|stop|start)|"
    r"docker\s+(?:rm|stop|restart|kill|exec|run|compose\s+(?:up|down|restart))|"
    r"(?:apt|apt-get|yum|dnf)\s+(?:install|remove|purge|upgrade)|"
    r"launchctl\s+(?:bootstrap|bootout|load|unload|kickstart)|"
    r"git\s+(?:commit|push|merge|reset|checkout)|"
    r"(?:psql|mysql)\b[^|&;]*-c\s*[\"']?\s*(?:insert|update|delete|drop|alter|create)\b"
    r")\b"
    r"|(?:[^2]>>?[^&]|^>>?[^&])",      # redirect (roughly excludes `2>&1`; last, so verb shapes match first)
    re.IGNORECASE,
)

#: ssh options taking an argument (skip it and its value to find the real host name)
_SSH_FLAGS_WITH_ARG = frozenset({"-i", "-p", "-o", "-l", "-F", "-J", "-W", "-L", "-R", "-D", "-b", "-c", "-m", "-S", "-E"})


def looks_like_write(remote_cmd: str) -> bool:
    """Does the remote command look like a write (heuristic); an empty command counts as read-only."""
    return bool(remote_cmd.strip()) and bool(_WRITE_RE.search(remote_cmd))


def ssh_target(toks: list[str]) -> tuple[str, list[str]] | None:
    """When toks[0] == 'ssh' -> (host, remote command tokens); None if no host given."""
    if toks[:1] != ["ssh"]:
        return None
    i = 1
    while i < len(toks):
        t = toks[i]
        if t in _SSH_FLAGS_WITH_ARG:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t, toks[i + 1:]
    return None


#: value-taking flags that may follow `gideon run` (the value is a separate token; the capability id must skip both)
_RUN_FLAGS_WITH_ARG = frozenset({"--request-id", "--as"})


def capability_id(toks: list[str]) -> str | None:
    """Find `gideon run <capability>` in toks (basename exactly `gideon`; `gideon-dev` doesn't count); None if absent."""
    for i in range(len(toks) - 1):
        if toks[i + 1] == "run" and Path(toks[i]).name == "gideon":
            j = i + 2
            while j < len(toks) and toks[j].startswith("-"):
                j += 2 if toks[j] in _RUN_FLAGS_WITH_ARG else 1
            return toks[j] if j < len(toks) else None
    return None


def _ask_hint(owner: str, who: str, what: str) -> str:
    return f"{what} is {owner}'s domain and should not be done directly by the {who}: bin/gideon-dev ask {owner} --task-file <task description file>"


def tokens(seg: str) -> list[str]:
    """Tokenize respecting quotes; `&&`/`||`/`;`/`|` (even without surrounding spaces, e.g. `a&&b`) become separate tokens —
    `shlex.split` splits only on whitespace by default and misses these characters when glued to others."""
    try:
        lex = shlex.shlex(seg, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        return list(lex)
    except ValueError:
        return seg.split()


def statements(cmd: str) -> list[list[str]]:
    """Tokenize the whole command once (respecting quotes), then split into statements on the `&&`/`||`/`;`/`|` **tokens**."""
    toks, stmt, out = tokens(cmd), [], []
    for t in toks:
        if t in _SEG_OPS:
            out.append(stmt)
            stmt = []
        else:
            stmt.append(t)
    out.append(stmt)
    return out


def violation(cmd: str, expert: str | None, *, reg=None, allow_ssh: bool = False, services=None) -> str:
    """The command calls another expert's write capability via `gideon run`, or makes non-read-only changes over ssh on a
    managed host (outside the calling session's own domain) -> the block reason (without `⛔`; the caller
    `hooks.bash_violation` wraps it); not blocked -> "".

    `expert`: which expert the calling session is (`hooks.domain_expert_of`, not `hooks.expert_of` — a subagent's own
    declared `agent_type` is trusted when it is a registered expert, not only the parent's recorded role); None = main
    session (not registered as any expert). The caller has already excluded dev sessions; not re-checked here.
    `allow_ssh`: the interactive main session (`mainsession.is_interactive_main`) may make ssh changes (the caller records them);
    `gideon run` write capabilities are still blocked.
    The registry is read only for segments that need it (`gideon run`, ssh changes), once per call: ordinary commands
    don't depend on it; unreadable raises `C.ConfigError` (file OSErrors and field type errors are converted), which the caller `hooks.bash_violation` treats as undecidable -> fail closed.
    """
    who = f"{expert} session" if expert else "main session"
    for toks in statements(cmd):
        if not toks:
            continue
        cap_id = capability_id(toks)
        if cap_id:
            reg = reg or C.load(check_handlers=False)
            cap = next((c for c in reg.capabilities if c.id == cap_id), None)
            if cap is not None and cap.kind == "write" and expert not in (cap.expert, DAILY_AGENT):
                return _ask_hint(cap.expert, who, f"write capability {cap_id}")
            continue
        tgt = ssh_target(toks)
        if tgt is None:
            continue
        host, rest = tgt
        if allow_ssh or not looks_like_write(" ".join(rest)):      # read-only / interactive main session: pass regardless of host, no registry read needed
            continue
        reg = reg or C.load(check_handlers=False)
        mid = next((m.id for m in reg.machines if m.ssh == host), None)
        owner = MACHINE_EXPERT.get(mid or "")
        if owner and expert != owner:
            if in_own_territory(" ".join(rest), expert, mid, services):
                continue
            return _ask_hint(owner, who, f"ssh to {host} ({mid}) to make changes")
    return ""


def touches_domain(cmd: str) -> bool:
    """Does the command have segments this gate (and the expert reading gate) must judge: `gideon run` or ssh; if not, registry / session identity are irrelevant."""
    return any(toks and (capability_id(toks) or ssh_target(toks) is not None) for toks in statements(cmd))


def ssh_writes(cmd: str, *, reg=None) -> list[tuple[str, str, str]]:
    """Non-read-only ssh segments to managed hosts -> [(host alias, machine id, remote command)]; used to record main-session passes."""
    out = []
    for toks in statements(cmd):
        tgt = ssh_target(toks) if toks else None
        if tgt is None:
            continue
        host, rest = tgt
        if not looks_like_write(" ".join(rest)):                  # read-only: not recorded, no registry read needed
            continue
        reg = reg or C.load(check_handlers=False)
        mid = next((m.id for m in reg.machines if m.ssh == host), None)
        if mid in MACHINE_EXPERT:
            out.append((host, mid, " ".join(rest)))
    return out
