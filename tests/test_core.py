# -*- coding: utf-8 -*-
"""Execution core: config validation, arguments, identity, idempotency, write-capability read-back. Each test states
what change would turn it red. Chinese strings below are test data (aliases, arguments, error-message matches)."""
from __future__ import annotations

import shutil
import textwrap
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from gideon import config as C
from gideon.core import identity
from gideon.core.executor import BeforeEffectError, Executor
from gideon.core.params import normalize
from gideon.core.store import Store

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config"
NOW = datetime(2026, 10, 17, 9, 0, tzinfo=timezone.utc)

# ---- test handlers (referenced by config as 'tests.test_core:xxx') ----
CALLS: list = []


def h_read(params, ctx):
    CALLS.append(("read", params))
    return {"echo": params}


def h_write(params, ctx):
    CALLS.append(("write", params))
    return {"wrote": params["name"]}


def h_write_boom_before(params, ctx):
    CALLS.append(("boom_before", params))
    raise BeforeEffectError("cannot connect")


def h_write_boom_after(params, ctx):
    CALLS.append(("boom_after", params))
    raise RuntimeError("broke halfway through the write")


def h_write_sees_store(params, ctx):
    CALLS.append(("store", ctx.store))
    return {"wrote": params["name"]}


def v_ok(params, result, ctx):
    return True, {"readback": "ok"}


def v_not_seen(params, result, ctx):
    return False, {"readback": "not seen"}


def make_config(tmp_path: Path, caps_toml: str) -> Path:
    d = tmp_path / "cfg"
    d.mkdir()
    for f in ("experts.toml", "machines.toml", "actors.toml"):
        shutil.copy(REPO_CONFIG / f, d / f)
    (d / "capabilities.toml").write_text(textwrap.dedent(caps_toml))
    return d


CAPS = """
[[capability]]
id = "t.read"
expert = "gideon-hosts"
title = "read"
kind = "read"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_core:h_read"
verified = "test"
[capability.params.n]
type = "int"
required = true
min = 1
max = 5

[[capability]]
id = "t.write"
expert = "gideon-calendar"
title = "write"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_core:h_write"
verify = "tests.test_core:v_ok"
verified = "test"
[capability.params.name]
type = "str"
required = true

[[capability]]
id = "t.write_unseen"
expert = "gideon-calendar"
title = "write whose read-back cannot see it"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_core:h_write"
verify = "tests.test_core:v_not_seen"
verified = "test"
[capability.params.name]
type = "str"
required = true

[[capability]]
id = "t.boom_before"
expert = "gideon-calendar"
title = "fails before the side effect"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_core:h_write_boom_before"
verify = "tests.test_core:v_ok"
verified = "test"

[[capability]]
id = "t.boom_after"
expert = "gideon-calendar"
title = "fails during the side effect"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_core:h_write_boom_after"
verify = "tests.test_core:v_ok"
verified = "test"

[[capability]]
id = "t.write_store"
expert = "gideon-calendar"
title = "write whose handler checks receipts to dedup"
kind = "write"
status = "enabled"
runs_on = ["mac"]
handler = "tests.test_core:h_write_sees_store"
verify = "tests.test_core:v_ok"
verified = "test"
[capability.params.name]
type = "str"
required = true

[[capability]]
id = "t.disabled"
expert = "gideon-hosts"
title = "not accepted yet"
kind = "read"
status = "disabled"
runs_on = ["mac"]
handler = "tests.test_core:h_read"

[[capability]]
id = "t.proposed"
expert = "gideon-hosts"
title = "design only"
kind = "read"
status = "proposed"
"""


@pytest.fixture
def ex(tmp_path):
    CALLS.clear()
    reg = C.load(make_config(tmp_path, CAPS))
    return Executor(reg, Store(tmp_path / "g.db"), now=lambda: NOW, lock_dir=tmp_path / "locks")


def run(ex, cap, params=None, rid=None, who=("cli", "alex")):
    return ex.execute(cap, params or {}, principal_kind=who[0], principal_id=who[1], request_id=rid)


# ---------- real repo config ----------

def test_repo_config_is_valid_and_enabled_caps_have_handlers():
    # Red if: a capability is made enabled without verified / handler, or the handler path is wrong
    reg = C.load(REPO_CONFIG)
    assert reg.capabilities and reg.experts
    for c in reg.capabilities:
        if c.enabled:
            assert c.handler and c.verified, c.id


def test_expert_names_must_be_gideon_prefixed(tmp_path):
    d = make_config(tmp_path, CAPS)
    (d / "experts.toml").write_text((d / "experts.toml").read_text().replace('id = "gideon-ha"', 'id = "life-ha"'))
    with pytest.raises(C.ConfigError, match="gideon"):
        C.load(d)


def test_enabled_without_verified_is_rejected(tmp_path):
    with pytest.raises(C.ConfigError, match="verified"):
        C.load(make_config(tmp_path, CAPS.replace('verified = "test"\n[capability.params.n]', '[capability.params.n]')))


def test_write_without_verify_is_rejected(tmp_path):
    bad = CAPS.replace('handler = "tests.test_core:h_write"\nverify = "tests.test_core:v_ok"',
                       'handler = "tests.test_core:h_write"', 1)
    with pytest.raises(C.ConfigError, match="verify"):
        C.load(make_config(tmp_path, bad))


def test_capability_missing_expert_field_is_rejected(tmp_path):
    # Red if: capabilities.toml missing an expert field raises a bare KeyError (unrecognizable) instead of a clear ConfigError
    # (feature-ownership gate: a missing expert must be caught, not surface as a confusing traceback)
    bad = CAPS.replace('expert = "gideon-hosts"\n', "", 1)
    with pytest.raises(C.ConfigError, match="missing field expert"):
        C.load(make_config(tmp_path, bad))


# ---------- arguments ----------

def test_missing_required_param_asks_instead_of_guessing(ex):
    out = run(ex, "t.read")
    assert out.status == "needs_clarification" and out.missing == ["n"]
    assert CALLS == []


def test_param_bounds_and_unknown_params(ex):
    assert run(ex, "t.read", {"n": "9"}).invalid.get("n")
    out = run(ex, "t.read", {"n": "2", "rm": "-rf"})
    assert out.status == "needs_clarification" and "rm" in out.invalid    # extra fields injected by the model are rejected
    assert CALLS == []


def test_relative_dates():
    cap = C.Capability(id="x", expert="gideon", title="", kind="read", status="enabled",
                       params=(C.Param(name="d", type="date", default="today"),))
    p, prob = normalize(cap, {}, today=date(2026, 10, 17))
    assert not prob and p["d"] == date(2026, 10, 17)
    p, _ = normalize(cap, {"d": "明天"}, today=date(2026, 10, 17))
    assert p["d"] == date(2026, 10, 18)


# ---------- status and identity ----------

def test_disabled_and_proposed_are_not_callable(ex):
    assert run(ex, "t.disabled").status == "rejected"
    assert run(ex, "t.proposed").status == "rejected"
    ex.allow_disabled = True
    assert run(ex, "t.disabled").status == "succeeded"       # dev mode can run implemented-but-unverified capabilities
    assert run(ex, "t.proposed").status == "rejected"         # proposed can never run


def test_unknown_principal_is_rejected_not_defaulted_to_owner(ex):
    # Red if: an unrecognized principal falls back to alex
    out = run(ex, "t.read", {"n": "1"}, who=("ha_user", "nobody"))
    assert out.status == "rejected" and CALLS == []


def test_ha_user_maps_to_sam(ex):
    out = run(ex, "t.read", {"n": "1"}, who=("ha_user", "ha-user-sam-example"))
    assert out.receipt.actor == "sam"


def test_mentioned_actors_by_alias():
    reg = C.load(REPO_CONFIG)
    got = [a.id for a in identity.mentioned_actors(reg, "把 Mia 周四的画画改到四点,老婆去接")]
    assert got == ["mia", "sam"]


# ---------- idempotency and read-back ----------

def test_write_requires_request_id(ex):
    assert run(ex, "t.write", {"name": "a"}).status == "rejected"
    assert CALLS == []


def test_same_request_id_never_reruns_side_effect(ex):
    # Red if: a retried voice command adds the calendar event twice
    a = run(ex, "t.write", {"name": "piano"}, rid="req-1")
    b = run(ex, "t.write", {"name": "piano"}, rid="req-1")
    assert a.status == b.status == "succeeded"
    assert b.receipt.replayed
    assert [c for c in CALLS if c[0] == "write"] == [("write", {"name": "piano"})]


def test_handler_receives_executor_store(ex):
    """Red if: Context no longer carries store (or `execute()` does not pass it) — handlers (e.g. `notify.owner_push`)
    could not consult receipts for content dedup / rate limiting and would fall back to a deletable local state file."""
    run(ex, "t.write_store", {"name": "x"}, rid="req-store")
    assert CALLS[-1] == ("store", ex.store)


def test_store_attempt_marks_survive_even_without_a_finished_receipt(tmp_path):
    """Red if: `mark_attempt` does not persist, or `count_attempts` filters capability / tag / time window wrongly — this
    table is independent of `receipts` and needs no receipt row (`notify.owner_push` uses it to record "this dispatch
    session already pushed once", written before the real call so it survives a crash)."""
    s = Store(tmp_path / "g.db")
    assert s.count_attempts("cap.x", "sid-1", since_iso="2026-01-01T00:00:00+00:00") == 0
    s.mark_attempt("cap.x", "sid-1")
    assert s.count_attempts("cap.x", "sid-1", since_iso="2026-01-01T00:00:00+00:00") == 1
    assert s.count_attempts("cap.y", "sid-1", since_iso="2026-01-01T00:00:00+00:00") == 0   # a different capability does not count
    assert s.count_attempts("cap.x", "sid-2", since_iso="2026-01-01T00:00:00+00:00") == 0   # a different tag does not count
    assert s.count_attempts("cap.x", "sid-1", since_iso="2099-01-01T00:00:00+00:00") == 0   # outside the window does not count


def test_store_recent_for_capability_filters_by_id_and_window(tmp_path):
    """Red if: the query does not filter by capability id (other capabilities' receipts mixed in) or the time window is reversed."""
    s = Store(tmp_path / "g.db")
    s.begin(request_id="a", capability="cap.x", kind="write", params={}, params_hash="h", actor="a", principal="p")
    s.finish("a", "succeeded")
    s.db.execute("update receipts set created_at=? where request_id=?", ("2026-01-01T00:00:00+00:00", "a"))
    s.begin(request_id="b", capability="cap.y", kind="write", params={}, params_hash="h", actor="a", principal="p")
    s.finish("b", "succeeded")
    s.db.execute("update receipts set created_at=? where request_id=?", ("2026-06-01T00:00:00+00:00", "b"))
    out = s.recent_for_capability("cap.x", since_iso="2026-01-01T00:00:00+00:00")
    assert [r.request_id for r in out] == ["a"]
    assert s.recent_for_capability("cap.x", since_iso="2026-02-01T00:00:00+00:00") == []


def test_request_id_reuse_with_different_params_is_rejected(ex):
    run(ex, "t.write", {"name": "piano"}, rid="req-2")
    assert run(ex, "t.write", {"name": "ballet"}, rid="req-2").status == "rejected"


def test_unverified_write_is_unknown_not_success(ex):
    # Red if: a handler that did not raise counts as success (rc=0 ≠ effective)
    out = run(ex, "t.write_unseen", {"name": "x"}, rid="req-3")
    assert out.status == "unknown"


def test_failure_before_effect_is_failed_after_is_unknown(ex):
    assert run(ex, "t.boom_before", rid="req-4").status == "failed"
    out = run(ex, "t.boom_after", rid="req-5")
    assert out.status == "unknown"
    again = run(ex, "t.boom_after", rid="req-5")             # outcome unknown → never rerun
    assert again.status == "unknown" and again.receipt.replayed
    assert [c[0] for c in CALLS].count("boom_after") == 1


def test_crash_leftover_running_write_becomes_unknown(tmp_path):
    st = Store(tmp_path / "s.db")
    st.begin(request_id="w", capability="c", kind="write", params={}, params_hash="h", actor="alex", principal="cli:alex")
    st.begin(request_id="r", capability="c", kind="read", params={}, params_hash="h", actor="alex", principal="cli:alex")
    assert st.recover_stale("9999-01-01T00:00:00+00:00") == 2
    assert st.get("w").status == "unknown" and st.get("r").status == "failed"


def test_runs_on_host_gate(ex):
    # Red if: it executes on a host where it must not run (e.g. a capability without keys on that machine)
    ex.host = "rusty"
    out = run(ex, "t.read", {"n": "1"})
    assert out.status == "rejected" and "only runs on mac" in out.message and CALLS == []
    ex.allow_any_host = True
    assert run(ex, "t.read", {"n": "1"}).status == "succeeded"


def test_enabled_without_runs_on_is_rejected(tmp_path):
    with pytest.raises(C.ConfigError, match="runs_on"):
        C.load(make_config(tmp_path, CAPS.replace('runs_on = ["mac"]\n', "", 1)))


def test_unknown_host_is_an_error_not_a_default(tmp_path, monkeypatch):
    from gideon import hostid
    monkeypatch.delenv("GIDEON_HOST_ID")
    monkeypatch.setattr(hostid.socket, "gethostname", lambda: "brand-new-box")
    with pytest.raises(hostid.HostUnknown):
        hostid.host_id(tmp_path / "none.toml")


def test_outbound_seal_blocks_ssh():
    import subprocess
    from tests.outbound import OutboundBlocked
    with pytest.raises(OutboundBlocked):
        subprocess.run(["ssh", "nas", "true"])


@pytest.mark.rule_fixture("testing.no-outbound")
def test_outbound_seal_blocks_pm2(monkeypatch):
    # Red if: pm2 is removed from BLOCKED_CMDS → tests without the _pm2_jlist stub run real pm2 and start a God Daemon
    # under tmp_path/pm2-home that is never reaped. nvm absolute paths / shell strings / deploy._pm2_jlist must all be blocked.
    import subprocess
    from gideon.dev import deploy as D
    from tests.outbound import OutboundBlocked
    for argv in (["/home/x/.nvm/versions/node/v22.0.0/bin/pm2", "jlist"], "pm2 jlist"):
        with pytest.raises(OutboundBlocked, match="God Daemon"):
            subprocess.run(argv, shell=isinstance(argv, str), capture_output=True)
    monkeypatch.setattr("shutil.which", lambda n, *a, **k: "/opt/fake/bin/pm2" if n == "pm2" else None)   # also reaches exec when pm2 is not installed locally
    with pytest.raises(OutboundBlocked):
        D._pm2_jlist()


def test_git_repo_env_from_hooks_is_cleared():
    # Removing the conftest block that clears GIT_DIR etc. / an incomplete list → red (pre-push real-git tests in a worktree would touch the real repo).
    import os
    import subprocess
    out = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True).stdout
    assert not [key for key in out.split() if key in os.environ]


def test_real_git_in_tmp_ignores_inherited_git_dir(tmp_path):
    # Red if: conftest does not clear GIT_DIR etc. → tests run with GIT_DIR set (pre-push from a worktree) and
    # `git -C <tmp> init/commit` in temp dirs operates on the GIT_DIR repo instead. A decoy repo is used as GIT_DIR for a child pytest here.
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    if os.environ.get("_GIDEON_INNER"):
        r = tmp_path / "inner"
        r.mkdir()
        subprocess.run(["git", "-C", str(r), "init", "-q"], check=True)
        assert (r / ".git").is_dir()
        return
    decoy = tmp_path / "decoy.git"
    subprocess.run(["git", "init", "-q", "--bare", str(decoy)], check=True)
    env = {**os.environ, "GIT_DIR": str(decoy), "_GIDEON_INNER": "1"}
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                        f"{__file__}::test_real_git_in_tmp_ignores_inherited_git_dir"],
                       cwd=root, env=env, capture_output=True, text=True)
    assert p.returncode == 0, p.stdout[-800:]
    hooks = (root / "githooks" / "pre-push").read_text()
    assert "unset $(git rev-parse --local-env-vars)" in hooks


def test_write_capability_is_refused_in_an_abandoned_round(tmp_path, monkeypatch):
    # Red if: a round abandoned on timeout in the message queue wakes up and still runs the next write
    import inspect

    from gideon.core import executor as EX
    src = inspect.getsource(EX.Executor.execute)
    assert src.index("turnlock.dead()") < src.index("self.store.begin(")
    assert "turnlock.pinned(), self._lock(cap.id)" in src
