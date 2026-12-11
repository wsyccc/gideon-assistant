# Gideon implementation plan (cont.: Android, phase by phase)

> Pages: [main page](implementation-plan.md). Split out because each docs/design page must stay under 8 KB.

## Android phases

### A: register the existing service as a personal asset

Keep the host's absolute paths, scheduler, ADB and phone unchanged. Register device, app versions, scheduler labels,
timing parameters, state location, code digest hashes and external dependencies in the personal asset inventory.
Read the relevant rules in the parent AGENT.md, the sub-project AGENT.md and REVIEW_GUIDE.md; read every applicable
instruction in full before modifying the original service.

For `claude_env.sh`, the PIN and Bark config, register only key names and where they are referenced; never read or
copy secret values. Check for Git history and uncommitted changes before drafting the import list. NAS stores only
redacted evidence; screenshots and logs are managed per task.

Acceptance: labels and config fingerprints identical before and after the read-only check; online info carries a
sample time; "service loaded", "log reports submitted" and "review approved" are separate fields.

### B: read-only legacy adapter

Implement device-status and check-in-status tools; the executor host allows only fixed query entries, registered app
parameters and JSON output. Qwen only calls tools and never builds SSH / ADB commands. Queries never call
`preflight`, reconnect, dry-run, take UI screenshots or start the supervisor. If the connection is down, return
"unreachable" plus the last observation; do not auto-repair.

The check-in query combines last_share, due / consumed, phase results and log evidence; without a reliable submit
result it returns unknown. PG records external-service observations and creates no executable check-in jobs. The
legacy scheduler is the only scheduling source.

Acceptance: clear degradation when NAS / models are unavailable; no legacy state is updated and nothing is posted.
Tests cover "due consumed but submit unknown", "no phone", and "old log succeeded but new cycle never ran", so that
"exit 0" is never read as success.

### C: recovery and execution constraints

First fix gate's schedule claim / result propagation and make every legacy and new entry point that drives the same
phone share a device-level mutex; only then open registered resume. The new lock must cover manual debugging and
legacy phase 1 / phase 2, not just the new API. Identity, flow version, app, business cycle, original share record,
phase and evidence age are all validated.

Offline tests first: phone offline keeps a recoverable task; pre-commit failures retry a bounded number of times; a
crash after posting reads back first; an unknown upload result is never re-uploaded; cross-app and USB-vs-Wi-Fi on the
same device are mutually exclusive; backoff is monotonic and expiry never loops forever. Verify side-effect counts with
a fake executor, never with A/B runs on a real person's Moments.

Real-device validation uses a maintenance window with nothing in flight. Reading the UI can also wake / change the
foreground, so take the device lock first; use dry-run only after verifying that specific flow's commit boundary.
Real posting / uploading only happens in the already-authorized periodic task; never post extra for testing. Success
is accepted on real page evidence; pending review stays pending.

Acceptance: authorized flows keep running, out-of-scope flows are rejected; every failure point leaves a recoverable
record and never double-posts / double-uploads. Code fixes ship as separate changes with tests and a rollback plan.

### D: code into the personal repo, runtime state externalized

Target code `services/android_checkin/`, keeping existing modules and app config. The generic Android connector stays
separate from the business package. First support explicit state/config roots with the old defaults kept for
compatibility; inventory and update scheduler entries, wrappers, prompts, screenshot paths, logs, locks, Python
imports, ADB paths and account-tool references.

Workspace, release bundle, writable state and secrets are separate. Mark which screenshots are diagnostic only and
which are used for real submission; diagnostics default to a screenshot method that does not write to the gallery.
Version-compat config binds device and app version; never auto-upgrade apps or reflash to finish a migration.

Acceptance: offline tests pass, the release bundle can be restored from a given commit, no secrets in Git / NAS
snapshots, old and new layouts produce compatible output. The old production directory keeps running until the
switch; never have both directories scheduled. Decoupling the model adapter from the dev harness has its own contract
acceptance; do not mechanically delete the existing failover.

### E: switch the release path on the current host, optionally hand over scheduling

Before switching, confirm no in-flight random-delay process, supervisor child, gate or upload for any app; a label
without a PID is not enough. Record the original scheduler list, code hashes, pending schedules, actual share evidence
and rollback location. After verifying backup hashes, pause only the specific legacy jobs; no global PM2 / launchd
restart.

Copy state to the new location and reconcile, then start the single new entry point. Switching code paths can keep the
existing scheduler as the only scheduler; there is no need to move to PG at the same time. If PG takes over later, stop
the old schedule, import state and hand over execution in one maintenance window; never let both sides trigger.

Acceptance: verify side-effect-free startup / health queries in the window; then watch real phase 1 and phase 2
results in the next authorized cycle, and keep the old copy until a recovery drill is done. Waiting 10 minutes for gate
to exit 0 does not count as a successful migration.

Rollback: stop the new scheduler and rule out in-flight side effects, diff old and new state; write posted / submitted
results and new schedules back to the authoritative state before restoring the old entry. Never restore a stale backup
that causes a second post. If the outcome is unknown, pause the affected phase and notify for verification; other
independent services continue.

### F: decide on moving the phone host only after Friday is ready

By default the current host keeps the phone; gideon on Friday calls it through restricted node tools; the phone does
not move just because the expert session runs on Friday. A move must be justified by resources or maintenance, not by
a tidier architecture diagram.

If Friday is chosen: verify read-only the device network, same-device identity, ADB install, GUI user session and
macOS local-network permission, background power monitoring and boot recovery. Wi-Fi can keep reaching a phone that
stays in place; only USB involves physical cabling. Exactly one host holds execution rights; reachable-over-Wi-Fi is
not a safe dual-primary.

Validation as in E; then stop the old host's specific check-in jobs and device entry points and hand over state,
credential references and execution rights. No need to redeploy Bark or change HA. Retire the old entry only after one
real business cycle on the new host; keep an E-style reconcile-and-rollback path throughout.
