# Klasso teacher videos

The watcher is started on server by cron by file path and adds the repo root to the module path at start. Video and text share
the [Klasso round graph](klasso-watch-flow.md) and round lock. Messages take video from GraphQL
`item.videoUrl`; updates take `videoUrl` / `video_url` from the works and page objects of the feed and the paged `item_v2`.
It reuses the existing Klasso HTTPS asset domain and stable asset id; query params and path signatures aren't recorded. The first-round baseline records asset ids only.
One video may appear in a message, an update and a work-update notification; a verified asset is pushed at most once across sources. A standalone video pushes only media or cover;
with text or other images, the original summary chain continues. Gmail notification summaries don't count against video attachments.

## Video branch

- Download the original (at most 256 MiB) to a temp dir; HTTPS redirects must stay in the asset domain. Keep it on the Synology as
  `gideon/school-videos/<SHA-256 of asset id>/original`, temp file renamed after writing, read back by SHA-256.
  Like original images, archiving is best-effort; failures are logged.
- Read real duration from the MP4 container and confirm a video track. Upload directly when at most 30 MB (30,000,000 bytes) with a positive duration that fits
  int32 milliseconds. Over the limit or a failed MP4 check → try compressing to H.264/AAC MP4 with the ffmpeg already on PATH,
  re-check size and duration. Compression only reads local MOV/MP4 containers; the service installs no ffmpeg.
- Prefer Klasso's own cover; without one ffmpeg may grab a frame. Download / compression failure or an explicit media rejection sends a text-and-image
  「视频太大,去 Klasso 看」 (video too large, see it in Klasso); with no cover, text only. Media upload uses `file_type=mp4`, then `msg_type=media`.
  [Feishu file upload](https://open.feishu.cn/document/server-docs/im-v1/file/create) · [message content structure](https://open.feishu.cn/document/server-docs/im-v1/message-content-description/create_json)

## Source of truth and periodic review

Category and bot follow `klasso` in `config/notify.toml`, currently Elsa posting to the dedicated EXS family group. The video branch sends no group messages in dev sessions.
Test DMs must point to Alex's Elsa DM explicitly, without changing the category.

Redacted captures are taken from the browser's existing API responses: one each of the first message, update list and update detail with video, saved to
`~/.local/state/gideon/klasso/video-samples/{message,feed,detail}.json`. Keep only minimal structure and URL shape,
removing signatures, original paths, text, names and real IDs. Once real samples become fixtures, replay the parsers. Without real files, use synthetic structure.

## How changing facts are derived

Actual format, size and duration are read per file; upload limits come from the Feishu API docs. Asset signatures are whatever this round's web API returns;
a transfer failure keeps only the failure type and asset hash; receipts hold no signed address.

## Agent fallback

The video branch is deterministic code. Attachments aren't given to a model; summarising the text uses the watcher's runner as before.

## Future changes / failure handling

The asset id fixes `request_id` and the Feishu UUID. Write `video-receipts/<hash>.json` first, send, persist the message id on receipt, then read back.
Read-back checks group, message type and asset key. On ambiguity only query the original message id; if the response is lost the message can be found in the group by the unique asset key.
No new request, and no cover resend on an unknown outcome. Once confirmed, write `video_seen`; later replays are covered by the permanent receipt.

## Existing-solution review

- Candidates: the official Feishu MP4 API, video embedded in a card, and an external link.
- Maintenance: the in-repo Feishu SDK and Klasso graph; compression uses the host's ffmpeg.
- License: the SDK's MIT and the host ffmpeg's LGPL/GPL; no binaries distributed.
- Security boundary: the existing asset domain and this machine; originals stay on the existing Synology; signatures don't reach Feishu.

Conclusion: use the official Feishu MP4 upload and media message, reusing the existing connector auth, routing and read-back.
