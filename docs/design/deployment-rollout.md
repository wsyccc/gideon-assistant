# Gideon code deployment and machine roles (continued: sessions, release and rollout order)

> Pages: [home](deployment-layout.md). Split from the home page (docs/design pages are limited to 8 KB each).

## Independent, resumable sessions

New Gideon ideas are discussed in a dev session started from `~/Personal/Gideon`, using the personal project identity, personal config profile and its own hook adapters; dev-harness work experts, Lark scheduling, work databases and credential injection are not loaded.

The session archive records engine, host_id, profile_id, session_id, cwd, task id, current message watermark and SHA256. The archiver only takes sessions clearly in personal scope; unknown ones go to a to-classify queue, and work sessions never enter the personal index. Archived content is redacted first; when redaction is incompatible with exact runtime restore, a semantic handoff is provided and labeled as such.

Sessions sync incrementally on a timer while running and once more at the end; if a terminal is closed abruptly, the next tick catches up. When the NAS is unreachable a dated local index is used. Concurrent edits to the same knowledge file from two machines are left as conflicts, never silently overwritten. The first version keeps all local raw records; no automatic cleanup.

A discussion that happened inside an old work-directory session can only be saved as a personal handoff plus a candidate list; that does not mean the raw history was migrated. Never delete work-store history or change the dev-harness classifier to compensate.

## From development to release

| Step | Where | Output |
| --- | --- | --- |
| New idea and clarification | personal dev session (later mainly on Friday) | independent personal task with acceptance criteria |
| Write code | MacBook now / Friday later, separate worktree if needed | versioned feature branch |
| Automated tests | dev machine; macOS-specific work scheduled on Rusty / Friday | reproducible behavioral evidence |
| On-target verification | isolated test scope on the target node | real API / job / hook results |
| Release | gideon-dev via the deploy tool | release of a specific commit, dependency lock and deploy manifest |
| Enable | checked against existing authorization and acceptance | atomic switch of current, health check, rollback on failure |
| Handoff | local state and NAS | task progress, evidence, next steps and session entry |

The everyday Qwen assistant never updates code or registers new tools by itself. A feature moves from proposed / disabled to enabled only after it is implemented, accepted and released; the gideon tool list follows the registry version instead of a long prompt rewrite.

## Rollout order

PA-001: a real butler dev entry point, a separate private repo, a personal profile and session scope. PA-002: raw session archiving, lookup and restore, accepted under real network loss / interruption / work-exclusion tests. Neither waits for Qwen.

PA-003: registry, policy, tasks and execution receipts built against a test parser. From here, calendar / HA / host connectors can be developed and tested independently.

PA-004: once Friday is ready, deploy a single model service and the personal entry point and verify real requests, without assuming a particular model / engine supports every capability.

PA-005: first end-to-end loop is "edit the iCloud calendar in natural language", covering identity, single / recurring events, concurrent edits and owner reminders. PA-006: then bring in HA / NAS / Ubuntu / network sweeps and charging reminders.

PA-007: gideon-android takes over the existing check-in services. The read-only inventory is done; registry queries can start right after PA-003 without waiting for Qwen. Recovery constraints, bringing code into the repo and optional host migration are accepted separately, keeping current production running. Execution order follows the [implementation plan](implementation-plan.md).

This round only updated the design and planning files; no remote repo was created and none of the modules, processes, API ports or database schemas above were deployed.
