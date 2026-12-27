# -*- coding: utf-8 -*-
"""Blocked backlog items unblock themselves. Spec `docs/design/backlog-unblock.md`.

Problems this fixes: (1) items blocked on a dependency stay blocked long after it is done, nobody lifts them;
(2) the condition of a "等实测" (awaiting live test) block is already met by a receipt, nobody checks, it stays stuck for weeks.

One round a day (`bin/gideon-dev backlog unblock --execute`, scheduled job backlog-unblock, server — executor receipts are on server):
- **Dependency items** (latest block reason names a dependency, `DEP_RE`, including "dependency X is blocked" written by
  `dispatch._propagate_blocked_deps`): all dependencies done **after** the block and not parked unverified by the dispatcher → reopen,
  noted as auto-unblocked; auto items return to the dispatch queue after reopen (`dispatch.next_item` picks auto + open).
  A dropped dependency → push Alex once (drop this item or change the dependency), note `〔已通知〕`, don't push again.
- **Awaiting-live-test items** (latest block reason starts with "等实测", or a criterion was added after the block): the criterion is `〔判据 …〕` in the block reason or a later note (`parse_criterion`):
  - `cap=<capability> [actor=<identity>] [principal=<kind or kind:id>]`: a local executor receipt of this capability, succeeded, not earlier than the block,
    with matching actor / principal → met;
  - `run="<read-only capability> k=v …" expect="<substring>"`: run `bin/gideon run` once; rc 0 and output contains expect → met.
  Met → pass the done evidence gates with the receipt (`done_gates`, same as `backlog done`) and auto-done; gates refuse (e.g. doctor items need a real finding id) → push Alex
  one "met, can close" and note `〔已推可关〕`. No / unjudgeable criterion and blocked `REMIND_DAYS` days → push one reminder (saying the
  step Alex has to do), note `〔已提醒〕`. Criterion present but not met yet → wait (judgeable, so not "unjudgeable").
- Other blocks (main session etc.) are left alone.

Idempotent: push request_id comes from item + action + block time (the executor only replays the same id); mark notes only count after the latest block,
so a new block recounts. All backlog writes go through `Backlog.transition` and are checked with `read_back`; not in the DB (went to outbox) → pending, judged again next round.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

DEP_RE = re.compile(r"(?:依赖(?:的排期)?|先修|先做|等|dependency)\s*(bl-[0-9a-f]{8})")
TAG_RE = re.compile(r"〔判据\s+([^〕]+)〕")
LIVE = "等实测"
REMIND_DAYS = 7
MARK_REMIND, MARK_DROP, MARK_READY = "〔已提醒〕", "〔已通知〕", "〔已推可关〕"
CATEGORY = "dispatch"
STEP_MAX = 240
FETCH_FAIL = "can't fetch"     # words in donelanded's refusal when it can't fetch origin (can't judge; not this item's fault)
CRIT_KEYS = ("cap", "actor", "principal", "run", "expect")
NO_CODE = "no code commit"
RID_PREFIX = "unblock-"       # receipts of this module's own pushes (reminder / can-close): must not satisfy criteria like cap=notify.owner_push
PUSH_OK = ("succeeded", "unknown")     # unknown = may have been pushed: don't push again, still set the mark (note says outcome unknown)


class CriterionError(ValueError):
    pass


@dataclass(frozen=True)
class Criterion:
    cap: str = ""
    actor: str = ""
    principal: str = ""
    run: str = ""
    expect: str = ""

    def text(self) -> str:
        parts = [f"{k}={shlex.quote(getattr(self, k))}" for k in CRIT_KEYS if getattr(self, k)]
        return "〔判据 " + " ".join(parts) + "〕"


def parse_criterion(spec: str, registry=None) -> Criterion:
    """`cap=… actor=… principal=…` or `run="<read-only capability> k=v" expect="…"` → Criterion; bad syntax raises CriterionError.
    With a registry, also check the capability is registered (run's must be kind=read: the daily job runs it, never a write)."""
    try:
        toks = shlex.split(spec)
    except ValueError as e:
        raise CriterionError(f"unbalanced quotes in criterion: {e}") from None
    kv: dict[str, str] = {}
    for t in toks:
        k, sep, v = t.partition("=")
        if not sep or k not in CRIT_KEYS or not v.strip():
            raise CriterionError(f"criterion only accepts {'/'.join(CRIT_KEYS)}=value, got {t!r}")
        if k in kv:
            raise CriterionError(f"criterion {k} given twice")
        kv[k] = v.strip()
    c = Criterion(**kv)
    if bool(c.cap) == bool(c.run):
        raise CriterionError("criterion is either cap=<capability> (by receipt) or run=\"<read-only capability> k=v\" expect=… (by readback), exactly one")
    if c.run and not c.expect:
        raise CriterionError("a run criterion needs expect=<text that must appear in the output>")
    if c.cap and c.expect:
        raise CriterionError("expect goes with run only")
    if c.run and (c.actor or c.principal):
        raise CriterionError("actor / principal go with cap only")
    if c.run:
        try:
            argv = shlex.split(c.run)
        except ValueError as e:
            raise CriterionError(f"unbalanced quotes in run: {e}") from None
        if not argv or any(a.startswith("-") for a in argv) or any("=" not in a for a in argv[1:]):
            raise CriterionError("run only takes \"<read-only capability> k=v …\", no --options")
    if registry is not None:
        cap_id = c.cap or shlex.split(c.run)[0]
        cap = registry.capability(cap_id)
        if cap is None:
            raise CriterionError(f"capability {cap_id} is not registered")
        if c.run and cap.kind != "read":
            raise CriterionError(f"run criteria allow read-only capabilities only, {cap_id} is {cap.kind}")
    return c


def with_criterion(text: str, spec: str, registry=None) -> str:
    """The block / note text followed by the normalized `〔判据 …〕` (validated first)."""
    return (text.rstrip() + " " if text.strip() else "") + parse_criterion(spec, registry).text()


# ---------------------------------------------------------------- judging (pure functions)

def _ts(iso: str) -> float | None:
    try:
        d = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def last_block(it) -> tuple[int, str, str] | None:
    """(log index, time, reason) of the latest block; none → None."""
    for i in range(len(it.log) - 1, -1, -1):
        t = str(it.log[i].get("text", ""))
        if t.startswith("block:"):
            return i, str(it.log[i].get("at", "")), t[len("block:"):]
    return None


def _after(it, idx: int) -> list[str]:
    return [str(e.get("text", "")) for e in it.log[idx + 1:]]


def has_mark(it, idx: int, mark: str) -> bool:
    return any(t.startswith("note:" + mark) for t in _after(it, idx))


def criterion_of(it, idx: int, reason: str, registry=None) -> tuple[Criterion | None, str]:
    """(criterion, error). The last `〔判据 …〕` in the block reason and later notes wins.
    Re-checked against the registry every time (checking only at `--until` write is not enough: a hand-written `run=<write capability>` in `--text` would run daily)."""
    specs = TAG_RE.findall(reason)
    for t in _after(it, idx):
        if t.startswith("note:"):
            specs += TAG_RE.findall(t)
    if not specs:
        return None, ""
    try:
        return parse_criterion(specs[-1], registry), ""
    except CriterionError as e:
        return None, f"判据写错:{e}"   # these reasons stay Chinese by design: they end up in pushes to Alex


def done_at(dep) -> float | None:
    """Time of the dependency's latest done (from the log; without a log, updated)."""
    for e in reversed(dep.log):
        if str(e.get("text", "")).startswith("done"):
            return _ts(str(e.get("at", "")))
    return _ts(dep.updated)


def step_of(reason: str) -> str:
    """The step in "等实测:<the step Alex has to do>": up to the first "。" or "——", at most STEP_MAX chars."""
    s = TAG_RE.sub("", reason).strip()
    s = s[len(LIVE):].lstrip("::  ") if s.startswith(LIVE) else s
    s = re.split(r"。|——", s, maxsplit=1)[0].strip()
    return s if len(s) <= STEP_MAX else s[:STEP_MAX] + "…"


def point_of(reason: str, n: int = 60) -> str:
    """One-line blocker (for cleanup reports): first sentence of the reason, at most n chars."""
    s = re.split(r"[。;;\n]|——", TAG_RE.sub("", reason).strip(), maxsplit=1)[0].strip()
    return s if len(s) <= n else s[:n] + "…"


@dataclass
class Action:
    id: str
    kind: str                 # reopen / dep_dropped / close / remind / wait / error (criterion not judged this round, untouched)
    why: str
    title: str = ""
    deps: list[str] = field(default_factory=list)
    block_at: str = ""
    step: str = ""
    receipt: dict | None = None
    result: str = ""          # after execution: done / pending / failed:… / skip:…


Receipts = Callable[[str, str], list]          # (capability, not earlier than iso) -> receipts (.status .actor .principal .created_at .request_id)
Runner = Callable[[list[str]], tuple[int, str]]  # args of bin/gideon run -> (rc, output)


def _principal_ok(want: str, got: str) -> bool:
    return not want or got == want or got.startswith(want + ":")


def check_criterion(c: Criterion, since_iso: str, receipts: Receipts, runner: Runner | None,
                    checked: bool = False) -> tuple[bool | None, dict | str]:
    """(met?, evidence dict or why it can't be judged). None = can't judge. checked = criterion checked against the registry (unchecked run criteria don't run)."""
    since = _ts(since_iso)
    if since is None:
        return None, f"block 时间读不懂:{since_iso!r}"
    if c.cap:
        try:
            rows = receipts(c.cap, since_iso)
        except Exception as e:      # broad catch on purpose — receipt store unreadable = can't judge (not silently "not met")
            return None, f"收据读不了:{str(e)[:80]}"
        for r in sorted(rows, key=lambda r: r.created_at):
            if (r.capability == c.cap and r.status == "succeeded" and not str(r.request_id).startswith(RID_PREFIX)
                    and (_ts(r.created_at) or 0) >= since
                    and (not c.actor or r.actor == c.actor) and _principal_ok(c.principal, r.principal)):
                return True, {"request_id": r.request_id, "capability": c.cap, "created_at": r.created_at,
                              "actor": r.actor, "principal": r.principal}
        return False, ""
    if runner is None or not checked:
        return None, "没给读回跑法" if runner is None else "run 判据没按登记表核过只读,不跑"
    try:
        rc, out = runner(shlex.split(c.run))
    except Exception as e:          # broad catch on purpose — failed to run = can't judge
        return None, f"读回没跑成:{str(e)[:80]}"
    if rc != 0:
        return None, f"读回 rc={rc}:{out[-120:]}"
    return (True, {"run": c.run, "expect": c.expect}) if c.expect in out else (False, "")


def plan(items: list, *, now: float, receipts: Receipts, runner: Runner | None = None,
         held: set[str] | frozenset = frozenset(), registry=None) -> list[Action]:
    """All blocked items → actions to take (pure, no writes). held = parked by the dispatcher (done but unverified, not counted as a finished dependency);
    registry = registry (criteria are re-checked with it; without it run criteria are unjudgeable)."""
    by = {i.id: i for i in items}
    out: list[Action] = []
    for it in items:
        if it.status != "blocked":
            continue
        lb = last_block(it)
        if lb is None:
            continue
        idx, at, reason = lb
        a = Action(it.id, "wait", "", title=it.title, block_at=at)
        bt = _ts(at)
        c, bad = criterion_of(it, idx, reason, registry)
        if reason.lstrip().startswith(LIVE) or c is not None or bad:     # having a criterion counts too (old block reasons don't start with 「等实测」)
            a.step = step_of(reason)
            ok, ev = (None, bad or "没写判据") if c is None else check_criterion(c, at, receipts, runner, registry is not None)
            if ok:
                a.kind, a.receipt, a.why = "close", ev, f"判据 {c.text()} 已达成"
            elif ok is False:
                a.why = f"判据 {c.text()} 还没达成"
            elif c is not None:                          # criterion present but not judged this round (transient receipt store / readback error): wait, don't push a reminder
                a.kind, a.why = "error", f"判据 {c.text()} 这轮没判成({ev})"
            elif bt is not None and now - bt >= REMIND_DAYS * 86400 and not has_mark(it, idx, MARK_REMIND):
                a.kind, a.why = "remind", f"等实测满 {int((now - bt) // 86400)} 天,判不了({ev})"
            else:
                a.why = f"判不了({ev})" + (",已提醒过" if has_mark(it, idx, MARK_REMIND) else "")
            out.append(a)
            continue
        named = DEP_RE.findall(reason)
        if not named:
            continue                                     # blocked for another reason (main session / awaiting Alex): leave it
        # the reason names only the first dead dependency (_propagate_blocked_deps): structured depends_on must all be fine too, else dispatch blocks it again
        deps = [d for d in dict.fromkeys([*named, *getattr(it, "depends_on", [])]) if d != it.id]
        a.deps = deps
        st = {d: (by[d].status if d in by else "?") for d in deps}
        if dropped := [d for d in deps if st[d] == "dropped"]:
            if has_mark(it, idx, MARK_DROP):
                a.why = f"依赖 {','.join(dropped)} 已撤,已通知过 Alex"
            else:
                a.kind, a.why = "dep_dropped", f"依赖 {','.join(dropped)} 已撤"
        elif all(st[d] == "done" and d not in held and bt is not None and (done_at(by[d]) or 0) > bt for d in deps):
            a.kind, a.why = "reopen", f"依赖 {','.join(deps)} 已 done"
        else:
            a.why = "依赖还没好:" + ",".join(
                f"{d} {st[d]}" + ("(没核验)" if d in held else "(block 前就 done,卡点另有原因)" if st[d] == "done" else "")
                for d in deps)
        out.append(a)
    return out


# ---------------------------------------------------------------- done evidence gates (same as `backlog done`)

def done_gates(root: Path, cur, evidence: str) -> tuple[str, str, dict]:
    """(refusal reason, evidence to store, id remap). finding receipt → commit on main → graph receipt, same order as CLI `backlog done`.
    `review.done_gate` (dev-review state of the caller's branch) is not here: it looks at the current branch, the CLI calls it separately."""
    from . import backlog as B
    from . import donelanded as DL
    from . import findings as FD
    from .backlogdedup import merged_notes, unseen_problem
    from . import flowcheck as FC
    if bad := FD.receipt_problem(evidence, cur.kind, notes=cur.notes + "\n" + merged_notes(cur), item_id=cur.id):
        return bad, evidence, {}
    if bad := unseen_problem(cur, evidence):
        return bad, evidence, {}
    land = DL.check(root, evidence, ops=cur.kind == B.OPS_KIND)
    if land.problem:
        return land.problem, evidence, {}
    if bad := FC.done_problem(root, cur.id, cur.kind, land.evidence, land.checked):
        return bad, land.evidence, {}
    return "", land.evidence, dict(land.remapped)


def close_evidence(a: Action, host: str, heads: list[str] = ()) -> str:
    """Evidence for auto-done. heads = commit ids of this item's local dispatch branch / worktree HEAD: written as "commit …" so donelanded in done_gates
    verifies they are on origin/main (not → refused → push can-close); only without them write "no code commit"."""
    r = a.receipt or {}
    if "request_id" in r:
        seen = (f"{host} executor receipt {r['created_at']} {r['capability']} succeeded actor={r['actor']} "
                f"principal={r['principal']} request_id={r['request_id']}")
    else:
        seen = f"{host} readback bin/gideon run {r.get('run', '')} output contains '{r.get('expect', '')}'"
    code = f"dispatch branch / worktree commit {' '.join(heads)}" if heads else f"{NO_CODE} (no dispatch branch / worktree for this item on this machine)"
    return (f"实测:{seen} (not earlier than block {a.block_at}, criterion met, checked automatically by backlog unblock);"   # 实测 / 不用图 / 坑 / 知识 are markers parsed by code
            f"{code};不用图:verified only by executor receipt / readback, no new flow;"
            "坑: 无新坑 — code was delivered before the block, this only verifies;知识: 无新知识 — closed automatically by criterion")


# ---------------------------------------------------------------- acting
# Push titles / bodies and the notes written on items are Chinese by design: Alex reads them.

Push = Callable[[str, str, str], str]          # (title, body, request_id) -> executor status


def rid(a: Action, what: str) -> str:
    return f"{RID_PREFIX}{a.id}-{what}-{re.sub(r'[^0-9]', '', a.block_at)[:14]}"


def _landed(bl, item_id: str, want_status: str = "", mark: str = "") -> bool:
    try:
        rb = bl.read_back(item_id)
    except Exception:              # broad catch on purpose — store unreadable = not verified
        return False
    if rb is None or (want_status and rb.status != want_status):
        return False
    return not mark or any(str(e.get("text", "")).startswith("note:" + mark) for e in rb.log)


def _note(bl, a: Action, mark: str, text: str) -> str:
    bl.transition(a.id, "note", mark + text)
    return "done" if _landed(bl, a.id, mark=mark) else "pending"


Heads = Callable[[str], list[str]]             # item id -> commit ids (local dispatch branch / worktree HEAD; or those on origin/main carrying the item id)
NO_REFS = "本机找不到这条的派活分支 / worktree,origin/main 上也没有带排期号的提交:判不了代码进没进 main"


def execute(actions: list[Action], bl, *, root: Path, push: Push, host: str,
            release: Callable[[object, object, str], str] | None = None, heads: Heads | None = None,
            main_refs: Heads | None = None) -> None:
    """Write the backlog / push Alex per action; each result goes back into a.result. One failing (any exception) is only recorded failed, the rest continue."""
    for a in actions:
        if a.kind in ("wait", "error"):
            continue
        try:
            a.result = _do(a, bl, root=root, push=push, host=host, release=release, heads=heads, main_refs=main_refs)
        except Exception as e:     # broad catch on purpose — a push / git / DB failure counts only for this one, the summary still comes out
            a.result = f"failed:{type(e).__name__}: {str(e)[:160]}"


def _pushed(st: str, ok: Callable[[], str]) -> str:
    if st not in PUSH_OK:
        return f"failed:push {st} (pushed again next round: failed gets a new id, others only replay)"
    return ok() + ("; push outcome unknown (not resending)" if st == "unknown" else "")


def _do(a: Action, bl, *, root: Path, push: Push, host: str, release, heads: Heads | None,
        main_refs: Heads | None = None) -> str:
    cur = bl.get(a.id)
    lb = last_block(cur)
    if cur.status != "blocked" or lb is None or lb[1] != a.block_at:
        return "skip:item changed after the list was built"
    if a.kind == "reopen":
        txt = f"{a.why},自动解卡(backlog unblock)" + (",回派活队列" if cur.auto else "")
        it = bl.transition(a.id, "reopen", txt)
        warn = release(bl, it, txt) if release is not None else ""
        res = "done" if _landed(bl, a.id, "open") else "pending"
        return res + (f";{warn[:120]}" if warn else "")
    if a.kind == "dep_dropped":
        st = push(f"排期 {a.id} 卡在已撤的依赖上",
                  f"「{a.title[:80]}」({a.id})block 原因里等的{a.why}。\n要么撤掉这条(backlog drop),"
                  "要么改成不依赖它后 reopen。", rid(a, "depdrop"))
        return _pushed(st, lambda: _note(bl, a, MARK_DROP, f"{a.why},已推 Alex"))
    if a.kind == "close":
        from .backlog import OPS_KIND
        refs = (heads(a.id) if heads else []) or (main_refs(a.id)[:1] if main_refs else [])
        if refs or cur.kind == OPS_KIND:
            bad, ev, _ = done_gates(root, cur, close_evidence(a, host, refs))
        else:                                    # dispatched on another machine / branch cleaned: don't paper over with "no code commit"
            bad, ev = NO_REFS, close_evidence(a, host)
        if FETCH_FAIL in bad:
            return "skip:can't fetch origin, judging next round"    # transient network issue, don't push can-close
        if not bad:
            bl.transition(a.id, "done", ev)
            return "done" if _landed(bl, a.id, "done") else "pending"
        if has_mark(cur, lb[0], MARK_READY):
            return "skip:can-close already pushed"
        st = push(f"排期 {a.id} 已达成、可关",
                  f"「{a.title[:80]}」({a.id})等实测的条件已达成:{a.why}。\n证据:{ev.split(';')[0]}\n"
                  f"自动 done 被闸挡住:{bad[:200]}\n主会话按这条证据补齐后 backlog done 即可。", rid(a, "ready"))
        return _pushed(st, lambda: _note(bl, a, MARK_READY, f"判据已达成,自动 done 被挡({bad[:80]}),已推 Alex"))
    if a.kind == "remind":
        st = push(f"排期 {a.id} 等你实测",
                  f"「{a.title[:80]}」({a.id}){a.why}。\n要你做的那一步:{a.step}\n"
                  f"做完告诉主会话关单;有收据可判的,给它写判据(backlog note {a.id} --until 'cap=<能力> principal=feishu'),"
                  "以后每天自动核。", rid(a, "remind"))
        return _pushed(st, lambda: _note(bl, a, MARK_REMIND, f"等实测满 {REMIND_DAYS} 天判不了,已推 Alex 提醒"))
    return "skip"


def summarize(actions: list[Action], real: bool) -> str:
    acts = [a for a in actions if a.kind not in ("wait", "error")]
    lines = [f"[{'executed' if real else 'dry-run'}] {len(acts)} blocked item(s) actionable, {len(actions) - len(acts)} still waiting"]
    for a in actions:
        lines.append(f"  {a.id} {a.kind:11} {a.why}" + (f" → {a.result}" if a.result else ""))
    return "\n".join(lines)


def failed(actions: list[Action]) -> bool:
    """Any action failed / not stored, or a criterion not judged this round → rc 1 (svchealth sees persistent errors)."""
    return any(a.kind == "error" or a.result.startswith(("failed", "pending")) for a in actions)


# ---------------------------------------------------------------- production wiring (`bin/gideon-dev backlog unblock`)

def store_push(store, push_fn: Callable[..., str]) -> Push:
    """Push Alex: look up receipts for this action's request_id first — existing (succeeded / unknown / running) → just report its status, don't push again;
    only a last failed (failed before side effects) gets a new `~<n>` id and is pushed again (the executor only replays failed for the same id, so it would never go out)."""
    def push(title: str, body: str, request_id: str) -> str:
        for n in range(1, 20):
            r = request_id if n == 1 else f"{request_id}~{n}"
            rec = store.get(r)
            if rec is None:
                return push_fn(title, body, CATEGORY, request_id=r)
            if rec.status != "failed":
                return rec.status
        return "failed"
    return push


def local_heads(root: Path) -> Heads:
    """HEAD of this item's local dispatch branch `dispatch/<id>` and worktree (those that exist, deduped). Dispatches on other machines are invisible (see spec)."""
    import subprocess

    def heads(item_id: str) -> list[str]:
        from .dispatch import worktree_dir
        out: list[str] = []
        for cwd, ref in ((root, f"refs/heads/dispatch/{item_id}"), (worktree_dir(item_id), "HEAD")):
            if not Path(cwd).is_dir():
                continue
            p = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--verify", "-q", ref + "^{commit}"],
                               capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            sha = p.stdout.strip()
            if p.returncode == 0 and sha and sha not in out:
                out.append(sha)
        return out
    return heads


def main_commits(root: Path) -> Heads:
    """Commits on origin/main whose message carries this item id (new→old). When dispatched elsewhere and the branch is cleaned, lets donelanded verify the code really is on main."""
    import subprocess

    def refs(item_id: str) -> list[str]:
        p = subprocess.run(["git", "-C", str(root), "log", "origin/main", "-F", f"--grep={item_id}", "--format=%H", "-n", "5"],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return p.stdout.split() if p.returncode == 0 else []
    return refs


def gideon_run(argv: list[str]) -> tuple[int, str]:
    import subprocess
    from .. import config as C
    p = subprocess.run([str(C.REPO_ROOT / "bin" / "gideon"), "run", *argv], capture_output=True, text=True,
                       timeout=180, stdin=subprocess.DEVNULL)
    return p.returncode, (p.stdout + p.stderr).strip()


def run_cli(real: bool) -> tuple[str, int]:
    """One round: read all items → plan → (real) execute → summary. rc: 0 ok, 1 some action failed / not stored."""
    import time
    from .. import config as C
    from .. import notifyclient
    from ..core.store import Store
    from ..hostid import host_id
    from . import backlog as B
    from . import dispatch as D
    bl = B.Backlog()
    try:
        held = set(D.parked_marks())
    except Exception:              # broad catch on purpose — can't read park marks: treat all as parked (don't unblock wrongly), dependency items wait this round
        held = {i.id for i in bl.items()}
    store = Store()
    acts = plan(bl.items(), now=time.time(),
                receipts=lambda cap, since: store.recent_for_capability(cap, since_iso=since),
                runner=gideon_run, held=held, registry=C.registry())
    if real:
        execute(acts, bl, root=C.REPO_ROOT, push=store_push(store, notifyclient.push), host=host_id(),
                release=D.release_if_reopen_landed, heads=local_heads(C.REPO_ROOT), main_refs=main_commits(C.REPO_ROOT))
    text = summarize(acts, real)
    for msg in (getattr(bl, "warning", ""), getattr(bl, "notice", "")):
        if msg:
            text += "\n  " + msg
    return text, 1 if failed(acts) else 0
