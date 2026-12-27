# -*- coding: utf-8 -*-
"""gideon-dev dispatch: items go to a gideon-dev session started in a separate worktree, one at a time, verified by read-back.

Everything uses a fake claude (a script in a temp dir, not named `claude`, so it passes the network seal) + an injected git (worktree add copies the repo root's
backlog dir, simulating a checkout) + a temp backlog dir; the last test runs end to end against a real bare git repo. No real sessions, no git on the real repo.
"""
# Chinese literals left in this file are deliberate: 「实测:」/「知识:」 evidence markers parsed by backlog /
# knowledgereceipt, verification problem texts parsed by selfheal, and owner-facing notice wording.
from __future__ import annotations

import fcntl
from types import SimpleNamespace
import json
import shutil
import stat
from pathlib import Path

import pytest

from gideon.dev import backlog as B
from gideon.dev import cli as DCLI
from gideon.dev import dispatch as D
from gideon.dev import backlogdb as BD
from gideon.dev import rebaserecovery
from gideon.dev import relay as R

SID = "dddddddd-0000-1111-2222-333333333333"


class FakeGit:
    """Answers per subcommand; records what was called (args) and where (where). status / rev-list change by call number."""

    def __init__(self, status=("",), ahead=("0",), fetch_rc=0, branch_exists=False, branch_merged=True,
                 root_branch="main"):
        self.status, self.ahead, self.fetch_rc = list(status), list(ahead), fetch_rc
        self.branch_exists, self.branch_merged, self.root_branch = branch_exists, branch_merged, root_branch
        self.calls: list[tuple] = []
        self.where: list[tuple] = []

    def __call__(self, root, *args):
        self.calls.append(args)
        self.where.append((Path(root), args))
        if args[0] == "worktree":
            if args[1] == "add":
                wt = Path(args[-2])
                shutil.copytree(Path(self.root) / B.DIR, wt / B.DIR)        # simulate a checkout from origin/main
            elif args[1] == "remove":
                shutil.rmtree(args[-1], ignore_errors=True)
            return 0, ""
        if args[:2] == ("rev-parse", "--abbrev-ref"):
            p = Path(root)
            return 0, self.root_branch if p == Path(self.root) else "dispatch/" + p.name
        if args == ("rev-parse", "--verify", "-q", "HEAD^{commit}"):          # landed: resolve HEAD
            return 0, "f" * 40
        if args[:2] == ("rev-parse", "--verify"):
            return (0 if self.branch_exists else 1), ""
        if args[:3] == ("merge-base", "--is-ancestor", "f" * 40):            # landed: is HEAD on origin/main
            return (0 if self._ahead() == "0" else 1), ""
        if args[0] == "merge-base":
            return (0 if self.branch_merged else 1), ""
        if args[0] in ("branch", "merge"):
            return 0, ""
        if args[0] == "status":
            return 0, self.status.pop(0) if len(self.status) > 1 else self.status[0]
        if args[0] == "fetch":
            return self.fetch_rc, "" if self.fetch_rc == 0 else "fatal: unable to access"
        if args[0] == "rev-list":
            return 0, self._last_ahead
        raise AssertionError(f"unexpected git call {args}")

    def _ahead(self) -> str:
        """Each verification round takes the next "unpushed commit count" (landed decides once; the following rev-list --count uses the same number)."""
        self._last_ahead = self.ahead.pop(0) if len(self.ahead) > 1 else self.ahead[0]
        return self._last_ahead


class FakeLand:
    """Fake checker for the domain dev gate backstop: records start snapshots / verification calls; problem = text to return or exception to raise."""

    def __init__(self, problem="", bases=("b" * 40,)):
        self.problem_text, self.snaps, self.checks, self.bases = problem, [], [], list(bases)

    def snapshot(self, where):
        self.snaps.append(Path(where))
        return SimpleNamespace(base=self.bases[min(len(self.snaps), len(self.bases)) - 1])

    def problem(self, where, expert, snap):
        self.checks.append((Path(where), expert, snap.base))
        if isinstance(self.problem_text, Exception):
            raise self.problem_text
        return self.problem_text


def fake_claude(tmp_path: Path) -> str:
    """Fake claude: acts on $FAKE_PLAN -- writes the session file, changes the item status, writes the relay closing marker; records argv and cwd per call."""
    exe = tmp_path / "fake-claude"
    exe.write_text(r"""#!/usr/bin/env python3
import json, os, pathlib, sys
plan = json.loads(pathlib.Path(os.environ["FAKE_PLAN"]).read_text())
argv = sys.argv[1:]
with open(os.environ["FAKE_CALLS"], "a") as f:
    f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"),
                        "dispatch_env": os.environ.get("GIDEON_DISPATCH_SESSION"),
                        "dev_env": os.environ.get("GIDEON_DEV_SESSION")}) + "\n")
n = len(open(os.environ["FAKE_CALLS"]).read().splitlines())
if "rounds" in plan:                                         # one plan per call (first run, resume, repair round)
    plan = {**plan, **plan["rounds"][min(n - 1, len(plan["rounds"]) - 1)]}
flag = "--session-id" if "--session-id" in argv else "--resume"
sid = argv[argv.index(flag) + 1]
if plan.get("session"):
    d = pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-repo"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"type": "assistant", "uuid": "a-" + str(n), "timestamp": "2026-10-18T10:00:00Z",
           "message": {"role": "assistant", "stop_reason": "end_turn", "content": [{"type": "text", "text": "ok"}]}}
    with (d / (sid + ".jsonl")).open("a") as f:
        f.write(json.dumps(rec) + "\n")
st = plan.get("backlog")
if st:
    p = pathlib.Path(os.getcwd()) / plan["item_file"]           # the session edits the item inside its worktree
    s = p.read_text()
    for old in ("open", "doing"):
        s = s.replace('status = "%s"' % old, 'status = "%s"' % st)
    if st == "done":
        s = s.replace('evidence = ""', 'evidence = "tests/test_x.py green;%s"' % plan.get("evidence", "实测:fake session ran in the worktree;知识: 无新知识 — the fake session in the test fixture has nothing to capture"))
    if st == "blocked":
        s = s.rstrip("\n") + '\n\n[[log]]\nat = "2026-10-18T10:00:00+00:00"\ntext = "block:needs Alex to tap confirm on the phone"\n'
    p.write_text(s)
if plan.get("touch"):                                        # leave an uncommitted file (dirty worktree)
    (pathlib.Path(os.getcwd()) / plan["touch"]).write_text("x\n")
for rel, text in (plan.get("write") or {}).items():          # files written by a script the session ran (unrecognized by pre-bash; replay)
    w = pathlib.Path(os.getcwd()) / rel
    w.parent.mkdir(parents=True, exist_ok=True)
    w.write_text(text)
if plan.get("git_push"):                                     # real git: commit in its own worktree and push to main
    import subprocess
    if plan.get("write"):
        subprocess.run(["git", "add", "-A"], check=True)
    subprocess.run(["git", "commit", "-qam", "done"], check=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], check=True)
mk = plan.get("marker")
if mk:
    sd = pathlib.Path(os.environ["GIDEON_STATE_DIR"]) / "relay" / sid
    sd.mkdir(parents=True, exist_ok=True)
    (sd / mk).write_text("fake\n")
print(json.dumps({"result": "ok"}))
""")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temp repo root (backlog dir only) + fake claude + plan file. Returns a small toolbox."""
    root = tmp_path / "repo"
    (root / B.DIR).mkdir(parents=True)
    plan = tmp_path / "plan.json"
    calls = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_PLAN", str(plan))
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    pushed: list[tuple] = []
    monkeypatch.setattr(R, "push_passive", lambda t, b, category="dev.session": pushed.append((t, b)) or "")

    class Env:
        bl = B.Backlog(root)
        exe = fake_claude(tmp_path)
        cfg = tmp_path / "cfg"

        def set_plan(self, **kw):
            plan.write_text(json.dumps(kw))

        def calls(self):
            return [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []

        def dispatcher(self, git, notify=False, sids=None, **kw):
            git.root = root
            sids = iter(sids or [SID])
            kw.setdefault("land_check", FakeLand())   # the fake-git temp repo is not a real repo: the domain backstop passes by default; dedicated tests are test_land_*
            if "relay_factory" not in kw:      # relay's POLL sleep does not really sleep
                kw["relay_factory"] = lambda **k: R.Relay(sleep=lambda s: None, **k)
            return D.Dispatcher(root=root, config_dir=self.cfg, claude_bin=self.exe, git=git, notify=notify,
                                new_session_id=lambda: next(sids), **kw)
    e = Env()
    e.root, e.pushed = root, pushed
    return e


def item_file(e, it) -> str:
    return f"{B.DIR}/{it.id}.toml"          # relative: fake claude looks it up in its own cwd (worktree)


def distinct_failures(d):
    """Each item's verification text starts with its own blocker word: different fault identities per item (never trips the same-fault breaker), to test "stop the queue after N consecutive failures".
    (Fault identities drop words containing digits, so item ids never enter them -> use digit-free words to tell them apart)"""
    real, names = d.verify, iter(["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel", "india", "juliet"])

    def verify(item_id, where=None, ops=False):
        v = real(item_id, where, ops=ops)
        return v if v.result == D.VERIFIED else D.Verdict(v.result, f"stuck at {next(names)}: {v.detail}", v.problems)
    d.verify = verify
    return d


# ---------- dispatch state claim / release (bl-6ab84abf) ----------

def test_session_claims_before_start_and_releases_with_history(env, monkeypatch):
    # Red: _session doesn't claim before starting (DB mode: item not turned doing, current item empty) / wrap-up doesn't release or omits the result
    it = env.bl.add("claim wiring", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    seen = []
    real_claim, real_release = D.Dispatcher._claim, D.Dispatcher._release
    monkeypatch.setattr(D.Dispatcher, "_claim", lambda self, item, sid, rec: (
        seen.append(("claim", item.id, len(env.calls()))), real_claim(self, item, sid, rec))[1])
    monkeypatch.setattr(D.Dispatcher, "_release", lambda self, item, sid, hist: (
        seen.append(("release", item, (hist or {}).get("result"))), real_release(self, item, sid, hist))[1])
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.VERIFIED, out
    assert seen == [("claim", it.id, 0), ("release", it.id, D.VERIFIED)]      # the session hasn't started at claim time


def test_claim_released_when_setup_after_claim_raises(env, monkeypatch):
    # Red: raising after the claim and before the session starts (account / relay / snapshot) → current item not released, item stuck doing, queue never picks it up
    it = env.bl.add("crash after claim", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    seen = []
    real_release = D.Dispatcher._release
    monkeypatch.setattr(D.Dispatcher, "_release", lambda self, item, sid, hist: (
        seen.append((item, hist)), real_release(self, item, sid, hist))[1])

    def boom(**kw):
        raise RuntimeError("account credentials unreadable")
    with pytest.raises(RuntimeError):
        env.dispatcher(FakeGit(), relay_factory=boom).run(it.id)
    assert seen == [(it.id, None)] and not (D.state_dir() / "current.json").exists()


def test_refused_claim_starts_no_session(env, monkeypatch):
    # Red: a refused claim (another item dispatching / DB unreachable) still starts a session
    it = env.bl.add("claim refused", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    monkeypatch.setattr(D.Dispatcher, "_claim", lambda self, item, sid, rec: "another item is dispatching (bl-00000001)")
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.DEFERRED and "another item is dispatching" in out.detail
    assert env.calls() == []


# ---------- happy path ----------

def test_happy_path_verified_and_first_run_is_gideon_dev_in_own_worktree(env):
    # Fails if: dispatch does not start the session in the item's own worktree (sharing the repo-root worktree with the main session) / omits --agent gideon-dev
    # (expert definitions and the rules write gate never load) / the session's own done counts without read-back / worktree and branch are not cleaned after verification
    it = env.bl.add("small feature", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    git = FakeGit()
    [out] = env.dispatcher(git, notify=True).run(it.id)
    assert out.result == D.VERIFIED, out
    [call] = env.calls()
    wt = D.worktree_dir(it.id)
    assert call["cwd"] == str(wt) and not str(wt).startswith(str(env.root))      # outside the repo
    assert ("worktree", "add", "-q", "-B", f"dispatch/{it.id}", str(wt), "origin/main") in git.calls
    assert ("worktree", "remove", str(wt)) in git.calls and ("branch", "-D", f"dispatch/{it.id}") in git.calls
    assert ("merge", "--ff-only", "-q", "origin/main") in git.calls              # main worktree fast-forwarded
    assert not wt.exists()
    assert all(w == wt for w, a in git.where if a[0] in ("status", "rev-list"))   # verify only the worktree, never the main worktree
    assert "git push origin HEAD:main" in call["argv"][-1] and str(wt) in call["argv"][-1]
    argv = call["argv"]
    assert argv[argv.index("--agent") + 1] == "gideon-dev"
    assert argv[argv.index("--session-id") + 1] == SID
    assert it.id in argv[-1] and "backlog done" in argv[-1]          # the prompt names this item and the closing command
    assert ("fetch", "-q", "origin") in git.calls                   # fetch before verifying, so the comparison is against the real origin/main
    hist = (D.state_dir() / "history.jsonl").read_text().splitlines()
    assert json.loads(hist[-1])["result"] == D.VERIFIED
    assert not (D.state_dir() / "current.json").exists()
    assert env.pushed and "都做完了" in env.pushed[0][0]
    assert env.pushed[0][1].startswith(f"{it.id}「{it.title}」做完了")      # drop the title -> fails
    # The dispatcher never writes the repo: the item file was only changed by the session (fake claude set done); the log has nothing written by dispatch
    assert all("dispatch" not in e["text"] for e in env.bl.get(it.id).log[1:])   # [0] is the creation entry written by backlog add


# ---------- kind=ops: dispatched to the item's own domain expert, no worktree ----------

def test_agent_for_picks_expert_for_ops_and_domain_features():
    # Fails if: agent selection misses the kind branch / a domain expert's feature goes to gideon-dev again (old behaviour)
    ops = B.Item(id="bl-00000001", title="x", kind="ops", expert="gideon-ha")
    feat = B.Item(id="bl-00000002", title="x", kind="feature", expert="gideon-ha")
    dev = B.Item(id="bl-00000003", title="x", kind="feature", expert="gideon-dev")
    assert D.agent_for(ops) == "gideon-ha" and D.agent_for(feat) == "gideon-ha" and D.agent_for(dev) == "gideon-dev"


def test_domain_feature_dispatches_to_domain_expert_as_dev_session(env):
    # Fails if: an expert=gideon-ha feature goes to gideon-dev again / no worktree / no dev session marker
    #          (GIDEON_DEV_SESSION = session id; hooks use it to treat domain expert sessions as dev sessions) / ops sessions also carry the marker
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.VERIFIED and out.agent == "gideon-ha", out
    [call] = env.calls()
    argv = call["argv"]
    assert argv[argv.index("--agent") + 1] == "gideon-ha" and call["cwd"] == str(D.worktree_dir(it.id))
    assert call["dev_env"] == SID and call["dispatch_env"] == SID
    assert "You are gideon-ha" in argv[-1] and "docs/dev/dev-discipline.md" in argv[-1]


FOREIGN_TEXT = ("Domain dev gate backstop: changes the gideon-ha session landed on origin/main (bbbbbbbb..cccccccc) include files it doesn't own: "
                "rules/x.md (the gate's own files; commit abc1234 curtains). 主会话:check these commits")


def test_land_foreign_blocks_hands_off_to_main_session_without_alex(env):
    # Fails if: verification ignores what a domain session landed / a hit is still verified / the session repairs it (repair round) / self-heal re-dispatches /
    #          Alex is pushed / the item stays done (looks finished) / not parked (dependents keep running)
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    land = FakeLand(FOREIGN_TEXT)
    d = env.dispatcher(FakeGit(), notify=True, land_check=land)
    [out] = d.run(it.id)
    assert out.result == D.BLOCKED and out.detail.startswith("落地改动不归它:Domain dev gate backstop"), out
    assert it.id not in d._lands          # handing to the main session clears the start snapshot: after the main session reopens, re-dispatch starts from the new origin/main
    assert land.snaps == [D.worktree_dir(it.id)] and land.checks[0][1:] == ("gideon-ha", "b" * 40)
    assert len(env.calls()) == 1 and env.pushed == []                   # no repair round, no re-dispatch, no push to Alex
    assert it.id in D.parked_ids()
    got = env.bl.get(it.id)
    assert got.status == "blocked" and got.log[-1]["text"].startswith("block:主会话:落地改动不归它"), got.log[-2:]
    # Fails if: in file mode the worktree copy is also set to blocked -> after the main session reopens from the main checkout, re-dispatch is still blocked by it
    assert B.Backlog(D.worktree_dir(it.id)).get(it.id).status == "open"
    events = (D.state_dir() / "events.jsonl").read_text()
    assert '"foreign_landed"' in events and '"heal_hold_foreign"' in events


def test_land_foreign_reopen_reparks_so_failed_block_still_holds(env, monkeypatch):
    # Fails if: a session that wrote done is reopened before blocking -- the reopen voids the park, and when the block cannot be written (or the process
    #          exits midway) the queue re-dispatches before the main session checks
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done",       # write the main copy (as in DB mode: a single source of truth)
                 item_file=str(env.root / B.DIR / f"{it.id}.toml"))
    real = B.Backlog.transition

    def no_block(self, item_id, verb, *a, **kw):
        if verb == "block":
            raise B.BacklogError("cannot write")
        return real(self, item_id, verb, *a, **kw)
    monkeypatch.setattr(B.Backlog, "transition", no_block)
    d = env.dispatcher(FakeGit(), land_check=FakeLand(FOREIGN_TEXT))
    [out] = d.run(it.id)
    assert out.result == D.BLOCKED and env.bl.get(it.id).status == "open", out          # reopened, but block was not written
    assert D.reopen_gen(env.bl.get(it.id)) >= 1 and d.next_item() is None               # park still blocks; the queue does not reselect it


def test_land_foreign_parks_before_reopen_so_dying_in_between_still_holds(env, monkeypatch):
    # Fails if: reopen before park -- the process exits between the two steps, leaving an open item + an old park voided by the reopen,
    #          and the queue re-dispatches before the main session checks
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=str(env.root / B.DIR / f"{it.id}.toml"))
    real = D.Dispatcher._reopen

    def reopen_then_die(self, *a, **kw):
        real(self, *a, **kw)
        raise SystemExit("dispatcher process exits here")
    monkeypatch.setattr(D.Dispatcher, "_reopen", reopen_then_die)
    d = env.dispatcher(FakeGit(), land_check=FakeLand(FOREIGN_TEXT))
    with pytest.raises(SystemExit):
        d.run(it.id)
    assert env.bl.get(it.id).status == "open" and d.next_item() is None


def test_land_base_kept_in_process_until_verified(env):
    # Fails if: the start snapshot is dropped when verification fails (finish-time fetch failed / session record missing) -> a same-process re-dispatch starts
    #          from the new origin/main and last round's foreign commits fall outside the window; or the old snapshot is reused after verification passes
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    wt = D.worktree_dir(it.id)
    wt.mkdir(parents=True, exist_ok=True)
    d = env.dispatcher(FakeGit(), sids=SIDS, land_check=FakeLand("", bases=["1" * 40, "2" * 40]))
    seen, results = [], iter([D.UNVERIFIED, D.VERIFIED, D.VERIFIED])

    def drive(it_, rl, wt_, ops=False, extra=""):
        seen.append(d._lands[it_.id][1].base)
        return D.Outcome(it_.id, next(results), "x")
    d._drive = drive
    for _ in range(3):
        d._session(it, "gideon-ha", wt=wt, ops=False)
    assert seen == ["1" * 40, "1" * 40, "2" * 40] and it.id not in d._lands, seen


def test_land_foreign_hold_left_out_of_queue_stop_summary(env):
    # Fails if: when other items fail consecutively and stop the queue, the summary uses all results and pushes backstop hits meant only for the main session to Alex
    foreign = env.bl.add("HA curtain overreach", kind="feature", expert="gideon-ha", priority="P0", auto=True)
    others = [env.bl.add(f"i{n}", priority="P1", auto=True) for n in range(D.MAX_CONSECUTIVE_FAILS)]
    d = distinct_failures(env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0, land_check=FakeLand(FOREIGN_TEXT)))
    real = d.dispatch_one

    def one(item_id):
        env.set_plan(session=True, backlog=None, marker="done", item_file=item_file(env, env.bl.get(item_id)))
        return real(item_id)
    d.dispatch_one = one
    outs = d.run(max_items=10)
    assert outs[0].item == foreign.id and {o.item for o in outs[1:]} == {i.id for i in others}, outs
    assert any("队列已停" in t for t, _ in env.pushed), env.pushed
    assert not any(foreign.id in t + b or "curtain overreach" in t + b for t, b in env.pushed), env.pushed


def test_land_foreign_holds_do_not_stop_queue_or_push_alex(env):
    # Fails if: backstop hits count as consecutive failures -> the queue stops after the 3rd and a "3 consecutive failures" summary is pushed to Alex
    ids = [env.bl.add(f"item{i}", kind="feature", expert="gideon-ha", priority="P1", auto=True).id
           for i in range(D.MAX_CONSECUTIVE_FAILS + 1)]
    env.set_plan(session=True, marker="done")
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0, land_check=FakeLand(FOREIGN_TEXT))
    outs = d.run(max_items=10)
    assert sorted(o.item for o in outs) == sorted(ids) and all(o.result == D.BLOCKED for o in outs), outs
    assert env.pushed == [], env.pushed


def test_land_check_skips_gideon_dev_and_ops_sessions(env):
    # Fails if: gideon-dev (allowed to change generic code) / ops sessions are checked by domain ownership too -> every generic item is wrongly blocked
    land = FakeLand(FOREIGN_TEXT)
    dev = env.bl.add("change the dispatcher", kind="feature", expert="gideon-dev", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, dev))
    [out] = env.dispatcher(FakeGit(), land_check=land).run(dev.id)
    assert out.result == D.VERIFIED and land.snaps == [] and land.checks == [], out
    ops = env.bl.add("check HA logs", kind="ops", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, ops))
    [out] = env.dispatcher(FakeGit(), land_check=land, sids=["eeeeeeee-0000-1111-2222-333333333333"]).run(ops.id)
    assert out.result == D.VERIFIED and land.snaps == [] and land.checks == [], out


def test_land_check_crash_is_blocked_not_verified(env):
    # Fails if: verification crashes when the backstop itself raises / treats it as no hit and lets it pass (undecidable = block)
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    [out] = env.dispatcher(FakeGit(), land_check=FakeLand(RuntimeError("boom"))).run(it.id)
    assert out.result == D.BLOCKED and "cannot judge" in out.detail and "RuntimeError" in out.detail, out


def test_land_check_error_with_non_utf8_name_still_blocks_and_parks(env):
    # Fails if: the backstop exception text contains surrogates from non-UTF-8 file names and writing the foreign_landed event raw raises
    #          UnicodeEncodeError, aborting verification before park
    import os
    it = env.bl.add("HA: add a curtain scene", kind="feature", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    boom = RuntimeError("unreadable " + os.fsdecode(b"zz-\xff.md"))
    [out] = env.dispatcher(FakeGit(), land_check=FakeLand(boom)).run(it.id)
    assert out.result == D.BLOCKED and "zz-\\xff.md" in out.detail and it.id in D.parked_ids(), out
    assert '"foreign_landed"' in (D.state_dir() / "events.jsonl").read_text(encoding="utf-8")


def test_ops_item_has_no_dev_session_marker(env):
    # Fails if: ops (read-only investigation) sessions also carry the dev session marker -> they could change their domain's code, bypassing "code needs a worktree + verification"
    it = env.bl.add("check calendar timezone data", kind="ops", expert="gideon-calendar", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    env.dispatcher(FakeGit()).run(it.id)
    [call] = env.calls()
    assert call["dev_env"] is None and call["dispatch_env"] == SID


def test_ops_item_dispatches_to_its_expert_without_worktree(env):
    # Fails if: ops items still go to gideon-dev / still get a separate worktree (no code to write, no isolation needed) / the choice is not written to history
    it = env.bl.add("check calendar timezone data", kind="ops", expert="gideon-calendar", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    git = FakeGit()
    [out] = env.dispatcher(git, notify=True).run(it.id)
    assert out.result == D.VERIFIED and out.agent == "gideon-calendar", out
    [call] = env.calls()
    assert call["cwd"] == str(env.root)                       # no separate worktree; the session starts in the main checkout
    argv = call["argv"]
    assert argv[argv.index("--agent") + 1] == "gideon-calendar"
    assert not D.worktree_dir(it.id).exists()
    assert git.calls == []                                    # ops does not fetch, create a worktree, or check the git tree
    hist = json.loads((D.state_dir() / "history.jsonl").read_text().splitlines()[-1])
    assert hist["agent"] == "gideon-calendar"                  # the choice was written to dispatch history
    assert "gideon-calendar" in out.line()


def test_ops_refuses_when_leftover_worktree_exists(env):
    # Fails if (found by adversarial review): an item that used to be kind=feature/bug (worktree created, possibly unpushed
    # changes) is recast as ops; the ops path never touches the worktree -- it would silently abandon the half-done work and verify the item as ops.
    # It must refuse first and point to `dispatch clean <id>`; never bypass it and start an ops session.
    it = env.bl.add("was writing code", kind="ops", expert="gideon-ha", auto=True)
    leftover = D.worktree_dir(it.id)
    leftover.mkdir(parents=True)
    (leftover / "half.txt").write_text("half-done code\n")
    D.park(D.Outcome(it.id, D.UNVERIFIED, "failed before"))   # already parked before this named dispatch
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.REFUSED and "dispatch clean" in out.detail and str(leftover) in out.detail
    assert env.calls() == [] and (leftover / "half.txt").exists()      # no session started; the leftover half-done work is untouched
    # Fails if: unpark runs before we are really dispatching -- this path never
    # started a session, so REFUSED must not clear the protection mark
    assert it.id in D.parked_ids()


def test_ops_verify_ignores_main_tree_git_state(env):
    # Fails if: ops verification checks the main checkout's git tree (nothing to collect; a dirty / unpushed shared main worktree is not this item's problem)
    (env.root / "progress.md").write_text("uncommitted change by the main session\n")
    it = env.bl.add("x", kind="ops", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    [out] = env.dispatcher(FakeGit(fetch_rc=128)).run(it.id)    # even fetch would fail; the ops path must not call it at all
    assert out.result == D.VERIFIED, out


def test_ops_item_can_block_and_agent_recorded(env):
    # Fails if: an ops session that blocked records the wrong agent, or is resumed as a repairable failure
    it = env.bl.add("needs a human decision", kind="ops", expert="gideon-ha", auto=True)
    env.set_plan(session=True, backlog="blocked", marker="blocked", item_file=item_file(env, it))
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.BLOCKED and out.agent == "gideon-ha"
    assert len(env.calls()) == 1                                # no repair round


def test_ops_missing_live_test_gets_repair_with_expert_agent(env):
    # Fails if: the ops repair round loses --agent (expert definition gone) / the repair prompt is the code-writing one (worktree / git push)
    it = env.bl.add("x", kind="ops", expert="gideon-ha", auto=True)
    env.set_plan(item_file=item_file(env, it), session=True, rounds=[
        {"backlog": "done", "marker": "done", "evidence": "only said so verbally"},
        {"marker": "done"},                  # live test not fixed, repair rounds still fail -> blocked after max_repairs
    ])
    [out] = env.dispatcher(FakeGit(), max_repairs=1).run(it.id)
    assert out.result == D.BLOCKED and out.agent == "gideon-ha" and "缺实测" in out.detail, out
    first, fix = env.calls()
    assert first["argv"][first["argv"].index("--agent") + 1] == "gideon-ha" and first["cwd"] == str(env.root)
    assert fix["argv"][fix["argv"].index("--resume") + 1] == SID
    assert fix["argv"][fix["argv"].index("--agent") + 1] == "gideon-ha"
    assert "git push" not in fix["argv"][-1] and "commit and push" not in fix["argv"][-1]
    assert "no separate worktree" in fix["argv"][-1]          # tells it explicitly: this item writes no code and has no separate worktree


# ---------- single-flight lock ----------

def test_second_dispatch_refused_while_lock_held(env, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", D.dispatch_host())      # bl-bf54434f: dispatch commands only run on the dispatch host (friday since bl-0ba23bee)
    # Fails if: flock removed / lock not checked -> two sessions edit code in one worktree at the same time
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    D.state_dir().mkdir(parents=True, exist_ok=True)
    with (D.state_dir() / D.LOCK).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert D.running() is True
        [out] = env.dispatcher(FakeGit()).run(it.id)
        assert out.result == D.REFUSED and "one at a time" in out.detail
        assert DCLI.main(["dispatch", "start", it.id]) == 3       # background start checks the lock first instead of spawning a useless process
    assert env.calls() == []
    assert D.running() is False


# ---------- refusals before start ----------

def test_dirty_main_tree_does_not_block_dispatch(env):
    # Fails if: dirty changes / unpushed commits in the main worktree still cause a refusal (previously the item file had to be moved out to dispatch)
    (env.root / "progress.md").write_text("uncommitted change by the main session\n")
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    git = FakeGit()
    [out] = env.dispatcher(git).run(it.id)
    assert out.result == D.VERIFIED, out
    assert (env.root / "progress.md").read_text() == "uncommitted change by the main session\n"
    assert not any(w == env.root and a[0] == "status" for w, a in git.where)


@pytest.mark.parametrize("git,why", [
    (FakeGit(fetch_rc=128), "fetch failed"),
    (FakeGit(branch_exists=True, branch_merged=False), "not merged into origin/main"),
])
def test_refuse_on_fetch_failure_or_unmerged_leftover_branch(env, git, why):
    # Fails if: dispatching after a failed fetch (worktree cut from a stale origin/main) / a leftover branch with unmerged commits is overwritten with -B
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    [out] = env.dispatcher(git).run(it.id)
    assert out.result == D.REFUSED and why in out.detail
    assert env.calls() == [] and not any(a[:2] == ("worktree", "add") for a in git.calls)


def test_refuse_item_not_on_origin_main_and_drop_fresh_worktree(env, monkeypatch):
    # Fails if: an item only in the main worktree (not pushed) is dispatched -> backlog start in the worktree cannot find it; or a freshly created worktree is not removed
    it = env.bl.add("x", auto=True)
    git = FakeGit()
    real = git.__call__

    def no_item(root, *args):
        rc, out = real(root, *args)
        if args[:2] == ("worktree", "add"):
            (Path(args[-2]) / B.DIR / f"{it.id}.toml").unlink()
        return rc, out
    git.__call__ = no_item
    d = env.dispatcher(git)
    d.git = no_item
    [out] = d.run(it.id)
    assert out.result == D.REFUSED and "has not been pushed to origin/main" in out.detail
    assert not D.worktree_dir(it.id).exists() and env.calls() == []


def test_unverified_keeps_worktree_and_rerun_reuses_it(env):
    # Fails if: the worktree is deleted without passing verification (half-done work lost) / rebuilt and overwritten on re-dispatch / named re-dispatch does not clear the blocked mark
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog=None, marker="done", item_file=item_file(env, it))
    git = FakeGit()
    [out] = env.dispatcher(git, max_repairs=0).run(it.id)
    wt = D.worktree_dir(it.id)
    assert out.result == D.UNVERIFIED and str(wt) in out.detail and wt.exists()
    assert it.id in D.parked_ids()
    (wt / "half.txt").write_text("half\n")
    git2 = FakeGit()
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    [out2] = env.dispatcher(git2, sids=["eeeeeeee-0000-1111-2222-333333333333"]).run(it.id)
    assert not any(a[:2] == ("worktree", "add") for a in git2.calls)
    assert env.calls()[-1]["cwd"] == str(wt) and out2.result == D.VERIFIED
    assert it.id not in D.parked_ids()


def test_refuse_done_or_unknown_item(env):
    # Fails if: a session starts for an already done / nonexistent item
    it = env.bl.add("x")
    env.bl.transition(it.id, "done", "e;实测: n/a — fake item inside a test")
    assert env.dispatcher(FakeGit()).run(it.id)[0].result == D.REFUSED
    assert env.dispatcher(FakeGit()).run("bl-nope")[0].result == D.REFUSED
    assert env.calls() == []


# ---------- the three verification conditions ----------

@pytest.mark.parametrize("plan_backlog,git,why", [
    ("", FakeGit(), "未 done:排期状态是 open"),                             # session says done, item not done
    ("done", FakeGit(status=[" M progress.md"]), "工作树脏:工作树不干净"),  # not committed cleanly
    ("done", FakeGit(ahead=["1"]), "未在 origin:有 1 个提交没推"),          # not pushed
])
def test_verify_requires_done_clean_and_pushed(env, plan_backlog, git, why):
    # Fails if: any of the three is not read back and a session that "says it's done" is verified; or the failure detail does not name the item
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog=plan_backlog or None, marker="done", item_file=item_file(env, it))
    # Tests verification only: self-heal off ("not pushed" is a process gate; self-heal re-dispatches with the original text; see test_selfheal_process.py for that path)
    [out] = env.dispatcher(git, max_repairs=0, heal=False).run(it.id)
    assert out.result == D.UNVERIFIED and why in out.detail, out


def test_verify_returns_each_specific_problem(env):
    # Fails if: verify reports only the first problem / gives no kind (repair hints cannot be per problem) / done without a live test passes / git failure counted as repairable
    it = env.bl.add("x", auto=True)
    wt = env.root
    d = env.dispatcher(FakeGit(status=[" M a.py"], ahead=["2"]))
    v = d.verify(it.id, wt)
    assert v.result == D.UNVERIFIED and [p.kind for p in v.problems] == [D.NOT_DONE, D.DIRTY, D.NOT_PUSHED]
    assert v.repairable
    f = env.root / B.DIR / f"{it.id}.toml"                                   # bypass backlog done and set done by hand
    f.write_text(f.read_text().replace('status = "open"', 'status = "done"')
                 .replace('evidence = ""', 'evidence = "tests/test_x.py green;实测: n/a"'))   # n/a without a reason
    v = env.dispatcher(FakeGit()).verify(it.id, wt)
    assert [p.kind for p in v.problems] == [D.NO_EVIDENCE] and "缺实测" in v.detail and v.repairable
    assert "n/a" in v.detail                                                   # the failure says what is missing
    v = env.dispatcher(FakeGit(fetch_rc=128)).verify(it.id, wt)
    assert D.GIT_ERROR in [p.kind for p in v.problems] and not v.repairable
    (env.root / B.DIR / f"{it.id}.toml").write_text("broken toml = [\n")              # the session broke the item file
    v = env.dispatcher(FakeGit()).verify(it.id, wt)
    assert v.result == D.UNVERIFIED and v.problems[0].kind == D.NOT_DONE and "读不到排期" in v.detail


def test_verify_reports_open_review_debt_without_changing_result(env):
    # Fails if: a "review debt" item that commitgate recorded for the branch is still open and the VERIFIED report does not show it;
    # or conversely -- reporting it also changes the verdict (debt is only a remark, not a gate)
    from gideon.dev import review as RV
    it = env.bl.add("x", auto=True)
    f = env.root / B.DIR / f"{it.id}.toml"
    f.write_text(f.read_text().replace('status = "open"', 'status = "done"')
                 .replace('evidence = ""', 'evidence = "tests/test_x.py green;实测:ran in the dispatch tests;知识: 无新知识 — the fake session in the test fixture has nothing to capture"'))
    debt = env.bl.add(f"{RV.DEBT_TITLE_PREFIX}main", kind="chore", priority="P3")
    v = env.dispatcher(FakeGit()).verify(it.id, env.root)
    assert v.result == D.VERIFIED and debt.id in v.detail


def test_verify_silent_when_no_review_debt_open(env):
    # With no debt item, no "review debt pending" remark should be produced
    it = env.bl.add("x", auto=True)
    f = env.root / B.DIR / f"{it.id}.toml"
    f.write_text(f.read_text().replace('status = "open"', 'status = "done"')
                 .replace('evidence = ""', 'evidence = "tests/test_x.py green;实测:ran in the dispatch tests;知识: 无新知识 — the fake session in the test fixture has nothing to capture"'))
    v = env.dispatcher(FakeGit()).verify(it.id, env.root)
    assert v.result == D.VERIFIED and "审查欠账" not in v.detail


def test_verify_review_debt_check_never_crashes_a_verified_result(env, monkeypatch):
    # Fails if: this optional remark only caught BacklogError -- DB unreachable
    # (BD.Unreachable and the like) or other surprises escaped from a verify() that had already decided VERIFIED, turning a finished item into a crashed verification
    it = env.bl.add("x", auto=True)
    f = env.root / B.DIR / f"{it.id}.toml"
    f.write_text(f.read_text().replace('status = "open"', 'status = "done"')
                 .replace('evidence = ""', 'evidence = "tests/test_x.py green;实测:ran in the dispatch tests;知识: 无新知识 — the fake session in the test fixture has nothing to capture"'))

    calls = {"n": 0}

    class Boom(B.Backlog):
        def items(self):
            calls["n"] += 1
            if calls["n"] > 1:            # let the first call (verify's own get(item_id)) through, fail only the second (review debt lookup)
                raise RuntimeError("a surprise that is not a BacklogError")
            return super().items()
    monkeypatch.setattr(B, "Backlog", Boom)
    v = env.dispatcher(FakeGit()).verify(it.id, env.root)
    assert v.result == D.VERIFIED and "审查欠账" not in v.detail


def test_missing_live_test_gets_repair_round_with_reopen_hint(env):
    # Fails if: evidence without a live-test section is verified / the repair hint does not say how to change the evidence of a done item (reopen, then done)
    it = env.bl.add("x", auto=True)
    env.set_plan(item_file=item_file(env, it), session=True, rounds=[
        {"backlog": "done", "marker": "done", "evidence": "only ran unit tests"},
        {"marker": "done"},
    ])
    [out] = env.dispatcher(FakeGit(), max_repairs=1).run(it.id)
    assert out.result == D.BLOCKED and "缺实测" in out.detail
    fix = env.calls()[1]["argv"][-1]
    assert "缺实测" in fix and f"backlog reopen {it.id}" in fix


def test_blocked_item_reported_as_blocked(env):
    # Fails if: a session that blocked (needs Alex) is recorded as unverified / verified, and the notice does not show what he must do
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="blocked", marker="blocked", item_file=item_file(env, it))
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.BLOCKED and "phone" in out.detail


# ---------- a session that never started is not waited on ----------

def test_session_never_started_does_not_enter_relay(env):
    # Fails if: claude fails to start (no session file) and relay is entered anyway -> relay waits forever for the session file and the queue hangs all night
    it = env.bl.add("x", auto=True)
    env.set_plan(session=False, item_file=item_file(env, it))

    class NoRelay(R.Relay):
        def run(self):
            raise AssertionError("session never started but relay was entered")
    [out] = env.dispatcher(FakeGit(), relay_factory=NoRelay).run(it.id)
    assert out.result == D.UNVERIFIED and "会话没起来" in out.detail
    assert not (D.state_dir() / "current.json").exists()
    assert env.bl.get(it.id).status == "open"          # the dispatcher did not change the item -> it cannot dirty the worktree


def test_claude_binary_missing_is_unverified_not_crash(env):
    # Fails if: with claude not on PATH the whole dispatch raises and leaves the lock and current.json behind
    it = env.bl.add("x", auto=True)
    d = env.dispatcher(FakeGit())
    d.claude_bin = str(env.root / "no-such-claude")
    [out] = d.run(it.id)
    assert out.result == D.UNVERIFIED and "rc=-2" in out.detail
    assert D.running() is False


# ---------- resumes go through relay and keep the expert ----------

def test_relay_gets_agent_and_item_specific_continue_prompt(env):
    # Fails if: relay resumes without --agent (the resumed round loses the expert definition) / the resume prompt does not mention the item
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it))
    seen = {}

    def factory(**kw):
        r = R.Relay(**kw)
        seen["relay"] = r
        return r
    [out] = env.dispatcher(FakeGit(), relay_factory=factory).run(it.id)
    r = seen["relay"]
    assert r.agent == "gideon-dev" and r.cwd == D.worktree_dir(it.id) and r.notify is False
    assert it.id in r.continue_prompt() and "relay done --session " + SID in r.continue_prompt()
    assert r.own_last_uuid                       # first run stopped without a marker -> treated as "our own resumed round", nudged after 2 minutes
    assert out.result == D.VERIFIED


# ---------- queue ----------

SIDS = [SID, "eeeeeeee-0000-1111-2222-333333333333", "ffffffff-0000-1111-2222-333333333333",
        "99999999-0000-1111-2222-333333333333", "88888888-0000-1111-2222-333333333333"]


def test_queue_picks_auto_open_by_priority_only(env):
    # Fails if: the queue dispatches items that are not auto / are doing
    manual = env.bl.add("manual", priority="P0")
    first = env.bl.add("first", priority="P1", auto=True)
    doing = env.bl.add("in progress", priority="P0", auto=True)
    env.bl.transition(doing.id, "start")
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item().id == first.id
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, first))
    outs = d.run(max_items=5)
    assert [o.item for o in outs] == [first.id] and outs[0].result == D.VERIFIED
    assert env.bl.get(manual.id).status == "open"


# ---------- dependencies (two items split by backlog intake, chained with depends_on) ----------

def test_next_item_skips_dependent_until_dependency_done(env):
    # Fails if: the item is dispatched while its dependency is not done (it should wait until the dependency is done); or it is still skipped after the dependency is done
    code = env.bl.add("change code", priority="P0", auto=True)
    ops = env.bl.add("change config", priority="P0", auto=True, depends_on=[code.id])
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item().id == code.id                        # dependency not done, the ops item is not selected yet
    env.bl.transition(code.id, "start")
    env.bl.transition(code.id, "done", "x;实测: n/a — fake item inside a test")
    assert d.next_item().id == ops.id                          # dependency done, its turn now


def test_next_item_is_read_only_and_does_not_write_blocked_statuses(env):
    # Fails if: next_item() writes blocked itself -- `dispatch next`
    # (documented as read-only) and tick()'s pre-check before taking the cross-host lock both call it without a lock, possibly concurrently; it must have no write side effects
    a = env.bl.add("step one", priority="P0", auto=True)
    b = env.bl.add("step two", priority="P0", auto=True, depends_on=[a.id])
    env.bl.transition(a.id, "block", "needs Alex to decide")
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item() is None                  # nothing selectable (dependency is dead), but nothing must be written because of it
    assert env.bl.get(b.id).status == "open"       # still open -- cascading to blocked is _propagate_blocked_deps's job


def test_propagate_blocked_deps_cascades_two_levels(env):
    # Fails if: after the dependency is blocked this item is still dispatchable (it should be cascaded to blocked naming the dependency);
    # deeper dependencies (c depends on b, b depends on a) are not cascaded all the way in one call
    a = env.bl.add("step one", priority="P0", auto=True)
    b = env.bl.add("step two", priority="P0", auto=True, depends_on=[a.id])
    c = env.bl.add("step three", priority="P0", auto=True, depends_on=[b.id])
    env.bl.transition(a.id, "block", "needs Alex to decide")
    d = env.dispatcher(FakeGit(), sids=SIDS)
    d._propagate_blocked_deps()
    assert env.bl.get(b.id).status == "blocked" and a.id in env.bl.get(b.id).log[-1]["text"]
    assert env.bl.get(c.id).status == "blocked" and b.id in env.bl.get(c.id).log[-1]["text"]
    assert d.next_item() is None                   # only now is nothing really selectable


def test_propagate_blocked_deps_survives_concurrent_state_change(env, monkeypatch):
    # Fails if: after the snapshot is read, b is changed to done elsewhere (a manual terminal /
    # another tool) before the real transition -- apply_op does not allow a non-open status to become blocked (reopen first),
    # so bl.transition raises BacklogError; uncaught, that benign race would crash the whole cascade scan
    a = env.bl.add("step one", priority="P0", auto=True)
    b = env.bl.add("step two", priority="P0", auto=True, depends_on=[a.id])
    env.bl.transition(a.id, "block", "needs Alex to decide")
    real_items = B.Backlog.items
    raced = False

    def items_then_race(self):
        nonlocal raced
        out = real_items(self)
        if not raced:                               # inject only on the first snapshot read (otherwise transition() itself
            raced = True                             # calls items() again and recursively triggers the race forever)
            env.bl.transition(b.id, "start")         # after the snapshot is read, b is changed to doing elsewhere first
            env.bl.transition(b.id, "done", "x;实测: n/a — fake item inside a test")
        return out
    monkeypatch.setattr(B.Backlog, "items", items_then_race)
    d = env.dispatcher(FakeGit(), sids=SIDS)
    d._propagate_blocked_deps()                     # must not raise
    assert env.bl.get(b.id).status == "done"         # b keeps the state set elsewhere and is not forced to blocked


def test_dispatch_one_refuses_when_dependency_not_ready(env):
    # Fails if: a named `dispatch run <id>` goes straight into dispatch_one() and
    # ignores depends_on entirely -- an ops item with side effects would run before its code dependency has landed
    code = env.bl.add("change code", auto=True)
    ops = env.bl.add("change config", auto=True, depends_on=[code.id])
    d = env.dispatcher(FakeGit(), sids=SIDS)
    [out] = d.run(ops.id)
    assert out.result == D.REFUSED and code.id in out.detail
    assert env.bl.get(ops.id).status == "open"     # refusal does not change the item status and leaves no trace


def test_queue_run_cascades_blocked_deps_end_to_end(env):
    # Fails if: running the queue for real (lock-holding run()), the item with a dead dependency is not cascaded to blocked (_propagate_blocked_deps
    # not wired into run()'s loop), and the queue gets stuck on it or dispatches it wrongly
    a = env.bl.add("step one", priority="P0", auto=True)
    b = env.bl.add("step two", priority="P0", auto=True, depends_on=[a.id])
    good = env.bl.add("unrelated", priority="P1", auto=True)
    env.bl.transition(a.id, "block", "needs Alex to decide")
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, good))
    d = env.dispatcher(FakeGit(), sids=SIDS)
    outs = d.run(max_items=5)
    assert [o.item for o in outs] == [good.id] and outs[0].result == D.VERIFIED   # only the item unrelated to the dependency was dispatched
    assert env.bl.get(b.id).status == "blocked" and a.id in env.bl.get(b.id).log[-1]["text"]


def test_next_item_treats_done_but_parked_dependency_as_not_ready(env):
    # Fails if: the dependency's session wrote `backlog done` to the DB but has not really pushed
    # (dispatch verification failed and marked it unverified/blocked in the state dir, see park()) -- such "status=done but not really
    # landed" must not count as satisfied, or the dependent item is dispatched before the dependency's code is merged into origin/main
    code = env.bl.add("change code", priority="P0", auto=True)
    ops = env.bl.add("change config", priority="P0", auto=True, depends_on=[code.id])
    env.bl.transition(code.id, "start")
    env.bl.transition(code.id, "done", "x;实测: n/a — fake item inside a test")       # the session wrote the DB directly and has not really pushed
    D.park(D.Outcome(code.id, D.UNVERIFIED, "未在 origin:有提交没推到 origin/main"))
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item() is None                                            # the code has not really landed; the ops item must not be dispatched
    D.unpark(code.id)                                                       # after it is pushed (cleared by a manual dispatch run)
    assert d.next_item().id == ops.id                                       # only now is it really its turn


def test_dispatch_one_does_not_clear_park_marker_when_refusing_a_done_item(env):
    # Fails if: running `dispatch run <its own id>` on a status=done dependency parked because it was not really pushed
    # -- it is refused for "status is done", but if unpark ran unconditionally before the refusal,
    # the protection mark would be cleared and its dependent would be wrongly judged "really usable" by `dep_ready()`
    code = env.bl.add("change code", priority="P0", auto=True)
    ops = env.bl.add("change config", priority="P0", auto=True, depends_on=[code.id])
    env.bl.transition(code.id, "start")
    env.bl.transition(code.id, "done", "x;实测: n/a — fake item inside a test")       # the session wrote the DB directly and has not really pushed
    D.park(D.Outcome(code.id, D.UNVERIFIED, "未在 origin:有提交没推到 origin/main"))
    d = env.dispatcher(FakeGit(), sids=SIDS)
    [out] = d.run(code.id)                     # named re-dispatch of itself (status=done, refused)
    assert out.result == D.REFUSED and "status is done" in out.detail
    assert code.id in D.parked_ids()           # the protection mark remains -- landing was never really confirmed, so it must not be cleared
    assert d.next_item() is None               # the ops item still must not be dispatched


def test_dispatch_cli_unpark_clears_marker_after_manual_confirmation(env, monkeypatch):
    # Fails if: after a status=done parked item is confirmed manually pushed,
    # no command can clear the protection mark -- `dispatch run` refuses on status=done before unpark,
    # and `dispatch clean` does not touch parked_ids. `dispatch unpark <id> --reason …` is the manual exit for this case.
    code = env.bl.add("change code", priority="P0", auto=True)
    ops = env.bl.add("change config", priority="P0", auto=True, depends_on=[code.id])
    env.bl.transition(code.id, "start")
    env.bl.transition(code.id, "done", "x;实测: n/a — fake item inside a test")
    D.park(D.Outcome(code.id, D.UNVERIFIED, "未在 origin:有提交没推到 origin/main"))
    assert env.dispatcher(FakeGit(), sids=SIDS).next_item() is None   # before clearing: the ops item must not be dispatched
    monkeypatch.setattr(B.C, "REPO_ROOT", env.root)
    assert DCLI.main(["dispatch", "unpark", code.id, "--reason", "pushed manually, landed verified"]) == 0
    assert code.id not in D.parked_ids()
    assert env.dispatcher(FakeGit(), sids=SIDS).next_item().id == ops.id   # after clearing: only now is it really its turn
    # An id that is not parked also works; there is just nothing to clear (no error)
    assert DCLI.main(["dispatch", "unpark", ops.id, "--reason", "whatever"]) == 0


def test_dispatch_cli_unpark_refuses_open_item_point_to_normal_retry(env, monkeypatch):
    # Fails if: unpark only checks parked_ids() and ignores whether status is done --
    # a failed status=open/doing item could have its protection mark removed directly, bypassing "verify again", which is more dangerous than
    # the normal `dispatch run <id>` (that path clears it only after a successful re-dispatch)
    it = env.bl.add("x", auto=True)
    D.park(D.Outcome(it.id, D.UNVERIFIED, "failed before"))
    monkeypatch.setattr(B.C, "REPO_ROOT", env.root)
    assert DCLI.main(["dispatch", "unpark", it.id, "--reason", "whatever"]) == 2
    assert it.id in D.parked_ids()                 # refused; the protection mark stays as is


# ---------- self-repair after failed verification ----------

def test_one_repair_round_resumes_same_session_and_verifies(env):
    # Fails if: a failed verification is recorded unverified and stops (no repair) / repair starts a new session (--session-id) instead of --resume of the original
    # / the repair prompt does not name the failed checks / sessions (first and repair rounds) lack GIDEON_DISPATCH_SESSION (relay start inside would grab the lock)
    it = env.bl.add("x", auto=True)
    env.set_plan(item_file=item_file(env, it), session=True, rounds=[
        {"backlog": None, "marker": "done"},                 # first run: says done, item not done
        {"backlog": "done", "marker": "done"},               # repair round: fixes it
    ])
    [out] = env.dispatcher(FakeGit(), notify=True).run(it.id)
    assert out.result == D.VERIFIED, out
    first, fix = env.calls()
    assert "--session-id" in first["argv"] and fix["argv"][fix["argv"].index("--resume") + 1] == SID
    assert "--session-id" not in fix["argv"]
    assert "verification failed" in fix["argv"][-1] and "未 done" in fix["argv"][-1] and "backlog done " + it.id in fix["argv"][-1]
    assert "relay done --session " + SID in fix["argv"][-1]                 # placeholder replaced by the real command
    assert first["dispatch_env"] == SID and fix["dispatch_env"] == SID
    events = [json.loads(x)["event"] for x in (R.session_dir(SID) / "events.jsonl").read_text().splitlines()]
    assert events.count("dispatch_repair") == 1
    assert it.id not in D.parked_ids() and not any("blocked" in t for t, _ in env.pushed)


def test_two_failed_repairs_block_item_and_queue_continues(env):
    # Fails if: more than 2 repair rounds / still failing after two rounds without blocked + Bark / marking blocked stops the queue (next item not dispatched)
    # / the next queue run picks this item up again
    bad = env.bl.add("bad", priority="P1", auto=True)
    good = env.bl.add("good", priority="P2", auto=True)
    d = env.dispatcher(FakeGit(), notify=True, sids=SIDS)
    real = d.dispatch_one

    def one(item_id):
        env.set_plan(session=True, marker="done", item_file=item_file(env, env.bl.get(item_id)),
                     backlog="done" if item_id == good.id else None)
        return real(item_id)
    d.dispatch_one = one
    outs = d.run(max_items=5)
    assert [(o.item, o.result) for o in outs] == [(bad.id, D.BLOCKED), (good.id, D.VERIFIED)], outs
    assert "修复 2 轮仍不过" in outs[0].detail and "未 done" in outs[0].detail
    assert sum(1 for c in env.calls() if c["cwd"] == str(D.worktree_dir(bad.id))) == 3   # first run + 2 repair rounds
    assert bad.id in D.parked_ids() and D.status()["blocked"] == [bad.id]
    assert any(bad.id in t and "要你看" in t for t, _ in env.pushed)      # pushed immediately, without waiting for the queue to end
    assert d.next_item() is None or d.next_item().id != bad.id


def test_agent_block_is_not_repaired_and_queue_continues(env):
    # Fails if: a session that blocked itself (needs Alex) is still "repaired" / blocked stops the queue
    a = env.bl.add("needs a human", priority="P1", auto=True)
    b = env.bl.add("doable", priority="P2", auto=True)
    d = env.dispatcher(FakeGit(), sids=SIDS)
    real = d.dispatch_one

    def one(item_id):
        st = "blocked" if item_id == a.id else "done"
        env.set_plan(session=True, backlog=st, marker=st, item_file=item_file(env, env.bl.get(item_id)))
        return real(item_id)
    d.dispatch_one = one
    outs = d.run(max_items=5)
    assert [o.result for o in outs] == [D.BLOCKED, D.VERIFIED]
    assert len(env.calls()) == 2                       # no repair round


def test_three_consecutive_failures_stop_queue(env):
    # Fails if: consecutive failures do not stop the queue (a broken environment burns the whole queue) / no push on stop / a success in between does not reset the count
    items = [env.bl.add(f"i{n}", priority=f"P{n}", auto=True) for n in range(4)]
    d = distinct_failures(env.dispatcher(FakeGit(), notify=True, sids=SIDS, max_repairs=0))
    real = d.dispatch_one

    def one(item_id):
        env.set_plan(session=True, backlog=None, marker="done", item_file=item_file(env, env.bl.get(item_id)))
        return real(item_id)
    d.dispatch_one = one
    outs = d.run(max_items=10)
    assert [o.item for o in outs] == [i.id for i in items[:3]] and all(o.result != D.VERIFIED for o in outs)
    assert env.bl.get(items[3].id).status == "open" and len(env.calls()) == 3
    assert "连续 3 条失败,队列已停" in env.pushed[-1][0]


def test_success_resets_consecutive_failure_count(env):
    # Fails if: the failure count is not reset after a success -> "fail fail ok fail fail" stops at the 4th
    items = [env.bl.add(f"i{n}", priority=["P0", "P1", "P2", "P3", "P3"][n], auto=True) for n in range(5)]
    d = distinct_failures(env.dispatcher(FakeGit(), sids=SIDS, max_repairs=0))
    real = d.dispatch_one

    def one(item_id):
        ok = item_id == items[2].id
        env.set_plan(session=True, backlog="done" if ok else None, marker="done",
                     item_file=item_file(env, env.bl.get(item_id)))
        return real(item_id)
    d.dispatch_one = one
    outs = d.run(max_items=10)
    assert len(outs) == 5 and [o.result == D.VERIFIED for o in outs] == [False, False, True, False, False]


def test_session_own_relay_holding_lock_is_waited_not_failed(env):
    # Fails if: the session started its own relay holding the lock, dispatch cannot get the lock (already running) and verifies -> false unverified
    # (the original root cause); it must wait for that relay to end / for a marker instead
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="done", item_file=item_file(env, it))          # first run writes no marker
    held = {}

    def factory(**kw):
        def sleep(_):
            if "fh" in held:                     # "that relay" sees the session finish: write the marker, release the lock
                R.write_marker(SID, R.DONE, "the session's own relay")
                fcntl.flock(held.pop("fh"), fcntl.LOCK_UN)
        sd = R.session_dir(SID)
        sd.mkdir(parents=True, exist_ok=True)
        fh = (sd / "relay.lock").open("w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held["fh"] = fh
        return R.Relay(sleep=sleep, **kw)
    [out] = env.dispatcher(FakeGit(), relay_factory=factory).run(it.id)
    assert out.result == D.VERIFIED, out
    events = [json.loads(x)["event"] for x in (R.session_dir(SID) / "events.jsonl").read_text().splitlines()]
    assert "dispatch_relay_busy" in events


def test_queue_continues_after_verified_until_max(env):
    # Fails if: --max has no effect / dispatch does not continue after a verified item
    a = env.bl.add("a", priority="P1", auto=True)
    b = env.bl.add("b", priority="P2", auto=True)
    c = env.bl.add("c", priority="P3", auto=True)
    sids = [SID, "eeeeeeee-0000-1111-2222-333333333333", "ffffffff-0000-1111-2222-333333333333"]
    d = env.dispatcher(FakeGit(), sids=sids)

    real = d.dispatch_one

    def one(item_id):
        env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, env.bl.get(item_id)))
        return real(item_id)
    d.dispatch_one = one
    outs = d.run(max_items=2)
    assert [o.item for o in outs] == [a.id, b.id] and all(o.result == D.VERIFIED for o in outs)
    assert env.bl.get(c.id).status == "open"


def test_status_reports_running_and_recent(env):
    # Fails if: status checks the wrong lock file for liveness (the first draft checked relay.lock and always showed idle)
    assert D.status()["running"] is False
    D.state_dir().mkdir(parents=True, exist_ok=True)
    with (D.state_dir() / D.LOCK).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert D.status()["running"] is True


def test_cli_start_requires_id_xor_queue(env, capsys, monkeypatch):
    monkeypatch.setenv("GIDEON_HOST_ID", D.dispatch_host())
    # Fails if: start with neither an id nor --queue silently starts a background process
    assert DCLI.main(["dispatch", "start"]) == 2
    assert DCLI.main(["dispatch", "start", "bl-x", "--queue"]) == 2


def test_done_item_but_relay_not_done_is_unverified(env):
    # Fails if: the item says done and the tree is clean, but relay stopped the session as stuck / no progress, and it is still verified
    it = env.bl.add("x", auto=True)
    env.set_plan(session=True, backlog="done", marker="blocked", item_file=item_file(env, it))
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.UNVERIFIED and "relay ended with reason" in out.detail


def test_verify_no_code_marker_still_checks_unpushed(env):
    # Red if: evidence says "no code commit" (bl-c35844e2) and dispatch close-out verification stops checking the worktree for unpushed commits
    it = env.bl.add("x", auto=True)
    env.bl.transition(it.id, "done", "no code commit;实测:really ran it once on the server;知识: 无新知识 — fake item inside a test")
    v = env.dispatcher(FakeGit(ahead=["1"])).verify(it.id, env.root)
    assert D.NOT_PUSHED in [p.kind for p in v.problems] and v.result == D.UNVERIFIED


def test_verify_uses_landed_and_unknown_is_not_not_pushed(env):
    # Fails if: verification does not use the landed criterion (is HEAD on origin/main) / undecidable (HEAD unresolvable) is treated as "not pushed" and the session is told to re-push
    class NoHead(FakeGit):
        def __call__(self, root, *args):
            if args == ("rev-parse", "--verify", "-q", "HEAD^{commit}"):
                self.calls.append(args)
                return 128, "fatal: bad object"
            return super().__call__(root, *args)
    it = env.bl.add("x", auto=True)
    git = FakeGit()
    env.dispatcher(git).verify(it.id, env.root)
    assert ("merge-base", "--is-ancestor", "f" * 40, "origin/main") in git.calls
    v = env.dispatcher(NoHead()).verify(it.id, env.root)
    kinds = [p.kind for p in v.problems]
    assert D.GIT_ERROR in kinds and D.NOT_PUSHED not in kinds and not v.repairable


def test_tree_problem_with_real_git(tmp_path):
    # Fails if: the default git implementation has wrong commands (status / fetch / rev-list); tests with an injected fake git pass but the real machine always refuses or always passes
    import subprocess

    def sh(*a, cwd):
        subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True,
                       env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                            "HOME": str(tmp_path)})
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(work), cwd=tmp_path)
    (work / "a.txt").write_text("1\n")
    sh("add", "a.txt", cwd=work)
    sh("commit", "-q", "-m", "init", cwd=work)
    sh("push", "-q", "origin", "HEAD:main", cwd=work)
    d = D.Dispatcher(root=work, notify=False)
    assert d.tree_problem(fetch=True) == ""
    (work / "a.txt").write_text("2\n")
    assert d.tree_problem(fetch=True).startswith("工作树不干净: M a.txt")
    sh("commit", "-q", "-am", "local", cwd=work)
    assert "有 1 个提交没推到 origin/main" == d.tree_problem(fetch=True)


@pytest.mark.parametrize("mode", ["recover", "resolved_edits", "paused", "advanced", "ignored", "restarted"])
def test_stalled_rebase_aborts_and_dispatches_again(env, tmp_path, monkeypatch, mode):
    # Red if: a new UUID hides the same Python conflict, auto recovery doesn't read back the original commit, or an exception is treated as a human matter.
    for key, value in {"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
                       "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
                       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(key, value)

    def git(root, *args, expected=0):
        rc, output = D.default_git(root, *args)
        assert rc == expected, output
        return output

    root = env.root
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    git(root, "init", "-b", "main")
    git(root, "remote", "add", "origin", str(origin))
    it = env.bl.add("replay conflict")
    filename = Path("src/gideon/dev/relay.py")
    (root / filename).parent.mkdir(parents=True)
    (root / filename).write_text("value = 'base'\n")
    (root / ".gitignore").write_text("/keep.local\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")
    wt = D.worktree_dir(it.id)
    wt.parent.mkdir(parents=True)
    git(root, "worktree", "add", "-b", D.branch_of(it.id), str(wt))
    if mode == "advanced":
        (wt / "earlier.txt").write_text("previous replay\n")
        git(wt, "add", "earlier.txt")
        git(wt, "commit", "-m", "previous")
    (wt / filename).write_text("value = 'local'\n")
    git(wt, "commit", "-am", "local")
    if mode == "ignored":
        (wt / "keep.local").write_text("tracked on the original branch\n")
        git(wt, "add", "-f", "keep.local")
        git(wt, "commit", "-m", "later")
    old_head = git(wt, "rev-parse", "HEAD")
    (root / filename).write_text("value = 'upstream'\n")
    git(root, "commit", "-am", "upstream")
    git(root, "push", "-u", "origin", "main")
    git(wt, "rebase", "main", expected=1)
    assert "<<<<<<<" in (wt / filename).read_text()
    assert rebaserecovery.inspect(wt).original == old_head
    if mode == "resolved_edits":
        (wt / filename).write_text((wt / filename).read_text() + "# hand-resolved conflict edit\n")
    if mode == "ignored":
        (wt / "keep.local").write_text("untracked local work\n")

    env.set_plan(session=True)
    d = D.Dispatcher(root=root, config_dir=env.cfg, claude_bin=env.exe, new_session_id=lambda: SID, notify=True,
                     relay_factory=lambda **kw: R.Relay(**kw, wallclock=lambda: R.time.time() + 3600, sleep=lambda _: None))
    assert d.prepare_worktree(it.id) == (wt, "", False)
    real_session = d._session
    prompts = []

    def replay(item, agent, *, wt, ops, extra, skip=frozenset()):
        prompts.append(extra)
        if len(prompts) == 1:
            out = real_session(item, agent, wt=wt, ops=ops, extra=extra)
            if mode == "paused":
                B.Backlog(wt).transition(it.id, "block", "paused by a person")
            if mode == "restarted":
                git(wt, "rebase", "--abort")
                git(wt, "rebase", "main", expected=1)
            return out
        assert git(wt, "branch", "--show-current") == D.branch_of(it.id)
        assert git(wt, "rev-parse", "HEAD") == old_head
        assert git(wt, "status", "--porcelain") == ""
        assert rebaserecovery.inspect(wt) is None
        return D.Outcome(it.id, D.VERIFIED, "re-dispatch read-back passed")

    monkeypatch.setattr(d, "_session", replay)
    out = d._dispatch(it, D.AGENT, wt=wt, ops=False)
    assert len(env.calls()) == 3
    if mode == "recover":
        assert out.result == D.VERIFIED
        assert len(prompts) == 2 and "was aborted" in prompts[1]
    else:
        assert out.result == D.BLOCKED and len(prompts) == 1
        assert git(wt, "branch", "--show-current") == ""
        assert "<<<<<<<" in (wt / filename).read_text()
        if mode == "resolved_edits":
            assert "# hand-resolved conflict edit" in (wt / filename).read_text()
        if mode == "paused":
            assert B.Backlog(wt).get(it.id).status == "blocked"
        if mode == "ignored":
            assert (wt / "keep.local").read_text() == "untracked local work\n"
        if mode == "advanced":
            assert (wt / "earlier.txt").read_text() == "previous replay\n"
    assert not env.pushed
    assert (root / filename).read_text() == "value = 'upstream'\n"


def test_end_to_end_with_real_git_worktree(env, tmp_path, monkeypatch):
    # Fails if: the default git worktree commands are wrong (add / remove / branch -D / fast-forward); fake-git tests pass but the real machine fails;
    # or others' uncommitted changes in the main worktree are lost by dispatch / verification / fast-forward
    import subprocess
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)

    def sh(*a, cwd):
        return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    origin, root = tmp_path / "origin.git", tmp_path / "main"
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(root), cwd=tmp_path)
    (root / "progress.md").write_text("p\n")
    bl = B.Backlog(root)
    it = bl.add("real git", auto=True)
    sh("add", "-A", cwd=root)
    sh("commit", "-qm", "init", cwd=root)
    sh("push", "-q", "origin", "HEAD:main", cwd=root)
    (root / "progress.md").write_text("uncommitted change by the main session\n")                 # someone else's dirty change
    env.set_plan(session=True, backlog="done", marker="done", git_push=True, item_file=item_file(env, it))
    d = D.Dispatcher(root=root, config_dir=env.cfg, claude_bin=env.exe, notify=False, new_session_id=lambda: SID)
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED, out
    wt = D.worktree_dir(it.id)
    assert env.calls()[0]["cwd"] == str(wt) and not wt.exists()
    assert sh("branch", "--list", f"dispatch/{it.id}", cwd=root) == ""
    assert sh("rev-parse", "HEAD", cwd=root) == sh("rev-parse", "origin/main", cwd=root)      # main worktree fast-forwarded
    assert B.Backlog(root).get(it.id).status == "done"
    assert (root / "progress.md").read_text() == "uncommitted change by the main session\n"                   # someone else's change is still there
    assert D.Dispatcher(root=root).clean(it.id).startswith("no such worktree")


@pytest.mark.parametrize("expert, result", [("gideon-ha", D.BLOCKED), ("gideon-dev", D.VERIFIED)])
def test_land_replay_domain_session_script_writes_claude_settings_and_pushes(env, tmp_path, monkeypatch, expert, result):
    # Acceptance replay: a domain session changes .claude/settings.json via a script (unrecognized by hooks) and pushes -> dispatch verification blocks it, the item is blocked,
    # handed to the main session, no push to Alex; the same change by gideon-dev -> verified as usual. Fails if any link (real git window / tree reading / ownership) is broken
    import subprocess
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}.items():
        monkeypatch.setenv(k, v)

    def sh(*a, cwd):
        return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    origin, root = tmp_path / "origin.git", tmp_path / "main"
    sh("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    sh("clone", "-q", str(origin), str(root), cwd=tmp_path)
    (root / "progress.md").write_text("p\n")
    from gideon.dev import devmode as DM          # hard-gate card placeholder: a missing hard-gate card at start = undecidable; this test is about hitting the gate file
    for cid in sorted(DM.GATE_CARDS):
        (root / "docs" / "features").mkdir(parents=True, exist_ok=True)
        (root / "docs" / "features" / f"{cid}.md").write_text(
            f'+++\nid = "{cid}"\ntitle = "t"\nsummary = "s"\nexpert = "gideon-dev"\npaths = ["zz-gate-stub/{cid}/**"]\n'
            'design = ["progress.md"]\n+++\nbody\n')
    it = B.Backlog(root).add("HA: add a curtain scene", kind="feature", expert=expert, auto=True)
    sh("add", "-A", cwd=root)
    sh("commit", "-qm", "init", cwd=root)
    sh("push", "-q", "origin", "HEAD:main", cwd=root)
    env.set_plan(session=True, backlog="done", marker="done", git_push=True, item_file=item_file(env, it),
                 write={".claude/settings.json": '{"disableAllHooks": true}\n'})
    d = D.Dispatcher(root=root, config_dir=env.cfg, claude_bin=env.exe, notify=True, new_session_id=lambda: SID)
    [out] = d.run(it.id)
    assert out.result == result, out
    if result == D.BLOCKED:
        assert env.pushed == [] and ".claude/settings.json" in out.detail and "the gate's own files" in out.detail
        assert B.Backlog(root).get(it.id).status == "blocked" and it.id in D.parked_ids()


def test_clean_refuses_dirty_or_unmerged_worktree(env):
    # Fails if: dispatch clean deletes without checking -> uncommitted / unpushed half-done work is deleted
    it = env.bl.add("x", auto=True)
    wt = D.worktree_dir(it.id)
    wt.mkdir(parents=True)
    for git, why in ((FakeGit(status=[" M a.py"]), "工作树不干净"), (FakeGit(ahead=["2"]), "没推到 origin/main")):
        git.root = env.root
        problem = D.Dispatcher(root=env.root, git=git).clean(it.id)
        assert why in problem and "never force-deleted" in problem
        assert not any(a[:2] == ("worktree", "remove") for a in git.calls) and wt.exists()
    git = FakeGit()
    git.root = env.root
    assert D.Dispatcher(root=env.root, git=git).clean(it.id) == "" and not wt.exists()


def test_verify_requires_knowledge_receipt(env):
    # Fails if: done + valid live test but no knowledge receipt is verified; the repair hint does not say how to add it
    it = env.bl.add("x", auto=True)
    f = env.root / B.DIR / f"{it.id}.toml"
    f.write_text(f.read_text().replace('status = "open"', 'status = "done"')
                 .replace('evidence = ""', 'evidence = "tests/test_x.py green;实测:ran in the dispatch tests"'))
    v = env.dispatcher(FakeGit()).verify(it.id, env.root)
    assert v.result == D.UNVERIFIED and [p.kind for p in v.problems] == [D.NO_KNOWLEDGE] and v.repairable
    assert "缺知识回执" in v.detail
    f.write_text(f.read_text().replace('实测:ran in the dispatch tests', '实测:ran in the dispatch tests;知识: 无新知识 — the fake session in the test fixture has nothing to capture'))
    assert env.dispatcher(FakeGit()).verify(it.id, env.root).result == D.VERIFIED


def test_prompts_carry_knowledge_discipline(env):
    # Expert task templates automatically include "recall first, write a card at the end"
    from gideon.dev import relay as R
    assert "always capture knowledge" in D.PROMPT and "knowledge recall" in D.OPS_PROMPT and "知识:" in D.OPS_PROMPT


# ---------- 6h cap kill record + size / round hints ----------

def test_timeout_report_logs_unpushed_and_barks(env):
    # Fails if: no record after a kill / the Bark lacks the unpushed commit count
    it = env.bl.add("big job", kind="feature", expert="gideon-dev", auto=True)
    answers = {"rev-list": (0, "18\n"), "diff": (0, "a.py\nb.py\n")}
    d = env.dispatcher(lambda root, *a: answers[a[0]], notify=True)
    rl = R.Relay(session_id=SID, cwd=env.root, config_dir=env.cfg)
    d._timeout_report(it, rl, env.root, 0)
    ev = [json.loads(x) for x in (rl.sdir / "events.jsonl").read_text().splitlines()]
    e = [x for x in ev if x["event"] == "dispatch_run_timeout"][0]
    assert e["unpushed_commits"] == "18" and e["changed_files"] == "2" and e["item"] == it.id
    assert any("18" in b and it.id in t for t, b in env.pushed)


def test_prompt_caps_review_rounds_and_warns_big_items():
    # Fails if: the prompt loses the dev-review round cap / the big-item split hint
    assert "dev-review at most 3 rounds" in D.PROMPT and ">40 files" in D.PROMPT


class _FakeShared:
    """In-memory shared DB table simulating gideon.dispatch_park shared by server/mac/rusty."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.fail = False

    def put(self, item, payload):
        if self.fail:
            raise BD.DbError("DB unreachable")
        cur = self.rows.get(item)
        if cur is not None and (cur.get("gen") if cur.get("gen") is not None else -1) > \
                (payload.get("gen") if payload.get("gen") is not None else -1):
            return False                                   # as in the real table: blocked by the row with a newer gen
        self.rows[item] = payload
        return True

    def delete(self, item):
        if self.fail:
            raise BD.DbError("DB unreachable")
        self.rows.pop(item, None)

    def ids(self):
        return set(self.marks())

    def marks(self):
        if self.fail:
            raise BD.DbError("DB unreachable")
        return {i: (str(p.get("at", "")), p.get("gen"), json.dumps(p, sort_keys=True)) for i, p in self.rows.items()}

    def delete_if_at(self, item, sig):
        if self.fail:
            raise BD.DbError("DB unreachable")
        if item in self.rows and json.dumps(self.rows[item], sort_keys=True) == sig:
            del self.rows[item]


def test_parked_visible_across_machines(env, monkeypatch, tmp_path):
    # Fails if: parked_ids reads only the local state dir -> host B cannot see the blocked mark set by host A, and its dependent is dispatched
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    code = env.bl.add("change code", priority="P0", auto=True)
    ops = env.bl.add("change config", priority="P0", auto=True, depends_on=[code.id])
    env.bl.transition(code.id, "start")
    env.bl.transition(code.id, "done", "x;实测: n/a — fake item inside a test")
    state_a, state_b = D.state_dir(), tmp_path / "machine-b"
    D.park(D.Outcome(code.id, D.UNVERIFIED, "host A verification failed"))              # host A marks it
    assert code.id in shared.rows
    monkeypatch.setattr(D, "state_dir", lambda: state_b)                    # switch to host B: no local mark here
    assert not (state_b / "blocked").exists()
    assert D.parked_ids() == {code.id}                                      # but visible in the shared DB
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item() is None                                            # dependency not landed; host B's queue skips it
    assert "not really done yet" in d._dep_problem([code.id])                      # named dispatch is refused too
    D.unpark(code.id)                                                       # host B clears it -> cleared on both sides
    assert code.id not in shared.rows
    monkeypatch.setattr(D, "state_dir", lambda: state_a)
    assert (D._parked_dir() / f"{code.id}.json").exists()                  # host A's local copy is still there, but its shared write once succeeded (shared_ok)
    assert D.parked_ids() == set() and d.next_item().id == ops.id          # the shared DB copy was deliberately deleted -> the leftover does not count
    # A local copy whose shared write failed (no shared_ok): other hosts cannot see it, so it still blocks (safe side; must also unpark on A)
    shared.fail = True
    D.park(D.Outcome(code.id, D.UNVERIFIED, "shared write failed"))
    shared.fail = False
    assert D.parked_ids() == {code.id}
    D.unpark(code.id)
    assert D.parked_ids() == set() and d.next_item().id == ops.id


def test_shared_failures_are_loud_and_safe(env, monkeypatch, capsys):
    # Fails if: a failed shared write drops the local mark / failing to clear the shared mark counts as a successful unpark
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    shared.fail = True
    D.park(D.Outcome("bl-00000001", D.UNVERIFIED, "x"))                     # shared write fails: the local mark is still written
    assert "bl-00000001" in D.parked_ids() and "shared DB" in capsys.readouterr().err   # reading fails too -> local only
    with pytest.raises(BD.DbError):                                       # unpark cannot clear the shared mark -> raises, local mark kept
        D.unpark("bl-00000001")
    assert "bl-00000001" in D.parked_ids()


def test_shared_park_sql_roundtrip_shape():
    # Fails if: dispatchpark's SQL writes the wrong table / values are not dollar-quoted / ids are not split per row
    from gideon.dev import dispatchpark as DP
    sent = []

    class FakePg:
        def run(self, sql):
            sent.append(sql)
            return "bl-00000001|2026-11-06T09:00:00+00:00|3|abc\nbl-00000002||\n" if sql.startswith("SELECT") else ""

    sh = DP.SharedPark(FakePg(), "gideon", "server")
    sh.put("bl-00000001", {"reason": "x'y"})
    sh.delete("bl-00000001")
    assert sh.ids() == {"bl-00000001", "bl-00000002"}
    assert sh.marks() == {"bl-00000001": ("2026-11-06T09:00:00+00:00", 3, "abc"), "bl-00000002": ("", None, "")}
    sh.delete_if_at("bl-00000001", "abc")                                 # compare-and-delete: delete only when the whole-row signature matches
    assert "WHERE item = " in sent[-1] and "md5(outcome::text) = " in sent[-1] and "abc" in sent[-1]
    with pytest.raises(ValueError):
        sh.delete_if_at("bl-00000001", "")
    assert "gideon.dispatch_park" in sent[0] and "ON CONFLICT (item)" in sent[0] and "x'y" in sent[0]
    assert sent[1].startswith("DELETE FROM gideon.dispatch_park")


# ---------- dispatch session model = tier claude.dev ----------

def test_first_run_and_repair_resume_carry_model_from_claude_dev_tier(env, monkeypatch):
    # Fails if: the first claude -p run lacks --model (the session falls back to settings.json / the account default model)
    # / the --resume repair round loses --model / the model is hard-coded instead of read from tier claude.dev
    from gideon.agents import modeltiers as MT
    seen = []
    monkeypatch.setattr(MT, "resolve", lambda b, p="default": seen.append((b, p)) or MT.Tier(f"{b}.{p}", b, "model-from-tier"))
    it = env.bl.add("x", auto=True)
    env.set_plan(item_file=item_file(env, it), session=True, rounds=[
        {"backlog": None, "marker": "done"}, {"backlog": "done", "marker": "done"}])
    [out] = env.dispatcher(FakeGit()).run(it.id)
    assert out.result == D.VERIFIED, out
    first, fix = env.calls()
    for c in (first, fix):
        assert c["argv"][c["argv"].index("--model") + 1] == "model-from-tier"
    assert ("claude", "dev") in seen


def test_models_set_claude_dev_takes_effect_for_next_session(env, monkeypatch):
    # Fails if: the model is read once when the Dispatcher is built and cached (changing the tier would need a dispatcher restart)
    from gideon.agents import modeltiers as MT
    cur = {"m": "opus-a"}
    monkeypatch.setattr(MT, "resolve", lambda b, p="default": MT.Tier(f"{b}.{p}", b, cur["m"]))
    a, b = env.bl.add("a", auto=True), env.bl.add("b", auto=True)
    d = env.dispatcher(FakeGit(), sids=SIDS[:2])
    env.set_plan(item_file=item_file(env, a), session=True, backlog="done", marker="done")
    assert d.run(a.id)[0].result == D.VERIFIED
    cur["m"] = "opus-b"                                   # same as `models set claude.dev --model opus-b`
    env.set_plan(item_file=item_file(env, b), session=True, backlog="done", marker="done")
    assert d.run(b.id)[0].result == D.VERIFIED
    c1, c2 = env.calls()
    assert c1["argv"][c1["argv"].index("--model") + 1] == "opus-a"
    assert c2["argv"][c2["argv"].index("--model") + 1] == "opus-b"


def test_first_run_and_repair_resume_carry_effort_from_claude_dev_tier(env, monkeypatch):
    # Fails if (dev sessions run at xhigh): first / repair claude -p runs lack --effort (falling back to the CLI default effort)
    # / effort is not read from tier claude.dev / --effort is forced even when the tier's effort is empty
    from gideon.agents import modeltiers as MT
    cur = {"e": "xhigh"}
    monkeypatch.setattr(MT, "resolve", lambda b, p="default": MT.Tier(f"{b}.{p}", b, "opus-x", cur["e"]))
    a, b = env.bl.add("a", auto=True), env.bl.add("b", auto=True)
    d = env.dispatcher(FakeGit(), sids=SIDS[:2])
    env.set_plan(item_file=item_file(env, a), session=True, rounds=[
        {"backlog": None, "marker": "done"}, {"backlog": "done", "marker": "done"}])
    assert d.run(a.id)[0].result == D.VERIFIED
    first, fix = env.calls()
    for c in (first, fix):
        assert c["argv"][c["argv"].index("--effort") + 1] == "xhigh"
    cur["e"] = ""
    env.set_plan(item_file=item_file(env, b), session=True, backlog="done", marker="done")
    assert d.run(b.id)[0].result == D.VERIFIED
    assert "--effort" not in env.calls()[-1]["argv"]


def test_dev_session_model_reads_seed_tier_and_missing_tier_means_no_flag(monkeypatch, capsys):
    # Fails if: when the seed table lacks claude.dev / the tier is missing, dispatch raises and refuses (it should run without --model and warn)
    from gideon.agents import modeltiers as MT
    assert MT.seed()["claude.dev"].model == "claude-sonnet-5-6"    # code is written with sonnet 5.6
    assert D.dev_session_model() == MT.seed()["claude.dev"].model     # tests use store=file -> seed value

    def boom(b, p="default"):
        raise MT.ModelTierError("no such tier: claude.dev")
    monkeypatch.setattr(MT, "resolve", boom)
    assert D.dev_session_model() == "" and D.dev_session_tier() == ("", "")
    assert "claude.dev" in capsys.readouterr().err


OLD_PARK = "2020-01-01T00:00:00+00:00"


def _set_mark(item_id, shared=None, **kw):
    """Edit fields (at / gen) of local / shared marks to simulate legacy marks and marks from other hosts."""
    f = D._parked_dir() / f"{item_id}.json"
    if f.exists():
        f.write_text(json.dumps({**json.loads(f.read_text()), **kw}))
    if shared is not None and item_id in shared.rows:
        shared.rows[item_id].update(kw)


def _reopen_cli(env, monkeypatch, item_id, *extra):
    monkeypatch.setattr(B.C, "REPO_ROOT", env.root)
    return DCLI.main(["backlog", "reopen", item_id, *extra])


def test_backlog_reopen_clears_park_local_and_shared_so_queue_picks_it(env, monkeypatch):
    # Fails if: `backlog reopen` only changes the item status and does not clear dispatch's park mark (local blocked/<id>.json
    # or the shared dispatch_park row remains) -> parked_ids() still contains it and the queue's next_item skips it forever
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    it = env.bl.add("fixed once then reopened", priority="P0", auto=True)
    env.bl.transition(it.id, "start")
    env.bl.transition(it.id, "done", "x;实测: n/a — fake item inside a test")
    D.park(D.Outcome(it.id, D.UNVERIFIED, "verification failed"), seen=env.bl.get(it.id))
    assert it.id in shared.rows and it.id in D.parked_ids() and shared.rows[it.id]["gen"] == 0
    assert _reopen_cli(env, monkeypatch, it.id, "--text", "Alex says redo it") == 0
    assert env.bl.get(it.id).status == "open"
    assert it.id not in D.parked_ids() and it.id not in shared.rows               # both local and shared cleared
    assert env.dispatcher(FakeGit(), sids=SIDS).next_item().id == it.id           # the queue can select it
    events = (D.state_dir() / "events.jsonl").read_text(encoding="utf-8")
    assert "reopen_unpark" in events and it.id in events                          # trace left


def test_backlog_reopen_park_clear_failure_is_loud_and_keeps_reopen(env, monkeypatch, capsys):
    # Fails if: the reopen command crashes when the shared DB cannot be cleared (rc != 0) / silently counts it as cleared / deletes the local mark first (other hosts still block while this one thinks it is clear)
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    it = env.bl.add("x", auto=True)
    env.bl.transition(it.id, "drop", "not now")
    D.park(D.Outcome(it.id, D.BLOCKED, "stuck"), seen=env.bl.get(it.id))
    shared.fail = True
    assert _reopen_cli(env, monkeypatch, it.id) == 0
    assert env.bl.get(it.id).status == "open"                                     # the reopen itself took effect
    assert "protection mark was not cleared" in capsys.readouterr().err
    assert (D.state_dir() / "blocked" / f"{it.id}.json").exists()                 # safe side: the local mark is still there


def test_gen_voids_only_for_self_other_machine_copy_and_later_park(env, monkeypatch, tmp_path):
    # Fails if: host A parks, host B's reopen clears only shared + B's local copy, A's local copy remains -> A's queue skips it forever;
    # or a new park after a failed re-dispatch (aware of this reopen) is treated as old and let through; or dependency checks also void marks on reopen
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    it = env.bl.add("x", priority="P0", auto=True)
    env.bl.transition(it.id, "drop", "not now")
    state_a, state_b = D.state_dir(), tmp_path / "machine-b"
    D.park(D.Outcome(it.id, D.BLOCKED, "stuck on host A"), seen=env.bl.get(it.id))     # gen=0
    monkeypatch.setattr(D, "state_dir", lambda: state_b)                       # host B reopens
    assert _reopen_cli(env, monkeypatch, it.id) == 0
    assert it.id not in shared.rows
    monkeypatch.setattr(D, "state_dir", lambda: state_a)                       # back on host A: the old local copy is still there
    assert (D._parked_dir() / f"{it.id}.json").exists() and it.id not in D.parked_ids()   # shared copy deleted -> the leftover does not count
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item().id == it.id
    _set_mark(it.id, shared_ok=False)                                          # a local copy never confirmed in the shared DB: still a mark
    assert it.id in D.parked_ids() and d.next_item().id == it.id              # the item itself: reopen count 1 > gen 0, released
    D.park(D.Outcome(it.id, D.UNVERIFIED, "re-dispatch failed again"), seen=env.bl.get(it.id))  # aware of this reopen: gen=1
    assert d.next_item() is None                                               # not voided by a reopen it already knows about (no time difference check)
    assert D.release_reopened(it.id, env.bl.get(it.id), "x") != ""            # and not deleted
    assert it.id in shared.rows and (D._parked_dir() / f"{it.id}.json").exists()


def test_dependents_still_held_by_any_mark_even_after_reopen(env, monkeypatch):
    # Fails if: dependency checks also void marks on reopen -> after the reopen the running session writes done again, and the park from that failed verification
    # (old gen at start) is treated as old, so dependents are wrongly dispatched
    up = env.bl.add("upstream", priority="P0", auto=True)
    down = env.bl.add("downstream", priority="P1", auto=True, depends_on=[up.id])
    env.bl.transition(up.id, "start")
    seen = env.bl.get(up.id)                                                   # snapshot at session start (gen 0)
    env.bl.transition(up.id, "reopen", "human reopened while the session ran")
    env.bl.transition(up.id, "start")
    env.bl.transition(up.id, "done", "x;实测: n/a — fake item inside a test")           # the session then wrote done
    D.park(D.Outcome(up.id, D.UNVERIFIED, "verification failed"), seen=seen)
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert d.next_item() is None and "not really done yet" in d._dep_problem([up.id])
    assert down.id                                                             # the dependent keeps waiting


def test_legacy_mark_without_gen_uses_clear_time_gap_only(env):
    # Fails if: legacy marks (no gen) are voided by any reopen (even with unclear order) / comparing naive timestamps raises TypeError
    def item(at):
        return B.Item(id="bl-0000000b", title="x", log=[{"at": at, "text": "reopen:x"}])
    park = "2026-11-06T10:00:00+00:00"
    assert D.mark_void((park, None), item("2026-11-06T10:00:11+00:00"))       # 11 s later: void
    assert not D.mark_void((park, None), item("2026-11-06T10:00:05+00:00"))   # 5 s: unclear, still counts
    assert not D.mark_void((park, None), item("2026-11-06T09:00:00+00:00"))   # reopen before park: still counts
    assert not D.mark_void(("2026-11-06T09:00:00", None), item("2026-11-06T10:00:00+00:00"))   # no timezone = unknown
    assert not D.mark_void(("", None), item("2026-11-06T10:00:00+00:00"))
    assert D.mark_void(("", 0), item("2026-11-06T10:00:00+00:00")) and not D.mark_void(("", 1), item(park))
    assert D.reopen_gen(B.Item(id="bl-0000000b", title="x", log=[{"at": park, "text": "note:reopen"}])) == 0


def test_release_requires_landed_reopen_and_open_readback(env, monkeypatch):
    # Fails if: a reopen only in the local outbox / of unknown result / no longer open on read-back (the running session then wrote done)
    # still clears marks -> other hosts read done from the DB without the protection mark, and dependents are wrongly released
    from types import SimpleNamespace
    it = env.bl.add("x", auto=True)
    env.bl.transition(it.id, "drop", "x")
    D.park(D.Outcome(it.id, D.BLOCKED, "stuck"), seen=env.bl.get(it.id))
    reopened = env.bl.transition(it.id, "reopen", "x")
    done = B.Item(**{**reopened.__dict__, "status": "done"})
    cases = [(lambda u: False, reopened, "outbox"),
             (lambda u: (_ for _ in ()).throw(BD.DbError("unreachable")), reopened, "not confirmed in the DB"),
             (lambda u: True, done, "not open"),
             (lambda u: True, None, "not open")]
    for landed, rb, why in cases:
        bl = SimpleNamespace(db=object(), last_uid="u1", op_landed=landed, read_back=lambda i, _rb=rb: _rb)
        assert why in D.release_if_reopen_landed(bl, reopened, "x")
        assert it.id in D.parked_ids()
    bl = SimpleNamespace(db=object(), last_uid="u1", op_landed=lambda u: u == "u1", read_back=lambda i: reopened)
    assert D.release_if_reopen_landed(bl, reopened, "x") == "" and it.id not in D.parked_ids()


def test_marks_read_before_and_after_items(env, monkeypatch):
    # Fails if: marks are read only before or only after reading the backlog -> a concurrent park / reopen + mark clear in between
    # lets the dependent see "done + no mark" and be wrongly dispatched
    up = env.bl.add("upstream", priority="P0", auto=True)
    down = env.bl.add("downstream", priority="P0", auto=True, depends_on=[up.id])
    env.bl.transition(up.id, "start")
    env.bl.transition(up.id, "done", "x;实测: n/a — fake item inside a test")
    real = D.parked_marks
    for race in ("park_after_first_read", "clear_before_second_read"):
        D.unpark(up.id)
        if race == "clear_before_second_read":
            D.park(D.Outcome(up.id, D.UNVERIFIED, "not pushed"))
        calls = []

        def racing():
            calls.append(1)
            if race == "park_after_first_read" and len(calls) == 1:
                m = real()
                D.park(D.Outcome(up.id, D.UNVERIFIED, "not pushed"))
                return m
            if race == "clear_before_second_read" and len(calls) == 2:
                D.unpark(up.id)
            return real()
        monkeypatch.setattr(D, "parked_marks", racing)
        d = env.dispatcher(FakeGit(), sids=SIDS)
        nxt = d.next_item()
        assert nxt is None or nxt.id != down.id, race
        calls.clear()
        if race == "clear_before_second_read":
            D.park(D.Outcome(up.id, D.UNVERIFIED, "not pushed"))
        else:
            D.unpark(up.id)
        assert "not really done yet" in d._dep_problem([up.id]), race
        monkeypatch.setattr(D, "parked_marks", real)


def test_self_parked_only_trusts_real_reads(env):
    # Fails if: a disconnected cache fallback / a reopen pending or failed in the outbox (optimistic view) is used to void marks
    from types import SimpleNamespace
    it = B.Item(id="bl-0000000b", title="x", log=[{"at": OLD_PARK, "text": "reopen:x"}])
    marks = {it.id: [("", 0)]}
    file_bl = SimpleNamespace(db=None)
    assert D.self_parked(marks, D.reopen_trusted(file_bl, [it])) == set()
    for bl in (SimpleNamespace(db=object(), source="cache", outbox=None),
               SimpleNamespace(db=object(), source="db",
                               outbox=SimpleNamespace(pending=lambda: [(None, {"id": it.id})], failed=lambda: []))):
        assert D.self_parked(marks, D.reopen_trusted(bl, [it])) == {it.id}


def test_reopen_trusted_excludes_failed_outbox_ops(tmp_path):
    # Fails if: only pending is checked -> after the view is read, sync moves an unlanded reopen to failed and the optimistic view is trusted
    from types import SimpleNamespace
    it = B.Item(id="bl-0000000b", title="x")
    f = tmp_path / "x.json"
    f.write_text(json.dumps({"why": "rejected", "op": {"id": it.id, "verb": "reopen"}}))
    ob = SimpleNamespace(pending=lambda: [], failed=lambda: [f])
    assert D.reopen_trusted(SimpleNamespace(db=object(), source="db", outbox=ob), [it]) == {}
    f.write_text(json.dumps({"why": "unreadable", "op": None}))
    assert D.reopen_trusted(SimpleNamespace(db=object(), source="db", outbox=ob), [it]) == {}
    ok = SimpleNamespace(pending=lambda: [], failed=lambda: [])
    assert D.reopen_trusted(SimpleNamespace(db=object(), source="db", outbox=ok), [it]) == {it.id: it}


def test_db_mode_reopen_override_uses_same_backlog_instance(env, monkeypatch):
    # Fails if: Dispatcher.backlog builds a new instance on each access, and items() is read then fetched again for reopen_trusted
    # -> the new instance's source is empty -> in DB mode "voided by reopen" never takes effect (old copies on other hosts still block)
    it = env.bl.add("x", priority="P0", auto=True)
    env.bl.transition(it.id, "drop", "not now")
    D.park(D.Outcome(it.id, D.BLOCKED, "stuck"), seen=env.bl.get(it.id))
    env.bl.transition(it.id, "reopen", "redo")                  # status only, marks not cleared (simulates a local copy other hosts cannot delete)

    def db_view(self):                                       # a new instance each time (like the real property); DB mode, only items() sets source=db
        bl = B.Backlog(env.root)
        file_items = bl._file_items
        bl.db, bl.outbox, bl.source = object(), None, ""

        def items():
            bl.source = "db"
            return file_items()
        bl.items = items
        return bl
    monkeypatch.setattr(D.Dispatcher, "backlog", property(db_view))
    assert env.dispatcher(FakeGit(), sids=SIDS).next_item().id == it.id


def test_park_gen_never_goes_back_and_same_gen_newest_write_wins(env, monkeypatch):
    # Fails if: a late park with an older gen overwrites a newer gen's; or the same gen is compared by wall clock -> an old mark from a host with a fast
    # clock blocks a later new park (then the reopen deletes the old shared row and other hosts never see the new failure)
    from datetime import datetime, timezone
    monkeypatch.setattr(D.R, "now_utc", lambda: datetime(2026, 11, 6, 12, tzinfo=timezone.utc))
    it0, it1 = B.Item(id="bl-0000000d", title="x"), B.Item(id="bl-0000000d", title="x", log=[{"at": OLD_PARK, "text": "reopen"}])
    D.park(D.Outcome("bl-0000000d", D.UNVERIFIED, "gen1"), seen=it1)
    D.park(D.Outcome("bl-0000000d", D.UNVERIFIED, "gen0 arrives late"), seen=it0)
    assert D.parked_marks()["bl-0000000d"][0][1] == 1                      # gen never goes backwards
    monkeypatch.setattr(D.R, "now_utc", lambda: datetime(2026, 11, 6, 9, tzinfo=timezone.utc))   # a host with a slow clock
    D.park(D.Outcome("bl-0000000d", D.UNVERIFIED, "same gen, new write"), seen=it1)
    raw = json.loads((D._parked_dir() / "bl-0000000d.json").read_text())
    assert raw["detail"] == "same gen, new write"                                   # same gen: no wall-clock comparison, the new write wins


def test_shared_park_put_only_moves_forward_sql():
    # Fails if: the shared table's ON CONFLICT overwrites unconditionally -> an out-of-order old park overwrites a new one
    from gideon.dev import dispatchpark as DP
    from types import SimpleNamespace
    sent = []
    sh = DP.SharedPark(SimpleNamespace(run=lambda sql: sent.append(sql) or ""), "gideon", "server")
    sh.put("bl-00000001", {"at": "2026-11-06T09:00:00+00:00"})
    assert f"WHERE {DP._gen('EXCLUDED')} > {DP._gen('gideon.dispatch_park')} " in sent[0] and sent[0].endswith("RETURNING item;")
    assert f"AND ({DP._gen('EXCLUDED')} >= 0 " in sent[0]                   # same gen (with gen): no wall-clock comparison
    assert "EXCLUDED.outcome->>'at' >= gideon.dispatch_park.outcome->>'at'" in sent[0]   # only compare times when neither has gen


def test_heal_loop_passes_known_reopen_to_park(env, monkeypatch):
    # Fails if: the dispatcher parks without the item read at start / after self-heal's own "one more round" reopen the next round
    # still carries the old snapshot -> a known reopen voids this park and the failed item is dispatched over and over
    it = env.bl.add("x", auto=True)
    seen = []
    rounds = iter([D.Outcome(it.id, D.UNVERIFIED, "round 1 failed"), D.Outcome(it.id, D.UNVERIFIED, "round 2 failed too")])
    d = env.dispatcher(FakeGit(), sids=SIDS)
    monkeypatch.setattr(d, "_session", lambda it_, agent, **k: next(rounds))
    heals = iter(["one more round", ""])
    monkeypatch.setattr(d, "_heal", lambda it_, out, wt: next(heals))
    monkeypatch.setattr(d, "_reopen", lambda item_id, wt, why: bool(env.bl.transition(item_id, "reopen", why)))
    monkeypatch.setattr(D, "park", lambda out, seen=None, _acc=seen: _acc.append(seen))
    d._dispatch(it, "gideon-dev", wt=None, ops=False)
    assert [D.reopen_gen(s) for s in seen] == [0, 1]
    it = env.bl.get(it.id)
    # Fails if: _reopen adds to gen without really reopening (already open) -> a later real manual reopen cannot void the next park
    seen.clear()
    rounds2 = iter([D.Outcome(it.id, D.UNVERIFIED, "a"), D.Outcome(it.id, D.UNVERIFIED, "b")])
    monkeypatch.setattr(d, "_session", lambda it_, agent, **k: next(rounds2))
    heals2 = iter(["one more round", ""])
    monkeypatch.setattr(d, "_heal", lambda it_, out, wt: next(heals2))
    monkeypatch.setattr(d, "_reopen", lambda *a, **k: False)
    d._dispatch(it, "gideon-dev", wt=None, ops=False)
    assert [D.reopen_gen(s) for s in seen] == [1, 1]


def test_dependents_held_by_any_mark_and_freed_only_by_confirmed_shared_removal(env, monkeypatch, tmp_path):
    # Fails if: (1) host A's old local copy (shared write once succeeded) keeps blocking dependents forever after the shared row is deliberately deleted;
    # (2) conversely, dependents are released on "dependency done + reopen count" -> released early in the window where a redo session wrote done before verification;
    # (3) the local copy is treated as a leftover when the shared DB is unreadable
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    up = env.bl.add("upstream", priority="P0", auto=True)
    down = env.bl.add("downstream", priority="P0", auto=True, depends_on=[up.id])
    env.bl.transition(up.id, "start")
    D.park(D.Outcome(up.id, D.UNVERIFIED, "host A failed"), seen=env.bl.get(up.id))
    env.bl.transition(up.id, "reopen", "host B reopened")
    env.bl.transition(up.id, "start")
    env.bl.transition(up.id, "done", "x;实测: n/a — session wrote done, not yet verified")
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert "not really done yet" in d._dep_problem([up.id]) and d.next_item() is None   # shared row still there: blocked (regardless of gen / status)
    shared.rows.clear()                                                        # host B verified and unparked (cannot delete A's local copy)
    shared.fail = True
    assert "not really done yet" in d._dep_problem([up.id])                           # shared DB unreadable: the local copy still blocks
    shared.fail = False
    assert d._dep_problem([up.id]) == "" and d.next_item().id == down.id      # shared copy deleted: A's local leftover does not count


def test_each_park_payload_unique_so_compare_delete_cannot_hit_a_newer_twin(env, monkeypatch):
    # Fails if: two parks in the same second with the same result have identical outcomes -> compare-and-delete (whole-row signature) deletes the newer one
    from datetime import datetime, timezone
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    monkeypatch.setattr(D.R, "now_utc", lambda: datetime(2026, 11, 6, 12, tzinfo=timezone.utc))
    D.park(D.Outcome("bl-0000000f", D.UNVERIFIED, "same sentence"))
    sig = shared.marks()["bl-0000000f"][2]
    D.park(D.Outcome("bl-0000000f", D.UNVERIFIED, "same sentence"))
    shared.delete_if_at("bl-0000000f", sig)
    assert "bl-0000000f" in shared.rows


def test_shared_ok_only_when_this_park_landed_in_shared(env, monkeypatch):
    # Fails if: the shared table rejected the write because of a newer-gen row, yet the local copy records shared_ok -> after the shared row is deleted,
    # this local mark that never reached the shared DB is ignored as a leftover
    shared = _FakeShared()
    monkeypatch.setattr(D, "_shared", lambda: shared)
    shared.rows["bl-00000010"] = {"at": "2026-11-06T12:00:00+00:00", "gen": 5}
    D.park(D.Outcome("bl-00000010", D.UNVERIFIED, "new local failure, shared write blocked"), seen=B.Item(id="bl-00000010", title="x"))
    raw = json.loads((D._parked_dir() / "bl-00000010.json").read_text())
    assert "shared_ok" not in raw
    shared.rows.clear()
    assert "bl-00000010" in D.parked_ids()


def test_park_seen_takes_larger_reopen_count_of_main_and_worktree(env, monkeypatch):
    # Fails if: in file mode park uses only the worktree copy's reopen count while the main worktree was reopened separately ->
    # gen too small, the new park is treated as void by the main queue, and the failed item is dispatched over and over
    it = env.bl.add("x", auto=True)
    env.bl.transition(it.id, "reopen", "main worktree reopened")
    stale_wt = B.Item(**{**env.bl.get(it.id).__dict__, "log": []})
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert D.reopen_gen(d._park_seen(stale_wt)) == 1
    seen = []
    monkeypatch.setattr(d, "_session", lambda it_, agent, **k: D.Outcome(it.id, D.UNVERIFIED, "failed"))
    monkeypatch.setattr(d, "_heal", lambda it_, out, wt: "")
    monkeypatch.setattr(D, "park", lambda out, seen=None, _acc=seen: _acc.append(seen))
    d._dispatch(stale_wt, "gideon-dev", wt=None, ops=False)
    assert D.reopen_gen(seen[0]) == 1


def test_park_seen_ignores_optimistic_outbox_view(env, monkeypatch):
    # Fails if: _park_seen uses get() (including unlanded outbox reopens) -> gen inflated, a later real reopen cannot void it
    it = env.bl.add("x", auto=True)
    optimistic = B.Item(**{**env.bl.get(it.id).__dict__, "log": [{"at": OLD_PARK, "text": "reopen: only in outbox"}]})
    monkeypatch.setattr(D.Dispatcher, "backlog", property(lambda self: env.bl))
    monkeypatch.setattr(env.bl, "get", lambda i: optimistic)
    d = env.dispatcher(FakeGit(), sids=SIDS)
    assert D.reopen_gen(d._park_seen(B.Item(id=it.id, title="x"))) == 0


def test_park_gen_is_snapshot_at_session_start_not_after(env, monkeypatch):
    # Fails if: gen is computed from the main backlog after the session ends -> a human reopen while the session ran counts as known,
    # the old session's failure mark cannot be voided, and the re-dispatch the human asked for is blocked
    it = env.bl.add("x", auto=True)
    seen = []
    d = env.dispatcher(FakeGit(), sids=SIDS)

    def session(it_, agent, **k):
        env.bl.transition(it.id, "reopen", "human reopened while the session ran")
        return D.Outcome(it.id, D.UNVERIFIED, "old session failed")
    monkeypatch.setattr(d, "_session", session)
    monkeypatch.setattr(d, "_heal", lambda it_, out, wt: "")
    monkeypatch.setattr(D, "park", lambda out, seen=None, _acc=seen: _acc.append(seen))
    d._dispatch(env.bl.get(it.id), "gideon-dev", wt=None, ops=False)
    assert D.reopen_gen(seen[0]) == 0 and D.mark_void(("", 0), env.bl.get(it.id))


def test_park_seen_db_mode_uses_read_back_not_optimistic_in_hand(env, monkeypatch):
    # Fails if: in DB mode the in-hand item includes an unlanded outbox reopen and _park_seen takes the max with the source of truth -> gen inflated
    from types import SimpleNamespace
    real = B.Item(id="bl-00000011", title="x")
    in_hand = B.Item(id="bl-00000011", title="x", log=[{"at": OLD_PARK, "text": "reopen: only in outbox"}])
    monkeypatch.setattr(D.Dispatcher, "backlog", property(lambda self: SimpleNamespace(db=object(), read_back=lambda i: real)))
    assert D.reopen_gen(env.dispatcher(FakeGit(), sids=SIDS)._park_seen(in_hand)) == 0


def test_park_seen_file_mode_takes_larger_copy_safe_side(env):
    # Fails if: file mode uses only the main backlog -> the worktree has a pre-start reopen the main backlog has not synced yet, gen too small,
    # and once the main backlog syncs, this round's failure counts as void and is re-dispatched automatically with nobody deciding (max = safe side; worst case stuck)
    it = env.bl.add("x", auto=True)
    wt_copy = B.Item(**{**env.bl.get(it.id).__dict__, "log": [{"at": OLD_PARK, "text": "reopen: worktree had it first"}]})
    assert D.reopen_gen(env.dispatcher(FakeGit(), sids=SIDS)._park_seen(wt_copy)) == 1


def test_legacy_no_gen_marks_still_keep_later_time(env, monkeypatch):
    # Fails if: legacy-format marks without gen also use "same generation, new write wins" -> a late earlier time overwrites a later one,
    # and a reopen falling between the two (voided by time) wrongly releases it
    from datetime import datetime, timezone
    when = iter([datetime(2026, 11, 6, 12, tzinfo=timezone.utc), datetime(2026, 11, 6, 9, tzinfo=timezone.utc)])
    monkeypatch.setattr(D.R, "now_utc", lambda: next(when))
    D.park(D.Outcome("bl-00000012", D.UNVERIFIED, "new"))
    D.park(D.Outcome("bl-00000012", D.UNVERIFIED, "old arrives late"))
    assert D.parked_marks()["bl-00000012"][0][0] == "2026-11-06T12:00:00+00:00"


def test_done_summary_follows_latest_note_and_weak_readback(env, monkeypatch):
    # Replay: the item title says "play it on the speaker in the occupied room"; a later note changes it to Echo only, in English; the live read-back shows log=unknown.
    # Fails if: the run() summary is still built from "title + truncated evidence" (not via donenotice) / a weak read-back does not say the call merely succeeded
    monkeypatch.delenv("GIDEON_PLAIN", raising=False)
    it = env.bl.add("拔枪提醒加音箱播报:用 say_room 在有人的屋读出来", auto=True)
    env.bl.transition(it.id, "note", "Alex 改口:播报只用 Echo,谷歌音箱一律不用;用英文播")
    env.set_plan(session=True, backlog="done", marker="done", item_file=item_file(env, it),
                 evidence="实测:server 真播一次,执行器 succeeded,读回 call=ok、log=unknown;知识: 无新知识 — 测试夹具里的假会话没有可沉淀内容")
    d = env.dispatcher(FakeGit(), notify=True, notice_rewrite=lambda p: "")
    [out] = d.run(it.id)
    assert out.result == D.VERIFIED, out
    body = env.pushed[0][1]
    assert "有人的屋" not in body and "只用 Echo" in body
    assert "调用成功,但没人确认听到" in body


def test_no_readable_model_means_no_dev_session_instead_of_the_cli_default():
    # Red if (bl-601105f9): a session starts even when the model can't be read (CLI uses its own default); check and start each read once (a read failing in between slips through)
    from types import SimpleNamespace
    reads = []
    fake = SimpleNamespace(codex_tier=lambda: ("", ""), agy_tier=lambda: ("", ""),
                           dev_tier=lambda: reads.append(1) or ("some-model", "high"))
    tiers: dict = {}
    for engine in (D.DE.CODEX, D.DE.AGY):
        assert "cannot read the model" in D.Dispatcher._model_problem(fake, engine, tiers)
    assert D.Dispatcher._model_problem(fake, D.DE.CLAUDE, tiers) == "" == D.Dispatcher._model_problem(fake, D.DE.CLAUDE, tiers)
    assert tiers[D.DE.CLAUDE] == ("some-model", "high") and len(reads) == 1
