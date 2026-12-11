# -*- coding: utf-8 -*-
"""Domain coordination gate: the main session / a session of another expert's domain calling `bin/gideon run` write
capabilities or making non-read-only changes over ssh on a managed host -> blocked, pointing to `bin/gideon-dev ask <expert>`. Pure-function tests with a fake Registry; the real config/ is not read."""
from __future__ import annotations

from gideon.config import Capability, Machine, Registry
from gideon.dev import domaingate as DG


def _reg() -> Registry:
    caps = (
        Capability(id="calendar.create_event", expert="gideon-calendar", title="x", kind="write", status="disabled"),
        Capability(id="calendar.events", expert="gideon-calendar", title="x", kind="read", status="enabled"),
        Capability(id="ha.notify", expert="gideon-ha", title="x", kind="write", status="proposed"),
    )
    machines = (
        Machine(id="ha", name="HA", ip="10.0.1.252", status="active", ssh="hassio@10.0.1.252"),
        Machine(id="nas", name="NAS", ip="10.0.1.5", status="active", ssh="nas"),
        Machine(id="rusty", name="Rusty", ip="10.0.1.8", status="active", ssh="rusty"),
        Machine(id="server", name="server", ip="10.0.1.6", status="active", ssh="server-remote"),
        Machine(id="ubuntu4", name="Ubuntu4", ip="10.0.1.4", status="active", ssh="alex@10.0.1.4"),
    )
    return Registry(experts=(), capabilities=caps, machines=machines, actors=())


# ---- bin/gideon run ----

def test_main_session_blocked_from_write_capability():
    # Red when: the main session (expert=None) running another expert's write capability isn't blocked
    why = DG.violation("bin/gideon run calendar.create_event title=x date=2026-11-01 start=08:00", None, reg=_reg())
    assert "calendar.create_event" in why and "ask gideon-calendar" in why and "main session" in why


def test_owning_expert_allowed():
    # Red when: a gideon-calendar session running its own calendar.create_event is falsely blocked
    assert DG.violation("bin/gideon run calendar.create_event title=x", "gideon-calendar", reg=_reg()) == ""


def test_other_expert_blocked_and_pointed_at_owner():
    # Red when: a gideon-ha session running calendar.create_event (another expert's write capability) isn't blocked, or isn't pointed to the right expert
    why = DG.violation("bin/gideon run calendar.create_event title=x", "gideon-ha", reg=_reg())
    assert "ask gideon-calendar" in why and "gideon-ha session" in why


def test_read_capability_always_allowed():
    # Red when: read capabilities (status queries) are blocked by this gate
    assert DG.violation("bin/gideon run calendar.events", None, reg=_reg()) == ""
    assert DG.violation("bin/gideon run calendar.events", "gideon-ha", reg=_reg()) == ""


def test_daily_gideon_may_call_any_write_capability():
    # Red when: gideon (the daily butler, whose job is calling registered capabilities) is blocked calling another expert's write capability
    assert DG.violation("bin/gideon run ha.notify title=x", "gideon", reg=_reg()) == ""


def test_unknown_capability_id_not_gated():
    # Red when: a misspelt / unregistered capability id is "blocked because not found" (unrecognized should pass, not pretend to block)
    assert DG.violation("bin/gideon run no.such.cap", None, reg=_reg()) == ""


def test_dispatch_run_is_not_gideon_run():
    # Red when: the run in `gideon-dev dispatch run <id>` is mistaken for `gideon run <capability>`
    assert DG.violation("bin/gideon-dev dispatch run bl-1", None, reg=_reg()) == ""


def test_run_flag_before_capability_id_skipped():
    # Red when: a value-taking flag like `--request-id`/`--as` between run and the capability id is taken as the capability id
    why = DG.violation("bin/gideon run --request-id abc calendar.create_event title=x", None, reg=_reg())
    assert "calendar.create_event" in why


# ---- ssh to managed hosts ----

def test_main_session_ssh_write_to_managed_host_blocked():
    # Red when: the main session making changes (sed -i) over ssh on HA isn't blocked
    why = DG.violation("ssh hassio@10.0.1.252 'sed -i s/x/y/ /config/configuration.yaml'", None, reg=_reg())
    assert "ask gideon-ha" in why and "hassio@10.0.1.252" in why


def test_main_session_ssh_read_to_managed_host_allowed():
    # Red when: pure queries (cat) are blocked as writes (false positive)
    assert DG.violation("ssh hassio@10.0.1.252 'cat /config/configuration.yaml'", None, reg=_reg()) == ""
    assert DG.violation("ssh nas 'ha core check'", None, reg=_reg()) == ""


def test_owning_expert_ssh_write_allowed():
    # Red when: a gideon-ha session making changes on its own HA over ssh is blocked
    assert DG.violation("ssh hassio@10.0.1.252 'systemctl restart homeassistant'", "gideon-ha", reg=_reg()) == ""


def test_other_expert_ssh_write_blocked():
    # Red when: a gideon-calendar session making changes over ssh on rusty (owned by gideon-hosts) isn't blocked
    why = DG.violation("ssh rusty 'rm -rf /tmp/x'", "gideon-calendar", reg=_reg())
    assert "ask gideon-hosts" in why


def test_daily_gideon_ssh_write_still_blocked():
    # Red when: gideon's (daily butler) "capability calls pass" exception leaks to ssh — direct SSH is in its not_owns, so it doesn't apply
    why = DG.violation("ssh nas 'rm -rf /tmp/x'", "gideon", reg=_reg())
    assert "ask gideon-nas" in why


def test_unmanaged_host_not_gated():
    # Red when: machines outside MACHINE_EXPERT (currently only ha/nas/rusty/server) are falsely blocked
    assert DG.violation("ssh alex@10.0.1.4 'rm -rf /tmp/x'", None, reg=_reg()) == ""


def test_unknown_ssh_host_not_gated():
    # Red when: an ssh target not in machines.toml (unrecognized) is hard-blocked
    assert DG.violation("ssh some-random-host 'rm -rf /tmp/x'", None, reg=_reg()) == ""


def test_segment_split_catches_ssh_after_other_command():
    # Red when: an unrelated command before `&&`/`;` skews things so the real ssh write after it is missed
    why = DG.violation("cd /tmp && ssh nas 'rm -rf /tmp/x'", None, reg=_reg())
    assert "ask gideon-nas" in why


def test_quoted_ampersand_in_remote_command_not_split():
    # Red when: splitting `&&` by regex on the raw string splits the quoted `ssh nas 'cd /x && rm y'` apart and `rm` is missed
    # (splitting raw strings is inherently fooled by quotes, unlike splitting tokens)
    why = DG.violation("ssh nas 'cd /x && rm y'", None, reg=_reg())
    assert "ask gideon-nas" in why


def test_operator_without_surrounding_whitespace_still_splits():
    # `shlex.split` only splits on whitespace by default, so `&&` without spaces as in `cd /tmp&&ssh nas 'rm -rf x'`
    # isn't split and the real ssh write after it is missed
    why = DG.violation("cd /tmp&&ssh nas 'rm -rf x'", None, reg=_reg())
    assert "ask gideon-nas" in why
    why2 = DG.violation("true;bin/gideon run calendar.create_event title=x", None, reg=_reg())
    assert "ask gideon-calendar" in why2


def test_looks_like_write_heuristic():
    assert DG.looks_like_write("rm -rf /tmp/x")
    assert DG.looks_like_write("echo x > /etc/foo")
    assert DG.looks_like_write("systemctl restart homeassistant")
    assert not DG.looks_like_write("cat /etc/foo")
    assert not DG.looks_like_write("ha core check")
    assert not DG.looks_like_write("")


def test_unrelated_command_not_gated():
    # Red when: ordinary local commands (not gideon run / ssh) are misjudged
    assert DG.violation("ls -la", None, reg=_reg()) == ""
    assert DG.violation("git status", None, reg=_reg()) == ""


# ---- a session's expert may use its own service dirs / devices on server ----

def _svcs():
    from gideon.dev.deploy import Service
    return [Service(id="ck", title="x", owner="gideon-android", host="server", kind="cron",
                    command="bash services/android_checkin/auto_checkin/alex/gate.sh",
                    log="~/services/android-checkin/state/cron_gate.log"),
            Service(id="other", title="x", owner="gideon-muse", host="server", kind="cron",
                    command="bash services/photo_backup/x.sh", log="~/services/photo-backup/a.log")]


def test_android_own_service_dir_and_adb_allowed_on_server():
    # Red when: gideon-android reading its own lock_pin / typing via adb on server is judged as gideon-ubuntu's domain and blocked
    c1 = "ssh server-remote 'cat ~/services/android-checkin/lock_pin.txt > /tmp/x'"
    c2 = "ssh server-remote 'adb shell input text 1234 2>/dev/null; echo hi > /tmp/y'"
    assert DG.violation(c1, "gideon-android", reg=_reg(), services=_svcs()) == ""
    assert DG.violation(c2, "gideon-android", reg=_reg(), services=_svcs()) == ""


def test_android_other_service_on_server_still_blocked():
    # Red when: the allowance overflows — gideon-android changing other services' dirs, mixed commands, or other experts touching the check-in dir aren't blocked
    for cmd, who in [("ssh server-remote 'rm -rf ~/services/photo-backup/x'", "gideon-android"),
                     ("ssh server-remote 'rm ~/services/android-checkin/a ~/services/photo-backup/b'", "gideon-android"),
                     ("ssh server-remote 'rm ~/services/android-checkin/a'", "gideon-muse"),
                     ("ssh server-remote 'rm -rf /etc/foo'", "gideon-android")]:
        assert "ask gideon-ubuntu" in DG.violation(cmd, who, reg=_reg(), services=_svcs()), cmd


def test_rusty_owned_by_hosts():
    # Red when: rusty's ownership reverts to gideon-android (Android moved off it), blocking gideon-hosts sessions' ssh changes on rusty
    assert DG.MACHINE_EXPERT["rusty"] == "gideon-hosts"
    assert DG.violation("ssh rusty 'rm -rf /tmp/x'", "gideon-hosts", reg=_reg()) == ""


def test_registry_read_only_where_needed(monkeypatch):
    # Red when: commands not touching capabilities / read-only ssh / interactive main-session ssh still read the whole registry —
    #          with a broken registry (field type error) they also get blocked as "registry unreadable" or raise; or when the
    #          registry really is needed (`gideon run`, ssh changes) an unreadable one is swallowed and passes (should raise ConfigError for hooks.bash_violation to fail closed)
    import pytest
    from gideon import config as C

    def broken(*_a, **_k):
        raise C.ConfigError("malformed registry: TypeError")
    monkeypatch.setattr(C, "load", broken)
    for cmd in ("echo hi", "ls config && cat x", "ssh nas 'cat /tmp/x'", "ssh hassio@10.0.1.252 'ha core check'"):
        assert DG.violation(cmd, "gideon-ha") == "" and DG.ssh_writes(cmd) == [], cmd
    assert DG.violation("ssh nas 'rm -f /tmp/x'", None, allow_ssh=True) == ""
    for call in (lambda: DG.violation("bin/gideon run ha.entity_state entity_id=x", None),
                 lambda: DG.violation("ssh nas 'rm -f /tmp/x'", "gideon-ha"),
                 lambda: DG.ssh_writes("ssh nas 'rm -f /tmp/x'")):
        with pytest.raises(C.ConfigError):
            call()
