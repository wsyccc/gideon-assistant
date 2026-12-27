# -*- coding: utf-8 -*-
"""Domain dev gate backstop in dispatch verification (`gideon.dev.landcheck`): the net change a domain session landed on
origin/main is re-judged for ownership against the feature cards / registries as of the start. Real git throughout (temp
bare repo + clones); seed tree = paths of this repo's tracked files (feature cards, config/, generated files with real
content, the rest empty placeholders); no network, this repo's git state untouched.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from gideon import config as C
from gideon.dev import devmode as DM
from gideon.dev import features as F
from gideon.dev import gen as G
from gideon.dev import landcheck as LC

EXPERT = "gideon-ha"
#: Turn off git auto maintenance (bl-ff780f65): from git 2.54, commit / fetch / pull start `git maintenance run --auto --detach`,
#: which samples objects/17 to estimate loose objects (2 x 256 > the threshold of 100) and repacks and deletes them in the background;
#: the clone right after loses objects mid-copy (failed to copy file / unable to read tree) -> the whole module ERRORs. Depends on content hashes, not the change under test.
#: Injected via GIT_CONFIG_COUNT (beats repo config, so cloned repos get it too).
NO_AUTO_MAINT = {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.auto", "GIT_CONFIG_VALUE_0": "false",
                 "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0"}
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", **NO_AUTO_MAINT}
REAL = ("docs/features/", "config/", ".claude/agents/", ".agents/agents/", "rules/", "src/gideon/connectors/")


def sh(*a, cwd) -> str:
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


_SKIP = {".git", ".venv", "node_modules", "__pycache__", ".rules-gate", ".pytest_cache"}


def _repo_files(src: Path) -> list[str]:
    """This repo's files (relative paths): in a git checkout via ls-files (incl. uncommitted new files cards may already
    point to); the temp dir copied by `bin/gideon-dev mutate` isn't a git repo -> walk the dir (it only has tracked + non-ignored files anyway)."""
    p = subprocess.run(["git", "-C", str(src), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                       capture_output=True)
    if p.returncode == 0 and (src / ".git").exists():
        return [os.fsdecode(x) for x in p.stdout.split(b"\0") if x]
    out = []
    for cur, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in _SKIP]
        out += [Path(cur, n).relative_to(src).as_posix() for n in names]
    return out


def _blobs_in_17(n: int) -> list[bytes]:
    """n blobs whose hashes all start with 17 (git only samples objects/17 to estimate loose objects)."""
    out, i = [], 0
    while len(out) < n:
        body = f"landseed-17-{i}\n".encode()
        if hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest().startswith("17"):
            out.append(body)
        i += 1
    return out


def _plant_loose_17(work: Path) -> None:
    """Put 2 loose objects into the seed repo's objects/17 (not in any tree, tested content unaffected): pins a seed that triggers
    background auto maintenance instead of relying on content hashes — drop NO_AUTO_MAINT from GIT_ENV and this module reddens on git >= 2.54 (bl-ff780f65)."""
    for body in _blobs_in_17(2):
        subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=work, input=body, check=True,
                       capture_output=True, env={**os.environ, **GIT_ENV})
    assert len(list((work / ".git" / "objects" / "17").iterdir())) >= 2


@pytest.fixture(scope="module")
def seed(tmp_path_factory) -> Path:
    """Build a seed bare repo from this repo's tracked file paths (once); cards / registries / generated files have real content, the rest empty placeholders."""
    top = tmp_path_factory.mktemp("landseed")
    src, work = C.REPO_ROOT, top / "work"
    for rel in _repo_files(src):
        if not rel or not (src / rel).is_file() or (src / rel).is_symlink():
            continue
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes((src / rel).read_bytes() if rel.startswith(REAL) else b"")
    sh("init", "-q", "-b", "main", str(work), cwd=top)
    _plant_loose_17(work)
    sh("add", "-A", cwd=work)
    sh("commit", "-qm", "seed", cwd=work)
    sh("clone", "-q", "--bare", str(work), str(top / "seed.git"), cwd=top)
    return top / "seed.git"


class Repo:
    """origin (bare) + the session's worktree (work) + someone else's clone (other); snap = readings at start."""

    def __init__(self, seed: Path, tmp: Path):
        self.origin, self.work, self.other = tmp / "origin.git", tmp / "work", tmp / "other"
        sh("clone", "-q", "--bare", str(seed), str(self.origin), cwd=tmp)
        sh("clone", "-q", str(self.origin), str(self.work), cwd=tmp)
        sh("clone", "-q", str(self.origin), str(self.other), cwd=tmp)
        self.chk = LC.Checker()
        self.snap = self.chk.snapshot(self.work)

    def commit(self, files: dict[str, str | None], msg: str = "x", where: Path | None = None) -> None:
        w = where or self.work
        for rel, text in files.items():
            p = w / rel
            if text is None:
                p.unlink()
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text, encoding="utf-8")
        sh("add", "-A", cwd=w)
        sh("commit", "-qm", msg, cwd=w)

    def push(self, where: Path | None = None) -> None:
        w = where or self.work
        sh("pull", "-q", "--rebase", "origin", "main", cwd=w)
        sh("push", "-q", "origin", "HEAD:main", cwd=w)

    def report(self, expert: str = EXPERT) -> LC.Report:
        sh("fetch", "-q", "origin", cwd=self.work)          # verify's tree_problems fetches first
        return self.chk.check(self.work, expert, self.snap)

    def paths(self, rep: LC.Report) -> dict[str, tuple[str, ...]]:
        return {h.path: h.owners for h in rep.hits}


@pytest.fixture
def repo(seed, tmp_path) -> Repo:
    return Repo(seed, tmp_path)


def _title_line(repo: Repo, text: str, want_owner) -> str:
    """The raw `title = "…"` line of a capabilities.toml capability whose owner satisfies want_owner (the first literal match)."""
    reg = C.load(repo.work / "config", check_handlers=False)
    for c in reg.capabilities:
        line = f'title = "{c.title}"'
        if want_owner(c.expert) and text.count(line) == 1:
            return line
    raise AssertionError("no suitable entry in capabilities.toml (seed = this repo's registry, should exist; missing = broken test premise)")


def _cards(root: Path) -> list[F.Card]:
    return F.load_cards(root)


def owned_file(root: Path, want_owner) -> str:
    """A really existing code file in the seed tree whose owner satisfies want_owner (expert id -> bool) and isn't a gate file."""
    cards = _cards(root)
    for c in cards:
        if c.id in DM.GATE_CARDS or not want_owner(c.expert):
            continue
        for pat in c.paths:
            if not any(ch in pat for ch in "*?[") and pat.endswith(".py") and (root / pat).is_file():
                if DM.owners_of(pat, cards) == {c.expert} and not DM.is_gate(pat, root):
                    return pat
    raise AssertionError(f"no matching file in the seed tree ({want_owner}; seed = this repo, should exist)")


# ---------- blocked ----------

def test_script_written_gate_file_landed_is_caught(repo):
    # Red when: the backstop doesn't check the gate's own files (GATE_DIRS) / checks only files the session reported — acceptance replay: a domain session edits .claude/settings.json via a script and pushes
    script = repo.work / "x.py"
    script.write_text("open('.claude/settings.json', 'w').write('{\"disableAllHooks\": true}')\n")
    subprocess.run([sys.executable, str(script)], cwd=repo.work, check=True)
    script.unlink()
    repo.commit({"progress.md": "done\n"}, "gideon-ha: curtain scene (bl-00000001)")
    repo.push()
    rep = repo.report()
    assert repo.paths(rep) == {".claude/settings.json": (DM.GATE,)}, rep
    text = rep.problem(EXPERT)
    assert ".claude/settings.json" in text and "the gate's own files" in text and "bl-00000001" in text and "Main session" in text


def test_commit_pushed_from_another_clone_is_caught(repo):
    # Red when: the window uses the session worktree's HEAD instead of origin/main — changes committed in another clone and pushed (not in HEAD) are missed
    repo.commit({"rules/zz-sneak.md": "x\n"}, "sneak", where=repo.other)
    repo.push(repo.other)
    assert "rules/zz-sneak.md" in repo.paths(repo.report())


def test_other_experts_file_caught_even_if_window_adds_overlapping_card(repo):
    # Red when: cards are read from the end of the window (as changed by the session) — adding an overlapping card of its own to others' files / changing a card's expert passes
    rel = owned_file(repo.work, lambda e: e not in (EXPERT, DM.DEV_AGENT))
    card = ('+++\nid = "zz-mine"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            f'paths = ["{rel}"]\ndesign = ["progress.md"]\n+++\n- x\n')
    repo.commit({rel: "changed someone else's\n", "docs/features/zz-mine.md": card})
    repo.push()
    hits = repo.paths(repo.report())
    assert rel in hits and EXPERT not in hits[rel], hits
    assert hits["docs/features/zz-mine.md"] == (LC.CARD_CLAIM, rel), hits     # the card itself is blocked too (the next round's base would be it)


def _others(root: Path, n: int) -> list[tuple[F.Card, str]]:
    """One code file exclusively owned by each of n different non-gate cards (owned by different experts other than EXPERT / gideon-dev)."""
    cards, out = _cards(root), []
    for c in cards:
        if c.id in DM.GATE_CARDS or c.expert in (EXPERT, DM.DEV_AGENT, *(x.expert for x, _ in out)):
            continue
        pat = next((p for p in c.paths if not any(ch in p for ch in "*?[") and p.endswith(".py") and (root / p).is_file()
                    and DM.owners_of(p, cards) == {c.expert} and not DM.is_gate(p, root)), None)
        if pat:
            out.append((c, pat))
        if len(out) == n:
            return out
    raise AssertionError(f"can't find {n} cards of others in the seed tree (seed = this repo, should exist)")


def test_card_change_claiming_or_uncovering_others_files_is_caught_by_itself(repo):
    # Red when: only changing that file in the same window is blocked — landing an overlapping card claiming others' files /
    #          deleting others' cards first makes that card the next round's base, and changing the file then passes; or
    #          body-only changes to others' cards (ownership untouched) are blocked; or unreadable end cards pass.
    # Handing others' files to a third expert (changing the card's expert) is blocked too
    (a, fa), (b, fb), (c, _), (d, fd) = _others(repo.work, 4)
    mine = ('+++\nid = "zz-mine"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            f'paths = ["{fa}"]\ndesign = ["progress.md"]\n+++\n- x\n')
    body = (repo.work / c.path).read_text(encoding="utf-8") + "- add one sentence of body only\n"
    moved = (repo.work / d.path).read_text(encoding="utf-8").replace(f'expert = "{d.expert}"', f'expert = "{a.expert}"', 1)
    assert moved != (repo.work / d.path).read_text(encoding="utf-8")
    repo.commit({"docs/features/zz-mine.md": mine, b.path: None, c.path: body, d.path: moved})
    repo.push()
    hits = repo.paths(repo.report())
    assert set(hits) == {"docs/features/zz-mine.md", b.path, d.path}, hits
    assert hits["docs/features/zz-mine.md"] == (LC.CARD_CLAIM, fa)
    assert all(hits[x][0] == LC.CARD_CLAIM and f in hits[x] for x, f in ((b.path, fb), (d.path, fd))), hits
    repo.commit({"docs/features/zz-broken.md": "+++\nid = \n+++\n"})
    repo.push()
    assert repo.paths(repo.report()).get("docs/features/zz-broken.md") == (LC.END_CARDS_BROKEN,)


def test_replace_ref_in_shared_git_dir_does_not_hide_landed_change(repo):
    # Red when: tree reads honor refs/replace — a session swaps the end commit for the start one in the shared .git and the net diff becomes empty
    repo.commit({"rules/zz-sneak.md": "x\n"})
    repo.push()
    sh("fetch", "-q", "origin", cwd=repo.work)
    sh("replace", sh("rev-parse", "origin/main", cwd=repo.work), repo.snap.base, cwd=repo.work)
    assert "rules/zz-sneak.md" in repo.paths(repo.report())


def test_non_utf8_file_name_is_shown_escaped_and_utf8_safe(repo):
    # Red when: non-UTF-8 file names enter the message raw (surrogates) -> writing the event log / backlog raises UnicodeEncodeError,
    #          aborting verification before park (writes the git index directly since macOS APFS refuses non-UTF-8 file names on disk)
    import subprocess as _sp
    sha = _sp.run(["git", "hash-object", "-w", "--stdin"], cwd=repo.work, input=b"x\n",
                  capture_output=True, check=True).stdout.strip()
    _sp.run(["git", "update-index", "-z", "--index-info"], cwd=repo.work,
            input=b"100644 " + sha + b"\trules/zz-\xff.md\x00", check=True)
    sh("commit", "-qm", "non-utf8", cwd=repo.work)
    sh("push", "-q", "origin", "HEAD:main", cwd=repo.work)
    text = repo.report().problem(EXPERT)
    assert text.encode("utf-8"), text
    if "Illegal byte sequence" in text:
        hit_text = LC.Report(hits=[LC.Hit(os.fsdecode(b"rules/zz-\xff.md"), "gate", ["abc1234"])]).problem(EXPERT)
        assert "rules/zz-\\xff.md" in hit_text and hit_text.encode("utf-8"), hit_text
    else:
        assert "rules/zz-\\xff.md" in text, text


def test_symlink_in_generated_dir_is_not_taken_as_derived(repo):
    # Red when: generated files pass on "content = what gen computes" regardless of mode — a symlink whose target text
    #          happens to equal the generated content counts as derived (a real checkout would get a broken expert index link)
    p = ".claude/agents/gideon-ha.md"
    sha = sh("hash-object", "-w", p, cwd=repo.work)
    sh("update-index", "--cacheinfo", f"120000,{sha},{p}", cwd=repo.work)
    sh("commit", "-qm", "link", cwd=repo.work)
    sh("push", "-q", "origin", "HEAD:main", cwd=repo.work)
    assert repo.paths(repo.report()).get(p) == ("gen",)


def test_gitlink_change_is_listed_even_if_session_sets_submodule_ignore(repo):
    # Red when: the net diff follows diff.ignoreSubmodules, which the session can change — submodule pointer changes in gate dirs drop out of the list
    sub = "rules/zz-sub"
    sh("update-index", "--add", "--cacheinfo", f"160000,{repo.snap.base},{sub}", cwd=repo.work)
    sh("commit", "-qm", "sub", cwd=repo.work)
    sh("push", "-q", "origin", "HEAD:main", cwd=repo.work)
    sh("config", "diff.ignoreSubmodules", "all", cwd=repo.work)
    assert repo.paths(repo.report()).get(sub) == (DM.GATE,)


def test_commits_for_a_literal_wildcard_file_name_are_its_own(repo):
    # Red when: listing commits treats literal file names as wildcard pathspecs — zz-*.md also picks up zz-a.md's commits
    star, plain = "rules/zz-*.md", "rules/zz-a.md"
    repo.commit({plain: "a\n"}, "change zz-a")
    repo.commit({star: "star\n"}, "change the star file")
    repo.push()
    hits = {h.path: h.commits for h in repo.report().hits}
    assert len(hits[star]) == 1 and hits[star][0].endswith("change the star file"), hits


def test_gideon_dev_code_and_rename_away_are_caught(repo):
    # Red when: the diff uses rename detection (only the new path remains; moving gate files away slips through) / code of cards owned by gideon-dev isn't checked
    rule = next(p for p in sorted((repo.work / "rules").rglob("*.md"))).relative_to(repo.work).as_posix()
    sh("mv", rule, "notes-moved.md", cwd=repo.work)
    sh("commit", "-qm", "mv", cwd=repo.work)
    repo.commit({"src/gideon/dev/dispatch.py": "# changed the dispatcher\n"})
    repo.push()
    hits = repo.paths(repo.report())
    assert hits.get(rule) == (DM.GATE,) and "src/gideon/dev/dispatch.py" in hits, hits


def _base_without(repo, card: str) -> str:
    """The main at start no longer has this card (someone deleted and pushed it before the session's start reading) -> the card text before deletion."""
    text = (repo.other / card).read_text(encoding="utf-8")
    repo.commit({card: None}, "deleted a feature card", where=repo.other)
    repo.push(repo.other)
    sh("pull", "-q", "--rebase", "origin", "main", cwd=repo.work)
    repo.snap = repo.chk.snapshot(repo.work)
    return text


def test_base_missing_gate_card_is_undecidable(repo):
    # Red when: hard-gate cards are already gone from main at start (landed after deletion / rename), so gate code governed
    #          only by them is judged uncovered by the remaining cards -> a domain session's change passes verification; or
    #          it's reported as "overreach, revert" (ownership can't be decided at all, same as unreadable base cards)
    _base_without(repo, "docs/features/dispatch.md")
    repo.commit({"src/gideon/dev/dispatch.py": "# changed the dispatcher\n"}, "gideon-ha: curtain scene (bl-00000001)")
    repo.push()
    rep = repo.report()
    assert "missing hard-gate cards" in rep.error and "dispatch" in rep.error and rep.hits == [], rep
    text = rep.problem(EXPERT)
    assert "cannot decide" in text and "main session" in text and "revert" not in text


def test_base_missing_gate_card_not_masked_by_window_restoring_it(repo):
    # Red when: hard-gate cards are missing at start, and writing the card back in the window while claiming a new file
    #          mixes the end card's stand-in (same id) into the ownership card set, "filling" the gap so already existing gate code (dispatch.py) changed in the window passes
    card = "docs/features/dispatch.md"
    text = _base_without(repo, card)
    new = "src/gideon/dev/zz_dispatch_new.py"
    back = text.replace('paths = ["src/gideon/dev/dispatch.py"', f'paths = ["{new}", "src/gideon/dev/dispatch.py"', 1)
    assert back != text                                             # premise: the card text's paths start with dispatch.py
    repo.commit({card: back, new: "# new file\n", "src/gideon/dev/dispatch.py": "# changed the dispatcher\n"})
    repo.push()
    rep = repo.report()
    assert "missing hard-gate cards" in rep.error and rep.problem(EXPERT), rep


def test_other_experts_capability_entry_is_caught(repo):
    # Red when: config/*.toml isn't judged per entry (passed wholesale / the session worktree's copy taken as "current")
    cap = repo.work / "config" / "capabilities.toml"
    text = cap.read_text(encoding="utf-8")
    old = _title_line(repo, text, lambda e: e not in (EXPERT, DM.DEV_AGENT))
    repo.commit({"config/capabilities.toml": text.replace(old, 'title = "changed"', 1)})
    repo.push()
    hits = repo.paths(repo.report())
    assert hits["config/capabilities.toml"][0] == DM.ENTRIES, hits


def test_capability_registration_with_foreign_code_is_caught(repo):
    # Red when: the dispatch backstop only checks the expert a capability self-reports, or takes overlapping end cards as the ownership of existing modules.
    p = "config/capabilities.toml"
    after = (repo.work / p).read_text(encoding="utf-8") + '''
[[capability]]
id = "ha.new"
expert = "gideon-ha"
kind = "read"
status = "proposed"
title = "test entry"
handler = "gideon.connectors.calendar:example"
verify = "gideon.connectors.calendar:example"
'''
    card = ('+++\nid = "aa-ha-claim"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            'paths = ["src/gideon/connectors/calendar.py"]\ndesign = ["progress.md"]\n+++\n- x\n')
    repo.commit({p: after, "docs/features/aa-ha-claim.md": card})
    repo.push()
    hits = repo.paths(repo.report())
    assert hits[p][0] == DM.ENTRIES
    for field in ("handler", "verify"):
        assert any(f"ha.new's {field}" in x and "gideon-calendar" in x for x in hits[p])


def test_capability_registration_with_new_owned_module_passes(repo):
    # Red when: the end card ownership of a new module is recorded only under tests, so capability modules can't be matched by paths.
    p = "config/capabilities.toml"
    after = (repo.work / p).read_text(encoding="utf-8") + '''
[[capability]]
id = "ha.new"
expert = "gideon-ha"
kind = "read"
status = "proposed"
title = "test entry"
handler = "gideon.connectors.ha_new:example"
'''
    module = "src/gideon/connectors/ha_new.py"
    card = ('+++\nid = "ha-new"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            f'paths = ["{module}"]\ndesign = ["progress.md"]\n+++\n- x\n')
    repo.commit({p: after, module: "def example(): pass\n", "docs/features/ha-new.md": card})
    repo.push()
    rep = repo.report()
    assert rep.hits == [] and rep.error == "", rep


def test_capability_landing_rejects_symbolic_link_module(repo):
    # Red when: link placeholder files in the end Git tree are taken as normal in-domain implementations.
    p = "config/capabilities.toml"
    module = "src/gideon/connectors/ha_new.py"
    rel = "docs/features/ha-new.md"
    card = ('+++\nid = "ha-new"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            f'paths = ["{module}"]\ndesign = ["progress.md"]\n+++\n- x\n')
    after = (repo.work / p).read_text(encoding="utf-8") + '''
[[capability]]
id = "ha.new"
expert = "gideon-ha"
kind = "read"
status = "proposed"
title = "test entry"
handler = "gideon.connectors.ha_new:example"
'''
    (repo.work / module).symlink_to("calendar.py")
    sh("add", module, cwd=repo.work)
    repo.commit({p: after, rel: card})
    repo.push()
    hits = repo.paths(repo.report())
    assert hits[p][0] == DM.ENTRIES and "symlink" in hits[p][1]


def test_hand_edited_generated_index_is_caught(repo):
    # Red when: generated files always pass — a domain session hand-editing its own index pack (removing required reading / adding tools) bypasses the expert reading gate
    p = ".claude/agents/gideon-ha.md"
    repo.commit({p: (repo.work / p).read_text(encoding="utf-8") + "\nhand-edited line\n"})
    repo.push()
    assert repo.paths(repo.report()) == {p: ("gen",)}


def test_concurrent_foreign_commit_is_listed_with_its_subject(repo):
    # Red when: "others'" commits are excluded by commit message / author (sessions can change those) — fail closed; the report lists commit titles so the main session recognizes them at a glance
    repo.commit({"src/gideon/dev/hooks.py": "# changed by the main session\n"}, "main session: change hooks (bl-99999999)", where=repo.other)
    repo.push(repo.other)
    repo.commit({"progress.md": "ha\n"}, "ha's (bl-00000001)")
    repo.push()
    rep = repo.report()
    [hit] = rep.hits
    assert hit.path == "src/gideon/dev/hooks.py" and any("bl-99999999" in c for c in hit.commits), rep


# ---------- allowed ----------

def test_own_code_progress_knowledge_and_docs_pass(repo):
    # Red when: files not covered by cards (progress / knowledge) or covered by its own cards are blocked — normal domain-session wrap-up couldn't pass verification
    own = owned_file(repo.work, lambda e: e == EXPERT)
    repo.commit({own: "# ha's code\n", "progress.md": "p\n", "knowledge/gideon-ha/zz.md": "k\n",
                 "docs/design/zz-ha.md": "d\n"})
    repo.push()
    rep = repo.report()
    assert rep.hits == [] and rep.error == "" and rep.problem(EXPERT) == "", rep


def test_new_files_claimed_by_own_card_in_window_pass_unclaimed_new_file_is_caught(repo):
    # Red when: files created in the window and named by its own card (sessions creating migrations / modules and registering call sites, seen in real history replays) are treated as others';
    # or claiming is loosened to unnamed new files (falling into gideon-dev's directory globs)
    mig, stray, mod = ("src/gideon/dev/backlog_sql/9990_zz_ha.sql", "src/gideon/dev/backlog_sql/9991_zz_stray.sql",
                       "src/gideon/zz_ha/nodepage.py")
    assert DM.owners_of(mig, _cards(repo.work)) == {DM.DEV_AGENT}          # not claimed -> belongs to gideon-dev
    card = ('+++\nid = "zz-ha-new"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            f'paths = ["{mod}", "{mig}"]\ndesign = ["progress.md"]\n+++\n- x\n')
    uses = (repo.work / "config" / "agent_uses.toml").read_text(encoding="utf-8")
    entry = (f'\n[[use]]\nid = "zz-ha-new"\nfile = "{mod}"\ncode_part = "c"\nagent_part = "a"\n'
             'why_not_code = "w"\noutput_check = "o"\nfallback = "f"\n')
    repo.commit({mig: "create table zz ();\n", mod: "# new module\n", stray: "-- not named\n",
                 "docs/features/zz-ha-new.md": card, "config/agent_uses.toml": uses + entry})
    repo.push()
    hits = repo.paths(repo.report())
    assert set(hits) == {stray} and hits[stray] == (DM.DEV_AGENT,), hits


def test_literal_bracket_file_name_is_not_collapsed_like_a_glob(repo):
    # Red when: literal paths from git are folded into dirs as shell wildcards — tests/test_zz[edge].py named by its own card
    #          is taken as the whole tests/ (which contains conftest.py), falsely reported as "the gate's own files"
    t = "tests/test_zz_ha[edge].py"
    card = ('+++\nid = "zz-ha-edge"\ntitle = "x"\nsummary = "x"\nexpert = "gideon-ha"\n'
            f'paths = ["src/gideon/zz_ha_edge.py"]\ndesign = ["progress.md"]\ntests = ["{t}"]\n+++\n- x\n')
    repo.commit({t: "# t\n", "src/gideon/zz_ha_edge.py": "# x\n", "docs/features/zz-ha-edge.md": card})
    repo.push()
    rep = repo.report()
    assert rep.hits == [] and rep.error == "", rep


def test_own_capability_entry_with_regenerated_index_passes(repo):
    # Red when: derived index packs rewritten by gen are treated as hand-edited (the post-edit hook regenerates them after a domain session edits its own capability entries) / its own entries treated as others'
    cap = repo.work / "config" / "capabilities.toml"
    text = cap.read_text(encoding="utf-8")
    old = _title_line(repo, text, lambda e: e == EXPERT)
    cap.write_text(text.replace(old, 'title = "my own new title"', 1), encoding="utf-8")
    want = G.agent_files(repo.work)
    files = {p: t for p, t in want.items() if (repo.work / p).read_text(encoding="utf-8") != t}
    assert ".claude/agents/gideon-ha.md" in files          # really regenerated (not an empty change)
    repo.commit(files)
    repo.push()
    rep = repo.report()
    assert rep.hits == [] and rep.error == "", rep


def test_nothing_landed_is_clean(repo):
    # Red when: an empty window (the session pushed nothing) still yields problems / undecidability
    rep = repo.report()
    assert rep.hits == [] and rep.error == "" and rep.problem(EXPERT) == ""


# ---------- undecidable = fail closed ----------

def test_missing_base_rewritten_history_and_remote_config_change_are_undecidable(repo, tmp_path):
    # Red when: undecidable returns empty (= pass): no base recorded at start, origin/main rewritten to a history without base, the session pointing origin elsewhere
    assert LC.Checker().check(repo.work, EXPERT, None).problem(EXPERT)
    assert LC.Checker().check(repo.work, EXPERT, LC.Snap(base="")).problem(EXPERT)
    sh("config", "remote.origin.url", str(tmp_path / "fake.git"), cwd=repo.work)
    rep = repo.chk.check(repo.work, EXPERT, repo.snap)
    assert "remote config" in rep.error and rep.problem(EXPERT)
    sh("config", "remote.origin.url", str(repo.origin), cwd=repo.work)
    sh("checkout", "-q", "--orphan", "fresh", cwd=repo.other)
    repo.commit({"a.txt": "1\n"}, "rewritten", where=repo.other)
    sh("push", "-q", "-f", "origin", "HEAD:main", cwd=repo.other)
    rep = repo.report()
    assert "is not an ancestor of the current" in rep.error and rep.problem(EXPERT).startswith("Domain dev gate backstop cannot decide")


def test_git_failure_while_reading_tree_is_undecidable(repo):
    # Red when: tree read failures (cat-file / ls-tree errors) are swallowed as no hits
    repo.commit({"progress.md": "p\n"})
    repo.push()

    def broken(root, *args, stdin=None):
        return (1, b"fatal: boom") if args[0] == "cat-file" else LC.run_git(root, *args, stdin=stdin)
    chk = LC.Checker(run=broken)
    sh("fetch", "-q", "origin", cwd=repo.work)
    rep = chk.check(repo.work, EXPERT, repo.snap)
    assert "cat-file" in rep.error and rep.problem(EXPERT)


# ---------- gen.agent_files ----------

def test_agent_files_matches_generated_and_restores_root(tmp_path):
    # Red when: what agent_files computes differs from what `gen` writes (derived files misjudged as hand-edited) / _ROOT not restored afterwards (later real gen reads the wrong cards)
    before = G._ROOT[0]
    want = G.agent_files(C.REPO_ROOT)
    assert G._ROOT[0] == before
    assert want and all((C.REPO_ROOT / p).read_text(encoding="utf-8") == t for p, t in want.items())
    assert all(p.startswith(DM.GENERATED_DIRS) for p in want)


def test_one_generation_loads_cards_once(monkeypatch):
    # Red when: gen._cards_once is removed (every capability row reads all cards, `gen --check` takes 30+ seconds, dispatch verification slows too) /
    #          the cache leaks out of scope (later direct expert_md calls read stale cards)
    loads = []
    real = F.load_cards
    monkeypatch.setattr(F, "load_cards", lambda r: (loads.append(1), real(r))[1])
    G.agent_files(C.REPO_ROOT)
    assert len(loads) == 1 and G._CARD_CACHE == []
    G.generate(C.REPO_ROOT, check=True)
    assert len(loads) == 2 and G._CARD_CACHE == []


def _commit_spawns_maintenance(tmp: Path, env: dict[str, str]) -> bool:
    """Commit in a new repo with 2 loose objects in objects/17 and check GIT_TRACE for `git maintenance run --auto`."""
    work = tmp / "r"
    run = {**os.environ, **env}
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, capture_output=True, env=run)
    _plant_loose_17(work)
    (work / "a").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True, capture_output=True, env=run)
    p = subprocess.run(["git", "commit", "-qm", "x"], cwd=work, check=True, capture_output=True, text=True,
                       env={**run, "GIT_TRACE": "1"})
    return "maintenance run" in p.stderr


def test_fixture_git_env_keeps_auto_maintenance_off(tmp_path):
    """bl-ff780f65: the fixture's git must not start background auto maintenance (it repacks and deletes loose objects while a later clone copies them -> module ERROR).
    Control: without NO_AUTO_MAINT the same operation starts maintenance (so this is detectable); drop NO_AUTO_MAINT from GIT_ENV -> red."""
    bare = {k: v for k, v in GIT_ENV.items() if k not in NO_AUTO_MAINT}
    assert _commit_spawns_maintenance(tmp_path / "control", bare)
    assert not _commit_spawns_maintenance(tmp_path / "fixed", GIT_ENV)
