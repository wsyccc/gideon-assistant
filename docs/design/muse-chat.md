# muse.chat: Gideon talks to Muse

> Owning expert gideon-muse; code `src/gideon/connectors/musechat.py`; feature card `docs/features/muse-chat.md`.
> What Muse is, its entry points and why the guardrails exist: `docs/design/muse.md`.

## Division of labor

"Muse acts, Gideon guards via MCP": Muse publishes listings / replies to buyers / renews on its side; floor price, outbound scrubbing, owner decisions
and sale records go through the muse-tier tools of Elsa's public MCP connector (`check_floor` / `scrub_outbound` / `ask_owner` / `record_sale`).
This capability only solves "how Gideon tells Muse something and reads back what it said". Price concessions, addresses and meeting time/place are
decided only by the owner; Muse's connector permission is never set to "always allow".

## What one muse.chat does

1. **Pre-send gates** (any failure -> failed, phone untouched): actor must be the owner; text after whitespace collapse is 1–1500 chars, printable ASCII only
   (`adb input text` can't type Chinese / emoji), no `%s` (input text treats it as a space); passes `idle.scrub` (street number / postal code / phone /
   email / at home). Before relaying a real pickup address, the Muse home button in the UI is checked, and the approval is rechecked before tapping send. Check-in windows, `device.lock` and the archive DB are checked.
2. **Wake**: reuse the check-in framework's `autocheckin.adb.Adb.wake()` (stayon + WAKEUP + PIN unlock read-back + portrait read-back); all commands via
   `ctx.run` with `ADB_MDNS=0`.
3. **Open Muse**: `monkey -p com.facebook.aura` (never force-stop — Muse may still be answering). Within 24 seconds we need
   `hatch-chat-view` + `hatch-message-input` and no generation in progress; still generating -> failed "try later" (no notification); popups are self-healed first
   (`muse-popup.md`); still nothing -> decide login page (log in / continue as / 登录 / 密码) vs won't open, **the system bot tells the owner**, failed.
4. **IME**: see `muse-ime.md`. **Typing**: tap the input box (read back `focused=true`, up to 3 taps); an unsent draft in the box -> failed, never deleted for the owner; type in 80-char `input text` chunks (long strings get truncated); **read back the whole input box**; mismatch
   -> clear, failed (not sent).
5. **Send**: tap `hatch-send-button`. Any surprise after this is unknown, never resent. Within 15 seconds read back "input cleared AND (more same-text
   bubbles than before OR generation started)"; unreadable -> unknown. Once read, archive the gideon row.
6. **Wait for the reply** (<= 180 s, dump every 3 s): "Allow / Deny…" appears (tappable or with a tappable parent) -> `approval`, never tapped;
   the caller taps via `muse.approve` after verification; not generating, last message from Muse, two identical paragraph reads -> `done`; deadline -> `timeout` (archive what was read and return to the caller; no DM to the owner).
   Our message pushed off screen by a long reply -> hide keyboard, scroll up (max 10 screens), stitch by overlap; can't reach the start -> `truncated`.
   Each dump first runs `rm -f … &&` then `uiautomator dump`; no "dumped to" / not `<hierarchy` -> unreadable (never `Adb.dump_ui`:
   on failure it cats a stale snapshot and two identical reads look `done`); unreadable while scrolling down -> `truncated`.
7. **Archive + read back**: write Muse's row to `gideon.muse_turn`; verify reads the DB: both rows exist and the gideon row text matches.
8. **Screen off** (`sleep_screen`, release stayon first, read back not Awake) — always, success or not; on read-back failure retry once (`done_again`: release stayon again, only the SLEEP key, never the power key;
   only Asleep / Dozing count as off); still failing -> `screen_off=false` and the owner is told (the card says what to do).
   Scroll "bottom" = message text and coordinates unchanged.

Sending photos (`album` / `photos`): see `muse-photo.md`.

## UI reading (from uiautomator on the real device)

- `hatch-chat-view` chat page; `hatch-message-user` / `hatch-message-assistant(-latest)` one message, child TextViews are paragraphs
- `hatch-message-input` (EditText) / `hatch-send-button` (appears only with text); `hatch-streaming-cursor` / `hatch-stop-button` = generating

## Existing options evaluated

- **Candidates**: (1) Meta Model API (muse-spark) — model only, can't reach your Muse or Marketplace; (2) third-party useapi.net Muse MCP — unofficial,
  hands the account to a third party, paid; (3) browser automation of meta.ai — separate Facebook login, risk-control exposure; (4) the logged-in Meta AI app on the phone + adb.
- **Maintenance**: (4) depends on resource-ids; renames surface as a "won't open" notification, never a silent wrong send.
- **License**: official Android adb / uiautomator (Apache 2.0) and the in-repo check-in framework; no new dependencies.
- **Security**: no third-party calls; login stays on the phone, Gideon never touches Facebook credentials; tool "Allow" prompts are tapped only by `muse.approve`.
- Conclusion: build a thin Muse chat driver on the check-in framework's adb wrapper; nothing open-source drives the Meta AI app.

## Source of truth and periodic checks

- Muse UI structure source of truth = uiautomator dumps on the phone; after an app update, dump once and check the ids.
- Check-in windows source of truth = `services/android_checkin/auto_checkin/autocheckin/apps/*.json` (`phase1_start` /
  `phase1_window_seconds`) + `~/services/android-checkin/state/<app>_phase2_due.txt`, read directly by code; never copied.
- Conversation text source of truth = NAS gideon DB `gideon.muse_turn` (migration `0019_muse_turn.sql`).

## Deriving facts that change

Check-in windows: each app's phase 1 = weekday / hour of `phase1_start` (local zone) for `phase1_window_seconds` seconds; phase 2 =
3 hours from the time in the booking file; 30-minute margins on both sides. DST is handled by `zoneinfo`, never a fixed offset.

## Agent fallback

Reading, completion, privacy and time-window gates are all code (the popup self-heal model tiers: `muse-popup.md`). Muse itself is the agent on the other side —
off-topic answers, tool requests, incomplete replies are all archived as-is and returned with `reply_status`; Gideon never papers over them. Our message not found after scrolling everywhere -> `reply_status=unmatched`.

## What may change / what to do on errors

- App update renames resource-ids -> "won't open" notification.
- Facebook login expired -> "login expired" notification; the owner logs in again on the phone (Gideon never logs in).
- Phone offline / unlock failure / held by check-in -> failed; caller retries later.
- Errors after sending -> unknown, never resent; check `gideon.muse_turn` and the app to see whether the message went out.
- Sending Chinese would need an IME like ADBKeyboard; separate work.

## Read-only: peek

After idle publishing tells Muse to publish, Muse first shows an approval and returns the link only once approved. Next round Gideon uses `peek(sent, ctx)`
to look: wake -> open the chat (no typing, never tap any button) -> `_collect` scrolls to our message and stitches down -> screen off. Our message not found
-> `found=False`, empty `reply` (never take other Muse paragraphs on screen as the reply — an old listing's link would be taken as this one's); still generating -> `streaming`.
The "reply" counts only Muse paragraphs after our message and before the next user message;
stitching stops once the next user message appears (a same-text next message is identified by position + paragraphs; undecidable -> truncated, never stitched; ours off screen with nothing to compare on either side also records a gap; criterion `scrolled_down`).
Waiting for approval with our message off screen -> empty `reply` (an approval sheet covering the chat counts too).
Phone gates as for sending (check-in / lock -> `PhoneBusy`, see idle-publish.md). Archive: `archive_peek`.
