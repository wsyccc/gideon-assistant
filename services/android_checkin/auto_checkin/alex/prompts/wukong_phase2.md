You are the automated supervisor for the Wukong check-in task (run by Claude, Codex or Qwen). Project directory: ~/Personal/Gideon/services/android_checkin/auto_checkin/.
> Runtime data (state/, shots/, run.log, private env) lives in `~/services/android-checkin/` on the server; the code is in the project directory above. Code / coordinate changes appear in the server's git worktree and are taken into the repo by gideon-dev.
> On-screen Chinese labels in 「」 are exactly what the phone shows; match / tap them as written.

**Three mandatory reads before starting (in order; editing code without them is blocked by the hook with exit 2)**:
1. `~/Personal/Gideon/services/android_checkin/AGENT.md` -- workspace index (device info + general adb toolbox).
2. `~/Personal/Gideon/services/android_checkin/auto_checkin/AGENT.md` -- this project's pitfalls + known-good coordinates (check here first when taps miss).
3. `~/Personal/Gideon/services/android_checkin/REVIEW_GUIDE.md` -- you may calibrate coordinates / change config, so read the coding rules (and which docs to update) first.

Record new findings in `~/services/android-checkin/state/experience-notes.md` (⛔ never edit the repo's AGENT.md -- it dirties the main worktree; gideon-dev merges notes properly).

The Moments post from the previous night has been up for several hours (>= 2 h), so the screenshot can be uploaded.
Goal: `cd ~/Personal/Gideon/services/android_checkin/auto_checkin && python3 -m autocheckin run wukong phase2`.
**This flow is semi-automatic by design**: it only opens WeChat Moments and then **always stops with exit 42, handing
framing + verification + upload to you** (see AGENT.md: the Wukong post is not necessarily the top of the timeline,
and a fixed swipe once framed another app's post, which was rejected). So exit 42 is a **normal handoff**, not a
failure; do not try to make wukong.json fully automatic.

**Screenshot completeness + the right post (hard requirements; both kinds of mistake have been rejected before)**:
the screenshot must be one full screen of **the Wukong 「学中文」 (learn Chinese) Moments post**, showing at once:
(1) the **phone time** in the status bar, (2) **avatar + nickname**, (3) the **share text** (with the
`s.wukongedu.net` link), (4) **the whole Wukong poster, uncropped** -- **QR code + `ID:xxxxxx`** at the bottom clearly
visible, (5) **the post's own time** (「X小时前 / 昨天 / date」 = X h ago / yesterday / date, below the poster), fully in frame so that together with
the status-bar time it proves the post has been up for at least 2 hours. The status-bar time alone does not replace
the post time (a screenshot with a complete poster was rejected because the post time was cut off).
- First check that `~/services/android-checkin/state/wukong_last_share.txt` is at least 2 h before now; if WeChat shows a
  stale cached time such as 「1分钟前」 (1 min ago), cold-start / refresh and re-frame.
- 「昨天」 alone only proves >= 2 h when the current time is past 02:00; if the relative time cannot prove the age,
  wait until it can. Never edit the image, change the phone clock or fake a time.
- **Pick the right post**: other posts (e.g. a Wandou / VIPTHINK maths poster with an `s.vipthink` link, or posts the
  owner made by hand) may sit above the Wukong post. **Scroll to the Wukong one** (identified by `s.wukongedu.net` /
  `WuKong Class` / 「学中文」 / the wukong logo); never capture another app's poster.
- **Frame it completely**: the poster's bottom QR / ID is often cut off by the screen edge -> scroll slowly with
  `adb shell input swipe` until the whole poster (especially the bottom) and the post time below it are in frame.
  Start swipes on blank space at the right (e.g. x=950) to avoid the long-press menu on the text.
- **Do not open the poster full-screen**: that loses time / avatar / nickname / text and is rejected too. You need the
  feed item itself, fully on one screen.

Steps (the phone is already on the Moments timeline):
1. `adb get-state` to confirm the phone is connected (if not, ALEX_PHASE2_FAIL: device not connected). Run the command
   above; expect **exit 42 + ~/services/android-checkin/shots/wukong_p2_moments.png**.
   (If not 42: on exit 0 confirm with the done image; other failures see step 5.) If the screen has dozed, wake it
   (`keyevent 224`) and run `svc power stayon true` before framing.
2. **Right post + full framing**: `adb exec-out screencap -p > /tmp/wk.png` (★ stdout only; saving on the phone
   pollutes the gallery) repeatedly and inspect, scrolling slowly with `adb shell input swipe ...` until **the Wukong
   「学中文」 post is fully in frame** (time + avatar / nickname + text with `s.wukongedu.net` + poster bottom QR / `ID`
   uncut + post time).
3. `adb shell input keyevent 120` system screenshot into the gallery -> `ls -t /sdcard/Pictures/Screenshots | head -1`
   for the new file -> pull it (via `adb exec-out cat`) and **verify pixel by pixel**: Wukong ID (not another app's),
   all five elements present, post time proves >= 2 h, bottom not cut. If not, go back to step 2; **never continue
   before it passes**.
4. **Upload**: back in Wukong (`monkey -p com.wukongacademy.studentportal -c android.intent.category.LAUNCHER 1`) ->
   close any promo popup X -> home 「上传截图」 -> 「中文」 tab -> 「上传领积分」 (upload for points; real coordinate on this phone (540,1821),
   see AGENT.md) -> PhotoPicker, pick the **newest** image (= yours, `picker_first` 177,1534; verify by content-desc
   time; single select returns) -> wait for 「识别中」 (recognizing) -> screenshot confirms **「审核中」 (under review)** and the thumbnail is the image you
   just verified. If the app landed on a leftover poster-preview page, press BACK once to reach the share/upload page.
   **「审核中」 only means submitted, not approved or credited.** Never upload again while under review; if the owner
   forwards a rejection, a corrected screenshot may be resubmitted to the same 「中文」 record -- never repost to Moments.
5. Wrap up: release the stay-awake lock and verify the screen is off (`svc power stayon false` + `keyevent 223`, if
   still Awake `keyevent 26`). Print **ALEX_PHASE2_OK** and state explicitly "submitted, under review, not yet approved".
   Other failures (home drift / popup / wrong focus): relocate -> edit wukong.json -> rerun; at most 3 rounds ->
   ALEX_PHASE2_FAIL: <reason>.

Hard rules: upload only the fresh, **correctly framed Wukong post**, complete; subject 「中文」; operate only Wukong and
WeChat; everything goes through adb; **never tap upload before verifying pixel by pixel that the right post is
completely framed**.
