# Links in Klasso pushes are extracted from the original text by code (`links` node)

> Parent page `klasso-watch-flow.md` (graph and node table); code `services/klasso_watch/klasso_links.py` (pure functions) + `klasso_flow.KlassoFlow.links` (node);
> regression lock `services/klasso_watch/test_links.py`.

## Why

A teacher sent a video link and the push carried a model-summary copy with one letter wrong (V→W), so it would not open.
Root cause: links only travelled through the model summary, and the downstream plain-language gate only checks "no links beyond the original", where the original was the model's text, so a wrong one passed.

## Approach

A separate code node after `compose` / `generic` and before `push`, ⛔ not through a model:

- Original = each item's `text` in this unit (conversation message markdown / feed / notification), comment text, PDF attachment text; undo turndown escapes (`\_`), strip wrappers (trailing `**` and backticks are always stripped; `_` `~` only when an unclosed word-initial one precedes the URL on the same line, since real URLs may end with them; bare www. URLs without https:// are not checked yet),
  sentence punctuation and unpaired closing brackets, dedupe in order of appearance; Klasso signed image URLs (`assets` / `imaging.klasso.example`, expiring) don't count. Attachment transcriptions (text read by another vision pass) are not the original: a URL in the summary is kept only if identical to it, ⛔ never listed in the links line or substituted onto it.
- URLs written by the model (body, image captions, the summary `u.rendered` used to re-render the conversation calendar) that don't match the original → same host, length difference ≤ 1 and edit distance ≤ `NEAR_EDITS` are replaced with the original (a character or two miscopied), otherwise removed (`[text](url)` keeps only the text, a bare URL becomes 「(见文末链接)」 (see link at the end), or is dropped if the original has no link); each rewrite is logged; positions are recomputed after each change (removing "[" shifts offsets). The title and family-day lines are checked too. Backslash escapes the model copied are undone before comparing.
- One line per link at the end of the body: 「链接:<url>」 (link; at most `MAX_LINKS`); the Feishu card `school_card` groups them into one block by the 「链接」 label. If the plain-language rewrite drops them
  `plainout.keep_links` restores them, if it changes them `facts_problem` rejects. Footnotes added later (pages not read / too many images) go after the links.
- Ones carrying personal credentials (criterion `actionlinks.is_private`, shared with gmail): the push goes to the family group, ⛔ not into the group — omitted from the links, removed if the model copied them, and noted at the end as 「另有 N 个」 (N more).
- Dedupe / repeat pushes are unaffected: only the body changes; request_id, seen and processing records don't look at links.

## Audit of past pushes (server receipts, read-only, nothing resent)

Of the Klasso-related push bodies containing http, one had a miscopied link; the rest matched the source (school content cache, mail conversation / notification redirects, platform and newsletter pages, with every conversation id a real one).
A message with no URL in its body (the video sat in an attachment thumbnail) can't be extracted by this node; video links in attachments are tracked separately.

## Existing options evaluated

- Candidates: (1) `plainout.urls` / `keep_links` (used by the outbound gate); (2) `actionlinks` (used for gmail: HTML anchors, redirect unwrapping, personal links, `attach`);
  (3) libraries such as linkify-it / urlextract; (4) own extraction + comparison.
- Maintenance: (1) defines "original" as the push body itself and doesn't know Klasso markdown escapes; (2) `attach` only drops, never substitutes, and formats by gmail summary fields; its personal-link criterion is reusable;
  (3) a new dependency that also knows neither turndown escapes nor "substitute the original".
- License / security: stdlib only (re / difflib / urllib.parse), no outbound calls; the personal-link criterion reuses (2), not rewritten.
- Decision: our own — nothing existing handles Klasso's turndown escapes or substitutes the original; the regex matches `plainout.URL_RE`, the personal-link criterion reuses `actionlinks.is_private`.

## Source of truth and periodic checks

Criteria and constants live only in `klasso_links.py` (`URL_RE` / `WRAP` / `SKIP_HOSTS` / `NEAR_EDITS` / `MAX_LINKS`); the node is in `KlassoFlow.links`.
A 「模型写的链接与原文不符」 (model-written link doesn't match the original) line in watch.log = a rewrite happened; check its frequency every few weeks.

## How changing facts are derived

`NEAR_EDITS` is 2: the observed case was one miscopied character (V→W); several characters apart on the same host is usually a different URL, and substituting wrongly is worse than removing (the original is still in the links line at the end). Curly quotes / … / zero-width spaces (U+2000–206F) are not part of URLs; wrappers are stripped only when the same symbol sits right before the URL.

## Agent fallback

No model. When the model summary fails and `generic` is used, the links line is listed the same way.

## What may change / what to do on errors

- A link doesn't open in the Feishu card: first check the URL in the body is identical to the original (`test_feishu_card_and_text_keep_link_verbatim`), then the `lark_cards` rendering.
- A legitimate link removed: the right side of 「→」 in that log line is empty, meaning it wasn't in the original (mostly read from an image whose transcription didn't yield the same); listing links from images is a separate item, ⛔ don't loosen to trusting the model.
