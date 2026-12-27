"""Network seal and temporary environment shared by tests and service suites."""
import json

import pytest

from tests.outbound import install


def pytest_configure(config):
    config.add_cleanup(install())
    # The main disk holds software only: each pytest process gets its own temp dir (a host with a registered external-disk location = friday puts it there,
    # and if the disk is unavailable the run does not start, ⛔ no fallback to the main disk; other hosts use the system temp dir). TMPDIR / tempfile / pytest basetemp / throwaway PG all live inside,
    # and it is removed whole on success / failure / interrupt (also collects test temp dirs that were not cleaned). SIGKILL leftovers are swept at the next start.
    from gideon.dev import scratch as _SC
    try:
        run = _SC.adopt_session_tmp()
    except _SC.ScratchUnavailable as e:
        raise pytest.UsageError(str(e)) from e
    _SC.install_term_cleanup(run)
    config.add_cleanup(lambda: _SC.release_session_tmp(run))


# Since account pool v0.8.0 there are no default account names (order / codex accounts come from the registry): each test gets a fake one whose names match the hard-coded defaults of v0.6.1
# (claude_all → claude; codex → codex_a → codex_b), ⛔ never read the real ~/.config/model-accounts/registry.json.
TEST_REGISTRY = {
    "version": 1,
    "accounts": {
        "claude": [{"name": "claude_all", "config_dir": "~/.claude_all"}, {"name": "claude", "config_dir": "~/.claude"}],
        "codex": [{"name": "codex", "home": "~/.codex"}, {"name": "codex_a", "home": "~/.codex_a"},
                  {"name": "codex_b", "home": "~/.codex_b"}],
        "agy": {"enabled": True},
        "claude_api_key_account": "claude",
    },
}


@pytest.fixture(scope="session")
def _test_registry_file(tmp_path_factory):
    """The registry lives in a session temp dir (⛔ not in each test's tmp_path: tests listing tmp_path would see an extra file)."""
    p = tmp_path_factory.mktemp("model-accounts-registry") / "registry.json"
    p.write_text(json.dumps(TEST_REGISTRY), encoding="utf-8")
    return p


# The list from `git rev-parse --local-env-vars`. Temp git repos in tests must not inherit the real repo paths of pre-push.
GIT_LOCAL_ENV = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
    "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
    "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
    "GIT_COMMON_DIR",
)


@pytest.fixture(autouse=True)
def _isolated_test_env(monkeypatch, tmp_path, _test_registry_file):
    monkeypatch.setenv("GIDEON_HOST_ID", "mac")
    monkeypatch.delenv("GIDEON_SCRATCH_ROOT", raising=False)   # external-disk location: tests behave as on mac, tests of the location set it themselves
    monkeypatch.delenv("GIDEON_SIM_DEV_HARNESS_GONE", raising=False)   # drill switch: a shell carrying it must not pollute normal tests; drill tests set it themselves
    monkeypatch.setenv("GIDEON_DEV_HARNESS_DORMANT", "off")   # pin dev-harness dormancy: tests with real config do not read this host's real marker; tests wanting dormancy delenv / set on
    monkeypatch.setenv("GIDEON_PLAIN", "off")
    monkeypatch.setenv("GIDEON_BACKLOG_STORE", "file")
    monkeypatch.setenv("GIDEON_STATE_DIR", str(tmp_path / "gideon-state"))
    monkeypatch.setenv("PM2_HOME", str(tmp_path / "pm2-home"))
    for key in GIT_LOCAL_ENV:
        monkeypatch.delenv(key, raising=False)
    for key in (
        "MODEL_ACCOUNTS_CALIBRATION_DIR", "MODEL_ACCOUNTS_LEDGER_DIR", "MODEL_ACCOUNTS_CLAUDE_STATE",
        "MODEL_ACCOUNTS_TASKCOST_STATE", "MODEL_ACCOUNTS_KEY_STATE", "MODEL_ACCOUNTS_AGY_STATE",
        "MODEL_ACCOUNTS_CREDS_CACHE", "MODEL_ACCOUNTS_CODEX_API_HOME",
        "GIDEON_CLAUDE_ACCOUNTS", "GIDEON_CODEX_ACCOUNTS", "ACCOUNT_ORDER", "CODEX_AUTO_ACCOUNTS",
        "MODEL_ACCOUNTS_REGISTRY_SNAPSHOT", "MODEL_ACCOUNTS_MACHINE",
    ):
        monkeypatch.delenv(key, raising=False)
    # Since pool v0.7.1 a missing calibration dir falls back to the host root .env: pin off (pool docs/integration/gideon.md §3), ⛔ not just delete
    monkeypatch.setenv("MODEL_ACCOUNTS_CALIBRATION_DIR", "off")
    monkeypatch.setenv("MODEL_ACCOUNTS_REGISTRY", str(_test_registry_file))
    monkeypatch.setenv("MODEL_ACCOUNTS_HOME", str(tmp_path / "no-model-accounts-home"))
    monkeypatch.setenv("AGENTKIT_HOST_ROOT", str(tmp_path / "model-accounts-host"))
    monkeypatch.setenv("CODEX_AUTO_STATE_DIR", str(tmp_path / "codex-auto-state"))
    monkeypatch.setenv("MODEL_ACCOUNTS_AGY_BIN", str(tmp_path / "no-agy"))
    monkeypatch.setenv("GIDEON_MISTAKEBOOK_PATH", str(tmp_path / "mistakebook" / "samples.jsonl"))
    monkeypatch.setenv("GIDEON_MISTAKEBOOK_OFF", "1")
    # With the dispatch host on friday, the test identity mac is not the dispatch host → coordinator / dispatch CLI would forward over ssh (the seal fails it),
    # and the memory guard would run a real ps to count dev-harness items. Pin "this host dispatches, no forwarding" + a fixed floor; forwarding / guard tests inject their own.
    from gideon.dev import dispatch as _DSP
    from gideon.dev import dispatchhost as _DH
    monkeypatch.setattr(_DH, "forward_alias", lambda host=None: "")
    monkeypatch.setattr(_DH, "host_mem_need", lambda host=None, running=None: _DSP.MIN_FREE_MB)
    # The runner orders the chain with active_chain on every call (claude before agy inside the Claude-first window of `config/engine_prefs.toml`); tests/ and services/ always
    # use the steady order past the window (qwen → codex → agy → claude), so results do not depend on the run date. Tests of the window pass active_chain an explicit now.
    # "Does this family have a usable account" is undecidable by default (None = no pool call, no tier skipped); tests of disabling monkeypatch `poolclient.usable_names` themselves.
    from gideon.agents import enginepref as _EP
    from gideon.agents import poolclient as _PCL
    from gideon.agents import runner as _AR
    monkeypatch.setattr(_AR, "_wall", lambda: _EP.claude_first_until() + 86400)
    monkeypatch.setattr(_PCL, "usable_names", lambda family, **kw: None)
    # The gifted OpenAI credit reads as absent by default (no pool call, no extra tier); tests of that tier stub `_read_keys`.
    from gideon.agents import openai_api as _OA
    monkeypatch.setattr(_OA, "_read_keys", lambda: [])
    monkeypatch.setattr(_OA, "_MEMO", {})
    monkeypatch.setattr(_OA, "ledger_dir", lambda: tmp_path / "openai-ledger")    # the ledger is fixed in the home dir: ⛔ tests never write the real one
