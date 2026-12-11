"""Check on the phone whether today's Moments post already exists. Read-only: open WeChat Moments -> screenshot ->
read the image; never taps publish or changes anything.

Three verdicts: posted (posted today) / not_posted (confirmed not posted) / unknown (cannot tell).
unknown is always treated conservatively as "possibly posted": callers do not repost and alert the owner.
WeChat hides its UI from uiautomator, so the image is read by `reader` (default: the gideon.agents.runner read tier
looks at the screenshot; tests inject a fake reader / fake adb).
"""
from __future__ import annotations

import datetime as dt
import re
import sys
import time
from pathlib import Path

#: Repo src (where gideon.agents.runner lives). When moments_check runs on its own (not via alex_agent) there is no
#: PYTHONPATH=src, and `import gideon` would raise ModuleNotFoundError -- previously swallowed into an always-unknown.
REPO_SRC = str(Path(__file__).resolve().parents[4] / "src")

POSTED, NOT_POSTED, UNKNOWN = "posted", "not_posted", "unknown"
_VERDICT = re.compile(r"^\s*[*`]*(POSTED_TODAY|NOT_POSTED_TODAY|UNKNOWN)[*`]*\s*$", re.M)
_MAP = {"POSTED_TODAY": POSTED, "NOT_POSTED_TODAY": NOT_POSTED, "UNKNOWN": UNKNOWN}


def parse_verdict(text: str) -> str:
    """Take the last verdict word on a line of its own; none = unknown."""
    found = _VERDICT.findall(text or "")
    return _MAP[found[-1]] if found else UNKNOWN


def open_moments_and_shot(adb, cfg: dict, path) -> None:
    """Cold-start WeChat -> Discover -> Moments -> screenshot. Read-only actions."""
    c = cfg["coords"]
    adb.wake()                       # the screen is often off (captures all black): wake + unlock first; failure raises = unknown
    try:
        adb.launch("com.tencent.mm", 8)
        adb.tap2(*c["wx_discover"])
        time.sleep(2)
        adb.tap(*c["wx_moments"])
        time.sleep(5)
        adb.swipe(540, 1500, 540, 1100, 400)     # scroll up 400 px to reveal the newest post's time (fixed framing, see AGENT.md)
        time.sleep(1)
        adb.screencap(path)
    finally:
        adb.release_stayon()


def _runner():
    """(AgentTask, run_agent); adds src to sys.path if missing."""
    if REPO_SRC not in sys.path:
        sys.path.insert(0, REPO_SRC)
    from gideon.agents.runner import AgentTask, run_agent
    return AgentTask, run_agent


def vision_reader(shot, app: str, hint: str):
    """Default reader: runner codex -> claude on the read tier looks at the screenshot and returns a verdict word.
    Import / read failures raise; check_posted_today logs the reason and returns unknown (no silent empty string)."""
    AgentTask, run_agent = _runner()
    shot = Path(shot)
    today = dt.date.today()
    prompt = (f"Read the file {shot.name} (a WeChat Moments screenshot, read-only). Today is {today:%Y-%m-%d}. "
              f"Decide whether the phone owner has already posted the {app} check-in post today ({hint}; relative "
              "times such as 刚刚 / X分钟前 / X小时前 that fall within today count as today). Output exactly one word on "
              "a line of its own: POSTED_TODAY / NOT_POSTED_TODAY / UNKNOWN (unclear, not a Moments page, or "
              "undecidable -> UNKNOWN).")
    task = AgentTask(name=f"moments-check-{app}", prompt=prompt, expect="text",
                     tools="read", timeout_sec=300, cwd=shot.parent)
    res = run_agent(task, chain=("codex", "claude"))
    text = getattr(res, "text", "") or ""
    if not text:
        raise RuntimeError(f"image read returned nothing: {res.summary() if hasattr(res, 'summary') else res}")
    return text


def check_posted_today(app: str, *, adb=None, reader=None, log=print) -> str:
    """Check on the phone whether today's Moments post exists. Any error = unknown."""
    from . import state
    from .adb import SHOTS, Adb
    try:
        cfg = state.load_config(app)
        adb = adb or Adb()
        SHOTS.mkdir(parents=True, exist_ok=True)
        shot = SHOTS / f"{app}_moments_check.png"
        open_moments_and_shot(adb, cfg, shot)
        hint = {"wukong": "the post contains an s.wukongedu.net link / a Wukong poster",
                "wandou": "a Wandou (VIPTHINK) poster"}.get(app, app)
        text = (reader or vision_reader)(shot, app, hint)
        v = parse_verdict(text)
        if v == UNKNOWN:
            log(f"no verdict word in the reader reply, tail: {(text or '')[-200:]!r}")
    except Exception as exc:
        log(f"Moments check error: {type(exc).__name__}: {exc}")
        v = UNKNOWN
    log(f"Moments check ({app}): {v}")
    return v
