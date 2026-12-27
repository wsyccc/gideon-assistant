# -*- coding: utf-8 -*-
"""Finding old mail by content. Replays a request to find the strata email about ceiling paint coming off:
the model took strata as the sender, left arguments out and made up addresses. IMAP / model are all fake, ⛔ no network."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from gideon import config as C
from gideon.connectors import gmail as G
from gideon.connectors import gmail_find as F
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.store import Store
from gideon.gateway import agent as AG
from gideon.gateway import mailguard as MG
from gideon.gateway.slim import TOOL_LIMIT
from tests.test_gmail_find import CEIL_ID, CEILING, PAUL, NOREPLY, SMOKE, Ctx, World, mail, use

ASK = "你帮我找找有个我们公寓 strata的邮件吧 说天花板墙皮脱落的事情 我现在要发邮件"
#: the mail does not contain "strata"; the sender and the repair contact in it are different organizations; another building has a mail on a similar subject
OTHER_ID = "<other@smtp.sendgrid.net>"
PLAIN_ID = "<plain@smtp.sendgrid.net>"
PLAIN = mail(f"EXAMPLE STRATA <{NOREPLY}>", G.USER, "ACME COURT - Ceiling Repairs", PLAIN_ID,
             "Tower A residents with peeling ceiling plaster please contact repairs@buildco.example to report it.")
OTHER = mail(f"EXAMPLE STRATA <{NOREPLY}>", G.USER, "ACME TOWER - Ceiling Repairs", OTHER_ID,
             "Borealis tower: peeling ceiling plaster, please contact Amy at amy.wu@strata.example .",
             date="Tue, 01 Dec 2026 09:00:00 -0800")


def search(**params):
    return F.search(params, Ctx())


def test_role_word_is_only_a_clue(monkeypatch, tmp_path):
    # Red check: only two passes of "identity term × subject / identity term" → the mail that lacks strata is not found
    use(monkeypatch, tmp_path, World([PLAIN, OTHER, SMOKE]))
    r = search(terms="strata", topic="ceiling, plaster")
    by = {m["message_id"]: m for m in r["mails"]}
    assert {PLAIN_ID, OTHER_ID} <= set(by)                       # one per building, ⛔ not merged by recipient
    assert by[PLAIN_ID]["sender"] == NOREPLY and by[PLAIN_ID]["report_to"] == ["repairs@buildco.example"]
    assert by[PLAIN_ID]["no_reply"] is True and "Tower A" in by[PLAIN_ID]["snippet"]
    assert "Borealis" in by[OTHER_ID]["snippet"]
    assert r["mails"][-1]["message_id"] == "<smoke@x>"           # ones matching only identity terms rank after ones about the matter


def test_topic_alone_is_enough(monkeypatch, tmp_path):
    # Red check: terms required → "the one about ceiling paint coming off" can't be searched without a name
    use(monkeypatch, tmp_path, World([CEILING, SMOKE]))
    r = search(topic="ceiling, plaster")
    assert [m["message_id"] for m in r["mails"]] == [CEIL_ID] and r["mails"][0]["report_to"] == [PAUL]
    assert r["confident"] is False
    with pytest.raises(BeforeEffectError, match="至少一个"):
        search()
    with pytest.raises(BeforeEffectError, match="完整邮箱"):
        search(sender="strata", topic="ceiling")


def test_miss_states_are_told_apart(monkeypatch, tmp_path):
    # Red check: "no content hit", "nothing at the given address" and "mailbox unsearchable" merged into one → the model says "no such mail in the mailbox"
    use(monkeypatch, tmp_path, World([CEILING]))
    none = search(topic="roof leak")
    assert none["mails"] == [] and "只说明这些词没命中" in none["note"] and "sender_miss" not in none
    missed = search(sender="nobody@nowhere.example", topic="ceiling")
    assert missed["sender_miss"] is True and missed["mails"][0]["message_id"] == CEIL_ID
    hit = search(sender=NOREPLY, topic="ceiling")
    assert "sender_miss" not in hit and [m["message_id"] for m in hit["mails"]] == [CEIL_ID]

    def broken(host, port, timeout=None):
        raise OSError("down")
    monkeypatch.setattr(G, "IMAP_FACTORY", broken)
    with pytest.raises(BeforeEffectError, match="连不上"):
        search(topic="ceiling")


def test_result_fits_model_tool_limit(monkeypatch, tmp_path):
    # Red check: a summary on every mail → over the model tool result limit, half cut off
    many = [mail(f"EXAMPLE STRATA <{NOREPLY}>", G.USER, f"ACME COURT - Ceiling notice {i} " + "x" * 200, f"<m{i}@smtp.sendgrid.net>",
                 "ceiling " + "word " * 400 + f"contact a{i}@strata.example") for i in range(40)]
    use(monkeypatch, tmp_path, World(many))
    r = search(terms="Example Strata", topic="ceiling")
    assert len(r["mails"]) == F.MAILS_MAX and r["more"] >= 1
    assert sum("snippet" in m for m in r["mails"]) == F.MAILS_BODY
    assert len(json.dumps(r, ensure_ascii=False)) < TOOL_LIMIT - 2000


class Llm:
    """Emits tool calls from a script; records every tool result."""

    def __init__(self, *turns):
        self.turns, self.results = list(turns), []

    def chat(self, msgs, tools, **kw):
        if msgs[-1].get("role") == "tool":
            self.results.append(json.loads(msgs[-1]["content"]))
        return self.turns.pop(0)


def call(name, args):
    return {"content": "", "tool_calls": [{"id": "t", "function": {"name": name, "arguments": json.dumps(args)}}]}


def run(llm, tmp_path, mid):
    ex = Executor(C.registry(), Store(tmp_path / "s.db"), lock_dir=tmp_path / "l", host="server")
    return AG.handle(ASK, principal_kind="cli", principal_id="alex", message_id=mid, llm=llm, executor=ex)


def test_replay_strata_never_guesses_sender_and_finds_mail(monkeypatch, tmp_path):
    # Red check (before the fix): {} fails, {"address": "strata"} needs clarification, a made-up address still goes to read the mailbox
    w = use(monkeypatch, tmp_path, World([CEILING, SMOKE]))
    reads = []
    monkeypatch.setattr(G, "read_thread", lambda p, ctx: reads.append(p) or {"found": True, "messages": []})
    llm = Llm(call("gmail__read_thread", {}), call("gmail__read_thread", {"address": "strata"}),
              call("gmail__read_thread", {"address": "info@strata.ca"}),
              call("gmail__search", {"terms": "strata", "topic": "ceiling, plaster", "sender": "strata@strata-ca.example"}),
              call("gmail__read_thread", {"message_id": CEIL_ID}), {"content": "找到了:ACME COURT - Ceiling Repairs"})
    r = run(llm, tmp_path, "om_d177")
    assert reads == [{"message_id": CEIL_ID}]                       # the first three never touched the mailbox
    bad = llm.results[:3]
    assert [b["status"] for b in bad] == ["rejected"] * 3 and all("gmail.search" in b["message"] for b in bad)
    found = llm.results[3]
    assert found["status"] == "succeeded" and "已去掉" in found["note"]
    assert found["receipt"]["result"]["mails"][0]["message_id"] == CEIL_ID
    assert not any("from:strata@" in q for q in w.queries)          # the made-up sender didn't go into the query
    assert "ACME COURT" in r.text


def test_address_from_user_or_result_is_allowed():
    # Red check: the gate looks only at this message → an address found in search results can't be read
    args = {"address": PAUL}
    assert MG.check(MG.READ, args, [ASK, json.dumps({"to": PAUL})]) == (args, "", "")
    assert MG.check(MG.READ, {"address": "PM@strata.example"}, [f"发给 {PAUL} 吧"])[1] == ""
    assert MG.check(MG.READ, {"address": "m@strata.example"}, [PAUL])[1]          # ⛔ a substring doesn't count as a source
    both = MG.check(MG.READ, {"message_id": CEIL_ID, "address": "x@made.up"}, [ASK])
    assert both == ({"message_id": CEIL_ID}, "", "")


def test_usage_card_examples_are_not_evidence(monkeypatch, tmp_path):
    # Red check: the usage card / system prompt counted as a source → an example address in a card can be used to read the mailbox
    use(monkeypatch, tmp_path, World([CEILING]))
    reads = []
    monkeypatch.setattr(G, "read_thread", lambda p, ctx: reads.append(p) or {"found": False})
    llm = Llm(call("gmail__read_thread", {"address": "jamie@example.com"}), {"content": "没读到"})
    run(llm, tmp_path, "om_d178")
    assert reads == [] and llm.results[0]["status"] == "rejected"


def test_gmail_reads_stay_off_public_mcp():
    # Red check: gmail.search wired into the public MCP tool table
    root = Path(__file__).resolve().parents[1]
    for f in [root / "config/mcp_gateway.toml", *sorted((root / "src/gideon/mcpgw").glob("*.py"))]:
        assert not re.search(r"gmail\.(search|read_thread)", f.read_text(encoding="utf-8")), f


def test_hints_and_sender_only_miss_respect_filters(monkeypatch, tmp_path):
    # Red check: a mail recorded by a notice bypasses the sender filter / only the sender misses → someone else's mail from the same period taken as the result
    use(monkeypatch, tmp_path, World([CEILING, SMOKE]))
    r = search(sender=NOREPLY, topic="ceiling", hint_ids="<smoke@x>")
    assert [m["message_id"] for m in r["mails"]] == [CEIL_ID]
    none = search(sender="nobody@nowhere.example", after="2026-01-01")
    assert none["sender_miss"] is True and none["mails"] == [] and none["candidates"] == []
    assert "topic" in none["note"]
    only_topic = search(topic="ceiling")
    assert only_topic["hits"] == len(only_topic["mails"]) == 1       # Red check: mails listed but 0 hits reported


def test_secret_mails_give_no_snippet(monkeypatch, tmp_path):
    # Red check: only "label first" masking → "482913 is your verification code" goes into summary / subject as is
    otp = mail(f"BANK <{NOREPLY}>", G.USER, "482913 is your verification code", "<otp@x>",
               "482913 is your verification code. ceiling")
    door = mail(f"EXAMPLE STRATA <{NOREPLY}>", G.USER, "Ceiling access", "<door@x>", "ceiling crew; password: Zx9Kq7Lm2Pq8")
    use(monkeypatch, tmp_path, World([otp, door, CEILING]))
    r = search(topic="ceiling")
    blob = json.dumps(r, ensure_ascii=False)
    assert "482913" not in blob and "Zx9Kq7Lm2Pq8" not in blob
    assert [m["message_id"] for m in r["mails"] if "snippet" in m] == [CEIL_ID]


def test_other_mail_from_that_sender_does_not_count(monkeypatch, tmp_path):
    # Red check: a specified sender having only mail about other things (matching identity terms) counts as a hit → no fallback to content search
    other = mail("Bob <bob@strata.example>", G.USER, "Strata AGM", "<agm@x>", "Strata meeting")
    use(monkeypatch, tmp_path, World([other, CEILING]))
    r = search(sender="bob@strata.example", terms="Strata", topic="ceiling")
    assert r["sender_miss"] is True and r["mails"][0]["message_id"] == CEIL_ID


def test_truncated_hits_and_missing_body_are_said(monkeypatch, tmp_path):
    # Red check: over the per-call limit / body not given, still reported as a complete result
    many = [mail(f"R <{NOREPLY}>", G.USER, f"ceiling {i}", f"<n{i}@x>", "ceiling") for i in range(F.PER_QUERY + 5)]
    use(monkeypatch, tmp_path, World(many))
    r = search(topic="ceiling")
    assert r["capped"] is True and F.CAPPED in r["note"]
    use(monkeypatch, tmp_path, World([CEILING]))
    monkeypatch.setattr(G, "_full", lambda c, uid: b"")
    r = search(topic="ceiling")
    assert F.PARTIAL in r["note"] and "snippet" not in r["mails"][0]


def test_half_address_and_escaped_echo_are_not_sources():
    # Red check: the tail of o'connor@ counted as a source / an address escaped with \u0040 in arguments counts as evidence once echoed
    assert MG.check(MG.READ, {"address": "connor@example.com"}, ["发给 o'connor@example.com"])[1]
    echoed = MG.evidence('{"topic": "made\\u0040up.example"}', {"topic": ["made@up.example"]})
    assert "made@up.example" not in echoed


def test_list_failure_keeps_send_candidates(monkeypatch, tmp_path):
    # Red check: a failing attached list read → the whole search fails and the relay flow can't draft
    use(monkeypatch, tmp_path, World([CEILING]))

    def boom(*a, **k):
        raise OSError("reset")
    monkeypatch.setattr(F, "_mails", boom)
    r = search(terms="Strata", topic="ceiling")
    assert r["candidates"][0]["to"] == PAUL and r["mails"] == [] and F.PARTIAL in r["note"]
    with pytest.raises(BeforeEffectError):
        search(topic="nothing-here")


def test_model_supplied_address_echo_is_not_evidence(monkeypatch, tmp_path):
    # Red check: a made-up address put into topic, echoed in search results, then allowed on the next read
    use(monkeypatch, tmp_path, World([CEILING]))
    reads = []
    monkeypatch.setattr(G, "read_thread", lambda p, ctx: reads.append(p) or {"found": False})
    llm = Llm(call("gmail__search", {"topic": "made@up.example"}),
              call("gmail__read_thread", {"address": "made@up.example"}), {"content": "没找到"})
    run(llm, tmp_path, "om_d179")
    assert reads == [] and llm.results[1]["status"] == "rejected"
    kept = MG.check(MG.READ, {"message_id": CEIL_ID, "contact": "made@up.example"}, [ASK])
    assert kept[0] == {"message_id": CEIL_ID} and "contact" in kept[2]


def test_escalation_reads_use_the_same_gate():
    # Red check: the escalation tier calls the executor directly and a made-up sender goes into the query
    seen = []
    read = MG.guarded(lambda c, p: seen.append((c, p)) or {"mails": [{"sender": PAUL}]}, [ASK], {})
    read("gmail.search", {"topic": "ceiling", "sender": "made@up.example"})
    assert seen == [("gmail.search", {"topic": "ceiling"})]
    with pytest.raises(ValueError, match="gmail.search"):
        read("gmail.read_thread", {"address": "made@up.example"})
    read("gmail.read_thread", {"address": PAUL})                     # an address that has been found is allowed
    assert seen[-1] == ("gmail.read_thread", {"address": PAUL})


def test_subject_codes_are_masked_everywhere(monkeypatch, tmp_path):
    # Red check: sensitive subjects mask only pure digits (alphanumeric codes as is) / candidates, nearest subjects unmasked
    otp = mail("Bob <bob@vendor.example>", G.USER, "Ceiling portal Verification code: AB12CD", "<otp2@x>", "ceiling")
    use(monkeypatch, tmp_path, World([otp]))
    r = search(terms="Ceiling", topic="ceiling")
    assert r["mails"] and r["candidates"] and "AB12CD" not in json.dumps(r, ensure_ascii=False)
    lone = mail(f"X <{NOREPLY}>", G.USER, "Ceiling Verification code: ZX98QP", "<otp3@x>", "ceiling")
    use(monkeypatch, tmp_path, World([lone]))
    r = search(terms="Ceiling", topic="ceiling")
    assert r["nearest"] and "ZX98QP" not in json.dumps(r, ensure_ascii=False)


def test_leading_quote_is_part_of_the_address_unless_paired():
    # Red check: leading single quote removed unconditionally → 'alex@ taken as alex@
    assert MG.check(MG.READ, {"address": "alex@example.com"}, ["发给 'alex@example.com 吧"])[1]
    assert MG.check(MG.READ, {"address": "alex@example.com"}, ["发给 'alex@example.com' 吧"])[1] == ""

