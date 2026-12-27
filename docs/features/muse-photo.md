+++
id = "muse-photo"
title = "Sending images to Muse (muse.chat album)"
summary = "When muse.chat gets album=Gideon-<id>, it attaches the album's images in filename order via the Meta AI app's \"+ -> Photos -> system PhotoPicker\" and reads back N attachments; anything uncertain is not sent and attachments are removed."
expert = "gideon-muse"
paths = ["src/gideon/connectors/musephoto.py"]
design = ["docs/design/muse-photo.md"]
tests = ["tests/test_musechat.py"]
+++
- `album` accepts only `Gideon-<id>` (`ALBUM_RE`), <= 10 images; picker connected to a cloud album (`mCloudProvider` non-null / unreadable) -> not sent.
- Cells are identified by capture time: media store datetaken / date_modified, never the server's tz database; converted with the phone's `date -d @seconds`; same second or DST wall-clock repeats -> failed.
- The menu isn't in the dump, so the tap is blind: if the spot covers a tappable control, scroll the chat away first (start below the big avatar `CHAT_TOP`; swiping from the avatar does nothing); Muse awaiting "Allow" or still covered -> no tap; check again after opening "+".
- Each image reads back selected + "Add (N)"; the attachment strip scrolls horizontally, ⛔ on-screen "remove attachment" count isn't the total: drag slowly and accumulate to N (uncountable = don't send).
- Any wrong step -> cancel the picker / remove attachments (confirmed by read-back), failed. Bubble image count: for several, take N from 「图片，i/N」 ("image i/N").
- A leftover picker on launch -> tap "Cancel"; leftover attachments in the input box -> failed, not deleted. Counting images after sending and verify live in `musechat` (card `muse-chat`).
