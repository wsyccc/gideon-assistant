# -*- coding: utf-8 -*-
"""Engine order preference (`config/engine_prefs.toml` + `agents/enginepref.py`): business preference is a parameter, accounts belong to the pool.
Locks: window set by config (reverts after it), claude moved ahead of agy, dispatch order read from config, bad config not swallowed, repo config valid, ⛔ no local retire-date table."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from gideon.agents import enginepref as EP

ROOT = Path(__file__).resolve().parents[1]
GOOD = """
[claude_first]
until = 2030-01-01T00:00:00-07:00
[dev_auto]
claude_first = ["claude", "agy", "codex"]
steady = ["agy", "codex", "claude"]
[dev_ops]
claude_first = ["claude", "agy"]
steady = ["agy", "claude"]
"""


def _use(tmp_path, monkeypatch, text=GOOD):
    f = tmp_path / "prefs.toml"
    f.write_text(text, encoding="utf-8")
    monkeypatch.setenv(EP.ENV, str(f))
    return f


def test_committed_config_is_valid_and_has_a_window():
    # Red if: config/engine_prefs.toml in the repo lacks a section / misspells an engine / window has no timezone, found only in production
    p = EP.load(ROOT / "config" / "engine_prefs.toml")
    assert p["until"] > 0 and p["auto"]["steady"][0] == "agy" and "codex" not in p["ops"]["claude_first"]


def test_window_comes_from_the_config_and_expires_by_itself(tmp_path, monkeypatch):
    # Red if: the window date is hard-coded (config change has no effect) / still counted as inside after it
    _use(tmp_path, monkeypatch)
    end = EP.claude_first_until()
    assert EP.claude_first(end - 1) is True and EP.claude_first(end) is False
    _use(tmp_path, monkeypatch, GOOD.replace("2030-01-01T00:00:00-07:00", "2031-06-01T00:00:00-07:00"))
    assert EP.claude_first_until() > end                                   # new config takes effect at once, ⛔ caching
    _use(tmp_path, monkeypatch, GOOD.replace("until = 2030-01-01T00:00:00-07:00", ""))
    assert EP.claude_first(0.0) is False                                   # no window written = no Claude priority


def test_claude_before_agy_moves_claude_only_inside_the_window(tmp_path, monkeypatch):
    # Red if: claude still behind agy inside the window / old chain not restored after it / chain without agy or claude disturbed
    _use(tmp_path, monkeypatch)
    end = EP.claude_first_until()
    chain = ("qwen", "codex", "agy", "claude")
    assert EP.claude_before_agy(chain, end - 1) == ("qwen", "codex", "claude", "agy")
    assert EP.claude_before_agy(chain, end + 1) == chain
    assert EP.claude_before_agy(("codex", "claude", "agy"), end - 1) == ("codex", "claude", "agy")   # already ahead
    assert EP.claude_before_agy(("codex", "agy"), end - 1) == ("codex", "agy")


def test_dev_order_follows_the_config_for_auto_and_ops(tmp_path, monkeypatch):
    # Red if: dispatch order hard-coded, ops items include codex (codex has no --agent), no switch at the window
    f = _use(tmp_path, monkeypatch)
    end = EP.claude_first_until()
    assert EP.dev_order(ops=False, now=end - 1) == ("claude", "agy", "codex")
    assert EP.dev_order(ops=False, now=end + 1) == ("agy", "codex", "claude")
    assert EP.dev_order(ops=True, now=end - 1) == ("claude", "agy") and EP.dev_order(ops=True, now=end + 1) == ("agy", "claude")
    f.write_text(GOOD.replace('steady = ["agy", "codex", "claude"]', 'steady = ["codex", "agy", "claude"]'), encoding="utf-8")
    assert EP.dev_order(ops=False, now=end + 1) == ("codex", "agy", "claude")        # changing config changes the order


@pytest.mark.parametrize("bad, why", [
    (GOOD.replace('"claude", "agy", "codex"', '"claude", "gemini"'), "unknown"),
    (GOOD.replace('["claude", "agy"]', '["claude", "codex"]'), "codex"),
    (GOOD.replace('"agy", "codex", "claude"', '"agy", "agy"'), "duplicate"),
    (GOOD.replace("2030-01-01T00:00:00-07:00", "2030-01-01T00:00:00"), "timezone"),
    (GOOD.replace("[dev_ops]", "[other]"), "dev_ops"),
    ("not toml [[[", "cannot read"),
])
def test_bad_config_raises_instead_of_silently_using_a_wrong_order(tmp_path, monkeypatch, bad, why):
    # Red if: a broken config quietly falls back to the default order (wrong order is harder to notice than an error)
    _use(tmp_path, monkeypatch, bad)
    with pytest.raises(EP.EnginePrefError, match=why):
        EP.load()


def test_a_typo_in_the_dispatch_order_does_not_break_the_chain_window(tmp_path, monkeypatch):
    # Red if: a broken dispatch order section also makes runner / consult / doctor chain sorting raise (every model call fails, even qwen-only ones)
    _use(tmp_path, monkeypatch, GOOD.replace("[dev_ops]", "[other]"))
    end = EP.claude_first_until()
    assert EP.claude_before_agy(("codex", "agy", "claude"), end - 1) == ("codex", "claude", "agy")
    with pytest.raises(EP.EnginePrefError):                              # strict reader still raises (for CLI / tests)
        EP.load()
    _use(tmp_path, monkeypatch, 'claude_first = "x"\n')                    # [claude_first] not a table → EnginePrefError, not AttributeError
    with pytest.raises(EP.EnginePrefError):
        EP.claude_first_until()


def test_runtime_callers_degrade_instead_of_raising_when_the_file_is_broken(tmp_path, monkeypatch, caplog):
    # Red if: with the preference file missing / broken, consult / doctor / musepopup / deals / dispatch queue each raise EnginePrefError, one typo stopping a large part
    import logging
    monkeypatch.setenv(EP.ENV, str(tmp_path / "nope.toml"))
    with caplog.at_level(logging.WARNING, logger=EP.LOG.name):
        assert EP.claude_first(0.0) is False                                              # no Claude priority window
        assert EP.claude_before_agy(("codex", "agy", "claude"), 0.0) == ("codex", "agy", "claude")
        assert EP.dev_order(ops=False) == ("agy", "codex", "claude") and EP.dev_order(ops=True) == ("agy", "claude")
    assert "cannot read engine preferences" in caplog.text                                  # degrade but say so
    from gideon.agents import consult as CO
    from gideon.doctor import run as DR
    assert CO.consult_chain(0.0) == CO.CONSULT_CHAIN and DR.active_chain(0.0) == DR.CHAIN


def test_missing_config_strict_read_raises(tmp_path, monkeypatch):
    monkeypatch.setenv(EP.ENV, str(tmp_path / "nope.toml"))
    with pytest.raises(EP.EnginePrefError, match="cannot read"):
        EP.load()


def test_no_local_retire_schedule_or_account_order_left_in_src():
    # Red if: a local retire-date table / local account ordering / a second month-end date grows back (which account is picked or disabled is the pool's)
    assert not (ROOT / "src/gideon/agents/retire.py").exists()
    hits = []
    for p in (ROOT / "src").rglob("*.py"):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            names = []
            if isinstance(n, ast.Assign):
                names = [t.id for t in n.targets if isinstance(t, ast.Name)]
            elif isinstance(n, (ast.FunctionDef, ast.ClassDef)):
                names = [n.name]
            hits += [(str(p.relative_to(ROOT)), x) for x in names if x in ("MONTH_END", "SCHEDULE", "RETIRED", "account_order", "AUTO_ORDER", "OPS_ORDER")]
    assert hits == []
