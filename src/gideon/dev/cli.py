# -*- coding: utf-8 -*-
"""`gideon-dev` — Gideon developer tool entry point.

    gideon-dev relay start  [--session SID] [--cwd DIR] [--nudge-idle-min N] [--prompt-file F] [--agent NAME] [--engine claude|agy]
    gideon-dev relay run    (same, in the foreground; this is what start runs in the background)
    gideon-dev relay status [--session SID]
    gideon-dev relay done   [--session SID] --note '...'
    gideon-dev relay block  [--session SID] --reason '...'
    gideon-dev relay stop   [--session SID]
    gideon-dev quota        [--session SID]      # read-only: the session's current state / rate-limit reset time
    gideon-dev dispatch next|run <id>|queue|start|status|clean <id>|unpark <id> --reason …|tick|drain   # dispatch backlog items to gideon-dev sessions in separate worktrees, one at a time
    gideon-dev context --files F… [--session SID] [--list]  # read pack before changing these files (rules + feature cards)
    gideon-dev features check | which F…                    # feature-card coverage / reading budget
    gideon-dev expert context --expert <id> [--capability <capability id>] [--session SID] [--list]  # expert read pack (index + optional capability usage doc)
    gideon-dev expert check                                 # size gate for the 7 experts' index packs / knowledge cards / capability usage docs
    gideon-dev landed [<rev>…] | push-hold set|clear|list | prepush   # push trio (pushgate.py)
    gideon-dev gate check                                   # gate self-hardening trio (gatecheck.py): exemption / rule-strength / fixture-list ratchets, for manual checks
    gideon-dev review [--base REF] [--all-batches]   # run one adversarial review of a diff (tier chosen via runner), verdict saved (review.py)
    gideon-dev ask <expert> --task-file F [--timeout SEC] [--claude-bin NAME] [--engine auto|agy|claude]   # let an expert session do it (ask.py);
      result saved to <state dir>/ask/<id>.md and printed; this is how `bin/gideon run` writes / ssh to managed hosts blocked by the coordination gate should be delegated

`--session` default: receipt commands (context / expert context) use `CLAUDE_CODE_SESSION_ID` / agy's `ANTIGRAVITY_CONVERSATION_ID`
(whichever is nearest in the process chain, `agyproc.session_from_env`); relay / quota only accept `CLAUDE_CODE_SESSION_ID`
(`relay --engine agy` accepts `ANTIGRAVITY_CONVERSATION_ID`).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

def _env_session(explicit: bool = True) -> str:
    """GIDEON_SESSION (explicit) -> Claude / agy session id; when nested, the nearest one wins (rule in `agyproc.session_from_env`)."""
    from .agyproc import session_from_env
    return session_from_env(os.environ, explicit=explicit)


def _sid(a) -> str:
    """For relay / quota: Claude sessions use `CLAUDE_CODE_SESSION_ID`; `relay --engine agy` uses agy's
    `ANTIGRAVITY_CONVERSATION_ID`. ⛔ cross-fallback between engine and session id — that would start a relay resuming a nonexistent session."""
    agy = getattr(a, "engine", "") == "agy"
    sid = a.session or os.environ.get("ANTIGRAVITY_CONVERSATION_ID" if agy else "CLAUDE_CODE_SESSION_ID", "")
    if not sid:
        sys.exit("--session required (or run inside a Claude Code session to use CLAUDE_CODE_SESSION_ID; "
                 "for agy sessions add --engine agy to use ANTIGRAVITY_CONVERSATION_ID)")
    return sid


def _config_dir(a) -> Path:
    return Path(a.config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"))


def _unknown_cards(ids: list[str]) -> list[str]:
    """Which ids attached by `backlog add --card` / `backlog cards --text` are not real feature cards (docs/features/<id>.md missing).
    A typo'd id doesn't crash (backlog.CARD_ID_RE only checks the shape) but silently does nothing; the CLI layer blocks it; the pure state machine never touches disk."""
    from . import features as F
    from .. import config as C
    known = {c.id for c in F.load_cards(C.REPO_ROOT)}
    return [i for i in ids if i not in known]


def _relay_from_args(a):
    from . import quota as Q
    from . import relay as R
    sid = _sid(a)
    cfg = _config_dir(a)
    cwd = Path(a.cwd) if a.cwd else None
    if cwd is None:
        sf = Q.find_session_file(sid, cfg)
        for rec in (Q.read_tail_records(sf) if sf else []):
            if rec.get("cwd"):
                cwd = Path(rec["cwd"])
        cwd = cwd or Path.cwd()
    prompt = Path(a.prompt_file).read_text(encoding="utf-8") if a.prompt_file else ""
    kw: dict = {}
    if getattr(a, "engine", "") == "agy":      # watch an agy session: session id = agy's, resume with agy --conversation
        from . import agydev as AD
        if why := AD.hooks_problem(cwd):        # resume uses --dangerously-skip-permissions: no hooks = no gate, ⛔ start
            raise SystemExit(f"relay --engine agy: {why}")
        kw["codex"] = AD.AgySession(worktree=cwd, agent=a.agent, agy_bin=AD.agy_exe(),
                                    sdir=R.session_dir(sid), conversation_id=sid)
    return R.Relay(session_id=sid, cwd=cwd, config_dir=cfg, prompt=prompt,
                   permission_mode=a.permission_mode, nudge_idle_min=a.nudge_idle_min,
                   max_rounds=a.max_rounds, claude_bin=a.claude_bin, notify=not a.no_notify, agent=a.agent, **kw)


def _ext_done_root(cur):
    """`backlog done` run inside an external repo worktree (item's expert is that repo's expert, cwd is it) → (repo registration, worktree root); else None."""
    from . import dispatch as D
    from . import extrepo as EX
    return EX.done_root(cur, Path.cwd(), want=D.worktree_dir(cur.id))


def _pushgate(a) -> int:
    """landed / push-hold / prepush: logic lives in pushgate.py; uses the repo of the current dir (a worktree when run inside one)."""
    from . import pushgate as P
    cwd = Path.cwd()
    if a.cmd == "prepush":
        return P.prepush(cwd, sys.stdin.read())
    if a.cmd == "landed":
        res = P.check_landed(cwd, a.revs, branch=a.branch, fetch=not a.no_fetch)
        want = f"origin/{a.branch}"
        if a.json:
            print(json.dumps({"want": want, "overall": P.overall(res), "summary": P.summary(res, want),
                              "commits": [r.__dict__ for r in res]}, ensure_ascii=False, indent=1))
        else:
            for r in res:
                print(f"{r.state:<10} {r.sha[:12] or r.rev}  {r.why}")
            print(P.summary(res, want))
        return P.RC[P.overall(res)]
    try:
        if a.verb == "set":
            rec, new = P.hold_set(cwd, a.rev, a.reason)
            print(("✅ hold set" if new else "▶ already held, not marking again") + f": {rec['sha'][:12]} {rec.get('subject', '')}\n"
                  f"   reason: {rec['reason']} (by {rec['by']})\n   any git push from any worktree of this repo that would carry it is blocked by pre-push; "
                  f"release: bin/gideon-dev push-hold clear {rec['sha'][:12]} --reason '…'")
            if P.git_common_dir(cwd) and P.check_landed(cwd, [rec["sha"]], fetch=False)[0].state == P.LANDED:
                print("   ⚠ it is already on origin/main — this hold blocks nothing")
        elif a.verb == "clear":
            rec = P.hold_clear(cwd, a.rev, a.reason)
            print(f"✅ hold released: {rec['sha'][:12]} (by {rec['by']}, reason: {rec['reason']})")
        else:
            recs, bad = P.hold_list(cwd, all_=a.all)
            for r in recs:
                print(f"{r['op']:<8} {r['sha'][:12]}  {r['ts']}  {r['by']}  {r.get('subject', '')}  —— {r['reason']}")
            if not recs:
                print("(none)" if a.all else "(no active holds)")
            if bad:
                print(f"⛔ {len(bad)} unreadable ledger lines (from line {bad[0][0]}): pre-push will block every push because of this; fix the ledger first")
                return 3
    except P.HoldError as e:
        print(f"⛔ push-hold {a.verb}:{e}")
        return 2
    return 0


def _gate_registry(a) -> int:
    """`gate list`: reconcile the gate table + counts; `gate replay`: replay the deny ledger (gates.py)."""
    from . import denyledger as DL
    from . import gates as G
    from .. import config as C
    try:
        reg = G.load(C.REPO_ROOT)
    except G.GateError as e:
        print(f"⛔ {e}")
        return 1
    if a.verb == "list":
        problems = G.reconcile(reg, C.REPO_ROOT)
        st = G.stats(reg, C.REPO_ROOT)
        for g in reg.gates:
            print(f"{'🔴' if g.red_line else '  '} {g.id:15} {g.name}: {len(g.checks)} checks"
                  + (f" ({sum(1 for c in g.checks if c.plan)} to merge)" if any(c.plan for c in g.checks) else ""))
        print(f"{st['gates']} gates, {st['checks']} checks ({st['pending']} to merge / move); code {st['files']} files {st['lines']} lines")
        for p in problems:
            print("⛔ " + p)
        return 1 if problems else 0
    dirs = [Path(d) for d in (a.ledger or [str(C.REPO_ROOT / DL.LEDGER_DIR)])]
    recs = [r for r in G.load_ledger(dirs) if str(r.get("at", "")).startswith(a.month or "")]
    rows = G.replay(reg, recs)
    for gid, row in sorted(rows.items()):
        print(f"{gid:15} still blocked {row['still']:3}  allowed {row['allowed']:3}  not replayable {row['n/a']:3}")
    allowed = [(r, why) for r in recs for v, why in [G.replay_one(reg, r)] if v == "allowed"]
    for r, why in allowed:
        print(f"  allowed: {r.get('at')} {r.get('gate')} {str(r.get('target'))[:100]} -- {why}")
    print(f"{len(recs)} blocks in total; {len(allowed)} would be allowed now (allowing something that should block means the slimming broke it; check each)")
    return 1 if allowed and a.strict else 0


def _gate(a) -> int:
    """Gate self-hardening trio (gatecheck.py): for manual checks after editing rules / adding fixtures without an actual git push."""
    if a.verb in ("list", "replay"):
        return _gate_registry(a)
    from . import gatecheck as GC
    rc, msg = GC.check(Path.cwd())
    if msg:
        print(msg)
    if not rc and not msg:
        print("✅ exemption / rule-strength / fixture-list ratchets all fine")
    return rc


def _logs_prune(a) -> int:
    from . import nasprune as NP
    try:
        rep = NP.run_once(execute=a.execute, base=a.base,
                          days=a.retention_days if a.retention_days is not None else NP.RETENTION_DAYS)
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    NP.record(rep)
    print(NP.summarize(rep))
    if not a.no_notify and (rep.errors or rep.deleted):
        from .relay import push_passive
        push_passive("NAS records cleanup" + (" errors" if rep.errors else ""), NP.summarize(rep), "cleanup")
    return 1 if rep.errors else 0


def _disk_clean(a) -> int:
    from . import diskclean as DC
    try:
        rep = DC.run_once(execute=a.execute)
    except (OSError, ValueError, KeyError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    print(DC.summarize(rep))
    if not a.no_notify and (rep.errors or rep.deleted):
        from .relay import push_passive
        push_passive("local disk cleanup" + (" errors" if rep.errors else ""), DC.summarize(rep), "cleanup")
    return 1 if rep.errors else 0


def _scratch(a) -> int:
    from . import scratch as SC
    root = SC.configured_root()
    if a.verb == "status":
        if root is None:
            print("no external-drive location registered for this machine (config/machines.toml scratch_root); main disk unrestricted")
            return 0
        st = SC.probe(root)
        print(f"location {root}: {st.line() if not st.ok else 'ok (mount / mkdir / write + readback all pass)'}")
        for name, p in SC.dirs(root).items():
            print(f"  {name}: {p}")
        return 0 if st.ok else 1
    if a.verb == "audit":
        roots = SC.watch_roots()
        print("Gideon temp / state entries on the main disk (current; the dispatcher compares automatically before and after each order):")
        for path in sorted(SC.snapshot(roots)):
            print("  " + path)
        return 0
    cands = SC.legacy_candidates()
    for line in SC.sweep_legacy(cands, apply=a.apply) or ["no leftovers to clean"]:
        print(line)
    return 0


def _graph(a) -> int:
    import subprocess
    from .. import config as C
    from . import graphops as GO
    from ..adapters.flowgraph import FlowError
    try:
        if a.verb == "status":
            print(json.dumps(GO.status(C.REPO_ROOT), ensure_ascii=False))
            return 0
        if a.verb == "prune":
            rep = GO.prune(C.REPO_ROOT, days=a.days, execute=a.execute)
            print(GO.summarize_prune(rep))
            return 1 if (rep["left"] or rep["busy"] or rep["changed"] or rep["errors"]) else 0
        if a.verb == "flowcheck":
            from . import flowcheck as FC
            st = FC.ledger_stats(FC.read_ledger(C.REPO_ROOT))
            print(f"ledger: {st['hints']} hits; waived as false positive {st['waived_na']}, deferred {st['deferred']}, turned into graphs / ignored {st['fixed']}")
            rows = FC.replay(C.REPO_ROOT, since=a.since, rev=a.rev)
            for sha, subj, h in rows:
                print(f"{sha} {h.kind:5} {h.path}::{h.func}  {h.why}  ← {subj[:60]}")
            print(f"replay of {a.rev} since {a.since}: {len(rows)} hits (judge false positives one by one in docs/design/langgraph-flows-notes.md)")
            return 0
        rep = GO.selftest(C.REPO_ROOT, keep=a.keep)
        print(json.dumps(rep, ensure_ascii=False, indent=1, default=str))
        return 0 if rep["ok"] else 1
    except (FlowError, RuntimeError, OSError, subprocess.SubprocessError) as e:
        print(f"rejected / failed: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # broad on purpose — psycopg.Error etc.: the scheduled shim wants rc 2 + one line, ⛔ a traceback
        print(f"failed: {type(e).__name__}: {e}", file=sys.stderr)
        return 2


def _dispatch(a) -> int:
    from . import dispatch as D
    from . import relay as R
    from . import dispatchhost as DH
    if getattr(a, "forwarded", False) and a.verb != "coord" and D.server_gate():   # coord is refused as JSON by run_local
        # forwarded from another machine: this must be the dispatch host; if not (configs disagree) refuse, ⛔ forwarding back and forth / writing state that doesn't count here
        print(f"⛔ forwarded to a non-dispatch host (this machine's config says {D.dispatch_host()}): machines.toml differs between the two; git pull both first")
        return 2
    if a.verb in ("status", "order", "pause", "resume", "drain"):
        try:                       # dispatch state is in the DB: every machine reads / writes it directly; DB unreachable = error, ⛔ passing off old local files
            in_db = D.state_in_db()
        except D.DS.StateDown as e:
            print(f"⛔ dispatch state DB unreachable: {e}")
            return 1
    else:
        in_db = False
    if (a.verb in ("status", "order", "pause", "resume") and not in_db and not getattr(a, "local", False)
            and D.server_gate()):
        # not the dispatch host: queue state only counts there → run the same command over ssh; drain stays a local switch
        argv = ["dispatch", a.verb, *(getattr(a, "ids", None) or []), *(["--clear"] if getattr(a, "clear", False) else [])]
        try:
            rc, out, err = DH.forward(argv)
        except DH.ForwardError as e:
            print(f"⛔ forwarding to dispatch host {D.dispatch_host()} failed: {e}" + (" (write result unknown, check status before deciding)" if a.verb != "status" else ""))
            return 1
        print(out)
        if err:
            print(err, file=sys.stderr)
        return rc
    if a.verb == "tick" and (msg := D.server_gate()):
        print(f"not the dispatch host ({D.dispatch_host()}), skipping")      # tick is installed on both; switching only edits machines.toml
        return 0
    if a.verb in ("run", "start", "queue") and (msg := D.server_gate()):
        print(msg)
        return 2
    if a.verb == "status":
        try:
            st = D.status()
        except D.DS.StateDown as e:
            print(f"⛔ dispatch state DB unreachable: {e}")
            return 1
        print(json.dumps(st, ensure_ascii=False, indent=1, default=str))
        return 0
    if a.verb == "host":
        from ..hostid import HostUnknown, host_id
        try:
            me = host_id()
        except HostUnknown as e:
            me = f"unknown ({e})"
        print(f"{D.dispatch_host()}  (this machine {me})")
        return 0
    if a.verb == "export-state":
        sys.stdout.buffer.write(DH.export_state(D.state_dir()))
        sys.stdout.buffer.flush()
        return 0
    if a.verb == "move-to":
        rep = DH.move_to(a.host, a.src, wait_min=a.wait_min)
        print(rep.text())
        return 0 if rep.ok else 1
    if a.verb == "coord":
        from ..coord import ops as CO
        print(json.dumps(CO.run_local(a.op, json.loads(a.args or "{}")), ensure_ascii=False, default=str))
        return 0
    if a.verb == "clean":
        problem = D.Dispatcher().clean(a.id)
        print(problem or f"cleaned up {D.worktree_dir(a.id)} and branch {D.branch_of(a.id)}")
        return 0 if not problem else 1
    if a.verb == "unpark":
        from . import backlog as B
        if a.id not in D.parked_ids():
            print(f"{a.id} is not in the parked list (nothing to release)")
            return 0
        try:
            it = D.Dispatcher().backlog.get(a.id)
        except B.BacklogError as e:
            print(f"⛔ cannot read {a.id}: {e}")
            return 2
        if it.status != "done":
            # Only for "status=done but parked, and dispatch run can't reach the unpark step": open/doing items already
            # have the normal path — `dispatch run <id>` really re-dispatching releases the mark automatically when it
            # decides to dispatch; this command must not be used to skip re-verification and strip the protection mark.
            print(f"⛔ {a.id} has status {it.status}, not done — re-dispatch normally with `dispatch run {a.id}`, "
                  "which releases the mark when it really decides to dispatch; unpark is only for \"already done but still parked\"")
            return 2
        D.unpark(a.id)
        D.log_event("manual_unpark", item=a.id, reason=a.reason)
        print(f"{a.id} protection mark released (manual confirmation: {a.reason})")
        return 0
    if a.verb in ("pause", "resume"):                     # pause / resume = drain switch
        D.set_drain(a.verb == "pause", "paused manually")
        print("paused: stops after the current item; tick no longer starts it" if a.verb == "pause" else "resumed")
        return 0
    if a.verb == "order":
        if a.ids or a.clear:
            try:
                D.set_order(a.ids)
            except D.OrderConflict as e:
                print(f"⛔ {e}")
                return 1
        ids = D.order_ids()
        print("\n".join(ids) if ids else "(no order set: by priority -> creation time)")
        return 0
    if a.verb == "heal":
        led = D.SH.Ledger(D.state_dir())
        print(json.dumps({"ledger": led._load(), "retry": D._retry_load(), "daily_pending": len(led.daily_pending())},
                         ensure_ascii=False, indent=1))
        return 0
    if a.verb == "drain":
        D.set_drain(not a.off, a.note)
        where = "dispatch_flag in the NAS gideon DB, shared by all machines" if in_db else str(D.state_dir() / D.DRAIN)
        print("drain released" if a.off else f"draining: the queue stops after the current item; tick no longer starts it ({where})")
        if D.server_gate() and not in_db:      # file-mode drain is a local switch (move-to drains the old host with it); say it doesn't affect the dispatch host
            print(f"(this is not the dispatch host, so only this machine is affected; to pause dispatch on {D.dispatch_host()} use `dispatch pause`)")
        return 0
    if a.verb == "tick":
        rc, msg = D.tick(a.max)
        print(msg)
        return rc
    if a.verb == "next":
        it = D.Dispatcher().next_item()
        print(f"{it.id}  {it.priority} {it.expert}  {it.title}" if it else "no auto-dispatchable items in the queue (auto and open)")
        return 0
    if a.verb == "start":
        if bool(a.id) == bool(a.queue):
            print("⛔ start takes either one <id> or --queue, not both")
            return 2
        if D.running():
            print("⛔ a dispatch is already running (one at a time); see bin/gideon-dev dispatch status")
            return 3
        argv = (["run", a.id] if a.id else ["queue", "--max", str(a.max)]) + [
            "--nudge-idle-min", str(a.nudge_idle_min), "--max-rounds", str(a.max_rounds), "--claude-bin", a.claude_bin]
        if a.config_dir:
            argv += ["--config-dir", a.config_dir]
        if a.auth:
            argv += ["--auth", a.auth]
        if a.no_notify:
            argv.append("--no-notify")
        if a.engine:
            argv += ["--engine", a.engine]
        log = D.state_dir() / "dispatch.log"
        pid = R.spawn_detached(["dispatch", *argv], log)
        print(json.dumps({"started_pid": pid, "log": str(log)}, ensure_ascii=False))
        return 0
    d = D.make_dispatcher(a.auth, a.config_dir, claude_bin=a.claude_bin, nudge_idle_min=a.nudge_idle_min,
                          max_rounds=a.max_rounds, notify=not a.no_notify, engine=a.engine)
    outs = d.run(a.id) if a.verb == "run" else d.run(max_items=a.max)
    for o in outs:
        print(o.line())
    if not outs:
        print("no auto-dispatchable items in the queue (auto and open)")
    return 0 if all(o.result == D.VERIFIED for o in outs) else 1


def _context(a) -> int:
    from . import features as F
    from . import rules as RL
    from .. import config as C
    files = [str(Path(f).resolve().relative_to(C.REPO_ROOT.resolve())) if Path(f).is_absolute() else f
             for f in a.files]
    text, pack = F.render_pack(C.REPO_ROOT, files)
    if a.list:
        print(text.split("\n=====", 1)[0])
        return 0
    print(text)
    sid = a.session or _env_session() or "manual"
    rec = RL.Receipts(C.REPO_ROOT, sid)
    for f in pack:
        rec.mark(f)
    print(f"\n(receipts recorded: session {sid}, {len(pack)} files)")
    return 0


def _models(a) -> int:
    """`models …`: arguments and printing only; logic in agents/modeltiers, modelprefs, modelcatalog, modelpanel."""
    from ..agents import modelcatalog as MC, modelpanel as PN, modelprefs as MP, modeltiers as MT
    from . import backlogdb as BD
    prefs = MP.ModelPrefs()
    mt = prefs.tiers

    def chain(order) -> str:
        return " → ".join(order) if order else "default"
    try:
        if a.verb == "show":
            t = mt.table()
            for n in sorted(t):
                print(f"{n:16} {t[n].model or '(empty)':20} effort={t[n].effort or '-'}")
            print(f"source: {mt.source}" + (f"  ⚠ {mt.note}" if mt.note else ""))
        elif a.verb == "set":
            old, new = MC.set_model(a.tier, model=a.model, effort=a.effort, actor="cli", catalog=MC.Catalog(prefs))
            print(f"{a.tier}: {old.model if old else '(new)'}/{old.effort if old else ''} → {new.model}/{new.effort} ({'value unchanged' if old == new else 'read back + audited'})")
        elif a.verb == "panel":
            view = PN.build(prefs=prefs)
            print(json.dumps(view, ensure_ascii=False, indent=1) if a.json else PN.render(view))
        elif a.verb in ("order", "reset"):
            old, new = prefs.set_order(a.level, a.engines.split(",") if a.verb == "order" else None, actor="cli")
            print(f"{MP.LEVELS[a.level].label}: {chain(old)} → {chain(new)} (read back; takes effect on the next call)")
        elif a.verb == "undo":
            got = prefs.undo(actor="cli")
            print(f"undone {got['key']}: {json.dumps(got['old'], ensure_ascii=False)} → {json.dumps(got['new'], ensure_ascii=False)}")
        elif a.verb == "log":
            for r in prefs.history(a.limit):
                print(f"{r['at']}  {r['by']:14} {r['key']:16} {json.dumps(r['old'], ensure_ascii=False)} → "
                      f"{json.dumps(r['new'], ensure_ascii=False)}")
        elif a.verb == "catalog":
            cat = MC.Catalog(prefs)
            for engine in MC.ENGINES:
                got = cat.get(engine, refresh=not a.cached)
                print(f"== {MP.ENGINE_LABELS[engine]} (fetched {got['fetched_at'] or '-'}){'  ⚠ ' + got['note'] if got['note'] else ''}")
                for m in MC.selectable(got["models"], engine):
                    print(f"  {m['id']:32} {'/'.join(m.get('efforts') or []) or '-'}")
        else:
            t = mt.table()                        # tiers missing on a DB read are initialized from the seed
            if mt.source != "db":
                raise MT.ModelTierError(f"DB unreadable ({mt.note or mt.source}); not writing")
            missing = sorted(set(MT.seed()) - mt.in_db)
            if missing:
                raise MT.ModelTierError(f"these tiers were not written to the DB: {', '.join(missing)}")
            for n in mt.seeded:
                print(f"written {n} = {t[n].model}/{t[n].effort}")
    except (MT.ModelTierError, MP.PrefError, BD.DbError) as e:
        print(f"⛔ {e}", file=sys.stderr)
        return 1
    return 0


def _findings(a) -> int:
    from . import backlogdb as BD
    from . import findings as FD
    from . import knowledge as K
    from .. import config as C
    st = FD.Store()
    try:
        if a.verb == "add":
            ft = a.feature or (FD.features_for(C.REPO_ROOT, a.file) or [FD.UNCLASSIFIED])[0]
            f = st.add(FD.Finding(title=a.title, feature=ft, phenomenon=a.phenomenon, root_cause=a.root_cause,
                                  category=a.category, invariant=a.invariant, guardrail=a.guardrail,
                                  evidence=a.evidence, status=a.status, backlog_id=a.backlog_id))
            print(f"{f.id} -> feature {f.feature} (read back)")
        elif a.verb == "list":
            for f in st.rows():
                if not a.feature or f.feature == a.feature:
                    print(f"{f.id}  {f.feature:18} {f.status:10} {f.title}")
        elif a.verb == "show":
            f = st.get(a.id)
            if f is None:
                print(f"⛔ no {a.id}")
                return 1
            print(json.dumps(FD._row(f), ensure_ascii=False, indent=1))
        elif a.verb == "for":
            rels = [str(Path(x).resolve().relative_to(C.REPO_ROOT.resolve())) if Path(x).is_absolute() else x for x in a.files]
            print(FD.note_for(C.REPO_ROOT, rels, st.rows()) or "(no past pitfalls for the matched features)")
        elif a.verb == "status":
            f = st.set_status(a.id, a.status)
            print(f"{f.id} → {f.status}")
        elif a.verb == "edit":
            f = st.edit(a.id, **{k: v for k, v in vars(a).items() if k in FD.EDITABLE and v is not None})
            print(f"{f.id} updated (feature {f.feature}, read back)")
        elif a.verb == "sync":
            print(f"cache: {len(st.rows())} rows")
        elif a.verb == "migrate":
            ks = K.Store()
            res = FD.migrate_knowledge(C.REPO_ROOT, ks.items(), st, execute=a.execute, remap=a.remap)
            print(f"pitfall cards {res['pitfall']}; {'migrated' if a.execute else 'to migrate'} {res['migrated']}; already migrated, skipped {res['skipped']}; "
                  f"no feature mapping {len(res['unclassified'])} (into _unclassified); other kinds indexed by feature: {sum(map(len, res['index'].values()))}"
                  + ("" if a.execute else " (no --execute, plan only)"))
        elif a.verb == "export":
            from ..sessions.archive import ssh_runner
            rows = st.rows()
            names = FD.export_snapshot(rows, ssh_runner("nas"))
            print(f"exported {len(rows)} rows -> nas:~/memory/personal/gideon/findings/ ({len(names)} files, read back identical)")
    except (FD.FindingError, BD.DbError) as e:
        print(f"⛔ {e}", file=sys.stderr)
        return 2
    finally:
        if st.warning:
            print(st.warning, file=sys.stderr)
    return 0


def _expert(a) -> int:
    from . import catalog_collect as CC
    from . import expertgate as EG
    from . import rules as RL
    from .. import config as C
    if a.verb == "check":
        # size caps (EG) + catalog coverage (CC: a new / changed expert must come with a collector; one rule only).
        problems = EG.budget_problems(C.REPO_ROOT) + CC.coverage_problems(C.REPO_ROOT)
        for p in problems:
            print("⛔ " + p)
        print(f"{len(problems)} problems")
        return 1 if problems else 0
    try:
        text, pack = EG.render_pack(C.REPO_ROOT, a.expert, a.capability)
    except EG.ExpertGateError as e:
        print(f"⛔ {e}", file=sys.stderr)
        return 1
    if a.list:
        print(text.split("\n=====", 1)[0])
        return 0
    print(text)
    sid = a.session or _env_session() or "manual"
    rec = RL.Receipts(C.REPO_ROOT, sid)
    for f in pack:
        rec.mark(f)
    print(f"\n(receipts recorded: session {sid}, {len(pack)} files)")
    return 0


def _usage(a) -> int:
    """`usage check`: thin wrapper, logic in `gideon.usagecards.problems`; additionally checks related knowledge cards exist in the DB (needs the DB, not in unit tests)."""
    from .. import config as C
    from .. import usagecards as U
    reg = C.load(C.REPO_ROOT / "config", check_handlers=False)
    errs = U.problems(reg)
    if not a.no_knowledge:
        from . import knowledge as K
        st = K.Store()
        try:
            have = {f"{c.expert}/{c.slug}" for c in st.items()}
        except K.KnowledgeError as e:
            have = None
            print(f"(knowledge DB unreadable, skipping related-knowledge check: {e})")
        if have is not None:
            for c in U.load().values():
                errs += [f"{c.id}: related knowledge {r} not in the knowledge DB" for r in c.knowledge if r not in have]
    for e in errs:
        print(e)
    caps = [c for c in reg.capabilities if c.status == "enabled"]
    print(f"{'✗' if errs else '✓'} usage cards: {len(caps)} enabled, {len(errs)} problems")
    return 1 if errs else 0


def _features(a) -> int:
    from . import features as F
    from .. import config as C
    root = C.REPO_ROOT
    cards: list = []
    try:
        cards = F.load_cards(root)
        if a.verb == "which":
            for f in a.files:
                print(f"{f}\t" + (", ".join(c.path for c in F.cards_for(cards, f)) or "(no card)"))
            return 0
        problems = [f"{c.path} exceeds {F.CARD_MAX_BYTES} bytes" for c in cards
                    if (root / c.path).stat().st_size > F.CARD_MAX_BYTES]
        allowed = F.allowed_uncovered(root)
        problems += [f"not covered by any card: {f}" for f in F.uncovered(root, cards) if f not in allowed]
        problems += [f"read pack over budget: {f} {n} bytes" for f, n in F.over_budget(root)]
        problems += F.unregistered_experts(cards, C.load(root / "config", check_handlers=False))
    except (F.FeatureError, C.ConfigError) as e:
        problems = [str(e)]
    for p in problems:
        print("⛔ " + p)
    near = F.near_budget(root) if not problems else []
    if near:
        print(f"⚠ read-pack headroom below 10%: {len(near)} files (largest {near[0][0]} {near[0][1]} bytes); slim the global layer before adding more global rules")
    print(f"{len(cards)} feature cards; {len(problems)} problems")
    return 1 if problems else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="gideon-dev")
    sub = ap.add_subparsers(dest="cmd", required=True)

    rp = sub.add_parser("relay", help="rate-limit relay: sleep until the limit resets, then --resume automatically")
    rsub = rp.add_subparsers(dest="verb", required=True)
    for verb in ("start", "run"):
        p = rsub.add_parser(verb)
        p.add_argument("--session")
        p.add_argument("--cwd", help="working dir for resume (default: the cwd in the session record)")
        p.add_argument("--config-dir", help="default CLAUDE_CONFIG_DIR or ~/.claude")
        p.add_argument("--prompt-file", help="custom resume prompt ({done_cmd}/{block_cmd} are substituted)")
        p.add_argument("--permission-mode", default="auto")
        p.add_argument("--nudge-idle-min", type=float, default=0.0,
                       help="nudge the session after it idles this many minutes (0 = only resume after rate limits / transient errors)")
        p.add_argument("--max-rounds", type=int, default=40)
        p.add_argument("--claude-bin", default="claude")
        p.add_argument("--agent", default="", help="pass --agent when resuming (for sessions started with --agent, e.g. gideon-dev)")
        p.add_argument("--engine", choices=("claude", "agy"), default="claude",
                       help="whose session to watch: claude (default) / agy (session id from ANTIGRAVITY_CONVERSATION_ID, resume with agy --conversation)")
        p.add_argument("--no-notify", action="store_true", help="don't push Bark at the end")
    for verb in ("status", "stop"):
        rsub.add_parser(verb).add_argument("--session")
    p = rsub.add_parser("done"); p.add_argument("--session"); p.add_argument("--note", default="")
    p = rsub.add_parser("block"); p.add_argument("--session"); p.add_argument("--reason", required=True)
    p = rsub.add_parser("clear", help="clear the done/block marker (before restarting the relay)"); p.add_argument("--session")

    gp = sub.add_parser("gen", help="generate .claude/agents etc. from config/*.toml")
    gp.add_argument("--check", action="store_true", help="check only, don't write; exit 1 on drift")
    sub.add_parser("status", help="overview of repo, generated files, relay, capabilities")
    sp = sub.add_parser("sessions", help="archive personal sessions to the NAS / find them")
    ssub = sp.add_subparsers(dest="verb", required=True)
    x = ssub.add_parser("sync", help="incrementally copy sessions opened under ~/Personal to nas:~/transcripts/personal (SHA256-verified)")
    x.add_argument("--dry-run", action="store_true")
    x = ssub.add_parser("find", help="find sessions by id / dir / title and print the resume command")
    x.add_argument("query")
    x.add_argument("--limit", type=int, default=20)
    x.add_argument("--no-body", action="store_true", help="match only id / dir / title, don't search bodies")
    x = ssub.add_parser("distill", help="distill knowledge-card candidates from the owner's messages in personal sessions (via runner, source session tagged, deduplicated)")
    x.add_argument("--limit", type=int, default=5, help="max sessions processed this round")
    x.add_argument("--dry-run", action="store_true")
    ssub.add_parser("candidates", help="list distilled knowledge-card candidates")
    swp = sub.add_parser("swscan", help="software upgrade and vulnerability scan: local Python env discovery + ownership + vuln matching (docs/design/swscan.md)")
    swp.add_argument("--home", default=None, help="scan root, default HOME")
    swp.add_argument("--json", action="store_true")
    swp.add_argument("--fleet", action="store_true", help="4-machine summary: scan each over ssh, write fleet.json, push new high-severity findings to Bark (daily swscan-fleet on server)")
    swp.add_argument("--global", dest="glob", action="store_true", help="global software scan (swscan-global card)")
    swp.add_argument("--fix", action="store_true", help="auto-remediate local high-severity findings (upgrade -> self-check -> roll back; only the matched security packages, docs/design/swscan.md)")
    swp.add_argument("--global-apply", dest="global_apply", action="store_true", help="actually apply minor upgrades for --global (pip remediation without --fix; used on rusty)")
    lp = sub.add_parser("logs", help="ship logs / records to the NAS: ship uploads, find locates by program id, check finds unregistered local files (docs/design/logship.md)")
    lsub = lp.add_subparsers(dest="verb", required=True)
    x = lsub.add_parser("ship", help="rsync local service logs (monthly) and files registered as records to nas:~/logs/gideon/<machine>/; counts only after verification (scheduled job logship-<machine>)")
    x.add_argument("--dry-run", action="store_true", help="only append the local spool and check registrations, no transfer")
    x = lsub.add_parser("find", help="locate logs by program id (or keyword): NAS dir, local original path, writer")
    x.add_argument("query")
    x.add_argument("--remote", action="store_true", help="also list existing files on the NAS via rsync --list-only")
    x = lsub.add_parser("prune", help="NAS records cleanup (units older than 2 years in logs / findings / transcripts / artifacts, docs/design/nasprune.md): dry run with a list by default")
    x.add_argument("--execute", action="store_true", help="really delete; also requires armed = true in config/nasprune.toml, otherwise still a dry run")
    x.add_argument("--retention-days", type=int, default=None, help="retention days (default: code constant; may not go below the floor)")
    x.add_argument("--base", default="", help="prefix dir on the NAS (only a rehearsal area for live verification; default empty = real dirs)")
    x.add_argument("--no-notify", action="store_true", help="don't push Bark (for manual runs)")
    lsub.add_parser("check", help="files in the local state dir not registered in config/records.toml; exit 1 if any")
    lsub.add_parser("readme", help="print the NAS README index (generated from the two registries)")
    kp = sub.add_parser("disk", help="Gideon local disk cleanup (docs/design/diskclean.md)")
    ksub = kp.add_subparsers(dest="verb", required=True)
    x = ksub.add_parser("clean", help="dispatch worktrees / allow-listed intermediate dirs and backups / old logs already shipped to the NAS: dry run with a list by default")
    x.add_argument("--execute", action="store_true", help="really delete; also requires armed = true in config/diskclean.toml")
    x.add_argument("--no-notify", action="store_true", help="don't push Bark (for manual runs)")
    sc = sub.add_parser("scratch", help="external-drive location (the main disk only holds software, docs/design/scratch.md): status probes / audit shows the main disk / sweep cleans leftovers")
    scsub = sc.add_subparsers(dest="verb", required=True)
    scsub.add_parser("status", help="is the location usable (mount / read-write probe with timeout); rc 1 if not")
    scsub.add_parser("audit", help="list Gideon-prefixed entries in the main disk's system temp dirs and top-level entries of the Gideon state dir")
    x = scsub.add_parser("sweep", help="clean leftover Gideon temp dirs on the main disk (empty test dirs / dead temp DBs / pytest base dirs / mutate copies): list only by default")
    x.add_argument("--apply", action="store_true", help="really delete (read back after)")
    gp = sub.add_parser("graph", help="LangGraph checkpoints (NAS PG gideon_graph): status / prune / selftest (docs/design/graph-checkpoint.md)")
    gsub = gp.add_subparsers(dest="verb", required=True)
    gsub.add_parser("status", help="thread counts per status in the registry + threads with checkpoints")
    x = gsub.add_parser("prune", help="delete checkpoints of threads done for N days (unfinished / awaiting decision never deleted); list only by default")
    x.add_argument("--days", type=int, default=None, help="≥1; default config/backlog.toml [graph].keep_done_days")
    x.add_argument("--execute", action="store_true", help="really delete (read back the remaining count)")
    x = gsub.add_parser("flowcheck", help="LangGraph gate false-positive rate: ledger stats + replay of what recent commits would hit")
    x.add_argument("--since", default="7 days ago", help="replay start (git --since syntax), default 7 days ago")
    x.add_argument("--rev", default="origin/main", help="which line to replay, default origin/main")
    x = gsub.add_parser("selftest", help="sample graph with interrupt on the real DB: kill the process → resume in a new one → trigger again, readback table")
    x.add_argument("--keep", action="store_true", help="keep the selftest thread (deleted after readback by default)")
    dp = sub.add_parser("dispatch", help="dispatch backlog items to gideon-dev sessions started in separate worktrees, one at a time (docs/design/dispatch.md)")
    dsub = dp.add_subparsers(dest="verb", required=True)
    dsub.add_parser("next")
    x = dsub.add_parser("status", help="dispatch status; on a non-dispatch host, read from the dispatch host over ssh")
    x.add_argument("--local", action="store_true", help="read only the local state dir, don't forward (move-to uses it to read the old host)")
    x.add_argument("--forwarded", action="store_true", help=argparse.SUPPRESS)
    dsub.add_parser("host", help="print the dispatch host (machines.toml dispatcher) and this machine's id")
    dsub.add_parser("export-state", help="for move-to: tar the local queue state (order / history / events / blocked / heal) to stdout")
    x = dsub.add_parser("move-to", help="run on the new dispatch host: move dispatch over from the old one (drain old → wait to stop → copy state → check config → read back and release)")
    x.add_argument("host", help="new dispatch host = this machine's id (machines.toml dispatcher must already name it)")
    x.add_argument("--from", dest="src", required=True, help="old dispatch host id (connected via its ssh alias)")
    x.add_argument("--wait-min", type=float, default=30, help="max minutes to wait while the old host is still dispatching (default 30; stops if exceeded, rerun later)")
    x = dsub.add_parser("coord", help="internal: coordinator operations forwarded over ssh from a non-dispatch host, run on the dispatch host, prints JSON")
    x.add_argument("op")
    x.add_argument("--args", default="{}", help="JSON arguments")
    x.add_argument("--forwarded", action="store_true", help=argparse.SUPPRESS)
    x = dsub.add_parser("clean", help="clean up worktrees left by failed verification (must be committed clean and merged into origin/main; never force-deletes)")
    x.add_argument("id")
    x = dsub.add_parser("unpark", help="manually confirm that a status=done item still marked blocked really "
                                       "landed (e.g. after a manual push) and release the protection mark; not verified, recorded in events.jsonl")
    x.add_argument("id")
    x.add_argument("--reason", required=True, help="how it was confirmed (e.g. \"pushed manually with git push, landed verified\")")
    x = dsub.add_parser("tick", help="for the scheduler: not running, auto items present, enough memory, an account available, cross-machine lock free -> start the queue in the background")
    x.add_argument("--max", type=int, default=5, help="max items the started queue dispatches")
    for verb, h in (("pause", "pause dispatching (= drain on the dispatch host; forwarded over ssh from other hosts)"), ("resume", "resume dispatching (= drain --off on the dispatch host)")):
        dsub.add_parser(verb, help=h).add_argument("--forwarded", action="store_true", help=argparse.SUPPRESS)
    dsub.add_parser("heal", help="show the self-heal ledger: failure identities / items in backoff / pending summaries")
    x = dsub.add_parser("order", help="show / set the manual dispatch order (order.txt). No ids = show only")
    x.add_argument("ids", nargs="*", help="item ids in order; once written, next follows this order and named items need not be auto; none = show only")
    x.add_argument("--clear", action="store_true", help="clear the manual order")
    x.add_argument("--forwarded", action="store_true", help=argparse.SUPPRESS)
    x = dsub.add_parser("drain", help="drain: the queue stops after the current item and tick no longer starts it (--off to release)")
    x.add_argument("--off", action="store_true")
    x.add_argument("--note", default="")
    for verb in ("run", "queue", "start"):
        x = dsub.add_parser(verb)
        if verb == "run":
            x.add_argument("id")
        elif verb == "start":
            x.add_argument("id", nargs="?", default="")
            x.add_argument("--queue", action="store_true", help="dispatch auto items from the queue (none named)")
        if verb != "run":
            x.add_argument("--max", type=int, default=5, help="max items (one by one; the next only after the previous passes verification)")
        x.add_argument("--nudge-idle-min", type=float, default=20.0)
        x.add_argument("--max-rounds", type=int, default=40)
        x.add_argument("--claude-bin", default="claude")
        x.add_argument("--config-dir", default="")
        x.add_argument("--auth", choices=("login", "managed"), default="",
                       help="Claude account: managed = account managed from the NAS source of truth (server default), login = the account logged in via config-dir (default elsewhere)")
        x.add_argument("--engine", choices=("auto", "agy", "codex", "claude"), default="",
                       help="engine for the session: auto (default; claude → agy → codex before month end, agy → codex → claude after; switches on quota)"
                            " / agy / codex / claude; default from env GIDEON_DEV_ENGINE (docs/design/agy-dev.md)")
        x.add_argument("--no-notify", action="store_true")
    bp = sub.add_parser("backlog", help="Gideon backlog (separate from work backlogs; source of truth = the NAS gideon DB, planning/backlog/ is a cache)")
    bsub = bp.add_subparsers(dest="verb", required=True)
    x = bsub.add_parser("add")
    x.add_argument("--title", required=True)
    x.add_argument("--kind", default="feature")
    x.add_argument("--priority", default="P2")
    x.add_argument("--expert", default="gideon-dev")
    x.add_argument("--feature", default="", help="related phase, e.g. PA-005")
    x.add_argument("--card", action="append", default=[], help="attached feature card id (docs/features/<id>.md), repeatable")
    x.add_argument("--accept", action="append", default=[], help="acceptance criterion, repeatable")
    x.add_argument("--note", default="")
    x.add_argument("--auto", action="store_true", help="doesn't need the owner present; dispatch queue may dispatch it automatically")
    x.add_argument("--depends-on", action="append", default=[], dest="depends_on",
                   help="ids of items this depends on (repeatable); not dispatched until dependencies are done; dependencies "
                        "blocked/dropped mark it blocked too — commonly used to wire up the half an intake failed to create")
    x.add_argument("--distinct", action="append", default=[],
                   help="the item found as duplicate really is something else: give its id (repeatable) to not merge into it")
    x = bsub.add_parser("search", help="search open backlog items by keyword / id (full title + id; for checking duplicates before creating)")
    x.add_argument("query", nargs="+")
    x.add_argument("--with-done", action="store_true", help="include recently done ones")
    x = bsub.add_parser("intake", help="split a one-sentence request into items automatically: by ownership into "
                                       "a code change (gideon-dev) + a config change (domain expert) with a dependency")
    x.add_argument("text", help="the owner's one-sentence request, e.g. \"add X to HA\"")
    x.add_argument("--priority", default="P2")
    x = bsub.add_parser("list")
    x.add_argument("--status", default="", help="comma-separated; default = open,doing,blocked")
    x.add_argument("--expert", default="")
    x.add_argument("--all", action="store_true")
    x = bsub.add_parser("show")
    x.add_argument("id")
    for verb in ("start", "block", "drop", "note", "reopen", "auto", "manual", "cards", "prioritize"):
        x = bsub.add_parser(verb)
        x.add_argument("id")
        x.add_argument("--text", default="", help={"cards": "comma-separated feature card ids, replaces all", "prioritize": "P0..P3"}.get(verb))
        if verb in ("block", "note"):
            x.add_argument("--until", default="", help="machine criterion for awaiting a live test: 'cap=<capability> [actor=…] [principal=feishu]' "
                                                       "or 'run=\"<read-only capability> k=v\" expect=<substring>'; backlog unblock checks daily")
    x = bsub.add_parser("recast", help="change an item's kind / expert (set wrong at creation); status / evidence unchanged")
    x.add_argument("id")
    x.add_argument("--kind", default="")
    x.add_argument("--expert", default="")
    x.add_argument("--text", default="", help="why (optional; the new kind/expert is recorded automatically by default)")
    x = bsub.add_parser("done")
    x.add_argument("id")
    x.add_argument("--evidence", required=True)
    x = bsub.add_parser("unblock", help="stuck items unblock themselves: reopen when dependencies are done, check live-test criteria, remind after 7 days (docs/design/backlog-unblock.md)")
    x.add_argument("--execute", action="store_true", help="really write the backlog / push Alex (default: list only)")
    x = bsub.add_parser("defer", help="after 3 dev-review rounds, attach this branch's remaining blockers to a follow-up item to allow done (without --blocker = list numbers)")
    x.add_argument("id", help="id of the follow-up item taking them over (must exist and not be done / dropped)")
    x.add_argument("--blocker", default="", help="comma-separated blocker numbers (from 1) or all")
    bsub.add_parser("sync", help="flush the local outbox and refresh the local cache")
    x = bsub.add_parser("db", help="backlog DB ops: status / migrate / import / compare")
    x.add_argument("action", choices=("status", "migrate", "import", "compare"))
    x.add_argument("--execute", action="store_true", help="really run migrate / import (default: plan only)")

    kp = sub.add_parser("knowledge", help="knowledge cards (source of truth: the NAS gideon DB; knowledge/<expert>/<slug>.md is a local cache)")
    ksub = kp.add_subparsers(dest="verb", required=True)
    x = ksub.add_parser("add")
    for f in ("--expert", "--slug", "--kind", "--title", "--summary"):
        x.add_argument(f, required=True)
    x.add_argument("--tag", action="append", default=[])
    x.add_argument("--body-file", default="", help="body markdown file (default: a template skeleton, fill it later with update)")
    x = ksub.add_parser("update", help="change an existing card (update if present, never create; only the given fields)")
    x.add_argument("--expert", required=True)
    x.add_argument("--slug", required=True)
    x.add_argument("--kind", default=None)
    x.add_argument("--title", default=None)
    x.add_argument("--summary", default=None)
    x.add_argument("--tag", action="append", default=None, help="if given, replaces all tags")
    x.add_argument("--body-file", default="", help="body markdown file (if given, replaces the whole body)")
    x = ksub.add_parser("recall")
    x.add_argument("query", nargs="+")
    x.add_argument("--expert", default="")
    x.add_argument("--top", type=int, default=5)
    x.add_argument("--no-embed", action="store_true", help="keywords only, no embeddings call")
    x = ksub.add_parser("list")
    x.add_argument("--expert", default="")
    ksub.add_parser("sync", help="flush the local outbox and refresh the local cache")
    x = ksub.add_parser("db", help="knowledge DB ops: status / import / compare (tables are created by backlog db migrate)")
    x.add_argument("action", choices=("status", "import", "compare"))
    x.add_argument("--execute", action="store_true", help="really run import (default: plan only)")

    mp = sub.add_parser("mutate", help="mutation probe: break the code and confirm the test goes red")
    mp.add_argument("--file", required=True)
    mp.add_argument("--find", required=True)
    mp.add_argument("--replace", required=True)
    mp.add_argument("--test", required=True)

    cp = sub.add_parser("commit-check", help="commit gate (called by githooks/commit-msg)")
    cp.add_argument("--msg-file", required=True)

    rvp = sub.add_parser("review", help="run one adversarial review of a diff (tier chosen via runner); verdict saved to .rules-gate/review/")
    rvp.add_argument("--base", default="", help="default: review the index if anything is staged, else merge-base with origin/main..HEAD")
    rvp.add_argument("--all-batches", action="store_true",
                     help="when the diff exceeds the batch limit (big migrations), review all batches without limit; one model call each")

    dp = sub.add_parser("doctor", help="gideon-doctor self-learning expert: list / show / ledger / run / trigger, see docs/design/doctor.md")
    dp.add_argument("rest", nargs=argparse.REMAINDER)

    fp = sub.add_parser("findings", help="pitfall findings (NAS gideon.finding, indexed by feature card): add / list / show / for / status / migrate / export")
    fsub = fp.add_subparsers(dest="verb", required=True)
    x = fsub.add_parser("add")
    x.add_argument("--title", required=True)
    x.add_argument("--feature", default="", help="feature card id; default computed from --file; neither = _unclassified")
    x.add_argument("--file", action="append", default=[], help="file where the pitfall occurred (deterministically maps to a feature card id)")
    for k in ("phenomenon", "root-cause", "category", "invariant", "guardrail", "evidence", "backlog-id"):
        x.add_argument("--" + k, default="")
    x.add_argument("--status", default="verified", choices=("verified", "hypothesis"))
    x = fsub.add_parser("list"); x.add_argument("--feature", default="")
    x = fsub.add_parser("show"); x.add_argument("id")
    x = fsub.add_parser("for", help="past pitfalls of the features matching these files (= what the hook injects)"); x.add_argument("files", nargs="+")
    x = fsub.add_parser("status"); x.add_argument("id"); x.add_argument("status", choices=("verified", "hypothesis"))
    x = fsub.add_parser("migrate", help="knowledge cards -> findings / feature index (idempotent)"); x.add_argument("--execute", action="store_true")
    x.add_argument("--remap", action="store_true", help="re-attach already migrated ones by the current mapping (overwrites manually edited features)")
    x = fsub.add_parser("edit", help="change fields of a registered finding"); x.add_argument("id")
    for k in ("feature", "category", "invariant", "guardrail", "evidence", "root-cause", "phenomenon", "title", "status", "backlog-id"):
        x.add_argument("--" + k, default=None)
    fsub.add_parser("sync", help="refresh the local cache from the DB (hooks read it)")
    fsub.add_parser("export", help="export a per-feature snapshot page to the NAS ~/memory/personal/gideon/findings/ and read back (nightly)")

    mp = sub.add_parser("models", help="cloud model choice (NAS; effective on the next call): panel / change model / change order / undo / catalog (docs/design/model-panel.md)")
    msub = mp.add_subparsers(dest="verb", required=True)
    msub.add_parser("show", help="list all tiers and the data source (db / cache / seed)")
    x = msub.add_parser("set", help="change a tier's model (only ones really in the catalog; read back after write, audited, one push to the owner)")
    x.add_argument("tier", help="e.g. codex.default / codex.review / claude.review")
    x.add_argument("--model")
    x.add_argument("--effort")
    x = msub.add_parser("panel", help="which model order each tier and feature uses now")
    x.add_argument("--json", action="store_true")
    x = msub.add_parser("order", help="change a tier's engine order (engines may be removed; ⛔ leaving none)")
    x.add_argument("level", help="default / review / code_review / dev / ops / doctor")
    x.add_argument("engines", help="comma-separated, e.g. claude,agy,codex")
    x = msub.add_parser("reset", help="restore a tier's default order")
    x.add_argument("level")
    msub.add_parser("undo", help="undo the last change (order or model; repeat to go further back)")
    x = msub.add_parser("log", help="recent changes: who / when / from what to what")
    x.add_argument("--limit", type=int, default=20)
    x = msub.add_parser("catalog", help="models each engine offers now (fetched live and stored)")
    x.add_argument("--cached", action="store_true", help="don't fetch, show the last stored list")
    msub.add_parser("seed", help="initialize DB tiers that are missing from config/models.toml (existing ones untouched; a DB read does this anyway)")

    lp = sub.add_parser("landed", help="landing check: is the commit on origin/<branch> (rc 0 yes / 1 no / 2 undecidable)")
    lp.add_argument("revs", nargs="*", default=["HEAD"])
    lp.add_argument("--branch", default="main")
    lp.add_argument("--no-fetch", action="store_true", help="don't fetch first (trust the local origin/<branch> only)")
    lp.add_argument("--json", action="store_true")
    hp2 = sub.add_parser("push-hold", help="\"don't push yet\" commits: pre-push blocks pushes that would carry them to origin")
    hsub = hp2.add_subparsers(dest="verb", required=True)
    x = hsub.add_parser("set"); x.add_argument("rev", nargs="?", default="HEAD"); x.add_argument("--reason", required=True)
    x = hsub.add_parser("clear"); x.add_argument("rev"); x.add_argument("--reason", required=True)
    x = hsub.add_parser("list"); x.add_argument("--all", action="store_true", help="include released history")
    sub.add_parser("prepush", help="called by githooks/pre-push: hold gate -> per-machine serial lock -> full test suite (stdin = ref list from git)")
    gp = sub.add_parser("gate", help="gate self-hardening trio (gatecheck.py): exemption / rule-strength / fixture-list ratchets")
    gsub = gp.add_subparsers(dest="verb", required=True)
    gsub.add_parser("check", help="check the three ratchets manually (prepush runs this automatically; this is the shortcut without git push)")
    gsub.add_parser("list", help="gate table (config/gates.toml): checks per gate, counts / lines, reconciled (gates.py)")
    x = gsub.add_parser("replay", help="replay the deny ledger against current criteria: is what should be blocked still blocked")
    x.add_argument("--ledger", action="append", default=[], help="ledger dir (repeatable; default this repo's deny ledger dir)")
    x.add_argument("--month", default="", help="replay only this month (e.g. 2026-12)")
    x.add_argument("--strict", action="store_true", help="rc 1 if anything is allowed")

    dp = sub.add_parser("deploy", help="install the scheduled jobs this machine should run per config/services.toml")
    dp.add_argument("verb", choices=["plan", "apply", "check", "audit", "autosync", "env-check", "reload", "restart-idle",
                                     "stagger"])
    dp.add_argument("sid", nargs="?", help="restart-idle only: pm2 service id (wait until it has no work in progress, then restart)")
    dp.add_argument("--wait-sec", type=float, default=600, help="restart-idle only: max wait")
    dp.add_argument("--since", help="apply only: after autosync pulls new commits, pass the previous commit sha "
                                     "to also handle resident components whose code changed in this pull (pm2 restart / drain the dispatch queue to swap code)")
    dp.add_argument("--crontab", help="stagger only: replay this crontab file as \"before\" (default: read crontab -l)")

    flp = sub.add_parser("fleet", help="capability snapshot of the dev_clone machines in machines.toml: "
                                       "measured python/venv/psql/adb/claude/codex + ssh reachability; check before writing code")
    flsub = flp.add_subparsers(dest="verb", required=True)
    flsub.add_parser("probe", help="probe for real (local checks directly; other machines with an ssh alias over a real connection), merge with the repo snapshot and write it")
    flsub.add_parser("show", help="print the existing repo snapshot only, no probing")

    chp = sub.add_parser("codex-hooks", help="trust status of this repo's .codex/hooks.json in the local Codex: "
                                             "asks codex app-server hooks/list for real instead of guessing hashes")
    chsub = chp.add_subparsers(dest="verb", required=True)
    x = chsub.add_parser("status", help="human-readable report: trustStatus per hook, with pasteable fix TOML when untrusted")
    x.add_argument("--cwd", help="default: this repo's root")
    x.add_argument("--session", action="store_true",
                   help="check the dispatch session dir: build a throwaway CODEX_HOME the way dispatch does, trust, read back, delete")
    x = chsub.add_parser("oneline", help="one-line machine-readable status (embedded by fleet probe)")
    x.add_argument("--cwd", help="default: this repo's root")
    x.add_argument("--session", action="store_true", help="like status --session, one line only (fleet's codex_session_hooks)")

    from .catalog_collect import PREFIX as CATALOG_EXPERTS      # choices live in one place; experts with new collectors follow automatically
    ctp = sub.add_parser("catalog", help="expert capability catalog: rerun collectors; query / search via `bin/gideon catalog`")
    ctsub = ctp.add_subparsers(dest="verb", required=True)
    x = ctsub.add_parser("refresh", help="run one expert's collector for real (HA reads the official list + real HA config_entries, "
                                         "NAS reads the real synopkg list, phone reads real adb…) and swap the whole section into gideon.catalog_item")
    x.add_argument("--expert", required=True, choices=sorted(CATALOG_EXPERTS) + ["all"])
    x = ctsub.add_parser("status", help="item count and last check time per expert catalog")

    x = sub.add_parser("health", help="service \"time since last success\" watch (svchealth.py): stamp records one run / check finds overdue ones and pushes Bark")
    hsub3 = x.add_subparsers(dest="verb", required=True)
    y = hsub3.add_parser("stamp", help="called automatically after cron / launchd commands (generated by deploy); records this run's exit code")
    y.add_argument("id"); y.add_argument("rc", type=int)
    y = hsub3.add_parser("check", help="registered local services silent longer than max_silence; overdue -> one push via the executor's notify.owner_push")
    y.add_argument("--dry-run", action="store_true", help="look only: no push, no push record")

    hp = sub.add_parser("hook", help="Claude Code hook entry (wired in .claude/settings.json)")
    from .hookrecovery import EVENTS as HOOK_EVENTS
    hp.add_argument("event", choices=list(HOOK_EVENTS))
    x = sub.add_parser("context", help="assemble the read pack (rules + feature cards) before changing these files, for Qwen etc. to read at once; --session records receipts")
    x.add_argument("--files", nargs="+", required=True)
    x.add_argument("--session", help="session id for receipts; default GIDEON_SESSION / CLAUDE_CODE_SESSION_ID")
    x.add_argument("--list", action="store_true", help="list files, bytes and budget only; no body, no receipts")
    up = sub.add_parser("usage", help="runtime capability usage cards (docs/usage/, read by the bot)")
    usub = up.add_subparsers(dest="verb", required=True)
    x = usub.add_parser("check", help="enabled capabilities missing cards / bad format / too long / related knowledge card missing; exit 1 on problems")
    x.add_argument("--no-knowledge", action="store_true", help="don't check related knowledge cards against the DB")
    fp = sub.add_parser("features", help="feature cards: coverage, reading budget, which card governs a file")
    fsub = fp.add_subparsers(dest="verb", required=True)
    fsub.add_parser("check", help="card format, uncovered code files, over-budget files")
    x = fsub.add_parser("which", help="which card each of these files belongs to")
    x.add_argument("files", nargs="+")
    ep = sub.add_parser("expert", help="expert required-reading hard gate: index pack + capability usage docs; Codex/Qwen record receipts this way")
    esub = ep.add_subparsers(dest="verb", required=True)
    x = esub.add_parser("context", help="print an expert's (+ optionally a capability's) read pack and record receipts; Claude may also Read .claude/agents/<id>.md directly")
    x.add_argument("--expert", required=True)
    x.add_argument("--capability", help="also read this capability's usage doc (feature card)")
    x.add_argument("--session", help="default GIDEON_SESSION / CLAUDE_CODE_SESSION_ID")
    x.add_argument("--list", action="store_true", help="list files only; no body, no receipts")
    esub.add_parser("check", help="size caps of the 7 experts' (mode=specialist) index packs / knowledge cards / capability usage docs + "
                                   "catalog collector coverage (registered? entries fresh enough?)")
    rp2 = sub.add_parser("rules", help="development rules (shared by Claude / Codex / Qwen)")
    rsub2 = rp2.add_subparsers(dest="verb", required=True)
    x = rsub2.add_parser("gen", help="generate rules/INDEX.md and the AGENTS.md rules section")
    x.add_argument("--check", action="store_true")
    x = rsub2.add_parser("context", help="which rules must be read before writing these files")
    x.add_argument("--files", nargs="+", required=True)
    x = rsub2.add_parser("read", help="print full rule texts and record receipts (for Codex / Qwen; Claude may use Read)")
    x.add_argument("--session", required=True)
    x.add_argument("files", nargs="*", help="files to read; none = all global rules + AGENTS.md + REVIEW_GUIDE.md")

    qp = sub.add_parser("quota", help="read-only: the session's current state and rate-limit reset time")
    qp.add_argument("--session")
    qp.add_argument("--config-dir")

    ak = sub.add_parser("ask", help="let an expert session do one task (writes / ssh blocked by domaingate.py should be delegated this way, see docs/design/ask.md)")
    ak.add_argument("expert", help="expert id (registered in config/experts.toml, e.g. gideon-calendar)")
    ak.add_argument("--task-file", required=True, help="task description file (passed verbatim to the expert session)")
    ak.add_argument("--timeout", type=int, default=600)
    ak.add_argument("--claude-bin", default="claude")
    ak.add_argument("--engine", choices=("auto", "agy", "claude"), default="",
                    help="auto (default; claude first before month end, agy first after) / agy / claude; default from env GIDEON_DEV_ENGINE")

    pl = sub.add_parser("pool", help="account pool (via the MCP interface): pick / model order / board / retirement schedule")
    plsub = pl.add_subparsers(dest="verb", required=True)
    x = plsub.add_parser("pick", help="ask the pool for an account using the call-site order generated from the tier table (public fields only, never prints tokens; returned at once, no quota held)")
    x.add_argument("--site", required=True, help="call site (e.g. gideon/dispatch / gideon/claude)")
    x.add_argument("--category", default="default")
    x.add_argument("--size", default="")
    x.add_argument("--task-id", default="")
    x.add_argument("--avoid", action="append", default=[])
    x = plsub.add_parser("order-show", help="show a call site's current model order (generated from the tier table; change with models set)")
    x.add_argument("--site", default="")
    x.add_argument("--category", default="")
    plsub.add_parser("board", help="print the pool quota board read-only (pool MCP interface pool_status board)")
    x = plsub.add_parser("retire", help="schedule / cancel / show account retirement times in the pool (registry_set_retire; scheduling needs owner confirmation)")
    x.add_argument("--tool", choices=("claude", "codex"), default="")
    x.add_argument("--name", default="", help="account name; * = all of this engine")
    x.add_argument("--at", default="", help="ISO-8601 with offset, e.g. 2027-01-01T00:00:00-07:00 (default: only list current state)")
    x.add_argument("--reason", default="")
    x.add_argument("--clear", action="store_true", help="cancel this retirement schedule")
    x.add_argument("--confirm", default="", help="confirmation string the pool requires (from the owner)")
    x = plsub.add_parser("reap", help="check and release orphaned in-flight pool tickets whose issuing process died")
    x.add_argument("--dry-run", action="store_true", help="look only, close nothing")

    from ..agents import mbcli
    mbcli.add_parser(sub)

    return ap


def _embedder():
    from . import embed as E
    return E.http_embedder()


def _pool_pick(a) -> int:
    """`pool pick`: one `flow_start` pick in call-site order, print public fields, return it unused at once (⛔ holding quota, ⛔ printing env / tokens)."""
    from ..agents import poolclient as PC, poolflow as PF, poolpick as PP
    cands = PP.order_for(a.site, a.category)
    if not cands:
        print(json.dumps({"kind": "undefined", "site": PP.site_key(a.site, a.category)}, ensure_ascii=False))
        return 78
    key = PP.site_key(a.site, a.category)
    orders = {"version": 1, "sites": {key: {"chain": [c.text() for c in cands], "by": "gideon", "at": "2026-12-06T00:00:00Z"}}}
    step = PF.Flow().start(site=a.site, category=a.category, task_id=a.task_id, orders=orders, size=a.size, avoid=tuple(a.avoid))
    out = {"kind": step.kind, "flow": step.flow, "ticket": step.ticket, "account": step.account, "tier": step.tier,
           "model": step.model, "effort": step.effort, "until": step.until, "reasons": step.reasons, "why": step.why}
    if step.is_ticket:
        PC.send_or_spool("flow_report", {"flow": step.flow, "ticket": step.ticket, "outcome": "failed", "cost_usd": 0})
    elif step.kind == PF.WAIT:
        PC.send_or_spool("flow_report", {"flow": step.flow, "outcome": "abandon"})
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return {PF.WAIT: 75, PF.UNDEFINED: 78}.get(step.kind, 0 if step.is_ticket else 1)


def main(argv=None) -> int:
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.cmd == "gen":
        from . import gen
        changed = gen.generate(check=a.check)
        for p in changed:
            print(("drift " if a.check else "generated ") + str(p))
        return 1 if (a.check and changed) else 0
    if a.cmd == "sessions":
        from ..sessions import cli as S
        if a.verb == "sync":
            return S.cmd_sync(a.dry_run)
        if a.verb == "distill":
            return S.cmd_distill(a.limit, a.dry_run)
        if a.verb == "candidates":
            return S.cmd_candidates()
        return S.cmd_find(a.query, a.limit, not a.no_body)
    if a.cmd == "swscan" and a.fleet:
        from . import swscan_fleet as SF
        from . import swscan_handoff as SH
        from .. import notifyclient
        frep = SF.run_fleet(handoff=lambda hosts, cfg, now: SH.run_handoffs(hosts, cfg, now=now, push=notifyclient.push))
        print(json.dumps(frep, ensure_ascii=False, indent=1) if a.json else SF.summarize(frep))
        return 0 if SF.ok_overall(frep) else 1
    if a.cmd == "swscan":
        from . import swscan as SW
        rep = SW.scan(Path(a.home) if a.home else Path.home(), get=SW.live_get())
        from ..hostid import host_id
        from .swscan_fleet import annotate_local_apt
        annotate_local_apt(host_id(), rep)   # write into the finding who upgrades apt security packages, ⛔ printing the internal `_uu` as is
        if a.fix:
            from . import swscan_fix as FX
            from ..hostid import host_id
            cfg = SW.load_config()
            rep["fix"] = FX.fix_local(host_id(), rep, cfg, recheck=FX.default_recheck(cfg))
        if a.glob:
            from . import swscan_global as GL
            from ..hostid import host_id
            rep["global"] = GL.run_global(host_id(), SW.load_config(), apply=a.fix or a.global_apply)
        print(json.dumps(rep, ensure_ascii=False, indent=1) if a.json else SW.summarize(rep))
        return 1 if (SW.severe(rep) or rep["bad_sources"]) else 0
    if a.cmd == "disk":
        return _disk_clean(a)
    if a.cmd == "scratch":
        return _scratch(a)
    if a.cmd == "graph":
        return _graph(a)
    if a.cmd == "logs":
        from . import logship as L
        if a.verb == "readme":
            print(L.readme_text(), end="")
            return 0
        if a.verb == "check":
            from ..hostid import host_id
            bad = L.unregistered_on_disk(L.load_records(), host_id())
            for b in bad:
                print("not registered: " + b)
            return 1 if bad else 0
        if a.verb == "prune":
            return _logs_prune(a)
        if a.verb == "find":
            rows = L.find(a.query)
            for r in rows:
                print(json.dumps(r, ensure_ascii=False, indent=1))
                if a.remote:
                    print(L.list_remote(r))
            return 0 if rows else 1
        rep = L.ship(dry_run=a.dry_run)
        print(json.dumps(rep.as_dict(), ensure_ascii=False, indent=1))
        return 0 if rep.ok else 1
    if a.cmd == "mistakebook":
        from ..agents import mbcli
        return mbcli.main(a, list(sys.argv[1:] if argv is None else argv))
    if a.cmd == "pool":
        from ..agents import poolpick as PP
        if a.verb == "order-show":
            if a.site:
                cands = PP.order_for(a.site, a.category)
                out = {"site": PP.site_key(a.site, a.category),
                       "chain": [c.text() for c in cands] if cands else None}
            else:
                out = PP.load_table()
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0
        if a.verb == "board":
            from ..agents import poolclient
            print(json.dumps(poolclient.board(), ensure_ascii=False, indent=1))
            return 0
        if a.verb == "reap":
            from ..agents import poolflow as PF          # pool flow tickets: ones whose issuing process died are reported to the pool as failed
            res = PF.reap_orphans(dry_run=a.dry_run)
            print(json.dumps(res, ensure_ascii=False, indent=1))
            return 1 if res["errors"] else 0
        if a.verb == "retire":
            from ..agents import poolclient as PC
            if not (a.tool and a.name):
                print(json.dumps(PC.account_list(), ensure_ascii=False, indent=1))
                return 0
            if not (a.at or a.clear):                  # a name without an action = no write (⛔ calling a write tool with empty args: how the pool reads a missing at is unclear)
                print("⛔ pool retire: to schedule pass --at <time with offset>, to cancel pass --clear; to only list, omit --tool / --name", file=sys.stderr)
                return 2
            args = {"tool": a.tool, "name": a.name, "at": a.at or None, "reason": a.reason or None, "by": "gideon-dev",
                    "clear": True if a.clear else None, "confirm": a.confirm or None}
            try:
                out = PC.call("registry_set_retire", args)
            except PC.PoolError as e:
                print(f"⛔ pool retire: the pool didn't take it ({type(e).__name__}: {str(e)[:200]})", file=sys.stderr)
                return 1
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0 if isinstance(out, dict) and out.get("rc", 0) == 0 else 1
        if a.verb == "pick":
            return _pool_pick(a)
        return 2
    if a.cmd == "dispatch":
        return _dispatch(a)
    if a.cmd == "backlog":
        from . import backlog as B
        try:
            bl = B.Backlog()
            if a.verb == "add":
                bad = _unknown_cards(a.card)
                if bad:
                    raise B.BacklogError(f"no such feature cards (docs/features/<id>.md missing): {', '.join(bad)}")
                from ..coord import filing
                it = filing.file(bl, a.title, kind=a.kind, priority=a.priority, expert=a.expert, feature=a.feature,
                                 cards=a.card, acceptance=a.accept, notes=a.note, auto=a.auto,
                                 depends_on=a.depends_on, exclude=a.distinct)
                where = f"{B.DIR}/{it.id}.toml (remember to commit)" if bl.db is None else "backlog DB (no commit needed)"
                if it.created:
                    print(f"created {it.id}: {it.title}  -> {where}")
                    if it.also():
                        print(it.also())
                else:
                    print(f"nothing created. {it.reused()}\nIf it really is something else: the same command plus --distinct {it.id} "
                          "(--card / --depends-on were not attached to the existing item)")
            elif a.verb == "search":
                from ..coord import ops
                try:
                    print(ops.search(bl, " ".join(a.query), with_done=a.with_done)["text"])
                except ops.CoordError as e:
                    raise B.BacklogError(str(e)) from None
            elif a.verb == "intake":
                from . import intake as IN
                res = IN.intake(a.text, bl=bl, priority=a.priority)
                print(res.detail)
                if res.candidates:
                    print(f"candidate experts: {', '.join(res.candidates)}", file=sys.stderr)
                if res.route_summary:
                    print(f"split model: {res.route_summary}", file=sys.stderr)
                return 0 if res.ok else 2
            elif a.verb == "list":
                sts = set(B.STATUSES) if a.all else set((a.status or "open,doing,blocked").split(","))
                for it in sorted(bl.items(), key=lambda i: (B.PRIORITIES.index(i.priority), i.created)):
                    if it.status in sts and (not a.expert or it.expert == a.expert):
                        print(f"{it.id}  {it.priority} {it.status:7} {'auto' if it.auto else '    '} {it.expert:16} {it.title}")
            elif a.verb == "show":
                print(B.dumps(bl.get(a.id)))
            elif a.verb == "done" and (ext := _ext_done_root(bl.get(a.id))) is not None:
                # external repo item closed in that repo's worktree: commit ids / HEAD checked against that repo's origin/main, knowledge receipt against its files;
                # Gideon's dev-review / findings / diagram receipts only apply to the Gideon repo
                from . import extrepo as EX
                from .backlogdedup import unseen_problem      # requirements merged in after work started must be accounted for (internal items: unblock.done_gates)
                bad, ev, remapped = EX.done_gates(ext[0], ext[1], a.evidence)
                bad = unseen_problem(bl.get(a.id), a.evidence) or bad
                if bad:
                    print(f"⛔ done rejected: {bad}", file=sys.stderr)
                    return 2
                for old, new in remapped.items():
                    print(f"commit {old} is from before the rebase; evidence now has {new[:12]} on origin/main", file=sys.stderr)
                print(bl.transition(a.id, "done", ev).id, "→ done")
            elif a.verb == "done":
                from . import review as RV
                from .. import config as C
                bad, rel = RV.done_gate(C.REPO_ROOT, bl.get(a.id).id)   # prefix -> full id; self-reference compares correctly only then
                if bad:
                    print(f"⛔ done refused: {bad}", file=sys.stderr)
                    return 2
                from . import unblock as UB        # finding receipt → commit in main → diagram receipt,
                cur = bl.get(a.id)                 # shared with backlog unblock's automatic close
                bad, ev, remapped = UB.done_gates(C.REPO_ROOT, cur, a.evidence)
                if bad:
                    print(f"⛔ done rejected: {bad}", file=sys.stderr)
                    return 2
                for old, new in remapped.items():
                    print(f"commit {old} is from before the rebase; evidence now has {new[:12]} on origin/main", file=sys.stderr)
                print(bl.transition(a.id, "done", ev + (f";{rel}" if rel else "")).id, "→ done")
            elif a.verb == "defer":           # blockers left after dev-review round 3 -> follow-up item
                from . import review as RV
                from .. import config as C
                if not a.blocker:
                    for i, b in enumerate(RV.list_blockers(C.REPO_ROOT), 1):
                        print(f"{i}. [{b['severity']}] {b.get('file', '?')}:{b.get('summary', '')}"
                              + (f" → {b['deferred_to']}" if b.get("deferred_to") else ""))
                    return 0
                fid = bl.get(a.id).id         # prefix -> full id
                try:                          # validate first -> record a note on the follow-up and read it back from the source of truth (stop if not persisted; no half links) -> then write the link
                    picked = RV.defer_blockers(C.REPO_ROOT, fid, a.blocker, apply=False)
                    note = f"taking over dev-review leftovers of branch {RV.current_branch(C.REPO_ROOT)}: " + "; ".join(
                        f"[{b['severity']}] {b.get('file', '?')}:{b.get('summary', '')}" for b in picked)
                    bl.transition(fid, "note", note)
                    try:
                        rb = bl.read_back(fid)
                    except B.BD.DbError:
                        rb = None
                    if rb is None or not any(note in str(x.get("text", "")) for x in rb.log):
                        raise ValueError(f"the note recorded on {fid} was not read back from the backlog DB (maybe only in the outbox): link not registered; rerun once the DB is back")
                    picked = RV.defer_blockers(C.REPO_ROOT, fid, a.blocker, expect=picked)
                except ValueError as e:
                    raise B.BacklogError(str(e)) from None
                print(f"linked {len(picked)} blockers -> {fid} (the allowance lapses once that item is done / dropped)")
            elif a.verb == "unblock":          # stuck items unblock themselves (docs/design/backlog-unblock.md)
                from . import unblock as UB
                text, rc = UB.run_cli(a.execute)
                print(text)
                return rc
            elif a.verb == "recast":
                it = bl.recast(a.id, kind=a.kind, expert=a.expert, text=a.text)
                print(f"{it.id} → kind={it.kind}, expert={it.expert}")
            elif a.verb == "sync":
                return B.cmd_sync(bl)
            elif a.verb == "db":
                return B.cmd_db(bl, a.action, a.execute)
            elif a.verb == "prioritize":
                it = bl.prioritize(a.id, a.text)
                print(f"{it.id} → {it.priority}")
            else:
                if getattr(a, "until", ""):     # machine criterion for awaiting a live test: validated, normalized, appended to the reason / note
                    from . import unblock as UB
                    from .. import config as C
                    if a.verb == "block" and not a.text.strip():
                        raise B.BacklogError("block --until also needs a --text reason (\"awaiting live test: <the step Alex must do>\")")
                    try:
                        a.text = UB.with_criterion(a.text, a.until, C.registry())
                    except UB.CriterionError as e:
                        raise B.BacklogError(f"bad --until criterion: {e}") from None
                if a.verb == "cards":
                    bad = _unknown_cards([c.strip() for c in a.text.split(",") if c.strip()])
                    if bad:
                        raise B.BacklogError(f"no such feature cards (docs/features/<id>.md missing): {', '.join(bad)}")
                it = bl.transition(a.id, a.verb, a.text)
                print(f"{it.id} → {it.status}" + (f",cards={','.join(it.cards)}" if a.verb == "cards" else ""))
                if a.verb == "reopen":           # reopen = a person decided to redo it -> clear the dispatch park mark
                    from . import dispatch as D
                    if warn := D.release_if_reopen_landed(bl, it, a.text or "backlog reopen"):
                        print(warn, file=sys.stderr)
        except (B.BacklogError, B.BD.DbError) as e:
            print(f"⛔ {e}")
            return 2
        finally:
            for msg in (getattr(bl, "warning", ""), getattr(bl, "notice", "")) if "bl" in locals() else ():
                if msg:
                    print(msg, file=sys.stderr)
        return 0
    if a.cmd == "knowledge":
        from . import knowledge as K
        kn = K.Store()        # one Store for this whole command; never a separate module-level temporary Store for recall/list —
        try:                  # otherwise its warnings (DB unreachable, reading the cache) never get printed
            if a.verb == "add":
                body = Path(a.body_file).read_text(encoding="utf-8") if a.body_file else ""
                print(kn.add(expert=a.expert, slug=a.slug, kind=a.kind, title=a.title, summary=a.summary,
                             tags=a.tag, body=body).path)
            elif a.verb == "update":
                body = Path(a.body_file).read_text(encoding="utf-8") if a.body_file else None
                print(kn.update(expert=a.expert, slug=a.slug, kind=a.kind, title=a.title, summary=a.summary,
                                tags=a.tag, body=body).path)
            elif a.verb == "recall":
                for score, c in kn.recall(" ".join(a.query), expert=a.expert, top=a.top,
                                                 embedder=None if a.no_embed else _embedder()):
                    print(f"{score:4.0f}  {c.path}  [{c.kind}] {c.title} —— {c.summary}")
            elif a.verb == "list":
                for c in kn.items(a.expert):
                    print(f"{c.path}  [{c.kind}] {c.title}")
            elif a.verb == "sync":
                ok, bad, left = kn.sync()
                items = kn.items()
                print(f"flushed to DB {ok}; rejected {bad}; still in outbox {left}; view source {kn.source}, {len(items)} cards")
                return 0 if not bad and not left and (kn.db is None or kn.source == "db") else 1
            elif a.verb == "db":
                return K.cmd_db(kn, a.action, a.execute)
        except K.KnowledgeError as e:
            print(f"⛔ {e}")
            return 2
        finally:
            for msg in (kn.warning, kn.notice):
                if msg:
                    print(msg, file=sys.stderr)
        return 0
    if a.cmd == "findings":
        return _findings(a)
    if a.cmd == "doctor":
        from ..doctor import cli as DC
        return DC.main(a.rest)
    if a.cmd == "models":
        return _models(a)
    if a.cmd == "mutate":
        from . import mutate as M
        rc, msg = M.probe(a.file, a.find, a.replace, a.test)
        print(msg)
        return rc
    if a.cmd == "commit-check":
        from . import commitgate as G
        from .. import config as C
        return G.check(C.REPO_ROOT, Path(a.msg_file))
    if a.cmd == "review":
        from . import review as RV
        from .. import config as C
        v, path = RV.run(C.REPO_ROOT, base=a.base, all_batches=a.all_batches)
        for f in v.findings:
            print(f"  - [{f.get('severity', '?')}] {f.get('file', '?')}:{f.get('summary', '')}")
        ran = bool(v.backend) or v.detail == "no code changes to review"
        if v.fallbacks:                          # why earlier tiers didn't review: put it in the output, ⛔ switching silently
            print("  ↪ tiers that didn't review: " + "; ".join(v.fallbacks))
        print(("✅" if ran else "⛔") + f" dev-review:{v.detail or ('backend=' + v.backend)}" +
             (f"  [reviewer {v.backend}/{v.model}]" if v.model else "") +
             (f"  → {path}" if path else ""))
        return 0 if ran else 1
    if a.cmd == "ask":
        from . import ask as A
        task = Path(a.task_file).read_text(encoding="utf-8")
        from . import devengine as DE
        r = A.ask(a.expert, task, timeout_sec=a.timeout, claude_bin=a.claude_bin, engine=DE.requested(a.engine))
        if r.ok:
            print(r.text)
            print(f"\n— saved: {r.path}", file=sys.stderr)
            if r.knowledge_problem:
                print(f"⛔ ask {a.expert} incomplete: {r.knowledge_problem}", file=sys.stderr)
                return 3
        else:
            print(f"⛔ ask {a.expert} got no result: {r.detail}", file=sys.stderr)
        return 0 if r.ok else 1
    if a.cmd in ("landed", "push-hold", "prepush"):
        return _pushgate(a)
    if a.cmd == "gate":
        return _gate(a)
    if a.cmd == "health":
        from . import svchealth as H
        if a.verb == "stamp":
            H.stamp(a.id, a.rc)
            return 0
        from ..hostid import host_id
        return H.main_check(host_id(), dry_run=a.dry_run)
    if a.cmd == "deploy":
        from . import deploy as D
        from .. import config as C
        from ..hostid import host_id
        if a.verb == "autosync":
            from . import autosync as AS
            return AS.main()
        if a.verb == "restart-idle":
            lines = D.restart_when_idle(a.sid, a.wait_sec) if a.sid else ["⚠ a service id is required"]
            for ln in lines:
                print(ln)
            return 1 if any("⚠" in ln for ln in lines) else 0
        if a.verb == "reload":
            lines = D.reload_outdated(host_id())
            for ln in lines:
                print(ln)
            return 1 if any("⚠" in ln for ln in lines) else 0
        if a.verb == "env-check":
            from . import envreg as ER
            from .. import config as C
            allow = [k for k in os.environ.get(ER.ESCAPE_ENV, "").split(",") if k.strip()]
            would_rc, _ = ER.check(C.REPO_ROOT) if allow else (0, "")
            rc, msg = ER.check(C.REPO_ROOT, allow=allow)
            if allow and would_rc == 3:
                ER.record_allow(C.REPO_ROOT, allow)
            print(msg if msg else "no new env keys to register")
            return 1 if rc else 0
        if a.verb == "stagger":
            from . import stagger as SG
            h = host_id()
            before = Path(a.crontab).read_text(encoding="utf-8") if a.crontab else D._read_crontab()
            sv = D.load_services(C.REPO_ROOT)
            after = D.merge_crontab(before, D.installed_here(sv, h), C.REPO_ROOT, D.host_slots(sv, h))
            for ln in SG.report(before, after):
                print(ln)
            return 0
        if a.verb == "audit":
            from . import inventory as I
            h = host_id()
            au = I.audit(h, I.discover(), residue=I.find_residue(h))
            print(f"this machine: {au.host}  Gideon-managed {len(au.gideon)} · owned {len(au.owned)} · orphaned {len(au.orphans)} · "
                  f"not in repo {len(au.untracked)} · retired leftovers {len(au.residue)}")
            for ident, sid in sorted(au.gideon.items()):
                print(f"  [gideon:{sid}] {ident[:110]}")
            for ident, o in sorted(au.owned.items(), key=lambda x: (x[1].repo, x[0])):
                print(f"  [{o.repo}:{o.id}] {ident[:110]}")
            for ident, o in au.untracked:
                print(f"  ⚠ not in repo {ident} — {o.note}")
            for ident in au.orphans:
                print(f"  ⛔ orphaned {ident[:140]}  -> register ownership in config/services.toml or config/inventory.toml")
            for r in au.residue:
                where = ", ".join(x for x in ("plist still in LaunchAgents" if r.plist else "", "still loaded" if r.loaded else "") if x)
                print(f"  ⛔ retired leftover {r.label} (batch {r.batch}: {where}) -> {r.fix_hint()}")
            return 0 if au.ok else 1
        pl = D.plan(host_id())
        print(f"this machine: {pl.host}")
        for sv in pl.mine:
            print(f"  [local] {sv.id:24} {sv.kind:8} {sv.title}")
        for sv in pl.elsewhere:
            print(f"  [{sv.host}] {sv.id:22} {sv.kind:8} {sv.title}")
        if pl.cron_new is not None and pl.cron_new != pl.cron_old:
            print("crontab will become:\n" + pl.cron_new)
        for sv, dest, _ in pl.launchd_changes:
            print(f"launchd will update: {dest}")
        for sv, why in pl.pm2_problems:
            print(f"pm2 to handle: {why}")
        for p in pl.boot_problems:
            print(f"⛔ boot autostart: {p}")
        for u in pl.boot_unjudgeable:
            print(f"❓ boot autostart undecidable: {u}")
        for r in pl.retire:
            print(f"launchd will retire: {r.label} (bootout, plist moved to ~/.local/state/launchd-retired/{r.batch}/)")
        if a.verb == "plan":
            return 0
        if a.verb == "check":
            print("drift found, run bin/gideon-dev deploy apply" if pl.drift else "no drift")
            if pl.boot_unjudgeable:
                print("(the \"undecidable\" items above don't count as drift, which does NOT mean they're fine — confirm manually on those machines)")
            return 1 if pl.drift else 0
        for line in D.apply(pl):
            print(line)
        if a.since:
            for line in D.reload_stale(host_id(), D.git_changed_since(C.REPO_ROOT, a.since)):
                print(line)
        return 0
    if a.cmd == "fleet":
        from . import fleet as FL
        from .. import config as C
        if a.verb == "probe":
            snap = FL.probe_fleet(C.REPO_ROOT)
            FL.save_snapshot(C.REPO_ROOT, snap)
        else:
            snap = FL.load_snapshot(C.REPO_ROOT)
        print(FL.render(snap))
        return 0
    if a.cmd == "codex-hooks":
        from . import codexhooks as CH
        from .. import config as C
        from . import codexdev as CXD
        cwd = a.cwd or str(C.REPO_ROOT)
        exe = CXD.codex_exe()
        if a.session:
            from . import dispatch as DSP
            line, bad = CXD.probe_trust(Path(cwd), exe, DSP.state_dir() / "codex-hook-probe", timeout=10)
            print(line if a.verb == "oneline" else f"dispatch session dir: {line}" + (f"\n{bad}" if bad else ""))
            return 0 if a.verb == "oneline" or not bad else 1
        result = CH.query(cwd, codex_bin=exe)
        if a.verb == "oneline":
            print(CH.status_line(result))
            return 0
        if not result.ok:
            print(f"unreadable: {result.error} (undecidable; NOT treated as fine)")
            return 1
        if not result.entries:
            print(f"{cwd}: no hooks registered")
            return 0
        for e in result.entries:
            print(f"- {e.event_name} {e.key}:trustStatus={e.trust_status} currentHash={e.current_hash}")
        probs = CH.problems(result)
        if probs:
            print()
            for p in probs:
                print(p)
            return 1
        return 0
    if a.cmd == "catalog":
        from .. import config as C
        from . import catalog as CT
        from . import catalog_collect as CC
        db, host = CT.load_db()
        if db is None:
            print("⛔ no config/backlog.toml (store=db) / GIDEON_BACKLOG_STORE=file; catalog shares the backlog's DB")
            return 2
        if a.verb == "status":
            # also save a coverage snapshot (`docs/generated/catalog-status.json`): `expert check` / tests read it to decide
            # "is this expert in the catalog and fresh enough" — tests never connect to the real DB.
            CC.save_coverage_snapshot(C.REPO_ROOT, db)
            for expert, prefix in sorted(CC.PREFIX.items()):
                checked = db.last_checked(prefix) or "never refreshed"
                print(f"{expert:16} {prefix:10} {db.count(prefix):5} items  last checked: {checked}")
            return 0
        experts = sorted(CC.PREFIX) if a.expert == "all" else [a.expert]
        bad = 0
        for expert in experts:
            try:
                n = CC.refresh(expert, db)
                print(f"{expert}: swapped in {n} items")
            except Exception as e:  # noqa: BLE001 — one expert's collector failing must not take down the others
                print(f"⛔ {expert} collection failed: {type(e).__name__}: {e}")
                bad += 1
        return 1 if bad else 0
    if a.cmd == "rules":
        from . import rules as RL
        from .. import config as C
        if a.verb == "gen":
            changed = RL.generate(check=a.check)
            for p in changed:
                print(("drift " if a.check else "generated ") + str(p))
            return 1 if (a.check and changed) else 0
        if a.verb == "context":
            for f, why in RL.required_for(C.REPO_ROOT, RL.load_rules(), a.files):
                print(f"{f}\t{why}")
            return 0
        files = a.files or [f for f, _ in RL.required_for(C.REPO_ROOT, RL.load_rules(), [])]
        rec = RL.Receipts(C.REPO_ROOT, a.session)
        for f in files:
            p = C.REPO_ROOT / f
            if not p.is_file():
                print(f"(no such file: {f})")
                continue
            print(f"===== {f} =====\n{p.read_text(encoding='utf-8')}")
            rec.mark(f)
        return 0
    if a.cmd == "context":
        return _context(a)
    if a.cmd == "features":
        return _features(a)
    if a.cmd == "usage":
        return _usage(a)
    if a.cmd == "expert":
        return _expert(a)
    if a.cmd == "hook":
        from . import hookrecovery as HC
        return HC.run(a.event)
    if a.cmd == "status":
        from . import hooks
        from . import relay as R
        print(hooks.session_context())
        sid = os.environ.get("CLAUDE_CODE_SESSION_ID")          # the rate-limit relay only handles Claude sessions (same as _sid)
        if sid and R.session_dir(sid).exists():
            st = R.status(sid)
            print(f"\n### Rate-limit relay for this session\n- relay running: {st['relay_alive']}; marker: {st['marker']}; session: {st.get('session_state')}")
        return 0
    if a.cmd == "quota":
        from . import quota as Q
        sid = _sid(a)
        sf = Q.find_session_file(sid, _config_dir(a))
        if not sf:
            print(json.dumps({"session_id": sid, "error": "session file not found"}, ensure_ascii=False))
            return 1
        st = Q.session_state(sf)
        print(json.dumps({"session_id": sid, "file": str(sf), "state": st.state,
                          "resets_at_local": st.resets_at.astimezone().isoformat(timespec="minutes") if st.resets_at else None,
                          "limit_type": st.limit_type, "detail": st.detail[:200]}, ensure_ascii=False, indent=1))
        return 0

    if a.verb in ("done", "block"):
        from . import relaystate as state
        kind, note = (state.DONE, a.note) if a.verb == "done" else (state.BLOCKED, a.reason)
        try:
            print(state.write_marker(_sid(a), kind, note))
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
        return 0
    from . import relay as R

    if a.verb in ("run", "start") and (msg := R.dispatch_owned(a.session)):
        print(msg)
        return 0
    if a.verb == "run":
        why = _relay_from_args(a).run()
        print(f"relay exited: {why}")
        return 0 if not why.startswith("already") else 3
    if a.verb == "start":
        r = _relay_from_args(a)
        argv2 = ["--session", r.session_id, "--cwd", str(r.cwd), "--config-dir", str(r.config_dir),
                 "--permission-mode", r.permission_mode, "--nudge-idle-min", str(r.nudge_idle_min),
                 "--max-rounds", str(r.max_rounds), "--claude-bin", r.claude_bin, "--engine", a.engine]
        if a.no_notify:
            argv2.append("--no-notify")
        if r.agent:
            argv2 += ["--agent", r.agent]       # the background copy must also pass --agent on resume, or the resumed session loses the expert definition
        if a.prompt_file:
            argv2 += ["--prompt-file", str(Path(a.prompt_file).resolve())]
        pid = R.start_detached(argv2, r.session_id)
        print(json.dumps({"started_pid": pid, "log": str(R.session_dir(r.session_id) / "relay.log"),
                          "session_id": r.session_id, "cwd": str(r.cwd)}, ensure_ascii=False))
        return 0
    sid = _sid(a)
    if a.verb == "status":
        print(json.dumps(R.status(sid), ensure_ascii=False, indent=1, default=str))
        return 0
    if a.verb == "clear":
        for k in (R.DONE, R.BLOCKED):
            (R.session_dir(sid) / k).unlink(missing_ok=True)
        return 0
    if a.verb == "stop":
        print(R.stop(sid))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
