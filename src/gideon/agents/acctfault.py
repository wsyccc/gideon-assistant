# -*- coding: utf-8 -*-
"""Account / engine-level failure vocabulary: these failures blame the **account**, not the backlog item or task.
Report to the account pool and switch account / engine; never treat them as "permanent errors" that park the
backlog item and push one notification per item to Alex.

Single source of truth: `agents.codex.classify` (runner tier 2 + dispatch Codex first-round account switching +
Codex session state) and `dev.relay` (FATAL containing these words -> switch account as auth / limit) read only this.
Doc: `docs/design/relay.md`, "broken account" section.

Rationale: an organization enabling the API Credits benefit made Codex return 400 `invalid_request_error` +
`codex_byok_restricted_by_api_credit_promo`, which was once misread as a permanent error and stopped dozens of items.
Order: quota first (no credit / exhausted -> limited, cool down until reset), then auth (revoked / org restriction /
401 -> auth, cool the account in the pool and switch). Only classify the **failure text** (a successful output that
mentions 401 / quota is not a signal).
"""
from __future__ import annotations

import re

LIMITED, AUTH = "limited", "auth"

#: Out of quota / rate limited: usable again after cooling down until the reset time (original runner vocabulary)
LIMIT_RE = re.compile(
    r"usagelimitexceeded|usage limit|rate limit|quota exceeded|exceeded your (?:current )?quota|insufficient_quota"
    r"|usage_not_included|plan limit|out of credits", re.I)

#: The credential / account itself is broken (revoked, org restriction, not logged in, balance exhausted / billing
#: hard limit -- does not reset on its own, waiting just spins): switch account; needs a human to re-login,
#: change org settings or top up
AUTH_RE = re.compile(
    r"token[_ ]revoked|refresh_token_(?:reused|expired|invalidated)|codex_byok_restricted|api credits benefit"
    r"|organization owner must|cannot be used for codex|account[_ ](?:deactivated|disabled|suspended)"
    r"|credit balance is too low|insufficient credits|billing_hard_limit"
    r"|\b401\b|unauthori[sz]ed|not\s+logged\s+in|token\s+(?:is\s+)?(?:expired|invalid|revoked)", re.I)


def account_fault(text: str | None) -> str:
    """Failure text -> `limited` / `auth` / "" (not an account problem). Pure function."""
    s = text or ""
    if LIMIT_RE.search(s):
        return LIMITED
    if AUTH_RE.search(s):
        return AUTH
    return ""


#: Plain-language "what you need to do" for Alex, picked by failure text (unrecognized = generic line).
#: User-facing notification text (Chinese by design).
_ASKS = (
    (re.compile(r"codex_byok_restricted|api credits benefit|organization owner must|cannot be used for codex", re.I),
     "这个号所在的 OpenAI 组织开了「API Credits benefit」,Codex 不让用:到 platform.openai.com 组织账单页取消这个 benefit,"
     "或重新登录一个能用 Codex 的号"),
    (re.compile(r"token[_ ]revoked|refresh_token_|token\s+(?:is\s+)?(?:expired|invalid|revoked)|\b401\b|unauthori[sz]ed"
                r"|not\s+logged\s+in", re.I),
     "这个号的登录已失效(token 被吊销 / 过期):重新登录这个号,让群晖真源拿到新 token"),
    (re.compile(r"credit balance is too low|insufficient credits|billing_hard_limit", re.I), "这个号余额见底 / 撞了账单上限:充值或调上限"),
    (LIMIT_RE, "这个号额度用完了:等它重置"),
)


def plain_ask(text: str | None) -> str:
    """Failure text -> one plain-language sentence telling Alex what to do."""
    s = text or ""
    for pat, ask in _ASKS:
        if pat.search(s):
            return ask
    return "这个号用不了:看一眼它的登录和账单状态"
