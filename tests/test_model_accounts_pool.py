# -*- coding: utf-8 -*-
"""Regression locks for Gideon's integration with the model_accounts pool v0.6.2 + all cloud reasoning tiers permanently capped at high."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from gideon.agents import claude as CL
from gideon.agents import codex as CX
from gideon.agents import cooldown as CD
from gideon.agents import creds as CR
from gideon.agents import modeltiers as MT
from gideon.agents import poolhost as PH
from gideon.agents import poolpick as PP
from gideon.dev import devengine as DE
from gideon.dev import hooks

ROOT = Path(__file__).resolve().parents[1]


# ---------------- 1. installed package version & injection of every host slot ----------------

def test_model_accounts_version_and_all_host_slots_provided():
    # Red when: the pinned version drifts from 0.6.2, or Gideon's poolhost misses a host.SLOTS slot newly added to the pool
    import model_accounts
    from model_accounts import host
    assert model_accounts.__version__ == "0.6.2"
    PH.ensure_installed(force=True)
    assert set(host.SLOTS) <= set(host.provided())
    assert host.get("project_name")() == "gideon"
    assert host.get("host_root")().startswith(os.environ["GIDEON_STATE_DIR"])


def test_conftest_seals_calibration_and_ledger_envs():
    # Red when: test fixtures don't remove MODEL_ACCOUNTS_CALIBRATION_DIR / LEDGER_DIR, so estimates apply this machine's real correction factors
    assert "MODEL_ACCOUNTS_CALIBRATION_DIR" not in os.environ
    assert "MODEL_ACCOUNTS_LEDGER_DIR" not in os.environ


# ---------------- 2. modelorders.json & all-cloud cap at high & no astra ----------------

def test_modelorders_json_all_sites_valid_and_high_capped():
    # Red when: modelorders.json contains xhigh/max or astra, or the code-writing chain departs from claude-opus-5-5 high -> gemini-4-neon high
    PH.ensure_installed()
    from model_accounts import modelorder as MO
    tbl = MO.load(str(PP.DEFAULT_ORDERS_FILE))
    assert tbl["version"] == 1 and tbl["sites"]
    for site_key in tbl["sites"]:
        cands = MO.parse_chain(tbl["sites"][site_key]["chain"])
        assert PP.ceiling_problem(cands) == "", site_key
        for c in cands:
            if not c.model.startswith("local:"):
                assert c.effort not in MT.ABOVE_CLOUD_CEILING, (site_key, c)
                assert "astra" not in c.model.lower(), (site_key, c)
    # key call sites validated against the owner's decisions
    disp = PP.order_for("gideon/dispatch", "code")
    assert [c.text() for c in disp] == ["claude-opus-5-5 high", "gemini-4-neon high"]
    runner_def = PP.order_for("gideon/runner", "default")
    assert runner_def[0].model.startswith("local:") and runner_def[1].text() == "gpt-6-luna high"
    codex_dev = PP.order_for("gideon/codex-dev")
    assert [c.text() for c in codex_dev] == ["gpt-6.2-sol high"]


def test_ceiling_problem_and_capped_enforce_high_and_forbid_astra():
    # Red when: xhigh/max or astra isn't blocked or capped to high
    PH.ensure_installed()
    from model_accounts import modelorder as MO
    bad_eff = MO.parse_chain("claude-opus-5-5 xhigh -> gemini-4-neon max")
    assert "permanently capped at high" in PP.ceiling_problem(bad_eff)
    assert [c.effort for c in PP.capped(bad_eff)] == ["high", "high"]
    bad_mod = MO.parse_chain("gpt-6.2-astra high")
    assert "astra" in PP.ceiling_problem(bad_mod)
    local_ok = MO.parse_chain("local:qwen xhigh -> gpt-6-luna high")
    assert PP.ceiling_problem(local_ok) == ""


# ---------------- 3. Undefined -> ask the owner -> save and commit the reply -> resume ----------------

def test_undefined_asks_owner_dedupes_then_reply_writes_and_unblocks(tmp_path):
    # Red when: an undefined order doesn't ask the owner / spams repeatedly / a reply above high or containing astra is accepted / still unresolvable after saving
    from model_accounts import modelorder as MO, pool
    orders = tmp_path / "modelorders.json"
    orders.write_text(json.dumps({"version": 1, "sites": {}}), encoding="utf-8")
    asks = tmp_path / "asks.json"
    pushed = []

    def fake_push(title, body, cat, request_id=None, **kw):
        pushed.append((title, body, cat, request_id))
        return "succeeded"

    res = PP.pick_task("gideon/new-site", "default", orders_file=orders)
    assert isinstance(res, pool.Undefined)
    r1 = PP.ask_owner_for_order("gideon/new-site", "default", task_id="t-1", asks_path=asks, push_fn=fake_push)
    r2 = PP.ask_owner_for_order("gideon/new-site", "default", task_id="t-1", asks_path=asks, push_fn=fake_push)
    assert r1["ok"] and not r1["deduped"] and r2["deduped"] and len(pushed) == 1
    assert "gideon/new-site#default" in pushed[0][1]

    # replies above high or containing astra are always rejected
    with pytest.raises(MO.OrderError, match="permanently capped at high"):
        PP.apply_owner_reply("gideon/new-site", "claude-opus-5-5 xhigh", category="default", path=orders, asks_path=asks)
    with pytest.raises(MO.OrderError, match="astra"):
        PP.apply_owner_reply("gideon/new-site", "gpt-6.2-astra high", category="default", path=orders, asks_path=asks)

    # a valid reply is saved + the question closes + resume can resolve it
    got = PP.apply_owner_reply(
        "gideon/new-site", "claude-opus-5-5 high -> gemini-4-neon high",
        category="default", by="owner", path=orders, asks_path=asks,
    )
    assert got["row"]["chain"] == ["claude-opus-5-5 high", "gemini-4-neon high"]
    assert json.loads(asks.read_text())["gideon/new-site#default"]["status"] == "answered"
    cands = PP.order_for("gideon/new-site", "default", path=orders)
    assert [c.text() for c in cands] == ["claude-opus-5-5 high", "gemini-4-neon high"]


# ---------------- 4. Wait results and reserve lines decided by the pool ----------------

def test_pick_for_returns_wait_with_earliest_until_and_honors_pool_reserve(tmp_path):
    # Red when: claude:claude at 7d >= 90% is still picked by automated tasks, or an all-unavailable chain doesn't return Wait + the earliest reset time
    from model_accounts import pool
    now = 1_800_000_000.0
    toks = {"claude": "sk-" "ant-oat01-BBBBBBBBBBBB", "claude_all": "sk-" "ant-oat01-AAAAAAAAAAAA"}

    # claude at its reserve line (92%), claude_all with headroom (40%) -> the pool must pick claude_all
    def probe_one_reserved(name, tok):
        if name == "claude":
            return {"usable": True, "reply_probe": True, "session_pct": 10.0, "week_pct": 92.0,
                    "week_models": {}, "resets": {"7d": now + 3600}, "reason": "ok"}
        return {"usable": True, "reply_probe": True, "session_pct": 10.0, "week_pct": 40.0,
                "week_models": {}, "resets": {"7d": now + 7200}, "reason": "ok"}

    t = PP.pick_task(
        "gideon/claude", "review", task_id="r1", now=now,
        claude={"token_source": toks, "config_dir": lambda a: str(tmp_path / a),
                "order": ["claude", "claude_all"], "no_keys": True, "probe_fn": probe_one_reserved},
    )
    assert isinstance(t, pool.Ticket) and t.choice.name == "claude_all"
    PP.finish_ticket(t, {"outcome": "ok"}, now=now + 10,
                     claude={"token_source": toks, "config_dir": lambda a: str(tmp_path / a),
                             "probe_fn": probe_one_reserved},
                     usage={"input": 1000, "output": 200})

    # both accounts unavailable (claude at reserve 92%, reset +3600; claude_all 100%, reset +1800) -> returns Wait with until = the earliest reset
    def probe_all_blocked(name, tok):
        if name == "claude":
            return {"usable": True, "reply_probe": True, "session_pct": 10.0, "week_pct": 92.0,
                    "week_models": {}, "resets": {"7d": now + 3600}, "reason": "ok"}
        return {"usable": False, "reply_probe": True, "session_pct": 100.0, "week_pct": 100.0,
                "week_models": {}, "resets": {"5h": now + 1800, "7d": now + 7200}, "reset_at": now + 1800,
                "reason": "limit reached"}

    w = PP.pick_task(
        "gideon/claude", "review", task_id="r2", now=now,
        claude={"token_source": toks, "config_dir": lambda a: str(tmp_path / a),
                "order": ["claude", "claude_all"], "no_keys": True, "probe_fn": probe_all_blocked},
    )
    assert isinstance(w, pool.Wait) and w.until == now + 1800 and w.reasons


# ---------------- 5. devengine reads reserved / null_reason from the pool board ----------------

def test_devengine_reads_board_reserved_and_never_treats_null_as_zero():
    # Red when: devengine compares against 90 itself ignoring the pool's reserved, or treats used_pct=None as 0
    board_reserved = {
        "generated_at": 1_800_000_000.0,
        "accounts": {
            "claude:claude": {"windows": {"7d": {"used_pct": 85.0, "reserved": True, "reserve_note": "at reserve line"}}},
            "claude:claude_all": {"windows": {"7d": {"used_pct": 100.0, "reserved": False}}},
        },
    }
    ch = DE.choose("auto", ops=False, usage=board_reserved, accounts=["claude", "claude_all"],
                   claude_has_account=True, codex_ready=lambda: (True, ""), now=1_800_000_000.0)
    assert ch.engine == DE.CODEX and ch.facts["claude_reserved"]["claude"] is True

    board_null = {
        "generated_at": 1_800_000_000.0,
        "accounts": {
            "claude:claude": {"windows": {"7d": {"used_pct": None, "null_reason": "probe failed"}}},
            "claude:claude_all": {"windows": {"7d": {"used_pct": None, "null_reason": "probe failed"}}},
        },
    }
    pcts = DE.weekly_pct(board_null, ["claude", "claude_all"], 1_800_000_000.0)
    assert pcts == {"claude": None, "claude_all": None}
    ch2 = DE.choose("auto", ops=False, usage=board_null, accounts=["claude", "claude_all"],
                    claude_has_account=True, codex_ready=lambda: (True, ""), now=1_800_000_000.0)
    assert ch2.engine == DE.CLAUDE and ch2.facts["claude_null_reason"]["claude"] == "probe failed"


# ---------------- 6. calib-gate read gate (non-zero folds to 2) ----------------

def test_calib_gate_blocks_uncalibrated_and_folds_errors_to_2(tmp_path):
    # Red when: an estimate-submitting command passes without reading the summary / exceptions don't fold to rc=2 / ordinary commands are blocked / settings.json doesn't wire calib-gate
    import io
    # ordinary Bash commands pass on the hot path
    assert PP.calib_gate_run(json.dumps({"tool_name": "Bash", "tool_input": {"command": "git status"}})) == 0
    # hits estimate submission but no calibration dir configured -> rc=2
    err = io.StringIO()
    est_payload = json.dumps({
        "tool_name": "Bash",
        "tool_input": {"command": "bin/gideon-dev pool pick --site gideon/dispatch --size M"},
        "transcript_path": str(tmp_path / "t.jsonl"),
    })
    assert PP.calib_gate_run(est_payload, env={}, err_stream=err) == 2 and "calib-gate" in err.getvalue()
    # bad JSON containing the keyword -> rc=2
    assert PP.calib_gate_run("{not-json pool pick", env={}, err_stream=io.StringIO()) == 2
    # the calibration dir has a valid summary, unread -> 2; fully read (timestamp >= mtime) -> 0
    cdir = tmp_path / "calib"
    cdir.mkdir()
    md = cdir / "calibration-2026-12-07.md"
    md.write_text("# calibration summary\n", encoding="utf-8")
    now = time.time()
    (cdir / "calibration.json").write_text(json.dumps({
        "generated_at": now, "md": md.name, "factors": {}, "rates": {},
    }), encoding="utf-8")
    tr = tmp_path / "transcript.jsonl"
    tr.write_text("", encoding="utf-8")
    p_un = json.dumps({"tool_name": "Bash",
                       "tool_input": {"command": "bin/gideon-dev pool pick --site gideon/dispatch --size M"},
                       "transcript_path": str(tr)})
    assert PP.calib_gate_run(p_un, env={PH.CALIB_DIR_ENV: str(cdir)}, err_stream=io.StringIO()) == 2
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 5))
    tr.write_text("\n".join([
        json.dumps({"type": "assistant", "timestamp": ts_iso,
                    "message": {"content": [{"type": "tool_use", "id": "tu1", "name": "Read",
                                             "input": {"file_path": str(md)}}]}}),
        json.dumps({"type": "user", "timestamp": ts_iso,
                    "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1",
                                             "is_error": False, "content": "# calibration summary"}]}}),
    ]) + "\n", encoding="utf-8")
    assert PP.calib_gate_run(p_un, env={PH.CALIB_DIR_ENV: str(cdir)}, err_stream=io.StringIO()) == 0
    # check the settings.json wiring
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    pre = settings["hooks"]["PreToolUse"]
    cmds = [h["command"] for g in pre for h in g["hooks"]]
    assert sum("hook calib-gate" in c for c in cmds) >= 2
    gdev_sh = (ROOT / "bin" / "gideon-dev").read_text(encoding="utf-8")
    assert "calib-gate" in gdev_sh and "exit 2" in gdev_sh
    assert "calib-gate" in hooks.EVENTS


# ---------------- 7. legacy code cleanup lock ----------------

def test_deleted_codexauto_relay_and_legacy_defaults_absent():
    # Red when: DEFAULT_ACCOUNTS, the codex half of cooldown.py or the removed codexauto interactive relay creep back
    assert not hasattr(CL, "DEFAULT_ACCOUNTS")
    assert not hasattr(CX, "DEFAULT_ACCOUNTS")
    cd_file = Path(os.environ["GIDEON_STATE_DIR"]) / "cd-old.json"
    cd_file.parent.mkdir(parents=True, exist_ok=True)
    cd_file.write_text(json.dumps({"codex:codex": {"until": 9e12}, "agy:rusty": {"until": 9e12}}), encoding="utf-8")
    c = CD.Cooldowns(cd_file, now=lambda: 100.0)
    assert "codex:codex" not in c.all() and "agy:rusty" in c.all()
    for p in list((ROOT / "src").rglob("*.py")) + list((ROOT / "services").rglob("*.py")):
        txt = p.read_text(encoding="utf-8")
        for dead in ("codexauto_supervisor", "execute_prompt", "python -m model_accounts.codexauto"):
            assert dead not in txt, (p, dead)
