# Gideon code deployment and machine roles (continued: requests, ownership, sources of truth and inconsistencies)

> Pages: [home](deployment-layout.md). Split from the home page (docs/design pages are limited to 8 KB each).

## Request path

v1's phone entry reuses the existing HA Companion / Siri shortcuts, reached from outside via the existing HA entry. HA's personal conversation adapter forwards authenticated requests to Friday; the phone no longer stores NAS SSH keys, PG passwords or Apple app-specific passwords.

The proposed personal API on Friday uses LAN `10.0.1.9:18980` (a planned value; check for conflicts and register in the service list before install). Only declared HA / admin sources with app authentication are allowed; no new public router port. The actor comes from the trusted HA service's auth context — a message body claiming "I am Sam" is never trusted.

The developer entry is a personal project session: idea → gideon-dev → personal task state → relevant domain experts → branch implementation and tests → release. Both entries can share personal knowledge, but everyday processes have no permission to change code or deploy.

Node calls start as on-demand SSH running the fixed program `gideon node run <task-id>`, parameters as JSON / stdin — never shell assembled by Qwen. A dedicated agent daemon is added only for long-lived collection; v1 installs no general remote-control agent on every machine.

All node tasks and API names are designs to be implemented; these commands and services did not exist yet.

## Ownership between experts

| Symptom or need | Owner | Assists |
| --- | --- | --- |
| Zigbee light offline, Nest state, Tesla integration | gideon-ha | gideon-hosts checks the network path |
| Mia's leave, class changes, pick-up reminders | gideon-calendar | gideon-ha provides the notification channel |
| Synology disk / Drive / backup problems | gideon-nas | gideon-hosts checks host and network |
| NPM upstream 502, failed container upgrade | gideon-ubuntu | relevant app expert, gideon-hosts |
| Machine offline, SSH failure, VM / resource issues | gideon-hosts | specific service expert |
| Android phone offline, app UI changed, check-in screenshot / upload errors | gideon-android | gideon-hosts checks the runner, gideon-dev changes code |
| New capability, routing change, hook fix, schema change | gideon-dev | domain experts provide knowledge |

Each feature has exactly one owner and one task record. Cross-domain tasks run in dependency order; two experts never both edit the same config.

## Single source of truth per data type

| Data | Source of truth | What other places keep |
| --- | --- | --- |
| Code, declarations and policies | a specific commit in the Git repo | release packages per machine; NAS bundles and source backups |
| Current schedule | iCloud family travel calendar | HA's synced view and timestamped query cache |
| Device state and home automations | HA | Gideon's observations, never posing as live state |
| Gideon tasks, jobs, conversation index, receipts | project schema in the NAS personal DB | local cache and pending-sync records |
| Legacy Android check-in state and schedule (before formal handover) | original state / launchd on Rusty | PG stores observations only, never schedules the same job |
| Raw sessions and large attachments | the files each source is writing; verified NAS archive copies | index records path, version, watermark and hash |
| Live config and service health | target host and native services | evidence snapshots with explicit capture time |
| Long-term lessons and user preferences | personal knowledge dir; executable policy goes into the repo | short expert indexes generated on demand |

Revision in this version: task and job state use personal PG as the source of truth; local SQLite is only a cache / outbox, never a second executable task ledger. Existing Android is an explicit pre-migration exception: its original state / launchd stays authoritative and PG does not schedule; only after the old path is stopped and reconciled does execution move to PG. Phase-1 session archiving may be file-only before an index is added, but there must never be dual writes where "local also thinks it is the source of truth".

Suggested NAS layout, all inside ai_agent's personal area:

```text
memory/personal/gideon/                  project entry, progress and topic index
transcripts/personal/<engine>/<host>/<profile>/ raw personal sessions
artifacts/personal/gideon/
  <time or task id>/                           releases, evidence, screenshots, reports
  source-backups/                              Git bundles and source manifests
```

Existing `memory/personal/family-assistant` and `home-network` remain the sources for their topics; the new project references them. The old Google family calendar was deleted and the Apple calendar muted; neither is rebuilt because of the rename.

## When state is inconsistent

A user request first gets a unique request_id, passes schema, identity and capability checks, then becomes a persistent task. The worker claims it in the database, obtains the resource version and mutex, and executes. The connector reads back the effect, writes a receipt, and finally reports to the user.

If the side effect happened but writing the receipt failed, the task enters "result pending confirmation" and the remote is read back — never executed again. What may be re-sent is the original receipt or archive; "re-sync" must never be mistaken for "edit the calendar again".

| Failure | v1 behavior |
| --- | --- |
| Qwen unavailable | existing deterministic jobs and native HA automations continue; complex new natural-language requests are told plainly they can't be parsed for now |
| Friday reboots | resume from persistent tasks and recheck whether events are still valid; expired / cancelled items are not replayed |
| NAS file archive unreachable but DB up | business and archive state recorded separately; files kept locally and uploaded later |
| NAS / personal DB unavailable | new cross-service write tasks don't execute; pending requests may be kept; native HA automations are unaffected by this controller |
| Ubuntu4 unavailable | its reverse proxy and DB dependents are affected along real paths; never claim the phone's public entry is still reachable |
| Unraid unavailable | HA / NAS / Ubuntu4 may all fail; this is not a failover design |
| Personal controller / PG down, legacy Android not handed over | legacy check-in keeps its original schedule and model dependencies, not blocked by the new PG |
| Rusty busy with work QA | heavy personal jobs queue; no preemption |

v1 has no automatic cross-machine controller failover, so two workers can never both believe they are primary. If added later it needs verifiable leases, fencing and resource-version checks.
