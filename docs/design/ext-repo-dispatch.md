# Dispatching to external repos (account pool / local_llm / public repo)

> Feature card `docs/features/dispatch.md`; code `src/gideon/dev/extrepo.py` + the `EX.for_item` branches in `dispatch.py`; registry `config/extrepos.toml`.

## Why

dev-harness's experts `accounts-dev` (account pool `model_accounts`), `llm-dev` (`local_llm`) and `oss-dev` (public repo `agent-dev-harness`) are started by dev-harness's dispatch tool; once it goes dormant nobody could change these three repos.
So development dispatch for them belongs to the Gideon dispatcher (on friday, where the clones of the three repos are, `~/Work/Auto/<repo>`).
**Each repo's own `AGENTS.md` / `REVIEW_GUIDE.md` / `.claude/settings.json` hooks / `githooks/pre-push` remain that repo's truth, not copied**; Gideon only starts the right session in the right repo and verifies by readback.

## One repo = one row in `config/extrepos.toml`

Fields: `id` / `agent` (an item whose expert is this is dispatched to the repo; the key is not named expert, see `regowner`) / `host` / `checkout` (main clone) / `remote` / `package` + `package_root` (repo marker) / `public` /
`contract_pending` / `legacy_prefix` (old dev-harness worktree prefix) / a few per-repo prompt sentences (`*_note`). **Which repo an item targets = its `expert`** (`gideon-accounts-dev` → model_accounts,
`gideon-llm-dev` → local_llm, `gideon-oss-dev` → agent-dev-harness), no extra column. The experts are registered in `experts.toml` with `mode = "external"` (no capabilities / feature cards / collectors; `gen` index pack = registration + `extrepo.card_text`).

## Flow of one dispatch (`dispatch_one` / `_session` branch on `EX.for_item(it)`)

1. Before dispatch: external expert but repo registration missing / unreadable → refuse (`unresolved_problem`, ⛔ no falling back to dispatching as a Gideon item); main clone on this host; `git fetch`; **after the fetch** check for dev-harness work in flight
   (`inflight_problem`: a `legacy_prefix*` worktree next to the main clone that is dirty / has unpushed commits / whose HEAD moved within 30 minutes per reflog → refuse, ⛔ two writers; only a pre-dispatch snapshot, the race of two dispatchers starting at once is not prevented, separate item). The main clone's origin must equal the registered remote.
2. `prepare_worktree`: `git -C <main clone> worktree add -B dispatch/<id> <base>/worktrees/<id> origin/main` (external disk); reusing an old worktree requires checking it really belongs to this repo (`_wt_repo_problem`).
   Then the contract (`contract_problem`: AGENTS.md / REVIEW_GUIDE.md / `.claude/settings.json` / `githooks/pre-push` / repo marker, missing → refuse, non-empty `contract_pending` passes);
   a new one runs the repo's own `devtools/setup-dev`; then check `core.hooksPath` points to an executable pre-push (`hooks_problem`). Failing → refuse and delete the new worktree.
3. Session: `claude -p --agent <expert> --agents <json>`, cwd = worktree. **Claude only** (the repo hooks are wired only to `.claude/settings.json`; no leg switching). Expert definition = `extrepo.agents_json`;
   prompt = `extrepo.PROMPT`, `bin/gideon-dev` always by absolute path in the Gideon repo (resume / repair prompts go through `adapt_prompt`). The session **loads that repo's own hooks** (read gate / bash gate),
   Gideon's rule-write / domain-coordination / dispatch wrap-up gates don't apply; `GIDEON_DISPATCH_SESSION` is still set (`relay done / block` run in the Gideon repo).
4. `backlog done` must run in **this item's own worktree** (`cli._ext_done_root`: cwd = `worktree_dir(id)` and origin = registered remote): commit ids / HEAD are checked against that repo's origin/main
   (`donelanded.check`); knowledge receipt = pointing to a **committed** file in that worktree's HEAD, or 「无新知识 — 理由」 ("no new knowledge — reason") (`receipt_problem`). Gideon's findings / graph / dev-review receipts don't apply; requirements merged in by dedup must still be answered one by one, the prompt carries them (`backlog-dedup.md`).
5. Verification (`_verify_core`): tree / landed look at the worktree (that repo's origin/main); service version gate, dev-review, review debt and domain landing fallback don't apply; failure takes the usual repair rounds.
6. Wrap-up: delete worktree and branch; ⛔ **never fast-forward the main clone** (local_llm's main clone is the running code); ⛔ no self-repair (criteria / deploy steps belong to the Gideon repo) → unverified goes straight to a person.

## Releases and the public repo

The session does it (release steps in each repo's `REVIEW_GUIDE.md`): `CHANGELOG.md` + `__version__` → `git push origin HEAD:main` (repo pre-push runs the full suite) → `git push origin vX.Y.Z` (pre-push checks version / tag on remote main). ⛔ `--no-verify`.
- Account pool: installed on friday, `deploy upgrade` itself, callers pin by tag; if a pool release changes the interface Gideon files a follow-up as caller. **Putting the pool live = a Gideon ops action** (back up `registry.json` → track the new tag →
  `deploy upgrade` → check version / `registry check` / the two Claude accounts, stop and tell Alex on any failure), not part of this dispatch; `registry.json` belongs to dev-harness before the switchover day (⛔ no writes).
- local_llm: friday pulls new versions with local_llm's **own timer**; Gideon installs no clone on friday and restarts no service.
- Public repo: **hard gate before dispatch** `approval_problem`: refuse unless the item record holds 「Alex 同意推」 (Alex approves pushing) — written by the main session / Alex before dispatch and judged by code, ⛔ not by prompt; plus **not pushed by default** (`PUSH_PUBLIC`, in all three prompts): without explicit approval, a local commit is enough + `backlog block`; ⛔ no company names / work content / family information / credentials / item ids; the repo's own leak gate (`.harness/leakscan.json`) runs in pre-push.
- Division: account matters (switching, cooldown, quota, credentials) belong to the pool repo; which provider, model and order is decided by the caller (Gideon `models.toml` / `engine_prefs.toml`), the pool just picks accounts in the given order.

## Off-the-shelf evaluation

Candidates: (1) dev-harness's `lib/extrepos.py` + `autodev-dispatch` (bound to dev-harness's brain / expert cards / `require-ext-repo-gates`, cannot be depended on once dormant); (2) a dispatcher per repo (three copies, no backlog DB);
(3) an external-repo branch in the Gideon dispatcher (reuses worktree / relay / pool / verification / backlog). dev-harness's contract list is borrowed as `extrepo.contract_*`.
Maintenance: own code, no external dependency. License: own repos. Security: credentials never enter prompts / logs; the public leak gate is the repo's own pre-push, not bypassed by Gideon.
Conclusion: build an external-repo branch in the dispatcher: it rides on what exists and does not depend on dev-harness tools.

## Source of truth and periodic checks

Repo list = `config/extrepos.toml`, experts = `config/experts.toml`, repo discipline = each repo's own AGENTS.md / REVIEW_GUIDE.md (not copied). Clone path / remote / marker changes → edit the registry; `tests/test_extrepo.py` reconciles registry ↔ experts.

## Deriving changing facts

Whether dev-harness has work in flight = computed live (`legacy_prefix*` worktree dirty / unpushed / HEAD just moved), no "handed over" record; after the handover (dev-harness says "registry.json is yours from today") clear `legacy_prefix`. Whether a repo qualifies = checked before each dispatch, not cached.

## Agent fallback

The session is a dev session (not a one-off runner call); rate limits go through relay's pool switching / sleeping; external-repo items are Claude only, so with all Claude accounts unavailable they are postponed (the queue stops too; don't put them at the head), not downgraded to codex / agy. Unverified goes to a person.

## What may change / failure handling

Adding a repo = one registry row + a `mode=external` expert + knowledge cards (no collector / feature card). Contract changes: edit `CONTRACT_*`. Refusal reasons are in Outcome.detail (contract / in flight / setup / push gate / no main clone);
a session crashing mid-way → the worktree stays, `dispatch run <id>` reuses it; ⛔ never `--force` delete a worktree with changes. `diskclean` doesn't recognize external-repo worktrees (only reports them), clean leftovers with `dispatch clean <id>`;
`backlog unblock` looks for commits only on Gideon branches, so auto-closing "waiting for live test" external items needs a manual done. Tests: `tests/test_extrepo.py` (real bare git repos + fake claude).
