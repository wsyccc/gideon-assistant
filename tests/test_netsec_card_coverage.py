# -*- coding: utf-8 -*-
"""Sweep push body = code-built plain card, never rewritten by a model; code checks every device x event kind + every piece of advice is named.

Previously `plainout.gate` had a model rewrite the body before pushing, checking only the three-part format, not whether alerts
survived, and truncating bodies over 3000 chars first; dropped devices / events were pushed anyway and lost once the batch left the
queue. Card strings asserted here are Chinese by design (owner-facing).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from gideon import plainout as P
from gideon.agents.runner import AgentResult, Attempt

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_ncc_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TR = _load("triage")
KINDS = ("outbound_contact_with_spamhaus_drop_network", "router_incomplete_tcp_scan_pattern",
         "new_non_loopback_listener")


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.delenv(P.OFF_ENV, raising=False)


def _batch(n_dev=6, long=True):
    """Several devices x several event kinds, with very long summaries (raw technical draft > 3000 chars)."""
    incs, decs, names = [], [], {}
    k = 0
    for i in range(n_dev):
        ip = f"10.0.1.{30 + i}"
        names[ip] = f"{'MacBook_Pro' if i == 0 else '客厅电视'}{i}号({ip},AA:BB:CC:00:00:0{i})"
        for kind in KINDS[: 1 + i % 3]:
            key = f"k{k}"
            k += 1
            incs.append({"key": key, "alert": {"level": "WARNING", "kind": kind,
                                               "details": {"client_ip": ip, "port": 8900 + k}}})
            decs.append({"key": key, "kind": kind, "verdict": "real" if i == 1 else "uncertain",
                         "severity": "medium", "summary": ("这台设备在连一批机房地址," * (40 if long else 1)),
                         "action": f"看看第{i}台开着什么联网软件"})
    return {"id": "b1", "incidents": incs}, decs, names


def _covered(card, batch, decs, names, ok=True):
    res = AgentResult(ok=ok, backend="codex")
    return TR.coverage_gaps(card, batch, res, decs if ok else [], names)


def test_plain_card_names_every_device_kind_and_action():
    # Fails when: merging / truncation drops a device, event kind or piece of advice; or the card fails the plain-language check itself
    # (owner_push's exit gate would hand it to a model to rewrite)
    batch, decs, names = _batch()
    card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decs, names)
    assert P.problem(card) is None, card
    assert _covered(card, batch, decs, names) == []
    assert "MacBook Pro0号" in card, card       # underscore name kept with spaces, not stripped entirely by the cleaner
    down = TR.plain_card(batch, AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable")]), [], names)
    assert P.problem(down) is None and _covered(down, batch, decs, names, ok=False) == []


def test_coverage_gaps_catches_dropped_device_and_action():
    # Fails when: the check only looks at format -- a valid three-part card missing devices / advice counts as full coverage
    batch, decs, names = _batch(n_dev=3)
    lossy = "结论:有几台设备外连异常。\n发生了什么:客厅电视1号在连机房。\n要你做什么:看看第1台开着什么联网软件"
    assert P.problem(lossy) is None
    gaps = _covered(lossy, batch, decs, names)
    assert any("MacBook" in g for g in gaps) and any(g.startswith("建议:") for g in gaps), gaps


def _process(tmp_path, monkeypatch, batch, decs, names):
    (tmp_path / "state").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"bark": {"enabled": True}}))
    (tmp_path / "latest.json").write_text(json.dumps({"checked_utc": "x", "alerts": []}))
    monkeypatch.setattr(TR.monitor, "command", lambda args, timeout=8: (0, "", ""))
    qd = tmp_path / "state" / "triage-queue"
    qd.mkdir()
    (qd / "b1.json").write_text(json.dumps(batch))
    monkeypatch.setattr(TR.devices, "load", lambda *a, **k: {"by_ip": {}, "status": "test"})
    monkeypatch.setattr(TR.devices, "labels", lambda ips, table, run=None: {ip: names.get(ip, ip) for ip in ips})
    by_key = {d["key"]: d for d in decs}

    def agent(task, chain=None):
        return AgentResult(ok=True, backend="codex", attempts=[Attempt("codex", "ok")],
                           data={"incidents": [dict(by_key[i["key"]]) for i in batch["incidents"]]})
    sent = []
    TR.process(tmp_path, agent=agent, reviewer=lambda t, chain=None: AgentResult(ok=False),
               sender=lambda t, b, lv: sent.append((t, b, lv)) or {"ok": True})
    return sent


def test_process_pushes_deterministic_card_without_model_rewrite(tmp_path, monkeypatch):
    # Fails when: a model rewrites the body before pushing again (the fake returns a valid card naming one device) -> pushed body loses devices / events / advice
    batch, decs, names = _batch()
    calls = []

    def lossy(prompt, start=0):
        calls.append(len(prompt))
        lossy.tier = start
        return "结论:有设备外连异常。\n发生了什么:客厅电视1号在连机房。\n要你做什么:看一下"
    lossy.tiered, lossy.tier, lossy.tiers = True, 0, 3
    monkeypatch.setattr(P, "default_rewrite", lambda: lossy)
    sent = _process(tmp_path, monkeypatch, batch, decs, names)
    assert sent and calls == [], calls
    body = sent[0][1]
    assert P.problem(body) is None, body
    assert TR.coverage_gaps(body, batch, AgentResult(ok=True, backend="codex"), decs, names) == [], body
    # the pushed body also passes owner_push's exit gate unchanged (no rewrite)
    assert P.gate(body, title=sent[0][0], rewrite=lossy) == body and calls == []
    assert not (tmp_path / "state" / "triage-queue" / "b1.json").exists()


# ---------------------------------------------------------------- per-group detail

def _two(names, verdicts=("real", "uncertain"), kinds=(KINDS[0], KINDS[1])):
    incs, decs = [], []
    for i, ip in enumerate(names):
        incs.append({"key": f"k{i}", "alert": {"kind": kinds[i], "details": {"client_ip": ip, "port": 9000 + i}}})
        decs.append({"key": f"k{i}", "kind": kinds[i], "verdict": verdicts[i],
                     "summary": f"第{i}台的调查结论:它在连一批机房地址,像是测速软件在测节点,和平时的样子不一样",
                     "action": f"关掉第{i}台上的测速软件"})
    return {"incidents": incs}, decs


def test_mixed_verdicts_named_per_device_with_own_conclusion_and_action():
    # Fails when: only a batch-wide real-risk count + one AI view, advice not tied to devices -> cannot tell which device is risky, the other conclusion is lost
    names = {"10.0.1.40": "书房电脑(10.0.1.40)", "10.0.1.41": "客厅电视(10.0.1.41)"}
    batch, decs = _two(names)
    card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decs, names)
    assert P.problem(card) is None, card
    assert "书房电脑设备访问公开高风险网段 1 条(远端端口 9000),全部判为真风险" in card, card
    assert "客厅电视设备出现多端口/多目标握手试探 1 条(远端端口 9001),拿不准" in card, card
    assert "第0台的调查结论" in card and "第1台的调查结论" in card, card
    assert "〔书房电脑设备访问公开高风险网段〕关掉第0台" in card and "〔客厅电视设备出现多端口/多目标握手试探〕关掉第1台" in card, card


def test_names_colliding_after_cleanup_stay_distinct():
    # Fails when: Foo_Bar and Foo Bar collide after cleaning and merge into one group, and the coverage check misses the lost device
    names = {"10.0.1.50": "Foo_Bar(10.0.1.50)", "10.0.1.51": "Foo Bar(10.0.1.51)"}
    batch, decs = _two(names, verdicts=("uncertain", "uncertain"), kinds=(KINDS[0], KINDS[0]))
    card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decs, names)
    assert P.problem(card) is None, card
    assert "Foo Bar 10.0.1.50" in card and "Foo Bar 10.0.1.51" in card, card
    assert TR.coverage_gaps(card, batch, AgentResult(ok=True, backend="codex"), decs, names) == []   # check and card use the same names
    one = card.replace("Foo Bar 10.0.1.51", "")
    assert TR.coverage_gaps(one, batch, AgentResult(ok=True, backend="codex"), decs, names)


def test_names_colliding_again_after_ip_suffix_stay_distinct():
    # Fails when: only one round after appending IPs -- a third device literally named "Foo 10.0.1.50" collides again and two merge
    names = {"10.0.1.50": "Foo(10.0.1.50)", "10.0.1.51": "Foo(10.0.1.51)",
             "10.0.1.52": "Foo 10.0.1.50(10.0.1.52)"}
    u = TR._unique_names(names)
    shorts = [TR._short_name({"details": {"client_ip": ip}}, u, "10.0.1.0/24") for ip in names]
    assert len(set(shorts)) == 3, shorts


# ---- The plain card passes plainout.problem for any input (otherwise owner_push falls back to a generic template that truncates body / advice) ----

def _one(name: str, kind=KINDS[0], summary="这台设备在连一批机房地址。", action="看看开着什么联网软件",
         verdict="uncertain"):
    incs = [{"key": "k0", "alert": {"level": "WARNING", "kind": kind,
                                     "details": {"client_ip": "10.0.1.60", "port": 9000}}}]
    decs = [{"key": "k0", "kind": kind, "verdict": verdict, "severity": "medium",
             "summary": summary, "action": action}]
    return {"id": "b9", "incidents": incs}, decs, {"10.0.1.60": f"{name}(10.0.1.60)"}


@pytest.mark.parametrize("ok", [True, False])
@pytest.mark.parametrize("verdict", ["real", "uncertain"])
def test_head_capped_at_80_for_every_name_length(ok, verdict):
    # Fails when: the conclusion is shortened only at 84 chars for the whole line (the rule is 80 for the content) -> 81-84 char content fails
    for ln in range(1, 90):
        batch, decs, names = _one("客" * ln, verdict=verdict)
        res = AgentResult(ok=True, backend="codex") if ok else AgentResult(ok=False, attempts=[Attempt("qwen", "x")])
        card = TR.plain_card(batch, res, decs if ok else [], names)
        secs, _ = P.split(card)
        assert len(secs["结论"]) <= 80, (ln, card)
        assert P.problem(card) is None, (ln, card)
        assert _covered(card, batch, decs, names, ok=ok) == [], (ln, card)


def test_head_boundary_80_kept_81_shortened():
    # Fails when: an exactly-80-char conclusion is needlessly shortened (device name lost), or an 81-char one is not
    seen = set()
    for ln in range(1, 90):
        h = TR._head_text("客" * ln, "设备访问公开高风险网段", 1, "复查后仍定不了,不是已确认入侵")
        full = f"{'客' * ln}「设备访问公开高风险网段」1 条,复查后仍定不了,不是已确认入侵。"
        if len(full) <= 80:
            assert h == full
            seen.add("kept")
        else:
            assert len(h) <= 80 and h.endswith("。"), h
            seen.add("cut")
    assert any(len(f"{'客' * n}「设备访问公开高风险网段」1 条,复查后仍定不了,不是已确认入侵。") == 80
               for n in range(1, 90)) and seen == {"kept", "cut"}


def test_truncation_never_creates_technical_tokens():
    # Fails when: truncation (name to 20 chars, AI view to 110) produces a hex string and is not cleaned again -> the card fails the check
    hexname = "家" * 12 + "cafe1234beefz"                       # not a hash in full (trailing z); truncated to 20 chars it becomes "cafe1234"
    summ = "可能" + "这台设备在连机房地址" * 10 + "abcdef1234xyz 继续说明"   # cut at char 110 yields abcdef1234
    for name, summary in ((hexname + "客" * 70, "这台设备在连一批机房地址。"), ("书房电脑", summ),
                          ("Foo_Bar_baz", "看到 svc_stale 在 /home/x/y 和 a1b2c3d4e5 上。")):
        batch, decs, names = _one(name, summary=summary, action="关掉 net_agent 再看 deadbeef99")
        card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decs, names)
        assert P.problem(card) is None, card


def test_unknown_kind_with_code_label_still_plain(monkeypatch):
    # Fails when: an event label that is an underscore code (new alert kind without a Chinese label yet) goes straight into the body
    monkeypatch.setitem(TR.bark_notify.LABELS, "brand_new_kind", "brand_new_kind 异常")
    batch, decs, names = _one("Mac_Book", kind="brand_new_kind")
    card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decs, names)
    assert P.problem(card) is None, card
    assert TR.coverage_gaps(card, batch, AgentResult(ok=True, backend="codex"), decs, names) == []


def test_concatenation_never_creates_technical_tokens(monkeypatch):
    # Fails when: name and label are each clean but joined form a hex string ("家cafe12" + "3a 端口异常" (port anomaly) = cafe123a) that is not cleaned at the end
    monkeypatch.setitem(TR.bark_notify.LABELS, "k_hex", "3a 端口异常")
    names = {"10.0.1.40": "家cafe12(10.0.1.40)", "10.0.1.41": "客厅电视(10.0.1.41)"}
    batch, decs = _two(names, kinds=("k_hex", KINDS[0]))
    for ok in (True, False):
        res = AgentResult(ok=True, backend="codex") if ok else AgentResult(ok=False, attempts=[Attempt("qwen", "x")])
        card = TR.plain_card(batch, res, decs if ok else [], names)
        assert P.problem(card) is None, card


def test_name_label_boundary_keeps_device_attribution(monkeypatch):
    # Fails when: name + label joined directly ("bin/" + "server 异常" (anomaly) = a path) get stripped by the final clean -> that group's verdict / advice loses its device
    monkeypatch.setitem(TR.bark_notify.LABELS, "k_srv", "server 异常")
    monkeypatch.setitem(TR.bark_notify.LABELS, "k_hex", "3a 端口异常")
    for name, kind in (("bin/", "k_srv"), ("家cafe12", "k_hex")):
        names = {"10.0.1.40": f"{name}(10.0.1.40)", "10.0.1.41": "客厅电视(10.0.1.41)"}
        batch, decs = _two(names, kinds=(kind, KINDS[0]))
        res = AgentResult(ok=True, backend="codex")
        card = TR.plain_card(batch, res, decs, names)
        assert P.problem(card) is None, card
        assert TR.coverage_gaps(card, batch, res, decs, names) == [], card
        assert f"〔{name} {TR.bark_notify.LABELS[kind]}〕关掉第0台" in card, card
