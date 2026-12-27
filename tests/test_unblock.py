# -*- coding: utf-8 -*-
"""Blocked backlog items unblock themselves (bl-abec0367, src/gideon/dev/unblock.py, design doc docs/design/backlog-unblock.md).

The backlog is a real file-mode Backlog (tmp dir); executor receipts / pushes / done gates are all injected fakes, no network.
Replay: 5 dependency blocks (block text + times) judged unblockable; bl-098fcae5 judged met by receipt once a criterion was added.
Chinese by design: block reasons, criterion tags, marks and push texts that unblock.py parses or writes.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from gideon.dev import backlog as B
from gideon.dev import unblock as U

NOW = datetime(2026, 12, 16, 20, 0, tzinfo=timezone.utc).timestamp()


def item(iid: str, status: str, log: list[tuple[str, str]], *, auto: bool = True, kind: str = "feature",
         title: str = "") -> B.Item:
    return B.Item(id=iid, title=title or f"item {iid}", kind=kind, status=status, auto=auto,
                  created=log[0][0] if log else "2026-11-01T00:00:00+00:00",
                  updated=log[-1][0] if log else "2026-11-01T00:00:00+00:00",
                  evidence="tests;实测:ran ok on server" if status == "done" else "",
                  log=[{"at": at, "text": t} for at, t in log])


def rcpt(cap: str, at: str, status: str = "succeeded", actor: str = "alex", principal: str = "feishu:ou_w",
         rid: str = "r1"):
    return SimpleNamespace(capability=cap, created_at=at, status=status, actor=actor, principal=principal, request_id=rid)


def no_receipts(cap, since):
    return []


# ---------------------------------------------------------------- replay

DEPS_1216 = [  # (blocked item, block time, block text, dependency, dependency done time)
    ("bl-f55d0fb7", "2026-12-02T00:29:47+00:00",
     "主会话:先修 bl-8234447b(有两条测试必红)。修好后把本单的提交 0000abc1 推上去,再执行 backlog done bl-f55d0fb7。",
     "bl-8234447b", "2026-12-02T01:31:57+00:00"),
    ("bl-62f9c633", "2026-12-07T20:40:24+00:00", "依赖的排期 bl-2a446241 已 blocked,这条也没法做了",
     "bl-2a446241", "2026-12-08T06:45:18+00:00"),
    ("bl-80e0961c", "2026-12-15T02:10:26+00:00", "依赖的排期 bl-1b5a07e0 已 blocked,这条也没法做了",
     "bl-1b5a07e0", "2026-12-16T04:23:29+00:00"),
    ("bl-e6e4998b", "2026-11-22T09:30:25+00:00", "依赖的排期 bl-bc7bd1c4 已 blocked,这条也没法做了",
     "bl-bc7bd1c4", "2026-11-25T03:37:14+00:00"),
    ("bl-fd44ee62", "2026-11-20T17:50:18+00:00", "依赖的排期 bl-26219cf3 已 blocked,这条也没法做了",
     "bl-26219cf3", "2026-11-21T05:52:42+00:00"),
]

BLOCK_098 = ("代码已上线且 enabled,只差验收第 2 条「经 Alex 确认真回一封」,必须 Alex 本人:在飞书那封通知的话题里"
             "说想怎么回 → 看确认卡片 → 回「做」或点确认;结果里带 Sent 读回。之后主会话按收据 done 本条。")


def items_1216() -> list[B.Item]:
    out = []
    for iid, bat, why, dep, dat in DEPS_1216:
        out.append(item(iid, "blocked", [("2026-11-01T00:00:00+00:00", "created"), (bat, "block:" + why)]))
        out.append(item(dep, "done", [("2026-11-01T00:00:00+00:00", "created"), ("2026-11-10T00:00:00+00:00", "block:x"),
                                      (dat, "done:tests;实测:ran ok on server")]))
    return out


def test_replay_1216_five_dependency_blocks_reopen():
    """5 items the main session reopened by hand: every dependency was done after the block → all judged reopen.
    Red if: DEP_RE misses 「依赖的排期 X」 / 「先修 X」, or a done dependency doesn't unblock."""
    acts = {a.id: a for a in U.plan(items_1216(), now=NOW, receipts=no_receipts)}
    assert {i for i, a in acts.items() if a.kind == "reopen"} == {d[0] for d in DEPS_1216}
    assert acts["bl-f55d0fb7"].deps == ["bl-8234447b"]          # 0000abc1 / bl-f55d0fb7 itself is not a dependency


def test_replay_1216_gmail_reply_closed_by_receipt():
    """bl-098fcae5: criterion added after the block (cap=gmail.send_reply principal=feishu); a later succeeded receipt that Alex
    confirmed via Feishu → close; CLI self-test receipts before the block don't count.
    Red if: block time ignored / principal ignored / criteria read from the block text only."""
    it = item("bl-098fcae5", "blocked", [("2026-11-07T00:00:00+00:00", "created"),
                                         ("2026-11-09T08:01:11+00:00", "block:" + BLOCK_098),
                                         ("2026-12-16T00:00:00+00:00",
                                          "note:add criterion 〔判据 cap=gmail.send_reply principal=feishu〕")])
    rows = [rcpt("gmail.send_reply", "2026-11-09T07:40:00+00:00", actor="dev", principal="cli:alex", rid="self"),
            rcpt("gmail.send_reply", "2026-11-20T00:00:00+00:00", actor="dev", principal="cli:alex", rid="cli2"),
            rcpt("gmail.send_reply", "2026-12-15T22:45:20+00:00", rid="gmail-reply-teacher")]
    seen = []

    def receipts(cap, since):
        seen.append((cap, since))
        return [r for r in rows if r.created_at >= since]
    [a] = U.plan([it], now=NOW, receipts=receipts)
    assert a.kind == "close" and a.receipt["request_id"] == "gmail-reply-teacher"
    assert seen == [("gmail.send_reply", "2026-11-09T08:01:11+00:00")]
    ev = U.close_evidence(a, "server")
    assert B.live_test_problem(ev) == "" and "gmail-reply-teacher" in ev and U.NO_CODE in ev
    [a2] = U.plan([it], now=NOW, receipts=lambda c, s: [r for r in rows[:2] if r.created_at >= s])
    assert a2.kind == "wait" and "还没达成" in a2.why                # CLI self-tests only → not met, no reminder
    early = [rcpt("gmail.send_reply", "2026-11-08T00:00:00+00:00", rid="before-block")]   # rejected even if the receipt source didn't filter by time
    assert U.plan([it], now=NOW, receipts=lambda c, s: early)[0].kind == "wait"


# ---------------------------------------------------------------- dependencies

def dep_case(dep_status: str, dep_log_at: str = "2026-12-10T00:00:00+00:00", reason: str = "依赖的排期 bl-00000002 已 blocked,这条也没法做了",
             marks: tuple[str, ...] = ()):
    a = item("bl-00000001", "blocked", [("2026-12-01T00:00:00+00:00", "created"), ("2026-12-05T00:00:00+00:00", "block:" + reason),
                                        *[("2026-12-06T00:00:00+00:00", "note:" + m) for m in marks]])
    verb = {"done": "done:tests;实测:ran ok on server", "dropped": "drop:Alex dropped it"}.get(dep_status, "start")
    d = item("bl-00000002", dep_status, [("2026-12-01T00:00:00+00:00", "created"), (dep_log_at, verb)])
    return [a, d]


@pytest.mark.parametrize("status,at,held,kind,word", [
    ("done", "2026-12-10T00:00:00+00:00", False, "reopen", "已 done"),
    ("open", "2026-12-10T00:00:00+00:00", False, "wait", "bl-00000002 open"),
    ("blocked", "2026-12-10T00:00:00+00:00", False, "wait", "bl-00000002 blocked"),
    ("done", "2026-12-04T00:00:00+00:00", False, "wait", "block 前就 done"),   # dependency already done at block time → blocked for another reason
    ("done", "2026-12-10T00:00:00+00:00", True, "wait", "没核验"),              # parked by the dispatcher (done but not pushed)
    ("dropped", "2026-12-10T00:00:00+00:00", False, "dep_dropped", "已撤"),
])
def test_dependency_states(status, at, held, kind, word):
    """Red if: unblocks on a dependency not done / done before the block / parked, or a dropped one isn't reported."""
    acts = U.plan(dep_case(status, at), now=NOW, receipts=no_receipts, held={"bl-00000002"} if held else set())
    [a] = [x for x in acts if x.id == "bl-00000001"]
    assert a.kind == kind and word in a.why


def test_dropped_dependency_notified_once():
    """Already pushed (〔已通知〕 note after the block) → no more pushes. Red if: the mark is ignored / pushed daily."""
    [a] = [x for x in U.plan(dep_case("dropped", marks=(U.MARK_DROP + "x",)), now=NOW, receipts=no_receipts)
           if x.id == "bl-00000001"]
    assert a.kind == "wait" and "已通知过" in a.why


def test_other_block_reasons_untouched():
    """No dependency / 等实测 / criterion in the block reason → no action (main-session or awaiting-Alex blocks untouched). Red if: false match."""
    its = [item("bl-00000003", "blocked", [("2026-12-01T00:00:00+00:00", "block:主会话:ssh server to add env, see bl-00000004")]),
           item("bl-00000004", "done", [("2026-12-02T00:00:00+00:00", "done:x;实测:ran ok on server")])]
    assert U.plan(its, now=NOW, receipts=no_receipts) == []


# ---------------------------------------------------------------- awaiting live test

def live(days_ago: float, reason: str = "等实测:下次 Klasso 老师消息推到群里时让 Elsa 帮我回老师。已上线 abc1234",
         notes: tuple[str, ...] = ()) -> B.Item:
    at = datetime.fromtimestamp(NOW - days_ago * 86400, timezone.utc).isoformat(timespec="seconds")
    return item("bl-00000005", "blocked", [("2026-10-01T00:00:00+00:00", "created"), (at, "block:" + reason),
                                           *[(at, "note:" + n) for n in notes]])


@pytest.mark.parametrize("days,notes,kind", [
    (8, (), "remind"),                              # unjudgeable for 7 days → remind once
    (6, (), "wait"),                                # under 7 days: quiet
    (30, (U.MARK_REMIND + "pushed",), "wait"),        # already reminded: no more
    (30, ("〔判据 cap=school.klasso_reply principal=feishu〕",), "wait"),   # judgeable but not met: wait, not "unjudgeable"
])
def test_live_reminder_timing(days, notes, kind):
    """Red if: the reminder ignores the day count / the reminded mark, or is pushed for a criterion merely not met."""
    [a] = U.plan([live(days, notes=notes)], now=NOW, receipts=no_receipts)
    assert a.kind == kind
    if kind == "remind":
        assert a.step == "下次 Klasso 老师消息推到群里时让 Elsa 帮我回老师"


def test_live_criterion_unreadable_is_undecidable():
    """Receipt store briefly unreadable → not judged this round (error: untouched, rc 1), ⛔ not "unmet", ⛔ no immediate reminder.
    A malformed criterion still gets the 7-day unjudgeable reminder. Red if: the exception becomes False / one read error pushes Alex."""
    def boom(cap, since):
        raise OSError("db locked")
    acts = U.plan([live(8, notes=("〔判据 cap=school.klasso_reply〕",))], now=NOW, receipts=boom)
    assert acts[0].kind == "error" and "收据读不了" in acts[0].why and U.failed(acts)
    [a] = U.plan([live(8, notes=("〔判据 cap=x foo=1〕",))], now=NOW, receipts=boom)
    assert a.kind == "remind" and "判据写错" in a.why


def test_own_push_receipts_never_satisfy_criterion():
    """Receipts of unblock's own reminders (request_id unblock-…) ⛔ satisfy a cap=notify.owner_push criterion. Red if: its own push closes the item."""
    it = live(10, notes=("〔判据 cap=notify.owner_push〕",))
    rows = [rcpt("notify.owner_push", "2026-12-16T00:00:00+00:00", actor="cli", principal="cli:alex",
                 rid="unblock-bl-00000005-remind-20261206")]
    assert U.plan([it], now=NOW, receipts=lambda c, s: rows)[0].kind == "wait"


def test_structured_depends_on_must_all_be_done():
    """The reason names only the first dead dependency; another in depends_on is still blocked → don't unblock (⛔ dispatch would block it again).
    Red if: only ids in the reason are checked."""
    a, d = dep_case("done")
    a.depends_on = ["bl-00000002", "bl-00000003"]
    other = item("bl-00000003", "blocked", [("2026-12-01T00:00:00+00:00", "block:x")])
    [x] = [x for x in U.plan([a, d, other], now=NOW, receipts=no_receipts) if x.id == "bl-00000001"]
    assert x.kind == "wait" and "bl-00000003 blocked" in x.why


def test_live_criterion_actor_and_run():
    """A mismatched actor doesn't count; a run criterion needs rc 0 and expect. Red if: actor not compared / expect ignored / rc≠0 counted."""
    it = live(3, notes=("〔判据 cap=muse.approve actor=idle-run〕",))
    rows = [rcpt("muse.approve", "2026-12-16T00:00:00+00:00", actor="cli", principal="cli:alex")]
    assert U.plan([it], now=NOW, receipts=lambda c, s: rows)[0].kind == "wait"
    rows.append(rcpt("muse.approve", "2026-12-16T01:00:00+00:00", actor="idle-run", principal="service:idle", rid="ok"))
    assert U.plan([it], now=NOW, receipts=lambda c, s: rows)[0].kind == "close"
    it2 = live(3, notes=('〔判据 run="school.day_status day=2026-12-18" expect=ok〕',))
    calls = []

    def runner(argv, out="status ok", rc=0):
        calls.append(argv)
        return rc, out
    assert U.plan([it2], now=NOW, receipts=no_receipts, runner=runner, registry=REG)[0].kind == "close"
    assert calls == [["school.day_status", "day=2026-12-18"]]
    assert U.plan([it2], now=NOW, receipts=no_receipts, runner=lambda a: (0, "nope"), registry=REG)[0].kind == "wait"
    assert U.plan([it2], now=NOW, receipts=no_receipts, runner=lambda a: (2, "ok"), registry=REG)[0].kind == "error"


def test_run_criterion_rechecked_against_registry_every_time():
    """A hand-written run=<write capability> in `--text` (bypassing --until validation) → re-checked against the registry every time, ⛔ run; not run without a registry either.
    Red if: criteria are checked only when written via --until (a write side effect repeated daily)."""
    calls = []
    bad = live(30, notes=('〔判据 run="notify.owner_push title=x" expect=ok〕',))
    [a] = U.plan([bad], now=NOW, receipts=no_receipts, runner=lambda v: calls.append(v) or (0, "ok"), registry=REG)
    assert calls == [] and a.kind == "remind" and "read-only" in a.why
    good = live(3, notes=('〔判据 run="school.day_status day=x" expect=ok〕',))
    [a] = U.plan([good], now=NOW, receipts=no_receipts, runner=lambda v: calls.append(v) or (0, "ok"))
    assert calls == [] and a.kind == "error" and "没按登记表核" in a.why


REG = SimpleNamespace(capability=lambda c: {"notify.owner_push": SimpleNamespace(kind="write"),
                                            "school.day_status": SimpleNamespace(kind="read"),
                                            "x": SimpleNamespace(kind="write")}.get(c))


@pytest.mark.parametrize("spec,err", [
    ("", "exactly one"), ("cap=a run=b expect=c", "exactly one"), ("run=school.day_status", "expect"),
    ("cap=x expect=y", "expect goes with run"), ("cap=x foo=1", "only accepts"), ("cap=x cap=y", "given twice"),
    ('run="school.day_status --dev" expect=ok', "no --options"), ("cap='x", "unbalanced quotes"),
    ("cap=nosuch.cap", "not registered"), ('run="notify.owner_push title=x" expect=ok', "read-only"),
])
def test_parse_criterion_rejects(spec, err):
    """Red if: a bad criterion is accepted (write capability run daily / --dev / unregistered capability)."""
    with pytest.raises(U.CriterionError, match=err):
        U.parse_criterion(spec, REG)


def test_with_criterion_roundtrip_against_real_registry():
    """The normalized form reads back as the same criterion; the real registry accepts gmail.send_reply and rejects a run write capability."""
    from gideon import config as C
    txt = U.with_criterion("等实测:Alex 经确认回一封", "principal=feishu cap=gmail.send_reply", C.registry())
    assert txt.endswith("〔判据 cap=gmail.send_reply principal=feishu〕")
    assert U.parse_criterion(U.TAG_RE.search(txt).group(1)) == U.Criterion(cap="gmail.send_reply", principal="feishu")
    with pytest.raises(U.CriterionError):
        U.with_criterion("x", 'run="gmail.send_reply to=a" expect=ok', C.registry())


# ---------------------------------------------------------------- execute (real file-mode Backlog)

@pytest.fixture
def bl(tmp_path):
    return B.Backlog(tmp_path)


def put(bl, *its):
    for it in its:
        bl.save(it)


class Pushes:
    def __init__(self, status="succeeded"):
        self.status, self.sent = status, []

    def __call__(self, title, body, rid):
        self.sent.append((title, body, rid))
        return self.status


def test_execute_reopens_and_notes_and_releases(bl, tmp_path):
    """Dependency unblock: reopen + clear reason, 「回派活队列」 for auto items; calls release (clears park marks). Nothing to do on round two.
    Red if: no reopen / no readback / repeated on round two."""
    put(bl, *dep_case("done"))
    released = []
    acts = U.plan(bl.items(), now=NOW, receipts=no_receipts)
    U.execute(acts, bl, root=tmp_path, push=Pushes(), host="server", release=lambda b, it, t: released.append(it.id) or "")
    got = bl.get("bl-00000001")
    assert got.status == "open" and "依赖 bl-00000002 已 done" in got.log[-1]["text"] and "回派活队列" in got.log[-1]["text"]
    assert [a.result for a in acts if a.id == "bl-00000001"] == ["done"] and released == ["bl-00000001"]
    assert [a for a in U.plan(bl.items(), now=NOW, receipts=no_receipts) if a.kind != "wait"] == []


def test_execute_dropped_dep_pushes_once_with_stable_request_id(bl, tmp_path):
    """Dropped dependency: push once + note 〔已通知〕; none on round two. Failed push → no mark, result failed.
    Red if: re-pushed daily / mark set on a failed push (never pushed again)."""
    put(bl, *dep_case("dropped"))
    fail = Pushes("failed")
    acts = U.plan(bl.items(), now=NOW, receipts=no_receipts)
    U.execute(acts, bl, root=tmp_path, push=fail, host="server")
    assert acts[0].result.startswith("failed") and U.failed(acts)
    assert not U.has_mark(bl.get("bl-00000001"), 1, U.MARK_DROP)
    ok = Pushes()
    acts = U.plan(bl.items(), now=NOW, receipts=no_receipts)
    U.execute(acts, bl, root=tmp_path, push=ok, host="server")
    assert len(ok.sent) == 1 and ok.sent[0][2] == fail.sent[0][2] == "unblock-bl-00000001-depdrop-20261205000000"
    assert "bl-00000002" in ok.sent[0][1] and acts[0].result == "done"
    U.execute(U.plan(bl.items(), now=NOW, receipts=no_receipts), bl, root=tmp_path, push=ok, host="server")
    assert len(ok.sent) == 1


def test_execute_close_auto_done_or_ready_card(bl, tmp_path, monkeypatch):
    """Criterion met: evidence gates pass → auto done (evidence = receipt); refused → push 「已达成、可关」 once and mark it, status unchanged.
    Red if: done bypassing the gates / pushed daily once refused."""
    put(bl, live(3, notes=("〔判据 cap=gmail.send_reply principal=feishu〕",)))
    rows = [rcpt("gmail.send_reply", "2026-12-16T10:00:00+00:00", rid="R9")]
    gates = []

    def gate_refuse(root, cur, ev):
        gates.append(ev)
        return "bug item evidence lacks a finding receipt", ev, {}
    monkeypatch.setattr(U, "done_gates", gate_refuse)
    p = Pushes()
    main = lambda i: ["c0ffee1234567", "older"]
    for _ in range(2):
        acts = U.plan(bl.items(), now=NOW, receipts=lambda c, s: rows)
        U.execute(acts, bl, root=tmp_path, push=p, host="server", main_refs=main)
    assert bl.get("bl-00000005").status == "blocked" and len(p.sent) == 1 and "已达成、可关" in p.sent[0][0]
    assert "R9" in p.sent[0][1] and "finding" in p.sent[0][1] and "commit c0ffee1234567" in gates[0]
    monkeypatch.setattr(U, "done_gates", lambda root, cur, ev: ("", ev, {}))
    acts = U.plan(bl.items(), now=NOW, receipts=lambda c, s: rows)
    U.execute(acts, bl, root=tmp_path, push=p, host="server", main_refs=main)
    got = bl.get("bl-00000005")
    assert got.status == "done" and "request_id=R9" in got.evidence and acts[0].result == "done"


def test_close_without_any_code_refs_not_auto_done(bl, tmp_path, monkeypatch):
    """Feature item with no branch / worktree here and no commit carrying its id on main → ⛔ don't paper over with "no code commit", push the can-close card; ops items auto-done as usual.
    Can't fetch origin → skip this round, ⛔ no card. Red if: auto done without checking code / a card pushed on a network blip."""
    put(bl, live(3, notes=("〔判据 cap=gmail.send_reply〕",)))
    rows = [rcpt("gmail.send_reply", "2026-12-16T10:00:00+00:00")]
    monkeypatch.setattr(U, "done_gates", lambda root, cur, ev: ("", ev, {}))
    p = Pushes()
    acts = U.plan(bl.items(), now=NOW, receipts=lambda c, s: rows)
    U.execute(acts, bl, root=tmp_path, push=p, host="server", heads=lambda i: [], main_refs=lambda i: [])
    assert bl.get("bl-00000005").status == "blocked" and "判不了代码进没进 main" in p.sent[0][1]
    ops = live(3, notes=("〔判据 cap=gmail.send_reply〕",))
    ops.id, ops.kind, ops.expert = "bl-00000006", "ops", "gideon-ha"
    put(bl, ops)
    acts = U.plan([bl.get("bl-00000006")], now=NOW, receipts=lambda c, s: rows)
    U.execute(acts, bl, root=tmp_path, push=p, host="server", heads=lambda i: [], main_refs=lambda i: [])
    assert bl.get("bl-00000006").status == "done" and U.NO_CODE in bl.get("bl-00000006").evidence
    third = live(3, notes=("〔判据 cap=gmail.send_reply〕",))
    third.id = "bl-00000007"
    put(bl, third)
    monkeypatch.setattr(U, "done_gates", lambda root, cur, ev: ("can't fetch the latest origin state, cannot judge", ev, {}))
    n = len(p.sent)
    acts = U.plan([bl.get("bl-00000007")], now=NOW, receipts=lambda c, s: rows)
    U.execute(acts, bl, root=tmp_path, push=p, host="server", main_refs=lambda i: ["abc1234"])
    assert len(p.sent) == n and acts[0].result.startswith("skip:can't fetch")


def test_close_evidence_carries_local_branch_heads_for_landed_check(bl, tmp_path, monkeypatch):
    """This item still has a dispatch branch / worktree commit here → evidence says "commit <sha>" for done_gates to verify on main, ⛔ not "no code commit".
    Red if: a commit not on main is hidden by "no code commit" and auto done."""
    put(bl, live(3, notes=("〔判据 cap=gmail.send_reply〕",)))
    seen = []
    monkeypatch.setattr(U, "done_gates", lambda root, cur, ev: seen.append(ev) or ("commit abc1234 is not on origin/main", ev, {}))
    acts = U.plan(bl.items(), now=NOW, receipts=lambda c, s: [rcpt("gmail.send_reply", "2026-12-16T10:00:00+00:00")])
    U.execute(acts, bl, root=tmp_path, push=Pushes(), host="server", heads=lambda i: ["abc1234def5678"])
    assert "commit abc1234def5678" in seen[0] and U.NO_CODE not in seen[0]
    assert bl.get("bl-00000005").status == "blocked" and acts[0].result == "done"      # can-close card pushed, mark set


def test_local_heads_reads_dispatch_branch(tmp_path, monkeypatch):
    """local_heads: a dispatch/<id> branch in the main checkout → its commit id; none → empty. Red if: the branch isn't read."""
    import subprocess
    from gideon.dev import dispatch as DP
    repo = tmp_path / "r"
    run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *a],
                                    check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a").write_text("a")
    run("add", "a")
    run("commit", "-q", "-m", "a")
    run("branch", "dispatch/bl-00000009")
    monkeypatch.setattr(DP, "worktree_dir", lambda i: tmp_path / "nope" / i)
    h = U.local_heads(repo)
    assert h("bl-00000009") == [run("rev-parse", "HEAD")] and h("bl-0000000a") == []


def test_execute_survives_unexpected_errors(bl, tmp_path):
    """Any exception in push → that action failed, the rest still run and the summary comes out. Red if: only BacklogError caught, one blow-up kills the round."""
    put(bl, live(10), *dep_case("done"))

    def boom(*a):
        raise RuntimeError("executor down")
    acts = U.plan(bl.items(), now=NOW, receipts=no_receipts)
    U.execute(acts, bl, root=tmp_path, push=boom, host="server")
    res = {a.id: a.result for a in acts}
    assert res["bl-00000005"].startswith("failed:RuntimeError") and res["bl-00000001"] == "done"
    assert "executor down" in U.summarize(acts, True)


def test_execute_remind_once(bl, tmp_path):
    """Unjudgeable for 7 days: push once (body includes the step Alex has to do) + note 〔已提醒〕, none on round two."""
    put(bl, live(10))
    p = Pushes()
    for _ in range(2):
        U.execute(U.plan(bl.items(), now=NOW, receipts=no_receipts), bl, root=tmp_path, push=p, host="server")
    assert len(p.sent) == 1 and "让 Elsa 帮我回老师" in p.sent[0][1] and "等你实测" in p.sent[0][0]
    assert bl.get("bl-00000005").status == "blocked"


def test_execute_skips_when_item_changed_after_plan(bl, tmp_path):
    """Item reopened / re-blocked after the list was built → untouched. Red if: writes from the stale list."""
    put(bl, *dep_case("done"))
    acts = U.plan(bl.items(), now=NOW, receipts=no_receipts)
    bl.transition("bl-00000001", "reopen", "unblocked by hand")
    U.execute(acts, bl, root=tmp_path, push=Pushes(), host="server")
    assert acts[0].result.startswith("skip") and bl.get("bl-00000001").log[-1]["text"] == "reopen:unblocked by hand"


def test_store_push_retries_failed_with_new_id_never_resends_others():
    """Receipt failed → push with new id ~2; succeeded / unknown → report status only. Red if: never sent under the same id / unknown pushed again."""
    recs = {"rid": SimpleNamespace(status="failed")}
    sent = []
    store = SimpleNamespace(get=lambda r: recs.get(r))
    push = U.store_push(store, lambda t, b, c, request_id: sent.append((c, request_id)) or "succeeded")
    assert push("t", "b", "rid") == "succeeded" and sent == [(U.CATEGORY, "rid~2")]
    recs["rid~2"] = SimpleNamespace(status="unknown")
    assert push("t", "b", "rid") == "unknown" and len(sent) == 1


def test_point_and_step_cut_first_sentence():
    assert U.point_of("等实测:下次充电时看一眼 Elsa 私信。已上线 abc") == "等实测:下次充电时看一眼 Elsa 私信"
    assert U.step_of("等实测:看话题——Alex 选 B 〔判据 cap=x〕") == "看话题"


def test_cli_until_validates_and_appends(tmp_path, monkeypatch, capsys):
    """`backlog note --until` validates then appends the normalized criterion; bad → rc 2, nothing written. Red if: a bad criterion is stored."""
    from gideon.dev import cli as DCLI
    b = B.Backlog(tmp_path)
    it = b.add("x")
    real = B.Backlog
    monkeypatch.setattr(B, "Backlog", lambda *a, **k: real(tmp_path))
    assert DCLI.main(["backlog", "note", it.id, "--text", "add criterion", "--until", "cap=gmail.send_reply principal=feishu"]) == 0
    assert b.get(it.id).log[-1]["text"] == "note:add criterion 〔判据 cap=gmail.send_reply principal=feishu〕"
    assert DCLI.main(["backlog", "note", it.id, "--until", "cap=nosuch.cap"]) == 2
    assert DCLI.main(["backlog", "block", it.id, "--until", "cap=gmail.send_reply"]) == 2
    assert len(b.get(it.id).log) == 2


def test_backlog_unblock_service_registered():
    """Scheduled job backlog-unblock: on server (executor receipts live there), runs `backlog unblock --execute` daily, command parses.
    Red if: registered on the wrong machine / wrong command / CLI not wired."""
    import shlex
    from gideon.dev import cli
    from gideon.dev import deploy as DP
    sv = next(s for s in DP.load_services() if s.id == "backlog-unblock")
    assert sv.host == "server" and sv.kind == "cron" and sv.schedule.split()[2:] == ["*", "*", "*"]
    a = cli.build_parser().parse_args(shlex.split(sv.command)[1:])
    assert (a.cmd, a.verb, a.execute) == ("backlog", "unblock", True)
