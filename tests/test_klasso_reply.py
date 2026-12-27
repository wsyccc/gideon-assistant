# -*- coding: utf-8 -*-
"""school.klasso_reply: Alex only, only the pinned conversation, announcements redirected to 1:1, Send only after the input box reads back,
request_id idempotency + pre-send dedupe, readback = my latest message equals the text. Browser is fully faked (one fake Klasso world:
clicking Send adds one message of mine to the conversation); no network.
Assertions on Chinese fragments check user-facing error replies, which are Chinese by design."""
from __future__ import annotations

import contextlib
import json
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon.connectors import klasso_reply as R
from gideon.core.executor import Executor
from gideon.core.store import Store

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 17, 9, 0, tzinfo=ZoneInfo("America/Vancouver"))
ME = "person.00000000-0000-4000-8000-000000000001"
CLAIRE = "person.00000000-0000-4000-8000-000000000002"
AGNES = "person.00000000-0000-4000-8000-000000000003"
ANN = "conv.01EXAMPLECONVERSATION00006"        # Claire's announcement (canReply = false)
DM = "conv.01EXAMPLECONVERSATION00003"         # Alex <-> Claire 1:1
GROUP = "conv.01EXAMPLECONVERSATION00004"      # Alex + Claire + Grace
BODY = "Hi Ms. Morgan,\n\nThanks for letting us know. Mia will be ready.\n\nBest,\nAlex"


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


class World:
    """Fake Klasso: conversations (members / canReply / messages), local drafts, input box; clicking Send records the box text as a new message of mine."""

    def __init__(self):
        self.convs = {
            ANN: {"can": False, "author": CLAIRE, "owners": [CLAIRE], "people": {CLAIRE: "Claire  Morgan", AGNES: "Grace Young"},
                  "msgs": [{"id": "msg.ann1", "a": CLAIRE, "t": "Hi K2 Families, we will be away tomorrow.", "c": _iso(NOW.timestamp() - 3600)}]},
            DM: {"can": True, "author": ME, "owners": [CLAIRE], "people": {CLAIRE: "Claire  Morgan", ME: "Alex Smith"},
                 "msgs": [{"id": "msg.old", "a": ME, "t": "Thank you!", "c": "2026-09-30T20:01:44+00:00"}]},
            GROUP: {"can": True, "author": ME, "owners": [ME], "people": {CLAIRE: "Claire  Morgan", AGNES: "Grace Young", ME: "Alex Smith"},
                    "msgs": []},
        }
        self.box: dict[str, str] = {}               # conversation -> input box text (including local draft)
        self.cur = ""
        self.sent: list[tuple[str, str]] = []
        self.clicks = 0
        self.post_text = None                       # text the server records after Send (None = unchanged)
        self.click_raises = False
        self.click_noop = False                     # Send clicked but nothing went out
        self.load_fail = False
        self.typo = False                           # drop one character while typing (box readback mismatch)
        self.no_box = set()                         # these conversation pages have no input box
        self.sessions = 0
        self.me_visible = True
        self.n = 0

    def body(self, cid: str) -> str:
        c = self.convs[cid]
        conv = {"id": cid, "authorId": c["author"], "ownerIds": c["owners"], "membersCount": len(c["people"]),
                "permissions": {"canReply": c["can"]},
                "peopleConnection": {"edges": [{"personId": p, "person": {"id": p, "displayName": n}} for p, n in c["people"].items()]},
                "messagesConnection": {"edges": [{"message": {"id": m["id"], "authorId": m["a"], "content": m["t"], "createDate": m["c"],
                                                              "markupType": "PLAIN_TEXT"}} for m in c["msgs"]]}}
        return json.dumps({"data": {"conversation": {"conversation": conv}}})

    def listing(self) -> str:
        edges = [{"conversation": {"id": k, "membersCount": len(c["people"]), "authorId": c["author"], "ownerIds": c["owners"]}}
                 for k, c in self.convs.items()]
        return json.dumps({"data": {"conversationsSearch": {"conversationsConnection": {"edges": edges}}}})


class FakeBrowser:
    def __init__(self, w: World):
        self.w = w
        self.typed = False

    def load(self, conv_id, wait=7.0):
        if self.w.load_fail:
            raise RuntimeError("CDP disconnected")
        self.w.cur = conv_id
        bodies = [{"body": self.w.listing()}]
        if self.w.me_visible:
            bodies.append({"body": json.dumps({"data": {"person": {"person": {"id": ME, "canInitiateConversations": True}}}})})
        if conv_id in self.w.convs:
            bodies.append({"body": self.w.body(conv_id)})
        return {**R.parse_bodies(bodies), "href": R.CONV_URL + conv_id}

    def box_label(self):
        c = self.w.convs.get(self.w.cur)
        if not c or not c["can"] or self.w.cur in self.w.no_box:
            return ""
        others = [n for p, n in c["people"].items() if p != ME]
        return f"Send a message to {others[0]}..." if len(others) == 1 else "Send a message to the group..."

    def box_text(self):
        return self.w.box.get(self.w.cur, "")

    def clear(self):
        self.w.box[self.w.cur] = ""

    def draft(self):
        return self.w.box.get(self.w.cur, "")

    def type(self, body):
        self.typed = True
        t = "\n".join(R.body_lines(body))
        self.w.box[self.w.cur] = self.w.box.get(self.w.cur, "") + (t[:-1] if self.w.typo else t)

    def send_enabled(self):
        return bool(self.w.box.get(self.w.cur, "").strip())

    def click_send(self):
        self.w.clicks += 1
        if self.w.click_raises:
            raise RuntimeError("connection dropped after clicking Send")
        if self.w.click_noop:
            return
        text = self.w.box.get(self.w.cur, "")
        self.w.sent.append((self.w.cur, text))
        self.w.n += 1
        self.w.convs[self.w.cur]["msgs"].append({"id": f"msg.new{self.w.n}", "a": ME, "t": self.w.post_text if self.w.post_text is not None else text,
                                                "c": _iso(datetime.now(timezone.utc).timestamp())})
        self.w.box[self.w.cur] = ""


@pytest.fixture
def world(monkeypatch):
    w = World()

    @contextlib.contextmanager
    def session():
        w.sessions += 1
        yield FakeBrowser(w)

    monkeypatch.setattr(R, "SESSION", session)
    monkeypatch.setattr(R, "SLEEP", lambda s: None)
    return w


def ex(tmp_path):
    reg = C.load(ROOT / "config")
    return Executor(reg, Store(tmp_path / "s.db"), lock_dir=tmp_path / "l", now=lambda: NOW, allow_disabled=True, allow_any_host=True)


def run(e, args, *, rid="rid-1", who=("cli", "alex")):
    return e.execute(R.CAP, args, principal_kind=who[0], principal_id=who[1], request_id=rid)


def test_reply_in_direct_conversation_reads_back(world, tmp_path):
    # Fails if: not sent in the pinned conversation, not the full text (lost line breaks / truncated), or success without readback
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY, "teacher_id": CLAIRE, "teacher": "Claire Morgan"})
    assert o.status == "succeeded", o.as_dict()
    assert world.sent == [(DM, "\n".join(R.body_lines(BODY)))]
    assert o.receipt.result["teacher"] == "Claire Morgan" and o.receipt.result["via_direct"] is False
    assert o.receipt.verify["match"] is True and o.receipt.verify["message_id"] == "msg.new1"


def test_announcement_goes_to_existing_direct_conversation(world, tmp_path):
    # Fails if: announcements (canReply=false) also get typed into / sent to a group chat / 1:1 members not verified
    o = run(ex(tmp_path), {"conv_id": ANN, "body": BODY})
    assert o.status == "succeeded", o.as_dict()
    assert [c for c, _ in world.sent] == [DM]
    assert o.receipt.result["via_direct"] is True and o.receipt.result["teacher_id"] == CLAIRE


def test_announcement_without_direct_conversation_is_not_sent(world, tmp_path):
    # Fails if: with no 1:1 conversation we create one for Alex / send elsewhere; the message must tell him to use Privately reply
    del world.convs[DM]
    o = run(ex(tmp_path), {"conv_id": ANN, "body": BODY})
    assert o.status == "failed" and "Privately reply" in o.message and world.clicks == 0


def test_group_conversation_goes_to_teacher_direct_only(world, tmp_path):
    # Fails if: a group chat that allows replies gets the message (other parents/teachers would see it while the confirm card names only the teacher);
    # or a pinned teacher not in the conversation still gets it; or an unidentifiable group teacher still gets it
    o = run(ex(tmp_path), {"conv_id": GROUP, "body": BODY, "teacher_id": "person.00000000-0000-4000-8000-000000000004"}, rid="a")
    assert o.status == "failed" and "不在这条会话里" in o.message and world.clicks == 0
    o = run(ex(tmp_path), {"conv_id": GROUP, "body": BODY}, rid="b")
    assert o.status == "failed" and "认不出" in o.message and world.clicks == 0
    o = run(ex(tmp_path), {"conv_id": GROUP, "body": BODY, "teacher_id": CLAIRE}, rid="c")
    assert o.status == "succeeded" and world.sent == [(DM, "\n".join(R.body_lines(BODY)))] and o.receipt.result["via_direct"] is True
    del world.convs[DM]
    o = run(ex(tmp_path), {"conv_id": GROUP, "body": "Another note", "teacher_id": CLAIRE}, rid="d")
    assert o.status == "failed" and "群聊" in o.message and "Privately reply" in o.message and world.clicks == 1


def test_only_alex_can_send(world, tmp_path):
    # Fails if: the actor check is removed -> Sam answering "do it" in the thread would send from Alex's Klasso
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY}, who=("ha_user", "ha-user-sam-example"))
    assert o.status == "failed" and "Alex" in o.message and world.sessions == 0 and world.clicks == 0


def test_same_request_id_never_sends_twice(world, tmp_path):
    # Fails if: executor / connector are not idempotent and a replayed confirmation (process restart redelivery) sends again
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}).status == "succeeded"
    again = run(e, {"conv_id": DM, "body": BODY})
    assert again.receipt.replayed and world.clicks == 1


def test_receipt_lost_but_message_present_does_not_resend(world, tmp_path):
    # Fails if: pre-send dedupe is removed -> a lost receipt (new store) double-sends; readback must accept the already-sent message
    assert run(ex(tmp_path / "a"), {"conv_id": DM, "body": BODY}).status == "succeeded"
    o = run(ex(tmp_path / "b"), {"conv_id": DM, "body": BODY})
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is True and world.clicks == 1
    assert o.receipt.verify["message_id"] == "msg.new1"


def test_old_identical_message_does_not_block_new_send(world, tmp_path):
    # Fails if: dedupe ignores the time window -> "Thank you!" sent two months ago blocks today's "Thank you!"
    o = run(ex(tmp_path), {"conv_id": DM, "body": "Thank you!"})
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is False and world.clicks == 1


def test_box_mismatch_clears_and_does_not_send(world, tmp_path):
    # Fails if: Send is clicked without reading back the box -> typos / missing characters reach the teacher
    world.typo = True
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "对不上" in o.message and world.clicks == 0 and world.box[DM] == ""


def test_foreign_draft_is_kept_and_not_sent(world, tmp_path):
    # Fails if: someone else's draft in the box gets cleared (unrecoverable) / sent prefixed to the text
    world.box[DM] = "half-written old draft"
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "草稿" in o.message and world.clicks == 0 and world.box[DM] == "half-written old draft"


def test_own_leftover_draft_is_cleared_then_sent(world, tmp_path):
    # Fails if: an identical leftover text we failed to clear blocks every later send, or gets appended and sent twice
    world.box[DM] = BODY
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "succeeded" and world.sent == [(DM, "\n".join(R.body_lines(BODY)))]


def test_label_must_name_teacher_in_direct(world, tmp_path, monkeypatch):
    # Fails if: the box's recipient label is not checked -> a page parked on another 1:1 sends to the wrong person
    monkeypatch.setattr(FakeBrowser, "box_label", lambda self: "Send a message to Someone Else...")
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "不是发给" in o.message and world.clicks == 0


def test_no_input_box_is_failed(world, tmp_path):
    world.no_box.add(DM)
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "输入框" in o.message and world.clicks == 0


@pytest.mark.parametrize("args", [{"conv_id": "conv.x", "body": BODY}, {"conv_id": DM, "body": "  \n "},
                                  {"conv_id": DM, "body": "x" * (R.MAX_BODY + 1)}, {"conv_id": DM, "body": BODY, "teacher_id": "person.bad"}])
def test_bad_params_never_open_browser(world, tmp_path, args):
    # Fails if: invalid params still connect to the browser / send; a body over the cap (cannot be echoed for confirmation) still goes out
    o = run(ex(tmp_path), args)
    assert o.status in ("failed", "needs_clarification", "rejected") and world.sessions == 0 and world.clicks == 0


def test_browser_failure_before_send_is_failed(world, tmp_path):
    # Fails if: failures before Send are recorded as unknown (Alex thinks it may have gone out) or swallowed
    world.load_fail = True
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and world.clicks == 0


def test_unknown_self_is_failed(world, tmp_path):
    world.me_visible = False
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "认不出" in o.message and world.clicks == 0


def test_failure_after_click_is_unknown_and_not_rerun(world, tmp_path):
    # Fails if: an error after Send is recorded as failed (would be resent) or a replay clicks again
    world.click_raises = True
    e = ex(tmp_path)
    o = run(e, {"conv_id": DM, "body": BODY})
    assert o.status == "unknown" and "don't rerun" in o.message
    world.click_raises = False
    again = run(e, {"conv_id": DM, "body": BODY})
    assert again.status == "unknown" and again.receipt.replayed and world.clicks == 1


def test_readback_mismatch_is_unknown(world, tmp_path):
    # Fails if: clicking Send counts as success without re-reading the conversation / comparing the text
    world.post_text = "Hi Ms. Morgan, Thanks"
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "unknown" and "is not this text" in o.receipt.verify["error"] and world.clicks == 1


def test_readback_line_breaks_must_match(world, tmp_path):
    # Fails if: comparison collapses newlines into spaces -> a changed line split still reports "readback matches"
    world.post_text = " ".join(R.body_lines(BODY))
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "unknown" and world.clicks == 1
    world.convs[DM]["msgs"][-1]["t"] = BODY.replace("\n\n", "\n​\n\n")      # Klasso inserts zero-width blank lines between paragraphs: not a change
    ok, _ = R.verify({"body": BODY}, {"conv_id": DM, "sent_at": 0}, None)
    assert ok is True


def test_readback_ignores_older_identical_message(world, tmp_path):
    # Fails if: readback ignores time -> Send did nothing, but an older identical message is taken as this one
    world.convs[DM]["msgs"].append({"id": "msg.older", "a": ME, "t": "Sure", "c": "2026-10-01T00:00:00+00:00"})
    ok, ev = R.verify({"body": "Sure"}, {"conv_id": DM, "sent_at": NOW.timestamp()}, None)
    assert ok is False and ev["last_mine"]["message_id"] == "msg.older"


def test_pinned_teacher_that_is_me_is_refused(world, tmp_path):
    # Fails if: the latest message in the notification round was Alex's own (teacher_id = me), the confirm card shows Alex,
    # yet sending silently switches to another person in the conversation -> actual recipient differs from the confirmed one
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY, "teacher_id": ME, "teacher": "Alex Smith"})
    assert o.status == "failed" and "你自己" in o.message and world.clicks == 0


def test_truncated_member_list_is_not_direct(world, tmp_path):
    # Fails if: only `people` is checked, not membersCount -> a group chat with a truncated member list is treated as 1:1
    world.convs[GROUP]["people"] = {CLAIRE: "Claire  Morgan", ME: "Alex Smith"}
    conv = R.parse_bodies([{"body": world.body(GROUP).replace('"membersCount": 2', '"membersCount": 9')}])["convs"][GROUP]
    assert conv["members"] == 9 and not R.is_direct(conv, ME, CLAIRE)


def test_new_teacher_message_resets_duplicate_check(world, tmp_path):
    # Fails if: the teacher wrote again, and Alex confirming the same reply is skipped as "already sent"
    # (the last one was sent by Alex in Klasso itself; a same-conversation same-text send by Gideon is blocked for 24h by the send record)
    t = datetime.now(timezone.utc).timestamp()
    world.convs[DM]["msgs"] += [{"id": "msg.mine1", "a": ME, "t": "Sounds good, thanks!", "c": _iso(t - 120)},
                                {"id": "msg.t2", "a": CLAIRE, "t": "Also, please bring a hat.", "c": _iso(t - 60)}]
    o = run(ex(tmp_path), {"conv_id": DM, "body": "Sounds good, thanks!"}, rid="b")
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is False and world.clicks == 1


def test_rehearse_and_errors_never_clear_foreign_draft(world, tmp_path, monkeypatch):
    # Fails if: rehearsal / pre-send error paths clear the box unconditionally -> Alex's unsent draft is deleted
    world.box[DM] = "Alex's own unsent draft"
    with pytest.raises(Exception):
        R.rehearse({"conv_id": DM, "body": BODY})
    assert world.box[DM] == "Alex's own unsent draft"
    monkeypatch.setattr(FakeBrowser, "box_label", lambda self: (_ for _ in ()).throw(RuntimeError("page not responding")))
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and world.box[DM] == "Alex's own unsent draft" and world.clicks == 0


def test_same_text_draft_is_used_not_retyped(world, tmp_path, monkeypatch):
    # Fails if: the box already holds exactly this text but we clear and retype -> any later failure loses that draft
    world.box[DM] = BODY
    world.typo = True                                   # a real retype would drop a character -> mismatch -> cleared
    monkeypatch.setattr(FakeBrowser, "send_enabled", lambda self: False)
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "Send" in o.message and world.box[DM] == BODY and world.clicks == 0


def test_click_without_effect_not_confirmed_by_older_same_reply(world, tmp_path):
    # Fails if: readback checks only the time window, not "existed before send" -> same reply two minutes ago, teacher replied (dedupe allows),
    # this Send did nothing, yet readback takes the old reply as this run's success
    t = datetime.now(timezone.utc).timestamp()
    world.convs[DM]["msgs"] += [{"id": "msg.mine1", "a": ME, "t": "Sure", "c": _iso(t - 60)},
                                {"id": "msg.t1", "a": CLAIRE, "t": "Great, see you", "c": _iso(t - 30)}]
    world.click_noop = True
    o = run(ex(tmp_path), {"conv_id": DM, "body": "Sure"})
    assert o.status == "unknown" and world.clicks == 1 and o.receipt.result["already_sent"] is False
    assert "msg.mine1" in o.receipt.result["before_ids"]


def test_newer_announcement_resets_duplicate_check_in_direct(world, tmp_path):
    # Fails if: when redirecting an announcement to 1:1 we only look at the teacher's latest in the 1:1 -> the teacher posts a new announcement,
    # and an identical reply in the 1:1 within 24h is skipped as "already sent"
    t = datetime.now(timezone.utc).timestamp()
    world.convs[DM]["msgs"].append({"id": "msg.mine2", "a": ME, "t": "Noted, thanks", "c": _iso(t - 3600)})
    world.convs[ANN]["msgs"].append({"id": "msg.ann2", "a": CLAIRE, "t": "Another update for families", "c": _iso(t - 600)})
    o = run(ex(tmp_path), {"conv_id": ANN, "body": "Noted, thanks"})
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is False and world.clicks == 1


def test_norm_and_box_match():
    # Fails if: comparison does not tolerate zero-width / NBSP / trailing whitespace, or treats a missing line as a match
    assert R.norm("Hi​  there\xa0!") == "Hi there !"
    assert R.box_matches("Hi\n\nThere \n", "Hi\n\nThere")
    assert not R.box_matches("Hi\nThere", "Hi\n\nThere\nAlex")
    assert R.norm_api("<p>Hi&nbsp;<b>there</b></p><br>ok", "HTML") == "Hi there\nok"
    assert R.text_key("A  b\n\n\u200b\nC ") == "A b\nC" != R.text_key("A b C")


def test_pin_checks_format_only():
    # Fails if: params are not validated before suspending (a bad conversation id still waits for Alex's confirmation)
    assert R.pin({"conv_id": "bad", "body": BODY})[0] is None
    got, why = R.pin({"conv_id": DM, "body": BODY, "teacher": " Claire  Morgan "})
    assert why == "" and got == {"conv_id": DM, "body": BODY, "teacher": "Claire Morgan"}


def test_registered_as_write_with_verify_on_server():
    cap = C.load(ROOT / "config").capability(R.CAP)
    assert cap.kind == "write" and cap.verify and cap.runs_on == ("server",)
    assert {p.name for p in cap.params if p.required} == {"conv_id", "body"}


def test_owner_confirm_gate_covers_klasso_reply():
    # Fails if: the model entry point (gideon ask) can send Klasso messages without confirmation
    from gideon.gateway import agent
    assert R.CAP in agent.OWNER_CONFIRM_CAPS


# ---------------------------------------------------------------- inferred recipient name check; unknown outcome blocks a new request_id

def test_inferred_recipient_name_must_match_pinned_teacher(world, tmp_path):
    # Fails if: the name check runs only when teacher == teacher_id -> the notification pins Grace (no teacher_id),
    # the announcement is inferred as created by Claire and sent to the 1:1 with Claire = wrong recipient
    o = run(ex(tmp_path), {"conv_id": ANN, "body": BODY, "teacher": "Grace Young"})
    assert o.status == "failed" and "对不上" in o.message and world.clicks == 0
    o = run(ex(tmp_path), {"conv_id": ANN, "body": BODY, "teacher": "Claire Morgan"}, rid="b")      # matching name: sends normally
    assert o.status == "succeeded" and o.receipt.result["teacher_id"] == CLAIRE and world.clicks == 1


def test_unknown_send_blocks_new_request_id_until_seen(world, tmp_path):
    # Fails if: Send outcome unknown and Klasso not yet showing it -> Alex confirms again (new request_id), dedupe misses it and Send is clicked again
    world.click_raises = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_raises = False
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "Klasso" in o.message and "结果不明" in o.message and world.clicks == 1
    o = run(ex(tmp_path / "other"), {"conv_id": DM, "body": BODY}, rid="c")        # still blocked with a lost receipt store (marker lives in the state dir)
    assert o.status == "failed" and world.clicks == 1
    world.box[DM] = ""                                                                # (connection dropped at Send; Alex has dealt with the leftover box text)
    o = run(e, {"conv_id": DM, "body": "Different wording, Alex"}, rid="d")         # different wording = a new message, sends
    assert o.status == "succeeded" and world.clicks == 2


def test_unknown_marker_released_when_message_shows_up(world, tmp_path):
    # Fails if: already read back (message visible in Klasso) but the marker still blocks / resends -> must take already_sent without clicking Send
    world.click_raises = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_raises = False
    world.convs[DM]["msgs"].append({"id": "msg.late", "a": ME, "t": BODY, "c": _iso(datetime.now(timezone.utc).timestamp())})
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is True and world.clicks == 1


def test_unknown_marker_expires_but_teacher_reply_does_not_release(world, tmp_path):
    # Fails if: the marker ignores the 24h window / is released because an identical message is visible and the teacher wrote after it (cannot tell whether that one came from the last Send)
    world.convs[DM]["msgs"].insert(0, {"id": "msg.t0", "a": CLAIRE, "t": "Hello", "c": "2026-09-30T19:00:00+00:00"})
    world.click_noop = True                                                           # click did nothing -> no readback = unknown
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    items = R._pending_load()
    items[0]["ts"] -= R.DUP_WINDOW + 60
    R._pending_save(items)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="b").status == "succeeded" and world.clicks == 2
    world.click_noop = True
    assert run(e, {"conv_id": DM, "body": "Noted"}, rid="c").status == "unknown"
    world.click_noop = False
    ts = R._pending_load()[-1]["ts"]
    # An identical message shows and the teacher wrote after it: it may have been sent elsewhere before Send, and the last one has not shown after the teacher's -> block
    world.convs[DM]["msgs"] += [{"id": "msg.lateNoted", "a": ME, "t": "Noted", "c": _iso(ts + 1)},
                                {"id": "msg.t2", "a": CLAIRE, "t": "Any update?", "c": _iso(ts + 60)}]
    o = run(e, {"conv_id": DM, "body": "Noted"}, rid="d")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 3


def test_unreadable_marker_file_fails_closed(world, tmp_path):
    # Fails if: a corrupt state file is treated as "no marker" / Send is clicked even though the marker could not be written
    R.pending_path().parent.mkdir(parents=True, exist_ok=True)
    R.pending_path().write_text("{broken")
    o = run(ex(tmp_path), {"conv_id": DM, "body": BODY})
    assert o.status == "failed" and "发两遍" in o.message and world.clicks == 0


def test_success_keeps_record_without_plain_text(world, tmp_path):
    # Fails if: a confirmed readback deletes this run's record (cannot tell whether that identical message is from this send; deleting may double send) / a read-only check of an old message
    # touches another run's record / the record stores the plain text (every send stays 24h)
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "succeeded" and len(R._pending_load()) == 1
    world.click_noop = True
    assert run(e, {"conv_id": DM, "body": "Thank you!"}, rid="b").status == "unknown"
    world.click_noop = False
    before = R.pending_path().read_text(encoding="utf-8")
    assert "Mia" not in before and "Thank you" not in before and len(R._pending_load()) == 2
    ok, _ = R.readback(DM, "msg.old", "Thank you!")                                  # the older identical message
    assert ok is True and R.pending_path().read_text(encoding="utf-8") == before
    o = run(e, {"conv_id": DM, "body": "Thank you!"}, rid="c")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 2
    world.convs[DM]["msgs"].append({"id": "msg.t2", "a": CLAIRE, "t": "Also, please bring a hat.",
                                    "c": _iso(datetime.now(timezone.utc).timestamp())})
    o = run(e, {"conv_id": DM, "body": BODY}, rid="d")                               # the teacher wrote again, still no click on the same text within 24h
    assert o.status == "failed" and "24 小时内只点一次" in o.message and world.clicks == 2


def test_marker_teacher_reset_uses_klasso_clock_only(world, tmp_path):
    # Fails if: the local marker time is compared with Klasso teacher message times -> with Klasso's clock a few minutes ahead,
    # a pre-existing teacher message looks newer than the marker and the unknown send is released as a new round = double send
    world.convs[DM]["msgs"].append({"id": "msg.skew", "a": CLAIRE, "t": "Please confirm.",
                                    "c": _iso(datetime.now(timezone.utc).timestamp() + 600)})
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


# ---------------------------------------------------------------- "teacher wrote again" must be provably later than the message from the last Send

def _marker_world(world):
    """The conversation starts with an older teacher message (other_at is set when the marker is written; markers without it never release, so the rule would be untestable)."""
    world.convs[DM]["msgs"].insert(0, {"id": "msg.t0", "a": CLAIRE, "t": "Hello", "c": "2026-09-30T19:00:00+00:00"})


def _teacher_before_click(monkeypatch, world, conv: str = DM):
    """After reading the conversation and before clicking Send (when _prepare checks the Send button last), the teacher posts in conv."""
    orig = FakeBrowser.send_enabled

    def send_enabled(self):
        if not any(m["id"] == "msg.mid" for m in world.convs[conv]["msgs"]):
            world.convs[conv]["msgs"].append({"id": "msg.mid", "a": CLAIRE, "t": "Oh, and bring a hat.",
                                              "c": _iso(datetime.now(timezone.utc).timestamp())})
        return orig(self)
    monkeypatch.setattr(FakeBrowser, "send_enabled", send_enabled)


def test_teacher_message_between_read_and_send_keeps_marker(world, tmp_path, monkeypatch):
    # Fails if: the marker uses only the pre-send other_at to detect "teacher wrote again" -> the teacher posts between reading and Send,
    # the outcome is unknown; when Alex re-confirms (new request_id) that message is later than other_at, the marker lapses and the same text is sent again = possible double send
    _marker_world(world)
    _teacher_before_click(monkeypatch, world)
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    mark = R._pending_load()[-1]
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1
    # The last message is not visible: however many teacher messages follow, none proves it is later (other texts from Alex don't count either): block (cost: rephrase / send manually)
    world.convs[DM]["msgs"] += [{"id": "msg.other", "a": ME, "t": "I'll check with Mia.", "c": _iso(mark["ts"] + 30)},
                                {"id": "msg.t2", "a": CLAIRE, "t": "Any update?", "c": _iso(mark["ts"] + 3600)}]
    assert run(e, {"conv_id": DM, "body": BODY}, rid="c").status == "failed" and world.clicks == 1
    # The identical message shows late (between the teacher's two) and teacher t2 is later: cannot tell whether it came from the last Send -> still block
    world.convs[DM]["msgs"].append({"id": "msg.late", "a": ME, "t": BODY, "c": _iso(mark["ts"] + 1)})
    o = run(e, {"conv_id": DM, "body": BODY}, rid="d")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


def test_teacher_message_shown_late_does_not_release_marker(world, tmp_path):
    # Fails if: a teacher message sent before Send was not visible at pre-send read or readback (API delay),
    # and when read next time is treated as new, releasing the same text = possible double send
    _marker_world(world)
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    ts = R._pending_load()[-1]["ts"]
    world.convs[DM]["msgs"].append({"id": "msg.late", "a": CLAIRE, "t": "Oh, and bring a hat.", "c": _iso(ts - 1)})
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


def test_reply_already_there_before_marker_is_not_proof(world, tmp_path, monkeypatch):
    # Fails if: identifying "the message from the last Send" does not exclude my messages present at marker time (before_ids) -> an identical reply after the teacher two months ago
    # (past the 24h dedupe), this run unknown; a teacher message between reading and Send is later than that old reply -> released as a new round = possible double send
    _marker_world(world)
    world.convs[DM]["msgs"].append({"id": "msg.mine0", "a": ME, "t": BODY, "c": "2026-09-30T20:00:00+00:00"})
    _teacher_before_click(monkeypatch, world)
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


def test_older_same_text_message_paged_in_is_not_proof(world, tmp_path, monkeypatch):
    # Fails if: identifying "the message from the last Send" does not require it to be later than other_at -> an older identical reply paged in now (not in before_ids)
    # is taken as the last sent one, a teacher message between reading and Send is later -> released = possible double send
    _marker_world(world)
    _teacher_before_click(monkeypatch, world)
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    world.convs[DM]["msgs"].append({"id": "msg.paged", "a": ME, "t": BODY, "c": "2026-09-30T18:00:00+00:00"})
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


def test_marker_from_older_version_still_blocks(world, tmp_path):
    # Fails if: a marker written by an older version (plain-text key, with other_at / before_ids) is not recognized when read (only fingerprints are compared) /
    # or the old criterion still releases on identical messages in the conversation -> possible double send; old markers block all the same, and the next record write turns the plain text into a fingerprint
    _marker_world(world)
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    items = R._pending_load()
    del items[-1]["sha"]
    items[-1].update(key=R.text_key(BODY), other_at=R._epoch("2026-09-30T19:00:00+00:00"), before_ids=["msg.old"])
    R._pending_save(items)
    ts = items[-1]["ts"]
    world.convs[DM]["msgs"] += [{"id": "msg.late", "a": ME, "t": BODY, "c": _iso(ts + 1)},
                                {"id": "msg.t2", "a": CLAIRE, "t": "Any update?", "c": _iso(ts + 60)}]
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1
    world.box[DM] = ""
    assert run(e, {"conv_id": DM, "body": "Noted"}, rid="c").status == "succeeded"     # writing the next record turns the old plain text into a fingerprint
    assert "Mia" not in R.pending_path().read_text(encoding="utf-8")
    assert run(e, {"conv_id": DM, "body": BODY}, rid="d").status == "failed" and world.clicks == 2


def test_new_announcement_before_click_keeps_marker(world, tmp_path, monkeypatch):
    # Fails if: announcement redirected to 1:1, the teacher posts a new announcement between reading and Send; on re-confirm after an unknown outcome
    # the new announcement counts as "teacher wrote again" and releases the same text = possible double send; an announcement after the late-shown message (dedupe takes it as already sent) is blocked too
    # (cannot tell whether that one came from the last Send)
    _teacher_before_click(monkeypatch, world, conv=ANN)
    world.click_noop = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": ANN, "body": BODY}, rid="a").status == "unknown"
    world.click_noop = False
    o = run(e, {"conv_id": ANN, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1
    ts = R._pending_load()[-1]["ts"]
    world.convs[DM]["msgs"].append({"id": "msg.late", "a": ME, "t": BODY, "c": _iso(ts + 1)})            # the last one shows late: already sent
    o = run(e, {"conv_id": ANN, "body": BODY}, rid="c")
    assert o.status == "succeeded" and o.receipt.result["already_sent"] is True and world.clicks == 1
    world.convs[ANN]["msgs"].append({"id": "msg.ann3", "a": CLAIRE, "t": "One more update", "c": _iso(ts + 60)})
    o = run(e, {"conv_id": ANN, "body": BODY}, rid="d")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


# ---------------------------------------------------------------- same text: cannot tell which one came from the last Send

def _same_text_then_teacher_before_click(monkeypatch, world, teacher_conv: str = DM):
    """After reading the conversation and before clicking Send (when _prepare checks the Send button last): I send the same text O elsewhere (phone), then the teacher
    posts M in teacher_conv -- neither shows in the pre-send read (API delay / sent after reading)."""
    orig = FakeBrowser.send_enabled

    def send_enabled(self):
        if not any(m["id"] == "msg.O" for m in world.convs[DM]["msgs"]):
            t = datetime.now(timezone.utc).timestamp()
            world.convs[DM]["msgs"].append({"id": "msg.O", "a": ME, "t": BODY, "c": _iso(t - 2)})
            world.convs[teacher_conv]["msgs"].append({"id": "msg.M", "a": CLAIRE, "t": "Oh, and bring a hat.", "c": _iso(t - 1)})
        return orig(self)
    monkeypatch.setattr(FakeBrowser, "send_enabled", send_enabled)


def test_same_text_sent_before_click_is_not_taken_as_last_send(world, tmp_path, monkeypatch):
    # Fails if: "the message from the last Send" is identified only by same text + not in before_ids + later than other_at -> after an old teacher message,
    # an identical O sent elsewhere before Send (not shown in the pre-send read) and then the teacher's M, this Send ends unknown and does not show; when Alex re-confirms (new request_id)
    # O is taken for the last one and M is later = released as "teacher wrote again" -> this one actually went out after M and just has not shown = double send
    _marker_world(world)
    _same_text_then_teacher_before_click(monkeypatch, world)
    world.click_raises = True
    e = ex(tmp_path)
    assert run(e, {"conv_id": DM, "body": BODY}, rid="a").status == "unknown"
    world.click_raises = False
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "结果不明" in o.message and world.clicks == 1


def test_readback_success_keeps_send_record(world, tmp_path, monkeypatch):
    # Fails if: readback accepts "a new same-text message absent before sending, not earlier than Send - SENT_SLACK" -> O sent elsewhere before Send
    # (teacher's M after it) is taken for this send and the record is deleted on success; this one actually went out after M and has not shown, and on re-confirm dedupe only looks after M = double send
    _marker_world(world)
    _same_text_then_teacher_before_click(monkeypatch, world)
    world.click_noop = True
    e = ex(tmp_path)
    run(e, {"conv_id": DM, "body": BODY}, rid="a")                 # whether readback takes O as success or ends unknown, the record stays
    assert len(R._pending_load()) == 1
    world.click_noop = False
    o = run(e, {"conv_id": DM, "body": BODY}, rid="b")
    assert o.status == "failed" and "24 小时内只点一次" in o.message and world.clicks == 1


def test_redirected_readback_success_keeps_send_record(world, tmp_path, monkeypatch):
    # Fails if: announcement redirected to 1:1 -> the same-text O sent elsewhere before Send is in the 1:1, the teacher then posts a new announcement, readback takes O as success and deletes the record;
    # on re-confirm the new announcement lets dedupe release = double send when this one (after the new announcement) has not shown
    _same_text_then_teacher_before_click(monkeypatch, world, teacher_conv=ANN)
    world.click_noop = True
    e = ex(tmp_path)
    run(e, {"conv_id": ANN, "body": BODY}, rid="a")
    assert len(R._pending_load()) == 1
    world.click_noop = False
    o = run(e, {"conv_id": ANN, "body": BODY}, rid="b")
    assert o.status == "failed" and "24 小时内只点一次" in o.message and world.clicks == 1
