# -*- coding: utf-8 -*-
"""Trade-confirmation mail → structured trades. The model only reads the mail and extracts fields; everything else
is code: candidate detection (sender domain + keywords), field normalization, **anti-invention** (symbols / numbers
must actually appear in the body, otherwise nulled and flagged), amount consistency check, source excerpt (cut by
code, never written by the model). Model unavailable → None (caller records nothing, retries next run)."""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Vancouver")
# Trade keywords match English and Chinese mail text (Chinese entries by design).
TRADE_WORDS = ("filled", "executed", "bought", "sold", "purchase", "order", "recurring", "trade", "buy", "sell",
               "成交", "买入", "卖出", "定投")
EXCERPT_CHARS = 800
BODY_CHARS = 6000


def visible(text: str) -> str:
    """The body shown to the model and the only body used as evidence: first BODY_CHARS chars; a cut inside a word /
    number backs off to the previous whitespace, ⛔ never leaving half a number ($123.45 cut to $123 would let the
    model copy 123 and the check accept it)."""
    if len(text) <= BODY_CHARS:
        return text
    cut = text[:BODY_CHARS]
    if text[BODY_CHARS].isspace():
        return cut
    i = max(cut.rfind(" "), cut.rfind("\n"), cut.rfind("\t"))
    return cut[:i] if i > 0 else re.sub(r"[0-9.,$€£¥]+$", "", cut)      # no whitespace at all: drop the trailing digit run
_NUM_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?")


def is_candidate(h: dict, body: dict, conf: dict) -> bool:
    """Sender domain in [invest].domains and a trade keyword in subject / body start (code check, so login mails etc. never call the model)."""
    inv = conf.get("invest") or {}
    frm = (h.get("from_addr") or "").lower().rsplit("@", 1)[-1]
    if not any(frm == d or frm.endswith("." + d) for d in (x.lower() for x in inv.get("domains", []))):
        return False
    hay = ((h.get("subject") or "") + " " + (body.get("text") or "")[:2000]).lower()
    return any(w in hay for w in inv.get("keywords", TRADE_WORDS))


def build_prompt(h: dict, body: dict) -> str:
    return (
        "Below is an ExampleBroker mail. Decide whether it is a securities trade confirmation (a buy / sell that was "
        "filled; deposits, dividends, tax forms, logins, failed / rejected recurring buys do not count); if so, extract "
        "every trade. ⛔ Fields not stated in the mail are null: do not guess, compute or fill in.\n"
        "Output JSON only: {\"is_trade\": true/false, \"trades\": [{\"executed_at\": \"fill time ISO8601 (if the mail has no time zone, write the local time as-is) or null\", "
        "\"account_type\": \"RRSP / TFSA / NONREG (non-registered, personal, cash, margin account) / OTHER or null\", \"account_note\": \"the account wording from the mail\", "
        "\"symbol\": \"ticker such as XDIV, QQC, VFV (uppercase, no exchange suffix) or null\", \"side\": \"buy / sell or null\", "
        "\"quantity\": number of shares or null, \"price\": fill price number or null, \"amount\": trade amount number or null, "
        "\"currency\": \"CAD / USD or null\", \"fee\": fee number or null}]}\n"
        f"From: {h.get('from_name', '')} <{h.get('from_addr', '')}>\nSubject: {h.get('subject', '')}\nDate: {h.get('date', '')}\n"
        f"Body:\n{visible(body.get('text') or '')}")


def _to_float(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(str(v).replace(",", "").replace("$", "").strip())
    except ValueError:
        return None
    return f if f >= 0 else None


def _account(v) -> str | None:
    s = str(v or "").strip().upper().replace("-", "").replace(" ", "")
    if not s or s in ("NULL", "NONE"):
        return None
    if "RRSP" in s:
        return "RRSP"
    if "TFSA" in s:
        return "TFSA"
    if s.startswith("NONREG") or any(k in s for k in ("NONREGISTERED", "PERSONAL", "CASH", "MARGIN", "非注册", "个人")):
        return "NONREG"
    return "OTHER"


def _ts(v) -> tuple[str | None, str]:
    if not v:
        return None, ""
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
    except ValueError:
        return None, "executed_at_unparsed"
    if d.tzinfo is None:
        return d.replace(tzinfo=TZ).isoformat(), "tz_assumed_local"
    return d.isoformat(), ""


def normalize(raw: dict, text: str) -> dict:
    """One model trade → a DB row (without message_id / seq / email_date / raw_excerpt). Fields that are missing / not in the body become None and are flagged."""
    flags: list[str] = []
    nums = {round(float(m.group().replace(",", "")), 6) for m in _NUM_RE.finditer(text)}
    low = text.lower()
    out: dict = {}
    sym = str(raw.get("symbol") or "").strip().upper()
    if sym in ("", "NULL", "NONE"):
        sym = ""
    if sym and not re.fullmatch(r"[A-Z0-9.\-]{1,12}", sym):
        flags.append("symbol_invalid")
        sym = ""
    if sym and sym.lower() not in low:
        flags.append("symbol_not_in_text")
        sym = ""
    out["symbol"] = sym or None
    side = str(raw.get("side") or "").strip().lower()
    out["side"] = side if side in ("buy", "sell") else None
    for k in ("quantity", "price", "amount", "fee"):
        f = _to_float(raw.get(k))
        if f is not None and round(f, 6) not in nums:
            flags.append(f"{k}_not_in_text")
            f = None
        out[k] = f
    cur = str(raw.get("currency") or "").strip().upper()
    out["currency"] = cur if cur in ("CAD", "USD") else None
    out["account_type"] = _account(raw.get("account_type"))
    out["account_note"] = str(raw.get("account_note") or "")[:200]
    out["executed_at"], f = _ts(raw.get("executed_at"))
    if f:
        flags.append(f)
    q, p, a = out["quantity"], out["price"], out["amount"]
    if q and p and a and abs(q * p - a) > max(0.05 * a, 0.5) and abs(q * p + (out["fee"] or 0) - a) > max(0.05 * a, 0.5):
        flags.append("amount_mismatch")
    out["flags"] = ",".join(flags)
    return out


def extract(h: dict, body: dict, *, classify) -> list[dict] | None:
    """→ this mail's trade rows ([] = not a trade confirmation); None = model unavailable / invalid output (nothing recorded, retry next run). classify(prompt) → dict | None."""
    res = classify(build_prompt(h, body))
    if not isinstance(res, dict) or "is_trade" not in res:
        return None
    if str(res.get("is_trade")).lower() != "true":
        return []
    text = (body.get("text") or "")
    excerpt = re.sub(r"\s+", " ", re.sub(r"[\u200b-\u200f\u2060\ufeff\u00ad\u034f]", "", text)).strip()[:EXCERPT_CHARS]   # strip zero-width preview-padding characters
    items = res.get("trades") if isinstance(res.get("trades"), list) else []
    seen = visible(text)          # numbers / symbols count only from what the model saw (footer numbers beyond it must not vouch for invented values)
    rows = [normalize(t, seen) for t in items if isinstance(t, dict)]
    if not rows:                                             # a trade confirmation with no extracted trade: one empty shell row + source, ⛔ never invent
        rows = [{**{c: None for c in ("symbol", "side", "quantity", "price", "amount", "currency", "account_type", "executed_at")},
                 "account_note": "", "flags": "extract_empty"}]
    for r in rows:
        r["raw_excerpt"] = excerpt
        r["email_date"] = _email_date(h.get("date", ""))
    return rows


def _email_date(s: str) -> str | None:
    from email.utils import parsedate_to_datetime
    try:
        return parsedate_to_datetime(s).isoformat()
    except (TypeError, ValueError):
        return None


def classify_real(prompt: str) -> dict | None:
    from gideon.agents.runner import AgentTask, run_agent
    res = run_agent(AgentTask(name="invest-extract", prompt=prompt, expect="json", required_keys=("is_trade",),
                              tools="none", timeout_sec=300, priority="background"))
    if not res.ok:
        print("trade extraction failed: " + "; ".join(f"{a.backend}:{a.status} {a.detail[:100]}" for a in res.attempts))
        return None
    return res.data


def ingest(h: dict, body: dict, conf: dict, store, *, classify=classify_real) -> tuple[str, int]:
    """Shared entry for watch / backfill → ("not_candidate"|"not_trade"|"have"|"recorded"|"retry", row count).
    Rows for this message_id already exist → no model call (idempotent); DB or model down → retry, never swallowed."""
    from ..dev.backlogdb import DbError
    from .store import InvestError
    if not is_candidate(h, body, conf):
        return "not_candidate", 0
    mid = h["message_id"]
    try:
        if store.has(mid):
            return "have", 0
        rows = extract(h, body, classify=classify)
        if rows is None:
            return "retry", 0
        if not rows:
            return "not_trade", 0
        got = store.record(mid, rows)
    except (InvestError, DbError) as e:
        print(f"trade recording failed ({mid}): {e}")
        return "retry", 0
    return "recorded", len(got)
