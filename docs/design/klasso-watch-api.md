# Klasso watcher: read the site's own data API + image fingerprint ledger

Existing-solution review: still an extension of option D (no official API, no HA integration; see `klasso-watch.md`). Pillow (HPND licence, free) for perceptual hashes, pypdf (already in use) for PDFs; no home-made image / PDF decoding.

Message boundaries are no longer guessed from page structure. `fetch_real` enables the CDP `Network` domain (**read-only**: `Network.enable` / `getResponseBody`, ⛔ never sends or modifies requests),
intercepts the page's own `reloaded-api.klasso.example/ss2_gql` `conversation` responses (the auto-opened conversation's response arrives before any click, so events accumulate and are not cleared),
and `klasso_api.py` pure functions parse them into `{id, sender, when, text, attachments}` (observed shape in `knowledge/gideon-calendar/klasso-gql-message-ids.md`).

- **Identity = message id** (`api:<id>` in `msg_seen`): late-loaded body / edits / page drift never re-push; attachments come only from that message's own fields (`item.compositeImageUrl`, `item.attachment.url`).
- **Image fingerprint ledger** (images from every path, including the fallback scrape): after download compute byte sha + 16x16 dHash (Pillow; Hamming ≤6 = same image); anything in `img_seen` is not sent.
  Signed URLs change, so a separate asset-id (URL path) ledger `img_assets` prevents re-downloading pushed assets. Old messages silently marked seen also record their asset ids.
- **First time a conversation is read via the API**: messages from the last 3 days with unpushed attachments are pushed as "catch-up" (title `when` says "catch-up of missed attachments"); older ones are silently marked seen; if all catch-up images are already in the ledger -> nothing is pushed.
- **PDF attachments**: downloaded, text extracted with pypdf (≤`PDF_PROMPT_CHARS` chars) into the summary prompt and the school content cache; overflow is cut and ends with `PDF_CUT_MARK` (tells the reader the rest is in Klasso); such a message is recorded in `unpushed`, so gmail does not count it against Klasso notification emails. Images are captioned as usual; only assets / imaging.klasso.example domains.
- **API parse failure** (not intercepted / shape changed): that conversation falls back to the web scrape (still through the fingerprint ledger); after 2 consecutive runs `klasso.ops` alerts the owner once, reset when the API recovers. Waiting / empty shells / merged alerts: `klasso-watch-jitter.md`.
- Parsers `parse_feed_json` / `parse_notifications_json` / `parse_conversation_list` / `parse_site_bodies` (used by school_search): every version of every response is collected (body -> `msg:`, preview only -> `convprev:`); same-key bodies merge losslessly ("..." is not content). A preview with no matching full text -> report missing "latest conversation full text"; full-text markdown is rendered first (`_md_text`, see `klasso-watch-jitter.md`). `shadowed` hides only same-run previews fully contained in a full-text body with no unique matched terms. `parse_conversation` marks messages `preview_only` when it falls back to contentPreview without content (pure attachments excepted); ⛔ `parse_captured` is unchanged (watch keeps the first-arriving copy of a message).
- Not done: notifications are still scraped from the web page; the API only yields the first 20 messages of a conversation.

## Feed via the site API

- Checked: ss2_gql has **no** feed query (the feed page only sends `messagingCounts`); the feed uses REST `api/person/parent/feed` (items have no body field; the teacher's description = the first comment).
- **Multi-page posts**: the feed list only includes page 1 (`num_pages=4` but `pages` has 1 entry); navigate directly to `https://app.klasso.example/#/item/<item_id>` and the page sends `GET api/item_v2?item_id=…`, whose `response.item.pages` has all pages.
  Clicking the carousel "next page" does nothing in a background tab (Page 1 of 4 stays 1, so a two-page post was pushed with 0 images), so ⛔ no more clicking.
- `fetch_feed_api` (watch.py): read-only interception of the feed -> `feed_from_bodies` (two responses merged by key); posts within `FEED_DETAIL_DAYS` with `pages_total` greater than images held open at most `FEED_DETAIL_MAX` details per run.
  Detail not read -> keep page 1 and add `pages_missing` to the push ("N more pages could not be read"). ⛔ No innerText, no clicks.
- key = `item:<site id>` (same as school_search). **Key scheme switch** (web `feed:<time>#n` <-> API `item:<id>`; state `feed_path` / `feed_switch`): posts created before the switch are matched by timestamp against posts in `seen` under the other scheme (within one minute by count; extras are pushed); posts older than `CATCHUP_DAYS` before the switch are only recorded; posts after the switch are never time-matched.
  Times compare exactly (API `created` to the second, web text to the minute), ⛔ no margin; web posts in the switch minute are ambiguous and not matched (prefer re-pushing). The missing-pages note appears in every push form; over `MAX_IMAGES` adds "N more images not sent".
  If `feed_from_bodies` only parses the limit=1 preload (full limit=8 page missing) = API not read -> web fallback + alert, ⛔ never treat 1 item as the whole list.
  Posts recorded at the switch (`feed_migrated`, no expiry, capped by `FEED_SNAP_CAP`) get a fresh snapshot (old web snapshots do not match the API scheme). Not-yet-notified comments on them may be notified any day, so prefer over-pushing: comment / titled notifications pointing at one push the whole post labelled "full post (cannot tell what is new)"; untitled "updated" notifications while recorded posts are listed push the original with a note "read method changed, cannot tell which item" (⛔ not claimed by a new post this run; `MIGRATE_GRACE` = 1 hour).
  Web-scheme comments sit before the Like / Comment buttons as "commenter comment" lines (fixture `fixtures/feed_1105.json`) and are part of the body.
  API-key timestamps are stored in `feed_when`, so a web fallback still matches without re-pushing.
- Feed API unreadable (fetch gives `feed_api=None`) -> fall back to the web page (with carousel clicks, usually only image 1), alert the owner once via `klasso.ops` (`feed_api_alerted`), reset on recovery.
- `asset_id`: assets.klasso.example feed images append the signature after the path (`…jpg:::<expiry>:::<signature>`); identity drops everything after `:::`. The old web scheme's asset id for the same image is the inner S3 key of the imaging URL (another namespace), so after the switch the same image is recognised by the fingerprint ledger; "not downloaded" in pushes counts only real download failures, not images already pushed per fingerprint.

Switch baseline: `old_path_seen` / `sent_key` hits are recorded only, not pushed.

- Old-scheme fallback: the sender|clock-time ident in `old_path_seen` applies only to messages before the API went live; afterwards only api id / sent_key / dated identity (`klasso-watch-jitter.md`) are accepted, avoiding collisions with old messages at the same clock time.

## Asset ids and the footer Like button

- `asset_id` (identity of imaging links): see `klasso-watch-images.md` "Asset id".
- `parse_feed`: the footer buttons `Like` and `Comment` both end the body, so a photo-only post has an empty body and is no longer turned into "like" by the model.
- Family content pushes (Elsa bot category) pass `plainout.problem(family=True)`: conclusions like "not a problem / not a fault / all normal" are blocked and rewritten.

Recognising family members in photos (`run(faces=)`; the guess is appended to the caption of the image with the recognised member and the push carries evidence `face:<rid>`): see `docs/design/face-id.md`.

The whole conversation is handed to convo-cal each run (`run(convo_spool=)`; unchanged = not rewritten, failures retried next run): `docs/design/convo-cal.md`.
