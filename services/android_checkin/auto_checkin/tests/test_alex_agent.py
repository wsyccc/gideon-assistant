"""Offline regression tests: the flow runs first and the supervisor (runner) only steps in on failure.
Red if: the supervisor is called before the flow fails / even when the flow succeeds / the flow is skipped when the
chain is down / the dev-harness account layer is called again. Chinese status values mirror gideon.agents.runner.status()."""
from __future__ import annotations

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

from autocheckin import alex_agent

CHAIN_DOWN_STATUS = {
    "qwen": "未部署(没有 gateway.toml)",
    "codex": {"bin": "/x/codex", "accounts": [{"state": "冷却到 2026-10-21 (codex 400)"}]},
    "claude": {"bin": "/x/claude", "accounts": [{"state": "冷却到 2026-10-21 (session limit)"}]},
}


class TestKingAgent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prompt = Path(self.tmp.name) / "p.md"
        self.prompt.write_text("do it", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *, flow_rc, chain, sup_ok=False):
        calls = {"flow": 0, "sup": 0, "bark": 0}

        def flow(app, phase):
            calls["flow"] += 1
            return flow_rc

        def sup(*a):
            calls["sup"] += 1
            return sup_ok

        def bark(*a):
            calls["bark"] += 1

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = alex_agent.run_agent("wukong", "phase2", self.prompt, "ALEX_PHASE2_OK", flow=flow,
                                      supervisor=sup, chain_check=lambda: chain, bark=bark)
        return rc, calls, buf.getvalue()

    def test_flow_success_never_calls_supervisor_and_prints_marker(self):
        rc, c, out = self._run(flow_rc=0, chain=["claude"])
        self.assertEqual((rc, c["flow"], c["sup"]), (0, 1, 0))
        self.assertIn("ALEX_PHASE2_OK", out.splitlines())

    def test_chain_down_barks_but_flow_still_runs(self):
        rc, c, out = self._run(flow_rc=0, chain=[])
        self.assertEqual((rc, c["flow"], c["bark"], c["sup"]), (0, 1, 1, 0))

    def test_flow_fail_with_chain_down_returns_nonzero_without_supervisor(self):
        rc, c, _ = self._run(flow_rc=1, chain=[])
        self.assertEqual((rc, c["flow"], c["sup"]), (1, 1, 0))

    def test_flow_fail_calls_supervisor_once(self):
        rc, c, out = self._run(flow_rc=1, chain=["codex"], sup_ok=True)
        self.assertEqual((rc, c["sup"]), (0, 1))
        self.assertIn("ALEX_PHASE2_OK", out.splitlines())
        rc, c, _ = self._run(flow_rc=1, chain=["codex"], sup_ok=False)
        self.assertEqual((rc, c["sup"]), (1, 1))

    def test_chain_usable_pure(self):
        self.assertEqual(alex_agent.chain_usable(CHAIN_DOWN_STATUS), [])
        ok = dict(CHAIN_DOWN_STATUS, claude={"bin": "/x/claude", "accounts": [{"state": "可用"}]})
        self.assertEqual(alex_agent.chain_usable(ok), ["claude"])
        nobin = dict(ok, claude={"bin": "找不到 claude", "accounts": [{"state": "可用"}]})
        self.assertEqual(alex_agent.chain_usable(nobin), [])

    def test_check_chain_swallows_errors(self):
        def boom():
            raise RuntimeError("x")
        self.assertEqual(alex_agent.check_chain(boom), [])

    def test_flow_runs_with_claude_limited_and_codex_400_fake_runner(self):
        """With a fake runner where Claude is rate-limited and codex returns 400: the flow still runs first; on flow success the chain is never touched."""
        from gideon.agents.base import AgentResult, Attempt
        touched = []

        def fake_runner(task, chain=None):
            touched.append(task.name)
            return AgentResult(ok=False, attempts=[Attempt("codex", "failed", "400"),
                                                    Attempt("claude", "rate_limited", "session limit")])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = alex_agent.run_agent(
                "wukong", "phase2", self.prompt, "ALEX_PHASE2_OK",
                flow=lambda a, p: 0,
                supervisor=lambda *a: alex_agent.supervise(*a, run=fake_runner),
                chain_check=lambda: alex_agent.chain_usable(CHAIN_DOWN_STATUS), bark=lambda *a: None)
        self.assertEqual((rc, touched), (0, []))
        # flow fails -> only then the supervisor; supervisor (fake runner) fails on every tier -> non-zero, no fake success
        with contextlib.redirect_stdout(buf):
            rc = alex_agent.run_agent(
                "wukong", "phase2", self.prompt, "ALEX_PHASE2_OK",
                flow=lambda a, p: 1,
                supervisor=lambda *a: alex_agent.supervise(*a, run=fake_runner),
                chain_check=lambda: ["codex"], bark=lambda *a: None)
        self.assertEqual((rc, touched), (1, ["checkin-wukong-phase2"] * 3))   # tier by tier: qwen / codex / claude once each

    def _git_repo(self):
        import subprocess
        root = Path(self.tmp.name) / "repo"
        d = root / "services" / "android_checkin" / "auto_checkin"
        d.mkdir(parents=True)
        (d / "AGENT.md").write_text("old\n", encoding="utf-8")
        for a in (["init", "-q", "-b", "main"], ["add", "-A"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "c"]):
            subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)
        return root, d / "AGENT.md"

    def test_quarantine_moves_tree_write_to_state_and_leaves_tree_clean(self):
        """The supervisor writes experience into the main-tree AGENT.md -> afterwards the patch is in the state dir, the file
        is restored and git status is clean. Red if: not restored / no patch kept (experience lost) / tree still dirty."""
        import subprocess
        from unittest import mock
        root, agent_md = self._git_repo()
        agent_md.write_text("old\nnew note: tapped 540,1343\n", encoding="utf-8")
        with mock.patch.object(alex_agent, "STATE", Path(self.tmp.name) / "state"), \
                contextlib.redirect_stdout(io.StringIO()):
            files = alex_agent.quarantine_tree_writes("wukong", "phase1", root=root)
        self.assertEqual(files, ["services/android_checkin/auto_checkin/AGENT.md"])
        self.assertEqual(agent_md.read_text(encoding="utf-8"), "old\n")
        st = subprocess.run(["git", "-C", str(root), "status", "--porcelain", "-uno"], capture_output=True, text=True)
        self.assertEqual(st.stdout.strip(), "")
        patches = list((Path(self.tmp.name) / "state" / "experience-quarantine").glob("*.patch"))
        self.assertEqual(len(patches), 1)
        self.assertIn("540,1343", patches[0].read_text(encoding="utf-8"))
        with mock.patch.object(alex_agent, "STATE", Path(self.tmp.name) / "state"):   # clean tree: nothing to do
            self.assertEqual(alex_agent.quarantine_tree_writes("wukong", "phase1", root=root), [])

    def test_real_supervise_runs_quarantine(self):
        """The real path (no injected run) must quarantine worktree writes; red if supervise skips quarantine."""
        from unittest import mock
        from gideon.agents.base import AgentResult
        with mock.patch("gideon.agents.runner.run_agent", return_value=AgentResult(ok=False, attempts=[])), \
                mock.patch.object(alex_agent, "quarantine_tree_writes") as q, contextlib.redirect_stdout(io.StringIO()):
            alex_agent.supervise("wukong", "phase2", self.prompt, "ALEX_PHASE2_OK")
        q.assert_called_once()

    def test_supervise_uses_device_tools_and_logs_tails_on_failure(self):
        """The supervisor must use the device tier (to run adb / read the parent AGENT.md); on failure each tier's redacted output tail is logged."""
        from gideon.agents.base import AgentResult, Attempt
        seen = []

        def fake_runner(task, chain=None):
            seen.append(task)
            return AgentResult(ok=False, attempts=[
                Attempt("codex", "invalid_output", "no marker"),
                Attempt("claude", "failed", "permission denied token=" + "sk-ant-" + "oat01-abcdefghijklmnop")])

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertFalse(alex_agent.supervise("wukong", "phase2", self.prompt, "ALEX_PHASE2_OK", run=fake_runner))
        t = seen[0]
        self.assertEqual(t.tools, "device")
        self.assertIn(str(alex_agent.BASE.parent), t.add_dirs)
        self.assertIn("svc power stayon true", t.prompt)
        out = buf.getvalue()
        self.assertIn("[codex] invalid_output: no marker", out)
        self.assertIn("[claude] failed", out)
        self.assertNotIn("abcdefghijklmnop", out)

    def _tier_runner(self, seen, ok_tier=None, status="failed"):
        from gideon.agents.base import AgentResult, Attempt

        def run(task, chain):
            seen.append(chain)
            t = chain[0]
            if t == ok_tier:
                return AgentResult(ok=True, backend=t, text="OK1", attempts=[Attempt(t, "ok")])
            return AgentResult(ok=False, attempts=[Attempt(t, status, f"{t}-REASON")])
        return run

    def test_supervisor_chain_first_tier_is_qwen_then_codex_claude(self):
        """Supervisor chain in the unified order: qwen first; if all fail, each tier runs once in order and every failure reason is logged."""
        self.assertEqual(alex_agent.SUPERVISOR_CHAIN, ("qwen", "codex", "claude"))
        seen = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ok = alex_agent.supervise("wukong", "phase2", self.prompt, "OK1", run=self._tier_runner(seen))
        self.assertFalse(ok)
        self.assertEqual(seen, [("qwen",), ("codex",), ("claude",)])
        self.assertIn("qwen-REASON", buf.getvalue())

    def test_qwen_success_stops_chain(self):
        seen = []
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(alex_agent.supervise("wukong", "phase1", self.prompt, "OK1",
                                                 run=self._tier_runner(seen, ok_tier="qwen"),
                                                 moments_check=lambda app: self.fail("the first tier must not run the Moments check")))
        self.assertEqual(seen, [("qwen",)])

    def test_posted_check_after_qwen_killed_blocks_every_later_tier(self):
        """After Qwen is killed / times out, check Moments before rerunning with codex: posted -> no later tier runs (red without the check)."""
        import tempfile as _tf
        from autocheckin import state
        st = state.STATE
        state.STATE = Path(self.tmp.name)
        self.addCleanup(setattr, state, "STATE", st)
        seen = []
        with contextlib.redirect_stdout(io.StringIO()):
            ok = alex_agent.supervise("wukong", "phase1", self.prompt, "OK1",
                                      run=self._tier_runner(seen, ok_tier="claude", status="timeout"),
                                      moments_check=lambda app: "posted")
        self.assertTrue(ok)
        self.assertEqual(seen, [("qwen",)])
        self.assertIsNotNone(state.share_epoch("wukong"))

    def test_unknown_check_between_tiers_stops_and_alerts(self):
        seen, barks = [], []
        with contextlib.redirect_stdout(io.StringIO()):
            ok = alex_agent.supervise("wukong", "phase1", self.prompt, "OK1", run=self._tier_runner(seen),
                                      moments_check=lambda app: "unknown",
                                      moments_bark=lambda *a: barks.append(a))
        self.assertFalse(ok)
        self.assertEqual((seen, len(barks)), ([("qwen",)], 1))

    def test_not_posted_check_lets_next_tier_run_and_skipped_tier_needs_no_check(self):
        seen, checks = [], []
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(alex_agent.supervise(
                "wukong", "phase1", self.prompt, "OK1", run=self._tier_runner(seen, ok_tier="claude"),
                moments_check=lambda app: checks.append(1) or "not_posted"))
        self.assertEqual((seen, len(checks)), ([("qwen",), ("codex",), ("claude",)], 2))
        seen2, checks2 = [], []
        with contextlib.redirect_stdout(io.StringIO()):
            alex_agent.supervise("wukong", "phase1", self.prompt, "OK1",
                                 run=self._tier_runner(seen2, ok_tier="codex", status="skipped"),
                                 moments_check=lambda app: checks2.append(1) or "not_posted")
        self.assertEqual((len(seen2), len(checks2)), (2, 0))   # qwen skipped -> no check needed

    def test_success_marker_must_be_a_complete_line(self):
        self.assertTrue(alex_agent._has_success_marker("**ALEX_PHASE2_OK**\n", "ALEX_PHASE2_OK"))
        self.assertFalse(alex_agent._has_success_marker("no ALEX_PHASE2_OK here", "ALEX_PHASE2_OK"))

    def test_scheduled_trigger_paths_exist_and_no_rusty_paths(self):
        """Scripts triggered by gate schedules must exist on this host; no stale paths from the old host in the code."""
        from autocheckin import cli
        from autocheckin.adb import BASE
        for name in ("alex_phase1_py.sh", "alex_phase2_py.sh"):
            self.assertTrue((BASE / "alex" / name).exists(), name)
        for p in [*(BASE / "alex").glob("*.sh"), BASE / "autocheckin" / "cli.py"]:
            self.assertNotIn("/Users/rusty", p.read_text(encoding="utf-8"), str(p))
        self.assertTrue(callable(cli.cmd_gate))


if __name__ == "__main__":
    unittest.main()


class TestMomentsLiveCheck(unittest.TestCase):
    """Check Moments on the phone before rerunning a publish: posted -> success, no repost; not posted -> call the supervisor; unknown -> conservatively no repost + alert."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prompt = Path(self.tmp.name) / "p.md"
        self.prompt.write_text("do it", encoding="utf-8")
        self.addCleanup(self.tmp.cleanup)
        from autocheckin import state
        self._st = state.STATE
        state.STATE = Path(self.tmp.name)
        self.addCleanup(setattr, state, "STATE", self._st)

    def _run(self, verdict):
        calls = {"sup": 0, "mbark": 0}

        def sup(*a):
            calls["sup"] += 1
            return True

        def mbark(*a):
            calls["mbark"] += 1

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = alex_agent.run_agent("wukong", "phase1", self.prompt, "OK1", flow=lambda a, p: 1,
                                      supervisor=sup, chain_check=lambda: ["codex"], bark=lambda *a: None,
                                      moments_check=lambda app: verdict, moments_bark=mbark)
        return rc, calls, buf.getvalue()

    def test_posted_is_success_no_supervisor_and_last_share_backfilled(self):
        from autocheckin import state
        rc, c, out = self._run("posted")
        self.assertEqual((rc, c["sup"]), (0, 0))
        self.assertIn("OK1", out.splitlines())
        self.assertIsNotNone(state.share_epoch("wukong"))

    def test_not_posted_goes_to_supervisor(self):
        rc, c, _ = self._run("not_posted")
        self.assertEqual((rc, c["sup"], c["mbark"]), (0, 1, 0))

    def test_unknown_is_conservative_no_resend_and_alerts(self):
        rc, c, out = self._run("unknown")
        self.assertEqual((rc, c["sup"], c["mbark"]), (1, 0, 1))
        self.assertNotIn("OK1", out.splitlines())

    def test_parse_verdict(self):
        from autocheckin import moments_check as m
        self.assertEqual(m.parse_verdict("x\n**POSTED_TODAY**\n"), "posted")
        self.assertEqual(m.parse_verdict("NOT_POSTED_TODAY"), "not_posted")
        self.assertEqual(m.parse_verdict("看起来 POSTED_TODAY 吧"), "unknown")
        self.assertEqual(m.parse_verdict(""), "unknown")

    def test_check_with_fake_adb_three_states_and_errors(self):
        from autocheckin import moments_check as m

        class FakeAdb:
            def __init__(self):
                self.taps = []

            def wake(self):
                self.taps.append(("wake",))

            def release_stayon(self):
                self.taps.append(("release",))

            def launch(self, pkg, wait=8):
                self.taps.append(("launch", pkg))

            def tap2(self, x, y):
                self.taps.append(("tap2", x, y))

            def tap(self, x, y):
                self.taps.append(("tap", x, y))

            def swipe(self, *a):
                self.taps.append(("swipe",) + a)

            def screencap(self, p):
                self.taps.append(("shot",))

        import unittest.mock as um
        with um.patch.object(m.time, "sleep"):
            for text, want in (("POSTED_TODAY", "posted"), ("NOT_POSTED_TODAY", "not_posted"), ("gibberish", "unknown")):
                a = FakeAdb()
                got = m.check_posted_today("wukong", adb=a, reader=lambda *x, t=text: t, log=lambda s: None)
                self.assertEqual(got, want)
                self.assertNotIn(("tap", 966, 149), a.taps)          # never taps Publish
                self.assertEqual((a.taps[0], a.taps[-1]), (("wake",), ("release",)))

            def boom(*x):
                raise RuntimeError("image read crashed")
            self.assertEqual(m.check_posted_today("wukong", adb=FakeAdb(), reader=boom, log=lambda s: None), "unknown")
