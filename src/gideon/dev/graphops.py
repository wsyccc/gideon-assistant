# -*- coding: utf-8 -*-
"""LangGraph checkpoint ops: `bin/gideon-dev graph status|prune|selftest` (docs/design/graph-checkpoint.md).

- status: thread counts per state in the registry + number of threads with checkpoints;
- prune: delete checkpoints of threads done for [graph].keep_done_days days (timer wrapper graph-prune-server; lists only by default);
- selftest: runs a sample graph with an interrupt against the real DB on this machine: child A runs to the interrupt then gets SIGKILL, child B
  resumes with Command(resume) to the end, child C triggers the same business id again (must return as is, no rerun); each side-effect node writes a line to a count file,
  finally read back the registry / checkpoint tables, assert each side effect happened once, and delete the selftest thread by default.
"""
from __future__ import annotations

import json
import os
import queue
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import TypedDict

from ..adapters import flowgraph as FG

SELFTEST_FLOW = "graph-selftest"
READY = "GRAPH-SELFTEST-READY"


class SelfState(TypedDict, total=False):
    item: str
    prepared: bool
    answer: str
    applied: str


def selftest_app(saver, counter: Path):
    """prepare (side effect) → wait for a decision (interrupt) → apply (side effect). Side effect = append a line to the count file (a replay adds one more)."""
    def prepare(s):
        with counter.open("a", encoding="utf-8") as f:
            f.write(f"prepare {s['item']}\n")
        return {"prepared": True}

    def ask(s):
        return {"answer": FG.interrupt({"question": f"do {s['item']}?"})}

    def apply(s):
        with counter.open("a", encoding="utf-8") as f:
            f.write(f"apply {s['item']} {s['answer']}\n")
        return {"applied": s["answer"]}

    return FG.build(SelfState, {"prepare": prepare, "ask": ask, "apply": apply}, entry="prepare",
                    edges=[("prepare", "ask"), ("ask", "apply"), ("apply", FG.END)], checkpointer=saver,
                    name=SELFTEST_FLOW)


def child(phase: str, biz: str, counter: Path) -> int:
    """Child: start runs to the interrupt, prints READY and waits to be killed; resume continues; again re-triggers. Result is one JSON line."""
    with FG.pg_checkpointer(SELFTEST_FLOW) as cp:
        app = selftest_app(cp, counter)
        if phase == "resume":
            r = FG.run_thread(app, SELFTEST_FLOW, biz, resume="do")
        else:
            r = FG.run_thread(app, SELFTEST_FLOW, biz, {"item": biz})
        print(json.dumps({"phase": phase, "status": r.status, "ran": r.ran, "interrupts": r.interrupts,
                          "values": r.values}, ensure_ascii=False), flush=True)
        if phase == "start":
            print(READY, flush=True)
            time.sleep(600)                      # wait for the parent's SIGKILL (simulates a pm2 restart / killed process)
    return 0


def _spawn(phase: str, biz: str, counter: Path, root: Path, err: Path) -> subprocess.Popen:
    """Child stderr goes to a file (⛔ an unread pipe fills up and stalls the child)."""
    env = {**os.environ, "PYTHONPATH": f"{root / 'src'}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"}
    with err.open("a", encoding="utf-8") as ef:
        return subprocess.Popen([sys.executable, "-m", "gideon.dev.graphops", phase, biz, str(counter)], cwd=root,
                                env=env, stdout=subprocess.PIPE, stderr=ef, text=True, stdin=subprocess.DEVNULL)


def _last_json(text: str) -> dict:
    rows = [ln for ln in (text or "").splitlines() if ln.startswith("{")]
    return json.loads(rows[-1]) if rows else {}


def _until_ready(p: subprocess.Popen, timeout: float) -> tuple[str, bool]:
    """Read child stdout up to READY; readline blocks, so read in a thread while the main thread waits to a deadline (don't hang with a stuck child)."""
    q: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [q.put(ln) for ln in p.stdout] + [q.put(None)], daemon=True).start()
    seen, deadline = "", time.time() + timeout
    while time.time() < deadline:
        try:
            ln = q.get(timeout=max(0.1, deadline - time.time()))
        except queue.Empty:
            break
        if ln is None:
            break
        if ln.strip() == READY:
            return seen, True
        seen += ln
    return seen, False


def _kill(p: subprocess.Popen) -> None:
    if p.poll() is None:
        p.send_signal(signal.SIGKILL)
    p.wait(timeout=10)


def selftest(root: Path, *, keep: bool = False, timeout: float = 120) -> dict:
    """One run against the real DB; returns each step's result + read-back. ok per `judge`. Whatever goes wrong, kill the children, delete the temp dir, remove the selftest thread (unless --keep)."""
    biz = time.strftime("st-%Y%m%d-%H%M%S-") + secrets.token_hex(3)     # two selftests in the same second don't share a thread
    tmp = Path(tempfile.mkdtemp(prefix="graph-selftest-"))
    counter, err = tmp / "effects.log", tmp / "stderr.log"
    rep: dict = {"thread_id": f"{SELFTEST_FLOW}:{biz}", "steps": []}
    procs: list[subprocess.Popen] = []
    try:
        a = _spawn("start", biz, counter, root, err)
        procs.append(a)
        first, ready = _until_ready(a, timeout)
        _kill(a)                                 # a real kill: SIGKILL, no chance to clean up
        rep["steps"].append({**_last_json(first), "ready": ready, "killed": a.returncode == -signal.SIGKILL})
        for phase in ("resume", "again"):
            if not ready:
                break
            p = _spawn(phase, biz, counter, root, err)
            procs.append(p)
            try:
                out, _ = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill(p)
                out = ""
            rep["steps"].append({**_last_json(out), "rc": p.returncode})
        rep["effects"] = counter.read_text(encoding="utf-8").splitlines() if counter.exists() else []
        if err.exists() and not judge_steps(rep):
            rep["stderr"] = err.read_text(encoding="utf-8", errors="replace")[-800:]
    finally:
        for p in procs:
            _kill(p)
        shutil.rmtree(tmp, ignore_errors=True)
        try:                                     # read-back / thread removal failing ⛔ must not mask the original exception
            with FG.pg_checkpointer("graph-ops", root=root) as cp:
                rep["readback"] = cp.readback(rep["thread_id"])
                if not keep:
                    cp.delete_thread(rep["thread_id"])
                    rep["cleaned_left"] = cp.forget(rep["thread_id"], any_status=True)
        except Exception as e:  # broad catch on purpose: only record cleanup failures, ⛔ don't mask the original exception
            rep["readback_error"] = f"{type(e).__name__}: {str(e)[:300]}"
        rep["ok"] = judge(rep, biz)
    return rep


def judge_steps(rep: dict) -> bool:
    s = rep.get("steps", [])
    return bool(len(s) == 3 and s[0].get("status") == "interrupted" and s[0].get("killed")
                and s[1].get("status") == "done" and (s[1].get("values") or {}).get("applied") == "do"
                and s[2].get("status") == "done" and s[2].get("ran") is False)


def judge(rep: dict, biz: str) -> bool:
    """The killed step stopped at the interrupt and was really SIGKILLed; resume ran to done using the decision; re-trigger didn't run; each side effect once; table reads done."""
    return bool(judge_steps(rep) and rep.get("effects") == [f"prepare {biz}", f"apply {biz} do"]
                and ((rep.get("readback") or {}).get("thread") or {}).get("status") == "done")


def status(root: Path) -> dict:
    with FG.pg_checkpointer("graph-ops", root=root) as cp:
        return cp.counts()


def prune(root: Path, *, days: int | None, execute: bool) -> dict:
    from ..adapters import graphpg as GP
    keep = days if days is not None else GP.load(root).keep_done_days
    with FG.pg_checkpointer("graph-prune", root=root) as cp:
        out = FG.prune_done(cp, keep, execute=execute)
    return {"days": keep, "execute": execute, **out}


def summarize_prune(rep: dict) -> str:
    verb = "deleted" if rep["execute"] else "would delete (dry run)"
    line = f"checkpoint prune: {len(rep['candidates'])} done for {rep['days']}+ days, {verb} {len(rep['deleted']) if rep['execute'] else len(rep['candidates'])}"
    if rep["left"]:
        line += f"; not fully deleted {rep['left']}"
    if rep["busy"]:
        line += f"; skipped while running {rep['busy']}"
    if rep.get("changed"):
        line += f"; ran again after listing, not deleted {rep['changed']}"
    if rep.get("errors"):
        line += f"; errors {rep['errors']}"
    return line


if __name__ == "__main__":                       # child-process entry of selftest
    raise SystemExit(child(sys.argv[1], sys.argv[2], Path(sys.argv[3])))
