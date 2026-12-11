"""Check-in launcher: **run the deterministic flow first; the supervisor only steps in when the flow fails**.

1. Self-check the supervisor chain before starting (at least one of the gideon.agents.runner tiers
   Qwen -> Codex -> Claude usable); if none is usable -> Bark "supervisor chain unavailable", but the flow still runs
   (the flow does not depend on any model).
2. Run ``python -m autocheckin run <app> <phase>`` directly; rc=0 -> success (print the success marker; the wrapper
   checks for it).
3. Only on flow failure / timeout is the supervisor called via ``gideon.agents.runner.run_agent`` (account switching
   is handled by Gideon's account layer). ⛔ Never call the dev-harness account tools (see the dev-harness deny list
   in tests/test_agent_gate.py).
In phase1, if last_share has advanced (even if the flow reported an error) the post is treated as published and is
not rerun, to avoid posting to Moments twice.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
from pathlib import Path

from . import state
from .adb import BASE, HOME, STATE

# The supervisor uses gideon's runner; add the repo src to sys.path when it is not on PYTHONPATH (cron / wrapper start)
_SRC = Path(__file__).resolve().parents[4] / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

FLOW_TIMEOUT_S = int(os.environ.get("ALEX_FLOW_TIMEOUT_SECONDS", "1500"))
SUPERVISOR_TIMEOUT_S = int(os.environ.get("ALEX_SUPERVISOR_TIMEOUT_SECONDS", "1800"))


#: Supervisor chain in the unified order Qwen -> Codex -> Claude.
#: Double posting is prevented by running tiers one by one: from tier 2 on, every rerun first checks on the phone
#: whether today's post already exists (moments_check).
SUPERVISOR_CHAIN = ("qwen", "codex", "claude")


def _log(msg: str) -> None:
    print(f"[alex-agent] {msg}", flush=True)


def run_flow(app: str, phase: str, timeout: int | None = None) -> int:
    """Run the deterministic flow, echo its log live; kill it on timeout and return 124."""
    timeout = FLOW_TIMEOUT_S if timeout is None else timeout
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "autocheckin", "run", app, phase],
            cwd=BASE, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1)
    except OSError as exc:
        _log(f"flow failed to start: {type(exc).__name__}: {exc}")
        return 127
    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        proc.kill()

    timer = threading.Timer(timeout, _kill)
    timer.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            print(line, end="", flush=True)
        rc = proc.wait()
    finally:
        timer.cancel()
    if timed_out.is_set():
        _log(f"flow still running after {timeout}s, killed")
        return 124
    return rc


def chain_usable(st: dict) -> list[str]:
    """Which tiers in runner.status() are usable right now (pure function, no model call).
    The Chinese literals below ("可用" = available, "找不到" = not found) are status values emitted by the runner."""
    out = []
    if str(st.get("qwen", "")).startswith("可用"):
        out.append("qwen")
    for name in ("codex", "claude"):
        sec = st.get(name) or {}
        exe = str(sec.get("bin") or "")
        if not exe or exe.startswith("找不到"):
            continue
        if any(a.get("state") == "可用" for a in sec.get("accounts") or []):
            out.append(name)
    return out


def check_chain(status_fn=None) -> list[str]:
    try:
        if status_fn is None:
            from gideon.agents import runner
            status_fn = runner.status
        return chain_usable(status_fn())
    except Exception as exc:  # self-check error = chain unavailable, but never blocks the flow
        _log(f"supervisor chain self-check error: {type(exc).__name__}: {exc}")
        return []


def _bark_chain_down(app: str, phase: str) -> None:
    try:
        from . import notify
        # Notification text for the owner (Chinese by design).
        r = notify.push(f"{app}打卡:监工链不可用 ⚠️",
                        f"{phase} 起跑前自检:Qwen / Codex / Claude 三档都不可用。flow 照常直跑,"
                        "但若 flow 失败将没有监工兜底,请留意结果。", "checkin.failed")
        _log(f"supervisor chain unavailable, Bark sent {r}")
    except Exception as exc:
        _log(f"supervisor chain unavailable, Bark also failed: {exc}")


def _phase_side_effect_succeeded(app: str, phase: str, before_share: int | None) -> bool:
    """phase1: even if the flow errored / the supervisor forgot the marker, an advanced share timestamp means posted; never repost."""
    if phase != "phase1":
        return False
    after = state.share_epoch(app)
    return after is not None and (before_share is None or after > before_share)


def _has_success_marker(output: str, marker: str) -> bool:
    return any(line.strip().strip("*`") == marker for line in output.splitlines())


def supervisor_dirs() -> tuple[str, ...]:
    """Directories outside cwd the supervisor may read/write: parent docs (AGENT.md / REVIEW_GUIDE.md), runtime data, the adb dir."""
    out: list[str] = []
    for d in (BASE.parent, HOME, Path.home() / "opt" / "platform-tools"):
        if d.is_dir() and d != BASE and str(d) not in out:
            out.append(str(d))
    return tuple(out)


def _log_attempt_tails(res) -> None:
    """Supervisor failed: log each tier's (redacted) output tail for later diagnosis."""
    try:
        from gideon.agents.creds import scrub
    except Exception:
        def scrub(_t):
            return "<cannot redact, omitted>"
    for a in res.attempts:
        _log(f"  [{a.backend}] {a.status}: {scrub(str(a.detail))[-600:]}")
    if not res.ok and getattr(res, "text", ""):
        _log(f"  output tail: {scrub(res.text)[-400:]}")


def _merge(acc, res):
    """Merge per-tier results: attempts accumulate; the last ok/text wins."""
    if acc is None:
        return res
    res.attempts = list(acc.attempts) + list(res.attempts)
    return res


def quarantine_tree_writes(app: str, phase: str, root: Path | None = None, run=subprocess.run) -> list[str]:
    """The supervisor must not write the main worktree (a dirty tree once blocked autosync for hours).
    After a run: if tracked files under services/android_checkin changed -> save the patch to
    STATE/experience-quarantine/ and restore the files. Returns the quarantined files. Experience belongs in
    state/experience-notes.md and is merged into the repo by gideon-dev."""
    import time as _t
    root = root or Path(__file__).resolve().parents[4]
    scope = "services/android_checkin"
    try:
        st = run(["git", "-C", str(root), "status", "--porcelain", "-uno", "--", scope],
                 capture_output=True, text=True, timeout=60)
        files = [ln[3:].strip() for ln in (st.stdout or "").splitlines() if ln.strip()]
        if not files:
            return []
        diff = run(["git", "-C", str(root), "diff", "HEAD", "--", *files], capture_output=True, text=True, timeout=60)
        qdir = STATE / "experience-quarantine"
        qdir.mkdir(parents=True, exist_ok=True)
        out = qdir / f"{_t.strftime('%Y%m%d-%H%M%S')}-{app}-{phase}.patch"
        out.write_text(diff.stdout or "", encoding="utf-8")
        run(["git", "-C", str(root), "checkout", "HEAD", "--", *files], capture_output=True, text=True, timeout=60)
        _log(f"supervisor modified the main worktree {files}; patch saved to {out} and files restored (write experience to state/experience-notes.md)")
        return files
    except Exception as exc:  # a gate error never blocks the flow
        _log(f"worktree quarantine error: {type(exc).__name__}: {exc}")
        return []


def supervise(app: str, phase: str, prompt_file: Path, marker: str, run=None, moments_check=None,
              moments_bark=None) -> bool:
    """Call the supervisor after a flow failure (unified runner: Qwen -> Codex -> Claude). Returns whether it confirmed completion.

    Tiers run one by one: if a previous tier really ran (killed / timed out / no marker) and phase1 moves to the next
    tier, first check on the phone whether today's post exists: posted -> record last_share and succeed, never repost;
    unknown -> conservatively do not repost and alert; only not_posted moves on to the next tier."""
    from gideon.agents.runner import run_agent as runner_run
    real = run is None                              # only real runs quarantine worktree writes (tests that inject run never touch the real repo)
    run = run or (lambda t, chain: runner_run(t, chain=chain))
    try:
        return _supervise(app, phase, prompt_file, marker, run, moments_check, moments_bark)
    finally:
        if real:
            quarantine_tree_writes(app, phase)


def _supervise(app, phase, prompt_file, marker, run, moments_check, moments_bark) -> bool:
    from gideon.agents.runner import AgentTask
    prompt = prompt_file.read_text(encoding="utf-8")
    prompt = (f"[Note] The deterministic flow already ran once and failed (log in state/run_{app}.log). "
              f"Diagnose and fix / rerun following the steps below; on success print {marker} alone on one line.\n"
              "After the flow exits (e.g. exit 42 handoff) the stay-awake lock is released and the screen may be off: "
              "before taking screenshots run `adb shell svc power stayon true` and wake the screen.\n\n") + prompt
    task = AgentTask(name=f"checkin-{app}-{phase}", prompt=prompt, expect="marker", marker=marker,
                     tools="device", timeout_sec=SUPERVISOR_TIMEOUT_S, cwd=BASE, add_dirs=supervisor_dirs())
    acc = None
    ran = False                                    # whether an earlier tier really ran (skipped does not count; it never touched the phone)
    for tier in SUPERVISOR_CHAIN:
        if ran and phase == "phase1":
            if moments_check is None:
                from .moments_check import check_posted_today as moments_check
            verdict = moments_check(app)
            _log(f"Moments check before switching to {tier}: {verdict}")
            if verdict == "posted":
                _log("today's Moments post exists on the phone: no rerun, success")
                state.mark_shared(app)
                return True
            if verdict != "not_posted":
                _log("Moments check inconclusive: treat as possibly posted, no tier switch / repost")
                (moments_bark or _bark_moments_unknown)(app, phase)
                return False
        res = run(task, (tier,))
        acc = _merge(acc, res)
        if res.ok:
            break
        ran = ran or any(a.status != "skipped" for a in res.attempts)
    res = acc
    _log(f"supervisor chain: {res.summary() or '(no attempts)'}")
    _log_attempt_tails(res)                       # keep the failure reason of every tier (including earlier ones)
    if res.text:
        print(res.text, flush=True)
    return bool(res.ok)


def _bark_moments_unknown(app: str, phase: str) -> None:
    try:
        from . import notify
        # Notification text for the owner (Chinese by design).
        r = notify.push(f"{app}打卡:朋友圈是否已发查不到 ⚠️",
                        f"{phase} 重跑前到手机实查朋友圈失败(查不到)。按「可能已发」处理,不重发;"
                        "请 Alex 看一眼朋友圈,没发再手动补。", "checkin.failed")
        _log(f"Bark sent {r}")
    except Exception as exc:
        _log(f"Moments check inconclusive, Bark also failed: {exc}")


def run_agent(app: str, phase: str, prompt_file: Path, success_marker: str, *,
              flow=run_flow, supervisor=supervise, chain_check=check_chain, bark=_bark_chain_down,
              moments_check=None, moments_bark=_bark_moments_unknown) -> int:
    before_share = state.share_epoch(app)
    chain = chain_check()
    if not chain:
        bark(app, phase)
    else:
        _log(f"usable supervisor tiers: {'/'.join(chain)}")

    rc = flow(app, phase)
    if rc == 0:
        _log("flow succeeded directly, no supervisor needed")
        print(success_marker, flush=True)
        return 0
    _log(f"flow failed rc={rc}")
    if _phase_side_effect_succeeded(app, phase, before_share):
        _log("last_share advanced: already posted, no rerun")
        print(success_marker, flush=True)
        return 0
    if phase == "phase1":                          # check the phone before rerunning a publish, to prevent double posting
        if moments_check is None:
            from .moments_check import check_posted_today as moments_check
        verdict = moments_check(app)
        _log(f"Moments check: {verdict}")
        if verdict == "posted":
            _log("today's Moments post exists on the phone: success, not posting again")
            if not _phase_side_effect_succeeded(app, phase, before_share):
                state.mark_shared(app)             # record last_share so after-phase1 accepts it (based on the phone check)
                _log("last_share had not advanced; recorded from the phone check")
            print(success_marker, flush=True)
            return 0
        if verdict != "not_posted":
            _log("Moments check inconclusive: treat as possibly posted, not reposting")
            moments_bark(app, phase)
            return rc or 1
    if not chain:
        _log("supervisor chain unavailable, no fallback")
        return rc or 1
    if supervisor(app, phase, prompt_file, success_marker) or _phase_side_effect_succeeded(
            app, phase, before_share):
        _log("supervisor confirmed completion")
        print(success_marker, flush=True)
        return 0
    _log("supervisor did not confirm completion")
    return rc or 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python3 -m autocheckin.alex_agent")
    parser.add_argument("app", choices=state.list_apps())
    parser.add_argument("phase", choices=("phase1", "phase2"))
    parser.add_argument("prompt_file", type=Path)
    parser.add_argument("success_marker")
    args = parser.parse_args(argv)
    return run_agent(args.app, args.phase, args.prompt_file, args.success_marker)


if __name__ == "__main__":
    sys.exit(main())
