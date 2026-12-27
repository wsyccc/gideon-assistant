# -*- coding: utf-8 -*-
"""Old vs new replay for structured output: run the same inputs through the old way (`run_agent` + required-keys check only) and the new way
(`run_structured`: pydantic validation + re-ask with the reason), and compare parse success rate / model calls (re-asks) / duration. With the real runner this is a real replay (spends pool quota); tests use a fake run_fn.

    bin/gideon-python -m gideon.dev.structured_replay clash [--repeat N]     # clash reply parsing (built-in samples of the owner's phrasing)
    bin/gideon-python -m gideon.dev.structured_replay deals ID [ID…]        # deals extraction: raw messages already in deals_raw on the NAS (first pass only, ⛔ no web enrichment / DB write)

Result table → design doc docs/design/structured-output.md, which is also the manual.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[3]

#: clash reply samples (colloquial replies to a decision card thread): (words, expected choice, expected first stopped day, expected resume day); today = TODAY
# Chinese by design: sample messages in the family's own words.
TODAY = date(2026, 12, 20)
CLASH_BATCH = {"new": {"title": "Mia Reading Club"},
               "clashes": [{"day": "2027-01-11", "new_start": "2027-01-11T15:45:00-08:00", "new_end": "2027-01-11T16:30:00-08:00",
                            "old_uid": "gideon-schoolday-after-2026", "old_title": "After school", "old_start": "2027-01-11T15:00:00-08:00",
                            "old_end": "2027-01-11T17:30:00-08:00", "old_occ": "2027-01-11T15:00", "segment": "after"}]}
CLASH_CASES = [
    ("这周五 12-25 是 After school 最后一天,之后暂时不上", "stop", "2026-12-26", ""),
    ("旧的从 2027-01-11 起停,2027-03-01 恢复", "stop", "2027-01-11", "2027-03-01"),
    ("两个都留着吧", "keep", "", ""),
    ("这门新课不加了", "skip", "", ""),
    ("下周一起不去了,寒假后再上,恢复日还没定", "stop", "2026-12-28", ""),
    ("After school 12-21 起停,1 月 5 号恢复", "stop", "2026-12-21", "2027-01-05"),
    ("嗯先别动,让我想想", "", "", ""),
    ("新课照加,旧的明年 1-11 开始不上", "stop", "2027-01-11", ""),
]


class Meter:
    """Wrap run_agent: `calls` = how many times run_agent ran (re-asks = runs - 1; the first ask after a deals tier switch also counts),
    `model_calls` = how many times each tier really called a model (downgraded ones count, skipped / unavailable do not; unconstrained fallback / retries inside a tier are invisible and not counted), and their durations."""

    def __init__(self, fn: Callable | None = None):
        self.fn, self.calls, self.model_calls, self.seconds, self.backends = fn, 0, 0, 0.0, []

    def __call__(self, task, **kw):
        fn = self.fn
        if fn is None:
            from ..agents.runner import run_agent as fn
        t0 = time.monotonic()
        self.calls += 1
        try:
            res = fn(task, **kw)
            self.backends.append(getattr(res, "backend", "") or "-")
            att = getattr(res, "attempts", None)
            self.model_calls += 1 if att is None else sum(a.status not in ("skipped", "unavailable") for a in att)
            return res
        finally:
            self.seconds += time.monotonic() - t0


def legacy_clash_parse(prompt: str, run_fn: Callable) -> dict | None:
    """The old parse_reply_real: any JSON with the three keys counts as parsed (types / values unchecked, left to check_reply downstream)."""
    from ..agents.runner import AgentTask
    res = run_fn(AgentTask(name="course-clash-reply", prompt=prompt, expect="json", required_keys=("choice", "from", "resume"),
                           tools="none", timeout_sec=120, priority="interactive", think="medium", consult_web=False))
    return res.data if res.ok and isinstance(res.data, dict) else None


def legacy_deals_agent(*, run_agent_fn, log=print, timeout_s: int | None = None):
    """The old deals.extract.make_agent (tier by tier + TIER_TRIES per tier with the reason, required keys + check only)."""
    from ..deals import extract as X
    timeout_s = timeout_s or X.ATTEMPT_TIMEOUT_S

    def agent(text: str, check, keys):
        from ..agents.high import scrub_for_cloud
        from ..agents.runner import REVIEW_CHAIN, AgentTask, active_chain
        text, notes = scrub_for_cloud(text), []
        shape = f"要一个 JSON 对象,键:{'、'.join(keys)}"       # Chinese by design: fed back to the model (Chinese prompt)
        for name in active_chain(REVIEW_CHAIN):
            for k in range(X.TIER_TRIES):
                if name == "claude" and len(text.encode()) > X.PROMPT_MAX_BYTES:
                    notes.append(f"{name}: prompt too large, not called")
                    break
                task = AgentTask(name="deals-extract", prompt=text, expect="json", required_keys=tuple(keys), tools="none",
                                 timeout_sec=timeout_s, priority="background", tier="default", max_claude_attempts=2)
                res = run_agent_fn(task, chain=(name,))
                st = res.attempts[-1].status if res.attempts else ""
                if res.ok:
                    why = check(res.data)
                    if not why:
                        return res.data, f"{name} extraction" + (f" (attempt {k + 1})" if k else "")
                elif st == "invalid_output":
                    why = shape
                else:
                    notes.append(f"{name}:{res.summary()}"[:200])
                    break
                notes.append(f"{name}: invalid ({why})"[:200])
                text = X._retry_note(text, scrub_for_cloud(why))
        log(f"model extraction failed: {';'.join(notes)}")
        return None, ";".join(notes) or "no usable model tier"
    return agent


def _conflict_module():
    sys.path[:0] = [str(ROOT / "services"), str(ROOT / "src")]
    from course_change import conflict
    return conflict


def replay_clash(cases=CLASH_CASES, repeat: int = 1, run_fn: Callable | None = None) -> dict:
    """Each sample: parsed `repeat` times old / new; success = the parsed dict passes `check_reply` and choice / dates equal the expectation (for "cannot tell" samples, expected choice is empty: only an undecidable result is right)."""
    C = _conflict_module()
    out = {"old": [], "new": []}
    for text, ch, a, r in cases:
        prompt = C.build_reply_prompt(text, CLASH_BATCH, TODAY)
        for _ in range(repeat):
            for side in ("old", "new"):
                m = Meter(run_fn)
                t0 = time.monotonic()
                if side == "old":
                    data = legacy_clash_parse(prompt, m)
                else:
                    data = _new_clash_parse(C, prompt, m)
                val, _why = C.check_reply(data, TODAY)
                if ch == "":
                    good = data is not None and (data.get("choice") or "") == "" and val is None      # "cannot tell" must really parse to an empty choice (whole chain failed / unparseable ≠ correct)
                else:
                    got = (val or {}).get("range") or {}
                    good = bool(val) and val.get("choice") == ch and (ch != "stop" or (got.get("from", "") == a and got.get("resume", "") == r))
                out[side].append({"case": text[:24], "parsed": data is not None, "good": good, "calls": m.calls, "model_calls": m.model_calls, "backends": m.backends,
                                  "seconds": round(time.monotonic() - t0, 1)})
    return {k: summarize(v) | {"rows": v} for k, v in out.items()}


def _new_clash_parse(C, prompt: str, run_fn) -> dict | None:
    from ..agents.runner import AgentTask, run_structured
    res = run_structured(AgentTask(name="course-clash-reply", prompt=prompt, expect="json", tools="none", timeout_sec=120,
                                   priority="interactive", think="medium", consult_web=False), C.ClashReply, run_fn=run_fn)
    return res.value.model_dump(by_alias=True) if res.ok else None


def summarize(rows: list[dict]) -> dict:
    n = len(rows) or 1
    return {"n": len(rows), "parsed": sum(r["parsed"] for r in rows), "good": sum(r["good"] for r in rows),
            "good_rate": round(sum(r["good"] for r in rows) / n, 2), "calls": sum(r["calls"] for r in rows), "model_calls": sum(r.get("model_calls", r["calls"]) for r in rows),
            "reasks": sum(max(0, r["calls"] - 1) for r in rows), "seconds": round(sum(r["seconds"] for r in rows), 1)}


def replay_deals(ids: list[int], run_fn: Callable | None = None, log=lambda m: None) -> dict:
    """Deals extraction: each raw message (deals_raw on the NAS) goes through the first pass once with the old / new agent (⛔ no enrich / read_article: no web enrichment, no DB write). Success = ok, plus offer count."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("deals_ingest", ROOT / "services" / "deals_kb" / "ingest.py")
    IG = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(IG)
    from ..deals import extract as X
    from ..deals import kb as K
    from ..deals import raw as R
    kb = K.default_kb()
    if kb is None:
        raise SystemExit("cannot connect to the gideon DB on the NAS")
    store = R.RawStore(kb.pg, kb.schema)
    out = {"old": [], "new": []}
    for rid in ids:
        row = store.get(rid)
        if row is None:
            raise SystemExit(f"no #{rid}")
        mats = X.cloud_safe(IG.materials_of(row))
        for side in ("old", "new"):
            m = Meter(run_fn)
            ag = (legacy_deals_agent(run_agent_fn=m, log=log) if side == "old" else X.make_agent(run_agent_fn=m, log=log))
            t0 = time.monotonic()
            rec = X.extract(mats, agent=ag, cat=kb.cat, known=IG.known_for(kb, mats), today=date.today(), enrich=None,
                            note_jargon=False, log=log)
            out[side].append({"case": f"#{rid}", "parsed": bool(rec["ok"]), "good": bool(rec["ok"]), "calls": m.calls, "model_calls": m.model_calls, "backends": m.backends,
                              "seconds": round(time.monotonic() - t0, 1), "offers": len(rec.get("offers") or []), "note": rec.get("note", "")})
    return {k: summarize(v) | {"rows": v} for k, v in out.items()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="structured_replay", description="old vs new replay for structured output (real runner, spends pool quota)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("clash", help="clash reply parsing")
    c.add_argument("--repeat", type=int, default=1)
    d = sub.add_parser("deals", help="deals extraction (raw message ids from deals_raw on the NAS)")
    d.add_argument("ids", type=int, nargs="+")
    a = ap.parse_args(argv)
    res = replay_clash(repeat=a.repeat) if a.cmd == "clash" else replay_deals(a.ids, log=lambda m: print(m, file=sys.stderr))
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
