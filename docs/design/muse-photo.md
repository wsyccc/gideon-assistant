# muse.chat with images: attaching album images to Muse via the system photo picker

> Owning expert gideon-muse; code `src/gideon/connectors/musephoto.py` (picker / attaching) + `musechat.py` (call site, counting images after sending, verify);
> feature card `docs/features/muse-photo.md`. `muse.chat` itself: `muse-chat.md`.

## Why

Muse is a cloud agent and **can't see the phone album**: a publish instruction referring to "the images in album Gideon-idle-…" got "CANNOT: I can't
reach the photo in the phone gallery album … Please attach the photo in chat". Images must be sent as chat attachments.
`muse.chat` takes `album=Gideon-<id>` (only this shape, so the owner's private albums are unreachable) and an optional `photos=N`, attaching images before typing.

## Flow

1. If launching the app lands on a system photo picker left over from last time (it lives in the app's task stack; tapping chat coordinates would
   hit photo cells) -> tap "Cancel", at most twice. Unsent attachments already above the input box -> failed (never deleted for anyone, never sent along); plain text messages are blocked likewise.
2. `album_plan`: if the picker includes a cloud album (`mCloudProvider` in `dumpsys activity provider com.android.providers.media.module` is not
   null, or unreadable) -> don't send. `ls` the album (filename order, <= 10 images, must equal `photos` if given) + `content query` the media store: each must be indexed; cell time
   = `datetaken` (ms, else `date_modified` s), converted to local time by **the phone's own** `date -d @seconds`. Same second as any other image, or 30 / 60 minutes
   apart with the same wall-clock time on the phone (DST fall-back) -> failed.
3. Re-read the chat page (the media query takes seconds). If the "照片" (Photos) menu item's spot covers a tappable control (quick replies at the end of a
   Muse message, the previous image sent) -> scroll the chat back to move it out of the way (scroll only, never tap, at most `UNCOVER_TRIES` times; not
   while Muse awaits "Allow" or is generating); still covered, or "Allow" pending -> no blind tap, failed. Tap "add attachment", re-check
   the chat page underneath for the same two conditions (if wrong, tap "+" again to close the menu), then tap "照片" at the offset `MENU_PHOTOS_DX/DY` from the button's top-left — **the menu isn't in the dump**.
   Read back that the system PhotoPicker really opened.
4. On the "Photos" tab cell content-desc = "拍摄于 2026年12月4日 上午10:58:37的照片" (English "Photo taken on …" also recognized; no seconds = not recognized), sorted new -> old:
   find and tap images in filename order, reading back after each "that cell selected and 'Add (N)' = number selected"; several cells with the same label on screen -> no tap; newer than everything on screen -> scroll back, older -> scroll down,
   in between but missing = not in the picker; cells covered by the bottom bar are scrolled into view first. Scrolling back uses a slow drag of about one row (the picker is a
   bottom sheet; a large fling past the top drags the whole sheet away). Any wrong step -> tap "Cancel", failed.
5. Tap "Add" -> input box rendered and **exactly N attachments counted** above it (next section); mismatch or can't count -> remove them one by one, failed. Then typing and read-back as in `muse-chat.md`; a read-back mismatch also removes attachments.
   Removal must read back that they're gone from the chat page; unreadable never counts as cleared, and the message honestly says "may still be there" (the next message is blocked by the leftover-attachment gate).
6. Sent confirmation additionally requires cleared attachments; read the image count of **the newly appeared** same-text bubble (`photos_seen`, max while waiting for the reply): for one image it is the number of "图片" (image) description nodes; several form a 2×2 grid where the description "图片，i/N" gives N (beyond 4, the 4th cell shows "+K" and reads "另外K张图片" (K more images), so there is not one node per image). If the reply pushed it off screen:
   scroll to the bottom, search upward for the first same-text bubble (newest); count it if its text is >= `IMAGE_MARGIN` from the top, else scroll back one small step once more. `verify` requires
   `photos_sent == photos_seen == N`, otherwise the executor records unknown (never resent). The archived gideon row's meta carries album / photos.

Order: tapped by filename; the order the app sends them can't be read from the UI (bubbles show only "图片"). Known: right after sending images the keyboard is still up and `truncated` occasionally reports true falsely.

## Counting attachments: the strip scrolls horizontally

Only 3 fit fully on screen; from the 4th they are off screen and not in the dump. Cells look identical, so the end of 4 and of 10 look the same: the first and last screens can't give the count.
Fewer than 3 visible = all on screen; otherwise drag slowly on the thumbnails (5/6 of the cell pitch over 1.5 s: no inertia, actual movement under one cell), accumulating the displacement from how far
the fully visible "remove attachment" buttons moved (half-scrolled boxes are cropped narrow and not used). When it no longer moves, count = (rightmost cell + total displacement − first cell at start) / pitch + 1.
The end is only accepted after two drags in a row that don't move (one may be a gesture that didn't register); movement larger than the finger's, or positions not aligning with the pitch -> can't count = don't send. A strip that doesn't fit (more thumbnails than fully visible buttons) and never moves also can't be counted. The start is taken to be the leftmost (observed right after attaching;
if not, the count only comes out smaller). Before tapping send, count fully again (fling back to the left end, then slow-drag from the start); if not N, clear text and images. Before sending pure text there must be no attachment above the input box.
A phone error while dragging (send not yet tapped) -> clear text and images, failed.
Timing (long real chat, 6–7 s per dump): about 90 s for 4 attached images, about 4 minutes for 10.

## Existing options evaluated

- **Candidates**: (1) let Muse read the album itself (cloud agent, can't; CANNOT observed); (2) a share Intent (`am start -a SEND_MULTIPLE` with
  content URIs to Meta AI) — opens a new conversation, not necessarily the Muse chat, URI grants uncertain; (3) a third-party useapi.net Muse upload endpoint (unofficial, hands over the account, paid);
  (4) the app's own "add attachment -> Photos" + the Android system PhotoPicker, driven by adb + uiautomator.
- **Maintenance**: (4) depends on the app's content-desc and the picker's resource-ids; anything unrecognized fails (not sent), never a silent wrong send.
- **License**: only Android platform-tools (adb, Apache 2.0) and in-repo code; no new dependencies.
- **Security**: only Gideon-pushed Gideon-<id> albums; same-second ambiguity or a connected cloud album -> nothing sent; no third-party network calls; Muse's "Allow" never tapped.
- Conclusion: build a picker layer on the existing `muse.chat` adb driver; nothing existing drives Meta AI app attachments.

## Source of truth and periodic checks

UI source of truth = uiautomator dumps on the phone (the content-desc / resource-ids above are from Meta AI 19.0.0.18.147 + Android 15);
after app / system updates, first test attaching only (no send). Conversation text = `gideon.muse_turn`.

## Deriving facts that change

Cell times never assume a time zone: each conversion goes through the phone's `date`; the menu offset lives only in the constants `MENU_PHOTOS_DX/DY`, and the flow continues only after reading back that the picker opened.

## Agent fallback

No model: identifying cells, checking selection counts and counting images in bubbles are all code. Off-topic Muse replies after receiving images are archived as-is and returned to the caller.

## What may change / what to do on errors

- The app changes the "add attachment / remove attachment / 图片" content-desc or menu position -> picker doesn't open / attachments not read back -> failed; a dev session dumps once and updates constants.
- Picker connected to a cloud album -> never send; distinguishing cloud entries would be separate work.
- Image count not read back after sending -> unknown; check the bubble in the app, never resend.

## Real-device check

Server -> phone: one listing image attached and sent, receipt succeeded, verify `photos_sent=1 / photos_seen=1`,
Muse replied "RECEIVED 1 PHOTO". An earlier dev attempt omitted params, raised after tapping send -> unknown, not resent, archived manually after a screen check. Attach-only retest passed after review.
Publishing uses this step (send photos first, read back N, then "use the N images I just sent") in `idle/publish.py`, owned by gideon-dev.

A later real-device run attached 4 and 10 album images (counted 4 and 10, removal read back); before this counting, 4 images were refused (only 3 read). A real 10-image send got "RECEIVED 10" but the bubble count, then read the old way, was 0 -> unknown, not resent; the grid layout above was then handled.
