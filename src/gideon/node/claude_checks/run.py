# -*- coding: utf-8 -*-
"""Entry point of the global Claude checks: `run.py <check name>`, stdin = Claude Code hook payload.

Runs on the target machine's own /usr/bin/python3, standard library only. Reads: payload, transcript files, process table. ⛔ Judges only, never changes, runs no command sample.
Contract: deny = stderr + rc 2; block (Stop-type) = stdout `{"decision":"block",…}` + rc 0; allow = rc 0.
A check failing itself (import error / exception) -> write broken.log + tell the session, rc 0: does not block, but ⛔ never silent.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))        # ⛔ realpath: tool paths in prompts must stay under current/
STDIN_CAP = 1 << 22

sys.path.insert(0, os.path.join(HERE, "lib"))
sys.path.insert(0, HERE)


def _alarm(name):
    import registry
    err = traceback.format_exc()
    try:
        d = os.path.join(os.path.expanduser("~"), registry.STATE_REL)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "broken.log"), "a", encoding="utf-8") as fh:
            fh.write("%d %s %s\n" % (time.time(), name, err.strip().splitlines()[-1][:300]))
    except OSError:
        pass
    sys.stderr.write("[gideon-claude-checks] %s failed:\n%s" % (name, err))
    try:
        event = registry.check(name)["slots"][0][0]
    except StopIteration:
        event = ""
    print(registry.alarm_json(name, event))
    return 0


def main(argv):
    name = argv[0] if argv else ""
    try:
        try:
            data = json.loads(sys.stdin.read(STDIN_CAP) or "{}")
        except ValueError:
            return 0                                      # unreadable payload -> allow (same as the original)
        if not isinstance(data, dict):
            return 0
        import checks
        verdict = checks.CHECKS[name](data, os.environ)
    except Exception:
        return _alarm(name)
    if verdict is None:
        return 0
    action, text = verdict
    if action == "block":
        print(json.dumps({"decision": "block", "reason": text}, ensure_ascii=False))
        return 0
    sys.stderr.write(text if text.endswith("\n") else text + "\n")
    return 2 if action == "deny" else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
