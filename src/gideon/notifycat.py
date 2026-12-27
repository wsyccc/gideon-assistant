# -*- coding: utf-8 -*-
"""Loading and parsing of the notification category table (config/notify.toml).

Every category has a tier (urgent / daily / ops) and a Feishu destination. `notify.owner_push` only accepts a
category; tier -> Bark level and destination -> channel are looked up here, callers never pick a level.
Stdlib only (external scripts can import it).
"""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TIERS = ("urgent", "daily", "ops")
_LEVELS_OK = ("passive", "active", "timeSensitive")
MODES = ("bark", "feishu")
FEISHU_TO = ("dm", "group")
BOTS = ("system", "elsa")      # system = the "Gideon System" bot (Alex only); elsa = the conversational bot (child-related messages, Alex + Sam)
# Design decision: every category must declare `kind`; the bot follows the kind, never a default.
#   life   = everyday reminders (charging, check-in success, marketplace, school, calendar, child email...) -> Elsa only;
#   system = security, Gideon software / service failures, vulnerabilities, dispatch -> "Gideon System" only.
KIND_BOT = {"life": "elsa", "system": "system"}


class NotifyConfigError(Exception):
    pass


@dataclass(frozen=True)
class Category:
    id: str
    tier: str
    expert: str
    feishu_to: str
    thread: str
    also_bark: bool
    notify_sam: bool
    bark_level: str
    title: str
    bot: str = "system"
    kind: str = "system"       # life / system (KIND_BOT); load() requires it and checks it matches bot
    channel: str = ""          # empty = follow global [channel].mode; bark / feishu = per-category override (klasso / exs already go straight to Feishu)
    evidence_paths: tuple = ()   # evidence files / dirs the system-thread diagnosis may read; recorded in notify_ctx
    bark_fallback: bool = False  # if the Feishu outlet fails before any message is sent, fall back to plain-text Bark (no duplicate push)
    chat_id: str = ""            # dedicated group: every message goes straight into this group (no DM), read back after sending
    verbatim: bool = False       # sent for a shared component: body as is (⛔ plain-language rewrite), card as is, command line checked by read-back after sending


@dataclass(frozen=True)
class Bot:
    id: str
    app_id: str
    secret_name: str
    alex_open_id: str = ""    # open_id is per-app: the one in actors.toml is Elsa's; the system bot needs its own
    alex_union_id: str = ""   # union_id is shared across apps (same developer); preferred for the system bot
    group_chat_id: str = ""    # chat_id of the "Gideon" group under this bot; empty = group-thread categories fall back to DMing Alex


@dataclass(frozen=True)
class Table:
    mode: str
    categories: dict[str, Category]
    bots: dict[str, Bot]

    def mode_for(self, c: Category) -> str:
        return c.channel or self.mode


def _path(d: Path | None) -> Path:
    from . import config as C   # lazy: external scripts only use notifyclient.push_cli and never load the registry
    return (d or C.config_dir()) / "notify.toml"


def load(d: Path | None = None) -> Table:
    p = _path(d)
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise NotifyConfigError(f"cannot read {p}: {e}") from e
    mode = (raw.get("channel") or {}).get("mode", "bark")
    if mode not in MODES:
        raise NotifyConfigError(f"channel.mode must be one of {MODES}, got {mode!r}")
    tiers = raw.get("tier") or {}
    for t in TIERS:
        if (tiers.get(t) or {}).get("bark_level") not in _LEVELS_OK:
            raise NotifyConfigError(f"tier.{t}.bark_level missing or not in {_LEVELS_OK}")
    bots: dict[str, Bot] = {}
    for bid, b in (raw.get("bot") or {}).items():
        if bid not in BOTS or not b.get("app_id") or not b.get("secret_name"):
            raise NotifyConfigError(f"bot.{bid} not in {BOTS} or missing app_id / secret_name")
        bots[bid] = Bot(id=bid, app_id=b["app_id"], secret_name=b["secret_name"],
                        alex_open_id=b.get("alex_open_id", ""), alex_union_id=b.get("alex_union_id", ""),
                        group_chat_id=b.get("group_chat_id", ""))
    missing = [b for b in BOTS if b not in bots]
    if missing:
        raise NotifyConfigError(f"[bot.*] missing {missing}")
    cats: dict[str, Category] = {}
    for row in raw.get("category") or []:
        cid = row.get("id")
        if not cid or cid in cats:
            raise NotifyConfigError(f"category id missing or duplicated: {cid!r}")
        if row.get("tier") not in TIERS:
            raise NotifyConfigError(f"category {cid}: tier not in {TIERS}")
        if row.get("feishu_to") not in FEISHU_TO:
            raise NotifyConfigError(f"category {cid}: feishu_to not in {FEISHU_TO}")
        chat = row.get("chat_id", "")
        if chat and (row["feishu_to"] != "group" or not chat.startswith("oc_") or row.get("notify_sam") or row.get("also_bark")
                     or row.get("bark_fallback")):
            raise NotifyConfigError(f"category {cid}: with chat_id, feishu_to must be group, chat_id must start with oc_, "
                                    "and notify_sam / also_bark / bark_fallback must be unset (no extra DM, no Bark fallback posing as delivered)")
        if row["feishu_to"] == "group" and not chat and not row.get("thread"):
            raise NotifyConfigError(f"category {cid}: group delivery requires a thread")
        if not row.get("expert"):
            raise NotifyConfigError(f"category {cid}: missing expert (every notification names its source expert)")
        if row.get("bot", "system") not in BOTS:
            raise NotifyConfigError(f"category {cid}: bot not in {BOTS}")
        if not isinstance(kind := row.get("kind"), str) or kind not in KIND_BOT:   # arrays / tables are config errors too, not TypeError
            raise NotifyConfigError(f"category {cid}: kind missing or not in {tuple(KIND_BOT)} (life = everyday reminders via Elsa; "
                                    "system = security / Gideon software / failures via Gideon System)")
        if row.get("bot", "system") != KIND_BOT[kind]:
            raise NotifyConfigError(f"category {cid} has kind={kind}, so bot must be \"{KIND_BOT[kind]}\""
                                    f" (got {row.get('bot', 'system')!r}; everyday reminders always go via Elsa, Gideon System only sends security / software / failures)")
        if row.get("channel", "") not in ("", *MODES):
            raise NotifyConfigError(f"category {cid}: channel not in {MODES}")
        if row.get("notify_sam") and row.get("bot", "system") != "elsa":
            raise NotifyConfigError(f"category {cid}: sending to Sam requires bot=elsa (Gideon System only messages Alex)")
        if not isinstance(row.get("verbatim", False), bool):
            raise NotifyConfigError(f"category {cid}: verbatim must be true / false")
        if row.get("verbatim") and (bad := _verbatim_problems(row)):
            raise NotifyConfigError(f"category {cid} is verbatim (sent as is, no plain-language rewrite), so it may only be a Gideon System bot DM to Alex, "
                                    f"fixed to Feishu; not allowed: {', '.join(bad)}")
        cats[cid] = Category(
            id=cid, tier=row["tier"], expert=row["expert"], feishu_to=row["feishu_to"],
            thread=row.get("thread", ""), also_bark=bool(row.get("also_bark")),
            notify_sam=bool(row.get("notify_sam")), bark_level=tiers[row["tier"]]["bark_level"],
            title=row.get("title", ""), bot=row.get("bot", "system"), kind=kind, channel=row.get("channel", ""),
            bark_fallback=bool(row.get("bark_fallback")), evidence_paths=tuple(row.get("evidence_paths") or ()),
            chat_id=chat, verbatim=bool(row.get("verbatim")))
        if cid in ALEX_DM_ONLY and (bad := alex_dm_only_problems(cats[cid])):
            raise NotifyConfigError(f"category {cid} may only be an Elsa DM to Alex (the collage contains other children's faces); not allowed: {', '.join(bad)}")
    return Table(mode=mode, categories=cats, bots=bots)


def _verbatim_problems(row: dict) -> list[str]:
    """Verbatim categories: the body skips the plain-language gate, so they may only reach the system bot's DM with Alex: no group, not Sam,
    not Elsa (family messages pass the family gate), no simultaneous Bark (also_bark). bark_fallback is allowed: Bark only if Feishu fails."""
    return [k for k, bad in (("kind≠system", row.get("kind") != "system"), ("bot≠system", row.get("bot", "system") != "system"),
                             ("feishu_to≠dm", row.get("feishu_to") != "dm"), ("chat_id", bool(row.get("chat_id"))),
                             ("notify_sam", bool(row.get("notify_sam"))), ("also_bark", bool(row.get("also_bark"))),
                             ("channel≠feishu", row.get("channel") != "feishu")) if bad]


# Categories that may only be an Elsa DM to Alex (enrollment collages contain other children's / passers-by's faces). Checked in load() and re-checked by notifyfeishu.deliver before sending.
ALEX_DM_ONLY = ("face.enroll",)


def alex_dm_only_problems(c: Category) -> list[str]:
    return [k for k, bad in (("feishu_to≠dm", c.feishu_to != "dm"), ("chat_id", bool(c.chat_id)), ("notify_sam", c.notify_sam),
                             ("also_bark", c.also_bark), ("bark_fallback", c.bark_fallback), ("bot≠elsa", c.bot != "elsa"),
                             ("channel≠feishu", c.channel != "feishu")) if bad]


def get(category: str, d: Path | None = None) -> Category:
    t = load(d)
    if category not in t.categories:
        raise NotifyConfigError(f"unregistered notification category {category!r} (config/notify.toml has: {sorted(t.categories)})")
    return t.categories[category]
