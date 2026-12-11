# Office Echo announcements (capability `ha.echo_announce`)

Motivation: Elsa pushed the "unplug now" and "free period over" reminders on time, but the owner didn't see them and unplugged 1h41m late
(~5 CAD in idle fees); he asked for an announcement via Alexa in HA. Decision: **only the office Echo** (`media_player.echo_dot`, "Elsa Echo");
⛔ no Google speakers / HomePod / other speakers, no room selection, no occupancy check.

- Capability `ha.echo_announce` (`connectors/echo.py` -> `node/ha_announce.py`): the only write call is `notify.alexa_media_echo_dot` with
  `data.type = announce` (with chime). English only (printable ASCII <= 200): type=tts with Chinese returned 200 but stayed silent, while English
  announce was heard. Chinese announcements are out of scope.
- Read-back: HA can't read volume / do-not-disturb / playing for the Echo (None), so ⛔ played isn't used; success = "service 2xx" + "no new
  alexa_media ERROR lines in the HA error log after the call" (unreadable log = log unknown, not a failure). Echo unavailable / unknown /
  unreadable -> failed with `echo-offline`, no call. HA 4xx = explicit rejection (failed); 5xx / timeout / disconnect = may have reached Amazon,
  unknown, no replay.
- Timing (`tesla_charge._tick`, only ChargePoint sessions whose pricing has a free period; other / fallback sessions don't announce):
  - When the `unplug` push fires, announce once first: "Your car's free parking time at the charger ends in N minutes. Please unplug."
  - From the end of the free period, one slot every `cpover_repeat_min` (15) minutes: slot 0 = on time, 1..`cpover_repeat_max` (6) = repeats;
    "Free parking time at the charger is over. You are now paying 3 dollars per hour. Please unplug."
    (ChargePoint's free part is parking; overtime is charged per hour as an idle fee -- ⛔ never say free charging; the rate comes from live
    pricing; non-CAD / USD amounts aren't spoken.) Stops on unplug (session no longer live) or ChargePoint session detail `current_charging = done`.
    A repeat slot reads ChargePoint live when due (not waiting for `cp_poll_min`) and doesn't announce if the session finished in between.
    If the live read fails it announces based on the last cache (trade-off: the stop signal is HA's live plug state each round; with
    ChargePoint offline, better to announce extra than to stay silent and pay idle fees).
  - One attempt per slot: `sending` is persisted before the call, request_id = `tesla-charge-say-<unplug|cpover>-<plug-in time>[-n<slot>]`;
    unknown / failed / crash ⛔ never replays that slot; missed slots from skipped cron runs aren't made up, only the current slot plays.
    The next slot plays only if at least `cpover_repeat_min − 2` minutes passed since the last real announcement.
  - Announce before pushing: Echo offline -> the push still goes out with 「Echo 不在线,没播。」 (Echo offline, not played) appended (failed / rejected have their own
    sentence), ⛔ no fallback speaker. Based on the persisted announcement result (unplug slot / latest cpover slot), so a push sent in a later
    round after a crash still carries it.
- `echo_enabled = 0` disables announcements, pushes only. It also announces at night (fixed Echo, no time window).
- Config in `config/tesla_charge.toml` (`echo_enabled` / `cpover_repeat_min` / `cpover_repeat_max`); dev sessions default to dry-run, only
  `real=true` plays (count cap as in `haset._guard`).
- Status: enabled after one real announcement on server read back succeeded (call=ok, log=unknown).

## Build vs. buy

- Candidates: (1) `notify.alexa_media_*` from the HACS `alexa_media` integration (5.21.0) already installed in HA; (2) Alexa Routines / Notify Me
  skill (configured on the Amazon side, no variable text); (3) the official HA Alexa integration (voice control of HA only, can't announce).
- Maintenance: (1) actively maintained by the community; license Apache-2.0; no new dependencies.
- Security: only calls a local HA service; the supervisor token stays on the HA host (read in-process by the node script); Amazon cookies live in alexa_media and Gideon never touches them.
- Conclusion: use (1) directly; Gideon only writes a tightly scoped node script calling it, no duplicate announcement channel.

## Source of truth and periodic review

- Whether the Echo is online = HA `media_player.echo_dot` state; what was announced = the `say` slots in `tesla-charge/state.json` + executor receipts.
- Review: 「Echo 不在线,没播」 appearing in charging pushes = alexa_media lost its login; hand to gideon-ha.

## How changing facts are derived

- The rate comes from live ChargePoint pricing (`_price`), ⛔ never hard-coded; remaining minutes are computed from the free-period end time.

## Agent fallback

No agent call site: what and when to announce are deterministic rules.

## What will change / what to do on errors

- alexa_media login expiry (has happened: setup_error, cookie missing from `/config/.storage`): the Echo becomes unavailable -> announcements fail
  (echo-offline) and pushes say so; the owner re-logs into Amazon in the HA UI; no code change.
- Different Echo / rename: change `ENTITY` / `SERVICE` at the top of `node/ha_announce.py` (the scope is pinned in the script).
- Chinese announcements: Alexa doesn't speak Mandarin; use another speaker (`ha.say_room`), out of scope here.
