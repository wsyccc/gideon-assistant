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

from ..dev.backlogdb import lit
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
KEYS = ("REF", "STATUS", "EXPIRES", "PRICE", "RENEW", "CANNOT")
_KEY = re.compile(r"(?<![A-Za-z_])\**(" + "|".join(KEYS) + r")\**\s*:\s*\**", re.I)
_DATE_FMTS = ("%Y-%m-%d", "%Y/%m/%d", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%B %d %Y")


def _iso(v) -> datetime:
    return B._iso(v)


def _money(v) -> str:
    return f"{float(v):g}"


def _in_hours(now: datetime) -> bool:
    return CHECK_HOURS[0] <= now.astimezone(HOME_TZ).hour < CHECK_HOURS[1]


# ---------------- pure functions: prompts and parsing ----------------

def status_prompt(items: list[dict]) -> str:
    """Read-only status check. Never write "don't call any tools": Muse needs tools to read Your listings, and with that phrasing it replied "no tools, can't check"."""
    rows = "; ".join(f'REF {it["id"]} "{B._title(it)[:80]}"' for it in items[:MAX_ITEMS])
    return B.app_safe(
        "Hi Muse, this is Gideon with a read-only check for Alex: use only your read-only Marketplace access to look; "
        "do not change, renew or relist anything, do not message buyers and do not call ask_owner or record_sale for "
        f"this. Look at these Facebook Marketplace listings of Alex in Your listings: {rows}. Reply with one block per listing, blocks separated by a line ---, each block exactly "
        "these lines: REF: the ref above. STATUS: ACTIVE, SOLD, EXPIRED, REMOVED or UNKNOWN. EXPIRES: the date the "
        "listing expires or needs renewing as YYYY-MM-DD, or UNKNOWN. PRICE: the price now shown, number only. RENEW: "
        "YES if Marketplace offers Renew for it right now, otherwise NO.")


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
        out[ref] = {"state": st, "expires": exp.isoformat() if exp else None, "price": P.price_of(b.get("PRICE")),
                    "renew": {"YES": True, "NO": False}.get(b.get("RENEW", "").upper().strip(" .,!"))}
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
    """Current price: latest status check reading (follows external price changes) > read-back-verified price change > listing read-back > final draft > draft."""
    d = it.get("draft") or {}
    ka = d.get("keepalive") or {}
    pub = d.get("publish") or {}
    for v in ((ka.get("status") or {}).get("price"), ka.get("price_cad"), (pub.get("listing") or {}).get("price_cad"),
              (pub.get("final") or {}).get("price_cad"), d.get("price_cad")):
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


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
    return (ka.get("renew") or {}).get("state") == "claimed" or (ka.get("suggest") or {}).get("state") == "approved"


def need_check(it: dict, now: datetime) -> bool:
    s = _ka(it).get("status") or {}
    if not s.get("at"):
        return True
    return now - _iso(s["at"]) >= (VERIFY_GAP if _verifying(it) else CHECK_GAP)


def _check(store: Store, listed: list[dict], st: dict, deps) -> str:
    now = deps.now()
    pend = st.get("pending")
    if pend:
        if now - _iso(pend["at"]) > STATUS_WAIT:
            st.pop("pending", None)
            return "status_gave_up"
        try:
            got = deps.peek(pend["sent"], f"{pend['rid']}-pk{int(pend.get('polls', 0))}")
        except Exception as e:          # phone not driven (check-in window / held): look again next round
            return f"status_peek_skip:{type(e).__name__}"
        pend["polls"] = int(pend.get("polls", 0)) + 1
        if got.get("found") and got.get("status") == "done" and not got.get("truncated"):
            st.pop("pending", None)
            return _on_status(store, str(got.get("reply", "")), pend["rid"], pend["refs"], deps, asked=pend["at"])
        if got.get("status") == "approval" and not pend.get("told"):
            return "status_" + _status_allow(deps, pend)
        return "status_waiting"
    if not _in_hours(now):
        return "quiet_hours"
    if st.get("retry_at") and now < _iso(st["retry_at"]):
        return "retry_later"
    if st.get("last_try") and now - _iso(st["last_try"]) < VERIFY_GAP:
        return "not_due"
    todo = sorted((it for it in listed if need_check(it, now)), key=lambda it: (_ka(it).get("status") or {}).get("at") or "")
    if not todo:
        return "not_due"
    items = todo[:MAX_ITEMS]
    text = status_prompt(items)
    refs = [it["id"] for it in items]
    rid = f"idle-ka-{now.strftime('%Y%m%d%H%M')}"
    status, res, msg = deps.chat(text, rid)
    if status == "failed":              # not sent: retry after FAIL_GAP (rid per minute, new id)
        st["retry_at"] = (now + FAIL_GAP).isoformat()
        return f"status_failed:{msg[:60]}"
    st["last_try"] = now.isoformat()
    st.pop("retry_at", None)
    rs = str(res.get("reply_status", ""))
    if status == "succeeded" and rs == "done" and not res.get("truncated"):
        return _on_status(store, str(res.get("reply", "")), rid, refs, deps, asked=now.isoformat())
    # Incomplete / awaiting approval / unknown: a read-only question; look back over the next rounds (never resend the same message)
    st["pending"] = {"sent": text, "rid": rid, "at": now.isoformat(), "polls": 0, "refs": refs}
    if rs == "approval":
        return f"status_pending:{status}/{rs}/" + _status_allow(deps, st["pending"])
    return f"status_pending:{status}/{rs}"


def auto_allow(deps, expect: dict, rid: str) -> tuple[str, str]:
    """Tap Muse's approval sheet after verification via muse.approve -> (allow / deny / skip / none / failed / unknown, reason).
    No deps.approve -> skip. deps.approve raising = unknown whether it tapped -> unknown (callers must not re-tap)."""
    fn = getattr(deps, "approve", None)
    if fn is None:
        return "skip", "这台机器没接自动点审批"
    try:
        status, res, msg = fn(expect, rid)
    except Exception as e:
        return "unknown", f"{type(e).__name__}: {e}"[:200]
    if status in P.NOT_RUN:
        return "failed", f"{status}:{str(msg)[:200]}"
    if status != "succeeded":
        return "unknown", f"点了审批单但没读回结果({status})"
    return str(res.get("decision") or "skip"), "；".join(str(r) for r in res.get("reasons") or [])[:300]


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
            out.append(f"{ref}={_apply_status(store, it, {**s, 'at': now.isoformat(), 'rid': rid, 'asked': asked or now.isoformat()})}")
        except Conflict:
            out.append(f"{ref}=conflict")
    return "status:" + ",".join(out) + ("" if ok else "/partial")


def _apply_status(store: Store, it: dict, s: dict) -> str:
    """One item's new status: record -> verify renewal / repricing read-back -> sold / removed / unreadable-expiry alerts (once each)."""
    prev = _ka(it).get("status") or {}
    ka = {**_ka(it), "status": s}
    ka.setdefault("since", s["at"])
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
    sg = dict(ka.get("suggest") or {})
    if sg.get("state") == "approved":     # price-change read-back: the read current price = the price the owner approved; an unreadable price also times out with a reminder
        if s.get("price") is not None and round(float(s["price"]), 2) == round(float(sg["to"]), 2):
            ka.update(price_cad=float(sg["to"]), price_at=s["at"], suggest={**sg, "state": "done", "verified_at": s["at"]})
            tags.append("price_verified")
        elif _iso(s["at"]) - _iso(sg["relay_done_at"]) > VERIFY_MAX:
            ka["suggest"] = {**sg, "state": "unverified"}
            notes.append((f"idle-ka:{it['id']}:pricefail:{sg.get('ask')}", _info_card(
                it, "⚠️ 改价没读回", "red", f"你同意降到 C${_money(sg['to'])},Muse 回了 OK,但 {VERIFY_MAX.days} 天内读到的现价是 "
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
    ts = [pub.get("sent_at"), ka.get("since"), ka.get("noexp_from"), rn.get("at"), rn.get("verified_at")]
    got = [_iso(t) for t in ts if t]
    return max(got) if got else None


# ---------------- renewal (write: persist first, then ask Muse) ----------------

def _renew_step(store: Store, it: dict, deps) -> str:
    now = deps.now()
    ka = _ka(it)
    s = ka.get("status") or {}
    rn = dict(ka.get("renew") or {})
    st = rn.get("state")
    if st == "sent":                      # last round asked Muse without recording a result: never resend
        return _renew_unknown(store, it, ka, rn, "叫 Muse 续期之后没记下结果(进程中断)")
    if st == "claimed" and _in_hours(now):
        return _renew_late_approval(store, it, ka, rn, s, deps)
    if st == "claimed" or not s.get("at") or now - _iso(s["at"]) > CHECK_GAP or not _in_hours(now):
        return ""                         # awaiting read-back / status too old (wait for the next check) / no waking the phone at night
    if not renew_due(s, now.astimezone(HOME_TZ).date()):
        if st == "todo":                  # not sent last time and no longer needs renewal (sold / removed / expiry farther away): cancel, never ask again
            _save(store, it, {**ka, "renew": {**rn, "state": "cancelled", "reason": f"最新状态 {s.get('state')} 不用续期"}})
            return "renew_cancelled"
        return ""
    if st != "todo":
        per = s.get("expires") or "noexp"
        same = rn.get("for") == per and per != "noexp"      # unreadable expiry has no "period" to compare; only the cooldown applies
        old = rn.get("for") or "noexp"
        stale = "noexp" in (per, old) or per <= old    # no expiry later than that period read = no proof of a new period (if that period was unreadable, nothing read proves anything)
        if st in ("failed", "unknown", "done", "cancelled") and not rn.get("released_at") and (
                same or now - _iso(rn["at"]) < RENEW_COOLDOWN or (_ambiguous(rn) and stale)):
            return ""                     # this period was already renewed / failed / unknown: never ask again (failed / unknown already told the owner);
                                          # unknown / read-back timeout aren't released by the cooldown either; needs a new expiry or owner release
        rn = {"state": "todo", "tries": 0, "for": per, "old_expires": s.get("expires"), "round": _round_no(rn) + 1}
    elif (s.get("expires") or "noexp") != rn.get("for"):  # expiry changed on retry: period / read-back baseline follow this send's state
        rn = {**rn, "for": s.get("expires") or "noexp"}
    tries = int(rn.get("tries", 0))
    # round = this item's renewal round (incremented each time, not by clock): renewing the same period again after cooldown / owner release needs a new request_id
    # (otherwise the executor replays the old receipt without sending); old records without round have no -r segment in rid, so no collision
    rid = f"idle-renew-{it['id']}-{rn['for']}" + (f"-r{rn['round']}" if rn.get("round") else "") + f"-{tries}"
    # The read-back baseline follows the state **at this send** (on retry the state may have changed: first triggered by Renew but unsent, Renew gone on retry)
    rn = {**rn, "state": "sent", "rid": rid, "at": now.isoformat(), "old_expires": s.get("expires"),
          "renew_seen": s.get("renew") is True}
    it = _save(store, it, {**ka, "renew": rn})          # persist state=sent first, then ask Muse
    ka = _ka(it)
    status, res, msg = deps.chat(renew_prompt(it), rid)
    if status == "failed":                # executor explicitly didn't send: retry with a new request_id
        tries += 1
        if tries < RENEW_TRIES:
            _save(store, it, {**ka, "renew": {**rn, "state": "todo", "tries": tries, "last_error": msg[:200]}})
            return "renew_retry"
        rn = {**rn, "state": "failed", "tries": tries, "reason": f"连续 {tries} 次没发出去:{msg[:120]}"}
        _save(store, it, {**ka, "renew": rn}, _renew_fail_notice(it, rn))
        return "renew_failed"
    if status != "succeeded":
        return _renew_unknown(store, it, ka, rn, f"叫 Muse 续期的消息结果不明({status}:{msg[:80]})")
    reply, rs = str(res.get("reply", "")), str(res.get("reply_status", ""))
    why = P.said_cannot(reply) if rs == "done" else ""
    if why:
        rn = {**rn, "state": "failed", "reply": reply[:600], "reason": f"Muse 说续不了:{why[:200]}"}
        _save(store, it, {**ka, "renew": rn}, _renew_fail_notice(it, rn))
        return "renew_cannot"
    # Muse saying it renewed (or awaiting approval / incomplete) only counts as claimed: done only when a separate question reads the new expiry (_apply_status)
    claimed = parse_date(P.fields(reply).get("EXPIRES", "")) if rs == "done" else None
    rn = {**rn, "state": "claimed", "reply": reply[:600], "reply_status": rs,
          "claimed_expires": claimed.isoformat() if claimed else None}
    notes = []
    if rs == "approval":                  # Muse awaits approval: verify the renewal sheet (title / current price) and tap it ourselves
        d, why = auto_allow(deps, renew_expect(it, s), f"{rid}-ap")
        rn["approve"] = {"decision": d, "reason": why}
        if d == "deny":                   # sheet mismatched and deny was tapped: not renewed; red card asks the owner to look
            rn = {**rn, "state": "failed", "reason": f"Muse 的续期审批单对不上,Gideon 点了拒绝:{why}"}
            _save(store, it, {**ka, "renew": rn}, _renew_fail_notice(it, rn))
            return "renew_denied"
        if d not in ("allow", "none"):     # none = no sheet on screen any more (a later status check reads back the expiry)
            notes.append((f"idle-ka:{it['id']}:renewallow:{rid}", _info_card(
                it, "Muse 续期的审批要你看一眼", "blue", f"Muse 要续期这条广告,在 MI 6 的 Meta AI App 里等批准,Gideon 这次没替你点:"
                f"{why or d}\n请在手机上核对是续期这一条再点允许。批了之后 Gideon 会再查一次到期时间核对。")))
    _save(store, it, {**ka, "renew": rn}, *notes)
    return "renew_claimed"


def _renew_late_approval(store: Store, it: dict, ka: dict, rn: dict, s: dict, deps) -> str:
    """The renewal message didn't finish that round (streaming / timeout / unmatched): the approval sheet may appear later. Within STATUS_WAIT, each round
    looks via muse.approve (it reads the screen itself; no sheet = none), at most STATUS_APPROVE_MAX times; tapped / denied / can't tap handled as in the same round."""
    tries = int(rn.get("late_tries", 0))
    if (rn.get("reply_status") not in ("streaming", "timeout", "unmatched") or rn.get("approve")
            or tries >= STATUS_APPROVE_MAX or deps.now() - _iso(rn["at"]) > STATUS_WAIT):
        return ""
    d, why = auto_allow(deps, renew_expect(it, s), f"{rn['rid']}-apl{tries}")
    rn = {**rn, "late_tries": tries + 1}
    if d == "none":                       # not shown yet (or already tapped away): look again next round
        _save(store, it, {**ka, "renew": rn})
        return "renew_late_none"
    rn["approve"] = {"decision": d, "reason": why, "late": True}
    if d == "deny":
        rn = {**rn, "state": "failed", "reason": f"Muse 的续期审批单对不上,Gideon 点了拒绝:{why}"}
        _save(store, it, {**ka, "renew": rn}, _renew_fail_notice(it, rn))
        return "renew_denied"
    notes = [] if d == "allow" else [(f"idle-ka:{it['id']}:renewallow:{rn['rid']}", _info_card(
        it, "Muse 续期的审批要你看一眼", "blue", f"Muse 要续期这条广告,在 MI 6 的 Meta AI App 里等批准,Gideon 这次没替你点:"
        f"{why or d}\n请在手机上核对是续期这一条再点允许。批了之后 Gideon 会再查一次到期时间核对。"))]
    _save(store, it, {**ka, "renew": rn}, *notes)
    return f"renew_late_{d}"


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
            it, "⚠️ 改价没读回", "red", f"你同意降到 C${_money(sg['to'])},Muse 回了 OK,但 {VERIFY_MAX.days} 天内都没读到现价。"
            "请到 Your listings 看一下价。")))
        tags.append("price_timeout")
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
    """Sync the suggestion request's outcome back to the item: owner declines -> declined; approves and Muse replies OK -> approved (await price read-back); relay failed -> relay_*."""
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
    if rs == "done":
        return _save(store, it, {**ka, "suggest": {**sg, "state": "approved", "relay_done_at": now.isoformat()}})
    if rs in ("refused", "failed", "unknown"):          # buyers already sent a red card asking the owner to tell Muse directly
        return _save(store, it, {**ka, "suggest": {**sg, "state": "relay_" + rs}})
    return it


def _stale_step(store: Store, it: dict, deps, market) -> str:
    now = deps.now()
    ka = _ka(it)
    if (ka.get("suggest") or {}).get("state") in ("asked", "approved") or not _in_hours(now):
        return ""
    s = ka.get("status") or {}
    if s.get("state") != "ACTIVE" or now - _iso(s["at"]) > 2 * CHECK_GAP:
        return ""                         # latest status isn't live / status too old (status checks keep failing): no suggestion
    last = last_activity(store, it)
    if last is None or now - last < timedelta(days=STALE_DAYS):
        return ""
    cur = current_price(it)
    if cur is None:
        return ""
    days = (now - last).days
    try:
        mk = {**market(it), "fresh": True}
    except Exception as e:                # re-research failed: keep the pre-listing research and say so on the card
        r = it.get("research") or {}
        mk = {"suggestion": r.get("suggestion") or {}, "comps": r.get("comps") or [], "at": r.get("at", ""),
              "fresh": False, "error": f"{type(e).__name__}: {e}"[:120]}
    mk = {k: mk.get(k) for k in ("suggestion", "at", "fresh", "error")} | {"comps": (mk.get("comps") or [])[:5]}
    to = suggest_price(cur, B.floor_of(it), mk.get("suggestion"))
    if to is None:                        # already at the floor: tell the owner once, look again after STALE_DAYS
        _save(store, it, {**ka, "suggest": {"state": "at_floor", "at": now.isoformat(), "from": cur, "market": mk}},
              (f"idle-ka:{it['id']}:floor:{now.date().isoformat()}", _info_card(
                  it, "长期没人问,已到底价", "orange",
                  f"已经 {days} 天没人问;现价 C${_money(cur)} 已到底价〔仅你可见〕,Gideon 不再建议降价。\n" + _market_lines(mk)
                  + "\n要撤下或换个说法告诉 gideon。")))
        return "at_floor"
    # A request was created last time but not recorded on the item (crash / Conflict): claim the request still awaiting the owner; never create a second one
    known = set(ka.get("asks") or [])
    old = [x for x in B.Asks.of(store).list(f"t.item_id = {lit(it['id'])} AND t.kind = {lit(KIND)} AND t.status IN "
                                            "('pending', 'approved')") if x["id"] not in known]   # includes orphan requests already approved
    if old:
        a = old[-1]
        to = float(a["amount_cad"])
    else:
        a, _new = B.ask(store, it, kind=KIND, amount=to, summary=(
            f"Gideon suggests lowering the listing price from {_money(cur)} to {to} CAD (no buyer messages for {days} days, "
            f"{now.date().isoformat()})"))   # dated: request keys are content-based, so a new suggestion with the same numbers must not collide with an old declined one
    sg = {"state": "asked", "ask": a["id"], "at": now.isoformat(), "from": cur, "to": to, "days": days, "market": mk}
    it = _save(store, it, {**ka, "suggest": sg, "asks": [*known, a["id"]][-20:]})
    _send_suggest(store, it, deps)
    return f"suggest:{_money(cur)}->{_money(to)}"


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
    A failing step / item doesn't block others; the reason is printed. market(it) -> {suggestion, comps, at} (real device = research.refresh_market; None = no suggestions)."""
    out: dict = {}
    if not store.list("listed"):
        return out
    st = load_state(state_path)

    def each(name, fn):
        for it in store.list("listed"):
            try:
                r = fn(it)
            except Conflict:
                r = "conflict"
            except Exception as e:  # UnknownWrite lands here too: read the DB first, never rerun
                r = f"error:{type(e).__name__}"
                print(f"⛔ keepalive {name} {it['id']} failed: {type(e).__name__}: {e}")
            if r:
                out[f"{name}:{it['id']}"] = r

    each("cards", lambda it: _flush(store, it, deps))
    try:
        out["status"] = _check(store, store.list("listed"), st, deps)
    except Exception as e:
        out["status"] = f"error:{type(e).__name__}"
        print(f"⛔ keepalive status check failed: {type(e).__name__}: {e}")
    finally:
        B.save_state(st, state_path or _state_path())
    each("sync", lambda it: _sync_suggest(store, it, deps.now()) and "")
    each("suggest_card", lambda it: _send_suggest(store, it, deps))
    each("timeout", lambda it: _timeouts(store, it, deps))
    each("renew", lambda it: _renew_step(store, it, deps))
    if market is not None:
        each("stale", lambda it: _stale_step(store, it, deps, market))
    each("cards", lambda it: _flush(store, it, deps))
    return out
