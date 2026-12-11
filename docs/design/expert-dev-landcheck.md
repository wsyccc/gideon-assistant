# Domain dev gate backstop: dispatch verification checks ownership on the landed diff

> Feature card `docs/features/expert-dev.md`; logic in `src/gideon/dev/landcheck.py`, wired in `src/gideon/dev/dispatch.py`
> (`_session` records the start reading, `verify` -> `_owner_problems`, `_heal` -> `_hold_foreign`), `selfheal.decide` (`FOREIGN`).
> Ownership rules themselves: criteria 3 / 3a in `expert-dev.md` and `expert-dev-gate-files.md`.

## Why

When a domain dev session writes files, hooks (`hooks.coord_gate` -> `devmode.foreign_files`) can only recognize write targets on a best-effort
basis: script files (`python x.py`), `git -C $var`, committing in another clone and pushing are invisible to pre-bash, and the checks run in
the session's own worktree. The dispatcher runs outside the session, where the session can't tamper with it: it ignores *how* things were
written and only looks at **what landed on origin/main**.

## Flow

1. **Start reading** (`Checker.snapshot`): before `_session` starts a domain dev session (not gideon-dev, not ops), it reads
   `refs/remotes/origin/main` in the worktree (freshly fetched) and the origin remote config (`remote.origin.*` / `url.*`), kept in the
   dispatcher's **process memory** (`Dispatcher._lands`, unreachable by the session); cleared only after verification passes / hand-off to the
   main session -- if verification didn't happen (close-out fetch failed, session record missing), re-dispatch in this process reuses the reading
   (otherwise changes pushed in the previous round would fall before the new base).
2. **Verify** (after the existing checks, using the origin/main just fetched by `tree_problems`): the window is the **net diff** base..current
   origin/main (`--no-renames`: rename = delete old + add new, both judged; content smuggled in merge commits is in the net diff too).
3. **Ownership**: the same `devmode.foreign_files`, but feature cards are read from the **base tree** (adding overlapping cards, changing a card's
   expert or deleting cards inside the window has no effect); only **paths newly added in the window** honour claims by the end version of cards
   (`_new_claims`, matching the hook: a new file named by one's own card is one's own); cards changed / deleted / added in the window
   that change ownership of paths owned by others at start (to the session / to a third party / to no card) -> the card itself is a hit
   (`_card_changes`; otherwise the next round's base would be that version), body-only edits don't count; unreadable end cards -> all changed cards
   are undecidable. Shared registries per entry: "current" = base content, "after" = end content. Generated files (`.claude/agents/`,
   `.agents/agents/`): the end content must equal what `gen.agent_files(end tree)` computes in this process -> derived files pass (`gen` rewrites
   index packs after one's own capability entries change); mismatch = hand edits -> blocked.
4. **Hits**: the failure `foreign_landed` is listed first and the result is always `blocked`, with no repair round (the session can't fix it and
   shouldn't be trusted to); `selfheal.decide` hands off before any other classification (kind `FOREIGN`): park, set the **main** item to blocked
   (if the session marked it done it must be reopened first: re-park with the post-reopen count **before** reopening, so a failed block write / a
   process exit between the two steps can't let the queue re-dispatch; a failed reopen blocks once more, and the main session can name it with
   `dispatch run <id>` after reopening; in file mode the worktree copy only follows the reopen); the block reason starts with 「主会话:」 and lists
   files, ownership and the commits in the window touching them; ⛔ no push to the owner, not in queue summaries (not even when stopping the queue,
   `_foreign`), not a consecutive failure (`_edge`); events `foreign_landed` / `heal_hold_foreign`. If writing fails -> a `_handoff` note.
5. **Main-session handling**: changed by this item's session -> revert (split the intended work off to the owning expert) then `backlog reopen`;
   pushed concurrently by someone else -> just reopen; re-dispatch computes the window from the new origin/main.

## Boundaries

- **Block rather than guess**: concurrent commits by others in the window are ⛔ not excluded by message / reflog / author (sessions can fake
  those); they are judged the same; the report lists commit titles so the main session recognizes them. Cost: a concurrent change to a gate file
  causes one false block (handed to the main session to reopen, the owner isn't bothered).
- **Undecidable = hit**: no start reading, git failure, base not an ancestor of the end (force push / rewritten history), remote config changed
  during the session (the fetched origin/main could be a fake the session pointed at), unreadable trees, unreadable / missing hard-gate cards in
  the base version, checker exceptions -> "undecidable", also handed to the main session.
- **Reading trees runs nothing from the repo**: only `ls-tree -r -z` + `cat-file --batch` read raw blobs into a temp dir (⛔ no archive / checkout,
  which would apply session-controlled `.gitattributes` export-ignore / filters); only feature cards, config/ and generated files get content, the
  rest are empty placeholders; paths with `..` / `.git` segments -> undecidable. git always uses `--no-replace-objects` (a session could create
  `refs/replace/*` in the shared .git to swap the end commit), diffs use `--ignore-submodules=none`, commit listing uses `:(literal)` pathspecs;
  only regular files (mode 100644/100755) can be derived generated files, symlinks are blocked; non-UTF-8 file names appear as `\xNN` in messages
  (otherwise writing the event log would raise). `gen.agent_files` doesn't import capability handlers.

## Build vs. buy

- Candidates: GitHub branch protection / CODEOWNERS, server-side pre-receive hooks (Enterprise only, paid), more in-session hook hardening.
- Maintenance / license / security: all sessions push to main as the owner without PRs, so CODEOWNERS can't tell sessions apart; in-session hooks are session-modifiable.
- Conclusion: build -- the ownership rules already exist in `devmode`; re-running them on the landed diff outside the session is a few hundred lines, no dependencies, no cost.

## Source of truth and periodic review

Source of truth = commits landed on origin/main + the feature cards / registries at start; checked once per domain dev item at verification, no separate scheduled job.

## How changing facts are derived

Ownership isn't hard-coded: computed from feature-card `paths` / `tests` and `devmode.GATE_*`; new gate cards take effect by joining `GATE_CARDS`.

## Agent fallback

No model: undecidable cases are always hits handed to the main session (human or owner-level); ⛔ models never judge ownership.

## What will change / what to do on errors

- The start reading lives only in dispatcher memory: lost on process restart / re-dispatch from another process (next tick); re-dispatch starts from
  the new origin/main, so changes pushed in the previous round fall outside the new window. git yields literal paths; `foreign_files(literal=True)`
  doesn't fold wildcards.
- ops sessions (in the main checkout) aren't checked.
- Only "what landed" is checked; the hook layer is unchanged; the repo config used by the close-out fetch is session-modifiable, so the fingerprint only covers remote.origin.* / url.*.
- Dependent open items get blocked via `_propagate_blocked_deps`; after a false block reopen them too.

## Tests and measurements

- `tests/test_landcheck.py` (real git: temp bare repo + clone): forbidden landings blocked, own changes and derived generated files allowed, unreadable states undecidable.
- `tests/test_dispatch.py::test_land_*` (hand-off, parking, no push, queue behaviour, real-git replay); `tests/test_selfheal_route.py::test_foreign_landed_always_hands_off_to_main_session`.
- Measured: progress.md
