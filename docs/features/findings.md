+++
id = "findings"
title = "Pitfall findings (indexed by feature)"
summary = "Pitfalls upgraded from knowledge cards to findings: source of truth is gideon.finding on the NAS, indexed by feature-card id; before a file edit the hook injects that feature's past pitfalls (inject only, never block); a done bug item must register a finding or write the 'no new finding' receipt; a second occurrence of the same category needs a whole-invariant test."
expert = "gideon-dev"
paths = ["src/gideon/dev/findings.py", "src/gideon/dev/backlog_sql/0016_finding.sql"]
design = ["docs/design/findings.md"]
tests = ["tests/test_findings.py"]
+++
- Storage: table `gideon.finding` (phenomenon / root cause / category / violated invariant / guardrail / feature id / evidence / verified|hypothesis / backlog item); local cache `<state dir>/findings/all.json`, the only thing the hook reads.
- Read side: `findings.note_for(files)` = files -> (`features.cards_for`, deterministic) feature -> top-5 titles + one-line root cause; wired into the Claude `pre-write` hook (additionalContext, never blocks) and the `context --files` read pack (outside the budget). Codex / Qwen get it through the read pack.
- Write side: `receipt_problem` (`backlog done` checks kind=bug evidence for `坑:gf-...` or `坑: 无新坑 — <reason>`; the Chinese markers are the parsed receipt protocol); `second_occurrence_problem` (`findings add`, second occurrence of a category in a feature -> requires `--invariant` + a `--guardrail` containing a test path).
- Migration: `findings migrate --execute` (pitfall -> finding, unmappable -> `_unclassified`; other kinds go to `knowledge_index.json` and are shown with the feature). Nightly `findings export` writes to the NAS at `~/memory/personal/gideon/findings/` (scheduled job findings-export).
- Where it runs: DB and nightly export on server; the hook runs with dev sessions on each dev machine and reads the local cache (refresh with `findings sync`).
