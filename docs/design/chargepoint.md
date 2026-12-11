# ChargePoint driver-account read-only client

Requirement: the charge reminder should read the owner's ChargePoint account API to learn whether a station charges,
how much, and when to unplug to avoid extra fees. Use the API wherever possible, not a browser. Code:
`src/gideon/chargepoint.py`; its only caller is `tesla_charge.py` (design doc `tesla-charge-remind.md`).

## Where it runs, what it reads

- server (called from the `tesla-charge-remind` cron), stdlib urllib only. ⛔ No third-party dependencies, ⛔ no browser automation.
- Endpoints (same as python-chargepoint 2.3.2, i.e. the backend of the mobile app / driver.chargepoint.com; the region comes from discovery, NA-CA here):

| Purpose | Method + path |
| --- | --- |
| Find region / service URLs | `POST discovery.chargepoint.com/discovery/v3/globalconfig` {"username"} |
| Charging right now? | `POST <mapcache>/v2` {"user_status":{"mfhs":{}}} → `user_status.charging.{sessionId,startTimeUTC,stations}` |
| Session detail / amount paid | `POST <internal_api>/driver-bff/v1/sessions/<id>` → `charging_status` (current_charging, charging_time, session_time, energy_kwh, total_amount, payment_completed…; still readable after the session ends) |
| Station info + pricing | `GET <mapcache>/v3/station/info?deviceId=<id>&use_cache=false` → `stationPrice` |
| Session history | `POST <mapcache>/v2` {"charging_activity_monthly":{"page_size":N}} |
| Get a token | `POST <sso>/v1/user/login` {"username","password"} → Set-Cookie `coulomb_sess` |

- **Read-only gate**: `_raw` only allows paths in `READ_PATHS`; startsession / stopSession / home-charger config are always refused (locked by tests).

## Token

- `coulomb_sess` lives in `~/.local/state/gideon/chargepoint/session` (dir 700, file 600, JSON with endpoints / region).
  ⛔ Never in the secrets table / logs / argv (the cookie does not belong in the secrets table). Any response carrying a new value is written back (rolling token).
- Keep-alive: when not charging, the reminder cron calls user_status every `cp_keepalive_min` (25) minutes. Measured: used
  every 30 minutes, the token stayed valid (HTTP 200) hours past the expiry the browser showed, even with an unchanged value.
- 401 → ① if the secrets table `chargepoint.coulomb_sess` has a new value (compared by sha256, imported once), use it; ② otherwise
  log in once with the `chargepoint.login` password. Blocked by a DataDome captcha (403 + `{"url": captcha}`) → back off 24h; other
  failures 6h; during backoff return `blocked` immediately. ⛔ Never hammer the login endpoint. Password login from the server has
  been blocked by DataDome before, so ① is the reliable path.
- Errors needing owner action (captcha / blocked / login / nocreds) → the reminder sends one "how to copy the cookie" message via Elsa; the flag clears on recovery.
- First-time / manual import: `bin/gideon-python -m gideon.chargepoint seed --from-file <file>` (reads from a file, never prints);
  connectivity: `... -m gideon.chargepoint check` (read-only).

## Reading the pricing

`parse_price` only accepts structures it can compute with certainty; anything else is listed in `unknown` with `ok=False`, and the
caller falls back to the fixed 3-hour rule. ⛔ No guessing:
- `energyFee.fixedFee` unit HOUR (by charging time) / KWH; `touFeeList` (time-of-use) → unknown.
- `parkingFee.durationBasedFee`: `initialFee` amount 0 + `duration` = free parking seconds, `nextFee` HOUR = per hour afterwards;
  a fee from the start → unknown. No parkingFee = no extra charge however long you stay (no unplug nudge).
- `serviceFee` SESSION; `guestFee` is the non-member fee (the owner is a member: recorded, not applied); non-empty `taxes` → unknown.
- Estimate `estimate` = charging hours × energy fee + service fee + max(0, session hours − free hours) × parking fee. Checked against
  32 real sessions on two stations: all matched within 0.03 (`tests/test_chargepoint.py`).

## Existing options evaluated

- **Candidates**: ① official Web Services / OCPI API: station owners / fleets only; ② HACS `ha-chargepoint`: same library, logs in
  from HA (hits DataDome), no pricing or free period in its entities (per its docs); ③ python-chargepoint 2.3.2 (MIT) directly: adds
  aiohttp + pydantic for 5 read-only endpoints and carries start / stop; ④ a stdlib read-only client using ③'s endpoints.
- **Maintenance**: private app backend, may change anytime → parse fails → fixed 3-hour fallback, stated in the message. Watch upstream python-chargepoint.
- **License / security**: ④ adds no dependency; egress only to chargepoint.com; token on the server at 600; password only in secrets and memory; allowlist blocks writes.
- Decision: ④ — same endpoints, zero dependencies, read-only enforced in code.

## Source of truth and periodic checks

- "Is it charging / what did it cost" comes from the ChargePoint account (same data as the app); station pricing is fetched per session, never hard-coded.
- Periodic check: repeated "ChargePoint read failed" in the reminder log → run `check`; when owner action is needed he gets the Elsa message.

## Deriving facts that change

- The free period counts from the ChargePoint session start (`startTimeUTC`), not the Tesla plug-in moment; compute in UTC, display in `home_tz()`.
- Rates / free duration vary by station and over time → read station info once per session.

## Agent fallback

No agent call site: all deterministic API parsing and arithmetic. If unreadable, say so (`unknown` goes verbatim into the message) and fall back to the fixed rule.

## What may change / what to do on errors

- API redesign / field renames: `parse`-type errors → fixed 3-hour fallback; update endpoints following upstream python-chargepoint.
- DataDome also blocks the token endpoints: same fallback, Elsa tells the owner. ⛔ No browser automation (explicit design decision).
- New car / home charger: home charging uses the hcpo endpoints (not integrated; write operations never will be).
