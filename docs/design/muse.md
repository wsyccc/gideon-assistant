# Meta Muse research: how Gideon talks to it

> Desk research, **not logged in to Facebook, no screenshots** (login-dependent checks are listed at the end). Items marked `[blog]` are third-party articles, not official Meta docs — treated as leads, not facts.

## 1. What Muse is and its entry points

Muse = an agent Meta released in 2026 (model muse-spark), distinct from the Meta AI chat assistant in Facebook / Messenger. Approvals have four levels: "Allow once / task / site / Always allow".

| Entry point | Programmable? | Conclusion and source |
| --- | --- | --- |
| meta.ai / Muse web, app | No official public API | No official interface to drive your own Muse ([parallel.ai `[blog]`](https://parallel.ai/articles/meta-muse-custom-integrations)). Third-party useapi.net offers an unofficial hosted MCP using your Muse account; ToS risk unassessed ([useapi.net](https://useapi.net/docs/api-muse-v1/mcp)) |
| Messenger | No evidence | Nothing found saying Muse can be driven programmatically in Messenger |
| Meta Model API (muse-spark) | Yes, but model only | OpenAI / Anthropic compatible endpoints; **cannot operate Marketplace** ([parallel.ai `[blog]`](https://parallel.ai/articles/meta-muse-custom-integrations)) |
| Third-party connectors (muse.ai/platform) | **Unconfirmed** | cryptobriefing reported submissions opening ([article](https://cryptobriefing.com/meta-muse-developer-connector-api-access/)); even if real, a connector is Muse->Gideon, not Gideon->Muse |

**Directions**: (1) Gideon->Muse (assign work, read results): only unofficial useapi or browser automation — fragile; (2) Muse->Gideon (Gideon's MCP as a connector): Muse calls back when it needs floor price / address / concessions — the better place for guardrails.

## 2. What Muse can do on Marketplace

| Capability | Finding | Source / status |
| --- | --- | --- |
| Draft listings | Official: after uploading photos Meta AI drafts, fills details and suggests a price from nearby listings (built-in Meta AI, not Muse) | [Meta, 2026-03](https://about.fb.com/news/2026/03/facebook-marketplace-new-meta-ai-tools-make-selling-faster-and-easier/) |
| Reply to buyers | Official: "is this available"-type replies drafted and sent from the listing's description / location / price. Muse can also read conversations, draft for approval, or auto-reply under pre-approved rules (`[blog]`) | official page + top5apps |
| Enforce a floor price | **No enforced floor setting**; only via the prompt — a request, not a rule; a reported case had Muse accept below the floor | top5apps; [AP via news4jax](https://www.news4jax.com/business/2026/10/19/ai-agents-are-only-as-good-as-the-personal-information-you-share-that-raises-privacy-concerns/) |
| Renew / relist | **Not mentioned** officially or in guides; no evidence Muse does it | to be tested |
| Sale notifications | No documented push; the only checkpoints are approval prompts + the Activity log | top5apps |

A publicized incident (Meta acknowledged Muse "can make mistakes"): auto-replies sent a home address, accepted a lowball offer and told a buyer "I'm here"; the seller had chosen Allow Always ([TNW](https://thenextweb.com/news/meta-muse-facebook-marketplace-address-buyer-robb)). Conclusion: **price / address / time commitments must never be sent automatically by Muse**.

## 3. Listing lifetime and renewal

- Facebook Help has a "Marketplace listing duration, expiry, renew rules" page, but only its index was retrieved ([How Marketplace Works](https://www.facebook.com/help/1889067784738765)); **official rules unverified**.
- Blogs disagree: ~7-day expiry / demotion; "Renew" in Your Listings; a renewal cap (some say 5), then only "relist" (new post, loses saves / conversations). **All to be verified in the app.**
- Renewal paths for Gideon (best first):
  1. **Reminder** (recommended start): remind the owner via `notify.owner_push` a day before expiry; no login, no risk.
  2. Let Muse do it: `[to test]` whether its agent browser can tap Renew; permission must be "ask every time".
  3. Gideon automating the FB browser itself: no personal API, risk-control / ToS risk, stored login state — **not recommended**.

## 4. Division of labor and guardrails

| Step | Who | Notes |
| --- | --- | --- |
| Take / upload photos | Owner | |
| Draft title / description / reference price | Muse or built-in Meta AI drafts, Gideon reviews | Gideon checks drafts contain no address / phone / family names |
| Set list price and floor | **Owner** | Floor stays on Gideon's side; **never put it in Muse's prompt for self-enforcement** |
| Publish | Owner taps publish (or Muse via "Allow once") | |
| Reply "still available / where to pick up" | Templated; Muse / built-in auto-reply OK; templates contain only a public pickup spot, reviewed by Gideon | No address, no "I'm at home" |
| Judge offers | **Gideon code**: offer >= floor -> notify owner to confirm; < floor -> fixed decline draft. **Any concession is the owner's call** | Price comparison in code, never by the model |
| Agree time and place | Sent as approved after owner confirmation | |
| Renew / relist | Gideon reminds, owner taps (§3) | |
| Sale notification | Gideon pushes to the owner | Muse has no push; whether FB email notifications can be hooked is item 5 below |
| Payment / handover | Owner | |

Guardrails (as code gates, not prompts):
1. **Never share the home address**: outbound messages pass Gideon scrub (street number / complex / home coordinates / "I'm at home"); hits are blocked and escalated to the owner.
2. **Floor checked in code**: numeric comparison in Gideon; Muse's prompt never contains the floor, only "approved price ranges".
3. **Price concessions need the owner**: never "Allow Always"; Muse connector permission fixed to "ask every time".
4. Pickup only in public places; time and place sent only after owner confirmation.
5. Review Muse's Activity log daily; Gideon records every outbound message (request_id).
6. Every outbound action via Muse is treated as an external write: preview, send, read back; unknown outcome -> never resend.

## 5. Follow-up

Decided: Gideon->Muse = the Meta AI app on the Android phone + adb (`muse.chat`, `muse-chat.md`); Muse->Gideon = Elsa's public MCP. No unofficial channels like useapi.

## Checklist for the owner (requires Facebook login)

1. Your Listings in the app: a real listing's lifetime in days, when "Renew" appears, how many renewals; screenshots; full text of the "listing duration, expiry, renew rules" help page.
2. Muse → Settings → Permissions → Connectors: which entry points exist (web / Messenger / app), whether there is a Marketplace connector, default permissions; screenshots.
3. Have Muse handle a **test listing**: can it publish, renew / relist, set a floor. Always "Allow once"; no real buyers yet.
4. Open muse.ai/platform: is there really a connector submission portal, and what it needs (HTTP API / MCP endpoint).
5. Whether sale / message notifications exist that Gideon's Gmail monitoring could pick up.

## Source of truth and periodic checks

Source of truth = official Meta material ([Marketplace AI tools](https://about.fb.com/news/2026/03/facebook-marketplace-new-meta-ai-tools-make-selling-faster-and-easier/), Help Center, Muse settings); blogs are leads only. Reread before integrating.

## Deriving facts that change

Lifetime and renewal counts are not hard-coded: measured values go into config, and code computes expiry from the listing date.

## Agent fallback

Price / address decisions don't rely on an agent (§4, code). If copy is drafted by a model, only via gideon.agents.runner; total failure -> fixed template, not sent, escalated to the owner.

## What may change / what to do on errors

May change: official API / connector portal, renewal rules, permission model. Address leaked or lowball sale: take the listing down, disconnect Muse Connectors, check the Activity log, notify the owner; never resend automatically.
