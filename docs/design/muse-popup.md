# Self-healing when a popup blocks the Muse chat page

> Owning expert gideon-muse; code `src/gideon/connectors/musepopup.py`, hooked into `musechat._ready`; feature card `docs/features/muse-popup.md`.
> First hook of the program-wide model fallback (code -> Qwen thinking -> Codex -> agy -> Claude);
> once a generic entry point exists this ladder moves there, while the criteria (safe list, read-back) stay here.

## Why

A listing review sent to Muse twice reported "Muse won't open"; in fact Meta AI showed a "voice chat is here" popup ("你的Muse现在可以讲话了",
buttons "与Muse对话 / 以后再说" = "talk to Muse / later") covering the chat page; tapping "later" by hand restored it. Design decision: only button names are hard-coded; anything else goes to the model fallback.

## How

1. **Is it a popup** (`musechat._popup_like`): no chat input box, and not a Muse approval sheet (Allow / Deny) / system photo picker /
   login page (login words in text or content-desc; never tap "Not now" on a login page — the owner should log in again) / generating. Only Meta AI's own
   (`package=com.facebook.aura`) nodes count; nodes from other apps / the system on screen (lock screen, permission dialog) -> nothing is auto-tapped.
2. **Safe-button list** (`candidates`, decided by code): Meta AI's own tappable buttons with text (text often sits on non-tappable children; a container may hold only one text and no nested tappables, else it isn't a button),
   excluding chat-page controls (hatch-* / attachments), approval words, and enable-feature / talk / voice / authorize / send / pay / delete / login / share /
   next / discard / exit / OK / confirm / activate / install / claim / learn-more buttons (`FORBIDDEN`, substring match, blocking generously). "与Muse对话" is never on the list. Outer tappable containers wrapping chat bubbles /
   chat controls aren't buttons (their text would include bubble text). Any on-screen text (text and content-desc) with delete / discard / exit / pay words (`DANGER`) -> the list is empty and it goes to the owner.
3. **Code tier**: a list entry whose whole text is "以后再说 / Not now / Maybe later / 跳过 / 关闭 / No thanks…" (`DISMISS`) -> tap it and wait for the chat page (at most 2 taps).
4. **Model tiers** (`heal`): code can't recognize it and the list isn't empty -> `LADDER` tier by tier, each a separate `run_agent(task, chain=(this tier,))`;
   given only non-bubble screen text and the numbered list (digit runs / emails masked by `mask`, then `scrub_for_cloud`), asking for `{"action": "tap"|"none", "index"}`;
   `check_choice` accepts only an ASCII index within the list (booleans / out of range / other actions -> no tap). **Re-read the screen before tapping**: tap only if it is still a popup (`guard` = `_popup_like`)
   and the screen fingerprint (`Popup.sig`: text + button labels and positions) is unchanged (the screen may change during tens of seconds of thinking); a re-read showing the chat page = the popup left by itself, send as usual; each tier starts by re-reading and passing `guard`, stopping if the chat page is back / it became a login page / generating. After tapping, `_settle` must read back the chat page (input box present) to count as healed,
   recorded as `popup_dismissed=<tier>:<button>`; otherwise next tier on the new screen; tapped buttons (incl. by the code tier) are removed from the list (at most one tap per tier).
   Local tiers don't consult (`consults=0`: the ladder itself escalates); the agy tier gets web (it refuses work without it).
5. **All fail**: the `muse.down` notification includes "屏上写着「title」,按钮:…" (screen says "title", buttons: …), each tier's result and a screenshot (only screens judged to be Meta AI popups; login page / picker / screens mixed with other apps keep xml only; `adb screencap` writes to `/data/local/tmp`
   -> pull -> delete on the phone; /sdcard would show up in the album's "Recent"). If the message with the image fails (image upload failure is a pre-send failure, text lost too) -> resend text only under a new id (`muse-downtext-`);
   unknown / exceptions may have been delivered, so no resend;
   snapshot xml + png go to `<state dir>/muse/popups/<request_id>.*` (0600, latest `SNAP_KEEP` kept) to add replay tests from real samples later.

`peek` (read-only, never taps buttons) doesn't self-heal: it follows chat, which usually already closed the popup.

## Existing options evaluated

- **Candidates**: (1) hard-coded button names (only known wording); (2) generic automation such as Appium (autoGrantPermissions only handles system permission dialogs,
  autoDismissAlerts is iOS-only) — can't handle in-app overlays and adds another service; (3) the existing runner model chain + a code whitelist.
- **Maintenance**: (3) reuses `gideon.agents.runner`, no new dependencies; wording changes need no code changes.
- **License**: in-repo code and Android platform-tools (Apache 2.0) only.
- **Security**: the model can only pick an index from the code-filtered list and code reads back after tapping; only non-chat screen text is sent, through `scrub_for_cloud`; screenshots go only to the owner via the system bot.
- Conclusion: build (1) + (3): known buttons tapped by code, unknown ones picked by the model; nothing existing handles in-app overlays.

## Source of truth and periodic checks

- What popups look like = uiautomator dumps on the phone at the time; unhealed scenes are saved to the state dir automatically for dev sessions to turn into tests.
- Replay sample `tests/fixtures/muse_voice_popup_1207.xml`: the original dump wasn't saved; reconstructed from the quoted title / button text and the node shapes of a real approval-sheet dump from the same app version.

## Deriving facts that change

Nothing derived: the screen is read fresh each time, and button coordinates are bounds centers.

## Agent fallback

The model is called only when the code tier can't recognize the popup (registered as `muse-popup` in `config/agent_uses.toml`); all four tiers unavailable / not healed -> notify the owner as before (with title + screenshot); the message isn't sent (failed).
Local Qwen fails while a cloud tier heals -> logged to the mistake notebook (`exit_gate_cloud_pass`).

## What may change / what to do on errors

- Meta AI introduces new popup wording -> the model tiers handle it; common decline words go into `DISMISS` to save a model call.
- New "enable"-type wording slips into the list -> add to `FORBIDDEN` with a parametrized test (block generously: a false block only means one more owner notification).
- Once the generic model-fallback entry point exists, `heal` calls it; this page keeps the criteria.
