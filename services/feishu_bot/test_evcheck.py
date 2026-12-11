# -*- coding: utf-8 -*-
"""Code verification of system-bot investigation evidence: each item needs file + verbatim quote / screenshot path /
capability-result quote and must verify in code; invented, paraphrased, out-of-root or denied items do not count, and an
auto-fix additionally needs at least one file / screenshot evidence item.

Sample log lines and screenshot descriptions are Chinese because the monitored apps and logs are Chinese."""
from __future__ import annotations

import json
import os
from pathlib import Path
from gideon.agents.base import AgentTask

from feishu_bot import evcheck as EC
from feishu_bot import sysagent as SA
from feishu_bot.test_sysagent import GOOD, caps_reg
from gideon.agents.base import AgentResult


def _tree(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "run.log").write_text("07:31 第 3 步 点击分享海报 → 进入网页页\n07:32 第 4 步 返回首页\n", encoding="utf-8")
    (root / "shot.png").write_bytes(b"\x89PNG")
    (root / "ev.jsonl").write_text('{"msg": "\\u5927\\u91cf UDP 8900 \\u53d1\\u5305"}\n', encoding="utf-8")
    out = tmp_path / "outside"
    out.mkdir()
    (out / "o.log").write_text("第 3 步 点击分享海报 → 进入网页页\n", encoding="utf-8")
    return root, out


def test_fabricated_or_unverifiable_evidence_is_not_evidence(tmp_path):
    # Previously any non-empty string passed. Removing verbatim match / root check / min length / deny -> red
    root, out = _tree(tmp_path)
    (root / "secret.log").write_text("第 3 步 点击分享海报 → 进入网页页\n", encoding="utf-8")
    os.symlink(out / "o.log", root / "link.log")
    c = EC.Checker((str(root),), deny=(str(root / "secret.log"), str(root / "link.log")))
    bad = [
        "打卡日志第 3 步:点击分享海报后进入网页页",                                     # bare sentence
        {"file": str(root / "run.log"), "quote": "第 3 步 点击分享海报后弹出广告"},       # invented quote
        {"file": str(root / "run.log"), "quote": "第 3 步"},                              # too short
        {"file": str(root / "run.log"), "saw": "第 3 步出错"},                             # no quote
        {"file": str(out / "o.log"), "quote": "第 3 步 点击分享海报 → 进入网页页"},        # outside readable roots
        {"file": str(root / ".." / "outside" / "o.log"), "quote": "第 3 步 点击分享海报 → 进入网页页"},   # escapes via ..
        {"file": str(root / "link.log"), "quote": "第 3 步 点击分享海报 → 进入网页页"},    # symlink (denied)
        {"file": str(root / "secret.log"), "quote": "第 3 步 点击分享海报 → 进入网页页"},  # denied
        {"file": str(root / "nope.png"), "saw": "广告弹窗"},                              # screenshot missing
        {"read": "web.search", "quote": "ExpressVPN 服务器托管在 M247"},                   # capability never run
        {"saw": "日志里写着失败"},                                                         # no source
    ]
    for e in bad:
        assert c.check([e])[0] == [], e
    ok, files, why = c.check(bad)
    assert ok == [] and files == 0 and len(why) == len(bad) and any("quote not found" in w for w in why)


def test_real_quotes_screenshots_and_read_results_verify(tmp_path, monkeypatch):
    # Real quotes (whitespace diffs / quoted / JSON-escaped / relative path / across chunks), real screenshots and real result quotes all count. Too strict -> red
    root, _ = _tree(tmp_path)
    hit = '{"results": [{"title": "ExpressVPN 服务器托管在 M247"}]}'
    c = EC.Checker((str(root),), reads=[("web.search", hit)])
    good = [
        {"file": str(root / "run.log"), "quote": "「第 3 步  点击分享海报 → 进入网页页」", "saw": "点了分享进了网页"},
        {"file": "run.log", "quote": "第 4 步 返回首页"},
        {"file": str(root / "ev.jsonl"), "quote": "大量 UDP 8900 发包"},
        {"file": str(root / "shot.png"), "saw": "广告弹窗"},
        {"read": "web.search", "quote": "ExpressVPN 服务器托管在 M247", "saw": "托管商吻合"},
    ]
    ok, files, why = c.check(good)
    assert len(ok) == 5 and files == 3 and why == []          # screenshot is display evidence, but no registered evidence path -> not fix evidence
    assert ok[0] == f"{root / 'run.log'}「第 3 步 点击分享海报 → 进入网页页」:点了分享进了网页"     # display carries the verified quote, not just the model's saw
    monkeypatch.setattr(EC, "_CHUNK", 7)          # quote spans chunks
    assert EC.file_has(root / "run.log", "第 3 步 点击分享海报 → 进入网页页")


def test_parse_keeps_only_verified_and_fix_needs_file_evidence(tmp_path):
    # One real, one fake -> keep the real one; fix backed only by search results (incl. MANUAL_RE downgrade) -> rejected; no checker -> nothing counts. Red: parse skips verification / fix ignores file evidence
    root, _ = _tree(tmp_path)
    c = EC.Checker((str(root),), reads=[("web.search", '{"title": "ExpressVPN 服务器托管在 M247"}')])
    real = {"file": str(root / "run.log"), "quote": "第 3 步 点击分享海报 → 进入网页页", "saw": "进了网页"}
    fake = {"file": str(root / "run.log"), "quote": "第 3 步 广告弹窗盖住分享按钮", "saw": "编的"}
    a = SA.parse(dict(GOOD, evidence=[real, fake]), "codex", check=c)
    assert a and len(a.evidence) == 1 and a.evidence[0].endswith("「第 3 步 点击分享海报 → 进入网页页」:进了网页")
    why = SA.problems(dict(GOOD, evidence=[fake]), check=c)
    assert why and "quote not found" in why[0]
    assert SA.parse(GOOD) is None and SA.problems(GOOD)                    # no verification context = no verifiable evidence
    search_only = [{"read": "web.search", "quote": "ExpressVPN 服务器托管在 M247"}]
    assert SA.parse(dict(GOOD, evidence=search_only), check=c)            # no fix: search results suffice
    assert SA.parse(dict(GOOD, evidence=search_only, action="fix", fix_note="改"), check=c) is None
    assert SA.parse(dict(GOOD, evidence=search_only, todo_for_alex="你手动重启一下"), check=c) is None
    f = SA.parse(dict(GOOD, evidence=[real], action="fix", fix_note="改"), check=c)
    assert f and f.action == "fix" and "已核证据" in f.fix_note and "第 3 步 点击分享海报 → 进入网页页" in f.fix_note


def test_investigate_rejects_fabricated_quote_and_verifies_read_results(tmp_path):
    # Codex invents a quote (fix) -> rejected, escalated to Claude with the failure named; Claude cites a real result quote + real file -> accepted.
    # investigate without checker / results not fed into checker -> red
    root, _ = _tree(tmp_path)
    prompts = []
    real = {"file": str(root / "run.log"), "quote": "第 3 步 点击分享海报 → 进入网页页"}

    def run(task, chain=None):
        prompts.append(task.prompt)
        if chain[0] == "codex":
            return AgentResult(ok=True, backend="codex", data=dict(GOOD, action="fix", fix_note="改", evidence=[
                {"file": str(root / "run.log"), "quote": "第 3 步 广告弹窗盖住分享按钮"}]))
        if "系统已代跑" not in task.prompt:
            return AgentResult(ok=True, backend="claude", data=dict(GOOD, reads=[{"cap": "hosts.reachability", "params": {}}]))
        return AgentResult(ok=True, backend="claude", data=dict(GOOD, action="fix", fix_note="改", evidence=[
            real, {"read": "hosts.reachability", "quote": "rusty 在线 延迟 3ms"}, {"read": "hosts.reachability", "quote": "rusty 离线超过一小时"}]))
    a = SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(root),), run=run,
                       read_fn=lambda c, p: {"text": "rusty 在线 延迟 3ms"})
    assert a and a.backend == "claude" and a.action == "fix" and len(a.evidence) == 2
    assert "quote not found" in prompts[1]


def test_investigate_does_not_accept_quotes_from_denied_secret_files(tmp_path):
    # A file whose content looks secret is denied (agent cannot read it) -> its quotes are not evidence. Checker without deny list -> red
    root, _ = _tree(tmp_path)
    (root / "creds-dump.log").write_text("第 3 步 点击分享海报 → 进入网页页 token sk-" "abcdefghijklmnopqrstuvwx\n", encoding="utf-8")
    ev = [{"file": str(root / "creds-dump.log"), "quote": "第 3 步 点击分享海报 → 进入网页页"}]
    a = SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(root),),
                       run=lambda task, chain=None: AgentResult(ok=True, backend=chain[0], data=dict(GOOD, evidence=ev)))
    assert a is None


def test_denied_symlink_does_not_deny_its_legit_target(tmp_path):
    # Regression: a denied symlink in a staging dir pointed back at the check-in log; following it denied the real log too.
    # deny follows the final link -> red; citing via the link path must still be blocked
    root, _ = _tree(tmp_path)
    other = tmp_path / "stage"
    other.mkdir()
    os.symlink(root / "run.log", other / "run.log")
    c = EC.Checker((str(root), str(other)), deny=(str(other / "run.log"),))
    q = "第 3 步 点击分享海报 → 进入网页页"
    assert c.check([{"file": str(root / "run.log"), "quote": q}])[0]
    assert not c.check([{"file": str(other / "run.log"), "quote": q}])[0]


def test_read_evidence_only_from_that_caps_successful_result_and_bad_paths_dont_crash(tmp_path):
    # Quote only in request params / error / another capability's result -> rejected; NUL byte / symlink loop -> rejected, never raises.
    # sink records the whole blob (params / errors) or ignores capability name -> red; catching only OSError -> red
    root, _ = _tree(tmp_path)
    reads = []
    def rf(cap, params):
        if cap == "nas.health":
            raise RuntimeError("群晖连不上 超时 30 秒")
        if cap == "ha.entity_state":
            return {"status": "failed", "error": "HA 实体不存在 sensor.x"}
        return {"text": "rusty 在线 延迟 3ms"}
    SA._with_reads(AgentTask(name="t", prompt="x\n查完只输出"), "x\n查完只输出",
                   [("hosts.reachability", {"host": "查一下 ubuntu4 是否在线"}), ("nas.health", {}), ("ha.entity_state", {})], rf, reads)
    c = EC.Checker((str(root),), reads=reads)
    assert c.check([{"read": "hosts.reachability", "quote": "rusty 在线 延迟 3ms"}])[0]
    for e in ({"read": "hosts.reachability", "quote": "查一下 ubuntu4 是否在线"},        # request params
              {"read": "nas.health", "quote": "群晖连不上 超时 30 秒"},                  # error
              {"read": "ha.entity_state", "quote": "HA 实体不存在 sensor.x"},            # failure receipt
              {"read": "web.search", "quote": "rusty 在线 延迟 3ms"}):                   # impersonates another capability
        assert not c.check([e])[0], e
    os.symlink(root / "loop", root / "loop")
    ok, _, why = c.check([{"file": str(root / "a\x00b.log"), "quote": "第 3 步 点击分享海报"},
                          {"file": str(root / "loop" / "x.log"), "quote": "第 3 步 点击分享海报"}])
    assert ok == [] and len(why) == 2


def test_fix_note_carries_file_quote_even_after_many_read_items(tmp_path):
    # Fix approval relies on file evidence but fix_note keeps only the first 6 items; file evidence must be ordered first -> otherwise red
    root, _ = _tree(tmp_path)
    c = EC.Checker((str(root),), reads=[("web.search", " ".join(f"结果第{i}条 ExpressVPN 节点" for i in range(8)))])
    ev = [{"read": "web.search", "quote": f"结果第{i}条 ExpressVPN 节点"} for i in range(7)]
    ev.append({"file": str(root / "run.log"), "quote": "第 4 步 返回首页"})
    a = SA.parse(dict(GOOD, evidence=ev, action="fix", fix_note="改"), check=c)
    assert a and "第 4 步 返回首页" in a.fix_note and a.evidence[0].startswith(str(root / "run.log"))


def test_previous_tier_read_results_are_not_evidence_for_next_tier(tmp_path):
    # Results run for the Codex tier are not in Claude's rebuilt prompt -> Claude citing them does not count. Not clearing reads on escalation -> red
    root, _ = _tree(tmp_path)
    prompts = []
    rfile = {"file": str(root / "run.log"), "quote": "第 4 步 返回首页"}

    def run(task, chain=None):
        prompts.append(task.prompt)
        if chain[0] == "codex" and "系统已代跑" not in task.prompt:
            return AgentResult(ok=True, backend="codex", data=dict(GOOD, reads=[{"cap": "hosts.reachability", "params": {}}]))
        if chain[0] == "codex":
            return AgentResult(ok=True, backend="codex", data=dict(GOOD, conclusion=""))      # rejected -> escalate to Claude
        return AgentResult(ok=True, backend="claude", data=dict(GOOD, action="fix", fix_note="改", evidence=[
            rfile, {"read": "hosts.reachability", "quote": "rusty 在线 延迟 3ms"}]))
    a = SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(root),), run=run,
                       read_fn=lambda c, p: {"text": "rusty 在线 延迟 3ms"})
    assert a and a.backend == "claude" and "系统已代跑" not in prompts[-1]
    assert len(a.evidence) == 1 and "rusty" not in a.fix_note


def test_truncated_result_only_counts_visible_part(monkeypatch):
    # After truncation, a quote only in the invisible tail -> rejected; same text in another capability's params cannot impersonate.
    # searching the whole blob / ignoring the cut position -> red
    monkeypatch.setattr(SA, "READS_MAX", 200)
    reads = []
    res = {"a": "开头看得到的一句话", "b": "x" * 60 + "尾巴看不到的一句话"}
    SA._with_reads(AgentTask(name="t", prompt="x\n查完只输出"), "x\n查完只输出",
                   [("nas.health", {"q": "尾巴看不到的一句话"}), ("web.search", {})],
                   lambda c, p: res if c == "web.search" else {"text": "开头看得到的一句话 在 nas 结果里"}, reads)
    c = EC.Checker((), reads=reads)
    assert [r[0] for r in reads] == ["nas.health", "web.search"]
    assert c.check([{"read": "web.search", "quote": "开头看得到的一句话"}])[0]
    assert not c.check([{"read": "web.search", "quote": "尾巴看不到的一句话"}])[0]
    assert c.check([{"read": "nas.health", "quote": "开头看得到的一句话 在 nas"}])[0]
    assert SA._seen_results([{"cap": "a", "params": {}, "result": {"k": "v"}}], "[]") == []   # position mismatch = rejected


def test_single_check_feeds_answer_and_whitespace_across_chunks(tmp_path, monkeypatch):
    # (1) parse decides then verifies again; if the file changes in between, fix has no evidence (verifying twice -> red);
    # (2) keeping the chunk tail by raw length drops the first half across long whitespace (keep-then-fold -> red)
    root, _ = _tree(tmp_path)
    calls = []

    class Flaky(EC.Checker):
        def check(self, items):
            calls.append(1)
            return super().check(items) if len(calls) == 1 else ([], 0, ["变了"])
    a = SA.parse(dict(GOOD, evidence=[{"file": str(root / "run.log"), "quote": "第 4 步 返回首页"}], action="fix", fix_note="改"),
                 check=Flaky((str(root),)))
    assert a and a.action == "fix" and a.evidence and len(calls) == 1
    calls.clear()                        # same for investigate: reuse the exit gate's verification, never verify again in parse
    monkeypatch.setattr(SA, "Checker", Flaky)
    a = SA.investigate(None, "c", "t", "为啥", reg=caps_reg(), root_dirs=(str(root),),
                       run=lambda task, chain=None: AgentResult(ok=True, backend="codex", data=dict(
                           GOOD, evidence=[{"file": str(root / "run.log"), "quote": "第 4 步 返回首页"}], action="fix", fix_note="改")))
    assert a and a.action == "fix" and a.evidence and len(calls) == 1
    (root / "ws.log").write_text("前半句话在这里" + " " * 300 + "后半句也在这里\n", encoding="utf-8")
    monkeypatch.setattr(EC, "_CHUNK", 64)
    assert EC.file_has(root / "ws.log", "前半句话在这里 后半句也在这里")


def test_read_quote_must_be_a_result_value_not_keys_or_structure():
    # Empty search {"results": []} must not verify quote="results" / key+value. Matching against the whole JSON text -> red
    reads = []
    SA._with_reads(AgentTask(name="t", prompt="x\n查完只输出"), "x\n查完只输出",
                   [("web.search", {}), ("hosts.reachability", {})],
                   lambda c, p: {"results": [], "query_used": "x"} if c == "web.search" else {"host": "rusty", "status_text": "在线 延迟 3ms"}, reads)
    c = EC.Checker((), reads=reads)
    for q in ('"results": []', "results", "status_text", '"host": "rusty"', "rusty 在线 延迟"):
        assert not c.check([{"read": r, "quote": q} for r in ("web.search", "hosts.reachability")])[0], q
    assert c.check([{"read": "hosts.reachability", "quote": "在线 延迟 3ms"}])[0]


def test_seen_values_by_position_numbers_and_truncated_long_string():
    # (1) visible prefix of a truncated long string verifies; (2) numbers / booleans verify as-is; (3) hidden values cannot be impersonated by an earlier same-named key.
    # reverting to "search whole JSON value in the visible part" -> red
    r = {"ok": True, "n": 208, "title": "ExpressVPN 节点", "long": "前半看得到的原句" + "y" * 80 + "后半看不到", "results": "status"}
    raw = '[{"cap": "x", "result": ' + json.dumps(r, ensure_ascii=False) + "}]"
    at = raw.index('{"ok"')
    full = EC.seen_values(r, raw, at, len(raw))
    assert full[:3] == ["true", "208", "ExpressVPN 节点"] and full[-1] == "status"
    cut = raw.index("y" * 10)
    part = EC.seen_values(r, raw, at, cut)
    assert part[-1] == "前半看得到的原句" and "status" not in part
    assert EC.seen_values({"ok": "x"}, raw, at, len(raw)) == []          # layout mismatch = rejected
    c = EC.Checker((), reads=[("x", "\x00".join(part))])
    assert c.check([{"read": "x", "quote": "前半看得到的原句"}])[0]
    assert not c.check([{"read": "x", "quote": "后半看不到 status"}])[0]


def _shots(tmp_path, ts):
    """Evidence dir shots/: one screenshot 10 min before the event, one two days old; plus an unrelated PNG in the readable root."""
    root, _ = _tree(tmp_path)
    shots = root / "shots"
    shots.mkdir()
    for name, mt in (("now.png", ts - 600), ("old.png", ts - 2 * 86400), ("other_task.png", ts - 3 * 3600)):
        (shots / name).write_bytes(b"\x89PNG")
        os.utime(shots / name, (mt, mt))
    os.utime(root / "shot.png", (ts - 600, ts - 600))
    return root, shots


def _sha(*paths):
    """Screenshot hashes recorded at notification time (notify_ctx evidence_sha)."""
    import hashlib
    return {str(p): hashlib.sha256(Path(str(p)).expanduser().read_bytes()).hexdigest() for p in paths}


def test_screenshot_only_does_not_auto_fix_unless_anchored_to_notification(tmp_path):
    # Citing any PNG in the readable roots with invented content must not satisfy auto-fix file evidence.
    # Screenshots only: not a registered evidence path / empty saw / mtime far from push -> no fix; registered, in time, saw set -> fix.
    # Red: screenshot branch returns True (old behavior) / no saw check / no evidence-path check / no time check
    ts = 1794778354.0
    root, shots = _shots(tmp_path, ts)
    ctx = {"ts": int(ts), "evidence_paths": [str(shots / "now.png"), str(shots / "old.png"), str(shots / "other_task.png")]}
    ctx["evidence_sha"] = _sha(*ctx["evidence_paths"])
    c = SA.checker(ctx, (str(root),), ())
    fix = dict(GOOD, action="fix", fix_note="改 phase1 判据")

    def gate(ev, chk=c):
        return SA.problems(dict(fix, evidence=ev), check=chk)

    stray = {"file": str(root / "shot.png"), "saw": "画啦啦广告弹窗盖住首页"}
    assert gate([stray]) and "要修却没有" in gate([stray])[0]                     # readable but not this notification's evidence
    assert SA.parse(dict(GOOD, evidence=[stray]), check=c)                          # no fix: screenshot still counts as display evidence
    assert gate([{"file": str(shots / "now.png"), "saw": ""}])                       # empty saw
    assert gate([{"file": str(shots / "now.png")}])
    assert gate([{"file": str(shots / "old.png"), "saw": "画啦啦广告弹窗"}])         # two-day-old image
    assert gate([{"file": str(shots / "other_task.png"), "saw": "画啦啦广告弹窗"}])  # registered but taken 3 hours earlier
    after = shots / "now.png"
    os.utime(after, (ts + 300, ts + 300))
    assert gate([{"file": str(after), "saw": "画啦啦广告弹窗"}])                     # fixed filename overwritten by a run 5 min after the push
    os.utime(after, (ts - 600, ts - 600))
    anchored = {"file": str(shots / "now.png"), "saw": "画啦啦广告弹窗盖住首页"}
    assert gate([anchored]) == []
    a = SA.parse(dict(fix, evidence=[anchored]), check=c)
    assert a and a.action == "fix"
    late = SA.checker({"ts": int(ts - 3 * 86400), "evidence_paths": [str(shots / "now.png")], "evidence_sha": ctx["evidence_sha"]},
                      (str(root),), ())
    assert gate([anchored], late)                                                   # screenshot days after the event
    strts = SA.checker({"ts": str(int(ts)), "evidence_paths": ctx["evidence_paths"], "evidence_sha": ctx["evidence_sha"]},
                       (str(root),), ())
    assert gate([anchored], strts) == []
    assert gate([{"file": str(shots / "old.png"), "saw": "画啦啦广告弹窗"}], strts)  # numeric-string ts is also time-checked
    dir_only = SA.checker({"ts": int(ts), "evidence_paths": [str(shots)], "evidence_sha": ctx["evidence_sha"]}, (str(root),), ())
    assert gate([anchored], dir_only)       # dir-only registration: shared dir + time window cannot identify the run -> rejected
    real = {"file": str(root / "run.log"), "quote": "第 3 步 点击分享海报 → 进入网页页", "saw": "进了网页"}
    assert gate([stray, real]) == []                                                # one text quote is enough to fix
    assert gate([anchored], SA.checker({}, (str(root),), ()))                      # no registered evidence paths: screenshots never count


def test_anchor_tilde_expanded_and_no_event_time_fails_closed(tmp_path, monkeypatch):
    # anchors with ~ are expanded (notify.toml uses ~ paths); old notifications without / with unparseable ts -> rejected.
    # Red: no ~ expansion / no saw check / passes without ts
    ts = 1794778354.0
    root, shots = _shots(tmp_path, ts)
    monkeypatch.setenv("HOME", str(tmp_path))
    c = EC.Checker((str(root),), anchors=("~/root/shots/now.png",), event_ts=ts, hashes=_sha("~/root/shots/now.png"))
    assert c.one({"file": str(shots / "now.png"), "saw": "画啦啦广告弹窗"})[2]
    assert not c.one({"file": str(shots / "now.png"), "saw": " … "})[2]
    for bad in (None, "", "abc", 0, True):
        chk = SA.checker({"ts": bad, "evidence_paths": [str(shots / "now.png")], "evidence_sha": _sha(shots / "now.png")},
                         (str(root),), ())
        assert not chk.one({"file": str(shots / "now.png"), "saw": "画啦啦广告弹窗"})[2], bad


def test_screenshot_anchor_only_from_notification_itself(tmp_path, monkeypatch):
    # Screenshot registered on the category later, never recorded by the old notification -> rejected. Red: checker uses _evidence (merges current registration)
    ts = 1794778354.0
    root, shots = _shots(tmp_path, ts)
    from gideon import notifycat
    cat = type("C", (), {"evidence_paths": (str(shots / "now.png"),)})()
    monkeypatch.setattr(notifycat, "load", lambda: type("R", (), {"categories": {"checkin.failed": cat}})())
    ctx = {"ts": int(ts), "category": "checkin.failed", "evidence_paths": [str(shots)]}
    assert str(shots / "now.png") in SA._evidence(ctx)
    assert not SA.checker(ctx, (str(root),), ()).one({"file": str(shots / "now.png"), "saw": "画啦啦广告弹窗"})[2]


def test_screenshot_same_second_as_truncated_push_ts_counts(tmp_path):
    # ts truncated to whole seconds; screenshot written earlier in the same second has fractional mtime -> still counts. Red: SHOT_AFTER = 0
    ts = 1794778354
    root, shots = _shots(tmp_path, float(ts))
    os.utime(shots / "now.png", (ts + 0.6, ts + 0.6))
    c = SA.checker({"ts": ts, "evidence_paths": [str(shots / "now.png")], "evidence_sha": _sha(shots / "now.png")},
                   (str(root),), ())
    assert c.one({"file": str(shots / "now.png"), "saw": "画啦啦广告弹窗"})[2]


def test_screenshot_needs_hash_recorded_at_push_and_content_unchanged(tmp_path):
    # Registered file within the time window but no recorded hash / content replaced (overwritten by a later run in the window) -> rejected.
    # Red: anchored ignores hash / passes without a recorded hash
    ts = 1794778354.0
    root, shots = _shots(tmp_path, ts)
    now = str(shots / "now.png")
    ev = {"file": now, "saw": "画啦啦广告弹窗盖住首页"}
    assert not SA.checker({"ts": int(ts), "evidence_paths": [now]}, (str(root),), ()).one(ev)[2]          # no recorded hash
    c = SA.checker({"ts": int(ts), "evidence_paths": [now], "evidence_sha": {now: "0" * 64}}, (str(root),), ())
    assert not c.one(ev)[2]                                                                           # hash mismatch
    assert not SA.checker({"ts": int(ts), "evidence_paths": [now], "evidence_sha": "x"}, (str(root),), ()).one(ev)[2]
    ok = SA.checker({"ts": int(ts), "evidence_paths": [now], "evidence_sha": _sha(now)}, (str(root),), ())
    assert ok.one(ev)[2]
    (shots / "now.png").write_bytes(b"\x89PNG-overwritten")
    os.utime(shots / "now.png", (ts - 60, ts - 60))                                                  # overwritten within the window
    assert not ok.one(ev)[2]


def test_pushed_run_shots_bind_to_this_run_end_to_end(tmp_path, monkeypatch):
    # End to end: a check-in failure push hands over this run's screenshot -> notify_ctx records snapshot + hash ->
    # the investigation accepts only that snapshot; another job's image in the same dir, the original (later overwritten)
    # and a dir-only registration are rejected. Red: any break in the snapshot / hash chain
    import time as _t
    from dataclasses import replace
    from gideon import notifycat, notifyfeishu as NF
    shots = tmp_path / "shots"
    shots.mkdir()
    (shots / "wandou_fail_open.png").write_bytes(b"\x89PNG-wandou")
    (shots / "wukong_fail_x.png").write_bytes(b"\x89PNG-wukong")
    t = notifycat.load()
    t = replace(t, bots={**t.bots, "system": replace(t.bots["system"], alex_open_id="ou_w", group_chat_id="")})
    cat = replace(t.categories["checkin.failed"], evidence_paths=(str(shots),))

    class Fs:
        def __getattr__(self, name):
            return lambda *a, **k: {"message_id": "om_1", "thread_id": ""}
    sdir = tmp_path / "feishu"
    sdir.mkdir()
    NF.deliver(cat, t, title="豌豆打卡失败", body="b", rid="r", reg=None, sdir=sdir, fs_for=lambda b: Fs(),
               evidence_files=[str(shots / "wandou_fail_open.png")])
    ctx = json.loads((sdir / "notify_ctx.json").read_text())["om_1"]
    snap = next(p for p in ctx["evidence_paths"] if "evshots" in p)
    roots = (str(shots), str(sdir))
    c = SA.checker(ctx, roots, ())
    assert c.one({"file": snap, "saw": "豌豆首页弹窗挡住入口"})[2]
    assert not c.one({"file": str(shots / "wukong_fail_x.png"), "saw": "悟空页面卡住"})[2]       # another job, same dir
    assert not c.one({"file": str(shots / "wandou_fail_open.png"), "saw": "豌豆首页弹窗"})[2]    # original (gets overwritten)
    (shots / "wandou_fail_open.png").write_bytes(b"\x89PNG-next")
    assert c.one({"file": snap, "saw": "豌豆首页弹窗挡住入口"})[2]                              # snapshot unaffected by overwrite
    assert abs(Path(snap).stat().st_mtime - _t.time()) < 60
