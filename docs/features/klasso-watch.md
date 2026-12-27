+++
id = "klasso-watch"
title = "Klasso watcher: teacher messages / class feed -> Qwen-first summary -> push"
summary = "Every 15 minutes the server reads Klasso in a dedicated ego on friday; new feed, notification and conversation content is deduped, summarized and pushed via Elsa. The calendar only gets family days."
expert = "gideon-calendar"
paths = ["services/klasso_watch/**"]
design = ["docs/design/klasso-watch.md", "docs/design/klasso-watch-api.md", "docs/design/klasso-watch-notifications.md", "docs/design/klasso-watch-jitter.md", "docs/design/msg-entry-klasso.md", "docs/design/klasso-watch-flow.md", "docs/design/klasso-watch-video.md"]
tests = ["services/klasso_watch/test_watch.py", "services/klasso_watch/test_api.py", "services/klasso_watch/test_entry.py"]
+++
- `cdp.py` (stdlib): navigate / read text / click / read-only response interception; ⛔ no cookies; only the dedicated instance, never dev-harness's.
- Summaries via `run_agent` default chain; chain unavailable = no raw text, not marked seen, retry.
- Images downloaded to a temp dir -> `AgentTask.images`; caption count ≠ image count voids the set; unreadable -> "N new images could not be read".
- The body is composed by the entry graph; videos go as separate media messages. Dev sessions dry-run by default.
- Dedupe keys ignore comments / likes / "N days ago"; first run = baseline; state `seen.json`.
- Login / fetch / API failures alert after 2 consecutive runs, once a day (`klasso.ops`).
- Useless images (logos, icons, ads) dropped; cross-conversation repeats pushed once (`content_seen`).
- Conversations dedupe by content block (`msg_seen`); images only for entirely new messages (`klasso-watch-images.md`).
- Tabs only via `cdp.owned_tab`. Site API + image fingerprint ledger; feed via API, multi-page posts via item_v2.
- Notifications are pointers: only additions pushed; comments carry original text and photos.
