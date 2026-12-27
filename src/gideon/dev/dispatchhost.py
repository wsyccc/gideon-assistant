# -*- coding: utf-8 -*-
"""Cross-machine criteria around the dispatch host (spec docs/design/dispatch-friday.md):

- **Forwarding**: dispatch state (order.txt / drain / history / running or not) counts only on the dispatch host (`dispatch.dispatch_host()`).
  `dispatch status|order|pause|resume` and coordinator `queue.* / dispatch.status` on other machines run on it over ssh
  (`forward_alias` / `forward`); on a failed write transport the caller records unknown, never reruns. The dispatch host always runs locally, so no ping-pong.
- **Memory guard**: before starting a session, local free memory must reach `host_mem_need()`; friday shares it with dev-harness autodev and the local model omlx-server,
  base + free dev-harness slots × reserve per item (free slots = limit − autodev items running in ps; unknown = all free, better to wait).
- **Migration**: `dispatch move-to <this host> --from <old>` (`move_to`): drain old host → wait until idle → copy queue state →
  check both configs name this host as dispatch host → lift the local migration drain → read back that `server_gate` allows. The switch itself is only `dispatcher` in machines.toml.
"""
from __future__ import annotations

import io
import json
import re
import shlex
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import config as C

REMOTE_REPO = "~/Personal/Gideon"     # location of each machine's dev clone (the dev_clone convention in machines.toml)
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
SSH_TRANSPORT_RC = 255                # exit code when ssh itself fails (connect / auth)

#: Free memory (MB) needed before starting a session: machine → (base, dev-harness autodev slot limit, reserve per free slot). Unlisted machines use dispatch.MIN_FREE_MB.
#: friday (18 cores / 64G): omlx-server local model stays at ~16G, dev-harness autodev hard cap is 2; measured ~10.7G free with 2 items running.
HOST_MEM: dict[str, tuple[int, int, int]] = {"friday": (6144, 2, 3072)}
AUTODEV_RE = re.compile(r"-m autodevdispatch drive (\S+)")

#: Queue state copied from the old host on migration (relative to the dispatch state dir); codex-home (account home), logs, locks are not copied
MIGRATE_FILES = ("order.txt", "history.jsonl", "events.jsonl")
MIGRATE_DIRS = ("blocked", "heal")
MIGRATE_NOTE = "move-to: dispatch host migrating"


class ForwardError(RuntimeError):
    """Forwarding did not run (no ssh alias for the dispatch host / ssh unreachable / timeout / unreadable output). Writers treat it as outcome unknown."""


# ------------------------------------------------------------------ forwarding

def _machine(mid: str):
    for m in C.load(check_handlers=False).machines:
        if m.id == mid:
            return m
    return None


def forward_alias(host: str | None = None) -> str:
    """This machine is the dispatch host → ''; otherwise → its ssh alias. No ssh registered / local identity unknown → ForwardError
    (never fall back to reading locally: stale state on a non-dispatch host would look like an empty / unpaused queue)."""
    from .. import hostid
    from . import dispatch as D
    try:
        me = host or hostid.host_id()
    except hostid.HostUnknown as e:
        raise ForwardError(f"cannot identify this machine ({e}), unsure whether to forward to the dispatch host") from None
    want = D.dispatch_host()
    if me == want:
        return ""
    m = _machine(want)
    if m is None or not m.ssh:
        raise ForwardError(f"dispatch host {want} has no ssh alias in machines.toml, cannot forward")
    return m.ssh


def ssh_run(alias: str, argv: list[str], *, timeout: float = 90, stdin_bytes: bytes | None = None,
            runner: Callable = subprocess.run, text: bool = True):
    """Run `bin/gideon-dev <argv>` in the dev clone on alias. → CompletedProcess; ssh itself failing / timing out → ForwardError."""
    cmd = f"cd {REMOTE_REPO} && bin/gideon-dev " + shlex.join(argv)
    try:
        p = runner(["ssh", *SSH_OPTS, alias, cmd], capture_output=True, text=text, timeout=timeout,
                   **({"input": stdin_bytes} if stdin_bytes is not None else {"stdin": subprocess.DEVNULL}))
    except (OSError, subprocess.SubprocessError) as e:
        raise ForwardError(f"ssh {alias} did not run: {e}") from None
    if p.returncode == SSH_TRANSPORT_RC:
        err = p.stderr if isinstance(p.stderr, str) else (p.stderr or b"").decode("utf-8", "replace")
        raise ForwardError(f"ssh {alias} unreachable (rc 255): {err.strip()[-200:]}")
    return p


FORWARDED_FLAG = "--forwarded"    # on every forwarded command: the target must be the dispatch host or refuse (never forward back, which would ping-pong on mismatched configs)


def forward(argv: list[str], *, timeout: float = 90, runner: Callable = subprocess.run) -> tuple[int, str, str]:
    """On a non-dispatch host, run `bin/gideon-dev <argv> --forwarded` on the dispatch host → (rc, stdout, stderr) (kept apart:
    stderr warnings must not mix into JSON to be parsed). Do not call on the dispatch host itself."""
    alias = forward_alias()
    if not alias:
        raise ForwardError("this machine is the dispatch host, nothing to forward")
    p = ssh_run(alias, [*argv, FORWARDED_FLAG], timeout=timeout, runner=runner)
    return p.returncode, (p.stdout or "").rstrip(), (p.stderr or "").rstrip()


# ------------------------------------------------------------------ memory guard

def autodev_running(runner: Callable = subprocess.run) -> int | None:
    """Number of dev-harness autodev items running in ps (deduped by item id: a caffeinate wrapper of the same item counts once); ps fails → None."""
    try:
        out = runner(["ps", "-axo", "command"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return len(set(AUTODEV_RE.findall(out or "")))


def host_mem_need(host: str | None = None, running: Callable[[], int | None] = autodev_running) -> int:
    """Free memory (MB) needed before starting a dispatch session here. Unlisted machines = dispatch.MIN_FREE_MB;
    listed = base + free slots × reserve per item (free = limit − running; unknown running count = all free)."""
    from .. import hostid
    from . import dispatch as D
    try:
        me = host or hostid.host_id()
    except hostid.HostUnknown:
        return D.MIN_FREE_MB
    if me not in HOST_MEM:
        return D.MIN_FREE_MB
    base, cap, per = HOST_MEM[me]
    n = running()
    free_slots = cap if n is None else max(0, cap - n)
    return base + free_slots * per


# ------------------------------------------------------------------ migration

def export_state(sd: Path) -> bytes:
    """Tar up the parts of the local dispatch state dir to migrate (only those that exist)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name in (*MIGRATE_FILES, *MIGRATE_DIRS):
            p = sd / name
            if p.exists():
                tf.add(str(p), arcname=name)
    return buf.getvalue()


def import_state(sd: Path, data: bytes, stamp: str) -> list[str]:
    """Unpack an export_state tar into the local state dir → top-level names unpacked; all existing local migratable parts are first moved into `premove-<stamp>/` as backup."""
    sd.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r") as tf:
            tops = sorted({m.name.split("/", 1)[0] for m in tf.getmembers()})
            bad = [t for t in tops if t not in (*MIGRATE_FILES, *MIGRATE_DIRS)]
            if bad:
                raise StateImportError(f"state from the old host contains things that must not migrate: {bad}")
            backup = sd / f"premove-{stamp}"
            if backup.exists():
                raise StateImportError(f"backup dir {backup} already exists (run twice at once?), retry later")
            for t in (*MIGRATE_FILES, *MIGRATE_DIRS):     # move all: stale local ones must not mix in where the old host has none
                if (sd / t).exists():
                    backup.mkdir(exist_ok=True)
                    (sd / t).rename(backup / t)
            tf.extractall(sd, filter="data")
    except (tarfile.TarError, OSError) as e:
        raise StateImportError(f"unpacking the old host's state failed: {e}") from None
    return tops


class _SkipCopy(Exception):
    """Dispatch state is already in the DB: skip the file copy (internal control flow of move_to)."""


class StateImportError(RuntimeError):
    """Importing the old host's state failed (bad tar / things that must not migrate / backup move failed); reported separately from failing to reach it."""


@dataclass
class MoveReport:
    ok: bool
    steps: list[str] = field(default_factory=list)
    problem: str = ""

    def text(self) -> str:
        lines = [f"· {s}" for s in self.steps]
        lines.append("✅ migration complete" if self.ok else f"⛔ {self.problem}")
        return "\n".join(lines)


def move_to(target: str, src: str, *, wait_min: float = 30, poll_s: float = 30,
            ssh: Callable[..., object] = ssh_run, sleep: Callable[[float], None] = time.sleep,
            clock: Callable[[], float] = time.monotonic, me: str | None = None) -> MoveReport:
    """Run on the new dispatch host (target, = this machine): migrate dispatch from src. Every failing step stops in a safe state (old host stays drained, so does this one),
    and it can be rerun as is (idempotent). The switch (machines.toml `dispatcher`) must be committed, pushed and pulled on both first."""
    from .. import hostid
    from . import dispatch as D
    rep = MoveReport(ok=False)

    def stop(why: str) -> MoveReport:
        rep.problem = why
        return rep

    try:
        me = me or hostid.host_id()
    except hostid.HostUnknown as e:
        return stop(f"cannot identify this machine: {e}")
    if me != target:
        return stop(f"move-to must run on the new dispatch host {target} (this is {me})")
    if src == target:
        return stop("--from and the target are the same machine")
    if D.dispatch_host() != target:
        return stop(f"local config names {D.dispatch_host()} as dispatch host, not {target}: first change dispatcher in config/machines.toml, "
                    "commit, push, git pull on both, then run move-to")
    m = _machine(src)
    if m is None or not m.ssh:
        return stop(f"old dispatch host {src} has no ssh alias in machines.toml")
    alias = m.ssh
    if D.running():
        return stop("a dispatch is already running here, it should not be before migration: check dispatch status")
    try:                                              # in DB mode the drain is one row shared by all machines: the old drain = what is read here before rewriting it
        in_db = D.state_in_db()
    except D.DS.StateDown as e:
        return stop(f"cannot reach the dispatch state DB: {e} (nothing changed)")
    prev = _TS_RE.sub("", _drain_note(D))
    progress = _progress(D)                           # migration progress is recorded separately (pause rewrites the drain file, so it can't tell "done or not")
    D.set_drain(True, MIGRATE_NOTE)
    rep.steps.append(f"this host ({target}) drained first; tick starts nothing until migration ends")
    try:
        h = ssh(alias, ["dispatch", "host"])          # read-only check first: if the old host has not pulled, change nothing
        src_host = (h.stdout or "").strip().splitlines()[-1:] or [""]
        if h.returncode != 0 or src_host[0].split()[0:1] != [target]:
            return stop(f"old host {src}'s config names '{src_host[0]}' as dispatch host, not {target}: git pull on {src}, then rerun as is")
        rep.steps.append(f"both configs name {target} as dispatch host")
        st = _remote_json(ssh, alias, ["dispatch", "status", "--local"])
        src_note = prev if in_db else str(st.get("drain") or "")
        if MIGRATE_NOTE in src_note and progress == {"from": src, "to": target, "done": True}:
            # old host carries the migration mark and this run is recorded done → copying again would overwrite new local state with stale state
            D.set_drain(bool(prev), prev)              # restore the local drain as it was (this mistaken run must not lift a manual pause)
            return stop(f"{src} → {target} already migrated (local progress says done); no need to rerun")
        _set_progress(D, src, target, done=False)
        keep = original_pause(src_note)                # trust only the old host's note once read (stale local marks don't count)
        D.set_drain(True, migrate_note(keep))         # wrap the earlier manual pause in the migration mark so a rerun after an interruption finds it
        p = ssh(alias, ["dispatch", "drain", "--note", migrate_note(keep)])
        if p.returncode != 0:
            return stop(f"draining old host {src} failed (rc {p.returncode}): {(p.stdout or '')[-200:]}")
        rep.steps.append(f"old host ({src}) drained")
        st = _remote_json(ssh, alias, ["dispatch", "status", "--local"])   # read again after draining: tick may have started the queue in between
        deadline = clock() + wait_min * 60
        while st.get("running"):
            if clock() >= deadline:
                cur = (st.get("current") or {}).get("item", "?")
                return stop(f"old host {src} is still dispatching {cur} (waited {wait_min:g} min): it stops after this one, then rerun move-to as is")
            sleep(poll_s)
            st = _remote_json(ssh, alias, ["dispatch", "status", "--local"])
        rep.steps.append(f"old host ({src}) not running")
        if in_db or D.state_in_db():
            # dispatch state is in the DB: both read and write the same copy, no file copying — move-to is just "drain → wait for old to stop → check switch → release"
            rep.steps.append("dispatch state is in the NAS DB, no files to copy")
            raise _SkipCopy
        p = ssh(alias, ["dispatch", "export-state"], text=False, timeout=180)
        if p.returncode != 0:
            return stop(f"exporting state on old host {src} failed (rc {p.returncode})")
        if D.running() or not D.drained():
            # someone resumed here mid-migration (a forwarded queue.resume lands here too) / tick started the queue → don't swap order / history underneath it
            return stop("local drain was lifted or a queue started here during migration: dispatch pause, wait for it to stop, then rerun move-to as is")
        tops = import_state(D.state_dir(), p.stdout, time.strftime("%Y%m%d-%H%M%S"))
        rep.steps.append(f"queue state copied: {', '.join(tops) or '(none on old host)'}")
    except _SkipCopy:
        pass
    except D.DS.StateDown as e:
        return stop(f"cannot reach the dispatch state DB: {e} (this host stays drained; rerun as is once the DB is back)")
    except ForwardError as e:
        return stop(f"connecting to old host {src} failed: {e} (this host stays drained; fix the connection and rerun as is)")
    except StateImportError as e:
        return stop(f"importing the old host's state failed: {e} (this host stays drained; previous state kept in premove-*)")
    if keep:
        D.set_drain(True, keep)
        rep.steps.append(f"old host was paused ('{keep}'), this host stays paused too; use dispatch resume to resume")
    else:
        D.set_drain(False)
        rep.steps.append("local drain lifted")
    if gate := D.server_gate():
        return stop(f"readback: this host still does not allow dispatch: {gate}")
    _set_progress(D, src, target, done=True)
    rep.steps.append(f"readback: this host allows dispatch; {len(D.order_ids())} item(s) queued")
    rep.ok = True
    return rep


PROGRESS = "move-to.json"     # local migration progress {from, to, done}; the only thing consulted for "has this run finished"


def _progress(D) -> dict:
    try:
        doc = json.loads((D.state_dir() / PROGRESS).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _set_progress(D, src: str, target: str, *, done: bool) -> None:
    p = D.state_dir() / PROGRESS
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"from": src, "to": target, "done": done}), encoding="utf-8")


_KEEP_RE = re.compile(r"\[prior pause: (.*)\]")
_TS_RE = re.compile(r"^\d{4}-\d\d-\d\dT\S+\s+")


def migrate_note(keep: str = "") -> str:
    """Migration drain mark; if the old host was manually paused, wrap the original note (`[prior pause: …]`)."""
    return MIGRATE_NOTE + (f"[prior pause: {keep}]" if keep else "")


def original_pause(note: str) -> str:
    """Drain file content → manual pause note to keep: the one wrapped in a migration mark / a note that is neither migration nor code-reload drain; none → ''."""
    from . import dispatch as D
    note = _TS_RE.sub("", note.strip())
    if MIGRATE_NOTE in note:
        m = _KEEP_RE.search(note)
        return m.group(1) if m else ""
    return "" if (not note or D.RELOAD_NOTE in note) else note


def _drain_note(D) -> str:
    return D.drain_note() or ""


def _remote_json(ssh, alias: str, argv: list[str]) -> dict:
    p = ssh(alias, argv)
    try:
        doc = json.loads(p.stdout or "")
    except ValueError:
        raise ForwardError(f"cannot parse output of `{' '.join(argv)}` (rc {p.returncode}): {(p.stdout or '')[-200:]}") from None
    if p.returncode != 0 or not isinstance(doc, dict):
        raise ForwardError(f"`{' '.join(argv)}` rc {p.returncode}")
    return doc
