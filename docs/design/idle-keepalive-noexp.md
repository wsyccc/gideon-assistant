# Idle keepalive: unreadable expiry is normal; tell the owner only about real anomalies

> Split out of step 3 of `idle-keepalive.md` (one-page limit). Code `src/gideon/idle/keepalive.py` (`_apply_status` / `_noexp` /
> `noexp_since` / `renewed` / `parse_status`); tests `tests/test_idle_keepalive.py`.

## Why

Marketplace doesn't show expiry dates, and Renew appears only some days after listing. Right after a listing went live, Muse replied
`ACTIVE / EXPIRES UNKNOWN / RENEW NO`, and old code immediately sent a card "please check Your listings occasionally" — pure noise for the owner.
Design decision: never write copy asking the owner to patrol listings themselves.

## Rules

- **Live + `EXPIRES UNKNOWN` + explicit `RENEW NO` (`_noexp`) = normal**: no card, still one read-only check per day; on `RENEW YES`, step 4 renews by itself.
- **Speak up only after about two weeks**: `noexp_since` takes the latest of listing (`publish.sent_at` / `keepalive.since`), the start of the current continuous `_noexp` streak (`noexp_from`),
  and the last renewal request or read-back. Reading an expiry / Renew / unstated RENEW / not live in between breaks the streak, restarting next time. After `NOEXP_ALERT_DAYS` (14)
  -> one "listing N days without Renew" card: states the days, asks to tap Renew in Your listings if present, or tell gideon if it's gone. Sent once per start (`noexp_stale_told`).
- **Expired and not renewable**: EXPIRED + explicit `RENEW NO` + unreadable expiry -> one "listing expired" card asking the owner to relist (Gideon never relists automatically, to avoid duplicate listings).
  Tracked as `expired_told` (not sharing `gone_told` with sold / removed), cleared only when live is read again.
- State changes (no longer `_noexp` / no longer expired) -> unsent 14-day / expiry cards are withdrawn from `notices`, never resent.
- Sold / removed / renewal failed / renewal not read back still get red or orange cards (`idle-keepalive.md`).

## Renewal read-back without an expiry date

- Expiry readable before renewal: `done` only once a later expiry is read.
- Expiry unreadable: if Renew was present **at send time** (`renew.renew_seen`, recorded at each send from the current state; retries also re-record the period `for` and `old_expires`),
  then live with Renew gone counts as `done`. Requiring a readable expiry would make every renewal falsely "not read back". Records from before `renew_seen` existed keep the old rule.
- Only questions asked **after** the renewal count (`status.asked`; old questions fetched late by peek don't).
- `RENEW` counts only as an exact `YES` / `NO`; "NO, could not verify" and similar = unstated, never an explicit NO.

## Lessons from live runs (moved from `idle-keepalive.md`)

- When the prompt said "do not call any tools", Muse answered that it had no tool to check: reading "Your listings"
  needs its read-only tools, so forbid only the write tools (renew / reprice / ask_owner / record_sale) and ask for the
  reply format afterwards (`gideon.muse_turn`, rq `idle-ka-<timestamp>`).

## Price changes on the platform (split from `idle-keepalive.md`)

The owner may change a price on Marketplace directly: current price in the listings read ≠ recorded `draft.price_cad` ->
the record follows (`_price_step`, logs `keepalive.price_sync`, ⛔ no question; below the floor price it tells once). The
current price is accepted only if the whole cell is a price (old reads without the `exact_price` flag write nothing);
`price_at` counts as activity, and price-drop suggestions recount from it.

## Known leftovers

peek may pick up a reply from before the renewal; a block with RENEW first NO then YES takes the first; edge cases in resending / withdrawing expiry cards; the streak doesn't break while status checks fail; old noexp cards queued before the upgrade.

## Existing options evaluated

- Candidates: (1) an official FB interface for expiry (none for individual sellers); (2) browser extensions / third-party renewal tools (hand over the FB login, ToS risk); (3) keep Muse read-only checks + code rules.
- Maintenance / license: (3) no new dependencies; security: no third-party network calls, login stays on the phone.
- Conclusion: build — only the criteria of the existing keepalive state machine change; nothing existing judges Muse's Renew read-backs.

## Source of truth and periodic checks

- Source of truth = NAS `gideon.idle_item.draft.keepalive` (`status` / `noexp_from` / `noexp_stale_told` / `expired_told` / `renew.renew_seen`).
- Periodic checks: items with `noexp_stale_told` set (the owner got the 14-day card); `keepalive:` lines in `idle-run.log`.

## Deriving facts that change

When Renew appears and whether expiry is shown may both change: expiry is never inferred as "N days after listing", only what Muse reads each time;
"how long without Renew is abnormal" lives only in `NOEXP_ALERT_DAYS`; change the constant if observations change.

## Agent fallback

All rules here are code (KEY: parsing + time comparisons), no model; unrecognized Muse replies go to the owner as raw text per `idle-keepalive.md`.

## What may change / what to do on errors

- Marketplace starts showing expiry: Muse returns EXPIRES and expiry-based renewal takes over; this page's logic stops triggering.
- 14-day card false positives / misses: check the `status` history and `noexp_from`, tune `NOEXP_ALERT_DAYS` or the streak rules (see known leftovers).
