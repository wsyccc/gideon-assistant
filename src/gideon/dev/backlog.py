# -*- coding: utf-8 -*-
"""Gideon's backlog (fully separate from dev-harness's work backlog).

Source of truth = `gideon.backlog` in the NAS gideon DB (connection and outbox in backlogdb.py); `planning/backlog/<id>.toml`
is only a local cache (gitignored, refreshed on every online read). No config/backlog.toml (temp test dirs) or
GIDEON_BACKLOG_STORE=file -> file mode: one file per item is the truth (legacy). Both modes share one state machine, `apply_op`.

    bin/gideon-dev backlog add --title '...' [--kind feature] [--priority P2] [--expert gideon-ha] [--feature PA-005]
                               [--card <card id> ...] [--accept '<acceptance>' ...] [--note '...'] [--depends-on bl-... ...]
    bin/gideon-dev backlog intake '<one-line request>'    # auto-split: see intake.py / docs/design/intake.md
    bin/gideon-dev backlog list [--status open,doing] [--expert gideon-ha] [--all]
    bin/gideon-dev backlog show <id>
    bin/gideon-dev backlog start|block|drop|note|cards <id> [--text '...']
    bin/gideon-dev backlog prioritize <id> --text P0     # jump the queue / set order (server queue takes by priority)
    bin/gideon-dev backlog recast <id> [--kind ops] [--expert gideon-ha] [--text 'why']   # fix a wrong kind/expert
    bin/gideon-dev backlog done <id> --evidence '<tests / commit>;实测:<result of running it where it really runs>'
    bin/gideon-dev backlog auto|manual <id>       # allow / revoke unattended auto-dispatch (dispatch queue only picks auto items)
    bin/gideon-dev backlog sync                   # replay this host's outbox, refresh the cache
    bin/gideon-dev backlog db status|migrate|import|compare [--execute]

States: open -> doing -> done (needs evidence with a qualified "实测:" (live test) segment, see `live_test_problem`) /
blocked (with reason) / dropped (with reason). Never hand-edit the log in files; always use commands, which validate and
append timestamps.

Items may link feature-card ids (`cards`): `add --card <id>`, or `backlog cards <id> --text 'a,b'` to replace the list
(comma-separated; ids must be well-formed, and the CLI rejects ids with no real `docs/features/*.md`). Open
(open/doing/blocked) items on a matched card are no longer part of the write gate's required reading (too large);
`rules.open_backlog_hint` only lists their count and ids at the end of the `context` pack. `open_items_for_card`
only reads local cache files (`planning/backlog/<id>.toml`), never the DB. See `docs/design/backlog-db.md`.

Items may `depends_on` other item ids (used by `intake.py` auto-splitting): set at `add` (each id must exist;
`Backlog.add` checks with `get()`; shape checked in `validate()`, `^bl-[0-9a-f]{8}$`, same as `backlogdb.ID_RE`).
`dispatch.next_item` skips items whose dependencies are not `done`; a `blocked`/`dropped` dependency automatically marks
this item `blocked` with the dependency named.
"""
from __future__ import annotations

import dataclasses
import re
import secrets
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .. import config as C
from . import backlogdb as BD

DIR = Path("planning") / "backlog"
KINDS = ("feature", "bug", "chore", "idea", "ops")
OPS_KIND = "ops"          # dispatch routes these to it.expert without a worktree (handled in dispatch.py)
DEV_EXPERT = "gideon-dev"
STATUSES = ("open", "doing", "blocked", "done", "dropped")
PRIORITIES = ("P0", "P1", "P2", "P3")
ACTIVE = ("open", "doing", "blocked")
CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")   # feature-card id shape (same as features._ID_RE); existence checked by the CLI

# Closing requires a live test (same as dev-harness's closing discipline): done evidence must contain a "实测:" segment =
# the result of running it where it really runs; if truly impossible, write "实测: n/a — <reason>". A segment ends at the
# next ;/；/newline. The "实测:" marker is data parsed by code (agents write it in evidence), so it stays Chinese.
# Single rule: backlog done refusal and dispatch verification (NO_EVIDENCE) both call it. Not in validate(): old items
# without the segment must stay readable.
LIVE_TEST_RE = re.compile(r"实测\s*[:：]([^;；\n]*)")
NA_RE = re.compile(r"^n\s*/\s*a[\s—–\-:：,，、(（]*(.*)$", re.I)
LIVE_TEST_MIN = 6                 # minimum non-whitespace chars of the live-test result / n/a reason
LIVE_TEST_HINT = '"实测:<result of running it where it really runs>"; if truly impossible, "实测: n/a — <reason>" (>=6 chars)'


def _chars(s: str) -> int:
    return len(re.sub(r"\s+", "", s))


def live_test_problem(evidence: str) -> str:
    """Evidence has a qualified "实测:" segment -> ""; else what is missing (for refusal text / verification failures)."""
    segs = [m.group(1).strip() for m in LIVE_TEST_RE.finditer(evidence or "")]
    if not segs:
        return f"evidence lacks a \"实测:\" (live test) segment; write {LIVE_TEST_HINT}"
    why = ""
    for seg in segs:
        na = NA_RE.match(seg)
        if na:
            if _chars(na.group(1)) >= LIVE_TEST_MIN:
                return ""
            why = f"\"实测: n/a\" must say why a live test is impossible (>={LIVE_TEST_MIN} chars)"
        elif _chars(seg) >= LIVE_TEST_MIN:
            return ""
        else:
            why = why or f"\"实测:\" segment too thin (>={LIVE_TEST_MIN} chars: where it ran, what you saw)"
    return why


class BacklogError(ValueError):
    pass


@dataclass
class Item:
    id: str
    title: str
    kind: str = "feature"
    status: str = "open"
    priority: str = "P2"
    expert: str = "gideon-dev"
    feature: str = ""
    cards: list[str] = field(default_factory=list)    # linked feature-card ids (docs/features/<id>.md); the write gate adds them to required reading
    depends_on: list[str] = field(default_factory=list)  # item ids this depends on; dispatch defers / propagates blocked
    created: str = ""
    updated: str = ""
    acceptance: list[str] = field(default_factory=list)
    notes: str = ""
    evidence: str = ""
    auto: bool = False                # True = Alex need not be present; `gideon-dev dispatch queue` may auto-dispatch it
    log: list[dict] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def dumps(it: Item) -> str:
    lines = [f"id = {_q(it.id)}", f"title = {_q(it.title)}", f"kind = {_q(it.kind)}", f"status = {_q(it.status)}",
             f"priority = {_q(it.priority)}", f"expert = {_q(it.expert)}", f"feature = {_q(it.feature)}",
             "cards = [" + ", ".join(_q(c) for c in it.cards) + "]",
             "depends_on = [" + ", ".join(_q(d) for d in it.depends_on) + "]",
             f"created = {_q(it.created)}", f"updated = {_q(it.updated)}",
             "acceptance = [" + ", ".join(_q(a) for a in it.acceptance) + "]",
             f"notes = {_q(it.notes)}", f"evidence = {_q(it.evidence)}", f"auto = {'true' if it.auto else 'false'}"]
    for e in it.log:
        lines += ["", "[[log]]", f"at = {_q(e['at'])}", f"text = {_q(e['text'])}"]
    return "\n".join(lines) + "\n"


def parse(p: Path) -> Item:
    try:
        d = tomllib.loads(p.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise BacklogError(f"{p.name}: invalid TOML: {e}") from e
    it = Item(**{k: d[k] for k in Item.__dataclass_fields__ if k in d})
    validate(it, p)
    return it


def validate(it: Item, p: Path | None = None) -> None:
    where = p.name if p else it.id
    errs = []
    if p and p.stem != it.id:
        errs.append("file name must equal id")
    if not it.title.strip():
        errs.append("missing title")
    for name, val, allowed in (("kind", it.kind, KINDS), ("status", it.status, STATUSES),
                               ("priority", it.priority, PRIORITIES)):
        if val not in allowed:
            errs.append(f"{name} must be one of {allowed}")
    exp = C.registry().expert(it.expert)
    if exp is None:
        errs.append(f"expert {it.expert} is not registered")
    elif it.kind == OPS_KIND and exp.mode != "specialist":
        # Gate by `Expert.mode`, not by name: blocking only expert=gideon-dev (dispatch.agent_for would launch an
        # ungated dev session without a worktree or git-tree checks) still let expert=gideon (mode=daily, which the
        # domain-coordination gate allows to write in any domain) bypass "ops belongs to its domain expert". ops items
        # must name a mode=specialist expert; neither daily (gideon) nor development (gideon-dev) qualifies.
        errs.append(f"kind=ops needs a domain expert (mode=specialist); {it.expert} is mode={exp.mode}"
                    " (diagnostics / operations are not its job; pick a domain expert)")
    if not isinstance(it.auto, bool):
        errs.append("auto must be true / false")
    if not isinstance(it.cards, list) or not all(isinstance(c, str) for c in it.cards):
        errs.append("cards must be a list of strings")
    elif any(not CARD_ID_RE.match(c) for c in it.cards):
        errs.append("each cards id may only contain lowercase letters / digits / - (like feature-card file names)")
    if not isinstance(it.depends_on, list) or not all(isinstance(d, str) for d in it.depends_on):
        errs.append("depends_on must be a list of strings")
    elif any(not BD.ID_RE.match(d) for d in it.depends_on):
        errs.append("each depends_on id must look like a backlog id (bl-xxxxxxxx)")
    elif it.id in it.depends_on:
        errs.append("depends_on must not contain the item itself")
    if it.status == "done" and not it.evidence.strip():
        errs.append("done requires evidence")
    if errs:
        raise BacklogError(f"{where}: " + "; ".join(errs))


def apply_op(cur: Item | None, op: dict) -> Item:
    """The only state-machine implementation: current item (None when creating) + one op -> new item (cur untouched).
    Invalid -> BacklogError. File mode, online DB writes, outbox replay and the offline overlay all call it; one rule set."""
    verb, text, now = op["verb"], op.get("text", ""), op["at"]
    if verb == "add":
        if cur is not None:
            raise BacklogError(f"{op['id']} already exists")
        it = Item(**op["item"])
        validate(it)
        return it
    if cur is None:
        raise BacklogError(f"no such backlog item {op['id']}")
    it = dataclasses.replace(cur, acceptance=list(cur.acceptance), cards=list(cur.cards), log=[dict(e) for e in cur.log])
    target = {"start": "doing", "done": "done", "block": "blocked", "drop": "dropped", "reopen": "open"}.get(verb)
    if verb in ("auto", "manual"):
        if it.status in ("done", "dropped"):
            raise BacklogError(f"{it.id} is already {it.status}; nothing to dispatch")
        it.auto = verb == "auto"
    elif verb == "note":
        if not text:
            raise BacklogError("note needs text")
    elif verb == "cards":
        if not text:
            raise BacklogError("cards needs comma-separated feature-card ids")
        it.cards = sorted({c.strip() for c in text.split(",") if c.strip()})
    elif verb == "recast":
        new_kind, new_expert = op.get("kind") or it.kind, op.get("expert") or it.expert
        if new_kind == it.kind and new_expert == it.expert:
            raise BacklogError("recast must change kind and/or expert; the given values equal the current ones")
        it.kind, it.expert = new_kind, new_expert
        if not text:
            text = f"kind={it.kind}, expert={it.expert}"
    elif verb == "prioritize":
        if text not in PRIORITIES:
            raise BacklogError(f"prioritize needs a priority in {PRIORITIES}, got {text!r}")
        if text == it.priority:
            raise BacklogError(f"{it.id} is already {text}")
        it.priority = text
    elif target is None:
        raise BacklogError(f"unknown action {verb}")
    else:
        if verb in ("block", "drop") and not text:
            raise BacklogError(f"{verb} requires a reason")
        if verb == "done":
            if not text:
                raise BacklogError(f"done requires evidence (tests / commit; {LIVE_TEST_HINT})")
            from . import backlogdedup as DD      # lazy: backlogdedup imports this module
            # judged here = same step as the write (DB mode reruns this on the latest row by rev): also catches requests merged in after the session checked
            bad = live_test_problem(text) or DD.unseen_problem(cur, text)
            if bad:
                raise BacklogError(f"done refused: {bad}")
            it.evidence = text
        if it.status in ("done", "dropped") and verb != "reopen":
            raise BacklogError(f"{it.id} is already {it.status}; reopen first")
        it.status = target
    it.updated = now
    it.log.append({"at": now, "text": f"{verb}{':' + text if text else ''}"})
    validate(it)
    return it


def sort_active(items: list[Item]) -> list[Item]:
    """Sort open items (open/doing/blocked) by priority -> status -> creation time. Shared by `Backlog.active()` and
    `dispatch.next_item` (which then checks depends_on on the same order); never reimplement it."""
    order = {p: i for i, p in enumerate(PRIORITIES)}
    return sorted((i for i in items if i.status in ACTIVE),
                  key=lambda i: (order[i.priority], ("doing", "open", "blocked").index(i.status), i.created))


def item_row(it: Item) -> dict:
    return dataclasses.asdict(it)


def from_row(row: dict) -> Item:
    it = Item(**{k: row[k] for k in Item.__dataclass_fields__ if k in row})
    validate(it)
    return it


_PARSE_CACHE: dict[tuple[str, int, int], Item | None] = {}


def _parse_cached(p: Path) -> Item | None:
    """Cache parse results by (path, mtime_ns, size): the write gate / budget check walk every file x every card, and
    without caching that is O(files x cards x items) tomllib calls (too slow with hundreds of items). Bad files cache as None."""
    try:
        st = p.stat()
    except OSError:
        return None
    key = (str(p), st.st_mtime_ns, st.st_size)
    if key not in _PARSE_CACHE:
        try:
            _PARSE_CACHE[key] = parse(p)
        except BacklogError:
            _PARSE_CACHE[key] = None
    return _PARSE_CACHE[key]


def open_items_for_card(root: Path, card_id: str) -> list[Item]:
    """Open (open/doing/blocked) items linked to this feature-card id -- reads only local cache files
    (`planning/backlog/*.toml`), never the DB (in db mode `Backlog.items()` / `_cache_one` keep them fresh). Hot path for
    the write gate (`rules.required_for`); no psql per file write. Malformed cache files are skipped (never break the
    gate); missing dir -> empty list."""
    d = root / DIR
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.toml")):
        it = _parse_cached(p)
        if it is None:
            continue
        if card_id in it.cards and it.status in ACTIVE:
            out.append(it)
    return out


MAX_CAS_TRIES = 3                     # re-read/recompute attempts when an online write loses the race (rev mismatch); then refuse, never overwrite


class Backlog:
    """config/backlog.toml under root (store = "db") -> read/write via the DB; else file mode. db / outbox injectable (tests).

    After reads check `source` (file / db / cache) and `warning` (reading cache, outbox has failed replays...); after
    writes check `notice` (queued in outbox, not in DB). The CLI and session-start injection print them; never swallow."""

    def __init__(self, root: Path | None = None, *, db: BD.Db | None = None, outbox: BD.Outbox | None = None):
        self.root = root or C.REPO_ROOT
        self.dir = self.root / DIR
        self.host = ""
        conf = None
        if db is None:
            conf = BD.load_conf(self.root)
            if conf is not None:
                from ..hostid import host_id
                self.host = host_id()
                db = BD.Db(BD.pg_for(conf, self.host), conf.schema, self.host)
        self.conf = conf
        self.db = db
        self.admin_pg: BD.Pg | None = None    # for migrate (schema owner); None -> built from conf on demand
        self.host = self.host or (db.host if db else "")
        self.outbox = outbox if outbox is not None else (BD.Outbox.default() if db is not None else None)
        self.source = "file" if db is None else ""
        self.warning = ""
        self.notice = ""
        self.last_uid = ""                    # op uid of the latest DB-mode write (set by _commit)

    # ---------- read ----------
    def _file_items(self) -> list[Item]:
        if not self.dir.is_dir():
            return []
        return [parse(p) for p in sorted(self.dir.glob("*.toml"))]

    def items(self) -> list[Item]:
        if self.db is None:
            return self._file_items()
        warn = []
        self.sync()
        try:
            rows = self.db.rows()
        except (BD.Unreachable, BD.UnknownOutcome) as e:
            self.source = "cache"
            stamp = self.dir / ".synced_at"
            when = stamp.read_text(encoding="utf-8").strip() if stamp.is_file() else "never synced"
            warn.append(f"⚠ backlog DB unreachable ({e}); showing local cache (last synced {when}), may be stale")
            items = self._file_items()
        except BD.DbError as e:
            raise BacklogError(f"reading backlog DB failed: {e}") from e
        else:
            self.source = "db"
            items = [from_row(r) for r in rows]
            self._write_cache(items)
        items, overlay_warn = self._overlay(items)
        warn += overlay_warn
        failed = self.outbox.failed() if self.outbox else []
        if failed:
            warn.append(f"⚠ outbox has {len(failed)} unreplayable ops in {self.outbox.failed_dir} (needs a human)")
        self.warning = "\n".join(w for w in [self.warning, *warn] if w)
        return items

    def _overlay(self, items: list[Item]) -> tuple[list[Item], list[str]]:
        """Overlay pending outbox ops on the view (in replay order) so offline changes show immediately; ops that do not apply are only flagged."""
        pend = self.outbox.pending() if self.outbox else []
        if not pend:
            return items, []
        by_id = {i.id: i for i in items}
        bad = 0
        for _, op in pend:
            try:
                by_id[op["id"]] = apply_op(by_id.get(op["id"]), op)
            except (BacklogError, KeyError, TypeError):
                bad += 1
        warn = [f"⚠ this host's outbox has {len(pend)} ops not yet in the DB (overlaid on the view; `bin/gideon-dev backlog sync` to replay)"]
        if bad:
            warn.append(f"⚠ {bad} of them do not apply to the current view and will likely be refused on replay")
        return sorted(by_id.values(), key=lambda i: i.id), warn

    def get(self, item_id: str) -> Item:
        """Look up one item by full id; in DB mode query that row directly instead of reading and validating the whole
        table -- a row this process's `validate()` cannot parse yet (e.g. a new kind/field written by a process on newer
        code) must not break reading an unrelated item (this once made old processes fail every read and stalled
        verification of done items). Prefix lookups (not a full id) still scan the whole table."""
        if self.db is not None and BD.ID_RE.match(item_id):
            reachable, row = True, None
            try:
                self.sync()
                row = self.db.row(item_id)
            except BD.DbError:
                reachable = False                # unreachable / unknown outcome: fall through to items()'s own fallback
            if reachable and row is not None:
                it = from_row(row)
                for _, op in (self.outbox.pending() if self.outbox else []):
                    if op["id"] == it.id:
                        it = apply_op(it, op)
                self.source = "db"
                return it
            if reachable:                        # DB reachable and the id truly does not exist; no full scan needed
                raise BacklogError(f"no unique backlog item {item_id} (0 matches)")
        hits = [i for i in self.items() if i.id == item_id or i.id.startswith(item_id)]
        if len(hits) != 1:
            raise BacklogError(f"no unique backlog item {item_id} ({len(hits)} matches)")
        return hits[0]

    def read_back(self, item_id: str) -> Item | None:
        """For read-back after writes: only the source of truth (file in file mode; that DB row in DB mode); missing -> None.
        No sync, no outbox overlay, no cache fallback -- `get()` substitutes the optimistic "cache + outbox" view when the
        DB is down, and verifying against it would report an outbox-only write as read back. Unreachable / unknown outcome
        raise `BD.DbError`; the caller (executor verify) records unknown."""
        if self.db is None:
            p = self.dir / f"{item_id}.toml"
            return parse(p) if p.is_file() else None
        row = self.db.row(item_id)
        return from_row(row) if row else None

    def op_landed(self, uid: str) -> bool:
        """Did this write's op uid really land (DB mode: check `backlog_ops`; unreachable raises). File mode writes synchronously -> True."""
        return True if self.db is None else self.db.applied(uid)

    def active(self) -> list[Item]:
        return sort_active(self.items())

    # ---------- cache (DB mode only; refreshed from the DB, never read back as truth) ----------
    def _write_cache(self, items: list[Item]) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            keep = set()
            for it in items:
                p = self.dir / f"{it.id}.toml"
                keep.add(p.name)
                body = dumps(it)
                if not p.is_file() or p.read_text(encoding="utf-8") != body:
                    p.write_text(body, encoding="utf-8")
            stale = [p for p in self.dir.glob("*.toml") if p.name not in keep]
            stamp = self.dir / ".synced_at"
            if stale and not stamp.is_file():
                # Files the DB lacks in a never-synced dir = old items not yet imported (pre-migration git files): keep them, ask to import
                self.warning = (f"⚠ {len(stale)} local item files are not in the DB and this dir was never synced: "
                                f"run `bin/gideon-dev backlog db import` first; they are kept until imported")
                return
            for p in stale:
                p.unlink()
            stamp.write_text(_now() + "\n", encoding="utf-8")
        except OSError as e:          # a failed cache write does not affect the source of truth; just warn
            self.warning = f"⚠ local cache write failed: {e}"

    def _cache_one(self, it: Item) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / f"{it.id}.toml").write_text(dumps(it), encoding="utf-8")
        except OSError as e:
            self.warning = f"⚠ local cache write failed: {e}"

    # ---------- write ----------
    def save(self, it: Item) -> Path:
        """File-mode persistence (unused in DB mode)."""
        validate(it)
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / f"{it.id}.toml"
        p.write_text(dumps(it), encoding="utf-8")
        from . import claims as CL           # claim items written by commands: another session's add -A sweeping them is blocked by the commit gate
        from .commitgate import current_session
        CL.claim(self.root, current_session(), [str(p)])
        return p

    def _op(self, verb: str, item_id: str, text: str = "", **extra) -> dict:
        return {"uid": BD.new_uid(), "verb": verb, "id": item_id, "text": text, "at": _now(), "host": self.host,
                **extra}

    def add(self, title: str, *, kind="feature", priority="P2", expert="gideon-dev", feature="", cards=(),
            depends_on=(), acceptance=(), notes="", auto=False) -> Item:
        now = _now()
        deps = list(depends_on)
        for d in deps:
            self.get(d)        # existence check (missing -> BacklogError); shape is checked by validate()
        it = Item(id="bl-" + secrets.token_hex(4), title=title, kind=kind, priority=priority, expert=expert,
                  feature=feature, cards=list(cards), depends_on=deps, created=now, updated=now,
                  acceptance=list(acceptance), notes=notes, auto=auto,
                  log=[{"at": now, "text": "created" + (", auto-dispatch allowed" if auto else "")}])
        validate(it)
        if self.db is None:
            self.save(it)
            return it
        op = self._op("add", it.id, item=item_row(it))
        op["at"] = now
        return self._commit(op, it)

    def transition(self, item_id: str, verb: str, text: str = "") -> Item:
        cur = self.get(item_id)
        op = self._op(verb, cur.id, text)
        new = apply_op(cur, op)               # validate against the current view first (refusals / bad states fail immediately)
        if self.db is None:
            self.save(new)
            return new
        return self._commit(op, new)

    def recast(self, item_id: str, *, kind: str = "", expert: str = "", text: str = "") -> Item:
        """Change an item's kind / expert (set wrong at creation, e.g. should be kind=ops); status / evidence untouched. At least one required."""
        cur = self.get(item_id)
        op = self._op("recast", cur.id, text, kind=kind, expert=expert)
        new = apply_op(cur, op)
        if self.db is None:
            self.save(new)
            return new
        return self._commit(op, new)

    def prioritize(self, item_id: str, priority: str) -> Item:
        """Change priority (the main session's way to jump the queue / set order): writes the DB; the server queue takes items in Backlog.active order."""
        cur = self.get(item_id)
        op = self._op("prioritize", cur.id, priority)
        new = apply_op(cur, op)
        if self.db is None:
            self.save(new)
            return new
        return self._commit(op, new)

    def _park(self, op: dict, why: str, preview: Item) -> Item:
        p = self.outbox.put(op)
        self.notice = (f"⚠ {why}; this op is queued in the host outbox ({p.name}); the next backlog command replays it first "
                       f"(deduped by op uid, never written twice), or run `bin/gideon-dev backlog sync`")
        return preview

    def _try_apply(self, op: dict) -> tuple[str, Item | None]:
        """Read current DB row -> recompute -> write with rev. -> ("applied"|"dup"|"conflict", new item). BacklogError / DbError propagate."""
        row = self.db.row(op["id"])
        cur = from_row(row) if row else None
        new = apply_op(cur, op)
        kind, _ = self.db.apply(op["uid"], row["rev"] if row else 0, item_row(new), op["verb"])
        return kind, new

    def _commit(self, op: dict, preview: Item) -> Item:
        self.last_uid = op["uid"]             # read-back checks by uid whether *this* op landed (op_landed); never just status / last log entry
        for _ in range(MAX_CAS_TRIES):
            try:
                kind, new = self._try_apply(op)
            except BD.Unreachable as e:
                return self._park(op, f"backlog DB unreachable ({e})", preview)
            except BD.UnknownOutcome as e:
                return self._park(op, f"DB write outcome unknown ({e})", preview)
            except BD.DbError as e:
                raise BacklogError(f"backlog DB refused this write: {e}") from e
            if kind in ("applied", "dup"):
                self.source = "db"
                self._cache_one(new)
                return new
        raise BacklogError(f"{op['id']} lost the race {MAX_CAS_TRIES} times in a row (rev mismatch, changed elsewhere); nothing written; re-read and retry")

    def sync(self) -> tuple[int, int, int]:
        """Replay this host's outbox -> (replayed, moved to failed, still pending). Stop when unreachable; retry next time."""
        if self.db is None or self.outbox is None:
            return 0, 0, 0
        import fcntl
        self.outbox.dir.mkdir(parents=True, exist_ok=True)
        with open(self.outbox.dir / ".sync.lock", "a+") as lf:   # worktrees on a host share the outbox: one replayer at a time
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                return self._sync_locked()
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def _sync_locked(self) -> tuple[int, int, int]:
        ok = bad = 0
        pend = self.outbox.pending()
        for i, (p, op) in enumerate(pend):
            try:
                if self.db.applied(op["uid"]):     # last "unknown outcome" actually landed
                    self.outbox.done(p)
                    ok += 1
                    continue
                for _ in range(MAX_CAS_TRIES):
                    kind, new = self._try_apply(op)
                    if kind != "conflict":
                        break
                else:
                    self.warning = f"⚠ outbox replay of {op['id']} keeps losing the race; kept for next time"
                    return ok, bad, len(pend) - i
                self._cache_one(new)
                self.outbox.done(p)
                ok += 1
            except (BD.Unreachable, BD.UnknownOutcome):
                return ok, bad, len(pend) - i
            except (BacklogError, BD.SqlError, KeyError, TypeError) as e:
                # Another process replaying first makes this read "already exists": re-check the uid; landed counts as success
                try:
                    already = self.db.applied(op["uid"])
                except (BD.Unreachable, BD.UnknownOutcome):
                    return ok, bad, len(pend) - i   # outcome unknown; keep it and check next time
                except BD.SqlError:
                    already = False
                if already:
                    self.outbox.done(p)
                    ok += 1
                else:
                    self.outbox.fail(p, op, f"replay refused: {e}")
                    bad += 1
        if ok or bad:
            self.notice = f"outbox replay: {ok} landed" + (f", {bad} refused and moved to {self.outbox.failed_dir}" if bad else "")
        return ok, bad, 0


# ---------------- CLI actions (cli.py only dispatches) ----------------

def cmd_sync(bl: Backlog) -> int:
    if bl.db is None:
        print("file mode (no config/backlog.toml or GIDEON_BACKLOG_STORE=file); no outbox to replay")
        return 0
    ok, bad, left = bl.sync()
    items = bl.items()
    print(f"replayed {ok}; refused {bad}; still in outbox {left}; view source {bl.source}, {len(items)} items")
    return 0 if not bad and not left and bl.source == "db" else 1


def _admin_pg(bl: Backlog) -> BD.Pg:
    if bl.admin_pg is None:
        bl.admin_pg = BD.pg_for(bl.conf, bl.host, admin=True)
    return bl.admin_pg


def import_plan(bl: Backlog) -> tuple[list[Item], list[str], list[str]]:
    """Local files (the pre-migration git copy) -> (to insert, ids already identical, conflict notes). Read-only."""
    todo, same, conflicts = [], [], []
    for it in bl._file_items():
        row = bl.db.row(it.id)
        if row is None:
            todo.append(it)
        elif item_row(from_row(row)) == item_row(it):
            same.append(it.id)
        else:
            diff = [k for k, v in item_row(it).items() if row.get(k) != v]
            conflicts.append(f"{it.id}: already in DB and different (fields {', '.join(diff)}), not overwriting")
    return todo, same, conflicts


def compare(bl: Backlog) -> list[str]:
    """Compare DB vs local files item by item, field by field -> differences (empty = identical)."""
    rows = {r["id"]: from_row(r) for r in bl.db.rows()}
    files = {i.id: i for i in bl._file_items()}
    out = [f"{i}: only in DB" for i in sorted(rows.keys() - files.keys())]
    out += [f"{i}: only in local files" for i in sorted(files.keys() - rows.keys())]
    for i in sorted(rows.keys() & files.keys()):
        a, b = item_row(rows[i]), item_row(files[i])
        if a != b:
            out.append(f"{i}: fields differ " + ", ".join(k for k in a if a[k] != b[k]))
    return out


def cmd_db(bl: Backlog, action: str, execute: bool = False) -> int:
    if bl.db is None:
        print("⛔ file mode (no config/backlog.toml or GIDEON_BACKLOG_STORE=file); no backlog DB to operate on")
        return 2
    if action == "status":
        who = bl.db.pg.run("SELECT current_user || ' @ ' || current_database() || ' · ' || split_part(version(), ' on ', 1);")
        pending, problems = BD.migrate_plan(bl.db.pg, bl.db.schema)
        print(f"host {bl.host} -> {who.strip()} (via {'ssh' if bl.db.pg.via_ssh else 'local'})")
        print(f"pending migrations: {', '.join(pending) or 'none'}" + (f"; ⛔ {'; '.join(problems)}" if problems else ""))
        if not pending:
            n = bl.db.pg.run(f"SELECT count(*) FROM {bl.db.schema}.backlog;").strip()
            print(f"backlog DB rows: {n}")
        if bl.outbox:
            print(f"outbox: {len(bl.outbox.pending())} pending, {len(bl.outbox.failed())} unreplayable ({bl.outbox.dir})")
        return 1 if problems else 0
    if action == "migrate":
        pending, problems = BD.migrate(_admin_pg(bl), execute=execute, schema=bl.db.schema)
        if problems:
            print("⛔ refusing to run: " + "; ".join(problems))
            return 2
        verb = "executed" if execute else "pending (add --execute to run)"
        print(f"{verb}: {', '.join(pending) or 'none'}")
        return 0
    if action == "import":
        todo, same, conflicts = import_plan(bl)
        print(f"local files {len(todo) + len(same) + len(conflicts)}: to import {len(todo)}, identical {len(same)}, conflicts {len(conflicts)}")
        for c in conflicts:
            print("  ⛔ " + c)
        if not execute:
            print("(plan only; add --execute to import)")
            return 1 if conflicts else 0
        for it in todo:
            kind, _ = bl.db.apply(f"import:{it.id}", 0, item_row(it), "import")
            if kind == "conflict":
                conflicts.append(f"{it.id}: already in DB at import time (written elsewhere first), not overwritten")
        diffs = compare(bl)
        print(f"post-import per-item comparison: {'identical' if not diffs else f'{len(diffs)} differences'}")
        for d in diffs:
            print("  ⛔ " + d)
        return 1 if conflicts or diffs else 0
    diffs = compare(bl)
    print(f"DB vs local files: {'identical' if not diffs else f'{len(diffs)} differences'}")
    for d in diffs:
        print("  " + d)
    return 1 if diffs else 0
