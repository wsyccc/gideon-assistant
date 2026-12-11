# -*- coding: utf-8 -*-
"""Q&A format: a Q&A answer is not an alert.
Card title = content summary (never "Elsa"), a summary paragraph first then sectioned details, no folding when it
fits, no "not a fault", and a link whenever a web page is mentioned. Each comment says which change makes it fail.
Chinese strings are inputs/outputs of the Chinese reply gate (Chinese by design)."""
from __future__ import annotations

import json

import pytest

from gideon import lark_render as LR
from gideon import plainout as P
from gideon.gateway import agent
from tests.test_gateway import NOW, ScriptedLLM, make

URL = "https://example.org/exs/support-us/donate"
# Shape of the original problem reply (reconstructed from the description): three sections + "not a fault" + folded
# details + only "go click it on the website"
BAD = (f"结论:不是故障,给 EXS 捐款可以网上捐或者寄支票。\n"
       f"发生了什么:学校官网 Support Us 页面有 DONATE 按钮可以刷卡在线捐;也可以写支票给 Example Christian School 寄到学校。\n"
       f"要你做什么:去官网点 DONATE 就行 {URL}\n"
       f"细节:捐款可以拿慈善收据,年底报税能抵。")
GOOD = (f"# 给 EXS 捐款的两种办法\n"
        f"给 EXS 捐款可以在网上刷卡捐,也可以寄支票;两种都能拿慈善收据,报税能抵。\n"
        f"## 网上捐\n打开 [EXS Support Us 的 DONATE 页]({URL}),填金额、刷卡。\n"
        f"## 寄支票\n支票抬头写 Example Christian School,寄到学校。")


@pytest.fixture(autouse=True)
def plain_on(monkeypatch):
    monkeypatch.delenv(P.OFF_ENV, raising=False)


def test_answer_problem_rejects_alert_format_fold_and_nofault():
    # Removing any of the three-section / "细节:" (details) / "not a fault" criteria -> the matching assertion fails
    assert "三段" in P.answer_problem(BAD)
    no_heads = "给 EXS 捐款可以网上捐。\n细节:能拿收据。"
    assert "细节" in P.answer_problem(no_heads)
    assert "不是故障" in P.answer_problem("这不是故障,捐款去学校网站就行。")
    assert P.answer_problem(GOOD) is None
    assert P.answer_problem("12/8 那天学校放假,Mia 不用去。") is None            # dates are not paths
    assert P.answer_problem("看 /home/alex/x.json") is not None                      # technical identifiers still blocked
    long_list_first = "# 今天的事\n- 一\n- 二\n- 三\n- 四\n- 五"
    assert "总结" in P.answer_problem(long_list_first)                               # summary paragraph first
    assert P.answer_problem("- 一\n- 二") is None                                   # short ones are exempt


def test_answer_gate_converts_exs_replay_by_code_without_model():
    # Section labels / "细节:" / "not a fault" are converted directly in code; removing that fast path -> model called -> fails
    called = []
    out = P.answer_gate(BAD, rewrite=lambda p: called.append(p) or GOOD)
    assert not called and out == P.answer_template(BAD) and P.answer_problem(out) is None


def test_answer_gate_rewrites_with_answer_prompt_when_code_cannot_fix():
    # Only rewrite when code cannot convert (starts with a long list); a rewrite prompt still using three sections -> fails
    asks = []

    fixed = "# 给 EXS 捐款的几种办法\n给 EXS 捐款可以网上捐、寄支票、现场捐、公司配捐或者义卖。"

    def rewrite(prompt):
        asks.append(prompt)
        return fixed
    lst = "- 网上捐\n- 寄支票\n- 现场捐\n- 公司配捐\n- 义卖"
    assert P.answer_gate(lst, rewrite=rewrite) == fixed
    assert "# <标题" in asks[0] and "结论 / 发生了什么 / 要你做什么」三段式" in asks[0]


def test_answer_gate_template_never_alert_format_when_rewrite_fails():
    # All rewrites fail: fallback reverting to the three-section template / keeping "not a fault" / dropping details or
    # folding them / losing the link -> fails
    out = P.answer_gate(BAD, rewrite=lambda _p: "")
    assert "结论:" not in out and "要你做什么" not in out and "不是故障" not in out
    assert "## 细节" in out and "慈善收据" in out and URL in out
    assert P.answer_problem(out) is None
    titled = P.with_title(out)
    assert titled.startswith("# 给 EXS 捐款可以网上捐或者寄支票\n")


def test_with_title_replaces_generic_and_keeps_one_liners():
    # Fails if: an "Elsa" title is not replaced / a one-sentence short answer gets a forced title (card title == body)
    assert P.with_title("# Elsa\n明天 8 点送 Mia 上学,记得带水壶。\n她下午 3 点放学。").startswith("# 明天 8 点送 Mia 上学,记得带水壶\n")
    assert P.with_title("好的,记下了。") == "好的,记下了。"
    assert P.with_title(GOOD) == GOOD


def test_answer_card_title_is_summary_not_elsa_and_nothing_folded():
    # Fails if: card title reverts to "Elsa" / title line repeated in the body / collapsible panel present / a titled
    # answer is not sent as a card
    chain = LR.render(GOOD, "elsa")
    assert chain[0][0] == "interactive"
    card = json.loads(chain[0][1])
    assert card["header"]["title"]["content"] == "给 EXS 捐款的两种办法"
    body = json.dumps(card["body"], ensure_ascii=False)
    assert "给 EXS 捐款的两种办法" not in body and "collapsible_panel" not in body and URL in body
    short = json.loads(LR.render("# 明天带水壶\nMia 明天体育课,记得带水壶。", "elsa")[0][1])
    assert short["header"]["title"]["content"] == "明天带水壶"


def test_card_without_heading_titles_from_content():
    # Fails if: cards without a title line get a hard-coded "Elsa" / "Gideon" title
    t = "Mia 明天要带水壶和运动鞋。\n\n| 时间 | 事 |\n| --- | --- |\n| 8:10 | 到校 |"
    assert LR.build_card(t, "elsa")["header"]["title"]["content"] == "Mia 明天要带水壶和运动鞋"
    assert LR.build_card("结论:备份跑完了。\n发生了什么:x\n| a | b |\n| --- | --- |\n| 1 | 2 |", "system")[
        "header"]["title"]["content"] == "备份跑完了"


def test_details_expanded_when_fits_folded_only_when_long():
    # Fails if: "细节:" always collapses by default (an extra click) / never collapses no matter how long
    def panels(text):
        return [e for e in LR.build_card(text)["body"]["elements"] if e["tag"] == "collapsible_panel"]
    assert panels("备份跑完了。\n细节:用时 3 分钟")[0]["expanded"] is True
    assert panels("备份跑完了。\n细节:" + "很长的日志 " * 400)[0]["expanded"] is False


def test_prompt_block_tells_elsa_answer_format_not_fold():
    # Fails if: the prompt still teaches "细节:… collapses into details" / does not teach titles and links
    elsa = LR.prompt_block("elsa")
    assert "# 标题" in elsa and "可点的链接" in elsa and "会折叠成详情" not in elsa
    assert "# 标题" not in LR.prompt_block("system")


def test_link_missing_cues():
    # Fails if: the check is widened (source citations sent back too) or narrowed ("去官网点 DONATE" = "tap DONATE on the website" passes)
    assert P.link_missing("去官网点 DONATE 就行。")
    assert P.link_missing("到学校网站的捐款页面填一下表。")
    assert P.link_missing(f"去官网点 DONATE:{URL}") == ""
    assert P.link_missing("我没查到链接,你可以在学校官网找 Support Us。") == ""
    assert P.link_missing("据 EXS 门户和 Klasso,12/8 放假。") == ""


def test_agent_sends_back_once_when_page_mentioned_without_link(tmp_path):
    # Fails if: the agent exit's missing-link send-back is removed -> first version "去官网点 DONATE" is sent as is;
    # sent back more than once / CLI (no lark_style) also sent back -> fails
    ex, _ = make(tmp_path)
    llm = ScriptedLLM([{"content": "去官网点 DONATE 就行。"}, {"content": f"打开 [DONATE 页]({URL}) 刷卡就行。"}])
    r = agent.handle(f"怎么给 EXS 捐款来着?(搜索结果:{URL})", principal_kind="cli", principal_id="alex", message_id="mlink1", llm=llm,
                     executor=ex, now=NOW, lark_style="elsa")
    assert URL in r.text and "没给可点的链接" in llm.seen[1][0][-1]["content"]
    llm2 = ScriptedLLM([{"content": "去官网点 DONATE 就行。"}, {"content": "去官网点 DONATE。"}])
    r2 = agent.handle("怎么给 EXS 捐款来着?", principal_kind="cli", principal_id="alex", message_id="mlink2", llm=llm2,
                      executor=ex, now=NOW, lark_style="elsa")
    assert r2.text == "去官网点 DONATE。" and len(llm2.seen) == 2
    llm3 = ScriptedLLM([{"content": "去官网点 DONATE 就行。"}])
    r3 = agent.handle("怎么给 EXS 捐款来着?", principal_kind="cli", principal_id="alex", message_id="mlink3", llm=llm3,
                      executor=ex, now=NOW)
    assert r3.text == "去官网点 DONATE 就行。" and len(llm3.seen) == 1


def test_nofault_ban_is_narrow_and_template_keeps_facts():
    # Fails if: "运行正常" ("running fine") is also blocked (it is the answer when asked whether backups are fine) / the fallback deletes a
    # whole sentence that carries other facts
    assert P.answer_problem("备份运行正常,今晚 2 点已生成可恢复副本。") is None
    # The fallback only deletes short clauses that just say "no fault"; clauses with other facts stay (deleting a few words
    # could invert the meaning: "没有故障需要修复" -> "需要修复", i.e. "no fault needs fixing" -> "needs fixing")
    out = P.answer_template("结论:不是故障,学校改了放学时间。\n发生了什么:今天 2 点放学。")
    assert "不是故障" not in out and "学校改了放学时间" in out
    kept = P.answer_template("这次检查没有故障需要修复。")
    assert kept == "这次检查没有故障需要修复。"


def test_link_must_sit_next_to_the_page_mention():
    # Fails if: any URL anywhere excuses a form elsewhere that has no URL
    t = "EXS 首页 https://example.org/exs\n\n学校新闻很多。\n其它安排照旧。\n\n去官网点 DONATE 就行。"
    assert P.link_missing(t) == "官网"
    assert P.link_missing(f"## 网上捐\n打开捐款页面:\n{URL}") == ""


def test_long_or_linked_lead_title_stays_in_body():
    # Fails if: titles over 60 chars / with links are removed from the body too (the header holds only 60 chars of plain
    # text, so the rest / the link would be lost)
    long_t = "# " + "很长的标题" * 14 + "\n正文一句。"
    body = json.dumps(LR.build_card(long_t)["body"], ensure_ascii=False)
    assert "很长的标题" * 14 in body
    linked = f"# 去 [DONATE 页]({URL}) 捐款\n正文一句。"
    assert URL in json.dumps(LR.build_card(linked)["body"], ensure_ascii=False)


def test_agent_link_retry_rejects_invented_url_and_falls_back(tmp_path):
    # Fails if: the link-retry round invents a URL absent from tool results and it is sent; or the retry round keeps
    # emitting tool-call text yet "no link found" is sent
    ex, _ = make(tmp_path)
    first = "去官网点 DONATE 就行。"
    llm = ScriptedLLM([{"content": first}, {"content": "打开 [DONATE](https://made-up.example/donate) 就行。"}])
    r = agent.handle("怎么给 EXS 捐款来着?", principal_kind="cli", principal_id="alex", message_id="mlink4", llm=llm,
                     executor=ex, now=NOW, lark_style="elsa")
    assert r.text == first
    seen_url = "https://example.org/exs/donate"
    llm2 = ScriptedLLM([{"content": first}, {"content": f"打开 [DONATE]({seen_url})。"}])
    r2 = agent.handle(f"怎么给 EXS 捐款?上次看到 {seen_url}", principal_kind="cli", principal_id="alex", message_id="mlink5",
                      llm=llm2, executor=ex, now=NOW, lark_style="elsa")
    assert seen_url in r2.text
    leak = '<tool_call><function=web__search>{"q": "exs donate"}</function></tool_call>'
    llm3 = ScriptedLLM([{"content": first}, {"content": leak}, {"content": leak}])
    r3 = agent.handle("怎么给 EXS 捐款来着?", principal_kind="cli", principal_id="alex", message_id="mlink6", llm=llm3,
                      executor=ex, now=NOW, lark_style="elsa")
    assert r3.text == first


def test_link_checks_exact_url_and_local_no_link_note():
    # Fails if: URLs are compared as substrings (/forms/123 passes as /forms/1234) / one "no link found" excuses others
    assert P.unseen_urls("填 https://x.example/forms/123", "", ["见 https://x.example/forms/1234"]) == ["https://x.example/forms/123"]
    assert P.unseen_urls("填 https://x.example/forms/1234/", "", ["见 https://x.example/forms/1234"]) == []
    t = "活动报名表我没查到链接。\n\n其它都照旧。\n\n捐款去官网点 DONATE。"
    assert P.link_missing(t) == "官网"
    assert P.retry_drift("学费 157 元,12 月 15 日前交", "学费 175 元,12 月 15 日前交 [表](https://x)", []) == ["157", "175"]
    assert P.retry_drift("学费 157 元", "学费 157 元,见 2026 版说明", ["2026 版说明在此"]) == []


def test_agent_link_retry_guards(tmp_path):
    # Fails if: the link-retry round changes first-version numbers and is sent / is given write tools / the first
    # version is not sent when the model is down
    from gideon.gateway.llm import LLMUnavailable
    ex, _ = make(tmp_path)
    first = "学费 157 元,去官网点 PAY 就交了。"
    q = f"怎么交学费?(搜索结果:{URL})"
    llm = ScriptedLLM([{"content": first}, {"content": f"学费 175 元,打开 [PAY]({URL})。"}])
    r = agent.handle(q, principal_kind="cli", principal_id="alex", message_id="mlink7", llm=llm, executor=ex, now=NOW,
                     lark_style="elsa", extra_tools=("t.write",))
    assert r.text == first
    assert "t__write" in llm.seen[0][1] and "t__write" not in llm.seen[1][1]

    class Down(ScriptedLLM):
        def chat(self, messages, tools_, effort=None):
            if len(self.seen) >= 1:
                raise LLMUnavailable("down")
            return super().chat(messages, tools_, effort)
    r2 = agent.handle(q, principal_kind="cli", principal_id="alex", message_id="mlink8", llm=Down([{"content": first}]),
                      executor=ex, now=NOW, lark_style="elsa")
    assert r2.text == first


def test_urls_stop_at_markdown_link_followed_by_paren():
    # Seen live: the model wrote "[click to donate](url)(pay online)" and the URL swallowed ")(" -> the added link was
    # judged invented and the first version was sent instead. Removing the truncation -> fails
    assert P.urls("打开 [DONATE](https://x.org/d)(在线刷卡)") == ["https://x.org/d"]
    assert P.urls("打开 [DONATE](https://x.org/d)(online)") == ["https://x.org/d"]
    assert P.urls("[捐](https://out.smore.com/r/6pr1n/jk?__$u__)(备注)") == ["https://out.smore.com/r/6pr1n/jk?__$u__"]
    assert P.urls("https://en.wikipedia.org/wiki/Foo_(bar)") == ["https://en.wikipedia.org/wiki/Foo_(bar)"]
