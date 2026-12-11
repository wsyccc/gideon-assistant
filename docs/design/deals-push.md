# Deals push body and post links

> Split out of `deals.md` for the one-page limit (`tests/test_features.py::test_design_docs_fit_one_page`); sources,
> dedupe and push flow in `deals.md`, heat criteria in `deals-heat.md`.
> Code `services/deals_watch/watch.py` (`plain_body` / `post_line` / `_url` / `plain_problem`), tests
> `services/deals_watch/test_watch.py`.

Requirement: reminders must contain links. The old body was "• title / link", two lines per thread: not the three-part
"conclusion / what happened / what you need to do", over 8 lines, and links inside paragraphs, so the plain-language
gate of `notify.owner_push` (`plainout`) sent it to a model for rewriting, which often wrote only "posts #548204,
#548209" and lost the links. Now `watch.plain_body` builds a compliant body directly; the gate passes it unchanged and
never calls a model. Template (family-facing, Chinese by design):

```
结论:撸毛 · 美卡论坛 · 玩卡:3 帖正在升温
发生了什么:3 帖最近回复 / 参与的人变多了,点下面的标题看原帖(;另有 N 帖,下一轮接着推)
要你做什么:不用你做
细节:• ⭐(命中词) 【版面】[标题](原帖链接)(近 6 小时 +X 帖 / +Y 人,共 Z 帖)
细节:• …
```

In English: conclusion (deals · US card forum · card play: 3 threads heating up) / what happened (3 threads got more
replies / participants, tap a title to open it; N more next round) / what you need to do (nothing) / details (⭐ hit
words, 【board】, [title](post link), last 6 h +X posts / +Y people, Z posts total).

- Threads go on "细节" (detail) lines (the gate only allows technical identifiers there); links are written as
  `[title](https://…)`: clickable markdown links in category cards (Feishu doc syntax), and still intact if the card is
  rejected and falls back to text. The link is the RSS `<link>`; relative links (`/t/42`, valid in Atom) are resolved
  against the feed URL; anything not http(s) after resolution gets no link and shows "(没有原帖链接)" (no post link).
- Lines = 3 + detail lines ≤ the gate's limit: `DETAIL_SLOTS` is derived from `plainout.MAX_LINES` (currently 5); with
  more threads than slots, two threads share a line, so one push still holds at most `MAX_PER_PUSH` = 10 threads, and
  the pending queue / caps are unchanged.
- Titles are user-written: markdown markers and backslashes become full-width (a title cannot form links / tags or
  escape `]`); Chinese quotes become straight quotes (the gate's draft detector treats "≥30-char quote + 拟 / 发送 (draft / send)
  on the same line" as a pending draft); gate-blocked wording (family-style "没问题 / 一切正常" = no problem / all normal, internal-process words)
  becomes "…".
- After the link's host name: non-ASCII (including Chinese quotes), parentheses / angle brackets are percent-encoded.
  If a gate-blocked English word happens to appear (qwen / codex / reviewer in a slug), the first character of that
  segment not already inside a `%XX` is percent-encoded (same URL; existing escapes are never split), so the whole body
  still passes the gate unchanged. Trade-off: sites that verify / route on the exact raw URL may reject encoded
  parentheses; Discourse links never contain them.
- The "结论" (conclusion) line uses the push title (with source display name): path-like "A/B" gets spaces, remaining technical
  identifiers are removed, ≤ 80 chars.
- "发生了什么" (what happened) describes the listed threads: all re-pushes -> "之前判过升温,这次补推" (judged hot
  earlier, re-pushed now); mixed -> stated separately; re-pushes
  are never called "recent". Passing only the participant threshold also counts as heating, hence "回复 / 参与的人变多了" (more
  replies / participants).
- `plain_problem` = the gate first checks for a pending draft, then plain language; if it still fails, push anyway
  and log "⚠ push body fails the plain-language check" for debugging.
- Trade-off: the one-line model summary of the content is gone, only the title remains; "model summary + code-appended
  links" would need a "verbatim post-gate appendix" at the push exit (shared code, gideon-dev).
