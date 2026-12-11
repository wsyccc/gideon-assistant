# -*- coding: utf-8 -*-
"""Backstop of the domain dev gate in dispatch verification: changes a domain-expert dev session landed on origin/main are
re-judged for ownership outside the session.

Why: while a domain dev session writes files, the hooks (`hooks.coord_gate` -> `devmode.foreign_files`) can only
recognize write targets on a best-effort basis — running script files (`python x.py`), `git -C $variable`, committing in
another clone and pushing are invisible to pre-bash; and the rules run inside the session's own worktree. The dispatcher
is outside the session: it records origin/main before starting (`Checker.snapshot`), and at verification takes the net
change of origin/main "from start -> now" and runs the same `devmode.foreign_files` against the feature cards and
registries **as of the start** (which the session can't change). A hit -> dispatch records `foreign_landed`, blocks
and hands it to the main session (no push to the owner). Docs `docs/design/expert-dev-landcheck.md`.

Rules (all here):
- Window = net diff base..origin/main (`--no-renames`: a rename = delete old + add new, both judged; changes smuggled in
  merge commits are in the net diff too). The window also contains commits others pushed meanwhile — never exclude by
  commit message / reflog / author (sessions can change those); fail closed; each hit lists the window commits that
  touched it (short sha + title) so the main session can tell at a glance whether they belong to this item.
- Ownership = `devmode.foreign_files` with cards read from the base tree: a session adding overlapping cards to others'
  code, changing a card's expert or deleting cards has no effect; only paths newly added in the window accept claims
  from the end-of-window cards (`_new_claims`, consistent with the hooks: new file + named by one's own card = one's
  own); changing a card in the window so that paths existing at start and owned by others become its own / uncovered
  -> the card itself is a hit (`_card_changes`, otherwise the next round's base would be that card). Shared registries
  (config/*.toml) are judged per entry: "current" = base content, "after" = end-of-window content (`edits` in the Write shape `{"content": …}`).
- Generated files (`devmode.GENERATED_DIRS`): end-of-window content = what **this process's** `gen.agent_files` computes
  from the end-of-window registry -> derived, not counted (after a domain session edits its own capability entries the
  post-edit hook / `gen` rewrites the index pack); mismatch (hand-edited) / not computable / not a regular file -> blocked.
- Trees are read only via `ls-tree` + `cat-file --batch` raw blobs (never archive / checkout: they apply .gitattributes
  export-ignore / filters, which the session can change); only needed content is read (feature cards, config/,
  generated files); everything else is written as empty placeholders (card validation only checks existence).
- origin's remote config (`remote.origin.*`, `url.*`) changed during the session -> undecidable: the fetched origin/main may be a fake the session pointed at.
- Undecidable (no base recorded at start, git failure, base not an ancestor of the end = history rewritten, tree
  unreadable, feature cards unreadable) -> treated as a hit, fail closed; hard-gate cards missing in the base version
  (`DM.missing_gate_cards`) is the same as unreadable = undecidable: judged before merging end-of-window card claims
  (`_new_claims`), so writing back a card with the same id in the window can't fill the gap.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from glob import escape
from pathlib import Path
from typing import Callable

from . import devmode as DM

END_REF = "refs/remotes/origin/main"
REMOTE_KEYS = r"^(remote\.origin\.|url\.)"
MAX_HITS = 20            # at most this many files listed in the report (the total is always stated)
MAX_COMMITS = 3          # at most this many commits listed per file
GIT_TIMEOUT_S = 120
CARD_CLAIM = "card-claim"            # hit marker: a card change assigning paths that existed at start and belonged to others to itself / leaving them uncovered
END_CARDS_BROKEN = "end-cards-broken"
CARDS_DIR = "docs/features/"
REGULAR = ("100644", "100755")       # regular files; a symlink's (120000) "content" is its target and can't be compared as a generated file
_GEN_ERRORS = (ValueError, TypeError, KeyError, AttributeError, IndexError, OSError, RecursionError)

#: (repo, git args…, stdin) -> (rc, stdout bytes; includes stderr on failure)
Runner = Callable[..., tuple[int, bytes]]


def run_git(root: Path, *args: str, stdin: bytes | None = None) -> tuple[int, bytes]:
    """`--no-replace-objects`: a session could create `refs/replace/*` in the shared .git to swap the end commit / tree,
    so what's read wouldn't be what really landed."""
    pre = ["git", "--no-replace-objects", "-C", str(root), "-c", "core.quotePath=false", "-c", "log.showSignature=false"]
    try:
        p = subprocess.run([*pre, *args], input=stdin, capture_output=True, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        return 1, f"{type(e).__name__}: {e}".encode()
    return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr)


@dataclass(frozen=True)
class Snap:
    """Readings at start: origin/main (empty = not read) and the raw text of origin's remote config."""
    base: str
    remote: str = ""
    error: str = ""


@dataclass(frozen=True)
class Hit:
    path: str
    owners: tuple[str, ...]           # ownership markers from devmode.foreign_files
    commits: tuple[str, ...] = ()     # window commits that touched it, "short-sha title"


@dataclass
class Report:
    hits: list[Hit] = field(default_factory=list)
    error: str = ""                   # why undecidable (non-empty = treated as a hit)
    window: str = ""                  # base..end short shas

    def problem(self, expert: str) -> str:
        """Non-empty = verification fails (dispatch's Problem text)."""
        if self.error:
            return (f"Domain dev gate backstop cannot decide on the changes landed by the {expert} session: {show(self.error)}"
                    " (fail closed; main session: look at this origin/main range, then backlog reopen)")
        if not self.hits:
            return ""
        parts = [f"{show(h.path)} ({label(h.owners)}" + (f"; commits {' / '.join(h.commits)}" if h.commits else "") + ")"
                 for h in self.hits[:MAX_HITS]]
        more = f" ({len(self.hits)} in total)" if len(self.hits) > MAX_HITS else ""
        return (f"Domain dev gate backstop: changes the {expert} session landed on origin/main ({self.window}) include files it doesn't own: {', '.join(parts)}{more}. "
                "Main session: check these commits — if this item's session made them, revert (split the needed work to the owning expert via backlog add); "
                "if someone else pushed them meanwhile, just backlog reopen to re-dispatch")


def label(owners: tuple[str, ...]) -> str:
    if owners == ("gen",):
        return "generated file doesn't match the registry (hand-edited)"
    if owners == (DM.GATE,):
        return "the gate's own files"
    if owners == (DM.IDENTITY,):
        return "expert registry"
    if owners[:1] == (DM.ENTRIES,):
        return "shared-registry entries it doesn't own: " + ",".join(owners[1:4])
    if owners == (DM.CARDS_BROKEN,):
        return "feature cards as of start unreadable"
    if owners[:1] == (CARD_CLAIM,):
        return "changed feature-card ownership; files owned by others at start were assigned to itself / handed to someone else / left uncovered: " + ",".join(show(p) for p in owners[1:4])
    if owners == (END_CARDS_BROKEN,):
        return "changed feature cards; end-of-window cards unreadable (can't tell whether ownership changed)"
    return "owned by " + ", ".join(owners)


def show(path: str) -> str:
    """Non-UTF-8 bytes in file names (fsdecoded into surrogates) are written as \\xNN — raw, they'd raise UnicodeEncodeError
    when written to the event log / backlog, aborting verification before park."""
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


class Checker:
    """The one the dispatcher uses (tests inject a fake). run = git executor."""

    def __init__(self, run: Runner = run_git):
        self.run = run

    def snapshot(self, where: Path) -> Snap:
        """Before starting, read origin/main and the remote config in the worktree (the session isn't up yet, so the readings are trustworthy)."""
        rc, out = self.run(where, "rev-parse", "--verify", "-q", END_REF + "^{commit}")
        base = out.decode(errors="replace").strip() if rc == 0 else ""
        remote, err = self._remote(where)
        return Snap(base=base, remote=remote, error=err or ("" if base else "could not read origin/main at start"))

    def _remote(self, where: Path) -> tuple[str, str]:
        rc, out = self.run(where, "config", "--get-regexp", REMOTE_KEYS)
        if rc not in (0, 1):                     # 1 = none at all
            return "", f"cannot read the remote config: {out.decode(errors='replace')[:120]}"
        return out.decode(errors="replace"), ""

    def problem(self, where: Path, expert: str, snap: Snap | None) -> str:
        return self.check(where, expert, snap).problem(expert)

    def check(self, where: Path, expert: str, snap: Snap | None) -> Report:
        """origin/main has been fetched before this call (verify's tree_problems)."""
        if snap is None or snap.error or not snap.base:
            return Report(error=(snap.error if snap else "") or "origin/main not recorded at start")
        remote, err = self._remote(where)
        if err:
            return Report(error=err)
        if remote != snap.remote:
            return Report(error="origin's remote config (remote.origin.* / url.*) changed during the session; the fetched origin/main can't be trusted")
        rc, out = self.run(where, "rev-parse", "--verify", "-q", END_REF + "^{commit}")
        if rc != 0:
            return Report(error="cannot read origin/main")
        base, end = snap.base, out.decode(errors="replace").strip()
        window = f"{base[:8]}..{end[:8]}"
        if end == base:
            return Report(window=window)
        rc, out = self.run(where, "merge-base", "--is-ancestor", base, end)
        if rc != 0:
            return Report(error=f"origin/main at start {base[:8]} is not an ancestor of the current {end[:8]} (history rewritten?)", window=window)
        rc, out = self.run(where, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
                           "--ignore-submodules=none", base, end)     # don't follow submodule-ignore settings the session could change
        if rc != 0:
            return Report(error=f"git diff failed: {out.decode(errors='replace')[:160]}", window=window)
        changed = [os.fsdecode(p) for p in out.split(b"\0") if p]
        if not changed:
            return Report(window=window)
        try:
            with tempfile.TemporaryDirectory(prefix="gideon-landcheck-") as tmp:
                hits = self._judge(where, expert, base, end, changed, Path(tmp))
        except (LandError, OSError) as e:
            return Report(error=str(e)[:200], window=window)
        return Report(hits=[Hit(p, own, self._commits(where, base, end, p)) for p, own in hits], window=window)

    def _judge(self, where: Path, expert: str, base: str, end: str, changed: list[str],
               tmp: Path) -> list[tuple[str, tuple[str, ...]]]:
        from . import features as F
        before, after = tmp / "base", tmp / "end"
        base_modes = self._materialize(where, base, before, _want_base)
        end_modes = self._materialize(where, end, after, _want_end)
        derived = _derived_generated(after, [p for p in changed
                                             if p.startswith(DM.GENERATED_DIRS) and end_modes.get(p) in REGULAR])
        rels = [p for p in changed if p not in derived]
        if not rels:
            return []
        try:
            base_cards = F.load_cards(before)
        except DM._CARD_ERRORS as e:
            raise LandError(f"feature cards as of start unreadable: {type(e).__name__}: {str(e)[:120]}") from e
        if miss := DM.missing_gate_cards(base_cards):   # same as unreadable: undecidable, not reported as "overreach"
            raise LandError(f"feature cards as of start are missing hard-gate cards (deleted / renamed, devmode.GATE_CARDS): {', '.join(miss)[:120]}")
        try:
            end_cards = F.load_cards(after)
        except DM._CARD_ERRORS:
            end_cards = None
        cards = [*base_cards, *_new_claims(end_cards, [p for p in changed if p not in base_modes])]
        edits = {p: {"content": _text(after / p)} for p in rels
                 if p.casefold().startswith(DM.SHARED_DIR) and p.casefold().endswith(".toml")}
        nonregular = frozenset(p for p, mode in end_modes.items() if mode not in REGULAR)
        hits = DM.foreign_files(expert, rels, cards=cards, root=before, edits=edits, literal=True,
                                code_root=after, nonregular_code_paths=nonregular)
        seen = {p for p, _ in hits}
        return hits + [h for h in _card_changes(expert, rels, base_cards, end_cards, base_modes) if h[0] not in seen]

    def _materialize(self, where: Path, rev: str, dest: Path, want: Callable[[str], bool]) -> dict[str, str]:
        """Write rev's whole tree to dest: paths where want(path) get raw blob content, the rest empty placeholders; no symlinks (written as regular files).
        -> the mode of every path in the tree (symlinks 120000 and submodules 160000 are recognized by it)."""
        rc, out = self.run(where, "ls-tree", "-r", "-z", "--full-tree", rev)
        if rc != 0:
            raise LandError(f"git ls-tree {rev[:8]} failed: {out.decode(errors='replace')[:120]}")
        entries: list[tuple[str, str, str]] = []
        modes: dict[str, str] = {}
        for rec in out.split(b"\0"):
            if not rec:
                continue
            meta, _, raw = rec.partition(b"\t")
            parts = meta.split()
            if len(parts) != 3:
                raise LandError("unrecognized git ls-tree output")
            path = os.fsdecode(raw)
            if not _safe(path):
                raise LandError(f"unsafe path in tree {path[:80]!r}")
            entries.append((parts[1].decode(), parts[2].decode(), path))
            modes[path] = parts[0].decode()
        blobs = {sha: None for typ, sha, path in entries if typ == "blob" and want(path)}
        contents = self._cat(where, list(blobs)) if blobs else {}
        dest.mkdir(parents=True, exist_ok=True)
        for typ, sha, path in entries:
            p = dest / path
            if typ != "blob":                    # submodules (commit) treated as dirs
                p.mkdir(parents=True, exist_ok=True)
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(contents.get(sha, b""))
        return modes

    def _cat(self, where: Path, shas: list[str]) -> dict[str, bytes]:
        rc, out = self.run(where, "cat-file", "--batch", stdin="".join(s + "\n" for s in shas).encode())
        if rc != 0:
            raise LandError(f"git cat-file failed: {out[:120].decode(errors='replace')}")
        got, pos = {}, 0
        for sha in shas:
            nl = out.index(b"\n", pos)
            head = out[pos:nl].split()
            if len(head) != 3 or head[0].decode() != sha:
                raise LandError(f"unrecognized git cat-file output ({sha[:8]})")
            size = int(head[2])
            got[sha] = out[nl + 1:nl + 1 + size]
            pos = nl + 1 + size + 1              # content is followed by a newline
        return got

    def _commits(self, where: Path, base: str, end: str, path: str) -> tuple[str, ...]:
        rc, out = self.run(where, "log", "--no-renames", f"-{MAX_COMMITS}", "--format=%h %s", f"{base}..{end}", "--",
                           f":(literal){path}")          # literal file name, never a wildcard pathspec
        if rc != 0:
            return ()
        return tuple(x[:80] for x in out.decode(errors="replace").splitlines() if x.strip())


class LandError(Exception):
    """Reading the tree / cards failed: undecidable."""


def _safe(path: str) -> bool:
    parts = path.split("/")
    return bool(path) and not path.startswith("/") and all(x not in ("", ".", "..", ".git") for x in parts)


def _want_base(path: str) -> bool:
    return path.startswith(("docs/features/", DM.SHARED_DIR))


def _want_end(path: str) -> bool:
    return path.startswith(("docs/features/", DM.SHARED_DIR, *DM.GENERATED_DIRS)) or (
        path.startswith("src/") and path.endswith(".py")
    )


def _new_claims(end_cards: list | None, new: list[str]) -> list:
    """Paths newly added in the window (absent from base) claimed by the end-of-window cards -> keep only these literal paths, separating code paths and tests.
    Consistent with the hooks: new file + named by one's own card = one's own (sessions creating migrations / modules and
    registering them in their own card; seen in real history replays); paths already in base never accept end-of-window cards (adding overlapping cards to grab others' files doesn't count). End cards unreadable (None) -> no claims, judged by base."""
    if not new or end_cards is None:
        return []
    out = []
    for c in end_cards:
        paths = tuple(escape(p) for p in new if c.matches(p))
        tests = tuple(p for p in new if p in c.tests)
        if paths or tests:
            out.append(replace(c, paths=paths, tests=tests))
    return out


def _card_changes(expert: str, rels: list[str], base_cards: list, end_cards: list | None,
                  base_paths: dict[str, str]) -> list[tuple[str, tuple[str, ...]]]:
    """Feature cards changed / deleted / added in the window that change the ownership of paths existing at start and owned
    by others (to itself / to a third expert / uncovered) -> hit on that card (`CARD_CLAIM` + path). Not blocking this round
    would make that card the next round's base: land an overlapping card claiming others' files / delete others' cards /
    hand others' files away first, and the next change would pass. Body-only changes that don't touch ownership don't
    count; end cards unreadable -> every changed card is recorded as `END_CARDS_BROKEN` (undecidable, fail closed)."""
    files = [p for p in rels if p.startswith(CARDS_DIR) and p.endswith(".md")]
    if not files:
        return []
    if end_cards is None:
        return [(f, (END_CARDS_BROKEN,)) for f in files]
    old, new = {c.path: c for c in base_cards}, {c.path: c for c in end_cards}
    out = []
    for f in files:
        versions = [c for c in (old.get(f), new.get(f)) if c is not None]
        bad = []
        for p in base_paths:
            if not any(c.matches(p) or p in c.tests for c in versions):
                continue
            was = DM.owners_of(p, base_cards)
            if was and expert not in was and DM.owners_of(p, end_cards) != was:
                bad.append(p)
        if bad:
            out.append((f, (CARD_CLAIM, *sorted(bad))))
    return out


def _text(p: Path) -> str:
    """End-of-window file content (deleted = empty string: a whole shared registry deleted = all entries deleted). Invalid UTF-8 is replaced as-is; undecidable entries are blocked."""
    try:
        return p.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _derived_generated(after: Path, paths: list[str]) -> set[str]:
    """Generated files whose end-of-window content = what this process's gen computes from the end-of-window registry (derived, not a domain session's hand edit). Not computable -> empty set (block all)."""
    if not paths:
        return set()
    from . import gen as G
    try:
        want = G.agent_files(after)
    except _GEN_ERRORS:              # broken end-of-window registry / unreadable cards (ConfigError / FeatureError are ValueErrors): not computable means treated as hand-edited, fail closed
        return set()
    out = set()
    for p in paths:
        f = after / p
        cur = f.read_text(encoding="utf-8", errors="replace") if f.is_file() else None
        if want.get(p) == cur:
            out.add(p)
    return out
