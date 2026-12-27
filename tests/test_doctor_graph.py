# -*- coding: utf-8 -*-
"""One gideon-doctor case = one LangGraph graph (bl-87b08458): a test per conditional edge; every early exit (lost / no_prior / dup /
thread_cap / capped …) runs the whole graph asserting visited nodes and the final state written to the case; resume from a persisted out; flowchart vs design doc;
plus two fixes from bl-e8c2f99f (backlog readback accepts only committed rows; dry runs don't touch the backlog). Fixtures reuse tests/test_doctor.py.
Chinese by design: chat messages and answers fed to the family-facing flow."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from gideon.adapters import flowgraph as FG
from gideon.coord import ops as CO
from gideon.doctor import run as R
from gideon.doctor import store as S
from gideon.doctor import trigger as T
from gideon.doctor import family as FM
from tests import test_doctor_family as FAM
from tests.test_doctor import GOOD, NOW, PHOTO, THREAD, FakeBL, FakeFs, deps, mk_case, runner

ROOT = Path(__file__).resolve().parents[1]
APP = R.graph()


# ------------------------------------------------------------------ every conditional edge (change its target / criterion → one goes red)

@pytest.mark.parametrize("src,state,dst", [
    ("read", {"verdict": "skipped"}, "finish"),
    ("read", {"verdict": "read_failed"}, "finish"),
    ("read", {"verdict": "lost"}, "finish"),
    ("read", {"verdict": "read"}, "locate"),
    ("read", {"verdict": "resume", "real": True}, "file"),
    ("read", {"verdict": "resume", "real": False}, "preview"),
    ("locate", {"verdict": "no_prior"}, "finish"),
    ("locate", {"verdict": "located"}, "settle"),
    ("settle", {"verdict": "waiting"}, FG.END),
    ("settle", {"verdict": "settled"}, "dedup"),
    ("dedup", {"verdict": "dup"}, "finish"),
    ("dedup", {"verdict": "thread_cap"}, "finish"),
    ("dedup", {"verdict": "judge"}, "judge"),
    ("dedup", {"verdict": "fresh"}, "cap"),
    ("judge", {"verdict": "not_unhappy"}, "finish"),
    ("judge", {"verdict": "unhappy"}, "cap"),
    ("cap", {"verdict": "capped"}, "finish"),
    ("cap", {"verdict": "under"}, "consult"),
    ("consult", {"verdict": "failed", "real": True}, "finish"),
    ("consult", {"verdict": "consulted", "real": False}, "preview"),
    ("consult", {"verdict": "consulted", "real": True}, "file"),
    ("file", {"verdict": "failed"}, "finish"),
    ("file", {"verdict": "filed_only"}, "finish"),
    ("file", {"verdict": "filed"}, "reply"),
    ("read", {"verdict": "retell"}, "tell"),
    ("dedup", {"verdict": "send"}, "send"),
    ("dedup", {"verdict": "diagnose"}, "consult"),
    ("fix", {"verdict": "failed", "real": True}, "finish"),
    ("fix", {"verdict": "send", "real": True}, "send"),
    ("fix", {"verdict": "send", "real": False}, "consult"),
    ("fix", {"verdict": "diagnose", "real": True}, "consult"),
    ("finish", {"verdict": "tell"}, "tell"),
    ("finish", {"verdict": "done"}, FG.END),
])
def test_each_conditional_edge(src, state, dst):
    # Red if: any router's criterion or exit table changes (dry run reaching file = a real item; resume ignores dry run → a dry run files)
    assert FG.route(APP, src, state) == dst


def test_flowchart_matches_design_doc():
    # Red if: the graph changes (node / edge) without updating the mermaid block in docs/design/doctor-graph.md
    assert FG.doc_problem(APP, ROOT / "docs/design/doctor-graph.md", "doctor-case") is None


# ------------------------------------------------------------------ whole graph: one per early exit

def _run(case, d):
    final, path = FG.trace(R.CaseFlow(case, d).build(), {"real": bool(d.real)})
    return final.get("status"), path


@pytest.fixture
def queued(monkeypatch):
    got = []
    monkeypatch.setattr(CO, "queue_add", lambda bl, ids, after="": got.append((tuple(ids), after)) or CO.Enqueued(list(ids), {}))
    return got


def test_answer_flowchart_and_edges():
    # Red if: the answer-correction graph changes without the doc, or some exit has no scenario reaching it
    app = FM.graph()
    assert FG.doc_problem(app, ROOT / "docs/design/doctor-graph.md", "doctor-answer") is None
    msgs = FAM.thread("sam")
    target = msgs[1]
    reads = {"answer": "", "reads": [{"cap": "school.calendar_snapshot", "args": {}}]}
    bad = {"answer": "刚才纠错了一下。", "reads": []}
    ok = {"answer": FAM.FIXED, "reads": []}
    paths = []

    def go(nodes, state, answers, who="sam", asked=None):
        d = FAM.deps(FakeFs(msgs), FAM.Model(answers=answers), FAM.Tell())
        before = [dict(msgs[0], text=asked or msgs[0]["text"]), target]
        final, path = FG.trace(FM.AnswerFlow(FAM.mk(who, mid=f"om_a{len(paths)}"), before, msgs[3:], target, d, {}).build(), {})
        assert path == nodes and (final.get("got") or {}).get("state") == state, (path, final)
        paths.append(path)

    go(["prepare"], "none", (), who="grandma", asked="Alex 在家吗")
    go(["prepare", "ask"], None, ())
    go(["prepare", "ask", "read", "ask", "check"], "ready", (reads, ok))
    go(["prepare", "ask", "check", "ask", "check"], "ready", (bad, ok))
    go(["prepare", "ask", "check", "ask", "check", "ask", "check"], None, (bad, bad, bad))
    assert FG.missing_edges(app, paths) == []


def test_paths_cover_every_edge(queued, monkeypatch):
    """All scenarios in one test (so missing_edges sees every path under xdist): every early exit reaches finish and writes its final state to the case;
    a missing scenario / unreachable edge → missing_edges non-empty, red."""
    paths = []

    def go(case, d, want, nodes):
        st, path = _run(case, d)
        assert st == want and path == nodes, (want, st, path)
        if want not in ("waiting", "dry-run") and d.real:
            assert S.get(case["id"])["status"] == want          # finish really wrote it back (⛔ not only in memory)
        paths.append(path)

    def scene(tag, n=5, extra=(), **kw):
        """Own thread / message ids per scenario (new_case dedupes by mid: the same mid returns another scenario's case)."""
        msgs = [dict(m, id=m["id"] + tag) for m in THREAD[:n]]
        msgs[4:4] = list(extra)
        return mk_case(mid=kw.pop("mid", "om_w2" + tag), thread="omt_" + tag, **kw), FakeFs(msgs)

    # skipped: not Alex's complaint
    c = S.new_case(kind="unhappy", mid="om_t", thread="omt_t", thread_id="omt_t", text="你错了", bot="elsa", actor="mia",
                   level=T.STRONG, rule="deny", chat_type="p2p", now=NOW - 120)
    go(c, deps(FakeFs(THREAD), FakeBL(), runner()), "skipped", ["read", "finish"])

    # read_failed: thread unreadable → retry (counted)
    class Broken(FakeFs):
        def thread_messages(self, tid, limit=40):
            raise OSError("Feishu 5xx")
    c, _ = scene("rf")
    go(c, deps(Broken(THREAD), FakeBL(), runner()), "retry", ["read", "finish"])
    assert S.get(c["id"])["tries"] == 1

    # lost: Alex's message isn't in the thread
    go(mk_case(mid="om_gone", thread="omt_lost"), deps(FakeFs(THREAD), FakeBL(), runner()), "lost", ["read", "finish"])

    # no_prior: no bot reply before this message
    fs = FakeFs([{"id": "om_q", "from_bot": False, "text": "为啥 cpu 很高"}])
    go(mk_case(mid="om_q", text="为啥 cpu 很高", level=T.WEAK, rule="doubt", thread="omt_np"),
       deps(fs, FakeBL(), runner()), "no_prior", ["read", "locate", "finish"])

    # waiting: the bot hasn't finished replying (case not written)
    c, fs = scene("wait", n=4, ts=NOW - 10)
    go(c, deps(fs, FakeBL(), runner()), "waiting",
       ["read", "locate", "settle"])

    # normal: strong → cap → consult → file → reply → finish
    c, fs = scene("ok")
    go(c, deps(fs, FakeBL(), runner(GOOD)), "filed",
       ["read", "locate", "settle", "dedup", "cap", "consult", "file", "reply", "finish"])

    # dup: same reply complained about in the same thread, another case holds the key
    c, fs = scene("ok", mid="om_w2bok", ts=NOW - 100, extra=[{"id": "om_w2bok", "from_bot": False, "text": "你错了"}])
    go(c, deps(fs, FakeBL(), runner(GOOD)), "dup",
       ["read", "locate", "settle", "dedup", "finish"])

    # thread_cap: already intervened MAX_PER_THREAD times in this thread (another reply complained about, keys don't collide)
    for i in range(R.MAX_PER_THREAD):
        S.update(mk_case(mid=f"om_old{i}", thread="omt_cap")["id"], status="filed")
    c, fs = scene("cap")
    go(c, deps(fs, FakeBL(), runner(GOOD)), "dup",
       ["read", "locate", "settle", "dedup", "finish"])

    # not_unhappy: the local weak-signal re-check says not a complaint
    c, fs = scene("nu", text="啥意思 没看懂", level=T.WEAK, rule="doubt")
    go(c, deps(fs, FakeBL(), runner({"unhappy": False, "why": "只是问问"})), "not_unhappy",
       ["read", "locate", "settle", "dedup", "judge", "finish"])

    # weak signal confirmed → cloud (dry run: preview, nothing filed)
    c, fs = scene("wd", text="啥意思 没看懂", level=T.WEAK, rule="doubt")
    go(c, deps(fs, FakeBL(), runner({"unhappy": True, "why": "纠正"}, GOOD), real=False), "dry-run",
       ["read", "locate", "settle", "dedup", "judge", "cap", "consult", "preview"])

    # capped: cloud cases today reached the cap
    monkeypatch.setattr(R, "MAX_PER_DAY", 1)
    S.ledger_add({"ts": int(NOW), "day": S.day(NOW), "case": "dc-other", "tier": "cloud"})
    c, fs = scene("capped")
    go(c, deps(fs, FakeBL(), runner(GOOD)), "capped",
       ["read", "locate", "settle", "dedup", "cap", "finish"])
    monkeypatch.setattr(R, "MAX_PER_DAY", 12)

    # consult fails: no result from any cloud tier → retry
    c, fs = scene("cf")
    go(c, deps(fs, FakeBL(), runner(None)), "retry",
       ["read", "locate", "settle", "dedup", "cap", "consult", "finish"])

    # resume: the case has a valid out → file (real) / preview (dry run) right after reading, ⛔ no cloud call / early exit
    for real, want, tail in ((True, "filed", ["file", "reply", "finish"]), (False, "dry-run", ["preview"])):
        c, fs = scene(f"resume{real}")
        S.update(c["id"], status="retry", out={**GOOD, "backend": "codex"})
        calls = []
        go(S.get(c["id"]), deps(fs, FakeBL(), runner(calls=calls), real=real), want, ["read", *tail])
        assert calls == []

    # file fails: filing raises → retry, the valid result stays in the case
    class AddFails(FakeBL):
        def add(self, *a, **k):
            raise OSError("db down")
    c, fs = scene("ff")
    go(c, deps(fs, AddFails(), runner(GOOD)), "retry",
       ["read", "locate", "settle", "dedup", "cap", "consult", "file", "finish"])
    assert S.get(c["id"])["out"]["title"] == GOOD["title"]

    # filed_only: error trigger with no notice message to reply to → file only
    e = S.new_case(kind="error", mid="", thread="err:x", thread_id="", root_id="", text="[dispatch] stuck", bot="system",
                   actor="alex", level=T.STRONG, rule="error:dispatch", chat_type="", reply_to="", now=NOW - 120)
    go(e, deps(FakeFs([]), FakeBL(), runner({**GOOD, "evidence": ["[dispatch] stuck"]})), "filed",
       ["read", "locate", "settle", "dedup", "cap", "consult", "file", "finish"])

    # ---- family cases (bl-20451340): cap → fix → send → consult → file → finish → tell
    def family(who, want, nodes, model=None, tell=None, msgs=None, **patch):
        c = FAM.mk(who, mid=f"om_u_{len(paths)}")
        msgs = [dict(m, id=c["mid"] if m["id"] == "om_u" else m["id"] + c["mid"]) for m in msgs or FAM.thread(who)]
        c = S.update(c["id"], thread=c["id"], **patch)
        d = FAM.deps(FakeFs(msgs), model or FAM.Model(), tell or FAM.Tell())
        go(c, d, want, nodes)
        return c

    head = ["read", "locate", "settle", "dedup"]
    family("grandma", "filed", [*head, "cap", "fix", "send", "consult", "file", "finish", "tell"])
    family("sam", "filed", [*head, "cap", "fix", "consult", "file", "finish", "tell"], msgs=FAM.answered("sam"),
           model=FAM.Model(answers=({"answer": FAM.FIXED, "already_correct": True, "reads": []},)))
    family("sam", "retry", [*head, "cap", "fix", "finish"], model=FAM.Model(answers=()))
    family("sam", "filed", [*head, "send", "consult", "file", "finish", "tell"], fix={"state": "ready", "text": FAM.FIXED})
    family("sam", "filed", [*head, "consult", "file", "finish", "tell"], fix={"state": "sent", "text": FAM.FIXED})
    c = S.new_case(kind="unhappy", mid="om_rt", thread="omt_rt", thread_id="omt_rt", text="你错了", bot="elsa",
                   actor="sam", level=T.STRONG, rule="deny", chat_type="p2p", now=NOW - 120)
    S.update(c["id"], status="retry", pending_tell={"status": "capped", "log": "x"})
    go(S.get(c["id"]), FAM.deps(FakeFs(THREAD), FAM.Model(), FAM.Tell()), "capped", ["read", "tell"])

    old = S.new_case(kind="unhappy", mid="om_cap", thread="omt_cap", thread_id="omt_cap", text="你错了", bot="elsa",
                     actor="sam", level=T.STRONG, rule="deny", chat_type="p2p", now=NOW - 120)
    S.update(old["id"], status="retry", fix={"state": "sent", "text": FAM.FIXED})
    monkeypatch.setattr(S, "cloud_cases_on", lambda day: [f"dc-{i}" for i in range(R.MAX_PER_DAY)])
    go(S.get(old["id"]), FAM.deps(FakeFs([dict(THREAD[0]), {"id": "om_cap", "from_bot": False, "text": "你错了"},
                                          {"id": "om_cap2", "from_bot": True, "text": "好的"}]), FAM.Model(),
                                  FAM.Tell()), "capped", ["read", "locate", "settle", "dedup", "finish", "tell"])

    assert FG.missing_edges(APP, paths) == []


# ------------------------------------------------------------------ side fix bl-e8c2f99f

class OutboxBL(FakeBL):
    """DB disconnected: add / transition only reach the local outbox (visible in the overlay view), not readable from the DB."""

    def read_back(self, i):
        return None


def test_outbox_only_item_is_retry_not_filed(queued):
    # Red if: readback uses get (optimistic view with outbox) → replies "scheduled" to Alex with it only in the outbox
    case, fs = mk_case(), FakeFs(THREAD)
    assert R.process(case, deps(fs, OutboxBL(), runner(GOOD))) == "landing"
    assert fs.sent == [] and S.get(case["id"])["out"]["title"] == GOOD["title"] and S.get(case["id"])["status"] == "retry"


def test_outbox_only_note_on_replay_is_retry(queued):
    # Red if: replay protection sees this case's marker in items() (with outbox) and counts it filed → replies although not in the DB
    case = mk_case()
    tagged = SimpleNamespace(id="bl-00000001", title="x", status="open", notes=f"doctor-case:{case['id']}", log=[])
    bl = OutboxBL([tagged])
    S.update(case["id"], status="retry", out={**GOOD, "backend": "codex"})
    fs = FakeFs(THREAD)
    assert R.process(S.get(case["id"]), deps(fs, bl, runner())) == "landing" and fs.sent == []


def test_dry_run_never_touches_backlog():
    # Red if: a dry run reads open items (items syncs the outbox) / checks existing (get syncs too) → a dry run writes
    touched = []

    class NoTouch:                              # record what was touched (⛔ raising: the broad catch in validation would swallow it)
        def __getattr__(self, name):
            touched.append(name)
            return lambda *a, **k: SimpleNamespace(status="open", notes="", log=[])
    calls = []
    out = {**GOOD, "existing": "bl-481dc60b"}
    d = deps(FakeFs(THREAD), NoTouch(), runner(out, calls=calls), real=False)
    st = R.process(mk_case(), d)
    assert st == "dry-run" and "演练不读排期" in calls[0][0].prompt and set(touched) <= {"read_back"}
    # existing is checked with read-only read_back: preview recognizes "add a note" like a real run (⛔ not always "new")
    assert touched and any(" existing bl-481dc60b" in line for line in d.out)


def test_replay_real_photo_case_matches_recorded_result(queued):
    # Replay of a real case (old version: filed / created / P0 to the front): same thread + same cloud result,
    # Red if: final state, filing, enqueue or reply differ from what the old version recorded, or any node misses a write-back (result / backlog / reply_mid)
    case, fs, bl = mk_case(), FakeFs(THREAD), FakeBL()
    assert R.process(case, deps(fs, bl, runner(GOOD))) == "filed"
    c = S.get(case["id"])
    [it] = bl.items()
    assert (c["status"], c["backlog"], c["backlog_action"], c["reply_mid"]) == ("filed", it.id, "created", "om_doc")
    assert c["result"]["severity"] == "P0" and c["result"]["cause"] == "not_as_asked" and queued == [((it.id,), CO.FRONT)]
    [(to, text, key)] = fs.sent
    assert to == "om_w2" and key == f"doctor:{case['id']}" and text == R.render({**c["result"], "answer": GOOD["answer"]}, it.id, "created")
    assert [e["text"] for e in c["log"]][1:] == ["cloud result valid, filing", "item " + it.id + " (created)",
                                                              "replying", "replied om_doc, item " + it.id + " (created)"]
    assert PHOTO[:10] in it.notes


def test_outbox_wait_does_not_burn_tries_then_files_once_landed(queued):
    # Red if: a write only in the outbox counts as a failed try → after MAX_TRIES rounds offline the case fails, then the item lands and nobody answers Alex;
    # Red if: after it lands it isn't recognized by case id and another is filed
    class Laggy(FakeBL):
        landed = False

        def read_back(self, i):
            return self.byid.get(i) if self.landed else None
    case, fs, bl = mk_case(), FakeFs(THREAD), Laggy()
    for _ in range(R.MAX_TRIES + 1):
        assert R.process(S.get(case["id"]), deps(fs, bl, runner(GOOD))) == "landing"
    c = S.get(case["id"])
    assert c["tries"] == 0 and c["out"]["title"] == GOOD["title"] and fs.sent == [] and len(bl.items()) == 1
    bl.landed = True
    assert R.process(S.get(case["id"]), deps(fs, bl, runner())) == "filed"
    assert len(bl.items()) == 1 and len(fs.sent) == 1 and not S.get(case["id"])["landing_since"]


def test_unreachable_readback_waits_but_sql_error_counts(queued):
    # Red if: DB unreachable on readback counts as an ordinary failure; or a real rejection (SqlError) is treated as waiting and never counted
    from gideon.dev import backlogdb as BD

    class Down(FakeBL):
        err = BD.Unreachable("unreachable")

        def read_back(self, i):
            raise self.err
    case = mk_case()
    assert R.process(case, deps(FakeFs(THREAD), Down(), runner(GOOD))) == "landing" and S.get(case["id"])["tries"] == 0
    bad = Down()
    bad.err = BD.SqlError("rejected")
    assert R.process(S.get(case["id"]), deps(FakeFs(THREAD), bad, runner())) == "retry" and S.get(case["id"])["tries"] == 1
    assert not S.get(case["id"])["landing_since"]              # an ordinary failure clears the landing timer (⛔ else the next NotLanded counts from the old time and times out at once)


def test_graph_without_final_status_raises(monkeypatch):
    # Red if: a graph ending without a final state silently returns retry (case not written, no try counted, reruns forever)
    class NoEnd:
        def invoke(self, state):
            return {"verdict": "odd"}
    monkeypatch.setattr(R.CaseFlow, "build", lambda self: NoEnd())
    with pytest.raises(RuntimeError, match="ended without a final state"):
        R.process(mk_case(), deps(FakeFs(THREAD), FakeBL(), runner()))


def test_feishu_client_config_error_is_not_a_read_failure():
    # Red if: an unknown bot (config error) counts as "thread read failed" → a config problem looks like network jitter
    def fs_for(bot):
        raise KeyError(bot)
    d = deps(FakeFs(THREAD), FakeBL(), runner())
    d.fs_for = fs_for
    with pytest.raises(KeyError):
        R.process(mk_case(), d)


def test_note_waiting_in_outbox_does_not_burn_tries(queued):
    # Red if: a note only in the outbox (DB row lacks the log) counts as failure → the case fails after a few offline rounds; once landed it's noted, one reply
    old = SimpleNamespace(id="bl-481dc60b", title="x", status="open", notes="", log=[])

    class NoteLag(FakeBL):
        landed = False

        def read_back(self, i):
            it = self.byid.get(i)
            return it if self.landed else SimpleNamespace(**{**vars(it), "log": []})
    case, fs, bl = mk_case(), FakeFs(THREAD), NoteLag([old])
    out = {**GOOD, "existing": "bl-481dc60b"}
    for _ in range(R.MAX_TRIES + 1):
        assert R.process(S.get(case["id"]), deps(fs, bl, runner(out))) == "landing"
    assert S.get(case["id"])["tries"] == 0 and len(bl.notes) == 1 and fs.sent == []
    bl.landed = True
    assert R.process(S.get(case["id"]), deps(fs, bl, runner())) == "filed" and len(bl.notes) == 1 and len(fs.sent) == 1


def test_outbox_wait_has_a_deadline(queued):
    # Red if: waiting for the DB has no limit → a case stuck in the outbox stays retry forever, takes a slot each round, nobody knows
    class Never(FakeBL):
        def read_back(self, i):
            return None
    case, bl = mk_case(), Never()
    assert R.process(case, deps(FakeFs(THREAD), bl, runner(GOOD))) == "landing"
    assert S.get(case["id"])["landing_since"] == NOW
    S.update(case["id"], landing_since=NOW - R.LAND_MAX_S)
    st = R.process(S.get(case["id"]), deps(FakeFs(THREAD), bl, runner()))
    assert st == "stuck" and "outbox" in S.get(case["id"])["log"][-1]["text"] and len(bl.items()) == 1
    # Red if: the stuck item may land later: another complaint about the same reply ⛔ must not grab the dedup key and file a duplicate
    fs2 = FakeFs(THREAD[:4] + [{"id": "om_w2c", "from_bot": False, "text": "你错了"}, THREAD[4]])
    assert R.process(mk_case(mid="om_w2c", ts=NOW - 100), deps(fs2, FakeBL(), runner(GOOD))) == "dup"


def test_landing_cases_do_not_starve_newer_ones(queued):
    # Red if: old landing cases fill every MAX_PER_TICK slot → during a long DB outage no new case (even a mere skipped) is processed
    class Never(FakeBL):
        def read_back(self, i):
            return None
    n = R.MAX_PER_TICK + 1
    msgs = [THREAD[0], *({"id": f"om_l{i}", "from_bot": False, "text": "你错了"} for i in range(n)), THREAD[4]]
    olds = []
    for i in range(n):
        c = mk_case(mid=f"om_l{i}", thread=f"omt_l{i}", ts=NOW - 1000 + i)
        S.update(c["id"], status="retry", out={**GOOD, "backend": "codex"}, landing_since=NOW - 60)
        olds.append(c["id"])
    new = S.new_case(kind="unhappy", mid="om_new", thread="omt_new", thread_id="omt_new", text="你错了", bot="elsa",
                     actor="mia", level=T.STRONG, rule="deny", chat_type="p2p", now=NOW - 30)
    R.tick(deps(FakeFs(msgs), Never(), runner()))
    assert S.get(new["id"])["status"] == "skipped"
    assert all("waiting for the item to reach the DB" in S.get(i)["log"][-1]["text"] for i in olds)     # landing cases take no slot: each was checked once


def test_stuck_cases_count_toward_thread_cap(queued):
    # Red if: stuck (may land later) doesn't count as intervened → MAX_PER_THREAD more can be filed in the thread
    for i in range(R.MAX_PER_THREAD):
        S.update(mk_case(mid=f"om_s{i}", thread="omt_stuck")["id"], status="stuck")
    msgs = [dict(m, id=m["id"] + "s") for m in THREAD]
    c = mk_case(mid="om_w2s", thread="omt_stuck")
    assert R.process(c, deps(FakeFs(msgs), FakeBL(), runner(GOOD))) == "dup"


def test_resume_is_not_ended_by_early_exits(queued):
    # Red if: a case with a valid result hits read failure / lost / thread cap on rerun → ended, nobody answers Alex once the outbox item lands
    class Broken(FakeFs):
        def thread_messages(self, tid, limit=40):
            raise OSError("Feishu 5xx")
    for tag, fs in (("broken", Broken(THREAD)), ("lost", FakeFs(THREAD[:1]))):
        c = mk_case(mid="om_w2" + tag, thread="omt_r" + tag)
        for i in range(R.MAX_PER_THREAD):                       # thread already at the intervention cap
            S.update(mk_case(mid=f"om_c{tag}{i}", thread="omt_r" + tag)["id"], status="filed")
        S.update(c["id"], status="retry", out={**GOOD, "backend": "codex"})
        bl = FakeBL()
        assert R.process(S.get(c["id"]), deps(fs, bl, runner())) == "filed", tag
        [it] = bl.items()
        assert 'Reply complained about: ""' in it.notes       # original not found ⛔ don't pass another bot message in the thread off as the one complained about


def test_landing_case_skips_thread_read(queued):
    # Red if: a landing case rereads the Feishu thread every round: replay protection goes by case id, no read needed
    class Counting(FakeFs):
        reads = 0

        def thread_messages(self, tid, limit=40):
            Counting.reads += 1
            return super().thread_messages(tid, limit)

    class Never(FakeBL):
        def read_back(self, i):
            return None
    case, bl = mk_case(), Never()
    assert R.process(case, deps(Counting(THREAD), bl, runner(GOOD))) == "landing" and Counting.reads == 1
    assert R.process(S.get(case["id"]), deps(Counting(THREAD), bl, runner())) == "landing" and Counting.reads == 1
