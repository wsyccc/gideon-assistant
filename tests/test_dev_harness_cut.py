# -*- coding: utf-8 -*-
"""dev-harness shutdown cutover on 12-31: switch, retirement of the swscan handoff entry, static locks.
Design doc docs/design/devharness-cutover.md. Each comment says which change turns it red; remote / subprocess calls always get injected fakes."""
from __future__ import annotations

import re
import time
import tomllib
from pathlib import Path

import pytest

from gideon import devharnesscut as AC
from gideon.dev import swscan_handoff as SH

REPO = Path(__file__).resolve().parents[1]
SIM = {AC.SIM_ENV: "1"}


# ---------------------------------------------------------------- switch and path checks

@pytest.mark.parametrize("v,want", [("1", True), ("true", True), ("ON", True), ("0", False), ("", False), ("no", False)])
def test_simulated_reads_only_truthy_values(v, want):
    # Red if: "0 / no" also counts as on = leaving =0 in the everyday shell puts all of Gideon into the drill
    assert AC.simulated({AC.SIM_ENV: v}) is want


def test_path_gone_only_for_dev_harness_paths(tmp_path):
    # Red if: the drill also treats non-dev-harness dirs (pool home, Gideon state dir) as missing = it breaks real dependencies
    assert AC.path_gone("/home/alex/dev_harness/state/x", SIM)
    assert not AC.path_gone("/home/alex/.model-accounts/state/x", SIM)
    assert not AC.path_gone("", SIM) and not AC.path_gone("off", SIM)


def test_path_gone_real_world_looks_at_disk(tmp_path):
    # Red if: in the real environment an existing dev-harness dir is treated as missing (pool timers still use the ledger dir; Gideon not following = two dirs written)
    here = tmp_path / "dev_harness" / "ledger"
    here.mkdir(parents=True)
    assert not AC.path_gone(str(here), {})
    assert AC.path_gone(str(tmp_path / "dev_harness" / "missing"), {})


def test_retired_by_date_or_switch():
    day = time.mktime(time.strptime("2026-12-31 12:00", "%Y-%m-%d %H:%M")) - time.timezone
    # Red if: not retired when due (still calling the stopped entry after 12-31, pushing "entry broken" daily) / retired early / a malformed date counts as retired
    assert AC.retired("2026-12-31", now=day)
    assert not AC.retired("2026-12-31", now=day - 3 * 86400)
    assert not AC.retired("", now=day) and not AC.retired("12/31", now=day)
    assert AC.retired("2099-01-01", now=day, env=SIM)


# ---------------------------------------------------------------- drill env scrubbing

def test_scrub_env_drops_only_pool_keys_pointing_into_devharness():
    # Red if: non-pool keys / non-dev-harness paths are deleted by mistake, or an inherited dev-harness dir is left
    got = AC.scrub_env({"MODEL_ACCOUNTS_LEDGER_DIR": "/h/dev_harness/x", "MODEL_ACCOUNTS_HOME": "/h/.model-accounts", "PATH": "/h/dev_harness/bin"})
    assert got == {"MODEL_ACCOUNTS_HOME": "/h/.model-accounts", "PATH": "/h/dev_harness/bin"}


# ---------------------------------------------------------------- swscan handoff entry

def test_handoff_retired_runs_nothing_and_does_not_push():
    calls, pushes = [], []
    cfg = {"handoff": {"bin": "/x/upgrade-handoff", "retire_after": "2026-12-31"}}
    now = time.mktime(time.strptime("2027-01-02", "%Y-%m-%d"))
    res = SH.run_handoffs({"server": {"ok": True, "fix": []}}, cfg, now=now, run=lambda a, timeout=0: calls.append(a) or (127, ""),
                          push=lambda *a, **k: pushes.append(a))
    # Red if: the entry is still called after retirement = entry stopped → rc 127 → an "entry broken" alert every round
    assert res["retired"] and calls == [] and pushes == []
    # Red if: pending / this round's upgrades are dropped from the count (summary hides upgrades not handed off)
    assert res["pending_left"] == 0 and res["upgraded"] == 0


def test_handoff_retired_counts_pending_left_and_fresh_upgrades(tmp_path):
    st = tmp_path / "h.json"
    st.write_text('{"pending": {"a": {}, "b": {}}}', encoding="utf-8")
    fixed = {"status": "fixed", "env": "/e", "package": "certifi", "severity": "high", "from": "1", "to": "2"}
    res = SH.run_handoffs({"server": {"ok": True, "fix": [fixed]}}, {"handoff": {"bin": "/x", "retire_after": "2026-12-31"}},
                          now=time.mktime(time.strptime("2027-01-02", "%Y-%m-%d")), path=st)
    # Red if: the retired branch swallows pending / this round's upgrades without reporting; or writes the state file (retired is read-only)
    assert (res["pending_left"], res["upgraded"]) == (2, 1)
    assert st.read_text(encoding="utf-8") == '{"pending": {"a": {}, "b": {}}}'


def test_summary_says_retired_not_heartbeat_failure():
    from gideon.dev import swscan_fleet as F
    rep = {"hosts": {}, "new": 0, "pushed": [], "handoff": {"retired": True, "upgraded": 1, "pending_left": 2, "sent": 0, "done": [],
                                                           "retry": [], "invalid": [], "broken": [], "heartbeat": "", "owned": ["pm2 1→2@server"]}}
    text = F.summarize(rep)
    # Red if: after retirement / dormancy the summary still reads like a normal handoff with no heartbeat, looking like the entry / heartbeat broke
    assert "skipped" in text and "heartbeat not sent" not in text and "pm2 1→2@server" in text


def test_handoff_before_retire_date_still_works(tmp_path):
    calls = []
    cfg = {"handoff": {"bin": "/x/upgrade-handoff", "retire_after": "2099-01-01"}}
    SH.run_handoffs({"server": {"ok": True, "fix": []}}, cfg, now=1.0, run=lambda a, timeout=0: calls.append(a) or (0, '{"verdict":"x"}'),
                    path=tmp_path / "h.json")
    # Red if: calls stop before the date = upgrade handoff broken while dev-harness is still there
    assert calls and calls[0][1] == "heartbeat"


def test_repo_config_sets_retire_after_12_31():
    # Red if: after config/swscan.toml drops retire_after = 12-31, swscan pushes "entry broken" every round
    cfg = tomllib.loads((REPO / "config" / "swscan.toml").read_text(encoding="utf-8"))
    assert cfg["handoff"]["retire_after"] == "2026-12-31"


# ---------------------------------------------------------------- static locks (criteria in code, not memory)

#: files still allowed to name the devharness DB / roles / secret tables → why (never add new files; delete a line as each piece moves away).
DB_TOKEN_ALLOW = {
    "src/gideon/agents/mistakebook.py": "role name in the outbound redaction list (redaction only, no DB connection)",
    "src/gideon/secretstore.py": "comment: separate from dev-harness's dev_harness_secret; Gideon's own secrets are in gideon.secret",
    "src/gideon/dev/backlog_sql/0009_secret.sql": "comment: same as above",
}
DB_TOKEN_RE = re.compile(r"dev_harness_secret|dev_harness_token|service_keys|DEV_HARNESS_PG|dev_harness_rw|dev_harness_admin")
SCAN_DIRS = ("src", "services", "bin", "node")
SCAN_SUFFIX = {".py", ".sh", ".sql", ".js", ".mjs", ""}


def _code_files():
    for d in SCAN_DIRS:
        for f in (REPO / d).rglob("*"):
            if f.is_file() and f.suffix in SCAN_SUFFIX and "__pycache__" not in f.parts and ".venv" not in f.parts:
                yield f


def test_only_allowlisted_files_name_the_dev_harness_db():
    hits = {str(f.relative_to(REPO)) for f in _code_files() if DB_TOKEN_RE.search(f.read_text(encoding="utf-8", errors="ignore"))}
    # Red if: a new file names dev_harness_secret / dev_harness_token / DEV_HARNESS_PG (= one more runtime dependency on the dev-harness DB, breaking after 12-31)
    assert hits <= set(DB_TOKEN_ALLOW), f"new code depends on the devharness DB: {sorted(hits - set(DB_TOKEN_ALLOW))}"
    # Red if: an allowlisted file has been cleaned but its line not deleted (the list may only shrink)
    assert set(DB_TOKEN_ALLOW) <= hits, f"these files no longer mention the devharness DB, delete their lines: {sorted(set(DB_TOKEN_ALLOW) - hits)}"


def test_no_code_writes_an_dev_harness_connection_string():
    # Red if: a file again writes a devharness connection string (db=devharness / -d devharness); runtime code has no exit left that connects to it
    bad = []
    for f in _code_files():
        rel = str(f.relative_to(REPO))
        if re.search(r"""["']db["']\s*:\s*["']devharness["']|-d\s+devharness\b|dbname=devharness\b""",
                     f.read_text(encoding="utf-8", errors="ignore")):
            bad.append(rel)
    assert not bad, bad


def test_creds_module_never_touches_a_database():
    # Red if: creds.py grows DB / credential-table access again (account credentials live only in the pool)
    src = (REPO / "src/gideon/agents/creds.py").read_text(encoding="utf-8")
    assert not re.search(r"psql|pgcli|PgCli|devharness|subprocess|secret_fetch", src)


def test_no_python_code_runs_or_imports_dev_harness_dirs():
    # Red if: code puts the dev_harness dir into sys.path / imports its modules / execs its scripts (after 12-31 the dir is no longer updated, even removed)
    bad = []
    for f in _code_files():
        if f.suffix != ".py" or f.name == "devharnesscut.py":
            continue
        text = f.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"sys\.path[^\n]*acme|import\s+dev_harness|from\s+dev_harness|(?:run|Popen|call|check_output)\([^)\n]*dev_harness", text):
            bad.append(str(f.relative_to(REPO)))
    assert not bad, bad
