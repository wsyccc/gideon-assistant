# -*- coding: utf-8 -*-
"""Pitfall findings (modelled on a dev-harness findings store, not imported): pitfalls are indexed by feature-card
id and injected for the agent before it edits code.

- Source of truth = the NAS gideon DB table `gideon.finding` (migration 0016, reuses backlogdb.Pg); local cache
  `<state dir>/findings/all.json` (hooks read only the cache; never connect to the DB on the file-write path).
  Without `config/backlog.toml` (file mode / tests) the cache is the truth.
- Index = file -> feature card (`features.cards_for`, deterministic; never chosen by the agent) -> that feature's
  findings; only the top-k are returned.
- Read side: `note_for` feeds the pre-write hook (inject only, never block) and the `context --files` read pack.
  Write side: `receipt_problem` (a bug item can only be done after registering a finding or writing the
  "no new finding" receipt) and `second_occurrence_problem` (second occurrence of the same category in the same
  feature -> a whole-invariant test is required).
- Knowledge-card migration: pitfall -> finding (feature mapped from the files mentioned in the card body; unmapped
  ones go to `_unclassified`); other kinds stay knowledge and are indexed by feature too.
Design doc: `docs/design/findings.md`.

Receipt markers parsed from backlog evidence stay Chinese by design (shared protocol with doctor/dispatch):
`坑:gf-xxxxxxxx` = "finding: <id>", `坑: 无新坑 — <reason>` = "finding: none new — <reason>"."""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import backlogdb as BD
from . import features as F
from ..hostid import host_id

UNCLASSIFIED = "_unclassified"
STATUSES = ("verified", "hypothesis")
COLS = ("id", "feature", "title", "phenomenon", "root_cause", "category", "invariant", "guardrail", "evidence",
        "status", "backlog_id", "source_card")
TOP_K = 5
EDITABLE = frozenset({"feature", "category", "invariant", "guardrail", "evidence", "root_cause", "phenomenon", "title", "status", "backlog_id"})
NONE_RE = re.compile(r"^无新坑[\s—–\-:：,，、(（]*(.*)$")
RECEIPT_RE = re.compile(r"坑\s*[:：]([^;；\n]*)")
ID_RE = re.compile(r"\bgf-[0-9a-f]{8}\b")
TEST_RE = re.compile(r"(tests?/|test_\w+\.py|\.test\.|mutate)")
PATH_RE = re.compile(r"[\w./-]+\.(?:py|toml|sh|js|cjs|mjs|sql)\b|(?:bin|services|src|tests|config)/[\w./-]+")


class FindingError(ValueError):
    pass


@dataclass
class Finding:
    title: str
    feature: str = UNCLASSIFIED
    phenomenon: str = ""
    root_cause: str = ""
    category: str = ""
    invariant: str = ""
    guardrail: str = ""
    evidence: str = ""
    status: str = "hypothesis"
    backlog_id: str = ""
    source_card: str = ""
    id: str = field(default_factory=lambda: "gf-" + secrets.token_hex(4))

    def validate(self) -> None:
        if not self.title.strip():
            raise FindingError("a finding needs a title")
        if self.status not in STATUSES:
            raise FindingError(f"status must be one of {STATUSES}, got {self.status!r}")
        if not re.fullmatch(r"gf-[0-9a-f]{8}", self.id):
            raise FindingError(f"malformed id: {self.id}")


def state_dir() -> Path:
    return BD.state_dir() / "findings"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(f: Finding) -> dict:
    return {c: getattr(f, c) for c in COLS}


def _from(d: dict) -> Finding:
    return Finding(**{c: (d.get(c) or "") for c in COLS if c != "id"}, id=d["id"])


class Store:
    """With a DB (passed in, or configured under root) -> read/write the DB and refresh the cache after writes;
    otherwise use only the cache file. The read side can always use just the cache (`cached`)."""

    def __init__(self, root: Path | None = None, *, pg: BD.Pg | None = None, schema: str = "gideon", use_db: bool = True):
        from .. import config as C
        self.root = root or C.REPO_ROOT
        self.pg, self.schema, self.warning = pg, schema, ""
        if pg is None and use_db:
            conf = BD.load_conf(self.root)
            if conf is not None:
                self.pg, self.schema = BD.pg_for(conf, host_id(), appname="gideon-findings"), conf.schema
        self.path = state_dir() / "all.json"

    # ---------- cache ----------
    def cached(self) -> list[Finding]:
        try:
            return [_from(d) for d in json.loads(self.path.read_text(encoding="utf-8"))]
        except (OSError, ValueError, KeyError):
            return []

    def _write_cache(self, rows: list[Finding]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps([_row(f) for f in rows], ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    # ---------- read ----------
    def rows(self) -> list[Finding]:
        if self.pg is None:
            return self.cached()
        cols = ", ".join(f"'{c}', t.{c}" for c in COLS)
        try:
            out = self.pg.run(f"SELECT coalesce(jsonb_agg(jsonb_build_object({cols}) ORDER BY t.created, t.id), '[]'::jsonb) "
                              f"FROM {self.schema}.finding t;")
        except (BD.Unreachable, BD.UnknownOutcome) as e:
            self.warning = f"⚠ findings DB unreachable ({e}); reading local cache"
            return self.cached()
        rows = [_from(d) for d in json.loads(out or "[]")]
        self._write_cache(rows)
        return rows

    def get(self, fid: str) -> Finding | None:
        return next((f for f in self.rows() if f.id == fid), None)

    # ---------- write ----------
    def add(self, f: Finding) -> Finding:
        """Register one finding; read back after the DB write (not readable -> FindingError, outcome unknown, do not
        retry). Another finding of the same category in the same feature -> a whole-invariant test is required."""
        f.validate()
        existing = self.rows()
        if bad := second_occurrence_problem(f, existing):
            raise FindingError(bad)
        if self.pg is not None:
            cols = ", ".join(COLS)
            vals = ", ".join("NULL" if c == "source_card" and not f.source_card else BD.lit(getattr(f, c)) for c in COLS)
            self.pg.run(f"INSERT INTO {self.schema}.finding ({cols}) VALUES ({vals}) ON CONFLICT (id) DO NOTHING;")
            if self.get(f.id) is None:
                raise FindingError(f"{f.id} not readable after write; outcome unknown, do not write again")
        else:
            self._write_cache([*existing, f])
        return f

    def edit(self, fid: str, **fields: str) -> Finding:
        """Edit fields of a registered finding (feature / category / invariant / guardrail / evidence / root_cause /
        phenomenon / title / status); read back after the write."""
        ok = EDITABLE
        bad = set(fields) - ok
        if bad:
            raise FindingError(f"fields not editable: {sorted(bad)}")
        cur = self.get(fid)
        if cur is None:
            raise FindingError(f"no such finding: {fid}")
        new = Finding(**{**asdict(cur), **fields})
        new.validate()
        if self.pg is not None:
            sets = ", ".join(f"{k} = {BD.lit(v)}" for k, v in fields.items())
            self.pg.run(f"UPDATE {self.schema}.finding SET {sets}, updated = now() WHERE id = {BD.lit(fid)};")
            got = self.get(fid)
            if got is None or any(getattr(got, k) != v for k, v in fields.items()):
                raise FindingError(f"{fid} read-back after edit does not match; outcome unknown")
            return got
        self._write_cache([new if f.id == fid else f for f in self.cached()])
        return new

    def set_status(self, fid: str, status: str) -> Finding:
        if status not in STATUSES:
            raise FindingError(f"status must be one of {STATUSES}")
        cur = self.get(fid)
        if cur is None:
            raise FindingError(f"no such finding: {fid}")
        if self.pg is not None:
            self.pg.run(f"UPDATE {self.schema}.finding SET status = {BD.lit(status)}, updated = now() WHERE id = {BD.lit(fid)};")
            got = self.get(fid)
            if got is None or got.status != status:
                raise FindingError(f"{fid} read-back after status change does not match; outcome unknown")
            return got
        cur.status = status
        self._write_cache([cur if f.id == fid else f for f in self.cached()])
        return cur


# ---------- file -> feature ----------

def features_for(root: Path, rels: list[str], cards: list[F.Card] | None = None) -> list[str]:
    """Feature-card ids hit by these files (deduplicated, order kept). No hit never returns _unclassified (the hook
    stays quiet for files without a card)."""
    cards = F.load_cards(root) if cards is None else cards
    seen: list[str] = []
    for rel in rels:
        for c in F.cards_for(cards, rel):
            if c.id not in seen:
                seen.append(c.id)
    return seen


def _rank(rows: list[Finding]) -> list[Finding]:
    return sorted(rows, key=lambda f: (f.status != "verified",))      # verified first; stable sort keeps registration order


def _one_line(f: Finding) -> str:
    cause = (f.root_cause or f.phenomenon).strip().splitlines()[0][:90] if (f.root_cause or f.phenomenon).strip() else ""
    cat = f"[{f.category}]" if f.category else ""
    guard = f" => guardrail: {f.guardrail.strip()[:40]}" if f.guardrail.strip() else ""
    mark = "" if f.status == "verified" else "(hypothesis)"
    return f"- {f.id}{cat}{mark} {f.title.strip()[:50]}: {cause}{guard}"


def note_for(root: Path, rels: list[str], rows: list[Finding] | None = None, *, top: int = TOP_K,
             knowledge: dict | None = None) -> str:
    """Past pitfalls to read before editing these files (only hit features; at most `top` per feature plus a count;
    empty -> ""). rows defaults to the local cache."""
    feats = features_for(root, rels)
    if not feats:
        return ""
    rows = Store(root, use_db=False).cached() if rows is None else rows
    kn = _knowledge_cache() if knowledge is None else knowledge
    out: list[str] = []
    for ft in feats:
        mine = _rank([f for f in rows if f.feature == ft])
        know = kn.get(ft, [])
        if not mine and not know:
            continue
        out.append(f"## feature {ft}: {len(mine)} past findings" + (f" (showing first {top})" if len(mine) > top else ""))
        out += [_one_line(f) for f in mine[:top]]
        if know:
            out.append("  related knowledge cards: " + ", ".join(f"{k['id']}[{k['kind']}]" for k in know[:3]))
    if not out:
        return ""
    return ("# Gideon past pitfalls (findings, indexed by feature card; advisory only, details via "
            "`bin/gideon-dev findings show <id>`)\n"
            + "\n".join(out))


# ---------- write-side checks ----------

def second_occurrence_problem(new: Finding, existing: list[Finding]) -> str:
    """Another finding of the same category in the same feature = second occurrence -> the new finding's guardrail
    must point to a whole-invariant test."""
    if not new.category.strip() or new.feature == UNCLASSIFIED or new.source_card:
        return ""
    prior = [f for f in existing if f.id != new.id and f.feature == new.feature and f.category.strip() == new.category.strip()]
    if not prior:
        return ""
    if new.invariant.strip() and TEST_RE.search(new.guardrail):
        return ""
    return (f"category '{new.category}' in feature {new.feature} is a second occurrence "
            f"(existing: {', '.join(f.id for f in prior)}): write the whole invariant (--invariant) plus a guardrail "
            "pointing at that whole-invariant test (--guardrail containing tests/... or test_....py), "
            "not another point fix for this one symptom")


DOCTOR_TAG = "doctor-case:"      # marker in notes of items filed by gideon-doctor (single source; doctor.run imports it)


def receipt_problem(evidence: str, kind: str, store: Store | None = None, *, notes: str = "", item_id: str = "") -> str:
    """A done bug item's evidence must contain `坑:gf-xxxxxxxx` (actually registered) or `坑: 无新坑 — <reason, >=6
    chars>`; other kinds are not checked. Items filed by gideon-doctor (notes carry DOCTOR_TAG) exist because the
    owner was unhappy, so there is always a finding: only a registered gf-... is accepted, never "no new finding".
    With item_id, the finding's backlog_id must be this item (an unrelated old finding does not count)."""
    doctor = DOCTOR_TAG in (notes or "")
    if kind != "bug" and not doctor:
        return ""
    segs = [m.group(1).strip() for m in RECEIPT_RE.finditer(evidence or "")]
    hint = ("'坑:gf-xxxxxxxx' (register with bin/gideon-dev findings add; doctor-filed items must register one "
            "and attach a feature card)" if doctor else
            "'坑:gf-xxxxxxxx' (register with bin/gideon-dev findings add) or '坑: 无新坑 — <reason, >=6 chars>'")
    if not segs:
        return f"bug item evidence is missing the finding receipt; write {hint}"
    why = ""
    store = store or Store()
    for seg in segs:
        none = NONE_RE.match(seg)
        if none:
            if doctor:
                why = ("gideon-doctor items (filed because the owner was unhappy) do not accept '无新坑' (no new finding): "
                       "register this finding with findings add, then write '坑:gf-...'")
                continue
            if len(re.sub(r"\s+", "", none.group(1))) >= 6:
                return ""
            why = "'坑: 无新坑' (no new finding) needs a reason (>=6 chars)"
            continue
        ids = ID_RE.findall(seg)
        got = [store.get(i) for i in ids]
        if ids and all(got):
            if doctor and item_id and not any(getattr(f, "backlog_id", "") == item_id
                                              and getattr(f, "feature", UNCLASSIFIED) != UNCLASSIFIED for f in got):
                why = (f"doctor-filed items must register this finding: findings add --backlog {item_id} with a "
                       "feature card (the receipt's finding is not linked to this item / has no feature card, so the "
                       "pre-write hook cannot inject it)")
                continue
            return ""
        why = why or f"finding id in receipt {seg[:40]!r} is not registered"
    return why


# ---------- knowledge-card mapping and migration ----------

def map_text_to_feature(root: Path, text: str, cards: list[F.Card] | None = None,
                        names: dict[str, list[str]] | None = None) -> str:
    """Files mentioned in a card body (full path or basename) -> the feature-card id with most hits; none ->
    _unclassified."""
    cards = F.load_cards(root) if cards is None else cards
    if names is None:
        names = {}
        for c in cards:
            for t in c.tests:
                names.setdefault(Path(t).name, []).append(t)
        for rel in F.code_files(root):
            names.setdefault(Path(rel).name, []).append(rel)
    votes: dict[str, int] = {}
    for tok in PATH_RE.findall(text or ""):
        cands = [tok] if "/" in tok and (root / tok).exists() else names.get(Path(tok).name, [])
        for rel in cands:
            hit = {c.id for c in cards if c.matches(rel) or rel in c.tests}
            for cid in hit:                       # more specific files weigh more (shared files covered by many cards should not decide)
                votes[cid] = votes.get(cid, 0) + 1 / len(hit)
    if not votes:
        return UNCLASSIFIED
    return sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _first_para(body: str) -> str:
    for p in re.split(r"\n\s*\n", (body or "").strip()):
        if p.strip() and not p.lstrip().startswith("#"):
            return " ".join(p.split())[:300]
    return ""


def migrate_knowledge(root: Path, cards, store: Store, *, execute: bool = False, remap: bool = False) -> dict:
    """Knowledge cards -> findings (pitfall) / feature index (other kinds). Idempotent (source_card is unique;
    already migrated ones are skipped). Returns {"pitfall": n, "migrated": n, "skipped": n, "unclassified": [...],
    "index": {feature: [...]}}."""
    fcards = F.load_cards(root)
    names: dict[str, list[str]] = {}
    for c in fcards:
        for t in c.tests:
            names.setdefault(Path(t).name, []).append(t)
    for rel in F.code_files(root):
        names.setdefault(Path(rel).name, []).append(rel)
    have = {f.source_card: f for f in store.rows() if f.source_card}
    res: dict = {"pitfall": 0, "migrated": 0, "skipped": 0, "unclassified": [], "index": {}}
    for c in cards:
        cid = f"{c.expert}/{c.slug}"
        ft = map_text_to_feature(root, f"{c.title}\n{c.summary}\n{c.body}\n{' '.join(c.tags)}", fcards, names)
        if ft == UNCLASSIFIED:
            res["unclassified"].append(cid)
        if c.kind != "pitfall":
            res["index"].setdefault(ft, []).append({"id": cid, "kind": c.kind, "title": c.title})
            continue
        res["pitfall"] += 1
        if cid in have:
            res["skipped"] += 1
            if remap and execute and have[cid].feature != ft:        # mapping rule changed: re-attach the feature only, leave other fields
                store.edit(have[cid].id, feature=ft)
                res["remapped"] = res.get("remapped", 0) + 1
            continue
        if execute:
            store.add(Finding(title=c.title, feature=ft, phenomenon=c.summary, root_cause=_first_para(c.body),
                              evidence=f"knowledge/{cid}.md", status="verified" if c.verified else "hypothesis",
                              source_card=cid))
        res["migrated"] += 1
    if execute:
        _write_knowledge_cache(res["index"])
    return res


def _knowledge_cache() -> dict:
    try:
        return json.loads((state_dir() / "knowledge_index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_knowledge_cache(index: dict) -> None:
    p = state_dir() / "knowledge_index.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------- nightly snapshot export (NAS ~/memory/personal/gideon/findings/) ----------

def render_snapshot(rows: list[Finding]) -> dict[str, str]:
    """{file name: markdown}: one page per feature (title + one-line root cause; details in the DB) + a README index."""
    by: dict[str, list[Finding]] = {}
    for f in rows:
        by.setdefault(f.feature, []).append(f)
    pages = {}
    for ft, fs in sorted(by.items()):
        body = [f"# findings: {ft} ({len(fs)})", f"Exported {_now()}; source of truth is gideon.finding in the NAS gideon DB. "
                "Do not edit by hand.", ""]
        for f in _rank(fs):
            body.append(_one_line(f))
            if f.invariant.strip():
                body.append(f"  - violated invariant: {f.invariant.strip()}")
            if f.evidence.strip():
                body.append(f"  - evidence: {f.evidence.strip()}" + (f"; backlog {f.backlog_id}" if f.backlog_id else ""))
        pages[f"{ft}.md"] = "\n".join(body) + "\n"
    pages["README.md"] = "# Gideon findings index\n\n" + "\n".join(
        f"- [{ft}]({ft}.md): {len(fs)}" for ft, fs in sorted(by.items())) + f"\n\n{len(rows)} total, exported {_now()}\n"
    return pages


def export_snapshot(rows: list[Finding], run, dest: str = "~/memory/personal/gideon/findings") -> list[str]:
    """Write to the NAS via run(cmd, data)->(rc, out, err) (= sessions.archive.ssh_runner("nas")) and compare on
    read-back; returns the files written."""
    pages = render_snapshot(rows)
    rc, _, err = run(f"mkdir -p {dest}", b"")
    if rc:
        raise FindingError(f"creating the directory on the NAS failed: {err[:120]}")
    for name, text in pages.items():
        data = text.encode("utf-8")
        rc, _, err = run(f"cat > {dest}/{name}", data)
        if rc:
            raise FindingError(f"writing {name} failed: {err[:120]}")
        rc, out, err = run(f"cat {dest}/{name}", b"")
        if rc or out != text:
            raise FindingError(f"{name} read-back does not match; outcome unknown")
    return sorted(pages)
