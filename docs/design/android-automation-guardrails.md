# gideon-android and the existing check-in service (cont.: anti-drift, recovery, boundaries)

> Pages: [main page](android-automation-design.md). Split out because each docs/design page must stay under 8 KB.

## Keeping new interfaces from drifting

Proposed first tools (not implemented):

| Capability | Behavior and limits |
| --- | --- |
| `android.devices.status` | Read-only online state, device identity, power, versions and observation time; never starts / reconnects ADB |
| `android.checkin.status` | Read-only actual share, schedule, phase evidence and anomalies; a consumed file does not mean submitted |
| `android.checkin.inspect` | Screenshot / read pages within an explicit diagnostic scope; anything that changes the foreground or wakes the phone takes the device mutex and is not treated as side-effect free |
| `android.checkin.resume` | Given app, cycle, phase and known state, verify the remote effect and then finish the remaining part |
| `android.workflow.run` | Only registered flow id, version, device and constrained parameters; no arbitrary shell, coordinates or script text |

The first adapter only queries and observes: no resume/run, and it never calls the existing `preflight` as a fake
read-only health check. `preflight` may connect / reconnect the device, and dry-run really drives the phone (it just
stops before the configured commit boundary).

Code-enforced: bound device entity id, allowed apps and users, per-device exclusive lock, business-cycle key, flow
version, preconditions, commit point and result read-back. USB and Wi-Fi to the same phone are one device. The
existing gate lock is per-app for phase 2, not a whole-phone mutex across apps and manual operations; new write entry
points stay disabled until every legacy flow uses the same lock.

Prefer existing APIs / mature integrations, then UI text / resource ids, and only then coordinates calibrated per
device and version. A vision model may help recognize pages and propose the next step; a deterministic executor
verifies and executes. If the page or commit effect cannot be confirmed, go to "needs verification" instead of
tapping around. Success must rest on page / record evidence, never on `ALEX_PHASE2_OK` or an exit code alone.

The standing authorization for the periodic check-in remains; no extra confirmation per normal run. New abilities
such as messaging others, paying or posting other content are registered with their own authorization and are never
inherited from the check-in permission.

## State, recovery and known hazards

Initially the host's legacy `state/` and scheduler stay authoritative. Gideon's PG only records observations and
integration tasks and never creates a second phase-1 / phase-2 schedule; if NAS / Friday / Qwen are down, the legacy
service keeps running on its own dependencies.

If scheduling is taken over later, ownership moves once: after the old schedule is stopped and nothing is in flight,
PG becomes the execution source of truth for check-in tasks and receipts, with local cache / outbox only. Migrated
state includes last_share, due / consumed, in-flight phase, evidence of what was actually posted / uploaded, locks,
flow version and timezone, not just the last log line.

Proposed state machine: `scheduled -> claimed -> preparing -> shared -> waiting_evidence_age -> evidence_ready ->
submitting -> submitted_for_review -> approved/rejected/unknown`. Phase 1 and phase 2 each keep attempt and result
records; reward credit is a separate verifiable field and stays unknown without read-back. The idempotency key is
device, app, business cycle, phase and the original share record, never a per-retry timestamp.

Confirmed from source: `cmd_gate` renames due to consumed before running the phase-2 wrapper, and the wrapper does
the phone preflight. With no device or a failed process the schedule is not restored, and gate does not propagate the
child exit status, so "gate exited 0" is not phase-2 success evidence.

Fix design: record claim, lease and attempt first, then mark success / retryable / needs-verification. A lost phone
connection may back off and retry within the validity window; if the commit point was passed but the outcome is
unknown, check whether it was posted / uploaded first, never rerun the whole flow. Verify the app's real deadline
instead of inventing one, and notify explicitly on expiry. A lock auto-released on timeout is not proof that a
repeat submit is safe.

Other open items: device-level mutex, explicit `America/Vancouver` timezone (also record UTC / epoch), stale comment
conflicts, selector and app-version compatibility, background environment and reboot recovery. Coordinates and photo
pickers are not shared between the MI 6 and the older Redmi. Screenshots must show the right app's original post, the
full poster and the real post time; never fabricate evidence and never post again just to get a screenshot.

## Real boundary with the dev harness

`alex_agent.py` originally called `account-failover` and `codex_auto`, and wrappers / monitors read a local
`alex/claude_env.sh`. That is a legacy dependency to handle before full adoption, not something to delete because of
new repo rules.

Register every external command, config key name and version first, excluding password / token values. The personal
side plans its own model-runtime adapter that keeps a verifiable retry, rate-limit and takeover contract; Qwen takes
over a step only after vision and Chinese-UI flows pass real tests. Work sessions, work memory, work repos and work
credentials are not imported; copying a whole shell environment does not count as leaving the dev harness.

Only the existence and role of secret files were recorded: no PIN, account env file or Bark key was read, and raw
logs containing private screenshots were not archived.

## Acceptance line for this design

Done here: current-state evidence, role and path design, adoption / fix / migration phases and risk boundaries.
Actual adoption follows the implementation plan. A capability is marked enabled only after on-site flows and real
result evidence pass; design docs, JSON declarations and historical success logs never substitute for acceptance.
