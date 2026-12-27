# -*- coding: utf-8 -*-
"""Unified entry for family messages: shared processing record + entry graph. Each test's comment says when it turns red; fakes injected throughout, no network.
Calendar notes and pushed texts are Chinese by design (family-facing)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from gideon.adapters import flowgraph as FG
from gideon.msgentry import claims as C, flow as MF, ledger as L

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "design" / "msg-entry.md"
MAIL = "<CAexampd@mail.gmail.com>"
KEY = f"gmail.msg:{MAIL}"


# ---------------------------------------------------------------- processing record

def test_keys_merge_across_sources_into_one_matter():
    # Red if: the thread key / message key of one mail create two matters (no cross-source merge → each pushes its own)
    lg_open = L.memory_ledger(now=1000)
    with lg_open() as lg:
        a = lg.matter([KEY], source="gmail-watch")
    with lg_open() as lg:
        b = lg.matter(["gmail.thread:188", KEY], source="convo-cal")
        assert a == b and lg.find(["gmail.thread:188"]) == a


def test_unknown_key_prefix_and_status_rejected():
    # Red if: a wrong key prefix / status is recorded anyway (into a ledger nobody can query, dedup lost)
    with L.memory_ledger()() as lg:
        with pytest.raises(ValueError):
            lg.matter(["gmail:188"], source="x")
        with pytest.raises(ValueError):
            lg.mark(KEY, "done", by="x")


def test_snippet_matches_mail_body_despite_formatting():
    # Red if: newlines / zero-width spaces / curly quotes / case stop the same message being recognized; too-short snippets (OK / Thanks) recorded too and collide
    msg = "Dear K2 Families,​ We’re excited to share some wonderful news! Ms. Tina Harmon is on the team."
    mail = ('(https://app.klasso.example) "Claire Morgan: Dear K2 Families, ..." "Dear K2 Families,\n​ We’re EXCITED to share some\n'
            'wonderful news! Ms. Tina Harmon is on the team. See you there"')
    with L.memory_ledger()() as lg:
        assert lg.add_snips([msg, "Thanks!"], by="klasso", ref="t") == 1
        assert lg.snip_hit(mail, by="klasso")["ref"] == "t"
        assert lg.snip_hit(mail, by="gmail-fallback") is None            # only the named path counts
        assert lg.snip_hit("Dear K3 families, something else entirely here today", by="klasso") is None


def test_covered_needs_every_message_and_long_enough():
    # Red if: one of several messages covered by the mail suppresses the whole item (the other is missed); a too-short snippet counts as covered
    with L.memory_ledger()() as lg:
        lg.add_body("Klasso: Claire Morgan: Hello K2 parents, I am so impressed with our students these past few weeks.", by="gmail-fallback")
        a = "Hello K2 parents, I am so impressed with our students these past few weeks."
        assert lg.covered([a], by="gmail-fallback")
        assert not lg.covered([a, "Reminder: pajama day is tomorrow, please bring a stuffie to class."], by="gmail-fallback")
        assert not lg.covered(["ok"], by="gmail-fallback") and not lg.covered([], by="gmail-fallback")


def test_own_calendar_changes_dedup_by_request_id_and_prune(tmp_path):
    # Red if: a replayed write is recorded twice; entries older than 60 days are not pruned (file grows forever)
    p = tmp_path / "l.json"
    with L.open_ledger(p, now=1_000_000) as lg:
        lg.add_own(rid="convo-cancel-1", op="cancel", day="2027-01-02", summary="钢琴课取消", source="Gmail 线程", by="convo-cal")
        lg.add_own(rid="convo-cancel-1", op="cancel", day="2027-01-02", summary="钢琴课取消", source="Gmail 线程", by="convo-cal")
        lg.matter([KEY], source="gmail-watch")
        assert len(lg.own()) == 1
    later = 1_000_000 + (L.KEEP_DAYS + 1) * 86400
    with L.open_ledger(p, now=later) as lg:
        assert lg.own() == [] and lg.find([KEY]) == ""


def test_open_ledger_atomic_and_exception_does_not_write(tmp_path):
    # Red if: an exception inside the block still writes back half; dry-run (read-only snapshot) writes to disk; an unreadable file crashes every round
    p = tmp_path / "l.json"
    with L.open_ledger(p) as lg:
        lg.mark(KEY, "seen", by="gmail-watch")
    with pytest.raises(RuntimeError):
        with L.open_ledger(p) as lg:
            lg.mark(KEY, "pushed", by="gmail-watch")
            raise RuntimeError("crashed midway")
    snap = L.snapshot_ledger(p)
    with snap() as lg:
        assert lg.status(KEY) == "seen"
        lg.mark(KEY, "pushed", by="x")
    with snap() as lg:                                                  # the copy reads and writes normally within the process
        assert lg.status(KEY) == "pushed"
    with L.open_ledger(p) as lg:
        assert lg.status(KEY) == "seen"
    p.write_text("{broken")
    with L.open_ledger(p) as lg:
        assert lg.status(KEY) == ""
    assert list(tmp_path.glob("l.bad-*")) and json.loads(p.read_text())["keys"] == {}


def test_lock_busy_raises_instead_of_waiting_forever(tmp_path):
    # Red if: waits forever while the lock is held (scheduled job hangs)
    import fcntl
    p = tmp_path / "l.json"
    with open(p.with_suffix(".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        with pytest.raises(L.LedgerBusy):
            with L.open_ledger(p, timeout_s=0.4, sleep=lambda s: None):
                pass


# ---------------------------------------------------------------- compose

CONVO = {"done": ["01-02(周六)「钢琴课」17:15–17:45 取消 —— 已从家庭日历去掉这一次"], "asks": [],
         "pend": ["老师提议 12 月 20 日(周日)补课,具体几点等老师定"], "days": ["2026-12-20", "2027-01-02"],
         "label": "钢琴 Jamie", "source": "Gmail 线程「Mia Away Jan 2nd」"}
BASE = {"title": "Jamie 老师问补课时间", "text": "要你做:\n· 回复 Jamie 12 月 20 日补课几点"}


def test_compose_one_message_todo_listed_once():
    # Red if: summary and conversation calendar become two messages; "要你做" (to do) still lists the day the conversation calendar handled (listed twice); a calendar change not in the title
    seen = []

    def rerender(days):
        seen.append(days)
        return BASE["title"], "要你做:不用做什么"
    m = MF.compose(BASE, CONVO, rerender)
    assert seen == [("2026-12-20", "2027-01-02")]
    assert m["title"] == "Jamie 老师问补课时间 · 已改日历"
    assert m["body"].count("12 月 20 日") == 1 and "已改:" in m["body"] and "还在等对方确认" in m["body"]


def test_compose_quiet_convo_keeps_summary_and_convo_only_matches_old_render():
    # Red if: the summary is swallowed when the conversation calendar has nothing to say; conversation-only format differs from its old own message
    assert MF.compose(BASE, {"done": [], "asks": [], "pend": ["x"]}, None) == {"title": BASE["title"], "body": BASE["text"]}
    assert MF.compose(None, {"done": [], "asks": []}) is None
    m = MF.compose(None, CONVO)
    assert m["title"] == "钢琴 Jamie:日程有变(已改家庭日历)" and m["body"].endswith("依据:Gmail 线程「Mia Away Jan 2nd」")


# ---------------------------------------------------------------- entry graph

class Box:
    def __init__(self, convo=None, push_ok=True):
        self.lg = L.memory_ledger(now=1000)
        self.convo, self.push_ok = convo, push_ok
        self.pushes, self.caldiff_known, self.convo_calls = [], [], 0

    def convo_fn(self, item):
        self.convo_calls += 1
        return self.convo

    def push(self, t, b):
        self.pushes.append((t, b))
        return self.push_ok

    def run(self, **kw):
        args = {"base": dict(BASE), "convo_fn": self.convo_fn, "caldiff_fn": self.caldiff_known.append,
                "base_render": lambda days: (BASE["title"], BASE["text"]), "push": self.push, "ledger": self.lg, **kw}
        return MF.run({"source": "gmail-watch", "keys": [KEY], "msg_keys": [KEY], "rid": "gmail-x"}, **args)


def _state(b: Box) -> dict:
    return {"item": {"source": "gmail-watch", "keys": [KEY], "msg_keys": [KEY], "rid": "gmail-x"},
            "deps": {"ledger": b.lg, "convo": b.convo_fn, "caldiff": b.caldiff_known.append,
                     "base_render": lambda days: (BASE["title"], BASE["text"]), "push": b.push},
            "base": dict(BASE), "convo": None, "msg": None, "result": ""}


def test_graph_edges_each_locked():
    # Red if: any conditional edge changes target (dup not skipped, retry goes on, pushes with nothing to say, records a failed push)
    app = MF.APP
    assert FG.route(app, "lookup", {"result": "dup"}) == "skip_dup"
    assert FG.route(app, "lookup", {"result": ""}) == "claim"
    assert FG.route(app, "claim", {"claim": "taken"}) == "skip_claimed"
    assert FG.route(app, "claim", {"claim": "busy"}) == "skip_busy"
    assert FG.route(app, "claim", {"claim": "mine"}) == "convo"
    assert FG.route(app, "claim", {"claim": "none"}) == "convo"
    assert FG.route(app, "convo", {"result": "retry"}) == "stop"
    assert FG.route(app, "convo", {"result": ""}) == "prepare"
    assert FG.route(app, "compose", {"msg": {"title": "t"}}) == "push"
    assert FG.route(app, "compose", {"msg": None}) == "record"
    assert FG.route(app, "push", {"push_ok": True}) == "record"
    assert FG.route(app, "push", {"push_ok": False}) == "stop"


def test_graph_paths_cover_every_edge_and_doc_in_sync():
    # Red if: a conditional edge no case walks; the diagram in the doc differs from the code
    paths = []
    b = Box(convo=dict(CONVO))
    final, p = FG.trace(MF.APP, _state(b))
    assert final["result"] == "pushed" and len(b.pushes) == 1
    paths.append(p)
    paths.append(FG.trace(MF.APP, _state(b))[1])                         # same mail again: dup
    paths.append(FG.trace(MF.APP, _state(Box(convo=None)))[1])           # conversation calendar undecided
    paths.append(FG.trace(MF.APP, {**_state(Box(convo={"done": [], "asks": [], "pend": []})), "base": None})[1])   # nothing to say
    paths.append(FG.trace(MF.APP, _state(Box(convo=dict(CONVO), push_ok=False)))[1])                          # push failed
    cl = C.MemoryClaims()                                                # another source holds the claim on the same item: do not push
    cl.claim(["klasso.body:conv.X:abc"], owner="klasso-watch", rid="klasso-1")
    st = _state(Box(convo=dict(CONVO)))
    final, p = FG.trace(MF.APP, {**st, "item": {**st["item"], "claims": ["klasso.body:conv.X:abc"]}, "deps": {**st["deps"], "claims": cl}})
    assert final["result"] == "busy" and p[-2:] == ["claim", "skip_busy"]   # it is still pushing: check the verdict next round
    paths.append(p)
    cl.done(["klasso.body:conv.X:abc"], owner="klasso-watch", rid="klasso-1")
    final, p = FG.trace(MF.APP, {**st, "item": {**st["item"], "claims": ["klasso.body:conv.X:abc"]}, "deps": {**st["deps"], "claims": cl}})
    assert final["result"] == "claimed" and p[-2:] == ["claim", "skip_claimed"]                    # it has pushed: do not push
    paths.append(p)
    assert FG.missing_edges(MF.APP, paths) == []
    assert FG.doc_problem(MF.APP, DOC, MF.NAME) is None


def test_caldiff_gets_own_changes_and_convo_days():
    # Red if: the calendar diff misses changes Gideon just made itself (treats them as external) / the days the conversation calendar handled
    b = Box(convo=dict(CONVO))
    with b.lg() as lg:
        lg.add_own(rid="convo-cancel-x", op="cancel", day="2027-01-02", summary="钢琴课取消", source="Gmail 线程", by="gmail-entry")
    b.run()
    (known,) = b.caldiff_known
    assert known["days"] == ["2026-12-20", "2027-01-02"] and [o["rid"] for o in known["own"]] == ["convo-cancel-x"]


def test_card_note_says_what_the_card_asks_and_only_when_a_card_went_out():
    # Red if: the summary omits that there is a confirm card / says there is one when none went out (skip / retry / dry_run / sent before with no proposal) / an unknown outcome reported as no card;
    # the card sentence is lost on re-push after a failure (a re-push must be the identical message)
    acts = {"card": "sent", "prop": {"actions": [{"rid": "a"}, {"rid": "b"}], "questions": ["q"]}}
    assert MF.card_note(acts) == "📌 日程确认卡:2 项家庭日历改动待你确认、1 个日程疑问,已由 Elsa 单独私信 Alex(在卡上点「确认写入日历」才会改日历)。"
    assert "1 个日程疑问" in MF.card_note({"card": "sent", "prop": {"actions": [], "questions": ["q"]}})
    assert "知道了" in MF.card_note({"card": "sent", "prop": {"questions": ["q"]}})
    assert "结果不明" in MF.card_note({"card": "unknown", "prop": None})
    for st in ("skip", "retry", "dry_run", ""):
        assert MF.card_note({"card": st, "prop": acts["prop"]}) == ""
    assert MF.card_note({"card": "sent", "prop": None}) == "" and MF.card_note(None) == ""
    assert MF.with_card(None, acts) is None

    b = Box(convo=dict(CONVO), push_ok=False)
    out = b.run(caldiff_fn=lambda known: acts)
    assert out["result"] == "partial" and b.pushes[0][1].endswith(MF.card_note(acts))
    b.push_ok = True
    assert b.run(caldiff_fn=lambda known: None)["result"] == "pushed" and b.pushes[1] == b.pushes[0]   # re-push carries the card sentence as is


def test_push_failure_keeps_convo_part_and_reuses_it_next_round():
    # Red if: after a failed push the next round reruns the conversation branch (note cleared, composed body changed → calendar change left unsaid / executor replay refused); old result kept after success
    b = Box(convo=dict(CONVO), push_ok=False)
    assert b.run()["result"] == "partial" and b.convo_calls == 1
    b.convo, b.push_ok = {"done": [], "asks": [], "pend": []}, True
    out = b.run()
    assert out["result"] == "pushed" and b.convo_calls == 1 and b.pushes[0] == b.pushes[1]
    with b.lg() as lg:
        assert lg.status(KEY) == "convo-said" and lg.get(lg.find([KEY])).get("parts") == {}


def test_said_by_convo_then_same_mail_is_dup_but_quiet_is_not():
    # Red if: a Gmail mail the conversation calendar already reported is summarized again; or a quiet verdict swallows the Gmail summary too
    b = Box(convo=dict(CONVO))
    b.run()
    assert b.run()["result"] == "dup" and len(b.pushes) == 1
    q = Box(convo={"done": [], "asks": [], "pend": []})
    with q.lg() as lg:
        lg.mark(KEY, "convo-quiet", by="convo-cal")
    assert q.run()["result"] == "pushed" and q.pushes == [(BASE["title"], BASE["text"])]


def test_convo_cron_item_always_runs_and_marks_said():
    # Red if: new changes from the cron round are swallowed as dup; mails not marked convo-said after speaking (Gmail pushes the summary again)
    b = Box()
    with b.lg() as lg:
        lg.mark(KEY, "convo-said", by="gmail-watch")
    out = MF.run({"source": "convo-cal", "keys": ["gmail.thread:188", KEY], "msg_keys": [KEY], "always": True, "rid": "c"},
                 convo=dict(CONVO), push=b.push, ledger=b.lg)
    assert out["result"] == "pushed" and len(b.pushes) == 1
    with b.lg() as lg:
        assert lg.item(KEY)["by"] == "gmail-watch"                      # the cron round ⛔ overwrites what the Gmail path recorded


def test_said_elsewhere_summary_pushed_without_calendar_todos():
    # Red if: the cron round (cannot wait for Gmail) reported the calendar first and the recovered Gmail drops the whole mail as dup (other content lost);
    # or the conversation branch runs again / the summary re-lists to-dos for those days / caldiff does not know they were handled
    b = Box(convo=dict(CONVO))
    with b.lg() as lg:
        lg.mark(KEY, "convo-said", by="convo-cal", days=["2027-01-02"])
    seen = []
    out = b.run(base_render=lambda days: seen.append(days) or ("T2", "摘要去掉那几天"))
    assert out["result"] == "pushed" and b.convo_calls == 0 and seen == [("2027-01-02",)]
    assert b.pushes == [("T2", "摘要去掉那几天\n\n(这段往来里的日历改动,对话日历已经单独说过)")]
    assert b.caldiff_known[0]["days"] == ["2027-01-02"]
    assert b.run()["result"] == "dup" and len(b.pushes) == 1


def test_dup_carries_last_title_for_source_to_finish_its_own_sends():
    # Red if: group push succeeded, DM did not, next round says dup without a title → the source cannot send the DM (dropped as dup)
    b = Box(convo=dict(CONVO))
    first = b.run()
    out = b.run()
    assert out["result"] == "dup" and out["msg"]["title"] == first["msg"]["title"]


def test_push_failure_reuses_composed_message_not_a_new_summary():
    # Red if: after a failed push the next round recomposes with a new summary (two versions: executor refuses replay of the same request_id / group sees both);
    # another source (cron) pushes the Gmail message kept unsent into its own outbox
    b = Box(convo={"done": [], "asks": [], "pend": []}, push_ok=False)
    assert b.run()["result"] == "partial"
    c = MF.run({"source": "convo-cal", "keys": [KEY], "msg_keys": [KEY], "always": True, "rid": "c"},
               convo=dict(CONVO), push=lambda t, x: b.pushes.append(("cron", t)) or True, ledger=b.lg)
    assert c["result"] == "pushed" and b.pushes[-1] == ("cron", "钢琴 Jamie:日程有变(已改家庭日历)")
    b.push_ok = True
    with b.lg() as lg:
        lg.mark(KEY, "seen", by="gmail-watch")                           # let the Gmail path run as usual (not elsewhere)
    out = b.run(base={"title": "新摘要", "text": "模型这轮写得不一样"})
    assert out["result"] == "pushed" and b.pushes[-1] == b.pushes[0]


def test_matter_merged_inside_convo_branch_still_cleared():
    # Red if: the conversation branch merges the thread key into another matter (id changes) and record clears by the old id → old result stays and is re-pushed as "not sent last time"
    b = Box()
    with b.lg() as lg:
        lg.matter(["gmail.thread:188"], source="convo-cal")

    def convo_fn(item):
        with b.lg() as lg:
            lg.put_part(lg.matter(["gmail.thread:188", KEY], source="convo-cal"), MF.part_name("convo", "gmail-watch"), dict(CONVO))
        return dict(CONVO)
    out = b.run(convo_fn=convo_fn)
    assert out["result"] == "pushed"
    with b.lg() as lg:
        mid = lg.find([KEY])
        assert mid == lg.find(["gmail.thread:188"]) and lg.get(mid).get("parts") == {}


def test_snippet_match_needs_same_conversation_recent_and_full_body():
    # Red if: same template of another class / same reminder a month ago / long notices with identical first 1500 chars but a changed date count as already pushed (new message silently lost)
    lg = L.memory_ledger(now=1_000_000)
    body = "Reminder: pajama day is tomorrow, bring a stuffie to class please. " * 3
    with lg() as led:
        led.add_body(body, by="gmail-fallback", ref="conv.AAAAAAAA1 conv.BBBBBBBB2")
        assert led.covered([body], by="gmail-fallback", ref="conv.AAAAAAAA1", at=1_000_000 + 3600)
        assert not led.covered([body], by="gmail-fallback", ref="conv.CCCCCCCC3", at=1_000_000 + 3600)
        assert not led.covered([body], by="gmail-fallback", ref="conv.AAAAAAAA1", at=1_000_000 + L.NEAR_S + 1)
        assert led.add_snips([body], by="klasso", ref="conv.AAAAAAAA1") == 1
        assert led.add_snips([body], by="klasso", ref="conv.BBBBBBBB2") == 1        # the same sentence also pushed in another conversation: recorded separately
        assert led.snip_hit(body, by="klasso", refs=["conv.BBBBBBBB2"], at=1_000_000)
        assert led.snip_hit(body, by="klasso", at=1_000_000 - L.NEAR_S - 1) is None
        long_a = "x" * 1600 + " date january 5"
        long_b = "x" * 1600 + " date january 9"
        led.add_snips([long_a], by="klasso", ref="conv.AAAAAAAA1")
        assert led.snip_hit(long_b, by="klasso") is None


def test_summary_pushed_with_quiet_convo_is_dup_after_crash():
    # Red if: summary pushed (conversation calendar quiet) but recorded convo-quiet; gmail crashes before recording its own state → next round regenerates the summary with the same request_id (executor refuses, mailbox stuck)
    b = Box(convo={"done": [], "asks": [], "pend": []})
    assert b.run()["result"] == "pushed"
    with b.lg() as lg:
        assert lg.status(KEY) == "pushed"
    assert b.run()["result"] == "dup" and len(b.pushes) == 1


def test_cron_spoke_while_gmail_waited_for_lock_goes_elsewhere():
    # Red if: while Gmail waited for the lock the cron round reported this mail (note cleared), the branch returns empty → treated as quiet, caldiff unaware asks again
    b = Box()

    def convo_fn(item):
        with b.lg() as lg:
            lg.mark(KEY, "convo-said", by="convo-cal", days=["2026-12-20"])
        return {"done": [], "asks": [], "pend": [], "days": []}
    out = b.run(convo_fn=convo_fn)
    assert out["result"] == "pushed" and b.caldiff_known[0]["days"] == ["2026-12-20"]
    assert "对话日历已经单独说过" in b.pushes[0][1]


def test_cron_never_pushes_stale_kept_message():
    # Red if: a draft composed last round (crash mid-push) is kept, the thread now has a new reply and verdict, yet the old draft is pushed → new change cleared with the note
    b = Box()
    item = {"source": "convo-cal", "keys": [KEY], "msg_keys": [KEY], "always": True, "rid": "c"}
    with b.lg() as lg:
        lg.put_part(lg.matter([KEY], source="convo-cal"), MF.part_name("msg", "convo-cal"), {"title": "旧稿", "body": "旧"})
    out = MF.run(item, convo=dict(CONVO), push=b.push, ledger=b.lg)
    assert out["result"] == "pushed" and b.pushes[0][0] == "钢琴 Jamie:日程有变(已改家庭日历)"


def test_kept_message_only_reused_by_same_mail_and_recomposed_on_new_convo_news():
    # Red if: an earlier mail's unsent draft is pushed by a later one (different rid) and the later summary is lost; the branch changed the calendar this round yet the old draft is pushed (nobody learns of the change)
    n = Box(convo={"done": [], "asks": [], "pend": []}, push_ok=False)
    assert n.run()["result"] == "partial"
    n.push_ok, n.convo = True, dict(CONVO)
    assert n.run()["result"] == "pushed" and "已改日历" in n.pushes[-1][0]
    b = Box(convo={"done": [], "asks": [], "pend": []}, push_ok=False)
    assert b.run()["result"] == "partial"
    b.push_ok = True
    other = MF.run({"source": "gmail-watch", "keys": [KEY, "gmail.msg:<other@x>"], "msg_keys": ["gmail.msg:<other@x>"], "rid": "gmail-y"},
                   base={"title": "第二封", "text": "第二封摘要"}, convo_fn=b.convo_fn, push=b.push, ledger=b.lg)
    assert other["result"] == "pushed" and b.pushes[-1] == ("第二封", "第二封摘要")
    out = b.run(base={"title": "重新生成的", "text": "不一样"})          # the first mail's own draft is still there (not cleared by the second): pushed as is
    assert out["result"] == "pushed" and b.pushes[-1] == b.pushes[0]


def test_elsewhere_record_keeps_days_and_cron_upgrades_own_quiet():
    # Red if: an elsewhere push records pushed but loses the days (dup rerun of caldiff asks again); a cron round's earlier convo-quiet cannot be upgraded to convo-said
    b = Box()
    with b.lg() as lg:
        lg.mark(KEY, "convo-said", by="convo-cal", days=["2027-01-02"], keywords=["钢琴"])
    b.run()
    with b.lg() as lg:
        assert lg.item(KEY)["days"] == ["2027-01-02"] and lg.item(KEY)["keywords"] == ["钢琴"]
    assert b.run()["days"] == ["2027-01-02"] and b.caldiff_known[0]["keywords"] == ["钢琴"]
    c = Box()
    k2 = "gmail.msg:<later@x>"
    with c.lg() as lg:
        lg.mark(k2, "convo-quiet", by="convo-cal")
    MF.run({"source": "convo-cal", "keys": [k2], "msg_keys": [k2], "always": True, "rid": "c"}, convo=dict(CONVO), push=c.push, ledger=c.lg)
    with c.lg() as lg:
        assert lg.status(k2) == "convo-said"


def test_ledger_sanitizes_ref_and_refreshes_repeat_push_time():
    # Red if: an old entry with an array ref makes add_snips raise TypeError (nothing recorded afterwards); a repeat push days later keeps only the old time (another path pushes again after 36h)
    data = {"snips": [{"s": "x" * 30, "by": "klasso", "ref": ["conv.A"], "ts": 1}]}
    lg = L.memory_ledger(now=1000, data=L._sanitize(data))
    body = "Reminder: pajama day is tomorrow, bring a stuffie please."
    with lg() as led:
        assert led.add_snips([body], by="klasso", ref="conv.AAAAAAAA1") == 1
    lg2 = L.memory_ledger(now=1000 + 3 * 86400, data=L._sanitize({"snips": []}))
    with lg2() as led:
        led.add_snips([body], by="klasso", ref="conv.AAAAAAAA1")
        led.now = 1000 + 9 * 86400
        led.add_snips([body], by="klasso", ref="conv.AAAAAAAA1")
        led.add_body(body, by="gmail-fallback", ref="conv.AAAAAAAA1")
        led.now = 1000 + 12 * 86400
        led.add_body(body, by="gmail-fallback", ref="conv.AAAAAAAA1")
        assert led.snip_hit(body, by="klasso", at=1000 + 9 * 86400 + 60)
        assert led.covered([body], by="gmail-fallback", ref="conv.AAAAAAAA1", at=1000 + 12 * 86400 + 60)
