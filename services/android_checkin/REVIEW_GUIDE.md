# REVIEW_GUIDE -- required before writing code in services/android_checkin (hard gate)

> **Every time you write or change code in this workspace, read this file in full first.** Enforced by
> `auto_checkin/.claude/hooks/require-android-agent-read.py`: Write/Edit of a non-doc file here without having read
> this file -> exit 2. This covers **how to write, the requirements, and what to update afterwards**; the feature index
> and device info are in [AGENT.md](AGENT.md).

---

## 0. Iron rules (most important)

1. **Never repeat an irreversible publish / upload action** -- posting to Moments twice or tapping upload twice claims
   rewards twice and can trigger risk controls. On error, first check whether it already succeeded; better to stop and
   let a human look than to blindly retry a step whose reversibility is unclear.
2. **After writing code, record new coordinates / pitfalls / features in the right doc** (see section 4). Changing
   behavior without updating docs = not done.
3. **Never guess coordinates**: verify every new coordinate with `uiautomator dump` or a real-device screenshot before
   putting it in config.

## 1. How to write (style, matching the existing structure)

- **Config-driven, no hard-coded flows**: app coordinates / steps / schedules live in JSON config
  (`auto_checkin/autocheckin/apps/*.json`); framework code stays generic. A new app = a new config, ideally no
  framework change.
- **Locator priority**: tap_text (text) > find_id (resource-id) > fixed-coordinate fallback. Don't rely only on fixed
  coordinates for entries that drift (why: [docs/adb-toolbox.md](docs/adb-toolbox.md)).
- **Checkpoint every key step**: after a tap, confirm the expected page with `dumpsys window mCurrentFocus` (or
  control presence); if wrong, stop and save a screenshot (`shots/<app>_fail_*.png`) instead of tapping on blindly.
- **Look human**: taps get random offset + random delay; waits use the scalable SLEEP (tests can speed it up).
- **Diagnostic screenshots only via `exec-out`, never saved on the phone** (saving pollutes the gallery; see adb-toolbox).
- Comments match the surrounding style; every new wait / retry gets a sane upper bound, never infinite retries that burn tokens.

## 2. Requirements (before committing)

- **New behavior => new tests**: unit tests in `<project>/tests/`, run offline with mocked adb;
  `python3 -m unittest discover -s tests` **must be all green**.
- **Changed a real-device flow => verify with dry-run**: `python3 -m autocheckin dry-run <app>` (inspects only, stops
  before share / upload); confirm locators and the stop page before going live.
- **Turn the screen off only on success; leave it on after failure** for the supervisor to diagnose (a screencap of an
  off screen is all black).
- **No new dependencies**: prefer the standard library (notify is a zero-dependency urllib call).

## 3. alex (the automation supervisor)

- alex is a headless agent session run through the Gideon runner; its credentials live in `alex/claude_env.sh`
  (never leak or commit them).
- alex's prompts (`alex/prompts/*.md`) must make it: **read the AGENT.md index first -> read the relevant sub-docs ->
  read this REVIEW_GUIDE before changing coordinates / code**.
- An uncalibrated coordinate on first run (exit 42) is normal: calibrate on the spot -> **write back to the config +
  sub AGENT.md** -> automatic next time.

## 4. Docs to update after writing (also a hard requirement)

After a code change, write back according to what changed:

- **Changed / added coordinates, hit a new pitfall, found new app behavior** -> the project's sub AGENT.md
  (`auto_checkin/AGENT.md`) known-coordinate table / pitfall list.
- **Added a feature / sub-project / command** -> the [AGENT.md](AGENT.md) index table + feature list.
- **Found a new cross-project pattern / pitfall** -> [docs/adb-toolbox.md](docs/adb-toolbox.md).

Docs are never gated (always writable), but **"update after writing" is the discipline**: the next run (maybe weeks
later, or the supervisor's first run at night) should find the answer directly instead of re-learning by trial and error.
