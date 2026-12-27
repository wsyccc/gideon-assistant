# -*- coding: utf-8 -*-
"""The speaker is identified only by the authenticated principal; aliases only identify who is being talked about.
People in mail are identified only by account: `config/actors.toml [[account]]` account → person; display names /
salutations / signatures are reference only. Design: docs/design/identity-accounts.md.
Text produced for the model prompt (owner_line) is Chinese by design."""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..config import Actor, Registry


class IdentityError(PermissionError):
    pass


def actor_for_principal(reg: Registry, kind: str, pid: str, *, readonly_ok: bool = False) -> Actor:
    """Authenticated principal → actor. Unregistered / maps to someone who cannot give commands → rejected (⛔ never falls back to the owner).
    readonly_ok: pass only when the caller itself restricts to the read-only profile; admits people with can_invoke = false
    who have a profile (executor, read-only chat entry); rejected by default, so new entries can't get in."""
    for p in reg.principals:
        if p.kind == kind and p.id == pid:
            a = reg.actor(p.actor)
            if a is None:
                raise IdentityError(f"principal {kind}:{pid} points to a nonexistent actor")
            if not a.can_invoke and not (readonly_ok and a.profile and reg.profile(a.profile)):
                raise IdentityError(f"{a.name} cannot give Gideon commands directly")
            return a
    raise IdentityError(f"unregistered principal {kind}:{pid}")


def mentioned_actors(reg: Registry, text: str) -> list[Actor]:
    """Who is mentioned in the text (alias match, longest first, deduped in order)."""
    hits: list[tuple[int, Actor]] = []
    for a in reg.actors:
        for al in sorted(a.aliases, key=len, reverse=True):
            i = text.find(al)
            if i >= 0:
                hits.append((i, a))
                break
    seen, out = set(), []
    for _, a in sorted(hits, key=lambda x: x[0]):
        if a.id not in seen:
            seen.add(a.id)
            out.append(a)
    return out


# ---------------------------------------------------------------- account → person
# Design decision: a mailbox belongs to its owner whatever name is used in it. People in mail are identified by the
# registered account address; display names, salutations and signatures ⛔ never decide — "Sam Lee
# <alex.alt@example.com>" is Alex, and an unregistered address is unknown even if its display name says Alex (None,
# ⛔ no name-based guessing). Design: docs/design/identity-accounts.md.

def account_actor(reg: Registry, kind: str, aid: str) -> Actor | None:
    """Account → person; addresses are case-insensitive. Unregistered → None."""
    key = (aid or "").strip().lower()
    acc = next((a for a in reg.accounts if a.kind == kind and a.id == key), None)
    return reg.actor(acc.actor) if acc is not None else None


def mail_actor(reg: Registry, addr: str, name: str = "") -> Actor | None:
    """Who a party in a mail is (From / To / "X <addr> wrote" in a quote): by address only. name (display name / signature) is reference only, ⛔ never decides."""
    del name
    return account_actor(reg, "email", addr)


def addresses_of(reg: Registry, actor_id: str, kind: str = "email") -> frozenset[str]:
    """All accounts registered to this person (used to recognize their own outgoing mail)."""
    return frozenset(a.id for a in reg.accounts if a.kind == kind and a.actor == actor_id)


@dataclass(frozen=True)
class Mailbox:
    """Whose mailbox this is. owner = None: unregistered (⛔ no guessing by display name); addresses = all registered
    addresses of the same owner (incl. addr); names = names this mailbox has used publicly (registered names; mail may
    use them to address the recipient or sign)."""
    addr: str
    owner: Actor | None
    addresses: frozenset[str]
    names: tuple[str, ...] = ()


def mailbox(reg: Registry, addr: str) -> Mailbox:
    key = (addr or "").strip().lower()
    acc = next((a for a in reg.accounts if a.kind == "email" and a.id == key), None)
    owner = reg.actor(acc.actor) if acc is not None else None
    if owner is None:
        return Mailbox(key, None, frozenset({key}) if key else frozenset())
    return Mailbox(key, owner, addresses_of(reg, owner.id) | {key}, acc.names)


# Salutations: "Hello Sam Lee,", "Hi Sam,", "Good Morning Sam,", "Dear Sam Lee:"; a 1–3 word name followed by a
# comma / exclamation mark / colon / newline. "Dear Sam and Alex," is one salutation that matches no registered name =
# not counted (a two-person salutation is not attributed to one person).
GREETING_RE = re.compile(r"(?i)(?<![A-Za-z])(?:hello|hi|hey|dear|good[ \t]+(?:morning|afternoon|evening|day))[ \t]*,?[ \t]+"
                         r"([A-Za-z][A-Za-z'.\-]*(?:[ \t]+[A-Za-z][A-Za-z'.\-]*){0,2}?)[ \t]*[,!:\r\n]")
# Only this mail's own opening counts: a "Hello Sam," after a quote / forward addresses someone else (the real Sam),
# ⛔ not counted. Cut at the first quote marker ("On … wrote:", leading >, Original / Forwarded message, Outlook
# "From: … Sent:"), then look only at the first GREETING_HEAD chars (observed salutations sit at 0–114 chars, the
# earliest quote at 308). ⛔ A row of dashes is not a quote marker (some mail has one before the salutation).
QUOTE_RE = re.compile(r"(?is)\bOn\b[^\n]{4,200}?\bwrote:|(?m:^[ \t]*>)|-{2,}[ \t]*(?:Original|Forwarded)[ \t]+message"
                      r"|Begin forwarded message:"                                   # Apple Mail forward
                      r"|(?m:^From:[^\n]*\n(?:[ \t]*(?:To|Cc|Subject):[^\n]*\n){0,3}[ \t]*(?:Sent|Date):)")   # Outlook / Apple header block
GREETING_HEAD = 500
# Renaming never touches email addresses or links (sam@example.com ⛔ must not become Alex.lee@…). A link ends at
# whitespace or full-width punctuation ("https://x.example,Sam需签字" = Sam must sign; ⛔ must not protect the following text; CJK in a
# path like "/报名/Sam" (/signup/Sam) is part of the link); the local part of an address follows RFC atext (apostrophe, ! etc.);
# mailto: is protected together with its query string.
_FULLWIDTH_PUNCT = "，。；：！？、）】」』》“”‘’"
ADDR_OR_URL_RE = re.compile(rf"(?i)(?:https?://|mailto:|www\.)[^\s{_FULLWIDTH_PUNCT}<>\"]+"
                            r"|[A-Za-z0-9!#$%&'*+/=?^_`{|}~.\-]+@[\w\-]+(?:\.[\w\-]+)+")


def _norm(n: str) -> str:
    return " ".join(str(n or "").split())


def _head(text: str) -> str:
    t = text or ""
    m = QUOTE_RE.search(t)
    return (t[:m.start()] if m else t)[:GREETING_HEAD]


def addressed_names(box: Mailbox, text: str, to_named=(), sender_name: str = "", sender_addr: str = "",
                    to_addrs=None) -> tuple[str, ...]:
    """Which registered names of this mailbox the mail uses to address the recipient: the display name of our entry in the
    To header (to_named = [(name, addr)…]) and the salutation at the start of the mail (before quotes / forwards,
    first GREETING_HEAD chars). Matching a registered full name or first name → both the full and first name count as
    the owner in this mail ("Hi Sam," addresses the Sam Lee account too).
    A form also used for someone else is ambiguous, so it is neither recognized nor renamed: the sender's (not the
    owner's own address) display name and other To entries' display names. To says "Sam Lee" and the sender is "Sam
    Li" → only the full name counts; only "Hi Sam," with a clash → that registered name is not recognized; others are.
    to_addrs (all To addresses) given but our address is not among them (Cc / Bcc only) → the salutation addresses
    the To people, (). Owner unknown / no registered names / no match → ()."""
    if box.owner is None or not box.names:
        return ()
    if to_addrs is not None and box.addresses.isdisjoint(str(a).strip().lower() for a in to_addrs):
        return ()
    named = [(_norm(n), str(a).strip().lower()) for n, a in to_named]
    said = {n.lower() for n, a in named if a in box.addresses and n}
    said |= {_norm(m.group(1)).lower() for m in GREETING_RE.finditer(_head(text))}
    others = [n for n, a in named if a not in box.addresses and n]
    if _norm(sender_name) and (sender_addr or "").strip().lower() not in box.addresses:
        others.append(_norm(sender_name))
    out: list[str] = []
    for n in box.names:
        full = _norm(n)
        forms = (full, full.split()[0])
        hit = [x for x in forms if x.lower() in said]
        clash = {x for x in forms if any(_name_re(x).search(o) for o in others)}
        if not hit or all(x in clash for x in hit):
            continue
        out += [x for x in forms if x not in clash and x not in out]
    return tuple(out)


def _name_re(name: str) -> re.Pattern:
    return re.compile(r"(?i)(?<![A-Za-z])" + r"\s+".join(re.escape(w) for w in name.split()) + r"(?![A-Za-z])")


def as_owner(box: Mailbox, names, text: str) -> str:
    """In model text, replace the names this mail uses for the recipient (addressed_names) with the owner's name:
    "需要 Sam Lee 签字" → "需要 Alex 签字" (needs X's signature). Whole words only (Samsung untouched), longest first, single pass (inserted
    owner names are not re-matched: owner Alex Lee with alias Alex Smith must ⛔ not become "Alex Lee Lee"); email
    addresses and links untouched; owner unknown / no names → unchanged."""
    if box.owner is None or not names or not isinstance(text, str) or not text:
        return text
    alts = sorted({_norm(x) for x in names if _norm(x)}, key=len, reverse=True)
    pat = re.compile(r"(?i)(?<![A-Za-z])(?:" + "|".join(r"\s+".join(re.escape(w) for w in a.split()) for a in alts)
                     + r")(?![A-Za-z])")
    out, i = [], 0
    for m in [*ADDR_OR_URL_RE.finditer(text), None]:
        seg = text[i:m.start()] if m else text[i:]
        out.append(pat.sub(box.owner.name, seg))
        if m:
            out.append(m.group(0))
            i = m.end()
    return "".join(out)


def owner_line(box: Mailbox, names=()) -> str:
    """One line for the model (code decides who the recipient is; the model follows it). Owner unknown → "". Only names
    this mail actually uses for the recipient (addressed_names); otherwise only say whose mailbox it is — ⛔ never fall
    back to all registered names (an appointment mail merely mentioning patient Sam Lee would be written as Alex).
    The line is part of the Chinese model prompt."""
    if box.owner is None:
        return ""
    o = box.owner.name
    line = f"收件邮箱 {box.addr} 是 {o} 的:发到这里的信就是给 {o} 本人的。"
    shown = tuple(names)
    if shown:
        q = "、".join(f"「{n}」" for n in shown)
        line += (f"信里叫收件人 / 落款用的{q}也是 {o}(这个账号对外用这个名字,只作参考),写成 {o},"
                 f"⛔ 当成别人、⛔ 写成要别人去办 / 去签。")
    return line
