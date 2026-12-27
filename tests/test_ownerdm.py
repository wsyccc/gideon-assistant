# -*- coding: utf-8 -*-
"""Shared send-on-behalf entry: verbatim category / verbatim card / read-back check of command lines / bin/gideon-owner-dm / decision card buttons.

The company Lark is retired 12-31, so messages to Alex from the dev-harness pool / local_llm / upgrade patrol go through the Gideon system bot. Fake Feishu / fake executor throughout, no network."""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace as N

import pytest

from gideon import lark_cards, notifycat, notifyfeishu as NF, ownerdm as DM
from gideon.connectors import notify
from gideon.connectors.feishu import FeishuError
from gideon.core.executor import Outcome
from gideon.core.store import Receipt

SHARED = ("shared.accounts.alert", "shared.accounts.notice", "shared.local-llm", "shared.upgrade", "shared.ops")
GUIDE = """claude setup-token 失效(server)

在 **server** 上跑:
```bash
cd ~/dev_harness && bin/accounts reauth --account claude_all --notify
bin/claude-token-check --host server-remote | tee /tmp/x.log
```
跑完回执会自动发。"""


# ---------------------------------------------------------------- category table

def test_production_shared_categories_are_verbatim_system_dm():
    # Red if: a send-on-behalf category is not verbatim (the plain-language rewrite drops commands) / goes via Elsa / into a group / also via Bark (⛔ both when Feishu succeeds) /
    # has no bark_fallback (alerts lost when Feishu cannot send)
    t = notifycat.load()
    for cid in SHARED:
        c = t.categories[cid]
        assert c.verbatim and c.bot == "system" and c.kind == "system" and c.feishu_to == "dm"
        assert c.channel == "feishu" and c.bark_fallback and not (c.also_bark or c.notify_sam or c.chat_id)
    assert DM.verbatim_categories(t) == sorted(SHARED)
    # outside send-on-behalf only doctor.family is allowed (its detail card quotes family words and wrong answers, a rewrite would lose content; ⛔ the send-on-behalf entry cannot use it, see the line above)
    assert {c.id for c in t.categories.values() if c.verbatim and not c.id.startswith("shared.")} == {"doctor.family"}


@pytest.mark.parametrize("extra", ['also_bark = true\n', 'notify_sam = true\n', 'VERBATIM_STR', 'ELSA', 'GROUP'])
def test_verbatim_config_validation(tmp_path, extra):
    # Red if: a verbatim category can also send via Bark, to Sam, via Elsa, into a group, or verbatim written as a string passes (the bark_fallback backstop is allowed)
    src = notifycat._path(None).read_text(encoding="utf-8")
    block = 'id = "shared.ops"\ntier = "urgent"\nexpert = "gideon-dev"\nkind = "system"\nfeishu_to = "dm"\nchannel = "feishu"\nverbatim = true\n'
    assert block in src
    bad = {"VERBATIM_STR": block.replace("verbatim = true", 'verbatim = "yes"'),
           "ELSA": block.replace('kind = "system"', 'kind = "life"\nbot = "elsa"'),
           "GROUP": block.replace('feishu_to = "dm"', 'feishu_to = "group"\nthread = "x"')}.get(extra, block + extra)
    (tmp_path / "notify.toml").write_text(src.replace(block, bad, 1), encoding="utf-8")
    with pytest.raises(notifycat.NotifyConfigError):
        notifycat.load(tmp_path)


# ---------------------------------------------------------------- owner_push: no plain-language gate

class _Ctx:
    store = None
    request_id = "rid-od"


def test_verbatim_skips_plain_gate_but_others_still_gated(monkeypatch):
    # Red if: a send-on-behalf body gets rewritten by the plain-language gate (command block lost / words changed), or ordinary categories skip the gate too
    seen = []
    monkeypatch.setattr(notify.plainout, "gate", lambda body, **k: seen.append(body) or "改写过的")
    got = []
    monkeypatch.setattr(NF, "deliver", lambda cat, table, **kw: got.append((cat.id, kw["body"])) or
                        NF.Result(deliveries=[{"to": "alex", "via": "dm", "message_id": "om_1", "thread_id": "", "readback": "ok"}]))
    monkeypatch.setattr("gideon.config.registry", lambda: N(principals=[]))
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    out = notify.owner_push({"title": "号池告警", "body": GUIDE, "category": "shared.accounts.alert"}, _Ctx())
    assert got == [("shared.accounts.alert", GUIDE)] and seen == []
    assert notify.verify_push({}, out, _Ctx())[0] is True
    notify.owner_push({"title": "t", "body": "原文", "category": "klasso"}, _Ctx())   # an ordinary category that always goes via Feishu
    assert seen == ["原文"]


def _dup(status="succeeded", category="shared.ops"):
    return N(request_id="rid-old", status=status, params={"title": "t", "body": "b", "category": category},
             result={"ok": True, "deliveries": [{"message_id": "om_old"}]})


def test_dedup_returns_original_message_id_and_status(monkeypatch):
    # Red if: a 24h dedup hit lacks the original message id / receipt status (dev-harness, without message_id, treats it as undelivered and retries)
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    store = N(recent_for_capability=lambda cap, since_iso: [_dup()])
    out = notify.owner_push({"title": "t", "body": "b", "category": "shared.ops"}, N(store=store, request_id="rid-new"))
    assert out["deduped"] and out["message_ids"] == ["om_old"] and out["dedup_status"] == "succeeded"


def test_verbatim_dedup_only_matches_same_category(monkeypatch):
    # Red if: the same text sent under another category (Bark / group) suppresses this send-on-behalf DM to Alex and returns that message id as receipt
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    got = []
    monkeypatch.setattr(NF, "deliver", lambda cat, table, **kw: got.append(cat.id) or
                        NF.Result(deliveries=[{"to": "alex", "via": "dm", "message_id": "om_new", "thread_id": "", "readback": "ok"}]))
    monkeypatch.setattr("gideon.config.registry", lambda: N(principals=[]))
    store = N(recent_for_capability=lambda cap, since_iso: [_dup(category="netsec.minor")])
    out = notify.owner_push({"title": "t", "body": "b", "category": "shared.ops"}, N(store=store, request_id="rid-new"))
    assert got == ["shared.ops"] and not out.get("deduped")


# ---------------------------------------------------------------- outlet: verbatim card + read-back

def _code_block(lines: list[str]) -> dict:
    """Like a code_block in a raw Lark card (measured): a line = a group of tokens in contents, each space its own token, line ends with \n, an id on every level."""
    rows = []
    for ln in lines:
        toks = [{"contentType": "text"}]
        for i, w in enumerate(ln.split(" ")):
            if i:
                toks.append({"content": " ", "contentType": "text"})
            toks.append({"content": w, "contentType": "text"})
        rows.append({"contents": toks + [{"content": "\n", "contentType": "text"}]})
    return {"id": "_cb", "tag": "code_block", "property": {"contents": rows, "language": "bash"}}


def _raw_from_markdown(md: str, title: str = "") -> dict:
    """Turn a card's markdown body into the raw card read-back: inside fences -> code_block, other lines -> plain_text (headings too)."""
    els, buf, inside = [{"id": "_h", "tag": "plain_text", "property": {"content": title}}], [], False
    for ln in md.split("\n"):
        if ln.lstrip().startswith("```"):
            if inside:
                els.append(_code_block(buf))
                buf = []
            inside = not inside
        elif inside:
            buf.append(ln)
        elif ln.strip():
            els.append({"id": "_p", "tag": "plain_text", "property": {"content": ln}})
    card = {"schema": "2.0", "body": {"property": {"elements": els}}}
    return {"message_id": "om_x", "msg_type": "interactive", "deleted": False,
            "body": {"content": json.dumps({"json_card": json.dumps(card, ensure_ascii=False)}, ensure_ascii=False)}}


class VFs:
    """Fake system bot: takes cards (first + thread follow-ups), reads back by id -- by default builds the raw read-back from the card sent; raw / err / drop can change it."""

    def __init__(self, raw=None, err=None, drop=""):
        self.cards, self.raw, self.err, self.drop, self.raw_calls, self.by_mid = [], raw, err, drop, [], {}

    def send_card(self, rid, card, *, key, id_type="open_id"):
        self.cards.append((rid, id_type, card, key))
        mid = f"om_{len(self.cards)}"
        self.by_mid[mid] = card
        return {"message_id": mid, "thread_id": ""}

    def thread_parts(self, mid, conts, *, key):
        mids = [mid]
        for _text, card in conts:
            m = f"om_c{len(self.by_mid) + 1}"
            self.by_mid[m] = card
            mids.append(m)
        return {"parts": mids, "readback": ["ok"] * len(mids)}

    def get_message_raw(self, mid, raw_card=False):
        self.raw_calls.append((mid, raw_card))
        if self.err:
            raise self.err
        if self.raw is not None or mid not in self.by_mid:
            return self.raw
        card = self.by_mid[mid]
        md = "\n".join(e.get("content", "") for e in card["body"]["elements"] if e.get("tag") == "markdown")
        if self.drop:
            md = "\n".join(ln for ln in md.split("\n") if self.drop not in ln)
        return _raw_from_markdown(md, title=card["header"]["title"]["content"])

    def urgent(self, mid, ids, id_type="open_id"):
        pass


def _table():
    t = notifycat.load()
    return replace(t, bots={**t.bots, "system": replace(t.bots["system"], alex_union_id="on_w")})


def _send(fs, tmp_path, body=GUIDE, rid="r1", cat="shared.accounts.alert", title="号池告警"):
    t = _table()
    return NF.deliver(t.categories[cat], t, title=title, body=body, rid=rid, reg=N(principals=[]), fs_for=lambda bot: fs, sdir=tmp_path)


def test_deliver_verbatim_sends_body_as_is_and_reads_back_commands(tmp_path):
    # Red if: the card is rearranged as "label: content" / gets bullets / loses the command block; the raw card is not read back by id to check; an incomplete read-back counts as ok
    fs = VFs()
    res = _send(fs, tmp_path)
    (to, idt, card, key), = fs.cards
    assert (to, idt) == ("on_w", "union_id") and card["header"]["template"] == "red"
    assert card["body"]["elements"][0] == {"tag": "markdown", "content": GUIDE}        # body unchanged
    d, = res.deliveries
    assert d["readback"] == "ok" and fs.raw_calls == [("om_1", True)]
    assert notify.verify_push({}, {"ok": True, "channel": "feishu", **res.as_dict()}, _Ctx())[0] is True
    # read-back lacks one command -> lines-missing, verify fails (recorded unknown, ⛔ no rerun)
    res2 = _send(VFs(drop="tee"), tmp_path, rid="r2")
    assert res2.deliveries[0]["readback"] == "lines-missing:1"
    assert notify.verify_push({}, {"ok": True, "channel": "feishu", **res2.as_dict()}, _Ctx())[0] is False


def test_readback_needs_exact_line_in_code_block_not_title_or_squashed():
    # Red if: a command appearing only in a heading / plain paragraph counts as read back; swallowed spaces inside quotes (comparing with all whitespace removed) also count as verbatim
    body = "x\n```\necho 'a b'\n```"
    title_only = _raw_from_markdown("x", title="echo 'a b'")
    assert NF.read_back_verbatim(VFs(raw=title_only), "om_1", body) == "lines-missing:1"
    squashed = _raw_from_markdown("```\necho 'ab'\n```")
    assert NF.read_back_verbatim(VFs(raw=squashed), "om_1", body) == "lines-missing:1"
    assert NF.read_back_verbatim(VFs(raw=_raw_from_markdown(body)), "om_1", body) == "ok"


def test_long_body_reads_back_commands_in_continuation_parts(tmp_path):
    # Red if: a long notice checks only the first segment, and a follow-up losing its command is still confirmed
    filler = "\n\n".join(f"第 {i} 段说明:" + "很长的背景说明。" * 40 for i in range(12))
    body = filler + "\n\n最后照做:\n```\nbin/accounts reauth --account codex_a\n```"
    fs = VFs()
    res = _send(fs, tmp_path, body=body, cat="shared.accounts.notice")
    d, = res.deliveries
    assert len(d["parts"]) > 1 and d["readback"] == "ok" and len(fs.raw_calls) == len(d["parts"])
    res2 = _send(VFs(drop="codex_a"), tmp_path, body=body, rid="r3", cat="shared.accounts.notice")
    assert res2.deliveries[0]["readback"] == "lines-missing:1"


@pytest.mark.parametrize("raw,err,want", [(None, None, "missing"), ({"deleted": True}, None, "deleted"),
                                          (None, FeishuError("网络错误"), "error:FeishuError")])
def test_read_back_verbatim_failures_do_not_raise(raw, err, want):
    # Red if: a read-back error propagates (the message may be out; record unknown instead of failing the send and rerunning)
    fs = VFs(raw=raw, err=err)
    fs.by_mid = {}
    assert NF.read_back_verbatim(fs, "om_1", GUIDE) == want


def test_read_back_keeps_bracket_and_json_lines():
    # Red if: a command line that is one line of JSON / starts with [ is swallowed as nested JSON -> false lines-missing
    body = "x\n```\n{\"a\": 1}\n[ -f ~/.x ] && echo ok\n```"
    assert NF.read_back_verbatim(VFs(raw=_raw_from_markdown(body)), "om_1", body) == "ok"
    assert NF.command_lines(body) == ['{"a": 1}', "[ -f ~/.x ] && echo ok"]


def test_text_fallback_readback_uses_plain_lines():
    # Red if: after the card is rejected and falls back to text, the read-back cannot find command lines in the text message (false unknown)
    body = "x\n```\nbin/x --y\n```"
    raw = {"msg_type": "text", "body": {"content": json.dumps({"text": "【t】\n" + body})}}
    assert NF.read_back_verbatim(VFs(raw=raw), "om_1", body) == "ok"


def test_verbatim_card_keeps_code_fence_untouched():
    # Red if: the verbatim card parses labels like "结论:" and rearranges, or turns command lines into a bullet list
    body = "结论:要换 token\n```\nbin/x --y\n```"
    c = lark_cards.verbatim_card("t", body)
    assert c["body"]["elements"][0]["content"] == body and "•" not in json.dumps(c, ensure_ascii=False)


# ---------------------------------------------------------------- CLI

def _out(status="succeeded", result=None, verify=None, error="", replayed=False, msg=""):
    rec = Receipt("rid-1", "notify.owner_push", "write", {}, "alex", "cli:alex", status, "", "",
                  result=result if result is not None else {"ok": True, "deliveries": [{"message_id": "om_9"}]},
                  verify=verify or {"readback": ["ok"]}, error=error, replayed=replayed)
    return Outcome(status, "notify.owner_push", msg, receipt=rec)


def _args(**kw):
    base = dict(category="shared.ops", source="dev-harness", title="", body_file="", request_id="", real=False,
                evidence="", force=False, dry_run=False)
    return N(**{**base, **kw})


def test_cli_send_passes_body_verbatim_and_reports_message_id(tmp_path, monkeypatch, capsys):
    # Red if: body changed / title not taken from the first line / no message_id in the return / exit code not 0
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text(GUIDE, encoding="utf-8")
    calls = []
    rc = DM.cmd_send(_args(body_file=str(f), request_id="dev-harness:alert:1"),
                     execute=lambda cap, p, rid: calls.append((cap, p, rid)) or _out())
    j = json.loads(capsys.readouterr().out)
    (cap, p, rid), = calls
    assert cap == "notify.owner_push" and p["body"] == GUIDE and p["category"] == "shared.ops" and p["service"] == "dev-harness"
    assert p["title"] == "claude setup-token 失效(server)" and rid == "dev-harness:alert:1"
    assert rc == 0 and j["ok"] and j["message_id"] == "om_9" and j["readback"] == ["ok"]
    log = [json.loads(x) for x in (tmp_path / "owner-dm" / "sent.jsonl").read_text().splitlines()]
    assert log[0]["message_id"] == "om_9" and "body" not in log[0]


@pytest.mark.parametrize("status,rc", [("unknown", 3), ("failed", 1), ("rejected", 2)])
def test_cli_exit_codes(tmp_path, monkeypatch, capsys, status, rc):
    # Red if: unknown outcome reported as failed (caller retries -> Alex gets two) / surely-not-sent reported as unknown (no retry -> message lost)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text("正文", encoding="utf-8")
    got = DM.cmd_send(_args(body_file=str(f)), execute=lambda *a: _out(status=status, result={}, error="x"))
    j = json.loads(capsys.readouterr().out)
    assert got == rc and j["ok"] is False and j["status"] == status


def test_cli_executor_crash_is_unknown(tmp_path, monkeypatch, capsys):
    # Red if: the executor itself raising (broken receipt store) counts as failed and the caller retries
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text("正文", encoding="utf-8")

    def boom(*a):
        raise RuntimeError("db")
    assert DM.cmd_send(_args(body_file=str(f)), execute=boom) == 3
    assert json.loads(capsys.readouterr().out)["status"] == "unknown"


def test_cli_rejects_non_verbatim_category_and_empty_body(tmp_path, monkeypatch, capsys):
    # Red if: the send-on-behalf entry can borrow an ordinary category (rewritten by the gate) / sends an empty body
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text("正文", encoding="utf-8")
    def never(*a):
        pytest.fail("must not reach the executor")
    assert DM.cmd_send(_args(category="netsec.risk", body_file=str(f)), execute=never) == 2
    (tmp_path / "e.md").write_text("  \n", encoding="utf-8")
    assert DM.cmd_send(_args(body_file=str(tmp_path / "e.md")), execute=never) == 2
    assert DM.cmd_send(_args(body_file=str(tmp_path / "nope.md")), execute=never) == 2
    assert DM.main(["send", "--category", "shared.ops", "--source", "  "]) == 2
    capsys.readouterr()


def test_cli_dedup_reports_original_message_id(tmp_path, monkeypatch, capsys):
    # Red if: on 24h dedup the JSON lacks message_id (the caller judges delivery by it)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text("正文", encoding="utf-8")
    res = {"ok": True, "deduped": True, "dedup_of": "rid-old", "dedup_status": "succeeded", "message_ids": ["om_old"]}
    assert DM.cmd_send(_args(body_file=str(f)), execute=lambda *a: _out(result=res)) == 0
    j = json.loads(capsys.readouterr().out)
    assert j["deduped"] and j["message_id"] == "om_old"
    # the one that suppresses it was itself unknown -> this one reports unknown too (exit 3), ⛔ not delivered
    assert DM.cmd_send(_args(body_file=str(f)), execute=lambda *a: _out(result={**res, "dedup_status": "unknown"})) == 3
    j = json.loads(capsys.readouterr().out)
    assert j["ok"] is False and j["status"] == "unknown" and "rid-old" in j["error"]


def test_cli_dry_run_bad_recipient_is_nonzero(tmp_path, monkeypatch, capsys):
    # Red if: dry-run with an unresolvable recipient (ok=false) still exits 0, so the cross-machine self-check wrongly passes
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    f = tmp_path / "b.md"
    f.write_text("正文", encoding="utf-8")
    t = notifycat.load()
    bad = replace(t, bots={**t.bots, "system": replace(t.bots["system"], alex_union_id="", alex_open_id="")})
    monkeypatch.setattr(notifycat, "load", lambda d=None: bad)
    assert DM.cmd_send(_args(body_file=str(f), dry_run=True)) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_title_from_skips_markdown_marks():
    assert DM.title_from("\n# **Strata 升级好了**\n体检全过") == "Strata 升级好了"
    assert DM.title_from("```\ncmd\n```\n第二行") == "cmd"


def test_verbatim_dedup_ignores_running_receipt(monkeypatch):
    # Red if: a still-queued request with the same text (running receipt) suppresses this one, then fails -> neither is sent
    monkeypatch.delenv("GIDEON_DISPATCH_SESSION", raising=False)
    got = []
    monkeypatch.setattr(NF, "deliver", lambda cat, table, **kw: got.append(cat.id) or
                        NF.Result(deliveries=[{"to": "alex", "via": "dm", "message_id": "om_new", "thread_id": "", "readback": "ok"}]))
    monkeypatch.setattr("gideon.config.registry", lambda: N(principals=[]))
    store = N(recent_for_capability=lambda cap, since_iso: [_dup(status="running")])
    out = notify.owner_push({"title": "t", "body": "b", "category": "shared.ops"}, N(store=store, request_id="rid-new"))
    assert got == ["shared.ops"] and not out.get("deduped")


@pytest.mark.parametrize("have", [["a b"], ["c d", "a b"], ["c d", "c d"]])
def test_readback_checks_order_and_multiplicity(have):
    # Red if: one repeated line missing / two lines swapped still counts as delivered verbatim (the script changed)
    body = "```\na b\nc d\na b\n```" if have == ["a b"] else "```\na b\nc d\n```"
    assert NF.read_back_verbatim(VFs(raw=_raw_from_markdown("```\n" + "\n".join(have) + "\n```")), "om_1", body).startswith("lines-missing")


def test_json_like_token_is_kept_as_text():
    # Red if: a code_block token that is exactly `[]` / `{}` is parsed as nested JSON and swallowed -> false missing line
    raw = {"msg_type": "interactive", "body": {"content": json.dumps({"json_card": json.dumps({"body": {"elements": [
        {"tag": "code_block", "property": {"contents": [{"contents": [{"content": "jq"}, {"content": " "}, {"content": "[]"}]}]}}]}})})}}
    assert NF.read_back_verbatim(VFs(raw=raw), "om_1", "```\njq []\n```") == "ok"


def test_verbatim_card_rejected_is_not_sent_as_text(tmp_path):
    # Red if: the verbatim card is clearly rejected by Feishu, falls back to text (which rearranges Markdown) and still reports delivery
    class Rej(VFs):
        def send_card(self, *a, **k):
            e = FeishuError("bad card")
            e.api = True
            raise e

        def send_text(self, *a, **k):
            raise AssertionError("verbatim send ⛔ no text fallback")
    with pytest.raises(NF.NotifyBefore, match="rejected the verbatim card"):
        _send(Rej(), tmp_path)


def test_overlong_command_line_refused_before_send(tmp_path):
    # Red if: one command line so long the splitter cuts it into two messages is sent anyway and reported delivered verbatim
    fs = VFs()
    with pytest.raises(NF.NotifyBefore, match="command lines exceed"):
        _send(fs, tmp_path, body="x\n```\n" + "a" * (NF.VERBATIM_LINE_MAX + 1) + "\n```")
    assert fs.cards == []


# ---------------------------------------------------------------- HTTP receiver for the pool's gideon channel

POOL_REQ = {"source": "model-accounts", "event": "account_auth_failed", "route": "alert", "title": "claude_all 认证失效(server)",
            "text": "在手机上点:https://10.0.0.1:8766/reauth/s1#k=SECRETKEY\n```bash\nmodel-accounts reauth status\n```",
            "machine": "server", "at": "2026-12-14T20:00:00+0000"}


@pytest.mark.parametrize("route,cat", [("alert", "shared.accounts.alert"), ("guide", "shared.accounts.alert"),
                                       ("digest", "shared.accounts.notice"), ("info", "shared.accounts.notice"),
                                       ("weird", "shared.accounts.notice")])
def test_pool_notify_routes_to_verbatim_category(tmp_path, monkeypatch, route, cat):
    # Red if: a pool level is not mapped to a send-on-behalf category (the gate breaks commands / goes to Elsa), body changed, request_id random each time (pool retry sends two)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    calls = []
    code, j = DM.pool_notify({**POOL_REQ, "route": route}, execute=lambda cap, p, rid: calls.append((cap, p, rid)) or _out())
    (cap, p, rid), = calls
    assert code == 200 and j["ok"] and j["message_id"] == "om_9" and "code" not in j
    assert cap == "notify.owner_push" and p["category"] == cat and p["body"] == POOL_REQ["text"]
    assert p["title"] == POOL_REQ["title"] and p["service"] == "model-accounts/server"
    DM.pool_notify({**POOL_REQ, "route": route}, execute=lambda cap, p2, rid2: calls.append((cap, p2, rid2)) or _out())
    assert calls[1][2] == rid and rid.startswith("pool-notify:server:account_auth_failed:")
    # Red if: the session page URL with the key reaches the log
    assert "SECRETKEY" not in (tmp_path / "owner-dm" / "sent.jsonl").read_text(encoding="utf-8")


def test_pool_notify_untitled_body_first_line_not_logged(tmp_path, monkeypatch):
    # Red if: the pool gives no title -> title from the first body line (URL with the `#k=` key) -> into sent.jsonl
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    code, _ = DM.pool_notify({**POOL_REQ, "title": ""}, execute=lambda *a: _out())
    assert code == 200
    assert "SECRETKEY" not in (tmp_path / "owner-dm" / "sent.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("status,code", [("succeeded", 200), ("unknown", 202), ("failed", 502), ("rejected", 400)])
def test_pool_notify_http_codes(tmp_path, monkeypatch, status, code):
    # Red if: unknown outcome answered non-2xx (pool resends -> Alex gets two) / surely-not-sent answered 2xx (pool records delivered -> alert lost)
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    got, j = DM.pool_notify(POOL_REQ, execute=lambda *a: _out(status=status, result={}, error="x"))
    assert got == code and j["status"] == status


@pytest.mark.parametrize("doc", [[], {"text": ""}, {"text": "  "}, {"title": "x"}])
def test_pool_notify_rejects_bad_body_without_calling(doc):
    # Red if: an empty body / non-object still calls the executor
    code, j = DM.pool_notify(doc, execute=lambda *a: pytest.fail("must not call the executor"))
    assert code == 400 and not j["ok"]


def _serve(tmp_path, token="tok-123", execute=None):
    import threading
    from http.server import ThreadingHTTPServer
    tf = tmp_path / "gideon.token"
    tf.write_text(token + "\n", encoding="utf-8")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), DM.make_handler(str(tf), execute=execute))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, tf


def _post(srv, body: bytes, headers: dict, path="/notify"):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}{path}", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def test_pool_notify_http_requires_bearer_and_delivers(tmp_path, monkeypatch):
    # Red if: no / wrong token is let through (anyone could DM Alex via the system bot); an empty token file passes; a correct request skips the executor
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path))
    calls = []
    srv, tf = _serve(tmp_path, execute=lambda cap, p, rid: calls.append(p) or _out())
    try:
        raw = json.dumps(POOL_REQ).encode()
        assert _post(srv, raw, {"Content-Type": "application/json"})[0] == 401
        assert _post(srv, raw, {"Authorization": "Bearer nope"})[0] == 401
        assert _post(srv, raw, {"Authorization": "Bearer tok-123"}, path="/other")[0] == 404
        assert _post(srv, b"not json", {"Authorization": "Bearer tok-123"})[0] == 400
        assert calls == []
        code, j = _post(srv, raw, {"Authorization": "Bearer tok-123", "Content-Type": "application/json"})
        assert code == 200 and j["ok"] and j["message_id"] == "om_9" and calls[0]["body"] == POOL_REQ["text"]
        tf.write_text("", encoding="utf-8")
        assert _post(srv, raw, {"Authorization": "Bearer "})[0] == 401
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "", "*", "0", "[::]", "server.example"])
def test_pool_notify_serve_refuses_all_interfaces(tmp_path, capsys, monkeypatch, bind):
    # Red if: the receiver may listen on all addresses (exposed beyond the LAN). Fake server: putting the fault back just records, ⛔ never really hangs in serve_forever
    import http.server
    built = []

    class Fake:
        def __init__(self, addr, handler):
            built.append(addr)

        def serve_forever(self):
            pass

        def server_close(self):
            pass

    monkeypatch.setattr(http.server, "ThreadingHTTPServer", Fake)
    tf = tmp_path / "t"
    tf.write_text("x", encoding="utf-8")
    assert DM.cmd_serve(N(bind=bind, port=0, token_file=str(tf))) == 2 and built == []
    assert DM.cmd_serve(N(bind="127.0.0.1", port=0, token_file=str(tf))) == 0 and built == [("127.0.0.1", 0)]


def test_pool_notify_serve_refuses_missing_token(tmp_path, capsys):
    # Red if: the service starts without a token file (every request then 401, the pool only sees "not delivered")
    assert DM.cmd_serve(N(bind="127.0.0.1", port=0, token_file=str(tmp_path / "none"))) == 2


def test_pool_notify_handler_has_read_timeout():
    # Red if: the handler class has no read timeout (slow half-sent requests hold threads forever and normal alerts cannot get in)
    assert 0 < DM.make_handler("/x").timeout <= 30
