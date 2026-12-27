# -*- coding: utf-8 -*-
"""Conversation distillation: extract Alex's conventions / decisions / facts from personal sessions as knowledge-card
candidates.

## Deterministic part (code)
- Only personal sessions under `~/Personal` (or named); personal projects / dispatch sessions additionally recognized by the archive ⛔ are not distilled (their user
  messages are task briefs written by the dispatcher, not Alex's words); only Alex's own messages (user text), never tool output;
- watermark: `<state>/sessions/distilled.json` maps session id -> file size at distill time; unchanged size = skip;
- candidates go to `<state>/sessions/candidates.jsonl`, each tagged with its source `session_id` (+ engine);
- dedup: dropped when word overlap (`similar`) with an existing knowledge card or candidate >= threshold.
  ⛔ Never writes knowledge/ directly — a human / gideon-dev reviews candidates and files them with `knowledge add`.

## Agent part
Only the step "which of these statements are worth remembering long-term" goes through
`gideon.agents.runner.run_agent` (qwen -> codex -> claude). The prompt is Chinese because the input messages and the
resulting knowledge are Chinese.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..agents.runner import AgentTask, run_agent
from ..dev import knowledge as K
from . import archive as A

MAX_CHARS = 24_000           # max chars of Alex's messages fed to the model per session (newest part)
MIN_CHARS = 200              # sessions shorter than this have nothing worth distilling
SIM_THRESHOLD = 0.5
KINDS = ("fact", "decision", "preference", "howto", "pitfall")

PROMPT = """下面是 Alex 在一次开发 / 讨论会话里说的话(只含他的发言,按时间排列)。
请提炼其中**值得长期记住**的:他的口径(偏好 / 原则)、做过的决定、明确的事实(设备 / 账号 / 家里情况 / 约定)。
不要提一次性的操作指令、闲聊、已经完成的具体任务细节;拿不准就不提。最多 {n} 条。

发言:
{text}

只输出一个 JSON 对象:{{"candidates": [{{"title": "一句话标题", "summary": "一两句,自包含,别用代词指代对话", "kind": "fact|decision|preference|howto|pitfall", "quote": "支撑它的 Alex 原话片段(≤80 字)"}}]}};没有就给空数组。"""


def user_texts(p: Path) -> list[str]:
    """Alex's own messages in a Claude session (skipping meta messages, tool results, system injections)."""
    out: list[str] = []
    try:
        with p.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(d, dict) or d.get("type") != "user" or d.get("isMeta"):
                    continue
                c = (d.get("message") or {}).get("content")
                if isinstance(c, list):
                    c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
                if isinstance(c, str) and c.strip() and not c.lstrip().startswith(("<", "Caveat:")):
                    out.append(c.strip())
    except OSError:
        pass
    return out


def similar(a: str, b: str) -> float:
    ta, tb = K._terms(a), K._terms(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "sessions"


def load_candidates(path: Path) -> list[dict]:
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(d, dict):
                out.append(d)
    except OSError:
        pass
    return out


def is_duplicate(text: str, cards: list, existing: list[dict]) -> str:
    """Return a description of the colliding entry; "" = not a duplicate."""
    for c in cards:
        if similar(text, f"{c.title} {c.summary}") >= SIM_THRESHOLD:
            return f"knowledge:{c.expert}/{c.slug}"
    for e in existing:
        if similar(text, f"{e.get('title', '')} {e.get('summary', '')}") >= SIM_THRESHOLD:
            return f"candidate:{e.get('session_id', '?')}"
    return ""


def _valid(c: object) -> bool:
    return (isinstance(c, dict) and all(isinstance(c.get(k), str) and c[k].strip() for k in ("title", "summary"))
            and c.get("kind", "fact") in KINDS)


def distill(home: Path, sdir: Path, *, overrides: dict[str, str] | None = None, limit: int = 5,
            max_per_session: int = 5, dry_run: bool = False,
            run_agent_fn: Callable = run_agent, cards: list | None = None) -> dict:
    """Process at most `limit` new / grown personal Claude sessions."""
    mark_path, cand_path = sdir / "distilled.json", sdir / "candidates.jsonl"
    try:
        marks = json.loads(mark_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        marks = {}
    cards = K.load() if cards is None else cards
    existing = load_candidates(cand_path)
    rep: dict = {"sessions": 0, "added": [], "duplicates": [], "failed": {}, "skipped_short": 0}
    roots = A.Roots()                        # empty: don't accept the extra personal projects the archive recognizes
    mine = [s for s in A.discover(home, roots)          # filter before stat: a session we shouldn't read being deleted ⛔ must not fail the whole run
            if s.engine == "claude" and not s.private
            and A.classify(s.cwd, home, overrides, s.session_id, s.hint, roots) == A.PERSONAL]
    for s in sorted(mine, key=lambda s: s.path.stat().st_mtime, reverse=True):
        size = s.path.stat().st_size
        if marks.get(s.session_id) == size:
            continue
        if rep["sessions"] >= limit:
            break
        text = "\n---\n".join(user_texts(s.path))
        if len(text) < MIN_CHARS:
            rep["skipped_short"] += 1
            marks[s.session_id] = size
            continue
        rep["sessions"] += 1
        if dry_run:
            continue
        res = run_agent_fn(AgentTask(name="session-distill",
                                     prompt=PROMPT.format(n=max_per_session, text=text[-MAX_CHARS:]),
                                     expect="json", required_keys=("candidates",), tools="none", priority="background"))
        raw = (res.data or {}).get("candidates") if res.ok else None
        if not isinstance(raw, list):
            rep["failed"][s.session_id] = res.summary() if not res.ok else "candidates is not a list"
            continue                                   # ⛔ do not advance the watermark: retry next round
        for c in raw[:max_per_session]:
            if not _valid(c):
                continue
            dup = is_duplicate(f"{c['title']} {c['summary']}", cards, existing)
            if dup:
                rep["duplicates"].append({"title": c["title"], "of": dup})
                continue
            row = {"title": c["title"].strip(), "summary": c["summary"].strip(), "kind": c.get("kind", "fact"),
                   "quote": str(c.get("quote", ""))[:160], "session_id": s.session_id, "engine": s.engine,
                   "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            existing.append(row)
            cand_path.parent.mkdir(parents=True, exist_ok=True)
            with cand_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            rep["added"].append({"title": row["title"], "session_id": s.session_id})
        marks[s.session_id] = size
    if not dry_run:
        sdir.mkdir(parents=True, exist_ok=True)
        tmp = mark_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(marks), encoding="utf-8")
        os.replace(tmp, mark_path)
    return rep
