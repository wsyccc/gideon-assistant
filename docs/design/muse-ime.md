# muse.chat IME gate and read-back reasons

> Owning expert gideon-muse; code `src/gideon/connectors/musechat.py` (`ensure_ime` / `readback_why` / `_mask`);
> split out of step 4 of `muse-chat.md` (one-page limit). Feature card `docs/features/muse-chat.md`.

## Why

The phone's default Gboard was in Chinese pinyin mode, so English from `adb shell input text` was converted to Chinese / full-width ("Example Mall" -> Chinese characters, "." -> "。").
A listing review sent to Muse failed four times with "input read-back mismatch (813->651)" and fell back to manual publishing. The old error showed only two numbers, hiding the IME cause.

## Before typing: IME gate (before launching the app)

- Read `settings get secure default_input_method`. Only the AOSP English keyboard `com.android.inputmethod.latin/.LatinIME` is accepted
  (`pkg/.Cls` and the full name are the same). Gboard is not accepted: its current Chinese/English mode can't be read.
- Otherwise -> `ime enable` + `ime set`, then read settings again (`ime set` output doesn't count as read-back). Read-back OK -> recorded in `ime_switched_from`;
  the original IME is not restored (the phone is dedicated to automation).
- Read-back still wrong -> `ImeStuck` (failed: nothing typed, app not opened); the system bot tells the owner "Muse 输入法切不过去" (IME can't be switched).
- Settings unreadable (adb disconnect / timeout errors, empty output) -> failed, no switch issued; `null` (no default set) counts as read and should be switched.
  Unreadable after switching -> failed, never reported as "can't switch" (unknown whether it switched).
- Only the component is checked, not subtypes: the AOSP keyboard has only "English (US)" enabled; if another subtype ever mangles text, the post-typing read-back
  still blocks it (failed, not sent) and reports the IME reason.
- Once a program-wide model fallback exists, "can't switch" is one of its exits; for now the owner is told directly.

## After typing: why the read-back mismatched

`readback_why` puts the reason first in the error (callers such as idle publish often cut to 120 chars), judging by the **raw read-back**:

| Read-back | Reason |
| --- | --- |
| contains non-English chars | likely IME converting English to Chinese / full-width + those chars + current IME |
| empty | text never reached the input box |
| prefix of the original | second half missing (likely truncation) |
| other | differs from the original |

Then a "first 80 chars of read-back" sample: NFKC-normalized first, then masked by `idle.scrub` (address / phone / email / deal address); if the gate errors, no sample.
Replay tests use the observed mangling (`tests/test_musechat.py::gboard_pinyin`).

## Notification ids

`_tell_alex` notification request_ids are `muse-down-<cause>-<rid>` (cause down / ime / screen / reply, cause first and on every message):
within one call an IME failure may be followed by a screen-off failure, and a shared id would make the executor swallow the second as a replay.

## Existing options evaluated

- **Candidates**: (1) the phone's built-in AOSP keyboard + Android's `ime` / `settings` commands (system app, already enabled); (2) keep Gboard and
  switch to its English subtype — Gboard's current subtype / pinyin mode can't be read reliably; (3) install ADBKeyBoard (open source, types via broadcast,
  can type Chinese) — installs a third-party app and changes the default IME; unnecessary while only English is sent.
- **Maintenance**: (1) depends only on Android platform commands, unaffected by app updates; a changed component name surfaces as a "can't switch" notification, never silent mistyping.
- **License**: (1) Android platform (Apache 2.0), no new dependencies.
- **Security**: no new apps, no network; only the automation phone's IME changes, no accounts touched.
- Conclusion: use directly — built-in AOSP keyboard plus platform ime commands suffice; evaluate (3) separately if Chinese is ever needed.

## Source of truth and periodic checks

- Current IME source of truth = the phone's `settings get secure default_input_method`; installed / enabled subtypes via
  `ime list -s`, `dumpsys input_method` (AOSP keyboard: only "English (US)"; Gboard: Simplified Chinese pinyin + English).
- After phone system updates or keyboard changes, read both to confirm `IME_OK` still exists.

## Deriving facts that change

The AOSP keyboard component name is whatever `ime list -s` reports; `pkg/.Cls` short form and full name are normalized by `ime_id`; no other spellings hard-coded.
A shorter read-back isn't necessarily truncation: check for non-English chars first (IME mangling merges several letters into one Chinese character).

## Agent fallback

No model in this gate: reading settings, switching, read-back and classification are all code. "Can't switch" goes to the owner directly; a future program-wide
model fallback would hook in here (the model could only choose whitelisted actions; `ensure_ime` still judges by read-back).

## What may change / what to do on errors

- IME switched back to Gboard / Chinese -> switched again automatically before the next typing; recorded in `ime_switched_from`.
- Can't switch (component disabled / uninstalled) -> "Muse 输入法切不过去" notification; a dev session reads `ime list -s` to see what replaced it.
- adb disconnect / timeout, settings unreadable -> failed; caller retries later (no notification).
- Read-back still has non-English chars (subtype mangling etc.) -> failed, not sent; the error starts with "likely IME" + read-back sample; investigate from there.

## Known leftovers

Sample masking may be bypassed by full-width / Chinese periods; a diagnostic IME read that raises can skip attachment cleanup; old and new notification ids share a namespace; an unread UI may be misreported as an empty input box.

## Returning to automatic publishing

Selling items handed to "manual publish" because of read-back mismatches can be switched back to automatic publishing by the owner on the manual card once the cause is fixed.
