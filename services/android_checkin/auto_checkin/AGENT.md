# AGENT.md -- Wukong / Wandou WeChat Moments check-in automation

> **Navigation and pitfall library for this project.** A sub-doc of the workspace docs: read the top-level
> [`services/android_checkin/AGENT.md`](../AGENT.md) (feature index) -> this file (project details) -> before changing
> code also [`services/android_checkin/REVIEW_GUIDE.md`](../REVIEW_GUIDE.md) (coding rules). The read gate
> (`.claude/hooks/require-android-agent-read.py`) blocks code edits with exit 2 until the first two have been read.
> When a tap misses or a flow gets stuck, **check "Known coordinates" and "Pitfalls" here first; after fixing, record
> what you learned** (supervisor sessions write to `state/experience-notes.md` instead, see section 1).
>
> On-screen Chinese labels in 「」 / quotes are what the phone shows and what the code matches; they stay Chinese.

---

## 0. Requirements

- Both apps share one flow: make / share a poster -> jump to WeChat and post to Moments (paste the provided text) ->
  wait -> screenshot the Moments post -> upload the screenshot back in the app to earn points / coins.
- **Schedule (local time, weekly)**:
  - Wukong: phase 1 = random time **Tue 03:00-05:00**; phase 2 = random time **Wed 03:00-06:00**.
  - Wandou: phase 1 = random time **Wed 20:00-24:00**; phase 2 = random **25-29 h after posting** (the upload page
    requires the post to stay on Moments >= 24 h).
  - Random, never on the hour.
- **Supervisor ("alex")**: the deterministic flow runs first; only on failure is a supervisor agent started through the
  Gideon runner (Qwen -> Codex -> Claude). It reads this doc, fixes coordinates and resumes or restarts. To save tokens,
  phase 1 ends after posting; the scheduler starts phase 2 later.
- **dry-run**: verifies button positions without submitting and writes the located coordinates back into this doc
  (DRYRUN blocks at the bottom).
- **Doc gate**: agents must read this doc before writing code; enforced by the hook.

## 1. Agent / supervisor discipline (standard moves)

1. **Read this doc first** (otherwise the hook blocks you).
2. Tap misses / wrong focus -> look at `shots/<app>_fail_*.png`, then compare with section 5 and the DRYRUN blocks.
3. Prefer `adb shell uiautomator dump /sdcard/ui.xml && adb shell cat /sdcard/ui.xml` to get real control bounds.
4. Edit the coords in `autocheckin/apps/<app>.json` (or switch drifting entries to `tap_text`).
5. **Record new coordinates / pitfalls.** Supervisor sessions must **not** edit tracked repo files: after `supervise`,
   `quarantine_tree_writes` moves any tracked-file change under `services/android_checkin` into
   `state/experience-quarantine/` and restores the tree. Write experience to `state/experience-notes.md`; gideon-dev
   merges it into this doc.
6. Publish actions (post to Moments / upload) are **never repeated**; if phase 1 fails after 「发表」, first check
   whether the post is already on Moments.

## 2. Architecture and file map

```
autocheckin/            Python framework (one, shared by all apps)
  adb.py                adb wrapper: tap (jitter) / tap2 / find_text / find_id / wake (unlock + portrait lock) /
                        cold start / screenshot freshness / screen() pixels / title() WebView title bar
  flow.py               step runner: runs JSON steps with checkpoints, saves a screenshot on failure; dry-run stops at
                        commit points. open_page (recognise WebView pages by title), dismiss_dim_popup (close popups
                        detected by the dim overlay), tap_icon_row (find entries by colour), expect_share_buttons
                        (confirm the generated page by its share icons before the commit point)
  screen.py             pure pixel functions on raw screencap frames (loading / dim overlay / icon row / share icons),
                        used where uiautomator cannot see X5 WebView content
  state.py              scheduling: last_share, phase-2 due time (next_day_window / delay_after_share), phase-1 random
                        delay; merges optional share-target coordinates into each app config
  cli.py                entry: run / dry-run / phase1-delay / after-phase1 / gate / phase1-tick / notify / preflight /
                        wifi-setup / next-window
  alex_agent.py         launcher: run the flow directly; only on failure call the supervisor via gideon.agents.runner
                        (Qwen -> Codex -> Claude); self-checks the supervisor chain first; validates success markers
  moments_check.py      read-only "already posted today?" check on the phone (screenshot + vision read) before any
                        phase-1 rerun: posted -> success, unknown -> no repost + alert
  notify.py             notifications via the executor notify.owner_push (categories checkin.ok / checkin.failed /
                        phone.offline, see config/notify.toml); failure notices attach this run's screenshots
  apps/_share_target.json  share-target app (WeChat) coordinates, recorded per device and NOT shipped; state.py merges
                        it into every app config when present (tests supply synthetic coords via tests/conftest.py)
  apps/wukong.json      Wukong: coordinates + flow steps + schedule window
  apps/wandou.json      Wandou: same
alex/
  _env.sh               sourced by wrappers: runtime dir, Python, adb, timezone, device lock
  alex_phase1_py.sh     random window delay -> preflight -> device lock -> launcher phase 1 -> schedule phase 2
  alex_phase2_py.sh     fired by gate when due: preflight -> device lock -> launcher phase 2 -> notify
  gate.sh               cron every 10 min: phase1-tick + gate
  prompts/<app>_phaseN.md   supervisor instructions
monitor/                usb_watch.sh (connectivity / power, every 5 min), power_watch.py, phone_down.py
tests/                  unit tests (mocked adb, offline)
shots/ state/           runtime screenshots and state (outside the repo when deployed)
```

Common commands (from `services/android_checkin/auto_checkin/`):
- run one phase manually: `python3 -m autocheckin run wukong phase1`
- dry-run coordinate probe: `python3 -m autocheckin dry-run wukong`
- tests: `python3 -m unittest discover -s tests`

## 3. Scheduling and device invariants

| App | Phase-1 window | Phase-2 window | Evidence age gate |
|-----|----------------|----------------|-------------------|
| Wukong | Tue 03:00-05:00 random | next day 03:00-06:00 random (`next_day_window`) | 2 h |
| Wandou | Wed 20:00-24:00 random | **25-29 h** after posting (`delay_after_share`) + hard wait for 24 h (`require_share_age`) | 24 h |

- Phase 1: cron runs `phase1-tick` every 10 minutes; at a window start (local timezone via zoneinfo) the wrapper is
  started once per window and sleeps a random `phase1-delay`.
- Phase 2: after phase-1 success `state.compute_due` writes `state/<app>_phase2_due.txt`; gate polls every 10 minutes,
  confirms the phone is online, then consumes the schedule and starts the phase-2 wrapper (per-app lock + device lock).
  Offline -> schedule kept for the next tick; once alex has started it never auto-retries (avoid double upload).
- **Campaign deadlines are in Beijing time.** A weekly card such as `09.07-09.13` closes at 23:59:59 CST, i.e. 15 h
  earlier in local time. If a post is made late (e.g. a weekend catch-up), compute phase 2 back from that deadline;
  the normal 25-29 h random delay may fall into the next campaign week.
- **No-device protection**: wrappers run `autocheckin preflight` before starting the supervisor; no device -> Bark
  alert and skip. preflight runs `adb start-server` + `reconnect` first to heal a crashed daemon.
- **adb-over-wifi**: `ensure_device` = USB first -> otherwise `adb connect <state/adb_wifi.txt>` -> otherwise no
  device. With USB and Wi-Fi both attached it disconnects Wi-Fi so exactly one transport is online (`ok()` requires
  exactly one). Enable once with `python3 -m autocheckin wifi-setup` while on USB. The phone IP is DHCP; a DHCP
  reservation is recommended, and a changed IP requires rerunning wifi-setup. Persistent port 5555 survives reboots
  (see `../docs/adb-toolbox.md`). On a macOS host, if Wi-Fi cannot connect, `_wake_mac_net()` wakes the network
  stack from darkwake (`caffeinate -u`) and retries.
- **Lock-screen PIN**: `wake()` calls `unlock()`: slow swipe up (start y>=1850, >=500 ms) -> wait for the password
  field -> `input text <PIN>` -> Enter -> read back. The PIN lives in `state/lock_pin.txt` (never committed). Fails ->
  `UnlockError`, no retry (wrong PINs cause a cooldown). Pattern locks are not supported; use a PIN.
- **Portrait**: `wake()` / `launch()` lock rotation and read back rotation=0; key taps re-check and stop if not portrait.
- **Stay-awake**: `wake()` sets `svc power stayon true` (needed over Wi-Fi without USB; `stayon usb` does nothing
  then). `run_phase` always releases it in `finally`: success -> `sleep_screen()` (release + KEYCODE_SLEEP + verify,
  POWER fallback); failure / abort / dry-run -> `release_stayon()` only, leaving the screen on for diagnosis.
- **Supervisor chain**: `SUPERVISOR_CHAIN = qwen -> codex -> claude`, tiers run one by one; before phase 1 moves to the
  next tier, `moments_check` checks the phone: posted -> record last_share and succeed; unknown -> no repost + alert.
  Success still requires `ALEX_PHASE*_OK`; phase 1 also accepts an advanced `last_share`. Phase 2 never infers success
  from exit 0 alone.
- **App versions**: do not let the app store auto-update Wandou. A rebranded build
  (`com.wonderedu.wonderparent.pro`) could not share to WeChat (missing `<queries>` for `com.tencent.mm` under Android
  11+ package visibility; not fixable without root) and changed the upload picker; the fix was reinstalling the old
  `cn.vipthink.wonderparent.pro`. If WeChat fails to start with "failed to complete startup" ANRs, check its version
  first and update / reinstall; `pm clear` deletes chat history and is a last resort.
- **Never `adb reboot` unattended** to rescue an app: a reboot can drop USB enumeration and Wi-Fi ADB until someone
  physically replugs. Force-stop the app instead; otherwise fail and hand over to a human.

## 4. Pitfalls (each one cost a failed run)

**General / both apps**
1. **Landscape accident**: an app flipped to landscape after pasting -> all coordinates wrong. `wake()` locks portrait every time; keep it.
2. **First tap on a tab is ignored**: use `tap2` (tabs are idempotent).
3. **Main activities / WeChat Moments are not exported**: cold-start with `monkey -p <pkg> -c LAUNCHER`; reach Moments via WeChat home -> 「发现」 -> 「朋友圈」.
4. **Screenshot freshness**: `system_screenshot` verifies the newest file's mtime is within 180 s; pick images by `ls -t`, never blindly the first gallery cell. Screenshot dir on this ROM: `/sdcard/Pictures/Screenshots` (`screenshot_dir()` probes both locations).
5. **Diagnostic screenshots never on the phone**: use `adb exec-out screencap -p > <local path>`. A file saved under `/sdcard` is indexed as the newest image, shifts the picker grid, can clear the selection and swallow taps.
6. **Dozed / black screenshots during manual recon**: after the flow exits the screen may doze; taps then land on `NotificationShade`. Check `dumpsys power | grep mWakefulness`; if Dozing, `keyevent 224` + `svc power stayon true`, and release with `svc power stayon false` at the end. If Awake but exec-out returns an all-black ~12 KB image, toggle `keyevent 26` -> `keyevent 224`. The PIN bouncer is a secure window and always captures black; type the PIN blind. Prefer re-running the flow over manual recon: the flow handles wake / unlock / stay-awake / cold start itself.
7. **Stale relative times in Moments**: a WeChat session left open on Moments can show 「1分钟前」 for a day-old post. `system_screenshot` only checks file mtime, not the time text, so a stale image could look < 24 h and get rejected. Force-stop WeChat and cold-start it (the flow does this) or pull to refresh before screenshots.
8. **Long-press menu**: a slow swipe starting on the post text opens WeChat's copy/translate menu. Start swipes on blank space at the right (x~950); tap empty space to dismiss the menu.
9. **dry-run back-to-back drift**: pages remember positions, ads are limited per day, pickers may be left open -> repeated runs disagree. Validate on a fresh cold start, once.

**Screenshot content (both apps; rejections happened when missed)**
10. The uploaded image must be **one full Moments feed item, uncropped**: status-bar time, avatar + nickname, share text, **the whole poster including the QR code + `ID:` at the bottom**, and **the post's own time** below the poster (the status-bar time alone does not prove the post age). Never open the poster full-screen. Phase 2 scrolls 400 px (`swipe 540,1400 -> 540,1000`) after opening Moments to bring the poster bottom into frame.
11. **Wrong post**: the fixed framing assumes the target post is the newest. For Wandou this holds (its post is always the newest). For Wukong another post may sit above it, so **Wukong phase 2 is semi-automatic**: the flow opens Moments and stops with `handoff_alex` (exit 42, a normal handoff); the supervisor scrolls to the Wukong post (`s.wukongedu.net` link / 「学中文」 / WuKong Class), frames it fully, verifies pixel by pixel, then uploads. Test `test_wukong_phase2_hands_off_to_alex` guards this.
12. **Upload buttons disable themselves**: after a successful Wandou submit the week's 「上传截图」 button is greyed out, so an accidental rerun fails before the picker -- that is expected, not a new failure.

**Wukong**
13. **Cold-start ad popup** (「分享立得2倍悟空积分」 and similar) on almost every cold start: image nodes `id/img_ads` (**never tap: jumps to the ad / gallery**) + close `id/img_cancel` (image, no text -> `find_id`). Tapping the X often fails; **KEYCODE_BACK closes it reliably without leaving the app** (`close_popup` uses `close_id=img_cancel`, `dismiss=back`, `wait_appear` because it can appear late). Limited per day, so "no popup" during repeated runs is normal.
14. **Home layout drift** between a large-card layout and an icon-row layout: entries always use `tap_text`, coordinates only as fallback.
15. **Share-page buttons are images**: 「立即分享给好友」 / 「分享到朋友圈」 often fall back to coordinates, so the fallbacks must be accurate (`share_to_moments` currently (615,1820); the preview-page button moved down between versions). The real flow: poster page 「立即分享给好友」 -> preview page `CustomSharePosterActivity` 「分享到朋友圈」 -> recommendation dialog 「一键复制并分享」 (555,1800) -> WeChat.
16. **Poster-editing tooltip** 「试试滑动手指 / 调整照片大小和位置」 can cover the preview page; its 「我知道了」 button is `id/tv_ok` (center (540,1343)). Confirm the overlay is present before tapping; do not change the share coordinates.
17. **Phase-2 picker**: the system PhotoPicker (`com.android.providers.media.module/...PhotoPickerActivity`, ACTION_PICK_IMAGES); single select, tapping the thumbnail returns immediately (no confirm step). 'Recent' grid row 1 y=[1357,1711], cell[0] center `picker_first` (177,1534); verify by content-desc 「拍摄于 <time>的照片」. Upload button 「上传领积分」 is `id/tv_share_upload` at (540,1821) on this phone. Success = thumbnail shows orange 「审核中」 + 「预计48小时内完成」; **never tap 「上传领积分」 again**.
18. A cold start may land on a leftover `CustomSharePosterActivity`: press BACK once to reach `SharePosterActivity`, double-tap the 「上传截图」 tab (810,~880), then 「上传领积分」.

**Wandou**
19. **X5 WebView everywhere**: home (`MainX5Activity`), check-in page, carousel, upload page and promo pages are all `WebViewActivity` / X5; content is slow and invisible to uiautomator. ⛔ **Never recognise pages by Activity alone.** Pages are recognised by the native title bar `tv_title_web` (`open_page`) and pixels (`screen.py`).
20. **Home popups** (promo / 「每周发放豌豆币」 ads) are drawn inside the WebView: `dismiss_dim_popup` detects them by the darkened bottom tab bar (normal 236/255, dimmed ~76) and taps the X `home_popup_close` (540,1517). Limited per day.
21. **Promo landing pages**: fixed coordinates after a home redesign led into a promo lead-gen page whose form is prefilled -- ⛔ **never tap 「立即免费领取」**. Leave via the title-bar close `iv_close` (167,156) -> retention dialog 「确认要放弃领取吗?」 -> 「残忍拒绝」 (~290,1445) -> `iv_close` again; or simply cold-start. `open_page` now screenshots `wrong_page_N`, cold-starts and retries once, then dies before any commit.
22. **Entry row by colour**: the 「分享海报赢海量好礼」 card renders asynchronously and moves; `tap_icon_row` finds the two side-by-side orange icons (x=222 / x=680, rgb~235,136,66) and taps column x=222 (phase 1, 「分享海报」) or x=680 (phase 2, 「上传截图」), falling back to (345|680, 1305) with the title check as backstop.
23. **Phase-1 page sequence**: 「分享海报」 usually lands directly on 「分享海报赢福利」 (carousel); sometimes on 「打卡有礼」 first, where `open_page` taps 「制作海报」 step 1 `card_make_poster` (305,1360; this button has moved several times as banners were added -- re-measure from the `p1_daka_page` snapshot if it misses). The X5 page renders slowly: a `sleep` before that tap is needed (currently 12 s).
24. **Carousel tooltip** 「左右滑动,可选择海报模板~ / 知道了」 appears once after a fresh install, dims the page and greys out 「生成专属海报」; tap 「知道了」 (~800,1135) once, then rerun. Not automated because it is one-time.
25. **Generated page**: scroll up to reveal 「生成专属海报」 (540,1755); after generation the two green icons 「微信好友 | 朋友圈」 appear only once the poster bitmap is ready. `expect_share_buttons` waits for both by pixels and checks that `share_moments` (650,1740) lies inside the 「朋友圈」 circle (center ~654,1720). **Always the right icon 「朋友圈」, never 「微信好友」.** Tapping before the poster is ready is silently swallowed.
26. **Phase-2 upload path**: home icon row right column 「上传截图」 -> 「打卡有礼」 -> step 2 `card_upload` (773,1355) -> title 「上传截图」 -> scroll up -> title re-check -> tap_text 「立即上传」 (fallback `upload_now` (540,1770); `find_text` skips zero-area off-screen nodes) -> system picker (accepts injected taps) -> cell[0] `picker_first` (175,1510) single select returns -> wait 3-5 s for the preview, verify the right post / complete poster / non-stale time -> 「提交审核」 `submit_review` (712,1761). The old path via 「我的」 / 「获豌豆币」 is no longer used (it led into promo pages).

## 5. Known coordinates (MI 6, 1080x1920; authoritative values are in `autocheckin/apps/*.json`)

### Share target -- WeChat `com.tencent.mm` (device-specific, in `apps/_share_target.json`, not shipped)
| Element | Coord name | Notes |
|---------|-----------|-------|
| Compose page text field | `wx_text_field` | tap, then `keyevent 279` to paste |
| 「发表」 (top right) | `wx_publish` | prefer tap_text |
| Bottom 「发现」 tab | `wx_discover` | tap2 |
| Discover 「朋友圈」 | `wx_moments` | |
| Key activities | SnsUploadUI (compose) / SnsTimelineUI, ImproveSnsTimelineUI (timeline) | |

### Wukong `com.wukongacademy.studentportal`
| Element | Coordinate | Notes |
|---------|-----------|-------|
| Home 「分享海报」 / 「上传截图」 | `home_share_poster` / `home_upload` | layout drifts; prefer tap_text |
| Share page 「中文」 tab | `tab_zhongwen` | tap2; **subject must be Chinese** |
| 「立即分享给好友」 | `share_now` (540,1821) | |
| Preview 「分享到朋友圈」 | `share_to_moments` (615,1820) | commit point in dry-run |
| 「一键复制并分享」 | `copy_and_share` (555,1800) | jumps to WeChat |
| Picker newest image | `picker_first` (177,1534) | single select |
| 「上传领积分」 | (540,1821) | used by the supervisor in phase 2 |

### Wandou `cn.vipthink.wonderparent.pro`
| Element | Coordinate | Notes |
|---------|-----------|-------|
| Home icon row 「分享海报 / 上传截图」 | `tap_icon_row` by colour; fallback `share_poster_home` / `upload_home` (x 345 / 680, y 1305) | phase 1 left column, phase 2 right column |
| Home popup X | `home_popup_close` (540,1517) | detected by dim overlay |
| 「打卡有礼」 「制作海报」 (step 1) | `card_make_poster` (305,1360) | only when landing on 「打卡有礼」 |
| 「打卡有礼」 「上传截图」 (step 2) | `card_upload` (773,1355) | phase 2 |
| Carousel 「生成专属海报」 | `generate_poster` (540,1755) | scroll up first |
| Generated page 「朋友圈」 (right) | `share_moments` (650,1740) | never the left 「微信好友」 |
| Upload page 「立即上传」 | `upload_now` (540,1770) | scroll up first |
| Picker newest image | `picker_first` (175,1510) | single select |
| 「提交审核」 | `submit_review` (712,1761) | |

## 6. Flows (authoritative: `phaseN_steps` in each app JSON)

**Wukong phase 1**: cold start -> close popup -> tap_text 「分享海报」 -> 「中文」 tab (double) -> random poster ->
「立即分享给好友」 -> 「分享到朋友圈」 -> 「一键复制并分享」 (WeChat) -> tap text field + paste (keyevent 279) -> 「发表」 ->
back in Wukong -> record share time.
**Wukong phase 2**: share-age gate (2 h) -> cold-start WeChat -> 「发现」 -> 「朋友圈」 -> `handoff_alex` (exit 42); the
supervisor frames, verifies and uploads (see pitfall 11, 17, 18).

**Wandou phase 1**: cold start -> `dismiss_dim_popup` -> `open_page` (icon row 「分享海报」; via 「打卡有礼」 -> 「制作海报」)
until title 「分享海报赢福利」 -> random poster -> scroll up -> 「生成专属海报」 -> title re-check ->
`expect_share_buttons` -> 「朋友圈」 -> WeChat compose: paste -> 「发表」 -> back in Wandou -> record share time.
**Wandou phase 2**: share-age gate (24 h) -> WeChat Moments -> scroll 400 px -> system screenshot (freshness check) ->
`open_page` (icon row 「上传截图」 -> 「打卡有礼」 -> `card_upload`) until title 「上传截图」 -> scroll up -> title re-check ->
「立即上传」 -> picker cell[0] -> back in Wandou -> 「提交审核」.

## 7. Power and connectivity monitoring

- `monitor/usb_watch.sh` runs every 5 minutes: on DOWN it pings and runs `adb connect` first; down detection and
  alert wording are in `monitor/phone_down.py` (see `docs/design/phone-offline-alert.md`): no alert within 30 minutes
  of host boot, router ARP read before concluding, "may / probably" wording, 6 h reminders, a warning 30 minutes
  before a check-in window, and a recovery notice only if a drop was alerted. State in `state/usb_watch.state`
  (column 5 = alerted) and `state/usb_watch.log`.
- `monitor/power_watch.py` records battery level and external power into `state/power_watch.json`; power loss /
  recovery alert once per transition; battery <= 30% alerts once and clears only at >= 40%. A fully shut-down phone
  cannot be read over Wi-Fi ADB, so the ADB-down alert remains the fallback. `tests/test_power_watch.py` covers
  parsing, debounce and hysteresis.
- A past unexpected shutdown had `sys.boot.reason=shutdown,battery` after the external power dropped: keep the phone
  on a reliable charger, and when power-loss alerts recur, swap cable / charger / outlet one at a time before suspecting
  the battery. `USB_GONE` alone is not evidence of a shutdown.

---

<!-- The DRYRUN blocks below are written by `python3 -m autocheckin dry-run <app>`; do not edit by hand -->
<!-- DRYRUN:wukong -->
### dry-run probe · wukong

**phase1**
- 首页分享海报 (text '分享海报') -> [387, 951]
- 中文tab (text '中文') -> [208, 284]
- 分享到朋友圈 (text '分享到朋友圈') -> ❌ not located <- commit point (not tapped)
<!-- /DRYRUN:wukong -->

<!-- DRYRUN:wandou -->
### dry-run probe · wandou

**phase1**
- 首页分享海报入口 (text '分享海报') -> [305, 1305]

**phase2**
- 立即上传(拉起选择器) (text '立即上传') -> [540, 1770]
<!-- /DRYRUN:wandou -->
