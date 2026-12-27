# Gideon code deployment and machine roles

> Migrated from the original planning draft; "not yet built" reflects that time. **Actual progress: `progress.md`**.

"Gideon" is a personal life harness for Alex and Sam. Repo `gideon`, CLI `gideon`; the personal database keeps using the existing `personal`. This plan fixes where development, deployment and data live.

> Pages: this page · [per-machine roles](deployment-hosts.md) · [requests, ownership, sources of truth and inconsistencies](deployment-flows.md) · [sessions, release and rollout order](deployment-rollout.md)

## Names and responsibilities

| Display name | Program id | What users ask it for |
| --- | --- | --- |
| gideon | assistant | everyday chat, queries and existing capabilities, e.g. edit the calendar, check charging, check service status |
| gideon-dev | harness_dev | discuss new ideas, design and implement features, change the harness, maintain the personal backlog |
| gideon-ha | ha | home entities, devices, integrations, MQTT, scenes, Nest, lights and Tesla / ChargePoint automations |
| gideon-nas | synology | DSM, volumes, shares, Drive, media, backups and the existing PostgreSQL service |
| gideon-ubuntu | ubuntu_services | containers, reverse proxy, app services, logs, upgrades and rollback on Ubuntu4 / server6 |
| gideon-calendar | calendar | iCloud events, classes, leave, school holidays, pick-ups, things to prepare and reminders |
| gideon-android | android | Android phone, ADB, app automation, check-in apps, screenshot evidence and recovery |
| gideon-hosts | hosts_network | machine inventory, resources, SSH paths, network, Unraid / VM dependencies, OS and background processes |

Experts are domain responsibilities, not programs resident on a device. gideon-ha sessions usually run on Friday and operate HA through connectors; gideon-nas sessions also run on Friday — no LLM or coding agent is installed on the Synology.

Everyday actions call code directly; only diagnosis, research or new features open an expert reasoning session.

## Where code lives

### Development repo

On the MacBook the personal project directory is `/Users/alex/Personal/Gideon`. Once Friday is ready, the main dev repo uses the same path. If Rusty needs personal verification it gets its own clone at `/Users/rusty/Personal/Gideon`, never inside its work pods or the existing Acme repos.

Source lives in a separate private Git remote (`gideon`), not a directory, submodule or domain of the Acme monorepo or dev-harness.

No usable Git command / Git Server package was found on the Synology, so v1 does not require it as a Git server. The Synology stores verified Git bundles, release packages and doc snapshots; the source of truth for code versions is commits in the Git repo — no copy on the NAS is ever treated as the latest source.

### Per-machine run directories

| Machine | Dev or run directory | Purpose |
| --- | --- | --- |
| MacBook | `/Users/alex/Personal/Gideon` | main dev workspace before Friday; afterwards an on-demand dev entry |
| Friday | `/Users/alex/Personal/Gideon` | dev + dispatch host: coding / full tests / pre-push / dispatch sessions (`docs/design/dispatch-friday.md`); server is only the gateway, its dev ability kept to switch back |
| Friday | `/Users/alex/Services/gideon/releases/<commit>` | tested release, run read-only, never edited in place |
| Friday | `/Users/alex/Services/gideon/current` | points at the current release |
| Friday | `/Users/alex/.local/state/gideon` | local locks, run registry, cursors, cache and offline pending-archive records |
| Friday | `/Users/alex/.config/gideon` | host config and credential references; secrets protected separately, never in Git |
| Rusty | `/Users/rusty/Personal/Gideon` | optional personal test clone / worktree |
| Rusty | `/Users/rusty/Services/gideon/releases/<commit>` | release package, deployed only when a personal worker must run |
| server6 | `/home/alex/services/gideon/releases/<commit>` | lightweight node tools for personal read-only collection / notification, on demand |
| Ubuntu4 | `/home/alex/services/gideon/releases/<commit>` | restricted host-task tools on demand; no gideon model runs here |
| NAS | archive dirs such as `~/memory/personal/gideon` | docs, sessions, evidence and source backups; not a live dev repo |

`<commit>` is the full release commit id. Without a Git commit it is only planning or development — no background service is released. Machines never rsync over each other's dev repos; deployment ships only release packages of a specific commit, and running processes never start from a worktree being edited.

## Repo layout

Proposed layout (these modules did not exist yet at planning time).

```text
Gideon/
  AGENTS.md                     dev entry point and invariants, kept short
  README.md                     human entry point
  pyproject.toml                Python package and dependencies
  lock file                     pins the deployed dependencies
  src/gideon/
    cli.py                      gideon command entry
    gateway/                    Qwen parsing, session context, clarification
    core/
      registry.py               existing capabilities and versions
      identity.py               authenticated person and family-member mapping
      policy.py                 authorization, resources and execution scope
      plans.py                  structured action plans
      executor.py               unified execution, idempotency, mutual exclusion
      jobs.py                   scheduled / background job state
      receipts.py               execution results and verification evidence
    connectors/
      home_assistant.py         HA service adapter
      icloud_calendar.py        shared calendar read / write
      synology.py               existing Synology interfaces
      node_tasks.py             restricted host-task calls
      android.py                restricted adapter for the Android device and existing check-in services
      notifications.py          HA / existing Bark notifications
    storage/                    personal PG, cache and pending-sync records
    sessions/                   session identification, redaction, archive, search, restore
    node/                       fixed task entry points on remote hosts
  packages/
    android_checkin/            future home of the existing autocheckin code; not migrated yet
  config/
    android_devices.yaml        device entities, connection paths and app compatibility
    machines.yaml               machine identity and allowed roles
    services.yaml               service ownership, checks and deploy location
    actors.yaml                 Alex / Sam / Mia identifiers and aliases
    capabilities.yaml           single registry of callable capabilities
    policies.yaml               explicit authorization scope and execution conditions
  adapters/                     thin adapters and hooks per coding runtime
  agents/                       expert entry points generated from the registry
  skills/                       short per-task notes and code entry points
  knowledge/                    verified lessons; current facts keep only their source
  migrations/                   database schema changes for this project
  tests/                        discriminating behavioral tests
  deploy/                       host release, health check and rollback definitions
  docs/                         architecture rationale, usage notes and incident lessons
```

Config only declares machines, capabilities and authorization; execution rules are implemented in Python — YAML must not grow into a second business language. Tool help, expert tool lists and hook guidance are generated from the registry. Source and deploy parameters are not duplicated across Markdown files.
