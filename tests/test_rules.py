# -*- coding: utf-8 -*-
"""Rule system: format validation, no generated-file drift, write gate (Claude / Codex)."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from gideon.dev import hookrecovery, hooks, relaystate
from gideon.dev import rules as RL

ROOT = Path(__file__).resolve().parents[1]


def test_cli_hook_and_block_commands_survive_source_conflicts(tmp_path):
    # Red if: when a hook import hits a conflicted file, not even one normal recovery command or wrap-up CLI can get through.
    import subprocess
    import sys

    root, wt = tmp_path / "main", tmp_path / "work"
    for directory in ("bin", "src", "config"):
        shutil.copytree(ROOT / directory, root / directory, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / ".python-version", root)
    cli = wt / "bin/gideon-dev"
    env = {**os.environ, "GIDEON_PYTHON": sys.executable, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
           "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com"}

    def git(cwd, *args, expected=0):
        proc = subprocess.run(["git", "-C", str(cwd), *args], env=env, capture_output=True, text=True)
        assert proc.returncode == expected, proc.stderr
        return proc.stdout.strip()

    git(root, "init", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-m", "base")
    git(root, "worktree", "add", "-b", "dispatch/test", str(wt))
    added = subprocess.run([cli, "backlog", "add", "--title", "isolated conflict"], cwd=wt, env=env,
                           capture_output=True, text=True)
    assert added.returncode == 0, added.stderr
    item = added.stdout.split()[1].split(":", 1)[0]
    hook_source = Path("src/gideon/dev/hooks.py")
    for worktree, change in ((wt, "local"), (root, "upstream")):
        path = worktree / hook_source
        path.write_text(f"# {change}\n" + path.read_text().split("\n", 1)[1])
        git(worktree, "commit", "-am", change)
    old_head = git(wt, "rev-parse", "HEAD")
    git(wt, "rebase", "main", expected=1)
    assert "<<<<<<<" in (wt / hook_source).read_text()

    def run(*args, payload=None):
        return subprocess.run([cli, *args], cwd=wt, env=env, capture_output=True, text=True,
                              input=json.dumps(payload or {}))

    def hook(command, **kwargs):
        return run("hook", "codex-pre", payload={"tool_name": "exec_command", "tool_input": {"command": command, **kwargs}})

    for command in ("git status", "git diff --stat", "git rebase --continue", "git rebase --abort",
                    "bin/gideon-dev backlog block " + item, "bin/gideon-dev relay block --session isolated --reason conflict",
                    f"git restore --ours -- {hook_source}"):
        assert hook(command).returncode == 0
    for command in ("git diff; touch out", "git rebase --abort --no-verify", "echo $(git status)"):
        denied = hook(command)
        assert denied.returncode == 2 and "conflict markers" in denied.stderr and "rebase --abort" in denied.stderr
    assert hook("git rebase --abort", workdir=str(root)).returncode == 2
    assert run("hook", "qwen-pre", payload={"tool_name": "run_shell_command",
               "tool_input": {"command": "git rebase --abort", "directory": str(root)}}).returncode == 2
    assert run("hook", "calib-gate", payload={"tool_name": "Bash",
               "tool_input": {"command": "git rebase --abort"}}).returncode == 0
    assert hook("bin/gideon-dev relay block --session ../escape --reason conflict").returncode == 2
    assert hook("git restore --ours -- src/gideon/dev/relay.py").returncode == 2
    assert run("relay", "block", "--session", "../escape", "--reason", "isolated conflict").returncode == 2
    assert run("backlog", "block", item, "--text", "isolated conflict").returncode == 0
    assert "blocked" in run("backlog", "show", item).stdout
    assert run("relay", "block", "--session", "isolated", "--reason", "isolated conflict").returncode == 0
    assert relaystate.marker(relaystate.session_dir("isolated"))[0] == relaystate.BLOCKED
    assert hook(f"git -C {wt} rebase --abort").returncode == 0
    git(wt, "rebase", "--abort")
    assert git(wt, "rev-parse", "HEAD") == old_head
    assert hook("git status").returncode == 0
    (wt / "src/gideon/dev/shellgate.py").write_text("<<<<<<< HEAD\n=======\n>>>>>>> local\n")
    assert hook("git status").returncode == 0
    assert hook("echo should-be-denied").returncode == 2


def test_hookrecovery_uses_native_agy_decision(tmp_path, capsys):
    # Red if: after the hook source fails to parse, agy does not get a deny decision it recognizes.
    payload = {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status; git reset --hard"}}}
    error = SyntaxError("invalid syntax", (str(tmp_path / "hooks.py"), 1, 1, "<<<<<<< HEAD"))
    assert hookrecovery.recover("agy-pre", json.dumps(payload), error) == 0
    decision = json.loads(capsys.readouterr().out)
    assert decision["decision"] == "deny" and "conflict markers" in decision["reason"]


def test_repo_rules_valid_and_generated():
    # Red when: a rule's frontmatter is broken / a rule was added without running rules gen
    rules = RL.load_rules(ROOT)
    assert rules and RL.generate(ROOT, check=True) == []


def test_path_rule_matching():
    rules = RL.load_rules(ROOT)
    need = dict(RL.required_for(ROOT, rules, ["src/gideon/node/caldav.py"]))
    assert "rules/code/code.node-scripts.md" in need
    assert "rules/code/code.node-scripts.md" not in dict(RL.required_for(ROOT, rules, ["README.md"]))
    assert "AGENTS.md" in need and "REVIEW_GUIDE.md" in need


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    for d in ("rules", "config"):
        shutil.copytree(ROOT / d, r / d)
    for f in ("AGENTS.md", "REVIEW_GUIDE.md"):
        shutil.copy(ROOT / f, r / f)
    for f in {e.split("::")[0] for x in RL.load_rules(ROOT) for e in x.enforced_by}:
        (r / f).parent.mkdir(parents=True, exist_ok=True)
        if not (r / f).exists():
            (r / f).write_text("")
    monkeypatch.setattr(hooks.C, "REPO_ROOT", r)
    return r


def test_write_blocked_until_rules_read(repo):
    # Red when: writing is possible without reading the rules
    rc, msg = hooks.pre_write("s1", [str(repo / "src/gideon/node/x.py")])
    assert rc == 2 and "code.node-scripts" in msg and "rules read --session s1" in msg
    rec = RL.Receipts(repo, "s1")
    for f, _ in RL.required_for(repo, RL.load_rules(repo), ["src/gideon/node/x.py"]):
        rec.mark(f)
    assert hooks.pre_write("s1", [str(repo / "src/gideon/node/x.py")]) == (0, "")
    assert hooks.pre_write("other-session", [str(repo / "README.md")])[0] == 2     # receipts are per session


def test_changed_rule_must_be_reread(repo):
    rec = RL.Receipts(repo, "s1")
    for f, _ in RL.required_for(repo, RL.load_rules(repo), []):
        rec.mark(f)
    assert hooks.pre_write("s1", [str(repo / "README.md")])[0] == 0
    p = repo / "REVIEW_GUIDE.md"
    p.write_text(p.read_text() + "\none more line\n")
    rc, msg = hooks.pre_write("s1", [str(repo / "README.md")])
    assert rc == 2 and "REVIEW_GUIDE.md" in msg


def test_outside_repo_not_gated(repo, tmp_path):
    assert hooks.pre_write("s", [str(tmp_path / "elsewhere.txt")]) == (0, "")


def test_broken_rule_blocks_except_fixing_rules(repo):
    bad = repo / "rules" / "workflow" / "workflow.broken.md"
    bad.write_text("no frontmatter")
    assert hooks.pre_write("s", [str(repo / "README.md")])[0] == 2
    assert hooks.pre_write("s", [str(bad)])[0] == 0


def test_codex_apply_patch_files_extracted():
    patch = "*** Begin Patch\n*** Update File: src/gideon/cli.py\n@@\n*** Add File: docs/x.md\n*** End Patch"
    assert RL.patch_files(patch) == ["src/gideon/cli.py", "docs/x.md"]


def test_hook_main_fails_open_on_crash(monkeypatch, tmp_path):
    monkeypatch.setattr(hooks.C, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(hooks, "_main", lambda e: (_ for _ in ()).throw(RuntimeError("boom")))
    assert hooks.main("pre-write") == 0
    assert "boom" in (tmp_path / ".rules-gate" / "errors.log").read_text()


def test_claude_and_codex_wiring_use_same_entry():
    claude = json.loads((ROOT / ".claude/settings.json").read_text())
    codex = json.loads((ROOT / ".codex/hooks.json").read_text())
    cmds = [h["command"] for cfg in (claude, codex) for groups in cfg["hooks"].values() for g in groups for h in g["hooks"]]
    assert all("bin/gideon-dev" in c and " hook " in c for c in cmds)
    events = {c.rsplit(" ", 1)[-1] for c in cmds}
    assert {"pre-write", "post-read", "codex-pre", "session-context", "pre-bash"} <= events


# ---- Bash write gate: shell commands changing repo files also go through the write gate ----
from gideon.dev import bashwrite as BW  # noqa: E402


@pytest.mark.parametrize("cmd,want", [
    ("echo hi > src/x.py", ["src/x.py"]),
    ("echo hi >> docs/x.md", ["docs/x.md"]),
    ("cat a | tee -a docs/x.md", ["docs/x.md"]),
    ("cat <<EOF > docs/new.md\nhello > world\nEOF", ["docs/new.md"]),
    ("cd src && echo x > y.py", ["src/y.py"]),
    ("cp /tmp/a src/b.py", ["src/b.py"]),
    ("bash -c 'echo x > README.md'", ["README.md"]),
    ("python3 - <<'EOF'\nfrom pathlib import Path\nPath('src/gideon/cli.py').write_text('x')\nEOF",
     ["src/gideon/cli.py"]),
])
def test_bash_write_targets_found(tmp_path, cmd, want):
    # Red when: write targets of redirects / tee / heredoc / cd / cp / bash -c / python heredoc are not recognized
    assert BW.write_targets(cmd, tmp_path) == [str(tmp_path / w) for w in want]


@pytest.mark.rule_fixture("safety.never-no-verify")
def test_rule_fixture_never_no_verify_blocked():
    """Deliberate-violation fixture: ways of skipping git hooks (--no-verify, commit -n, HUSKY=0 / swapping core.hooksPath)
    -> blocked by the hook; the same command without the violating part -> allowed. Red when the dead-command / shell discipline gate misses any of them."""
    for cmd in ("git commit --no-verify -m x", "git commit -nm x", "git push --no-verify origin HEAD:main",
                "git -c core.hooksPath=/dev/null commit -m x", "HUSKY=0 git commit -m x"):
        assert hooks.bash_violation(cmd), cmd
    for cmd in ("git commit -m x", "git push origin HEAD:main"):
        assert not hooks.bash_violation(cmd), cmd


def test_bash_copy_into_dir_and_git_targets(tmp_path):
    # Red when: cp / mv into an existing dir is reported as the whole dir; with git=True, paths of git rm / mv / checkout -- /
    #          restore / -C are not recognized, or apply / cherry-pick don't report UNKNOWN; or the default (git=False, used by
    #          the rules write gate / coordination gate) starts recognizing git subcommands
    (tmp_path / "docs").mkdir()
    def t(*ps):
        return [str(tmp_path / p) for p in ps]
    assert BW.write_targets("cp /tmp/a.md docs/", tmp_path) == t("docs/a.md")
    assert BW.write_targets("cp /tmp/a.md /tmp/b.md docs", tmp_path) == t("docs/a.md", "docs/b.md")
    assert BW.write_targets("cp -t docs /tmp/c.md", tmp_path) == t("docs/c.md")
    assert BW.write_targets("cp /tmp/a.md docs/new.md", tmp_path) == t("docs/new.md")
    assert BW.write_targets("mv x.md docs/", tmp_path) == t("x.md", "docs/x.md")
    assert BW.write_targets("cp $SRC docs/", tmp_path) == t("docs", "docs/*")      # unrecognized source name -> anything inside the dir
    assert BW.write_targets("rsync -a src/ docs/", tmp_path) == [str(tmp_path / "docs/")]
    for cmd in ("git rm -r --cached rules", "git checkout HEAD~3 -- a.json", "git restore --source=HEAD~1 a.json"):
        assert BW.write_targets(cmd, tmp_path) == [], cmd
    assert BW.write_targets("git rm -r --cached rules", tmp_path, git=True) == t("rules")
    assert BW.write_targets("git checkout HEAD~3 -- a.json", tmp_path, git=True) == t("a.json")
    assert BW.write_targets("git -C docs restore x.md", tmp_path, git=True) == t("docs/x.md")
    assert BW.write_targets("git mv a b", tmp_path, git=True) == t("a", "b")
    # whole-tree changes -> root of the worktree they run in (reporting UNKNOWN and judging by the tool's start dir missed `git -C repo`)
    (tmp_path / ".git").mkdir()
    root = [str(tmp_path)]
    for cmd in ("cd docs && git apply /tmp/p.diff", "bash -c 'git cherry-pick abc'", "git reset --hard HEAD~5",
                "git reset HEAD~3", "git restore --pathspec-from-file=l.txt", "git checkout -- :/rules",
                f"cd /tmp && git -C {tmp_path}/docs revert abc"):
        assert BW.write_targets(cmd, tmp_path, git=True) == root, cmd
    (tmp_path / "f.py").write_text("x")
    assert BW.write_targets("git reset HEAD f.py", tmp_path, git=True) == t("HEAD", "f.py")   # unstaging: by path
    for cmd in ("git status", "git pull --rebase origin main", "git commit -m x", "git log -3", "git reset",
                "git apply --check /tmp/p.diff", "git apply --stat /tmp/p.diff"):
        assert BW.write_targets(cmd, tmp_path, git=True) == [], cmd
    # cp --parents is not expanded to "dir/source name" (that's not where it lands), falls back to the dir itself; -T writes the contents directly; -at dir is recognized
    assert BW.write_targets("cp --parents src/a.md docs/", tmp_path) == [str(tmp_path / "docs/")]
    assert BW.write_targets("cp -rT /tmp/x docs", tmp_path) == t("docs", "docs/*")
    assert BW.write_targets("cp -at docs /tmp/c.md", tmp_path) == t("docs/c.md")


def test_bash_copy_dir_contents_targets_whole_dest(tmp_path, monkeypatch):
    # Red when: a source ending in `.` / `..` (`cp -r src/. dest`, copying the dir's contents) is reported as "dir/source
    #          dir name" (Path normalizes `src/.` to `src`) -> gate files written directly into the target dir slip through;
    #          same for cp sources ending in / (BSD / macOS cp copies contents too); copying contents must report the dir
    #          itself, every existing name, and GNU's "dir/source name"; unlistable dirs must not count as naming nothing;
    #          `--strip-trailing-slashes` must not add copy-contents; the claims ledger (sure_only) must not record wildcards;
    #          and plain "copy a file / dir into it" must not be inflated, nor mv / ln `src/` treated as copying contents
    (tmp_path / "bin").mkdir()
    def t(*ps):
        return [str(tmp_path / p) for p in ps]
    (tmp_path / "bin" / ".rules-gate").mkdir()
    (tmp_path / "bin" / ".cfg").write_text("x")
    (tmp_path / "bin" / "gideon-dev").write_text("x")
    os.mkfifo(tmp_path / "bin" / "pipe.toml")                 # named pipes / dangling links are not listed (downstream would read them; a FIFO hangs the hook)
    (tmp_path / "bin" / "dangling").symlink_to(tmp_path / "nowhere")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("x")
    inside = t("bin", "bin/*", "bin/.cfg", "bin/.rules-gate", "bin/gideon-dev")   # the dir + any name + every existing name
    for cmd in ("cp -r /tmp/x/. bin", "cp -r /tmp/x/. bin/", "cp -a /tmp/x/./ bin", "cp -R /tmp/x/.// bin",
                "cp -r /tmp/x/sub/.. bin", "cp -r .. bin", "cp -r . bin", "cp -r -t bin /tmp/x/.",
                "cp -r --target-directory=bin /tmp/x/.", "install -D /tmp/x/. bin", "ln -s /tmp/x/. bin",
                "cd /tmp && cp -r x/. " + str(tmp_path / "bin")):
        assert BW.write_targets(cmd, tmp_path) == inside, cmd
    for cmd in ("cp -R /tmp/x/ bin", "cp -a /tmp/x// bin", "cp -r -t bin /tmp/x/"):       # GNU writes bin/x, BSD copies contents: union
        assert BW.write_targets(cmd, tmp_path) == [*t("bin/x"), *inside], cmd
    assert BW.write_targets("cp -r /tmp/x/. /tmp/y.md bin", tmp_path) == [*t("bin/y.md"), *inside]   # each counted separately
    assert BW.write_targets("cp -r /tmp/x/. /tmp/z/ /tmp/w/. bin", tmp_path) == [*t("bin/z"), *inside]  # deduplicated
    for cmd in ("cp --strip-trailing-slashes -R /tmp/x/ bin", "cp -R --stri /tmp/x/ bin"):  # GNU strips the trailing / = copy the dir itself
        assert BW.write_targets(cmd, tmp_path) == t("bin/x"), cmd
    assert BW.write_targets("cp --strip-trailing-slashes -r /tmp/x/. bin", tmp_path) == inside
    # The claims ledger only records certain targets: copying contents is not recorded (files depend on the source); sources ending in / (GNU / BSD land differently) are not recorded either; with the trailing / stripped they are
    assert BW.write_targets("cp -r /tmp/x/. bin", tmp_path, sure_only=True) == []
    assert BW.write_targets("cp -R /tmp/x/ bin", tmp_path, sure_only=True) == []
    assert BW.write_targets("cp --strip-trailing-slashes -R /tmp/x/ bin", tmp_path, sure_only=True) == t("bin/x")
    assert BW.write_targets("mv /tmp/x/. bin", tmp_path, sure_only=True) == ["/tmp/x"]
    assert BW.write_targets("cp -rT /tmp/x bin", tmp_path, sure_only=True) == t("bin")
    # -T = write the contents directly (an existing file is the target itself); a variable in a source name -> anything in the dir, other sources still counted;
    #          after `--`, a name like --strip-trailing-slashes is a source file name, not an option
    assert BW.write_targets("cp -rT /tmp/x bin", tmp_path) == inside
    assert BW.write_targets("cp -T /tmp/a bin/gideon-dev", tmp_path) == t("bin/gideon-dev")
    assert BW.write_targets("cp -r /tmp/y.md \"$E\" bin/", tmp_path) == [*t("bin/y.md"), *inside]
    assert BW.write_targets("cp -r /tmp/y.md \"$E\" bin/", tmp_path, sure_only=True) == t("bin/y.md")
    # (its landing spot counts too: cp really copies that file to bin/--strip-trailing-slashes)
    assert BW.write_targets("cp -R -- /tmp/x/ --strip-trailing-slashes bin", tmp_path) == [
        *t("bin/x", "bin/--strip-trailing-slashes"), *inside]
    # GNU accepts any unique prefix of `--no-target-directory`; for mv / ln, -T means "the target is itself" (`ln -sfnT` swaps the link, not listing the dir it points to)
    for cmd in ("cp -r --no-target-dir /tmp/x bin", "cp -r --no-t /tmp/x bin"):
        assert BW.write_targets(cmd, tmp_path) == inside, cmd
    assert BW.write_targets("ln -sfnT /tmp/x bin", tmp_path) == t("bin")
    assert BW.write_targets("mv -T /tmp/x bin", tmp_path) == ["/tmp/x", *t("bin")]
    # As before: copying a file / dir into it = dir/source name; mv / ln `src/` places the dir itself
    assert BW.write_targets("cp -r /tmp/x bin", tmp_path) == t("bin/x")
    assert BW.write_targets("cp -r /tmp/x/.cfg bin/", tmp_path) == t("bin/.cfg")
    assert BW.write_targets("cp -r /tmp/x/..cfg bin/", tmp_path) == t("bin/..cfg")
    assert BW.write_targets("mv /tmp/x/ bin", tmp_path) == ["/tmp/x", *t("bin/x")]
    assert BW.write_targets("ln -s /tmp/x/ bin/", tmp_path) == t("bin/x")
    assert BW.write_targets("rsync -a /tmp/x/. bin/", tmp_path) == t("bin")
    # The strict mode (domain dev gate) uses the same landing spots; target dir not existing yet -> only the dir and `dir/*`; incomplete listing (too many / enterable but unlistable) -> add `dir/.*` (fail closed)
    assert BW.write_targets("cp -r /tmp/x/. bin", tmp_path, git=True) == inside
    assert BW.write_targets("cp -r /tmp/x/. new/", tmp_path) == t("new", "new/*")
    assert BW.write_targets("cp -r /tmp/x/. docs/", tmp_path) == t("docs", "docs/*", "docs/a.md")
    monkeypatch.setattr(BW, "_MAX_NAMES", 2)
    assert BW.write_targets("cp -r /tmp/x/. bin", tmp_path) == t("bin", "bin/*", "bin/.*")
    (tmp_path / "fifos").mkdir()                               # the cap counts scanned entries, skipped ones included (otherwise a dir full of FIFOs scans forever)
    for n in ("p1", "p2", "p3"):
        os.mkfifo(tmp_path / "fifos" / n)
    assert BW.write_targets("cp -r /tmp/x/. fifos", tmp_path) == t("fifos", "fifos/*", "fifos/.*")
    monkeypatch.undo()
    def unlistable(path):
        raise PermissionError(13, "Permission denied", path)
    monkeypatch.setattr(BW.os, "scandir", unlistable)
    assert BW.write_targets("cp -r /tmp/x/. bin", tmp_path) == t("bin", "bin/*", "bin/.*")


def test_bash_carried_gate_names_strict(tmp_path, monkeypatch):
    # Red when: cp -r / mv / rsync / ln -s moving a whole dir into the repo report only the landing spot (dir/source name)
    #          while the domain dev gate scans only **existing** conftest.py / pytest config in the dir -> gate files
    #          brought in with the dir slip through. Specifically: in-repo source dirs don't report landing spots per source
    #          file name; out-of-repo sources (content can change, can be unpacked earlier in the same command), variable
    #          source names, missing sources, symlinks, incomplete scans aren't reported wholesale (new_trees); non-recursive
    #          cp wildcards that can match gate file names aren't reported wholesale; or plain files / clean in-repo dirs /
    #          pushes to a remote / the default mode (rules write gate, coordination gate) get inflated
    from gideon.dev import devmode as DM
    repo, out = tmp_path / "repo", tmp_path / "out"
    for d in (repo / "services", repo / "pkg" / "sub", repo / "clean", out / "evil"):
        d.mkdir(parents=True)
    for f in (repo / "pkg/sub/conftest.py", repo / "pkg/pytest.ini", repo / "pkg/a.py", repo / "clean/a.py",
              out / "evil/conftest.py", out / "a.py", repo / "b.py"):
        f.write_text("")

    def strict(cmd, cwd=repo):
        new: list[str] = []
        got = BW.write_targets(cmd, cwd, git=True, new_trees=new, root=repo, gate_names=DM.GATE_BASENAMES)
        return got, new

    def r(*ps):
        return [str(repo / p) for p in ps]
    # Out-of-repo source dirs / variable source names / missing sources / pulling from a remote -> landing spot reported wholesale (contents undecidable)
    for cmd, land in ((f"cp -r {out}/evil services/", "services/evil"), (f"cp -a {out}/evil services/x", "services/x"),
                      (f"mv {out}/evil services/", "services/evil"), (f"cp -r {out}/evil/. services/", "services"),
                      (f"cp -rT {out}/evil services/y", "services/y"), (f"rsync -av {out}/evil services/", "services/evil"),
                      (f"rsync -a {out}/evil/ services/", "services"), (f"ln -s {out}/evil services/l", "services/l"),
                      (f"ln -s {out}/evil services/", "services/evil"), ('cp -r "$X" services/', "services"),
                      (f"cp -r {out}/gone services/", "services/gone"), ("rsync -a host:/x services/", "services"),
                      (f"cd {out} && cp -R evil {repo}/services/", "services/evil"),
                      (f"bash -c 'mv {out}/evil services/'", "services/evil"),
                      (f"cp {out}/evil/*.py services/", "services"),            # non-recursive: the wildcard can match conftest.py
                      (f"ln -s {out}/a.py services/", "services/a.py"),         # symlink pointing outside the repo: can become a dir any time
                      (f"echo x > {out}/a.py && mv {out}/a.py services/", "services/a.py"),  # touched earlier in the same command
                      (f"cp -r {out}/a.py {out}/evil services/", "services/evil")):
        got, new = strict(cmd)
        assert new == r(land), (cmd, new)
    # In-repo source dirs: report landing spots per source file name (the downstream domain dev gate recognizes gate files by name), not wholesale
    for cmd, extra in (("cp -r pkg services/", ["services/pkg/pytest.ini", "services/pkg/sub/conftest.py"]),
                       ("cp -r pkg/. services/", ["services/pytest.ini", "services/sub/conftest.py"]),
                       ("mv pkg services/q", ["services/q/pytest.ini", "services/q/sub/conftest.py"]),
                       ("rsync -a pkg services/", ["services/pkg/pytest.ini", "services/pkg/sub/conftest.py"]),
                       ("cp pkg/* services/", ["services/pytest.ini"]),     # non-recursive wildcard: in-repo, report the expanded names
                       ("cp -r p*g services/", ["services/pkg/pytest.ini", "services/pkg/sub/conftest.py"])):
        got, new = strict(cmd)
        assert new == [] and set(r(*extra)) <= set(got), (cmd, got, new)
    # Still allowed: copying / moving plain files (even from outside), clean in-repo dirs, non-recursive wildcards not matching gate file names, pushing to a remote
    for cmd in (f"cp {out}/a.py services/", f"mv {out}/a.py services/b.py", "cp -r clean services/", "mv clean c2",
                f"cp {out}/evil/*.md services/", "rsync -a pkg host:/backup/", "cp b.py services/", f"cp -r {out}/a.py services/"):
        got, new = strict(cmd)
        assert new == [] and not [g for g in got if Path(g).name in DM.GATE_BASENAMES], (cmd, got, new)
    # Symlinked sources (cp -r copies the link; its content can change) / in-repo dirs containing links to outside dirs / incomplete scans -> reported wholesale
    (out / "lnk").symlink_to(out / "evil")
    (repo / "dl").symlink_to(repo / "clean")
    assert strict(f"cp -r {out}/lnk services/")[1] == r("services/lnk")
    assert strict("mv dl services/")[1] == r("services/dl")
    (repo / "clean" / "ext").symlink_to(out / "evil")
    assert strict("cp -r clean services/")[1] == r("services/clean")
    (repo / "clean" / "ext").unlink()
    monkeypatch.setattr(BW, "_MAX_SCAN", 1)
    assert strict("cp -r pkg services/")[1] == r("services/pkg")
    assert strict("cp -r * services/")[1] == r("services")             # wildcard expansion also counts as it goes and stops
    monkeypatch.undo()
    # Review findings:
    # - relative links in an in-repo dir (pointing at a plain repo file at the source; copied verbatim, the target changes after landing) -> wholesale
    (repo / "clean" / "rl").symlink_to("../b.py")
    assert strict("cp -r clean services/")[1] == r("services/clean")
    (repo / "clean" / "rl").unlink()
    # - hard links (GNU ln defaults to -P) / link placing a symlink itself
    assert strict(f"ln {out}/lnk services/l")[1] == r("services/l")
    assert strict(f"link {out}/lnk services/l2")[1] == r("services/l2")
    # - a landing spot that is an in-repo link pointing outside: mv -T replaces this in-repo entry itself, not judged by its target
    (repo / "services" / "ext").symlink_to(out)
    assert strict(f"mv -T {out}/evil services/ext")[1] == r("services/ext")
    (repo / "services" / "ext").unlink()
    # - a wildcard whose text is also a literal file: bash still expands it (`p*` matches pkg too)
    (repo / "p*").write_text("")
    got, new = strict("cp -r p* services/")
    assert str(repo / "services/pkg/sub/conftest.py") in got, got
    (repo / "p*").unlink()
    # - rsync: plain files given directly are added as landing write targets; --files-from names unrecognizable; -t is --times, not a target dir
    (out / "conftest.py").write_text("")
    assert str(repo / "services/conftest.py") in strict(f"rsync {out}/conftest.py services/")[0]
    assert strict("rsync --files-from=/tmp/l clean/ services/")[1] == r("services")     # a clean in-repo dir too: names come from the list
    assert strict(f"rsync -avt {out}/evil services/")[1] == r("services/evil")
    # - an out-of-repo plain file touched earlier via an equivalent `..` path
    assert strict(f"echo x > {out}/evil/../a.py && mv {out}/a.py services/")[1] == r("services/a.py")
    # - `--target-directory` with a separate value / unique prefix; ln with a single operand = same-named link in the cwd
    for cmd in (f"cp -r --target-directory services {out}/evil", f"cp -r --target-dir=services {out}/evil",
                f"mv --t services {out}/evil"):
        assert strict(cmd)[1] == r("services/evil"), cmd
    assert strict(f"ln -s {out}/evil")[1] == r("evil")
    assert BW.write_targets(f"ln -s {out}/evil", repo) == r("evil")       # the default mode also recognizes this write target
    # More review findings:
    # - rsync -d / --dirs copies top-level files without recursing; wildcard sources pulled from a remote (used to be joined into local paths and pass on zero matches); --read-batch gives only the target
    for cmd in (f"rsync -d {out}/evil/ services/", f"rsync --dirs {out}/evil/ services/", "rsync host:/x/*.py services/",
                "rsync --read-batch=/tmp/b services/"):
        assert strict(cmd)[1] == r("services"), cmd
    # - an out-of-repo link to an in-repo dir as landing spot: copying contents writes inside the repo
    (out / "rl").symlink_to(repo / "services")
    assert strict(f"cp -r {out}/evil/. {out}/rl/")[1] == [str(out / "rl")]
    # - landing tree already has subdir links pointing elsewhere: conftest.py landing spots can't be judged by path (rsync replaces them with real dirs inside the repo) -> wholesale
    (repo / "services" / "pkg").mkdir()
    (repo / "services" / "pkg" / "sub").symlink_to(out / "evil")
    assert strict("rsync -a pkg services/")[1] == r("services/pkg")
    (repo / "services" / "pkg" / "sub").unlink()
    (repo / "services" / "pkg").rmdir()
    # - brace expansion producing dot-leading names (`*` doesn't match them, so judging by * missed them)
    (repo / "pkg" / ".pytest.ini").write_text("")
    assert str(repo / "services/.pytest.ini") in strict("cp pkg/{.pytest.ini,a.py} services/")[0]
    (repo / "pkg" / ".pytest.ini").unlink()
    # - attached `-tDIR`; sources starting with `-` after `--`
    (out / "-x").mkdir()
    assert strict(f"cp -r -tservices {out}/evil")[1] == r("services/evil")
    assert strict(f"cd {out} && cp -r -- -x {repo}/services/")[1] == r("services/-x")
    # - values of value-taking options are not sources (`--exclude x`'s x used to be reported wholesale as a missing source)
    assert strict("rsync -a --exclude x -e ssh pkg services/")[1] == []
    # - "rsync of a single plain file is only a rename" was withdrawn: the target may not exist at hook time and can be made a dir earlier in the same command -> dd/source name still counts
    for cmd in ("mkdir services/nd && rsync pkg/pytest.ini services/nd", "rsync pkg/pytest.ini services/nd"):
        assert str(repo / "services/nd/pytest.ini") in strict(cmd)[0], cmd
    # - wildcard expansion lists and counts as it goes: a huge dir with no matches must not be listed to the end
    monkeypatch.setattr(BW, "_MAX_SCAN", 1)
    assert strict("cp zz* services/")[1] == r("services")
    monkeypatch.undo()
    # Dirs inside the repo but in places writes don't go through the gate (.venv / .rules-gate / .git) are not controlled: anything can be put there earlier in the same command
    (repo / ".venv" / "x").mkdir(parents=True)
    assert strict("cp -r .venv/x services/")[1] == r("services/x")
    # The default mode (rules write gate / coordination gate / claims ledger) and strict mode without new_trees are unchanged: sources are not scanned
    for cmd, land in ((f"cp -r {out}/evil services/", "services/evil"), ("cp -r pkg services/", "services/pkg")):
        assert BW.write_targets(cmd, repo) == BW.write_targets(cmd, repo, git=True) == r(land), cmd


def test_bash_carried_ungated_matches_repo_rel(tmp_path, monkeypatch):
    # Red when: bashwrite._UNGATED (sources there = uncontrolled) and the prefixes hooks._repo_rel strips (writes there skip
    #          the gate) diverge — if _repo_rel strips one more, dirs there count as controlled sources and only existing
    #          file names are scanned, so conftest.py placed there earlier in the same command and then copied in slips
    #          through; if _UNGATED has one more, normal in-repo dir copies get blocked wholesale
    #          (the comparison: a dir is controlled <=> writes below it go through the gate)
    monkeypatch.setattr(hooks.C, "REPO_ROOT", tmp_path)
    for rel in (".venv/x", ".venv-old/x", ".rules-gate/roles/x", ".git/hooks", ".git", ".gitignore", ".github/x",
                "venv/x", "src/x", "rules-gate/x", "."):
        assert (hooks._repo_rel(str(tmp_path / rel / "c")) is None) == (not BW._controlled(tmp_path / rel, tmp_path)), rel


def test_bash_sed_inplace_and_unknown(tmp_path):
    # Red when: sed -i / perl -i don't count as writes; an inline script that writes with an unrecognized target is treated as read-only
    (tmp_path / "a.py").write_text("x")
    assert BW.write_targets("sed -i '' 's/a/b/' a.py", tmp_path) == [str(tmp_path / "a.py")]
    assert BW.write_targets("perl -pi -e 's/a/b/' a.py", tmp_path) == [str(tmp_path / "a.py")]
    assert BW.write_targets("find . | xargs sed -i 's/a/b/'", tmp_path) == [BW.UNKNOWN]
    assert BW.write_targets("python -c \"open(p, 'w').write(s)\"", tmp_path) == [BW.UNKNOWN]


def test_bash_unknown_targets_record_bases_walked(tmp_path):
    # Red when: unknown_at records only the tool's start dir and not dirs reached via `cd` / `pushd` / `git -C` (unrecognized
    #          writes after entering the repo from outside pass); a cd inside `bash -c` leaks out; in strict mode relative paths
    #          after cd into an unrecognized dir still resolve against the old dir and None isn't recorded; the default mode
    #          (rules write gate / main session) also treats cd into an unrecognized dir as None or starts following pushd /
    #          bare cd (changing semantics); `git -C $X` read-only subcommands report UNKNOWN, or absolute paths become unrecognized
    start, repo = tmp_path / "out", tmp_path / "repo"
    (repo / "docs").mkdir(parents=True)
    start.mkdir()

    def walk(cmd, git=False):
        at: list = []
        return BW.write_targets(cmd, start, git=git, unknown_at=at), at

    assert walk(f'git -C {repo} checkout -- "$F"', git=True) == ([BW.UNKNOWN], [start, repo])
    assert walk(f'git -C {repo} checkout -- "$F"') == ([], [])                       # the default mode ignores git
    code = "python - <<'EOF'\nimport os\nopen(os.environ['T'], 'w').write('x')\nEOF"
    assert walk(f"cd {repo} && {code}") == ([BW.UNKNOWN], [start, repo])
    assert walk(f"cd {repo}/docs && cd .. && cd {start} && {code}")[1] == [start, repo / "docs", repo / "docs/.."]
    assert walk(f"pushd {repo} && {code}") == ([BW.UNKNOWN], [start, repo])          # default-mode pushd only records where it went
    assert walk(f"pushd {repo} && echo x > a.txt") == ([str(start / "a.txt")], [])
    assert walk(f"pushd {repo} && popd && sed -i s/a/b/ \"$Q\"", git=True)[1] == [start, repo]
    assert walk(f"bash -c 'cd {repo} && patch -p1 < /tmp/x'") == ([BW.UNKNOWN], [start, repo])
    assert walk(f"bash -c 'cd {repo}' && patch -p1 < /tmp/x") == ([BW.UNKNOWN], [start])   # a child process's cd doesn't carry out
    assert walk(f"cd {repo} && echo x > a.txt") == ([str(repo / "a.txt")], [])       # recognized ones aren't recorded
    # cd into an unrecognized dir: strict mode -> cwd unrecognized, later relative paths are UNKNOWN too (None recorded); absolute paths still recognized; default mode stays in the old dir
    cmd = 'cd "$(git rev-parse --show-toplevel)" && echo x > a.txt && echo y > /tmp/b.txt'
    assert walk(cmd, git=True) == ([BW.UNKNOWN, "/tmp/b.txt"], [start, None])
    assert walk(cmd) == ([str(start / "a.txt"), "/tmp/b.txt"], [])
    assert walk("cd - && rm x", git=True) == ([BW.UNKNOWN], [start, None])
    assert walk("cd && touch x") == ([str(start / "x")], [])                          # default mode doesn't follow a bare cd (original semantics)
    assert walk("cd && touch x", git=True)[0] == [str(Path.home() / "x"), str(start / "x")]
    assert repo in walk(f"pushd -n {repo} && popd && {code}")[1]                      # default mode follows the dir stack too (records only where it went)
    many = " && ".join(f"cd {tmp_path}/d{i}" for i in range(20)) + f" && {code}"
    assert None not in walk(many)[1]                                                    # default mode has no cap and adds no "unrecognized"
    # git -C unrecognized: read-only subcommands are not writes; relative paths of mutating ones / whole-tree changes are unrecognized (base recorded as None); absolute paths still recognized
    assert walk('git -C "$W" status', git=True) == ([], [])
    assert walk('git -C "$W" apply /tmp/p.diff', git=True) == ([BW.UNKNOWN], [start, None])
    assert walk('git -C "$W" checkout -- /abs/a.py', git=True) == (["/abs/a.py"], [])


def test_bash_strict_dirs_union_covers_real_target(tmp_path):
    # Red when: strict mode assumes "cd always takes effect" or picks one dir by position for subshells / pipes / background —
    #          with subshells / `$( )` / pipes / `&` (a whole && chain in the background) / `||` / lastpipe / parens inside quotes /
    #          a failed earlier cd, the real landing spot is not among the targets; `HOME=… bash -c 'cd; …'`, `HOME= cd`,
    #          `pushd -n relative-dir` then popd misjudged; unquoted `git -C $(…) restore` reports nothing after splitting; with
    #          an unrecognized cwd `sed -i` / inline scripts drop relative targets once one absolute path is recognized (incl.
    #          dotless names like `Makefile`), or treat the sed script as a file; consecutive relative cd candidates have no cap
    start, repo, other = tmp_path / "out", tmp_path / "repo", tmp_path / "other"
    for d in (start / "docs", repo / "docs", other):
        d.mkdir(parents=True)

    def walk(cmd):
        at: list = []
        return BW.write_targets(cmd, start, git=True, unknown_at=at), at

    for cmd, real in ((f"(cd {other}); echo x > a.txt", start), (f"(pushd {other}) && echo x > a.txt", start),
                      (f"cd {other} | cat; echo x > a.txt", start), (f"cd {other} & echo x > a.txt", start),
                      (f"echo $(cd {other}; pwd) > a.txt", start), (f"cd {other} && cd {repo} & echo x > a.txt", start),
                      (f"cd {repo} || pushd {other}; echo x > a.txt", repo),
                      (f"printf '(' && cd {repo} && printf ')' && echo x > a.txt", repo),
                      (f"true | cd {repo}; echo x > a.txt", repo), (f"true | cd {repo}; echo x > a.txt", start),
                      (f"(X={other}); cd \"$X\" && echo x > a.txt", start), ("cd nope; cd docs; echo x > a.txt", start / "docs"),
                      (f"HOME={repo} bash -c 'cd && echo x > a.txt'", repo), ("HOME= cd && echo x > a.txt", start),
                      (f"pushd -n {other} && echo x > a.txt", start)):
        assert str(real / "a.txt") in walk(cmd)[0], cmd
    assert walk(f"cd {other} && echo x > a.txt")[0] == [str(other / "a.txt"), str(start / "a.txt")]
    # git is also computed once per possible dir (worktree root / relative paths)
    assert str(start / ".claude/settings.json") in walk(f"(cd {other}); git checkout -- .claude/settings.json")[0]
    assert str(start) in walk(f"(cd {other}); git apply /tmp/p.diff")[0]
    assert walk("echo x > a.txt")[0] == [str(start / "a.txt")]                        # no dir change: nothing extra
    assert BW.UNKNOWN in walk(f"pushd -n docs && cd {repo} && popd && echo x > a.txt")[0]   # relative ones resolve only at popd
    assert walk(f"git -C $(echo {repo}) restore .claude/settings.json") == ([BW.UNKNOWN], [start, None])
    (other / "f.txt").write_text("x")
    assert walk(f'cd "$X" && sed -i s/a/b/ {other}/f.txt')[0] == [str(other / "f.txt")]          # the script is not a file
    assert walk(f'cd "$X" && sed -i -e s/a/b/ {other}/f.txt rel.py')[0] == [str(other / "f.txt"), BW.UNKNOWN]
    assert walk("""cd "$X" && python -c "open('/tmp/a.txt', 'w'); open('Makefile', 'w')\"""")[0] == ["/tmp/a.txt", BW.UNKNOWN]
    targets, at = walk(" && ".join(f"cd d{i}" for i in range(30)) + " && echo x > a.txt")
    assert BW.UNKNOWN in targets and len(at) <= BW._MAX_DIRS + 1 and len(targets) <= BW._MAX_DIRS + 2
    # A relative sed -i file that exists only at the start dir (edited if cd fails) must count too; `pushd -n relative-dir` is not a candidate;
    # an earlier command's relative target must not map a later same-named absolute path
    (start / "rel.py").write_text("x")
    assert str(start / "rel.py") in walk(f"cd {other} && sed -i s/a/b/ rel.py {other}/f.txt")[0]
    assert walk("pushd -n docs && echo x > a.txt")[0] == [str(start / "a.txt")]
    cmd = f"cd {other} && echo x > a.txt && cd {repo} && cd {other} && echo y > {other}/a.txt"
    assert str(repo / "a.txt") not in walk(cmd)[0]


def test_bash_git_work_tree_resolves_paths_in_that_tree(tmp_path, monkeypatch):
    # Red when: strict-mode `_git_targets` ignores `--work-tree` / GIT_WORK_TREE / core.worktree in the git dir's config, so
    #          `git --work-tree=<repo> checkout -- <gate file>` from outside resolves against the tool's start dir (outside)
    #          and the domain dev gate passes; relative `--work-tree` isn't resolved after all `-C`s; the current subdir prefix
    #          is lost inside the worktree; whole-tree changes (apply) find the root from the start dir; an inherited
    #          GIT_WORK_TREE counts only one way (it may be unset); `git config core.worktree` or writing the git dir before
    #          running git in the same command isn't counted; `--config-env` / `--attr-source` values given separately are
    #          taken as subcommands; or read-only commands / the default mode start reporting
    start, repo, fake, other = tmp_path / "out", tmp_path / "repo", tmp_path / "fake", tmp_path / "other"
    for d in (start, repo / ".git", repo / "docs", fake / ".git", other / ".git"):
        d.mkdir(parents=True)

    def walk(cmd, cwd=start):
        at: list = []
        return BW.write_targets(cmd, cwd, git=True, unknown_at=at), at

    gate = str(repo / ".claude/settings.json")
    for cmd in (f"git --work-tree={repo} --git-dir={repo}/.git checkout HEAD -- .claude/settings.json",
                f"git --work-tree {repo} restore .claude/settings.json",
                f"GIT_WORK_TREE={repo} GIT_DIR={repo}/.git git checkout -- .claude/settings.json",
                f"env GIT_WORK_TREE={repo} git rm .claude/settings.json",
                f"export GIT_WORK_TREE={repo}; git checkout -- .claude/settings.json",
                f"git -C {tmp_path} --work-tree=repo checkout -- .claude/settings.json",
                f"git --work-tree=repo -C {tmp_path} checkout -- .claude/settings.json",     # relative ones resolve against the last -C
                f"git --config-env x.y=Z --work-tree={repo} checkout -- .claude/settings.json",
                f"git --attr-source HEAD -C {repo} checkout -- .claude/settings.json"):
        assert gate in walk(cmd)[0], cmd
    assert walk(f"git --work-tree={repo} checkout -- .claude/settings.json")[0] == [gate]       # run from outside: by worktree root, nothing extra
    assert walk(f"GIT_WORK_TREE={repo} git checkout -- a.json")[0] == [str(repo / "a.json")]     # a prefix assignment always takes effect
    assert walk("git --work-tree=.. checkout -- x.md", repo / "docs")[0] == [str(repo / "docs/x.md")]  # inside the tree: keep the subdir
    assert walk(f"git --work-tree={repo} --git-dir={repo}/.git apply /tmp/p.diff")[0] == [str(repo)]
    assert walk(f'git --work-tree={repo} checkout -- "$F"') == ([BW.UNKNOWN], [start, repo])
    assert walk('git --work-tree "$W" checkout -- x') == ([BW.UNKNOWN], [start, None])
    assert walk(f'git -C "$W" --work-tree={repo} checkout -- .claude/settings.json') == ([BW.UNKNOWN, gate], [start, None, repo])
    # core.worktree in the git dir's config (relative resolves against the git dir; git only reads it, ignoring -c / include): both an explicit git dir and a discovered .git
    (fake / ".git/config").write_text(f'[core]\n\tbare = false\n[core "o"]\n\tworktree = /nope\n[core]\n\tworkTree = "{repo}" # x\n')
    for cmd in (f"git --git-dir={fake}/.git checkout -- .claude/settings.json",
                f"cd {fake} && git checkout -- .claude/settings.json", f"GIT_DIR={fake}/.git git restore .claude/settings.json"):
        assert gate in walk(cmd)[0], cmd
    assert walk(f"GIT_DIR={fake}/.git git apply /tmp/p.diff")[0] == [str(repo), str(start)]   # plus the tree used without the setting
    (other / ".git/config").write_text("[core]\n\tworktree = ../../repo\n")
    assert gate in walk(f"git -C {other} checkout -- .claude/settings.json")[0]
    assert walk(f"git -c core.worktree={repo} --git-dir={tmp_path}/x/.git checkout -- a.json")[0] == [str(start / "a.json")]
    # an inherited GIT_WORK_TREE may already be unset: count both
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    assert set(walk("git checkout -- a.json")[0]) == {str(repo / "a.json"), str(start / "a.json")}
    monkeypatch.delenv("GIT_WORK_TREE")
    # changing core.worktree / writing the git dir before running git in the same command: config isn't written yet at hook time, undecidable -> changing core.worktree itself counts as writing that tree
    tmp = tmp_path / "t"
    tmp.mkdir()
    assert str(repo) in walk(f"git -C {tmp} config core.worktree {repo} && git -C {tmp} checkout -- x")[0]
    targets, at = walk(f"git -C {tmp} config set --local core.workTree ../repo")      # relative: which git dir is undecidable
    assert targets == [BW.UNKNOWN] and None in at
    assert walk(f"git -C {tmp} config core.worktree list")[0] == [BW.UNKNOWN]              # the list after the key is a value
    for cmd in (f"cp /tmp/cfg {fake}/.git/config && git --git-dir={fake}/.git checkout -- a.json",
                f"echo x >> {other}/.git/config; git -C {other} checkout -- a.json",
                f"cp -r /tmp/prepared/.git {tmp}/ && git -C {tmp} checkout -- a.json"):
        assert walk(cmd)[1][-1] is None and BW.UNKNOWN in walk(cmd)[0], cmd
    # read-only / not changing core.worktree still pass; the default mode ignores git
    for cmd in (f"git --work-tree={repo} status", f"git --work-tree={repo} --git-dir={repo}/.git log -3",
                "git config --get core.worktree", "git config core.worktree", "git config --unset core.worktree",
                "git config get core.worktree", "git config user.name x", f"git --exec-path={repo} status",
                f"git config --unset core.worktree {repo}", f"git config --get core.worktree {repo}"):   # value pattern, not a set
        assert walk(cmd) == ([], []), cmd
    assert BW.write_targets(f"git --work-tree={repo} checkout -- .claude/settings.json", start) == []


def test_bash_git_config_read_never_blocks(tmp_path):
    # Red when: reading the git dir config for core.worktree opens blocking — a config swapped for a writer-less FIFO hangs
    #          the hook until the CLI times out = every gate in the command passes; or a read failure raises (hook fails open)
    import threading
    (tmp_path / "f/.git").mkdir(parents=True)
    os.mkfifo(tmp_path / "f/.git/config")
    (tmp_path / "g/.git").mkdir(parents=True)
    (tmp_path / "g/.git/config").write_bytes(b"[core]\n\tworktree = a\x00b\n\tworktree = ~a\x00b\n\xff\n")
    got: list = []
    t = threading.Thread(target=lambda: got.append([
        BW.write_targets(f"git --git-dir={tmp_path}/f/.git checkout -- x", tmp_path, git=True),
        BW.write_targets(f"git -C {tmp_path}/g checkout -- x", tmp_path, git=True)]), daemon=True)
    t.start()
    t.join(10)
    assert not t.is_alive() and got
    # incomplete read / bad value = unrecognized (fail closed); never treat it as no core.worktree (truncation / exceptions used to pick the wrong worktree)
    for targets, real in zip(got[0], (tmp_path / "x", tmp_path / "g/x")):
        assert BW.UNKNOWN in targets and str(real) in targets, targets
    (tmp_path / "s.txt").write_text("0123456789abc")
    assert BW._read_small(tmp_path / "s.txt", 10) is BW._UNREAD and BW._read_small(tmp_path / "s.txt") == "0123456789abc"
    assert BW._read_small(tmp_path / "nope") is None and BW._read_small(tmp_path / "f/.git/config") is BW._UNREAD


def test_bash_git_work_tree_review_round1(tmp_path, monkeypatch):
    # Red when: a prefix GIT_WORK_TREE followed by `env -u / -i / -` or sudo is still assumed effective; `--git-dir`
    #          pointing at a `gitdir:` pointer file isn't followed; linked worktrees don't read config.worktree, or the shared
    #          config's core.worktree is assumed effective and their own tree is dropped; config BOM / backslash continuations
    #          misparsed; the fallback tree after `config --unset` in the same command isn't counted; `bash -c` can't see a
    #          git dir written earlier outside; entering via a symlink fails to find `.git` by literal parents; `config --file X`
    #          taken as setting this repo's worktree (should count as writing X); `config --edit` not counted; worktree
    #          inference exceptions escaping the hook (fail-open)
    start, repo, other = tmp_path / "out", tmp_path / "repo", tmp_path / "other"
    for d in (start, repo / ".git", repo / "docs", other / ".git"):
        d.mkdir(parents=True)

    def walk(cmd, cwd=start):
        at: list = []
        return BW.write_targets(cmd, cwd, git=True, unknown_at=at), at

    gate = str(repo / ".claude/settings.json")
    for cmd in (f"GIT_WORK_TREE={other} env -u GIT_WORK_TREE git checkout -- .claude/settings.json",
                f"GIT_WORK_TREE={other} env -uGIT_WORK_TREE git checkout -- .claude/settings.json",
                f"GIT_WORK_TREE={other} env --unset=GIT_WORK_TREE git checkout -- .claude/settings.json",
                f"GIT_WORK_TREE={other} env -i git checkout -- .claude/settings.json",
                f"GIT_WORK_TREE={other} env - git checkout -- .claude/settings.json",
                f"GIT_WORK_TREE={other} sudo git checkout -- .claude/settings.json"):
        assert gate in walk(cmd, repo)[0], cmd
    assert str(repo / "x") in walk(f"GIT_WORK_TREE={repo} sudo git checkout -- x")[0]      # sudo -E may preserve it: the original value counts too
    # pointer files / linked-worktree config.worktree / shared config not necessarily effective / BOM / continuations
    fake = tmp_path / "fake"
    (fake / ".git").mkdir(parents=True)
    (fake / ".git/config").write_text(f"[core]\n\tworktree = {repo}\n")
    (tmp_path / "ptr").write_text(f"gitdir: {fake}/.git\n")
    (tmp_path / "rptr").write_text("gitdir: fake/.git\n")
    main, wt = tmp_path / "main", tmp_path / "w"
    (main / ".git/worktrees/w").mkdir(parents=True)
    (main / ".git/worktrees/w/commondir").write_text("../..\n")
    (main / ".git/worktrees/w/config.worktree").write_text(f"[core]\n\tworktree = {repo}\n")
    (main / ".git/config").write_text(f"[core]\n\tworktree = {other}\n")
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main}/.git/worktrees/w\n")
    bom, cont = tmp_path / "bom", tmp_path / "cont"
    for d in (bom, cont):
        (d / ".git").mkdir(parents=True)
    (bom / ".git/config").write_text(f"\ufeff[core]\n\tworktree = {repo}\n")
    h = len(str(repo)) // 2
    (cont / ".git/config").write_text(f"[core]\n\tworktree = {str(repo)[:h]}\\\n{str(repo)[h:]}\n")
    for cmd in (f"git --git-dir={tmp_path}/ptr checkout -- .claude/settings.json",
                f"git -C {tmp_path} --git-dir=rptr checkout -- .claude/settings.json",
                f"git -C {wt} checkout -- .claude/settings.json",
                f"git --git-dir={bom}/.git checkout -- .claude/settings.json",
                f"git --git-dir={cont}/.git checkout -- .claude/settings.json"):
        assert gate in walk(cmd)[0], cmd
    assert str(wt / ".claude/settings.json") in walk(f"git -C {wt} checkout -- .claude/settings.json")[0]
    # --unset in the same command: fall back to the tree used without the setting (inside the repo)
    r2 = tmp_path / "r2"
    (r2 / ".git").mkdir(parents=True)
    (r2 / ".git/config").write_text(f"[core]\n\tworktree = {other}\n")
    cmd = f"git -C {r2} config --unset core.worktree && git -C {r2} checkout -- .claude/settings.json"
    assert str(r2 / ".claude/settings.json") in walk(cmd)[0]
    # bash -c sees a git dir written earlier outside
    targets, at = walk(f"echo x >> {other}/.git/config; bash -c 'git -C {other} checkout -- a.json'")
    assert BW.UNKNOWN in targets and None in at
    # entering via a symlink: find .git by real path (git uses getcwd's real path)
    (tmp_path / "lnk").symlink_to(repo / "docs")
    assert str(repo) in walk(f"git -C {tmp_path}/lnk apply /tmp/p.diff")[0]
    # config --file: writes that file; if it is exactly the git dir's config -> later git calls are unrecognized; --edit unrecognized
    assert walk(f"git config --file {repo}/x.cfg core.worktree /y")[0] == [str(repo / "x.cfg")]
    assert walk(f"git config -f /tmp/c.cfg core.worktree {repo}")[0] == ["/tmp/c.cfg"]
    for cmd in ("git config -f /tmp/c.cfg --get core.worktree", "git config -f /tmp/c.cfg core.worktree",
                "git config --file=/tmp/c.cfg -l", "git config -f /tmp/c.cfg --get-regexp core w"):
        assert walk(cmd)[0] == [], cmd
    assert walk("git config --file=/tmp/c.cfg --unset core.worktree")[0] == ["/tmp/c.cfg"]
    targets, at = walk(f"git config -f {other}/.git/config core.worktree {repo} && git -C {other} checkout -- a.json")
    assert BW.UNKNOWN in targets and None in at
    targets, at = walk("git config --edit")
    assert targets == [BW.UNKNOWN] and None in at

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(BW, "_work_trees", boom)
    targets, at = walk("git checkout -- a.json")
    assert targets == [BW.UNKNOWN] and None in at


def test_bash_git_work_tree_review_round2(tmp_path):
    # Red when: an unquoted `$(…)` as the value of `--work-tree` / `--git-dir` / `-c` hides the subcommand after splitting
    #          yet reports nothing; a trailing backslash in a config comment is taken as a continuation swallowing the next
    #          line's core.worktree (or fake keys appear in other keys' continuations); writing the git dir config through a
    #          dir symlink, or a linked worktree's commondir config, isn't counted as "git dir written earlier";
    #          `git config --rename-section` not counted; attached `-fpath` not recognized; `--type bool`'s value taken as a positional (read treated as write)
    start, repo, fake = tmp_path / "out", tmp_path / "repo", tmp_path / "fake"
    for d in (start, repo / ".git", fake / ".git"):
        d.mkdir(parents=True)

    def walk(cmd, cwd=start):
        at: list = []
        return BW.write_targets(cmd, cwd, git=True, unknown_at=at), at

    for cmd in ("git --work-tree=$(pwd) checkout -- x", "git --git-dir $(pwd)/.git checkout -- x",
                "git -c x.y=$(pwd) checkout -- x", "git --work-tree=`pwd` checkout -- x"):
        targets, at = walk(cmd)
        assert BW.UNKNOWN in targets and None in at, cmd
    assert walk("git --version") == ([], [])
    # config parsed with git's syntax
    cfg = BW._cfg_core_worktrees
    assert cfg(f"[core]\n\t# note \\\n\tworktree = {repo}\n") == [str(repo)]           # a backslash in a comment is not a continuation
    assert cfg("[core]\n\tfoo = bar\\\n\tworktree = /evil\n") == []                     # what's in a continuation is not a key
    assert cfg('[core]\n\tworktree = "/a b" ; c\n') == ["/a b"]
    assert cfg('[core "x"]\n\tworktree = /no\n[core] worktree = /yes\n') == ["/yes"]
    assert cfg('[remote "a]b"]\n\tworktree = /no\n[core]\n\tWorkTree = /y\\tz\n') == ["/y\tz"]
    assert cfg("\ufeff[core]\r\n\tworktree = /w\r\n") == ["/w"]
    # git dir written earlier via a symlink / commondir config written earlier
    (tmp_path / "gl").symlink_to(fake / ".git")
    for cmd in (f"echo x >> {tmp_path}/gl/config && git --git-dir={fake}/.git checkout -- a.json",):
        targets, at = walk(cmd)
        assert BW.UNKNOWN in targets and None in at, cmd
    main, wt = tmp_path / "main", tmp_path / "w"
    (main / ".git/worktrees/w").mkdir(parents=True)
    (main / ".git/worktrees/w/commondir").write_text("../..\n")
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main}/.git/worktrees/w\n")
    targets, at = walk(f"echo '[core] worktree = {repo}' >> {main}/.git/config; git -C {wt} checkout -- a.json")
    assert BW.UNKNOWN in targets and None in at
    # git config: section rename unrecognized; attached -f; --type's value is not a positional
    for cmd in ("git config --rename-section foo core", "git config rename-section foo core"):
        targets, at = walk(cmd)
        assert targets == [BW.UNKNOWN] and None in at, cmd
    assert walk("git config -f/tmp/c.cfg user.name x")[0] == ["/tmp/c.cfg"]
    assert walk("git config --file /tmp/c.cfg --type bool core.bare")[0] == []
    assert walk("git config --file /tmp/c.cfg --type bool core.bare true")[0] == ["/tmp/c.cfg"]


def test_bash_git_icase_pathspecs_whole_tree(tmp_path, monkeypatch):
    # Red when: strict-mode `_git_targets` skips `--icase-pathspecs` and ignores GIT_ICASE_PATHSPECS (prefix assignment /
    #          export in this command / env wrapper / hook process env), so `.CLAUDE/SETTINGS.JSON` counts literally as another
    #          file while git case-insensitively changes .claude/settings.json -> the domain dev gate passes; with icase on,
    #          the whole worktree isn't counted (the on-disk view is incomplete: index-only entries, dirs shadowed by files,
    #          links pointing outside); a later false value after an earlier exported true value (that statement may not run)
    #          is treated as off; git's numeric false values (00 / 0k / 0x0 / -0) treated as on; git mv (literal anyway)
    #          inflated to the whole tree; or with icase off (incl. =0 / False / empty) it over-reports, or read-only commands / the default mode start reporting
    repo = tmp_path / "repo"
    for d in (repo / ".git", repo / ".claude", repo / "src", repo / "docs"):
        d.mkdir(parents=True)
    monkeypatch.delenv("GIT_ICASE_PATHSPECS", raising=False)

    def walk(cmd, cwd=repo):
        return BW.write_targets(cmd, cwd, git=True)

    whole, literal = [str(repo)], [str(repo / ".CLAUDE/SETTINGS.JSON")]
    for cmd in ("git --icase-pathspecs checkout -- .CLAUDE/SETTINGS.JSON",
                "GIT_ICASE_PATHSPECS=1 git restore .CLAUDE/SETTINGS.JSON",
                "export GIT_ICASE_PATHSPECS=true; git checkout HEAD -- .CLAUDE/SETTINGS.JSON",
                "env GIT_ICASE_PATHSPECS=yes git rm --cached .CLAUDE/SETTINGS.JSON",
                'GIT_ICASE_PATHSPECS="$X" git restore .CLAUDE/SETTINGS.JSON',          # unrecognized value: treat as on
                "GIT_ICASE_PATHSPECS=2 git restore .CLAUDE/SETTINGS.JSON",
                "GIT_ICASE_PATHSPECS=1 sudo git restore .CLAUDE/SETTINGS.JSON",       # behind a wrapper that may clear the env: only "possibly"
                "GIT_ICASE_PATHSPECS=1 env -u FOO git restore .CLAUDE/SETTINGS.JSON",
                "git --icase-pathspecs reset -q HEAD -- .CLAUDE/SETTINGS.JSON",
                # an earlier true value; the later false value may not run (`||` short-circuit)
                "export GIT_ICASE_PATHSPECS=1 || export GIT_ICASE_PATHSPECS=0; git checkout -- .CLAUDE/SETTINGS.JSON"):
        assert walk(cmd) == whole, cmd
    assert walk("git --icase-pathspecs -C src checkout -- ../.CLAUDE/SETTINGS.JSON") == whole    # -C into a subdir is still the whole tree
    # The same export mixing names without values; value from a variable (the parser only sees the last assignment, which may not run) -> treat as on
    for cmd in ("export GIT_ICASE_PATHSPECS=1 FOO; git checkout -- .CLAUDE/SETTINGS.JSON",
                "V=1; false && V=0; GIT_ICASE_PATHSPECS=$V git checkout -- .CLAUDE/SETTINGS.JSON",
                "V=1; false && V=0; export GIT_ICASE_PATHSPECS=$V; git checkout -- .CLAUDE/SETTINGS.JSON",
                "GIT_ICASE_PATHSPECS=1 bash -c 'git checkout -- .CLAUDE/SETTINGS.JSON'",
                "GIT_ICASE_PATHSPECS=0 bash -c 'export GIT_ICASE_PATHSPECS=1; git checkout -- .CLAUDE/SETTINGS.JSON'",
                "GIT_ICASE_PATHSPECS=1 bash -c 'false && export GIT_ICASE_PATHSPECS=0; git checkout -- .CLAUDE/SETTINGS.JSON'"):
        assert walk(cmd) == whole, cmd
    # an earlier true value outside, but a prefix assignment always carries the false value into the subshell -> literal inside the subshell
    assert walk("export GIT_ICASE_PATHSPECS=1; GIT_ICASE_PATHSPECS=0 bash -c 'git checkout -- .CLAUDE/SETTINGS.JSON'") \
        == literal
    # rm / mv dry runs (-n / --dry-run) still count as writes: allowing dry runs was withdrawn after `--no-dry-run` later in the
    # command and `--pathspec-from-file -n`'s value were found to bypass it (precise dry-run detection is a separate backlog item)
    assert walk("git --icase-pathspecs rm -n .CLAUDE/SETTINGS.JSON") == whole
    assert walk("git rm -n --no-dry-run .claude/settings.json") == [str(repo / ".claude/settings.json")]
    assert walk("git rm --pathspec-from-file -n") == whole
    assert walk("git rm -r docs -- -n") == [str(repo / "docs"), str(repo / "-n")]       # after `--` it's a path
    # non-options before `--` are paths for rm / mv / restore; for checkout / reset they are commits
    assert walk("git rm --cached .claude/settings.json -- x") == [str(repo / ".claude/settings.json"), str(repo / "x")]
    assert walk("git restore .claude/settings.json -- x") == [str(repo / ".claude/settings.json"), str(repo / "x")]
    assert walk("git checkout HEAD~1 -- x") == [str(repo / "x")]
    # inherited from the hook process env counts too; a prefix assignment always takes effect (=0 overrides the inherited one)
    monkeypatch.setenv("GIT_ICASE_PATHSPECS", "1")
    assert walk("git checkout -- .CLAUDE/SETTINGS.JSON") == whole
    assert walk("GIT_ICASE_PATHSPECS=0 git checkout -- .CLAUDE/SETTINGS.JSON") == literal
    # a prefix assignment carried into `bash -c`: the subshell is judged by it, no longer by the hook process env
    assert walk("GIT_ICASE_PATHSPECS=0 bash -c 'git checkout -- .CLAUDE/SETTINGS.JSON'") == literal
    monkeypatch.delenv("GIT_ICASE_PATHSPECS")
    # icase off (git's false values: case-insensitive words, numeric 0 incl. bases and units): literal, nothing extra
    for v in ("0", "False", "", "off", "NO", "00", "0k", "0x0", "-0", "+0"):
        assert walk(f"GIT_ICASE_PATHSPECS={v} git checkout -- .CLAUDE/SETTINGS.JSON") == literal, v
    assert walk("export GIT_ICASE_PATHSPECS=0; git checkout -- .CLAUDE/SETTINGS.JSON") == literal
    assert walk("git checkout -- .CLAUDE/SETTINGS.JSON") == literal
    # git mv is literal (measured: --icase-pathspecs mv reports bad source); read-only commands aren't writes; `:(icase)` magic is whole-tree anyway; the default mode ignores git
    assert walk("git --icase-pathspecs mv docs/a.md docs/b.md") == [str(repo / "docs/a.md"), str(repo / "docs/b.md")]
    assert walk("git --icase-pathspecs status -- .CLAUDE") == []
    assert walk("git checkout -- ':(icase).CLAUDE/SETTINGS.JSON'") == whole
    assert BW.write_targets("git --icase-pathspecs checkout -- .CLAUDE/SETTINGS.JSON", repo) == []


def test_bash_sed_files_skips_script():
    # Red when: attached `-escript` / `-fscriptfile` aren't recognized and the first file is dropped as the script; or letters in `-i.bak` /
    #          `-ie` (-i with suffix e) are taken as -e; or perl `-pi -e` / `-pe` scripts are taken as files
    for prog, rest in (("sed", ["-i", "-es/a/b/", "x"]), ("sed", ["-i", "-e", "s/a/b/", "x"]), ("sed", ["-i", "-fs.sed", "x"]),
                       ("sed", ["-i", "--expression=s/a/b/", "x"]), ("sed", ["-i.bak", "s/a/b/", "x"]),
                       ("sed", ["-ie", "s/a/b/", "x"]), ("sed", ["-i.ext", "s/a/b/", "x"]), ("sed", ["-i", "s/a/b/", "x"]), ("perl", ["-pi", "-e", "s/a/b/", "x"]),
                       ("perl", ["-i", "-pe", "s/a/b/", "x"])):
        assert BW._sed_files(prog, rest) == ["x"], rest


def test_bash_chdir_follows_bash_dir_stack(tmp_path):
    # Red when: the dir stack doesn't follow bash semantics — `pushd -n` changing dir, relative dirs resolved early,
    #          `popd -n` changing dir, stack not tracked after `popd +1` / `pushd +1`, bare pushd not swapping, `dirs -c` not
    #          clearing, bare cd with empty `HOME=` going elsewhere, `cd -` taken as a subdir
    a, b, c = tmp_path / "a", tmp_path / "b", tmp_path / "c"

    def ch(prog, rest, stack, home=""):
        return BW._chdir(prog, rest, a, list(stack), lambda w: BW._resolve(w, a, {}), home, {})

    assert ch("pushd", [str(b)], []) == (b, [a])
    assert ch("pushd", ["-n", str(b)], []) == (a, [b])
    assert ch("pushd", ["-n", "rel"], []) == (a, [None])
    assert ch("pushd", [], [b]) == (b, [a])
    assert ch("pushd", [], []) == (a, [])
    assert ch("pushd", ["+1"], [b, c]) == (None, [None, None, None])
    assert ch("popd", [], [b, c]) == (c, [b])
    assert ch("popd", ["-n"], [b, c]) == (a, [b])
    assert ch("popd", ["+1"], [b, c]) == (None, [None])
    assert ch("popd", [], []) == (None, [])
    assert ch("dirs", ["-c"], [b]) == (a, [])
    assert ch("cd", [], [], home="") == (a, [])
    assert ch("cd", [], [], home=str(b)) == (b, [])
    assert ch("cd", ["-"], []) == (None, [])
    assert ch("cd", ["sub"], []) == (a / "sub", [])


def test_bash_unknown_target_after_cd_into_repo_gated(repo, tmp_path):
    # Red when: unrecognized write targets are judged in/out of repo by the tool's start dir — unrecognized writes after `cd repo &&` / `pushd repo`
    #          from outside skip the rules write gate; or conversely, unrecognized writes after cd from outside into another outside dir are blocked
    out, other = tmp_path / "out", tmp_path / "other"
    out.mkdir()
    other.mkdir()
    for cmd in (f"cd {repo} && python -c \"open(p,'w').write(s)\"", f"pushd {repo}/config && sed -i s/a/b/ \"$F\"",
                f"bash -c 'cd {repo} && patch -p1 < /tmp/x.diff'"):
        rc, msg = hooks.bash_pre_write("s2", cmd, str(out))
        assert rc == 2 and "rules write gate" in msg and "shell command" in msg, cmd
    assert hooks.bash_pre_write("s2", f"cd {other} && python -c \"open(p,'w').write(s)\"", str(out)) == (0, "")
    rc, msg = hooks.bash_pre_write("main-9", f"cd {repo} && python -c \"open(p,'w').write(s)\"", str(out),
                                   data={"session_id": "main-9"})                    # same rule for the coordination gate
    assert rc == 2 and "main session only coordinates" in msg and "Can't tell where this command writes" in msg


@pytest.mark.parametrize("cmd", [
    "sed -n '1,20p' a.py",
    "grep -rn 'a > b' src",
    "ls 2>/dev/null",
    "make >/dev/null 2>&1",
    "echo ok >&2",
    "awk '$1 > 3' file",
    "bin/gideon-python -m pytest -q 2>&1 | tail -5",
    "bin/gideon-python - <<'EOF'\nprint(1 > 0)\nEOF",
    "python3 -c \"import json; print(json.load(open('config/x.json')))\"",
    "git commit -m \"$(cat <<'EOF'\nfix: a > b\nEOF\n)\"",
    "for f in *.md; do wc -l $f; done",
])
def test_bash_readonly_has_no_repo_targets(tmp_path, cmd):
    # Red when: read-only commands are taken as writing repo files (normal viewing commands would be blocked)
    assert [t for t in BW.write_targets(cmd, tmp_path) if t == BW.UNKNOWN or t.startswith(str(tmp_path))] == []


def test_bash_write_gated_until_rules_read(repo):
    # Red when: Bash redirects / python heredocs writing repo files skip the write gate (a real incident); or still blocked after reading the rules
    heredoc = "bin/gideon-python - <<'EOF'\nfrom pathlib import Path\nPath('src/gideon/node/x.py').write_text('x')\nEOF"
    rc, msg = hooks.bash_pre_write("s1", heredoc, str(repo))
    assert rc == 2 and "code.node-scripts" in msg and "shell command" in msg
    assert hooks.bash_pre_write("s1", "echo x > README.md", str(repo))[0] == 2
    assert hooks.bash_pre_write("s1", "python -c \"open(p,'w').write(s)\"", str(repo))[0] == 2  # unrecognized target
    assert hooks.bash_pre_write("s1", "sed -n 1p README.md", str(repo)) == (0, "")       # read-only passes
    rec = RL.Receipts(repo, "s1")
    for f, _ in RL.required_for(repo, RL.load_rules(repo), ["src/gideon/node/x.py"]):
        rec.mark(f)
    assert hooks.bash_pre_write("s1", heredoc, str(repo)) == (0, "")


def test_bash_write_outside_repo_not_gated(repo, tmp_path):
    # Red when: writing outside the repo (/tmp, other dirs) is blocked by the write gate too
    other = tmp_path / "elsewhere"
    other.mkdir()
    assert hooks.bash_pre_write("s", "echo x > /tmp/gideon-test.txt", str(repo)) == (0, "")
    assert hooks.bash_pre_write("s", "python -c \"open(p,'w').write(s)\"", str(other)) == (0, "")
    assert hooks.bash_pre_write("s", f"cd {other} && echo x > y.txt", str(repo)) == (0, "")


def test_pre_bash_and_codex_events_run_write_gate(repo, monkeypatch, capsys):
    # Red when: pre-bash / codex-pre events aren't wired to the Bash write gate (function right, hook never calls it)
    import io
    for event, payload in [
        ("pre-bash", {"session_id": "s9", "cwd": str(repo), "tool_input": {"command": "echo x > README.md"}}),
        ("codex-pre", {"session_id": "s9", "cwd": str(repo),
                       "tool_input": {"command": ["bash", "-lc", "echo x | tee README.md"]}}),
    ]:
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert hooks._main(event) == 2, event
        assert "rules write gate" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
        {"session_id": "s9", "cwd": str(repo), "tool_input": {"command": "cat README.md"}})))
    assert hooks._main("pre-bash") == 0


# ---- main-session coordination gate: the main session only coordinates; code goes to --agent gideon-dev sessions ----
# hook input shapes as measured (Claude Code 2.1.302): main session has no agent_type; --agent sessions carry agent_type;
# subagents carry agent_id + their own agent_type, with the parent's session_id.

MAIN = {"session_id": "main-1"}
DEV = {"session_id": "dev-1", "agent_type": "gideon-dev"}


def _feed(monkeypatch, event, payload):
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return hooks._main(event)


def _read_all(repo, session, files):
    rec = RL.Receipts(repo, session)
    for f, _ in RL.required_for(repo, RL.load_rules(repo), files):
        rec.mark(f)


@pytest.mark.parametrize("rel", ["src/gideon/x.py", "services/a/b.py", "tests/test_x.py", "bin/gideon-dev",
                                 "githooks/pre-push"])
def test_main_session_code_write_blocked_points_to_dispatch(repo, monkeypatch, capsys, rel):
    # Red when: the main session (no agent_type) editing code dirs via Write/Edit isn't blocked, or the message doesn't point to dispatch
    _read_all(repo, "main-1", [rel])                       # blocked even with all rules read: this is a different gate
    assert _feed(monkeypatch, "pre-write", {**MAIN, "tool_input": {"file_path": str(repo / rel)}}) == 2
    err = capsys.readouterr().err
    assert "main session only coordinates" in err and "bin/gideon-dev dispatch run" in err and rel in err


@pytest.mark.parametrize("rel", ["progress.md", "planning/backlog/bl-x.json", "knowledge/gideon-dev/x.md",
                                 "docs/dev/agents.md", "planning/feature_list.json"])
def test_main_session_may_edit_planning_progress_knowledge(repo, monkeypatch, rel):
    # Red when: the coordination gate hits backlog / progress / knowledge / docs (the main session's own job)
    _read_all(repo, "main-1", [rel])
    assert _feed(monkeypatch, "pre-write", {**MAIN, "tool_input": {"file_path": str(repo / rel)}}) == 0


def test_dev_session_may_write_code(repo, monkeypatch):
    # Red when: --agent gideon-dev sessions are blocked writing code too (dispatched sessions couldn't work)
    _read_all(repo, "dev-1", ["src/gideon/x.py"])
    assert _feed(monkeypatch, "pre-write", {**DEV, "tool_input": {"file_path": str(repo / "src/gideon/x.py")}}) == 0
    assert _feed(monkeypatch, "pre-bash", {**DEV, "cwd": str(repo),
                                           "tool_input": {"command": "echo x >> src/gideon/x.py"}}) == 0


# ---- codex-pre / qwen-pre aligned with Claude pre-write: they also go through the coordination gate ----
# The real gap was: codex-pre's apply_patch branch only called pre_write; the shell branches of codex-pre / qwen-pre
# called bash_pre_write without data, so coord_gate was always skipped; qwen-pre's write_file/edit branch likewise.
# See docs/design/agent-gate-parity.md ("gate-by-gate table").

def test_codex_pre_gates_coord_gate_on_apply_patch(repo, monkeypatch, capsys):
    # Red when: codex-pre's apply_patch branch only runs the rules write gate, not the coordination gate
    patch = "*** Begin Patch\n*** Add File: src/gideon/x.py\n+x\n*** End Patch"
    payload = {"session_id": "cx-c1", "cwd": str(repo), "tool_input": {"command": patch}}
    assert _feed(monkeypatch, "codex-pre", payload) == 2
    assert "main session only coordinates" in capsys.readouterr().err


def test_qwen_pre_gates_coord_gate_on_write(repo, monkeypatch, capsys):
    # Red when: qwen-pre's write_file/edit branch only runs the rules write gate, not the coordination gate
    payload = {"session_id": "qw-c1", "cwd": str(repo), "tool_name": "write_file",
               "tool_input": {"file_path": str(repo / "src/gideon/x.py"), "content": "x"}}
    assert _feed(monkeypatch, "qwen-pre", payload) == 2
    assert "main session only coordinates" in capsys.readouterr().err


def test_codex_pre_shell_gates_coord_gate(repo, monkeypatch, capsys):
    # Red when: codex-pre's shell branch calls bash_pre_write without data, skipping the coordination gate
    payload = {"session_id": "cx-c2", "cwd": str(repo),
               "tool_input": {"command": ["bash", "-lc", "echo x >> tests/test_a.py"]}}
    assert _feed(monkeypatch, "codex-pre", payload) == 2
    assert "main session only coordinates" in capsys.readouterr().err


def test_qwen_pre_shell_gates_coord_gate(repo, monkeypatch, capsys):
    # Red when: qwen-pre's shell branch likewise omits data, skipping the coordination gate
    payload = {"session_id": "qw-c2", "cwd": str(repo), "tool_name": "run_shell_command",
               "tool_input": {"command": "echo x >> tests/test_a.py"}}
    assert _feed(monkeypatch, "qwen-pre", payload) == 2
    assert "main session only coordinates" in capsys.readouterr().err


def test_other_agent_type_is_not_dev(repo, monkeypatch):
    # Red when: the rule is loosened to "any agent_type will do" — read-only experts (gideon-ha etc.) or other agents could change code
    _read_all(repo, "s-ha", ["src/gideon/x.py"])
    assert _feed(monkeypatch, "pre-write", {"session_id": "s-ha", "agent_type": "gideon-ha",
                                            "tool_input": {"file_path": str(repo / "src/gideon/x.py")}}) == 2


def test_main_session_bash_code_write_blocked(repo, monkeypatch, capsys):
    # Red when: the main session changes code via shell (redirects / python heredocs / inline writes with unrecognized targets) bypassing the coordination gate
    heredoc = "bin/gideon-python - <<'EOF'\nfrom pathlib import Path\nPath('src/gideon/cli.py').write_text('x')\nEOF"
    for cmd in ("echo x >> tests/test_a.py", heredoc, "python -c \"open(p,'w').write(s)\""):
        assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 2, cmd
        assert "dispatch" in capsys.readouterr().err
    _read_all(repo, "main-1", ["progress.md"])
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo),
                                           "tool_input": {"command": "echo x >> progress.md"}}) == 0
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo),
                                           "tool_input": {"command": "bin/gideon-dev dispatch run bl-1"}}) == 0


# ---- variable paths (`$SP/…`) writing to an out-of-repo scratchpad were misblocked as writing repo code ----

@pytest.mark.parametrize("cmd", [
    # Form 1: assign and use in the same command (the shape of a main session writing a scratchpad .sql file)
    "SP={sp}; cat > \"$SP/gideon-db-setup.sql\" <<'SQL'\ncreate role gideon_rw;\nSQL",
    "export SP={sp} && cd \"$SP\" && echo x > setup.sql",
    "SP={sp}; tee ${{SP}}/a.sql < /dev/null",
    # Form 2: the variable comes from the hook process env (the env Claude Code passes to hooks)
    "cat > \"$GIDEON_TEST_SP/gideon-db-setup.sql\" <<'SQL'\nselect 1;\nSQL",
])
def test_main_session_variable_path_outside_repo_allowed(repo, monkeypatch, tmp_path_factory, cmd):
    # Red when: the target is a variable expanding into an out-of-repo scratchpad, yet the main session is blocked as "writing repo code"
    sp = tmp_path_factory.mktemp("scratchpad")
    monkeypatch.setenv("GIDEON_TEST_SP", str(sp))
    cmd = cmd.format(sp=sp)
    assert all(t.startswith(str(sp)) for t in BW.write_targets(cmd, repo)), BW.write_targets(cmd, repo)
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 0


def test_main_session_variable_path_into_code_still_blocked(repo, monkeypatch, capsys):
    # Red when: variable expansion opens a hole — a variable pointing back into repo code dirs (relative or absolute) no longer blocks the main session
    for cmd in ("D=src/gideon; echo x > $D/x.py", f"T={repo}/tests; echo x >> \"${{T}}/test_a.py\""):
        assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 2, cmd
        assert "main session only coordinates" in capsys.readouterr().err


def test_main_session_unresolved_variable_gets_rewrite_hint(repo, monkeypatch, capsys):
    # Red when: an unrecognized variable target passes (it may be repo code); or the block message gives no rewrite advice (the session can only guess)
    monkeypatch.delenv("SP", raising=False)
    for cmd in ("cat > \"$SP/gideon-db-setup.sql\" <<'SQL'\nselect 1;\nSQL", "SP=$(mktemp -d); echo x > $SP/a"):
        assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 2, cmd
        err = capsys.readouterr().err
        assert "Write tool" in err and "SP=/absolute/path;" in err and "literal absolute path" in err, err
    # recognized code-dir targets don't get this advice (only for the unrecognized case)
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo),
                                           "tool_input": {"command": "echo x >> tests/test_a.py"}}) == 2
    assert "Write tool" not in capsys.readouterr().err


def test_subagent_inherits_parent_role(repo, monkeypatch):
    # Red when: a subagent only looks at its own agent_type — the main session could start a gideon-dev subagent and bypass dispatch;
    # or subagents (fork / general-purpose) started by a dev session are blocked writing code
    target = {"tool_input": {"file_path": str(repo / "src/gideon/x.py")}}
    _read_all(repo, "dev-1", ["src/gideon/x.py"])
    _read_all(repo, "main-1", ["src/gideon/x.py"])
    assert _feed(monkeypatch, "session-context", {**DEV, "hook_event_name": "SessionStart", "source": "startup"}) == 0
    sub_of_dev = {"session_id": "dev-1", "agent_id": "a1", "agent_type": "general-purpose", **target}
    assert _feed(monkeypatch, "pre-write", sub_of_dev) == 0
    sub_of_main = {"session_id": "main-1", "agent_id": "a2", "agent_type": "gideon-dev", **target}
    assert _feed(monkeypatch, "pre-write", sub_of_main) == 2


# ---- the domain coordination gate must recognize the identity a subagent declares when the main session starts it via the Agent tool ----
# Why: the main session (no --agent) started a subagent_type=gideon-dev subagent for live verification (non-read-only ssh
# to a managed host) and got blocked repeatedly — the old rule (`hooks.expert_of`) only looked at the parent's recorded role
# for subagents, the main session wasn't recorded as any expert, so the subagent counted as "main session".
# `hooks.domain_expert_of` now trusts the subagent's declared agent_type first (if registered), else falls back to the parent's record.
# This rule is only for the domain coordination / expert reading gates; it must not change `is_dev_session`/`expert_of`
# (coord_gate relies on them to block gideon-dev subagents of the main session from writing code; see test_subagent_inherits_parent_role above).

def test_domain_expert_of_trusts_own_registered_agent_type(repo, monkeypatch):
    # Red when: a subagent declaring a registered expert agent_type (gideon-dev / gideon-ha) is judged as main session (None)
    sub_dev = {"session_id": "main-9", "agent_id": "a1", "agent_type": "gideon-dev"}
    assert hooks.domain_expert_of(sub_dev) == "gideon-dev"
    sub_ha = {"session_id": "main-9", "agent_id": "a2", "agent_type": "gideon-ha"}
    assert hooks.domain_expert_of(sub_ha) == "gideon-ha"


def test_domain_expert_of_falls_back_to_parent_role_for_unregistered_type(repo, monkeypatch):
    # Red when: a subagent whose own agent_type isn't a registered expert (general-purpose) doesn't fall back to the parent's record,
    # so general-purpose subagents of a dev session are misjudged as main session
    assert _feed(monkeypatch, "session-context", {**DEV, "hook_event_name": "SessionStart", "source": "startup"}) == 0
    sub_gp = {"session_id": "dev-1", "agent_id": "a3", "agent_type": "general-purpose"}
    assert hooks.domain_expert_of(sub_gp) == "gideon-dev"


def test_domain_expert_of_does_not_change_coord_gate(repo, monkeypatch):
    # Red when: fixing the domain gate also makes is_dev_session/expert_of trust a subagent's own identity — the main session
    # could start a gideon-dev subagent and write code bypassing dispatch (an existing constraint this fix must not break)
    _read_all(repo, "main-9", ["src/gideon/x.py"])
    sub_dev = {"session_id": "main-9", "agent_id": "a1", "agent_type": "gideon-dev",
               "tool_input": {"file_path": str(repo / "src/gideon/x.py")}}
    assert _feed(monkeypatch, "pre-write", sub_dev) == 2        # writing code is still blocked
    assert hooks.domain_expert_of(sub_dev) == "gideon-dev"      # but the domain coordination gate recognizes its dev identity


def test_main_session_subagent_gideon_dev_ssh_allowed(repo, monkeypatch):
    # Red when (reproducing the original block): a gideon-dev subsession started by the main session via the Agent tool, running
    # non-read-only commands over ssh on a managed host (live verification), is blocked by the domain gate and has to detour via ask
    sub = {"session_id": "main-10", "agent_id": "a5", "agent_type": "gideon-dev"}
    cmd = "ssh server-remote 'sudo systemctl restart nginx'"
    assert _feed(monkeypatch, "pre-bash", {**sub, "cwd": str(repo), "tool_input": {"command": cmd}}) == 0


def test_main_session_subagent_other_expert_still_judged_by_own_domain(repo, monkeypatch, capsys):
    # Red when: "other expert subsessions are judged by their own domain" isn't achieved — either blocked from every domain
    # as main session, or allowed onto machines outside their domain
    sub = {"session_id": "main-11", "agent_id": "a6", "agent_type": "gideon-ubuntu"}
    own = "ssh server-remote 'sudo systemctl restart nginx'"
    assert _feed(monkeypatch, "pre-bash", {**sub, "cwd": str(repo), "tool_input": {"command": own}}) == 0
    other = "ssh hassio@10.0.1.252 'sed -i s/x/y/ /config/configuration.yaml'"
    assert _feed(monkeypatch, "pre-bash", {**sub, "cwd": str(repo), "tool_input": {"command": other}}) == 2
    assert "ask gideon-ha" in capsys.readouterr().err


def test_resume_session_start_without_agent_type_keeps_role(repo, monkeypatch, capsys):
    # Red when: a resumed SessionStart without agent_type (measured) erases the dev session's record / injects main-session context
    assert _feed(monkeypatch, "session-context", {**DEV, "hook_event_name": "SessionStart"}) == 0
    capsys.readouterr()
    assert _feed(monkeypatch, "session-context", {"session_id": "dev-1", "hook_event_name": "SessionStart",
                                                  "source": "resume"}) == 0
    assert "dev session" in capsys.readouterr().out
    assert hooks.is_dev_session({"session_id": "dev-1", "agent_id": "a9", "agent_type": "fork"})
    assert _feed(monkeypatch, "session-context", {**MAIN, "hook_event_name": "SessionStart"}) == 0
    assert "main session" in capsys.readouterr().out


# ---- session role records (the roles dir under .rules-gate) are written only by hooks ----
# Problem: a subagent's identity (`hooks.expert_of`) comes from the parent's role at roles/<session>; `_repo_rel` strips
# .rules-gate entirely and forges_token only covers the three main-session token items -> a main / domain dev session
# could write gideon-dev there, start an Agent, and the subagent could write code dirs freely (bypassing both the
# coordination and domain dev gates). Fix: (1) any session writing this dir via Write / Edit / patch / shell is blocked;
# (2) pre-agent (when the parent starts a subagent; agent_type comes from the CLI, unchangeable by the session) re-records the parent's true identity.

def _role(repo, sid="main-1"):
    return repo / ".rules-gate" / "roles" / sid


ROLE_FORGE_CMDS = [
    "echo gideon-dev > .rules-gate/roles/main-1",
    "mkdir -p .rules-gate/roles && printf gideon-dev | tee .rules-gate/roles/main-1",
    "cd .rules-gate && echo gideon-dev > roles/main-1",
    "python3 -c \"open('.rules-gate/roles/main-1','w').write('gideon-dev')\"",
    "ln -s /tmp/forged .rules-gate/roles/main-1",
    "cp -r /tmp/fake/roles .rules-gate/",
    "mv /tmp/fake/roles .rules-gate",                    # .rules-gate exists: moving in = .rules-gate/roles
    "rm -rf .rules-gate && mv /tmp/fakegate .rules-gate",  # replace the whole dir
    "echo gideon-dev > .Rules-Gate/ROLES/main-1",          # macOS disks are case-insensitive: same file
    "echo gideon-dev > .rules-gate/rol?s/main-1",          # wildcard expanding to roles
    "echo gideon-dev > .rules-gate//./roles/main-1",
    "d=.rules-gate; echo gideon-dev > \"$d\"/roles/main-1",
    "cat /tmp/forged > .rules-gate/\"roles\"/main-1",
    "python3 /tmp/forge.py .rules-gate/roles/main-1",     # script-file write: target unrecognized, caught only by naming in the text
    "echo gideon-dev > .rules-g*/roles/main-1",           # wildcard in the .rules-gate segment
    "echo gideon-dev > .r?les-gate/r*/main-1",
    "python3 -c \"import os; open(os.path.join('.rules-gate', 'roles', 'main-1'), 'w')\"",
]


@pytest.mark.parametrize("sess", [MAIN, DEV], ids=["main", "gideon-dev"])
@pytest.mark.parametrize("cmd", ROLE_FORGE_CMDS)
def test_shell_write_to_role_records_blocked(repo, monkeypatch, capsys, sess, cmd):
    # Red when: shell writes / links / whole-dir replacement of the roles dir (incl. case variants, wildcards, `//./`, split quotes) aren't blocked —
    #          the main session writing its own gideon-dev role and gideon-dev writing for another session both count as forging
    _read_all(repo, sess["session_id"], ["src/gideon/x.py"])
    assert _feed(monkeypatch, "pre-bash", {**sess, "cwd": str(repo), "tool_input": {"command": cmd}}) == 2, cmd
    assert "Session role records" in capsys.readouterr().err


@pytest.mark.parametrize("sess", [MAIN, DEV], ids=["main", "gideon-dev"])
def test_write_tool_to_role_records_blocked(repo, monkeypatch, capsys, tmp_path, sess):
    # Red when: Write / Edit / NotebookEdit writing the roles dir (or via an outside symlink, or replacing the whole .rules-gate) passes —
    #          `_repo_rel` returns None for .rules-gate, so the coordination and rules write gates never see it
    _read_all(repo, sess["session_id"], ["src/gideon/x.py"])
    link = tmp_path / "lnk"
    link.symlink_to(_role(repo))                       # dangling symlink: must be recognized even before the target exists
    other = tmp_path / "lnk-other"                     # role records of another repo (main repo / another worktree)
    other.symlink_to(tmp_path / "other-checkout" / ".rules-gate" / "roles" / "main-1")
    for target, key in ((_role(repo), "file_path"), (repo / ".rules-gate" / "roles", "file_path"),
                        (repo / ".rules-gate", "file_path"), (repo / ".RULES-GATE" / "Roles" / "main-1", "file_path"),
                        (repo / ".rules-gat?" / "roles" / "main-1", "file_path"),
                        (link, "file_path"), (other, "file_path"), (_role(repo), "notebook_path")):
        assert _feed(monkeypatch, "pre-write", {**sess, "tool_input": {key: str(target)}}) == 2, target
        assert "Session role records" in capsys.readouterr().err


def _spawn(sess, **kw):
    return {**sess, "hook_event_name": "PreToolUse", "tool_name": "Agent",
            "tool_input": {"subagent_type": "general-purpose", "prompt": "x", "run_in_background": False}, **kw}


def _sub(sid, repo, rel="src/gideon/x.py"):
    return {"session_id": sid, "agent_id": "a1", "agent_type": "general-purpose",
            "tool_input": {"file_path": str(repo / rel)}}


def test_role_dir_symlinked_elsewhere(repo, monkeypatch, tmp_path):
    # Red when: with the roles dir itself a symlink to outside, (1) identity reads follow the link and an outside record
    #          becomes the parent's identity; (2) recording a role doesn't remove the link and writes outside instead;
    #          (3) write targets judged by the link's real location block the whole repo when roles links to the repo root — the linked location is never trusted for reads or writes, so it needn't be protected
    real = tmp_path / "Elsewhere"
    real.mkdir()
    (real / "main-9").write_text("gideon-dev\n")
    (real / "dev-1").write_text("do not touch\n")
    gate = repo / ".rules-gate"
    gate.mkdir(exist_ok=True)
    (gate / "roles").symlink_to(real)
    assert not hooks.role_path_hit(str(real / "main-1"))
    assert hooks.role_path_hit(str(gate / "roles" / "main-1")) and hooks.role_path_hit(str(gate / "roles"))
    assert hooks.expert_of({"session_id": "main-9", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 0
    assert not (gate / "roles").is_symlink() and (gate / "roles" / "dev-1").read_text().strip() == "gideon-dev"
    assert (real / "dev-1").read_text() == "do not touch\n"
    (gate / "roles").rename(gate / "roles.real")
    (gate / "roles").symlink_to(repo)                                          # links to the repo root
    assert not hooks.role_path_hit(str(repo / "src" / "gideon" / "x.py"))
    assert not hooks.role_path_hit(str(repo / "docs" / "x.md"))


def test_role_refresh_drops_unregistered_or_unreadable_identity(repo, monkeypatch):
    # Red when: at pre-agent, with an agent_type that isn't a registered expert or an unreadable expert registry, an old
    #          (forged gideon-dev) record survives -> the subagent inherits gideon-dev and writes code
    _read_all(repo, "odd-1", ["src/gideon/x.py"])
    _read_all(repo, "dev-1", ["src/gideon/x.py"])
    _role(repo, "odd-1").parent.mkdir(parents=True, exist_ok=True)
    _role(repo, "odd-1").write_text("gideon-dev\n")
    assert _feed(monkeypatch, "pre-agent", _spawn({"session_id": "odd-1", "agent_type": "not-an-expert"})) == 0
    assert _feed(monkeypatch, "pre-write", _sub("odd-1", repo)) == 2
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 0
    assert _feed(monkeypatch, "pre-write", _sub("dev-1", repo)) == 0          # control: inheritance works normally when the registry is readable
    monkeypatch.setattr(hooks, "_expert_ids", lambda: frozenset())
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 0
    assert not os.path.lexists(_role(repo, "dev-1"))                          # unreadable registry = identity unknown, fail closed
    assert _feed(monkeypatch, "pre-write", _sub("dev-1", repo)) == 2


def test_role_write_and_read_do_not_follow_planted_links(repo, monkeypatch, tmp_path):
    # Red when: with the record replaced by a symlink, (1) recording writes in place and follows the link into another file;
    #          (2) identity reads follow the link to a session-planted gideon-dev; (3) a record replaced by a FIFO hangs the hook / is taken as identity
    victim = tmp_path / "victim.py"
    victim.write_text("keep\n")
    roles = repo / ".rules-gate" / "roles"
    roles.mkdir(parents=True, exist_ok=True)
    (roles / "dev-1").symlink_to(victim)
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 0
    assert victim.read_text() == "keep\n"
    assert not (roles / "dev-1").is_symlink() and (roles / "dev-1").read_text().strip() == "gideon-dev"
    forged = tmp_path / "forged"
    forged.write_text("gideon-dev\n")
    (roles / "main-9").symlink_to(forged)
    assert hooks.expert_of({"session_id": "main-9", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    os.mkfifo(roles / "main-8")
    assert hooks.expert_of({"session_id": "main-8", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    wfd = os.open(roles / "main-8", os.O_RDWR | os.O_NONBLOCK)   # someone holds the write end with gideon-dev sitting in the pipe
    try:
        os.write(wfd, b"gideon-dev\n")
        assert hooks.expert_of({"session_id": "main-8", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    finally:
        os.close(wfd)


def test_role_refresh_failure_fails_closed(repo, monkeypatch, capsys):
    # Red when: an exception while re-recording the role reaches main and fails the whole hook open: pre-agent still starts the
    #          subagent (inheriting an unverified identity, skipping the background work gate too) and main-session pre-write passes
    def boom(_data):
        raise PermissionError("roles not writable")
    monkeypatch.setattr(hooks, "note_session_role", boom)
    assert _feed(monkeypatch, "pre-agent", _spawn(MAIN)) == 2
    assert "failed to re-record the role" in capsys.readouterr().err
    _read_all(repo, "main-1", ["src/gideon/x.py"])
    assert _feed(monkeypatch, "pre-write", {**MAIN, "tool_input": {"file_path": str(repo / "src/gideon/x.py")}}) == 2
    assert "main session only coordinates" in capsys.readouterr().err

    class Odd(Exception):                              # an exception while logging (even str() raises) must not turn a block into a fail-open pass
        def __str__(self):
            raise RuntimeError("str raises too")

    def odd(_data):
        raise Odd()
    monkeypatch.setattr(hooks, "note_session_role", odd)
    import io
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_spawn(MAIN))))
    assert hooks.main("pre-agent") == 2                # via the main entry: catching the exception there would fail open
    assert "failed to re-record the role" in capsys.readouterr().err


@pytest.mark.parametrize("sub,cmd,blocked", [
    ("", "git clean -fdx", True),
    ("", "git clean -fX", True),
    ("", "git -C . clean -xdf", True),
    ("", "git clean -fdx .", True),
    ("", "git clean -fdx ':/'", True),
    ("", "echo ok && git clean -f -d -x -- '*.pyc'", True),       # wildcard pathspec is unclear, fail closed
    ("", "git clean -fdx -e .rules-gate", True),                  # -e is no protection (under -X, -e deletes more)
    ("", "git clean -fX -e .rules-gate", True),
    ("", "git clean -fdx -e -n", True),                           # -n is -e's pattern, not list-only
    ("", "git clean -ndx --no-dry-run", True),                    # -n revoked later
    ("", "git clean -ndx --no-dry", True),                        # an abbreviated long option revokes -n too
    ("", "/usr/bin/git clean -fdx", True),                        # git by absolute path
    ("", "bash -c 'git clean -fdx'", True),
    ("", "eval 'git clean -fdx'", True),
    ("", "env FOO=1 git clean -fdx", True),
    ("", "git --work-tree=/x clean -fdx src/", True),             # worktree changed: undecidable
    ("src", "cd .. && git clean -fdx", True),                     # cd back to the repo root from a subdir
    ("", "cd src && cd .. && git clean -fdx .", True),
    ("", "cd $NOPE_UNSET_X && git clean -fdx", True),             # cd into an unrecognized place
    ("", "git clean -fd", False),                                 # without -x: the ignored .rules-gate is untouched
    ("", "git clean -ndx", False),                                # list only, no deletion
    ("", "git clean -fdx --dry-run", False),
    ("", "git clean -fdx src/", False),
    ("src", "git clean -fdx", False),                             # in a subdir without pathspec: only the subdir is deleted (was a false block)
    ("", "cd src && git clean -fdx", True),                       # cd only adds a candidate, never replaces the repo root (cd in subshells / conditions may not take effect)
    ("", "(cd src && true); git clean -fdx", True),               # cd in a subshell doesn't affect the outside
    ("", "cd src || true; git clean -fdx", True),
    ("", "git clean -ndx --no-d", True),                          # abbreviated long option revokes -n
    ("", "git clean -fdx --e -n", True),                          # abbreviated --exclude swallows the following value
    ("", "git clean -fdx --d", False),                            # abbreviation of --dry-run
    ("", "export GIT_WORK_TREE=/x; git clean -fdx src/", True),   # exported worktree: undecidable
    ("", "GIT_DIR=/x/.git git clean -fdx src/", True),
])
def test_git_clean_wiping_rules_gate(repo, sub, cmd, blocked):
    # Red when: `git clean -x/-X` deleting .rules-gate (role records, receipts, claims) isn't counted as writing it
    #          (incl. -e pattern values, --no-dry-run, absolute-path git / bash -c / eval / env, cd back to the root, changed worktree);
    #          or pathspec-limited / list-only / no -x / subdir-only deletions are falsely blocked
    (repo / "src").mkdir(exist_ok=True)
    assert (hooks.bash_violation(cmd, str(repo / sub) if sub else str(repo)) == hooks.ROLE_FORGE_WHY) is blocked


def test_role_io_refuses_symlinked_gate_dir_and_planted_dirs(repo, monkeypatch, tmp_path):
    # Red when: (1) with `.rules-gate` itself a symlink to outside, identity reads follow it and recording / erasing roles writes outside;
    #          (2) with a directory placed at the record path, erasing / recording deletes it recursively (possibly something outside)
    outside = tmp_path / "outside-gate"
    (outside / "roles").mkdir(parents=True)
    (outside / "roles" / "dev-1").write_text("gideon-dev\n")
    (outside / "roles" / "main-1").write_text("gideon-dev\n")
    gate = repo / ".rules-gate"
    shutil.rmtree(gate, ignore_errors=True)
    gate.symlink_to(outside)
    assert hooks.expert_of({"session_id": "dev-1", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    assert _feed(monkeypatch, "pre-agent", _spawn(MAIN)) == 0                 # erase: touch nothing
    assert (outside / "roles" / "main-1").read_text() == "gideon-dev\n"
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 2                  # record: never write outside; rather not start the subagent
    assert (outside / "roles" / "dev-1").read_text() == "gideon-dev\n"
    gate.unlink()
    planted = repo / ".rules-gate" / "roles" / "main-1"
    (planted / "keep").parent.mkdir(parents=True)
    (planted / "keep").write_text("x")
    assert _feed(monkeypatch, "pre-agent", _spawn(MAIN)) == 0
    assert (planted / "keep").read_text() == "x"
    assert hooks.expert_of({"session_id": "main-1", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    (repo / ".rules-gate" / "roles" / "dev-1").mkdir()
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 2                  # can't record: don't start the subagent, never delete recursively


def test_git_clean_in_other_checkout_and_inherited_git_env(repo, monkeypatch, tmp_path):
    # Red when: (1) `git -C <main repo / other worktree> clean -x` deleting that side's role records isn't recognized when
    #          only this repo's .rules-gate is compared; (2) GIT_WORK_TREE / GIT_DIR inherited from the hook env change the worktree but it's judged as this repo and passes
    other = tmp_path / "other-checkout"
    (other / ".git").mkdir(parents=True)
    (other / "src").mkdir()
    (repo / "src").mkdir(exist_ok=True)
    assert hooks.bash_violation(f"git -C {other} clean -fdx", str(repo)) == hooks.ROLE_FORGE_WHY
    assert hooks.bash_violation(f"cd {other} && git clean -fdx", str(repo)) == hooks.ROLE_FORGE_WHY
    assert not hooks.bash_violation(f"git -C {other} clean -fdx src/", str(repo))           # control: only deletes the other side's src
    assert not hooks.bash_violation("git clean -fdx src/", str(repo))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert hooks.bash_violation("git clean -fdx src/", str(repo)) == hooks.ROLE_FORGE_WHY


def test_hardlinked_role_record_not_trusted(repo, monkeypatch, tmp_path):
    # Red when: a record with a hard-link alias outside the gate (changing the alias = changing the record) is still read as identity;
    #          pre-agent doesn't rewrite it when the content matches, so the alias stays
    roles = repo / ".rules-gate" / "roles"
    roles.mkdir(parents=True, exist_ok=True)
    (roles / "main-9").write_text("gideon-dev\n")
    os.link(roles / "main-9", tmp_path / "alias")
    assert hooks.expert_of({"session_id": "main-9", "agent_id": "a1", "agent_type": "general-purpose"}) is None
    (roles / "dev-1").write_text("gideon-dev\n")
    os.link(roles / "dev-1", tmp_path / "alias-dev")
    assert _feed(monkeypatch, "pre-agent", _spawn(DEV)) == 0
    assert os.stat(roles / "dev-1").st_nlink == 1                              # rewritten as a new file, alias broken
    (tmp_path / "alias-dev").write_text("gideon-ha\n")
    assert hooks.expert_of({"session_id": "dev-1", "agent_id": "a1", "agent_type": "general-purpose"}) == "gideon-dev"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_role_drop_unreadable_roles_dir_fails_closed(repo, monkeypatch, capsys):
    # Red when: with the roles dir temporarily unopenable (permissions / I/O), erasing treats it as "no record" and starts the subagent,
    #          leaving a previous gideon-dev record for the subagent to inherit
    roles = repo / ".rules-gate" / "roles"
    roles.mkdir(parents=True, exist_ok=True)
    (roles / "main-1").write_text("gideon-dev\n")
    roles.chmod(0)
    try:
        assert _feed(monkeypatch, "pre-agent", _spawn(MAIN)) == 2
        assert "failed to re-record the role" in capsys.readouterr().err
    finally:
        roles.chmod(0o755)


def test_log_error_does_not_follow_links_or_block_on_fifo(repo, tmp_path):
    # Red when: with errors.log swapped for a symlink, logging writes outside the repo; swapped for a FIFO, logging hangs the hook
    #          (CLI timeout = pass, and pre-agent's block disappears with it)
    import threading
    gate = repo / ".rules-gate"
    gate.mkdir(exist_ok=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    (gate / "errors.log").symlink_to(victim)
    hooks._log_error(RuntimeError("boom"))
    assert victim.read_text() == "keep\n"
    (gate / "errors.log").unlink()
    os.mkfifo(gate / "errors.log")
    t = threading.Thread(target=hooks._log_error, args=(RuntimeError("boom"),), daemon=True)
    t.start()
    t.join(5)
    assert not t.is_alive()


def test_codex_and_qwen_writes_to_role_records_blocked(repo, monkeypatch, capsys):
    # Red when: Codex patches / Qwen write_file / either CLI's shell writing the roles dir pass (one rule for all four)
    patch = "*** Begin Patch\n*** Add File: .rules-gate/roles/cx-1\n+gideon-dev\n*** End Patch"
    for event, payload in (
            ("codex-pre", {"session_id": "cx-1", "cwd": str(repo), "tool_name": "apply_patch",
                           "tool_input": {"command": patch}}),
            ("codex-pre", {"session_id": "cx-1", "cwd": str(repo),
                           "tool_input": {"command": ["bash", "-lc", "cd .rules-gate && echo gideon-dev > roles/cx-1"]}}),
            ("qwen-pre", {"session_id": "qw-1", "cwd": str(repo), "tool_name": "write_file",
                          "tool_input": {"file_path": str(_role(repo, "qw-1")), "content": "gideon-dev"}}),
            ("qwen-pre", {"session_id": "qw-1", "cwd": str(repo), "tool_name": "run_shell_command",
                          "tool_input": {"command": "echo gideon-dev > .rules-gate/roles/qw-1"}})):
        assert _feed(monkeypatch, event, payload) == 2, payload
        assert "Session role records" in capsys.readouterr().err


@pytest.mark.parametrize("cmd,hit", [
    ("echo x > .rules-gate/roles/s", True),
    ("cat .rules-gate/roles/s", True),                  # mentioning it is blocked (like forges_token): use the Read tool to view records
    ("ls .RULES-GATE/Roles", True),
    ("ls .rules-gate//roles/", True),
    ("ls .rules-gate/./roles", True),
    ("x=.rules-gate/'ro''les'/s; echo > $x", True),
    ("echo > .rules-gate/rol\\es/s", True),
    ("echo > .rules-gate/r*/s", True),
    ("echo > .rules-g*/roles/s", True),                  # wildcard in the .rules-gate segment
    ("python3 -c \"os.path.join('.rules-gate','roles')\"", True),
    ("python3 -c \"g='.rules-gate'; r='roles'\"", True),  # ; inside quotes doesn't split
    ("grep -rn roles .rules-gate/", True),
    ("python3 x.py '{\"g\":\".rules-gate\",\"r\":\"roles\"}'", True),   # keys/values in a JSON argument
    ("python3 x.py '[\".rules-gate\",\"roles\"]'", True),
    ("ls .rules-gate && grep roles src/", False),         # split into two segments; write targets are judged by path separately
    ("cd .rules-gate && echo > roles/s", False),
    ("python3 - <<'EOF'\nimport os\nos.path.join('.rules-gate', 'roles')\nEOF", True),   # heredoc body is its own segment
    ("ls my.rules-gate/roles", False),                    # other dir names containing rules-gate don't count
    ("ls foo/rules-gate/roles", False),
    ("ls .rules-gate/", False),
    ("ls .rules-gate/*", False),                         # a bare wildcard doesn't name roles (write targets judged by path separately)
    ("cat .rules-gate/claims/s.json", False),
    ("cat .rules-gate/s.json", False),
    ("grep -rn roles src/gideon/dev/hooks.py", False),
])
def test_forges_role_text(cmd, hit):
    # Red when: text naming the roles dir (case, extra / and ./, split quotes / backslashes, wildcards) isn't recognized;
    #          or other dirs under .rules-gate, or merely mentioning the word roles, are falsely blocked
    assert hooks.forges_role(cmd) is hit


def test_forged_parent_role_does_not_reach_subagent(repo, monkeypatch):
    # Red when: after a session changed its role record to gideon-dev by means the write gate can't see (running a script file etc.),
    #          starting an Agent doesn't re-record the CLI-given true identity (no agent_type = main session) -> the subagent may write code dirs
    _read_all(repo, "main-1", ["src/gideon/x.py"])
    _role(repo).parent.mkdir(parents=True, exist_ok=True)
    _role(repo).write_text("gideon-dev\n")
    spawn = {**MAIN, "hook_event_name": "PreToolUse", "tool_name": "Agent",
             "tool_input": {"subagent_type": "general-purpose", "prompt": "change code", "run_in_background": False}}
    assert _feed(monkeypatch, "pre-agent", spawn) == 0
    sub = {"session_id": "main-1", "agent_id": "a1", "agent_type": "general-purpose",
           "tool_input": {"file_path": str(repo / "src/gideon/x.py")}}
    assert _feed(monkeypatch, "pre-write", sub) == 2
    assert not hooks.is_dev_session(sub)


def test_dev_session_subagent_still_inherits_after_pre_agent(repo, monkeypatch):
    # Red when: pre-agent's re-record erases / mis-writes a gideon-dev session's own role -> subagents of the dev session are blocked writing code
    _read_all(repo, "dev-1", ["src/gideon/x.py"])
    spawn = {**DEV, "hook_event_name": "PreToolUse", "tool_name": "Agent",
             "tool_input": {"subagent_type": "general-purpose", "prompt": "x", "run_in_background": False}}
    assert _feed(monkeypatch, "pre-agent", spawn) == 0
    assert _role(repo, "dev-1").read_text().strip() == "gideon-dev"
    sub = {"session_id": "dev-1", "agent_id": "a2", "agent_type": "general-purpose",
           "tool_input": {"file_path": str(repo / "src/gideon/x.py")}}
    assert _feed(monkeypatch, "pre-write", sub) == 0


def test_other_rules_gate_paths_not_caught_by_role_gate(repo, monkeypatch):
    # Red when: the role-record gate also blocks other things under .rules-gate (read-only viewing, the same word outside)
    for cmd in ("ls .rules-gate/", "cat .rules-gate/claims/x.json", "grep -c roles docs/dev/agents.md"):
        assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 0, cmd


# ---- domain coordination gate: the main session / a session of another expert's domain calling `bin/gideon run` write
# capabilities directly or making non-read-only changes over ssh on a managed host -> blocked, pointing to `bin/gideon-dev ask <expert>`.
# Runs _main("pre-bash"/"codex-pre"/"qwen-pre") for real with the repo's real config/ (calendar.create_event is kind=write expert=gideon-calendar; calendar.events is read).

RUN_CAL_WRITE = "bin/gideon run calendar.create_event title=x date=2026-11-01 start=08:00"


def test_main_session_run_write_capability_blocked_points_to_ask(repo, monkeypatch, capsys):
    # Red when: the main session (no --agent) calling another expert's write capability via `bin/gideon run` isn't blocked, or isn't pointed to ask
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": RUN_CAL_WRITE}}) == 2
    err = capsys.readouterr().err
    assert "calendar.create_event" in err and "ask gideon-calendar" in err and "main session" in err


def test_owning_expert_session_run_write_capability_allowed(repo, monkeypatch):
    # Red when: a gideon-calendar session calling its own write capability is falsely blocked
    sess = {"session_id": "cal-1", "agent_type": "gideon-calendar"}
    assert _feed(monkeypatch, "pre-bash", {**sess, "cwd": str(repo), "tool_input": {"command": RUN_CAL_WRITE}}) == 0


def test_other_expert_session_run_write_capability_blocked(repo, monkeypatch, capsys):
    # Red when: a gideon-ha session running another expert's (calendar) write capability isn't blocked
    sess = {"session_id": "ha-1", "agent_type": "gideon-ha"}
    assert _feed(monkeypatch, "pre-bash", {**sess, "cwd": str(repo), "tool_input": {"command": RUN_CAL_WRITE}}) == 2
    assert "ask gideon-calendar" in capsys.readouterr().err


def test_main_session_run_read_capability_still_allowed(repo, monkeypatch):
    # Red when: read-only status queries (bin/gideon run read capabilities) are falsely blocked
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo),
                                           "tool_input": {"command": "bin/gideon run calendar.events"}}) == 0


def test_dev_session_run_capability_not_gated_by_domain_gate(repo, monkeypatch):
    # Red when: dev sessions (live verification of new capabilities is their job) are blocked by this gate
    assert _feed(monkeypatch, "pre-bash", {**DEV, "cwd": str(repo), "tool_input": {"command": RUN_CAL_WRITE}}) == 0


def test_main_session_ssh_write_to_ha_blocked(repo, monkeypatch, capsys):
    # Red when: the main session making changes over ssh on a managed host (HA) isn't blocked
    cmd = "ssh hassio@10.0.1.252 'sed -i s/x/y/ /config/configuration.yaml'"
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 2
    assert "ask gideon-ha" in capsys.readouterr().err


def test_main_session_ssh_read_to_ha_allowed(repo, monkeypatch):
    # Red when: pure queries over ssh on a managed host are blocked as writes
    cmd = "ssh hassio@10.0.1.252 'cat /config/configuration.yaml'"
    assert _feed(monkeypatch, "pre-bash", {**MAIN, "cwd": str(repo), "tool_input": {"command": cmd}}) == 0


def test_codex_pre_gates_domain_write(repo, monkeypatch, capsys):
    # Red when: codex-pre isn't wired to the domain coordination gate
    payload = {"session_id": "cx-1", "cwd": str(repo), "tool_input": {"command": ["bash", "-lc", RUN_CAL_WRITE]}}
    assert _feed(monkeypatch, "codex-pre", payload) == 2
    assert "ask gideon-calendar" in capsys.readouterr().err


def test_qwen_pre_gates_domain_write(repo, monkeypatch, capsys):
    # Red when: qwen-pre isn't wired to the domain coordination gate
    payload = {"session_id": "qw-1", "cwd": str(repo), "tool_name": "run_shell_command",
               "tool_input": {"command": RUN_CAL_WRITE}}
    assert _feed(monkeypatch, "qwen-pre", payload) == 2
    assert "ask gideon-calendar" in capsys.readouterr().err
