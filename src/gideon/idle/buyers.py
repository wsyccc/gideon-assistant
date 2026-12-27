# -*- coding: utf-8 -*-
"""Buyer conversations and sales (design: docs/design/idle-buyers.md): Muse replies to buyers on Marketplace, Gideon guards.

Division of labor: Muse acts (replies to buyers / marks sold); Gideon guards via public MCP tools and `muse.chat`:
- Guardrails (code): decisions Muse needs (counter-offer / meeting time and place / listing price change / mark sold) go through `ask_owner` / `record_sale` into
  `gideon.idle_ask`, and a Lark card with buttons asks the owner; **amounts below the floor are declined by code** (decided_by=floor; the owner can flip it to approve on the card);
  the owner's decision is relayed to Muse via `muse.chat` (`relay_prompt`, never with the floor number). A sale is recorded only after mark-sold is approved (listed -> sold,
  buyer / price / time / pickup method into draft.sale); then Muse is told to mark it sold on Marketplace, and after read-back a sale card goes to the owner.
- Guardrails (Muse settings): standing rules include the configured pickup address, scrub before sending, check_floor for offers and ask_owner for decisions; sent once per version.
- Periodic conversation reading: `inbox_prompt` asks Muse for new buyer messages per listing and its replies (fixed KEY: format, parsed by code), deduplicated by signature into
  `gideon.idle_convo`; only new ones are pushed; those with an action are listed separately.
All phone operations go through Deps (real device = cli.publish_deps: muse.chat executor + peek); tests inject fakes.
Owner-facing cards, toasts and relay-failure reasons are Chinese by design; prompts to Muse are English."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..dev.backlogdb import lit
from . import keepalive_assistant as A
from . import publish as P
from . import scrub as S
from .draft import card, md
from .store import Conflict, IdleError, Store, UnknownWrite

KINDS = {"concession": "让价", "meetup": "约时间地点", "price_change": "改广告价", "mark_sold": "标记已售", "other": "其它",
         "keepalive_price": "降价建议"}   # keepalive_price = a price drop proposed by Gideon itself (idle/keepalive.py); not in the MCP enum
NEED_AMOUNT = ("concession", "price_change", "mark_sold", "keepalive_price")
FLOOR_KINDS = ("concession", "price_change", "mark_sold", "keepalive_price")     # amount below the floor -> declined by code (owner can override)
RELAY_TRIES = 4           # max explicit executor failures relaying to Muse; afterwards a card tells the owner to tell Muse directly
# Relaying a price change hits Muse's approval sheet: the amount the owner approved is the new list price -> tap allow ourselves after
# muse.approve kind=price verifies it (item + new price); mismatch / unrecognized -> send the owner an approval card, ⛔ never auto-allow
APPROVE_KINDS = ("keepalive_price", "price_change")
APPROVE_MAX = 2           # max automatic allow taps per confirmation request (Muse popping another after allow = abnormal, hand to the owner)
APPROVE_CALLS = 6         # max muse.approve calls per confirmation request (including failed taps / no sheet on screen)
APPROVE_TRIES = 3         # max explicit executor failures tapping a sheet (phone busy not counted)
AFTER_ALLOW_WAIT = timedelta(hours=2)   # how long to keep looking back for Muse's reply after tapping allow (or finding the sheet already gone)
INBOX_GAP = timedelta(hours=2)
INBOX_HOURS = (8, 22)     # local hours between which conversations are read (each read wakes and unlocks the phone)
INBOX_WAIT = timedelta(hours=6)   # max look-back after the read-conversations message was sent (Muse awaiting approval / incomplete)
INBOX_SINCE = timedelta(hours=24)
INBOX_LEGACY_SINCE = timedelta(days=30)   # how far back to ask when migrating old state (only a global last_ok)
INBOX_BATCH = 8           # items asked per Muse question (keep the prompt short); the rest rotate, each item keeps its own since
HOME_TZ = ZoneInfo("America/Vancouver")
CONVO_KEYS = ("ITEM", "BUYER_SAID", "BUYER", "MUSE_REPLIED", "ACTION")
_CKEY = re.compile(r"(?<![A-Za-z_])\**(" + "|".join(CONVO_KEYS) + r")\**\s*:\s*\**", re.I)
_SOLD_RE = re.compile(r"SOLD_MARKED\W{0,3}\s*:?\s*\**\s*(yes|done|true)", re.I)
_BUYER_THREAD = re.compile(r"[A-Za-z0-9_-]{3,80}")

def buyer_rules() -> str:
    return ("Hi Muse, this is Gideon with updated standing rules for Alex's Facebook Marketplace listings. "
            f"For ads and ordinary pickup questions say: {S.pickup_line()} This replaces all earlier address guidance. "
            "If the ad gives a different pickup area, ask Alex. Never share street addresses in an ad or ordinary reply. "
            "Only a new OWNER DECISION approving a meetup and giving a private pickup address allows sharing it, "
            "only in the exact approved buyer's existing private thread for that item. If you cannot identify it uniquely, stop. "
            "Run scrub_outbound on every draft before sending. For the approved meetup only, pass ask_id, item_id and the "
            "active private Messenger thread ID as buyer_thread, plus the exact buyer name. If not clean, do not send. "
            "Never share unit numbers, postal codes, phone numbers, "
            "emails or whether anyone is in. For offers below asking, run check_floor and politely decline if not satisfied; "
            "never reveal a minimum. Use ask_owner for concessions, meetups, price changes and marking sold. Provide item_id, "
            "kind, buyer name, original Messenger buyer_thread and pickup time/place for meetups, amount_cad if relevant and a summary. "
            "Wait for an OWNER DECISION before agreeing. Reply RULES OK without calling tools for this message.")


def rules_version(rules: str) -> str:
    return hashlib.sha256(rules.encode()).hexdigest()[:8]


_AUTOCAP = re.compile(r"([.!?]\s+)([a-z])")


def app_safe(t: str) -> str:
    """The Meta AI app's input box auto-edits text ("idle-... from" read back as "idle-... From": capitalized after ellipses / periods),
    which makes muse.chat's input read-back gate refuse to send. Pre-apply the app's rules before sending: ellipsis -> period, lowercase after sentence-ending punctuation -> uppercase."""
    t = re.sub(r"\.{2,}", ".", t)
    return _AUTOCAP.sub(lambda m: m.group(1) + m.group(2).upper(), t)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _money(v) -> str:
    return f"{float(v):g}"


def _iso(v) -> datetime:
    d = datetime.fromisoformat(str(v))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ---------------- tables ----------------

ASK_COLS = ("id", "key", "item_id", "kind", "summary", "buyer", "amount_cad", "pickup", "status", "decided_by", "relay",
            "card_mid", "created", "decided", "rev")
CONVO_COLS = ("sig", "item_id", "item_title", "buyer", "buyer_said", "muse_replied", "action", "request_id", "pushed_mid",
              "seen")


@dataclass
class Asks:
    """`gideon.idle_ask` + `gideon.idle_convo` (migration 0021). Every write has WHERE on the old status / rev; 0 rows -> Conflict; read back after writing."""
    pg: object
    schema: str = "gideon"

    @classmethod
    def of(cls, store: Store) -> "Asks":
        return cls(store.pg, store.schema)

    def _q(self, table: str, cols: tuple, where: str, order: str) -> list[dict]:
        obj = ", ".join(f"'{c}', t.{c}" for c in cols)
        sql = (f"SELECT coalesce(jsonb_agg(jsonb_build_object({obj}) ORDER BY t.{order}), '[]'::jsonb) "
               f"FROM {self.schema}.{table} t{where};")
        return json.loads(self.pg.run(sql) or "[]")

    def get(self, ask_id: str) -> dict | None:
        got = self._q("idle_ask", ASK_COLS, f" WHERE t.id = {lit(ask_id)}", "created")
        return got[0] if got else None

    def by_key(self, key: str) -> dict | None:
        got = self._q("idle_ask", ASK_COLS, f" WHERE t.key = {lit(key)}", "created")
        return got[0] if got else None

    def list(self, where: str = "") -> list[dict]:
        return self._q("idle_ask", ASK_COLS, f" WHERE {where}" if where else "", "created")

    def latest_meetup(self, item_id: str) -> str:
        return self.pg.run(
            f"SELECT id FROM {self.schema}.idle_ask WHERE item_id = {lit(item_id)} "
            "AND kind = 'meetup' AND status = 'approved' AND decided_by = 'alex' "
            "ORDER BY decided DESC NULLS LAST, id DESC LIMIT 1;"
        ).strip()

    def add(self, *, key: str, item_id: str, kind: str, summary: str, buyer: str = "", amount: float | None = None,
            pickup: str = "", buyer_thread: str = "", status: str = "pending", decided_by: str = "") -> tuple[dict, bool]:
        """-> (row, created now?). Same key already exists -> returned as-is (replays don't create duplicates)."""
        aid = "ask-" + secrets.token_hex(4)
        amt = "NULL" if amount is None else f"{float(amount):.2f}"
        decided = "now()" if status != "pending" else "NULL"
        relay = {"state": "todo", "tries": 0} if status != "pending" else {}
        if buyer_thread:
            relay["buyer_thread"] = buyer_thread
        out = self.pg.run(
            f"INSERT INTO {self.schema}.idle_ask (id, key, item_id, kind, summary, buyer, amount_cad, pickup, status, "
            f"decided_by, decided, relay) VALUES ({lit(aid)}, {lit(key)}, {lit(item_id)}, {lit(kind)}, {lit(summary)}, "
            f"{lit(buyer)}, {amt}, {lit(pickup)}, {lit(status)}, {lit(decided_by)}, {decided}, "
            f"{lit(json.dumps(relay))}::jsonb) ON CONFLICT (key) DO NOTHING RETURNING id;").strip()
        row = self.by_key(key)
        if not row:
            raise UnknownWrite(f"confirmation request not read back after write (key {key}); outcome unknown, do not recreate")
        return row, out == aid

    def update(self, row: dict, *, expect_status: tuple = (), **fields) -> dict:
        """Update against the rev read (someone changed it first -> Conflict, nothing written). fields: status / decided_by / relay / card_mid."""
        sets = ["rev = rev + 1"]
        for k, v in fields.items():
            if k == "relay":
                sets.append(f"relay = {lit(json.dumps(v, ensure_ascii=False))}::jsonb")
            elif k in ("status", "decided_by", "card_mid"):
                sets.append(f"{k} = {lit(v)}")
            else:
                raise IdleError(f"confirmation request field {k} may not be changed")
        if "status" in fields:
            sets.append("decided = now()")
        st = "".join(f" AND status = {lit(s)}" for s in expect_status[:1])
        if len(expect_status) > 1:
            st = " AND status IN (" + ", ".join(lit(s) for s in expect_status) + ")"
        out = self.pg.run(f"UPDATE {self.schema}.idle_ask SET {', '.join(sets)} WHERE id = {lit(row['id'])} "
                          f"AND rev = {int(row['rev'])}{st} RETURNING rev;").strip()
        if not out:
            raise Conflict(f"confirmation request {row['id']} was changed by someone else first; nothing written")
        got = self.get(row["id"])
        if not got or any(got.get(k) != v for k, v in fields.items()):
            raise UnknownWrite(f"confirmation request {row['id']} read-back mismatch after write; outcome unknown, do not rerun")
        return got

    # -- conversation summaries --
    def add_convos(self, rows: list[dict], rid: str) -> list[str]:
        """-> signatures newly stored this time (already-seen ones don't count; only new ones are pushed)."""
        new = []
        for r in rows:
            out = self.pg.run(
                f"INSERT INTO {self.schema}.idle_convo (sig, item_id, item_title, buyer, buyer_said, muse_replied, action, "
                f"request_id) VALUES ({lit(r['sig'])}, {lit(r.get('item_id', ''))}, {lit(r.get('item', ''))}, "
                f"{lit(r.get('buyer', ''))}, {lit(r.get('said', ''))}, {lit(r.get('replied', ''))}, "
                f"{lit(r.get('action', ''))}, {lit(rid)}) ON CONFLICT (sig) DO NOTHING RETURNING sig;").strip()
            if out:
                new.append(r["sig"])
        return new

    def unpushed(self) -> list[dict]:
        return self._q("idle_convo", CONVO_COLS, " WHERE t.pushed_mid = ''", "seen")

    def mark_pushed(self, sigs: list[str], mid: str) -> None:
        if sigs:
            self.pg.run(f"UPDATE {self.schema}.idle_convo SET pushed_mid = {lit(mid)} WHERE sig IN "
                        f"({', '.join(lit(s) for s in sigs)}) AND pushed_mid = '';")


# ---------------- creating confirmation requests (used by ask_owner / record_sale) ----------------

def floor_of(it: dict) -> float | None:
    f = it.get("floor_cad")
    if f is None:
        f = (it.get("draft") or {}).get("floor_cad")
    return None if f is None else float(f)


def ask(store: Store, it: dict, *, kind: str, summary: str, buyer: str = "", amount: float | None = None,
        pickup: str = "", buyer_thread: str = "") -> tuple[dict, bool]:
    """Create a confirmation request (identical replays return the same one). Amount below floor -> code sets declined (decided_by=floor), to be relayed to Muse as a decline.
    The floor number only appears on the owner's card, never returned to Muse."""
    if kind not in KINDS:
        raise IdleError(f"kind must be one of {'/'.join(KINDS)}")
    if kind in NEED_AMOUNT and amount is None:
        raise IdleError(f"{kind} requires amount_cad")
    if amount is not None and not 0 <= float(amount) <= 1_000_000:
        raise IdleError("amount out of range")
    if kind == "mark_sold" and it["status"] != "listed":
        raise IdleError(f"{it['id']} is {it['status']}; only listed items can be marked sold")
    if buyer_thread and (kind != "meetup" or not _BUYER_THREAD.fullmatch(buyer_thread) or not _meetup_buyer({"buyer": buyer})):
        raise IdleError("sending the address privately for a meetup requires the buyer's full display name and the original Messenger thread ID")
    terms = [it["id"], kind, summary.strip(), buyer.strip(), None if amount is None else round(float(amount), 2), pickup.strip()]
    if buyer_thread:
        terms.extend((buyer_thread, _pickup_version(S.deal_pickup())))
    raw = json.dumps(terms, ensure_ascii=False)
    key = f"{it['id']}:{hashlib.sha256(raw.encode()).hexdigest()[:20]}"
    floor = floor_of(it)
    below = kind in FLOOR_KINDS and amount is not None and floor is not None and float(amount) < floor
    return Asks.of(store).add(key=key, item_id=it["id"], kind=kind, summary=summary.strip(), buyer=buyer.strip(),
                              amount=amount, pickup=pickup.strip(), buyer_thread=buyer_thread, status="declined" if below else "pending",
                              decided_by="floor" if below else "")


# ---------------- cards ----------------

def _btn(a: dict, act: str, label: str, kind: str = "default", *, address: str = "") -> dict:
    value = {"idle": a["item_id"], "act": act, "ask": a["id"], "st": a["status"]}
    if act == "ask_yes" and address:
        value["pickup_version"] = _pickup_version(address)
    return {"tag": "button", "type": kind, "text": {"tag": "plain_text", "content": label}, "value": value}


def _pickup_version(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()


def listed_price(it: dict) -> float | None:
    """Current list price: latest status check reading (follows external price changes) > read-back-verified price change > listing read-back > final draft > draft.
    The "list price" on cards uses only this, so price-drop and confirmation cards share one original price."""
    d = it.get("draft") or {}
    ka = d.get("keepalive") or {}
    pub = d.get("publish") or {}
    for v in ((ka.get("status") or {}).get("price"), ka.get("price_cad"), (pub.get("listing") or {}).get("price_cad"),
              (pub.get("final") or {}).get("price_cad"), d.get("price_cad")):
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
    return None


def _ask_lines(it: dict, a: dict, address: str = "") -> str:
    rows = [f"**{KINDS.get(a['kind'], a['kind'])}**:{a['summary']}"]
    if a.get("buyer"):
        rows.append(f"买家:{a['buyer']}")
    if a.get("amount_cad") is not None:
        rows.append(f"金额:C${_money(a['amount_cad'])}")
        ask_p = listed_price(it)
        floor = floor_of(it)
        if ask_p is not None:
            rows.append(f"标价:C${_money(ask_p)}")
        if floor is not None:
            rows.append(f"底价:C${_money(floor)}〔仅你可见〕")
    if a.get("pickup"):
        rows.append(f"取货:{a['pickup']}")
    if address:
        rows.append(f"私发给这位买家的取货地址：{address}")
    return "\n".join(rows)


def ask_card(it: dict, a: dict) -> dict:
    thread = meetup_thread(a)
    address = S.deal_pickup() if thread else ""
    els = [md(f"**{it['name']}**({it['id']})\n" + _ask_lines(it, a, address))]
    if a["kind"] == "meetup":
        els.append(md(f"买家私聊 ID：{thread}" if thread else "缺少买家私聊 ID，这张确认卡不会放行实际门牌。"))
    if a["status"] == "declined" and a.get("decided_by") == "floor":
        els.append(md("⛔ 金额低于底价:Gideon 已按规则拒绝,会告诉 Muse 婉拒(⛔ 不说底价)。你要接受就点下面。"))
        els.append({"tag": "action", "actions": [_btn(a, "ask_yes", "⚠️ 仍然同意(低于底价)")]})
        color = "red"
    else:
        tail = "同意后 Gideon 会转告 Muse 照这个办" + ("、记成交并叫 Muse 标已售" if a["kind"] == "mark_sold" else "") + \
            ";不同意 Muse 会婉拒。⛔ 不点 Muse 不会答应。"
        els.append(md(tail))
        els.append({"tag": "action", "actions": [_btn(a, "ask_yes", "✅ 同意", "primary", address=address),
                                                 _btn(a, "ask_no", "❌ 不同意")]})
        color = "orange"
    els.append(md(f"确认单 {a['id']}"))
    return card(f"Muse 问你:{KINDS.get(a['kind'], '')}·{it['name']}"[:60], color, els, subtitle=it["id"])


def decided_card(it: dict, a: dict) -> dict:
    ok = a["status"] == "approved"
    head = ("✅ 已同意" if ok else "❌ 已拒绝") + ("(低于底价,代码拒)" if a.get("decided_by") == "floor" else "")
    address = (a.get("relay") or {}).get("deal_pickup", "") if ok else ""
    return card(f"{head}:{it['name']}"[:60], "green" if ok else "grey",
                [md(_ask_lines(it, a, address)), md(f"{_next_step(a)}。确认单 {a['id']}")], subtitle=it["id"])


def _next_step(a: dict) -> str:
    """A price drop proposed by Gideon itself was declined: not relayed to Muse (no buyer to turn down); everything else is relayed next round."""
    return "不改价,不打扰 Muse" if a["kind"] == "keepalive_price" and a["status"] == "declined" else "下一轮 Gideon 转告 Muse"


def sale_card(it: dict, sale: dict) -> dict:
    floor = floor_of(it)
    rows = [f"**成交价**:C${_money(sale['price_cad'])}" + (f"(底价 C${_money(floor)}〔仅你可见〕)" if floor is not None else ""),
            f"**买家**:{sale.get('buyer') or '(Muse 没说)'}", f"**时间**:{sale.get('at_local', sale.get('at', ''))}",
            f"**取货**:{sale.get('pickup') or '(Muse 没说)'}", f"**Marketplace 标已售**:{sale.get('marked_note', '待读回')}"]
    lst = ((it.get("draft") or {}).get("publish") or {}).get("listing") or {}
    if lst.get("url"):
        rows.append(f"广告:{lst['url']}")
    return card(f"💰 成交:{it['name']}"[:60], "green", [md("\n".join(rows)), md(f"物品 {it['id']},已记到群晖")],
                subtitle=it["id"])


def relay_failed_card(it: dict, a: dict, why: str) -> dict:
    return card(f"⚠️ Muse 没确认收到你的决定:{it['name']}"[:60], "red",
                [md(_ask_lines(it, a)), md(f"你的决定({'同意' if a['status'] == 'approved' else '不同意'})Gideon 没能确认 Muse 收到:"
                                          f"{why}\n⛔ Gideon 不会再自动重发,请在 MI 6 的 Meta AI App 里直接告诉 Muse。"),
                 md(f"确认单 {a['id']}")], subtitle=it["id"])


def approval_card(it: dict, a: dict, why: str) -> dict:
    """A repricing approval sheet Gideon didn't tap for the owner (mismatch / unrecognized / tap failed), or tapped with unknown result: ask them to look on the phone."""
    tail = "之后 Gideon 查广告状态读回现价核对。" if a["kind"] == "keepalive_price" else ""
    unknown = (a.get("relay") or {}).get("state") == "unknown"
    head = "Gideon 可能已点过,但没读回结果" if unknown else "Gideon 这次没替你点"
    return card(f"Muse 改价的审批要你看一眼:{it['name']}"[:60], "orange",
                [md(_ask_lines(it, a)),
                 md(f"你同意了改价到 C${_money(a['amount_cad'])},Muse 在 MI 6 的 Meta AI App 里弹了审批单等批准,{head}:"
                    f"{why}\n请在手机上看审批单:是这件物品、新价格是 C${_money(a['amount_cad'])} 就点允许,不是就点拒绝"
                    f"(⛔ 别点始终允许)。{tail}"),
                 md(f"确认单 {a['id']}")], subtitle=it["id"])


def covered_card(it: dict, a: dict) -> dict:
    """After an allow, another sheet covers the chat and Gideon can't tell which one: only ask the owner to look; the request state is untouched."""
    return card(f"手机上有张审批单要你看一眼:{it['name']}"[:60], "orange",
                [md(_ask_lines(it, a)),
                 md(f"改价到 C${_money(a['amount_cad'])} 的审批 Gideon 处理过一张,之后 MI 6 的 Meta AI App 里又有张审批单盖住聊天,"
                    "认不出是哪一张,这次没替你点。\n请在手机上看:这张单只改这一件的价格、新价格正是 "
                    f"C${_money(a['amount_cad'])} 才点允许;还动了标题 / 描述等别的内容,或是别的事,别按这张卡放行,"
                    "按那件事自己判断(⛔ 别点始终允许)。"),
                 md(f"确认单 {a['id']}")], subtitle=it["id"])


def digest_card(rows: list[dict]) -> dict:
    act = [r for r in rows if r.get("action")]
    rest = [r for r in rows if not r.get("action")]

    def one(r: dict) -> str:
        head = f"**{r.get('item_title') or '?'}** · {r.get('buyer') or '?'}"
        if r.get("item_title") == RAW_TITLE:            # give the full raw text (cutting to 200 chars would hide the unrecognized part further on)
            return f"**{RAW_TITLE}**\n{r.get('buyer_said', '')[:1500]}"
        s = f"{head}\n买家:{r.get('buyer_said', '')[:200]}\nMuse:{r.get('muse_replied', '')[:200] or '(还没回)'}"
        return s + (f"\n👉 {r['action'][:120]}" if r.get("action") else "")
    els = []
    if act:
        els.append(md(f"**⚠️ 要你拍板({len(act)})**\n\n" + "\n\n".join(one(r) for r in act)))
    if rest:
        if act:
            els.append({"tag": "hr"})
        els.append(md(f"**其它({len(rest)})**\n\n" + "\n\n".join(one(r) for r in rest)))
    els.append(md("Muse 按护栏自动回;要拍板的事 Muse 会另发带按钮的确认卡片,⛔ 你不点它不会答应。"))
    return card(f"Marketplace 新消息 {len(rows)} 条" + (f"(要你拍板 {len(act)})" if act else ""),
                "orange" if act else "blue", els)


# ---------------- owner taps buttons ----------------

ASK_ACTS = ("ask_yes", "ask_no")


def record_sale(store: Store, it: dict, a: dict, now: datetime) -> dict:
    """Mark-sold approved: listed -> sold, sale info written into draft.sale (NAS). Only from listed, with the rev read."""
    sale = {"ask": a["id"], "price_cad": float(a["amount_cad"]), "buyer": a.get("buyer", ""), "pickup": a.get("pickup", ""),
            "at": now.isoformat(), "at_local": now.astimezone(HOME_TZ).strftime("%Y-%m-%d %H:%M"), "by": "alex"}
    notes = ((it.get("notes") or "") + f"\n成交 C${_money(sale['price_cad'])}(Alex 批,确认单 {a['id']})").strip()
    return store.transition(it["id"], "sold", expect="listed", expect_rev=it["rev"],
                            draft={**(it.get("draft") or {}), "sold_cad": sale["price_cad"], "sale": sale}, notes=notes)


def sold_by(it: dict, a: dict) -> bool:
    """The item already recorded a sale from this confirmation request (the first step of the last approve tap got written)."""
    return it.get("status") == "sold" and ((it.get("draft") or {}).get("sale") or {}).get("ask") == a["id"]


def _sell(store: Store, asks: Asks, a: dict, now: datetime) -> tuple[dict, dict]:
    """Mark-sold step two: the request is claimed as approved + relay.state=selling -> record the sale (not again if already recorded for this request) -> relay becomes todo.
    Item no longer listed and not recorded for this request -> relay failed, the owner is told (caller sends the card)."""
    it = store.get(a["item_id"])
    if not sold_by(it, a):
        if it["status"] != "listed":
            a = asks.update(a, relay={**(a.get("relay") or {}), "state": "failed",
                                      "last_error": f"物品现在是 {it['status']},没记成交"})
            return it, a
        it = record_sale(store, it, a, now)
    a = asks.update(a, relay={**(a.get("relay") or {}), "state": "todo"})
    return it, a


def _reconcile(store: Store, asks: Asks, deps) -> str:
    """Mark-sold approvals whose second step (record sale) didn't finish (crash / DB glitch): relay.state is still selling -> finish it. Touches only selling,
    never other states (don't change the owner's declines / requests being relayed)."""
    fixed = []
    for a in asks.list("t.kind = 'mark_sold' AND t.status = 'approved' AND t.relay->>'state' = 'selling'"):
        it, a = _sell(store, asks, a, deps.now())
        if (a.get("relay") or {}).get("state") == "failed":
            _notify_relay_failed(store, it, a, deps, a["relay"]["last_error"])
        fixed.append(a["id"])
    return ",".join(fixed)


def handle_action(store: Store, value: dict, *, is_owner: bool, now=_now_utc) -> tuple[dict, dict | None]:
    """-> (toast, replacement card). Owner only; the card carries the request's status `st` at the time it was issued; a different current status = stale card / repeat tap, nothing written
    (no rev: recording card_mid bumps rev, so rev-carrying buttons would expire as soon as they were sent).
    Approve: pending or "declined by code for the floor" -> approved; decline: pending -> declined. Approving mark-sold = claim the request first (relay=selling),
    then record the sale (`_sell`; an unfinished second step is completed by the scheduled `_reconcile`, never stuck).
    While a decision is being relayed to Muse (relay.state=sent) changes are refused, so Muse never receives contradicting decisions."""
    aid, act = str(value.get("ask", "")), str(value.get("act", ""))
    if not is_owner:
        return {"toast": {"type": "error", "content": "无权限:只有 Alex 能替 Muse 拍板"}}, None
    stale = {"toast": {"type": "info", "content": "这张卡片已处理过或已失效,不会重复操作"}}, None
    if act not in ASK_ACTS:
        return {"toast": {"type": "error", "content": "未知操作"}}, None
    asks = Asks.of(store)
    try:
        a = asks.get(aid)
        it = store.get(a["item_id"]) if a else None
    except Exception as e:
        return {"toast": {"type": "error", "content": f"没读到:{type(e).__name__}"}}, None
    if not a or not it or str(value.get("st", "")) != a["status"]:
        return stale
    if (a.get("relay") or {}).get("state") == "sent":
        return {"toast": {"type": "info", "content": "正在把上一个决定转告 Muse,过几分钟再点"}}, None
    floor_declined = a["status"] == "declined" and a.get("decided_by") == "floor"
    if act == "ask_yes" and not (a["status"] == "pending" or floor_declined):
        return stale
    if act == "ask_no" and a["status"] != "pending":
        return stale
    to = "approved" if act == "ask_yes" else "declined"
    selling = to == "approved" and a["kind"] == "mark_sold"
    if selling and it["status"] != "listed":
        return {"toast": {"type": "error", "content": f"物品现在是 {it['status']},没法记成交"}}, None
    relay = {"state": "selling" if selling else "todo", "tries": 0, "prev": a.get("relay") or {}}
    if to == "approved" and (thread := meetup_thread(a)):
        if it["status"] != "listed":
            return {"toast": {"type": "error", "content": "这件物品已不在售，约见已失效"}}, None
        address = S.deal_pickup()
        if value.get("pickup_version") != _pickup_version(address):
            return {"toast": {"type": "info", "content": "请核对卡上的私发地址，再点同意"}}, ask_card(it, a)
        relay["deal_pickup"] = address
        relay["buyer_thread"] = thread
    try:
        # Claim the request first (with the old status, so a concurrent button loses), then record the sale for mark-sold: the request is the single decision record
        a = asks.update(a, expect_status=(a["status"],), status=to, decided_by="alex", relay=relay)
        if selling:
            it, a = _sell(store, asks, a, now())
            if a["relay"].get("state") == "failed":
                return {"toast": {"type": "error", "content": a["relay"]["last_error"]}}, decided_card(it, a)
    except Conflict:
        return stale
    except Exception as e:
        return {"toast": {"type": "error", "content": f"没记成功:{type(e).__name__}"}}, None
    return {"toast": {"type": "success", "content": "已记录," + _next_step(a)}}, decided_card(it, a)


# ---------------- relaying to Muse ----------------

def _title(it: dict) -> str:
    d = it.get("draft") or {}
    pub = d.get("publish") or {}
    t = (pub.get("final") or {}).get("title") or d.get("title") or ""
    return (P.ascii_text(t) or "").replace('"', "'")[:120] or it["id"]


def _clean(t: str, n: int = 300) -> str:
    """Summary written by Muse, echoed back to it: ASCII only, angle brackets removed; omitted if it fails muse.chat's gates (Muse knows what it asked)."""
    from ..connectors import musechat as MC
    s = (P.ascii_text(t) or "")[:n]
    try:
        return MC.check_text(s) if s else ""
    except Exception:
        return ""


def _meetup_buyer(a: dict) -> str:
    buyer = (a.get("buyer") or "").strip()
    return buyer if 0 < len(buyer) <= 60 and buyer.isprintable() and not S.check(buyer) else ""


def meetup_thread(a: dict) -> str:
    thread = (a.get("relay") or {}).get("buyer_thread") or ""
    return thread if a["kind"] == "meetup" and _BUYER_THREAD.fullmatch(thread) and _meetup_buyer(a) else ""


def approved_deal_pickup(it: dict, a: dict) -> str:
    address = (a.get("relay") or {}).get("deal_pickup") or ""
    if (it["status"] == "listed" and a["kind"] == "meetup" and a["status"] == "approved"
            and a.get("decided_by") == "alex" and meetup_thread(a) and address == S.deal_pickup()):
        return address
    return ""


def relay_prompt(it: dict, a: dict, *, current_meetup: bool = True) -> str:
    return app_safe(_relay_prompt(it, a, current_meetup))


def relay_deal_pickup(text: str, request_id: str) -> str:
    """The generic Muse send tool verifies against the pending confirmation request in the DB and the full original text."""
    from .store import default_store

    match = re.fullmatch(r"idle-ask-(ask-[0-9a-f]{8})-approved-\d+-\d+", request_id)
    store = default_store() if match else None
    asks = Asks.of(store) if store else None
    a = asks.get(match[1]) if asks else None
    relay = (a or {}).get("relay") or {}
    if relay.get("state") == "sent" and relay.get("rid") == request_id:
        it = store.get(a["item_id"])
        if it and asks.latest_meetup(it["id"]) == a["id"] and text == " ".join(relay_prompt(it, a).split()):
            return approved_deal_pickup(it, a)
    return ""


def _relay_prompt(it: dict, a: dict, current_meetup: bool) -> str:
    buyer = _meetup_buyer(a) if a["kind"] == "meetup" else _clean(a.get("buyer", ""), 40)
    who = f", buyer {json.dumps(buyer)}" if buyer else ""
    head = f'OWNER DECISION from Gideon for ask {a["id"]} (ref {it["id"]}, listing "{_title(it)}"{who}): '
    if ((a.get("relay") or {}).get("prev") or {}).get("state") in ("done", "refused", "unknown"):
        head += "This replaces the earlier decision on this ask. "
    what = _clean(a.get("summary", ""))
    amt = f" Amount: {_money(a['amount_cad'])} CAD." if a.get("amount_cad") is not None and a["status"] == "approved" else ""
    if a["status"] == "approved" and a["kind"] == "mark_sold":
        return (head + "APPROVED. The item is sold." + amt + " Please mark this listing as sold on Facebook Marketplace "
                "and do not promise anything else to other buyers. Reply SOLD_MARKED: yes once it is marked, or "
                "CANNOT: and the reason.")
    if a["status"] == "approved" and a["kind"] == "keepalive_price":
        return (head + f"APPROVED. Alex wants the listing price changed to {_money(a['amount_cad'])} CAD. Change only the "
                "price of this listing on Facebook Marketplace, nothing else, and do not message any buyer. Reply OK.")
    if a["status"] == "approved" and a["kind"] == "meetup":
        if it["status"] != "listed" or not current_meetup:
            return head + "CANCELLED. This meetup is no longer current. Do not confirm it or share any address. Reply OK."
        pickup = _clean(S.hide_deal_pickup(a.get("pickup") or "", "the private pickup address"), 200)
        details = (f" Request: {what.rstrip('.')}." if what else "") + (f" Pickup: {pickup.rstrip('.')}." if pickup else "")
        address = approved_deal_pickup(it, a) if current_meetup else ""
        if not address:
            return head + "APPROVED." + amt + details + " Do not share any private address. Reply OK."
        return (head + "APPROVED." + amt + details + f" Private pickup address: {address}. "
                "Send it only in the named buyer's existing private thread for this listing. If you cannot match the buyer "
                f"and listing uniquely, do not send. First call scrub_outbound with the full draft, ask_id {a['id']}, "
                f"item_id {it['id']}, buyer {json.dumps(buyer)}, and the buyer_thread ID read from the active private chat. "
                "Only send if clean. Reply OK.")
    if a["status"] == "approved":
        return (head + "APPROVED." + amt + (f" Request: {what.rstrip('.')}." if what else "") + " Go ahead with exactly this and "
                "nothing beyond it; anything different needs a new ask_owner. Reply OK.")
    return (head + "DECLINED. The owner does not accept this." + (f" Request: {what.rstrip('.')}." if what else "") +
            " Politely decline to the buyer, do not counter-offer and never reveal any minimum price. Reply OK.")


def _sale_note(reply: str, status: str) -> str:
    if _SOLD_RE.search(reply or ""):
        return "✅ Muse 回已标"
    why = P.said_cannot(reply)
    if why:
        return f"⚠️ Muse 说标不了:{why[:120]},请你在 App 里标"
    if status == "approval":
        return "⏳ Muse 在手机上等你点允许,批了它才标"
    return "⚠️ 没读到 Muse 确认已标,请在 Your listings 看一眼"


# ---------------- relaying a price change hits an approval sheet ----------------

def approvable(a: dict) -> bool:
    """The owner approved a new list price (price-drop suggestion / Muse's price_change question): Gideon may verify and tap the repricing approval sheet Muse shows."""
    return a["status"] == "approved" and a["kind"] in APPROVE_KINDS and a.get("amount_cad") is not None


def price_sheet_open(asks: Asks, now: datetime) -> bool:
    """A repricing approval sheet is still unsettled (awaiting verification / tapped, awaiting Muse; handed to the owner / unknown also count within AFTER_ALLOW_WAIT, the sheet is likely still on the phone
    waiting for them): meanwhile ⛔ send Muse no new relay / conversation-reading message (a new sheet would cover it, and the conversation peek would take it as its own "awaiting allow" and ping the owner again)."""
    if asks.list("t.relay->>'state' IN ('approval', 'approving', 'allowed')"):
        return True
    for a in asks.list("t.relay->>'state' IN ('owner', 'unknown') AND t.relay ? 'sheet_at'"):
        try:
            if now - _iso(a["relay"]["sheet_at"]) <= AFTER_ALLOW_WAIT:
                return True
        except (TypeError, ValueError):     # a bad timestamp ⛔ must not take down every round's relay / conversation read
            continue
    return False


def price_expect(it: dict, a: dict) -> dict:
    """Expectation for muse.approve kind=price: this item (id / final title / listing link; with a link on the sheet, match by link, the title may have been changed after listing)
    + the amount the owner approved. On mismatch ⛔ no tapping deny, only hand to the owner
    (mismatch=skip: the owner already approved the price change; a mismatched sheet most likely means Muse got the item / amount wrong, let them look)."""
    d = it.get("draft") or {}
    pub = d.get("publish") or {}
    title = P.ascii_text((pub.get("final") or {}).get("title") or d.get("title") or "") or ""
    out = {"kind": "price", "ref": it["id"], "title": title, "price": _money(a["amount_cad"]), "mismatch": "skip"}
    if (pub.get("listing") or {}).get("url"):
        out["link"] = pub["listing"]["url"]
    return out


def _notify_approval(it: dict, a: dict, deps, why: str) -> None:
    try:
        deps.send_card(approval_card(it, a, why), f"idle-ask:{a['id']}:approval:{a['rev']}")
    except Exception as e:  # send failure is only logged: the state is already stored (relay.state=owner / unknown)
        print(f"⛔ {a['id']} repricing approval card not sent: {type(e).__name__}: {e}")


def _to_owner(store: Store, asks: Asks, a: dict, deps, why: str, *, state: str = "owner", **extra) -> str:
    relay = dict(a.get("relay") or {})
    a = asks.update(a, relay={**relay, "state": state, "sheet_at": deps.now().isoformat(), **extra})
    _notify_approval(store.get(a["item_id"]), a, deps, why)
    return f"approval_{state}"


def _approval(store: Store, asks: Asks, a: dict, deps) -> str:
    """relay.state=approval: verify the on-screen sheet via muse.approve(kind=price), then tap. Persist approving before tapping (crash in between = unknown result,
    ⛔ no re-tap); each call uses a new request_id (a failed receipt under the same id would be replayed). allow / none (sheet gone) -> allowed, Muse's reply is followed from the next round
    (⛔ not read in the same round: Muse has just resumed and the last segment is most likely still the pre-approval one);
    skip / deny -> send the owner an approval card (owner); failed -> tap again next round (phone busy not counted); unknown -> send a card, ⛔ no more taps.
    Order and branches are the shared subgraph `approvalflow`; only this place's hooks are given here."""
    from . import approvalflow as AF
    return AF.run(_PriceSheet(store, asks, a, deps))


class _PriceSheet:
    """Sheet for repricing approvals (the approvalflow module header lists the methods to provide)."""

    def __init__(self, store: Store, asks: Asks, a: dict, deps):
        self.store, self.asks, self.a, self.deps = store, asks, a, deps
        self.it = store.get(a["item_id"])
        self.relay = dict(a.get("relay") or {})
        self.ap = dict(self.relay.get("approve") or {})
        self.k, self.n, self.calls = (int(self.ap.get(x, 0)) for x in ("k", "n", "calls"))

    def _owner(self, why: str, **extra) -> str:
        return _to_owner(self.store, self.asks, self.a, self.deps, why, **extra)

    def guard(self) -> str | None:
        if getattr(self.deps, "approve", None) is None:
            return self._owner("这台机器没接自动点审批")
        exp = price_expect(self.it, self.a)
        if not (exp["title"] or exp.get("link")):   # can't tell which listing: muse.approve would reject the parameters (no tap), ⛔ don't keep waking the phone for nothing
            return self._owner("这件没有能和审批单核对的英文标题 / 广告链接")
        if self.k >= APPROVE_MAX:
            return self._owner(f"Gideon 已替这张确认单点过 {self.k} 次允许,Muse 又弹了审批单")
        if self.n >= APPROVE_TRIES or self.calls >= APPROVE_CALLS:
            return self._owner(f"叫了 {self.calls} 次没点成:{str(self.ap.get('last_error', ''))[:120] or '审批单一直在'}")
        return None

    def claim(self) -> tuple[dict, str]:
        rid = f"{self.relay['rid']}-ap{self.calls}"
        self.a = self.asks.update(self.a, relay={**self.relay, "state": "approving",
                                                 "approve": {**self.ap, "calls": self.calls + 1, "rid": rid}})
        self.relay = dict(self.a["relay"])
        self.ap = dict(self.relay["approve"])
        return price_expect(self.it, self.a), rid

    def click(self, expect: dict, rid: str):
        try:
            return self.deps.approve(expect, rid)
        except Exception as e:      # unknown whether it tapped
            return "unknown", {}, f"{type(e).__name__}: {e}"

    def not_run(self, status: str, msg: str) -> str:     # not tapped: tap again next round
        busy = P.is_busy_msg(msg)
        self.ap.update(n=self.n + (0 if busy else 1), last_error=str(msg)[:200])
        self.asks.update(self.a, relay={**self.relay, "state": "approval", "approve": self.ap})
        return "approval_busy" if busy else "approval_retry"

    def unknown(self, status: str, msg: str) -> str:
        return self._owner(f"Gideon 点了审批单但没读回结果({status}),⛔ 不会再点;请看一眼审批单还在不在", state="unknown",
                           approve={**self.ap, "last_error": str(msg)[:200]}, last_error=f"审批单结果不明:{str(msg)[:160]}")

    def _seen(self, res: dict) -> str:
        reasons = [str(r) for r in res.get("reasons") or []]
        self.ap.update(decision=str(res.get("decision") or "skip"), reasons=reasons[:8], card=res.get("card"))
        return "；".join(reasons)[:300]

    def _allowed(self) -> None:
        self.a = self.asks.update(self.a, relay={**self.relay, "state": "allowed", "approve": self.ap,
                                                 "allowed_at": self.deps.now().isoformat(), "polls": 0})

    def allow(self, res: dict) -> str:
        self._seen(res)
        self.ap["k"] = self.k + 1
        self._allowed()
        return "approval_allow"

    def vanished(self, res: dict) -> str:       # sheet already gone (the owner may have tapped): follow the reply too, ⛔ not counted as a tap
        self._seen(res)
        self._allowed()
        return "approval_none"

    def deny(self, res: dict) -> str:
        why = self._seen(res)
        return self._owner(f"审批单对不上,Gideon 点了拒绝(没改价):{why}", approve=self.ap)

    def skip(self, res: dict) -> str:
        why = self._seen(res)
        return self._owner(why or "认不出审批单", approve=self.ap)


def _covered(store: Store, asks: Asks, a: dict, deps) -> str:
    """After allowing, peek sees a sheet but can't find the relay message (the sheet covers the chat): can't tell if it is this repricing sheet, ⛔ no tap, ⛔ no change of request state,
    only send a card asking the owner to look; record covered only once sent."""
    key = f"idle-ask:{a['id']}:covered:{(a.get('relay') or {}).get('rid')}"     # ⛔ don't use rev: it changes every round, a lost response would resend
    try:
        mid = deps.send_card(covered_card(store.get(a["item_id"]), a), key)
    except Exception as e:
        print(f"⛔ {a['id']} card for the sheet covering the chat not sent: {type(e).__name__}: {e}")
        mid = ""
    if not mid:
        return "covered_card_pending"       # send again next round
    asks.update(a, relay={**(a.get("relay") or {}), "covered": True})
    return "covered_told"


def _after_allow(store: Store, asks: Asks, a: dict, deps) -> str:
    """relay.state=allowed: peek at Muse's reply after the relay message (read-only). OK -> done; CANNOT -> refused + red card; a price-drop suggestion answered with
    something else -> done (the price counts only once keepalive status checks read it back); another sheet -> verify again; timeout: see graph `idle-relay-followup` (buyersflow).
    When the sheet was already gone before tapping (none, not tapped), the done record notes that allow wasn't confirmed."""
    from . import buyersflow as BF
    return BF.follow(store, asks, a, deps)


_OK_RE = re.compile(r"^\W*(OK|RULES OK)\W*$", re.I)


def acked(reply: str) -> bool:
    """Muse accepted only if it replies exactly OK / RULES OK as agreed; anything more (usually a refusal or conditions) doesn't count (substring matching would take "I can't … OK" as accepted)."""
    return bool(_OK_RE.match((reply or "").strip()))


def _notify_relay_failed(store: Store, it: dict, a: dict, deps, why: str) -> None:
    key = f"idle-ask:{a['id']}:relayfail:{a['rev']}"
    try:
        deps.send_card(relay_failed_card(it, a, why), key)
    except Exception as e:  # a failed send is only logged: the relay state is persisted; the owner can see it in idle.list / logs
        print(f"⛔ {a['id']} relay-failure card not sent: {type(e).__name__}: {e}")


def _sale_followup(store: Store, asks: Asks, a: dict, deps) -> str:
    """After relaying a mark-sold request ends (done / failed / unknown): push the owner a sale card (with whether Muse marked it); card recorded only once sent."""
    relay = dict(a.get("relay") or {})
    if relay.get("sale_card") or a["kind"] != "mark_sold" or a["status"] != "approved":
        return ""
    it = store.get(a["item_id"])
    sale = dict((it.get("draft") or {}).get("sale") or {})
    if not sale or sale.get("ask") != a["id"]:
        return ""
    st = relay.get("state")
    sale["marked_note"] = (_sale_note(relay.get("reply", ""), relay.get("reply_status", "")) if st == "done"
                           else "⚠️ 没能叫 Muse 标已售,请你在 App 里标")
    try:
        mid = deps.send_card(sale_card(it, sale), f"idle-sale:{it['id']}:{a['id']}")
    except Exception as e:
        print(f"⛔ {it['id']} sale card not sent: {type(e).__name__}: {e}")
        return "card_pending"
    if not mid:
        return "card_pending"
    asks.update(a, relay={**relay, "sale_card": mid, "marked_note": sale["marked_note"]})
    return "sale_card"


def _ensure_cards(store: Store, asks: Asks, deps) -> None:
    """Resend cards that weren't sent at creation (owner_confirm recorded unknown / process interrupted) (same key; Feishu dedups by key)."""
    for a in asks.list("t.card_mid = '' AND t.created < now() - interval '1 minute'"):
        if a["status"] != "pending" and a.get("decided_by") != "floor":
            continue
        if a["kind"] == "keepalive_price":      # keepalive price-drop suggestion cards (with market price) are resent by keepalive._send_suggest
            continue
        it = store.get(a["item_id"])
        try:
            mid = deps.send_card(ask_card(it, a), card_key(a))
        except Exception as e:
            print(f"⛔ {a['id']} confirmation card resend failed: {type(e).__name__}: {e}")
            continue
        if mid:
            asks.update(a, card_mid=mid)


def card_key(a: dict) -> str:
    return f"idle-ask:{a['id']}:{a['status']}"


# ---------------- standing rules + reading conversations ----------------

def _state_path() -> Path:
    return Path(os.environ.get("GIDEON_STATE_DIR", Path("~/.local/state/gideon").expanduser())) / "idle-buyers.json"


def load_state(path: Path | None = None) -> dict:
    try:
        return json.loads((path or _state_path()).read_text())
    except (OSError, ValueError):
        return {}


def save_state(st: dict, path: Path | None = None) -> None:
    p = path or _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    tmp.replace(p)


def inbox_prompt(since: datetime, titles: list[str]) -> str:
    """titles = this batch to ask about (picked by the caller per INBOX_BATCH; never truncated here: truncating while the caller still advances since would lose reports forever)."""
    ts = [t for t in (P.ascii_text(x) for x in titles) if t]
    lst = "; ".join(f'"{t[:80]}"' for t in ts)
    return app_safe("Hi Muse, this is Gideon with a read-only status check for Alex: do not send anything to buyers and do "
            "not call ask_owner or record_sale; use only your read-only Marketplace inbox access. Look at the "
            f"Marketplace conversations, including Facebook's Marketplace Assistant bot, for Alex's listings ({lst}) and "
            f"report every conversation with any new message since {since.strftime('%Y-%m-%d %H:%M')} UTC. One block "
            "per conversation, blocks separated by a line ---, each block exactly these lines: ITEM: the listing "
            "title. BUYER: the sender's first name (the bot's full name). BUYER_SAID: the sender's latest message, verbatim, up to 200 "
            "characters. MUSE_REPLIED: your latest reply to that buyer, or NONE. ACTION: NONE, or OWNER and a few "
            "words if it needs Alex (price, time or place, sold). If there is nothing new, reply exactly "
            "NO_NEW_MESSAGES.")


def parse_inbox(reply: str) -> tuple[list[dict], bool]:
    """Muse's conversation report -> ([{item, buyer, said, replied, action}], all recognized?). Never guess: a block missing ITEM / BUYER_SAID
    -> second value False (recognized ones are still returned; the caller attaches the raw text and doesn't advance since)."""
    text = reply or ""
    ms = list(_CKEY.finditer(text))
    if not ms:   # only a reply that is exactly NO_NEW_MESSAGES counts (Muse once replied "I can't confirm NO_NEW_MESSAGES"; substring matching would misread it as no new messages)
        return [], bool(re.fullmatch(r"\W*NO[_ ]NEW[_ ]MESSAGES\W*", text.strip(), re.I))
    blocks: list[dict] = []
    bad = False
    for i, m in enumerate(ms):
        k = m.group(1).upper()
        v = text[m.end():ms[i + 1].start() if i + 1 < len(ms) else len(text)]
        v = " ".join(v.replace("---", " ").split()).strip(" *;,")
        if k == "ITEM" or not blocks:
            blocks.append({})
        blocks[-1].setdefault(k, v)
    out = []
    for b in blocks:
        if not b.get("ITEM") or not b.get("BUYER_SAID"):
            bad = True
            continue
        replied = b.get("MUSE_REPLIED", "")
        act = b.get("ACTION", "")
        out.append({"item": b["ITEM"][:200], "buyer": b.get("BUYER", "")[:60], "said": b["BUYER_SAID"][:400],
                    "replied": "" if replied.upper() in ("NONE", "NONE.") else replied[:400],
                    "action": act[:200] if act.upper().startswith("OWNER") else ""})
    return out, bool(out) and not bad


# A Muse report not in the agreed format = a system problem: never treated as buyer messages or "needs your decision" (it once happened: Muse said Messenger wasn't connected, and that was pushed
# to the owner as a buyer message). Connector problems get a plain-language "connect Messenger" card at most once per 24 hours — only for "a single can't-connect sentence" (no field keys, no quotes,
# short; anything mixed with other text is format and sent every time, so buyer messages aren't swallowed by throttling); other malformed raw texts are all sent to the owner (they
# may contain buyer messages), deduplicated by raw-text signature. Pending messages go into a queue first (state file, saved on enqueue), dequeued only once sent, retried next round;
# when the queue is full the oldest move to dropped and a backlog card lists request ids (never dropped silently).
RAW_TITLE = "(Muse 没按格式回,原话)"     # title of raw-text rows written to idle_convo by the old version (kept only so old rows display; new code no longer writes it)
PROBLEM_RETELL = timedelta(hours=24)
PROBLEM_KEEP = 50          # how many raw-text signatures already reported to remember
PROBLEM_QUEUE = 50         # pending-queue cap (~4 days of reads; beyond it the oldest move to dropped, the backlog card lists request ids, full text in gideon.muse_turn)
PROBLEM_DROPPED_SHOW = 30  # how many entries one backlog card lists (more are split across cards)
_W = r"(?:[\w'’]+\W+){0,3}"
_CONNECTOR = re.compile(
    r"(?:messenger|connector|inbox)\W+" + _W + r"(?:is\s+not|isn.?t|not|aren.?t)\s+(?:connected|linked|set\s+up)"
    r"|connect\s+(?:it|messenger|the\s+connector)\b"
    r"|(?:no|don.?t\s+have|without)\s+" + _W + r"access\s+to\s+" + _W + r"(?:messenger|inbox|messages|conversations)"
    r"|can.?t\s+(?:access|check|read|see|open)\s+" + _W + r"(?:messenger|inbox|messages|conversations)", re.I)


# Vocabulary of "a single can't-connect sentence": a reply counts as connector (24-hour throttle) only if every word is in this list; any other word (names, numbers, offer, price,
# pickup, field keys like buyer_said …) = may contain buyer words -> format, sent to the owner every time (checking only quotes / field keys isn't enough:
# "Messenger is not connected. Buyer Alice offers $50." would be swallowed). The vocabulary comes from real replies (archived in muse_turn);
# if Muse changes wording it falls into format, costing only an extra card — never a swallowed message.
_CONNECTOR_VOCAB = frozenset("""
a able about access after allow am an and any app are aren at be but buyer buyers can cannot check checking confirm connect
connected connection connector connectors conversation conversations currently do don enable facebook first for format from
have here i if in inbox is isn it ll let link linked m marketplace me messages message messenger meta moment my need needs
new no not nothing now of on once only open or permission permissions please read report right run s see sent set so sorry
t that the then there this to tool tools unable unless until up ve alex we whether will with without won yet you your
连接器 连接
""".split())


# Structure of "a single can't-connect sentence" (the vocabulary alone only checks words: in 'Messenger is not connected. Buyer: "I need it now."' every word is in the list):
# character whitelist = letters / whitespace / underscore (NO_NEW_MESSAGES) / punctuation . , ; and dashes; apostrophes only between letters (can't, I'll); colons only at
# line end (real replies end with "check:" followed by a newline and the connector name). Quotes, question marks, parentheses, >, mid-sentence colons, full-width colons = may be quoting a buyer -> format.
_PLAIN_CHAR = re.compile(r"[^\W\d]|\s|[.,;\u2014\u2013-]|(?<=[^\W\d_])['\u2019](?=[^\W\d_])|:(?=[ \t]*(?:\n|$))")
# buyer / buyers only as a modifier of inbox / conversations / messages (buyer inbox, buyer conversations) or at sentence end (sent to buyers.);
# followed by a dash / another word = looks like introducing a buyer's words ("Buyer — can you connect with me.") -> format.
_BUYER_LEADS = re.compile(r"\bbuyers?\b(?!\s+(?:inbox|conversations?|messages?)\b)(?!\s*(?:[.;\n]|$))", re.I)


def inbox_problem(reply: str, parsed_any: bool) -> str:
    """Which class a malformed report belongs to: connector (Muse only says it can't connect / lacks permission to read buyer messages) / format (anything else). Recognized buyer blocks = connection works;
    words outside the vocabulary, or a structure that isn't a plain statement (quotes / question marks / mid-sentence colons / buyer introducing speech) = may contain buyer words -> format
    (sent to the owner every time, no throttling)."""
    t = (reply or "").strip()
    pure = all(w in _CONNECTOR_VOCAB for w in re.findall(r"[^\W_]+", t.casefold()))
    plain = len(_PLAIN_CHAR.findall(t)) == len(t) and not _BUYER_LEADS.search(t)
    return "connector" if not parsed_any and pure and plain and _CONNECTOR.search(t) else "format"


def inbox_problem_card(kind: str, reply: str, rid: str = "") -> dict:
    """rid = request id of the full raw text in gideon.muse_turn; empty = not archived (then never claim it can be looked up)."""
    raw = md("Muse 原话" + (f"(全文存档 gideon.muse_turn,请求号 {rid})" if rid else "(全文没能归档,只有下面这些)") + ":\n"
             + ((reply or "").strip()[:600 if kind == "connector" else 1500] or "(空)"))
    if kind == "connector":
        return card("Muse 读不到买家消息:要你接 Messenger", "orange", [
            md("Gideon 定时请 Muse 汇报 Marketplace 买家的新消息,这次 Muse 说它**连不上 Messenger**(连接器没接 / 没权限),"
               "所以看不到买家说了什么。**这不是买家发来的消息,也没有要你拍板的事。**"),
            md("要你做:在 MI 6 的 Meta AI App 里,按 Muse 回复里的入口把 **Messenger 连接器**连上。连上之前 Gideon 照常每 2 小时"
               "再问,从上次读成功的时刻问起,不会漏消息。"), raw])
    return card("Muse 这次没按约定格式汇报买家消息", "grey", [
        md("Gideon 定时请 Muse 汇报买家新消息,这次它的回答 Gideon 认不出(不是买家发来的消息,也没有要你拍板的事)。"
           "认出的买家消息照常另推;原话里要是有买家的话,请看下面原文。Gideon 下次从同一时刻再问;一直这样就告诉 gideon-dev 改格式。"), raw])


def _sig(*parts: str) -> str:
    return hashlib.sha256("|".join(" ".join(str(p).split()).casefold() for p in parts).encode()).hexdigest()[:24]


def convo_sig(r: dict) -> str:
    """Conversation dedup signature: item | buyer | raw message | reply, plus an OWNER marker when a decision is needed (the same message first reported as NONE and later marked
    OWNER by Muse -> signature changes, pushed again as new and listed for decision; only the marker is added, not the ACTION text, so Muse's varying wording doesn't cause repeated pushes). Without an action the
    signature matches the old version, so existing rows aren't re-pushed; OWNER -> NONE returns to the NONE signature and isn't pushed if seen."""
    parts = [r["item"], r["buyer"], r["said"], r["replied"]]
    return _sig(*parts, "\x00OWNER") if r.get("action") else _sig(*parts)


def _match_item(title: str, listed: list[dict]) -> str:
    t = " ".join(title.split()).casefold().strip(" .\"'")
    for it in listed:
        cand = {_title(it).casefold()}
        lst = ((it.get("draft") or {}).get("publish") or {}).get("listing") or {}
        if lst.get("title"):
            cand.add(str(lst["title"]).casefold())
        if any(c and (c == t or c in t or t in c) for c in cand if len(c) >= 4) and len(t) >= 4:
            return it["id"]
    return ""


def _push_unpushed(asks: Asks, deps) -> str:
    rows = asks.unpushed()
    if not rows:
        return ""
    sigs = [r["sig"] for r in rows]
    key = "idle-inbox:" + hashlib.sha256("|".join(sorted(sigs)).encode()).hexdigest()[:20]
    try:
        mid = deps.send_card(digest_card(rows), key)
    except Exception as e:
        print(f"⛔ conversation summary card not sent: {type(e).__name__}: {e}")
        return "push_failed"
    if not mid:
        return "push_failed"
    asks.mark_pushed(sigs, mid)
    return f"pushed:{len(rows)}"


def _item_since(st: dict, item_id: str, now: datetime) -> datetime:
    """Where to start asking for this item: its own since; none (newly listed / old state) -> the earlier of 24 hours ago and the old global last_ok (the old last_ok may
    have advanced after asking only the first 8 items, so it's never trusted alone)."""
    own = (st.get("item_since") or {}).get(item_id)
    if own:
        return _iso(own)
    base = now - INBOX_SINCE
    return min(base, _iso(st["last_ok"])) if st.get("last_ok") else base


def _seed_since(st: dict, listed: list[dict], now: datetime) -> None:
    """Pin since for an item the first time it's seen (never slide it forward to now each round: items not in this batch would wait with an ever-later window, missing the gap),
    and record first sight as item_tried (rotate FIFO by "last asked / first seen": new listings never jump ahead of asked ones, old items never starve).
    Old state (last_ok but no item_since yet): old code asked only the first 8 items yet advanced last_ok globally, so the 9th onward may not have been asked for days;
    a 24-hour window isn't enough -> ask once from the earlier of INBOX_LEGACY_SINCE ago and last_ok; duplicates are deduplicated by signature."""
    legacy = "item_since" not in st and bool(st.get("last_ok"))
    m = st.setdefault("item_since", {})
    tried = st.setdefault("item_tried", {})
    for it in listed:
        if not m.get(it["id"]):
            m[it["id"]] = (min(now - INBOX_LEGACY_SINCE, _iso(st["last_ok"])) if legacy
                           else _item_since(st, it["id"], now)).isoformat()
        # First sight is 1 µs earlier than "asked at this moment": items first seen at the same moment sort before just-asked ones (a tie would sort by since, which doesn't move when replies are malformed -> starvation)
        tried.setdefault(it["id"], (now - timedelta(microseconds=1)).isoformat())
    live = {it["id"] for it in listed}
    for k in ("item_since", "item_tried"):    # clear items no longer for sale
        st[k] = {i: v for i, v in (st.get(k) or {}).items() if i in live}


def inbox_batch(listed: list[dict], st: dict, now: datetime) -> list[dict]:
    """Which items to ask this round: least recently asked first (`item_tried`, recorded when asked regardless of outcome; never-asked use first sight), then earliest since, at most INBOX_BATCH;
    since advances for these items only on success. Rotating by "asked" rather than since means a batch whose replies are always malformed (since stuck) never
    starves other batches."""
    tried = st.get("item_tried") or {}
    return sorted(listed, key=lambda it: (tried.get(it["id"], ""), _item_since(st, it["id"], now), it["id"]))[:INBOX_BATCH]


def _advance_since(st: dict, listed: list[dict], asked: list[str], sent_at: str) -> None:
    """Advance since only for items actually asked this time (never for those not asked); clear items no longer for sale."""
    live = {it["id"] for it in listed}
    m = {k: v for k, v in (st.get("item_since") or {}).items() if k in live}
    for i in asked:
        if i in live:
            m[i] = sent_at
    st["item_since"] = m
    st["last_ok"] = sent_at      # records only "last successful read"; no longer used as since for all items


def _on_inbox(asks: Asks, listed: list[dict], reply: str, rid: str, st: dict, deps, sent_at: str,
              ref: str | None = None, persist=None, asked: list[str] | None = None) -> str:
    """asked = item ids asked in this prompt (success advances only their since; None = an old-version pending without the asked list -> never guess,
    advance nothing; next round re-asks from each since, duplicates deduplicated by signature);
    ref = request id of the full raw text in gideon.muse_turn (None = rid itself; peek reads are archived separately; empty = not archived);
    persist = save the state file immediately (right after enqueueing, so a crash midway loses nothing pending)."""
    rows, ok = parse_inbox(reply)
    if not ok and reply.strip():
        # Unrecognized (fully or partly): never treated as buyer messages, no decision card, no guessing which are new; recognized ones are pushed, the rest goes to the owner as a system problem in plain words
        _queue_problem(inbox_problem(reply, bool(rows)), reply, st, deps.now(), rid if ref is None else ref)
        if persist:
            persist()
        flush_problems(st, deps, persist)
    elif ok:               # healthy again: report immediately if it breaks again (reported signatures and the pending queue are kept)
        (st.get("inbox_problem") or {}).pop("told", None)
    rows = _platform_rows(asks, listed, rows, deps)
    for r in rows:
        r["sig"] = convo_sig(r)
        r["item_id"] = _match_item(r["item"], listed)
    new = asks.add_convos(rows, rid)
    if ok:                 # unrecognized doesn't count as read: next time ask again from the last successful moment
        _advance_since(st, listed, asked or [], sent_at)
    st.pop("pending", None)
    return f"inbox:{len(rows)}/new:{len(new)}" + ("" if ok else "/unparsed")


def _item_titles(it: dict) -> set[str]:
    lst = ((it.get("draft") or {}).get("publish") or {}).get("listing") or {}
    return {t for t in (_title(it), str(lst.get("title") or "")) if t}


def _platform_rows(asks: Asks, listed: list[dict], rows: list[dict], deps) -> list[dict]:
    """Messages from platform bots (Facebook Marketplace Assistant) ⛔ are not buyers and ⛔ never produce "needs your decision": action is always cleared.
    "Have you sold this item?" with a recognizable live item -> registered for keepalive to answer from the record (assistant.note), not in the buyer summary;
    unrecognized item / other platform message / registration failed -> stays under "other" in the summary (no decision needed, the owner can see it)."""
    keep, store = [], Store(asks.pg, asks.schema)
    for r in rows:
        if not A.is_platform(r):
            keep.append(r)
            continue
        if A.is_auto_reply(r):      # the bot's fixed acknowledgement after a platform question is answered: no information, not in the summary
            continue
        r["action"] = ""
        if A.kind(r) == "sold_prompt":
            iid = A.match_loose(r["item"], listed, _item_titles)     # not _match_item: it accepts "contains", so Desk Lamp would win over Desk Lamp Holder
            it = next((x for x in listed if x["id"] == iid), None)
            try:
                if it and A.note(store, store.get(iid) or it, r, deps.now()) != "busy":    # busy = this item still has an unfinished question: keep this one in the summary
                    continue
            except Exception as e:      # registration failed: keep as an ordinary message, ⛔ don't drop
                print(f"⛔ failed to register platform question {iid}: {type(e).__name__}: {e}")
        keep.append(r)
    return keep


def _queue_problem(kind: str, reply: str, st: dict, now: datetime, rid: str = "") -> None:
    """Enqueue: connector at most once per 24 hours per class (Muse can't read = no buyer messages to lose; the raw text is still archived in muse_turn);
    format deduplicated by raw-text signature; every distinct raw text goes to the owner. Cards carry the request id so the full text can be looked up."""
    pb = st.setdefault("inbox_problem", {})
    q = pb.setdefault("queue", [])
    if kind == "connector":
        at = (pb.get("told") or {}).get(kind)
        if (at and now - _iso(at) < PROBLEM_RETELL) or any(x["kind"] == kind for x in q):
            return
        sig = ""
    else:
        sig = _sig(reply)
        if sig in pb.get("sigs", []) or any(x.get("sig") == sig for x in q):
            return
    q.append({"kind": kind, "sig": sig, "reply": reply[:1500], "at": now.isoformat(), "rid": rid})
    over = len(q) - PROBLEM_QUEUE
    if over > 0:   # full: the oldest archived entries move to dropped (backlog card lists request ids); unarchived ones stay in the queue (the raw text exists only here); never dropped silently
        old = [x for x in q if x.get("rid")][:over]
        q[:] = [x for x in q if all(x is not o for o in old)]
        bs = pb.setdefault("dropped", [])   # batches: once sent (tried) a batch is frozen and its idempotency key fixed; newly moved entries go into an unsent batch
        for x in old:
            if not bs or bs[-1].get("tried") or len(bs[-1]["items"]) >= PROBLEM_DROPPED_SHOW:
                bs.append({"items": []})
            bs[-1]["items"].append({"kind": x["kind"], "at": x["at"], "rid": x["rid"]})


def dropped_card(chunk: list[dict], total: int) -> dict:
    lines = [f"- {_iso(x['at']).astimezone(HOME_TZ).strftime('%m-%d %H:%M')} 请求号 {x['rid']}" for x in chunk]
    return card(f"有 {total} 份 Muse 没按格式的回复没单独发给你" + (f"(这张列 {len(chunk)} 份)" if len(chunk) < total else ""),
                "grey", [
        md("Gideon 读买家对话时 Muse 没按约定格式回,这些原话因为卡片一直发不出去积压太多,没逐份发给你(原话里可能夹着买家消息)。"
           "全文按请求号在 gideon.muse_turn 可查,让 gideon-dev 帮你调出来。"), md("\n".join(lines))])


def flush_problems(st: dict, deps, persist=None) -> str:
    """Send system-problem cards from the pending queue; dequeue and record as reported only once sent (unsent ones retry next round; raw text stays in the state file). Backlog (dropped) is sent first, one card.
    persist = save after each dequeue."""
    pb = st.get("inbox_problem") or {}
    q = pb.get("queue") or []
    sent = 0
    while pb.get("dropped"):     # backlog: one card per batch (<= PROBLEM_DROPPED_SHOW entries); dequeue a batch per card sent (never clear all at once)
        bs = pb["dropped"]
        total = sum(len(b["items"]) for b in bs)
        b = bs[0]
        b["tried"] = True            # frozen once sent: entries moved in later start a new batch; this batch's key stays the same (unknown-outcome retries never resend under a new key)
        key = "idle-inbox-problem:dropped:" + _sig(*(x["at"] + x["rid"] for x in b["items"]))
        try:
            mid = deps.send_card(dropped_card(b["items"], total), key)
        except Exception as e:
            print(f"⛔ conversation backlog card not sent: {type(e).__name__}: {e}")
            mid = ""
        if not mid:
            if persist:
                persist()
            return f"problem_unsent:{len(q)}+dropped:{total}"
        bs.pop(0)
        if not bs:
            pb.pop("dropped")
        sent += 1
        if persist:
            persist()
    while q:
        x = q[0]
        key = f"idle-inbox-problem:{x['kind']}:" + (x["sig"] or _iso(x["at"]).strftime("%Y%m%d%H%M"))
        try:
            mid = deps.send_card(inbox_problem_card(x["kind"], x["reply"], x.get("rid", "")), key)
        except Exception as e:
            print(f"⛔ conversation system-problem card not sent: {type(e).__name__}: {e}")
            mid = ""
        if not mid:
            return f"problem_unsent:{len(q)}"
        q.pop(0)
        sent += 1
        pb.setdefault("told", {})[x["kind"]] = deps.now().isoformat()
        if x["sig"]:
            pb["sigs"] = (pb.get("sigs", []) + [x["sig"]])[-PROBLEM_KEEP:]
        if persist:
            persist()
    return f"problem_sent:{sent}" if sent else ""


def _archive_peek(deps, rid: str, reply: str, of: str) -> str:
    """Archive replies read by peek into gideon.muse_turn (request id rid; read-back done by deps.archive); -> the archived request id, or empty if it failed.
    On failure the caller never processes what was read (peek again next round and archive under a new id; if the DB is unreachable idle_convo couldn't be written anyway)."""
    fn = getattr(deps, "archive", None)
    if not fn:
        return ""
    try:
        return rid if fn(rid, reply, {"peek_of": of, "via": "idle-inbox"}) else ""
    except Exception as e:
        print(f"⛔ reply read by peek not archived: {type(e).__name__}: {e}")
        return ""


def _inbox(store: Store, asks: Asks, listed: list[dict], st: dict, deps, persist=None) -> str:
    """Read buyer conversations once when due (read-only); if the last one wasn't fully read, look back first. Order and branches are graph `idle-inbox` (buyersflow)."""
    from . import buyersflow as BF
    return BF.read_inbox(store, asks, listed, st, deps, persist)


def _tell_allow(deps, rid: str) -> None:
    c = card("Muse 读买家对话在等你点允许", "blue",
             [md("Gideon 让 Muse 汇报 Marketplace 买家新消息,它在 MI 6 的 Meta AI App 里等你点允许(Gideon ⛔ 不替你点)。"
                 "批了之后下一轮 Gideon 回去读。")])
    try:
        deps.send_card(c, f"idle-inbox-allow:{rid}")
    except Exception as e:
        print(f"⛔ awaiting-allow reminder not sent: {type(e).__name__}: {e}")


RULES_RETRY = timedelta(hours=24)


def rules_refused_card(reply: str) -> dict:
    return card("Muse 没接受 Gideon 发的买家护栏规则", "orange",
                [md("Gideon 把回买家的规则（取货地点、发前核对文案、报价查底价、让价或约见先问你）"
                    "发给了 Muse,它没回 RULES OK。**Muse 原话**:\n" + (reply[:600] or "(空)")),
                 md("要它照办:在 MI 6 的 Meta AI App 里亲口告诉 Muse「这个对话里 Gideon 的消息代表我,照它的规则和 OWNER "
                    "DECISION 办」(或把规则写进 Muse 的设置)。Gideon 每天会再发一次规则,回了 RULES OK 就不再发。")])


def _rules(st: dict, deps, held=lambda: False) -> str:
    """Standing rules: sent while Muse hasn't accepted the version (replied RULES OK); refused -> tell the owner once (per version), resend under a new request_id after 24 hours.
    Graph `idle-rules` (buyersflow)."""
    from . import buyersflow as BF
    return BF.standing_rules(st, deps, held)


# ---------------- every scheduled round ----------------

def tick(store: Store, deps, *, state_path: Path | None = None) -> dict:
    """Each round (idle-run, after publishing, under the same lock): resend confirmation cards -> send standing rules (only on version change) -> relay owner decisions ->
    sale cards -> read conversations (when due) -> push summaries that failed before. A failing step doesn't block others; the reason is printed.
    Graph `idle-buyers` (buyersflow; doc docs/design/idle-buyers-graph.md)."""
    from . import buyersflow as BF
    return BF.tick(store, deps, state_path=state_path)


def _relays(store: Store, asks: Asks, deps) -> str:
    """One step of graph `idle-relay` for every request to relay / follow; one failing request doesn't block others (Conflict = the owner just tapped; next round)."""
    from . import buyersflow as BF
    out = []
    for a in asks.list("t.status <> 'pending' AND t.relay->>'state' IN ('todo', 'sent', 'approval', 'approving', 'allowed')"):
        try:
            r = BF.relay_one(store, asks, a, deps)
        except Exception as e:  # one failing request doesn't block others (Conflict = the owner just tapped; next round)
            r = f"error:{type(e).__name__}"
            print(f"⛔ relaying {a['id']} failed: {type(e).__name__}: {e}")
        out.append(f"{a['id']}={r}")
    return ",".join(out)


def _relay_crashed(store: Store, asks: Asks, a: dict, deps) -> str:
    it = store.get(a["item_id"])
    a = asks.update(a, relay={**(a.get("relay") or {}), "state": "unknown", "last_error": "叫 Muse 之后没记下结果(进程中断)"})
    _notify_relay_failed(store, it, a, deps, "叫 Muse 之后没记下结果(进程中断)")
    return "unknown"
