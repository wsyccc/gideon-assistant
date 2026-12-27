# MI 6 mainland SIM: receive only, never send

> The mainland SIM only receives; new SMS are pushed to Alex; calls are never answered, and after hang-up Alex gets the
> number, origin and what it looks like; a call during a check-in is hung up first and the check-in continues.
> Code `src/gideon/phone/`, `autocheckin/phoneguard.py`; service `phone-guard` (server, pm2); feature card `phone-guard`.

## How it works

- **Incoming call**: two layers. ① SpamBlocker (on the phone, offline build) rejects before ringing; ② the guard service
  reads `mCallState` every second and on ringing runs graph `phone-hangup`: press hang-up and read back until ringing
  stops (up to 3 presses, each after confirming it still rings). Unreadable / turned into an active call → only tell
  Alex, do nothing else.
- **Call notification**: calls rejected by either layer land in the system call log, so notifications come only from the
  log (one per record, outgoing ignored): number, origin, type, judgement, time, result.
- **SMS**: incremental inbox reads → Elsa DM to Alex: sender, number type, time, original text (quoted whole, so words in
  it are never taken as Elsa's).
- **Calls during check-in / Muse**: UI-touching commands in `Adb.shell` check the call state first and wait if not idle or
  unreadable (≤60 s), and confirm again afterwards; wake a sleeping / locked screen first; if the page changed before a
  tap / swipe / typing, or the page before the call is unknown, stop (check-ins hand to the supervisor to resume),
  otherwise continue. The screen-off key is always allowed. On a dialer / SMS / contacts screen, or with the foreground
  unreadable, no tapping, swiping, typing or confirming; with the notification shade down (unlocked) no tap or typing.
  The hang-up line doesn't queue for `device.lock`.

<!-- flowgraph:phone-hangup -->
```mermaid
graph TD
    START --> check
    check -.->|gone| END
    check -.->|ringing| press
    press --> readback
    readback -.->|again| press
    readback -.->|ended| END
    readback -.->|unknown| END
```

## No duplicates, no losses

Progress is in `~/services/android-checkin/state/phone/watch.json`: the cursor (max `_id` + time) advances on read,
pending items queue separately. The first start only records the position, no replay. Each read goes back an extra 48
hours and skips recorded `_id:time` pairs, so a reused `_id` after deleting the newest entry, with an earlier time, is
still read. Push `request_id` = `phone-sms|call:<_id>:<time>:a<attempt>`; `succeeded` / `unknown` count as sent, a new id
is used only when it surely didn't go out (`running`, or the original temporarily unreadable, keep the same one; back off
to 10 minutes). The SMS body is re-read by `_id` + time each time and never written to this service's disk.
Unreadable rows / records are skipped, the rest pushed, and they count toward the read-failure alert. Number judgement and
hang-up alerts run in a background thread so they don't delay new SMS or ring detection; a corrupt progress file stops
only the receiving line, hang-up continues. If a send got no result and the original was deleted, one extra "possibly not
delivered" (without the text) is sent. Check with a dry run `--dry-run --state-dir <temp dir>`: no push, no hang-up, SMS
bodies printed only as a length.

## Code gate

`phoneguard.violation` governs the whole `adb shell` command: **allowlist, deny by default** — read-only commands plus the
few subcommand families check-in / Muse use. So answer / hang-up keys, dial and SMS intents, `service` / `cmd`, reading or
writing SMS and call logs, changing system settings, data switches, `sh -c` / `$` / backticks all fail (the only setting
exception: check-in's portrait lock `settings put system accelerometer_rotation|user_rotation <number>`, since monkey
unlocks rotation and it must be written back; nothing in global / secure is writable); `dumpsys` only for UI / power /
call state (the notification service leaks SMS text); screenshots and UI dumps only to `/sdcard` or `/data/local/tmp`,
`gzip` only on a pipe, `input` / `am` / `monkey` only on their own. To send a new command, change the allowlist.
Violations raise and are logged to `state/phone/violations.jsonl`.
Wired in three places: the check-in framework's `Adb.shell` (Muse inherits the class), the sole entry `guardbin/adb`
(next section), and a static scan `tests/test_phone_guard.py` (pre-push; new `adb` call sites must be registered).
**Not caught**: deliberately calling `adb.real` or talking to the adb server directly, or tapping on the phone. The gate
prevents mistakes; it is not a sandbox.
Also: during hang-up, ring check and key press are one command on the phone but still two steps, so a manual answer in
exactly that instant would be hung up; content changes within one page (in-page navigation) are not seen by the call gate.

## Sole entry to the MI 6

**Anything an agent session / ssh does to the phone goes only through**
`services/android_checkin/auto_checkin/guardbin/adb` (same path under `~/Personal/Gideon/` on server), e.g.
`…/guardbin/adb -s <ip:port> shell dumpsys power`. It applies the allowlist above; subcommands are allowlisted too
(connection ones; `pull` only single image / UI / apk files under `/sdcard` `/data/local/tmp` `/data/app`, confirmed on
the phone to be regular files; `push` to the first two); installing / removing apps, `reboot` / `root` / `tcpip` /
`logcat`, `-a` / `-L` / `-H` / `-P` and unknown arguments are blocked.

**Bare `adb` is refused by the "door"** (`autocheckin/adbdoor.py`, installed on server): `~/opt/platform-tools/adb`
becomes the door script and the real adb is renamed `adb.real`. Absolute path, PATH, aliases and subprocesses all hit the
door. It looks at the caller's process chain: direct caller is Python code in the repo → allow; the chain has sshd / an
agent CLI (claude, codex, qwen, agy) or can't be read fully → refuse (exit 126, only `devices` / `version` / `help`
pass); others (cron, pm2) pass. The check-in framework, guard service, `usb_watch` and launchers call `adb.real` directly
(already gated, or fixed commands only).
Install / uninstall (idempotent): `bin/gideon-python <adbdoor.py> install|uninstall|status ~/opt/platform-tools/adb`;
if a platform-tools upgrade overwrites the door, the next `usb_watch` round (≤5 min) reinstalls it (install state in
`~/opt/.gideon-adb-door`). Only on Linux with `/proc` (elsewhere the chain is unreadable and everything would be refused).
If the door breaks (repo missing), bare `adb` is unusable: `uninstall` first (or rename `adb.real` back).
Not caught: detached background processes (`nohup` after the parent exits), adb from other machines holding the same
authorised key (queued).

## SMS text stays out of models

The notification exit by default has a model rewrite bodies that are "not plain enough" (possibly cloud), so the guard
process sets `GIDEON_PLAIN=off`. Remaining paths (each queued): when Alex replies in that notification's thread, Elsa puts
the thread content in the prompt; the supervisor model watching the screen sees SMS previews in banners / lock screen (the
code gate stops it opening the SMS app, not banners); "not written to disk" covers only the guard's progress file —
executor receipts and notification records keep the text on server like any notification.

## Limits

- MMS not handled (receiving needs roaming data). No logcat event stream: ringing lasts seconds, per-second polling is enough.
- Numbers are only looked up offline and judged by shape, never searched online; without `phonenumbers` the origin is "查不到" (not found).
- SMS / calls while the phone is offline are pushed after reconnection; the offline alert belongs to `usb_watch`.

## Off-the-shelf evaluation

- Candidates: ① SpamBlocker (open source, offline build installed) only rejects, it doesn't tell Alex about SMS / calls;
  ② SmsForwarder (open source) needs an app with SMS permission + network and sends the text out through it; ③ read it
  ourselves over the existing Wi-Fi ADB (this page).
- Maintenance / license: ①② active, open source; ③ all in this repo. Security: ② adds a networked app with SMS
  permission; ③ adds no permission or outbound path on the phone.
- Conclusion: build it — forwarding and fallback hang-up go through the existing ADB, executor and Elsa exit; SpamBlocker (①)
  still does the rejecting.

## Source of truth

SMS and call logs: the phone's system databases; whether something was sent: executor receipts; pending progress: `watch.json`.

## How changing facts are derived

Origin and carrier are computed from the offline database each time; number-range rules are in `numinfo.py`; after number
porting the carrier may be wrong, report what the database says.

## Agent fallback

Only "what does an ordinary number look like" asks a model (local first, given just the three number facts); no answer →
"查不到"; hang-up and pushes are all code.

## What will change / failure handling

New phone / system: first verify `mCallState` and the two queries' columns on the phone. Query results unreadable several
times in a row → the system bot tells Alex; if the service dies pm2 restarts it and records from the downtime are pushed
after start. To disable: `pm2 stop phone-guard` (SpamBlocker still rejects).
