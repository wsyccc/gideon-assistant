# gideon-android and the existing check-in service

> Migrated from the original personal_auto plan (renamed to gideon-*). "Not yet built / not yet implemented" below
> reflects the state at the time; **actual progress lives in `progress.md` at the repo root**.

This is the Android part of the Gideon design, paired with the [deployment design](deployment-layout.md) and the
[implementation plan](implementation-plan.md). It was revised after a read-only inspection of Rusty and the online
phone: no code changes, no phone taps, no check-in triggered, no service reloads. Structured evidence:
[Android current state](../evidence/android-service.json).

> Pages: this page · [Anti-drift interfaces, recovery and boundaries](android-automation-guardrails.md)

## What the expert owns

An eighth role, **gideon-android** (program id `android`), owns the Android phone, ADB, app operation flows, device
compatibility, screenshot evidence, run recovery and phone-automation capability packs. The Wandou / Wukong check-ins
are its first ready-made capabilities; there is no separate expert per app.

Users can ask it "is the check-in phone online", "how far is Wandou this week", "add automation for another Android
app". Existing queries use fixed tools; new features are implemented by gideon-dev with gideon-android supplying device
and flow knowledge. It does not own iPhone Shortcuts, HA home devices or macOS background services.

| Boundary | Owner |
| --- | --- |
| App page changes, wrong poster picked, evidence upload, ADB device identification | gideon-android |
| New task kernel, idempotency, registry, Android connector and release code | gideon-dev, with gideon-android |
| Rusty / Friday user sessions, launchd, macOS LAN permission, resource contention | gideon-hosts |
| Bark service failures | gideon-ubuntu; gideon-android only checks the notify call result |
| Phone tasks triggered by the family calendar | gideon-calendar decides business time, gideon-android executes |

Expert reasoning will mostly run on Friday; the phone executor currently lives on Rusty. Expert location and
phone-host location are two separate config items. The everyday Qwen model holds no ADB, raw SSH, phone PIN or
general shell permission.

## What the existing service actually is

Source lived at `rusty:/Users/rusty/Work/android/auto_checkin`, with device knowledge in the parent `AGENT.md`,
`REVIEW_GUIDE.md` and `docs/`. Despite the `Work` path it is a personal service.

| Layer | Existing implementation |
| --- | --- |
| Phone primitives | `autocheckin/adb.py`: wake, launch, text / coordinate taps, foreground check, screenshots |
| Deterministic flow | `flow.py` + `apps/*.json`: step execution, screenshot checkpoints, commit boundary, dry-run |
| Page recognition | WebView pages by title bar `tv_title_web` (`open_page`); home-page popups / entries by screen pixels (`screen.py`). ⛔ Never by Activity alone: every Wandou page is a WebViewActivity. Carousel / generated pages that share a title are told apart by the share-icon pixels before tapping submit (`expect_share_buttons`) |
| Business state | `state.py` + `state/`: actual share time, phase-2 schedule, locks, monitor state |
| Model supervisor | `alex_agent.py`, `alex/prompts/`: supervisor agent, account failover, takeover |
| Scheduling | two phase-1 jobs, gate and usbwatch (originally launchd) |
| Phone health | USB / ADB checks and `power_watch.py`: Bark alerts on power-state change and low battery |

Read-only measurement: MI 6 (sagit), Android 15, LineageOS 22.2, 1080x1920 (see the device profile). The ADB address
is an observation only; later code must match on device identity, never treat an IP as a permanent device id.

Installed: Wandou `cn.vipthink.wonderparent.pro` 2.8.0; Wukong `com.wukongacademy.studentportal` 2.9.0; WeChat
`com.tencent.mm` 8.0.79. Some JSON comments still describe old Android versions or old selectors; comments never
override measurements and executable config, and are no reason to upgrade an app.

### Schedule and result semantics

From the installed scheduler config and app JSON. Windows are start times; they do not guarantee the UI post lands
inside the window.

| App | Phase 1 | Phase 2 | Minimum evidence age |
| --- | --- | --- | --- |
| Wukong | Tue 03:00 + random 0-2 h delay; share the Chinese poster to Moments | Random slot 03:00-06:00 the day after the actual share; fired by gate polling | 2 h |
| Wandou | Wed 20:00 + random 0-4 h delay; share the poster to Moments | Random 25-29 h after the actual share, usually late Thu / early Fri | 24 h |

gate runs every 600 s, usbwatch every 300 s. A waiting scheduled job without a PID is normal; "loaded" and "last
exit 0" do not prove the business review passed. The latest phase-2 logs only prove "uploaded / pending review", not
that points were credited.

The flow includes model vision: Wukong phase 2 explicitly asks the supervisor to find the right Chinese poster,
screenshot and upload it. So this is not a pure tap script and cannot simply swap models before Qwen is validated.
Working parts are reused; vision capability is accepted separately.

### Reporting an unreachable phone

See `docs/design/phone-offline-alert.md`.

## Where code and runtime state live

Start with a **legacy adapter** over the existing service; no migration first. Exactly one live source and one
scheduler owner.

| Period / content | Location |
| --- | --- |
| Current production code, config, state, scheduler | the existing host directory and loaded jobs, unchanged |
| Personal-harness Android interface | `src/gideon/connectors/android.py` |
| Device identity, capability and permission declarations | device config, the unified capability registry and policy config |
| gideon-android task notes | `skills/android/`; tool entries generated from the registry, docs hold only know-how and reasons |
| Target for importing the original code | `services/android_checkin/`, keeping the `autocheckin` package and existing CLI; no second check-in engine |
| Release target | per-commit release directory on the executor host |
| Externalized state | `~/.local/state/gideon/android/checkin/`; until migration the old `state/` is authoritative |
| Externalized credentials | restricted files or OS credential references under `~/.config/gideon/android/`; never in Git, models or NAS snapshots |

Import procedure: inventory uncommitted changes, history, config and every absolute path first, then pick an import
method that keeps history. The dev repo becomes the source of truth; the old directory is frozen as a rollback copy;
never maintain two production copies.

Modules locate state relative to their source, so a plain `mv` is not "externalized". First add explicitly
configurable state/config roots and verify compatibility, then switch runtime paths. Moving code, moving state,
switching the scheduler and moving the phone host are accepted separately; never change all four layers at once.
