# -*- coding: utf-8 -*-
"""agy dev sessions: the agy engine of dispatch / relay. Design: docs/design/agy-dev.md.

Same interface as `codexdev.CodexSession` / `CodexSessionAuth` (relay / dispatch call them engine-agnostically), with agy 1.5.x facts:

- Start: `agy --output-format json --log-file <session dir>/agy-run-NNN.log --agent <expert> --model <agy.dev>
  --dangerously-skip-permissions -p <prompt>`; resume: same arguments preceded by `--conversation <id>`.
  `-p` takes a value and must be last (on 1.5.18 `-p --agent X` took --agent as the prompt); when the model name carries an effort suffix
  (gemini-4-neon-high) ⛔ pass `--effort` (agy rejects it). `--dangerously-skip-permissions` = the proper headless way
  (changelog: skips only tool permission prompts; system-blacklisted commands are still blocked); the PreToolUse gate in `.agents/hooks.json` still runs.
- Session id: issued by agy. `conversation_id` in the first round's JSON result on stdout (1.5.30), else "Created conversation <id>"
  in this round's `--log-file`; stored in `agy.json` in the session dir. The relay session id is still our uuid
  (`relay done --session` / `GIDEON_DISPATCH_SESSION` stay aligned).
- State (`session_state`): this round's output (`gideon.run_started` written by run_round / agy stdout+stderr / `gideon.run_ended`)
  is authoritative: result JSON `status` not failed and an answer = ENDED; failures judged by the pool's agy vocabulary (`agents.agy.parse`) as
  LIMITED (with the "Resets in" time) / AUTH / FATAL / TRANSIENT; no `run_ended` yet = ACTIVE (wait, don't resume by mistake).
  Session file = `~/.gemini/antigravity-cli/conversations/<id>.db` (SQLite, steps are protobuf, ⛔ not parsed),
  only its mtime (incl. -wal, brain/<id>) counts as "recent activity".
- Accounts (`AgySessionAuth`): before each round take a ticket via the pool flow (`agents/poolagy.AgyTicket`: `flow_start`); pool wait →
  record the earliest recovery, return None; quota hit / success only `flow_report` (pool cools and switches), fallback / recovery recorded in `agents.agy.Leg`.
  All four machines share one Google account: ⛔ switching machines on quota. ⛔ reading `/usage` / recording cooldown locally / importing model_accounts.

Why not the runner: same as codexdev — this starts a **dev session** that passes hooks, not "use a model for one thing"; registered in
ALLOW of `tests/test_agent_gate.py`.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, ClassVar

from ..agents import modeltiers as MT
from . import quota as Q
from .agyproc import HEADLESS_ENV

ENGINE = "agy"
SESSION_FILE = "agy.json"             # stores the agy session id in the relay session dir
RUN_ENDED = "gideon.run_ended"        # run_round appends this line to each round's output: the process exit code (absent from agy results)
HOME_ENV = "GIDEON_AGY_HOME"          # agy app dir (test injection); default ~/.gemini/antigravity-cli
DEFAULT_HOME = Path.home() / ".gemini" / "antigravity-cli"
CID_RE = re.compile(r"^[0-9a-fA-F-]{16,64}$")
CREATED_RE = re.compile(r"(?:Created conversation|Print mode: conversation=)\s*([0-9a-fA-F-]{16,64})")
#: model names carrying the effort (gemini-4-neon-high / claude-opus-5-5-high): ⛔ add --effort then
TIER_SUFFIX_RE = re.compile(r"-(?:none|minimal|low|medium|high|xhigh|max)$", re.I)
#: only this model group is used up (agy's Claude / GPT, "Claude and GPT models" quota), Gemini still works (1.5.30 text:
#: "Third-party quota reached. Please switch to Gemini models …") → resume with `fallback_model`, ⛔ treat the whole slot as limited
MODEL_GROUP_RE = re.compile(r"third-party quota|switch to gemini", re.I)
#: limit_type for an exhausted model group (relay / ask switch model on it, no cooldown of the pool slot)
MODEL_GROUP = "agy-model"
#: context overflow / unknown model etc.: resuming only makes it worse
FATAL_RE = re.compile(r"context (?:length|window)|maximum context|prompt is too long|model .* (?:not found|does not exist)"
                      r"|unknown model|invalid model", re.I)
#: removed from the child env (session ids inherited when nested in another agy / codex; explicit outer session id; pay-per-use keys)
STRIP_PREFIXES = ("ANTIGRAVITY_", "CODEX_")
STRIP_KEYS = ("GIDEON_SESSION", "GEMINI_API_KEY", "OPENAI_API_KEY")
#: Google API keys that error summaries may echo (pool key slot): redacted before detail / pool report / events
KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
#: someone continued the same session in interactive agy: session DB still changing this long after the round ended → old output void (ACTIVE)
EXTERNAL_SLACK_S = 30.0
LOG_TAIL_BYTES = 400_000
#: how hooks.json writes a PreToolUse matching all tools; gate command = `gideon-dev hook agy-pre`
PRE_MATCH_ALL = (".*", "*", "")
AGY_PRE_RE = re.compile(r'"?(?:\$\(git rev-parse --show-toplevel\)|[\w./~-]*)/bin/gideon-dev"?\s+hook\s+agy-pre\s*')


def agy_home() -> Path:
    return Path(os.environ.get(HOME_ENV) or DEFAULT_HOME)


def conversation_db(cid: str, home: Path | None = None) -> Path | None:
    if not cid or not CID_RE.match(cid):
        return None
    p = (home or agy_home()) / "conversations" / f"{cid}.db"
    return p if p.exists() else None


def agy_exe() -> str:
    """Local agy executable (env `GIDEON_AGY_BIN` → PATH → ~/.local/bin); not found → "agy" (reported missing at start)."""
    from ..agents.base import which
    return which("agy", "GIDEON_AGY_BIN") or "agy"


def has_tier_suffix(model: str) -> bool:
    return bool(TIER_SUFFIX_RE.search(model or ""))


@dataclass
class AgySession:
    worktree: Path
    agent: str
    model: str = ""
    effort: str = ""
    agy_bin: str = "agy"
    sdir: Path | None = None              # relay session dir (agy.json / per-round --log-file); None = nothing written (tests)
    conversation_id: str = ""
    home: Path | None = None              # agy app dir (session .db under its conversations/)
    auth: object | None = field(default=None, repr=False)
    #: switched to when the model group quota runs out (code-writing order: opus 5.5 high → gemini neon 4 high; dispatch fills agy.default)
    fallback_model: str = ""
    ENGINE: ClassVar[str] = ENGINE
    MODEL_GROUP: ClassVar[str] = MODEL_GROUP

    def __post_init__(self) -> None:
        bad = MT.check_cloud_model_allowed(self.model)
        if bad:
            raise MT.ModelTierError(bad)
        self.model = MT.cap_cloud_model_suffix(self.model, ENGINE)
        self.effort = "" if has_tier_suffix(self.model) else MT.cap_cloud_effort(self.effort, ENGINE)

    # ---- command line ----
    def _log_file(self) -> list[str]:
        if self.sdir is None:
            return []
        n = len(list(self.sdir.glob("agy-run-*.log")))
        return ["--log-file", str(self.sdir / f"agy-run-{n:03d}.log")]

    def _tail(self, prompt: str) -> list[str]:
        out = ["--output-format", "json", *self._log_file()]
        if self.agent:
            out += ["--agent", self.agent]          # also on resume: hooks identify via the parent argv --agent (agyproc)
        if self.model:
            out += ["--model", self.model]
        if self.effort:
            out += ["--effort", self.effort]
        return out + ["--dangerously-skip-permissions", "-p", prompt]     # -p takes a value, must be last

    def first_argv(self, prompt: str) -> list[str]:
        return [self.agy_bin, *self._tail(prompt)]

    def resume_argv(self, prompt: str = "") -> list[str]:
        """Resume: `--conversation <id>`. Session id unreadable → new session (⛔ `-c`: that is this machine's **latest** session, maybe someone else's);
        progress is still in the worktree and the resume prompt asks for git status first."""
        if not self.conversation_id:
            self.load()
        head = ["--conversation", self.conversation_id] if self.conversation_id else []
        return [self.agy_bin, *head, *self._tail(prompt)]

    def env(self, base: dict) -> dict:
        """Child env: drop inherited ANTIGRAVITY_* / CODEX_* (session ids when nested), explicit outer session id, API keys
        (keys are added back by `AgySessionAuth.pick` only when the pool picks a key slot); set the headless mark (the hook's background gate reads it)."""
        env = {k: v for k, v in base.items() if not k.startswith(STRIP_PREFIXES) and k not in STRIP_KEYS}
        env[HEADLESS_ENV] = "1"
        return env

    def switch_model(self) -> bool:
        """Hit the model group quota: switch to `fallback_model` (persisted, later resumes use it). Already on it / none → False."""
        if not self.fallback_model or self.model == self.fallback_model:
            return False
        self.model, self.effort = self.fallback_model, ""
        self.save()
        return True

    # ---- session id ----
    def capture(self, run_out: Path) -> str:
        cid = conversation_of(run_out) or self._from_logs()
        if cid:
            self.conversation_id = cid
            self.save()
        return cid

    def _from_logs(self) -> str:
        if self.sdir is None:
            return ""
        for log in sorted(self.sdir.glob("agy-run-*.log"))[-1:]:     # this round's only (⛔ an older round's session id)
            try:
                with log.open("rb") as fh:
                    fh.seek(0, 2)
                    fh.seek(max(0, fh.tell() - LOG_TAIL_BYTES))
                    text = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            hits = CREATED_RE.findall(text)
            if hits:
                return hits[-1]
        return ""

    def save(self) -> None:
        if self.sdir is not None:
            self.sdir.mkdir(parents=True, exist_ok=True)
            (self.sdir / SESSION_FILE).write_text(json.dumps(
                {"conversation_id": self.conversation_id, "worktree": str(self.worktree), "agent": self.agent,
                 "model": self.model}), encoding="utf-8")

    def load(self) -> None:
        if self.sdir is None:
            return
        try:
            d = json.loads((self.sdir / SESSION_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.conversation_id = self.conversation_id or str(d.get("conversation_id") or "")
        if d.get("model") and self.fallback_model and d["model"] == self.fallback_model:   # switched model earlier: keep it on resume
            self.model, self.effort = self.fallback_model, ""

    # ---- used by relay ----
    def rollout(self) -> Path | None:
        """Session file (name follows CodexSession's interface): `conversations/<id>.db`; none yet → None."""
        if not self.conversation_id:
            self.load()
        return conversation_db(self.conversation_id, self.home)

    def state(self, sf: Path, run_out: Path | None = None, now: datetime | None = None) -> Q.SessionState:
        return session_state(sf, run_out, home=self.home)

    def last_activity(self, sf: Path) -> float:
        return last_activity(sf, self.conversation_id, self.home)

    def run_round(self, argv: list[str], prompt: str, env: dict, cwd: Path, out_path: Path, timeout: int,
                  popen: Callable[..., subprocess.Popen] = subprocess.Popen) -> int:
        """Run one round (first / resume): the prompt is in argv's `-p`, stdin empty; output to out_path, `run_ended` appended."""
        from . import codexdev as CXD
        _private(out_path)                # create 0600 first: key-slot errors may echo the key, others mustn't read it while running
        rc = CXD.run_round(argv, "", env, cwd, out_path, timeout, popen=popen)
        scrub_file(out_path)              # redact API keys in raw output on disk (⛔ only redacting the state summary)
        try:
            with out_path.open("a", encoding="utf-8") as out:
                out.write("\n" + json.dumps({"type": RUN_ENDED, "rc": rc, "at": time.time()}) + "\n")
        except OSError:
            pass
        # round succeeded → pool records ok, fallback ledger records restored (quota / auth failures are reported by relay from state)
        if self.auth is not None and hasattr(self.auth, "succeeded") and \
                session_state(None, out_path, home=self.home).state == Q.ENDED:
            self.auth.succeeded()
        return rc


# ---- output parsing ----
def _lines(path: Path | None) -> list[str]:
    if path is None:
        return []
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _objs(path: Path | None, text: str | None = None) -> list[dict]:
    out = []
    for ln in (text.splitlines() if text is not None else _lines(path)):
        s = ln.strip()
        if s.startswith("AGY_ERROR:"):
            s = s[len("AGY_ERROR:"):].strip()
        if not s.startswith("{"):
            continue
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def result_of(run_out: Path | None, text: str | None = None) -> dict:
    """This round's agy result JSON (last object on stdout with status / conversation_id); none → {}. Parses `text` if given."""
    for d in reversed(_objs(run_out, text)):
        if "conversation_id" in d or ("status" in d and "response" in d):
            return d
    return {}


def conversation_of(run_out: Path | None) -> str:
    cid = str(result_of(run_out).get("conversation_id") or "")
    return cid if CID_RE.match(cid) else ""


def run_meta(run_out: Path | None) -> tuple[float | None, int | None]:
    """(round start time, exit code); still running / not written before -9 → exit code None."""
    started, rc = None, None
    for d in _objs(run_out):
        if d.get("type") == "gideon.run_started":
            try:
                started = float(d.get("at"))
            except (TypeError, ValueError):
                started = None
        elif d.get("type") == RUN_ENDED:
            try:
                rc = int(d.get("rc"))
            except (TypeError, ValueError):
                rc = None
    return started, rc


def ended_at(run_out: Path | None) -> float | None:
    """When the round ended (`at` of the run_ended line); not ended / unreadable → None."""
    for d in reversed(list(_objs(run_out))):
        if d.get("type") == RUN_ENDED:
            try:
                return float(d.get("at"))
            except (TypeError, ValueError):
                return None
    return None


def _raw_text(run_out: Path | None) -> str:
    """This round's output minus our own marker lines (stdout + stderr merged)."""
    keep = []
    for ln in _lines(run_out):
        s = ln.strip()
        if s.startswith("{") and ('"gideon.run_started"' in s or f'"{RUN_ENDED}"' in s):
            continue
        keep.append(ln)
    return "\n".join(keep)


def last_activity(sf: Path | None, cid: str = "", home: Path | None = None) -> float:
    """Newest mtime among session .db / -wal / brain/<id> (SQLite WAL mode writes -wal, the main file may not change)."""
    paths: list[Path] = []
    if sf is not None:
        paths += [sf, sf.with_name(sf.name + "-wal")]
    if cid and CID_RE.match(cid):
        brain = (home or agy_home()) / "brain" / cid
        paths.append(brain)
        if brain.is_dir():
            paths += list(brain.rglob("*"))[:500]
    latest = 0.0
    for p in paths:
        try:
            latest = max(latest, p.stat().st_mtime)
        except OSError:
            continue
    return latest


def _uuid(sf: Path | None, run_out: Path | None) -> str:
    """Fingerprint of "has the session moved": mtime / size of the session .db (incl. -wal) + last line of this round's output."""
    h = hashlib.sha1()
    for p in ([sf, sf.with_name(sf.name + "-wal")] if sf is not None else []):
        try:
            st = p.stat()
            h.update(f"{p.name}:{st.st_mtime_ns}:{st.st_size};".encode())
        except OSError:
            continue
    # only agy's own output: our run_started / run_ended lines differ every round, counting them would mean "no progress" is never detected
    tail = [ln for ln in _raw_text(run_out).splitlines() if ln.strip()]
    h.update((tail[-1] if tail else "").encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def hooks_problem(cwd: Path | str) -> str:
    """Is agy gated in this dir: under `--dangerously-skip-permissions` only the hooks in `.agents/hooks.json` block → need a group
    not disabled (`enabled` not false) with a PreToolUse matching all tools whose command is `gideon-dev hook agy-pre`;
    file present but empty / broken / disabled / lacking agy-pre also forbids starting."""
    f = Path(cwd) / ".agents" / "hooks.json"
    try:
        cfg = json.loads(f.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return f"no .agents/hooks.json in {cwd} (agy sessions would bypass the gate)"
    except (OSError, ValueError) as e:
        return f"{f} unreadable / not JSON ({type(e).__name__}), agy sessions would bypass the gate"
    groups = [g for g in (cfg.values() if isinstance(cfg, dict) else []) if isinstance(g, dict)]
    for g in groups:
        if g.get("enabled", True) is False:
            continue
        for ent in g.get("PreToolUse") or []:
            if not isinstance(ent, dict) or str(ent.get("matcher", "")) not in PRE_MATCH_ALL:
                continue
            for h in ent.get("hooks") or []:
                # the whole command must be the gate (fullmatch; ⛔ a mere mention like `echo gideon-dev hook agy-pre`)
                if isinstance(h, dict) and h.get("type", "command") == "command" and \
                        AGY_PRE_RE.fullmatch(str(h.get("command", "")).strip()):
                    return ""
    return f"{f} has no enabled all-tool PreToolUse `gideon-dev hook agy-pre` (agy sessions would bypass the gate)"


def _cid_of(sf: Path) -> str:
    """Session file name `<id>.db` → session id (brain/<id> activity counts too)."""
    stem = sf.name[:-3] if sf.name.endswith(".db") else ""
    return stem if CID_RE.match(stem) else ""


def did_work(stdout: str) -> bool:
    """Has this agy round already done work (called tools): num_turns > 1 in the result JSON; unreadable → yes (strict, ⛔ rerunning elsewhere).
    The 1.5.30 quota hit had num_turns=1 (first model call rejected, nothing done)."""
    n = result_of(None, stdout or "").get("num_turns")
    return not (isinstance(n, int) and not isinstance(n, bool) and n <= 1)


def scrub(text: str) -> str:
    return KEY_RE.sub("<打码>", text or "")


def _private(path: Path) -> None:
    """Create an empty 0600 file (tighten an existing one); later open("w") truncates without changing permissions."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
    except OSError:
        pass


def scrub_file(path: Path) -> None:
    """Redact API keys in the file in place (rewrite only if present). Ignore read / write failure (the state summary is still redacted)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if KEY_RE.search(text):
        try:
            path.write_text(scrub(text), encoding="utf-8")
        except OSError:
            pass


def _classify(text: str, started: float | None, uuid: str, at: datetime | None, *,
              stdout: str | None = None, stderr: str | None = None) -> Q.SessionState:
    """Ask the pool once per failed round: during a limit sleep relay rereads the same output every 60 s and `_classify_uncached` does judge_agy + reset_seconds
    (two network calls); key = text + this round's anchor (started / uuid / at); inconclusive (pool_unknown) isn't cached."""
    from ..agents import poolclient as PC
    return PC.settled(("agy", text, started, uuid, at, stdout, stderr),
                      lambda: _classify_uncached(text, started, uuid, at, stdout=stdout, stderr=stderr),
                      # not cached: pool inconclusive; LIMITED without a reset time (the second call may have timed out); no round anchor (empty started, key can't tell rounds apart)
                      lambda st: not st.pool_unknown and started is not None and not (st.state == Q.LIMITED and st.resets_at is None))


def _classify_uncached(text: str, started: float | None, uuid: str, at: datetime | None, *,
                       stdout: str | None = None, stderr: str | None = None) -> Q.SessionState:
    """`started` = origin of "Resets in": when the error happened (round end; start time only if unreadable). `text` = stdout + stderr merged;
    callers that can separate them (ask) pass stdout / stderr, else (run_round writes them merged) both get the merged text — so the pool vocabulary's stderr fallback
    sees it (passing empty stderr made auth / limit messages only in stderr look transient)."""
    from ..agents import agy as AG
    text = scrub(text)
    detail = " ".join(text.split())[-300:]
    out = scrub(stdout) if stdout is not None else text
    err = scrub(stderr) if stderr is not None else text
    status, _answer, why = AG.parse(out, err, 1)
    if status == "rate_limited":
        secs = AG.reset_seconds(text)
        base = started if started is not None else time.time()
        resets = datetime.fromtimestamp(base + secs, timezone.utc) if secs else None
        kind = MODEL_GROUP if MODEL_GROUP_RE.search(text) else "agy"
        return Q.SessionState(Q.LIMITED, at=at, resets_at=resets, limit_type=kind, detail=detail, uuid=uuid)
    if status == "auth":
        return Q.SessionState(Q.AUTH, at=at, detail=detail, uuid=uuid)
    if status == "unknown":    # pool can't judge: FATAL candidate, relay counts unknowns and re-judges (⛔ no local vocabulary)
        return Q.SessionState(Q.FATAL, at=at, detail=detail or (why or "agy round failed")[-300:], uuid=uuid,
                              pool_unknown=True, fatal_hint=bool(FATAL_RE.search(text)))
    if FATAL_RE.search(text):
        return Q.SessionState(Q.FATAL, at=at, detail=detail, uuid=uuid)
    return Q.SessionState(Q.TRANSIENT, at=at, detail=detail or (why or "agy round failed")[-300:], uuid=uuid)


def _failed(res: dict) -> bool:
    status = str(res.get("status") or "").upper()
    return (status in ("ERROR", "FAILED", "CANCELLED", "CANCELED", "TIMEOUT")
            or str(res.get("finished_reason") or "").lower() == "error")


def outcome(stdout: str, stderr: str, rc: int, *, started: float | None = None) -> tuple[Q.SessionState, str]:
    """(state, answer text) of one `agy --output-format json -p`: ENDED = has an answer; others classified like session_state.
    For single synchronous rounds like ask (no run_round marker lines)."""
    res = result_of(None, stdout or "")
    text = "\n".join(x for x in (stdout or "", stderr or "") if x)
    answer = str(res.get("response") or "")
    if res and not _failed(res) and answer.strip() and rc == 0:
        return Q.SessionState(Q.ENDED), answer
    return _classify(text or f"agy rc={rc}, no output", started, "", None, stdout=stdout or "", stderr=stderr or ""), ""


def session_state(sf: Path | None, run_out: Path | None = None, *, home: Path | None = None) -> Q.SessionState:
    """This round's output → state (see module docstring). Only our own round's output; if someone continued the session in interactive agy the .db changes,
    and so does uuid (relay yields on it); undecidable state = ACTIVE."""
    uuid = _uuid(sf, run_out)
    started, rc = run_meta(run_out)
    at = datetime.fromtimestamp(started, timezone.utc) if started else None
    if rc is None:                       # still running (no run_ended): ⛔ judging ended / limited from half a result
        return Q.SessionState(Q.ACTIVE if sf is not None or started else Q.EMPTY, at=at, uuid=uuid)
    end = ended_at(run_out)
    if end is not None and sf is not None and \
            last_activity(sf, conversation_of(run_out) or _cid_of(sf), home) > end + EXTERNAL_SLACK_S:
        # session DB changed after the round ended = someone continued it in interactive agy: old output void, ⛔ sleeping / resuming on a stale limit
        return Q.SessionState(Q.ACTIVE, at=at, detail="session DB changed after this round (continued elsewhere)", uuid=uuid)
    base = end if end is not None else started
    res = result_of(run_out)
    if res:
        if rc == 0 and not _failed(res) and str(res.get("response") or "").strip():
            return Q.SessionState(Q.ENDED, at=at, uuid=uuid)
        return _classify(_raw_text(run_out), base, uuid, at)
    text = _raw_text(run_out).strip()
    # rc 0 but no output (no result JSON): ⛔ treat as success (would report ok to the pool) → resume as transient
    return _classify(text or f"agy rc={rc}, no output", base, uuid, at)


def run_tree(argv: list[str], *, timeout: float | None = None, capture_output: bool = True, text: bool = True,
             input: str | None = None, **kw) -> subprocess.CompletedProcess:
    """Like `subprocess.run`, but on timeout kill descendants too (tool subprocesses agy starts, ⛔ only agy itself) then raise TimeoutExpired."""
    from . import codexdev as CXD
    pipe = subprocess.PIPE if capture_output else None
    kw.setdefault("start_new_session", True)          # own process group: if agy exits first, orphan tool processes are still killed by group
    with subprocess.Popen(argv, stdout=pipe, stderr=pipe, text=text, **kw) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            CXD.kill_tree(proc.pid)
            if kw["start_new_session"]:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.communicate(timeout=5)               # something outside the group still holds the pipe: ⛔ wait forever
            except subprocess.TimeoutExpired:
                pass
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


# ---- accounts (pool agy slots) ----
class AgySessionAuth:
    """agy slot for long sessions (same interface as `agents.claude.SessionAuth` / `codexdev.CodexSessionAuth`); picking / quota / switching via the pool flow
    (`agents/poolagy.AgyTicket`):

    - `pick()`: `flow_start` takes a ticket (reuse one in hand) → login / key slot env to add (login: empty value = remove GEMINI_API_KEY;
      key: only into the local child, ⛔ printed / written); pool wait / unreachable → None, record earliest recovery (`next_free_at`).
      Pool error = can't judge, treat as no slot (⛔ running around the pool);
    - `limited` / `auth_failed` = only report to the pool (it cools the slot and switches; if switched we hold the new ticket); fallback / recovery recorded in `agents.agy.Leg`;
    - `succeeded()` closes as `ok`; `release()` closes without success (never started = returned unused). ⛔ Probe instances must `release()` after use.
    """

    #: relay's managed-account interface: agy still takes the old "limited → auth.limited → next_free_at" branch (pool switched = next_free_at now)
    pool_flow = False

    def __init__(self, *, ticket=None, leg=None, now=time.time, task: str = "", chain: list[str] | None = None):
        from ..agents import agy as AG
        from ..agents import poolagy as PA
        self.ticket = ticket or PA.AgyTicket(site="gideon/agy-dev", category="dev",
                                             chain=chain if chain is not None else PA.tier_entries("dev", "default")[:1] or None,   # only the slot really run (= agy_session_tier), ⛔ pool's model differing from --model
                                             task_id=task, now=now)
        self.leg = leg or AG.Leg(now=now)
        self.now = now
        self.task = task
        self.account = ""
        self._fp = ""
        self._wait_until: float | None = None
        self.wait_reason = ""
        self.last_env: dict | None = None       # env of the last picked slot (dispatch's first round uses it, ⛔ picking again)

    def pick(self) -> dict | None:
        if not self.ticket.start():
            self._clear(self.ticket.why or "pool gave no agy slot", self.ticket.reset_at if self.ticket.reset_at and self.ticket.reset_at > self.now()
                        else self.ticket.until)
            return None
        self._adopt()
        return dict(self.last_env or {})

    def _adopt(self) -> None:
        self.account, self._fp, self._wait_until, self.wait_reason = self.ticket.account, self.ticket.ticket, None, ""
        self.last_env = dict(self.ticket.env)             # empty value = key to remove (relay.apply_env)

    def _clear(self, why: str, until: float | None) -> None:
        self.account, self._fp, self.last_env = "", "", None
        self._wait_until, self.wait_reason = until, why

    def materialize(self) -> None:
        """Interface stub: agy uses the local login (⛔ copying credentials), no file to write."""

    def after_run(self) -> None:
        """Interface stub (as above)."""

    def limited(self, until: float | None, reason: str = "") -> None:
        if self.ticket.step is not None:
            self.ticket.used = True
        swapped = self.ticket.limited(until)
        self.leg.fallback(f"dev session hit quota: {reason}"[:300], until, self.task)
        # pool switched = we hold a new ticket (next_free_at now); not switched = the pool's recovery time (⛔ taking this slot's recovery as the whole pool's)
        if swapped:
            self._adopt()
        else:
            self._clear(self.ticket.why or "quota hit", self.ticket.reset_at)

    def auth_failed(self) -> None:
        if self.ticket.step is not None:
            self.ticket.used = True
            if self.ticket.auth_failed():
                self._adopt()
            else:
                self._clear(self.ticket.why or "auth failed", self.ticket.reset_at)

    def note_started(self) -> None:
        """This ticket really started agy (can't be returned as unused with 0 cost)."""
        self.ticket.used = True

    def succeeded(self) -> None:
        if self.ticket.step is not None:
            self.ticket.used = True
            self.leg.restored(f"dev session {self.ticket.account}", self.task)
            self.ticket.ok()
            self._clear("", None)

    def release(self) -> None:
        """Close without success / return after a probe (never started = failed with 0 cost)."""
        if self.ticket.step is not None:
            self.ticket.release()
            self._clear("", None)

    def next_free_at(self) -> float | None:
        """A slot now → now; Wait → the pool's earliest recovery; can't tell (pool error / no time given) → None."""
        if self.ticket.step is not None:
            return self.now()
        if self._wait_until is not None:
            return self._wait_until
        if self.pick() is not None:
            return self.now()
        return self._wait_until


def ready(agy_bin: str = "agy", auth_factory: Callable[[], AgySessionAuth] | None = None) -> tuple[bool, str]:
    """Can an agy dev session start: agy found and the pool has a slot now. The probe ticket is returned at once (unused = failed + 0 cost, ⛔ holding quota)."""
    import shutil
    exe = shutil.which(agy_bin) or (agy_bin if Path(agy_bin).is_file() else "")
    if not exe:
        return False, f"{agy_bin} not found"
    auth = auth_factory() if auth_factory else AgySessionAuth(task="_probe")
    try:
        got = auth.pick() is not None
    finally:
        if (release := getattr(auth, "release", None)) is not None:
            release()
    if not got:
        until = auth._wait_until
        when = time.strftime("%m-%d %H:%M UTC", time.gmtime(until)) if until else "unknown"
        return False, f"agy unusable now ({auth.wait_reason[:160]}; earliest {when})"
    return True, ""
