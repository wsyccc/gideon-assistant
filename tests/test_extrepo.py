# -*- coding: utf-8 -*-
"""External-repo dispatch: development of the pool / local_llm / public harness repos belongs to the Gideon dispatcher.

The registry (config/extrepos.toml) and pure functions (extrepo.py) are tested directly; the whole dispatch path runs end to end on real bare git + fake claude
(external origin is a temp bare repo, main clone a temp dir, ⛔ real repos untouched).
"""
from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import backlog as B
from gideon.dev import dispatch as D
from gideon.dev import extrepo as EX
from gideon.dev import relay as R

from tests import test_dispatch as TD

SID, item_file = TD.SID, TD.item_file
env, fake_claude = TD.env, TD.fake_claude                     # fixture reuse (temp repo root + fake claude + plan file): assigned by name, pytest picks them up

REAL = EX.load()
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def sh(*a, cwd):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


# ---------- registry ----------

def test_registry_lists_the_three_repos_and_each_expert_is_registered_as_external():
    # Red if: a repo is missing from the registry / an expert isn't mode=external in experts.toml (backlog can't create its items, no dispatch)
    assert {r.id for r in REAL} == {"model_accounts", "local_llm", "agent-dev-harness"}
    reg = C.registry()
    for r in REAL:
        e = reg.expert(r.expert)
        assert e is not None and e.mode == EX.EXTERNAL_MODE, r.expert
        assert r.host == "friday" and r.checkout.startswith("~/Work/Auto/")
    assert {r.id for r in REAL if r.public} == {"agent-dev-harness"}        # only the harness is public


def test_marker_follows_package_root():
    # Red if: the public repo's package is at the root (package_root empty) and the repo marker still prepends src/ → contract check always reports missing
    by = {r.id: r for r in REAL}
    assert EX.marker(by["model_accounts"]) == "src/model_accounts/__init__.py"
    assert EX.marker(by["agent-dev-harness"]) == "harness/__init__.py"


def _write_registry(tmp_path, body):
    (tmp_path / EX.REGISTRY).write_text(body, encoding="utf-8")
    return tmp_path


def _repo_toml(**over):
    base = {f: "x" for f in EX._FIELDS}
    base.update(id="r1", expert="gideon-r1", public="false", **over)
    return "[[repo]]\n" + "\n".join((f'{"agent" if k == "expert" else k} = "{v}"' if k != "public" else f"{k} = {v}")
                                     for k, v in base.items()) + "\n"


def test_load_rejects_missing_unknown_and_duplicate_entries(tmp_path):
    # Red if: a broken registry (missing / extra fields / duplicate id) raises no error → a weird crash at dispatch
    ok = _repo_toml()
    assert len(EX.load(_write_registry(tmp_path, ok))) == 1
    with pytest.raises(EX.ExtRepoError, match="missing fields"):
        EX.load(_write_registry(tmp_path, ok.replace('what = "x"\n', "")))
    with pytest.raises(EX.ExtRepoError, match="unknown fields"):
        EX.load(_write_registry(tmp_path, ok + 'oops = "1"\n'))
    with pytest.raises(EX.ExtRepoError, match="duplicate"):
        EX.load(_write_registry(tmp_path, ok + ok))
    assert EX.load(tmp_path / "none") == ()


def test_for_item_only_routes_non_ops_items_of_external_experts():
    # Red if: an ops item (read-only) or a gideon-dev item is treated as external and the worktree is cut from the wrong repo
    def mk(**k):
        return B.Item(id="bl-aaaaaaaa", title="t", **k)
    assert EX.for_item(mk(expert="gideon-accounts-dev")).id == "model_accounts"
    assert EX.for_item(mk(expert="gideon-llm-dev", kind="bug")).id == "local_llm"
    assert EX.for_item(mk(expert="gideon-accounts-dev", kind="ops")) is None
    assert EX.for_item(mk(expert="gideon-dev")) is None
    assert D.agent_for(mk(expert="gideon-oss-dev")) == "gideon-oss-dev"          # Gideon's feature cards are ignored
    assert D.agent_for(mk(expert="gideon-dev")) == "gideon-dev"


# ---------- contract / in flight ----------

GOOD_SETTINGS = ('{"hooks": {"PreToolUse": [{"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "x"}]},'
                 ' {"matcher": "Bash", "hooks": [{"type": "command", "command": "y"}]}]}}\n')


def _make_repo(root: Path, *, guide=True, marker=True, hooks=True):
    (root / "src" / "model_accounts").mkdir(parents=True)
    (root / "AGENTS.md").write_text("a\n")
    if hooks:                                       # the repo's own gates: .claude/settings.json (read / bash gate) + githooks/pre-push (push gate)
        (root / ".claude").mkdir()
        (root / ".claude" / "settings.json").write_text(GOOD_SETTINGS)
        (root / "githooks").mkdir()
        (root / "githooks" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
        (root / "githooks" / "pre-push").chmod(0o755)
    if guide:
        (root / "REVIEW_GUIDE.md").write_text("g\n")
    if marker:
        (root / "src" / "model_accounts" / "__init__.py").write_text('__version__ = "0.0.1"\n')


def test_contract_problem_names_missing_files_and_pending_lets_it_through(tmp_path):
    # Red if: dispatched without REVIEW_GUIDE.md → no discipline to read; blocked despite non-empty contract_pending → the public repo can't get the contract installed
    spec = next(r for r in REAL if r.id == "model_accounts")
    _make_repo(tmp_path, guide=False)
    assert "REVIEW_GUIDE.md" in EX.contract_problem(spec, tmp_path)
    assert EX.contract_problem(EX.ExtRepo(**{**spec.__dict__, "contract_pending": "Alex agreed to install first"}), tmp_path) == ""
    (tmp_path / "REVIEW_GUIDE.md").write_text("g\n")
    assert EX.contract_problem(spec, tmp_path) == ""
    assert "devtools/setup-dev" in EX.contract_missing(spec, tmp_path)          # reported, not a refusal
    (tmp_path / ".claude" / "settings.json").unlink()                           # no in-repo hooks / push gate = session lacks the repo's gates → refuse
    assert ".claude/settings.json" in EX.contract_problem(spec, tmp_path)
    for bad in ("{}", '{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "y"}]}]}}'):
        (tmp_path / ".claude").mkdir(exist_ok=True)
        (tmp_path / ".claude" / "settings.json").write_text(bad)                # empty shell / only one kind = no read or bash gate → refuse
        assert "PreToolUse" in EX.contract_problem(spec, tmp_path)
    (tmp_path / ".claude" / "settings.json").write_text(GOOD_SETTINGS)
    (tmp_path / "githooks" / "pre-push").unlink()
    assert "githooks/pre-push" in EX.contract_problem(spec, tmp_path)


def test_inflight_blocks_on_dirty_or_unpushed_legacy_worktree_but_not_on_clean_leftovers(tmp_path):
    # Red if: dispatched while dev-harness has a worktree in flight (two writers); or merged leftovers count as in flight (never dispatchable)
    spec = next(r for r in REAL if r.id == "model_accounts")
    busy, clean, other = tmp_path / "wt-accounts-dev-1", tmp_path / "wt-accounts-dev-2", tmp_path / "wt-other"
    for p in (busy, clean, other):
        p.mkdir()
    listing = "\n".join(f"worktree {p}" for p in (tmp_path / "main", busy, clean, other))
    state = {busy: (" M a.py", "0"), clean: ("", "0"), other: ("?? x", "3")}
    age = {"s": 10 * 86400}                                                  # how long since the clean one's HEAD last moved

    def git(root, *a):
        if a[:2] == ("worktree", "list"):
            return 0, listing
        if a[0] == "reflog":                                                 # reflog time (`log -g %ct` is commit time; a fresh checkout of an old commit would look old)
            return 0, "HEAD@{%d}" % (int(__import__("time").time()) - age["s"])
        st, ahead = state[Path(root)]
        return 0, st if a[0] == "status" else ahead
    assert "wt-accounts-dev-1" in EX.inflight_problem(spec, tmp_path, git) and "wt-accounts-dev-2" not in EX.inflight_problem(spec, tmp_path, git)
    state[busy] = ("", "2")                                              # unpushed commits count as in flight too
    assert "wt-accounts-dev-1" in EX.inflight_problem(spec, tmp_path, git)
    state[busy] = ("", "0")
    assert EX.inflight_problem(spec, tmp_path, git) == ""
    age["s"] = 60                                                            # clean and merged, but HEAD just moved = a session may still be running
    assert "wt-accounts-dev-1" in EX.inflight_problem(spec, tmp_path, git)
    age["s"] = 10 * 86400
    assert EX.inflight_problem(EX.ExtRepo(**{**spec.__dict__, "legacy_prefix": ""}), tmp_path, lambda *a: (1, "boom")) == ""
    assert "can't tell" in EX.inflight_problem(spec, tmp_path, lambda *a: (1, "boom"))


def test_setup_problem_runs_the_repos_own_script_and_reports_failure(tmp_path):
    # Red if: dispatched although the new worktree's .venv isn't ready (setup-dev failed) → pytest can't start; false report when the script is absent
    assert EX.setup_problem(tmp_path) == ""
    (tmp_path / "devtools").mkdir()
    (tmp_path / "devtools" / "setup-dev").write_text("x")
    ran = []

    def fake(argv, **kw):
        ran.append((argv, kw["cwd"]))
        return subprocess.CompletedProcess(argv, 3, "", "no network")
    assert "rc=3" in EX.setup_problem(tmp_path, run=fake) and ran[0][1] == str(tmp_path)
    assert EX.setup_problem(tmp_path, run=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")) == ""


# ---------- expert card / prompt ----------

def test_agents_json_defines_the_expert_and_public_rules_only_for_the_public_repo():
    # Red if: --agents lacks the expert definition (--agent not found at session start); public discipline missing / also pushed into private repos
    reg = C.registry()
    for r in REAL:
        d = json.loads(EX.agents_json(r, reg.expert(r.expert)))
        assert list(d) == [r.expert] and d[r.expert]["prompt"] and d[r.expert]["description"]
        assert ("Public repo discipline" in d[r.expert]["prompt"]) == r.public
        assert r.remote in d[r.expert]["prompt"] and "--no-verify" in d[r.expert]["prompt"]
    assert "Account matters" in EX.card_text(REAL[0])                     # account / caller split is written into every expert


def test_abs_gideon_prefixes_only_relative_bin_paths():
    # Red if: `bin/gideon-dev` isn't found in an external worktree; or an already absolute path gets wrapped again
    g = Path("/g")
    assert EX.abs_gideon("first `bin/gideon-dev backlog start x`; /g/bin/gideon-dev relay done", g) == \
        "first `/g/bin/gideon-dev backlog start x`; /g/bin/gideon-dev relay done"


def test_prompt_uses_absolute_gideon_bin_and_the_repos_worktree():
    # Red if: the prompt still uses relative bin/gideon-dev (absent in the external repo), or doesn't say which repo this is
    it = B.Item(id="bl-aaaaaaaa", title="add a field", expert="gideon-accounts-dev", acceptance=["can do X"])
    text = EX.prompt(REAL[0], worktree=Path("/w/bl-aaaaaaaa"), branch="dispatch/bl-aaaaaaaa", gideon_root=Path("/g"), it=it,
                     done_cmd="DONE", block_cmd="BLOCK")
    assert "/g/bin/gideon-dev backlog start bl-aaaaaaaa" in text and "/w/bl-aaaaaaaa" in text and "model_accounts" in text
    assert not any(ln for ln in text.splitlines() if "bin/gideon-dev" in ln.replace("/g/bin/gideon-dev", ""))
    assert "DONE" in text and "BLOCK" in text and "can do X" in text


def test_receipt_problem_wants_a_real_file_in_that_repo_or_a_reasoned_none(tmp_path, monkeypatch):
    # Red if: external items look for knowledge cards in Gideon's knowledge/<expert>/ (never found), or pass without a receipt
    for k, v in GIT_ENV.items():
        monkeypatch.setenv(k, v)
    sh("init", "-q", cwd=tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "pit.md").write_text("x")
    sh("add", "-A", cwd=tmp_path)
    sh("commit", "-qm", "pit", cwd=tmp_path)
    assert "knowledge receipt missing" in EX.receipt_problem("实测:x", tmp_path)
    assert EX.receipt_problem("知识:docs/pit.md", tmp_path) == ""
    assert "does not point at" in EX.receipt_problem("知识:docs/nope.md", tmp_path)
    assert "does not point at" in EX.receipt_problem("知识:../etc/passwd", tmp_path)
    assert EX.receipt_problem("知识: 无新知识 — only changed a constant", tmp_path) == ""
    assert "needs a reason" in EX.receipt_problem("知识: 无新知识", tmp_path)


# ---------- relay with --agents ----------

def test_relay_resume_passes_agents_json(tmp_path, monkeypatch):
    # Red if: the first round had --agents but the continuation lost it → --agent can't find the definition
    seen = []
    monkeypatch.setattr(R, "run_claude", lambda auth, cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    monkeypatch.setattr(R, "child_env", lambda: {})
    rl = R.Relay(session_id=SID, cwd=tmp_path, config_dir=tmp_path / "cfg", agent="gideon-accounts-dev", agents_json='{"x": 1}',
                 sleep=lambda s: None)
    rl.resume("test")
    cmd = seen[0]
    assert cmd[cmd.index("--agent") + 1] == "gideon-accounts-dev" and cmd[cmd.index("--agents") + 1] == '{"x": 1}'
    seen.clear()
    R.Relay(session_id=SID, cwd=tmp_path, config_dir=tmp_path / "cfg", agent="gideon-dev", sleep=lambda s: None).resume("t")
    assert "--agents" not in seen[0]


# ---------- dispatch end to end (real bare git + fake claude) ----------

class Ext:
    """External-repo fixture: bare origin + main clone (with contract files) + Gideon root (backlog dir only)."""

    def __init__(self, tmp_path, monkeypatch, env_):
        for k, v in GIT_ENV.items():
            monkeypatch.setenv(k, v)
        self.origin, self.clone = tmp_path / "ext-origin.git", tmp_path / "Work" / "model_accounts"
        sh("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=tmp_path)
        sh("clone", "-q", str(self.origin), str(self.clone), cwd=tmp_path)
        _make_repo(self.clone)
        sh("add", "-A", cwd=self.clone)
        sh("commit", "-qm", "init", cwd=self.clone)
        sh("push", "-q", "origin", "HEAD:main", cwd=self.clone)
        sh("config", "core.hooksPath", "githooks", cwd=self.clone)               # what setup-dev does (setup is an injected fake here)
        sh("remote", "set-url", "origin", "git@github.com:wsyccc/model-accounts.git", cwd=self.clone)   # repo recognised by the origin name
        sh("config", "url." + str(self.origin) + ".insteadOf", "git@github.com:wsyccc/model-accounts.git", cwd=self.clone)
        self.env, self.setups = env_, []
        self.root = env_.root
        self.it = env_.bl.add("add a field to the pool", kind="feature", expert="gideon-accounts-dev", auto=True)

    def dispatcher(self, **kw):
        kw.setdefault("ext_setup", lambda wt: self.setups.append(wt) or "")
        kw.setdefault("ext_roots", {"model_accounts": self.clone})
        return D.Dispatcher(root=self.root, config_dir=self.env.cfg, claude_bin=self.env.exe, notify=False,
                            new_session_id=lambda: SID,
                            relay_factory=lambda **k: R.Relay(sleep=lambda s: None, **k),
                            **kw)


@pytest.fixture
def ext(env, tmp_path, monkeypatch):
    return Ext(tmp_path, monkeypatch, env)


def test_dispatch_runs_session_in_the_external_repos_worktree_and_verifies_against_its_origin(ext, env):
    # Red if: the worktree is cut from Gideon / no --agents / verification doesn't look at the external origin/main / wrap-up fast-forwards the external main clone
    before = sh("rev-parse", "HEAD", cwd=ext.clone)
    env.set_plan(session=True, backlog="done", marker="done", git_push=True, item_file=str(ext.root / item_file(env, ext.it)),
                 write={"src/model_accounts/feature.py": "X = 1\n"})
    [out] = ext.dispatcher(service_gate=lambda *a, **k: "Gideon resident services outdated").run(ext.it.id)     # Gideon's service version gate doesn't apply to external items
    assert out.result == D.VERIFIED, out
    call = env.calls()[0]
    wt = D.worktree_dir(ext.it.id)
    assert call["cwd"] == str(wt) and not wt.exists()                       # session started in the external worktree, removed after verification
    argv = call["argv"]
    assert argv[argv.index("--agent") + 1] == "gideon-accounts-dev"
    agents = json.loads(argv[argv.index("--agents") + 1])
    assert "model_accounts" in agents["gideon-accounts-dev"]["prompt"]
    assert "backlog start" in argv[-1] and str(D.C.REPO_ROOT) not in "" and "/bin/gideon-dev backlog start" in argv[-1]
    assert ext.setups == [wt]                                               # the new worktree ran the repo's own setup-dev
    sh("fetch", "-q", "origin", cwd=ext.clone)
    assert "feature.py" in sh("ls-tree", "-r", "--name-only", "origin/main", cwd=ext.clone)   # pushed to the external origin
    assert sh("rev-parse", "HEAD", cwd=ext.clone) == before                  # main clone not fast-forwarded (local_llm's is the running service)
    assert sh("branch", "--list", f"dispatch/{ext.it.id}", cwd=ext.clone) == ""
    assert env.bl.get(ext.it.id).status == "done"


def test_unpushed_work_in_the_external_repo_is_not_verified(ext, env):
    # Red if: external verification passes on backlog done alone (not pushed to that repo's origin/main)
    env.set_plan(session=True, backlog="done", marker="done", item_file=str(ext.root / item_file(env, ext.it)),
                 touch="dirty.txt")
    [out] = ext.dispatcher().run(ext.it.id)
    assert out.result == D.BLOCKED and "工作树不干净" in out.detail and D.worktree_dir(ext.it.id).exists()   # still failing after 2 repair rounds → a human
    repair = env.calls()[1]["argv"]                                         # repair round is a continuation: --agents kept, bin/gideon-dev absolute
    assert "--agents" in repair and "/bin/gideon-dev" in repair[-1] and " bin/gideon-dev" not in repair[-1]


def test_refuses_when_checkout_missing_contract_broken_or_legacy_worktree_busy(ext, env):
    # Red if: dispatched with the main clone absent / discipline files missing / dev-harness in flight; a new worktree failing the contract is left behind
    d = ext.dispatcher()
    d.ext_roots = {"model_accounts": ext.clone.parent / "nope"}
    assert "is not on this machine" in d.dispatch_one(ext.it.id).detail
    d.ext_roots = {"model_accounts": ext.clone}
    busy = ext.clone.parent / "wt-accounts-dev-20261220-0000-q-x"
    sh("worktree", "add", "-q", "-b", "accounts-dev/q-x", str(busy), "origin/main", cwd=ext.clone)
    (busy / "wip.txt").write_text("x\n")
    out = d.dispatch_one(ext.it.id)
    assert out.result == D.REFUSED and "in-flight dev-harness worktrees" in out.detail and not D.worktree_dir(ext.it.id).exists()
    sh("worktree", "remove", "--force", str(busy), cwd=ext.clone)
    sh("branch", "-D", "accounts-dev/q-x", cwd=ext.clone)
    sh("rm", "-q", "REVIEW_GUIDE.md", cwd=ext.clone)
    sh("commit", "-qm", "drop guide", cwd=ext.clone)
    sh("push", "-q", "origin", "HEAD:main", cwd=ext.clone)
    out = d.dispatch_one(ext.it.id)
    assert out.result == D.REFUSED and "REVIEW_GUIDE.md" in out.detail and not D.worktree_dir(ext.it.id).exists()
    assert env.calls() == []                                                  # not a single session started


def test_setup_failure_refuses_and_removes_the_fresh_worktree(ext, env):
    # Red if: dispatched despite setup-dev failing (no .venv), or the new empty worktree left behind blocks the next dispatch
    d = ext.dispatcher(ext_setup=lambda wt: "rc=1 pip install failed")
    out = d.dispatch_one(ext.it.id)
    assert out.result == D.REFUSED and "not ready" in out.detail and not D.worktree_dir(ext.it.id).exists()
    assert sh("branch", "--list", f"dispatch/{ext.it.id}", cwd=ext.clone) == ""


def test_backlog_done_in_the_external_worktree_checks_that_repos_origin(ext, env, monkeypatch):
    # Red if: backlog done in an external worktree checks the commit id in Gideon (always "unknown locally", rejected), or an unpushed HEAD passes
    spec = EX.for_item(ext.it)
    wt = D.worktree_dir(ext.it.id)
    d = ext.dispatcher()
    problem = d.prepare_worktree(ext.it.id)
    assert problem[1] == "", problem
    assert EX.done_root(ext.it, wt, REAL, want=wt) is not None and EX.done_root(ext.it, ext.root, REAL) is None
    assert EX.done_root(ext.it, ext.clone, REAL) is not None                      # without want only the remote counts
    assert EX.done_root(ext.it, ext.clone, REAL, want=wt) is None                 # main clone / another worktree can't close this item
    (wt / "f.py").write_text("x = 1\n")
    sh("add", "-A", cwd=wt)
    sh("commit", "-qm", "feat", cwd=wt)
    head = sh("rev-parse", "HEAD", cwd=wt)
    ev = f"{head};实测:ran it;知识: 无新知识 — just a small change"
    bad, _, _ = EX.done_gates(spec, wt, ev)
    assert "is not on origin/main" in bad or "not pushed" in bad                  # unpushed
    sh("push", "-q", "origin", "HEAD:main", cwd=wt)
    assert EX.done_gates(spec, wt, ev)[0] == ""
    bad, _, _ = EX.done_gates(spec, wt, f"{head};实测:ran it")
    assert "knowledge receipt missing" in bad
    (wt / "notes.md").write_text("n\n")                                           # pointing at an uncommitted file is no receipt
    assert "committed" in EX.receipt_problem("知识:notes.md", wt)
    sh("add", "notes.md", cwd=wt)
    sh("commit", "-qm", "notes", cwd=wt)
    assert EX.receipt_problem("知识:notes.md", wt) == ""
    D.Dispatcher(root=ext.root, ext_roots={"model_accounts": ext.clone}).clean(ext.it.id)


# ---------- locks added after review (round 1) ----------

def test_unresolved_registry_refuses_instead_of_falling_back_to_gideon(env, tmp_path, monkeypatch):
    # Red if: with extrepos.toml unreadable / missing the entry, an external expert's item runs in the Gideon repo as gideon-dev
    it = env.bl.add("x", kind="feature", expert="gideon-accounts-dev", auto=True)
    assert EX.routes_external(it) and D.agent_for(it) == "gideon-accounts-dev"
    def broken(d=None):
        raise EX.ExtRepoError("cannot read extrepos.toml: broken")
    monkeypatch.setattr(EX, "load", broken)
    assert EX.for_item(it) is None                                            # unreadable → no repo
    assert "not dispatched" in EX.unresolved_problem(it) and "cannot read" in EX.unresolved_problem(it)
    out = D.Dispatcher(root=env.root).dispatch_one(it.id)
    assert out.result == D.REFUSED and "no fallback to the Gideon repo" in out.detail
    assert EX.unresolved_problem(B.Item(id="bl-aaaaaaaa", title="t", expert="gideon-dev")) == ""


def test_hooks_problem_wants_hookspath_and_an_executable_pre_push(tmp_path):
    # Red if: dispatched although setup-dev didn't set core.hooksPath (or pre-push not executable) → the session can push ungated
    def git(root, *a):
        return (0, cfg["v"]) if cfg["v"] is not None else (1, "")
    cfg = {"v": None}
    assert "hooksPath not set" in EX.hooks_problem(tmp_path, git)
    cfg["v"] = "githooks"
    assert "missing or not executable" in EX.hooks_problem(tmp_path, git)
    (tmp_path / "githooks").mkdir()
    (tmp_path / "githooks" / "pre-push").write_text("#!/bin/sh\n")
    assert "missing or not executable" in EX.hooks_problem(tmp_path, git)
    (tmp_path / "githooks" / "pre-push").chmod(0o755)
    assert EX.hooks_problem(tmp_path, git) == ""


@pytest.mark.parametrize("url", ["https://github.com/wsyccc/model-accounts.git", "https://user@github.com/wsyccc/model-accounts",
                                 "git@github.com:wsyccc/model-accounts.git", "ssh://git@github.com/wsyccc/model-accounts.git"])
def test_remote_slug_normalizes_https_and_ssh(tmp_path, url):
    # Red if: an https remote is read as host=https, backlog done in an external worktree doesn't recognise the repo and falls back to Gideon verification
    sh("init", "-q", cwd=tmp_path)
    sh("remote", "add", "origin", url, cwd=tmp_path)
    assert EX.remote_slug(tmp_path) == "github.com/wsyccc/model-accounts"


def test_public_repo_defaults_to_not_pushing_in_every_prompt():
    # Red if: a public repo's first / continuation / repair prompt still says "commit and push", so content goes public without Alex's consent
    pub = next(r for r in REAL if r.public)
    priv = next(r for r in REAL if not r.public)
    it = B.Item(id="bl-aaaaaaaa", title="t", expert=pub.expert)
    first = EX.prompt(pub, worktree=Path("/w"), branch="b", gideon_root=Path("/g"), it=it, done_cmd="D", block_cmd="B")
    assert "public repo: not pushed by default" in first and "commit and push if there are changes" not in first and "a local commit is enough" in first
    cont = D.CONTINUE_PROMPT.replace("{id}", it.id)
    assert "commit and push, then run" not in EX.adapt_prompt(cont, pub, Path("/g")) and "public repo: not pushed by default" in EX.adapt_prompt(cont, pub, Path("/g"))
    assert "commit and push, then run" in EX.adapt_prompt(cont, priv, Path("/g")) and "public repo: not pushed by default" not in EX.adapt_prompt(cont, priv, Path("/g"))
    assert "public repo: not pushed by default" in EX.card_text(pub) and "public repo: not pushed by default" not in EX.card_text(priv)
    assert "Alex 同意" in EX.card_text(pub)


def test_reused_worktree_from_another_repo_is_refused(ext, env):
    # Red if: after reassigning an item, the same-named worktree left by the previous repo is reused / cleaned from the wrong repo
    wt, problem, _ = ext.dispatcher().prepare_worktree(ext.it.id)
    assert problem == ""
    other = ext.clone.parent / "other"
    sh("clone", "-q", str(ext.origin), str(other), cwd=ext.clone.parent)
    d = ext.dispatcher(ext_roots={"model_accounts": other})                    # this item's repo is now the clone `other`
    wt2, problem, _ = d.prepare_worktree(ext.it.id)
    assert "is a worktree of repo" in problem and "not of" in problem
    assert d.prepare_worktree(ext.it.id)[1] != ""
    ext.dispatcher().cleanup(ext.it.id)


def test_inflight_check_runs_after_fetch(ext, env):
    # Red if: the in-flight check runs before fetch, and with the main clone's origin/main behind, merged dev-harness worktrees read as unpushed, never dispatchable
    order = []
    d = ext.dispatcher()
    real = d.git

    def spy(root, *a):
        if a[:2] == ("fetch", "-q"):
            order.append("fetch")
        if a[:2] == ("worktree", "list"):
            order.append("inflight")
        return real(root, *a)
    d.git = spy
    env.set_plan(session=True, backlog="blocked", marker="blocked", item_file=str(ext.root / item_file(env, ext.it)))
    d.dispatch_one(ext.it.id)
    assert order.index("fetch") < order.index("inflight")


def test_worktree_without_push_gate_is_refused_and_cleaned(ext, env):
    # Red if: dispatched although core.hooksPath isn't wired after setup-dev → unattended session can push ungated; refused but the new empty worktree is left
    sh("config", "--unset", "core.hooksPath", cwd=ext.clone)
    out = ext.dispatcher().dispatch_one(ext.it.id)
    assert out.result == D.REFUSED and "not in place" in out.detail and not D.worktree_dir(ext.it.id).exists()
    assert env.calls() == []


# ---------- dev-review round 2 ----------

def test_public_repo_needs_a_prior_alex_approval_note_before_dispatch():
    # Red if: the public repo relies only on the prompt "no push by default", dispatched without Alex's record
    pub = next(r for r in REAL if r.public)
    priv = next(r for r in REAL if not r.public)
    it = types.SimpleNamespace(id="bl-x", log=[{"text": "filed"}])
    assert "Alex 同意推" in EX.approval_problem(it, pub) and EX.approval_problem(it, priv) == ""
    it.log.append({"text": "Alex 同意推:only one README line"})
    assert EX.approval_problem(it, pub) == ""


def test_dispatch_refuses_public_item_without_approval_and_remote_mismatch(ext, env, tmp_path):
    # Red if: the main clone's origin changed (or registry wrong) and it still fetches / sets up / opens a session
    sh("config", "--unset", "url." + str(ext.origin) + ".insteadOf", cwd=ext.clone)
    sh("remote", "set-url", "origin", "git@github.com:someone/else.git", cwd=ext.clone)
    out = ext.dispatcher().dispatch_one(ext.it.id)
    assert out.result == D.REFUSED and "origin" in out.detail and env.calls() == []


def test_inflight_recency_reads_reflog_time_not_commit_time(tmp_path):
    # Red if: "HEAD just moved" is judged by commit time → a worktree with a fresh checkout / pull of an old commit reads as not in flight
    spec = next(r for r in REAL if r.id == "model_accounts")
    wt = tmp_path / "wt-accounts-dev-1"
    wt.mkdir()
    seen = []

    def git(root, *a):
        seen.append(a)
        if a[:2] == ("worktree", "list"):
            return 0, f"worktree {tmp_path / 'main'}\nworktree {wt}"
        if a[0] == "reflog":
            return 0, "HEAD@{%d}" % int(__import__("time").time())
        if a[0] == "log":
            return 0, "1"                                          # commit time is very old
        return 0, "" if a[0] == "status" else "0"
    assert "wt-accounts-dev-1" in EX.inflight_problem(spec, tmp_path, git)


def test_load_wraps_structural_errors(tmp_path):
    # Red if: `repo = [1]` raises AttributeError / TypeError and the dispatcher treats it as a crash instead of "broken registry"
    (tmp_path / "extrepos.toml").write_text("repo = [1]\n")
    with pytest.raises(EX.ExtRepoError):
        EX.load(tmp_path)


def test_wt_owner_root_reads_the_worktrees_own_git_file(ext, env):
    # Red if: an item switched back to Gideon / a rebasing worktree bypasses the owner-repo check; cleanup picks the repo by expert → remove against the wrong repo
    d = ext.dispatcher()
    wt, problem, _ = d.prepare_worktree(ext.it.id)
    assert problem == "" and d._wt_owner_root(wt) == ext.clone.resolve()
    assert d._wt_repo_problem(wt, ext.root) == ""                  # root has no .git dir (fake root): undecidable, don't block
    sh("init", "-q", cwd=ext.root)
    assert "is a worktree of repo" in d._wt_repo_problem(wt, ext.root)     # real root: worktree belongs to another repo → block (also after reassigning to Gideon)
    assert d.cleanup(ext.it.id) == "" and not wt.exists()          # cleaned via the worktree's main repo, not the current expert


def test_ext_setup_also_runs_for_a_reused_worktree(ext, env):
    # Red if: an old worktree created but never set up is reused without running setup
    d = ext.dispatcher()
    wt, _, _ = d.prepare_worktree(ext.it.id)
    spec = EX.for_item(ext.it)
    assert d._ext_ready(spec, wt, False) == "" and ext.setups == [wt]
    ext.dispatcher().cleanup(ext.it.id)


def test_next_item_skips_external_items_when_claude_is_gone(ext, env, monkeypatch):
    # Red if: external items only go to Claude; with Claude disabled they sit at the head of the queue and block items other engines could do
    d = ext.dispatcher()
    assert d.next_item() is not None and d.next_item().id == ext.it.id
    monkeypatch.setattr(D.DE, "claude_gone", lambda *a, **k: True)
    nxt = d.next_item()
    assert nxt is None or nxt.id != ext.it.id


def test_dispatch_one_refuses_a_public_item_until_alex_approval_is_logged(ext, env):
    # Red if: dispatch_one skips approval_problem → a public item starts a session without approval
    it = env.bl.add("change one line in harness", kind="feature", expert="gideon-oss-dev", auto=True)
    out = ext.dispatcher().dispatch_one(it.id)
    assert out.result == D.REFUSED and "Alex 同意推" in out.detail and env.calls() == []
