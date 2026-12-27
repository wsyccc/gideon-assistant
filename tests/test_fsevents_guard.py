# -*- coding: utf-8 -*-
"""friday's fseventsd watchdog (docs/design/fsevents-guard.md).

Commands / clock / push are all fake: any command outside the whitelist = red test (the fake host raises).
"""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from gideon import notifycat
from gideon.adapters import flowgraph as FG
from gideon.dev.deploy import load_services
from gideon.hostguard import fsevents as F
from gideon.hostguard import fsevents_flow as FF

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "design" / "fsevents-guard.md"
# Chinese by design: alert texts and grant-check reasons go into pushes.
T0 = 1797883200.0          # 2026-12-21 12:00 local (past the 8:00 digest hour)

GOOD = """Matching Defaults entries for alex on kings-Mac-Mini:
    env_reset, !log_allowed

User alex may run the following commands on kings-Mac-Mini:
    (ALL) ALL
    (root) NOPASSWD: /usr/local/sbin/devharness-gui
    (root) NOPASSWD: /usr/bin/killall fseventsd
"""


class Host:
    """Fake friday: the ps / sudo -l / sudo killall commands, anything else raises."""

    def __init__(self, mb=5000.0, pid=100, cpu=85.0, grant=GOOD, kill_rc=0, kill_works=True, ps_rc=0, gone=False, drop_at=0, shrink_only=False, user="root"):
        self.drop_at, self.ps_calls, self.shrink_only, self.user = drop_at, 0, shrink_only, user
        self.mb, self.pid, self.cpu, self.grant = mb, pid, cpu, grant
        self.kill_rc, self.kill_works, self.ps_rc, self.gone = kill_rc, kill_works, ps_rc, gone
        self.calls: list[tuple] = []
        self.kills = 0
        self.after_kill_mb = 8.0

    def run(self, argv, timeout=0):
        argv = tuple(argv)
        self.calls.append(argv)
        if argv == F.PS_ARGV:
            self.ps_calls += 1
            if self.drop_at and self.ps_calls >= self.drop_at:
                self.mb = 200.0                              # from read number drop_at on the size falls back (already down at recheck)
            if self.ps_rc:
                return self.ps_rc, "", "ps: boom"
            if self.gone:
                return 0, "root 1 100 0.0 00:10 /sbin/launchd\n", ""
            return 0, (f"root     1   100   0.0   00:10 /sbin/launchd\n{self.user:8s} {self.pid:5d} {int(self.mb * 1024)} {self.cpu} 11:57:09 "
                       "/System/Library/Frameworks/CoreServices.framework/Versions/A/Frameworks/FSEvents.framework/"
                       "Versions/A/Support/fseventsd\n"), ""
        if argv == F.SUDO_LIST_ARGV:
            return 0, self.grant, ""
        if argv == F.SUDO_ARGV:
            self.kills += 1
            if self.kill_rc == 0 and self.kill_works:
                self.pid += 1
                self.mb = self.after_kill_mb
            elif self.shrink_only:
                self.mb = self.after_kill_mb                  # same process (pid unchanged), it just shrank by itself
            return self.kill_rc, "", "sudo: a password is required" if self.kill_rc else ""
        raise AssertionError(f"command that must not run: {argv}")


class Rig:
    def __init__(self, tmp_path, host=None, **conf):
        self.host = host or Host()
        self.t = T0
        self.pushes: list[tuple] = []
        self.push_status = "succeeded"
        self.sleeps: list[float] = []
        base = dict(armed=True, threshold_mb=1024, rounds=3, healthy_mb=64, max_restarts_per_day=3, cooldown_min=30,
                    wait_s=6, poll_s=2, digest_hour=8)
        base.update(conf)
        self.store = F.Store(tmp_path / "guard")
        self.env = FF.Env(conf=F.Conf(**base), store=self.store, run=self.host.run, now=lambda: self.t,
                          sleep=self.sleeps.append, push=self._push)

    def _push(self, title, body, category, rid):
        self.pushes.append((title, body, category, rid))
        return self.push_status

    def tick(self, advance=120):
        self.t += advance
        return FF.run_round(self.env)

    def alerts(self):
        return [p for p in self.pushes if p[2] == F.CATEGORY_ALERT]

    def digests(self):
        return [p for p in self.pushes if p[2] == F.CATEGORY_DIGEST]

    def history(self, kind=None):
        return [e for e in self.store.events() if kind is None or e.get("kind") == kind]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


# ---------------------------------------------------------------- reading processes / config

def test_parse_ps_takes_exact_name_and_converts_kb():
    # Red if: substring matching (fseventsd_helper etc.) or KB taken as MB
    text = ("root   106 10752   0.0 11:57:09 /x/Support/fseventsd\n"
            "root   107 99999   9.0 00:05 /x/fseventsd_helper\n"
            "garbage line\n"
            "root   108 3145728 71.5 1-02:03:04 fseventsd\n"
            "alex   109 9999999 99.0 00:05 /tmp/fseventsd\n")
    p = F.parse_ps(text)
    assert (p.pid, round(p.rss_mb), p.cpu, p.etime_s) == (108, 3072, 71.5, 86400 + 2 * 3600 + 3 * 60 + 4)
    assert F.parse_ps("root 1 100 0.0 00:10 /sbin/launchd\n") is None
    assert F.parse_ps("alex 109 9999999 99.0 00:05 /tmp/fseventsd\n") is None      # a normal user's process with the same name does not count


def test_read_proc_ps_failure_is_an_error_not_missing_process():
    # Red if: a ps failure is taken as "process gone" → the watchdog goes silently blind
    with pytest.raises(F.GuardError):
        F.read_proc(Host(ps_rc=1).run)


def test_non_root_namesake_is_not_the_system_daemon(tmp_path):
    # Red if: a normal user starts a big process called fseventsd and the watchdog killalls the healthy system one
    r = Rig(tmp_path, Host(user="alex"))
    _over(r, 4)
    assert r.host.kills == 0 and r.history("gone")


def test_real_config_is_valid_and_guarded():
    # Red if: an absurd config (threshold too low / 1 beat / cooldown too short) passes the self-check
    c = F.load_conf()
    assert (c.threshold_mb, c.rounds, c.max_restarts_per_day) == (1024, 3, 3)
    for bad in (dict(threshold_mb=100), dict(rounds=1), dict(cooldown_min=1), dict(max_restarts_per_day=0)):
        with pytest.raises(F.GuardError):
            F.check_conf(F.Conf(**{**c.__dict__, **bad}))
    d = F.load_conf(threshold_mb=5)                      # a drill relaxes only the threshold and beat count
    assert (d.threshold_mb, d.rounds) == (5, 1)
    with pytest.raises(F.GuardError):
        F.load_conf(threshold_mb=0)


# ---------------------------------------------------------------- grant check

@pytest.mark.parametrize("listing,frag", [
    (GOOD, ""),
    (GOOD.replace("    (root) NOPASSWD: /usr/bin/killall fseventsd\n", ""), "没有"),
    (GOOD + "    (root) NOPASSWD: /usr/bin/killall *\n", "盖过"),                       # a wildcard entry afterwards
    (GOOD + "    (ALL) ALL\n", "盖过"),                                                  # a later ALL requires a password
    (GOOD.replace("    (ALL) ALL\n", "    (ALL) ALL\n    (root) NOPASSWD: /usr/bin/killall *\n"), "比约定宽"),
    (GOOD.replace("killall fseventsd", "killall fseventsd, /bin/ls"), ""),             # comma list: the verbatim entry remains after splitting
    (GOOD + "    (root) NOPASSWD: /usr/bin/killall fsevents\\, mds\n", "看不懂"),
    (GOOD + "    (root) NOPASSWD: /usr/bin/kil?all fseventsd\n", "盖过"),                  # ? wildcard in the path
    (GOOD + "    (root) NOPASSWD: !/usr/bin/killall fseventsd\n", "盖过"),                # a later negation cancels the grant
    (GOOD.replace("    (ALL) ALL\n", "    (ALL) ALL\n    (root) NOPASSWD: /usr/bin/[a-z]*\n"), "比约定宽"),   # character class wildcard
])
def test_grant_problem(listing, frag):
    # Red if: the grant check becomes a one-line grep (ignoring a later entry overriding / wildcards / ALL)
    why = F.grant_problem(listing)
    assert (why == "") if not frag else (frag in why)


def test_sudoers_text_is_pinned_and_doc_commands_match():
    # Red if: the grant file content / command changes without the docs command block (Alex reads the docs)
    assert F.SUDOERS_TEXT.endswith("alex ALL=(root) NOPASSWD: /usr/bin/killall fseventsd\n")
    assert F.SUDO_ARGV == ("sudo", "-n", "/usr/bin/killall", "fseventsd")
    doc = (ROOT / "docs" / "design" / "fsevents-guard-sudoers.md").read_text(encoding="utf-8")
    assert "```sh\n" + F.INSTALL_CMDS + "\n```" in doc
    assert F.UNINSTALL_CMD in doc and F.GRANT_LINE in doc and F.VERIFY_CMD in doc


# ---------------------------------------------------------------- consecutive beats / threshold

def test_needs_consecutive_rounds_over_threshold(rig):
    # Red if: one over-limit beat restarts / a dip does not reset the count
    assert rig.tick()["over_n"] == 1 and rig.tick()["over_n"] == 2
    rig.host.mb = 300                                   # back under the threshold: reset
    assert rig.tick()["over_n"] == 0
    rig.host.mb = 5000
    rig.tick()
    rig.tick()
    assert rig.host.kills == 0
    rig.tick()                                          # third consecutive beat over
    assert rig.host.kills == 1


def test_below_threshold_never_restarts(rig):
    # Red if: the threshold comparison is reversed / CPU is used as the criterion
    rig.host.mb, rig.host.cpu = 900, 100.0
    for _ in range(6):
        rig.tick()
    assert rig.host.kills == 0 and rig.pushes == []


def test_missing_process_is_quiet(tmp_path):
    # Red if: a missing process (launchd restart gap) counts as a fault / restart
    r = Rig(tmp_path, Host(gone=True))
    r.tick()
    assert r.host.kills == 0 and r.pushes == [] and r.history("gone")


# ---------------------------------------------------------------- restart and readback

def _over(rig, n=3):
    out = {}
    for _ in range(n):
        out = rig.tick()
    return out


def test_happy_restart_is_readback_confirmed_and_only_in_digest(rig):
    # Red if: success also DMs Alex / readback ignores the new pid / the command is not the fixed one
    _over(rig)
    sudo_calls = [c for c in rig.host.calls if c[0] == "sudo" and c != F.SUDO_LIST_ARGV]
    assert rig.host.kills == 1 and sudo_calls == [F.SUDO_ARGV]
    ev = rig.history("restart_ok")
    assert len(ev) == 1 and ev[0]["old"]["pid"] == 100 and ev[0]["new"]["pid"] == 101 and ev[0]["new"]["mb"] == 8.0
    assert "claim" not in rig.store.load() and rig.store.load()["over"] == 0
    assert rig.alerts() == []                                              # success sends no DM
    assert rig.digests() == []                                             # today's digest already ran before this beat (empty, not sent), held until tomorrow
    rig.tick(86400)
    assert len(rig.digests()) == 1 and "自动重启 1 次" in rig.digests()[0][0]
    rig.tick()
    assert len(rig.digests()) == 1                                         # not resent on the same day


def test_restart_refused_when_volume_not_over_at_recheck(rig):
    # Red if: it acts on the previous beat's number: must refuse when the size has dropped at recheck, sudo never called
    rig.host.mb = 200
    out = FF.Guard(rig.env).restart({"proc": {"mb": 5000}})
    assert out == {"restart": "refused"} and rig.host.kills == 0
    assert rig.store.load()["over"] == 0 and rig.history("restart_refused")[0]["why"].startswith("recheck: size not over the threshold")
    assert not rig.store.load().get("restarts")


def test_restart_refused_when_ps_unreadable_at_recheck(rig):
    # Red if: it restarts although the recheck cannot read the process table
    rig.host.ps_rc = 1
    out = FF.Guard(rig.env).restart({})
    assert out == {"restart": "refused"} and rig.host.kills == 0


def test_readback_fail_process_unchanged_alerts_alex(tmp_path):
    # Red if: a readback mismatch (same process) counts as success / no DM / not waiting long enough
    r = Rig(tmp_path, Host(kill_works=False))
    _over(r)
    assert r.host.kills == 1 and r.sleeps == [2, 2, 2]
    assert r.history("restart_failed")[0]["why"].startswith("进程没换")
    al = r.alerts()
    assert len(al) == 1 and "没成功" in al[0][0] and "冷却" in al[0][1] and "sudo killall fseventsd" in al[0][1]
    assert "claim" not in r.store.load() and r.store.load()["over"] == 0
    assert r.digests() == []


def test_readback_needs_a_new_pid_not_just_a_small_process(tmp_path):
    # Red if: readback looks at size only, not pid (the old process shrinking also counts as "restarted")
    r = Rig(tmp_path, Host(kill_works=False, shrink_only=True))
    _over(r)
    assert r.history("restart_failed")[0]["why"].startswith("进程没换") and r.history("restart_ok") == []


def test_readback_fail_new_process_still_big(tmp_path):
    # Red if: the pid changed but the size did not fall back, yet it counts as success
    h = Host()
    h.after_kill_mb = 2000.0
    r = Rig(tmp_path, h)
    _over(r)
    assert "还没回落" in r.history("restart_failed")[0]["why"]


def test_sudo_failure_alerts_without_waiting(tmp_path):
    # Red if: it still waits wait_s after a non-zero sudo / the failure reason lacks rc
    r = Rig(tmp_path, Host(kill_rc=1))
    _over(r)
    assert r.sleeps == []
    al = r.alerts()
    assert len(al) == 1 and "sudo 返回 1" in al[0][1]


def test_claim_left_behind_is_read_back_never_killed_again(rig):
    # Red if: the process dies after restart and the next beat sends killall again (replayed side effect)
    rig.store.save({"claim": {"rid": "fsevents-1", "ts": T0, "old": {"pid": 100, "mb": 5000.0, "cpu": 80.0}, "drill": False},
                    "restarts": [T0], "over": 3})
    rig.host.pid, rig.host.mb = 101, 8.0               # the previous beat's killall actually took effect
    rig.tick()
    assert rig.host.kills == 0
    assert rig.history("restart_ok") and "claim" not in rig.store.load()


def test_claim_left_behind_and_process_unchanged_is_failure_not_retry(rig):
    # Red if: resuming a claim retries killall when the new process cannot be read back
    rig.store.save({"claim": {"rid": "fsevents-1", "ts": T0, "old": {"pid": 100, "mb": 5000.0, "cpu": 80.0}}, "restarts": [T0]})
    rig.tick()
    assert rig.host.kills == 0 and rig.history("restart_failed")
    assert len(rig.alerts()) == 1


def test_tampered_state_cannot_change_the_command(rig):
    # Red if: any part of the command comes from state / config / environment (injected arguments)
    rig.store.save({"over": 2, "restart_argv": ["killall", "-9", "mds"], "name": "mds"})
    _over(rig, 1)
    assert rig.host.kills == 1
    ran = [c for c in rig.host.calls if c not in (F.PS_ARGV, F.SUDO_LIST_ARGV)]
    assert ran == [F.SUDO_ARGV]


# ---------------------------------------------------------------- cap / cooldown / grant / disarmed

def test_daily_cap_blocks_restart_and_alerts_once(rig):
    # Red if: it keeps restarting at the cap / DMs repeatedly on the same day
    rig.store.save({"restarts": [T0 - 3 * 3600, T0 - 2 * 3600, T0 - 3600]})
    _over(rig, 5)
    assert rig.host.kills == 0
    al = rig.alerts()
    assert len(al) == 1 and "上限" in al[0][0] and "3 次" in al[0][1]


def test_cap_counts_vancouver_day_not_rolling_24h(rig):
    # Red if: counted over a rolling 24 h instead of the local calendar day (yesterday's restarts use today's quota)
    rig.store.save({"restarts": [T0 - 20 * 3600] * 3})     # yesterday 16:00 local
    _over(rig)
    assert rig.host.kills == 1


def test_cooldown_blocks_second_restart_quietly(rig):
    # Red if: it restarts again within the cooldown / DMs within the cooldown
    rig.store.save({"restarts": [T0 + 120 * 3 - 600]})
    _over(rig)
    assert rig.host.kills == 0 and rig.alerts() == []
    rig.t += 3600
    _over(rig, 1)
    assert rig.host.kills == 1                            # cooldown over, still above → act


def test_no_grant_only_reminds(tmp_path):
    # Red if: it restarts anyway with the grant missing / not in effect, or says nothing
    r = Rig(tmp_path, Host(grant=GOOD.replace("    (root) NOPASSWD: /usr/bin/killall fseventsd\n", "")))
    _over(r, 4)
    assert r.host.kills == 0
    al = r.alerts()
    assert len(al) == 1 and "授权没生效" in al[0][0] and "docs/design/fsevents-guard.md" in al[0][1]


def test_disarmed_only_reminds(tmp_path):
    # Red if: armed=false still restarts
    r = Rig(tmp_path, armed=False)
    _over(r, 4)
    assert r.host.kills == 0 and len(r.alerts()) == 1
    assert F.SUDO_LIST_ARGV not in r.host.calls            # disarmed: no need to read sudo


def test_alert_push_failed_retries_next_beat_unknown_does_not(rig):
    # Red if: a failed send counts as alerted (Alex never gets it) / resent on unknown outcome
    rig.store.save({"restarts": [T0 - 3 * 3600, T0 - 2 * 3600, T0 - 3600]})
    rig.push_status = "failed"
    _over(rig, 4)
    assert len(rig.alerts()) == 2                          # failed on beat 3, retried on beat 4
    rig.push_status = "unknown"
    rig.tick()
    rig.tick()
    assert len(rig.alerts()) == 3                          # unknown is recorded as sent, not resent afterwards


def test_alert_failure_makes_exit_code_nonzero(rig):
    # Red if: the alert was not sent yet tick exits 0 (service-health cannot see it)
    rig.store.save({"restarts": [T0 - 3 * 3600, T0 - 2 * 3600, T0 - 3600]})
    rig.push_status = "failed"
    final = _over(rig, 3)
    assert FF.exit_code(final) == 1 and FF.exit_code({"over_n": 1}) == 0


# ---------------------------------------------------------------- unreadable

def test_unreadable_three_times_reminds_and_exits_nonzero(rig):
    # Red if: a ps failure is swallowed / alarms on the first one / never alerts
    rig.host.ps_rc = 1
    f1 = rig.tick()
    rig.tick()
    assert FF.exit_code(f1) == 1 and rig.pushes == []
    rig.tick()
    al = rig.alerts()
    assert len(al) == 1 and "看护暂时是瞎的" in al[0][0] and rig.host.kills == 0


# ---------------------------------------------------------------- daily digest

def test_digest_waits_for_hour_and_skips_drill_and_empty(rig):
    # Red if: the digest goes out before dawn / drills are in it / an empty one is sent with no events
    rig.t = T0 - 6 * 3600 - 120                          # 06:00 local (tick adds 120 s), before 8
    rig.store.append({"ts": rig.t - 60, "kind": "restart_ok", "old": {"mb": 5000, "cpu": 80}, "new": {"mb": 8, "cpu": 0}})
    rig.host.mb = 10
    rig.tick()
    assert rig.pushes == []
    rig.t = T0
    rig.tick()
    assert [p[2] for p in rig.pushes] == [F.CATEGORY_DIGEST]
    rig.store.append({"ts": rig.t + 5, "kind": "restart_ok", "drill": True, "old": {"mb": 1}, "new": {"mb": 1}})
    rig.tick(86400)
    assert len(rig.pushes) == 1                          # next day has only drill events → nothing sent


# ---------------------------------------------------------------- review hardening (round 1)

def test_corrupt_state_fails_closed_never_an_empty_ledger(rig, capsys):
    # Red if: a broken state.json is taken as an empty ledger → today's count / unsettled restart erased, cap and cooldown void
    rig.store.state_path.write_text("{not json")
    assert FF.main(["tick"], env=rig.env) == 1
    assert rig.host.kills == 0 and "state file is broken" in capsys.readouterr().err
    rig.store.state_path.unlink()
    assert rig.store.load() == {}                          # missing = first run, only then an empty ledger


def test_failed_alert_is_kept_and_retried_with_a_new_request_id(rig):
    # Red if: a retry reuses the request_id (the executor replays the failed receipt, never sent) / the alert is dropped after a failure
    rig.store.save({"restarts": [T0 - 3 * 3600, T0 - 2 * 3600, T0 - 3600]})
    rig.push_status = "failed"
    _over(rig, 3)
    assert rig.store.load()["pending"][0]["attempt"] == 1
    rig.push_status = "succeeded"
    rig.tick()
    ids = [p[3] for p in rig.alerts()]
    assert len(ids) == 2 and len(set(ids)) == 2 and rig.store.load()["pending"] == []
    rig.tick()
    assert len(rig.alerts()) == 2


def test_failure_alert_survives_a_crash_before_sending(tmp_path):
    # Red if: a failed alert lives only in memory and is lost if the process dies before sending
    r = Rig(tmp_path, Host(kill_works=False))

    def boom(*a):
        raise RuntimeError("process died before sending")
    r.env.push = boom
    with pytest.raises(RuntimeError):
        _over(r)
    st = r.store.load()
    assert "claim" not in st and len(st["pending"]) == 1 and r.history("restart_failed")
    r.env.push = r._push
    r.tick()
    assert len(r.alerts()) == 1 and r.store.load()["pending"] == []


def test_settle_twice_records_one_restart(rig):
    # Red if: it dies after writing history but before clearing the claim, and re-entry records the same restart twice (duplicate digest)
    g = FF.Guard(rig.env)
    claim = {"rid": "fsevents-9", "ts": T0, "old": {"pid": 1, "mb": 5000.0, "cpu": 80.0}}
    for _ in range(2):
        rig.store.save({"claim": dict(claim)})
        g.settle({"rb": "ok", "proc": {"pid": 2, "mb": 8.0, "cpu": 0.0}})
    assert len(rig.history("restart_ok")) == 1


def test_digest_failure_keeps_watermark_and_retries_with_new_request_id(rig):
    # Red if: a rejected / failed digest still advances the watermark (those events skipped forever) / a retry reuses the request_id
    rig.store.append({"ts": T0 - 3600, "kind": "restart_ok", "old": {"mb": 5000, "cpu": 80}, "new": {"mb": 8, "cpu": 0}})
    rig.host.mb = 10
    rig.push_status = "rejected"
    f1 = rig.tick()
    rig.tick()
    ids = [p[3] for p in rig.digests()]
    assert len(ids) == 2 and ids[0] != ids[1] and "digest_day" not in rig.store.load() and FF.exit_code(f1) == 1
    rig.push_status = "succeeded"
    rig.tick()
    assert rig.store.load()["digest_day"] and len(rig.digests()) == 3


def test_unreadable_beat_breaks_the_consecutive_run(rig):
    # Red if: over-limit beats around an unreadable one are spliced into "3 consecutive beats"
    rig.tick()
    rig.tick()
    rig.host.ps_rc = 1
    rig.tick()
    rig.host.ps_rc = 0
    assert rig.tick()["over_n"] == 1 and rig.host.kills == 0


def test_armed_must_be_a_real_boolean(tmp_path):
    # Red if: `armed = "false"` (quoted) is read as on by bool()
    p = tmp_path / "c.toml"
    p.write_text('armed = "false"\n')
    with pytest.raises(F.GuardError):
        F.load_conf(p)


def test_readback_wait_counts_real_elapsed_time(tmp_path):
    # Red if: a ps stalling 20 s counts only the 2 s slept, so a 30 s readback waits minutes holding the lock
    h = Host(kill_works=False)
    r = Rig(tmp_path, h)

    def slow(argv, timeout=0):
        if tuple(argv) == F.PS_ARGV:
            r.t += 20
        return h.run(argv, timeout)
    r.env.run = slow
    _over(r)
    assert r.sleeps == [] and r.history("restart_failed")


def test_restart_is_counted_at_the_moment_of_the_actual_kill(rig):
    # Red if: the recheck crosses midnight and the restart is still booked on the previous day (one extra next day)
    def slow(argv, timeout=0):
        if tuple(argv) == F.PS_ARGV:
            rig.t += 7200
        return rig.host.run(argv, timeout)
    rig.env.run = slow
    FF.Guard(rig.env).restart({})
    st = rig.store.load()
    assert st["claim"]["ts"] == rig.t and st["restarts"] == [rig.t]


def test_drill_sample_never_feeds_the_real_consecutive_counter(tmp_path):
    # Red if: after a drill (low threshold) is stopped by the cooldown, its over samples stay in the real count and the next real check restarts early
    r = Rig(tmp_path, Host(mb=12.0), threshold_mb=5, rounds=1)
    r.env.drill = True
    r.store.save({"restarts": [T0 + 100]})                     # in cooldown: drill blocked
    r.tick()
    st = r.store.load()
    assert r.host.kills == 0 and int(st.get("over") or 0) == 0 and st["over_drill"] == 1


def test_settle_after_a_crash_keeps_the_first_recorded_outcome(rig):
    # Red if: it dies after writing "success", the readback differs on re-entry and one restart leaves both a success and a failure record
    g = FF.Guard(rig.env)
    claim = {"rid": "fsevents-7", "ts": T0, "old": {"pid": 1, "mb": 5000.0, "cpu": 80.0}}
    rig.store.save({"claim": dict(claim)})
    g.settle({"rb": "ok", "proc": {"pid": 2, "mb": 8.0, "cpu": 0.0}})
    rig.store.save({"claim": dict(claim)})
    g.settle({"rb": "fail", "rb_text": "unreadable later", "proc": None})
    assert [e["kind"] for e in rig.history() if e["kind"].startswith("restart_")] == ["restart_ok"]
    assert not rig.store.load().get("pending")


def test_digest_request_id_follows_the_batch_not_the_day(rig):
    # Red if: it dies after sending but before saving the watermark and a later recovery resends the batch under the new date's request_id
    rig.store.append({"ts": T0 - 3600, "kind": "restart_ok", "old": {"mb": 5000, "cpu": 80}, "new": {"mb": 8, "cpu": 0}})
    rig.host.mb = 10
    rig.tick()
    first = rig.digests()[0][3]
    st = rig.store.load()
    st.pop("digest_day"), st.pop("digest_ts")                  # simulate "watermark not saved"
    rig.store.save(st)
    rig.tick(86400)
    assert [p[3] for p in rig.digests()] == [first, first]


def test_readback_last_sleep_never_exceeds_the_remaining_budget(tmp_path):
    # Red if: with wait_s=1, poll_s=30 a failed first read still sleeps 30 s holding the lock
    r = Rig(tmp_path, Host(kill_works=False), wait_s=1, poll_s=30)
    _over(r)
    assert r.sleeps == [1]


def test_threshold_compares_unrounded_rss(tmp_path):
    # Red if: RSS rounded to one decimal turns 1023.96MB into 1024.0 and counts as over
    r = Rig(tmp_path, Host(mb=1023.96))
    for _ in range(4):
        r.tick()
    assert r.host.kills == 0 and int(r.store.load().get("over") or 0) == 0


def test_install_command_uses_private_temp_file_and_wheel_group():
    # Red if: the grant file is installed from a fixed path in shared /tmp (swappable between check and install) / macOS has no root group
    assert "/tmp/" not in F.INSTALL_CMDS and "mktemp" in F.INSTALL_CMDS and "-o root -g wheel" in F.INSTALL_CMDS
    assert F.INSTALL_CMDS.endswith('rc=$?; rm -f "$T"; test $rc -eq 0')       # cleanup of the temp file must not hide the check / install exit code


def test_state_file_is_fsynced_before_the_kill(rig, monkeypatch):
    # Red if: claim / count before restart is only os.replace'd without fsync, rolls back on power loss and the restart vanishes from the daily cap
    synced = []
    monkeypatch.setattr(F.os, "fsync", lambda fd: synced.append(fd))
    rig.store.save({"over": 1})
    assert len(synced) == 2                                      # file + directory


# ---------------------------------------------------------------- entry points

def test_cli_rejects_extra_arguments_and_unknown_commands(capsys):
    # Red if: the CLI gains a "restart any process" hole: extra args / unknown subcommands are all rejected by argparse
    for argv in (["restart"], ["tick", "--name", "logd"], ["drill"], ["drill", "--threshold-mb", "5", "extra"],
                 ["check", "mds"], ["status", "--kill"]):
        with pytest.raises(SystemExit) as e:
            FF.main(argv)
        assert e.value.code == 2


def test_no_function_takes_the_command_as_parameter():
    # Red if: the restart node / run entry gains a "whom to kill" parameter
    assert list(inspect.signature(FF.Guard.restart).parameters) == ["self", "s"]
    assert "argv" not in inspect.getsource(FF.Guard.restart).replace("SUDO_ARGV", "")


def test_second_round_while_locked_is_skipped(rig):
    # Red if: a drill and the schedule collide and two beats restart at once
    with rig.store.lock() as got:
        assert got
        assert FF.run_round(rig.env) == {"skipped": True}
    assert rig.host.calls == []


def test_status_and_check_commands(rig, capsys):
    # Red if: the read-only status / check commands touch killall or state
    assert FF.main(["status"], env=rig.env) == 0
    assert FF.main(["check"], env=rig.env) == 0
    out = capsys.readouterr().out
    assert "fseventsd: pid 100" in out and "grant OK" in out and rig.host.kills == 0
    rig.host.grant = ""
    assert FF.main(["check"], env=rig.env) == 1


def test_drill_runs_the_real_path_with_one_round(tmp_path):
    # Red if: a drill quietly bypasses the recheck / cap (a drill counts toward today, reads back, stays out of the digest)
    h = Host(mb=12.0)
    r = Rig(tmp_path, h, threshold_mb=5, rounds=1)
    r.env.drill = True
    r.tick()
    assert h.kills == 1 and r.history("restart_ok")[0]["drill"] is True
    assert len(r.store.load()["restarts"]) == 1
    r.tick(86400)
    assert r.digests() == []


# ---------------------------------------------------------------- graph and registration

def test_graph_routes_are_locked(rig):
    # Red if: any conditional edge changes destination (one assert each)
    app = FF.build(rig.env)
    rig.store.save({"claim": {"rid": "x", "old": {"pid": 1}}})
    assert FG.route(app, "sample", {"proc": None}) == "readback"
    rig.store.save({})
    assert FG.route(app, "sample", {"read_error": "e"}) == "unreadable"
    assert FG.route(app, "sample", {"proc": None}) == "gone"
    assert FG.route(app, "sample", {"proc": {"mb": 1}}) == "judge"
    assert FG.route(app, "judge", {"over_n": 2}) == "flush" and FG.route(app, "judge", {"over_n": 3}) == "gate"
    assert [FG.route(app, "gate", {"gate": g}) for g in ("go", "alert", "cooldown")] == ["restart", "alert", "flush"]
    assert FG.route(app, "restart", {"restart": "sent"}) == "readback"
    assert FG.route(app, "restart", {"restart": "refused"}) == "flush"


def test_graph_paths_cover_every_edge_and_doc_matches(tmp_path):
    # Red if: a graph edge is walked by no case / the docs flowchart disagrees with the code
    paths = []

    def walk(r, state=None):
        r.t += 120
        paths.append(FG.trace(FF.build(r.env), state or {})[1])

    for i, kw in enumerate([dict(), dict(mb=10), dict(gone=True), dict(ps_rc=1), dict(kill_works=False),
                            dict(kill_rc=1), dict(grant="")]):
        r = Rig(tmp_path / f"c{i}", Host(**kw))
        for _ in range(4):
            walk(r)
    r = Rig(tmp_path / "refused", Host(drop_at=4))               # beat 3 passes the gate, the recheck reads a dropped size
    for _ in range(3):
        walk(r)
    r = Rig(tmp_path / "cap")
    r.store.save({"restarts": [T0 - 3 * 3600, T0 - 2 * 3600, T0 - 3600]})
    for _ in range(4):
        walk(r)
    r.store.save({"restarts": [r.t + 100]})                  # in cooldown
    for _ in range(3):
        walk(r)
    r = Rig(tmp_path / "claim")
    r.store.save({"claim": {"rid": "x", "old": {"pid": 1, "mb": 1, "cpu": 1}}})
    walk(r)
    app = FF.build(r.env)
    assert FG.doc_problem(app, DOC, "fsevents-guard") is None
    missing = FG.missing_edges(app, paths)
    assert missing == [], missing


def test_registered_service_and_notify_categories():
    # Red if: the service / notification category is not registered, or the category is not "system, DM Alex only / digest into the ops topic"
    svc = next(s for s in load_services() if s.id == "fseventsd-guard")
    assert (svc.host, svc.kind, svc.owner, svc.interval_sec) == ("friday", "launchd", "gideon-hosts", 120)
    t = notifycat.load()
    a, d = t.categories[F.CATEGORY_ALERT], t.categories[F.CATEGORY_DIGEST]
    assert (a.kind, a.feishu_to, a.notify_sam, a.bot) == ("system", "dm", False, "system")
    assert (d.tier, d.feishu_to, d.thread, d.notify_sam) == ("ops", "group", "运维", False)
