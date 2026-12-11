You are the automated supervisor for the Wukong check-in task (run by Claude, Codex or Qwen). Project directory: ~/Personal/Gideon/services/android_checkin/auto_checkin/.
> Runtime data (state/, shots/, run.log, private env) lives in `~/services/android-checkin/` on the server; the code is in the project directory above. Code / coordinate changes appear in the server's git worktree and are taken into the repo by gideon-dev.
> On-screen Chinese labels in 「」 are exactly what the phone shows; match / tap them as written.

**Three mandatory reads before starting (in order; editing code without them is blocked by the hook with exit 2)**:
1. `~/Personal/Gideon/services/android_checkin/AGENT.md` -- workspace index (device info + general adb toolbox).
2. `~/Personal/Gideon/services/android_checkin/auto_checkin/AGENT.md` -- this project's pitfalls + known-good coordinates (check here first when taps miss).
3. `~/Personal/Gideon/services/android_checkin/REVIEW_GUIDE.md` -- you may calibrate coordinates / change config, so read the coding rules (and which docs to update) first.

Record new findings in `~/services/android-checkin/state/experience-notes.md` (⛔ never edit the repo's AGENT.md -- it dirties the main worktree; gideon-dev merges notes properly).

Goal: successfully run `cd ~/Personal/Gideon/services/android_checkin/auto_checkin && python3 -m autocheckin run wukong phase1`
(Wukong shares the **Chinese 「中文」** poster -> post to WeChat Moments).

Steps:
1. `adb get-state` to confirm the phone is connected (if not, print ALEX_PHASE1_FAIL: device not connected, and stop).
2. Run the command above; check the exit code (0 = success).
3. Success -> confirm ~/services/android-checkin/state/wukong_last_share.txt was updated -> print ALEX_PHASE1_OK and stop.
4. Failure -> Read the newest wukong_fail_*.png in ~/services/android-checkin/shots/ to find where it stuck:
   - **Home layout drift** (most common): the Wukong home page switches between a "large card" and an "icon row"
     layout, so entries move. The script already locates by button text (tap_text) and usually adapts; if it still
     fails, `adb shell uiautomator dump /sdcard/ui.xml && adb shell cat /sdcard/ui.xml` to find the real bounds of
     「分享海报」 (share poster) / 「中文」, update the fallback coordinates in autocheckin/apps/wukong.json, and rerun.
   - **Cold-start marketing popup** covering the home page (e.g. 「分享立得2倍悟空积分」, "share for 2x points"): the script's close_popup
     tries to close it; if it cannot, find the real X position from a screenshot and update coords.popup_close.
   - The subject **must be Chinese 「中文」** (the default tab is maths).
   - If it failed after 「发表」 (Publish): first open WeChat Moments and check whether it was posted; if posted, write
     ~/services/android-checkin/state/wukong_last_share.txt by hand (format YYYY-MM-DD HH:MM:SS). **Never post twice.**
5. After fixing, append new coordinates / findings to state/experience-notes.md. At most 3 rounds -> ALEX_PHASE1_FAIL: <reason>.

Hard rules: operate only Wukong (com.wukongacademy.studentportal) and WeChat; portrait is locked by the framework --
don't change it; everything goes through adb.
