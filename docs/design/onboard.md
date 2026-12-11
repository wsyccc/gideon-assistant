# On-demand onboarding

Motivating example: "I want to know the Tesla's battery level → the Synology inventory shows HA has a Tesla integration → it isn't configured → go install and configure it in HA,
notify me if authorization / a key is needed". `gateway.say` can already find candidate experts in the expert capability catalog
(`catalog`), but when a hit is `available` / `configured` (not yet a Gideon capability) the old flow passed it as "reference info" to a read-only
expert session, which has no Bash and no executor identity and cannot decide "should the owner be told, and what". This card fills that gap.

## Four statuses → four next steps (`onboard.plan`)

| catalog `status` | action | Who acts | What is said |
| --- | --- | --- | --- |
| `enabled` | `connected` | nobody (defensive branch; normally unreachable — `say()` already excludes by `category`) | "already a capability" |
| `unsupported` | `unsupported` | nobody | the catalog row's own `requires` (no official way / too risky) |
| `configured` | `needs_dev` | gideon-dev | "configured in the system, Gideon hasn't made it a capability yet; nothing for the owner to do" |
| `available` | `needs_human` | owner | concrete steps (below), one Bark |

`available` is the only branch that really does something. Two text sources:
1. `KNOWN_STEPS`: hand-written precise steps per HA domain; currently only `tesla_fleet` — it needs an extra
   "register a developer account at developer.tesla.com for a Client ID/Secret" step that HA's coarse `iot_class` text
   can't express.
2. Otherwise generic text: HACS third-party (`category` starts with `hacs.`) → confirm the HACS store is installed, then search and install by name
   (entries come from the `hacs/default` repo, not arbitrary repos, so "HACS default repo only" is already enforced at collection time);
   official `gideon-ha` integrations → HA Settings → Devices & services → Add integration; other experts (NAS/Ubuntu/Android/calendar) → no
   mention of HA, just pass `requires` through (`plan()` branches on `item["expert"]`; an early version always said "go to HA
   settings", wrongly sending NAS/Ubuntu entries to HA).

## Why there is no "install automatically" step

The acceptance order is "back up → install only official integrations or the HACS default repo → `!secret` key names → read back that entities appear → register as a
capability". This version only does the decision before step one (whether and who); it doesn't edit HA's
`configuration.yaml` / `secrets.yaml` or install HACS packages: nearly all official HA integrations use `config_flow` (UI wizards,
often starting with an OAuth redirect) that can't be completed without a browser session — **not something Gideon can click through**. Pure "YAML + `!secret`" integrations are rare and need per-schema work;
a generic "auto-edit YAML" is error-prone. Such an integration gets its own flow when it comes up.

## Bark dedup (`request`)

While an `item_id` is still waiting on the owner (`bark_body` unchanged) it isn't re-pushed; a changed body is a new question; a status that is no longer
`needs_human` clears the record. Local state file `~/.local/state/gideon/onboard/asked.json`, same pattern as `svchealth.py`'s
`_alerts.json`, but storing `{"body": ..., "rid": "..."}` (result unconfirmed) or `{"body": ...,
"sent": true}` (confirmed pushed) rather than a plain string. The dedup decision must be made by `onboard.py` **before** calling the executor
(⛔ executor `request_id` idempotency can't be relied on: if the first attempt failed, a retry is needed, but with a
fixed `request_id` the real executor replays the first `failed` receipt instead of rerunning — verified against a real DB). The first real attempt's `rid` has a random suffix.
Three follow-up pitfalls are covered by the `{"rid": ...}` intermediate state: (1) two concurrent calls both read "not asked" and each push —
`_file_lock` makes it a critical section; (2) the push succeeded but the process was killed before writing `"sent": true` — the next call
reuses the same pending `rid`, executor idempotency returns the `succeeded` receipt, ⛔ no resend; (3) `running` (receipt undecided)
is not treated as "confirmed failure" — only `failed` / `rejected` / `needs_clarification` clear the `rid`. A non-dict state value
(hand-corrupted) counts as never asked instead of raising `AttributeError`.

**⚠ No longer the only safety boundary**: a dev session once deleted this file with `rm -f` and reran, pushing the Tesla onboarding reminder
8–10 times. The hard gate now lives in `notify.owner_push` (`docs/design/notify-dedup.md`): same title+body within 24 h is short-circuited via `gideon.db`,
and `GIDEON_DISPATCH_SESSION` defaults to dry-run. This file stays for conversational context, not safety; `rm`-ing it can't bypass
the push gate, but is still a violation and the shell-discipline gate (`_state_rm`) blocks it.

## `narrate()`: steps go into the reply, not just "pushed"

`say()` reads this text aloud to the family member who asked — usually the answer they are waiting for; Bark is only a backup channel
(`notify.owner_push` can't read back "a person saw it", only that APNs accepted it). The concrete steps are copied into
`OnboardOutcome.detail` and `narrate()` includes them verbatim; ⛔ never just "the owner has been told" without saying what.

## Call site (`gateway.say`)

After `say()` picks experts, `onboard_pool(hits)` selects from the hits (`hits`, at most `HITS_PER_CANDIDATE`, ordered by
`catalog.search()`) the ones "found in the catalog but not yet a capability". ⛔ If any hit has
`category == "gideon_capability"` (an existing capability), the whole pool is empty and `live_snapshots` / `ask_fn` answer normally —
verified against the real DB: `gideon-muse` returns static `muse_feature` entries alongside real capabilities in the same hit list; without this
gate unrelated "not yet connected" entries would steal questions an existing capability should answer. The rest is split by "official integration vs HACS third-party"
(non-`hacs.*` first); ⛔ it does **not** pick a single entry via `onboard.KNOWN_STEPS` (see "Known boundaries").

`say()` branches on pool size: 0 → unaffected, original `live_snapshots` / `ask_fn`; **1** → call
`onboard.request()` and use `narrate()` as `SayResult.text`, no read-only expert session; **several** → ask the user
"which one did you mean", `degraded="onboard_ambiguous"`, **without touching `onboard_fn` / the executor** — if unsure, ask first;
never guess and really push Bark (a wrong notification side effect can't be taken back).

## Known boundaries / next steps

- No automatic writing of HA config files (see "Why there is no…" above); `needs_dev` only reports and doesn't open a backlog item automatically.
- **Picking among candidates is unreliable; two correction attempts were not safe enough**: searching "Tesla battery" against the real DB, the top three `gideon-ha` hits were
  `powerwall` (home battery) / `tesla_fleet` (car) / `tesla_wall_connector` (charger), all matching the "tesla" +
  "battery" concepts (a known trade-off of `catalog.search()`, see "Known gaps" in `catalog.md`). (1) "Prefer domains with hand-written `KNOWN_STEPS`"
  turned out more dangerous than imprecise ranking (a real Powerwall question would be mapped to the car integration by `KNOWN_STEPS`);
  (2) "pick one + list other candidates at the end of the reply" still fires the Bark side effect on a wrong guess, irreversibly, and a guess landing on
  `configured` / `unsupported` shows a wrong conclusion without the alternatives. Final design:
  `onboard_pool` only returns the pool; with several entries `say()` asks directly — no guessing, no side effects.
- `onboard_pool` only looks within `hits` (max 3 per expert); the right entry ranked 4th or lower can't be chosen — the same known trade-off as the
  `HITS_PER_CANDIDATE` cap, not specific to this card.
