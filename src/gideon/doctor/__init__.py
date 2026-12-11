# -*- coding: utf-8 -*-
"""gideon-doctor, the self-learning expert: steps in when Alex is unhappy with an answer from Elsa or the system bot.
It first answers the original question in the same thread (stop the bleeding), then finds the root cause and files a
backlog item to fix it; when that item is done a finding must be registered (indexed by feature card and surfaced
automatically by the pre-write hook).

- `trigger`: code-only criteria (unhappy-phrase rules + repeated questions). The bot process only runs this step and
  persists the case; it never calls a model.
- `store`: per-thread turn ring, intervention cases, cloud-call ledger (daily cap).
- `run`: the scheduled step (server cron): local Qwen re-checks weak signals -> dedup / caps -> cloud chain Codex
  (gpt-6.2-sol high) -> agy (gemini-4-neon-high) -> Claude (opus-5-5 high) produces the fix-now answer + root cause ->
  code validation -> reply in the original thread with read-back -> file a backlog item and enqueue by severity.
- `cli`: `bin/gideon-dev doctor list|show|run|trigger`.
Design doc: docs/design/doctor.md.
"""
