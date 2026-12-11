"""Runtime capability usage cards: every enabled capability has a card passing format / length checks; the catalog
lists all capabilities + their Summary; before the model calls a capability its card is already in context
(preselected = injected; an unpicked write capability gets the card first and is not executed); escalation tiers carry
cards; Elsa has a knowledge-search tool. Fake model / fake executor throughout."""
from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from gideon import config as C
from gideon import usagecards as U
from gideon.gateway import agent
from gideon.gateway import capcatalog as CAT
from gideon.gateway import readtools as RT

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 16, 9, 0, tzinfo=ZoneInfo("America/Vancouver"))


@pytest.fixture(scope="module")
def reg():
    return C.load(ROOT / "config")


# ---------------------------------------------------------------- validation (missing card = red)

def test_real_repo_cards_pass(reg):
    # Red when: a new enabled capability has no card / a card is too long, misses a field, skips a param, or sits in the
    # wrong expert file (= config validation red, pre-push blocks the push)
    assert U.problems(reg) == []


def _copy_usage(tmp_path: Path) -> Path:
    shutil.copytree(ROOT / U.DIR, tmp_path / U.DIR)
    return tmp_path / U.DIR


def test_say_room_sweet_tone_rule_in_card_and_expert_md():
    # Red when: the announcement-tone rule (all spoken text sweet and gentle, 甜美温柔) disappears from the ha.say_room
    # card or the gideon-ha expert md
    (card,) = [c for c in U.parse_file(ROOT / U.DIR / "gideon-ha.md", "gideon-ha") if c.id == "ha.say_room"]
    assert "甜美温柔" in card.text and "azure-tts-sweet-voice-on-ha" in card.text
    assert "甜美温柔" in (ROOT / ".claude/agents/gideon-ha.md").read_text(encoding="utf-8")


@pytest.mark.rule_fixture("capability.usage-card")
def test_deleting_a_card_is_red(reg, tmp_path):
    # Red when: problems() stops checking that every enabled capability has a card
    d = _copy_usage(tmp_path)
    p = d / "gideon-ha.md"
    text = p.read_text(encoding="utf-8")
    start = text.index("## ha.presence")
    end = text.index("\n## ", start + 1)
    p.write_text(text[:start] + text[end + 1:], encoding="utf-8")
    errs = U.problems(reg, tmp_path)
    assert any(e.startswith("ha.presence:") and "missing its runtime usage card" in e for e in errs)


def _one(tmp_path: Path, body: str, expert: str = "gideon-ha") -> U.Card:
    p = tmp_path / f"{expert}.md"
    p.write_text("# x\n\n" + body, encoding="utf-8")
    (c,) = U.parse_file(p, expert)
    return c


GOOD = """## ha.presence
- Summary: Who is home
- Purpose: ask who is home
- Asks: 「谁在家」
- Params: No params.
  e.g. {}
- Returns: people[]
- Pitfalls: home=null is not away
- Related: None
"""


def test_card_format_and_length_checks(reg, tmp_path):
    # Red when any is not caught: too long / missing field / wrong order / stray line / Summary too long or with a
    # separator / param not mentioned / wrong expert file / malformed knowledge reference
    cap = reg.capability("ha.presence")
    assert U.card_problems(_one(tmp_path, GOOD), cap) == []
    long = GOOD.replace("- Pitfalls: home=null is not away", "- Pitfalls: " + "x" * U.CARD_MAX)
    assert any("exceeds" in e for e in U.card_problems(_one(tmp_path, long), cap))
    assert any("fields must be" in e for e in U.card_problems(_one(tmp_path, GOOD.replace("- Purpose: ask who is home\n", "")), cap))
    swapped = GOOD.replace("- Purpose: ask who is home\n- Asks: 「谁在家」", "- Asks: 「谁在家」\n- Purpose: ask who is home")
    assert any("fields must be" in e for e in U.card_problems(_one(tmp_path, swapped), cap))
    assert any("fields must be" in e for e in U.card_problems(_one(tmp_path, GOOD.replace("- Related: None", "stray line\n- Related: None")), cap))
    assert any("Summary" in e for e in U.card_problems(_one(tmp_path, GOOD.replace("Who is home", "x" * (U.ONELINE_MAX + 1))), cap))
    assert any("separators" in e for e in U.card_problems(_one(tmp_path, GOOD.replace("Who is home", "Who=home")), cap))
    assert any("No params" in e for e in U.card_problems(_one(tmp_path, GOOD.replace("No params.", "Nothing to fill.")), cap))
    ev = GOOD.replace("## ha.presence", "## calendar.events").replace("No params.", "calendar / start")
    assert any("days" in e for e in U.card_problems(_one(tmp_path, ev), reg.capability("calendar.events")))
    assert any("belongs in" in e for e in U.card_problems(_one(tmp_path, GOOD, expert="gideon-hosts"), cap))
    assert any("Related" in e for e in U.card_problems(_one(tmp_path, GOOD.replace("Related: None", "Related: some slug")), cap))


def test_card_for_unknown_capability_is_red(reg, tmp_path):
    # Red when: a capability is renamed / removed and its old card lingers unnoticed
    d = _copy_usage(tmp_path)
    with (d / "gideon-ha.md").open("a", encoding="utf-8") as f:
        f.write("\n" + GOOD.replace("## ha.presence", "## ha.nope"))
    assert any(e.startswith("ha.nope:") and "no such capability" in e for e in U.problems(reg, tmp_path))


# ---------------------------------------------------------------- index (100% catalog coverage)

def test_catalog_index_lists_every_enabled_cap_with_its_one_line(reg):
    # Red when: the catalog misses an enabled capability, or lacks the card Summary (falls back to a short name)
    cards = U.load()
    text = CAT.render(reg, CAT.load_sources(ROOT / "config"), CAT.load_services(ROOT / "config"), None, cards=cards)
    enabled = [c for c in reg.capabilities if c.status == "enabled"]
    assert CAT.expand_caps(text) == {c.id for c in enabled}
    for c in enabled:
        assert cards[c.id].fields["Summary"] in text, c.id
    assert len(text) <= CAT.LIMIT


def test_runtime_catalog_carries_one_lines_too(monkeypatch):
    # Red when: the runtime catalog (injected on every Qwen call) lacks the card Summary (only the generated file has it)
    monkeypatch.setattr(CAT, "secret_names", lambda: [])
    CAT._CACHE.clear()
    text = CAT.catalog_text()
    assert U.get("calendar.events").fields["Summary"] in text and U.get("ha.presence").fields["Summary"] in text


def test_detail_tool_returns_the_whole_card(reg):
    # Red when: gideon_catalog_detail regresses to a one-line title + params
    out = CAT.detail("calendar.events", reg, (), [])
    assert U.MARK in out and "Returns" in out and "Pitfalls" in out


# ---------------------------------------------------------------- runtime: card already in context before the call

# Chinese user messages / model replies below are family-facing I/O (Chinese by design).
class LLM:
    def __init__(self, *turns):
        self.turns, self.seen = list(turns), []

    def chat(self, msgs, tools, **kw):
        self.seen.append((json.loads(json.dumps(msgs, default=str)), [t["function"]["name"] for t in tools]))
        return self.turns.pop(0)


class Ex:
    holds_writes = False

    def __init__(self, reg):
        self.reg, self.ran = reg, []

    def normalized_hash(self, cid, args):
        return None

    def execute(self, cid, args, **kw):
        self.ran.append(cid)
        return SimpleNamespace(receipt=None, as_dict=lambda: {"status": "succeeded", "result": {"ok": True}})


def call(name, args, id_="c1"):
    return {"content": "", "tool_calls": [{"id": id_, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def _handle(reg, text, llm):
    ex = Ex(reg)
    r = agent.handle(text, principal_kind="feishu", principal_id=_alex_open_id(reg), message_id="om_1",
                     llm=llm, executor=ex, now=NOW)
    return r, ex


def _alex_open_id(reg):
    return next(p.id for p in reg.principals if p.kind == "feishu" and p.actor == "alex")


def _before_call(llm, i=0):
    """Everything the model sees on its i-th call (system + earlier tool results)."""
    return "\n".join(str(m.get("content")) for m in llm.seen[i][0])


def test_preselected_caps_have_card_in_context_before_first_call(reg):
    # Replay: a calendar question -> toolpick selects calendar.* -> on the model's first call the system prompt already
    # has the calendar.events card + linked knowledge. Red when: agent.handle's up-front injection is removed
    llm = LLM(call("calendar__events", {"start": "2026-11-17", "days": 1}), {"content": "明天没有安排"})
    r, ex = _handle(reg, "明天日历上有什么安排", llm)
    ctx = _before_call(llm, 0)
    assert "calendar__events" in llm.seen[0][1]
    assert "▶ calendar.events" in ctx and "Returns" in ctx and "events-day-window-local-tz" in ctx
    assert ex.ran == ["calendar.events"] and r.text == "明天没有安排"


def test_unpicked_write_cap_gets_card_first_and_is_not_executed(reg):
    # The model calls a write capability whose card isn't in context (not preselected) -> not executed, card returned
    # first; the re-call after reading runs and doesn't count as looping.
    # Red when: the card-first gate for writes is removed / the re-call is blocked as a loop
    args = {"temp_c": 22}
    llm = LLM(call("ha__climate_set", args), call("ha__climate_set", args, "c2"), {"content": "已调到 22 度"})
    r, ex = _handle(reg, "嗯", llm)
    first_result = llm.seen[1][0][-1]
    assert first_result["role"] == "tool" and agent.CARD_FIRST in first_result["content"]
    assert "▶ ha.climate_set" in first_result["content"]
    assert ex.ran == ["ha.climate_set"]                   # only the re-call after the card ran
    assert [c["status"] for c in r.calls][0] == agent.CARD_FIRST


def test_unpicked_read_cap_runs_with_card_attached(reg):
    # Unpicked read capability: runs normally with the card attached to the result.
    # Red when: reads are blocked too / the result lacks the card
    llm = LLM(call("nas__health", {}), {"content": "群晖正常"})
    r, ex = _handle(reg, "嗯", llm)
    assert ex.ran == ["nas.health"]
    tool_msg = llm.seen[1][0][-1]["content"]
    body = json.loads(tool_msg)
    assert U.MARK in body["usage_card"] and "▶ nas.health" in body["usage_card"] and body["status"] == "succeeded"


# ---------------------------------------------------------------- escalation tiers carry cards / Elsa knowledge search

def test_escalation_tiers_carry_cards_for_every_runnable_cap(reg):
    # Red when: the Codex / Claude escalation prompt regresses to one "id: title" line per capability
    import sys
    sys.path.insert(0, str(ROOT / "services"))
    from feishu_bot import deepanswer as DA, sysagent as SA
    for mod in (DA, SA):
        caps = mod.read_caps(reg)
        text = mod.caps_text(caps)
        assert U.MARK in text
        for cid in caps:
            assert f"▶ {cid}" in text, (mod.__name__, cid)


def test_elsa_knowledge_search_reads_local_cache_only_with_body(tmp_path):
    # Red when: Elsa lacks the knowledge tool / gets titles but no body / goes through the CLI (which flushes the outbox
    # and rewrites cache files)
    d = tmp_path / "knowledge" / "gideon-ha"
    d.mkdir(parents=True)
    f = d / "tesla-no-wake.md"
    f.write_text('+++\nslug = "tesla-no-wake"\nexpert = "gideon-ha"\nkind = "decision"\ntitle = "特斯拉不唤醒车"\n'
                 'summary = "只读 HA 缓存"\nverified = "2026-11-16"\n+++\n正文:唤醒会耗电,⛔ 别叫醒。', encoding="utf-8")
    before = f.stat().st_mtime_ns
    tools = RT.know_tools(root=tmp_path)
    assert set(tools) == {RT.TOOL_KNOW} and any(s["function"]["name"] == RT.TOOL_KNOW for s in RT.SPECS)
    out = tools[RT.TOOL_KNOW]({"query": "特斯拉 唤醒"})
    assert out["status"] == "ok" and "gideon-ha/tesla-no-wake" in out["content"] and "别叫醒" in out["content"]
    assert f.stat().st_mtime_ns == before and sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == ["tesla-no-wake.md"]
    assert tools[RT.TOOL_KNOW]({"query": ""})["status"] == "rejected"


def test_preselected_cap_with_missing_card_still_gets_fallback_before_write(reg, monkeypatch):
    # A preselected write capability whose card can't be read does not count as read: the first call still gets the
    # fallback card and is not executed
    real_get = U.get
    monkeypatch.setattr(U, "get", lambda cid: None if cid == "calendar.create_event" else real_get(cid))
    monkeypatch.setattr(U, "card_text", lambda cid, knowledge=True: "")
    args = {"title": "x", "date": "2026-11-20", "start": "09:00:00", "duration_min": 60}
    llm = LLM(call("calendar__create_event", args), {"content": "按卡再说"})
    r, ex = _handle(reg, "帮我在日历上建个日程", llm)
    assert "calendar__create_event" in llm.seen[0][1]
    assert ex.ran == [] and r.calls[0]["status"] == agent.CARD_FIRST


def test_parallel_same_write_in_one_round_all_gated(reg):
    # Two parallel calls of the same uncarded write capability in one round -> neither runs (the model hasn't seen the
    # card yet this round). Red when: handing out the card counts as read immediately and the second call runs
    two = {"content": "", "tool_calls": [call("ha__climate_set", {"temp_c": 22}, "a")["tool_calls"][0],
                                         call("ha__climate_set", {"temp_c": 23}, "b")["tool_calls"][0]]}
    llm = LLM(two, {"content": "要按卡再调"})
    r, ex = _handle(reg, "嗯", llm)
    assert ex.ran == [] and [c["status"] for c in r.calls] == [agent.CARD_FIRST, agent.CARD_FIRST]


def test_write_without_card_still_gets_fallback_card_first(reg, monkeypatch):
    # Card unreadable (file error): the write is not executed; a registry-based fallback card is given first.
    # Red when: a write proceeds without a card
    monkeypatch.setattr(U, "card_text", lambda cid, knowledge=True: "")
    llm = LLM(call("ha__climate_set", {"temp_c": 22}), {"content": "好"})
    r, ex = _handle(reg, "嗯", llm)
    assert ex.ran == [] and "usage card unavailable" in llm.seen[1][0][-1]["content"]
