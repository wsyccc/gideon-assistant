+++
id = "muse-chat"
title = "Talking to Muse (muse.chat)"
summary = "Gideon says one English sentence to Muse through the Meta AI app on the Android phone (adb + uiautomator), waits for the full reply and reads it back, archiving both sides verbatim in NAS gideon.muse_turn; Muse not opening / login expired is reported to the owner by the system bot."
expert = "gideon-muse"
paths = ["src/gideon/connectors/musechat.py", "src/gideon/dev/backlog_sql/0019_muse_turn.sql"]
design = ["docs/design/muse-chat.md", "docs/design/muse.md"]
tests = ["tests/test_musechat.py"]
+++
- The idle-publishing copy exception applies only to review or publish text matching the current finalized draft in the DB and the request id.
- `parse` recognizes the UI by `hatch-*`; a reply is finished only with no generation state and two identical consecutive reads.
- Pre-send gates (failed, send never tapped): owner only, printable English ASCII, <= 1500 chars, no `%s`, `idle.scrub` privacy gate, check-in windows (read from the check-in app JSON and phase2 bookings; never copy the schedule), non-blocking `device.lock`, archive DB probe, IME gate and input read-back (`muse-ime.md`); unreadable schedule = phone untouched; screen-off read-back must really read `mWakefulness` and not Awake.
- Drafts are never deleted (present -> failed); sent confirmation = input box cleared and more same-text bubbles / generation started; two failed screen-off read-backs report `screen_off=false` and notify.
- After tapping send: our message not read back -> unknown (never resend); "Allow" is never tapped, recorded as `approval` (tapping: card `muse-approve`); timeouts are only archived and returned to the caller (no DM).
- Archive `gideon.muse_turn` (two rows per request_id, `UNIQUE (request_id, role)`); verify reads the DB back. Screen off when done.
- Phone driving reuses the check-in framework's `autocheckin.adb.Adb` (wake, PIN unlock read-back, screen-off read-back), with commands via `ctx.run` and `ADB_MDNS=0`.
- Saying "跟 Muse 说…" (tell Muse…) in Elsa: the `muse` domain in `config/toolpick.toml` picks `muse.*` into the tool set; capability-catalog short name is 3 chars (`capcatalog._short`).
- `peek`: read-only, no typing; our message not found -> `found=False`. Angle brackets are rejected (bubbles swallow them).
- Sending photos (album / photos): see card `muse-photo`.
