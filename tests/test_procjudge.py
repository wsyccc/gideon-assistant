# -*- coding: utf-8 -*-
"""Locks on procjudge's criteria (bl-5197c114): orphans judged by parent / terminal / uptime / ownership; running dispatches, interactive sessions, company sessions never killed by mistake.
Each comment says "what change turns it red"; all pure functions, no subprocesses."""
from __future__ import annotations

from pathlib import Path

import pytest

from gideon.dev import procjudge as J

ME = 501
H = 3600.0


def pol(**kw) -> J.Policy:
    base = dict(me_uid=ME, company_markers=["dev_harness", "Work/acme", "code/pods"],
                scratch_markers=["gideon-run-", "pytest-of-", "/tmp/", "/var/folders/"],
                real_pm2_homes=["/home/alex/.pm2"], owned_roots=["/home/alex/Personal/Gideon", "/home/alex/services"],
                realpath=lambda p: p, pid_alive=lambda pid: False, dispatch_live=lambda sid: False)
    base.update(kw)
    return J.Policy(**base)


def proc(cmd="/home/alex/.local/bin/claude -p --session-id abc", *, pid=100, ppid=1, uid=ME, tty="??", age=4 * H,
         cwd="/home/alex/Personal/scratch", parent="launchd", env=None) -> J.Proc:
    return J.Proc(pid, ppid, uid, tty, age, cmd, cwd, parent, env or {})


# ---- agent: all four conditions required ----
def test_detached_old_unowned_agent_is_reaped():
    # Red: a claude that is detached + orphaned + past 3 hours + non-company + not a running dispatch is no longer judged reap
    v = J.judge(proc(), pol())
    assert (v.verdict, v.why, v.kind) == (J.REAP, J.OK_AGENT, "agent")


def test_interactive_terminal_is_never_touched():
    # Red: a session with a controlling terminal (interactive) is reaped as detached
    v = J.judge(proc(tty="ttys003"), pol())
    assert (v.verdict, v.why) == (J.KEEP, J.INTERACTIVE)
    assert J.judge(proc(tty="pts/2"), pol()).why == J.INTERACTIVE


def test_live_parent_is_not_an_orphan():
    # Red: a terminal-less session whose parent is still alive (not adopted by launchd / systemd; dispatch child sessions, IDE extension) is reaped
    v = J.judge(proc(ppid=4242, parent="python3.15"), pol())
    assert (v.verdict, v.why) == (J.KEEP, J.HAS_PARENT)


@pytest.mark.parametrize("parent", ["launchd", "systemd", "init"])
def test_adopted_by_launchd_or_systemd_user_counts_as_orphan(parent):
    # Red: on Linux, an orphan adopted by systemd --user (ppid not 1) isn't recognized
    assert J.judge(proc(ppid=2222, parent=parent), pol()).verdict == J.REAP


def test_young_session_is_kept_and_unknown_age_is_called_out():
    # Red: reaped before 3 hours; unreadable age treated as reapable (must keep and speak up)
    assert J.judge(proc(age=2.9 * H), pol()).why == J.YOUNG
    v = J.judge(proc(age=None), pol())
    assert (v.verdict, v.why) == (J.KEEP, J.UNJUDGED) and v.why in J.UNJUDGED_WHYS


def test_unknown_cwd_cannot_be_attributed_so_it_is_kept():
    # Red: still reaped when cwd is unreadable (can't tell whether it's the company's)
    v = J.judge(proc(cwd=None), pol())
    assert (v.verdict, v.why) == (J.KEEP, J.UNJUDGED)


def test_company_sessions_are_silently_out_of_scope():
    # Red: a company session (acme path in cwd or command line) is reaped, or counted as "unjudged" and floods the daily report
    for p in (proc(cwd="/home/alex/Work/Auto/dev_harness"), proc("/x/claude -p --add-dir /home/alex/code/pods/p1", cwd="/tmp"),
              proc(cwd="/home/alex/Work/acme/backend")):
        v = J.judge(p, pol())
        assert (v.verdict, v.why) == (J.SKIP, J.COMPANY) and v.why not in J.UNJUDGED_WHYS


def test_running_dispatch_session_is_protected():
    # Red: a dispatch session (relay lock held / recent activity) is reaped as a detached orphan -- the deadliest false kill
    v = J.judge(proc(), pol(dispatch_live=lambda sid: sid == "abc"))
    assert (v.verdict, v.why) == (J.KEEP, J.DISPATCH_LIVE)
    # only a wrapped-up dispatch session (live=False) is reapable
    assert J.judge(proc(), pol(dispatch_live=lambda sid: False)).verdict == J.REAP


def test_dispatch_session_with_unreadable_state_is_kept_not_killed():
    # Red: a process with GIDEON_DISPATCH_SESSION is reaped when the session state is unreadable (None)
    p = proc(env={"GIDEON_DISPATCH_SESSION": "abc"})
    v = J.judge(p, pol(dispatch_live=lambda sid: None))
    assert (v.verdict, v.why) == (J.KEEP, J.UNJUDGED)
    # a plain session id (no dispatch marker) with unreadable state = no evidence it is a dispatch, reapable
    assert J.judge(proc(), pol(dispatch_live=lambda sid: None)).verdict == J.REAP


def test_other_users_processes_and_unrelated_commands_are_out_of_scope():
    # Red: other users' processes are judged; unrelated commands with claude-like names (claude-notes editor, grep claude) treated as agents
    assert J.judge(proc(uid=0), pol()).why == J.NOT_MINE
    for cmd in ("/usr/bin/vim claude-notes.md", "grep claude /var/log/x", "/Applications/Claude.app/Contents/MacOS/Claude"):
        assert J.judge(proc(cmd), pol()).why == J.NO_SCOPE


def test_own_process_and_ancestors_are_protected():
    # Red: the sweep itself / its ancestors (the session running this pass) judged reapable
    v = J.judge(proc(pid=100), pol(protected_pids=frozenset({100})))
    assert (v.verdict, v.why) == (J.KEEP, J.SELF)


def test_node_wrapped_claude_is_recognised():
    # Red: the claude-code cli run by node (argv[0] is node) isn't recognized, missed
    p = proc("node /home/alex/.nvm/versions/node/v26/lib/node_modules/@anthropic-ai/claude-code/cli.js -p")
    assert J.is_agent(p) and J.judge(p, pol()).verdict == J.REAP


# ---- processes leaked by tests: ownership evidence = the pid in the dedicated dir is dead ----
def leak(cmd="/usr/bin/postgres -D /x", **kw):
    return proc(cmd, cwd="/Volumes/Models/gideon/tmp/gideon-run-4242-1766000000", parent="launchd", age=2 * H, **kw)


def test_test_leak_is_reaped_only_when_its_pytest_owner_is_dead():
    # Red: reaped while the pytest pid of the dedicated dir is alive (kills a running test); not reaped when dead
    assert J.judge(leak(), pol(pid_alive=lambda pid: True)).why == J.OWNER_ALIVE
    assert J.judge(leak(), pol(pid_alive=lambda pid: False)).why == J.OK_TEST
    v = J.judge(leak(), pol(pid_alive=lambda pid: None))
    assert (v.verdict, v.why) == (J.KEEP, J.UNJUDGED)


def test_test_leak_needs_orphan_and_min_age():
    # Red: a leaked process with a live parent, or started under 10 minutes ago, is reaped (gap between ps and wrap-up)
    assert J.judge(leak(), pol()).verdict == J.REAP
    p = proc("/usr/bin/postgres", cwd="/t/gideon-run-4242-1", ppid=300, parent="bash", age=2 * H)
    assert J.judge(p, pol()).why == J.HAS_PARENT
    p = proc("/usr/bin/postgres", cwd="/t/gideon-run-4242-1", age=60)
    assert J.judge(p, pol()).why == J.YOUNG


def test_run_dir_in_executable_path_counts_when_cwd_is_elsewhere():
    # Red: a leaked process whose executable is in the dedicated dir but cwd elsewhere isn't recognized
    p = proc("/Volumes/x/gideon-run-777-1/bin/vite --serve", cwd="/")
    assert J.run_dir_pid(p) == 777 and J.judge(p, pol(pid_alive=lambda pid: False)).verdict == J.REAP


# ---- scratch pm2 daemons ----
def god(home, **kw):
    return proc(f"PM2 v7.1.4: God Daemon ({home})", cwd=None, parent="launchd", **kw)


def test_real_pm2_daemon_is_never_reaped_and_scratch_one_is():
    # Red: a real user's ~/.pm2 daemon is reaped (all services on the machine gone); orphan daemons in scratch dirs not reaped (dozens of God Daemons pile up)
    assert J.judge(god("/home/alex/.pm2", age=90 * H), pol()).why == J.REAL_PM2
    v = J.judge(god("/var/folders/ab/T/pytest-of-alex/pytest-3/home/.pm2", age=2 * H), pol())
    assert (v.verdict, v.why) == (J.REAP, J.OK_SCRATCH)


def test_unknown_pm2_home_is_called_out_not_killed():
    # Red: a PM2_HOME that is neither a real daemon nor in a scratch dir is reaped; or silently ignored (should speak up for someone to check)
    v = J.judge(god("/srv/other/.pm2", age=90 * H), pol())
    assert (v.verdict, v.why) == (J.KEEP, J.UNJUDGED)
    assert J.judge(god("/tmp/x/.pm2", age=0.5 * H), pol()).why == J.YOUNG


# ---- duplicate pm2 processes ----
def app(name, pid, exec_path, status="online", args=(), cron=False):
    return {"name": name, "pid": pid, "status": status, "exec_path": exec_path, "args": list(args), "cron": cron}


GIDEON_APP = app("bark-server", 500, "/home/alex/Personal/Gideon/services/bark_server/src/server.js")


def dupe(cmd, pid=900, ppid=77, age=600.0):
    return J.Proc(pid, ppid, ME, "??", age, cmd, "/", "node", {})


def test_pm2_dupe_of_a_gideon_app_is_reaped_by_pid():
    # Red: a copy running a Gideon app script unknown to pm2 isn't reaped; or the one pm2 knows (pid 500) is reaped too
    procs = [dupe("node /home/alex/Personal/Gideon/services/bark_server/src/server.js"),
             dupe("node /home/alex/Personal/Gideon/services/bark_server/src/server.js", pid=500)]
    out = J.judge_dupes(procs, [GIDEON_APP], 77, pol(pid_alive=lambda pid: True))
    assert [(v.pid, v.verdict, v.why) for v in out] == [(900, J.REAP, J.OK_DUPE)]


def test_company_pm2_apps_and_tunnels_are_never_judged():
    # Red: "duplicates" of company services (exec_path outside the Gideon dir) / ssh tunnels are reaped or reported (Alex: the company's aren't taken over or monitored)
    co = app("card-api", 600, "/home/alex/.claude/dev_harness/bin/card")
    tun = app("gamma-tunnel", 601, "/usr/bin/ssh")
    procs = [dupe("python3 /home/alex/.claude/dev_harness/bin/card", pid=901), dupe("/usr/bin/ssh -N gamma", pid=902)]
    assert J.judge_dupes(procs, [co, tun], 77, pol()) == []


def test_pm2_dupe_conditions_cron_young_sole_and_other_parents():
    # Red: a double fire of a cron app is reaped; a just-started one is reaped; the only copy reaped when pm2 doesn't have the app online; a non-direct child of the daemon reaped
    cmd = "node /home/alex/Personal/Gideon/services/bark_server/src/server.js"
    assert J.judge_dupes([dupe(cmd)], [app("bark-server", 500, GIDEON_APP["exec_path"], cron=True)], 77, pol()) == []
    assert J.judge_dupes([dupe(cmd, age=30)], [GIDEON_APP], 77, pol()) == []
    sole = J.judge_dupes([dupe(cmd)], [app("bark-server", 0, GIDEON_APP["exec_path"], status="stopped")], 77, pol())
    assert [(v.verdict, v.why) for v in sole] == [(J.KEEP, J.SOLE_COPY)]
    assert J.judge_dupes([dupe(cmd, ppid=1)], [GIDEON_APP], 77, pol()) == []


def test_ambiguous_script_match_is_not_guessed():
    # Red: two apps on one script that args can't tell apart, and one is guessed and reaped
    p = "/home/alex/Personal/Gideon/bin/gideon-mcp"
    apps = [app("a", 1, p), app("b", 2, p)]
    assert J.judge_dupes([dupe(f"python {p}")], apps, 77, pol()) == []
    apps = [app("a", 1, p, args=["serve"]), app("b", 2, p, args=["probe"])]
    out = J.judge_dupes([dupe(f"python {p} serve"), dupe(f"python {p} serve", pid=1)], apps, 77, pol())
    assert [v.verdict for v in out] == [J.REAP]


def test_sweep_keeps_only_what_has_something_to_say():
    # Red: sweep carries plain keep / skip (interactive, company, young) into results, the daily report is all noise
    ps = [proc(pid=1), proc(pid=2, tty="ttys001"), proc(pid=3, cwd="/home/alex/Work/Auto/dev_harness"), proc(pid=4, age=None)]
    got = J.sweep(ps, pol())
    assert sorted((v.pid, v.verdict) for v in got) == [(1, J.REAP), (4, J.KEEP)]


# ---- hardening after review round 1 ----
def test_agent_must_be_idle_to_be_reaped_and_first_sight_is_silent_watching():
    # Red: an agent whose CPU is still growing (resident, started by the service manager) is reaped; reaped on first sight (without two samples); idle keep reported for a human
    assert J.judge(proc(), pol(idle=lambda p: True)).verdict == J.REAP
    v = J.judge(proc(), pol(idle=lambda p: False))
    assert (v.verdict, v.why) == (J.KEEP, J.BUSY)
    v = J.judge(proc(), pol(idle=lambda p: None))
    assert (v.verdict, v.why) == (J.KEEP, J.WATCHING)
    assert J.sweep([proc()], pol(idle=lambda p: None)) == [] and J.sweep([proc()], pol(idle=lambda p: False)) == []


def test_verdict_carries_full_cmdline_and_age_for_the_pre_signal_recheck():
    # Red: the command line in the verdict is truncated / lacks age → only prefix comparison before killing, a new process of the same command reusing the pid not recognized
    long = "/home/alex/.local/bin/claude -p --session-id abc " + "x" * 400
    v = J.judge(proc(long, age=5 * H), pol())
    assert v.cmdline == long and v.age_s == 5 * H


def test_run_dir_pid_only_looks_at_cwd_and_the_executable():
    # Red: a command line mentioning gideon-run-N in arguments (incl. the script slot of the second word; editor opening an old test file) taken as that test's leaked process
    assert J.run_dir_pid(proc("vim notes.txt /t/gideon-run-777-1/log", cwd="/")) is None
    assert J.run_dir_pid(proc("node /t/gideon-run-777-1/x.js", cwd="/")) is None
    assert J.run_dir_pid(proc("/t/gideon-run-777-1/bin/x", cwd="/")) == 777 and J.run_dir_pid(proc("node x.js", cwd="/t/gideon-run-778-2")) == 778


def test_dupe_needs_the_pm2_copy_to_be_really_alive_and_no_company_symlink():
    # Red: pm2's copy counted alive by pid existence only: when exited / zombie / pid reused by an unrelated process (or same script elsewhere), the only serving copy is reaped;
    #     a symlink in the repo pointing to a company service counted as a Gideon service
    cmd = "node /home/alex/Personal/Gideon/services/bark_server/src/server.js"
    others = [[], [dupe("<defunct>", pid=500)], [dupe("(node)", pid=500)], [dupe("/usr/sbin/cupsd -l", pid=500)],
              [dupe(cmd, pid=500, ppid=1)], [J.Proc(500, 77, ME + 1, "??", 600.0, cmd, "/", "node", {})]]
    for tracked in others:
        out = J.judge_dupes([dupe(cmd), *tracked], [GIDEON_APP], 77, pol(pid_alive=lambda pid: True))
        assert [(v.pid, v.verdict, v.why) for v in out] == [(900, J.KEEP, J.SOLE_COPY)], tracked
    assert [v.verdict for v in J.judge_dupes([dupe(cmd), dupe(cmd, pid=500)], [GIDEON_APP], 77, pol())] == [J.REAP]
    link = "/home/alex/Personal/Gideon/services/co-link/server.js"
    co = app("card", 500, link)
    real = lambda x: "/home/alex/.claude/dev_harness/bin/card.js" if x == link else x
    assert J.judge_dupes([dupe(f"node {link}"), dupe(f"node {link}", pid=500)], [co], 77, pol(realpath=real)) == []


def test_owned_needs_both_the_path_and_its_realpath_inside_gideon_dirs():
    # Red: only the original path prefix checked, so a repo symlink pointing outside counts as Gideon's
    link = "/home/alex/Personal/Gideon/x/link.js"
    assert J._owned(link, pol(realpath=lambda x: "/elsewhere/real.js" if x == link else x)) is False
    assert J._owned(link, pol()) is True


def test_scratch_pm2_home_marker_must_be_a_prefix_not_any_fragment():
    # Red: a persistent PM2_HOME like `/srv/app/tmp/pm2` that happens to contain /tmp/ is reaped as a scratch dir
    assert J._scratch_home("/tmp/pm2-x", pol()) is True and J._scratch_home("/private/tmp/pm2-x", pol()) is True
    assert J._scratch_home("/srv/app/tmp/pm2", pol()) is False and J._scratch_home("/x/pytest-of-alex/a", pol()) is True


def test_every_session_candidate_is_checked_and_env_unreadable_or_managed_agents_are_kept():
    # Red: an old --resume session id hides the still-running dispatch marker in env; unreadable env (Codex dispatch command line has no session id) still reaped as orphan; launchd / systemd-managed residents reaped
    live = lambda sid: sid == "live-1"
    p = proc("/home/alex/.local/bin/claude -p --resume old-dead", env={"GIDEON_DISPATCH_SESSION": "live-1"})
    assert J.judge(p, pol(idle=lambda p: True, dispatch_live=live)).why == J.DISPATCH_LIVE
    assert J.judge(proc(env={J.ENV_UNREADABLE: "1"}), pol()).why == J.UNJUDGED
    assert J.judge(proc(env={"XPC_SERVICE_NAME": "com.x.agent"}), pol()).why == J.MANAGED
    assert J.judge(proc(env={"INVOCATION_ID": "abc"}), pol()).why == J.MANAGED
    assert J.judge(proc(env={"XPC_SERVICE_NAME": "0"}), pol()).verdict == J.REAP


def test_test_leak_with_a_terminal_is_kept():
    # Red: a process with a terminal (in use) reaped as leaked just because its cwd is in an old test dir
    p = proc("node x.js", cwd="/t/gideon-run-4242-1", tty="ttys002", age=2 * H)
    assert J.judge(p, pol()).why == J.INTERACTIVE


def test_run_dir_must_be_a_whole_path_segment_and_a_possible_pid():
    # Red: an ordinary dir like `backup-gideon-run-4242-1` taken as a dedicated test dir; an out-of-pid-range number makes os.kill raise OverflowError and abort the pass
    assert J.run_dir_pid(proc("node x.js", cwd="/srv/backup-gideon-run-4242-1")) is None
    assert J.run_dir_pid(proc("node x.js", cwd="/t/gideon-run-4242-1/sub")) == 4242
    assert J.run_dir_pid(proc("node x.js", cwd="/t/gideon-run-99999999999-1")) is None


def test_agent_in_an_old_test_dir_keeps_every_agent_protection_and_company_pm2_homes_are_silent():
    # Red: claude / codex with cwd in an old test dir take the test_leak branch, bypassing dispatch / service manager / CPU protection; a daemon with PM2_HOME in a company dir reaped as scratch
    p = proc("/home/alex/.local/bin/claude -p --session-id s1", cwd="/t/gideon-run-4242-1")
    assert J.judge(p, pol(idle=lambda p: True, dispatch_live=lambda sid: True)).why == J.DISPATCH_LIVE
    assert J.judge(god("/tmp/dev_harness/pm2"), pol()).why == J.COMPANY


def test_scratch_pm2_keeps_while_its_test_process_is_alive():
    # Red: a PM2 daemon is detached by nature (ppid 1) and reaped as leftover while the pytest that started it (pid in gideon-run-<pid>) is alive
    h = "/t/gideon-run-4242-1/pm2"
    assert J.judge(god(h), pol(pid_alive=lambda pid: True)).why == J.OWNER_ALIVE
    assert J.judge(god(h), pol(pid_alive=lambda pid: None)).why == J.UNJUDGED
    assert J.judge(god(h), pol(pid_alive=lambda pid: False)).verdict == J.REAP


# ---- script slot + args (bl-afb2e2f4) ----
SCRIPT = "/home/alex/Personal/Gideon/services/x/run.py"


def dupes_of(cmd, args=()):
    """pm2's copy (pid 500) is alive as the app runs it; see how the candidate (pid 900) is judged."""
    tracked = dupe(" ".join(["/v/bin/python", SCRIPT, *args]), pid=500)
    return [(v.pid, v.verdict) for v in J.judge_dupes([dupe(cmd), tracked], [app("x", 500, SCRIPT, args=args)], 77, pol())]


@pytest.mark.parametrize("cmd", [f"/v/bin/python {SCRIPT} serve --port 1", f"python3.15 -u {SCRIPT} serve --port 1",
                                 f"/Library/x/Python.app/Contents/MacOS/Python {SCRIPT} serve --port 1", f"{SCRIPT} serve --port 1"])
def test_dupe_matches_script_position_with_identical_args(cmd):
    # Red: interpreter + switches + script (incl. macOS Python.app) or direct execution not recognized, real duplicates not reaped
    assert dupes_of(cmd, ("serve", "--port", "1")) == [(900, J.REAP)]


@pytest.mark.parametrize("cmd", [
    f"/v/bin/python /home/alex/other.py {SCRIPT}",          # the script is only another's argument
    f"/usr/bin/vim {SCRIPT}",                                # argv[0] isn't an interpreter
    f"/v/bin/python -m pdb {SCRIPT} serve",                  # the value of -m is what runs
    f"/v/bin/python -c {SCRIPT} serve",
    f"/v/bin/python {SCRIPT}",                               # fewer arguments
    f"/v/bin/python {SCRIPT} serve --once",                  # more arguments
    f"/v/bin/python {SCRIPT} probe",                         # different task
])
def test_dupe_is_not_claimed_for_other_scripts_or_other_args(cmd):
    # Red: a plain argument among the first three words taken as the script path; args checked only when several apps match -- children running other scripts / tasks killed as copies
    assert dupes_of(cmd, ("serve",)) == []


def test_node_title_hides_args_so_it_is_reported_not_killed():
    # Red: pm2 retitles node services to `node <script>`, a service with args matched to another app as "empty args" and reaped, or silently
    js = "/home/alex/Personal/Gideon/services/x/s.js"
    one = [app("x", 500, js, args=["serve"])]
    procs = [dupe(f"node {js}"), dupe(f"node {js}", pid=500)]
    assert [(v.verdict, v.why) for v in J.judge_dupes(procs, one, 77, pol())] == [(J.KEEP, J.UNJUDGED)]
    two = [app("x", 500, js), app("y", 501, js, args=["worker"])]
    out = J.judge_dupes([*procs, dupe(f"node {js}", pid=501)], two, 77, pol())
    assert [(v.pid, v.verdict) for v in out] == [(900, J.KEEP)]
    co = [app("c", 500, "/home/alex/.claude/dev_harness/s.js", args=["a"])]
    assert J.judge_dupes([dupe("node /home/alex/.claude/dev_harness/s.js")], co, 77, pol()) == []


def test_a_directory_literally_named_deleted_is_not_a_run_dir():
    # Red: the criteria recognize the ` (deleted)` suffix themselves (only the cwd-reading layer knows if it's really deleted), a dir really named so is taken as test residue
    assert J.run_dir_pid(proc("sleep 9", cwd="/t/gideon-run-4242-1 (deleted)")) is None


@pytest.mark.parametrize("cmd", [f"node --eval=1 {SCRIPT}", f"node -pe 1 {SCRIPT}", f"node -p {SCRIPT}", f"node --require=x {SCRIPT}",
                                 f"/v/bin/python -W ignore {SCRIPT}", f"/v/bin/python -mpdb {SCRIPT}", f"bash -c {SCRIPT}"])
def test_inline_or_unknown_interpreter_flags_leave_the_script_position_unknown(cmd):
    # Red: after skipping --eval=… / -pe / -p and the like, a Gideon script path that is only an "argument" is taken as the script, misjudging copies
    assert dupes_of(cmd) == []


def test_args_with_spaces_cannot_be_verified_from_ps():
    # Red: an app's single argument "blue green" looks in ps like another task's two arguments blue green, reaped anyway
    out = J.judge_dupes([dupe(f"/v/bin/python {SCRIPT} blue green"), dupe(f"/v/bin/python {SCRIPT} blue green", pid=500)],
                        [app("x", 500, SCRIPT, args=["blue green"])], 77, pol())
    assert [(v.pid, v.verdict, v.why) for v in out] == [(900, J.KEEP, J.UNJUDGED)]


def test_tracked_copy_is_checked_against_all_apps_of_the_script():
    # Red: other apps with the same script dropped when checking pm2's copy, a bare title with invisible args taken as proof that "the no-arg app is still online"
    js = "/home/alex/Personal/Gideon/services/x/s.js"
    apps = [app("x", 500, js), app("y", 501, js, args=["worker"])]
    cand, live = dupe(f"/usr/bin/node {js}"), dupe(f"node {js}", pid=500)
    out = J.judge_dupes([cand, live, dupe(f"node {js} worker", pid=501)], apps, 77, pol())
    assert [(v.pid, v.verdict) for v in out] == [(900, J.KEEP)]


def test_relative_script_paths_are_never_resolved_against_our_own_cwd():
    # Red: relative paths resolved against the sweep's directory, a same-named script running elsewhere taken as pm2's copy still online, the only serving copy reaped
    real = lambda x: SCRIPT if x == "run.py" else x
    out = J.judge_dupes([dupe(f"/v/bin/python {SCRIPT}"), dupe("/v/bin/python run.py", pid=500)], [app("x", 500, SCRIPT)], 77, pol(realpath=real))
    assert [(v.pid, v.verdict, v.why) for v in out] == [(900, J.KEEP, J.SOLE_COPY)]


# ---- company markers: scratch trees created by dev-harness itself (bl-dcbbd10c) ----
DEV_HARNESS_TREES = ["/Users/alex/Work/Auto/wt-autodev-20261227-0737-q-x", "/Users/alex/Work/Auto/wt-llm-dev-20261201-x/sub",
                 "/Users/alex/Work/Auto/.prepush-tree-4242", "/Users/alex/Work/Auto/.prepush-kguard-4242",
                 "/Users/Shared/devharness-scratch/tmp/gideon-run-4242-1"]


def real_pol(**kw):
    """The real company_markers in the repo (removing any new marker turns the set below red)."""
    from gideon.dev import procguard as PG
    return pol(company_markers=PG.load_cfg()["reap"]["company_markers"], **kw)


@pytest.mark.parametrize("tree", DEV_HARNESS_TREES)
def test_dev_harness_temp_trees_are_company_and_never_reaped(tree):
    # Red: orphan sessions, leaked processes, scratch daemons, duplicates in dev-harness dispatch worktrees / pre-push scratch trees / ramdisk TMPDIR reaped by Gideon
    for p in (proc(cwd=tree), proc(f"/x/claude -p --add-dir {tree}", cwd="/tmp"), god(f"{tree}/pm2", age=9 * H)):
        assert (J.judge(p, real_pol()).verdict, J.judge(p, real_pol()).why) == (J.SKIP, J.COMPANY), p.cmdline
    assert J.judge(proc("/usr/bin/postgres", cwd=tree), real_pol()).verdict == J.SKIP
    cmd = f"node {GIDEON_APP['exec_path']}"
    inside = J.Proc(900, 77, ME, "??", 600.0, cmd, tree, "node", {})
    assert J.judge_dupes([inside, dupe(cmd, pid=500)], [GIDEON_APP], 77, real_pol()) == []


def test_gideon_dispatch_worktrees_are_not_swept_up_by_the_company_markers():
    # Red: markers too broad (worktrees/ or prepush), orphans in Gideon's own dispatch / pre-push cleanup trees go unreaped
    for tree in ("/Volumes/Models/gideon/worktrees/bl-12345678", "/home/alex/Personal/Gideon/.gideon-prepush-clean-abc",
                 "/Users/alex/Work/Auto/local_llm"):
        assert J.judge(proc(cwd=tree), real_pol()).verdict == J.REAP, tree


# ---- `python -m` started by bin wrapper scripts (bl-dcbbd10c) ----
REPO = Path(__file__).resolve().parents[1]
MCP = "/home/alex/Personal/Gideon/bin/gideon-mcp"
MCP_CMD = "/home/alex/Personal/Gideon/.venv/bin/python -m gideon.mcpgw.cli serve"
MODULES = {MCP: "gideon.mcpgw.cli"}


@pytest.mark.parametrize("name,module", [("gideon-mcp", "gideon.mcpgw.cli"), ("gideon-owner-dm", "gideon.ownerdm"),
                                         ("gideon-model-api", "gideon.modelapi")])
def test_wrapper_module_reads_the_real_bin_scripts(name, module):
    # Red: the modules of these three wrappers registered in production pm2 aren't recognized → their duplicates reaped by neither side; this warns if a script's form changes
    assert J.wrapper_module(str(REPO / "bin" / name)) == module


@pytest.mark.parametrize("body", ["exec node server.js\n", 'exec "$ROOT/bin/gideon-python" -m a.b serve "$@"\n',
                                  'exec "$ROOT/bin/gideon-python" -m a.b\n', "echo no exec\n",
                                  'if x; then\n  exec "$R/bin/gideon-python" -m a "$@"\nfi\nexec "$R/bin/gideon-python" -m b "$@"\n'])
def test_wrapper_module_refuses_anything_that_is_not_a_plain_passthrough(tmp_path, body):
    # Red: a script with fixed args / no passthrough / several exec lines still yields a module, other invocations taken as copies when args don't line up
    f = tmp_path / "w"
    f.write_text(body)
    assert J.wrapper_module(str(f)) is None and J.wrapper_module(str(tmp_path / "nope")) is None


def mpol(**kw):
    return pol(module_of=MODULES.get, **kw)


def test_python_m_copy_of_a_wrapper_app_is_reaped():
    # Red: copies of the `python -m <module>` form not recognized (no script path), an extra public-mcp reaped by neither side
    apps = [app("public-mcp", 500, MCP, args=["serve"])]
    out = J.judge_dupes([dupe(MCP_CMD), dupe(MCP_CMD, pid=500)], apps, 77, mpol())
    assert [(v.pid, v.verdict, v.peer) for v in out] == [(900, J.REAP, 500)]
    assert [v.verdict for v in J.judge_dupes([dupe(MCP_CMD.replace("-m", "-u -m")), dupe(MCP_CMD, pid=500)], apps, 77, mpol())] == [J.REAP]


@pytest.mark.parametrize("cmd", [MCP_CMD.replace("mcpgw.cli", "ownerdm"), MCP_CMD.replace(" serve", " probe-daily"), MCP_CMD + " --x",
                                 "/v/bin/python -m gideon.mcpgw.cli", "/usr/bin/node -m gideon.mcpgw.cli serve"])
def test_python_m_of_another_module_or_args_is_not_claimed(cmd):
    # Red: module / args unchecked, other modules and subcommands (the scheduled probe-daily) killed as copies
    assert J.judge_dupes([dupe(cmd), dupe(MCP_CMD, pid=500)], [app("public-mcp", 500, MCP, args=["serve"])], 77, mpol()) == []


# ---- stray orphan copies (bl-dcbbd10c) ----
HOME_PM2 = "/home/alex/.pm2"
FEISHU = "/home/alex/Personal/Gideon/services/feishu_bot/listener.py"
PY = "/home/alex/Personal/Gideon/.venv/bin/python"
DAEMON = J.Proc(77, 1, ME, "??", 90 * H, f"PM2 v7.1.4: God Daemon ({HOME_PM2})", "/", "systemd", {})


def stray(cmd, pid=900, *, env="ok", name="public-mcp", exec_path=MCP, cwd="/home/alex/Personal/Gideon", tty="??", ppid=971,
          parent="systemd", age=600.0, home=HOME_PM2):
    e = {"PM2_HOME": home, "name": name, "pm_exec_path": exec_path} if env == "ok" else (env or {})
    return J.Proc(pid, ppid, ME, tty, age, cmd, cwd, parent, e, None, tuple(cmd.split()))


def twin(cmd, pid=500, ppid=77, age=600.0):
    return J.Proc(pid, ppid, ME, "??", age, cmd, "/", "node", {}, None, tuple(cmd.split()))


def stray_of(p, *, peer=True, apps=None, **kw):
    apps = apps or [app("public-mcp", 500, MCP, args=["serve"])]
    procs = [DAEMON, p] + ([twin(MCP_CMD)] if peer else [])
    return [(v.pid, v.verdict, v.why) for v in J.judge_dupes(procs, apps, 77, mpol(**kw))]


def test_orphaned_copy_that_pm2_started_is_reaped():
    # Red: after the daemon was replaced / an old copy adopted by init, the stray one is reaped by nobody (only the daemon's direct children checked)
    assert stray_of(stray(MCP_CMD)) == [(900, J.REAP, J.OK_DUPE)]
    assert stray_of(stray(MCP_CMD, ppid=1, parent="launchd")) == [(900, J.REAP, J.OK_DUPE)]


@pytest.mark.parametrize("bad", [dict(env=None), dict(home="/tmp/x/.pm2"), dict(name="other"), dict(exec_path="/home/alex/Personal/Gideon/bin/x"),
                                 dict(tty="pts/1"), dict(ppid=4242, parent="bash")])
def test_orphan_without_pm2_proof_or_not_an_orphan_is_left_alone(bad):
    # Red: claimed on identical command line alone: hand-started nohup, other PM2_HOME, in a terminal, with a live parent, all killed
    assert stray_of(stray(MCP_CMD, **bad)) == []


def test_orphan_with_unreadable_env_cwd_or_no_live_twin_is_kept_and_said_out_loud():
    # Red: reaped when env / cwd is unreadable; the only serving stray copy reaped when pm2's is absent, or silently
    assert stray_of(stray(MCP_CMD, env={J.ENV_UNREADABLE: "1"})) == [(900, J.KEEP, J.UNJUDGED)]
    assert stray_of(stray(MCP_CMD, cwd=None)) == [(900, J.KEEP, J.UNJUDGED)]
    assert stray_of(stray(MCP_CMD), peer=False) == [(900, J.KEEP, J.SOLE_COPY)]
    stopped = [app("public-mcp", 0, MCP, args=["serve"], status="stopped")]
    assert (900, J.KEEP, J.SOLE_COPY) in stray_of(stray(MCP_CMD), apps=stopped)
    assert stray_of(stray(MCP_CMD, age=30)) == []


def test_orphan_in_a_company_tree_is_not_ours():
    # Red: stray copies skip the company markers, a same-named service dev-harness started in a scratch tree reaped
    assert stray_of(stray(MCP_CMD, cwd="/Users/alex/Work/Auto/wt-autodev-1"), company_markers=["Work/Auto/wt-"]) == []


def test_orphaned_child_of_an_app_is_reaped_only_when_the_new_tree_has_its_twin():
    # Red: children left by a crashed app (feishu-bot's `--bot system`) and the new child both consume messages; the only copy reaped when the new tree has no counterpart
    apps = [app("feishu-bot", 500, FEISHU)]
    live = twin(f"{PY} {FEISHU}")
    child = twin(f"{PY} {FEISHU} --bot system", pid=501, ppid=500)
    old = stray(f"{PY} {FEISHU} --bot system", name="feishu-bot", exec_path=FEISHU)
    out = J.judge_dupes([DAEMON, live, child, old], apps, 77, pol())
    assert [(v.pid, v.verdict, v.peer) for v in out] == [(900, J.REAP, 501)]
    assert [(v.verdict, v.why) for v in J.judge_dupes([DAEMON, live, old], apps, 77, pol())] == [(J.KEEP, J.SOLE_COPY)]


def test_cron_app_copy_is_reaped_when_pm2_has_its_own_and_only_reported_after_the_grace():
    # Red: duplicates of scheduled-restart apps reaped by neither side; the only one still running this beat reaped / reported daily; silent though stuck for days
    apps = [app("public-mcp", 500, MCP, args=["serve"], cron=True)]
    assert [(v.pid, v.verdict) for v in J.judge_dupes([dupe(MCP_CMD), dupe(MCP_CMD, pid=500)], apps, 77, mpol())] == [(900, J.REAP)]
    assert J.judge_dupes([dupe(MCP_CMD)], apps, 77, mpol()) == []
    assert [(v.verdict, v.why) for v in J.judge_dupes([dupe(MCP_CMD, age=48 * H)], apps, 77, mpol())] == [(J.KEEP, J.SOLE_COPY)]


def test_a_freshly_started_twin_does_not_count_as_taken_over():
    # Red: pm2's copy just started (crash-looping on a port clash) counted as taking over, the only serving old process reaped; same for cron apps
    apps = [app("public-mcp", 500, MCP, args=["serve"])]
    out = J.judge_dupes([dupe(MCP_CMD), dupe(MCP_CMD, pid=500, age=20)], apps, 77, mpol())
    assert [(v.pid, v.verdict, v.why) for v in out] == [(900, J.KEEP, J.SOLE_COPY)]
    cron = [app("public-mcp", 500, MCP, args=["serve"], cron=True)]
    assert J.judge_dupes([dupe(MCP_CMD), dupe(MCP_CMD, pid=500, age=20)], cron, 77, mpol()) == []      # silently wait for the next beat


def test_orphan_is_not_claimed_across_namespaces_or_for_another_interpreter():
    # Red: same-named apps in two namespaces get the wrong counterpart; the same script run by another venv's python counted as the same thing
    two = [app("public-mcp", 500, MCP, args=["serve"]), {**app("public-mcp", 501, MCP, args=["serve"]), "ns": "other"}]
    assert stray_of(stray(MCP_CMD), apps=two) == []
    assert stray_of(stray(MCP_CMD.replace("/.venv/", "/.venv-old/"))) == [(900, J.KEEP, J.SOLE_COPY)]


def test_orphan_twin_needs_exact_argv_and_the_longest_running_twin_is_used():
    # Red: identical flattened ps command lines counted as the same (one "a b" argument can't be told from two); a counterpart too young counted as none
    apps = [app("feishu-bot", 500, FEISHU)]
    cmd = f"{PY} {FEISHU} --job a b"
    live = twin(f"{PY} {FEISHU}")
    old = stray(cmd, name="feishu-bot", exec_path=FEISHU)
    quoted = J.Proc(501, 500, ME, "??", 600.0, cmd, "/", "python", {}, None, (PY, FEISHU, "--job", "a b"))
    assert [(v.verdict, v.why) for v in J.judge_dupes([DAEMON, live, quoted, old], apps, 77, pol())] == [(J.KEEP, J.SOLE_COPY)]
    young, steady = twin(cmd, pid=502, ppid=500, age=10), twin(cmd, pid=503, ppid=500, age=900)
    out = J.judge_dupes([DAEMON, live, young, steady, old], apps, 77, pol())
    assert [(v.verdict, v.peer) for v in out] == [(J.REAP, 503)]
