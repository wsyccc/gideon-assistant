# -*- coding: utf-8 -*-
"""Inbox secretary · source plugin contract and config validation (bl-619e6951, manual docs/design/inbox.md).

A plugin = module `gideon.inbox.sources.<plugin>` declaring:
- `MODES`: supported fetch modes (poll / push); `CAN_REPLY`: can this source reply; `REPLY_VIA`: allowed reply channels (registered capability ids).
- `poll(src, state, ctx) -> Batch`: read new messages from the last watermark (state); read-only, ⛔ no sending of any kind.
Each [[source]] in `config/inbox.toml` is the single source of truth; `validate` reconciles it with plugin declarations, actors accounts and machine / capability registration.
"""
from __future__ import annotations

import hashlib
import importlib
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import ModuleType

from ..config import Registry
from ..core import identity as ID
from . import scrub as S

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config" / "inbox.toml"
FETCH = ("poll", "push")
ACCESS = ("read", "reply")
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,40}")
MIN_RETAIN = 30
EXT_MAX = 300


class InboxError(RuntimeError):
    pass


class SourceError(RuntimeError):
    """Plugin cannot read (stored mail file gone / cannot connect / login refused): this source fails this round, others carry on."""


@dataclass(frozen=True)
class Source:
    id: str
    plugin: str
    title: str
    fetch: str
    access: str
    reply_via: str
    account_kind: str
    account: str
    scrub: tuple[str, ...]
    runs_on: str
    retain_days: int
    enabled: bool = True
    opts: dict = field(default_factory=dict, hash=False, compare=False)


@dataclass
class Msg:
    """One message handed over by a plugin (the core redacts / assigns direction / truncates). sender_actor = person recognized from the sending account (actors id), None if unrecognized;
    sender = display name / address as is (reference only). ref = how to find the original."""
    ext_id: str
    sent_at: datetime
    thread: str = ""
    sender: str = ""
    sender_actor: str | None = None
    participants: tuple[str, ...] = ()
    subject: str = ""
    body: str = ""
    attachments: list = field(default_factory=list)
    ref: dict = field(default_factory=dict)


@dataclass
class Batch:
    msgs: list[Msg]
    state: dict                     # new watermark; saved only after a successful write
    note: str = ""


@dataclass
class Ctx:
    reg: Registry
    now: datetime
    state_dir: Path
    deps: dict = field(default_factory=dict)       # tests inject fake IMAP / pg / config

    def owner(self, src: Source) -> str | None:
        a = ID.account_actor(self.reg, src.account_kind, src.account)
        return a.id if a is not None else None

    def account(self, kind: str, aid: str) -> str | None:
        """Registered owner of an account id of some kind (actors.toml [[account]]); unregistered → None (⛔ no guessing by name)."""
        a = ID.account_actor(self.reg, kind, aid)
        return a.id if a is not None else None

    def mail_actor(self, addr: str) -> str | None:
        """Who one side of a mail is: the address only (a mailbox of Alex signed with Sam's name → still Alex); ⛔ the display name plays no part."""
        a = ID.mail_actor(self.reg, addr)
        return a.id if a is not None else None

    def actor_named(self, name: str) -> str | None:
        """Speaker of a Feishu bot session: the actor name the bot writes after identifying the person by principal (Alex / Sam) → actor id; anything else → None."""
        n = (name or "").strip()
        a = next((x for x in self.reg.actors if x.name == n), None)
        return a.id if a is not None else None


# ---------------------------------------------------------------- Config

def load_conf(path: Path | None = None) -> dict:
    try:
        return tomllib.loads((path or CONFIG).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise InboxError(f"cannot read source registry {path or CONFIG}: {type(e).__name__}") from e


def sources(conf: dict) -> list[Source]:
    store = conf.get("store") or {}
    out = []
    for s in conf.get("source") or []:
        try:
            out.append(Source(id=str(s["id"]), plugin=str(s["plugin"]), title=str(s.get("title", "")), fetch=str(s["fetch"]),
                              access=str(s["access"]), reply_via=str(s.get("reply_via", "")),
                              account_kind=str(s["account_kind"]), account=str(s["account"]).strip().lower(),
                              scrub=tuple(str(x) for x in s.get("scrub", ())), runs_on=str(s["runs_on"]),
                              retain_days=int(s.get("retain_days", store.get("retain_days", 400))),
                              enabled=bool(s.get("enabled", True)), opts=dict(s.get("opts") or {})))
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            sid = s.get("id", "?") if isinstance(s, dict) else "?"
            raise InboxError(f"source registry has the wrong shape ({sid}): {type(e).__name__} {e}") from e
    return out


def plugin(name: str) -> ModuleType:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name or ""):
        raise InboxError(f"invalid plugin name: {name!r}")
    try:
        return importlib.import_module(f"gideon.inbox.sources.{name}")
    except ModuleNotFoundError as e:
        raise InboxError(f"no plugin {name}") from e


def validate(srcs: list[Source], reg: Registry) -> list[str]:
    """Reconcile config ↔ plugin declarations ↔ actors accounts ↔ machine registry ↔ capability registry; empty = OK."""
    errs: list[str] = []
    seen: set[str] = set()
    machines = {m.id for m in reg.machines}
    caps = {c.id for c in reg.capabilities}
    for s in srcs:
        tag = f"source {s.id}"
        if not ID_RE.fullmatch(s.id):
            errs.append(f"{tag}: id may only use lowercase letters, digits and -")
        if s.id in seen:
            errs.append(f"{tag}: duplicate id")
        seen.add(s.id)
        try:
            p = plugin(s.plugin)
        except InboxError as e:
            errs.append(f"{tag}: {e}")
            continue
        if not callable(getattr(p, "poll", None)):
            errs.append(f"{tag}: plugin {s.plugin} has no poll()")
        if s.fetch not in FETCH or s.fetch not in getattr(p, "MODES", ()):
            errs.append(f"{tag}: fetch={s.fetch} is not among what plugin {s.plugin} supports {getattr(p, 'MODES', ())}")
        if s.access not in ACCESS:
            errs.append(f"{tag}: access must be one of {ACCESS}")
        elif s.access == "read" and s.reply_via:
            errs.append(f"{tag}: a read-only source cannot set reply_via")
        elif s.access == "reply":
            if not getattr(p, "CAN_REPLY", False):
                errs.append(f"{tag}: plugin {s.plugin} cannot reply (CAN_REPLY = False), access must be read")
            elif s.reply_via not in getattr(p, "REPLY_VIA", ()):
                errs.append(f"{tag}: reply_via={s.reply_via!r} is not among what plugin {s.plugin} allows {getattr(p, 'REPLY_VIA', ())}")
            elif s.reply_via not in caps:
                errs.append(f"{tag}: reply_via={s.reply_via} is not a registered capability")
        bad = [r for r in s.scrub if r not in S.RULES]
        if bad:
            errs.append(f"{tag}: unknown redaction rule {bad}")
        miss = [r for r in S.REQUIRED if r not in s.scrub]
        if miss:
            errs.append(f"{tag}: redaction rules must include {miss}")
        if s.runs_on not in machines:
            errs.append(f"{tag}: runs_on={s.runs_on} is not a registered machine")
        if ID.account_actor(reg, s.account_kind, s.account) is None:
            errs.append(f"{tag}: account {s.account_kind}:{s.account} has no owner registered in config/actors.toml [[account]]")
        if s.retain_days < MIN_RETAIN:
            errs.append(f"{tag}: retain_days must be at least {MIN_RETAIN}")
    return errs


def load(path: Path | None = None, reg: Registry | None = None) -> tuple[list[Source], dict]:
    """Read and validate; raises InboxError listing all problems if not OK."""
    from ..config import registry
    conf = load_conf(path)
    srcs = sources(conf)
    errs = validate(srcs, reg if reg is not None else registry())
    if errs:
        raise InboxError("source registry validation failed:\n  - " + "\n  - ".join(errs))
    return srcs, conf


# ---------------------------------------------------------------- one message → table row

def aware(t: datetime) -> datetime:
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def parse_time(v, fallback: datetime) -> datetime:
    """ISO / RFC 2822 / epoch → timezone-aware time; fallback if unparseable (⛔ never drop the message). No timezone = UTC (Klasso createDate is UTC)."""
    if isinstance(v, datetime):
        return aware(v)
    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
        return datetime.fromtimestamp(float(v), timezone.utc)
    s = str(v or "").strip()
    if not s:
        return fallback
    try:
        return aware(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        pass
    try:
        return aware(parsedate_to_datetime(s))
    except (TypeError, ValueError, IndexError):
        return fallback


_SUBJ_PREFIX = re.compile(r"^\s*(?:(?:re|fw|fwd|aw|sv|回复|答复|转发)\s*(?:\[\d+\])?\s*[:：]\s*)+", re.I)


def subject_thread(subject: str) -> str:
    """Thread mail without References (stored Hotmail) by subject: strip Re: / Fwd: / 回复: prefixes, normalize whitespace, lowercase."""
    s = " ".join(_SUBJ_PREFIX.sub("", subject or "").split()).lower()
    return f"subj:{s}" if s else ""


def header_thread(message_id: str, in_reply_to: str = "", references: str = "", subject: str = "") -> str:
    """Mail with headers: first of References (root of the thread) → In-Reply-To → own Message-ID (the first mail is the root; replies' References point back to it)."""
    refs = (references or "").split()
    return refs[0] if refs else ((in_reply_to or "").strip() or (message_id or "").strip() or subject_thread(subject))


def ext_key(v: str) -> str:
    """Dedup key: overlong ones keep a prefix + hash of the whole string (⛔ no plain truncation: two with the same prefix would count as one)."""
    k = str(v or "").replace("\x00", "").strip()
    if len(k) <= EXT_MAX:
        return k
    return k[:EXT_MAX - 25] + "#" + hashlib.sha256(k.encode()).hexdigest()[:24]


def row(src: Source, owner: str | None, m: Msg, *, max_body: int = 20000, fetched: datetime | None = None) -> dict:
    """Plugin message → table row: redact (body / subject), direction (sender = owner → out), dedup participants, length limits."""
    ext = ext_key(m.ext_id)
    if not ext:
        raise InboxError(f"message from source {src.id} has no ext_id")
    body = S.apply(src.scrub, m.body or "")
    if len(body) > max_body:
        body = body[:max_body] + "…〔truncated〕"
    seen, parts = set(), []
    for p in m.participants:
        k = str(p or "").strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            parts.append(k)
    att = []
    for a in (m.attachments or []):
        if isinstance(a, dict):
            x = {k: a.get(k) for k in ("name", "type", "size") if a.get(k) is not None}
            if "name" in x:
                x["name"] = S.apply(src.scrub, str(x["name"]))[:300]       # attachment names may carry codes / account numbers too
            att.append(x)
    # thread is redacted too: Hotmail threads are built from the subject ("Your code is 123456"); ext_id is the dedup key, ⛔ unchanged (just an id from the source)
    return {"source": src.id, "account": src.account, "ext_id": ext, "thread": S.apply(src.scrub, str(m.thread or ""))[:500],
            "direction": "out" if owner is not None and m.sender_actor == owner else "in",
            "sender": S.apply(src.scrub, str(m.sender or ""))[:300], "sender_actor": m.sender_actor, "owner_actor": owner,
            "participants": parts[:50], "subject": S.apply(src.scrub, m.subject or "")[:500], "body": body,
            "attachments": att, "ref": dict(m.ref or {}), "sent_at": aware(m.sent_at),
            "fetched_at": fetched or datetime.now(timezone.utc)}
