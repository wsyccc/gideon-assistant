+++
id = "tesla-charge-remind"
title = "Charge reminder (push on plug-in + unplug time from ChargePoint pricing)"
summary = "Server cron (every 2 min) reads Tesla charging history in HA plus the ChargePoint driver API (read-only): push on plug-in (where, ETA to full, pricing, unplug-by time), nudge 10 min before the free period ends, notify when full, summary after unplug; no nudge for non-ChargePoint sessions; fixed 3-hour fallback when ChargePoint is unreadable. Each sent once via Elsa DM to the owner; unplug / overdue also announced in English on the studio Echo."
expert = "gideon-ha"
paths = ["src/gideon/tesla_charge.py", "src/gideon/chargepoint.py", "services/tesla_charge_remind/**", "config/tesla_charge.toml"]
design = ["docs/design/tesla-charge-remind.md", "docs/design/echo-announce.md", "docs/design/tesla-charge-session.md", "docs/design/chargepoint.md"]
tests = ["tests/test_tesla_charge.py", "tests/test_chargepoint.py", "tests/test_echo_announce.py"]
+++
- Session recomputed from HA state history every tick (`find_session`, op `history`), ⛔ never from memory; start = first plugged-in
  charging_state after unplug, end = Disconnected **or port closed** (port closes ~5 min earlier); unknown / unavailable are not signals.
- Read-only HA, ⛔ never wakes the car or sends commands.
- Persist `sending` first; unknown / crash ⛔ never resends; failed retries ≤3 times with a new request_id; request_id derives from plug-in time, so executor dedup survives a lost state file.
- Nothing sent late past `give_up_after_min` (4h); a first run after 3h sends only the 3h message. Durations: `config/tesla_charge.toml`.
- ChargePoint (`chargepoint.py`): stdlib HTTP, `READ_PATHS` allowlist refuses start / stop / home charger; token cached locally at 600;
  401 → secret `chargepoint.coulomb_sess` (once per sha256) → one password login; captcha backs off 24h.
- Classification: active session (starting ≥ plug-in − 1h) = cp; none after `cp_wait_min` = other (no nudge); unreadable = fallback (fixed 3h).
  Incomplete pricing (`parse_price` ok=False) also uses fixed 3h, ⛔ no guessing. Nudge = 10 min before session start + initialFee.duration.
- `cp_enabled = 0` → pure fixed-3h behaviour (`_legacy`).
- Echo: unplug / cpover / the fixed-3h warn·overdue are announced via `ha.echo_announce` before the push; after the free period one slot per 15 min, ≤6 repeats, stops on
  unplug / session done; each slot tried once, never made up; Echo offline → push says so, ⛔ no fallback speaker.
