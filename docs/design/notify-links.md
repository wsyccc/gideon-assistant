# Actionable links directly in notifications

## Problem
A gmail-watch push about a school event only said "click SIGN-UP in the email", forcing a trip back to the mailbox. Requirement: when a notification has links, include them so they can be tapped right in Elsa.
Root cause: the message (school platform `noreply@schoolportal.example`) was multipart/alternative with no URLs in the plain-text part;
`imapfetch._pick_text` chose plain text → every `<a href>` was lost; the HTML URLs were awstrack.me tracking redirects
(`…awstrack.me/L0/https:%2F%2Fwww.signupgenius.com%2Fgo%2F…/1/<id>/<sig>`), and the old `html_to_text` also truncated hrefs at 200 chars.

## Approach
Shared library `src/gideon/actionlinks.py` (all decisions in code):
- `collect(html, plain)`: extract `<a href>` (anchor text, whether it only wraps an image) + bare URLs in plain text; `unwrap` resolves tracking redirects (path style `/L<n>/<urlencoded>`;
  query style such as Google `/url?q=`, Outlook safelinks, `l.facebook.com`, only on redirect hosts / paths — an ordinary page's `?redirect=` is left alone);
  not sent: mailto / tel / non-http, unsubscribe / preferences / view-in-browser / privacy terms (by text or URL; unsubscribe links are often tracking-wrapped, so text is the only signal), logo links wrapping a single image,
  social-media footers; deduped by real URL. `action` = anchor text that looks like something to do (sign up / register / pay / form / view details, English or Chinese …).
- `is_private`: links carrying personal credentials (params token / sig / session / code / email etc., or an email address in the URL; payment-type paths with long random strings).
- `attach(summary, links, allow_private)`: model-provided URLs are unwrapped and accepted only if present in the original (invented / mangled ones are dropped); a to-do item that refers to clicking a link
  (tap / link / sign up / pay / form …, in Chinese) without a URL gets the real URL filled in by anchor-text match, with "邮件里的" ("in the email") removed; other action links go into a "链接" (links) section
  (one "· text: URL" per line, at most 3, no duplicates of to-do links).

gmail-watch integration (`services/gmail_watch/`): `parse_body` also returns `actions`; URLs inlined by `html_to_text` are unwrapped first, ⛔ never truncated;
the prompt lists "links in the email" (at most 12) for the model to copy; `handle_one` calls `attach` once recipients are decided.
Whether sent to the group or only to Alex: `attach(allow_private=False)` erases personal links from **every field** of the summary (including ones the model restated in summary / highlights / calendar notes,
replaced with "(个人链接,只发 Alex)" (personal link, Alex only)), and returns all personal action links from the original plus those the model / to-dos referenced; the group message says "另有 N 个带个人凭据的链接不进群,只私信 Alex" (N more credentialed links are DM'd to Alex only);
then a separate DM: recipient `alex.pl` → category `gmail.private` (`feishu_to=dm`; ⛔ not `gmail`, which is a group category), to=alex,
request_id `<rid>:pl[n]:alex.pl`. Delivered / unknown is recorded as `alex.pl`; a definite failure records `alex.pl!` and the next round resends with a new suffix (`:pl1`, `:pl2`) —
the executor only replays the failed receipt for the same id; give up after `PRIV_TRIES` (3) failures, ⛔ so the message is not left forever unfinished. The Klasso fallback push does the same.
Mail addressed only to Alex also goes via DM (e.g. payment slips go to him personally, not the group): the summary must pass the plain-language gate's model rewrite (which may degrade to cloud), and the `gmail` category with a group would go to the group, so the DM body is a compliant three-section text that the gate passes verbatim; if the executor rejects the same id (receipt written but delivery not recorded before an interruption, and the rerun text changed), it also resends with a new id.
Credential URLs ⛔ never go to the model chain (local may degrade to cloud): prompts give only anchor text for personal links, never the URL; bare URLs in the body are replaced by `mask_private` with "(个人链接)" (personal link),
and likewise when `html_to_text` inlines hrefs; URLs are filled in by code from anchor text. Anchor text is passed through `clean_text` before entering cards, removing URLs and Markdown markup (⛔ smuggling in other clickable links).
`unwrap` decodes query params only on redirect hosts (⛔ never based on a `/r` or `/out` path alone); malformed URLs are returned unchanged without raising; comparison lowercases only scheme + host; two equally scored candidates are not guessed.

The push exit's plain-language gate (`plainout`) used to treat URLs as technical paths, so whole-message rewrites / fallbacks moved or deleted links — now URLs are not technical identifiers, rewrites ⛔ may not alter URLs,
and lost ones are appended at the end (`plain-reply.md`). The DM body is written directly as compliant three sections (`private_text`; if the title / anchor text cannot be cleaned, use a fixed title and keep only the URL),
and the gate passes it verbatim, ⛔ no model rewrite. `attach` runs before calendar decisions (⛔ personal links in calendar notes would land in the shared family calendar); tracking URLs that themselves carry signatures count as personal;
bare plain-text URLs use the preceding text on the same line as anchor text; ASCII parentheses inside a URL belong to it; `/L<n>/` is matched only at the path start; no space is inserted before embedded return URLs.

## Out of scope
Klasso (`services/klasso_watch`) and exs-watch (`services/exs_watch`) belong to gideon-calendar and adopt the same library separately.

## Existing options
- Option 1: urlextract / linkify-it-py (extract URLs from text). Active community; MIT; local-only, but they only extract addresses, know nothing about anchor text / unsubscribe / tracking redirects, and add a dependency.
- Option 2: actually request tracking URLs to get the 302 target (requests following redirects). Standard practice; Apache-2.0; security: one outbound request per link = "clicking"
  the tracking link on Alex's behalf (the sender logs a click; unsubscribe links may even take effect), ⛔ unacceptable.
- Option 3: a thin parser on stdlib html.parser + urllib.parse. Ships with Python 3.15; PSF; no network, no clicking, parses the original only.
Decision: write it ourselves (stdlib html.parser + urllib.parse): no new dependency, no network (⛔ clicking tracking links for Alex), and awstrack's `L0/<urlencoded>` can be decoded from the original.

## Source of truth and periodic checks
- Source of truth: the original mail (HTML + plain text); links are not persisted, extracted per message. Periodically check gmail-watch's watch.log / push cards; when a new tracking-redirect form shows up (a tracking URL was sent), add it to `unwrap`.

## Deriving changing facts
- "Actionable" and "personal" are decided by code from anchor text / URL (`ACTION_WORDS` / `is_private`), not the model; the model only words the to-dos, and URLs always come from code extraction.

## Agent fallback
- Model omits / mangles a URL: code fills it from anchor text; a model-chosen URL absent from the original → dropped; model unavailable → gmail-watch's existing fallback (no push, retry next round).

## What may change / failure handling
- New tracking services (server-side redirects such as Mailchimp `list-manage.com/track/click` that cannot be decoded from the original) → send the tracking URL itself (still clickable), no outbound resolution.
- Personal link misdetected → one fewer link in the group, still in Alex's DM; missed → it goes to the group: extend `_PRIVATE_KEYS` / `_PAY_PATH` and add tests (`tests/test_actionlinks.py`).
