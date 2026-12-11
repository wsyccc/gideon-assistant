# -*- coding: utf-8 -*-
"""Drafts awaiting the owner's confirmation (letter / message text) in a reply: the plain-language exit gate may only
add, never remove; the draft text stays verbatim in the output.
Replays a real reply from a school-trip thread: `tests/fixtures/elsa_draft_1117.txt`.
Breaking changes: gate not splitting out drafts first (whole text rewritten -> only a summary left) / keep_drafts not
restoring / drafts not recognizing letters, quote blocks, or messages in Chinese quotes.
Chinese strings are gate inputs/outputs (Chinese by design)."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon import plainout as P

FIX = Path(__file__).parent / "fixtures" / "elsa_draft_1117.txt"
LETTER_BODY = ("Thank you so much for the reminder about Friday's field trip and for sending the permission form — "
               "we really appreciate it.")
# The kind of summary actually sent: three valid sections, but the letter body is gone
SUMMARY = ("结论:回信拟好了,感谢老师并说会留意。\n发生了什么:老师提醒周五出行要交同意书,我拟了一封感谢回信。\n"
           "要你做什么:不用你做")

CN_QUOTE_BLOCK = ("可以这样回老师:\n\n> 张老师您好,谢谢您提醒周五出行的同意书。\n"
                  "> 我们今晚会多留意她的情况,有任何不舒服会第一时间联系您。\n\n你看行不行,行我就发。")
CN_INLINE = "帮你拟了一条给李老师的消息:「李老师您好,Mia 明天要去看医生,上午请假半天,下午一点前回学校,麻烦您了,谢谢!」合适的话我就发。"


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.delenv(P.OFF_ENV, raising=False)


def _letter(text: str) -> str:
    return P.drafts(text)[0]


def test_replay_1117_english_letter_survives_gate():
    # Fails if: gate does not split out the draft and rewrites everything -> only SUMMARY remains, letter body lost
    raw = FIX.read_text()
    ds = P.drafts(raw)
    assert len(ds) == 1 and ds[0].startswith("Hi Ms. Morgan,") and ds[0].endswith("— Alex & Sam")
    seen: list[str] = []
    out = P.gate(raw, rewrite=lambda p: seen.append(p) or SUMMARY)
    assert ds[0] in out and LETTER_BODY in out              # the letter is verbatim in the output
    assert P.drafts_problem(raw, out) is None
    assert "不用你做" not in out and "草稿" in out            # a draft = something for the owner to confirm
    assert seen and LETTER_BODY not in seen[0]                # the rewrite only sees text outside the draft (cannot delete the letter)


def test_replay_1117_rewrite_fails_template_still_has_letter():
    # Fails if: the template fallback path does not re-attach the draft
    raw = FIX.read_text()
    out = P.gate(raw, rewrite=lambda _p: "")
    assert _letter(raw) in out and out.startswith("结论:")


@pytest.mark.parametrize("raw,bit", [(CN_QUOTE_BLOCK, "第一时间联系您"), (CN_INLINE, "上午请假半天")],
                         ids=["quote-block", "inline-quote"])
def test_chinese_message_draft_kept_verbatim(raw, bit):
    # Fails if: drafts misses > quote blocks / Chinese messages in 「」
    ds = P.drafts(raw)
    assert len(ds) == 1 and bit in ds[0]
    out = P.gate(raw, rewrite=lambda _p: SUMMARY)
    assert ds[0] in out
    assert P.drafts_problem(raw, out) is None


def test_letter_without_separators_and_dear_signoff():
    # Fails if: only separators are recognized, not the "greeting ... sign-off" letter shape
    raw = ("草稿如下:\nDear Mr. Lee,\nMia will be absent tomorrow for a doctor's appointment.\n"
           "Best regards,\nAlex\n你看看合适吗")
    d = _letter(raw)
    assert d.startswith("Dear Mr. Lee,") and d.endswith("Alex")
    assert d in P.gate(raw, rewrite=lambda _p: SUMMARY)


def test_keep_drafts_only_adds_and_drafts_problem_flags_loss():
    # Fails if: keep_drafts does not restore / drafts_problem does not report
    raw = FIX.read_text()
    assert P.drafts_problem(raw, SUMMARY) is not None
    fixed = P.keep_drafts(raw, SUMMARY)
    assert fixed.startswith(SUMMARY) and _letter(raw) in fixed and P.drafts_problem(raw, fixed) is None
    assert P.keep_drafts(raw, fixed) == fixed                 # already present -> not appended twice


def test_system_report_with_separators_is_not_a_draft():
    # Fails if: any separator pair counts as a draft -> a technical report bypasses the gate verbatim
    rep = "巡检跑完了\n---\nswscan 命中 GHSA-xxxx-1234,见 /home/alex/services/report.json,共 37 条\n---\n建议:升级"
    assert P.drafts(rep) == []
    out = P.gate(rep, title="巡检", rewrite=lambda _p: "")
    assert "GHSA" not in out and out.startswith("结论:")
    assert P.drafts("结论:修好了\n---\n发生了什么:重启了\n---\n要你做什么:不用你做") == []


def test_off_and_no_draft_unchanged(monkeypatch):
    plain = "结论:没事。\n发生了什么:查过了。\n要你做什么:不用你做"
    assert P.gate(plain) == plain
    monkeypatch.setenv(P.OFF_ENV, "off")
    raw = FIX.read_text()
    assert P.gate(raw) == raw


def test_short_message_draft_with_confirm_cue():
    # Short drafts (10 chars) with a "请确认" ("please confirm") cue must count. Fails if DRAFT_MIN goes back to 20 / cues lack "请确认"
    raw = "请确认:\n---\n明天上午十点见,谢谢!\n---"
    assert P.drafts(raw) == ["明天上午十点见,谢谢!"]
    assert "明天上午十点见,谢谢!" in P.gate(raw, rewrite=lambda _p: SUMMARY)


def test_thanks_line_inside_letter_body_is_not_the_signoff():
    # A body line starting with "Thank you for ..." was taken as the sign-off -> rest of the body lost.
    # Fails if the first sign-off is used instead of the last
    raw = ("拟了一封:\nHi Ms. Morgan,\nThank you for the update about today.\nWe will watch her closely tonight.\n"
           "She seems fine so far.\nBest,\nAlex\n你看行吗")
    d = _letter(raw)
    assert "She seems fine so far." in d and d.endswith("Alex")


def test_cue_far_from_block_does_not_make_report_a_draft():
    # "发送" ("send") mentioned elsewhere in a report made a code fence of technical content count as a draft and be sent
    # verbatim. Fails if cues are judged over the whole text
    rep = ("通知发送失败了,原因如下。\n\n已经重试过一次。\n\n```\nTraceback: /home/alex/x.py line 3 KeyError token_x\n```\n\n"
           "后来恢复了。")
    assert P.drafts(rep) == []
    out = P.gate(rep, title="通知", rewrite=lambda _p: "")
    assert "/home/alex" not in out and "token_x" not in out     # not sent verbatim as a draft


def test_chinese_quote_on_next_line_after_cue():
    # A "拟回复:" ("proposed reply:") line followed by a quoted message on the next line. Fails if Chinese-quote cues only count on the same line
    raw = "拟回复:\n「李老师您好,Mia 明天要去看医生,上午请假半天,下午一点前回学校,麻烦您了,谢谢!」"
    assert len(P.drafts(raw)) == 1


def test_cue_does_not_leak_past_another_block():
    # A cue before one draft reached past it and marked the following code block as a draft too.
    # Fails if near_cue keeps searching past other blocks
    raw = ("拟回复:\n---\n李老师您好,明天上午请假半天,谢谢!\n---\n```\nTraceback /home/alex/x.py KeyError token_x\n```")
    ds = P.drafts(raw)
    assert ds == ["李老师您好,明天上午请假半天,谢谢!"]


def test_two_letters_are_not_merged():
    # Two letters plus a note between them were merged into one block (the note bypassed the gate).
    # Fails if the window does not stop at the next greeting
    raw = ("拟了两封:\nHi Ms. Morgan,\nThanks for the note.\nBest,\nAlex\n中间说明 /home/alex/x.py token_x\n"
           "Dear Mr. Lee,\nMia will be late tomorrow.\nRegards,\nAlex\n你看行吗")
    ds = P.drafts(raw)
    assert len(ds) == 2 and all("token_x" not in d for d in ds)
