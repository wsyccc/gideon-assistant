+++
id = "onboard"
title = "On-demand onboarding (catalog available/configured → next step)"
summary = "When say() candidate hits are available/configured in the catalog (not yet capabilities), code decides who acts (gideon-dev adds the capability / Bark tells the owner what is needed); ⛔ not left to an expert LLM."
expert = "gideon-dev"
paths = ["src/gideon/dev/onboard.py"]
design = ["docs/design/onboard.md"]
tests = ["tests/test_onboard.py"]
+++
- `plan(item)` is pure: looks only at the catalog row's slim fields (no extra `db.get()`); four statuses map to four actions
  (`connected`/`unsupported`/`needs_dev`/`needs_human`); only `needs_human` carries `bark_title`/`bark_body`.
- `KNOWN_STEPS` holds hand-written onboarding steps per HA domain (currently only `tesla_fleet`); otherwise generic text from `category` (HACS
  prefix `hacs.`) / `requires`.
- Only `request()` really calls `notify.owner_push` via `core.executor.Executor` (write capability with request_id and readback);
  dedup uses a local state file recording "which bark_body was last asked for this item_id", not request_id idempotency (a changed version
  must be re-pushable; an unchanged one only says "still waiting"). ⚠ Not the only safety boundary: the gate that really prevents a second push
  is in `notify.owner_push` itself (checks the receipt DB; deleting the local file can't bypass it), see card `connector-ha` /
  `docs/design/notify-dedup.md`.
- `narrate()` builds the Chinese sentence spoken to the family (user-facing) — the steps go into the reply text; ⛔ never just "pushed", since Bark has no
  readback that "a person saw it".
- Caller: see card `say` (`onboard_pool` in `gateway/say.py` selects non-`gideon_capability` candidates; this path runs only for exactly one;
  with several it asks which one, never guessing and really pushing Bark).
