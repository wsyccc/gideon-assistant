# -*- coding: utf-8 -*-
"""Marketplace listing keepalive (design: docs/design/idle-keepalive.md): check each live listing's status and expiry once a day,
ask Muse to renew near expiry and read back the new expiry; for long-unanswered listings, a price-drop suggestion card (with the current market price), changed only if the owner taps.

Division of labor: Muse acts (renewing / repricing are taps it makes on Marketplace), Gideon guards:
- Status check = one read-only `status_prompt` (fixed REF / STATUS / EXPIRES / PRICE / RENEW format, parsed by code, never guessed).
- Renewal = a write: **persist renew.state=sent first, then ask Muse**; only an explicit executor failed retries with a new request_id (at most RENEW_TRIES);
  unknown / crash midway -> unknown, red card to the owner, never resent. Muse saying it renewed only counts as claimed — it is done only when a **separate later**
  status check reads an expiry later than before the renewal (read-back); no read-back within VERIFY_MAX -> card to the owner.
- Price drops are never automatic: create a `gideon.idle_ask` confirmation request (kind=keepalive_price, amount >= floor) + a card with the market price; buttons reuse
  buyers.handle_action; after owner approval the buyers relay step asks Muse to change the price, recorded only once a status check reads the matching price.
State: each item's draft.keepalive (NAS DB, every write carries the rev read); status-check cadence (last asked, waiting for reply) lives in
idle-keepalive.json under the state dir (GIDEON_STATE_DIR). Owner cards are stored in keepalive.notices first and cleared only once sent (message_id received).
Owner-facing cards and failure reasons are Chinese by design (reasons are also matched by prefix, e.g. "续期后", "after renewal"); prompts to Muse are English."""
from __future__ import annotations

import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from ..connectors.museapprove import price_of
from ..dev.backlogdb import lit
from . import keepalive_assistant as A
from . import buyers as B
from . import publish as P
from .draft import card, md
from .store import Conflict, Store

CHECK_GAP = timedelta(hours=20)       # check each item's status once a day
VERIFY_GAP = timedelta(hours=1)       # read-back after renewal / repricing: check again after this long (a separate question; never trust the renewal reply); also the minimum gap between questions
FAIL_GAP = timedelta(minutes=30)      # status question not sent (check-in window / phone held): retry after this long
CHECK_HOURS = (9, 21)                 # local hours between which the phone is woken to ask Muse / send price-drop suggestions
STATUS_WAIT = timedelta(hours=6)      # max look-back after the status question was sent (Muse awaiting approval / incomplete)
STATUS_APPROVE_MAX = 3                # max auto-taps of approval sheets for the (read-only) status question; afterwards a card asks the owner
RENEW_AHEAD_DAYS = 2                  # days before expiry to request renewal (incl. expiry day and already expired)
RENEW_TRIES = 3                       # max explicit executor failures for renewal
RENEW_COOLDOWN = timedelta(days=3)    # no new renewal request within this many days after failure / unknown / just renewed (prevents daily requests when expiry is unreadable)
VERIFY_MAX = timedelta(hours=48)      # how long after renewal / repricing without read-back before telling the owner
STALE_DAYS = 7                        # days without interest (no new conversations, requests or price changes) before a price-drop suggestion
DROP_RATIO = 0.10                     # suggested drop (current price × 10%); use the market price if lower; never below the floor
NOEXP_ALERT_DAYS = 14                 # days live with unreadable expiry and no Renew before telling the owner (Marketplace normally doesn't show expiry,
                                      # and Renew appears only days after listing: this is normal, so no card on the first unreadable read)
MAX_ITEMS = 8                         # max items per question (MAX_LEN 1500 chars); extras are asked least-recently-checked first
KIND = "keepalive_price"
HOME_TZ = B.HOME_TZ
STATES = ("ACTIVE", "SOLD", "EXPIRED", "REMOVED", "UNKNOWN")
ASSISTANT_WAIT = timedelta(hours=24)  # how long after registering a platform question without a new status before asking the owner
ASSISTANT_TRIES = 3                   # max attempts to answer a platform question when the executor explicitly failed
KEYS = ("REF", "STATUS", "EXPIRES", "PRICE", "RENEW", "ASSISTANT", "CANNOT")
_KEY = re.compile(r"(?<![A-Za-z_])\**(" + "|".join(KEYS) + r")\**\s*:\s*\**", re.I)
_DATE_FMTS = ("%Y-%m-%d", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y")


def _iso(v) -> datetime:
    return B._iso(v)


def _money(v) -> str:
    return f"{float(v):g}"


def _in_hours(now: datetime) -> bool:
    return CHECK_HOURS[0] <= now.astimezone(HOME_TZ).hour < CHECK_HOURS[1]


# ---------------- pure functions: prompts and parsing ----------------

def status_prompt(items: list[dict], tag: str = "") -> str:
    """Read-only status check. Never write "don't call any tools": Muse needs tools to read Your listings, and with that phrasing it replied "no tools, can't check"."""
    rows = "; ".join(f'REF {it["id"]} "{B._title(it)[:80]}"' for it in items[:MAX_ITEMS])
    return B.app_safe(
        "Hi Muse, this is Gideon with a read-only check for Alex: use only read-only Marketplace access; "
        "do not change, renew or relist anything, do not message buyers, do not call ask_owner or record_sale. "
        f"Check these listings in Your listings and Messenger: {rows}. One block per listing, separated by a line ---, exactly "
        "these lines: REF: the ref above. STATUS: ACTIVE, SOLD, EXPIRED, REMOVED or UNKNOWN. EXPIRES: the expiry or "
        "renew-by date as YYYY-MM-DD, or UNKNOWN. PRICE: price shown, number only. RENEW: "
        "YES if Marketplace offers Renew now, otherwise NO. ASSISTANT: PENDING if Facebook's Marketplace Assistant bot "
        "in Messenger still awaits an answer about it, else NONE."
        + (f" Check {tag}." if tag else ""))       # unique per message: peek matches on the original text, ⛔ never take an old reply to an identical query as this one


def renew_prompt(it: dict) -> str:
    return B.app_safe(
        f'Hi Muse, this is Gideon. Alex\'s Facebook Marketplace listing (ref {it["id"]}, "{B._title(it)}") is about '
        "to expire. Please renew it once using the Renew option in Your listings. Do not change the title, price, "
        "photos or description, do not relist it or create a new listing, and do not message any buyer. When it is "
        "renewed reply RENEWED: yes and EXPIRES: the new expiry date as YYYY-MM-DD. If you cannot renew it, reply "
        "CANNOT: and the reason.")


def parse_date(v: str) -> date | None:
    s = " ".join(str(v or "").replace("*", " ").split()).strip(" .,;")
    m = re.search(r"\d{4}-\d{2}-\d{2}", s)
    if m:
        s = m.group()
    for f in _DATE_FMTS:
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def parse_status(reply: str, refs: list[str]) -> tuple[dict, bool]:
    """Muse's status report -> ({ref: {state, expires(iso|None), price(float|None), renew(True / False / None = not stated)}}, all recognized?).
    RENEW counts only if the whole field is YES / NO; "NO, could not verify" and the like -> None (not stated), never an explicit NO.
    Only asked refs count; missing REF / STATUS not in STATES / two blocks for one ref / an asked item missing -> second value False (recognized ones still returned, never guessed)."""
    text = reply or ""
    ms = list(_KEY.finditer(text))
    blocks: list[dict] = []
    for i, m in enumerate(ms):
        k = m.group(1).upper()
        v = text[m.end():ms[i + 1].start() if i + 1 < len(ms) else len(text)]
        v = " ".join(v.replace("---", " ").split()).strip(" *;,")
        if k == "REF" or not blocks:
            blocks.append({})
        blocks[-1].setdefault(k, v)
    out: dict = {}
    dup: set[str] = set()
    bad = False
    for b in blocks:
        ref = next((r for r in refs if r.casefold() == (b.get("REF", "").split() or [""])[0].casefold().strip(".,\"'")), "")
        st = (b.get("STATUS", "").split() or [""])[0].upper().strip(".,")
        if ref in out or ref in dup:      # two blocks for the same item: trust neither (no way to know which is right)
            dup.add(ref)
            out.pop(ref, None)
            bad = True
            continue
        if not ref or st not in STATES:
            bad = True
            continue
        exp = parse_date(b.get("EXPIRES", ""))
        out[ref] = {"state": st, "expires": exp.isoformat() if exp else None,
                    "price": price_of(b.get("PRICE", "").rstrip(" .!")),   # a price only if the whole cell is one: "unreadable, was 15" ⛔ is not the current price
                    "renew": {"YES": True, "NO": False}.get(b.get("RENEW", "").upper().strip(" .,!"))}
        asst = b.get("ASSISTANT", "").upper().strip(" .,!")
        if asst in ("PENDING", "NONE") and not b.get("CANNOT"):      # CANNOT in the same block = not verified, not recorded; only the whole cell being this word counts ("NONE, could not verify" = not stated); not asked / old replies lack the cell = not recorded
            out[ref]["assistant"] = asst
    return out, bool(out) and not bad and set(out) == set(refs)


def renew_due(s: dict, today: date) -> bool:
    """Whether this status needs renewal: live or expired, and Marketplace offers Renew now, or the expiry is within RENEW_AHEAD_DAYS."""
    if s.get("state") not in ("ACTIVE", "EXPIRED"):
        return False
    if s.get("renew"):
        return True
    exp = date.fromisoformat(s["expires"]) if s.get("expires") else None
    return exp is not None and (exp - today).days <= RENEW_AHEAD_DAYS


def renewed(rn: dict, s: dict) -> bool:
    """Renewal read-back: a separately asked status reads live with an expiry later than before the renewal; if the pre-renewal expiry was unreadable and **at send time** Renew was present
    (`renew_seen`, recorded by _renew_step at each send) -> Renew now gone counts (Marketplace normally hides expiry; requiring a readable expiry
    would make every renewal "not read back"). If Renew wasn't present at send time, its absence proves nothing and doesn't count."""
    new, old = s.get("expires"), rn.get("old_expires")
    if s.get("state") != "ACTIVE":
        return False
    if old:
        return bool(new) and new > old
    if "renew_seen" not in rn:            # records from before the upgrade: old rule (expiry readable and Renew gone)
        return bool(new) and s.get("renew") is False
    return rn["renew_seen"] is True and s.get("renew") is False      # unstated RENEW doesn't count as "Renew gone"


def current_price(it: dict) -> float | None:
    """Current price: same as buyers.listed_price (the confirmation card's "list price" uses it too, so price-drop and confirmation cards share one original price)."""
    return B.listed_price(it)


def _round_down(v: float) -> int:
    step = 5 if v >= 50 else 1
    return max(1, int(math.floor(v / step) * step))


def suggest_price(cur: float, floor: float | None, market: dict | None) -> int | None:
    """Price-drop suggestion (code): current price minus DROP_RATIO, rounded down to 5 (< 50 rounds to 1); use the market price (pricing.suggest's list_cad) if lower;
    never below the floor (rounded up). Can't drop (already at floor) -> None."""
    target = float(_round_down(cur * (1 - DROP_RATIO)))
    if market and market.get("ok") and market.get("list_cad") and float(market["list_cad"]) < target:
        target = float(market["list_cad"])
    target = float(math.ceil(target))     # market price / floor may have decimals: round up; truncating could fall below the floor
    if floor is not None and target < floor:
        target = float(math.ceil(floor))
    return int(target) if target < cur else None


# ---------------- cards ----------------

def _market_lines(mk: dict) -> str:
    sug = mk.get("suggestion") or {}
    src = "重新调研" if mk.get("fresh") else "沿用上架前调研(这次重新调研没成:" + str(mk.get("error", ""))[:80] + ")"
    head = f"**市场价**({str(mk.get('at') or '')[:10]},{src})"
    if not sug.get("ok"):
        return head + f"\n{sug.get('basis', '没有可比价')}(⛔ 不编价)"
    rows = [head, f"调研建议标价 C${sug['list_cad']}(区间 C${sug.get('low_cad')}–{sug.get('high_cad')}),{sug.get('basis', '')}"]
    rows += [f"· C${_money(c['price_cad'])} {c.get('source', '')} [{str(c.get('title', ''))[:40]}]({c['url']})"
             for c in (mk.get("comps") or [])[:5] if c.get("url") and c.get("price_cad") is not None]
    rows += ["⚠ " + w for w in sug.get("warnings", [])]
    return "\n".join(rows)


def suggest_card(it: dict, a: dict, sg: dict) -> dict:
    floor = B.floor_of(it)
    els = [md(f"**{it['name']}**({it['id']})已经 {sg['days']} 天没人问(没有新的买家消息 / 确认单 / 改价)。\n"
              f"**现价** C${_money(sg['from'])} → **建议** C${_money(sg['to'])}"
              + (f"(底价 C${_money(floor)}〔仅你可见〕)" if floor is not None else "")),
           md(_market_lines(sg.get("market") or {})),
           md("同意后 Gideon 转告 Muse 在 Marketplace 改价,之后查状态读回现价对上才记;⛔ 不点不改。"),
           {"tag": "action", "actions": [B._btn(a, "ask_yes", f"✅ 降到 C${_money(sg['to'])}", "primary"),
                                         B._btn(a, "ask_no", "❌ 先不降")]},
           md(f"确认单 {a['id']}")]
    return card(f"降价建议:{it['name']}"[:60], "orange", els, subtitle=it["id"])


def _info_card(it: dict, title: str, color: str, body: str) -> dict:
    lst = ((it.get("draft") or {}).get("publish") or {}).get("listing") or {}
    tail = f"\n广告:{lst['url']}" if lst.get("url") else ""
    return card(f"{title}:{it['name']}"[:60], color, [md(body + tail), md(f"物品 {it['id']}")], subtitle=it["id"])


# ---------------- DB reads/writes ----------------

def _ka(it: dict) -> dict:
    return dict((it.get("draft") or {}).get("keepalive") or {})


def _save(store: Store, it: dict, ka: dict, *notices: tuple[str, dict]) -> dict:
    """Write draft.keepalive (with the rev read; someone changed it first -> Conflict, nothing written); cards to send go into notices too, cleared by _flush once sent."""
    if notices:
        ka = {**ka, "notices": [*(ka.get("notices") or []), *({"key": k, "card": c} for k, c in notices)]}
    return store.transition(it["id"], "listed", expect="listed", expect_rev=it["rev"],
                            draft={**(it.get("draft") or {}), "keepalive": ka})


def _flush(store: Store, it: dict, deps) -> str:
    ka = _ka(it)
    left, sent = [], []
    for n in ka.get("notices") or []:
        try:
            mid = deps.send_card(n["card"], n["key"])
        except Exception as e:  # couldn't send: keep it and resend next round under the same key
            print(f"⛔ {it['id']} keepalive card not sent: {type(e).__name__}: {e}")
            mid = ""
        if mid:
            sent.append(n["key"])
        else:
            left.append(n)
    if not sent:
        return ""
    _save(store, it, {**ka, "notices": left, "sent": [*(ka.get("sent") or []), *sent][-20:]})
    return f"sent:{len(sent)}"


# ---------------- status check (read-only, one question per batch) ----------------

def _state_path() -> Path:
    return Path(os.environ.get("GIDEON_STATE_DIR", Path("~/.local/state/gideon").expanduser())) / "idle-keepalive.json"


def _verifying(it: dict) -> bool:
    ka = _ka(it)
    return ((ka.get("renew") or {}).get("state") == "claimed" or (ka.get("suggest") or {}).get("state") == "approved"
            or ((ka.get("assistant") or {}).get("pending") or {}).get("state") == "claimed")


def need_check(it: dict, now: datetime) -> bool:
    ka = _ka(it)
    s = ka.get("status") or {}
    if not s.get("at"):
        return True
    if ka.get("check_now") and _iso(s.get("asked") or s["at"]) <= _iso(ka["check_now"]):
        return True                   # check triggered by a platform reminder: wants a new reading asked after registration
    return now - _iso(s["at"]) >= (VERIFY_GAP if _verifying(it) else CHECK_GAP)


def _check(store: Store, listed: list[dict], st: dict, deps) -> str:
    """One round of read-only status checking: look back at the last message, or ask a batch when due. Order and branches are graph `idle-keepalive-check` (keepaliveflow)."""
    from . import keepaliveflow as KF
    return KF.check(store, listed, st, deps)


def auto_allow(deps, expect: dict, rid: str) -> tuple[str, str]:
    """Tap Muse's approval sheet after verification via muse.approve -> (allow / deny / skip / none / failed / unknown, reason).
    No deps.approve -> skip. deps.approve raising = unknown whether it tapped -> unknown (callers must not re-tap). Uses the shared subgraph approvalflow."""
    from . import approvalflow as AF
    return AF.run(_AutoSheet(deps, expect, rid))


class _AutoSheet:
    """Sheet for status-check / renewal approvals: the caller records "about to tap" first (renewal renew.state=sent / status check approves+1); returns (verdict, reason)."""

    def __init__(self, deps, expect: dict, rid: str):
        self.deps, self.expect, self.rid = deps, expect, rid

    def guard(self) -> tuple[str, str] | None:
        return ("skip", "这台机器没接自动点审批") if getattr(self.deps, "approve", None) is None else None

    def claim(self) -> tuple[dict, str]:
        return self.expect, self.rid

    def click(self, expect: dict, rid: str):
        try:
            return self.deps.approve(expect, rid)
        except Exception as e:
            return "raised", {}, f"{type(e).__name__}: {e}"

    def not_run(self, status: str, msg: str) -> tuple[str, str]:
        return "failed", f"{status}:{str(msg)[:200]}"

    def unknown(self, status: str, msg: str) -> tuple[str, str]:
        return "unknown", str(msg)[:200] if status == "raised" else f"点了审批单但没读回结果({status})"

    def allow(self, res: dict) -> tuple[str, str]:
        return str(res.get("decision") or "skip"), "；".join(str(r) for r in res.get("reasons") or [])[:300]

    vanished = deny = skip = allow      # only reports the verdict here; the caller decides what to do


def _status_allow(deps, pend: dict) -> str:
    """Muse awaits approval for the (read-only) status question: allow only if the sheet contains only view / read actions; can't tap / unrecognized / tries used up -> card asks the owner
    (once per question). After allowing Muse may ask again (reading the next item); each is verified separately, at most STATUS_APPROVE_MAX times."""
    k = int(pend.get("approves", 0))
    if k >= STATUS_APPROVE_MAX:
        d, why = "skip", f"这句查询已经点过 {k} 次审批单,Muse 还在要批准"
    else:
        pend["approves"] = k + 1
        d, why = auto_allow(deps, {"kind": "read"}, f"{pend['rid']}-ap{k}")
    if d in ("allow", "none", "failed"):    # tapped / already gone / not tapped this time (tap again if the next peek still sees it)
        return f"approve_{d}"
    pend["told"] = True
    _tell_allow(deps, pend["rid"], why or d)
    return f"approve_{d}"


def _tell_allow(deps, rid: str, reason: str) -> None:
    c = card("Muse 查广告状态的审批要你看一眼", "blue",
             [md(f"Gideon 让 Muse 查 Marketplace 广告的到期时间(只读),它在 MI 6 的 Meta AI App 里等批准,Gideon 这次没替你点:"
                 f"{reason}\n请在手机上看一眼审批单:只是查看就点允许,要改东西就点拒绝。批了之后下一轮 Gideon 回去读。")])
    try:
        deps.send_card(c, f"idle-ka-allow:{rid}")
    except Exception as e:
            print(f"⛔ awaiting-approval reminder not sent: {type(e).__name__}: {e}")


def _on_status(store: Store, reply: str, rid: str, refs: list[str], deps, asked: str | None = None) -> str:
    """asked = when this status question was asked (a reply fetched later by peek may predate the renewal); recorded in status.asked; read-back only counts questions asked after the renewal."""
    got, ok = parse_status(reply, refs)
    now = deps.now()
    out = []
    for ref in refs:
        it = store.get(ref)
        if not it or it["status"] != "listed":
            continue
        s = got.get(ref)
        try:
            if s is None:               # this item not recognized: raw text goes to the owner at most once a day; no renewal this round
                out.append(f"{ref}=unparsed")
                ka = _ka(it)
                if (ka.get("raw_told") or "")[:10] != now.date().isoformat():
                    _save(store, it, {**ka, "raw_told": now.isoformat()},
                          (f"idle-ka:{ref}:raw:{rid}", _info_card(it, "Muse 没按格式回广告状态", "orange",
                                                                 "Gideon 问 Muse 这条广告的到期时间,没认出它的回答(⛔ 不猜,"
                                                                 "这轮不续期)。**Muse 原话**:\n" + (reply[:1200] or "(空)"))))
                continue
            out.append(f"{ref}={_apply_status(store, it, {**s, 'exact_price': True, 'at': now.isoformat(), 'rid': rid, 'asked': asked or now.isoformat()})}")
        except Conflict:
            out.append(f"{ref}=conflict")
    return "status:" + ",".join(out) + ("" if ok else "/partial")


def _apply_status(store: Store, it: dict, s: dict) -> str:
    """One item's new status: record -> verify renewal / repricing read-back -> sold / removed / unreadable-expiry alerts (once each)."""
    prev = _ka(it).get("status") or {}
    ka = {**_ka(it), "status": s}
    ka.setdefault("since", s["at"])
    if ka.get("check_now") and _iso(s.get("asked") or s["at"]) > _iso(ka["check_now"]):
        ka.pop("check_now")               # the check triggered by a platform reminder got its reading (only for a message asked after registration; a late peek of an old reply doesn't count)
    if not _noexp(s):                     # the continuous streak broke (expiry / Renew read / RENEW unstated / not live): the 14 days restart next time
        ka.pop("noexp_from", None)
    elif not ka.get("noexp_from"):        # streak start; if the last stored reading before the upgrade was the same, count from it
        ka["noexp_from"] = prev["at"] if _noexp(prev) and prev.get("at") else s["at"]
    drop = [":noexp-stale:"] if not _noexp(s) else []
    if s["state"] != "EXPIRED":
        drop.append(":expired:")          # no longer expired: withdraw an unsent expiry card (never resend an old card telling the owner to relist)
    ka["notices"] = [n for n in ka.get("notices") or [] if not any(d in n["key"] for d in drop)]
    notes: list[tuple[str, dict]] = []
    tags = [s["state"].lower()]
    rn = dict(ka.get("renew") or {})
    after = not s.get("asked") or _iso(s["asked"]) > _iso(rn["at"]) if rn.get("at") else True
    if rn.get("state") == "claimed":
        if after and renewed(rn, s):      # a question asked before the renewal (fetched late by peek) doesn't count as read-back
            ka["renew"] = {**rn, "state": "done", "new_expires": s["expires"], "verified_at": s["at"]}
            tags.append("renew_verified")
        elif _iso(s["at"]) - _iso(rn["at"]) > VERIFY_MAX:
            ka["renew"] = {**rn, "state": "failed", "unverified": True,
                           "reason": f"续期后读回的到期日仍是 {s.get('expires') or '读不到'}"}
            notes.append((f"idle-ka:{it['id']}:renewfail:{rn.get('rid')}", _info_card(
                it, "⚠️ 续期没读回", "red",
                f"Muse 说续期了(原话:{str(rn.get('reply', ''))[:200] or '空'}),但 {VERIFY_MAX.days} 天内读到的到期日是 "
                f"{s.get('expires') or '读不到'}(续期前 {rn.get('old_expires') or '未知'})。请到 Your listings 看一眼,需要就点 "
                "Renew。⛔ Gideon 不会再自动续这一期。")))
            tags.append("renew_unverified")
    ka, tag = _assistant_readback(ka, s)
    tags += tag
    sg = dict(ka.get("suggest") or {})
    if sg.get("state") == "approved":     # price-change read-back: the read current price = the price the owner approved; an unreadable price also times out with a reminder
        if s.get("price") is not None and round(float(s["price"]), 2) == round(float(sg["to"]), 2):
            ka.update(price_cad=float(sg["to"]), price_at=s["at"], suggest={**sg, "state": "done", "verified_at": s["at"]})
            tags.append("price_verified")
        elif _iso(s["at"]) - _iso(sg["relay_done_at"]) > VERIFY_MAX:
            ka["suggest"] = {**sg, "state": "unverified"}
            notes.append((f"idle-ka:{it['id']}:pricefail:{sg.get('ask')}", _info_card(
                it, "⚠️ 改价没读回", "red", f"你同意降到 C${_money(sg['to'])},已转告 Muse,但 {VERIFY_MAX.days} 天内读到的现价是 "
                f"{'C$' + _money(s['price']) if s.get('price') is not None else '读不到'}。请到 Your listings 看一下价。")))
            tags.append("price_unverified")
    if s["state"] in ("SOLD", "REMOVED") and ka.get("gone_told") != s["state"]:
        ka["gone_told"] = s["state"]
        what = "已标售出" if s["state"] == "SOLD" else "已不在 Marketplace 上(被删 / 下架)"
        notes.append((f"idle-ka:{it['id']}:gone:{s['state']}", _info_card(
            it, "广告" + ("已售出?" if s["state"] == "SOLD" else "不见了"), "orange",
            f"Muse 说这条广告{what},Gideon 库里还是在售。成交请经 Muse 的 record_sale 确认单记(⛔ Gideon 不自己改状态);"
            "不卖了告诉 gideon 撤下。")))
    if s["state"] == "ACTIVE":
        ka.pop("expired_told", None)      # live again: report again if it expires later
    # Expired, explicitly no Renew (unstated RENEW != NO), unreadable expiry: can't renew; Gideon never relists automatically (prevents duplicate listings). Tracked separately,
    # not sharing gone_told with sold / removed (EXPIRED -> REMOVED -> EXPIRED would resend)
    if s["state"] == "EXPIRED" and s.get("renew") is False and not s.get("expires") and not ka.get("expired_told"):
        ka["expired_told"] = s["at"]
        notes.append((f"idle-ka:{it['id']}:expired:{str(s['at'])[:10]}", _info_card(
            it, "广告已过期", "orange",
            "Muse 说这条广告已过期,Marketplace 也没给 Renew,Gideon 续不了。还想卖请在 Facebook 的 Your listings 里重新上架"
            "(⛔ Gideon 不自动重新上架,防重复广告);不卖了告诉 gideon 撤下。")))
    if _noexp(s):
        # Live + unreadable expiry + explicitly no Renew = normal (no card); tell the owner once only after about two weeks
        base = noexp_since(it, ka)
        days = (_iso(s["at"]) - base).days if base else 0
        if base and days >= NOEXP_ALERT_DAYS and ka.get("noexp_stale_told") != base.isoformat():
            ka["noexp_stale_told"] = base.isoformat()
            notes.append((f"idle-ka:{it['id']}:noexp-stale:{base.date().isoformat()}", _info_card(
                it, f"广告 {days} 天没出现 Renew", "orange",
                f"Muse 每天查这条广告,已经连续 {days} 天读不到到期时间、也没看到 Renew(通常上架几天后就会出现),"
                "Gideon 没法替你续期。请打开 Facebook Marketplace 的 Your listings 找到这一条:有 Renew 就点一下;"
                "已经不在了 / 过期了告诉 gideon。之后 Muse 读到 Renew 照常自己续。")))
    _save(store, it, ka, *notes)
    return "/".join(tags)


def _noexp(s: dict) -> bool:
    """Live + unreadable expiry + explicit RENEW NO (unstated != NO)."""
    return s.get("state") == "ACTIVE" and not s.get("expires") and s.get("renew") is False


def noexp_since(it: dict, ka: dict) -> datetime | None:
    """Start of "expiry unreadable, no Renew": the latest of listing (publish / keepalive start), the start of the current continuous `_noexp` streak, and the last renewal request / read-back.
    Continuous streak: reading an expiry / Renew / unstated RENEW / not live in between breaks it and restarts next time."""
    pub = (it.get("draft") or {}).get("publish") or {}
    rn = ka.get("renew") or {}
    ts = [pub.get("sent_at"), ka.get("since"), ka.get("noexp_from"), rn.get("at"), rn.get("verified_at"),
          (ka.get("assistant") or {}).get("verified_at")]      # answered the platform's "still selling" and read back = the platform renewed one period
    got = [_iso(t) for t in ts if t]
    return max(got) if got else None


# ---------------- owner repriced on the platform: the record follows ----------------

def _price_step(store: Store, it: dict, deps) -> str:
    """The price read by the status check differs from the record (the owner changed it on Marketplace) -> the record follows the platform (owner-confirmed rule); ⛔ no question.
    Only live readings not older than the last price record count; below the floor, record it and tell the owner once (the floor appears only on cards to the owner)."""
    ka = _ka(it)
    s = ka.get("status") or {}
    d = it.get("draft") or {}
    price, old = s.get("price"), d.get("price_cad")
    # exact_price: a price stored by the old reading (digits pulled from a wordy field) is never written to the record; wait for the next reading
    if s.get("state") != "ACTIVE" or not price or price <= 0 or not s.get("at") or not s.get("exact_price"):
        return ""
    if ka.get("price_at") and _iso(s["at"]) < _iso(ka["price_at"]):
        return ""
    if isinstance(old, (int, float)) and round(float(old), 2) == round(float(price), 2):
        return ""
    new = int(price) if float(price).is_integer() else round(float(price), 2)
    ka = {**ka, "price_cad": new, "price_at": s["at"], "price_sync": {"from": old, "to": new, "at": s["at"]}}
    floor = B.floor_of(it)
    notes = []
    if floor is not None and new < floor:
        notes.append((f"idle-ka:{it['id']}:price-floor:{_money(new)}", _info_card(
            it, "平台现价低于你设的底价", "orange",
            f"Marketplace 上现价是 C${_money(new)},低于底价 C${_money(floor)}〔仅你可见〕。Gideon 已按平台现价记下;"
            "不是你改的话请到 Your listings 改回来。")))
    _save(store, {**it, "draft": {**d, "price_cad": new}}, ka, *notes)
    return f"price_synced:{_money(old) if isinstance(old, (int, float)) else '无'}->{_money(new)}"


# ---------------- platform "Have you sold this item?": answered from the record ----------------

def _assistant_readback(ka: dict, s: dict) -> tuple[dict, list[str]]:
    """The status question asked after answering (claimed): done only if live and the platform question is no longer pending (ASSISTANT: NONE); ⛔ Muse merely saying it answered is not trusted."""
    a = dict(ka.get("assistant") or {})
    p = dict(a.get("pending") or {})
    if p.get("state") != "claimed" or not p.get("sent_at"):
        return ka, []
    if _iso(s.get("asked") or s["at"]) > _iso(p["sent_at"]) and s.get("state") == "ACTIVE" and s.get("assistant") == "NONE":
        a["pending"] = {**p, "state": "done", "verified_at": s["at"]}
        a["verified_at"] = s["at"]
        return {**ka, "assistant": a}, ["assistant_verified"]
    return ka, []


def _asst_title(it: dict) -> str:
    return B._title(it)


def _assistant_owner(store: Store, it: dict, ka: dict, p: dict, why: str) -> str:
    """Record unclear (live in the DB but Muse reads it isn't / no new status for too long): ⛔ no automatic answer, send an info card for the owner to decide."""
    a = {**(ka.get("assistant") or {}), "pending": {**p, "state": "owner", "reason": why}}
    _save(store, it, {**ka, "assistant": a}, (f"idle-ka:{it['id']}:asst-owner:{p.get('sig')}", _info_card(
        it, "平台问广告卖了没,记录对不上", "orange",
        f"Facebook 的 Marketplace Assistant 问「{p.get('said', '')[:120]}」。{why}\nGideon 没替你答。已经卖了:等 Muse 的 record_sale "
        "确认单(或告诉 gideon 记成交);还在卖:在 Messenger 里选「没卖」。")))
    return "assistant_owner"


def _assistant_fail(store: Store, it: dict, ka: dict, p: dict, why: str, state: str = "failed") -> str:
    a = {**(ka.get("assistant") or {}), "pending": {**p, "state": state, "reason": why}}
    _save(store, it, {**ka, "assistant": a}, (f"idle-ka:{it['id']}:asst-{state}:{p.get('sig')}", _info_card(
        it, "⚠️ 平台提问没答成" if state == "failed" else "⚠️ 平台提问结果不明", "red",
        f"Facebook 的 Marketplace Assistant 问「{p.get('said', '')[:120]}」,Gideon 叫 Muse 回「还没卖」:{why}\n请在 Messenger 的这条"
        "对话里自己选「没卖」。⛔ Gideon 不会重发。")))
    return "assistant_" + state


def _assistant_step(store: Store, it: dict, deps) -> str:
    """A registered platform question (state=todo): wait for a status read after registration -> if live, reply "not sold yet" via Muse (**persist sent before asking**, a new
    request_id only on failed, unknown is never resent); after replying it is claimed, done only when a separate question reads ASSISTANT: NONE; live in the DB but Muse reads otherwise /
    no new status -> ask the owner. "Sold" items are not in listed, the buyer stage doesn't read them, so the platform question never arrives here. Graph `idle-keepalive-assistant`."""
    from . import keepaliveflow as KF
    return KF.assistant(store, it, deps)


# ---------------- renewal (write: persist first, then ask Muse) ----------------

def _renew_step(store: Store, it: dict, deps) -> str:
    """One item's renewal step (including the late approval sheet of the renewal message). Order and branches are graph `idle-keepalive-renew` (keepaliveflow)."""
    from . import keepaliveflow as KF
    return KF.renew(store, it, deps)


def renew_expect(it: dict, s: dict) -> dict:
    """Renewal sheet expectations: the registered item's title (owner's final draft, ASCII as at publishing) + latest read price + listing link (if any)."""
    pub = (it.get("draft") or {}).get("publish") or {}
    final = pub.get("final") or {}
    title = P.ascii_text(final.get("title") or (it.get("draft") or {}).get("title") or "") or ""
    out = {"kind": "renew", "ref": it["id"]}
    if title:
        out["title"] = title
    if s.get("price") is not None:
        out["price"] = P._money(s["price"])
    if (pub.get("listing") or {}).get("url"):
        out["link"] = pub["listing"]["url"]
    return out


def _timeouts(store: Store, it: dict, deps) -> str:
    """Read-back timeout: when Muse never replies / replies unrecognizably, _apply_status never runs — this clock-based fallback turns
    renewal claimed / price change approved older than VERIFY_MAX without read-back into a red card to the owner; no more waiting."""
    now = deps.now()
    ka = _ka(it)
    rn, sg = dict(ka.get("renew") or {}), dict(ka.get("suggest") or {})
    notes, tags = [], []
    if rn.get("state") == "claimed" and now - _iso(rn["at"]) > VERIFY_MAX:
        ka["renew"] = {**rn, "state": "failed", "unverified": True, "reason": "续期后一直没读到新的到期日"}
        notes.append((f"idle-ka:{it['id']}:renewfail:{rn.get('rid')}", _info_card(
            it, "⚠️ 续期没读回", "red", f"Muse 说续期了,但 {VERIFY_MAX.days} 天内都没读到新的到期日(Muse 没回 / 回得认不出)。"
            "请到 Your listings 看一眼,需要就点 Renew。⛔ Gideon 不会再自动续这一期。")))
        tags.append("renew_timeout")
    if sg.get("state") == "approved" and now - _iso(sg["relay_done_at"]) > VERIFY_MAX:
        ka["suggest"] = {**sg, "state": "unverified"}
        notes.append((f"idle-ka:{it['id']}:pricefail:{sg.get('ask')}", _info_card(
            it, "⚠️ 改价没读回", "red", f"你同意降到 C${_money(sg['to'])},已转告 Muse,但 {VERIFY_MAX.days} 天内都没读到现价。"
            "请到 Your listings 看一下价。")))
        tags.append("price_timeout")
    ap = dict((ka.get("assistant") or {}).get("pending") or {})
    if ap.get("state") == "claimed" and ap.get("sent_at") and now - _iso(ap["sent_at"]) > VERIFY_MAX:
        ka["assistant"] = {**ka["assistant"], "pending": {**ap, "state": "failed", "unverified": True,
                                                          "reason": "回答后一直没读到平台那条不再待答"}}
        notes.append((f"idle-ka:{it['id']}:asst-unverified:{ap.get('sig')}", _info_card(
            it, "⚠️ 平台提问没读回", "red", f"Gideon 叫 Muse 回了 Marketplace Assistant「还没卖」,但 {VERIFY_MAX.days} 天内都没读到那条"
            "已答复(Muse 没回 / 回得认不出)。请到 Messenger 的这条对话看一眼,没答就选「没卖」。⛔ Gideon 不会再自动答。")))
        tags.append("assistant_timeout")
    if not notes:
        return ""
    _save(store, it, ka, *notes)
    return "/".join(tags)


def _round_no(rn: dict) -> int:
    n = rn.get("round")
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0


def _ambiguous(rn: dict) -> bool:
    """The last renewal may have succeeded / be awaiting approval: unknown, or Muse said renewed but read-back timed out (failed + unverified;
    old data lacks the unverified key and is recognized by a reason starting with "续期后"). These are never released by cooldown: renewal is requested again only after reading a new expiry
    (a real date different from that period's; if that period was unreadable, no date proves anything, so wait for the owner) or owner confirmation (`release_renew` records released_at)."""
    if rn.get("state") == "unknown":
        return True
    return rn.get("state") == "failed" and bool(rn.get("unverified") or str(rn.get("reason", "")).startswith("续期后"))


def release_renew(store: Store, item_id: str, *, now: datetime | None = None) -> dict:
    """Owner confirms (checked Your listings; the last renewal really failed) -> allow the next renewal: records released_at only when renew is unknown / read-back timeout,
    returns the renew read back after writing. Renewal is then requested only when a status check says it's due (still via renew_due); the new renew replaces it and released_at goes away."""
    it = store.get(item_id)
    if not it:
        raise ValueError(f"{item_id} does not exist")
    ka = _ka(it)
    rn = dict(ka.get("renew") or {})
    if not _ambiguous(rn):
        raise ValueError(f"{item_id} renewal state is {rn.get('state') or 'none'}, not unknown / read-back timeout; nothing to release")
    rn["released_at"] = (now or datetime.now(timezone.utc)).isoformat()
    _save(store, it, {**ka, "renew": rn})
    return _ka(store.get(item_id)).get("renew") or {}


def _renew_fail_notice(it: dict, rn: dict) -> tuple[str, dict]:
    return (f"idle-ka:{it['id']}:renewfail:{rn.get('rid')}", _info_card(
        it, "⚠️ 广告续期失败", "red",
        f"到期日 {rn.get('old_expires') or '未知'},Gideon 叫 Muse 续期没成:{rn.get('reason', '')}\n请到 Facebook 的 Your listings "
        "点 Renew(过期了就重新上架)。⛔ Gideon 不会再自动续这一期。"))


def _renew_unknown(store: Store, it: dict, ka: dict, rn: dict, why: str) -> str:
    rn = {**rn, "state": "unknown", "reason": why}
    _save(store, it, {**ka, "renew": rn}, (f"idle-ka:{it['id']}:renewunknown:{rn.get('rid')}", _info_card(
        it, "⚠️ 续期结果不明", "red", f"{why}。请到 Your listings 看这条广告的到期时间;⛔ Gideon 不会重发续期(之后读到新的到期日,或你确认没续上让 gideon 放行,才会再叫)。")))
    return "renew_unknown"


# ---------------- long without interest: price-drop suggestion (changed only if the owner taps) ----------------

def last_activity(store: Store, it: dict) -> datetime | None:
    """Last interest / change: keepalive start, publishing, price-change read-back, buyer conversations, confirmation requests by Muse (Gideon's own price-drop suggestions don't count)."""
    ka = _ka(it)
    pub = (it.get("draft") or {}).get("publish") or {}
    asks = B.Asks.of(store)
    sg = ka.get("suggest") or {}
    ts = [ka.get("since"), pub.get("sent_at"), ka.get("price_at"), sg.get("at"), sg.get("decided_at")]   # a decline counts from the day of declining
    ts += [r["seen"] for r in asks._q("idle_convo", ("seen",), f" WHERE t.item_id = {lit(it['id'])}", "seen")]
    ts += [a["created"] for a in asks.list(f"t.item_id = {lit(it['id'])} AND t.kind <> {lit(KIND)}")]
    got = [_iso(t) for t in ts if t]
    return max(got) if got else None


def _sync_suggest(store: Store, it: dict, now: datetime) -> dict:
    """Sync the suggestion request's outcome back to the item: owner declines -> declined; approves and relay succeeded (Muse replies OK / verified approval sheet tapped allow / sheet left to the owner) -> approved (await price read-back); relay failed -> relay_*."""
    ka = _ka(it)
    sg = dict(ka.get("suggest") or {})
    if sg.get("state") != "asked":
        return it
    a = B.Asks.of(store).get(sg["ask"])
    rs = ((a or {}).get("relay") or {}).get("state")
    if not a or a["status"] == "pending":
        return it
    if a["status"] == "declined":
        return _save(store, it, {**ka, "suggest": {**sg, "state": "declined", "decided_at": now.isoformat()}})
    # owner = Muse's repricing approval sheet is left to the owner to tap on the phone; an unknown approval result (tapped allow, no read-back / crash while approving) was most likely tapped: all wait for a status check
    # to read the current price (red card after VERIFY_MAX), ⛔ never treat it as a failed relay and suggest a new price drop
    if rs in ("done", "owner") or (rs == "unknown" and ((a.get("relay") or {}).get("approve") or {}).get("calls")):
        return _save(store, it, {**ka, "suggest": {**sg, "state": "approved", "relay_done_at": now.isoformat()}})
    if rs in ("refused", "failed", "unknown"):          # buyers already sent a red card asking the owner to tell Muse directly
        return _save(store, it, {**ka, "suggest": {**sg, "state": "relay_" + rs}})
    return it


def _stale_step(store: Store, it: dict, deps, market) -> str:
    """Long without messages -> price-drop suggestion with market price (confirmation request + card; changed only if the owner taps). Graph `idle-keepalive-stale` (keepaliveflow)."""
    from . import keepaliveflow as KF
    return KF.stale(store, it, deps, market)


def _send_suggest(store: Store, it: dict, deps) -> str:
    """Resend price-drop suggestion cards (with market price) that weren't sent: buyers._ensure_cards skips keepalive_price requests; sent here under the same key."""
    sg = _ka(it).get("suggest") or {}
    if sg.get("state") != "asked":
        return ""
    a = B.Asks.of(store).get(sg["ask"])
    if not a or a.get("card_mid") or a["status"] != "pending":
        return ""
    try:
        mid = deps.send_card(suggest_card(it, a, sg), B.card_key(a))
    except Exception as e:                # not sent: retry next round
        print(f"⛔ {it['id']} price-drop suggestion card not sent: {type(e).__name__}: {e}")
        return "suggest_card_pending"
    if not mid:
        return "suggest_card_pending"
    B.Asks.of(store).update(a, card_mid=mid)
    return "suggest_card_sent"


# ---------------- every scheduled round ----------------

def load_state(path: Path | None = None) -> dict:
    try:
        return json.loads((path or _state_path()).read_text())
    except (OSError, ValueError):
        return {}


def tick(store: Store, deps, *, market=None, state_path: Path | None = None) -> dict:
    """Each round (idle-run, after the buyer stage, under the same lock): resend cards -> status checks (when due; renewal / repricing read-back) -> renewal -> price-drop suggestions -> send cards.
    A failing step / item doesn't block others; the reason is printed. market(it) -> {suggestion, comps, at} (real device = research.refresh_market; None = no suggestions).
    Graph `idle-keepalive` (keepaliveflow; doc docs/design/idle-keepalive-graph.md)."""
    from . import keepaliveflow as KF
    return KF.tick(store, deps, market=market, state_path=state_path)
