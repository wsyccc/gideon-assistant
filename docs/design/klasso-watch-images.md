# Klasso conversation image attribution

- **Per message, not per container**: "send the whole group if the container has any new block" attached old images to containers mixing old and new messages. Now images are sent only when every content block of a message is new. Mixed old/new (including edited old messages), image-only bubbles, or no header / unknown owner -> not sent (better to miss than mis-attribute). Message headers recognised: "|time at h:mm" and bare "|h:mm AM(edited)". Verified on real DOM: feed-page images are also on the page but have no message-header ancestor -> unattributed, not sent. Replay fixture `services/klasso_watch/fixtures/conv_k2_2026-10-29.json`. The summary prompt receives only the new blocks' text and their images.

Regression classes this guards against: list-signature drift / header drift / whole-conversation old images / mixed containers. Invariant tests live in `services/klasso_watch/test_watch.py` (replay fixture).

## Image transcription into the cache

For each new image set the watcher also transcribes the images with the runner's vision model (tables keep rows and columns); the text is written as `image_text` into the school_cache entry's `image_caption`, so Elsa can search it. Originals are stored on the NAS. A failed transcription never blocks the push. Backfilling old announcements is separate work.

Implementation: `services/klasso_watch/imgtext.py` (`transcribe` via the runner's vision model; `archive` writes over ssh to `GIDEON_SCHOOL_IMG_ROOT`, default `gideon/school-images/<key hash>/` under the ai_agent home on the NAS).

## Asset id (moved here from `klasso-watch-api.md`)

- `asset_id`: imaging.klasso.example links always have path `/`; identity is the host+path of the S3 URL in the `url=` parameter (with `:::signature` stripped). A bare host is never an identity (an earlier version gave every feed image the same id `imaging.klasso.example/`, so all of them were treated as already pushed -> 0 images).
