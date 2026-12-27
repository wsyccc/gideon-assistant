# -*- coding: utf-8 -*-
"""Pushes / bot replies never send the placeholder card ("not figured out yet / too technical, not posting / ask me
again"). Design decision: always send the organized content instead of withholding it.

Real case: a "home network needs review (17)" technical draft (tests/fixtures/netsec_card_1113.txt) containing
"codex / claude"; the old template put the original into the details line -> failed its own criteria -> the
FALLBACK placeholder was pushed out.
Chinese strings are gate inputs/outputs (Chinese by design).
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

from gideon import plainout as P
from gideon.agents.runner import CHAIN, AgentResult, Attempt

ROOT = Path(__file__).resolve().parents[1]
SVC = ROOT / "services" / "home_network_monitor"
CARD = (ROOT / "tests" / "fixtures" / "netsec_card_1113.txt").read_text(encoding="utf-8")
TITLE = "家庭网络需复核 (17)"
PLACEHOLDER = ("先不贴", "再问我一次", "还没查清楚", "先不下结论")


def _load(name):
    sys.path.insert(0, str(SVC))
    spec = importlib.util.spec_from_file_location(f"_pnf_{name}", SVC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TR = _load("triage")


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.delenv(P.OFF_ENV, raising=False)


def no_placeholder(out: str) -> None:
    assert out != P.FALLBACK and P.problem(out) is None, out
    for bad in PLACEHOLDER:
        assert bad not in out, (bad, out)


def tiered(outs: list[str], landed: list[int] | None = None):
    """Fake tiered rewrite: records the start tier of each call; returns outs in order; landed sets the tier the
    runner landed on (simulating a tier being unavailable and degrading)."""
    seen = []

    def go(prompt, start=0):
        seen.append(start)
        go.tier = landed.pop(0) if landed else start
        return outs.pop(0) if outs else ""
    go.tiered, go.tier, go.tiers, go.seen = True, 0, len(CHAIN), seen
    return go


# ---------------------------------------------------------------- replay of the original technical draft

def test_replay_1113_card_old_template_gave_placeholder_now_real_content():
    # Fails if: template again puts the original (containing codex / claude) into the details line -> fails criteria -> FALLBACK
    assert P.problem(CARD) is not None
    out = P.gate(CARD, title=TITLE, rewrite=lambda _p: "")
    no_placeholder(out)
    assert "家庭网络需复核" in out and "我的电脑" in out and "8900" in out


def test_replay_1113_triage_card_has_device_kind_count_verdict_action():
    # Fails if: the code fallback card lacks device name / event type / count / verdict / whether to act, or gate does not use it
    batch, decisions, names = _replay_batch()
    card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decisions, names)
    assert P.problem(card) is None, card
    for want in ("我的电脑", "设备访问公开高风险网段", "17 条", "定不了", "远端端口 8900", "有空时查一下:"):
        assert want in card, (want, card)
    # The AI's unsupported "uninstall + antivirus" sentence is removed by fix_text -> replaced with a concrete suggestion
    # to check networked apps, not filler
    assert TR.NO_EVIDENCE_FALLBACK in card and "AI 的看法:" in card and "200 个外部" in card
    assert "7c0e3122" not in card and ".json" not in card     # hashes / filenames stay out of the plain card
    out = P.gate(CARD, title=TITLE, rewrite=tiered([]), fallback=card)
    assert out == card


def test_triage_card_real_and_unreviewed():
    batch, decisions, names = _replay_batch()
    decisions[0] = dict(decisions[0], verdict="real")
    card = TR.plain_card(batch, AgentResult(ok=True, backend="codex"), decisions, names)
    assert "其中 1 条判为真风险" in card and "要处理:" in card and P.problem(card) is None
    down = AgentResult(ok=False, attempts=[Attempt("qwen", "unavailable")])
    card2 = TR.plain_card(batch, down, [], names)
    assert "没复核成" in card2 and "我的电脑" in card2 and "17 条" in card2 and P.problem(card2) is None


def test_triage_process_pushes_plain_card_when_rewrites_fail(tmp_path, monkeypatch):
    # Fails if: triage pushes without the gate / without the fallback card (pushing technical text or a placeholder)
    import json
    (tmp_path / "state").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({"bark": {"enabled": True}}))
    (tmp_path / "latest.json").write_text(json.dumps({"checked_utc": "x", "alerts": []}))
    monkeypatch.setattr(TR.monitor, "command", lambda args, timeout=8: (0, "", ""))
    monkeypatch.setattr(P, "default_rewrite", lambda: tiered([]))
    batch, decisions, names = _replay_batch()
    qd = tmp_path / "state" / "triage-queue"
    qd.mkdir()
    (qd / "b1.json").write_text(json.dumps(batch))
    monkeypatch.setattr(TR.devices, "load", lambda *a, **k: {"by_ip": {}, "status": "test"})
    monkeypatch.setattr(TR.devices, "labels", lambda ips, table, run=None: {ip: names.get(ip, ip) for ip in ips})
    by_key = {d["key"]: d for d in decisions}

    def agent(task, chain=None):
        return AgentResult(ok=True, backend="codex", attempts=[Attempt("codex", "ok")],
                           data={"incidents": [dict(by_key[i["key"]]) for i in batch["incidents"]]})
    sent = []
    TR.process(tmp_path, agent=agent, reviewer=lambda t, chain=None: AgentResult(ok=False),
               sender=lambda t, b, lv: sent.append((t, b, lv)) or {"ok": True})
    assert sent, "nothing was pushed"
    title, body, _lv = sent[0]
    no_placeholder(body)
    assert body.startswith("结论:我的电脑「设备访问公开高风险网段」17 条") and "有空时查一下:" in body


def _replay_batch():
    """Rebuild the 17 DROP alerts + verdicts (summary / action verbatim) from the original card."""
    pairs, cur = [], None
    for ln in CARD.splitlines():
        m = re.match(r"^🟡 拿不准.*?设备访问公开高风险网段[::](.*)$", ln)
        if m:
            cur = {"summary": m.group(1), "action": ""}
            pairs.append(cur)
        elif cur is not None and ln.strip().startswith("建议:"):
            cur["action"] = ln.strip().removeprefix("建议:")
    assert len(pairs) == 17
    kind = "outbound_contact_with_spamhaus_drop_network"
    incs = [{"key": f"k{i}", "alert": {"level": "WARNING", "kind": kind,
                                         "details": {"client_ip": "10.0.1.248", "port": 8900}}} for i in range(17)]
    decs = [{"key": f"k{i}", "kind": kind, "verdict": "uncertain", "severity": "medium", "reviewed": "claude", **p}
            for i, p in enumerate(pairs)]
    names = {"10.0.1.248": "我的电脑(10.0.1.248,04:D4:C4:04:A4:7C)"}
    return {"id": "b1", "incidents": incs}, decs, names


# ---------------------------------------------------------------- tiered model escalation

def test_rewrite_escalates_qwen_codex_claude_until_gate_passes():
    # Fails if: a failed rewrite retries the same tier / falls back to the template after only one tier
    good = "结论:我的电脑在批量连一批高风险机房的 8900 端口,AI 判不了。\n发生了什么:一轮约 200 个地址。\n要你做什么:看一下开着什么联网软件"
    rw = tiered(["还是技术稿 codex", "仍然一段话", good])
    assert P.gate(CARD, title=TITLE, rewrite=rw) == good
    assert rw.seen == [0, 1, 2]


def test_rewrite_starts_after_the_tier_that_actually_answered():
    # Qwen unavailable, the runner degraded to Codex itself (non-compliant) -> next attempt starts at agy, not Codex again; agy gives nothing -> last tier
    rw = tiered(["不合格 codex", ""], landed=[1, 2])
    out = P.gate(CARD, title=TITLE, rewrite=rw)
    assert rw.seen == [0, 2, 3]
    no_placeholder(out)


def test_rewrite_prompt_keeps_original_and_previous_problem():
    prompts = []

    def rw(prompt, start=0):
        prompts.append(prompt)
        return "仍不合格"
    rw.tiered, rw.tier, rw.tiers = True, 0, 3
    P.plainify(CARD, rewrite=rw)
    assert len(prompts) == 3 and all("46.173.252.71" in p for p in prompts)       # every tier sees the original
    assert "上一版(不合格" in prompts[1] and "仍不合格" in prompts[1]


def test_default_rewrite_runs_runner_from_given_tier(monkeypatch):
    # Fails if: default_rewrite passes no chain / does not record the landed tier (tiering degrades to always starting at Qwen)
    calls = []

    def fake_run(task, chain=CHAIN):
        calls.append(tuple(chain))
        return AgentResult(ok=True, backend=chain[0], text="x", attempts=[Attempt(chain[0], "ok")])
    import gideon.agents.runner as R
    monkeypatch.setattr(R, "run_agent", fake_run)
    go = P.default_rewrite()
    assert go.tiered and go.tiers == len(CHAIN) + 1     # cap: one extra tier in front of the chain when there is gifted credit
    go("p", 1)
    assert calls[-1] == CHAIN[1:] and go.tier == 1
    monkeypatch.setattr(R, "run_agent", lambda task, chain=CHAIN: AgentResult(ok=False))
    assert go("p", 2) == "" and go.tier == len(CHAIN)


# ---------------------------------------------------------------- template never returns FALLBACK

@pytest.mark.parametrize("title,body,family", [
    ("", "", False),
    ("", "Qwen 审稿 codex unconverged", False),
    ("家庭网络需复核 (17)", CARD, False),
    ("Klasso", "结论:不是问题,老师发了照片\n发生了什么:照片里 Mia 在画画 ~/x/y.py\n要你做什么:不用你做", True),
    ("x" * 200, "0123456789abcdefg " * 30, False),
    ("跑完了", "dispatch bl-8c70118e verified:tests/test_lark_cards.py::test_row_tag_b 绿,Qwen 审稿通过 run_dispatch()", False),
])
def test_template_never_returns_fallback(title, body, family):
    # Fails if: template returns the FALLBACK placeholder (or something failing the criteria) for any input
    out = P.template(title, body, family=family)
    assert out != P.FALLBACK and P.problem(out, family=family) is None, out
    assert "先不贴" not in out and "再问我一次" not in out


def test_template_keeps_sections_of_a_three_part_reply():
    # Bot replies are often three-section with jargon in one section: the fallback keeps their own conclusion / to-do
    body = "结论:248 是我的电脑,在测 VPN 节点\n发生了什么:见 latest.json 一轮 208 条\n要你做什么:打开资源监视器看 8900 端口"
    out = P.template("", body)
    assert "结论:248 是我的电脑,在测 VPN 节点" in out and "打开资源监视器" in out and "latest.json" not in out.split("细节")[0]


def test_bad_fallback_is_ignored_for_generic_template():
    out = P.template(TITLE, CARD, fallback="结论:x\n发生了什么:见 a/b.py")
    no_placeholder(out)


# ---------------------------------------------------------------- review round 1

def test_template_keeps_unlabeled_imperative_action():
    # Fails if: the original only says "请立即重启设备" ("restart the device now"; no "建议:" "suggestion:" label) -> fallback says "nothing to do" and a needed step is missed
    out = P.template("路由器告警", "router_x 报 kernel_oops,请立即重启设备,不然会断网 codex")
    assert "重启设备" in out.split("细节")[0] and "不用你做" not in out and P.problem(out) is None


def test_triage_card_keeps_all_groups_and_distinct_actions():
    # Fails if: more than 3 groups shows only the first three, or several suggestions keep only the longest
    # (the batch is dequeued after pushing, so dropped items are never seen)
    kind = "outbound_contact_with_spamhaus_drop_network"
    incs, decs, names = [], [], {}
    for i in range(5):
        ip = f"10.0.1.{10 + i}"
        names[ip] = f"设备{i}({ip})"
        incs.append({"key": f"k{i}", "alert": {"kind": kind, "details": {"client_ip": ip, "port": 8900 + i}}})
        decs.append({"key": f"k{i}", "kind": kind, "verdict": "uncertain", "summary": "s", "action": f"处理办法{i}关掉对应软件"})
    card = TR.plain_card({"incidents": incs}, AgentResult(ok=True, backend="codex"), decs, names)
    assert P.problem(card) is None, card
    for i in range(5):
        assert f"设备{i}" in card and f"处理办法{i}" in card, (i, card)


def test_unreviewed_card_makes_no_false_promise():
    # Fails if: a card that could not be reviewed promises "will judge again after recovery" (it is dequeued after pushing)
    batch, _d, names = _replay_batch()
    card = TR.plain_card(batch, AgentResult(ok=False), [], names)
    assert "再判" not in card and "没复核成" in card


# ---------------------------------------------------------------- review round 2

def test_long_names_and_actions_not_truncated():
    # Fails if: groups / suggestions are truncated (second half of long device names / suggestions lost)
    kind = "outbound_contact_with_spamhaus_drop_network"
    incs, decs, names = [], [], {}
    for i in range(8):
        ip = f"10.0.1.{20 + i}"
        names[ip] = f"{'很长的设备名字' * 4}{i}号({ip})"
        incs.append({"key": f"k{i}", "alert": {"kind": kind, "details": {"client_ip": ip, "port": 9000}}})
        decs.append({"key": f"k{i}", "kind": kind, "verdict": "uncertain", "summary": "s",
                     "action": "先" + "仔细看一下这台设备的联网软件" * 5 + f"最后关掉第{i}个"})
    card = TR.plain_card({"incidents": incs}, AgentResult(ok=True, backend="codex"), decs, names)
    assert P.problem(card) is None
    for i in range(8):
        assert f"{i}号" in card and f"最后关掉第{i}个" in card, i


def test_imperative_late_in_long_sentence_kept():
    body = "这台机器从昨天开始" + "反复出现同样的现象" * 15 + ",请立即在路由器上把它断网"
    out = P.template("告警", body)
    assert "把它断网" in out.split("细节")[0] and P.problem(out) is None
