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

## Always-on dispatch machine (a laptop that sleeps cannot host the queue; now friday, `dispatchhost.py`)
- **Cross-host single flight**: besides the local flock, take an advisory lock in the NAS gideon DB (`dblock.py`; DB mode only); not acquired = another host is dispatching -> refused
  with the holder; DB unreachable -> refused (never fall back to a local-only lock). Before each item confirm the lock is still held (connection lost = lock released -> stop the queue).
- **Scheduled start**: both server (cron) and friday (launchd) install `dispatch-queue*` (config/services.toml) running `dispatch tick`; a non-dispatch machine skips with rc 0; drained / running / no auto items / low memory /
  all accounts cooling / cross-host lock taken -> log one line and exit; otherwise start `dispatch queue` in the background.
- **Managed accounts** (`MANAGED_AUTH_HOSTS`): sessions use the Claude setup-token from the NAS source of truth (`agents.claude.SessionAuth`, same source /
  cooldown / order as runner tier 3), fixed config dir `claude-home/dispatch`; on rate limit relay cools the current account, switches, or sleeps until the earliest thaw; if all are cooling the queue sleeps before dispatching.
- **Memory guard**: before each item, free memory < `dispatchhost.host_mem_need()` (server = `MIN_FREE_MB`; friday depends on how many dev-harness items are running) -> defer (logged to `dispatch/events.jsonl`; the queue ends there, not a failure; next tick retries).
- **Reload after pulling new code**: the queue process is long-lived, so after `src/gideon/` changes it still runs old code in memory.
  When autosync pulls commits that touch dispatch's dependencies (`deploy.dispatch_code_changed`) -> `request_reload()`:
  if the queue is busy it only does `set_drain(True, RELOAD_NOTE)` (never kills the running session); the queue exits after the current item; at the start of `tick()`
  `_release_reload_if_idle()` sees the drain carries this note and the queue has exited -> clears it and resumes (a fresh process, so new code).
  Queue not running -> nothing to do. A manual `dispatch drain` does not carry this note and is never touched by this logic.

## Engine (rule: `devengine.choose`; see docs/design/agy-dev.md, codex-dev.md)
- `--engine auto|agy|codex|claude` (CLI / tick default auto; env `GIDEON_DEV_ENGINE`): auto = agy -> codex -> claude (agy is the main one), ops items agy -> claude;
  each item records `engine_choice`, and `history.jsonl` carries `engine`. In auto, if a session hits quota and the wait is too long (relay `leg_switch_s`) -> the same item
  continues on the next engine (leg switch in `_dispatch`, result `LEG`); engines already exhausted are not picked again.
- agy: `agydev.AgySession` (`agy --agent … -p`, resume with `--conversation`) + pool agy slot (`AgySessionAuth`) + dev credential.
- codex: `codexdev.CodexSession` (own CODEX_HOME, managed accounts, `codex exec` / `exec resume`) + a one-time dev credential
  (`devcred.py`, which hooks use to recognize a dev session); relay watches it with the same rules (`Relay.codex`).

Why not `gideon.agents.runner`: runner means "use a model to do one thing and get a structured result"; this starts a **dev session**
that must load Claude Code's expert definitions and the rules write gate hooks (Codex engine: `.codex/hooks.json` + dev credential), so, like relay, it is listed in
`tests/test_agent_gate.py` ALLOW.
"""
from __future__ import annotations

import fcntl
import hashlib
import importlib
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
from . import backlogdedup as DD
from . import dblock as DL
from . import dispatchdb as DS
from . import dispatchhost as DH
from . import devengine as DE
from . import devmode as DM
from . import extrepo as EX
from . import knowledgereceipt as KR
from . import landcheck as LC
from . import pushgate as P
from . import quota as Q
from . import relay as R
from . import rebaserecovery as RR
from . import scratch as SC
from . import selfheal as SH

AGENT = B.DEV_EXPERT             # single source of truth in backlog.py (also the default of Item.expert)
OPS_KIND = B.OPS_KIND             # same; kind=ops items go to the item's domain expert (investigation / ops), not gideon-dev

DEV_TIER = "dev"                  # tier claude.dev: which model dispatch sessions use


def dev_session_tier() -> tuple[str, str]:
    """(`--model`, `--effort`) for dispatch sessions = tier table claude.dev (DB -> local snapshot; warns on stderr when the DB is unreadable;
    effort is xhigh, not max). Tier unreadable -> two empty strings = pass neither, with a warning; never refuse to dispatch because of it."""
    from ..agents.modeltiers import ModelTierError, resolve
    try:
        t = resolve("claude", DEV_TIER)
        return t.model, t.effort
    except ModelTierError as e:
        print(f"⚠ dispatch: {e}; this session runs without --model / --effort", file=sys.stderr)
        return "", ""


def dev_session_model() -> str:
    return dev_session_tier()[0]


def agy_session_tier() -> tuple[str, str]:
    """(`--model`, effort) for agy dev sessions = tier agy.dev (the model name carries the tier, effort empty);
    missing → agy.default; both missing → empty string (agy uses its own default model) with a warning."""
    from ..agents.modeltiers import ModelTierError, resolve
    for purpose in (DEV_TIER, "default"):
        try:
            t = resolve("agy", purpose)
            if t.model:
                return t.model, t.effort
        except ModelTierError as e:
            print(f"⚠ dispatch:{e}", file=sys.stderr)
    return "", ""


def codex_session_tier() -> tuple[str, str]:
    """(`-m`, effort) for Codex dev sessions = tier table codex.dev.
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
#: In auto, if the quota wait is longer than this, switch to the next engine (seconds; relay.leg_switch_s)
LEG_SWITCH_S = 20 * 60
#: _first_run return code: in auto there was no usable slot on the first round. ⛔ Not -1…-64 (return codes of a signal-killed child: -5 = SIGTRAP)
LEG_RC = -1005
#: _first_run_codex return code: hook trust read-back failed before really starting (codex not started; non-auto records "session did not start" for self-heal)
HOOKS_RC = -1006
#: result of a leg switch (not terminal: `_dispatch` starts another round with the next engine)
LEG = "leg_switch"
LEG_NOTE = """

## Relay (the previous leg {engine} stopped halfway on quota)
The previous session ({engine}) hit its quota midway: the worktree may already hold its changes / local commits. First check `git status`, `git log --oneline origin/main..HEAD`,
`bin/gideon-dev backlog show {id}` to see how far it got, then continue; ⛔ do not redo side effects already done (pushed commits, written backlog notes, sent notifications)."""
AGY_NOTE = """

## You are running inside agy (engine agy)
- Reading required files: `read_file` without StartLine / EndLine reads the whole file, or `bin/gideon-dev rules read --session "$ANTIGRAVITY_CONVERSATION_ID" <files…>` /
  `bin/gideon-dev context --session "$ANTIGRAVITY_CONVERSATION_ID" --files <files to change…>`.
- ⛔ No `run_command(IsDaemon=true)` / finishing with background tasks left (a headless session exits when it ends; the background-work gate blocks it).
- Close out as usual with the relay done / block given above (--session is the session id above, ⛔ not ANTIGRAVITY_CONVERSATION_ID)."""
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
    if EX.routes_external(it):            # external-repo expert: the item's expert is that repo's expert, code lives elsewhere, Gideon feature cards don't apply
        return it.expert
    return DM.agent_for_item(it, cards)


def knowledge_expert(it: B.Item) -> str:
    """Whose knowledge/ the knowledge receipt belongs in: written by a domain expert -> that expert; done by gideon-dev -> the item expert (as is).
    Used by both the prompt (`prompt`) and verification (`verify`'s NO_KNOWLEDGE), so there is one rule, not two."""
    agent = agent_for(it)
    return agent if agent != AGENT else it.expert


VERIFIED, UNVERIFIED, BLOCKED, REFUSED, DEFERRED = "verified", "unverified", "blocked", "refused", "deferred"
LOCK = "dispatch.lock"
DRAIN = "drain"                 # this file in the state dir = drain: the queue stops after the current item, tick does not start it
MIN_FREE_MB = 800               # minimum free memory before starting a session (server has 3.8G; one claude session + full pre-push needs a few hundred MB); friday etc. see dispatchhost.HOST_MEM
#: On these hosts sessions use managed accounts from the NAS source of truth (SessionAuth); other hosts use the account logged in under config_dir
MANAGED_AUTH_HOSTS = frozenset({"server", "friday"})   # friday: dispatch moved in, also uses managed accounts from the NAS source of truth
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
    NOT_DONE: "Once it is really done, first commit and push (`bin/gideon-dev landed HEAD` rc 0), then `bin/gideon-dev backlog done {id} --evidence '<pushed commit id>…'`",
    NO_EVIDENCE: ("The evidence needs a 「实测:」 (live test) section (result of running it where it really runs; if a live test is truly impossible write 「实测: n/a — <reason>」): "
                  "`bin/gideon-dev backlog reopen {id}` then `backlog done {id} --evidence '<pushed commit id>;实测:…'`"),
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
    NOT_DONE: "Once it is really done: `bin/gideon-dev backlog done {id} --evidence 'no code commit;…'`",
    NO_EVIDENCE: ("The evidence needs a 「实测:」 (live test) section (result of running it where it really runs; if a live test is truly impossible write 「实测: n/a — <reason>」): "
                  "`bin/gideon-dev backlog reopen {id}` then `backlog done {id} --evidence '…;实测:…'`"),
}


def _fix_hint(kind: str, ops: bool) -> str:
    return OPS_FIX_HINT.get(kind, "") if ops and kind in OPS_FIX_HINT else FIX_HINT[kind]


CONTINUE_PROMPT = (
    "[gideon-dev dispatch auto-resume] You are working on backlog item {id} (separate worktree; push with git push origin HEAD:main). "
    "The previous round stopped (rate limit / interruption / no closing marker written). "
    "First check progress (git status, `bin/gideon-dev backlog show {id}`), then finish; do not repeat side effects that already happened. "
    "When done: commit and push (`bin/gideon-dev landed HEAD` rc 0), then `bin/gideon-dev backlog done {id} --evidence '<pushed commit id>…'`, then run: {done_cmd}\n"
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
    "done 闸不放": ("Supply what the `backlog done` refusal asks for (live test section, knowledge receipt, review clearance, follow-up ids in progress.md, "
                   "commit ids / HEAD pushed to origin/main first, write 「no code commit」 if no code changed), then done"),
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
   {flow_step}
2. {domain_step}You write the code, tests and docs. When starting a sub-agent, pass `"run_in_background": false` explicitly in the Agent input and wait for it synchronously (background dispatch is blocked in headless mode). Any code that uses a model goes through gideon.agents.runner.
3. Close out per the definition of done in REVIEW_GUIDE: tests, docs, required on-device verification and deployment, progress.md, commit and push (pre-push green).
   **Size**: if you expect to touch >40 files, split first: `backlog add` several follow-up items, do only the first chunk here, and list the rest in the close-out.
   **dev-review at most 3 rounds**: issues still open after round 3 are not fixed in this item; record each with `backlog add` as a follow-up and list those ids in the done evidence.
   Dev-process gates (round counting / defer / done gate / push / pre-push) failing are not Alex's problem: follow the proper path in the refusal text (if still stuck, block and name the gate; dispatch re-dispatches automatically with the original text).
4. When done: first commit and push (`bin/gideon-dev landed HEAD` rc 0), then `bin/gideon-dev backlog done {id} --evidence '<test names / pushed commit ids>;实测:<result of running it where it really runs>;知识:knowledge/{expert}/<slug>.md'` (without a 「实测」 section verification fails; if a live test is truly impossible write 「实测: n/a — <reason>」;
   **always capture knowledge**: write / update one knowledge card for {expert} and point 「知识:」 at it; if there is truly nothing new write 「知识: 无新知识 — <reason>」; missing it fails verification; done checks that the commit ids in evidence and HEAD are all on origin/main and refuses otherwise, a pure check with no code change writes 「no code commit」), then run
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
    "When done: `bin/gideon-dev backlog done {id} --evidence 'no code commit;…'`, then run: {done_cmd}\n"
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
2. When done: `bin/gideon-dev backlog done {id} --evidence 'no code commit;<how you checked / which capabilities you called>;实测:<what you really ran and saw>;知识:knowledge/{expert}/<slug>.md'`
   (ops writes no code, so evidence needs 「no code commit」 for done to pass; without a 「实测」 section verification fails; if a live test is truly impossible write 「实测: n/a — <reason>」; **always capture knowledge**: write newly verified facts into a knowledge card for {expert} and point 「知识:」 at it;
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


# ---- dispatch state source of truth (docs/design/dispatch-state-db.md) ----
#: repo root → (Store, imported?, when checked); imported = DB forever (no re-check), a "not imported" verdict is re-checked after ACTIVE_TTL_S
_STATE: dict[str, tuple] = {}


def state_store(root: Path | None = None, *, fresh: bool = False) -> DS.Store | None:
    """Dispatch state moved into the DB (`dispatch_mode` has a row) → Store; file mode / not imported yet → None (read and write the old files).
    In DB mode, unreachable / no connection registered on this machine / DB refuses → `DS.StateDown` (callers stop dispatching and alert, ⛔ no fallback to local files).
    "Not imported" is cached for ACTIVE_TTL_S; write paths pass fresh=True to check live (right after an import ⛔ don't write into a file about to be obsolete)."""
    root = root or C.REPO_ROOT
    key = _state_key(root)
    hit = _STATE.get(key)
    if hit and (hit[1] or (not fresh and time.monotonic() - hit[2] < DS.ACTIVE_TTL_S)):
        return hit[0] if hit[1] else None
    try:
        st = DS.for_root(root)
    except DS.StateDown:
        raise
    except BD.DbError as e:
        raise DS.StateDown(str(e)) from e
    if st is None:
        return None
    try:
        active = st.active()
    except DS.StateDown:
        raise
    except BD.DbError as e:                 # permissions / broken function: also no real state → stop dispatching, ⛔ don't treat as not in the DB
        raise DS.StateDown(f"dispatch-state DB refused: {str(e)[:200]}") from e
    _STATE[key] = (st, active, time.monotonic())
    return st if active else None


def _state_key(root: Path) -> str:
    """Cache key: repo root + store-mode env + state dir (tests / temp dirs differing in any of these never mix)."""
    return f"{root}|{os.environ.get(BD.STORE_ENV, '')}|{os.environ.get('GIDEON_STATE_DIR', '')}"


class OrderConflict(RuntimeError):
    """The queue was changed elsewhere (another machine) after this read-modify-write's read: nothing written, re-read and retry."""


def order_ids() -> list[str]:
    """Human-set dispatch order (replaces the main session's q_runner.sh / queue.txt): the DB (once imported) or order.txt (one item id per line, # starts a comment).
    File unreadable = empty; DB unreachable → DS.StateDown. What is read inside `order_lock()` is remembered, `set_order` compares against it."""
    held = bool(getattr(_ORDER_HELD, "n", 0))
    st = state_store(fresh=held)                  # reading inside the lock (read-modify-write) checks the mode live: ⛔ don't read the obsolete file off a cached "not imported"
    if st is not None:
        ids = st.order()
        if held:
            _ORDER_HELD.seen = list(ids)
        return ids
    try:
        return DS.parse_order(order_file().read_text(encoding="utf-8"))
    except OSError:
        return []


_ORDER_HELD = threading.local()      # how many times this thread already holds order.lock (re-entrant within a thread, no self-deadlock); seen = the DB queue read inside the lock


@contextmanager
def order_lock():
    """Mutex for read-modify-write of the queue. Every queue writer shares this one lock: `set_order` (dispatch order CLI)
    takes it itself, `coord.ops.queue_add` wraps its whole read-modify-write; re-entrant within a thread. File mode = flock on order.lock; DB mode adds compare-and-write
    (what was read in the lock != what the DB holds at write time → `OrderConflict`, another machine's read-modify-write is never silently overwritten)."""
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
        _ORDER_HELD.seen = None
        try:
            yield
        finally:
            _ORDER_HELD.n = 0
            _ORDER_HELD.seen = None
            fcntl.flock(fh, fcntl.LOCK_UN)


def set_order(ids: list[str]) -> None:
    """Write the whole queue: take order_lock. DB: one transaction replaces the table (read in the lock first → compare against it); file: temp file + atomic rename."""
    outer = bool(getattr(_ORDER_HELD, "n", 0))   # caller holds the lock itself = read-modify-write (order_ids first, then write)
    with order_lock():
        st = state_store(fresh=True)
        if st is not None:
            base = getattr(_ORDER_HELD, "seen", None)
            if outer and base is None:              # the read inside the lock read the file (not in the DB yet then): ⛔ don't overwrite the DB table with it
                raise OrderConflict("dispatch state just switched to the DB, this read came from the old file; nothing written, re-read and retry")
            if not st.set_order(list(ids), base):
                raise OrderConflict("the dispatch queue changed elsewhere after this read, nothing written; re-read and retry")
            _ORDER_HELD.seen = list(dict.fromkeys(ids))
            return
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


UNSENT_LINE_MAX = 110          # max chars per item line in the digest (push body capped at 900, ⛔ no half sentences)
UNSENT_LINES_MAX = 6           # max items listed in the digest, the rest only counted


def _latest_block_text(it: B.Item) -> str:
    for e in reversed(it.log or []):
        if str(e.get("text", "")).startswith("block:"):
            return str(e["text"])
    return ""


def unsent_stale(row: dict, backlog) -> str:
    """Before resending, check that this "needs Alex" still holds → why it doesn't (empty = send). Item no longer blocked / doing (done / dropped / reopened),
    or the blocker is waiting on another item / repo (not Alex's business) → don't push; item unreadable → send (better over-report, ⛔ not treated as nothing to report)."""
    try:
        it = backlog.read_back(row["item"])
    except (B.BacklogError, BD.DbError, OSError, KeyError):
        return ""
    if it is None:
        return "item not in the DB"
    if it.status not in ("blocked", "doing"):          # doing = parked item whose verification failed before the session could block it, still stuck
        return f"item is now {it.status}, no longer stuck"
    if dep := SH.waiting_on(_latest_block_text(it)):
        return f"waiting on a prerequisite ({dep}), not something Alex has to do"
    return ""


# Chinese by design: push text the owner reads; "要你做什么:" matches the selfheal push body.
def _unsent_line(row: dict, title: str) -> str:
    ask = next((ln.split(":", 1)[1].strip() for ln in str(row.get("body", "")).split("\n") if ln.startswith("要你做什么:")), "")
    one = f"{row['item']}「{title[:28]}」" + (f":{ask}" if ask else "")
    return one if len(one) <= UNSENT_LINE_MAX else one[:UNSENT_LINE_MAX - 1] + "…"


def unsent_digest(rows: list[dict], titles: dict[str, str]) -> tuple[str, str]:
    """Several undelivered reminders → one digest (⛔ no one-by-one flood): total first, one line per item (id + title + what to do), the rest only counted."""
    head = f"Gideon 派活:有 {len(rows)} 单卡着要你看(之前的提醒没送出,现在一并补上)"
    lines = [_unsent_line(r, titles.get(r["item"], "")) for r in rows[:UNSENT_LINES_MAX]]
    if len(rows) > UNSENT_LINES_MAX:
        lines.append(f"…另有 {len(rows) - UNSENT_LINES_MAX} 单,看 `bin/gideon-dev dispatch status`")
    return head, "\n".join(f"• {ln}" for ln in lines)


def flush_unsent(ledger: SH.Ledger, backlog=None) -> int:
    """Resend "needs Alex" notices that failed to push on the previous tick (marked reported only on success); -> number of items resent.
    Tidy first (backlog of rejected pushes from friday): keep only the newest per item; drop items no longer stuck / waiting on a prerequisite;
    ≥2 remaining are merged into one digest (⛔ no one-by-one flood), 1 is sent as is. If the push fails, the tidied rows stay for the next tick."""
    with ledger.lock("unsent") as got:
        if not got:
            return 0
        if backlog is None:
            backlog = B.Backlog()
        latest: dict[str, dict] = {}
        for r in ledger.unsent_all():
            latest[r["item"]] = r
        keep, titles = [], {}
        for r in latest.values():
            if why := unsent_stale(r, backlog):
                log_event("unsent_dropped", item=r["item"], why=why)
                continue
            keep.append(r)
            try:
                titles[r["item"]] = backlog.get(r["item"]).title
            except (B.BacklogError, BD.DbError, OSError, KeyError):
                titles[r["item"]] = ""
        if not keep:
            ledger.unsent_set([])
            return 0
        head, body = (keep[0]["head"], keep[0]["body"]) if len(keep) == 1 else unsent_digest(keep, titles)
        if err := R.push_passive(head, body, category="dispatch"):
            log_event("unsent_flush_failed", items=[r["item"] for r in keep], error=str(err)[:160])
            ledger.unsent_set(keep)                      # keep the tidied rows (dropped ones no longer occupy a slot), resend next tick
            return 0
        for r in keep:
            if r.get("fid"):
                ledger.mark_reported(r["fid"])
        ledger.unsent_set([])
        return len(keep)


def state_dir() -> Path:
    return R.state_root().parent / "dispatch"


def legacy_worktrees() -> Path:
    return R.state_root().parent / "worktrees"


def worktree_dir(item_id: str) -> Path:
    """Outside the repo: Claude Code finds project config by the start directory, and a worktree outside the repo still loads this repo's .claude/ (it is checked out).
    Machines with an external-disk root registered (friday): new items go to `<root>/worktrees/<id>`; an old worktree still on the main disk
    (don't interrupt a running dispatch) keeps its old location until removed at close-out."""
    legacy = legacy_worktrees() / item_id
    new = _scratch_worktrees()
    if new is None or legacy.exists():
        return legacy
    return new / item_id


def _scratch_worktrees() -> Path | None:
    """Worktree dir on the external disk; machine registry unreadable = "none" (don't crash read-only / cleanup paths, dispatch is refused by `_scratch_problem`)."""
    try:
        return SC.worktrees_dir()
    except SC.ScratchConfigError:
        return None


def worktree_bases() -> list[Path]:
    """Directories that may hold worktrees now (old location + external disk); diskclean / status check each."""
    new = _scratch_worktrees()
    return [legacy_worktrees()] + ([new] if new is not None else [])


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
    #: external-disk gate: () → why unusable, empty = go; None = the real gate (`scratch.gate`: probe + one alert); test injection
    scratch_gate: Callable[[], str] | None = None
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
    #: which CLI starts sessions (rule: devengine.choose): auto / agy / codex / claude. Python default claude
    #: (old behaviour);
    #: CLI / tick go through make_dispatcher, default auto (overridable via env GIDEON_DEV_ENGINE)
    engine: str = DE.CLAUDE
    codex_bin: str = "codex"
    agy_bin: str = "agy"
    codex_tier: Callable[[], tuple[str, str]] = lambda: codex_session_tier()  # test injection
    agy_tier: Callable[[], tuple[str, str]] = lambda: agy_session_tier()      # test injection
    #: (task name) → agy account object (same interface as SessionAuth); None = agydev.AgySessionAuth (pool agy slot)
    agy_auth_factory: Callable[[str], object] | None = None
    #: (CODEX_HOME) -> account object (same interface as SessionAuth); None = codexdev.CodexSessionAuth (NAS source of truth)
    codex_auth_factory: Callable[[Path], object] | None = None
    #: domain dev gate backstop: object with snapshot(where) / problem(where, expert, snap); None = landcheck.Checker() (real git)
    land_check: object | None = None
    #: external repos (`extrepo.py`): repo id → main clone path (test injection; default expands ~ in the checkout from config/extrepos.toml)
    ext_roots: dict = field(default_factory=dict)
    #: environment setup of a new external-repo worktree (`devtools/setup-dev`): (worktree) → problem text, empty = fine; None = extrepo.setup_problem for real (test injection)
    ext_setup: Callable[[Path], str] | None = None
    _ext_wts: set = field(default_factory=set, init=False, repr=False)   # worktree paths of external-repo items (file-mode backlog reads don't come from them)
    _lands: dict = field(default_factory=dict, init=False, repr=False)   # item id -> (domain expert, snapshot at start); only domain dev sessions have one
    _last_kinds: tuple = field(default=(), init=False, repr=False)   # problem kinds of the latest verification (for classification)
    _stalled_rebase: RR.Conflict | None = field(default=None, init=False, repr=False)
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
    _xl: object | None = field(default=None, init=False, repr=False)      # cross-host lock held by run() (lets a claim take over a leftover current item)
    _halt: str = field(default="", init=False, repr=False)                # non-empty = queue must not take the next item (state DB unreachable / claim refused)
    _stopped: bool = field(default=False, init=False, repr=False)         # queue stopped this round on consecutive failures (for the summary title)
    _claim_skip: set = field(default_factory=set, init=False, repr=False)  # items whose status had changed at claim time (dropped etc.): not a failure
    _fresh: str = field(default="", init=False, repr=False)               # item the queue just picked, not yet claimed (only it is blocked by drain)

    @property
    def backlog(self) -> B.Backlog:
        return B.Backlog(self.root)

    def backlog_at(self, where: Path | None) -> B.Backlog:
        """The backlog lives in the DB -> every worktree reads the same source of truth; only file mode reads the copy in the worktree."""
        bl = self.backlog
        return bl if where is None or bl.db is not None or str(where) in self._ext_wts else B.Backlog(where)

    # ---- external repos ----
    def _ext(self, it_or_id) -> EX.ExtRepo | None:
        """Which external repo this item goes to (None = Gideon's own item). Given an id, reads the item; unreadable → None."""
        it = it_or_id if not isinstance(it_or_id, str) else self._peek(it_or_id)
        return EX.for_item(it) if it is not None else None

    def _ext_root(self, spec: EX.ExtRepo) -> Path:
        return Path(self.ext_roots[spec.id]) if spec.id in self.ext_roots else EX.checkout_path(spec)

    def _git_root(self, item_id: str) -> Path:
        """Which repo this item's worktree is cut from: external-repo item = that repo's main clone, else the Gideon repo root."""
        spec = self._ext(item_id)
        return self._ext_root(spec) if spec is not None else self.root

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
            if DE.claude_gone() and EX.for_item(it) is not None:
                continue                               # external-repo items only run on Claude: with Claude gone don't let them block the queue head for items other engines can do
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
    def fetch_problem(self, root: Path | None = None) -> str:
        rc, out = self.git(root or self.root, "fetch", "-q", "origin")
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
        root = self._git_root(item_id)      # external-repo item: cut from that repo's main clone (worktree still under <external root>/worktrees/<id>)
        if SC.safe_to_prune():       # with the external disk unmounted, prune would delete the registrations of worktrees on it as leftovers
            self.git(root, "worktree", "prune")
        if wt.exists():
            rc, out = self.git(wt, "rev-parse", "--abbrev-ref", "HEAD")
            if rc == 0 and out.strip() == br:
                if bad := self._wt_repo_problem(wt, root):
                    return wt, bad, False   # item reassigned to another repo (incl. back to Gideon): the old worktree can't be reused
                return wt, "", False      # left over from a failed verification: reuse it; the session checks git status itself
            if RR.branch(wt) == f"refs/heads/{br}":
                if bad := self._wt_repo_problem(wt, root):
                    return wt, bad, False
                return wt, "", False      # detached only for a rebase, still this item's worktree
            return wt, f"{wt} exists but is not a worktree of branch {br}; inspect it manually before deleting", False
        rc, _ = self.git(root, "rev-parse", "--verify", "-q", f"refs/heads/{br}")
        if rc == 0:
            rc, _ = self.git(root, "merge-base", "--is-ancestor", br, "origin/main")
            if rc != 0:
                return wt, f"branch {br} has commits not merged into origin/main (worktree is gone); never overwritten; inspect, then delete the branch manually", False
        if not SC.safe_to_prune():       # external disk not mounted: ⛔ don't create a same-named empty dir under /Volumes and build on the main disk
            return wt, "external disk not mounted (or registry unreadable), not creating a worktree; ⛔ no fallback to the main disk", False
        wt.parent.mkdir(parents=True, exist_ok=True)
        rc, out = self.git(root, "worktree", "add", "-q", "-B", br, str(wt), "origin/main")
        if rc != 0:
            return wt, f"git worktree add failed: {out[:200]}", False
        return wt, "", True

    @staticmethod
    def _wt_owner_root(wt: Path) -> Path | None:
        """Main repo root the worktree's own `.git` file (`gitdir: <main>/.git/worktrees/<name>`) points to; not a worktree / unreadable → None. Filesystem only, no git."""
        try:
            f = Path(wt) / ".git"
            if not f.is_file():
                return None
            line = f.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return None
            common = Path(line[len("gitdir:"):].strip()).parent.parent       # <main>/.git
            return common.parent if common.name == ".git" else None
        except OSError:
            return None

    def _wt_repo_problem(self, wt: Path, root: Path) -> str:
        """Was the worktree cut from the repo `root` (per the main repo its `.git` file names); mismatch → reason (the old worktree can't be used after an item was reassigned).
        Undecidable (no `.git` file / root not a regular repo) → don't block."""
        owner = self._wt_owner_root(wt)
        if owner is None or not (Path(root) / ".git").is_dir():
            return ""
        if owner.resolve() != Path(root).resolve():
            return f"{wt} is a worktree of repo {owner}, not of {root} (item reassigned?); inspect it manually before deleting"
        return ""

    def cleanup(self, item_id: str) -> str:
        """After verification passes: remove the worktree and branch (already on origin/main), fast-forward the main worktree if it is on main. Returns notes."""
        wt, br = worktree_dir(item_id), branch_of(item_id)
        notes = []
        root = self._wt_owner_root(wt) or self._git_root(item_id)      # go by the main repo the worktree itself names (expert is unreliable after reassignment)
        rc, out = self.git(root, "worktree", "remove", str(wt))
        if rc != 0:
            notes.append(f"worktree not removed: {out[:120]}")
        else:
            rc, out = self.git(root, "branch", "-D", br)
            if rc != 0:
                notes.append(f"branch {br} not deleted: {out[:120]}")
        if Path(root).resolve() != Path(self.root).resolve():      # an external repo's main clone may be the code a service is running (local_llm): ⛔ don't fast-forward it, the service's own timer pulls
            self._ext_wts.discard(str(wt))
            return ";".join(notes)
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
        ext = EX.for_item(it) is not None      # external-repo item: knowledge receipt checks that repo's files; Gideon's service-version / dev-review gates don't apply
        if it.status != "done":
            problems.append(Problem(NOT_DONE, f"排期状态是 {it.status},不是 done"))
        elif bad := B.live_test_problem(it.evidence):
            problems.append(Problem(NO_EVIDENCE, f"排期 done 了但实测不合格:{bad}"))
        elif bad := (EX.receipt_problem(it.evidence, where or self.root) if ext
                     else KR.receipt_problem(it.evidence, knowledge_expert(it), where or self.root)):
            problems.append(Problem(NO_KNOWLEDGE, f"排期 done 了但{bad}"))
        if not ops and not ext and not problems:
            if bad := (self.service_gate or service_version_problem)(self.root, sleep=self.sleep):
                problems.append(Problem(NO_DEPLOY, bad))
        if not ops and not ext and not problems:
            from . import review as RV
            if bad := RV.gate_problem(where or self.root):
                problems.append(Problem(NO_REVIEW, bad))
        problems += tree
        if problems:
            return Verdict(UNVERIFIED, ";".join(p.line() for p in problems), problems)
        suffix = "" if ops or ext else self._review_debt_suffix(where)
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
        log = "\n".join(f"- {e['at']} {e['text']}" for e in DD.prompt_log(it)) or "- (none)"
        kw = dict(id=it.id, priority=it.priority, kind=it.kind, expert=it.expert, title=it.title,
                 acceptance=bullets, notes=it.notes or "(none)", log=log,
                 done_cmd=rl.gideon_dev_cmd("done"), block_cmd=rl.gideon_dev_cmd("block"))
        if it.kind == OPS_KIND:
            return OPS_PROMPT.format(root=self.root, **kw)
        if (spec := EX.for_item(it)) is not None:
            return EX.prompt(spec, worktree=wt or self._ext_root(spec), branch=branch_of(it.id), gideon_root=self.root, it=it,
                             done_cmd=kw["done_cmd"], block_cmd=kw["block_cmd"])
        agent = agent_for(it)
        kw["expert"] = knowledge_expert(it)   # written by the domain expert itself: knowledge card / domain step follow it (item expert may be the default gideon-dev)
        step = DOMAIN_STEP["dev" if agent == AGENT else "domain"].format(expert=kw["expert"])
        from . import flowcheck as FC        # graph check at start + shared-component index, same as langgraph-start.md
        return PROMPT.format(worktree=wt or self.root, branch=branch_of(it.id), root=self.root, agent=agent,
                             domain_step=step, flow_step=FC.start_step(), **kw)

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
        if problem := EX.unresolved_problem(it):      # external-repo expert but registry missing / unreadable: ⛔ don't fall back to dispatching as a Gideon item
            return Outcome(it.id, REFUSED, problem, agent=agent)
        spec = EX.for_item(it)
        if spec is not None and (problem := EX.approval_problem(it, spec)):
            return Outcome(it.id, REFUSED, problem, agent=agent)
        problem = self._ext_precheck(spec) if spec is not None else ""
        if not problem:
            problem = self.fetch_problem(self._ext_root(spec) if spec is not None else None)
        if not problem and spec is not None:       # check dev-harness in-flight work after fetch (a stale local origin/main would read merged work as unpushed)
            problem = EX.inflight_problem(spec, self._ext_root(spec), self.git)
        wt, fresh = None, False
        if not problem:
            wt, problem, fresh = self.prepare_worktree(it.id)
        if not problem and spec is not None:
            problem = self._ext_ready(spec, wt, fresh)
            if problem and fresh:         # delete only a freshly created, untouched one; a reused one stays
                self.git(self._ext_root(spec), "worktree", "remove", "--force", str(wt))
                self.git(self._ext_root(spec), "branch", "-D", branch_of(it.id))
        if problem:
            return Outcome(it.id, REFUSED, problem, agent=agent)
        if spec is not None:
            self._ext_wts.add(str(wt))
        try:                              # the session sees the item copy in the worktree (= origin/main), not the main worktree's
            it = self.backlog_at(wt).get(it.id)
            why = "" if it.status in ("open", "doing") else f"on origin/main this item is already {it.status} (main worktree behind?)"
        except B.BacklogError:
            why = "this item has not been pushed to origin/main yet (only in the main worktree): commit and push the item first"
        if why:
            if fresh:                     # delete only a freshly created, untouched worktree; a reused one stays
                root = self._git_root(it.id)
                self.git(root, "worktree", "remove", str(wt))
                self.git(root, "branch", "-D", branch_of(it.id))
            return Outcome(it.id, REFUSED, why, agent=agent)
        # Named re-dispatch = a human has looked at it, and the queue never picks parked items -- but unpark only once we have really
        # decided to dispatch (status / dependencies / worktree / fetch / really pushed to origin/main all passed). Unparking on entry
        # would clear the protection mark of a dependency that is status=done but not really pushed and then refuse on status;
        # so unpark sits right before the two real `_dispatch` calls, and no REFUSED path above ever touches the mark.
        unpark(it.id)
        return self._dispatch(it, agent, wt=wt, ops=False)

    def _ext_precheck(self, spec: EX.ExtRepo) -> str:
        """Before dispatching to an external repo (before fetch): main clone present on this machine and a git repo. Problem text, empty = go. The transitional dev-harness in-flight check comes after fetch."""
        root = self._ext_root(spec)
        if not (root / ".git").exists():
            return f"main clone {root} of repo {spec.id} is not on this machine (it lives on {spec.host}; the dispatcher must run there)"
        if (got := EX.remote_slug(root)) != spec.remote:       # clone's origin changed / registry wrong: fetch, setup and session would all hit the wrong repo
            return f"origin of main clone {root} of repo {spec.id} is {got or 'unreadable'}, registered {spec.remote}: not dispatching"
        return ""

    def _ext_ready(self, spec: EX.ExtRepo, wt: Path, fresh: bool) -> str:
        """After creating an external-repo worktree: repo contract (AGENTS.md / REVIEW_GUIDE.md / repo marker) complete; also run the repo's own `devtools/setup-dev`."""
        if bad := EX.contract_problem(spec, wt):
            return bad
        if bad := (self.ext_setup or EX.setup_problem)(wt):      # idempotent: a reused old worktree (setup never ran last time) needs it too
            return f"worktree environment of repo {spec.id} not ready: {bad}"
        if bad := EX.hooks_problem(wt, self.git):         # push gate not wired = an unattended session could push ungated (checked for new and reused)
            return f"push gate of repo {spec.id} worktree not in place: {bad}"
        return ""

    def _session(self, it: B.Item, agent: str, *, wt: Path | None, ops: bool, extra: str = "",
                 skip: frozenset = frozenset()) -> Outcome:
        """Start a session, watch it to the end, verify (one round); ops=True (no worktree) and code items (with worktree) share this path;
        they differ only in cwd, prompt template, and whether verification checks the git tree (`verify(ops=...)`)."""
        self._last_kinds = ()
        self._stalled_rebase = None
        cwd = wt if wt is not None else self.root
        cprompt = (OPS_CONTINUE_PROMPT if ops else CONTINUE_PROMPT).replace("{id}", it.id)
        if ops:
            cprompt = cprompt.replace("{expert}", agent)
        sid = self.new_session_id()
        avoid = self._avoid.pop(it.id, "")
        spec = None if ops else EX.for_item(it)
        if spec is not None:        # external-repo session: bin/gideon-dev in the prompt becomes the Gideon repo's absolute path (not in the worktree); public repos don't push by default
            cprompt = EX.adapt_prompt(cprompt, spec, self.root)
        # external repos only run on Claude: their hooks are wired in .claude/settings.json, codex / agy would start without that gate
        choice = (DE.Choice(DE.CLAUDE, "external-repo sessions only run on Claude (repo hooks are wired for Claude only)", {}) if spec is not None
                  else self.pick_engine(ops, skip, avoid=avoid))
        tried = frozenset(skip)
        tiers: dict[str, tuple[str, str]] = {}    # engine → (model, effort): read once per item, checks and session start use the same copy
        no_model = ""
        if spec is not None and (why := self._model_problem(choice.engine, tiers)):    # external repos only run on Claude, nothing to switch to
            return Outcome(it.id, DEFERRED, why, sid, agent=agent, engine=choice.engine)
        # codex must also trust this repo's hooks in this session's CODEX_HOME and read them back; failing = no gate, switch to the next engine for that reason (written into why)
        while bad := ((missing := self._model_problem(choice.engine, tiers))
                      or self._engine_worktree_problem(choice.engine, cwd)
                      or (self._codex_hook_problem(cwd, sid) if choice.engine == DE.CODEX else "")):
            # this engine can't start in this worktree: auto moves to the next in order (⛔ not straight to claude: needs_claude decided not to wait for a Claude account
            # because codex was usable, falling back to Claude here would fail dispatchable items when Claude has no account); alternatives exhausted and Claude gone / skipped → BLOCKED
            tried = tried | {choice.engine}
            no_model = no_model or missing
            nxt = self.pick_engine(ops, tried, avoid=avoid) if self.engine == DE.AUTO else None
            if nxt is None or nxt.engine in tried:
                gone = DE.claude_gone()                      # ask once (the pool may change between two calls and condition and reason would disagree)
                dropped = self.engine == DE.AUTO and DE.CLAUDE not in DE.order_for(ops=ops, now=self._now())   # removed by the online order
                if DE.CLAUDE in tried or gone or dropped:
                    reason = "Claude is retired" if gone else "Claude was removed from the order" if dropped else "Claude already skipped for this item"
                    why = f"{choice.why}; but {bad}, and {reason}"
                    if no_model:                      # unreadable model is temporary: defer, ⛔ don't record as blocked
                        return Outcome(it.id, DEFERRED, f"{why}; {no_model}", sid, agent=agent, engine=choice.engine)
                    log_event("engine_choice", item=it.id, session=sid, engine=choice.engine, why=why, **choice.facts)
                    out = Outcome(it.id, BLOCKED, why, sid, agent=agent, engine=choice.engine)
                    self._record("history", out.__dict__)
                    return out
                nxt = DE.Choice(DE.CLAUDE, "", choice.facts)
            choice = DE.Choice(nxt.engine, f"{choice.why}; but {bad}, using {nxt.engine} instead", {**choice.facts, **nxt.facts})
        log_event("engine_choice", item=it.id, session=sid, engine=choice.engine, why=choice.why, **choice.facts)
        # claim: current item + backlog open → doing in one transaction; not claimed = no session (no resources to clean up)
        if why := self._claim(it, sid, {"agent": agent, "ops": ops, "engine": choice.engine,
                                        **({} if ops else {"worktree": str(wt)}), "started": R.now_utc().isoformat()}):
            return Outcome(it.id, DEFERRED, why, sid, agent=agent, engine=choice.engine)
        hist: dict | None = None
        try:                                       # any step raising after the claim (account / relay / snapshot / wrap-up) must release the current item
            out = self._claimed_session(it, agent, sid, choice, cwd=cwd, wt=wt, ops=ops, extra=extra, skip=skip,
                                        cprompt=cprompt, tier=tiers[choice.engine])
            hist = out.__dict__
            return out
        finally:
            self._release(it.id, sid, hist)        # clear current item + write history (same transaction in the DB); no history on a crash

    def _model_problem(self, engine: str, tiers: dict[str, tuple[str, str]]) -> str:
        """This engine's dev session has no readable model (NAS unreadable and no local snapshot) → reason; ⛔ starting would let the CLI use its own default model / effort (bypassing the tier table and the high cap).
        The (model, effort) read goes into `tiers`; session start uses only that copy."""
        if engine not in tiers:
            tiers[engine] = {DE.CODEX: self.codex_tier, DE.AGY: self.agy_tier}.get(engine, self.dev_tier)()
        return "" if tiers[engine][0] else f"cannot read the model for {engine} dev sessions (NAS unreadable and no local snapshot), retry later"

    def _claimed_session(self, it: B.Item, agent: str, sid: str, choice, *, cwd: Path, wt: Path | None, ops: bool,
                         extra: str, skip: frozenset, cprompt: str, tier: tuple[str, str]) -> Outcome:
        """The part of `_session` after the claim: assign account / start relay / watch / verify → Outcome (caller releases the current item)."""
        env = {R.DISPATCH_ENV: sid, **({} if ops else {DM.DEV_ENV: sid})}
        kw: dict = {"auth": self.auth} if self.auth is not None else {}
        token, codex = "", None
        if choice.engine == DE.CODEX:      # Codex dev session: own CODEX_HOME + managed account + one-time dev credential
            from . import codexdev as CXD
            model, effort = tier
            homes = state_dir() / "codex-home"
            CXD.sweep_auth(homes, lambda s: R.lock_held(R.session_dir(s)))   # auth.json left behind when other sessions were stopped / killed -9
            home = homes / sid
            cauth = (self.codex_auth_factory or CXD.CodexSessionAuth)(home)
            # CODEX_HOME's config.toml (with hook trust) was written and read back by `_codex_hook_problem` during engine choice, not rewritten here
            codex = CXD.CodexSession(home=home, worktree=cwd, model=model, effort=effort, codex_bin=self.codex_bin,
                                     sdir=R.session_dir(sid), auth=cauth)
            kw = {"auth": cauth, "codex": codex}
        elif choice.engine == DE.AGY:      # agy dev session: pool agy slot + --agent identity + one-time dev credential
            from . import agydev as AD
            model, effort = tier
            aauth = (self.agy_auth_factory or (lambda task: AD.AgySessionAuth(task=task)))(it.id)
            codex = AD.AgySession(worktree=cwd, agent=agent, model=model, effort=effort, agy_bin=self.agy_bin,
                                  sdir=R.session_dir(sid), auth=aauth, fallback_model=self.agy_fallback())
            model, effort = codex.model, codex.effort
            kw = {"auth": aauth, "codex": codex}
        else:
            model, effort = tier
            if hasattr(self.auth, "bind_session"):
                self.auth.bind_session(sid, task_id=it.id)
            elif hasattr(self.auth, "task_id"):
                self.auth.task_id = it.id
        spec = None if ops else EX.for_item(it)
        if spec is not None:
            exp = C.registry().expert(agent)       # an external repo has no Gideon .claude/agents: the expert definition is injected via claude --agents
            if exp is None:
                return Outcome(it.id, UNVERIFIED, f"external-repo expert {agent} is not registered in experts.toml", sid, agent=agent, engine=choice.engine)
            kw["agents_json"] = EX.agents_json(spec, exp)
        rl = self.relay_factory(session_id=sid, cwd=cwd, config_dir=self.config_dir, agent=agent, prompt=cprompt,
                                model=model, effort=effort, nudge_idle_min=self.nudge_idle_min, max_rounds=self.max_rounds,
                                claude_bin=self.claude_bin, notify=False, extra_env=env, **kw)
        if codex is not None and not ops:  # lifetime uses the longer per-round cap of first run / resume
            from . import devcred as DC
            ttl = max(self.run_timeout_sec, int(getattr(rl, "run_timeout_sec", 0) or 0)) + CRED_SLACK_S
            token = DC.issue(item=it.id, expert=agent, worktree=cwd, engine=choice.engine, session=sid, ttl_s=ttl)
            rl.extra_env[DC.CRED_ENV] = token
            rl.before_run = lambda: DC.refresh(token, ttl)
        # auto: if the quota wait is too long, switch to the next engine (one after this in the current order, not skipped / retired, hooks OK in this worktree);
        # ⛔ no leg switch for ops items: write capabilities may already have run, a new session lacks last round's request_id / read-back and would repeat side effects → sleep on the same engine
        if self.engine == DE.AUTO and not ops and spec is None and self._has_switchable_next(choice.engine, cwd, skip):
            rl.leg_switch_s = LEG_SWITCH_S
        R.log_event(rl.sdir, "engine_choice", engine=choice.engine, why=choice.why, **choice.facts)
        if not ops and spec is None and agent != AGENT and self._lands.get(it.id, ("",))[0] != agent:
            # Domain dev session: record origin/main before the session starts (verification judges ownership of what lands after it). If this item
            # failed verification in an earlier round in this process (finish-time fetch failed, session record missing...) -> keep that snapshot, so changes pushed
            # last round do not fall before the new base; cleared only on verified / handed to the main session
            self._lands[it.id] = (agent, (self.land_check or LC.Checker()).snapshot(cwd))
        out = None
        try:
            out = self._drive(it, rl, wt, ops=ops, extra=extra)
            if out.result == VERIFIED:
                self._lands.pop(it.id, None)
        finally:
            if token:
                from . import devcred as DC
                DC.revoke(token)
            if codex is not None and hasattr(codex.auth, "after_run"):
                codex.auth.after_run()
            if choice.engine == DE.AGY:    # settle the agy pool ticket: ok if done, failed otherwise, ⛔ don't leave it counted as in flight
                _close_agy_ticket(getattr(rl, "auth", None), ok=out is not None and out.result == VERIFIED)
            if hasattr(self.auth, "bind_session"):
                self.auth.bind_session("")
            _release_auth(self.auth)       # also return the Claude ticket left by the precheck when codex was used
        fault = getattr(rl, "fault", None) if out.result != VERIFIED else None
        out = replace(out, engine=choice.engine, fault=dict(fault) if isinstance(fault, dict) else None)
        return out

    # ---- engine choice (rule: devengine.choose) ----
    def _engine_worktree_problem(self, engine: str, cwd: Path) -> str:
        if engine == DE.CODEX:
            return self._codex_worktree_problem(cwd)
        if engine == DE.AGY:
            return self._agy_worktree_problem(cwd)
        return ""

    def _codex_worktree_problem(self, cwd: Path) -> str:
        from . import codexdev as CXD
        return CXD.worktree_ready(cwd)

    def _codex_hook_problem(self, cwd: Path, sid: str) -> str:
        """Set up config in this session's CODEX_HOME, trust this repo's hooks and read back (`CodexSession.prepare`) → problem text; empty = can start.
        Read-back not all trusted / managed, or no PreToolUse → ⛔ don't start this engine (codex exec silently skips untrusted hooks)."""
        from . import codexdev as CXD
        cs = CXD.CodexSession(home=state_dir() / "codex-home" / sid, worktree=cwd, model="", codex_bin=self.codex_bin)
        try:
            bad = cs.prepare()
        except OSError as e:
            bad = f"writing the Codex session dir failed: {type(e).__name__}: {str(e)[:120]}"
        log_event("codex_hook_trust", session=sid, status=cs.hook_status, problem=bad[:300])
        return bad

    def _agy_worktree_problem(self, cwd: Path) -> str:
        """Does this worktree support an agy dev session: needs `.agents/hooks.json` (agy hooks = gates; without it = starts ungated)."""
        from . import agydev as AD
        return AD.hooks_problem(cwd)

    def _now(self) -> float:
        return self.clock().timestamp()

    def _bin_ready(self, engine: str) -> bool:
        import shutil
        raw = {DE.CLAUDE: self.claude_bin, DE.AGY: self.agy_bin, DE.CODEX: self.codex_bin}.get(engine, "")
        if not raw:
            return False
        p = Path(raw)
        return bool(shutil.which(raw) or (p.is_file() and os.access(p, os.X_OK)))

    def _has_switchable_next(self, engine: str, cwd: Path, skip: frozenset) -> bool:
        """Is there an engine after `engine` in the current order that isn't skipped or retired, has its executable and passes the hook check in this worktree."""
        now = self._now()
        if not DE.can_leg_switch(engine, ops=False, skip=skip, now=now):
            return False
        order = DE.order_for(ops=False, now=now)
        if engine not in order:                  # removed from the order between two reads of the settings (online reorder)
            return False
        for eng in order[order.index(engine) + 1:]:
            if eng in skip or (eng == DE.CLAUDE and DE.claude_gone()):
                continue
            if self._bin_ready(eng) and not self._engine_worktree_problem(eng, cwd) \
                    and not (eng == DE.CODEX and self._codex_hook_probe(cwd)):
                return True
        return False

    def _codex_hook_probe(self, cwd: Path) -> str:
        """For the leg-switch check: trust and read back in a one-off dir the way a session would → problem text; same criterion as `_codex_hook_problem`
        at real start, ⛔ don't assume codex can take over from the worktree alone (taking over then being refused blocks the item when Claude is gone)."""
        from . import codexdev as CXD
        try:
            return CXD.probe_trust(cwd, self.codex_bin, state_dir() / "codex-hook-probe", timeout=10)[1]
        except OSError as e:
            return f"probing the session dir failed: {type(e).__name__}"

    def _claude_probe_state(self) -> tuple[bool | None, str]:
        if not self._bin_ready(DE.CLAUDE):
            return False, f"executable {self.claude_bin} not found"
        if self.auth is None:
            return None, ""
        try:
            ok = _auth_available(self.auth, keep=True)
        except (OSError, RuntimeError, ValueError, KeyError):   # accounts unreadable = can't tell, treat as "unknown"
            return None, ""
        if ok:
            return True, ""
        reasons = R.account_wait_reasons(self.auth)
        note = "; ".join(f"{k}:{v}" for k, v in reasons.items())[:160] if reasons else "all Claude accounts are cooling right now"
        return False, note

    def pick_engine(self, ops: bool, skip: frozenset = frozenset(), avoid: str = "") -> DE.Choice:
        """auto order follows the Claude-first window in `config/engine_prefs.toml` (inside it claude → agy → codex, after it agy → codex → claude; `enginepref`);
        `skip` = engines that hit quota on this item. avoid = engine whose account broke last round: if auto still picks it → switch to another usable one in the current order
        (switching to claude while its accounts are all cooling → stay on the original engine, no sleeping while holding the lock)."""
        c = self._pick_engine(ops, skip)
        if not avoid or c.engine != avoid or self.engine != DE.AUTO or ops:
            return c
        now = self._now()
        probes = {DE.AGY: self.agy_ready, DE.CODEX: self.codex_ready}
        claude_blocked = False
        for eng in DE.order_for(ops=False, now=now):
            if eng in (avoid, *skip):
                continue
            if eng == DE.CLAUDE:
                if DE.claude_gone():
                    continue
                has, _ = self._claude_probe_state()
                if has is not False:
                    return DE.Choice(DE.CLAUDE, f"{c.why}; last round's {avoid} account broke -> claude", c.facts)
                claude_blocked = True
                continue
            try:
                ok = probes[eng]()[0]
            except (OSError, RuntimeError, ValueError, LookupError, TypeError) as e:
                log_event("engine_probe_failed", engine=eng, error=f"{type(e).__name__}: {str(e)[:120]}")
                ok = False
            if ok:
                return DE.Choice(eng, f"{c.why}; last round's {avoid} account broke -> {eng}", c.facts)
        return _with_wait_reasons(c, self.auth) if claude_blocked else c

    def _pick_engine(self, ops: bool, skip: frozenset = frozenset()) -> DE.Choice:
        checked: dict[str, bool | None] = {"has": None}

        def probe_claude() -> tuple[bool, str]:
            has, note = self._claude_probe_state()
            checked["has"] = has
            return (True, "") if has is not False else (False, note)

        choice = DE.choose(self.engine, ops=ops, claude_ready=probe_claude, codex_ready=self.codex_ready,
                           agy_ready=self.agy_ready, skip=skip, now=self._now())
        return _with_wait_reasons(choice, self.auth) if checked["has"] is False else choice

    def agy_fallback(self) -> str:
        """Model to switch to when agy's model group is used up = tier agy.default (gemini); unreadable → no switch."""
        from ..agents.modeltiers import ModelTierError, resolve
        try:
            return resolve("agy", "default").model
        except ModelTierError:
            return ""

    def agy_ready(self) -> tuple[bool, str]:
        """Can agy start a dev session: agy found and the pool can give a slot right now (look only, ⛔ no pick event). Pool error = unavailable."""
        from . import agydev as AD
        factory = (lambda: self.agy_auth_factory("_probe")) if self.agy_auth_factory else None
        try:
            return AD.ready(self.agy_bin, auth_factory=factory)
        except (OSError, RuntimeError, ValueError, LookupError, TypeError, ImportError) as e:
            return False, f"precheck error: {type(e).__name__}: {str(e)[:120]}"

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
        """From session start to close (graph `dispatch-item`): anything not verified is first self-healed by code classification (`_heal`); if healed, dispatch another round;
        only what cannot be healed is pushed to Alex. Per-round details are in `_session`."""
        from . import dispatchflow as DF
        return DF.ItemFlow(self, agent, wt, ops).run(it)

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
            if f.get("stay_engine"):
                # short rate limit (≤ leg_switch_s): sleep in slices outside the session until it lifts, re-read the item status, then pick_engine chooses as usual next round (switches across the Claude-first window / pool retirement)
                wait_until = f.get("wait_until")
                if isinstance(wait_until, (int, float)):
                    while (left := wait_until - self._now()) > 0:
                        self.sleep(min(60.0, left))
                    try:
                        cur = self.backlog.read_back(it.id)
                    except (B.BacklogError, BD.DbError, OSError):
                        cur = None
                    if cur is None or cur.status not in ("open", "doing"):
                        log_event("account_fault_skipped", item=it.id, status=getattr(cur, "status", "?"))
                        return None
            else:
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
        """Classify -> self-heal (graph `dispatch-heal`). Non-empty return = dispatch another round (the returned text is appended to the session prompt);
        empty = this item closes here (reported / backoff scheduled)."""
        from . import dispatchflow as DF
        return DF.HealFlow(self, it, wt).run(out)

    def _heal_rebase(self, it: B.Item, out: Outcome, wt: Path, led: SH.Ledger) -> str:
        """Recover while no worker is running. One abort per original tip and upstream."""
        conflict = self._stalled_rebase
        branch = branch_of(it.id)
        if conflict is None or conflict.branch != f"refs/heads/{branch}":
            return ""
        fid = f"{it.id}:{RR.CAUSE}:{conflict.original}:{conflict.onto}"
        try:
            current = self.backlog_at(wt).read_back(it.id)
        except (B.BacklogError, BD.DbError, OSError):
            current = None
        if current is None or current.status not in ("open", "doing"):
            return ""
        rec = led.beat(fid, it.id, RR.CAUSE, RR.BLOCK_NOTE)
        if rec["beats"] == 1 and self._abort_rebase(out.session_id, wt, conflict, branch):
            note = "已自动中止冲突中的 rebase，读回原分支和提交"   # owner-facing (daily digest), Chinese by design
            log_event("heal_decision", item=it.id, action="redispatch", cause=RR.CAUSE, note=note, fault=fid)
            led.daily("healed", item=it.id, what=note)
            return ("\n[dispatch self-heal] The conflicted rebase was aborted and the original branch and commit verified as restored. "
                    "Run git status first, then continue this item. If you rebase again, resolve conflicts before continuing.\n")
        self._edge.add(it.id)
        self._handoff(it.id, SH.Decision("handoff", SH.SESSION,
                                        "rebase 恢复条件未满足或同一冲突再次出现，请核对 worktree 和已有解决结果",   # part of the Chinese handoff note
                                        fid=fid), wt)
        return ""

    def _abort_rebase(self, sid: str, wt: Path, conflict: RR.Conflict, branch: str) -> bool:
        try:
            with (R.session_dir(sid) / "relay.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return RR.abort(wt, conflict, branch)
        except OSError:
            return False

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
               "前置做完后 backlog reopen 即重派" if d.kind == SH.WAIT else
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
        """One session round: first run → watch → verify → repair loop → close / leg switch (graph `dispatch-session`)."""
        self._last_kinds = ()
        self._stalled_rebase = None
        from . import dispatchflow as DF
        return DF.SessionFlow(self, it, rl, wt, ops, extra).run()

    def _leg_outcome(self, it: B.Item, rl: R.Relay, wt: Path | None, ops: bool, detail: str) -> Outcome:
        """Before a leg switch, verify and then decide whether to hand over to the next engine (graph `dispatch-leg`, the same two steps as in `dispatch-session`)."""
        from . import dispatchflow as DF
        return DF.SessionFlow(self, it, rl, wt, ops).leg(detail)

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
        k = CL.classify_failure(text)     # the pool's full-text verdict (claude family, session limit etc.) first; transient (Cloudflare) does not count as a broken account
        kind = {"rate_limited": AF.LIMITED, "auth": AF.AUTH}.get(k) or ("" if k in ("transient", AF.UNKNOWN) else AF.account_fault(text))
        if kind not in AF.FAULTS:        # "" (not an account problem) / unknown (pool unreachable, can't tell): ⛔ no account switch, no cooldown, ⛔ no fallback to a local vocabulary
            if k == AF.UNKNOWN or kind == AF.UNKNOWN:
                R.log_event(rl.sdir, "account_fault_unknown", engine=DE.CLAUDE, note="pool verdict unreachable, no account fault decided")
            return
        auth = getattr(rl, "auth", None)
        account = getattr(auth, "account", "") if auth is not None else ""
        until: float | None = None
        if kind == AF.LIMITED:
            now_dt = self.clock()
            reset = Q.parse_banner_reset(text, now=now_dt)
            # no readable reset time = report none (the pool decides), ⛔ don't hand the pool a guessed 1 hour as fact
            until = reset.timestamp() if reset is not None and reset.timestamp() > now_dt.timestamp() else None
        if auth is not None and account:
            if kind == AF.LIMITED:
                auth.limited(until, text[-160:])
            else:
                auth.auth_failed()
        rl.fault = {"engine": DE.CLAUDE, "account": account, "account_id": R.account_id(auth), "kind": kind,
                    "detail": text[-300:], **({"until": until} if until is not None else {})}
        R.log_event(rl.sdir, "account_fault", engine=DE.CLAUDE, account=account, cause=kind)

    def _watch(self, rl: R.Relay) -> str:
        """Run relay until it returns an end reason. If a relay the session started itself (old habit) holds the lock -> wait for it to end or for a marker;
        never treat "already running" as the session having ended and verify (that once caused a false unverified)."""
        while True:
            why = rl.run()
            if why != R.ALREADY:
                return why
            R.log_event(rl.sdir, "dispatch_relay_busy", note="another relay inside the session is watching; waiting for it to end or for a closing marker")
            while (R.lock_held(rl.sdir) or rl.conv_busy()) and not R.marker(rl.sdir):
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
                    return LEG_RC if rl.leg_switch_s > 0 else -3      # auto: accounts used up → next engine (as agy's first round)
                run_env = R.apply_env(run_env, add)       # empty value = strip that key (e.g. CODEX_API_KEY the pool says to strip)
                tried.add(key)
                R.log_event(rl.sdir, "dispatch_account", account=rl.auth.account, engine=DE.CODEX)
            # renew the dev credential only after the account wait, right before starting (renewing then sleeping could let it expire mid-run)
            if rl.before_run is not None and rl.before_run() is False:
                R.log_event(rl.sdir, "before_run_failed", error="could not renew the dev credential")
                return -4
            # the account wait may have been long: trust and read back once more right before starting (the hook hash changes if the main clone pulled new hooks)
            try:
                bad = rl.codex.trust_hooks()
            except OSError as e:          # same as the other two call sites: a failed session-dir write becomes problem text too
                bad = f"writing the Codex session dir failed: {type(e).__name__}: {str(e)[:120]}"
            if bad:
                R.log_event(rl.sdir, "codex_hooks_untrusted", detail=bad[:300])
                rl.hooks_problem = bad    # used as the leg-switch reason (⛔ not reported as "no usable slot")
                # no rl.fault: not an account problem, it would trip the account breaker; non-auto goes "session did not start" to self-heal
                return LEG_RC if rl.leg_switch_s > 0 else HOOKS_RC
            try:                          # wrap materialize only: other OSErrors from run_round must not read as credential not delivered
                if rl.auth is not None and hasattr(rl.auth, "materialize"):
                    rl.auth.materialize()
            except OSError as e:          # the pool's credential didn't reach this machine: this account didn't start, ⛔ not a broken account (don't report), ⛔ don't judge failure from the previous account's run-000.json
                R.log_event(rl.sdir, "dispatch_cred_unavailable", account=rl.auth.account, error=str(e)[:200])
                if hasattr(rl.auth, "after_run"):
                    rl.auth.after_run()
                if hasattr(rl.auth, "mark_unusable"):
                    rl.auth.mark_unusable()      # avoid it and take the next (as runner NO_CRED); tried contains it, picking it again also stops
                continue
            try:
                rc = CXD.run_round(rl.codex.first_argv(), prompt, run_env, cwd, out, self.run_timeout_sec)
            finally:
                if rl.auth is not None and hasattr(rl.auth, "after_run"):
                    rl.auth.after_run()
            if rc == -2:
                R.log_event(rl.sdir, "dispatch_spawn_failed", error=f"failed to start {rl.codex.codex_bin}")
            R.log_event(rl.sdir, "dispatch_codex_thread", thread=rl.codex.capture_thread(out) or "(not captured)")
            if rl.binary_fault(rc):       # the local codex crashed (SIGILL): ⛔ no account cooldown / switch, dispatch switches engine
                return rc
            fail, _ = CXD.run_failure(out)
            kind = CXD.CX.classify(fail) if fail else ""
            if rl.session_file() is not None or rl.auth is None or kind not in ("rate_limited", "auth"):
                return rc
            R.log_event(rl.sdir, "dispatch_codex_account_failed", account=rl.auth.account, cause=kind, detail=fail[-200:])
            last = {"engine": DE.CODEX, "account": rl.auth.account, "account_id": R.account_id(rl.auth),
                    "kind": "limited" if kind == "rate_limited" else "auth", "detail": fail[-300:]}
            if kind == "rate_limited":
                rl.auth.limited(None, fail[-160:])
            else:
                rl.auth.auth_failed()

    def _first_run_agy(self, rl: R.Relay, prompt: str, cwd: Path) -> int:
        """agy first round: pool picks a slot (auto with no slot → `LEG_RC` for the next engine; explicit agy → sleep until the pool's recovery time),
        `agy --agent … -p` starts the session and records the conversation id agy issued. No slot switch on quota here: one Google account has one quota,
        the session exists (conversations/<id>.db), relay judges it as LIMITED (leg switch in auto)."""
        env = rl.codex.env({**R.child_env(), **rl.extra_env})
        rl.sdir.mkdir(parents=True, exist_ok=True)
        out = rl.sdir / "run-000.json"
        if rl.auth is not None:
            how = rl.wait_for_account()            # in auto (leg_switch_s>0) a too-long wait → "leg", ⛔ no sleeping while holding the lock
            # use the env of the slot wait_for_account just picked (⛔ don't pick again: the pool records twice and may switch slots)
            add = getattr(rl.auth, "last_env", None) if how == "ok" else None
            if how == "ok" and add is None:
                add = rl.auth.pick()
            if how != "ok" or add is None:
                R.log_event(rl.sdir, "dispatch_no_account", engine=DE.AGY, how=how,
                            why=str(getattr(rl.auth, "wait_reason", ""))[:200])
                return LEG_RC if rl.leg_switch_s > 0 else -3
            env = R.apply_env(env, add)
            R.log_event(rl.sdir, "dispatch_account", account=rl.auth.account, engine=DE.AGY)
        if bad := self._agy_worktree_problem(cwd):     # the account wait may have been long: check the gate again before starting
            R.log_event(rl.sdir, "agy_hooks_missing", detail=bad[:300])
            return -2
        if rl.before_run is not None and rl.before_run() is False:
            R.log_event(rl.sdir, "before_run_failed", error="could not renew the dev credential")
            return -4
        for _ in range(2):
            rc = rl.codex.run_round(rl.codex.first_argv(prompt), prompt, env, cwd, out, self.run_timeout_sec)
            if rc == -2:
                R.log_event(rl.sdir, "dispatch_spawn_failed", error=f"failed to start {rl.codex.agy_bin}")
            R.log_event(rl.sdir, "dispatch_agy_conversation", conversation=rl.codex.capture(out) or "(not captured)")
            if rc in (-2, -9) or rl.session_file() is not None:
                return rc
            # no conversation db (first model call refused): relay can't take over, report quota / auth to the pool here and switch leg
            st = rl.codex.state(None, out)
            if st.state == Q.LIMITED and st.limit_type == rl.codex.MODEL_GROUP and rl.codex.switch_model():
                R.log_event(rl.sdir, "agy_model_switch", model=rl.codex.model, detail=st.detail[-200:])
                continue                  # only the Claude/GPT model group is used up: retry with gemini (⛔ don't cool the whole slot)
            return self._agy_first_fault(rl, st, rc)
        return rc

    def _agy_first_fault(self, rl: R.Relay, st: Q.SessionState, rc: int) -> int:
        from ..agents import acctfault as AF
        auth = rl.auth
        if auth is None or st.state not in (Q.LIMITED, Q.AUTH):
            return rc
        account = getattr(auth, "account", "")
        account_id = R.account_id(auth)       # take before switching tickets: after the pool switches slot the ticket in hand is unused, the fault belongs to the slot that hit quota
        if st.state == Q.LIMITED:
            until = st.resets_at.timestamp() if st.resets_at else None      # unreadable = report no time (the pool decides)
            if st.limit_type != getattr(rl.codex, "MODEL_GROUP", ""):
                auth.limited(until, st.detail[-160:])
            if rl.leg_switch_s > 0:
                R.log_event(rl.sdir, "leg_switch", engine=DE.AGY, detail=st.detail[-200:])
                return LEG_RC
        else:
            auth.auth_failed()
        kind = AF.LIMITED if st.state == Q.LIMITED else AF.AUTH
        rl.fault = {"engine": DE.AGY, "account": account, "account_id": account_id, "kind": kind,
                    "detail": st.detail[-300:]}
        R.log_event(rl.sdir, "account_fault", engine=DE.AGY, account=account, cause=kind)
        return rc

    def _first_run(self, rl: R.Relay, prompt: str, cwd: Path) -> int:
        if getattr(rl, "engine", DE.CLAUDE) == DE.AGY:
            return self._first_run_agy(rl, prompt, cwd)
        if getattr(rl, "codex", None) is not None:
            return self._first_run_codex(rl, prompt, cwd)
        cmd = [self.claude_bin, "-p", "--session-id", rl.session_id, "--agent", rl.agent,
               *(["--agents", rl.agents_json] if getattr(rl, "agents_json", "") else []),
               *rl.model_args(),
               "--permission-mode", rl.permission_mode, "--output-format", "json", prompt]
        env = R.child_env()
        env.update(rl.extra_env)          # DISPATCH_ENV: relay start inside the session is a no-op, and the opening injection no longer suggests starting relay
        env["CLAUDE_CONFIG_DIR"] = str(self.config_dir)
        rl.sdir.mkdir(parents=True, exist_ok=True)
        if self.auth is not None:         # managed account: the token travels only via env; logs record only the account name
            how = rl.wait_for_account()
            if how != "ok" or (add := self.auth.pick()) is None:
                R.log_event(rl.sdir, "dispatch_no_account", engine=DE.CLAUDE, how=how)
                if rl.leg_switch_s > 0:
                    return LEG_RC
                rl.fault = {"engine": DE.CLAUDE, "account": "", "kind": "no_account", "detail": "no usable account"}
                return -3
            env.update(add)
            R.log_event(rl.sdir, "dispatch_account", account=self.auth.account)
        output = rl.sdir / "run-000.json"
        rc = None
        started = True
        try:
            with output.open("w", encoding="utf-8") as out:
                rc = R.run_claude(self.auth, cmd, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=out,
                                  stderr=subprocess.STDOUT, timeout=self.run_timeout_sec).returncode
        except subprocess.TimeoutExpired:
            rc = -9
        except OSError as e:
            R.log_event(rl.sdir, "dispatch_spawn_failed", error=str(e))
            rc, started = -2, False
        finally:
            if finish_round := getattr(self.auth, "finish_round", None):
                finish_round(output, rc, model=rl.model, effort=rl.effort, started=started,
                             complete=R.marker(rl.sdir) is not None)
        return rc

    # ---- one at a time ----
    def run(self, item_id: str | None = None, max_items: int = 1) -> list[Outcome]:
        """With item_id, dispatch only that item; otherwise dispatch from the queue until nothing is left, the limit is hit, or MAX_CONSECUTIVE_FAILS consecutive failures.
        A failed item is already marked blocked + Bark in dispatch_one; the queue does not stop for it."""
        importlib.import_module(".dispatchflow", __package__)   # load first: if code on disk changes while the resident process runs, ⛔ no mixed old / new modules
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
        self._stopped, self._halt = False, ""
        xl = None
        try:
            xl, why = self._cross_host_lock()
            if why:
                return [Outcome(item_id or "-", REFUSED, why)]
            self._xl = xl
            self._run_locked(xl, item_id, max_items, outcomes)
        except BD.DbError as e:                  # DB dropped or refused while reading queue / drain (incl. DS.StateDown): stop dispatching and alert (⛔ no fallback to local files)
            outcomes.append(Outcome(item_id or "-", DEFERRED, self._state_down(e)))
        finally:
            self._xl = None
            if xl is not None:
                xl.release()
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()
        # Blockers already reported / self-healed are not repeated in the summary; when the queue stops everything is listed, except domain dev gate backstop hits, which only go to the main session.
        # Summary titles below are owner-facing (Chinese by design).
        stopped = self._stopped
        outcomes_to_tell = ([o for o in outcomes if o.item not in self._foreign] if stopped else
                            [o for o in outcomes if o.item not in self._handled])
        if outcomes_to_tell and self.notify and any(o.result != DEFERRED for o in outcomes_to_tell):
            ok = all(o.result in (VERIFIED, DEFERRED) for o in outcomes_to_tell)
            title = (f"连续 {MAX_CONSECUTIVE_FAILS} 条失败,队列已停" if stopped else
                     "都做完了" if ok else "跑完了,有几条要你看")
            R.push_passive("Gideon 派活:" + title, self._summary(outcomes_to_tell, title), category="dispatch")
        return outcomes

    def _run_locked(self, xl, item_id: str | None, max_items: int, outcomes: list[Outcome]) -> None:
        """Dispatch loop after `run()` holds the local and cross-host locks, results appended to outcomes (state DB drop raises DS.StateDown, caught by run)."""
        if item_id:
            why = self._preflight(xl, self._peek(item_id))
            outcomes.append(Outcome(item_id, DEFERRED, why) if why
                            else self._audited(item_id, lambda: self.dispatch_one(item_id)))
            _release_auth(self.auth)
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
                self._fresh = it.id
                try:
                    outcomes.append(self._audited(it.id, lambda: self.dispatch_one(it.id)))
                finally:
                    _release_auth(self.auth)   # ticket kept by the precheck for this item: return it too if no session started (early return)
                seen[it.id] = g0 + self._own_reopens.get(it.id, 0) - own0      # count at start + self-heal's own reopens
                if self._halt:                 # state DB dropped / claim refused (another item dispatching, drained): take no more
                    break
                if it.id in self._claim_skip:  # status changed by someone at claim time: no session started, not a failure, not for the breaker
                    self._claim_skip.discard(it.id)
                    continue
                if it.id not in self._edge and self._breaker_check(it, outcomes[-1]):
                    break              # same fault across several items: dispatch stopped and Alex DMed once, ⛔ don't keep burning items
                if it.id in self._edge:        # stuck on egress network (Cloudflare): backed off / handed to the main session, not a consecutive failure (stopping the queue pushes Alex)
                    continue
                fails = 0 if outcomes[-1].result == VERIFIED else fails + 1
                if fails >= MAX_CONSECUTIVE_FAILS:
                    self._stopped = True     # several failures in a row usually means a broken environment: stop and wait for a human
                    break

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
        """Will this item use Claude and need to wait for a Claude account: agy / codex requested (non-ops) -> no; in auto with agy usable -> no (ops too);
        with agy unusable, code items look at codex and ops items need claude; a reused old worktree that can't start that engine also needs it.
        Pool says Claude is retired (no usable account) and claude wasn't requested explicitly → always False (don't block the queue head, let _session proceed or BLOCK)."""
        if self.engine == DE.CLAUDE or (it is not None and EX.for_item(it) is not None):
            return True      # external-repo items only run on Claude
        if DE.claude_gone():
            return False
        ops = it is not None and it.kind == OPS_KIND
        if self.engine == DE.AUTO and DE.CLAUDE not in DE.order_for(ops=ops, now=self._now()):
            return False      # Claude removed from the online order: ⛔ don't wait for its accounts
        # ops items run at the repo root (_session's cwd); code items check a reused old worktree (can't start that engine → falls back to claude)
        wt = self.root if ops else (worktree_dir(it.id) if it is not None else None)
        old = ops or (wt is not None and wt.exists())
        agy_bad = bool(old and wt is not None and self._agy_worktree_problem(wt))
        if self.engine == DE.AGY:
            return agy_bad
        if self.engine == DE.CODEX and not ops:
            return bool(old and self._codex_worktree_problem(wt))
        if self.engine not in (DE.AUTO, DE.CODEX):     # explicit codex ops item: choose uses the auto ops order (agy → claude)
            return True
        if not agy_bad and self.agy_ready()[0]:          # auto: don't use Claude if agy works (ops too)
            return False
        if ops:
            return True
        return bool(old and self._codex_worktree_problem(wt)) or not self.codex_ready()[0]

    def _scratch_problem(self) -> str:
        """External-disk gate → why unusable; empty = go (incl. "this machine needs no external disk"). A fault alerts only once (`scratch.gate`)."""
        if self.scratch_gate is not None:
            return self.scratch_gate()
        return SC.gate(stamp=state_dir() / SC.ALERT_FILE,
                       push=lambda head, body: R.push_passive(head, body, category="dispatch"))

    def _audited(self, item_id: str, call: Callable[[], "Outcome"]) -> "Outcome":
        """Compare the main disk's temp dirs / Gideon state dir before and after one dispatch: new test / temp files are reported with path and source item.
        Only on machines requiring the external disk; ⛔ doesn't change the verification result (like the review-debt hint), only logs an event and pushes once."""
        if SC.configured_root() is None:
            return call()
        before = SC.snapshot()
        try:
            return call()
        finally:
            try:
                found = SC.leaks(before, SC.snapshot())
            except OSError:
                found = []
            if found:
                log_event("scratch_leak", item=item_id, paths=found[:30], n=len(found))
                if self.notify:
                    # Chinese by design: push text the owner reads.
                    R.push_passive("Gideon 派活:主硬盘冒出临时文件",
                                   f"排期 {item_id} 派活期间,主硬盘上多了 {len(found)} 个本该落外接盘的条目"
                                   "(也可能是同时在跑的别的 Gideon 任务写的):"
                                   + ";".join(found[:8]) + (" …" if len(found) > 8 else ""), category="dispatch")

    def _preflight(self, xl, it: B.Item | None = None) -> str:
        """Before each item: cross-host lock still held, enough memory, an account available (all cooling -> sleep until thaw instead of spinning). Returns the deferral reason; empty = go.
        it = the item to dispatch (decides whether it uses Claude, `needs_claude`); None = assume Claude."""
        if why := self._lock_problem(xl):
            return why
        if why := self._scratch_problem():       # main disk holds software only: external disk unusable = don't dispatch, ⛔ no fallback to the main disk
            log_event("deferred_scratch", why=why[:300])
            return why
        mb = self.mem_probe()
        if mb is not None and mb < (need := DH.host_mem_need()):      # friday depends on how many dev-harness items are running
            log_event("deferred_low_memory", available_mb=mb, min_mb=need)
            return f"free memory {mb} MB < {need} MB, deferred"
        logged = False
        if self.auth is not None:
            while not _auth_available(self.auth, keep=True):   # the ticket obtained is kept for the item right after (released when run wraps up)
                reasons = R.account_wait_reasons(self.auth)
                if not self.needs_claude(it):     # codex requested / auto can switch to codex: do not sleep for a Claude account
                    log_event("claude_cooling_use_codex", engine=self.engine, wait_reasons=reasons,
                              note="no usable account in the Claude pool right now; this item uses codex, no sleep")
                    break
                free = self.auth.next_free_at()
                if not logged and (free is not None or reasons):
                    log_event("accounts_cooling", until=datetime_utc(free) if free is not None else None,
                              wait_reasons=reasons)
                    logged = True
                if free is None:
                    return "no usable Claude account in the source of truth"
                # sleep in segments (each <= 60 s, then re-check): no oversleeping after lid close / hibernation; zero requests while waiting (only the local cooldown file and credential copy are read)
                self.sleep(min(60.0, max(1.0, free - self.auth.now())))
        return ""

    # ---- dispatch state read / write (in the DB → dispatchdb, otherwise the old files) ----
    def _claim(self, it: B.Item, sid: str, rec: dict) -> str:
        """Claim this item → empty string = claimed; otherwise why the session can't start (and sets `_halt`, the queue takes no more).
        DB: `dispatch_claim` writes current item + backlog open → doing in one transaction (rev / status mismatch re-reads and retries, up to 3 times);
        file: writes current.json (old behaviour, the session does `backlog start` itself)."""
        try:
            st = state_store(self.root)
        except DS.StateDown as e:
            return self._state_down(e)
        if st is None:
            sd = state_dir()
            sd.mkdir(parents=True, exist_ok=True)
            (sd / "current.json").write_text(json.dumps({"item": it.id, "session_id": sid, **rec}, ensure_ascii=False),
                                             encoding="utf-8")
            return ""
        bl = self.backlog
        takeover = self._xl is not None
        got = ""
        for _ in range(3):
            try:
                row = bl.db.row(it.id) if bl.db is not None else None
                if row is None:
                    return self._halt_with(f"claim {it.id}: not in the backlog DB")
                cur = B.from_row(row)
                if cur.status not in ("open", "doing"):     # just blocked / done / dropped outside: ⛔ don't overwrite a human's decision
                    return self._halt_with(f"claim {it.id}: status is already {cur.status}", stop=False, item=it.id)
                uid = new_row = None
                if cur.status == "open":
                    op = bl._op("start", it.id, f"dispatch claim (session {sid[:8]})")
                    uid, new_row = op["uid"], B.item_row(B.apply_op(cur, op))
                got = st.claim(it.id, sid, rec, expect=cur.status, uid=uid, base_rev=int(row["rev"]), row=new_row,
                               takeover=takeover, new=self._fresh == it.id and cur.status == "open")
            except DS.StateDown as e:
                return self._state_down(e)
            except (BD.DbError, B.BacklogError) as e:
                return self._halt_with(f"claim {it.id} failed: {str(e)[:200]}")
            if got == "claimed":
                self._fresh = ""                   # later self-heal / account-switch rounds of this item aren't new: drain lets them finish
                return ""
            if got == "taken" or got.startswith("conflict:"):
                self.sleep(1.0)
                continue
            break
        if got == "drained":
            return self._halt_with("draining: the DB was already drained at claim time, taking no new items")
        if got.startswith("busy"):
            return self._halt_with(f"another item is dispatching ({got.partition(':')[2] or 'someone is claiming'}), one at a time")
        return self._halt_with(f"claim {it.id} failed: {got}")

    def _halt_with(self, why: str, *, stop: bool = True, item: str = "") -> str:
        if stop:
            self._halt = why
        elif item:
            self._claim_skip.add(item)            # only this claim failed (status changed by someone): not a failure, queue continues
        log_event("claim_refused", why=why)
        return why

    def _state_down(self, e: Exception) -> str:
        why = f"dispatch state DB unreachable, dispatching stopped: {str(e)[:200]}"
        self._halt = why
        alert_state_down(str(e))
        return why

    def _release(self, item: str, sid: str, hist: dict | None) -> None:
        """Clear the current item (only this item's, this session's) + write history; one transaction in the DB. DB unreachable: log to stdout, set `_halt` (queue stops),
        the leftover current item in the DB is taken over at the next claim holding the cross-host lock."""
        try:
            st = state_store(self.root)
            if st is not None:
                st.release(item, sid, hist)
                return
        except (DS.StateDown, BD.DbError) as e:
            self._state_down(e)
            print(json.dumps({"lost_history": hist, "item": item, "session": sid}, ensure_ascii=False, default=str),
                  flush=True)
            return
        (state_dir() / "current.json").unlink(missing_ok=True)
        if hist is not None:
            self._record("history", hist)

    def _record(self, kind: str, rec: dict) -> None:
        """History only (the current item goes through `_claim` / `_release`). DB unreachable: print to stdout, set `_halt`."""
        try:
            st = state_store(self.root)
            if st is not None:
                st.add_history(rec)
                return
        except (DS.StateDown, BD.DbError) as e:
            self._state_down(e)
            print(json.dumps({"lost_history": rec}, ensure_ascii=False, default=str), flush=True)
            return
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        with (sd / "history.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": R.now_utc().isoformat(timespec="seconds"), **rec}, ensure_ascii=False) + "\n")


def _auth_available(auth, *, keep: bool = False) -> bool:
    """Is there a Claude account to dispatch with. keep=True: the same process starts a session right away, keep the ticket for it (⛔ opening another would make the pool mark
    same-account in-flight tickets as concurrent); `_session` / `run` return it via `_release_auth` at wrap-up."""
    check = getattr(auth, "check", None)
    return check(keep=keep) if check else auth.pick() is not None


def _close_agy_ticket(auth, *, ok: bool) -> None:
    """agy dev session wrap-up: if the session really started (note_started) → success returns the pool slot as `ok`, else `failed`. No-op if auth isn't an agy account object."""
    if auth is None or not hasattr(auth, "note_started"):
        return
    auth.note_started()
    if ok and hasattr(auth, "succeeded"):
        auth.succeeded()
    elif hasattr(auth, "release"):
        auth.release()


def _release_auth(auth) -> None:
    if (release := getattr(auth, "release", None)) is not None:
        release()


def _with_wait_reasons(choice: DE.Choice, auth) -> DE.Choice:
    reasons = R.account_wait_reasons(auth)
    return replace(choice, facts={**choice.facts, "claude_wait_reasons": reasons}) if reasons else choice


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
        if kind == "broken":              # the local program crashed (SIGILL): not an account problem, ⛔ don't say "account broken"
            # Chinese by design: push text the owner reads.
            return (f"Gideon 派活:本机 {engine} 程序跑不了,派活已暂停",
                    f"卡在:这台机器上的 {engine} 一启动就崩(Illegal instruction),自动退回旧版本也没绕过去;号没坏。\n"
                    f"要你做:让主会话在这台机器上装回一个能跑的 {engine} 版本(`bin/gideon-python services/codex_binary_guard/run.py "
                    f"status` 看已装版本和钉住表)。\n派活已暂停(连着 {n} 次都撞上:{who};这些单已放回队列,没算它们卡住)。"
                    "处理好后对系统机器人说「恢复派活」(或 `bin/gideon-dev dispatch resume`)。")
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
    """Queue-level events (deferral, drain, tick decisions) -> the DB `dispatch_event` (once imported) or `<state dir>/dispatch/events.jsonl`,
    plus stdout (dispatch.log when in the background). DB unreachable: stdout only (with state_down), ⛔ no falling back to the local file."""
    try:
        st = state_store()
    except DS.StateDown as e:
        st, fields = False, {**fields, "state_down": str(e)[:200]}
    if st is None:
        R.log_event(state_dir(), kind, **fields)
        return
    rec = json.loads(json.dumps(fields, ensure_ascii=False, default=str))
    if st:
        try:
            st.add_event(kind, rec)
        except BD.DbError as e:
            rec["state_down"] = str(e)[:200]
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {kind} {json.dumps(rec, ensure_ascii=False)}", flush=True)


STATE_DOWN_STAMP = "state-down.at"      # when this machine last pushed "dispatch state DB unreachable" (rate limit)
STATE_DOWN_PUSH_EVERY_S = 3 * 3600


def alert_state_down(why: str, *, now: float | None = None) -> bool:
    """Dispatch state DB unreachable: stop and alert (push the owner, at most once per 3h per machine; ⛔ don't clear the limit on recovery, a flapping DB would push every tick). → pushed this time?"""
    now = time.time() if now is None else now
    p = state_dir() / STATE_DOWN_STAMP
    try:
        last = float(p.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        last = 0.0
    log_event("state_down", error=why[:300])
    if now - last < STATE_DOWN_PUSH_EVERY_S:
        return False
    # Chinese by design: push text the owner reads.
    # Chinese by design: push text the owner reads.
    if R.push_passive("Gideon 派活:状态库连不上,已停派",
                      f"派活状态在群晖 gideon 库,连不上就不派(⛔ 退回本地文件各写各的):{why[:300]}。"
                      "库恢复后下次 tick 自动续派。", category="dispatch"):
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(str(now), encoding="utf-8")
    return True


def ensure_state_imported(root: Path | None = None) -> DS.ImportReport | None:
    """Called by the dispatch machine's tick: DB mode, not imported yet, nothing running locally → import the old local files once (`Store.import_files`, one transaction +
    old files renamed read-only only if the read-back counts match). → this run's report; nothing to import / running → None. Unreachable → DS.StateDown."""
    root = root or C.REPO_ROOT
    try:
        st = DS.for_root(root)
    except BD.DbError as e:
        raise DS.StateDown(str(e)) from e
    if st is None or not st.migrated() or st.active():     # not migrated (0031) = can't switch yet, file mode as before
        return None
    sd = state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    with (sd / LOCK).open("a") as lock:           # same local lock as run(): no queue may write the old files during import
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        try:
            with order_lock():                 # queue lock too: an order.txt written between read and rename must not be swallowed
                rep = st.import_files(sd, execute=True)
        except BD.SqlError as e:             # DB refused (whole transaction rolled back, files untouched): file mode as before, push the owner (Chinese by design)
            rep = DS.ImportReport("failed", problem=f"导入被库拒了(已整体回滚,旧文件没动):{str(e)[:300]}")
        except OSError as e:                 # in the DB and read back fine, only renaming / chmod of the old files failed: DB wins, push for cleanup
            rep = DS.ImportReport("imported", problem=f"已导入并读回,但旧文件改名留底失败:{e}")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    _STATE.pop(_state_key(root), None)
    if rep.problem:
        # Chinese by design: push text the owner reads.
        R.push_passive("Gideon 派活:状态导入读回不对", rep.problem[:400], category="dispatch")
    log_event("state_imported", state=rep.state, batch=rep.batch, counts=rep.counts, renamed=rep.renamed,
              problem=rep.problem)
    return rep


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


def drain_note() -> str | None:
    """Draining → the marker text ("<time> <reason>"); not draining → None. DB (once imported) or the drain file in the state dir; DB unreachable → DS.StateDown."""
    st = state_store()
    if st is not None:
        return st.drain_note()
    p = state_dir() / DRAIN
    try:
        return p.read_text(encoding="utf-8").strip() if p.exists() else None
    except OSError:
        return ""


def drained() -> bool:
    return drain_note() is not None


def set_drain(on: bool, note: str = "") -> None:
    st = state_store(fresh=True)
    if st is not None:
        st.set_drain(on, note)
        return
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
    note = drain_note() or ""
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
    if kw.get("agy_bin", "agy") == "agy":
        from .agydev import agy_exe
        kw["agy_bin"] = agy_exe()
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
    try:                                  # dispatch state is in the DB: unreachable → stop and alert, ⛔ no falling back to local files
        _release_reload_if_idle()
        ensure_state_imported()
        paused = drained()
    except BD.DbError as e:               # incl. DS.StateDown; a DB refusal also stops and alerts, ⛔ don't crash with a traceback
        alert_state_down(str(e))
        return 1, f"dispatch state DB unreachable, dispatching stopped: {str(e)[:200]}"
    try:                                  # daily digest of self-heals / recoveries (best effort, never blocks starting the queue)
        flush_unsent(SH.Ledger(state_dir()))
        send_daily_summary(SH.Ledger(state_dir()))
    except (OSError, ValueError, KeyError) as e:
        log_event("daily_summary_failed", error=str(e)[:160])
    if paused:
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
        if mb is not None and mb < (need := DH.host_mem_need()):
            log_event("deferred_low_memory", available_mb=mb, min_mb=need, by="tick")
            return 0, f"free memory {mb} MB < {need} MB, deferred"
        if why := d._scratch_problem():        # external disk unusable: don't start the queue, alert once
            log_event("deferred_scratch", why=why[:300], by="tick")
            return 0, why
    if (it is not None and d.auth is not None and not _auth_available(d.auth)
            and d.needs_claude(it)):     # this item uses codex (requested / auto can switch) -> start even if all Claude accounts are cooling
        free = d.auth.next_free_at()
        reasons = R.account_wait_reasons(d.auth)
        if free is not None or reasons:
            log_event("accounts_cooling", until=datetime_utc(free) if free is not None else None,
                      wait_reasons=reasons, by="tick")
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


def current_record() -> dict | None:
    """Current item (DB `dispatch_current` or current.json); none → None. DB unreachable → DS.StateDown."""
    st = state_store()
    if st is not None:
        return st.current()
    try:
        cur = json.loads((state_dir() / "current.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return cur if isinstance(cur, dict) else None


def dispatching() -> bool:
    """Is anyone dispatching: the local lock; once state is in the DB also the holder of the DB cross-host lock (accurate on non-dispatch machines too). DB unreachable → DS.StateDown."""
    if running():
        return True
    st = state_store()
    return bool(st.holder()) if st is not None else False


def state_in_db() -> bool:
    """Dispatch state in the DB → every machine reads / writes the DB directly (⛔ no ssh forwarding to the dispatch machine); DB unreachable → DS.StateDown (caller errors, ⛔ not treated as not in the DB)."""
    return state_store() is not None


def status() -> dict:
    """Dispatch state overview. In the DB: current item / drain / recent results read from the DB (same on every machine, ⛔ no forwarding), running = local lock or someone holds
    the cross-host lock in the DB; DB unreachable → DS.StateDown (CLI errors, ⛔ don't pass off old local files)."""
    sd = state_dir()
    st = state_store()
    out: dict = {"running": R.lock_held(sd, LOCK)}
    if st is not None:
        out["state"] = "db"
        if holder := st.holder():
            out["running"], out["holder"] = True, holder
        if (note := st.drain_note()) is not None:
            out["drain"] = note
        if cur := st.current():
            out["current"] = cur
            try:
                here = R.session_dir(str(cur.get("session_id") or "")).exists()     # relay state visible only if the session is on this machine
            except ValueError:
                here = False
            if here:
                out["current"]["relay"] = R.status(cur["session_id"]).get("session_state")
        recent = st.history(5)
    else:
        if (note := drain_note()) is not None:
            out["drain"] = note
        if (sd / "current.json").exists():
            out["current"] = json.loads((sd / "current.json").read_text(encoding="utf-8"))
            out["current"]["relay"] = R.status(out["current"]["session_id"]).get("session_state")
        hist = sd / "history.jsonl"
        recent = [json.loads(x) for x in hist.read_text(encoding="utf-8").splitlines()[-5:]] if hist.exists() else []
    if parked := sorted(parked_ids()):
        out["blocked"] = parked
    names: list[str] = []
    for i, wts in enumerate(worktree_bases()):
        if i == 0:
            names += sorted(p.name for p in wts.iterdir() if p.is_dir()) if wts.is_dir() else []
        else:                       # on the external disk: listed with a timeout (⛔ don't let status hang when the disk refuses access)
            names += SC.listdir_guard(wts) or []
    if names:
        out["worktrees"] = sorted(names)
    if recent:
        out["recent"] = recent
    return out
