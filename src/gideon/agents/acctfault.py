# -*- coding: utf-8 -*-
"""Account / engine-level failure verdicts (the judgement lives in the account pool): these failures blame the **account**, not the backlog item or task.
Report to the pool and switch account / engine; ⛔ never treat them as "permanent errors" that park the backlog item and push one notification per item to Alex.

Single source of truth = the pool's full-text judgement interface (`poolclient.judge_text`, MCP `classify_text`, family=any, scope=full); this file **keeps no word list**.
`agents.codex.classify` (runner tier 2 + dispatch Codex first-round account switching + Codex session state) and `dev.relay`
(FATAL containing these words -> switch account as auth / limit) read from here. Doc: `docs/design/relay.md`, "broken account" section; `docs/design/pool-client.md`.

Rationale: an organization enabling the API Credits benefit made Codex return 400 `invalid_request_error` +
`codex_byok_restricted_by_api_credit_promo`, which was once misread as a permanent error and stopped dozens of items.
Mapping (pool kind → here): rate_limited → limited (cool down until reset); auth_failed / org_restricted / quota_exhausted (no money) → auth
(needs a human to re-login / change org settings / top up; waiting just spins, switch account); overloaded (Cloudflare and other transients) → not the account; unrecognized → "".
Pool unreachable → `UNKNOWN` (⛔ no local word-list fallback; callers treat it as "cannot judge": no switch, no park, leave escalation / retry to the layer above).
Only ask about the **failure text** (a successful output that mentions 401 / quota is not a signal).
"""
from __future__ import annotations

from . import poolclient as PC

LIMITED, AUTH, UNKNOWN = "limited", "auth", PC.UNKNOWN
#: real account faults (used for switching / cooldown); UNKNOWN is not included — callers ⛔ must not test truthiness, use `in FAULTS`
FAULTS = (LIMITED, AUTH)


def verdict(text: str | None) -> PC.Verdict:
    """Failure text → the pool's full verdict (with release time / plain-language fix). Pure read, records nothing."""
    return PC.judge_text(text, "any", "full", org_as=AUTH)


def account_fault(text: str | None) -> str:
    """Failure text → `limited` / `auth` / "" (not an account problem, incl. transient) / `unknown` (pool unreachable, cannot judge)."""
    v = verdict(text)
    return v.fault if v.fault in (*FAULTS, UNKNOWN) else ""


#: generic line when the pool gives no fix; user-facing notification text (Chinese by design).
_GENERIC_ASK = "这个号用不了:看一眼它的登录和账单状态"


def plain_ask(text: str | None) -> str:
    """Failure text -> one plain-language sentence telling Alex what to do (from the pool's `classify_text.fix`; cannot judge / unrecognized = the generic line)."""
    return verdict(text).fix or _GENERIC_ASK
