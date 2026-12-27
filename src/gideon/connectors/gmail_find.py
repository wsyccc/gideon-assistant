# -*- coding: utf-8 -*-
"""`gmail.search` (read-only, Alex only): find old mail in Gmail by content (`mails`), and for "send a mail about that Strata
message" find whom to send to and which mail to continue (`candidates`). Doc: docs/design/gmail-compose-search.md.
- Role words like "物业 / strata" (property manager) are only content clues: the topic keywords are also searched alone, so
  mail without the role word is found; the sender filter accepts full addresses only (`sender`), and if it misses, the search
  falls back to content and says so. `candidates` still uses only the two passes name × topic / name.

- Method: X-GM-RAW on All Mail (counterpart name × topic keywords, then name alone), newest `PER_QUERY` each; Message-IDs
  recorded from notices Elsa pushed (`hint_ids`) are included. IMAP is always readonly + PEEK (connection / headers reuse `gmail.py`).
- Whom to reply to: a real person → their address (Reply-To if present); a mail Alex sent → its recipients; a non-receiving
  address such as noreply → the contact address written in the body (a property notice saying "please send to pm@…").
  Bulk mail (unsubscribe header) that Alex never wrote to does not count.
- Scoring and "sure" (`confident`) are all code: topic keywords in the subject weigh most, then the name / pushed by Elsa /
  Alex wrote to it; sure only if there is one candidate; or only the top mail's **subject** is about the matter; or the top
  matches the topic, the second does not and the gap is ≥ `LEAD` — otherwise Alex picks by button.
"""
from __future__ import annotations

import email
import imaplib
import re
from datetime import datetime
from email import policy
from email.utils import getaddresses

from .. import config
from ..agents.high import scrub_for_cloud
from ..core.executor import BeforeEffectError
from ..core.identity import addresses_of
from ..timeutil import home_tz
from . import gmail as G

PER_QUERY = 30                  # newest mails taken per query
MAX_BODY_READS = 20             # max noreply bodies read for a contact address
MAX_PER_BODY = 3                # max contact addresses taken from one body
MAX_CANDIDATES = 4              # candidate (button) cap returned to the caller
SENT_CHECK = 8                  # for this many top addresses check whether Alex ever wrote to them
LEAD = 5
SENT_SCAN = 10                  # when checking Sent for a real mail to an address, look back at most this many
TERM_RE = re.compile(r"[^\w\u3400-\u9fff@.\- ]+")
MAILS_MAX = 20                  # max mails listed in `mails`
MAILS_BODY = 6                  # of these, read bodies of the top ones: summary + contact address in noreply mail (must fit the model's 12000-char limit)
SNIPPET = 100
SUBJECT_MAX = 100
URL_RE = re.compile(r"https?://\S+")
#: Mail with verification codes / passwords / one-time links: no summary, mask digit codes in the subject (values sit before or after labels, ⛔ no label-based masking)
SENSITIVE_RE = re.compile(r"(?i)verif(?:y|ication)|one[- ]time|pass[- ]?code|password|\bOTP\b|\bPIN\b|security code|"
                          r"(?:sign|log)[- ]?in code|\bcode\b\W{0,6}(?:is\W{0,3})?\d{4,8}|\d{4,8}\W.{0,20}\bcode\b|"
                          r"验证码|动态码|校验码|密码|口令")
CODE_RE = re.compile(r"(?<![\w#])\d[\d\- ]{2,8}\d(?!\w)")
# Chinese by design: these notes and the BeforeEffectError texts below end up in the reply to Alex (as in gmail.py).
CAPPED = "命中超过单次上限,只看了最新的一批;加日期或更具体的词收窄。"
NO_HIT = ("按这些词没搜到(只说明这些词没命中,⛔ 说没有这封信):换邮件里会用的英文同义词再搜,"
          "或问他大概日期 / 主题里的词。⛔ 编邮箱地址。")
SENDER_MISS = "指定的发件地址没有命中,下面是不限发件人、按内容搜的结果。"
SENDER_ONLY_MISS = "指定的发件地址没有命中;要按内容找请给事情关键词(topic)。"
PARTIAL = "列表 / 摘要没读全,⛔ 当作全部结果。"
HDRS = "FROM REPLY-TO TO CC SUBJECT MESSAGE-ID DATE LIST-UNSUBSCRIBE"


def words(v, limit: int) -> list[str]:
    """Comma / 顿号 separated words → clean search words (Gmail syntax characters such as quotes and brackets removed, deduped, length and count capped)."""
    out: list[str] = []
    for w in re.split(r"[,，、;\n]+", str(v or "")):
        w = " ".join(TERM_RE.sub(" ", w).split())[:40].strip(" -.")
        if len(w) >= 2 and w.lower() not in (x.lower() for x in out) and w.upper() not in ("OR", "AND"):
            out.append(w)
    return out[:limit]


def _group(ws: list[str]) -> str:
    return "(" + " OR ".join(f"({w})" if " " in w else w for w in ws) + ")"


def _raw_search(c, q: str) -> list[int]:
    if q.isascii():
        return G._search(c, "X-GM-RAW", f'"{q}"')
    c.literal = q.encode("utf-8")                       # Chinese keywords: UTF-8 literal
    typ, data = c.uid("SEARCH", "CHARSET", "UTF-8", "X-GM-RAW")
    if typ != "OK":
        raise imaplib.IMAP4.error("SEARCH failed")
    return sorted(int(x) for x in (data[0] or b"").split())


def _head(c, uid: int) -> dict:
    typ, data = c.uid("FETCH", str(uid), f"(BODY.PEEK[HEADER.FIELDS ({HDRS})])")
    if typ != "OK":
        raise imaplib.IMAP4.error(f"FETCH {uid} failed")
    raw = next((d[1] for d in data if isinstance(d, tuple) and len(d) > 1), b"")
    m = email.message_from_bytes(raw, policy=policy.compat32)

    def people(k: str) -> list[tuple[str, str]]:
        return [(n.strip().strip('"'), a.strip().lower()) for n, a in getaddresses([G._dh(m.get(k))])
                if G.ADDR_RE.fullmatch(a.strip())]
    frm, rt = people("From"), people("Reply-To")
    return {"uid": uid, "from": frm[0] if frm else ("", ""), "reply_to": rt[0] if rt else None, "to": people("To"),
            "cc": people("Cc"), "subject": " ".join(G._dh(m.get("Subject")).split()), "message_id": (m.get("Message-ID") or "").strip(),
            "ts": G._ts(m.get("Date")) or 0.0, "bulk": bool(m.get("List-Unsubscribe"))}


def _name_from(addr: str) -> str:
    return " ".join(p.capitalize() for p in re.split(r"[._\-]+", addr.split("@")[0]) if p)


def _targets(c, h: dict, terms: list[str], me: set[str], reads: list[int]) -> list[tuple[str, str, str]]:
    """Whom this mail can be sent to → [(address, name, where from)]."""
    name, addr = h["from"]
    if addr in me:
        def usable(people):
            return [(a, n or _name_from(a), "to") for n, a in people if a not in me and not G.NOREPLY_RE.match(a)]
        to = usable(h["to"])
        named = [x for x in to + usable(h["cc"]) if _hit(f"{x[1]} {x[0]}", terms)]   # the named one (cc counts); else list the recipients
        return (named or to)[:MAX_PER_BODY]
    rt = h["reply_to"]
    if rt and rt[1] not in me and not G.NOREPLY_RE.match(rt[1]):
        return [(rt[1], rt[0] or name, "from")]
    if addr and not G.NOREPLY_RE.match(addr):
        return [(addr, name or _name_from(addr), "from")]
    if not addr or len(reads) >= MAX_BODY_READS:
        return []
    reads.append(h["uid"])
    found = [a for a in G.body_addresses(c, h["uid"], addr) if a not in me and not G.NOREPLY_RE.match(a)]
    found.sort(key=lambda a: not _hit(a, terms))                    # named ones first, ⛔ not squeezed out by footers / other departments
    return [(a, _name_from(a), "body") for a in found[:MAX_PER_BODY]]


def _hit(text: str, ws: list[str]) -> bool:
    t = (text or "").lower()
    return any(w.lower() in t for w in ws)


def _query(c, *parts: str) -> list[int]:
    got = _raw_search(c, " ".join([*(p for p in parts if p), "-in:drafts"]))
    if len(got) > PER_QUERY:
        c.capped = True                         # this search left some unseen: say so in the result
    return got[-PER_QUERY:]


def _collect(c, terms: list[str], topic: list[str], hints: list[str], only: str = "") -> tuple[dict[int, int], set[int]]:
    """→ ({uid: base score by how it was found}, uids found by name × topic keywords). only = filter on every query (sender / date)."""
    found: dict[int, int] = {}
    topical: set[int] = set()
    G._select(c, G.ALL)
    if terms:
        if topic:
            for u in _query(c, _group(terms), _group(topic), only):
                found[u] = 3
                topical.add(u)
        for u in _query(c, _group(terms), only):
            found.setdefault(u, 0)
    elif only and not topic:
        for u in _query(c, only):
            found[u] = 0
    for mid in ([] if only else hints):          # sender / date given: ⛔ mail from notices must not bypass the filter
        uids = G._find_msgid(c, G.ALL, mid)
        if uids:
            found[uids[-1]] = found.get(uids[-1], 0) + 4
    return found, topical


def _fit(cand: dict) -> tuple:
    """Which of several mails of one address to continue: first whether it is about the matter, then score (notice bonus) — ⛔ an unrelated notice must not beat the on-topic one."""
    return cand["in_subject"], cand["topic"], cand["own"], cand["ts"]


def _merge(old: dict | None, new: dict) -> dict:
    """Merge per address: pick the mail by `_fit`, take the highest score (rank kept)."""
    if old is None:
        return new
    return {**max(old, new, key=_fit), "score": max(old["score"], new["score"])}


def _rank(c, found: dict[int, int], topical: set[int], terms: list[str], topic: list[str], me: set[str]) -> list[dict]:
    """Score each mail, merge by (recipient address, bulk or not) (which mail: `_fit`).
    Topic hits go first so body-read quota is not used up by newer unrelated notices."""
    best: dict[tuple[str, bool], dict] = {}
    reads: list[int] = []
    for uid in sorted(found, key=lambda u: (u in topical, found[u], u), reverse=True):
        h = _head(c, uid)
        if not G.MSGID_RE.fullmatch(h["message_id"]):
            continue
        name, addr = h["from"]
        subj_topic = _hit(h["subject"], topic)
        score = (found[uid] + (8 if subj_topic else 0) + (6 if addr not in me and _hit(f"{name} {addr}", terms) else 0)
                 + (2 if _hit(h["subject"], terms) else 0))
        for to, who, via in _targets(c, h, terms, me, reads):
            cand = {"to": to, "name": who, "via": via, "bulk": h["bulk"] and via == "from", "score": score, "own": score,
                    "named": via == "body" or _hit(f"{who} {to}", terms),   # a name only mentioned in the body ≠ we are looking for the sender
                    "bulk_body": h["bulk"] and via == "body",
                    "topic": subj_topic or uid in topical, "in_subject": subj_topic, "subject": h["subject"],
                    "message_id": h["message_id"], "sender": addr, "ts": h["ts"]}
            slot = (to, cand["bulk"])                 # bulk counted separately: when filtered out, the normal mail remains
            best[slot] = _merge(best.get(slot), cand)
    return sorted(best.values(), key=lambda x: (x["score"], x["ts"]), reverse=True)


def _wrote_address(c, addr: str) -> bool:
    """Sent really contains mail to this address (IMAP TO is substring match: ann@ hits joann@, check each)."""
    hits = set(G._search(c, "TO", f'"{addr}"')) | set(G._search(c, "CC", f'"{addr}"'))
    for uid in sorted(hits, reverse=True)[:SENT_SCAN]:
        h = _head(c, uid)
        if any(a == addr for _, a in h["to"] + h["cc"]):
            return True
    return False


def _known_org(c, addr: str) -> bool:
    """Alex has written to this organisation (non-public mail domain)."""
    domain = addr.rsplit("@", 1)[-1]
    if domain in G.FREE_DOMAINS:
        return False
    hits = G._search(c, "TO", f'"@{domain}"')[-SENT_SCAN:]      # TO is substring match (@x.com hits @x.com.au), check each
    return any(a.endswith("@" + domain) for u in hits for _, a in _head(c, u)["to"])


def _wrote_to(c, ranked: list[dict]) -> list[dict]:
    """Bonus for addresses Alex wrote to; drop bulk never written to; keep the best one per address."""
    G._select(c, G.SENT)
    wrote: dict[str, bool] = {}
    out: dict[str, dict] = {}
    for i, cand in enumerate(ranked):
        to = cand["to"]
        if to not in wrote and (i < SENT_CHECK or cand["bulk"]):
            wrote[to] = _wrote_address(c, to)
        two_way = wrote.get(to, False)
        if cand["bulk"] and not two_way:
            continue
        # an address written in a bulk noreply notice, never corresponded with: list it for him, ⛔ never decide ourselves
        unsolicited = cand["bulk_body"] and not two_way and not _known_org(c, cand["sender"])
        bonus = 4 if two_way else 0
        new = {**cand, "two_way": two_way, "unsolicited": unsolicited, "score": cand["score"] + bonus, "own": cand["own"] + bonus}
        out[to] = _merge(out.get(to), new)
    return sorted(out.values(), key=lambda x: (x["score"], x["ts"]), reverse=True)


def confident(cands: list[dict]) -> bool:
    if cands and (cands[0].get("unsolicited") or cands[0].get("named") is False):
        return False
    if len(cands) <= 1:
        return bool(cands)
    a, b = cands[0], cands[1]
    if a.get("in_subject") and not any(x.get("in_subject") for x in cands[1:]):     # the others only mention the words in the body
        return True
    return bool(a["topic"] and not any(x["topic"] for x in cands[1:]) and a["score"] - b["score"] >= LEAD)


def _public(cand: dict) -> dict:
    """Fields of a candidate only for identifying: old mail bodies ⛔ never go into search results (model and checkpoints see them); drafting reads only the chosen one (`gmail.read_thread`)."""
    date = datetime.fromtimestamp(cand["ts"], home_tz()).strftime("%Y-%m-%d") if cand["ts"] else ""
    return {k: cand[k] for k in ("to", "name", "via", "message_id", "sender", "score", "topic", "two_way")} \
        | {"subject": _subject(cand["subject"]), "date": date}


def _shortlist(ranked: list[dict]) -> list[dict]:
    """The ones put on buttons: by score; if the one whose subject is on the matter is squeezed out, it replaces the last."""
    top = ranked[:MAX_CANDIDATES]
    if not any(x["in_subject"] for x in top):
        extra = next((x for x in ranked[MAX_CANDIDATES:] if x["in_subject"]), None)
        if extra:
            top = [*top[:-1], extra]
    return top


def _nearest(c, found: dict[int, int]) -> dict:
    """When there is no sendable address at all, the closest mail (to tell Alex what is missing and which is most like it)."""
    G._select(c, G.ALL)
    h = _head(c, max(found, key=lambda u: (found[u], u)))
    date = datetime.fromtimestamp(h["ts"], home_tz()).strftime("%Y-%m-%d") if h["ts"] else ""
    return {"subject": _subject(h["subject"]), "sender": h["from"][1], "date": date}


def _date(ts: float) -> str:
    return datetime.fromtimestamp(ts, home_tz()).strftime("%Y-%m-%d") if ts else ""


def _subject(text: str) -> str:
    out = scrub_for_cloud(text)                 # labelled alphanumeric codes first; sensitive topics then also mask bare digit codes
    return CODE_RE.sub("〔码〕", out) if SENSITIVE_RE.search(text) else out


def _snippet(text: str, ws: list[str]) -> str:
    """The snippet around the topic hit (no hit = the start): tells similar topics / buildings apart; links removed, credentials masked."""
    flat = " ".join(URL_RE.sub("", G.QUOTE_RE.split(text or "")[0]).split())
    flat = scrub_for_cloud(flat)                # mask before truncating: ⛔ cutting off the label would leave the code after it
    low = flat.lower()
    hits = [i for w in ws if (i := low.find(w.lower())) >= 0]
    start = max(min(hits) - SNIPPET // 3, 0) if hits else 0
    return flat[start:start + SNIPPET]


def _detail(c, h: dict, topic: list[str], me: set[str]) -> dict:
    size = G._fetch_attr(c, h["uid"], "RFC822.SIZE")
    if size and int(size) > G.MAX_FETCH_BYTES:
        return {}
    raw = G._full(c, h["uid"])
    if not raw:
        raise imaplib.IMAP4.error(f"uid {h['uid']} returned no body")
    text = G._text_of(raw) or ""
    out = {} if SENSITIVE_RE.search(f"{h['subject']}\n{text}") else {"snippet": _snippet(text, topic)}
    sender = h["from"][1]
    if G.NOREPLY_RE.match(sender):          # cannot reply: take the repair / contact address from the instructions in the mail
        found = [a for a in G.body_addresses(c, h["uid"], sender) if a not in me and not G.NOREPLY_RE.match(a)]
        out |= {"no_reply": True, "report_to": found[:MAX_PER_BODY]}
    return out


def _mails(c, found: dict[int, int], topical: set[int], terms: list[str], topic: list[str], only: str,
           me: set[str]) -> tuple[list[dict], int, bool]:
    """Mail found by content, one row each (⛔ not merged by recipient: same notices of two buildings must stay apart). On-subject first, then newest first.
    → (first MAILS_MAX, total, whether all summaries were read)."""
    G._select(c, G.ALL)
    about = set(_query(c, _group(topic), only)) if topic else set()      # without role words: found even if the mail never says "strata"
    heads = {u: _head(c, u) for u in set(found) | about}

    def rank(u: int) -> tuple:
        h = heads[u]
        return (_hit(h["subject"], topic), u in topical, u in about, _hit(f"{h['from'][0]} {h['from'][1]}", terms),
                _hit(h["subject"], terms), h["ts"])
    order = sorted((u for u in heads if G.MSGID_RE.fullmatch(heads[u]["message_id"])), key=rank, reverse=True)
    out, whole = [], True
    for i, u in enumerate(order[:MAILS_MAX]):
        h = heads[u]
        row = {"subject": _subject(h["subject"])[:SUBJECT_MAX], "sender": h["from"][1], "date": _date(h["ts"]),
               "message_id": h["message_id"]}
        if i < MAILS_BODY:
            try:
                row |= _detail(c, h, topic, me)
            except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError):     # one unreadable body does not fail the rest
                whole = False
        out.append(row)
    return out, len(order), whole


def _any(c, terms: list[str], topic: list[str], only: str) -> bool:
    """Does this filter (sender / date) find **this matter**: with topic keywords only they count, ⛔ this person's other mail is no hit."""
    G._select(c, G.ALL)
    about = topic or terms
    return bool(_query(c, _group(about), only) if about else _query(c, only))


def _only(sender: str, params: dict) -> str:
    """Sender / date filter (X-GM-RAW syntax). before = before that day (exclusive)."""
    out = [f"from:{sender}"] if sender else []
    for k in ("after", "before"):
        if m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(params.get(k) or "")):
            out.append(f"{k}:{'/'.join(m.groups())}")
    return " ".join(out)


def own_addresses() -> set[str]:
    """Alex's own mailboxes (account registry config/actors.toml): ⛔ never a recipient candidate."""
    return {G.USER} | set(addresses_of(config.registry(), G.OWNER_ACTOR))


def search(params: dict, ctx) -> dict:
    if ctx.actor != G.OWNER_ACTOR:
        raise BeforeEffectError("搜 Gmail 只给 Alex(这是他的邮箱)")
    terms, topic = words(params.get("terms"), 5), words(params.get("topic"), 8)
    sender = str(params.get("sender") or "").strip().lower()
    if sender and not G.ADDR_RE.fullmatch(sender):
        raise BeforeEffectError("sender 只认完整邮箱;身份 / 名字放进 terms")
    if not (terms or topic or sender):
        raise BeforeEffectError("要给 topic(事情的关键词)/ terms(名字、机构、身份词)/ sender(完整邮箱)至少一个")
    hints = list(dict.fromkeys(m for m in str(params.get("hint_ids") or "").split() if G.MSGID_RE.fullmatch(m)))[:8]
    me = own_addresses()
    c = G._imap(G.load_password())
    c.capped = False
    try:
        try:
            only = _only(sender, params)
            # nothing from the given sender: with keywords search by content from anyone (⛔ never just say none); only sender / date = nothing to search
            missed = bool(sender) and not _any(c, terms, topic, only)
            if missed and (terms or topic):
                only = _only("", params)
            found, topical = _collect(c, terms, topic, hints, only)
            G._select(c, G.ALL)
            ranked = _wrote_to(c, _rank(c, found, topical, terms, topic, me))
            sure = bool(terms) and confident(ranked)  # judged over all candidates: not sure if a fifth is also about the matter
            cands = [_public(x) for x in _shortlist(ranked)]
            try:
                mails, total, whole = _mails(c, found, topical, terms, topic, only, me)
            except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError):
                if not cands:
                    raise
                mails, total, whole = [], len(found), False    # the recipients are already computed, ⛔ do not let the extra list sink them
            nearest = {} if cands or not found else _nearest(c, found)
            capped = c.capped
        except (imaplib.IMAP4.error, imaplib.IMAP4.abort, OSError) as e:
            raise BeforeEffectError(f"搜 Gmail 这一步失败(邮箱搜不了,不是没有这封信):{type(e).__name__} {str(e)[:120]}") from None
    finally:
        G._logout(c)
    miss_note = (SENDER_MISS if terms or topic else SENDER_ONLY_MISS) if missed else ""
    note = " ".join(x for x in (miss_note, CAPPED if capped else "", "" if whole else PARTIAL,
                                "" if mails or not whole else NO_HIT) if x)
    return {"terms": terms, "topic": topic, "hits": max(total, len(found)), "mails": mails, "candidates": cands, "confident": sure,
            **({"more": total - len(mails)} if total > len(mails) and whole else {}), **({"sender_miss": True} if missed else {}),
            **({"capped": True} if capped else {}),
            **({"note": note} if note else {}), **({"nearest": nearest} if nearest else {})}
