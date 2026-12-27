# -*- coding: utf-8 -*-
"""Links in Klasso pushes are extracted verbatim from the original by code (graph node `links` + pure function klasso_links).
Replays a class video message: the teacher's text was `**https://youtu.be/wVTexampleA**` and the model summary copied it as wWTexampleA;
what goes out must be the original. Fake fetch / summary / push / clock throughout, no network. Red conditions are in each test's comment."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from gideon import lark_cards, plainout
from services.klasso_watch import klasso_flow as SF
from services.klasso_watch.test_api import NOW, OLD, W, Env, conv, gmsg
from services.klasso_watch.test_flow import data, walk

LK = W.LK
RIGHT = "https://youtu.be/wVTexampleA"
WRONG = "https://youtu.be/wWTexampleA"
# original (ss2_gql content, markdown; excerpt — the link paragraph exactly as in the school content cache, with zero-width spaces and ** wrapping)
NOV21 = ("Dear K2 Families,\n\n​\n\nWe’re excited to invite you to watch our **K2 November Highlights**. This short video captures "
         "some of the special moments, learning, and fun your child experienced throughout this month.\n\n​\n\n"
         "You can watch the highlights here:\n\n​\n**" + RIGHT + "**\n\n**​\n**\n\nWarm regards,\n\n​\n\nMs. Morgan")
# what the model wrote in that push receipt (summary / todo text, cut to around the link)
MODEL = {"title": "K2 十一月精彩回顾视频",
         "summary": f"K2 班老师给家长发消息,邀请大家观看「K2 November Highlights」短视频,链接为 {WRONG}。视频记录了这个月的特殊时刻。",
         "todo": [f"家长打开链接 {WRONG} 观看 K2 十一月精彩回顾视频"], "images": []}


# ---------------------------------------------------------------- pure functions

def test_source_links_strip_markdown_wrappers_and_escapes():
    # Red if: link extraction keeps ** / _ wrappers (…wVTexampleA** does not open), does not undo turndown's \_ escape, takes the closing bracket of [text](url),
    # lists one link twice, or lists Klasso signed image URLs (they expire) as links
    src = LK.source_links([NOV21 + "\n再发一次 " + RIGHT + ".",
                           "报名 [here](https://www.signupgenius.com/go/EXAMPLE00000000-0000-sharing). 表格 _https://a.example/x\\_y_",
                           "![](https://assets.klasso.example/us-2/a/b.jpg?Signature=1) ~~https://b.example/z~~ `https://c.example/q`"])
    assert src == [RIGHT, "https://www.signupgenius.com/go/EXAMPLE00000000-0000-sharing", "https://a.example/x_y",
                   "https://b.example/z", "https://c.example/q"]


def test_fix_text_replaces_near_and_drops_unknown():
    # Red if: a link with one wrong letter stays in the text (V→W does not open); or it is swapped for an unrelated original link; or a link not in the original (made up / OCRed from an image) stays
    src = [RIGHT, "https://youtu.be/AAAAAAAAAAA"]
    t, bad = LK.fix_text(f"看视频 {WRONG}。另见 https://youtu.be/ZZZZZZZZZZZ 和 **{RIGHT}**", src)
    assert t == f"看视频 {RIGHT}。另见 (见文末链接) 和 **{RIGHT}**"
    assert bad == [(WRONG, RIGHT), ("https://youtu.be/ZZZZZZZZZZZ", "")]
    assert LK.fix_text("没有链接", src) == ("没有链接", [])


def test_deleted_link_leaves_no_broken_markup():
    # Red if: a removed URL leaves "[video]()" / a bare 「视频链接:」, which looks broken on a Feishu card;
    # or 「见文末链接」 is written when the original has no link at all (there is none at the end)
    t, _ = LK.fix_text("看 [视频](https://bad.example/v) 或 视频链接:https://bad.example/w", [RIGHT])
    assert t == "看 视频 或 视频链接:(见文末链接)"
    assert LK.fix_text("视频链接:https://bad.example/w", [])[0] == "视频链接:"


def test_wrapper_opened_before_label_is_stripped():
    # Red if: the leading ** of 「**视频:https://…**」 sits before the label, not next to the URL, so the trailing ** is taken as part of the URL —
    # the link line lists a dead "…**" and the model's correct one is deleted as "not in the original"; same for italics
    src = LK.source_links([f"**视频:{RIGHT}**", "_see https://x.example/a_", "id https://d.example/id_"])
    assert src == [RIGHT, "https://x.example/a", "https://d.example/id_"]
    assert LK.fix_text(f"视频 {RIGHT}", src) == (f"视频 {RIGHT}", [])


def test_curly_quotes_zero_width_and_real_trailing_underscore():
    # Red if: curly quotes / ellipsis / zero-width spaces are swallowed into the URL (the link line lists "…x”", dead);
    # or an unwrapped trailing _ / ~ of a real URL is stripped (Drive ids, /~user)
    src = LK.source_links(["Watch “https://youtu.be/AbCdEfGhIjK” now…", RIGHT + "​\n", "file: https://d.example/id_ and https://e.example/~"])
    assert src == ["https://youtu.be/AbCdEfGhIjK", RIGHT, "https://d.example/id_", "https://e.example/~"]


def test_near_means_one_or_two_chars_not_same_site():
    # Red if: replaced because it merely looks alike on the same site — another form on that site (several characters off) silently becomes the original one and points elsewhere;
    # only one or two wrong characters with length difference ≤ 1 count, others are removed (the original stays in the link line at the end)
    src = ["https://forms.example/f/abc123XYZ/view"]
    assert LK.nearest("https://forms.example/f/abc123XYW/view", src) == src[0]
    assert LK.nearest("https://forms.example/f/zzz999XYZ/view", src) == ""
    assert LK.nearest("https://forms.example/f/abc123XYZ/view/extra", src) == ""
    assert LK.nearest("https://forms.example/f/abc123XYZ/viewxx", src) == ""      # only 2 characters off but two extra: a different address


def test_image_text_link_kept_only_when_both_reads_agree():
    # Red if: a poster URL in the summary that matches the image transcription (a separate vision read) is deleted as "not in the original";
    # or a transcribed URL is put in the link line / used to "correct" others (it was model-read too and cannot be verified)
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=Path("/nonexistent"), today=NOW.date(),
                      sleep=None, download=None)
    f.log = lambda m: None
    poster = "https://school.example/fair2026"
    f.u = SimpleNamespace(title="T", unit=[{"kind": "动态", "text": "See the poster"}], docs=[], attach=[], rendered=None,
                          su=[{"text": "See the poster", "image_text": f"【图1】Book fair {poster}"}],
                          body=f"书展海报 {poster},另见 https://school.example/fair2025")
    f.links({})
    assert f.u.body == f"书展海报 {poster},另见 "


def test_lines_one_per_link_and_capped():
    # Red if: the link line format changes (the Feishu card no longer groups it under the 「链接」 label) or too many links flood it
    assert LK.lines([RIGHT]) == "链接:" + RIGHT
    many = [f"https://e.example/{i}" for i in range(LK.MAX_LINKS + 2)]
    out = LK.lines(many).splitlines()
    assert len(out) == LK.MAX_LINKS + 1 and out[-1] == "(另有 2 条链接没列,去 Klasso 看)"


# ---------------------------------------------------------------- graph: replay

def _nov21_round(tmp_path, summarize):
    e = Env(tmp_path)
    walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(hours=1))                   # first-round baseline
    msg = gmsg("msg.NOV21", NOV21, "2026-10-31T01:00:00.100")
    final, p = walk(e, data([conv("B", [OLD, msg])]), now=NOW + timedelta(minutes=15), summarize=summarize)
    return e, final, p


def test_replay_nov21_pushes_source_link_not_model_copy(tmp_path):
    # Red if: links travel only via the model summary — the push still has wWTexampleA; or no separate 「链接」 line at the end;
    # or the links node is not between compose → push
    e, _, p = _nov21_round(tmp_path, lambda items, today, images=(): dict(MODEL))
    assert p[p.index("compose"):p.index("record") + 1] == ["compose", "links", "push", "record"]
    (_, body), = e.pushed
    assert WRONG not in body and body.splitlines()[-1] == "链接:" + RIGHT
    assert plainout.urls(body) == [RIGHT]


def test_replay_generic_still_lists_source_link(tmp_path):
    # Red if: on the generic path (model unavailable, only images / video thumbnails) the video link in the original is not listed (parents only see "go to Klasso")
    msg = gmsg("msg.VID", "Slideshow: " + RIGHT, "2026-10-31T01:00:00.100", img=OLD["message"]["item"]["compositeImageUrl"].replace("oct", "nov"))
    e = Env(tmp_path)
    walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(hours=1))
    _, p = walk(e, data([conv("B", [OLD, msg])]), now=NOW + timedelta(minutes=15), summarize=lambda items, today, images=(): None)
    assert "generic" in p and p[p.index("generic") + 1] == "links"
    assert e.pushed[0][1].splitlines()[-1] == "链接:" + RIGHT


def test_links_node_fixes_captions_and_rerender_source():
    # Red if: only the body is fixed and a wrong link in an image caption still goes out; or the conversation-calendar re-render (_rerender re-renders from u.rendered[0]) brings the wrong link back
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=Path("/nonexistent"), today=NOW.date(),
                      sleep=None, download=None)
    f.log = lambda m: None
    title, body = W.render(MODEL, 1, "消息")
    f.u = SimpleNamespace(title="T", unit=[{"kind": "消息", "text": NOV21}], docs=[], body=body, attach=[(Path("x.jpg"), f"封面,链接 {WRONG}")],
                          rendered=(dict(MODEL), ("", ""), body))
    f.links({})
    u = f.u
    assert WRONG not in u.body and u.attach[0][1] == f"封面,链接 {RIGHT}"
    t2, b2 = SF._rerender(W, u.rendered, u.body[len(u.rendered[2]):], 1, "消息")(set())
    assert WRONG not in b2 and b2.endswith("链接:" + RIGHT) and RIGHT in b2.splitlines()[0]


def test_pdf_and_comment_links_are_sources():
    # Red if: only the message body is scanned, so a sign-up link in PDF attachment text / comment text is missed or deleted as "not in the original"
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=Path("/nonexistent"), today=NOW.date(),
                      sleep=None, download=None)
    f.log = lambda m: None
    f.u = SimpleNamespace(title="T", unit=[{"kind": "通知", "text": "评论通知", "comment": {"comments": ["form: https://forms.example/abc"]}}],
                          docs=[("a.pdf", "Register at https://pdf.example/reg")], body="报名 https://pdf.example/reg", attach=[], rendered=None)
    f.links({})
    assert f.u.body.splitlines()[-2:] == ["链接:https://forms.example/abc", "链接:https://pdf.example/reg"]
    assert "报名 https://pdf.example/reg" in f.u.body


def test_private_link_never_goes_to_family_group():
    # Red if: a personal link with credentials (?token= payment slip) is listed in the link line / left in the text as the model copied it — Klasso pushes go to the family group (personal links are for Alex only);
    # or a miscopy resembling it is "corrected" into the personal link
    pay = "https://pay.example/invoice/8f3a9c2e1b7d4a6f9e0c?token=abc123"
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=Path("/nonexistent"), today=NOW.date(),
                      sleep=None, download=None)
    f.log = lambda m: None
    f.u = SimpleNamespace(title="T", unit=[{"kind": "消息", "text": f"Pay here {pay} and watch {RIGHT}"}], docs=[],
                          body=f"付款 {pay} 或 {pay[:-1]}9,视频 {WRONG}", attach=[], rendered=None)
    f.links({})
    assert "pay.example" not in f.u.body
    assert f.u.body.splitlines()[-2:] == ["链接:" + RIGHT, "(另有 1 个带个人凭据的链接没放进群消息,去 Klasso 看)"]


# ---------------------------------------------------------------- Feishu render read-back (dry-run: nothing sent, only the URLs in the card / text)

def test_feishu_card_and_text_keep_link_verbatim(tmp_path):
    # Red if: in the Feishu card (klasso category school_card) / plain text the URL is split, truncated or carries ** — the link does not open
    e, _, _ = _nov21_round(tmp_path, lambda items, today, images=(): dict(MODEL))
    title, body = e.pushed[0]
    card = lark_cards.card_for("klasso", title, body)
    md = [el["content"] for el in card["body"]["elements"] if el.get("tag") == "markdown"]
    assert any(plainout.urls(c) == [RIGHT] for c in md) and all(WRONG not in c for c in md)
    assert plainout.keep_links(body, "结论:老师发了十一月回顾视频") .endswith(RIGHT)   # link lost in the plain-language rewrite → put back verbatim


# ---------------------------------------------------------------- dev-review round 3

def test_markdown_link_with_url_label_deleted_cleanly():
    # Red if (round 3 medium): removing the "[" of [url](url) shifts offsets, so the next URL is replaced at the old position → an extra h and the character after the link eaten
    t, bad = LK.fix_text("看 [https://bad.example/v](https://bad.example/v)。谢谢", [RIGHT])
    assert t == "看 (见文末链接)。谢谢" and [r for _, r in bad] == ["", ""]


def test_source_trailing_underscore_not_doubled():
    # Red if (round 3 low): the original ends in _ (kept), the model's line has a _ before it which gets stripped as a wrapper → after swapping in the original the old _ remains, giving id__
    src = LK.source_links(["Drive https://d.example/id_"])
    assert LK.fix_text("_斜体_ 见 https://d.example/id_", src)[0] == "_斜体_ 见 https://d.example/id_"


def test_model_copied_turndown_escapes_unescaped():
    # Red if (round 3 low): the model copies turndown escapes (two or more \_), length differs by ≥2 → removed instead of swapped; should become the original
    src = LK.source_links([r"form https://f.example/a\_b\_c"])
    assert src == ["https://f.example/a_b_c"]
    assert LK.fix_text(r"表单 https://f.example/a\_b\_c 填", src)[0] == "表单 https://f.example/a_b_c 填"


def test_title_and_family_lines_checked_too():
    # Red if (round 3 low): URLs in the title / family-day lines (rendered[1], reused as is by the conversation-calendar re-render) skip the original check and the personal-link filter
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=Path("/nonexistent"), today=NOW.date(),
                      sleep=None, download=None)
    f.log = lambda m: None
    f.u = SimpleNamespace(title=f"视频 {WRONG}", unit=[{"kind": "消息", "text": NOV21}], docs=[], body="b", attach=[],
                          rendered=(dict(MODEL), (f"已加日历 {WRONG}", ""), "b"))
    f.links({})
    assert f.u.title == f"视频 {RIGHT}" and f.u.rendered[1] == (f"已加日历 {RIGHT}", "")


# ---------------------------------------------------------------- post-commit re-review round 1

def test_underscore_elsewhere_on_line_is_not_a_wrapper():
    # Red if (medium): any _ earlier on the line (Form_A, snake_case, a previous URL, a closed _x_) makes the URL's trailing _ look like a wrapper —
    # the link line lists a truncated URL and the model's correct one is "corrected" to the truncated form
    src = LK.source_links(["Form_A: https://d.example/id_", "see https://a.example/x_y and https://b.example/z_",
                           "_done_ https://c.example/q_", "~~old https://e.example/w~~"])
    assert src == ["https://d.example/id_", "https://a.example/x_y", "https://b.example/z_", "https://c.example/q_", "https://e.example/w"]
    assert LK.fix_text("表 https://d.example/id_", src) == ("表 https://d.example/id_", [])


def test_links_line_keeps_rendered_prefix_for_rerender():
    # Red if (low): adding the link line rstrips trailing blanks of the body → the body no longer starts with rendered[2] and the conversation-calendar re-render (dropping handled days) silently breaks
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=Path("/nonexistent"), today=NOW.date(),
                      sleep=None, download=None)
    f.log = lambda m: None
    f.u = SimpleNamespace(title="T", unit=[{"kind": "消息", "text": NOV21}], docs=[], body="总结 ", attach=[],
                          rendered=({"summary": "总结"}, ("", ""), "总结 "))
    f.links({})
    assert f.u.body.startswith(f.u.rendered[2]) and f.u.body.endswith("链接:" + RIGHT)
