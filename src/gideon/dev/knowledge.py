# -*- coding: utf-8 -*-
"""Knowledge cards: verified, reusable lessons (`knowledge/<expert>/<slug>.md`), never an agent's private memory.

Source of truth = `gideon.knowledge` in the NAS gideon database (same design as the backlog DB; connection /
outbox live in `knowledgedb.py`); `knowledge/<expert>/<slug>.md` is only a local cache (gitignored, refreshed on
every online read). Without `config/backlog.toml` (test temp dirs) or with `GIDEON_BACKLOG_STORE=file` → file
mode: the cards on disk are the truth (legacy behaviour). Both modes share one state machine, `apply_op`, with
the same rules as `backlog.py`/`backlogdb.py`; see `docs/design/knowledge-db.md`.

    bin/gideon-dev knowledge add --expert gideon-ha --slug kelvin-removed --kind pitfall --title '…' \
                                 --summary '…' [--tag … ] [--body-file body.md]
    bin/gideon-dev knowledge update --expert gideon-ha --slug kelvin-removed [--title '…'] [--summary '…'] \
                                    [--kind …] [--tag … ] [--body-file body.md]     # updates only, never creates
    bin/gideon-dev knowledge recall <keywords…> [--expert gideon-ha] [--top 5]
    bin/gideon-dev knowledge list [--expert gideon-ha]
    bin/gideon-dev knowledge sync                        # flush this host's outbox, refresh the local cache
    bin/gideon-dev knowledge db status|import|compare [--execute]   # one-off migration; tables via backlog db migrate

Format: TOML frontmatter (+++) + body. kind: pitfall / howto / fact (on-site fact, state the verification date) /
decision (an owner decision). Recall is deterministic keyword scoring (title > tags > summary > body); CJK text is
split into bigrams; no model call.
"""
from __future__ import annotations

import dataclasses
import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from .. import config as C
from . import backlogdb as BD
from . import knowledgedb as KD

DIR = "knowledge"
KINDS = ("pitfall", "howto", "fact", "decision")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,60}$")
DEFAULT_BODY = "## Symptom\n\n## Cause\n\n## How to\n\n## Evidence"
# ⛔ DEFAULT_BODY has no trailing newline: it must equal parse()'s m.group(2).strip() exactly. `_resolve_body`
# stores it as the stand-in for an empty body; a trailing \n would make every freshly added card without
# --body-file differ by one newline from its render→parse round trip, and `knowledge db compare` would report
# a bogus "body differs".
MAX_CAS_TRIES = 3          # re-read/re-apply attempts when an online write loses the rev race; then reject, ⛔ never overwrite


class KnowledgeError(ValueError):
    pass


@dataclass(frozen=True)
class Card:
    slug: str
    expert: str
    kind: str
    title: str
    summary: str
    verified: str
    path: Path
    tags: tuple[str, ...] = ()
    body: str = field(default="", repr=False)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate(c: Card) -> None:
    errs = []
    if not SLUG_RE.match(c.slug):
        errs.append("slug may only use lowercase letters, digits and hyphens (3-61 chars)")
    if c.kind not in KINDS:
        errs.append(f"kind must be one of {KINDS}")
    if not c.title.strip():
        errs.append("missing title")
    if not c.summary.strip():
        errs.append("missing summary")
    if not c.verified.strip():
        errs.append("missing verified")
    if C.registry().expert(c.expert) is None:
        errs.append(f"expert {c.expert} is not registered")
    if errs:
        raise KnowledgeError(f"{c.expert}/{c.slug}: " + "; ".join(errs))


def parse(root: Path, p: Path) -> Card:
    text = p.read_text(encoding="utf-8")
    m = re.match(r"\A\+\+\+\n(.*?)\n\+\+\+\n?(.*)\Z", text, re.S)
    rel = p.relative_to(root)
    if not m:
        raise KnowledgeError(f"{rel}: missing +++ frontmatter")
    fm = tomllib.loads(m.group(1))
    for k in ("slug", "expert", "kind", "title", "summary", "verified"):
        if not fm.get(k):
            raise KnowledgeError(f"{rel}: missing {k}")
    if fm["kind"] not in KINDS:
        raise KnowledgeError(f"{rel}: kind must be one of {KINDS}")
    if p.stem != fm["slug"] or p.parent.name != fm["expert"]:
        raise KnowledgeError(f"{rel}: path must be knowledge/<expert>/<slug>.md")
    if C.registry().expert(fm["expert"]) is None:
        raise KnowledgeError(f"{rel}: expert {fm['expert']} is not registered")
    return Card(slug=fm["slug"], expert=fm["expert"], kind=fm["kind"], title=fm["title"], summary=fm["summary"],
                verified=str(fm["verified"]), path=rel, tags=tuple(fm.get("tags", ())), body=m.group(2).strip())


def _resolve_body(body: str) -> str:
    """Normalise a body the way `parse()` does before storing it (`.strip()`; empty → template skeleton).
    ⛔ Never store raw values with surrounding whitespace or an empty string: the DB field would then differ from
    the card's render→parse round trip and `knowledge db compare` would report a bogus "body differs"."""
    body = body.strip()
    return body if body else DEFAULT_BODY


def render(c: Card) -> str:
    """Card → file content (shared by the local cache and file-mode files)."""
    # title/summary are single-line TOML basic strings: a literal newline produces invalid TOML. ⛔ Escaping
    # backslashes and quotes is not enough; newlines must become \n escapes too (same as backlog.dumps's _q()).
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    tag_s = ", ".join('"' + t.replace('"', "") + '"' for t in c.tags)
    body = _resolve_body(c.body).rstrip("\n") + "\n"
    return (f'+++\nslug = "{c.slug}"\nexpert = "{c.expert}"\nkind = "{c.kind}"\ntitle = "{esc(c.title)}"\n'
            f'summary = "{esc(c.summary)}"\nverified = "{c.verified}"\ntags = [{tag_s}]\n+++\n{body}')


def to_row(c: Card) -> dict:
    return {"id": KD.card_id(c.expert, c.slug), "expert": c.expert, "slug": c.slug, "kind": c.kind,
            "title": c.title, "summary": c.summary, "verified": c.verified, "tags": list(c.tags), "body": c.body}


def from_row(row: dict) -> Card:
    c = Card(slug=row["slug"], expert=row["expert"], kind=row["kind"], title=row["title"], summary=row["summary"],
             verified=row["verified"], tags=tuple(row.get("tags") or ()), body=row.get("body") or "",
             path=Path(DIR) / row["expert"] / f"{row['slug']}.md")
    validate(c)
    return c


def apply_op(cur: Card | None, op: dict) -> Card:
    """The single state-machine implementation: current card (None when creating) + one op → new card (cur is
    untouched). Invalid → KnowledgeError. File mode, online writes, outbox replay and the offline overlay all call
    it, so there is exactly one set of rules (same split as backlog.apply_op)."""
    verb = op["verb"]
    if verb == "add":
        if cur is not None:
            raise KnowledgeError(f"knowledge/{op['expert']}/{op['slug']}.md already exists — use knowledge update "
                                 "instead of creating another")
        c = Card(slug=op["slug"], expert=op["expert"], kind=op["kind"], title=op["title"], summary=op["summary"],
                 verified=op["verified"], tags=tuple(op.get("tags") or ()), body=_resolve_body(op.get("body") or ""),
                 path=Path(DIR) / op["expert"] / f"{op['slug']}.md")
        validate(c)
        return c
    if verb != "update":
        raise KnowledgeError(f"unknown verb {verb}")
    if cur is None:
        raise KnowledgeError(f"no knowledge card {op['expert']}/{op['slug']} — run knowledge add first")
    new = dataclasses.replace(
        cur,
        kind=op["kind"] if op.get("kind") is not None else cur.kind,
        title=op["title"] if op.get("title") is not None else cur.title,
        summary=op["summary"] if op.get("summary") is not None else cur.summary,
        tags=tuple(op["tags"]) if op.get("tags") is not None else cur.tags,
        body=_resolve_body(op["body"]) if op.get("body") is not None else cur.body,
        verified=op.get("verified") or cur.verified,
    )
    validate(new)
    return new


class Store:
    """If root has config/backlog.toml (store = "db") → reads/writes go to the DB (same connection as
    backlog/catalog); otherwise file mode. db / outbox are injectable (tests). After a read check `source`
    (file / db / cache) and `warning`; after a write check `notice`."""

    def __init__(self, root: Path | None = None, *, db: KD.Db | None = None, outbox: BD.Outbox | None = None):
        self.root = root or C.REPO_ROOT
        self.dir = self.root / DIR
        self.host = ""
        conf = None
        if db is None:
            conf = BD.load_conf(self.root)
            if conf is not None:
                from ..hostid import host_id
                self.host = host_id()
                db = KD.Db(BD.pg_for(conf, self.host), conf.schema, self.host)
        self.conf = conf
        self.db = db
        self.host = self.host or (db.host if db else "")
        self.outbox = outbox if outbox is not None else (KD.outbox_default() if db is not None else None)
        self.source = "file" if db is None else ""
        self.warning = ""
        self.notice = ""

    # ---------- read ----------
    def _file_items(self) -> list[Card]:
        if not self.dir.is_dir():
            return []
        return [parse(self.root, p) for p in sorted(self.dir.glob("*/*.md"))]

    def items(self, expert: str = "") -> list[Card]:
        if self.db is None:
            return [c for c in self._file_items() if not expert or c.expert == expert]
        warn = []
        self.sync()
        try:
            rows = self.db.rows(expert)
        except (BD.Unreachable, BD.UnknownOutcome) as e:
            self.source = "cache"
            stamp = self.dir / ".synced_at"
            when = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else "never"
            warn.append(f"⚠ knowledge DB unreachable ({e}); showing the local cache (last synced: {when}), "
                        "may be stale")
            items = [c for c in self._file_items() if not expert or c.expert == expert]
        except BD.DbError as e:
            raise KnowledgeError(f"reading the knowledge DB failed: {e}") from e
        else:
            self.source = "db"
            # Re-sort by (expert, slug) in Python; ⛔ don't rely on SQL ORDER BY: the production collation orders
            # hyphens differently from Python/file-name sorting (e.g. "backlog-get-…" vs "backlogdb-…"), and
            # `gen.py` output must be byte-identical in db and file mode.
            items = sorted((from_row(r) for r in rows), key=lambda c: (c.expert, c.slug))
            if not expert:
                self._write_cache(items)      # an expert-filtered query must not overwrite the full cache
        items, overlay_warn = self._overlay(items, expert)
        warn += overlay_warn
        failed = self.outbox.failed() if self.outbox else []
        if failed:
            warn.append(f"⚠ outbox has {len(failed)} op(s) that cannot be replayed in {self.outbox.failed_dir} "
                        "(needs a human)")
        self.warning = "\n".join(w for w in [self.warning, *warn] if w)
        return items

    def _overlay(self, items: list[Card], expert_filter: str) -> tuple[list[Card], list[str]]:
        pend = self.outbox.pending() if self.outbox else []
        if not pend:
            return items, []
        by_id = {KD.card_id(c.expert, c.slug): c for c in items}
        bad = 0
        for _, op in pend:
            if expert_filter and op.get("expert") != expert_filter:
                continue
            cid = KD.card_id(op["expert"], op["slug"])
            try:
                by_id[cid] = apply_op(by_id.get(cid), op)
            except (KnowledgeError, KeyError, TypeError):
                bad += 1
        warn = [f"⚠ local outbox has {len(pend)} op(s) not yet in the DB (overlaid on this view; "
                "`bin/gideon-dev knowledge sync` to flush)"]
        if bad:
            warn.append(f"⚠ {bad} of them do not apply to the current view and will likely be rejected on replay")
        return sorted(by_id.values(), key=lambda c: (c.expert, c.slug)), warn

    def recall(self, query: str, *, expert: str = "", top: int = 5,
               embedder=None) -> list[tuple[float, Card]]:
        """Uses this Store's `items()` (not a throwaway Store from module-level `load()`) so the caller (CLI) can
        see the real `self.warning` afterwards (DB unreachable, reading the cache)."""
        return _rank(self.items(), query, expert=expert, top=top, embedder=embedder)

    def _overlay_one(self, cur: Card | None, cid: str) -> Card | None:
        """Apply this card's not-yet-flushed outbox ops to `cur` in order (`cur=None` when creating)."""
        for _, op in (self.outbox.pending() if self.outbox else []):
            if KD.card_id(op["expert"], op["slug"]) == cid:
                cur = apply_op(cur, op)
        return cur

    def get(self, expert: str, slug: str) -> Card:
        cid = KD.card_id(expert, slug)
        if self.db is not None:
            reachable, row = True, None
            try:
                self.sync()
                row = self.db.row(cid)
            except BD.DbError:
                reachable = False
            if reachable and row is not None:
                self.source = "db"
                return self._overlay_one(from_row(row), cid)
            if reachable:
                # DB reachable but no row does not mean the card doesn't exist: an unflushed add may still sit
                # in the shared outbox (sync() stops early when an earlier op can't reach the DB). Overlay the
                # outbox before concluding it is missing.
                c = self._overlay_one(None, cid)
                if c is not None:
                    self.source = "cache"
                    return c
                raise KnowledgeError(f"no knowledge card {cid}")
        hits = [c for c in self.items() if c.expert == expert and c.slug == slug]
        if not hits:
            raise KnowledgeError(f"no knowledge card {cid}")
        return hits[0]

    # ---------- cache (db mode only; refreshed from the DB, ⛔ never read back as truth to write the DB) ----------
    @staticmethod
    def _atomic_write(p: Path, body: str) -> None:
        """tmp + rename instead of `write_text()`: concurrent `knowledge` commands (several worktrees, or two
        processes) may refresh the same cache file, and a reader could see a half-written frontmatter
        (TOMLDecodeError). `rename` is atomic within one filesystem."""
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(p)

    def _git_tracked(self, rels: list[str]) -> set[str]:
        """Which of `rels` (relative to `self.root`) are still tracked by git — `_write_cache` treats those as
        "not a plain cache file, ⛔ don't delete". Rationale: during the migration a session that predates the
        "knowledge/ is not in git" change may still `git add` a card; after a pull, the stale-file cleanup would
        otherwise delete it from the working tree. Read-only; if git itself fails we treat it as "unknown",
        ⛔ this check must not become a new offline failure point."""
        import subprocess
        if not rels:
            return set()
        try:
            out = subprocess.run(["git", "-C", str(self.root), "ls-files", "-z", "--", *rels],
                                 capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return set()
        if out.returncode != 0:
            return set()
        return {p for p in out.stdout.split("\0") if p}

    def _write_cache(self, items: list[Card]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            keep = set()
            for c in items:
                d = self.dir / c.expert
                d.mkdir(parents=True, exist_ok=True)
                p = d / f"{c.slug}.md"
                keep.add(str(p.relative_to(self.dir)))
                body = render(c)
                if not p.is_file() or p.read_text(encoding="utf-8") != body:
                    self._atomic_write(p, body)
            stale = [p for p in self.dir.glob("*/*.md") if str(p.relative_to(self.dir)) not in keep]
            tracked = self._git_tracked([str(p.relative_to(self.root)) for p in stale])
            git_stale = [p for p in stale if str(p.relative_to(self.root)) in tracked]
            stale = [p for p in stale if p not in git_stale]
            warn = []
            if git_stale:
                warn.append(f"⚠ {len(git_stale)} local knowledge card(s) are not in the DB but still tracked by "
                            f"git (added via the old flow, not imported) — ⛔ not deleting; run "
                            f"`bin/gideon-dev knowledge db import` first")
            stamp = self.dir / ".synced_at"
            if stale and not stamp.is_file():
                warn.append(f"⚠ {len(stale)} local knowledge card(s) are not in the DB and this directory has "
                            f"never been synced: run `bin/gideon-dev knowledge db import` first; not deleting "
                            f"them until imported")
                self.warning = "\n".join(warn)
                return
            for p in stale:
                p.unlink()
            stamp.write_text(_now() + "\n", encoding="utf-8")
            if warn:
                self.warning = "\n".join(warn)
        except OSError as e:
            self.warning = f"⚠ failed to write the local cache: {e}"

    def _cache_one(self, c: Card) -> None:
        try:
            d = self.dir / c.expert
            d.mkdir(parents=True, exist_ok=True)
            self._atomic_write(d / f"{c.slug}.md", render(c))
        except OSError as e:
            self.warning = f"⚠ failed to write the local cache: {e}"

    def _claim(self, c: Card) -> None:
        """After writing a card (file-mode file or db-mode cache) record a claim — the commit-hygiene gate and
        the expert knowledge-sync gate (`commitgate.knowledge_sync_problems`) rely on it to know "this session
        just wrote this card"; in db mode `knowledge/<expert>/` is not in git, so the staged diff can't show it
        (same approach as backlog.save)."""
        self._claim_path(str(c.path))

    def _claim_path(self, path: str, *, now: float | None = None) -> float:
        from . import claims as CL
        from .commitgate import current_session
        import time
        t = time.time() if now is None else now
        CL.claim(self.root, current_session(), [path], now=t)
        return t

    def _refresh_claim_if_still_pending(self, path: str, root: Path) -> None:
        """Used when `sync()` flushes successfully: refresh the timestamp only if the claim is still alive (not
        consumed by a commit). `_park()` already claimed once when offline; if a commit consumed that claim
        before the flush, ⛔ do not mint a new one, or one knowledge sync could satisfy an unrelated commit.
        Uses `claims.refresh_if_present` (check + refresh under one lock), ⛔ not `is_claimed()` then `claim()`
        (racy). `root` must be `op["claimed_root"]` (the worktree that holds the claim), ⛔ not `self.root`:
        the outbox is shared across worktrees but `.rules-gate/claims` is per worktree."""
        from . import claims as CL
        CL.refresh_if_present(root, path)

    # ---------- write ----------
    def _op(self, verb: str, expert: str, slug: str, **extra) -> dict:
        return {"uid": BD.new_uid(), "verb": verb, "expert": expert, "slug": slug, "at": _now(),
                "host": self.host, **extra}

    def add(self, *, expert: str, slug: str, kind: str, title: str, summary: str, tags=(), body: str = "") -> Card:
        body = _resolve_body(body)   # empty body → template skeleton before storing (see _resolve_body)
        c = Card(slug=slug, expert=expert, kind=kind, title=title, summary=summary,
                 verified=date.today().isoformat(), tags=tuple(tags), body=body,
                 path=Path(DIR) / expert / f"{slug}.md")
        validate(c)
        if self.db is None:
            p = self.root / c.path
            if p.exists():
                raise KnowledgeError(f"{c.path} already exists — use knowledge update instead of creating another")
            p.parent.mkdir(parents=True, exist_ok=True)
            self._atomic_write(p, render(c))
            self._claim(c)
            return c
        try:
            self.get(expert, slug)
        except KnowledgeError:
            pass
        else:
            # When offline this hits the cache + outbox overlay — blocks "add the same card twice while offline".
            # Without it _park() would claim and report success, and the duplicate would only be rejected on
            # replay, after the commit had already been let through.
            raise KnowledgeError(f"{c.path} already exists — use knowledge update instead of creating another")
        op = self._op("add", expert, slug, kind=kind, title=title, summary=summary, tags=list(tags), body=body,
                      verified=c.verified)
        return self._commit_or_queue(op, c, KD.card_id(expert, slug))

    def update(self, *, expert: str, slug: str, kind: str | None = None, title: str | None = None,
              summary: str | None = None, tags=None, body: str | None = None) -> Card:
        cur = self.get(expert, slug)
        verified = date.today().isoformat()
        if self.db is None:
            new = dataclasses.replace(cur, kind=kind if kind is not None else cur.kind,
                                      title=title if title is not None else cur.title,
                                      summary=summary if summary is not None else cur.summary,
                                      tags=tuple(tags) if tags is not None else cur.tags,
                                      body=_resolve_body(body) if body is not None else cur.body,
                                      verified=verified)
            validate(new)
            self._atomic_write(self.root / new.path, render(new))
            self._claim(new)
            return new
        op = self._op("update", expert, slug, kind=kind, title=title, summary=summary,
                      tags=list(tags) if tags is not None else None,
                      body=_resolve_body(body) if body is not None else None, verified=verified)
        preview = apply_op(cur, op)       # validate against the current view first (reject / missing → fail now)
        return self._commit_or_queue(op, preview, KD.card_id(expert, slug))

    def _try_apply(self, op: dict) -> tuple[str, Card | None]:
        cid = KD.card_id(op["expert"], op["slug"])
        row = self.db.row(cid)
        cur = from_row(row) if row else None
        new = apply_op(cur, op)
        kind, _ = self.db.apply(op["uid"], row["rev"] if row else 0, to_row(new), op["verb"])
        return kind, new

    def _park(self, op: dict, why: str, preview: Card) -> Card:
        # Persist the op to the outbox first, claim only after that succeeds — ⛔ the reverse order could leave a
        # claim that lets the knowledge-sync gate pass even though outbox.put() failed and nothing was saved.
        import time
        t = time.time()
        op = {**op, "claimed_at": t, "claimed_root": str(self.root)}
        p = self.outbox.put(op)
        # Claim with the same timestamp (claimed_at) and worktree (claimed_root) stored in the op: the outbox is
        # shared across worktrees but claims are per worktree, so if replay later proves the op failed, sync()
        # can CAS-revoke exactly this claim in the right ledger instead of letting a never-saved "knowledge
        # sync" keep passing other commits within the 24h window.
        self._claim_path(str(preview.path), now=t)
        self.notice = (f"⚠ {why}; the op is queued in the local outbox ({p.name}); the next knowledge command "
                       f"flushes it first (deduplicated by op uid, never written twice), or run "
                       f"`bin/gideon-dev knowledge sync`")
        return preview

    def _outbox_lock(self):
        """Outbox-level `fcntl` file lock (one per outbox dir, shared across worktrees on the host). The consumer
        (`sync()`) and the producer (`_commit_or_queue`: decide write-online vs queue, plus `_park`'s persist +
        claim) take the same lock so neither can interleave with the other's read-outbox → decide/persist step.
        The producer only locks its own decision + write; both use one lock in `with` blocks, so no deadlock."""
        import contextlib
        import fcntl

        @contextlib.contextmanager
        def _cm():
            self.outbox.dir.mkdir(parents=True, exist_ok=True)
            with open(self.outbox.dir / ".sync.lock", "a+") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        return _cm()

    def _commit_or_queue(self, op: dict, preview: Card, cid: str) -> Card:
        """If the outbox already holds unflushed ops for this card, the new op queues behind them (⛔ no direct
        online write): otherwise a later replay of the older op would overwrite the newer value. The whole
        check + write (online or queued) runs inside `_outbox_lock()` so a concurrent `sync()` cannot change the
        queue between the check and the write."""
        if self.outbox is None:
            return self._commit(op, preview)
        with self._outbox_lock():
            if any(KD.card_id(o["expert"], o["slug"]) == cid for _, o in self.outbox.pending()):
                return self._park(op, "this card still has queued ops in the outbox; queuing to keep order",
                                  preview)
            return self._commit(op, preview)

    def _commit(self, op: dict, preview: Card) -> Card:
        for _ in range(MAX_CAS_TRIES):
            try:
                kind, new = self._try_apply(op)
            except BD.Unreachable as e:
                return self._park(op, f"knowledge DB unreachable ({e})", preview)
            except BD.UnknownOutcome as e:
                return self._park(op, f"DB write outcome unknown ({e})", preview)
            except BD.DbError as e:
                raise KnowledgeError(f"the knowledge DB rejected this write: {e}") from e
            if kind in ("applied", "dup"):
                self.source = "db"
                self._cache_one(new)
                self._claim(new)
                return new
        raise KnowledgeError(f"{op['expert']}/{op['slug']}: lost the race {MAX_CAS_TRIES} times in a row "
                             "(rev mismatch, changed elsewhere first); nothing written — re-read and retry")

    def _revoke_claim(self, op: dict, path: str) -> None:
        """The op is confirmed to have never succeeded (a real conflict, not a lost race) — revoke the optimistic
        claim made by `_park()`, ⛔ or a never-saved "knowledge sync" keeps passing other commits for 24h. Goes
        to `op["claimed_root"]` (the worktree holding the claim), ⛔ not `self.root`. CAS on the timestamp: a
        claim refreshed by another op in the meantime is left alone."""
        claimed_at, claimed_root = op.get("claimed_at"), op.get("claimed_root")
        if claimed_at is not None and claimed_root is not None:
            from . import claims as CL
            CL.release_if_unchanged(Path(claimed_root), [(path, claimed_at)])

    def sync(self) -> tuple[int, int, int]:
        """Flush the local outbox → (flushed, moved to failed, still pending). Stops when the DB is unreachable;
        retried next time. The outbox is shared by all worktrees on the host, so the whole method runs inside
        `_outbox_lock()` (same lock as the producer): the `blocked` set in `_sync_locked` only lives for one
        call, and without the lock another process could replay a later op for a card whose earlier op was just
        found to have failed."""
        if self.db is None or self.outbox is None:
            return 0, 0, 0
        with self._outbox_lock():
            return self._sync_locked()

    def _sync_locked(self) -> tuple[int, int, int]:
        ok = bad = 0
        pend = self.outbox.pending()
        blocked: set[str] = set()   # an earlier queued op for this card really failed; later ones must not replay
        for i, (p, op) in enumerate(pend):
            cid = KD.card_id(op["expert"], op["slug"])
            path = str(Path(DIR) / op["expert"] / f"{op['slug']}.md")
            if cid in blocked:
                # This op's precondition (the earlier op succeeding) is gone; replaying it would apply the change
                # to an unrelated card (e.g. someone else already created it before our queued add).
                self._revoke_claim(op, path)
                self.outbox.fail(p, op, "an earlier queued op for the same card was confirmed failed; rejecting this one too")
                bad += 1
                continue
            try:
                if self.db.applied(op["uid"]):
                    root = Path(op["claimed_root"]) if op.get("claimed_root") else self.root
                    self._refresh_claim_if_still_pending(path, root)   # outcome was unknown but it did land
                    self.outbox.done(p)
                    ok += 1
                    continue
                for _ in range(MAX_CAS_TRIES):
                    kind, new = self._try_apply(op)
                    if kind != "conflict":
                        break
                else:
                    self.warning = f"⚠ outbox replay of {op['expert']}/{op['slug']} keeps losing the race; kept for next time"
                    return ok, bad, len(pend) - i
                self._cache_one(new)
                root = Path(op["claimed_root"]) if op.get("claimed_root") else self.root
                self._refresh_claim_if_still_pending(str(new.path), root)   # flushed for real; refresh timestamp
                self.outbox.done(p)
                ok += 1
            except (BD.Unreachable, BD.UnknownOutcome):
                return ok, bad, len(pend) - i
            except (KnowledgeError, BD.SqlError, KeyError, TypeError) as e:
                # Worktrees share one outbox: two of them may both see applied(uid) == False and replay the same
                # add; the loser gets "already exists". That is a lost race, not a rejection — re-check the uid
                # before deciding, ⛔ don't move it to outbox-failed blindly.
                try:
                    already = self.db.applied(op["uid"])
                except (BD.Unreachable, BD.UnknownOutcome):
                    # The re-check itself is unreachable / unknown: we don't know whether it was applied,
                    # ⛔ so don't fail it — leave it and check next time.
                    return ok, bad, len(pend) - i
                except BD.SqlError:
                    already = False
                if already:
                    self.outbox.done(p)
                    ok += 1
                else:
                    self._revoke_claim(op, path)
                    self.outbox.fail(p, op, f"replay rejected: {e}")
                    bad += 1
                    blocked.add(cid)
        if ok or bad:
            self.notice = f"outbox replay: {ok} written to DB" + (
                f", {bad} rejected and moved to {self.outbox.failed_dir}" if bad else "")
        return ok, bad, 0


# ---------------- module-level functions (legacy callers: gen.py / expertgate.py / cli.py / tests) ----------------

def load(root: Path | None = None) -> list[Card]:
    return Store(root).items()


def _terms(text: str) -> set[str]:
    text = text.lower()
    out = set(re.findall(r"[a-z0-9_.\-]{2,}", text))
    for run in re.findall(r"[一-鿿]+", text):   # CJK runs → bigrams
        out.update(run[i:i + 2] for i in range(len(run) - 1))
        if len(run) == 1:
            out.add(run)
    return out


def _card_text(c: Card) -> str:
    return f"{c.title}\n{c.summary}\n{' '.join(c.tags)}\n{c.body}"[:2000]


def _rank(items: list[Card], query: str, *, expert: str = "", top: int = 5,
          embedder=None) -> list[tuple[float, Card]]:
    """Keyword scoring; with an embedder, blend in vectors: each normalised by its max, weighted half-and-half (so
    semantically close cards with no shared word can still rank). Any embedder exception → keyword-only result."""
    kw = _rank_keyword(items, query, expert=expert)
    if embedder is not None:
        try:
            return _blend(items, query, kw, expert, top, embedder)
        except Exception:
            pass
    return kw[:top]


def _blend(items, query, kw, expert, top, embedder):
    from . import embed as E
    pool = [c for c in items if not expert or c.expert == expert]
    if not pool:
        return []
    vecs = E.embed_cached([query] + [_card_text(c) for c in pool], embedder)
    qv = vecs[0]
    sem = {(c.expert, c.slug): max(0.0, E.cosine(qv, v)) for c, v in zip(pool, vecs[1:])}
    kmax = max((s for s, _ in kw), default=0.0) or 1.0
    kws = {(c.expert, c.slug): s / kmax for s, c in kw}
    smax = max(sem.values(), default=0.0) or 1.0
    out = []
    for c in pool:
        k = (c.expert, c.slug)
        s = 0.5 * kws.get(k, 0.0) + 0.5 * sem[k] / smax
        if s > 0:
            out.append((round(s * 100, 1), c))
    out.sort(key=lambda x: (-x[0], x[1].slug))
    return out[:top]


def _rank_keyword(items: list[Card], query: str, *, expert: str = "") -> list[tuple[float, Card]]:
    q = _terms(query)
    scored = []
    for c in items:
        if expert and c.expert != expert:
            continue
        s = (3 * len(q & _terms(c.title)) + 2 * len(q & _terms(" ".join(c.tags)))
             + 2 * len(q & _terms(c.summary)) + 1 * len(q & _terms(c.body)))
        if s:
            scored.append((float(s), c))
    scored.sort(key=lambda x: (-x[0], x[1].slug))
    return scored


def recall(query: str, *, expert: str = "", top: int = 5, root: Path | None = None) -> list[tuple[float, Card]]:
    return _rank(load(root), query, expert=expert, top=top)


def add(*, expert: str, slug: str, kind: str, title: str, summary: str, tags=(), body: str = "",
        root: Path | None = None) -> Path:
    if not SLUG_RE.match(slug):
        raise KnowledgeError("slug may only use lowercase letters, digits and hyphens")
    return Store(root).add(expert=expert, slug=slug, kind=kind, title=title, summary=summary, tags=tags,
                           body=body).path


def update(*, expert: str, slug: str, kind: str | None = None, title: str | None = None,
          summary: str | None = None, tags=None, body: str | None = None, root: Path | None = None) -> Path:
    return Store(root).update(expert=expert, slug=slug, kind=kind, title=title, summary=summary, tags=tags,
                              body=body).path


# ---------------- one-off migration (called by cli.py `knowledge db`; tables via `backlog db migrate`) ----------------

def import_plan(store: Store) -> tuple[list[Card], list[str], list[str]]:
    """Local files (the pre-migration git copy) → (to insert, ids already identical, conflict notes). Read-only."""
    todo, same, conflicts = [], [], []
    for c in store._file_items():
        cid = KD.card_id(c.expert, c.slug)
        row = store.db.row(cid)
        if row is None:
            todo.append(c)
        elif to_row(from_row(row)) == to_row(c):
            same.append(cid)
        else:
            diff = [k for k, v in to_row(c).items() if row.get(k) != v]
            conflicts.append(f"{cid}: already in DB and different (fields {', '.join(diff)}), ⛔ not overwriting")
    return todo, same, conflicts


def compare(store: Store) -> list[str]:
    """DB vs local files, row by row and field by field → differences (empty = identical)."""
    rows = {r["id"]: from_row(r) for r in store.db.rows()}
    files = {KD.card_id(c.expert, c.slug): c for c in store._file_items()}
    out = [f"{i}: only in DB" for i in sorted(rows.keys() - files.keys())]
    out += [f"{i}: only in local files" for i in sorted(files.keys() - rows.keys())]
    for i in sorted(rows.keys() & files.keys()):
        a, b = to_row(rows[i]), to_row(files[i])
        if a != b:
            out.append(f"{i}: fields differ " + ", ".join(k for k in a if a[k] != b[k]))
    return out


def cmd_db(store: Store, action: str, execute: bool = False) -> int:
    if store.db is None:
        print("⛔ file mode (no config/backlog.toml or GIDEON_BACKLOG_STORE=file); no knowledge DB to operate on")
        return 2
    if action == "status":
        n = store.db.pg.run(f"SELECT count(*) FROM {store.db.schema}.knowledge;").strip()
        print(f"host {store.host}: {n} card(s) in the knowledge DB")
        if store.outbox:
            print(f"outbox: {len(store.outbox.pending())} pending, {len(store.outbox.failed())} failed"
                  f" ({store.outbox.dir})")
        return 0
    if action == "import":
        todo, same, conflicts = import_plan(store)
        print(f"{len(todo) + len(same) + len(conflicts)} local file(s): to import {len(todo)}, "
              f"identical {len(same)}, conflicts {len(conflicts)}")
        for c in conflicts:
            print("  ⛔ " + c)
        if not execute:
            print("(plan only; add --execute to import)")
            return 1 if conflicts else 0
        for c in todo:
            kind, _ = store.db.apply(f"import:{KD.card_id(c.expert, c.slug)}", 0, to_row(c), "import")
            if kind == "conflict":
                conflicts.append(f"{KD.card_id(c.expert, c.slug)}: already in DB at import time (written "
                                 "elsewhere first), ⛔ not overwritten")
        diffs = compare(store)
        print(f"post-import comparison: {'identical' if not diffs else f'{len(diffs)} difference(s)'}")
        for d in diffs:
            print("  ⛔ " + d)
        return 1 if conflicts or diffs else 0
    diffs = compare(store)
    print(f"DB vs local files: {'identical' if not diffs else f'{len(diffs)} difference(s)'}")
    for d in diffs:
        print("  " + d)
    return 1 if diffs else 0
