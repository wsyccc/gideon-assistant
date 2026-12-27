# -*- coding: utf-8 -*-
"""Replay stand-in for the pool's judging interface: real `classify_text` / `classify_output` replies are recorded in `tests/fixtures/pool_classify_replay.json`,
tests never reach the pool (network sealed). key = tool name + normalised args; an unrecorded sample fails the assert and says how to record it (⛔ no default "unrecognised" pass: that would turn
"word list does not cover it" into a green test). To record: run once with `GIDEON_POOL_REPLAY_MISS=/tmp/miss.jsonl` to collect the misses, then
`bin/gideon-python tests/poolreplay.py record /tmp/miss.jsonl` (really calls the pool, read-only tools, nothing booked) merges the replies into the replay file.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

REPLAY = Path(__file__).parent / "fixtures" / "pool_classify_replay.json"
TOOLS = ("classify_text", "classify_output")
MISS_ENV = "GIDEON_POOL_REPLAY_MISS"


WALL = "<wall>"
WALL_WINDOW_S = 6 * 3600


def is_wall(now) -> bool:
    """`now` is the wall clock at call time (dispatcher / ask read the banner reset with the real clock): differs every run, recorded as `<wall>` in the key, replies shifted by the recorded interval.
    A fixed-date test clock (far from today) does not count: kept as is in the key, reply times not shifted (tests compare exact values)."""
    return isinstance(now, (int, float)) and not isinstance(now, bool) and abs(now - time.time()) < WALL_WINDOW_S


def key(tool: str, args: dict) -> str:
    """Tool name + normalised args. `tz` is not in the key: it is the calling machine's zone name (varies by test host); replay goes by text / record / `now`
    (only banners without a zone name depend on tz; write the zone into the text when recording those)."""
    return tool + "|" + json.dumps({k: (WALL if k == "now" and is_wall(v) else v) for k, v in args.items() if v is not None and k != "tz"}, ensure_ascii=False, sort_keys=True)


def load() -> dict:
    try:
        return json.loads(REPLAY.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def empty(tool: str) -> dict:
    if tool == "classify_text":
        return {"result": {"kind": "", "kinds": [], "outcome": "", "resets_at": None, "resets_at_iso": "", "lines": {}, "fix": "",
                           "family": "", "scope": "", "tool_429": False}}
    return {"result": {"ok": False, "failure_kind": ""}}


def _rebase(res, at: float, args: dict | None = None):
    """Shift absolute times in the reply (`resets_at`, computed by the pool at recording) to "now": keeps the time left until reset, else recorded times expire.
    With a reference time in the args (`now`) or windows already fixed by the event time (`rate_limits.at`) the times are determined: ⛔ no shift (tests compare exact values)."""
    if args and args.get("now") is not None and not is_wall(args["now"]):
        return res
    rl = res.get("result", {}).get("rate_limits") if isinstance(res, dict) and isinstance(res.get("result"), dict) else None
    if isinstance(rl, dict) and rl.get("at") is not None:
        return res
    if isinstance(res, dict) and isinstance(res.get("result"), dict) and isinstance(res["result"].get("resets_at"), (int, float)):
        delta = round(res["result"]["resets_at"] - at)
        res = json.loads(json.dumps(res))
        now = time.time()
        res["result"]["resets_at"] = now + delta
        res["result"]["resets_at_iso"] = ""
    return res


def make_fake(real_call, table: dict | None = None):
    """Replaces `poolclient.call`: judging tools replay, other tools go to the real function (which the network seal blocks in tests)."""
    table = load() if table is None else table

    def fake(tool, args=None, **kw):
        if tool not in TOOLS:
            return real_call(tool, args, **kw)
        k = key(tool, dict(args or {}))
        if k in table:
            return _rebase(table[k]["res"], table[k]["at"], dict(args or {}))
        miss = os.environ.get(MISS_ENV)
        if miss:
            with open(miss, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"tool": tool, "args": dict(args or {})}, ensure_ascii=False) + "\n")
            return empty(tool)
        raise AssertionError(f"no sample for this call in the pool replay ({tool} {json.dumps(args, ensure_ascii=False)[:160]}):"
                             f"record it (a real reply) as described at the top of tests/poolreplay.py, ⛔ no handwritten fake replies")
    return fake


def record(miss_file: str) -> int:  # manual recording entry (really calls the pool)
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "src"))
    from gideon.agents import poolclient as PC
    table = load()
    n = 0
    for ln in Path(miss_file).read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        req = json.loads(ln)
        k = key(req["tool"], req["args"])
        if k not in table:
            at = time.time()
            args = dict(req["args"])
            if is_wall(args.get("now")):
                args["now"] = at
            table[k] = {"at": at, "res": PC.call(req["tool"], args)}
            n += 1
    REPLAY.parent.mkdir(parents=True, exist_ok=True)
    REPLAY.write_text(json.dumps(table, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"recorded {n}, {len(table)} in total →{REPLAY}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    if len(sys.argv) == 3 and sys.argv[1] == "record":
        sys.exit(record(sys.argv[2]))
    print(__doc__)
