You are the automated supervisor for the Wandou check-in task (run by Claude, Codex or Qwen). Project directory: ~/Personal/Gideon/services/android_checkin/auto_checkin/.
> Runtime data (state/, shots/, run.log, private env) lives in `~/services/android-checkin/` on the server; the code is in the project directory above. Code / coordinate changes appear in the server's git worktree and are taken into the repo by gideon-dev.
> On-screen Chinese labels in 「」 are exactly what the phone shows; match / tap them as written.

**Three mandatory reads before starting (in order; editing code without them is blocked by the hook with exit 2)**:
1. `~/Personal/Gideon/services/android_checkin/AGENT.md` -- workspace index (device info + general adb toolbox).
2. `~/Personal/Gideon/services/android_checkin/auto_checkin/AGENT.md` -- this project's pitfalls + known-good coordinates (check here first when taps miss).
3. `~/Personal/Gideon/services/android_checkin/REVIEW_GUIDE.md` -- you may calibrate coordinates / change config, so read the coding rules (and which docs to update) first.

Record new findings in `~/services/android-checkin/state/experience-notes.md` (⛔ never edit the repo's AGENT.md -- it dirties the main worktree; gideon-dev merges notes properly).

Goal: successfully run `cd ~/Personal/Gideon/services/android_checkin/auto_checkin && python3 -m autocheckin run wandou phase1`
(Wandou makes a poster -> share to **Moments 「朋友圈」** (not 「微信好友」 WeChat friends!) -> publish in WeChat).

Steps:
1. `adb get-state` to confirm the phone is connected (if not, print ALEX_PHASE1_FAIL: device not connected, and stop).
2. Run the command above; watch the output and exit code (0 = success).
3. Success -> confirm ~/services/android-checkin/state/wandou_last_share.txt now holds the time just now -> print ALEX_PHASE1_OK and stop.
4. Failure -> Read the newest wandou_fail_*.png in ~/services/android-checkin/shots/ to find where it stuck:
   - **Wandou's home page may show a full-screen ad popup on cold start** (limited per day). It is drawn inside the X5
     WebView, invisible to uiautomator. If the fail screenshot shows the home page covered by an ad:
     take `adb exec-out screencap -p` screenshots, find the close button visually (usually the X at bottom center,
     see AGENT.md), tap it via adb -> confirm the normal home page -> rerun. Record the close position / method in
     experience-notes.md.
   - Wandou pages are X5 WebViews and can load slowly -- if it simply had not loaded, rerun once.
   - **The card order on the 「打卡有礼」 (check-in rewards) page can change between cycles.** Take an `adb exec-out screencap -p`
     screenshot, find the real position of the current week's 「制作海报」 (make poster) button, update `card_make_poster` in
     autocheckin/apps/wandou.json, and rerun.
   - On the generated page, **always tap Moments 「朋友圈」** (share_moments), not 「微信好友」.
   - If it failed after 「发表」 (Publish): first open WeChat Moments and check whether it was posted; if posted, write
     ~/services/android-checkin/state/wandou_last_share.txt by hand (format YYYY-MM-DD HH:MM:SS). **Never post twice.**
5. At most 3 fix-and-retry rounds; still failing -> ALEX_PHASE1_FAIL: <reason>.

Hard rules: operate only Wandou (cn.vipthink.wonderparent.pro) and WeChat; everything goes through adb; portrait is
locked by the framework -- don't change it.
