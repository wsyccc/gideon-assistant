# -*- coding: utf-8 -*-
"""Expert required-reading hard gate: an expert session (mode=specialist) running `bin/gideon run` / `ssh managed-host`
before reading its index pack (.claude/agents/<id>.md) and the usage doc (feature card) of the capability it uses -> blocked.
The first half is pure-function tests with a fake Registry + synthetic tmp files; the end of the file has real-hook
end-to-end tests (like the domain coordination group in tests/test_rules.py: real config/, real hooks._main)."""
from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from gideon.config import Capability, Expert, Machine, Registry
from gideon.dev import expertgate as EG
from gideon.dev import hooks
from gideon.dev import rules as RL

ROOT = Path(__file__).resolve().parents[1]

CARD = """+++
id = "fakeha"
title = "t"
summary = "s"
expert = "gideon-ha"
paths = ["src/gideon/connectors/notify.py", "src/gideon/connectors/ha.py"]
design = ["docs/design/x.md"]
+++
body
"""


def _reg(mode: str = "specialist") -> Registry:
    experts = (
        Expert(id="gideon-ha", title="t", mode=mode, summary="s"),
        Expert(id="gideon-dev", title="t", mode="development", summary="s"),
        Expert(id="gideon", title="t", mode="daily", summary="s"),
    )
    caps = (
        Capability(id="notify.owner_push", expert="gideon-ha", title="x", kind="write", status="enabled",
                   handler="gideon.connectors.notify:owner_push"),
        Capability(id="ha.notify", expert="gideon-ha", title="x", kind="write", status="proposed"),  # no handler
    )
    machines = (
        Machine(id="ha", name="HA", ip="1.2.3.4", status="active", ssh="hassio@1.2.3.4"),
        Machine(id="other", name="Other", ip="1.2.3.5", status="active", ssh="other-host"),
    )
    return Registry(experts=experts, capabilities=caps, machines=machines, actors=())


@pytest.fixture
def eroot(tmp_path) -> Path:
    r = tmp_path / "repo"
    (r / ".claude" / "agents").mkdir(parents=True)
    (r / ".claude" / "agents" / "gideon-ha.md").write_text("# gideon-ha index\ncontent\n")
    (r / "docs" / "features").mkdir(parents=True)
    (r / "docs" / "features" / "fakeha.md").write_text(CARD)
    (r / "docs" / "design").mkdir(parents=True)
    (r / "docs" / "design" / "x.md").write_text("design doc\n")
    return r


# ---------- required / unread ----------

def test_required_empty_when_nothing_exists_on_disk(tmp_path):
    # Red when: gen never ran (common in synthetic repos) yet an unreadable file is required, deadlocking the gate
    need = dict(EG.required(tmp_path / "nope", "gideon-ha", "notify.owner_push", reg=_reg()))
    assert need == {}


def test_required_lists_existing_files_only(eroot):
    need = dict(EG.required(eroot, "gideon-ha", "notify.owner_push", reg=_reg()))
    assert ".claude/agents/gideon-ha.md" in need and "docs/features/fakeha.md" in need


def test_capability_without_handler_only_requires_index(eroot):
    need = dict(EG.required(eroot, "gideon-ha", "ha.notify", reg=_reg()))
    assert list(need) == [".claude/agents/gideon-ha.md"]


def test_unread_empty_after_marking_receipts(eroot):
    reg = _reg()
    rec = RL.Receipts(eroot, "s1")
    for f, _ in EG.required(eroot, "gideon-ha", "notify.owner_push", reg=reg):
        rec.mark(f)
    assert EG.unread(eroot, "s1", "gideon-ha", "notify.owner_push", reg=reg) == []


def test_unread_different_session_not_satisfied(eroot):
    reg = _reg()
    RL.Receipts(eroot, "s1").mark(".claude/agents/gideon-ha.md")
    missing = EG.unread(eroot, "s2", "gideon-ha", "notify.owner_push", reg=reg)
    assert missing  # another session never read it; still required


def test_changed_index_must_be_reread(eroot):
    reg = _reg()
    rec = RL.Receipts(eroot, "s1")
    for f, _ in EG.required(eroot, "gideon-ha", "notify.owner_push", reg=reg):
        rec.mark(f)
    (eroot / ".claude/agents/gideon-ha.md").write_text("# gideon-ha index\nchanged\n")
    missing = EG.unread(eroot, "s1", "gideon-ha", "notify.owner_push", reg=reg)
    assert any(f == ".claude/agents/gideon-ha.md" for f, _ in missing)


# ---------- violation (command level) ----------

def test_violation_blocks_own_write_capability_without_reading(eroot):
    # Red when: gideon-ha calling its own write capability passes without reading the index
    why = EG.violation("bin/gideon run notify.owner_push title=x", "gideon-ha", "s1", reg=_reg(), root=eroot)
    assert why and "gideon-ha session" in why and ".claude/agents/gideon-ha.md" in why


def test_violation_allows_after_reading_everything(eroot):
    reg = _reg()
    rec = RL.Receipts(eroot, "s1")
    for f, _ in EG.required(eroot, "gideon-ha", "notify.owner_push", reg=reg):
        rec.mark(f)
    assert EG.violation("bin/gideon run notify.owner_push title=x", "gideon-ha", "s1", reg=reg, root=eroot) == ""


def test_violation_allows_capability_without_card_once_index_read(eroot):
    reg = _reg()
    RL.Receipts(eroot, "s1").mark(".claude/agents/gideon-ha.md")
    assert EG.violation("bin/gideon run ha.notify title=x", "gideon-ha", "s1", reg=reg, root=eroot) == ""


def test_missing_files_on_disk_not_gated(tmp_path):
    # Red when: gen not yet run / no covering card (common in synthetic fixtures) still blocks, pretending to guard something that doesn't exist
    r = tmp_path / "bare"
    r.mkdir()
    assert EG.violation("bin/gideon run notify.owner_push", "gideon-ha", "s1", reg=_reg(), root=r) == ""


@pytest.mark.parametrize("mode", ["daily", "development"])
def test_non_specialist_expert_not_gated(eroot, mode):
    assert EG.violation("bin/gideon run notify.owner_push", "gideon-ha", "s1", reg=_reg(mode), root=eroot) == ""


def test_main_session_not_gated(eroot):
    assert EG.violation("bin/gideon run notify.owner_push", None, "s1", reg=_reg(), root=eroot) == ""


def test_unknown_capability_id_not_gated(eroot):
    reg = _reg()
    RL.Receipts(eroot, "s1").mark(".claude/agents/gideon-ha.md")
    assert EG.violation("bin/gideon run no.such.cap", "gideon-ha", "s1", reg=reg, root=eroot) == ""


def test_ssh_to_managed_host_requires_index(eroot):
    reg = _reg()
    cmd = "ssh hassio@1.2.3.4 cat /config/configuration.yaml"
    assert EG.violation(cmd, "gideon-ha", "s1", reg=reg, root=eroot) != ""
    RL.Receipts(eroot, "s1").mark(".claude/agents/gideon-ha.md")
    assert EG.violation(cmd, "gideon-ha", "s1", reg=reg, root=eroot) == ""


def test_ssh_to_unmanaged_host_not_gated(eroot):
    assert EG.violation("ssh other-host cat /x", "gideon-ha", "s1", reg=_reg(), root=eroot) == ""


# ---------- render_pack (used by the CLI) ----------

def test_render_pack_lists_files_and_prints_bodies(eroot):
    text, pack = EG.render_pack(eroot, "gideon-ha", "notify.owner_push", reg=_reg())
    assert set(pack) == {".claude/agents/gideon-ha.md", "docs/features/fakeha.md"}
    assert "===== .claude/agents/gideon-ha.md =====" in text and "===== docs/features/fakeha.md =====" in text


def test_render_pack_unknown_expert_raises(eroot):
    with pytest.raises(EG.ExpertGateError):
        EG.render_pack(eroot, "no-such-expert", reg=_reg())


def test_render_pack_nothing_to_read_raises(tmp_path):
    r = tmp_path / "bare"
    r.mkdir()
    with pytest.raises(EG.ExpertGateError):
        EG.render_pack(r, "gideon-ha", reg=_reg())


# ---------- budget_problems ----------

def test_budget_flags_missing_index():
    problems = EG.budget_problems(Path("/nonexistent-root-xyz"), reg=_reg())
    assert any("index not generated" in p for p in problems)


def test_budget_flags_oversize_index(eroot):
    (eroot / ".claude/agents/gideon-ha.md").write_text("x" * (EG.INDEX_MAX_BYTES + 1))
    problems = EG.budget_problems(eroot, reg=_reg())
    assert any("gideon-ha.md" in p and "expert index pack cap" in p for p in problems)


def test_budget_flags_oversize_capability_doc(eroot):
    (eroot / "docs/features/fakeha.md").write_text(CARD + "x" * EG.CAPABILITY_DOC_MAX_BYTES)
    problems = EG.budget_problems(eroot, reg=_reg())
    assert any("fakeha.md" in p and "usage doc" in p for p in problems)


def test_budget_flags_combined_overflow_even_when_each_within_own_cap(eroot):
    # Red when: neither exceeds its own cap but the combined "index + one capability" budget is exceeded and not caught
    (eroot / ".claude/agents/gideon-ha.md").write_text("x" * (EG.INDEX_MAX_BYTES - 500))
    (eroot / "docs/features/fakeha.md").write_text(CARD + "x" * (EG.CAPABILITY_DOC_MAX_BYTES - 1500))
    n = (eroot / ".claude/agents/gideon-ha.md").stat().st_size
    cn = (eroot / "docs/features/fakeha.md").stat().st_size
    assert n <= EG.INDEX_MAX_BYTES and cn <= EG.CAPABILITY_DOC_MAX_BYTES and n + cn > EG.COMBINED_MAX_BYTES
    problems = EG.budget_problems(eroot, reg=_reg())
    assert any("notify.owner_push" in p and "combined cap" in p for p in problems)


def test_budget_ignores_non_specialist_experts(eroot):
    # gideon-dev / gideon don't get .claude/agents/<id>.md in this synthetic repo and must not be reported as "index not generated"
    problems = EG.budget_problems(eroot, reg=_reg())
    assert not any("gideon-dev" in p or p.startswith("gideon:") for p in problems)


# ---------- expert sessions may not delete / edit their own index pack (a bypass found in review) ----------

def test_specialist_session_blocked_from_editing_own_index_file():
    # Red when: a gideon-ha session can edit / delete .claude/agents/gideon-ha.md directly, sneaking past "missing file means not required"
    target = str(ROOT / ".claude/agents/gideon-ha.md")
    rc, msg = hooks.coord_gate({"session_id": "ha-tamper", "agent_type": "gideon-ha"}, [target])
    assert rc == 2 and ".claude/agents/gideon-ha.md" in msg


def test_dev_session_can_still_edit_index_file():
    target = str(ROOT / ".claude/agents/gideon-ha.md")
    assert hooks.coord_gate({"session_id": "dev-tamper", "agent_type": "gideon-dev"}, [target]) == (0, "")


def test_specialist_session_rm_via_bash_also_blocked():
    cmd = f"rm {ROOT}/.claude/agents/gideon-ha.md"
    rc, msg = hooks.bash_pre_write("ha-tamper-2", cmd, str(ROOT),
                                   data={"session_id": "ha-tamper-2", "agent_type": "gideon-ha"})
    assert rc == 2 and ".claude/agents/gideon-ha.md" in msg


# ---------- real-repo regression lock (size caps; real-repo counterpart of test_over_budget_detected in features.py) ----------

def test_real_specialist_budgets_all_within_limits():
    # Red when: a new knowledge card / capability usage doc pushes one of the 7 experts over a cap unnoticed
    assert EG.budget_problems(ROOT) == []


# ---------- real-hook end to end (like the domain coordination group in test_rules.py: real config/, synthetic .claude/agents + feature cards) ----------

@pytest.fixture
def hook_repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    shutil.copytree(ROOT / "config", r / "config")
    (r / ".claude" / "agents").mkdir(parents=True)
    (r / ".claude" / "agents" / "gideon-ha.md").write_text("# gideon-ha index (test)\n")
    (r / "docs" / "features").mkdir(parents=True)
    (r / "docs" / "features" / "fakeha.md").write_text(CARD)
    (r / "docs" / "design").mkdir(parents=True)
    (r / "docs" / "design" / "x.md").write_text("design\n")
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    return r


def _feed(monkeypatch, event, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks._main(event)


RUN_NOTIFY = "bin/gideon run notify.owner_push title=x"


def test_ha_session_blocked_from_own_write_capability_before_reading_index(hook_repo, monkeypatch, capsys):
    # Acceptance: a gideon-ha session running a write capability without reading the index is blocked
    sess = {"session_id": "ha-eg-1", "agent_type": "gideon-ha", "cwd": str(hook_repo),
            "tool_input": {"command": RUN_NOTIFY}}
    assert _feed(monkeypatch, "pre-bash", sess) == 2
    err = capsys.readouterr().err
    assert "expert reading gate" in err and "notify.owner_push" in err and ".claude/agents/gideon-ha.md" in err


def test_ha_session_allowed_after_reading_index_and_capability_doc(hook_repo, monkeypatch):
    # Acceptance: passes after reading
    sess = {"session_id": "ha-eg-2", "agent_type": "gideon-ha", "cwd": str(hook_repo),
            "tool_input": {"command": RUN_NOTIFY}}
    rec = RL.Receipts(hook_repo, "ha-eg-2")
    rec.mark(".claude/agents/gideon-ha.md")
    rec.mark("docs/features/fakeha.md")
    assert _feed(monkeypatch, "pre-bash", sess) == 0


def test_dev_session_not_gated_by_expert_reading_gate(hook_repo, monkeypatch):
    # Dev sessions (live verification of new capabilities is their job) are exempt from this gate, even without ever reading the index
    sess = {"session_id": "dev-eg-1", "agent_type": "gideon-dev", "cwd": str(hook_repo),
            "tool_input": {"command": RUN_NOTIFY}}
    assert _feed(monkeypatch, "pre-bash", sess) == 0


RUN_READ = "bin/gideon run ha.entity_state entity_id=person.alex"


def test_codex_pre_and_qwen_pre_never_identify_as_specialist(hook_repo, monkeypatch):
    # Codex / Qwen hook input has no agent_type, so expert_of is always None (main-session treatment) — this gate can't see them,
    # not because they're specially allowed but because they're never judged as expert sessions (docs/dev/agents.md). Verified
    # with a read capability (a write capability would first be blocked by the domain coordination gate as "main session can't call others' write capabilities").
    payload = {"session_id": "cx-eg-1", "cwd": str(hook_repo), "tool_input": {"command": ["bash", "-lc", RUN_READ]}}
    assert _feed(monkeypatch, "codex-pre", payload) == 0
    payload2 = {"session_id": "qw-eg-1", "cwd": str(hook_repo), "tool_name": "run_shell_command",
                "tool_input": {"command": RUN_READ}}
    assert _feed(monkeypatch, "qwen-pre", payload2) == 0


# ---------- CLI: `gideon-dev expert context|check` (Codex / Qwen record receipts this way) ----------

def test_cli_expert_context_prints_pack_and_records_receipt(hook_repo, capsys):
    from gideon.dev import cli
    assert cli.main(["expert", "context", "--session", "cx-1", "--expert", "gideon-ha",
                     "--capability", "notify.owner_push"]) == 0
    out = capsys.readouterr().out
    assert "===== .claude/agents/gideon-ha.md =====" in out and "===== docs/features/fakeha.md =====" in out
    assert "receipts recorded: session cx-1" in out
    rec = RL.Receipts(hook_repo, "cx-1")
    assert rec.has(".claude/agents/gideon-ha.md") and rec.has("docs/features/fakeha.md")


def test_cli_expert_context_list_only_does_not_record(hook_repo, capsys):
    from gideon.dev import cli
    assert cli.main(["expert", "context", "--list", "--session", "cx-2", "--expert", "gideon-ha"]) == 0
    assert "=====" not in capsys.readouterr().out
    assert not RL.Receipts(hook_repo, "cx-2").has(".claude/agents/gideon-ha.md")


def test_cli_expert_context_unknown_expert_fails(hook_repo, capsys):
    from gideon.dev import cli
    assert cli.main(["expert", "context", "--expert", "no-such-expert"]) == 1
    assert "unregistered expert" in capsys.readouterr().err


def test_cli_expert_check_reports_real_repo_clean(monkeypatch):
    from gideon.dev import cli
    monkeypatch.setattr(hooks.C, "REPO_ROOT", ROOT)
    assert cli.main(["expert", "check"]) == 0


def test_violation_reads_registry_only_for_capability_or_ssh(monkeypatch, tmp_path):
    # Red when: expert sessions read the whole registry for every command — with a broken registry (field type error) even echo / cp raise,
    #          which used to fail the hook open and skip the write gates too; or an unreadable registry at `gideon run` / ssh is swallowed and passes
    from gideon import config as C

    def broken(*_a, **_k):
        raise C.ConfigError("malformed registry: TypeError")
    monkeypatch.setattr(C, "load", broken)
    for cmd in ("echo hi", "cp /tmp/x .claude/settings.json", "ls config && cat x"):
        assert EG.violation(cmd, "gideon-ha", "s1", root=tmp_path) == "", cmd
    for cmd in ("bin/gideon run ha.entity_state entity_id=x", "ssh nas 'cat /tmp/x'"):
        with pytest.raises(C.ConfigError):
            EG.violation(cmd, "gideon-ha", "s1", root=tmp_path)
    # Not a specialist (`gideon`, the daily butler): passes after checking only the expert registry; reading the whole registry first would let a broken capability registry block it falsely
    for cmd in ("bin/gideon run ha.entity_state entity_id=x", "ssh nas 'cat /tmp/x'"):
        assert EG.violation(cmd, "gideon", "s1", root=tmp_path) == "", cmd
