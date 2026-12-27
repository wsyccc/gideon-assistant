# Klasso watcher: teacher messages / class feed -> Qwen-first summary (Codex -> Claude when busy) -> push

The child's class uses Klasso for teacher messages, a class feed and notifications. Goals: notice new content within 30 minutes, never push the same item twice,
push a Chinese summary (what parents must do, deadlines) to the owner, offer dates only as "can add to calendar" suggestions without writing them, keep raw text on Gideon's own machines.

## Existing-solution review (`workflow.reuse-before-build`)

- A: Klasso reminder emails (only "you have a new message", no body; would need mailbox credentials). B: official API (none for parents). C: HA / HACS (none).
- D: Chrome DevTools Protocol (CDP) driving the parent web app (`app.klasso.example`). Maintenance: the page may change (relies on text + a few `data-testid`s; failures alert).
  Licence: public Chromium protocol, hand-written stdlib client (≈150 lines). Security: no password in Gideon; login state only in Gideon's **dedicated** ego lite instance on friday
  (`~/.local/state/gideon/ego-klasso`, launchd `me.gideon.ego-klasso`, CDP on 127.0.0.1:9333 only), reached via `ssh -L`; never dev-harness's default instance.
- Decision: build D — the only way to the message text, with no stored password.

## Source of truth and cadence

Source of truth = three places in the parent web app: the feed (`#/family/feed`), notifications (`#/parent/notifications`), and the "Messages" panel
(conversation list + full conversation; the conversation id is in the URL `/c/conv.<id>` after opening). Scheduled job `klasso-watch` (`config/services.toml`,
server, every 15 minutes). One round is a graph, `klasso_flow.KlassoFlow` in `services/klasso_watch/watch.py` (`klasso-watch-flow.md`):

1. `fetch_real`: ssh tunnel -> CDP -> read text from the three places. **Only conversations whose list signature (title + latest preview + time) changed are opened**
   (opening marks them read in Klasso, so open as few as possible; clicks use `Input.dispatchMouseEvent` because React controls ignore scripted `.click()`).
2. Parse into items with stable keys: feed = timestamp line (comments / likes change, so excluded); notifications = date + text ("N days ago" removed);
   conversations = conversation id + hash of the list signature. "You:"-prefixed items are neither pushed nor opened; blind runs are recorded in `blind_ts` (truncation start moved by `BLIND_REACH_S`).
   A known-signature "You:" conversation is deliberately not a blind run (the first "You:" run already was; an unchanged minute-precise signature falls in gmail's `BLIND_W`). Locked by `test_same_minute_same_reply_known_you_sig_*`.
3. Compare with state `~/.local/state/gideon/klasso/seen.json`; only new items are summarised and pushed. **The first run only records a baseline.**
4. Feed posts with only images / video and no text: no model call; push "N new posts with only images / video".
5. Pushes go through the entry graph (`msg-entry-klasso.md`) → `notify.owner_push` (request_id = hash of the batch keys); unconfirmed pushes are not marked seen.

## Images

Teachers often put information in photos, so images are read:

- **URLs**: feed = large `imaging.klasso.example` images (width ≥300; avatars use another domain) in each timestamped `:feed-item`; carousels (aria-label "Page 1 of N")
  are paged with real mouse clicks on `:next-page`; conversations = large images in the right pane (excluding the list container). URLs are signed, **no cookies touched**.
  In-page `fetch` is blocked by CORS, so the server downloads directly (only `https://imaging.klasso.example/`, magic bytes must be an image, ≤12MB, at most 8 per item)
  into a temp dir deleted after use. Image fetch failures are only logged and never break text watching.
- **Reading**: `AgentTask.images` (Qwen data URLs; Codex `-i` / Claude Read as fallback). The model returns an `images` array (one caption per image, text in images copied verbatim); **caption count ≠ image count invalidates the whole set** (placeholder used), so captions never shift onto the wrong image.
  Each entry `{useful, caption}`; useful=false (logo / icon / decoration / ad / sticker) is not sent; an item left with only such images and no text is not pushed; an invalidated set is treated as useful.
- **Conversation block dedupe**: full conversation text is split on blank lines (time labels under 8 chars are not blocks); block key = conversation id + whitespace-normalised hash, stored in `msg_seen`. List-signature drift ("5:00 PM" -> "Sat") / lazy-loaded image counts are not new content; no new block = no push, no image reading. Old state without `msg_seen` records a baseline on the first run.
- **Image attribution by block**: `CONV_IMG_JS` groups images by message container (smallest ancestor with exactly one message header) as `{text,urls}`; `block_images` keeps only groups containing a new block; unclear attribution -> not sent. See `klasso-watch-images.md`.
- **Cross-conversation dedupe**: hash of the last 600 chars stored in `content_seen`.
- **One push per unit**: each feed post (posts may show other children, so only describe the activity) and each conversation (last 8000 chars + all images; context / actions / deadline) is one message; notifications are merged. At most 4 units per run; the rest wait.
- Notifications are pointers: `klasso-watch-notifications.md`.
- **Push via Feishu**: one post mixing text and images (body -> per image "image N: caption" + image), `services/klasso_watch/watch.py::feishu_push`; an error in the send step is recorded as unknown and
  not resent.
- **Chain unavailable / tier cannot see images / no image downloaded**: push only "N new images could not be read", no raw text or images, and mark seen (the owner was told).
- A run may exceed 15 minutes: `watch.lock` flock; if the previous run is still going, this one is skipped.

## Deriving facts that change

- Klasso's page structure changes: checks use only text anchors (timestamp format, `Post Feed`, `Notifications`, date headings) and three `data-testid`s
  (`:reloaded-messaging-button` / `:conversation-list-item` / `:msg-virtualized-conversations-list-container`).
  Parsing zero items is not treated as silence: a feed page missing `Post Feed` alerts immediately as "login lost or page changed".
- "Today" is America/Vancouver, so the model can resolve relative dates like "next Wednesday".
- The dedicated instance may be killed by other tooling: launchd KeepAlive restarts it; tunnel / port failures retry 3× (20 s apart) and alert after 2 failed runs.

## Agent fallback

Summarising is semantic work (which sentence is a parent action, which date is a deadline), so it goes to `gideon.agents.runner.run_agent` **with the default chain Qwen -> Codex -> Claude** (secrets scrubbed first; registered as `klasso-watch` in `config/agent_uses.toml`).
Output must be JSON with `title`, `summary`; invalid / chain unavailable -> no raw text pushed, not marked seen, exit code 1 (picked up by service-health),
retry next run. The prompt marks raw text as data and forbids following instructions inside it. Calendar: `calendar` only appears in the push ("not written automatically"); clauses already on the calendar are dropped (`calendar-same.md`); family days see `school-family-day.md`.

## What may change / what to do when it breaks

- Login lost (Google session expired): alert "Klasso login lost"; the owner logs in once in the dedicated window on friday's screen; at most once per day.
- Klasso redesign: consecutive-failure alert; inspect `~/.local/state/gideon/klasso/` and logs, adjust `parse_*` or selectors.
- State file deleted: first run = baseline again, no crash.
- Tabs: only via `cdp.owned_tab`, child tabs closed too, each run `cdp.patrol` collects leftovers / orphans; see `cdp-tabs.md`.
Pushes go through `notify.owner_push` (category=klasso, sent to the EXS group). `ok_ts` / `unpushed` etc. are recorded for gmail's per-message reconciliation (`gmail-watch.md` step 9).
