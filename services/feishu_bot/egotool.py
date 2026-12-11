# -*- coding: utf-8 -*-
"""ego browser tool for repair sessions: `bin/gideon-python -m feishu_bot.egotool '<steps JSON>'` (PYTHONPATH=services).

Connects over an ssh tunnel to the dedicated ego instance on friday (login state lives in its cookies; the owner signs in to e.g. the Lark developer console once), opens its own tab and runs the steps,
**always closing the tab, success or failure** (owned_tab's finally = task.finish). One call = one tab; multi-step work is one steps array.
Steps: {"open": url} {"text": true} {"eval": js} {"click": "<JS expression returning the element>"} {"wait": seconds} {"shot": true} (returns byte count only).
Output: one JSON line: {"ok", "results":[…], "error"}.
"""
from __future__ import annotations

import json
import sys
import time

FRIDAY_SSH, CDP_PORT = "friday", 9333
MAX_OUT = 6000


def run_steps(page, steps: list, sleep=time.sleep) -> dict:
    results: list = []
    for i, st in enumerate(steps):
        try:
            if "open" in st:
                page.navigate(str(st["open"]), settle=float(st.get("settle", 4)))
                results.append({"open": st["open"]})
            elif "text" in st:
                results.append({"text": str(page.evaluate("document.body.innerText") or "")[:MAX_OUT]})
            elif "eval" in st:
                results.append({"eval": str(page.evaluate(str(st["eval"])))[:MAX_OUT]})
            elif "click" in st:
                page.click(str(st["click"]))
                results.append({"click": "ok"})
            elif "wait" in st:
                sleep(min(float(st["wait"]), 30))
                results.append({"wait": st["wait"]})
            elif "shot" in st:
                results.append({"shot_bytes": len(page.screenshot_png())})
            else:
                return {"ok": False, "results": results, "error": f"step {i} not recognized: {list(st)}"}
        except Exception as e:  # noqa: BLE001 -- reported back to the repair session so it can try another approach
            return {"ok": False, "results": results, "error": f"step {i} failed: {type(e).__name__}: {str(e)[:200]}"}
    return {"ok": True, "results": results, "error": ""}


def parse(arg: str) -> list | None:
    try:
        steps = json.loads(arg)
    except ValueError:
        return None
    ok = isinstance(steps, list) and steps and all(isinstance(s, dict) for s in steps)
    return steps if ok else None


def real_session(steps: list) -> dict:
    from klasso_watch import cdp
    with cdp.tunnel(FRIDAY_SSH, CDP_PORT) as port:
        cdp.patrol(port, lambda m: print(m, file=sys.stderr))   # stdout carries only the JSON result (tabs logged each round)
        with cdp.owned_tab(port, "about:blank", task="fix-session") as pg:
            return run_steps(pg, steps)


def main(argv: list | None = None, *, session=real_session) -> int:
    a = argv if argv is not None else sys.argv[1:]
    steps = parse(a[0]) if a else None
    if steps is None:
        print(json.dumps({"ok": False, "error": "argument must be a JSON array of steps (one object each)"}, ensure_ascii=False))
        return 2
    try:
        out = session(steps)
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "results": [], "error": f"ego unreachable or tab failed: {type(e).__name__}: {str(e)[:200]}"}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
