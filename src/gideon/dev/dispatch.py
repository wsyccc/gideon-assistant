# -*- coding: utf-8 -*-
"""Dispatch: hand one backlog item to a **gideon-dev session started inside the Gideon repo** and let it run unattended; one at a time.

    bin/gideon-dev dispatch next                  # read-only: who the queue would dispatch next
    bin/gideon-dev dispatch run <id>              # dispatch one item in the foreground (explicitly named; auto not required)
    bin/gideon-dev dispatch queue [--max N]       # foreground: dispatch open auto items by priority; a failure is marked blocked and the queue moves on; stops after 3 consecutive failures
    bin/gideon-dev dispatch start (<id> | --queue) [--max N]   # same, in the background
    bin/gideon-dev dispatch status                # what is running, recent results
    bin/gideon-dev dispatch tick [--max N]        # for the scheduler: idle, auto items exist, enough memory, an account is free, cross-host lock free -> start the queue in the background
    bin/gideon-dev dispatch drain [--off]         # drain: finish the current item and stop; tick will not restart it (handover / maintenance)

## Why this is code
A sub-agent spawned from another repo cannot see `.claude/agents/gideon-*` and never passes this repo's rules write
gate; "required reading" would only be a request in the task text. Expert definitions and hooks load only when the
**session's start directory is this repo**, so dispatch must start a fresh session in (a worktree of) this repo
(`claude -p --agent gideon-dev`). This module guarantees that instead of relying on memory.

## Rules (all enforced here)
- **One at a time**: flock on `<state dir>/dispatch/dispatch.lock`; a second dispatch is refused (`start` checks before backgrounding).
- **Who does it** (`agent_for`): a domain expert writes its own domain code (item expert is a domain expert and owns all attached
  cards); generic / cross-domain / shared code -> `gideon-dev`; kind=ops -> the domain expert, read-only investigation. Rule: `devmode.agent_for_item`.
- **Separate worktree**: each item gets a git worktree outside the repo at `<state dir>/worktrees/<id>` (branch `dispatch/<id>`,
  cut from origin/main); the session runs, commits and `git push origin HEAD:main` there. After verification the worktree and
  branch are removed and the main worktree is fast-forwarded if possible. Uncommitted changes in the main worktree (main
  session, owner) **do not affect** dispatch or verification. A worktree that failed verification is kept for inspection
  and reused on the next dispatch of the same item.
- **Before starting**: `git fetch` succeeds and the worktree can be created (a leftover branch with unmerged commits -> refuse, never overwrite).
  The dispatcher itself **never writes to the repo** (who/session/result are recorded in the state dir only).
- **Session failed to start** (`claude -p` fails / no session file): record `unverified` and return; never enter relay (it would wait forever for the session file).
- **Rate limited**: handed to relay (same rules; zero requests while waiting, sleep until reset, then `--resume`). The session carries
  `GIDEON_DISPATCH_SESSION`, so its own `relay start` is a no-op; if another relay holds the lock (already running) -> wait for it to end or for a marker; never treat that as the end and verify.
- **What counts as done**: a done marker is not enough; read back (inside its worktree): item status done, evidence present,
  worktree clean, HEAD on origin/main (`pushgate.check_landed` = `bin/gideon-dev landed`; undecidable -> git failure). Each failed check is a `Problem` (not done / no live test / dirty tree / not on origin).
- **Domain dev gate backstop** (rule in `landcheck.py`): a domain expert's dev session records origin/main at start; verification runs
  `devmode.foreign_files` on the net landed change against the feature cards as of start; anything it does not own -> `foreign_landed`, result blocked, item blocked, handed to the main session
  (`selfheal` hands off directly; no owner push, no re-dispatch). gideon-dev / ops sessions are not checked.
- **Self-repair on failed verification** (design decision: a stuck or failed item should be root-caused and continued, not stopped):
  the session wrote done but verification failed -> **resume the same session** via relay with the failed checks (no new session; the prompt says not to repeat side effects),
  re-verify after each round, up to `max_repairs` rounds; still failing / session blocks itself / not repairable (session never started, relay says stuck) ->
  mark blocked in the state dir (the queue will not pick it up again; `dispatch run <id>` re-dispatches and clears it) + Bark, **and move on to the next item**.
- **When the queue stops**: after `MAX_CONSECUTIVE_FAILS` consecutive non-verified items (usually a broken environment such as fetch / login); one Bark push.
- At the end (queue finished or stopped) a quiet Bark push goes to the owner.

## Always-on server (design decision: a laptop that sleeps cannot host the queue)
- **Cross-host single flight**: besides the local flock, take an advisory lock in the NAS gideon DB (`dblock.py`; DB mode only); not acquired = another host is dispatching -> refused
  with the holder; DB unreachable -> refused (never fall back to a local-only lock). Before each item confirm the lock is still held (connection lost = lock released -> stop the queue).
- **Scheduled start**: the server's `dispatch-queue` service (config/services.toml) runs `dispatch tick`: drained / running / no auto items / low memory /
  all accounts cooling / cross-host lock taken -> log one line and exit; otherwise start `dispatch queue` in the background.
- **Managed accounts** (`MANAGED_AUTH_HOSTS`): sessions use the Claude setup-token from the NAS source of truth (`agents.claude.SessionAuth`, same source /
  cooldown / order as runner tier 3), fixed config dir `claude-home/dispatch`; on rate limit relay cools the current account, switches, or sleeps until the earliest thaw; if all are cooling the queue sleeps before dispatching.
- **Memory guard**: before each item, free memory < `MIN_FREE_MB` -> defer (logged to `dispatch/events.jsonl`; the queue ends there, not a failure; next tick retries).
- **Reload after pulling new code**: the queue process is long-lived, so after `src/gideon/` changes it still runs old code in memory.
  When autosync pulls commits that touch dispatch's dependencies (`deploy.dispatch_code_changed`) -> `request_reload()`:
  if the queue is busy it only does `set_drain(True, RELOAD_NOTE)` (never kills the running session); the queue exits after the current item; at the start of `tick()`
  `_release_reload_if_idle()` sees the drain carries this note and the queue has exited -> clears it and resumes (a fresh process, so new code).
  Queue not running -> nothing to do. A manual `dispatch drain` does not carry this note and is never touched by this logic.

## Engine (rule: `devengine.choose`; see docs/design/codex-dev.md)
- `--engine auto|claude|codex` (CLI / tick default auto; env `GIDEON_DEV_ENGINE`): auto = every managed Claude account at >= 90% of its weekly quota
  or all cooling -> codex (codex not ready -> still claude); ops items always use claude; each item records `engine_choice`, and `history.jsonl` carries `engine`.
- codex: `codexdev.CodexSession` (own CODEX_HOME, managed accounts, `codex exec` / `exec resume`) + a one-time dev credential
  (`devcred.py`, which hooks use to recognize a dev session); relay watches it with the same rules (`Relay.codex`).

Why not `gideon.agents.runner`: runner means "use a model to do one thing and get a structured result"; this starts a **dev session**
that must load Claude Code's expert definitions and the rules write gate hooks (Codex engine: `.codex/hooks.json` + dev credential), so, like relay, it is listed in
`tests/test_agent_gate.py` ALLOW.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable

from .. import config as C
from . import backlog as B
from . import backlogdb as BD
from . import dblock as DL
from . import devengine as DE
from . import devmode as DM
from . import knowledgereceipt as KR
from . import landcheck as LC
from . import pushgate as P
from . import quota as Q
from . import relay as R
from . import selfheal as SH

AGENT = B.DEV_EXPERT             # single source of truth in backlog.py (also the default of Item.expert)
OPS_KIND = B.OPS_KIND             # same; kind=ops items go to the item's domain expert (investigation / ops), not gideon-dev

DEV_TIER = "dev"                  # tier claude.dev: which model dispatch sessions use


def dev_session_tier() -> tuple[str, str]:
    """(`--model`, `--effort`) for dispatch sessions = tier table claude.dev (DB -> local cache -> seed; warns on stderr when the DB is unreadable;
    effort is xhigh, not max). Tier missing (seed row deleted) -> two empty strings = pass neither, with a warning; never refuse to dispatch because of it."""
    from ..agents.modeltiers import ModelTierError, resolve
    try:
        t = resolve("claude", DEV_TIER)
        return t.model, t.effort
    except ModelTierError as e:
        print(f"⚠ dispatch: {e}; this session runs without --model / --effort", file=sys.stderr)
        return "", ""


def dev_session_model() -> str:
    return dev_session_tier()[0]


def codex_session_tier() -> tuple[str, str]:
    """(`-m`, effort) for Codex dev sessions = tier table codex.dev (seed gpt-6.2-sol / xhigh).
    Tier missing -> fall back to codex.default with a warning; codex always passes -m explicitly, so only both missing yields empty strings."""
    from ..agents.modeltiers import ModelTierError, resolve
    for purpose in (DEV_TIER, "default"):
        try:
            t = resolve("codex", purpose)
            if t.model:
                return t.model, t.effort
        except ModelTierError as e:
            print(f"⚠ dispatch:{e}", file=sys.stderr)
    return "", ""


#: Codex dev credential lifetime = per-round cap + this much (renewed before each round; no codex process between rounds, so expiry then is harmless)
CRED_SLACK_S = 3600
#: Extra instructions for Codex sessions (PROMPT is identical for every expert; engine differences are only added here)
CODEX_NOTE = """

## You are running in Codex (engine codex)
- Read required files with `cat <file>` in full (the hook records a full read receipt from the output; `sed -n 1,80p` reads only a part and does not count), or
  `bin/gideon-dev rules read --session "$CODEX_THREAD_ID" <files…>` / `bin/gideon-dev context --session "$CODEX_THREAD_ID" --files <files to change…>`.
- There is no Agent tool: anything above that says "consult a sub-agent", do yourself by reading docs / code; write code with apply_patch as usual.
- Finish with the relay done / block commands given above (--session is the session id given above, NOT CODEX_THREAD_ID)."""


def agent_for(it: B.Item, cards=None) -> str:
    """Who handles this item (rule lives only in `devmode.agent_for_item`): ops -> the item's domain expert (writes no code,
    OPS_PROMPT); other kinds: item expert is a domain expert that owns every attached feature card -> it writes its own domain code (dev session);
    expert is gideon-dev / cards owned by others are attached (cross-domain, shared code) / cards unrecognized -> gideon-dev. `backlog.validate`
    already requires `expert` to be registered, and ops items may not leave expert as gideon-dev."""
    return DM.agent_for_item(it, cards)


def knowledge_expert(it: B.Item) -> str:
    """Whose knowledge/ the knowledge receipt belongs in: written by a domain expert -> that expert; done by gideon-dev -> the item expert (as is).
    Used by both the prompt (`prompt`) and verification (`verify`'s NO_KNOWLEDGE), so there is one rule, not two."""
    agent = agent_for(it)
    return agent if agent != AGENT else it.expert


VERIFIED, UNVERIFIED, BLOCKED, REFUSED, DEFERRED = "verified", "unverified", "blocked", "refused", "deferred"
LOCK = "dispatch.lock"
DRAIN = "drain"                 # this file in the state dir = drain: the queue stops after the current item, tick does not start it
MIN_FREE_MB = 800               # minimum free memory before starting a session (server has 3.8G; one claude session + full pre-push needs a few hundred MB)
#: On these hosts sessions use managed accounts from the NAS source of truth (SessionAuth); other hosts use the account logged in under config_dir
MANAGED_AUTH_HOSTS = frozenset({"server"})
MAX_REPAIRS = 2                 # max rounds of resuming the same session to repair a failed verification
MAX_CONSECUTIVE_FAILS = 3       # the queue stops after this many consecutive non-verified items
#: Account / engine broken (relay `fault`): re-dispatch the same item with another account / engine at most this many times; exhausted = no usable account right now,
#: item goes back to open, never parked, never pushed to the owner (account issues are reported once by the breaker)
ACCOUNT_RETRY_MAX = 3
#: Trip the breaker after this many consecutive items hit the same fault identity (account fault = engine:account:kind; self-heal human fault = fault fingerprint minus item id): stop dispatching + DM the owner once
BREAKER_STREAK = 2
#: Marker written into the drain file when the breaker trips (cleared by `dispatch resume` / coordinator `queue.resume`; autosync's auto-clear only honours RELOAD_NOTE, not this)
#: The value is Chinese because other modules and tests match it.
BREAKER_NOTE = "熔断"

# Verification problem kinds (Problem.kind); REPAIRABLE = fixable by resuming the session
NOT_DONE, NO_EVIDENCE, DIRTY, NOT_PUSHED, GIT_ERROR = "not_done", "no_evidence", "dirty", "not_pushed", "git_error"
NO_DEPLOY = "service_stale"       # a local long-running service still runs an old version (rule: service_version_problem)
NO_REVIEW = "review_blockers"     # unfixed high/medium review findings (rule: review.gate_problem)
NO_KNOWLEDGE = "no_knowledge"     # missing knowledge receipt (rule: knowledgereceipt.receipt_problem)
NO_OWNER = SH.FOREIGN             # a domain session landed changes it does not own (rule: landcheck); not repairable, handed to the main session
REPAIRABLE = frozenset({NOT_DONE, NO_EVIDENCE, NO_KNOWLEDGE, NO_REVIEW, DIRTY, NOT_PUSHED})
# Problem labels stay Chinese: selfheal.CONSEQ_LABELS parses them out of verdict text, and they are shown to the owner.
KIND_LABEL = {NOT_DONE: "未 done", NO_EVIDENCE: "缺实测", NO_KNOWLEDGE: "缺知识回执", NO_REVIEW: "review 有未修 high/medium", DIRTY: "工作树脏", NOT_PUSHED: "未在 origin",
              GIT_ERROR: "git 失败", NO_OWNER: "落地改动不归它"}
# Whether the "实测:" (live test) section qualifies has exactly one rule: backlog.live_test_problem (also used by backlog done to refuse)


FIX_HINT = {
    NOT_DONE: "Once it is really done: `bin/gideon-dev backlog done {id} --evidence '…'`, then commit and push",
    NO_EVIDENCE: ("The evidence needs a 「实测:」 (live test) section (result of running it where it really runs; if a live test is truly impossible write 「实测: n/a — <reason>」): "
                  "`bin/gideon-dev backlog reopen {id}` then `backlog done {id} --evidence '…;实测:…'`, then commit and push"),
    NO_KNOWLEDGE: ("The evidence needs a 「知识:」 (knowledge) receipt (write / update a card under knowledge/<expert>/, or 「知识: 无新知识 — <reason>」): "
                   "write the card first, then `bin/gideon-dev backlog reopen {id}` + `backlog done {id} --evidence '…;实测:…;知识:…'`"),
    DIRTY: "Commit the changes you want (revert the ones you do not), then push",
    NOT_PUSHED: ("`git pull --rebase origin main` then `git push origin HEAD:main` (if pre-push is red, fix the error itself; never --no-verify); "
                 "it only counts once `bin/gideon-dev landed HEAD` returns rc 0"),
    GIT_ERROR: "",
}
#: Fix hints for ops items (no worktree, nothing to push); only NOT_DONE / NO_EVIDENCE can occur (tree=[], ops does not check the git tree).
OPS_FIX_HINT = {
    NO_KNOWLEDGE: ("The evidence needs a 「知识:」 (knowledge) receipt (write / update a card under knowledge/<expert>/, or 「知识: 无新知识 — <reason>」): "
                   "write the card first, then `bin/gideon-dev backlog reopen {id}` + `backlog done {id} --evidence '…;实测:…;知识:…'`"),
    NOT_DONE: "Once it is really done: `bin/gideon-dev backlog done {id} --evidence '…'`",
    NO_EVIDENCE: ("The evidence needs a 「实测:」 (live test) section (result of running it where it really runs; if a live test is truly impossible write 「实测: n/a — <reason>」): "
                  "`bin/gideon-dev backlog reopen {id}` then `backlog done {id} --evidence '…;实测:…'`"),
}


def _fix_hint(kind: str, ops: bool) -> str:
    return OPS_FIX_HINT.get(kind, "") if ops and kind in OPS_FIX_HINT else FIX_HINT[kind]


CONTINUE_PROMPT = (
    "[gideon-dev dispatch auto-resume] You are working on backlog item {id} (separate worktree; push with git push origin HEAD:main). "
    "The previous round stopped (rate limit / interruption / no closing marker written). "
    "First check progress (git status, `bin/gideon-dev backlog show {id}`), then finish; do not repeat side effects that already happened. "
    "When done: `bin/gideon-dev backlog done {id} --evidence '…'`, commit and push, then run: {done_cmd}\n"
    "Needs the owner: `bin/gideon-dev backlog block {id} --text '…'`, commit and push, then run: {block_cmd}"
)

REPAIR_PROMPT = (
    "[gideon-dev dispatch verification failed · repair round {n}/{max}] You are working on backlog item {id} (separate worktree; push with git push origin HEAD:main). "
    "You wrote the closing marker, but dispatch's read-back verification failed. Failed checks:\n{problems}\n"
    "First find out why (git status, git log origin/main..HEAD, `bin/gideon-dev backlog show {id}`) and fix only these; "
    "never redo side effects that already happened (pushed commits, sent notifications, changed remote config). "
    "When fixed, run: {done_cmd}\n"
    "If it needs the owner or cannot be fixed: `bin/gideon-dev backlog block {id} --text '…'`, commit and push, then run: {block_cmd}"
)

HEAL_REVIEW_PROMPT = """

## [Self-heal: keep fixing + re-review] (dispatch re-dispatched automatically; the previous round did not close)
Previous verification failed: {detail}
The code / branch / worktree for this item are still there. Start with `git log origin/main..HEAD` to see what is done, **fix only the remaining high/medium**,
commit -> rerun `bin/gideon-dev review` -> no high/medium left -> `backlog done {id}`. Each round must land a new commit and the unfixed count must drop,
otherwise dispatch judges it "not converging", stops self-healing and reports to the owner.
"""

HEAL_DEPLOY_PROMPT = """

## [Self-heal: deploy steps already done] (dispatch re-dispatched automatically)
Dispatch ran the closing deploy steps itself and the read-back passed: {what}. You do not need to redo them; if regenerated artifacts are mentioned, commit and push them first; then check and `backlog done {id}` (evidence still needs the 「实测:」 and 「知识:」 sections).
"""

HEAL_FIX_PROMPT = """

## [Self-heal: main-session blocker handled by the fix session] (dispatch re-dispatched automatically)
Last round you blocked on something the main session can do; dispatch handed it to the fix session, which finished and read back: {conclusion} (evidence: {evidence}).
First confirm it really took effect, then finish the rest of this item; never redo the side effects it already performed.
"""

HEAL_PROCESS_PROMPT = """

## [Self-heal: stuck on a dev-process gate, keep fixing] (dispatch re-dispatched automatically; this class is never reported to the owner)
{note}. Design decision: a process gate that detects a problem means keep fixing, not stop. Previous round, verbatim:
{detail}
Follow each gate's proper path, then close (the refusal text says what is missing; do that):
{hints}
Block again only if still stuck: say which gate and quote the refusal; never phrase it as something the owner must do (only real login / authorization / physical action / product decisions are).
"""

#: Process gate -> proper path (used by HEAL_PROCESS_PROMPT; keys = gate names in selfheal.PROCESS_GATES, reconciled by tests/test_selfheal_process.py)
PROCESS_HINT = {
    "dev-review 计轮": ("Keep fixing the fixable high/medium findings and commit; rerun `bin/gideon-dev review` (it does not review the staging area; do not commit during a review; a segment only counts once fully reviewed; "
                      "if the default base was truncated / the reason it did not count gives the segment start, use `--base <segment start>`). After 3 rounds, record each remaining finding with "
                      "`bin/gideon-dev backlog add` as a follow-up item"),
    "backlog defer 被拒": ("`bin/gideon-dev backlog defer <follow-up id> --blocker <index|all>` (without --blocker it lists indexes); "
                         "if the refusal says rounds are missing / the follow-up is wrong, fix that; the item's section in progress.md must name every follow-up id"),
    "done 闸不放": "Supply what the `backlog done` refusal asks for (live test section, knowledge receipt, review clearance, follow-up ids in progress.md), then done",
    SH.NOT_PUSHED: ("`git pull --rebase origin main` then `git push origin HEAD:main`; whether it landed is decided only by "
                    "`bin/gideon-dev landed HEAD` (rc 0 = on origin/main; rc 1 = not pushed, push it; rc 2 = undecidable, never re-push); "
                    "rc 75 = pre-push lock wait timed out, push again later"),
    "pre-push 没过": "Read the tail of the pre-push output: a real failure -> fix until green; flaky -> rerun that one test to confirm, then push; never --no-verify",
}
#: Items without their own worktree (ops items run in the main worktree): never suggest pull / push for "not pushed" -- it would push other items' local commits too
PROCESS_HINT_SHARED_TREE = {
    SH.NOT_PUSHED: "This item has no separate worktree (it runs in the main worktree): never pull / push yourself (it would push other items' local commits too); "
                   "block and state which commits are unpushed, for the main session to check",
}

ACCOUNT_SWITCH_PROMPT = """

## [Resume on a new account] (dispatch re-dispatched automatically)
The previous session stopped before finishing because the model account / engine failed ({why}); this is not a problem with the item. A new session was started on another account / engine:
first look at the existing changes and commits in the worktree (`git status`, `git log origin/main..HEAD`), then finish {id} and close it out.
"""

HEAL_GENERIC_PROMPT = """

## [Self-heal: one more round] (dispatch re-dispatched automatically)
The previous round did not close: {detail}
Finish {id} and close it out.
"""

#: The only identity-specific part of the dev prompt (design decision: the dev prompt is identical for gideon-dev and domain experts except for this part).
#: `tests/test_devmode.py` locks it: both renderings are identical once this part and the identity name are removed.
DOMAIN_STEP = {
    "dev": "For domain questions you may consult the `{expert}` sub-agent (read-only); ",
    "domain": ("You are this item's domain expert: change only code whose feature card has expert={expert} (the write gate maps path -> feature card -> card's expert); "
               "to touch shared code (dispatcher, gates, runner, shared libraries) or another expert's code, split it out with `bin/gideon-dev backlog add --title '…' --kind feature "
               "--expert <owner> --auto` and name the new item id in the evidence; "),
}


# Session prompts are agent-facing (English). The quoted markers 「实测:」「知识:」「主会话:」「等实测:」 stay Chinese:
# backlog / knowledgereceipt / selfheal parse them out of the evidence and block text.
PROMPT = """You are {agent}, sent by `gideon-dev dispatch` to work on one backlog item **unattended**. Alex is not around; do not wait for replies.

## Working directory: a separate git worktree
You are in `{worktree}` (branch `{branch}`, cut from origin/main), not the main repo {root}. Change and commit only here;
never touch the main repo's worktree (it may hold other people's uncommitted changes), never git stash. Push: `git push origin HEAD:main`;
if rejected (someone pushed first), `git pull --rebase origin main` and push again. Whether it landed is decided only by `bin/gideon-dev landed HEAD` (rc 0 = on origin/main;
rc 2 = undecidable, never treat it as "not pushed" and re-push); never use the push command's exit code as the verdict; waiting in the pre-push queue is normal (another session is running the full suite);
rc 75 = waited too long, push again later; blocked by push-hold = Alex asked not to push yet: never clear it yourself; push only the part before it, as the message says, or block and ask him.

## Backlog item {id} ({priority}, {kind}, domain expert {expert})
{title}

Acceptance criteria:
{acceptance}

Notes: {notes}

Recent log:
{log}

## How to work
1. First `bin/gideon-dev backlog start {id}` (the backlog lives in the NAS DB; backlog commands write the DB directly, nothing to commit). Read the dev discipline `docs/dev/dev-discipline.md` first (shared by gideon-dev and every domain expert), then follow the start-up order in AGENTS.md (progress.md, REVIEW_GUIDE.md, `bin/gideon-dev rules context --files …`, knowledge recall).
2. {domain_step}You write the code, tests and docs. When starting a sub-agent, pass `"run_in_background": false` explicitly in the Agent input and wait for it synchronously (background dispatch is blocked in headless mode). Any code that uses a model goes through gideon.agents.runner.
3. Close out per the definition of done in REVIEW_GUIDE: tests, docs, required on-device verification and deployment, progress.md, commit and push (pre-push green).
   **Size**: if you expect to touch >40 files, split first: `backlog add` several follow-up items, do only the first chunk here, and list the rest in the close-out.
   **dev-review at most 3 rounds**: issues still open after round 3 are not fixed in this item; record each with `backlog add` as a follow-up and list those ids in the done evidence.
   Dev-process gates (round counting / defer / done gate / push / pre-push) failing are not Alex's problem: follow the proper path in the refusal text (if still stuck, block and name the gate; dispatch re-dispatches automatically with the original text).
4. When done: `bin/gideon-dev backlog done {id} --evidence '<test names / commits>;实测:<result of running it where it really runs>;知识:knowledge/{expert}/<slug>.md'` (without a 「实测」 section verification fails; if a live test is truly impossible write 「实测: n/a — <reason>」;
   **always capture knowledge**: write / update one knowledge card for {expert} and point 「知识:」 at it; if there is truly nothing new write 「知识: 无新知识 — <reason>」; missing it fails verification), commit and push, then run
   {done_cmd}
5. If it needs Alex to decide or be present (it would notify Sam, changes production config irreversibly, needs him to tap something on a device), or it cannot be fixed:
   `bin/gideon-dev backlog block {id} --text '<where it is stuck, what he needs to do>'`, commit and push, then run
   {block_cmd}
   If the blocker is something the main session can do (switch config, ssh to change another host, add a background switch, unblock another item) -> start the block text with 「主会话:<what to do>」; dispatch hands it to the fix session without bothering Alex;
   code is live and only a real-world event is needed to accept it -> start with 「等实测:<what Alex should look at next time, one plain sentence>」 (e.g. 「等实测:下次充电时看一眼 Elsa 私信」), and do not report it as stuck.
6. Do only this item; do not touch other items, do not start dispatch again, never --no-verify. Dispatch reads back the item status, the worktree and origin/main to verify.
"""

#: ops items write no code: no worktree; the item's own domain expert session starts directly in the main checkout (read-only + capability calls).
#: Verification only checks item done/blocked + a valid 「实测:」 section (`backlog.live_test_problem`), not the git tree (no changes to collect).
OPS_CONTINUE_PROMPT = (
    "[gideon-dev dispatch auto-resume] You are {expert}, working on ops item {id} (no separate worktree; read-only repo + capability calls). "
    "The previous round stopped (rate limit / interruption / no closing marker written). "
    "First check progress (`bin/gideon-dev backlog show {id}`), then finish; do not repeat side effects that already happened (write capabilities already called, notifications already sent). "
    "When done: `bin/gideon-dev backlog done {id} --evidence '…'`, then run: {done_cmd}\n"
    "Needs Alex: `bin/gideon-dev backlog block {id} --text '…'`, then run: {block_cmd}"
)

OPS_REPAIR_PROMPT = (
    "[gideon-dev dispatch verification failed · repair round {n}/{max}] You are {expert}, working on ops item {id} "
    "(no separate worktree; read-only repo + capability calls). You wrote the closing marker, but dispatch's read-back verification failed. Failed checks:\n{problems}\n"
    "First find out why (`bin/gideon-dev backlog show {id}`) and fix only these; never redo side effects that already happened (write capabilities already called, notifications already sent). "
    "When fixed, run: {done_cmd}\n"
    "If it needs Alex or cannot be fixed: `bin/gideon-dev backlog block {id} --text '…'`, then run: {block_cmd}"
)

OPS_PROMPT = """You are {expert}, sent by `gideon-dev dispatch` to work on one ops item **unattended**. Alex is not around; do not wait for replies.

## Working directory: the repo's main checkout, no separate worktree
You are in `{root}` (main checkout; this item is not about writing code, so no isolated worktree is needed). Never use Edit/Write on repo files
(code directories such as src/services/tests/bin/githooks; the write gate also blocks non-gideon-dev sessions there); to inspect state call read capabilities,
to act call the write capabilities registered for your own domain (`bin/gideon run <capability>`); both go through the same account layer as `bin/gideon-dev ask`,
which you do not need to manage. Never use another expert's write capabilities or ssh to hosts managed by others to change them (the domain coordination gate blocks this and points to
`bin/gideon-dev ask <expert>`).

## Backlog item {id} ({priority}, {kind}, domain expert {expert})
{title}

Acceptance criteria:
{acceptance}

Notes: {notes}

Recent log:
{log}

## How to work
1. First `bin/gideon-dev backlog start {id}`. Read your own expert card and knowledge cards (`bin/gideon-dev knowledge recall <keywords> --expert {expert}`),
   then inspect state and call capabilities as needed for the investigation / operation.
2. When done: `bin/gideon-dev backlog done {id} --evidence '<how you checked / which capabilities you called>;实测:<what you really ran and saw>;知识:knowledge/{expert}/<slug>.md'`
   (without a 「实测」 section verification fails; if a live test is truly impossible write 「实测: n/a — <reason>」; **always capture knowledge**: write newly verified facts into a knowledge card for {expert} and point 「知识:」 at it;
   if there is nothing new write 「知识: 无新知识 — <reason>」; missing it fails verification), then run
   {done_cmd}
3. If this item actually needs code changes (repo src/services/tests/bin/githooks; the write gate will stop you from editing directly):
   open a new item for gideon-dev with `bin/gideon-dev backlog add --title '…' --kind feature --expert gideon-dev --auto`,
   cite the new item id in this ops item's evidence, then mark done as in step 2.
4. If it needs Alex to decide or be present, or cannot be done: `bin/gideon-dev backlog block {id} --text '<where it is stuck, what he needs to do>'`, then run
   {block_cmd}
5. Do only this item; do not touch other items, do not start dispatch again.
"""


#: Opening used when the dispatcher hands a blocker to the fix session (replaces the "Alex replied: fix it" sentence in fixsession)
FIX_INTRO = ("You are Gideon's fix session, with the same permissions as Alex's main session. An unattended dev session started by the dispatcher (gideon-dev dispatch) blocked backlog item {id} "
             "'{title}' on something the main session can do (its blocker text follows). Alex is not around: **find the root cause yourself, do it, and read back to confirm**; "
             "never reopen / done this item (the dispatcher reads your conclusion and re-dispatches it), never change repo code.")


def default_fixer(item_id: str, title: str, detail: str):
    """Start the fix session via runner (services/feishu_bot/fixsession.fix, registered as agent_uses fix-session). -> Fix | None."""
    import sys
    svc = str(C.REPO_ROOT / "services")
    if svc not in sys.path:
        sys.path.insert(0, svc)
    from feishu_bot import fixsession as FS
    return FS.fix("", detail, "(Alex is not around; this main-session blocker was handed to you automatically by the dispatcher)",
                  intro=FIX_INTRO.format(id=item_id, title=title or "?"))


def default_step(argv: list[str]) -> tuple[int, str]:
    """Run a self-heal deploy step (test injection point)."""
    p = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=900)
    return p.returncode, (p.stdout + p.stderr)[-400:]


def _retry_file() -> Path:
    return state_dir() / "heal" / "retry.json"


def _retry_load() -> dict:
    try:
        return json.loads(_retry_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def retry_set(item_id: str, at: str) -> None:
    d = _retry_load()
    d[item_id] = at
    _retry_file().parent.mkdir(parents=True, exist_ok=True)
    _retry_file().write_text(json.dumps(d), encoding="utf-8")


def retry_clear(item_id: str) -> None:
    d = _retry_load()
    if d.pop(item_id, None) is not None:
        _retry_file().write_text(json.dumps(d), encoding="utf-8")


def retry_waiting(now: datetime | None = None) -> set[str]:
    """Items whose backoff has not expired yet (next_item skips them first); read-only."""
    now = now or SH.now()
    out = set()
    for i, at in _retry_load().items():
        try:
            if datetime.fromisoformat(at) > now:
                out.add(i)
        except ValueError:
            continue
    return out


def order_file() -> Path:
    return state_dir() / "order.txt"


def order_ids() -> list[str]:
    """Human-set dispatch order (replaces the main session's q_runner.sh / queue.txt): one item id per line, # starts a comment. Unreadable = empty."""
    try:
        lines = order_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    ids = [ln.split("#")[0].strip() for ln in lines]
    return [i for i in ids if re.fullmatch(r"bl-[0-9a-f]{8}", i)]


_ORDER_HELD = threading.local()      # how many times this thread already holds order.lock (re-entrant within a thread, no self-deadlock)


@contextmanager
def order_lock():
    """Cross-process mutex for read-modify-write of order.txt (flock on order.lock). Every queue writer shares this one lock:
    `set_order` (dispatch order CLI) takes it itself; `coord.ops.queue_add` wraps its whole read-modify-write; re-entrant within a thread."""
    depth = getattr(_ORDER_HELD, "n", 0)
    if depth:
        _ORDER_HELD.n = depth + 1
        try:
            yield
        finally:
            _ORDER_HELD.n = depth
        return
    state_dir().mkdir(parents=True, exist_ok=True)
    with (state_dir() / "order.lock").open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        _ORDER_HELD.n = 1
        try:
            yield
        finally:
            _ORDER_HELD.n = 0
            fcntl.flock(fh, fcntl.LOCK_UN)


def set_order(ids: list[str]) -> None:
    """Rewrite order.txt as a whole: take order_lock, temp file + atomic rename (lock-free readers never see a partial file)."""
    with order_lock():
        f = order_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
        tmp.write_text("\n".join(ids) + "\n", encoding="utf-8")
        os.replace(tmp, f)


def send_daily_summary(ledger: SH.Ledger, *, hour_utc_min: int = 0) -> bool:
    """Self-heal successes / recoveries only go into the daily digest: one push per day when there are pending entries (sent marker by entry time, repeat calls do not resend). -> whether it pushed."""
    with ledger.lock("summary") as got:          # concurrent ticks never double-push or over-advance the watermark
        if not got:
            return False
        rows = ledger.daily_pending()
        day = SH.now().strftime("%Y-%m-%d")
        mark = ledger.dir / "summary.day"
        if not rows or (mark.exists() and mark.read_text().strip() == day):
            return False
        title, body = SH.daily_text(rows)
        if R.push_passive(title, body, category="dispatch"):
            return False
        ledger.daily_mark_sent(rows)
        mark.write_text(day, encoding="utf-8")
        return True


def flush_unsent(ledger: SH.Ledger) -> int:
    """Resend "needs Alex" notices that failed to push on the previous tick (marked reported only on success); -> number resent."""
    with ledger.lock("unsent") as got:
        if not got:
            return 0
        left, sent = [], 0
        for r in ledger.unsent_all():
            if R.push_passive(r["head"], r["body"], category="dispatch"):
                left.append(r)
            else:
                sent += 1
                if r.get("fid"):
                    ledger.mark_reported(r["fid"])
        if sent:
            ledger.unsent_set(left)
        return sent


def state_dir() -> Path:
    return R.state_root().parent / "dispatch"


def worktree_dir(item_id: str) -> Path:
    """Outside the repo: Claude Code finds project config by the start directory, and a worktree outside the repo still loads this repo's .claude/ (it is checked out)."""
    return R.state_root().parent / "worktrees" / item_id


def branch_of(item_id: str) -> str:
    return f"dispatch/{item_id}"


def default_git(root: Path, *args: str) -> tuple[int, str]:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return p.returncode, (p.stdout + p.stderr).rstrip()   # strip the tail only: leading spaces on the first porcelain line matter


@dataclass(frozen=True)
class Problem:
    kind: str                 # NOT_DONE / NO_EVIDENCE / DIRTY / NOT_PUSHED / GIT_ERROR
    text: str

    def line(self) -> str:
        return f"{KIND_LABEL.get(self.kind, self.kind)}:{self.text}"


@dataclass
class Verdict:
    result: str
    detail: str = ""
    problems: list[Problem] = field(default_factory=list)

    @property
    def repairable(self) -> bool:
        return self.result == UNVERIFIED and bool(self.problems) and all(p.kind in REPAIRABLE for p in self.problems)


@dataclass
class Outcome:
    item: str
    result: str               # verified / unverified / blocked / refused
    detail: str = ""
    session_id: str = ""
    agent: str = AGENT        # who did it (chosen by agent_for); written to history.jsonl so the choice is recorded
    engine: str = ""          # which CLI started the session (devengine.choose); empty = no session / old record
    #: the session ended because the account / engine broke (relay `fault`): {engine, account, kind, detail}; None = not an account issue
    fault: dict | None = None

    def line(self) -> str:
        tag = f" [{self.agent}]" if self.agent and self.agent != AGENT else ""
        tag += f" [{self.engine}]" if self.engine and self.engine != DE.CLAUDE else ""
        return f"{self.item} {self.result}{tag}" + (f":{self.detail}" if self.detail else "")


# Owner-facing notification wording (Chinese by design; lark_cards and card_samples render / match it).
RESULT_PLAIN = {"verified": "做完了", "unverified": "没通过核验", "blocked": "卡住了,要你看",
                "refused": "没派出去", "deferred": "先推迟了"}


def notice_line(o: Outcome, title: str) -> str:
    """One notification line: item id + title + one-sentence result, followed by the evidence."""
    return f"{o.item}「{title or '?'}」{RESULT_PLAIN.get(o.result, o.result)}\n    证据:{o.line()}"


def deps_behind_main(root: Path, sv, git: Callable[..., tuple[int, str]] | None = None, fetch: bool = True,
                     strict: bool = False) -> bool:
    """The main tree has not pulled this service's new dependencies on main: fetch first (autosync does not fetch while the main tree is dirty, so the origin/main ref may be stale);
    among dependency files changed on main since merge-base(HEAD, origin/main), if any has local HEAD content different from main and merging main into local
    (`merge-tree`) would change it (including files deleted / moved on main), or the merge conflicts on it -> True. Local ahead / only local changed the
    dependency / main's change already cherry-picked locally (even if local later edited the same file and it merges cleanly) -> False. Undecidable (no remote, merge-base / diff error): strict (before a restart, `code_not_current`) -> True, do not restart;
    otherwise (version re-check; autosync just pulled inside the gate) -> False, never block done on undecidable."""
    from . import deploy as D
    g = git or _git_timed
    if fetch:
        g(root, "fetch", "-q", "origin", "main")        # updates the remote ref only, not the worktree; on failure use the existing ref
    deps = [d.rstrip("/") for d in D.service_deps(sv)]
    if not deps:
        return False
    rc, base = g(root, "merge-base", "HEAD", "origin/main")
    if rc != 0 or not base.strip():
        return strict
    rc, names = g(root, "diff", "--name-only", "--no-renames", "-z", base.strip(), "origin/main", "--", *deps)  # also lists old paths of moved files
    if rc != 0:
        return strict
    files = [f for f in names.split("\0") if f]
    if not files:
        return False
    rc, _ = g(root, "diff", "--quiet", "HEAD", "origin/main", "--", *files)
    if rc == 0:
        return False
    if rc != 1:
        return strict
    # Content differs: check whether merging main into local would change these files. Cherry-picked then edited elsewhere locally -> the merge
    # changes nothing = not behind; cherry-picked then reverted / changes brought in by a merge commit on main -> the merge changes it = behind.
    rc, out = g(root, "merge-tree", "--write-tree", "--name-only", "-z", "HEAD", "origin/main")
    if rc not in (0, 1) or not out:
        return strict
    head, _, _ = out.partition("\0\0")
    tree, *conflicted = head.split("\0")
    rc, changed = g(root, "diff", "--name-only", "--no-renames", "-z", "HEAD", tree.strip(), "--", *files)
    if rc != 0:
        return strict
    # Files a clean merge would change -> local really lacks that part of main; merge conflicts (including main deleted / local changed) -> cannot tell whether local already
    # contains main's change (cherry-pick, revert, then edit adjacent lines fools patch-id too) -> treat strictly as behind; never restart on old code
    return bool({f for f in changed.split("\0") if f} | (set(conflicted) & set(files)))


def service_version_problem(root: Path, *, sleep=time.sleep, tries: int = 6, wait: float = 30.0) -> str:
    """Before done: confirm the pm2 services registered on this host are running the latest version of their repo dependencies.
    First run autosync once in a separate process (pull + swap if stale; waits while busy handling messages), waiting at most tries x wait seconds; still stale -> problem text.
    Not a host with registered pm2 services (or host unknown) -> no problem.
    The returned problem texts stay Chinese: selfheal classifies them and they reach the owner's notifications."""
    from ..hostid import host_id
    from . import deploy as D
    if not (root / "config" / "services.toml").exists():
        return ""
    try:
        host = host_id()
        mine = [sv for sv in D.load_services(root) if sv.host == host and sv.kind == "pm2"]
    except Exception:  # noqa: BLE001
        return ""
    if not mine:
        return ""
    bad: list[str] = []
    for i in range(tries):
        # dirty dependency dirs (including untracked files) are checked first: while dirty, do not run autosync; never let it restart on uncommitted code and write a stamp
        dirty = [f"{sv.id}:{why}" for sv in mine if (why := dirty_in_deps(root, [sv]))]
        if not dirty:
            subprocess.run([str(root / "bin" / "gideon-dev"), "deploy", "autosync"], capture_output=True, text=True,
                           timeout=900, cwd=str(root))
        jl = D._pm2_jlist()
        bad = [f"{sv.id}:{why}" for sv in mine if (why := D.version_stale(sv, root, jl)
               or (D._pending(sv.id).exists() and "上次 pull 改了它的代码,当时在忙还没换")
               or (not D.deps_hash(root, sv) and "登记的依赖路径在仓里读不出,判不了跑的是哪一版"))]   # undecidable != deployed
        # service matches local HEAD but the main tree has not pulled the new code it depends on from main -> also not deployed (version_stale only compares with local HEAD)
        if _git_timed(root, "fetch", "-q", "origin", "main")[0] != 0:     # undecidable != deployed; "unreachable" goes to transient backoff
            bad.append("运行机连不上远端仓库(fetch 失败),确认不了 main 上的新代码拉没拉到")
        else:
            bad += [f"{sv.id}:运行机代码没跟上 main" for sv in mine           # undecidable after a successful fetch = not confirmed; never let it pass
                    if deps_behind_main(root, sv, fetch=False, strict=True)]
        # the process may be running uncommitted code; someone may also edit during autosync / the version re-check -> check before and after
        bad += dirty or [f"{sv.id}:{why}" for sv in mine if (why := dirty_in_deps(root, [sv]))]
        if not bad:
            return ""
        if i + 1 < tries:
            sleep(wait)
    from .autosync import dirty_files
    fs = dirty_files(root)[:3]
    root_cause = f"【根因多半是主工作树脏({'、'.join(fs)}),autosync 因此不拉新代码,不是服务没重启;先收进仓并还原再换码】" if fs else ""
    return root_cause + "常驻服务还在跑旧版本:" + ";".join(bad) + "(等 autosync 换码,或看 `bin/gideon-dev deploy reload`;失败已推 service.silent)"


#: Self-heal deploy when a service is busy: each stale service waits this long in `restart_when_idle`, for at most this many rounds; still busy -> no owner push, re-dispatch after this many minutes
DEPLOY_IDLE_WAIT_SEC = 600.0
DEPLOY_IDLE_ROUNDS = 2
DEPLOY_BUSY_RETRY_MIN = 10
#: Report to a human only after this many consecutive "busy" results for one item (~ up to 20 min wait each + 10 min gap); busy does not count as a deploy failure (Ledger.busy_beat)
DEPLOY_BUSY_MAX = 6
#: A `_run_deploy` description starting with this = service busy, not restarted (not a failure). Chinese marker: matched by selfheal tests and shown to the owner.
DEPLOY_BUSY = "机器人在忙"
#: A `restart_stale_when_idle` failure containing this = the main tree is behind main, so no restart (not a restart failure). Chinese marker, shown to the owner.
CODE_NOT_CURRENT = "自动换码拉不到新代码,没重启服务"


def _git_timed(root: Path, *args: str) -> tuple[int, str]:
    """git used while holding restart_lock: 30 s timeout; fails to start / hangs -> (1, "") (never leave the lock hanging, never raise)."""
    try:
        p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL)
    except (subprocess.SubprocessError, OSError):
        return 1, ""
    return p.returncode, (p.stdout or "").rstrip()


def dirty_in_deps(root: Path, services: list, git: Callable[..., tuple[int, str]] | None = None) -> str:
    """Uncommitted changes / untracked files under these services' dependency paths -> description (the process would read them while the stamp is written from HEAD); outside dependencies does not count; "" = clean.
    `status --porcelain -z --untracked-files=all`: -z does not escape non-ASCII / space file names, both ends of a rename count; status failure = cannot confirm."""
    from . import deploy as D
    deps = {d.rstrip("/") for sv in services for d in D.service_deps(sv)}
    rc, st = (git or _git_timed)(root, "status", "--porcelain", "-z", "--untracked-files=all")
    if rc != 0:
        return "运行机主工作树状态读不出(git status 失败),确认不了跑的是哪份代码"
    paths: list[str] = []
    toks = iter(st.split("\0"))
    for t in toks:
        if len(t) > 3:
            paths.append(t[3:])
            if t[0] in "RC":                     # rename / copy: with -z the original path follows as a separate field
                paths.append(next(toks, ""))
    fs = [f for f in paths if any(f == d or f.startswith(d + "/") for d in deps)][:3]
    return f"运行机主工作树有没收进仓的改动({'、'.join(fs)})" if fs else ""


def code_not_current(root: Path, services: list, git: Callable[..., tuple[int, str]] | None = None) -> str:
    """Whether the main worktree can be used to restart these services onto new code -> description; "" = yes. `version_stale` only compares with local HEAD: restarting on old
    code while the main tree is behind writes an "already latest" stamp and the read-back wrongly says deployed. Only these services' dependencies matter:
    - uncommitted changes / untracked files under the dependency paths (the process reads them, the stamp is written from HEAD); outside dependencies is irrelevant;
    - `deps_behind_main`: main has changes to these services' dependencies that local lacks (unrelated commits do not block)."""
    g = git or _git_timed
    if why := dirty_in_deps(root, services, g):
        return why
    if g(root, "fetch", "-q", "origin", "main")[0] != 0:
        return "运行机连不上远端仓库(fetch 失败),确认不了代码是不是最新"
    behind = [sv.id for sv in services if deps_behind_main(root, sv, git, fetch=False, strict=True)]
    if behind:
        return f"运行机主工作树落后 main({'、'.join(behind)} 的代码在 main 上已更新,autosync 没拉到)"
    return ""


def restart_stale_when_idle(root: Path, *, sleep=time.sleep, wait_s: float = DEPLOY_IDLE_WAIT_SEC,
                            rounds: int = DEPLOY_IDLE_ROUNDS) -> tuple[list[str], list[str]]:
    """Restart each stale pm2 service on this host via `deploy.restart_when_idle` (wait for the current message to finish, restart and read back; a full wait counts as one round, at most `rounds` rounds).
    -> (ids still busy and not restarted, "id:description" of failed restarts). autosync only skips when busy and never waits; this waits on its behalf.
    Restart failures are reported separately: when pm2 cannot start a process it is offline, `version_stale` returns empty for offline processes, and a version read-back alone would read a failure as "already new"."""
    from ..hostid import host_id
    from . import deploy as D
    if not (root / "config" / "services.toml").exists():
        return [], []
    try:
        host = host_id()
        mine = [sv for sv in D.load_services(root) if sv.host == host and sv.kind == "pm2"]
    except (RuntimeError, ValueError, OSError):      # host unknown (HostUnknown) / services.toml broken (ConfigError) -> leave services alone
        return [], []
    def guard_for(svs: list):              # restarting on old code only writes a fake stamp: report the root cause, never touch services; only check the ones to restart
        def guard() -> str:
            why = code_not_current(root, svs)
            return f"{why},{CODE_NOT_CURRENT}" if why else ""
        return guard

    jl = D._pm2_jlist()
    targets = [sv for sv in mine if D.version_stale(sv, root, jl) or D._pending(sv.id).exists()]
    if not targets:                      # the gate says not deployed but nothing is stale: only possible when the main tree is behind main (service matches old HEAD)
        return ([], [why]) if (why := guard_for(mine)()) else ([], [])
    still: list[str] = []
    failed: list[str] = []
    for sv in targets:
        guard = guard_for([sv])
        if why := guard():               # check once first to avoid a pointless wait; the main tree may become dirty / behind while waiting, so check again inside restart_lock
            failed.append(f"{sv.id}:{why}")
            continue
        for _ in range(max(1, rounds)):
            lines = D.restart_when_idle(sv.id, wait_s, root=root, sleep=sleep, only_if_stale=True, guard=guard)
            log_event("deploy_restart_idle", service=sv.id, lines=lines[:3])
            if not any("still processing messages" in ln or D.pm2_locked_out([ln]) for ln in lines):   # deploy output marker; dev-harness holding the pm2 lock = also busy
                if any("⚠" in ln for ln in lines):
                    msg = ";".join(ln for ln in lines if "⚠" in ln)
                    failed.append(f"{sv.id}:{msg if CODE_NOT_CURRENT in msg else msg[:120]}")     # never truncate the marker
                break
        else:
            still.append(sv.id)
    return still, failed


@dataclass
class Dispatcher:
    root: Path = field(default_factory=lambda: C.REPO_ROOT)
    config_dir: Path = field(default_factory=lambda: Path(
        os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")))
    claude_bin: str = "claude"
    nudge_idle_min: float = 20.0
    max_rounds: int = 40
    max_repairs: int = MAX_REPAIRS
    run_timeout_sec: int = 6 * 3600
    notify: bool = True
    git: Callable[..., tuple[int, str]] = default_git               # test injection
    relay_factory: Callable[..., R.Relay] = R.Relay                  # test injection
    new_session_id: Callable[[], str] = lambda: str(uuid.uuid4())    # test injection
    #: dispatch session model = tier claude.dev; read fresh for every session -> after `models set claude.dev` the next session picks it up
    dev_tier: Callable[[], tuple[str, str]] = lambda: dev_session_tier()
    auth: object | None = None        # managed account (agents.claude.SessionAuth); None = the account logged in under config_dir
    #: cross-host lock: () -> DbLock | None (None = file mode, no cross-host lock); built from the repo's config/backlog.toml by default
    xlock_factory: Callable[[], object | None] | None = None
    mem_probe: Callable[[], int | None] = lambda: available_mb()     # test injection
    sleep: Callable[[float], None] = time.sleep                      # test injection
    service_gate: Callable[..., str] | None = None                   # test injection; None = service_version_problem
    heal: bool = True                                                # self-heal when stuck; False = old behaviour: always park + push
    human_probe: Callable[[str], bool] | None = None                 # probe "what Alex had to do is now satisfied"; None = do not probe
    #: main-session blockers go to the fix session: (item id, title, blocker text) -> fixsession.Fix | None; None = start the fix session via runner by default
    fixer: Callable[[str, str, str], object | None] | None = None
    step_runner: Callable[[list[str]], tuple[int, str]] = lambda argv: default_step(argv)   # deploy step runner (test injection)
    #: wait for stale services to go idle, then restart -> ids still busy (test injection); None = use restart_stale_when_idle unless service_gate is injected, in which case real pm2 is never touched
    idle_restarter: Callable[..., list[str]] | None = None
    clock: Callable[[], datetime] = SH.now                           # test injection
    #: plain-language rewrite of summary notices: None = shared runner (Qwen -> Codex -> Claude); tests inject a fake
    notice_rewrite: Callable | None = None
    #: which CLI starts sessions (rule: devengine.choose): auto / claude / codex. Python default claude (old behaviour);
    #: CLI / tick go through make_dispatcher, default auto (overridable via env GIDEON_DEV_ENGINE)
    engine: str = DE.CLAUDE
    codex_bin: str = "codex"
    claude_usage: Callable[[], dict] = lambda: DE.read_usage()               # test injection
    codex_tier: Callable[[], tuple[str, str]] = lambda: codex_session_tier()  # test injection
    #: (CODEX_HOME) -> account object (same interface as SessionAuth); None = codexdev.CodexSessionAuth (NAS source of truth)
    codex_auth_factory: Callable[[Path], object] | None = None
    #: domain dev gate backstop: object with snapshot(where) / problem(where, expert, snap); None = landcheck.Checker() (real git)
    land_check: object | None = None
    _lands: dict = field(default_factory=dict, init=False, repr=False)   # item id -> (domain expert, snapshot at start); only domain dev sessions have one
    _last_kinds: tuple = field(default=(), init=False, repr=False)   # problem kinds of the latest verification (for classification)
    _own_reopens: dict = field(default_factory=dict, init=False, repr=False)   # how many times self-heal reopened it itself (for this round's skip)
    #: items handed to the main session this round that do not count as consecutive failures: stuck on the egress network (Cloudflare) / domain dev gate backstop hit (the stop-queue summary pushes the owner)
    _edge: set = field(default_factory=set, init=False, repr=False)
    _foreign: set = field(default_factory=set, init=False, repr=False)   # domain dev gate backstop hits, handed only to the main session (not in the stop-queue summary either)
    _verified_items: dict = field(default_factory=dict, init=False, repr=False)   # items as read during verification (for summary notices)
    _handled: set = field(default_factory=set, init=False, repr=False)   # items already pushed on the spot / already scheduled for backoff (not repeated in the queue summary)
    #: item id -> fault identity of this unclosed run (for the breaker); account fault = `account:<engine>:<account>:<kind>`, self-heal human fault = fid minus item id
    _fault_sig: dict = field(default_factory=dict, init=False, repr=False)
    _tripped: dict | None = field(default=None, init=False, repr=False)   # this item self-healed to a human fault with the same identity as the previous item: {sig, decision}
    _queue_mode: bool = field(default=False, init=False, repr=False)      # dispatching from the queue (the breaker compares with the previous item only in the queue, not for named dispatch)
    _avoid: dict = field(default_factory=dict, init=False, repr=False)    # item id -> engine whose account broke last round (re-dispatch uses the other one)

    @property
    def backlog(self) -> B.Backlog:
        return B.Backlog(self.root)

    def backlog_at(self, where: Path | None) -> B.Backlog:
        """The backlog lives in the DB -> every worktree reads the same source of truth; only file mode reads the copy in the worktree."""
        bl = self.backlog
        return bl if where is None or bl.db is not None else B.Backlog(where)

    # ---- choosing ----
    def next_item(self, skip: set[str] | frozenset | dict[str, int] = frozenset()) -> B.Item | None:
        """Next item in the queue: auto and open, in Backlog.active order (priority -> creation time). doing / blocked are never picked automatically.
        Reads the main worktree (fast-forwarded after each verified item); when it cannot fast-forward it lags, so items dispatched this round are skipped and the worktree's status is authoritative before dispatching.
        Strictly read-only (never writes the DB): `dispatch next` is documented as "read-only", and `tick()` also calls it **before** taking the cross-host lock
        to decide whether to start the queue -- neither holds a lock and they may run concurrently, so nothing may be written here.
        The write that marks items whose dependency is `blocked`/`dropped` lives in `_propagate_blocked_deps`, called only by the
        lock-holding `run()` loop.

        Dependencies (`Item.depends_on`, e.g. a "change config" item depending on a "change code" item): dependency not yet
        `done`, or already `blocked`/`dropped` (it will never land) -> this item is skipped (not selected, and no blocked mark is
        written here; the cascade is `_propagate_blocked_deps`'s job).

        A dependency's "done" cannot rely on `Item.status` alone: the session runs `backlog done` (writing the DB directly) **before**
        pushing, and when verification finds it unpushed / dirty the status is not reverted -- during that window
        the item is recorded as unverified/blocked in the state dir's `parked_ids()` (see `park()`).
        A dependency counts only when it is "`done` and not in `parked_ids()`"; otherwise the dependent item could be dispatched before the
        dependency's code has really landed. In DB mode park also writes the shared table `dispatch_park`, and `parked_ids()` is local ∪ shared,
        so marks set on other hosts are visible too; see `docs/design/dispatch-repair.md`."""
        # read marks before and after the backlog read and take the union: only before -> misses a new park in between; only after -> a reopen in between clears the mark and an old done with no mark lets dependents through
        bl = self.backlog                # read once only: the property builds a new instance each time, and reopen_trusted must see the source of "this read"
        # (union of marks read before and after the backlog read, as above)
        before = parked_marks()
        items = bl.items()
        marks = union_marks(before, parked_marks())
        trusted = reopen_trusted(bl, items)
        parked = self_parked(marks, trusted)                     # for selecting this item itself: marks voided by a later reopen do not block
        held = set(marks)                                        # for dependencies: any mark blocks (leftovers from other hosts: see shared_ok in parked_marks)
        status = {i.id: i.status for i in items}

        def dep_ready(d: str) -> bool:
            return status.get(d) == "done" and d not in held

        waiting = retry_waiting()
        retrying = set(_retry_load())                               # items scheduled for backoff (including named non-auto items) must be selectable again when due
        ordered = {i: n for n, i in enumerate(order_ids())}        # human-set order (order.txt) first; named items do not need auto

        def rank(it: B.Item) -> int:
            return ordered.get(it.id, len(ordered))
        for it in sorted(B.sort_active(items), key=rank):          # sorted is stable: ties keep priority -> creation time
            if not ((it.auto or it.id in ordered or it.id in retrying) and it.status == "open" and not skipped(it, skip)
                    and it.id not in parked and it.id not in waiting):
                continue
            if any(status.get(d) in ("blocked", "dropped") for d in it.depends_on):
                continue                              # dependency is dead, this item cannot be selected (writing blocked is a separate step)
            if not all(dep_ready(d) for d in it.depends_on):
                continue                               # dependency not really done yet (or done but not pushed); not its turn
            return it
        return None

    def _propagate_blocked_deps(self) -> None:
        """Called only by the lock-holding `run()` queue loop (never from `next_item` or without the lock; see its docstring): `open` items whose
        dependency is `blocked`/`dropped` are cascaded to `blocked` (stating which dependency and its status); one call keeps
        rescanning until nothing changes (a chain can cascade several levels). Writing the DB is a real side effect, only allowed when this process is sure it is the only dispatcher.
        The "lock" only guarantees there is no second dispatch queue, not that nothing else is editing items (a human running
        `backlog start/done <id>`, other tools); decisions use a one-shot snapshot (`items`), so by the time of `transition`
        the row may have changed (a transition the state machine disallows makes `apply_op` raise
        `BacklogError`; uncaught, that benign race would crash the whole queue loop) -- catch it and skip this item without cascading;
        the next scan decides again from the latest state."""
        bl = self.backlog
        items = bl.items()
        status = {i.id: i.status for i in items}
        changed = True
        while changed:
            changed = False
            for it in items:
                if it.status != "open" or not it.depends_on or status.get(it.id) != "open":
                    continue
                dead = next((d for d in it.depends_on if status.get(d) in ("blocked", "dropped")), None)
                if dead is not None:
                    try:
                        bl.transition(it.id, "block", f"dependency {dead} is {status[dead]}, so this item cannot be done either")
                    except B.BacklogError:
                        continue
                    status[it.id] = "blocked"
                    changed = True

    def _dep_problem(self, depends_on: list[str]) -> str:
        """Named dispatch (`dispatch run/start <id>`) must check dependencies too, not only the queue's `next_item` -- named dispatch goes straight to
        `dispatch_one`, which used to ignore `depends_on` entirely, so naming an ops item whose code dependency had not landed would
        send it to really change config. Non-empty = reason it cannot be dispatched."""
        if not depends_on:
            return ""
        before = parked_marks()
        deps: dict[str, B.Item | None] = {}
        for d in depends_on:
            try:
                deps[d] = self.backlog.get(d)
            except B.BacklogError:
                deps[d] = None
        parked = set(union_marks(before, parked_marks()))     # as in next_item: union of before/after reads; any mark blocks
        bad = []
        for d, dep in deps.items():
            if dep is None:
                bad.append(f"{d} (unreadable)")
                continue
            if dep.status in ("blocked", "dropped"):
                bad.append(f"{d} (already {dep.status})")
            elif dep.status != "done" or d in parked:
                bad.append(f"{d} (not really done yet)")
        return f"dependencies not ready, cannot dispatch: {'; '.join(bad)}" if bad else ""

    # ---- read-back before start / after finish ----
    def fetch_problem(self) -> str:
        rc, out = self.git(self.root, "fetch", "-q", "origin")
        return "" if rc == 0 else f"git fetch failed: {out[:200]}"

    def tree_problems(self, fetch: bool, where: Path | None = None) -> list[Problem]:
        """Problems in `where` (default the main worktree; during dispatch the item's worktree): dirty / unpushed / git failure; none -> empty list."""
        where = where or self.root
        out_: list[Problem] = []
        rc, out = self.git(where, "status", "--porcelain")
        if rc != 0:
            return [Problem(GIT_ERROR, f"git status failed: {out[:200]}")]
        if out:
            # Separate files with 「、」, not semicolons: selfheal splits clauses on semicolons and would treat the 2nd file onward as unrecognized reasons;
            # porcelain does not quote semicolons (foo;bar.py comes out as is), so semicolons in names are escaped too (git quotes spaces itself).
            # The problem texts below stay Chinese: selfheal parses them (CONSEQ / DIRTY patterns).
            lines = [ln.replace(";", "\\x3b").replace("\uff1b", "\\uff1b") for ln in out.splitlines()[:5]]
            out_.append(Problem(DIRTY, "工作树不干净:" + "、".join(lines)))
        # closing criterion = HEAD is on origin/main (pushgate.check_landed, same as `bin/gideon-dev landed`); undecidable != not pushed
        [land] = P.check_landed(where, ["HEAD"], fetch=fetch, git=self.git)
        if land.state == P.UNKNOWN:
            return out_ + [Problem(GIT_ERROR, land.why)]
        if land.state == P.NOT_LANDED:
            rc, out = self.git(where, "rev-list", "--count", "origin/main..HEAD")
            n = out.strip() if rc == 0 else "?"
            out_.append(Problem(NOT_PUSHED, f"有 {n} 个提交没推到 origin/main"))
        return out_

    def tree_problem(self, fetch: bool, where: Path | None = None) -> str:
        """Same as tree_problems, joined into one sentence (used by clean); no problems -> empty string."""
        return ";".join(p.text for p in self.tree_problems(fetch, where))

    # ---- worktree ----
    def prepare_worktree(self, item_id: str) -> tuple[Path, str, bool]:
        """Create (or reuse) this item's worktree -> (path, problem, newly created?); non-empty problem = refuse to dispatch. Caller has already fetched."""
        wt, br = worktree_dir(item_id), branch_of(item_id)
        self.git(self.root, "worktree", "prune")
        if wt.exists():
            rc, out = self.git(wt, "rev-parse", "--abbrev-ref", "HEAD")
            if rc == 0 and out.strip() == br:
                return wt, "", False      # left over from a failed verification: reuse it; the session checks git status itself
            return wt, f"{wt} exists but is not a worktree of branch {br}; inspect it manually before deleting", False
        rc, _ = self.git(self.root, "rev-parse", "--verify", "-q", f"refs/heads/{br}")
        if rc == 0:
            rc, _ = self.git(self.root, "merge-base", "--is-ancestor", br, "origin/main")
            if rc != 0:
                return wt, f"branch {br} has commits not merged into origin/main (worktree is gone); never overwritten; inspect, then delete the branch manually", False
        wt.parent.mkdir(parents=True, exist_ok=True)
        rc, out = self.git(self.root, "worktree", "add", "-q", "-B", br, str(wt), "origin/main")
        if rc != 0:
            return wt, f"git worktree add failed: {out[:200]}", False
        return wt, "", True

    def cleanup(self, item_id: str) -> str:
        """After verification passes: remove the worktree and branch (already on origin/main), fast-forward the main worktree if it is on main. Returns notes."""
        wt, br = worktree_dir(item_id), branch_of(item_id)
        notes = []
        rc, out = self.git(self.root, "worktree", "remove", str(wt))
        if rc != 0:
            notes.append(f"worktree not removed: {out[:120]}")
        else:
            rc, out = self.git(self.root, "branch", "-D", br)
            if rc != 0:
                notes.append(f"branch {br} not deleted: {out[:120]}")
        rc, out = self.git(self.root, "rev-parse", "--abbrev-ref", "HEAD")
        if rc == 0 and out.strip() == "main":
            rc, out = self.git(self.root, "merge", "--ff-only", "-q", "origin/main")
            if rc != 0:     # main worktree has local commits / conflicts with others' changes: leave it, just note it
                notes.append("main worktree could not fast-forward to origin/main (local commits or conflicting changes); run git pull --ff-only manually")
        return ";".join(notes)

    def clean(self, item_id: str) -> str:
        """`dispatch clean <id>`: manually clean up a leftover worktree. Not committed cleanly / not merged -> refuse (return the problem); never --force."""
        wt = worktree_dir(item_id)
        if not wt.exists():
            return f"no such worktree: {wt}"
        problem = self.tree_problem(fetch=True, where=wt)
        if problem:
            return problem + " (never force-deleted; inspect and handle it manually)"
        return self.cleanup(item_id)

    def verify(self, item_id: str, where: Path | None = None, ops: bool = False) -> Verdict:
        """Read-back verification; returns each concrete failure (Verdict.problems); never trusts the session's own report.
        ops=True (kind=ops has no separate worktree) -> skip the git tree check (no changes to collect); only check
        item done/blocked + a valid 「实测:」 section, and skip review debt (that is about the dispatch branch, which ops does not have).
        Domain dev sessions (with a start snapshot in `_lands`) also check ownership of the landed changes: anything not theirs -> blocked
        regardless of other results, with `NO_OWNER` first (selfheal hands it straight to the main session). Runs after the other checks: it needs the origin/main that tree_problems just fetched."""
        v = self._verify_core(item_id, where, ops)
        owner = [] if ops else self._owner_problems(item_id, where)
        if not owner:
            return v
        rest = f"(另:{v.detail})" if v.result != VERIFIED and v.detail else ""   # 「(另:」 = "also:"; selfheal splits clauses on it
        return Verdict(BLOCKED, ";".join(p.line() for p in owner) + rest, [*owner, *v.problems])

    def _owner_problems(self, item_id: str, where: Path | None) -> list[Problem]:
        """Landed changes of a domain dev session that it does not own (rule: landcheck; gideon-dev / ops / no start snapshot -> not checked). Undecidable = block."""
        land = self._lands.get(item_id)
        if land is None:
            return []
        expert, snap = land
        try:
            text = (self.land_check or LC.Checker()).problem(where or self.root, expert, snap)
        except Exception as e:   # the backstop itself failed (git / cards / unexpected registry shape): undecidable = block; never crash verification, never let it pass
            text = f"domain dev gate backstop cannot judge what the {expert} session landed: {type(e).__name__}: {str(e)[:160]}"
        text = LC.show(text)        # surrogates from non-UTF-8 file names -> \xNN; written raw they would break the event log and abort verification before park
        if text:
            log_event("foreign_landed", item=item_id, expert=expert, base=getattr(snap, "base", ""), detail=text[:2000])
        return [Problem(NO_OWNER, text)] if text else []

    def _verify_core(self, item_id: str, where: Path | None, ops: bool) -> Verdict:
        tree = [] if ops else self.tree_problems(fetch=True, where=where)
        try:
            it = self._verified_items[item_id] = self.backlog_at(where).get(item_id)
        except B.BacklogError as e:      # the session broke / deleted the item file: also a repairable problem; never let dispatch crash
            problems = [Problem(NOT_DONE, f"读不到排期:{str(e)[:200]}"), *tree]
            return Verdict(UNVERIFIED, ";".join(p.line() for p in problems), problems)
        if it.status == "blocked":
            why = it.log[-1]["text"] if it.log else "blocked"
            extra = ";".join(p.text for p in tree)
            return Verdict(BLOCKED, why + (f"(另:{extra})" if extra else ""), tree)
        problems: list[Problem] = []
        if it.status != "done":
            problems.append(Problem(NOT_DONE, f"排期状态是 {it.status},不是 done"))
        elif bad := B.live_test_problem(it.evidence):
            problems.append(Problem(NO_EVIDENCE, f"排期 done 了但实测不合格:{bad}"))
        elif bad := KR.receipt_problem(it.evidence, knowledge_expert(it), where or self.root):
            problems.append(Problem(NO_KNOWLEDGE, f"排期 done 了但{bad}"))
        if not ops and not problems:
            if bad := (self.service_gate or service_version_problem)(self.root, sleep=self.sleep):
                problems.append(Problem(NO_DEPLOY, bad))
        if not ops and not problems:
            from . import review as RV
            if bad := RV.gate_problem(where or self.root):
                problems.append(Problem(NO_REVIEW, bad))
        problems += tree
        if problems:
            return Verdict(UNVERIFIED, ";".join(p.line() for p in problems), problems)
        suffix = "" if ops else self._review_debt_suffix(where)
        return Verdict(VERIFIED, it.evidence[:300] + suffix)

    def _review_debt_suffix(self, where: Path | None) -> str:
        """Besides VERIFIED, add one remark: whether a "review debt" item that commitgate recorded for this branch is still open -- it does not change
        the verdict, it only shows up in `Outcome.line()`; unreadable / none -> silent; never run another adversarial review here.
        The branch comes from the injected `self.git` (no direct subprocess) -- tests use a fake git and the worktree need not be a real repo.
        The remark text stays Chinese: it is part of the owner notice (see card_samples)."""
        from . import review as RV
        rc, branch = self.git(where or self.root, "rev-parse", "--abbrev-ref", "HEAD")
        if rc != 0:
            return ""
        title = f"{RV.DEBT_TITLE_PREFIX}{branch.strip()}"
        try:
            hit = next((i for i in self.backlog_at(where).items() if i.title == title and i.status in B.ACTIVE), None)
        except Exception:  # noqa: BLE001 -- this is only an optional remark: catching only BacklogError let DB-unreachable /
            # broken-config errors escape from a verify() that had already decided VERIFIED, turning a genuinely
            # finished item into a crashed verification; if unreadable say nothing, never let it break an established VERIFIED.
            return ""
        return f"(⚠ 审查欠账待处理:{hit.id})" if hit else ""

    # ---- dispatching one item ----
    def prompt(self, it: B.Item, rl: R.Relay, wt: Path | None = None) -> str:
        bullets = "\n".join(f"- {a}" for a in it.acceptance) or "- (none written; decide from the title and notes, and record it in the evidence)"
        log = "\n".join(f"- {e['at']} {e['text']}" for e in it.log[-5:]) or "- (none)"
        kw = dict(id=it.id, priority=it.priority, kind=it.kind, expert=it.expert, title=it.title,
                 acceptance=bullets, notes=it.notes or "(none)", log=log,
                 done_cmd=rl.gideon_dev_cmd("done"), block_cmd=rl.gideon_dev_cmd("block"))
        if it.kind == OPS_KIND:
            return OPS_PROMPT.format(root=self.root, **kw)
        agent = agent_for(it)
        kw["expert"] = knowledge_expert(it)   # written by the domain expert itself: knowledge card / domain step follow it (item expert may be the default gideon-dev)
        step = DOMAIN_STEP["dev" if agent == AGENT else "domain"].format(expert=kw["expert"])
        return PROMPT.format(worktree=wt or self.root, branch=branch_of(it.id), root=self.root, agent=agent,
                             domain_step=step, **kw)

    def dispatch_one(self, item_id: str) -> Outcome:
        try:
            it = self.backlog.get(item_id)
        except B.BacklogError as e:
            return Outcome(item_id, REFUSED, str(e))
        if it.status not in ("open", "doing"):
            return Outcome(it.id, REFUSED, f"status is {it.status}")
        if why := self._dep_problem(it.depends_on):
            return Outcome(it.id, REFUSED, why, agent=agent_for(it))
        agent = agent_for(it)
        if it.kind == OPS_KIND:            # ops: no code to write, no separate worktree; start the expert session in the main checkout
            if (leftover := worktree_dir(it.id)).exists():
                # Found in adversarial review: this item was probably kind=feature/bug before (a worktree was created,
                # maybe with unpushed changes) and later recast as ops -- the ops path never touches the worktree, so it would silently
                # abandon the half-done work and verify the item as ops. Refuse first; a human runs `dispatch clean <id>` and re-dispatches.
                return Outcome(it.id, REFUSED,
                               f"{leftover} is still there (this item probably used to write code and was not cleaned up before becoming kind=ops) "
                               f"-- run `bin/gideon-dev dispatch clean {it.id}` to confirm there is no half-done work, then dispatch the ops item",
                               agent=agent)
            unpark(it.id)                  # named re-dispatch = a human has looked at it; only now are we really dispatching (see the same note below)
            return self._dispatch(it, agent, wt=None, ops=True)
        problem = self.fetch_problem()
        wt, fresh = None, False
        if not problem:
            wt, problem, fresh = self.prepare_worktree(it.id)
        if problem:
            return Outcome(it.id, REFUSED, problem, agent=agent)
        try:                              # the session sees the item copy in the worktree (= origin/main), not the main worktree's
            it = self.backlog_at(wt).get(it.id)
            why = "" if it.status in ("open", "doing") else f"on origin/main this item is already {it.status} (main worktree behind?)"
        except B.BacklogError:
            why = "this item has not been pushed to origin/main yet (only in the main worktree): commit and push the item first"
        if why:
            if fresh:                     # delete only a freshly created, untouched worktree; a reused one stays
                self.git(self.root, "worktree", "remove", str(wt))
                self.git(self.root, "branch", "-D", branch_of(it.id))
            return Outcome(it.id, REFUSED, why, agent=agent)
        # Named re-dispatch = a human has looked at it, and the queue never picks parked items -- but unpark only once we have really
        # decided to dispatch (status / dependencies / worktree / fetch / really pushed to origin/main all passed). Unparking on entry
        # would clear the protection mark of a dependency that is status=done but not really pushed and then refuse on status;
        # so unpark sits right before the two real `_dispatch` calls, and no REFUSED path above ever touches the mark.
        unpark(it.id)
        return self._dispatch(it, agent, wt=wt, ops=False)

    def _session(self, it: B.Item, agent: str, *, wt: Path | None, ops: bool, extra: str = "") -> Outcome:
        """Start a session, watch it to the end, verify (one round); ops=True (no worktree) and code items (with worktree) share this path;
        they differ only in cwd, prompt template, and whether verification checks the git tree (`verify(ops=...)`)."""
        cwd = wt if wt is not None else self.root
        cprompt = (OPS_CONTINUE_PROMPT if ops else CONTINUE_PROMPT).replace("{id}", it.id)
        if ops:
            cprompt = cprompt.replace("{expert}", agent)
        sid = self.new_session_id()
        choice = self.pick_engine(ops, avoid=self._avoid.pop(it.id, ""))
        if choice.engine == DE.CODEX and (bad := self._codex_worktree_problem(cwd)):
            choice = DE.Choice(DE.CLAUDE, f"{choice.why}; but {bad}, using claude instead", choice.facts)
        log_event("engine_choice", item=it.id, session=sid, engine=choice.engine, why=choice.why, **choice.facts)
        env = {R.DISPATCH_ENV: sid, **({} if ops else {DM.DEV_ENV: sid})}
        kw: dict = {"auth": self.auth} if self.auth is not None else {}
        token, codex = "", None
        if choice.engine == DE.CODEX:      # Codex dev session: own CODEX_HOME + managed account + one-time dev credential
            from . import codexdev as CXD
            model, effort = self.codex_tier()
            homes = state_dir() / "codex-home"
            CXD.sweep_auth(homes, lambda s: R.lock_held(R.session_dir(s)))   # auth.json left behind when other sessions were stopped / killed -9
            home = homes / sid
            cauth = (self.codex_auth_factory or CXD.CodexSessionAuth)(home)
            codex = CXD.CodexSession(home=home, worktree=cwd, model=model, effort=effort, codex_bin=self.codex_bin,
                                     sdir=R.session_dir(sid), auth=cauth)
            codex.prepare()
            kw = {"auth": cauth, "codex": codex}
        else:
            model, effort = self.dev_tier()
        rl = self.relay_factory(session_id=sid, cwd=cwd, config_dir=self.config_dir, agent=agent, prompt=cprompt,
                                model=model, effort=effort, nudge_idle_min=self.nudge_idle_min, max_rounds=self.max_rounds,
                                claude_bin=self.claude_bin, notify=False, extra_env=env, **kw)
        if codex is not None:              # lifetime uses the longer per-round cap of first run / resume
            from . import devcred as DC
            ttl = max(self.run_timeout_sec, int(getattr(rl, "run_timeout_sec", 0) or 0)) + CRED_SLACK_S
            token = DC.issue(item=it.id, expert=agent, worktree=cwd, engine=DE.CODEX, session=sid, ttl_s=ttl)
            rl.extra_env[DC.CRED_ENV] = token
            rl.before_run = lambda: DC.refresh(token, ttl)
        R.log_event(rl.sdir, "engine_choice", engine=choice.engine, why=choice.why)
        self._record("current", {"item": it.id, "session_id": sid, "agent": agent, "ops": ops, "engine": choice.engine,
                                 **({} if ops else {"worktree": str(wt)}), "started": R.now_utc().isoformat()})
        if not ops and agent != AGENT and self._lands.get(it.id, ("",))[0] != agent:
            # Domain dev session: record origin/main before the session starts (verification judges ownership of what lands after it). If this item
            # failed verification in an earlier round in this process (finish-time fetch failed, session record missing...) -> keep that snapshot, so changes pushed
            # last round do not fall before the new base; cleared only on verified / handed to the main session
            self._lands[it.id] = (agent, (self.land_check or LC.Checker()).snapshot(cwd))
        try:
            out = self._drive(it, rl, wt, ops=ops, extra=extra)
            if out.result == VERIFIED:
                self._lands.pop(it.id, None)
        finally:
            (state_dir() / "current.json").unlink(missing_ok=True)
            if token:
                from . import devcred as DC
                DC.revoke(token)
            if codex is not None and hasattr(codex.auth, "after_run"):
                codex.auth.after_run()
        fault = getattr(rl, "fault", None) if out.result != VERIFIED else None
        out = replace(out, engine=choice.engine, fault=dict(fault) if isinstance(fault, dict) else None)
        self._record("history", out.__dict__)
        return out

    # ---- engine choice (rule: devengine.choose) ----
    def _codex_worktree_problem(self, cwd: Path) -> str:
        from . import codexdev as CXD
        return CXD.worktree_ready(cwd)

    def pick_engine(self, ops: bool, avoid: str = "") -> DE.Choice:
        """avoid = engine whose account broke last round: if auto still picks it -> switch to the other if usable (in local-login mode a broken Claude account cannot be cooled,
        so without switching it would keep picking Claude)."""
        c = self._pick_engine(ops)
        if not avoid or c.engine != avoid or self.engine != DE.AUTO or ops:
            return c
        if avoid == DE.CLAUDE:
            ok, note = self.codex_ready()
            return DE.Choice(DE.CODEX, f"{c.why}; last round's claude account broke -> codex", c.facts) if ok else c
        try:                                  # Claude accounts all cooling too: switching would just sleep holding the lock; stay on codex (the pool picks another account / reports none)
            has = self.auth.pick() is not None if self.auth is not None else True
        except (OSError, RuntimeError, ValueError, KeyError):
            has = False
        return DE.Choice(DE.CLAUDE, f"{c.why}; last round's codex account broke -> claude", c.facts) if has else c

    def _pick_engine(self, ops: bool) -> DE.Choice:
        usage: dict = {}
        if self.engine == DE.AUTO and not ops:      # only auto needs quota (explicit engine / ops do not read the state file)
            try:
                usage = self.claude_usage() or {}
            except (OSError, ValueError, TypeError):
                usage = {}
        has = None
        if self.auth is not None and self.engine == DE.AUTO and not ops:
            try:
                has = self.auth.pick() is not None
            except (OSError, RuntimeError, ValueError, KeyError):   # accounts unreadable = undecidable, treat as "unknown" (never switch engines because of it)
                has = None
        return DE.choose(self.engine, ops=ops, usage=usage, accounts=DE.claude_accounts(),
                         claude_has_account=has, codex_ready=self.codex_ready)

    def codex_ready(self) -> tuple[bool, str]:
        """Can codex start a dev session: codex binary found and an account that is not cooling. Read-only (never writes auth.json)."""
        import shutil
        exe = shutil.which(self.codex_bin) or (self.codex_bin if Path(self.codex_bin).is_file() else "")
        if not exe:
            return False, f"cannot find {self.codex_bin}"
        from . import codexdev as CXD
        try:
            auth = (self.codex_auth_factory or CXD.CodexSessionAuth)(state_dir() / "codex-home" / "_probe")
            free = auth.next_free_at()
        except (OSError, RuntimeError, ValueError, KeyError) as e:   # source of truth unreadable (CredsError is a RuntimeError): not ready, stay on claude
            return False, f"cannot read Codex accounts: {str(e)[:120]}"
        if free is None:
            return False, "no usable Codex account in the source of truth"
        if free > auth.now() + 60:
            return False, f"all Codex accounts are cooling (earliest thaw {datetime_utc(free)})"
        return True, ""

    def _dispatch(self, it: B.Item, agent: str, *, wt: Path | None, ops: bool) -> Outcome:
        """From session start to close; anything not verified is first self-healed by code classification (`_heal`); if healed, dispatch another round;
        only what cannot be healed is pushed to Alex. Per-round details are in `_session`."""
        extra = ""
        acct_tries = 0
        while True:
            # park's gen = reopen count known when this round's session **started**: a reopen from before the start must not void this round's
            # failure; an external reopen while it runs may void it (a human decided to redo). Never read it after the session ends
            start_seen = self._park_seen(it)
            out = self._session(it, agent, wt=wt, ops=ops, extra=extra)
            if out.result == VERIFIED:
                self._clear_faults(it.id)
                return out
            if out.result not in (UNVERIFIED, BLOCKED):
                return out
            # Account / engine broke: blame the account, not the item -> re-dispatch on another account / engine, never park. Not applicable (ops / foreign landing / human changed the status /
            # reopen failed) -> None, park + self-heal as usual
            if out.fault and (got := self._account_fault(it, out, wt, ops, acct_tries + 1)) is not None:
                acct_tries += 1
                done, it, extra = got
                if done is not None:
                    return done
                continue
            self._fault_sig.pop(it.id, None)   # last round's account fault was worked around: this close follows the self-heal verdict
            park(out, seen=start_seen)
            if not self.heal:
                self._notify_human(it.id, out, SH.Decision("human", SH.HUMAN, "自愈关闭"))   # owner-facing note (Chinese)
                return out
            extra = self._heal(it, out, wt)
            if not extra:
                return out
            try:                               # another round: unpark and put the item back to open (the session starts it)
                unpark(it.id)
                reopened = self._reopen(it.id, wt, "dispatch self-heal: one more round")
            except (B.BacklogError, BD.DbError, OSError) as e:
                self._notify_human(it.id, out, SH.Decision("human", SH.HUMAN, f"自愈要重开排期但失败:{str(e)[:120]}"))
                return out
            try:                               # next round's snapshot = the real item re-read (read_back from the source of truth): our own / external reopens during the run count as known
                it = self.backlog_at(wt).read_back(it.id) or (seen_reopened_now(it) if reopened else it)
            except (B.BacklogError, BD.DbError, OSError):   # unreadable: +1 only if we really reopened (conservative lower bound)
                it = seen_reopened_now(it) if reopened else it

    # ---- account / engine broken (see docs/design/relay.md, "broken account") ----
    def _account_fault(self, it: B.Item, out: Outcome, wt: Path | None, ops: bool,
                       n: int) -> tuple[Outcome | None, B.Item, str] | None:
        """relay has already reported the broken account to the pool (cooldown). Here: put the item back to open (never park) and re-dispatch the same item on another account / engine (`pick_engine` chooses again,
        avoiding the engine that just broke); still an account fault after `ACCOUNT_RETRY_MAX` re-dispatches / the previous item had the same fault -> this item is DEFERRED (open) and the fault identity
        goes to the queue breaker. -> (closing Outcome or None = one more round, item snapshot, extra prompt); None = not applicable, park + self-heal as usual:
        - ops items: write capabilities may already have run, and a new session lacks the previous round's receipts / request_id, so re-dispatch could repeat side effects
        - verification has non-repairable problems (domain session foreign landing etc.): park and hand to the main session as usual
        - item is no longer open / doing (a human dropped / blocked / finished it while the session ran): never override a human decision
        - putting it back to open failed: the item stays doing and the queue would never dispatch it again, so we cannot claim it was put back"""
        if ops or any(k not in REPAIRABLE for k in self._last_kinds):
            return None
        f = out.fault or {}
        try:
            cur = self.backlog.read_back(it.id)
        except (B.BacklogError, BD.DbError, OSError):
            cur = None
        if cur is None or cur.status not in ("open", "doing"):
            log_event("account_fault_skipped", item=it.id, status=getattr(cur, "status", "?"))
            return None
        sig = account_sig(f)
        self._fault_sig[it.id] = sig
        log_event("account_fault", item=it.id, engine=f.get("engine", ""), account=f.get("account", ""),
                  cause=f.get("kind", ""), n=n, sig=sig)
        if n < ACCOUNT_RETRY_MAX:
            # re-dispatch: never change the item status (both open / doing can be started by the next session; one write fewer = one window fewer to overwrite a human's fresh decision)
            self._avoid[it.id] = f.get("engine", "")
            why = f"{f.get('engine', '')} account {f.get('account', '') or '?'}: {f.get('kind', '')}"
            return None, cur, ACCOUNT_SWITCH_PROMPT.format(why=why, id=it.id)
        # every account tried and still failing: put the item back to open and leave it (never park), hand to the queue breaker, never push Alex once per item
        if cur.status == "doing":
            try:
                self._reopen(it.id, wt, f"dispatch:{R.ACCOUNT_TAG}({f.get('engine', '')}:{f.get('account', '') or '?'}),"
                                        " waiting for an account to recover before re-dispatching")
                cur = self.backlog_at(wt).read_back(it.id) or cur
            except (B.BacklogError, BD.DbError, OSError) as e:
                log_event("account_fault_reopen_failed", item=it.id, error=str(e)[:200])
                return None
            if cur.status != "open":
                return None
        self._handled.add(it.id)
        return (replace(out, result=DEFERRED,
                        detail=f"{R.ACCOUNT_TAG}:换了 {n} 次号 / 引擎仍不行,排期放回 open 等号恢复:{out.detail[:300]}"),   # owner-facing (Chinese)
                cur, "")

    def _breaker_file(self) -> Path:
        return state_dir() / "heal" / "breaker.json"

    def _breaker_load(self) -> dict:
        """Breaker counter (persists across ticks: with one item left in the queue, hitting the same fault every tick must still accumulate). Unreadable = start from zero."""
        try:
            d = json.loads(self._breaker_file().read_text(encoding="utf-8"))
            return {"sig": str(d.get("sig") or ""), "streak": [str(x) for x in d.get("streak") or []]}
        except (OSError, ValueError, AttributeError):
            return {"sig": "", "streak": []}

    def _breaker_save(self, sig: str, streak: list[str]) -> None:
        p = self._breaker_file()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"sig": sig, "streak": streak}, ensure_ascii=False), encoding="utf-8")
            tmp.replace(p)
        except OSError as e:
            log_event("breaker_save_failed", error=str(e)[:200])

    def _breaker_check(self, it: B.Item, out: Outcome) -> bool:
        """Called after each queue item closes: this item's fault identity equals the previous item's (`BREAKER_STREAK` in a row) -> trip: drain, stop dispatching, DM Alex once
        (after draining nothing is dispatched, so each trip speaks once; it speaks again only if it trips again after `dispatch resume`). -> whether it tripped."""
        sig = "" if out.result == VERIFIED else self._fault_sig.pop(it.id, "")
        tripped, self._tripped = self._tripped, None
        prev = self._breaker_load()
        streak = [*prev["streak"], it.id] if sig and sig == prev["sig"] else ([it.id] if sig else [])
        if len(streak) < BREAKER_STREAK:
            self._breaker_save(sig, streak)
            return False
        self._breaker_save("", [])            # tripped: reset the counter (it accumulates again after dispatch resumes)
        items = list(dict.fromkeys(streak))
        set_drain(True, f"{BREAKER_NOTE}:{sig}")
        log_event("breaker_tripped", sig=sig, items=items)
        self._handled.update(items)
        if not self.notify:
            return True
        head, body = breaker_text(sig, items, len(streak), out, (tripped or {}).get("decision"))
        if err := R.push_passive(head, body, category="dispatch"):      # push failed: tick resends it (flush_unsent)
            log_event("breaker_notify_failed", sig=sig, error=err)
            self.ledger().unsent_add(items[-1], f"breaker:{sig}", head, body)
        return True

    # ---- self-heal when stuck (design: docs/design/dispatch-selfheal.md) ----
    def ledger(self) -> SH.Ledger:
        return SH.Ledger(state_dir(), self.clock)

    def _clear_faults(self, item_id: str) -> None:
        try:
            self.ledger().clear_item(item_id)
            retry_clear(item_id)
        except OSError:
            pass

    def _heal(self, it: B.Item, out: Outcome, wt: Path | None) -> str:
        """Classify -> self-heal. Non-empty return = dispatch another round (the returned text is appended to the session prompt); empty = this item closes here (reported / backoff scheduled)."""
        led = self.ledger()
        head = ""
        if wt is not None:
            rc, o = self.git(wt, "rev-parse", "--verify", "-q", "HEAD^{commit}")
            head = o.strip() if rc == 0 else ""
        more = self._live_extra(out.detail, wt)            # "awaiting live test" text: re-check the service / review that verify skipped for blocked items
        if more:
            out = replace(out, detail=out.detail + "(另:" + ";".join(t for _, t in more) + ")")   # 「(另:」 = "also:", split on by selfheal
        kinds = tuple(self._last_kinds) + tuple(k for k, _ in more)
        d = SH.decide(it.id, out.detail, led, problem_kinds=kinds, head=head, human_probe=self.human_probe)
        log_event("heal_decision", item=it.id, action=d.action, cause=d.kind, note=d.note, fault=d.fid)
        if d.action == "redispatch":
            led.daily("healed", item=it.id, what=d.note)
            if d.kind == SH.REVIEW:
                return HEAL_REVIEW_PROMPT.format(id=it.id, detail=out.detail[:900])
            if d.kind == SH.PROCESS:             # include last block text verbatim + each gate's proper path
                table = PROCESS_HINT if wt is not None else {**PROCESS_HINT, **PROCESS_HINT_SHARED_TREE}
                hints = "\n".join(f"- {g}:{table[g]}" for g in SH.gates_for(out.detail, kinds) if g in table)
                return HEAL_PROCESS_PROMPT.format(note=d.note, detail=out.detail[:2000], hints=hints)
            return HEAL_GENERIC_PROMPT.format(id=it.id, detail=out.detail[:600])
        if d.action == "deploy":
            ok, what = self._run_deploy(out.detail, wt)
            if not ok and what.startswith(DEPLOY_BUSY):   # service busy, not restarted != deploy failure: schedule a delayed retry, never push Alex
                rec = led.busy_beat(d.fid) if d.fid else {}
                if "另有要 Alex 做的" in d.note:             # selfheal marker "Alex also has something to do": report human items anyway (never swallowed by the delayed retry); restart after he reopens
                    d = SH.Decision("human", SH.DEPLOY, d.note, tried=[f"{DEPLOY_BUSY},这次没能重启"], fid=d.fid)
                elif rec.get("busy", 0) >= DEPLOY_BUSY_MAX:
                    d = SH.Decision("human", SH.DEPLOY, f"服务连续 {rec['busy']} 次都在忙,一直没能重启",   # owner-facing notes below stay Chinese
                                    tried=[f"等忙完再重启 {rec['busy']} 次"], fid=d.fid)
                else:
                    at = (datetime.now(timezone.utc) + timedelta(minutes=DEPLOY_BUSY_RETRY_MIN)).isoformat(timespec="seconds")
                    d = SH.Decision("retry_later", SH.DEPLOY, f"{DEPLOY_BUSY},{DEPLOY_BUSY_RETRY_MIN} 分钟后自动重试部署",
                                    retry_at=at, fid=d.fid)
            elif not ok:
                d = SH.Decision("human", SH.DEPLOY, "自动执行部署步骤没过(读回仍不对)", tried=[what], fid=d.fid)
            elif "另有要 Alex 做的" in d.note:
                led.daily("healed", item=it.id, what=what)
                d = SH.Decision("human", SH.DEPLOY, d.note, tried=[what], fid=d.fid)   # deploy done; still report the remaining human asks
            else:
                led.daily("healed", item=it.id, what=what)
                return HEAL_DEPLOY_PROMPT.format(id=it.id, what=what)
        if d.action == "retry_later":
            retry_set(it.id, d.retry_at)
            self._handled.add(it.id)
            led.daily("healed", item=it.id, what=d.note)
            try:
                unpark(it.id)
                self._reopen(it.id, wt, f"dispatch self-heal: {d.note}")
            except (B.BacklogError, BD.DbError, OSError):
                d = SH.Decision("human", SH.TRANSIENT, "退避重试要重开排期但失败", fid=d.fid)   # owner-facing
            else:
                if d.edge:                      # only a really scheduled backoff skips the consecutive-failure count (a failed reopen turned human still counts)
                    self._edge.add(it.id)
                return ""
        if d.action == "fix":                    # blocker the main session can handle: hand to the fix session, never push Alex
            d, prompt = self._run_fix(it, out, d)
            if prompt:
                led.daily("healed", item=it.id, what=f"修复会话处理了主会话侧卡点:{d.note}")   # daily digest for the owner (Chinese)
                return prompt
        if d.action == "await_live":             # only real-world acceptance is missing: do not report "stuck"; say in one plain sentence what to check next time
            self._edge.add(it.id)
            self._handled.add(it.id)
            log_event("heal_await_live", item=it.id, ask=d.ask, fault=d.fid)
            try:
                self.backlog.transition(it.id, "note", f"等实测:{d.ask}(代码已上线,只差真实事件验收;对就 done,不对就 reopen)")   # 「等实测:」 marker parsed by selfheal
            except (B.BacklogError, BD.DbError, OSError) as e:
                log_event("heal_note_failed", item=it.id, error=str(e)[:200])
            if not d.reported and self.notify and self._notify_human(it.id, out, d) and d.fid:   # with notifications off, do not record it as reminded
                led.mark_reported(d.fid)
            return ""
        if d.action == "handoff" and d.kind == SH.FOREIGN:   # domain session landed changes it does not own: item -> blocked, handed to the main session
            self._hold_foreign(it.id, out, d, wt)
            return ""
        if d.action == "handoff":                # machine-side blocker (persistent Cloudflare block / fix session failed too): hand to the main session, never push Alex
            self._edge.add(it.id)
            self._handoff(it.id, d, wt)
            return ""
        if d.action in ("human", "stall"):
            sig = heal_sig(d, it.id, out.detail)
            if sig:
                self._fault_sig[it.id] = sig
            if sig and self._queue_mode and sig == self._breaker_load()["sig"]:
                # previous item was stuck at the same place: let the queue breaker speak once; never push once per item
                self._tripped = {"sig": sig, "decision": d}
                log_event("heal_same_fault", item=it.id, sig=sig)
                return ""
            if self._notify_human(it.id, out, d) and d.fid:
                led.mark_reported(d.fid)
        return ""

    def _park_seen(self, it: B.Item) -> B.Item:
        """Known snapshot for park (source of gen). DB mode (production) = read back from the main backlog source of truth; there is one source, so never take the max with the copy in hand (it may include outbox ops).
        File mode (tests / single-host temporary) may diverge between main worktree and worktree; take the **max** reopen count of the two -- deliberately biased towards "stuck":
        taking the min would, when the main backlog later syncs a pre-start reopen, treat this round's failure as void and re-dispatch with nobody deciding; the max at worst means a human reopen is not enough,
        and the release warning points to `dispatch run <id>` (the safe side). Fall back to the copy in hand only when unreadable."""
        bl = self.backlog
        try:                                   # only the source of truth (read_back without outbox): an unlanded reopen in the optimistic view would inflate gen
            main = bl.read_back(it.id)
        except (B.BacklogError, BD.DbError, OSError):
            return it                          # unreadable (in DB mode dispatch could not get the cross-host lock anyway): fall back to the copy in hand
        if main is None:
            return it
        if bl.db is not None:
            return main
        return main if reopen_gen(main) >= reopen_gen(it) else it

    def _reopen(self, item_id: str, wt: Path | None, why: str) -> bool:
        """Put the item back to open in the main worktree and (file mode) in the worktree -- the session and verify read the worktree copy.
        -> whether the main copy really got reopened this time (already open -> not reopened; park's gen only counts real reopens)."""
        seen: list[B.Backlog] = []
        did = False
        for bl in (self.backlog, self.backlog_at(wt)):
            if any(bl is x for x in seen) or (bl.db is not None and seen):
                continue
            seen.append(bl)
            try:
                if bl.get(item_id).status != "open":
                    bl.transition(item_id, "reopen", why)
                    did = did or bl is seen[0]
            except B.BacklogError:
                if bl is seen[0]:
                    raise
        if did:
            self._own_reopens[item_id] = self._own_reopens.get(item_id, 0) + 1
        return did

    def _run_deploy(self, text: str, wt: Path | None = None) -> tuple[bool, str]:
        try:
            return self._run_deploy_steps(text, wt)
        except (subprocess.SubprocessError, OSError) as e:      # timeout / failed to start: report as "deploy failed" to a human, never crash the queue
            return False, f"部署步骤执行出错:{type(e).__name__} {str(e)[:120]}"

    def _run_deploy_steps(self, text: str, wt: Path | None = None) -> tuple[bool, str]:
        """Pick deploy steps from the text, run them and read back: stale service -> autosync swap + re-check service_version_problem; generated artifacts -> gen then gen --check;
        migrations -> backlog db migrate --execute then status. Every step is read back; any failure -> (False, description).
        Regexes match Chinese selfheal / service texts; result texts stay Chinese (they go into owner notifications)."""
        bin_ = str((wt or self.root) / "bin" / "gideon-dev")     # gen / migrations run in the failing item's worktree (new artifacts / migrations exist only on that branch)
        done: list[str] = []
        if re.search(r"service_stale|旧版本|重启|pm2|reload|autosync", text, re.I):
            gate = self.service_gate or service_version_problem
            bad = gate(self.root, sleep=self.sleep)
            if bad:      # autosync only skips when busy: wait for idle on its behalf, restart (restart-idle), then read back again
                restart = self.idle_restarter or (restart_stale_when_idle if self.service_gate is None else (lambda *a, **k: ([], [])))
                busy, failed = restart(self.root, sleep=self.sleep)
                if any(CODE_NOT_CURRENT in f for f in failed):     # main tree behind: the root cause is not the restart, report it as is
                    return False, ";".join(f for f in failed if CODE_NOT_CURRENT in f)[:200]
                if failed:              # restart failures take precedence over "busy": never mask them with a delayed retry / version read-back (offline processes do not count as stale)
                    return False, f"重启服务失败:{';'.join(failed)[:160]}"
                bad = gate(self.root, sleep=self.sleep)
                if bad and busy:
                    return False, f"{DEPLOY_BUSY}({'、'.join(busy)} 一直有消息在处理),没重启,稍后自动重试"
            if bad:
                return False, f"重启服务读回仍旧版本:{bad[:160]}"
            done.append("服务已在跑新版本(读回)")
        if re.search(r"生成物|gen --check", text, re.I):
            rc, o = self.step_runner([bin_, "gen"])
            rc2, o2 = self.step_runner([bin_, "gen", "--check"]) if rc == 0 else (rc, o)
            if rc != 0 or rc2 != 0:
                return False, f"gen 没过:{(o2 or o)[-160:]}"
            done.append("生成物已在 worktree 重新生成(gen --check 读回无漂移;需提交推送)")
        if re.search(r"迁移|migrate", text, re.I):
            rc, o = self.step_runner([bin_, "backlog", "db", "migrate", "--execute"])
            rc2, o2 = self.step_runner([bin_, "backlog", "db", "status"]) if rc == 0 else (rc, o)
            if rc != 0 or rc2 != 0:
                return False, f"迁移没过:{(o2 or o)[-160:]}"
            done.append("库迁移已执行(db status 读回)")
        return (True, ";".join(done)) if done else (False, "没认出要执行的部署步骤")

    def _live_extra(self, detail: str, wt: Path | None) -> list[tuple[str, str]]:
        """verify returns early for blocked items without checking service version / review. When the text looks like "awaiting live test", check both here:
        problems feed classification -> stale service goes to deploy, unfixed review goes to keep-fixing; never claim "code is live". ops (no worktree) is not checked."""
        if wt is None or not SH._LIVE.search(detail or ""):
            return []
        extra: list[tuple[str, str]] = []           # (problem kind, reason text: merged into the blocker; deploy steps are chosen by text)
        try:
            if bad := (self.service_gate or service_version_problem)(self.root, sleep=self.sleep):
                extra.append((NO_DEPLOY, f"service_stale:{bad}"))
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as e:   # undecidable counts as not live: better not to claim "code is live"
            extra.append((NO_DEPLOY, f"service_stale:服务版本判不了 {type(e).__name__}"))
        try:
            from . import review as RV
            if bad := RV.gate_problem(wt):
                extra.append((NO_REVIEW, f"review 有未修 high/medium:{bad}"))
        except (OSError, ValueError, RuntimeError) as e:
            extra.append((NO_REVIEW, f"review 有未修 high/medium:审查状态读不了 {type(e).__name__}"))
        return extra

    def _run_fix(self, it: B.Item, out: Outcome, d: SH.Decision) -> tuple[SH.Decision, str]:
        """Hand a main-session blocker to the fix session. -> (new decision, re-dispatch prompt): fixed -> one more round to close (non-empty prompt);
        need_alex -> push Alex (one sentence on what he must do, saying the fix session already checked); need_code / not fixed / crashed -> hand to the main session (note, never push).
        Decision notes are owner-facing and stay Chinese."""
        title = self._title(it.id)
        log_event("heal_fix_start", item=it.id, fault=d.fid)
        try:
            fx = (self.fixer or default_fixer)(it.id, title, out.detail)
        except Exception as e:    # the fix session (runner + external CLI) may raise anything: always hand to the main session, never crash the dispatch queue
            fx = None
            log_event("heal_fix_crashed", item=it.id, error=f"{type(e).__name__}: {str(e)[:160]}")
        st = getattr(fx, "status", "") if fx is not None else ""
        concl = getattr(fx, "conclusion", "") if fx is not None else ""
        log_event("heal_fix_done", item=it.id, status=st or "none", conclusion=concl[:200])
        if st == "fixed":
            return (SH.Decision("redispatch", SH.SESSION, concl, fid=d.fid),
                    HEAL_FIX_PROMPT.format(conclusion=concl[:400], evidence=getattr(fx, "evidence", "")[:300]))
        if st == "need_alex":           # parse allows todo to default to "不用你做" (nothing for you to do): then use the conclusion as what he must do
            todo = getattr(fx, "todo", "")
            todo = concl if not todo or "不用你做" in todo else todo
            return SH.Decision("human", SH.SESSION, "修复会话查过了,这一步只有你能做", ask=todo,
                               who="修复会话查过了,剩下这一步只有你能做;这单已暂停等你", fid=d.fid), ""
        why = {"need_code": "修复会话说要改代码", "unresolved": "修复会话没修成"}.get(st, "修复会话没跑通")
        extra = f":{concl[:160]}" if concl else ""
        if st == "need_code" and getattr(fx, "code_change", ""):
            extra += f";要改:{fx.code_change[:200]}"
        return SH.Decision("handoff", SH.SESSION, f"卡点是主会话能做的事,{why}{extra}", tried=["交修复会话 1 次"], fid=d.fid), ""

    def _handoff(self, item_id: str, d: SH.Decision, wt: Path | None) -> None:
        """Hand to the main session / fix session: the item stays parked (visible under stuck in `dispatch status`), a note on the item says where it is stuck and
        how to continue (reopen after checking egress to re-dispatch); log an event. Never push Alex, never in the daily digest (it was not "handled automatically").
        The note stays Chinese: it starts with the 「交主会话:」 (hand to main session:) marker that selfheal / the main session look for."""
        self._handled.add(item_id)
        how = ("主会话把卡点做完后 backlog reopen 即重派" if d.kind == SH.SESSION else
               "查出口网络 / 手工 claude -p 试通后 backlog reopen 即重派")
        text = f"交主会话:{d.note};{'、'.join(d.tried)}。{how}"
        log_event("heal_handoff", item=item_id, cause=d.kind, note=d.note, fault=d.fid)
        try:
            self.backlog.transition(item_id, "note", text)
        except (B.BacklogError, BD.DbError, OSError) as e:      # a note that cannot be written does not affect park; the event log keeps a trace
            log_event("heal_handoff_note_failed", item=item_id, error=str(e)[:200])

    def _hold_foreign(self, item_id: str, out: Outcome, d: SH.Decision, wt: Path | None) -> None:
        """Domain dev gate backstop hit: park already happened in `_dispatch`; here the **main** item is set to blocked with a reason starting with 「主会话:」
        naming the files / commits; never push Alex, never in the queue summary (not even when the queue stops, `_foreign`), not a consecutive failure (`_edge`).
        If the session wrote done, reopen first (counted as a self-heal reopen): **before** the reopen, re-park with the post-reopen count -- otherwise the reopen
        voids the park, and if the block cannot be written / the process exits between the two steps, the queue would re-dispatch before the main session checks; the cost is that if the reopen
        itself fails, park has one extra count and after the main session reopens it must be named via `dispatch run <id>` (better to over-block). The worktree copy (file mode) only follows
        the reopen and is never set to blocked: the main session reopens from the main checkout to re-dispatch. The start snapshot is cleared (after the main session reopens, re-dispatch starts from the new origin/main).
        Cannot write -> fall back to `_handoff`'s note (park still blocks)."""
        self._handled.add(item_id)
        self._edge.add(item_id)
        self._foreign.add(item_id)
        self._lands.pop(item_id, None)
        why = out.detail
        why = why if why.startswith("主会话") else f"主会话:{why}"   # 「主会话:」 = "main session:" marker
        log_event("heal_hold_foreign", item=item_id, fault=d.fid)
        try:
            main = self.backlog.get(item_id)
            if {main.status, self.backlog_at(wt).get(item_id).status} & {"done", "dropped"}:
                if main.status != "open":            # the main copy will really be reopened (same criterion as `_reopen`)
                    park(out, seen=seen_reopened_now(main))
                self._reopen(item_id, wt, "dispatch: domain dev gate backstop hit, reopen before block")
            verb = "note" if self.backlog.get(item_id).status == "blocked" else "block"
            self.backlog.transition(item_id, verb, why[:1800])
        except (B.BacklogError, BD.DbError, OSError) as e:
            log_event("heal_hold_foreign_failed", item=item_id, error=str(e)[:200])
            self._handoff(item_id, d, wt)

    def _notify_human(self, item_id: str, out: Outcome, d: SH.Decision) -> bool:
        """Needs Alex / self-heal stopped -> push now (first line: item id + plain title); the end-of-queue summary is no longer the only outlet."""
        if not self.notify:
            self._handled.add(item_id)
            return True
        head, body = (SH.live_text(item_id, self._title(item_id), d) if d.action == "await_live"
                      else SH.human_text(item_id, self._title(item_id), d, out.detail))
        log_event("notify_human", item=item_id, evidence=out.line()[:300])     # raw evidence goes to the log; the push body keeps only three plain-language parts
        err = R.push_passive(head, body, category="dispatch")
        if err:                      # push failed: do not record as reported; the next tick / queue summary reports again (human items must never be lost)
            log_event("notify_human_failed", item=item_id, error=err)
            self.ledger().unsent_add(item_id, d.fid, head, body)       # tick resends it (flush_unsent)
            return False
        self._handled.add(item_id)
        return True

    def _title(self, item_id: str) -> str:
        try:
            return self.backlog.get(item_id).title
        except (B.BacklogError, OSError, KeyError):      # unreadable title does not block the notification
            return ""

    def _notice(self, o: Outcome) -> str:
        return notice_line(o, self._title(o.item))

    def _item(self, item_id: str) -> B.Item | None:
        """Item used by summary notices: prefer the copy read during verification (in file mode the worktree is gone and the main tree's copy may be stale)."""
        if item_id in self._verified_items:
            return self._verified_items[item_id]
        try:
            return self.backlog.get(item_id)
        except (B.BacklogError, OSError, KeyError):      # unreadable does not block the notification
            return None

    def _summary(self, outcomes: list[Outcome], head: str) -> str:
        """Summary notice body: finished items are described by "latest note + full evidence", never by rewriting the old title; a weak read-back says
        "the call succeeded, but nobody confirmed hearing / seeing it". Code assembles it, then passes the plain-language gate (with fact check); if it fails, use the code template."""
        from . import donenotice as DN
        by_id = {o.item: o for o in outcomes}
        return DN.body(outcomes, self._item, lambda f: notice_line(by_id[f["id"]], f["title"]), head,
                       RESULT_PLAIN, rewrite=self.notice_rewrite)

    def _drive(self, it: B.Item, rl: R.Relay, wt: Path | None, ops: bool = False, extra: str = "") -> Outcome:
        cwd = wt if wt is not None else self.root
        self._last_kinds = ()
        rl.on_timeout = lambda _rc, rnd: self._timeout_report(it, rl, wt, rnd)
        note = CODEX_NOTE if getattr(rl, "codex", None) is not None else ""
        from contextlib import nullcontext
        with (rl.guard() if hasattr(rl, "guard") else nullcontext()):     # register the watch lock for the first run too, so `relay stop` can stop it
            rc = self._first_run(rl, self.prompt(it, rl, wt) + note + extra, cwd)
        R.log_event(rl.sdir, "dispatch_first_run", item=it.id, rc=rc)
        if rc == -9:
            self._timeout_report(it, rl, wt, 0)
        sf = rl.session_file()
        if sf is None:                    # the session never started: relay would wait forever for the session file, do not enter it
            self._first_run_fault(rl, rc)
            return Outcome(it.id, UNVERIFIED, f"会话没起来 rc={rc},看 {rl.sdir}/run-000.json", rl.session_id, agent=rl.agent)   # 「会话没起来」 (session did not start) is a selfheal TRANSIENT marker
        # first run ended normally without a closing marker -> treat it as "our own resumed round"; relay nudges after 2 minutes instead of waiting for the nudge threshold
        rl.own_last_uuid = (rl.state_of(sf) if hasattr(rl, "state_of") else Q.session_state(sf)).uuid
        rl.proc_gone = rc < 0             # killed by a signal / hit the cap: the process is dead; even if the last entry is a tool call, resume with the short ENDED threshold
        repairs = 0
        while True:
            why = self._watch(rl)         # rate limits / stalls are all handed to relay until a done / blocked marker
            v = self.verify(it.id, wt, ops=ops)
            if v.result == VERIFIED and not why.startswith(R.DONE):
                v = Verdict(UNVERIFIED, f"item is done but relay ended with reason {why}")
            elif v.result == UNVERIFIED and why.startswith(R.BLOCKED):
                v = Verdict(BLOCKED, f"{why};{v.detail}", v.problems)
            if not v.repairable or repairs >= self.max_repairs:     # if relay did not end with done, it cannot be repairable
                break
            repairs += 1                  # the session says done but verification failed: resume it with the failed checks, then verify again
            R.log_event(rl.sdir, "dispatch_repair", item=it.id, round=repairs,
                        problems=[p.line() for p in v.problems])
            (rl.sdir / R.DONE).unlink(missing_ok=True)
            tmpl = OPS_REPAIR_PROMPT if ops else REPAIR_PROMPT
            rl.prompt = tmpl.format(
                n=repairs, max=self.max_repairs, id=it.id, expert=it.expert,
                problems="\n".join(f"- {p.line()}" + (f" → {hint.format(id=it.id)}" if (hint := _fix_hint(p.kind, ops)) else "")
                                   for p in v.problems), done_cmd="{done_cmd}", block_cmd="{block_cmd}")
            rl.kick = f"verify_repair_{repairs}"
        result, detail = v.result, v.detail
        self._last_kinds = tuple(p.kind for p in v.problems)
        if result == UNVERIFIED and repairs:
            result, detail = BLOCKED, f"核验没过,修复 {repairs} 轮仍不过:{detail}"   # boilerplate stripped by selfheal (_BOILER)
        if result == VERIFIED:
            if not ops:
                note = self.cleanup(it.id)
                if note:
                    detail = f"{detail} (cleanup: {note})"
        elif not ops:
            detail = f"{detail}(worktree 留着:{wt})"   # 「worktree 留着」 = "worktree kept"; stripped by selfheal (_BOILER)
        return Outcome(it.id, result, detail, rl.session_id, agent=rl.agent)

    def _first_run_fault(self, rl: R.Relay, rc: int) -> None:
        """Claude's first run exited because of the account (auth / revoked / out of credit) before writing a session file: report to the pool (cool this account) and leave a relay-style `fault`;
        dispatch re-dispatches on another account / engine, never parks it as "session did not start". Codex switches accounts itself in `_first_run_codex`."""
        if getattr(rl, "fault", None) or getattr(rl, "codex", None) is not None:
            return
        from ..agents import acctfault as AF
        from ..agents import claude as CL
        try:
            text = (rl.sdir / "run-000.json").read_text(encoding="utf-8", errors="replace")[-4000:]
        except OSError:
            return
        if rc == 0:                       # rc=0 can also be an is_error account fault; long output is a model answer, never use it to judge the account
            try:
                err = bool(json.loads(text).get("is_error"))
            except (ValueError, AttributeError):
                err = False
            if not err and len(text.strip()) > CL.BANNER_MAX_CHARS:
                return
        k = CL.classify_failure(text)     # the pool's Claude vocabulary (session limit etc.) first; transient (Cloudflare) does not count as a broken account
        kind = {"rate_limited": AF.LIMITED, "auth": AF.AUTH}.get(k) or ("" if k == "transient" else AF.account_fault(text))
        if not kind:
            return
        auth = getattr(rl, "auth", None)
        account = getattr(auth, "account", "") if auth is not None else ""
        if auth is not None and account:
            from ..agents.cooldown import DEFAULT_LIMIT_S
            if kind == AF.LIMITED:
                auth.limited(time.time() + DEFAULT_LIMIT_S, text[-160:])
            else:
                auth.auth_failed()
        rl.fault = {"engine": DE.CLAUDE, "account": account, "account_id": R.account_id(auth), "kind": kind,
                    "detail": text[-300:]}
        R.log_event(rl.sdir, "account_fault", engine=DE.CLAUDE, account=account, cause=kind)

    def _watch(self, rl: R.Relay) -> str:
        """Run relay until it returns an end reason. If a relay the session started itself (old habit) holds the lock -> wait for it to end or for a marker;
        never treat "already running" as the session having ended and verify (that once caused a false unverified)."""
        while True:
            why = rl.run()
            if why != R.ALREADY:
                return why
            R.log_event(rl.sdir, "dispatch_relay_busy", note="another relay inside the session is watching; waiting for it to end or for a closing marker")
            while R.lock_held(rl.sdir) and not R.marker(rl.sdir):
                rl.sleep(R.POLL_SEC)
            mk = R.marker(rl.sdir)
            if mk:
                return f"{mk[0]}: {mk[1]}"
            # that relay exited without leaving a marker: we take over watching

    def _timeout_report(self, it: B.Item, rl: R.Relay, wt: Path | None, rnd: int) -> None:
        """A round hit run_timeout_sec and was killed -9: record which item, which round, unpushed commits / changed files in the worktree, and Bark.
        Should the cap scale with item size? No -- after the kill relay resumes with the short threshold, and the cap is only per round;
        the real remedy is splitting big items before starting (the >40 files hint in PROMPT)."""
        unpushed, files = "?", "?"
        if wt is not None:
            rc1, o1 = self.git(wt, "rev-list", "--count", "origin/main..HEAD")
            rc2, o2 = self.git(wt, "diff", "--name-only", "origin/main")
            unpushed = o1.strip() if rc1 == 0 else "?"
            files = str(len([x for x in o2.splitlines() if x.strip()])) if rc2 == 0 else "?"
        hours = round(self.run_timeout_sec / 3600, 1)
        R.log_event(rl.sdir, "dispatch_run_timeout", item=it.id, round=rnd, limit_h=hours,
                    unpushed_commits=unpushed, changed_files=files)
        if self.notify:
            R.push_passive(f"Gideon 派活:{it.id} 撞 {hours}h 单轮上限被掐",   # owner-facing push (Chinese by design)
                           f"第 {rnd} 轮;worktree 未推提交 {unpushed} 个、相对 origin/main 改 {files} 个文件;relay 会接着续跑。", category="dispatch")

    def _first_run_codex(self, rl: R.Relay, prompt: str, cwd: Path) -> int:
        """Codex first run: write the account into this session's CODEX_HOME, send the prompt on stdin, delete auth.json afterwards, record the thread id.
        Exited on rate limit / auth failure before writing a rollout (an account issue; the session does not exist yet so relay cannot take over) -> cool this account and start again on the next,
        until accounts run out (it used to record "session did not start" directly)."""
        from . import codexdev as CXD
        from ..agents.cooldown import DEFAULT_LIMIT_S
        env = rl.codex.env({**R.child_env(), **rl.extra_env})
        rl.sdir.mkdir(parents=True, exist_ok=True)
        out = rl.sdir / "run-000.json"
        tried: set = set()
        last: dict = {}                   # last account switched away from (all tried and still failing -> relay-style `fault`, dispatch switches engine)
        while True:
            run_env = dict(env)
            if rl.auth is not None:
                key = None
                # only the first attempt sleeps waiting for an account: when retrying on another account and none is available, give up (otherwise it held the lock for hours after the last account failed)
                if (tried or rl.wait_for_account() == "ok") and (add := rl.auth.pick()) is not None:
                    key = (rl.auth.account, getattr(rl.auth, "_fp", ""))     # the same account with a refreshed token is worth another try
                if key is None or key in tried:
                    R.log_event(rl.sdir, "dispatch_no_account", engine=DE.CODEX)
                    rl.fault = last or {"engine": DE.CODEX, "account": "", "kind": "no_account", "detail": "no usable account"}
                    return -3
                run_env.update(add)
                tried.add(key)
                R.log_event(rl.sdir, "dispatch_account", account=rl.auth.account, engine=DE.CODEX)
            # renew the dev credential only after the account wait, right before starting (renewing then sleeping could let it expire mid-run)
            if rl.before_run is not None and rl.before_run() is False:
                R.log_event(rl.sdir, "before_run_failed", error="could not renew the dev credential")
                return -4
            try:
                if rl.auth is not None and hasattr(rl.auth, "materialize"):
                    rl.auth.materialize()
                rc = CXD.run_round(rl.codex.first_argv(), prompt, run_env, cwd, out, self.run_timeout_sec)
            finally:
                if rl.auth is not None and hasattr(rl.auth, "after_run"):
                    rl.auth.after_run()
            if rc == -2:
                R.log_event(rl.sdir, "dispatch_spawn_failed", error=f"failed to start {rl.codex.codex_bin}")
            R.log_event(rl.sdir, "dispatch_codex_thread", thread=rl.codex.capture_thread(out) or "(not captured)")
            fail, _ = CXD.run_failure(out)
            kind = CXD.CX.classify(fail) if fail else ""
            if rl.session_file() is not None or rl.auth is None or kind not in ("rate_limited", "auth"):
                return rc
            R.log_event(rl.sdir, "dispatch_codex_account_failed", account=rl.auth.account, cause=kind, detail=fail[-200:])
            last = {"engine": DE.CODEX, "account": rl.auth.account, "account_id": R.account_id(rl.auth),
                    "kind": "limited" if kind == "rate_limited" else "auth", "detail": fail[-300:]}
            if kind == "rate_limited":
                rl.auth.limited(rl.auth.now() + DEFAULT_LIMIT_S, fail[-160:])
            else:
                rl.auth.auth_failed()

    def _first_run(self, rl: R.Relay, prompt: str, cwd: Path) -> int:
        if getattr(rl, "codex", None) is not None:
            return self._first_run_codex(rl, prompt, cwd)
        cmd = [self.claude_bin, "-p", "--session-id", rl.session_id, "--agent", rl.agent,
               *rl.model_args(),
               "--permission-mode", rl.permission_mode, "--output-format", "json", prompt]
        env = R.child_env()
        env.update(rl.extra_env)          # DISPATCH_ENV: relay start inside the session is a no-op, and the opening injection no longer suggests starting relay
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        rl.sdir.mkdir(parents=True, exist_ok=True)
        if self.auth is not None:         # managed account: the token travels only via env; logs record only the account name
            if rl.wait_for_account() != "ok" or (add := self.auth.pick()) is None:
                R.log_event(rl.sdir, "dispatch_no_account")
                rl.fault = {"engine": DE.CLAUDE, "account": "", "kind": "no_account", "detail": "no usable account"}
                return -3
            env.update(add)
            R.log_event(rl.sdir, "dispatch_account", account=self.auth.account)
        try:
            with (rl.sdir / "run-000.json").open("w", encoding="utf-8") as out:
                return subprocess.run(cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                      stderr=subprocess.STDOUT, timeout=self.run_timeout_sec).returncode
        except subprocess.TimeoutExpired:
            return -9
        except OSError as e:
            R.log_event(rl.sdir, "dispatch_spawn_failed", error=str(e))
            return -2

    # ---- one at a time ----
    def run(self, item_id: str | None = None, max_items: int = 1) -> list[Outcome]:
        """With item_id, dispatch only that item; otherwise dispatch from the queue until nothing is left, the limit is hit, or MAX_CONSECUTIVE_FAILS consecutive failures.
        A failed item is already marked blocked + Bark in dispatch_one; the queue does not stop for it."""
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        lock = (sd / LOCK).open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return [Outcome(item_id or "-", REFUSED, "another dispatch is already running (one at a time)")]
        lock.write(str(os.getpid()))
        lock.flush()
        outcomes: list[Outcome] = []
        stopped = False
        xl = None
        try:
            xl, why = self._cross_host_lock()
            if why:
                return [Outcome(item_id or "-", REFUSED, why)]
            if item_id:
                why = self._preflight(xl, self._peek(item_id))
                outcomes.append(Outcome(item_id, DEFERRED, why) if why else self.dispatch_one(item_id))
            else:
                fails = 0
                #: items dispatched this round -> reopen count at start + self-heal's own reopens: any excess = an external reopen
                #: (main session reopened after manual cooldown clearing, including during dispatch) -> may be dispatched again this round
                seen: dict[str, int] = {}
                self._queue_mode = True
                while len(outcomes) < max_items:
                    if drained():
                        log_event("drained", note="drained: not taking the next item")
                        break
                    # Write only after confirming the lock is alive: `_lock_problem` does not sleep and sits before `next_item` --
                    # never the other way round (pick `next_item` first and break when nothing is selectable because only items with dead dependencies remain):
                    # then `_propagate_blocked_deps` would never run and those items would stay open forever. Nor may the account/memory-sleeping
                    # `_preflight` be used here -- the queue may have nothing dispatchable, and we should not sleep waiting for an account
                    # (confirming the lock is alive before writing is required; sleeping for an account is not).
                    if why := self._lock_problem(xl):
                        outcomes.append(Outcome("-", DEFERRED, why))
                        break
                    self._propagate_blocked_deps()
                    it = self.next_item(skip=seen)
                    if it is None:
                        break
                    if why := self._preflight(xl, it):     # only here do the memory / account checks that may sleep
                        outcomes.append(Outcome(it.id, DEFERRED, why))     # deferral is not a failure and not parked; next tick retries
                        break
                    g0, own0 = reopen_gen(it), self._own_reopens.get(it.id, 0)
                    self._edge.discard(it.id)
                    outcomes.append(self.dispatch_one(it.id))
                    seen[it.id] = g0 + self._own_reopens.get(it.id, 0) - own0      # count at start + self-heal's own reopens
                    if it.id not in self._edge and self._breaker_check(it, outcomes[-1]):
                        break              # same fault across several items: dispatch stopped and Alex DMed once; never keep burning items
                    if it.id in self._edge:        # stuck on egress network (Cloudflare): backed off / handed to the main session, not a consecutive failure (stopping the queue pushes Alex)
                        continue
                    fails = 0 if outcomes[-1].result == VERIFIED else fails + 1
                    if fails >= MAX_CONSECUTIVE_FAILS:
                        stopped = True     # several failures in a row usually means a broken environment: stop and wait for a human
                        break
        finally:
            if xl is not None:
                xl.release()
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
        # Blockers already reported / self-healed are not repeated in the summary; when the queue stops everything is listed, except domain dev gate backstop hits, which only go to the main session.
        # Summary titles below are owner-facing (Chinese by design).
        outcomes_to_tell = ([o for o in outcomes if o.item not in self._foreign] if stopped else
                            [o for o in outcomes if o.item not in self._handled])
        if outcomes_to_tell and self.notify and any(o.result != DEFERRED for o in outcomes_to_tell):
            ok = all(o.result in (VERIFIED, DEFERRED) for o in outcomes_to_tell)
            title = (f"连续 {MAX_CONSECUTIVE_FAILS} 条失败,队列已停" if stopped else
                     "都做完了" if ok else "跑完了,有几条要你看")
            R.push_passive("Gideon 派活:" + title, self._summary(outcomes_to_tell, title), category="dispatch")
        return outcomes

    def _cross_host_lock(self) -> tuple[object | None, str]:
        """-> (acquired lock or None, refusal reason); file mode has no cross-host lock -> (None, "")."""
        try:
            xl = self.xlock_factory() if self.xlock_factory else DL.for_root(self.root)
        except Exception as e:  # noqa: BLE001 -- transport not registered / config broken: refuse; never treat it as "no cross-host lock"
            return None, f"cannot create the cross-host lock: {str(e)[:200]}"
        if xl is None:
            return None, ""
        try:
            if xl.acquire():
                return xl, ""
            return None, f"another host is dispatching (cross-host lock held by {xl.holder}; one at a time)"
        except DL.DbLockError as e:
            return None, f"cannot acquire the cross-host lock (gideon DB unreachable; never dispatch on the local lock alone): {str(e)[:200]}"

    def _lock_problem(self, xl) -> str:
        """Is the cross-host lock still alive -- without sleeping, separate from the memory / account checks in `_preflight` that may sleep:
        DB writes such as `_propagate_blocked_deps` only need the lock confirmed alive; they need not (and should not) queue for an account first."""
        if xl is not None and not xl.alive():
            return "cross-host lock DB connection lost (lock released); not dispatching further"
        return ""

    def _peek(self, item_id: str) -> B.Item | None:
        try:
            return self.backlog.get(item_id)
        except (B.BacklogError, BD.DbError, OSError):
            return None

    def needs_claude(self, it: B.Item | None) -> bool:
        """Will this item use Claude and need a Claude account: codex requested and not an ops item -> no; auto with all Claude accounts cooling but
        codex usable -> no (it switches to codex); ops items only use claude -> yes."""
        ops = it is not None and it.kind == OPS_KIND
        if not ops and it is not None and (wt := worktree_dir(it.id)).exists() and self._codex_worktree_problem(wt):
            return True                   # a reused old worktree cannot start codex and falls back to claude
        if self.engine == DE.CODEX and not ops:
            return False
        return not (self.engine == DE.AUTO and not ops and self.codex_ready()[0])

    def _preflight(self, xl, it: B.Item | None = None) -> str:
        """Before each item: cross-host lock still held, enough memory, an account available (all cooling -> sleep until thaw instead of spinning). Returns the deferral reason; empty = go.
        it = the item to dispatch (decides whether it uses Claude, `needs_claude`); None = assume Claude."""
        if why := self._lock_problem(xl):
            return why
        mb = self.mem_probe()
        if mb is not None and mb < MIN_FREE_MB:
            log_event("deferred_low_memory", available_mb=mb, min_mb=MIN_FREE_MB)
            return f"free memory {mb} MB < {MIN_FREE_MB} MB, deferred"
        logged = False
        if self.auth is not None:
            while self.auth.pick() is None:
                if not self.needs_claude(it):     # codex requested / auto can switch to codex: do not sleep for a Claude account
                    log_event("claude_cooling_use_codex", engine=self.engine, note="all Claude accounts cooling; this item uses codex, no sleep")
                    break
                free = self.auth.next_free_at()
                if free is None:
                    return "no usable Claude account in the source of truth"
                if not logged:
                    log_event("accounts_cooling", until=datetime_utc(free))
                    logged = True
                # sleep in segments (each <= 60 s, then re-check): no oversleeping after lid close / hibernation; zero requests while waiting (only the local cooldown file and credential copy are read)
                self.sleep(min(60.0, max(1.0, free - self.auth.now())))
        return ""

    def _record(self, kind: str, rec: dict) -> None:
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        if kind == "current":
            (sd / "current.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        else:
            with (sd / "history.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": R.now_utc().isoformat(timespec="seconds"), **rec}, ensure_ascii=False) + "\n")


def account_sig(fault: dict) -> str:
    """Account fault identity: `account:<engine>:<account>:<kind>` (same account, same kind of fault stays the same identity across items / messages)."""
    # pool id first (paid key `codex-api:codex_a` and subscription `codex:codex_a` with the same name are two credentials; never merge them)
    who = fault.get("account_id") or fault.get("account", "")
    return f"account:{fault.get('engine', '')}:{who}:{fault.get('kind', '')}"


def heal_sig(d: SH.Decision, item: str, text: str) -> str:
    """Fault identity of a self-heal human report (compared across items): only human / transient classes (REVIEW / PROCESS identities are fixed per item and always match across items; never use them for the breaker).
    Never reuse fid's digit-stripping hash (it would turn "authorize device A12 / B34" into one): strip only this item's id and its worktree path,
    keep other digits / paths / URLs."""
    if not d.fid or d.kind not in (SH.HUMAN, SH.TRANSIENT):
        return ""
    norm = (text or "").replace(str(worktree_dir(item)), "#").replace(item, "#").strip()[:300]
    return f"{d.kind}:{hashlib.sha1(norm.encode()).hexdigest()[:8]}"


def breaker_text(sig: str, items: list[str], n: int, out: Outcome, d: SH.Decision | None) -> tuple[str, str]:
    """Breaker DM: first line says which account / fault; body has three plain parts (stuck on / what you need to do / dispatch state). No raw text, no per-item details. Owner-facing, Chinese by design."""
    from ..agents import acctfault as AF
    who = "、".join(items[:6])
    if sig.startswith("account:"):
        engine, kind = sig.split(":", 1)[1].split(":", 1)[0], sig.rsplit(":", 1)[-1]
        f = out.fault or {}
        name = f.get("account_id") or f.get("account") or ("号都" if kind == "no_account" else "本机登录的号")
        detail = f.get("detail", "") or out.detail
        ask = ("所有号都在冷却 / 不可用:看一眼号池(`bin/gideon agent status`)" if kind == "no_account"
               else AF.plain_ask(detail))
        tail = (f"派活已暂停(连着 {n} 次都撞上:{who};这些单已放回队列,没算它们卡住)。"
                "处理好后对系统机器人说「恢复派活」(或 `bin/gideon-dev dispatch resume`)。")
        return (f"Gideon 派活:{engine} 号 {name} 坏了,派活已暂停",
                f"卡在:{engine} 号 {name} 用不了(换号 / 换引擎也没绕过去)。\n要你做:{ask}。\n{tail}")
    what = d.note if d is not None and d.note else "同一个卡点"
    tail = (f"派活已暂停。这几单已挂起(park):{who};处理好后 `bin/gideon-dev backlog reopen <单号>` 放回,"
            "再对系统机器人说「恢复派活」。")
    return (f"Gideon 派活:连着 {n} 单卡在同一处,派活已暂停",
            f"卡在:{what}(每单都一样,多半是环境 / 号的问题,不是排期本身)。\n要你做:看一眼 `bin/gideon-dev dispatch status`"
            f" 里最近的卡点。\n{tail}")


def datetime_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="minutes")


def log_event(kind: str, **fields) -> None:
    """Queue-level events (deferral, drain, tick decisions) -> `<state dir>/dispatch/events.jsonl` + stdout (dispatch.log when in the background)."""
    R.log_event(state_dir(), kind, **fields)


def _darwin_available_mb(runner=subprocess.run) -> int | None:
    """macOS free memory (MB) = vm_stat free + inactive + speculative + purgeable pages x page size (close to Activity Monitor's "available")."""
    try:
        out = runner(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
        size = int(re.search(r"page size of (\d+) bytes", out).group(1))
        pages = sum(int(m.group(1)) for k in ("free", "inactive", "speculative", "purgeable")
                    if (m := re.search(rf"Pages {k}:\s+(\d+)", out)))
        return pages * size // (1024 * 1024)
    except (OSError, AttributeError, ValueError, subprocess.SubprocessError):
        return None


def available_mb() -> int | None:
    """Free memory on this host (MB); Linux reads MemAvailable from /proc/meminfo, macOS reads vm_stat; undecidable -> None (no guard)."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return _darwin_available_mb() if sys.platform == "darwin" else None


def drained() -> bool:
    return (state_dir() / DRAIN).exists()


def set_drain(on: bool, note: str = "") -> None:
    p = state_dir() / DRAIN
    if on:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"{R.now_utc().isoformat(timespec='seconds')} {note}".strip() + "\n", encoding="utf-8")
    else:
        p.unlink(missing_ok=True)


#: Drain reason written when autosync pulls new code and finds dispatch's dependencies (deploy.DISPATCH_DEPS) changed; only a drain carrying
#: this note is cleared automatically by `_release_reload_if_idle` -- a manual `dispatch drain` is never touched.
RELOAD_NOTE = "autosync: code changed; drain clears automatically once the current item is done"


def _running_or_unknown() -> bool:
    """If running() cannot tell, treat it as busy (better wait another round than start a new queue / clear the drain prematurely)."""
    try:
        return running()
    except OSError:
        return True


def request_reload() -> str:
    """Called by autosync after pulling new code when dispatch's code changed in that pull (see deploy.reload_stale).
    Dispatching -> never kill the running session, only drain: the queue's `run()` loop sees the drain after the current item and exits
    (the existing use of `drain()`); the next `dispatch tick` (a fresh process started after the pull) calls
    `_release_reload_if_idle` first, sees the queue has exited, clears the drain and resumes; no human needed.
    Not running -> nothing to do; the next start uses the new code anyway."""
    if not _running_or_unknown():
        return "dispatch queue is not running; the next start uses the new code"
    if not drained():
        set_drain(True, RELOAD_NOTE)
    return "dispatch queue is busy; drained (after the current item the next tick clears the drain and resumes on the new code)"


def _release_reload_if_idle() -> None:
    """Called at the start of `tick()`: drained earlier because code changed and the queue has now exited -> clear the drain and continue
    (this process already started after the pull); if busy-ness cannot be determined, leave it for the next round."""
    if _running_or_unknown():
        return
    p = state_dir() / DRAIN
    try:
        note = p.read_text(encoding="utf-8") if p.exists() else ""
    except OSError:
        return
    if RELOAD_NOTE in note:
        set_drain(False)
        log_event("reload_cleared", note="code reloaded; drain cleared automatically")


def default_auth_mode(host: str) -> str:
    return "managed" if host in MANAGED_AUTH_HOSTS else "login"


def make_dispatcher(auth_mode: str = "", config_dir: str = "", **kw) -> Dispatcher:
    """For CLI / tick: choose the account source by host identity. managed = NAS source-of-truth managed accounts + fixed config dir; login = the account logged in under config_dir."""
    from ..agents.base import which
    from ..hostid import host_id
    mode = auth_mode or default_auth_mode(host_id())
    if kw.get("claude_bin", "claude") == "claude":     # cron does not source the profile: ~/.local/bin is not on PATH
        kw["claude_bin"] = which("claude", "CLAUDE_BIN") or "claude"
    if kw.get("codex_bin", "codex") == "codex":
        kw["codex_bin"] = which("codex", "GIDEON_CODEX_BIN") or "codex"
    kw["engine"] = DE.requested(kw.get("engine", ""))   # CLI / tick default auto (overridable via env GIDEON_DEV_ENGINE)
    if mode == "managed":
        from ..agents.claude import SessionAuth
        return Dispatcher(auth=SessionAuth(), config_dir=SessionAuth.config_dir(), **kw)
    return Dispatcher(**({"config_dir": Path(config_dir)} if config_dir else {}), **kw)


def has_pending_dep_cascade(bl: B.Backlog) -> bool:
    """Is there an `open` item depending on another item that is already `blocked`/`dropped` -- even when `next_item()` has no
    candidate, the queue should start once so the lock-holding `run()` loop really writes the cascaded `blocked` (`tick()` used to look only at
    whether `next_item()` had a candidate, and these items stayed `open` forever with nobody watching -- their status is not `blocked`,
    so nothing treats them as needing attention). Never filter by `auto`: `_propagate_blocked_deps` treats auto and manual items alike,
    so filtering here would leave a manual item with a dead dependency waiting forever; this criterion must match it exactly. Read-only;
    the actual write is `Dispatcher._propagate_blocked_deps` (lock holder only)."""
    items = bl.items()
    status = {i.id: i.status for i in items}
    return any(i.status == "open" and
              any(status.get(d) in ("blocked", "dropped") for d in i.depends_on) for i in items)


def tick(max_items: int, spawn: Callable[[list[str]], int] | None = None, d: Dispatcher | None = None) -> tuple[int, str]:
    """Scheduler entry point (the server's dispatch-queue): start the queue in the background when appropriate. -> (rc, description); rc 0 = normal (including "nothing to start"), 1 = DB unreachable.
    Order: auto-clear a "reload drain" (this process already started after the pull, see `_release_reload_if_idle`) -> drain ->
    already running locally -> no auto items and no pending dependency cascade (`has_pending_dep_cascade`) -> memory -> accounts (only when there really is
    an item to dispatch; a pure cascade needs no account) -> cross-host lock (try and release; the started queue process holds it for real)."""
    _release_reload_if_idle()
    try:                                  # daily digest of self-heals / recoveries (best effort, never blocks starting the queue)
        flush_unsent(SH.Ledger(state_dir()))
        send_daily_summary(SH.Ledger(state_dir()))
    except (OSError, ValueError, KeyError) as e:
        log_event("daily_summary_failed", error=str(e)[:160])
    if drained():
        return 0, "drained (dispatch drain), not starting"
    if running():
        return 0, "a dispatch is already running on this host"
    d = d or make_dispatcher()
    it = d.next_item()
    if it is None and not has_pending_dep_cascade(d.backlog):
        return 0, "no auto-dispatchable items in the queue"
    if it is not None:
        # Memory / account checks only when a session will really start (the memory check used not to distinguish
        # the two cases: a pure cascade starts no session, yet tight memory would defer it too and items with dead dependencies would stay
        # open -- the account check already skipped via `it is not None`; memory was the missing half).
        mb = d.mem_probe()
        if mb is not None and mb < MIN_FREE_MB:
            log_event("deferred_low_memory", available_mb=mb, min_mb=MIN_FREE_MB, by="tick")
            return 0, f"free memory {mb} MB < {MIN_FREE_MB} MB, deferred"
    if (it is not None and d.auth is not None and d.auth.pick() is None
            and d.needs_claude(it)):     # this item uses codex (requested / auto can switch) -> start even if all Claude accounts are cooling
        free = d.auth.next_free_at()
        return 0, ("no usable Claude account in the source of truth" if free is None else f"all accounts cooling, earliest thaw {datetime_utc(free)}")
    xl, why = d._cross_host_lock()
    if why:
        return (1 if "unreachable" in why or "cannot create" in why else 0), why
    if xl is not None:
        xl.release()
    argv = ["dispatch", "queue", "--max", str(max_items)]
    pid = (spawn or (lambda a: R.spawn_detached(a, state_dir() / "dispatch.log")))(argv)
    next_desc = it.id if it is not None else "(only a blocked cascade, nothing to dispatch)"
    log_event("tick_started", item=it.id if it is not None else "-", pid=pid)
    return 0, f"queue started in the background (pid {pid}), next {next_desc}"


SERVER_HOST = "server"      # fallback dispatch host (when no host in machines.toml is marked dispatcher)


def dispatch_host() -> str:
    """Which host dispatches: the one with `dispatcher = true` in machines.toml (exactly one); unreadable / unmarked -> SERVER_HOST."""
    try:
        ids = [m.id for m in C.load(check_handlers=False).machines if m.dispatcher]
    except Exception:                                  # unreadable config must not open the gate: fall back to server
        return SERVER_HOST
    return ids[0] if len(ids) == 1 else SERVER_HOST


def server_gate(host: str | None = None) -> str:
    """run / start / queue / tick dispatch only on the dispatch host (= the dispatcher in machines.toml, no longer hard-coded to server).
    -> refusal text; empty = allowed. Unknown host identity is refused too (fail-closed). The check lives in the CLI entry; the Dispatcher class itself ignores the host."""
    from .. import hostid
    try:
        me = host or hostid.host_id()
    except hostid.HostUnknown as e:
        me = f"unknown ({e})"
    want = dispatch_host()
    if me == want:
        return ""
    return (f"⛔ this host is {me}; dispatch runs only on {want} (the queue is always on there; the main session only enqueues and watches status). Proper path: "
            "enqueue with `bin/gideon-dev backlog add --auto …` / existing item `backlog auto <id>`; "
            "set order with `backlog prioritize <id> --text P0`; watch progress with `bin/gideon-dev dispatch status`.")


def _parked_dir() -> Path:
    return state_dir() / "blocked"


def _shared():
    """DB mode -> shared park table (visible across hosts); file mode -> None. Tests can monkeypatch this function."""
    from . import dispatchpark as DP
    return DP.for_root(C.REPO_ROOT)


def skipped(it: B.Item, skip) -> bool:
    """next_item's per-round skip: a set = always skip; a dict (id -> reopen count when dispatched) = do not skip once it has been reopened again."""
    if it.id not in skip:
        return False
    return not isinstance(skip, dict) or reopen_gen(it) <= skip[it.id]


def reopen_gen(it: B.Item) -> int:
    """How many times the item was reopened (number of `reopen…` log entries) = the logical clock that voids park marks: never compare wall clocks."""
    return sum(1 for e in it.log if str(e.get("text", "")).startswith("reopen"))


def last_reopen(it: B.Item) -> datetime | None:
    times = [t for e in it.log if str(e.get("text", "")).startswith("reopen") and (t := _ts(str(e.get("at", "")))) is not None]
    return max(times) if times else None


def seen_reopened_now(it: B.Item) -> B.Item:
    """Copy of the item with one reopen appended to the log (self-heal "one more round" reopened it itself; the next park must count it as a known gen)."""
    import dataclasses
    return dataclasses.replace(it, log=[*it.log, {"at": R.now_utc().isoformat(timespec="seconds"), "text": "reopen: dispatch self-heal (known)"}])


def park(out: Outcome, seen: B.Item | None = None) -> None:
    """Mark blocked: the queue no longer picks this item automatically; `dispatch run <id>` re-dispatches and clears it. One copy in the local state dir (the dispatcher never writes the repo),
    plus one in the shared DB in DB mode (visible when other hosts take over). A failed shared write is reported loudly, but the local mark is kept.
    seen = the item as read when this dispatch started: its `gen` (known reopen count) is recorded; once the item's reopen count exceeds it, the mark is void for
    "can this item itself be selected again" (`self_parked`). Both copies keep only the later park (an out-of-order late old park never overwrites a newer one)."""
    # mark_id: unique per park -> the shared table's whole-row compare-and-delete signature never collides with a new park of the same content in the same second
    payload = {"at": R.now_utc().isoformat(timespec="seconds"), "mark_id": uuid.uuid4().hex, **out.__dict__}
    if seen is not None:
        payload["gen"] = reopen_gen(seen)
    with _park_lock() as d:
        f = d / f"{out.item}.json"
        try:
            old = _read_mark(json.loads(f.read_text(encoding="utf-8"))) if f.exists() else None
        except (ValueError, OSError, AttributeError):
            old = None
        if old is None or _newer_or_same(_read_mark(payload), old):   # same criterion as the shared table's put
            f.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        try:                                     # the shared write is inside the lock too: a same-host release_reopened cannot slip between the two steps
            if (sh := _shared()) is not None:
                if sh.put(out.item, payload) is True and f.exists() \
                        and json.loads(f.read_text(encoding="utf-8")) == payload:   # only count what this call really wrote to the shared table
                    # remember "the shared DB had this row": if the shared DB is later readable without it, it was deliberately deleted (unpark / release / verified),
                    # and this local copy is a leftover other hosts cannot delete, so `parked_marks` stops counting it
                    f.write_text(json.dumps({**payload, "shared_ok": True}, ensure_ascii=False), encoding="utf-8")
        except (BD.DbError, OSError) as e:       # the local mark is written; a failed shared copy must not make park itself crash
            print(f"⚠ park {out.item}: shared DB write failed ({e}); local mark only, other hosts cannot see it", file=sys.stderr)


def unpark(item_id: str) -> None:
    """Clear both. Cannot clear the shared DB -> raise (keeping the mark is the safe side; never let this host think it is cleared while other hosts still block)."""
    if (sh := _shared()) is not None:
        sh.delete(item_id)
    (_parked_dir() / f"{item_id}.json").unlink(missing_ok=True)


@contextmanager
def _park_lock():
    """Mutex for the local park dir (park writes vs release_reopened read-then-delete): -> directory path."""
    d = _parked_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield d
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


#: Only for **legacy marks without gen**: a reopen must be this many seconds later than the park to void it (absorbs clock skew between hosts)
LEGACY_SKEW_S = 10


def _ts(at: str):
    """ISO timestamp -> tz-aware datetime; empty / invalid / naive -> None (= time unknown)."""
    try:
        t = datetime.fromisoformat(at) if at else None
    except (ValueError, TypeError):
        return None
    return t if t is not None and t.tzinfo is not None else None


#: One park mark: (park time ISO string, gen or None = legacy mark)
Mark = tuple[str, "int | None"]
#: Source of each mark in parked_marks: shared DB / local (shared DB also read) / local (shared DB unreadable, cannot be treated as "leftover from another host")
SHARED, LOCAL, LOCAL_UNCONFIRMED = "shared", "local", "local?"


def mark_void(mark: Mark, it: B.Item) -> bool:
    """Is this mark voided by a later reopen of the item. With gen: reopen count > gen (pure counting, no clocks); legacy mark without gen:
    the last reopen must be at least `LEGACY_SKEW_S` seconds after the park (unclear / unknown time -> still counts)."""
    at, gen = mark
    if gen is not None:
        return reopen_gen(it) > gen
    p, lr = _ts(at), last_reopen(it)
    return p is not None and lr is not None and (lr - p).total_seconds() > LEGACY_SKEW_S


def _newer_or_same(new: Mark, old: Mark) -> bool:
    """Can the new mark overwrite the old one (same as the WHERE of the shared table's `put`): gen never goes backwards; same gen -> the new write wins (same voiding outcome, never compare wall clocks);
    only when neither has gen (legacy format, voided by time) compare times; old time unknown -> overwrite."""
    ng, og = (new[1] if new[1] is not None else -1), (old[1] if old[1] is not None else -1)
    if ng != og:
        return ng > og
    if ng >= 0:
        return True
    nt, ot = _ts(new[0]), _ts(old[0])
    return ot is None or (nt is not None and nt >= ot)


def _read_mark(raw: dict) -> Mark:
    gen = raw.get("gen")
    return str(raw.get("at", "")), (gen if isinstance(gen, int) and not isinstance(gen, bool) else None)


def release_reopened(item_id: str, reopened: B.Item, why: str = "backlog reopen") -> str:
    """Called after the reopen has landed and the source of truth still reads open (see `release_if_reopen_landed`): delete the marks voided by this reopen (`mark_void`;
    the shared table compare-and-deletes by the time read, so a park re-written after the read is not deleted; locally read-then-delete under the file lock), logging `reopen_unpark`.
    Empty return = cleared / nothing there; non-empty = warning (the reopen itself is in effect; never roll it back)."""
    try:
        was = False
        with _park_lock() as d:                         # hold the lock throughout: a same-host park's local + shared steps cannot be split
            if (sh := _shared()) is not None:           # shared first, then local (same order as unpark: shared not cleared -> keep local)
                sm = sh.marks().get(item_id)
                if sm is not None:
                    was = True
                    if sm[2] and mark_void((sm[0], sm[1]), reopened):
                        sh.delete_if_at(item_id, sm[2])          # compare-and-delete (whole-row signature): a park re-written after the read is not deleted
            f = d / f"{item_id}.json"
            if f.exists():
                was = True
                try:
                    m = _read_mark(json.loads(f.read_text(encoding="utf-8")))
                except (ValueError, AttributeError):
                    m = ("", None)
                if mark_void(m, reopened):
                    f.unlink(missing_ok=True)
        still = item_id in parked_ids()
    except (BD.DbError, OSError) as e:
        return (f"⚠ {item_id} was reopened, but the dispatch protection mark was not cleared ({str(e)[:160]}); "
                f"the queue still lets it through by reopen count; it may briefly still show in the blocked list of `dispatch status`")
    if was:
        try:
            log_event("reopen_unpark", item=item_id, reason=why, cleared=not still)
        except OSError:
            pass
    return (f"⚠ {item_id} was reopened, but some park marks remain (set after this reopen / legacy marks of unclear order, kept on the safe side); "
            f"to redo it, name it with `bin/gideon-dev dispatch run {item_id}` (unparks before dispatching)") if still else ""


def release_if_reopen_landed(bl: B.Backlog, it: B.Item, why: str) -> str:
    """Call after `bl.transition(id, "reopen")`: only when this reopen's op uid really landed in the DB (`op_landed`) and the source of truth reads back (`read_back`,
    without outbox) still open, call `release_reopened` (counting reopens from the read-back copy). Only in the local outbox / result unknown /
    read-back no longer open (e.g. the running session then wrote done) -> leave the marks and return a warning."""
    try:
        landed = bl.op_landed(getattr(bl, "last_uid", "")) if bl.db is not None else True
        rb = bl.read_back(it.id) if landed else None
    except (BD.DbError, OSError) as e:
        return f"⚠ the reopen of {it.id} is not confirmed in the DB yet ({str(e)[:120]}); dispatch protection mark untouched"
    if not landed:
        return f"⚠ the reopen of {it.id} is only in the local outbox; dispatch protection mark untouched; after it is submitted (`backlog sync`) the queue lets it through by reopen count"
    if rb is None or rb.status != "open":
        return f"⚠ {it.id} reads back as {getattr(rb, 'status', 'unreadable')}, not open; dispatch protection mark untouched"
    return release_reopened(it.id, rb, why)


def parked_marks() -> dict[str, list[tuple[str, "int | None", str]]]:
    """id -> [(at, gen, source)] (one each from the local state dir and the shared DB). Shared DB unreadable -> use local only and say so loudly (a single host should not stop because the DB is down);
    the local entry is then recorded as LOCAL_UNCONFIRMED."""
    local: dict[str, tuple[Mark, bool]] = {}
    d = _parked_dir()
    for p in (d.glob("*.json") if d.is_dir() else ()):
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            local[p.stem] = (_read_mark(raw), raw.get("shared_ok") is True)
        except (ValueError, OSError, AttributeError):
            local[p.stem] = (("", None), False)
    marks: dict[str, list] = {}
    src = LOCAL
    try:
        if (sh := _shared()) is not None:
            for i, m in sh.marks().items():
                marks.setdefault(i, []).append((m[0], m[1], SHARED))
        else:
            src = LOCAL_UNCONFIRMED            # file mode has no shared copy: local is everything
    except (BD.DbError, OSError) as e:
        src = LOCAL_UNCONFIRMED
        print(f"⚠ parked_ids: shared DB unreadable ({e}); judging by local marks only", file=sys.stderr)
    for i, (m, shared_ok) in local.items():
        if src == LOCAL and shared_ok and i not in marks:
            continue                           # the shared DB had it and is now readable without it = deliberately deleted; this local copy is a leftover
        marks.setdefault(i, []).append((m[0], m[1], src))
    return marks


def union_marks(*snaps: dict[str, list]) -> dict[str, list]:
    out: dict[str, list] = {}
    for s in snaps:
        for i, ms in s.items():
            out.setdefault(i, []).extend(ms)
    return out


def parked_ids() -> set[str]:
    """Local state dir ∪ shared DB (see `parked_marks`). Dependencies are always judged by this (any mark blocks; reopen does not void it)."""
    return set(parked_marks())


def self_parked(marks: dict[str, list[Mark]], trusted: dict[str, B.Item]) -> set[str]:
    """Marks that still count for "can this item itself be selected again": it is let through only when every mark is voided by a reopen (`mark_void`) -- a local old copy
    that other hosts cannot delete no longer blocks it. trusted only contains items whose read-back is trustworthy (`reopen_trusted`); others still count as parked."""
    return {i for i, ms in marks.items() if not (i in trusted and all(mark_void((m[0], m[1]), trusted[i]) for m in ms))}


def reopen_trusted(bl: B.Backlog, items: list[B.Item]) -> dict[str, B.Item]:
    """Items that can be used to judge "reopen later than park": in DB mode this read must come from the real DB (not a disconnected cache fallback), and the local outbox must have
    no pending op for the item (otherwise the reopen in the log may be only the optimistic view and not landed yet). File mode trusts everything."""
    if bl.db is None:
        return {i.id: i for i in items}
    if getattr(bl, "source", "") != "db":
        return {}
    try:                       # pending + failed submissions (sync may have just moved one from pending to failed after the view was read) are not trusted
        pend = {str(op.get("id")) for _, op in bl.outbox.pending()} if bl.outbox else set()
        for p in (bl.outbox.failed() if bl.outbox else ()):
            rec = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(rec.get("op"), dict):
                return {}                                        # cannot tell which item -> trust none
            pend.add(str(rec["op"].get("id")))
    except (OSError, ValueError, AttributeError):
        return {}
    return {i.id: i for i in items if i.id not in pend}


def running() -> bool:
    return R.lock_held(state_dir(), LOCK)


def status() -> dict:
    sd = state_dir()
    out: dict = {"running": R.lock_held(sd, LOCK)}
    if drained():
        out["drain"] = (sd / DRAIN).read_text(encoding="utf-8").strip()
    if (sd / "current.json").exists():
        out["current"] = json.loads((sd / "current.json").read_text(encoding="utf-8"))
        out["current"]["relay"] = R.status(out["current"]["session_id"]).get("session_state")
    if parked := sorted(parked_ids()):
        out["blocked"] = parked
    wts = worktree_dir("x").parent
    if wts.is_dir():
        out["worktrees"] = sorted(p.name for p in wts.iterdir() if p.is_dir())
    hist = sd / "history.jsonl"
    if hist.exists():
        out["recent"] = [json.loads(x) for x in hist.read_text(encoding="utf-8").splitlines()[-5:]]
    return out
