# Lark reply format guide

> Observed on Lark international: `**bold**` and `- lists` in Elsa's replies do not render in plain text. This page is the single description of "which content uses which format"; selection rules live in `src/gideon/lark_render.py`, and a condensed version is injected into the model prompt by code every time (⛔ not relying on the model reading this page).

## Data flow

The model writes only **Markdown** (plus an optional "细节:" (details) line) → `lark_render.parse` parses it into structural blocks (plain text / bullets / quotes / code / tables / collapsible details) → `classify` picks a format by structure → `check` validates the output → send; on API rejection switch format along the degrade chain. ⛔ The model never writes Lark JSON. All four outputs (thread reply `reply_text`, DM / group `send_text`, notify pushes) go through `Feishu._rendered`, the same rendering layer.

## Format selection (measured)

| Content | Format | Measured |
| --- | --- | --- |
| Short chat, no structure | `text`, code strips `**` and similar | `**bold**` in text does not render (shows literally); `[微笑] [OK]` ("smile", "OK") become emoji, `:SMILE:` does not |
| Bold / lists / links / quotes / code blocks | `post`, whole body in one `md` tag | post+md works: headings, lists, indentation, quotes, tables, code blocks, emotion emoji |
| Tables, ≥2 headings, "细节:", very long (>900 chars), first line `# Title` (Q&A replies) | `interactive` card JSON 2.0 | all work: colored header, `:DONE:` emoji, `<font color>`, `<text_tag>`, markdown tables, table component, collapsible_panel, button |
| Slow replies shown while writing | streaming card (CardKit, `streaming_mode`, PUT elements content, ≤10/s) | per official docs, not wired yet, separate work |

Card title = the first-line heading (a level-1 `# Title` is removed from the body) or a summary cut from the first sentence, ⛔ never a hardcoded "Elsa / Gideon"; "细节:" and category-card evidence panels are expanded when they fit (≤ `lark_cards.FOLD_CHARS`) and collapsed only when too long (avoid forcing an extra tap).

Card limits: ≤30KB, client V7.20+, table component only at the root, page_size 1–10 per table. text/post ≤150KB.

## Degrade chain (no content lost)

`interactive → post → text`. Only an explicit API rejection (code≠0, not sent) triggers a resend in another format; a network error means the outcome is unknown, ⛔ no resend (same as `safety.write-needs-readback`). Each format uses a different uuid to avoid Lark's 1-hour dedup swallowing it. Formats failing `check` (text keeping `**` / `#` / table rules, cards over 30KB) are removed from the chain.

Over-long content (does not fit in one message) ⛔ is never truncated: the first message carries the head, the rest follow in order in its thread, see `lark-long.md`.

## Category cards

Pushes (notify) use a fixed layout per category, code in `src/gideon/lark_cards.py`: Klasso / EXS (color bar per channel / class, highlights, red deadline tag, images) · Gmail (from, highlights, what you need to do, expanded draft if any) · dispatch (ticket id + plain title + result tag) · network audit / vulnerabilities (severity tag + evidence panel, expanded when it fits) · Wi-Fi / check-in (brief; success green / readback mismatch orange / failure red) · generic card for the rest. Today's agenda = schedule table, backlog list = table grouped by status. Rejected cards fall back to text automatically. Highlights / to-dos are split on newlines and semicolons; semicolons (query strings) and ASCII parentheses inside URLs belong to the URL and are not split (`_bullets`); `gmail.private` (links personal to Alex) uses the Gmail layout too.

## Dispatch summary card

- A "Gideon 派活:…" ("Gideon dispatch:") summary whose title has no gb id is split into one row per `bl-x「title」result` (plain title + grey ticket id + done green / stuck red / needs-review orange; the header takes the worst result), with plain results + evidence in a collapsible; `clean_housekeeping` strips review-debt / gate-gap wording.
- Summary-row tags come from structured status: an evidence line starting with verified = done (with "实测: n/a / 未验证" ("tested: n/a / unverified") = needs review), blocked/unverified/refused = stuck, deferred = needs review; the body is display-only and never used for the decision; refused details state "没派出去:<blocked by whom>" ("not dispatched").

## Emoji

Unicode emoji work everywhere (🤒💧🛌🎹📅✅⚠️🔴). ⛔ Do not write `:SMILE:` (only card markdown understands `:KEY:`, plain text does not). Reactions use `emoji_type` (OnIt, THUMBSUP, DONE etc.; see `bot.py`, which reacts OnIt on receipt).

## Tone

- **Elsa**: a member of the family — warm, playful, caring; addresses Alex / Sam and remembers Mia; 1–3 emoji per message; ⛔ not saccharine, no emoji piles; security alerts and health emergencies tone it down (the card header turns red automatically).
- **Gideon system bot**: keeps the three-section plain format "conclusion / what happened / what you need to do" (the `plain.py` gate is unchanged); may use ✅⚠️🔴, no cuteness.
- Card header colors: urgent red, warning orange, Elsa turquoise, system blue (`tone_for`).

## Existing options

- Candidates: official Lark card JSON 2.0 / post md / CardKit (official docs); third-party markdown→lark converters.
- Maintenance: official docs are kept current; third-party libraries are niche and mostly support only the old Feishu cards. License: no extra license for official APIs; third-party unclear.
- Security: only assembles message bodies for an existing app; no new permissions, no new outbound traffic.
- Decision: write it ourselves — there is no official converter, and it must tie into the degrade chain, validation and persona; about 200 lines.

## Source of truth and periodic checks

Source of truth = this page + `lark_render.py` (selection rules) + the measured test messages A/B/C/D. Retest when Lark docs change (table support in md tags, card schema).

## Deriving changing facts

Thresholds (`LONG_CHARS`, 30KB) are code constants; if client version requirements change, update only this page and the constants. Never rely on the model remembering.

## Agent fallback

Rendering is pure code, no model calls. The model only writes Markdown per the prompt; however messy it is, `strip_md` + the degrade chain guarantee no unrendered markup appears.

## What may change / failure handling

Streaming cards and buttons (need a callback service) are separate work. Rejected cards automatically degrade to post / text and are still delivered; the worst case of a rendering bug is plain-looking output, never lost content.
