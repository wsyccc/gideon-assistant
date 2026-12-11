# Gideon implementation plan

> Migrated from an earlier personal-automation plan (renamed gideon-*). "Not yet built / not yet implemented" in it reflects that time; **actual progress is in `progress.md` at the repo root**.

This plan accompanies the [overall design](deployment-layout.md) and the [Android design](android-automation-design.md). It specifies how later
work is executed and accepted; at the time of writing only planning and archiving were updated and the Gideon runtime modules didn't exist yet.
The existing check-in service on Rusty was running and is tracked separately from "new harness not deployed".

> Pages: this page · [Android phased implementation](implementation-plan-android.md)

## Global order

| Phase | What | Evidence of completion |
| --- | --- | --- |
| PA-001 | An independent private Git repo, dev entry point and personal profile in the personal workspace; clarify the real runtime and hook support | Independent commits / remote; personal sessions don't load work config; unsupported hooks degrade honestly |
| PA-002 | Incremental archiving of personal sessions, handovers and evidence to the NAS | Hash verification, resumable uploads, real search and restore; original sessions are never deleted automatically |
| PA-003 | Registry, identity, policy, tasks, receipts and restricted node calls | Tests for out-of-range params, duplicate requests, unclear outcomes and concurrency conflicts each have distinct correct results |
| PA-007 A/B | Hook up the existing Android status queries; inventory and verification isolation | Status is queryable without new scheduling, phone taps or starting the supervisor; new capabilities default to disabled |
| PA-004 | Once Friday arrives, the Qwen / voice entry | Real Chinese requests, identity, clarification, timeout and degradation tests |
| PA-005 | Natural-language updates to the shared iCloud calendar | Single / series, ETag, identity and owner routing; Apple notifications stay silent |
| PA-006 | HA / NAS / Ubuntu / network health and charging reminders | Reuse existing integrations; read-back and any needed rollback per domain |
| PA-007 C–F | Android recovery capabilities, bringing code into the repo, optional runtime migration | Accepted item by item per the table; not blocked on everything else just because the number is later |

The PA-007 inventory was gathered but the new interfaces were not implemented yet. A can continue read-only prep before PA-001 / 003; B's
registered capabilities depend on PA-001 / 003; personal session archiving follows PA-002. Migrating the Android host is not a prerequisite for
launching the calendar or other capabilities.

## Adding new phone automations later

gideon-dev captures requirements and acceptance criteria; gideon-android first checks whether an existing API / integration works, then adds an app
capability pack. A new flow declares at least the device scope, app / version, input schema, authorization scope, flow states, non-repeatable
submission points, failure recovery and evidence of business success. Shared primitives become code; app-specific rules stay in their own pack
without copying the whole framework.

iPhone Shortcuts remain the voice input / result output; gideon-android only handles the Android execution part. Users may propose ideas in natural
language, but only implemented, tested and released capabilities can be called by daily gideon; "the expert can chat about it" does not mean "the
phone automation is available".

## Closing out each delivery

Update feature_list, progress, handover and evidence, recording business completion and archiving completion separately. Write personal docs and
redacted evidence into a new immutable NAS snapshot, verify SHA256, then update the memory entry and LATEST. Keep old snapshots; if only archiving
failed, never re-run phone side effects. At the time, this round only checked the planning files and ran no production flow tests.
