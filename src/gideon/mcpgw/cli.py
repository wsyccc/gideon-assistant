# -*- coding: utf-8 -*-
"""bin/gideon-mcp: serve / status / kill / resume / revoke / passwd / issue-key / clients / audit / probe / probe-daily / killcard. Design doc docs/design/public-mcp.md.
⛔ The passphrase is read only via getpass or stdin, never argv; no token / hash is ever printed (issue-key writes the plaintext key once to /dev/tty only, never stdout)."""
from __future__ import annotations
# Alert card / push texts built here (and in server.Alerter) are owner-facing Lark messages, Chinese by design.

import argparse
import getpass
import json
import re
import sys
import time
from pathlib import Path

from . import server as S
from .state import PW_FILE, STATE_DIR, State, check_password, hash_password, write_private

KEY_PROFILES = ("muse",)   # profiles allowed long-lived keys (design decision); ⛔ the owner profile can read home data and control devices: OAuth only (1-hour access)


def _open_tty():
    """The plaintext key is written only to the operator's own terminal (/dev/tty): redirected stdout / pipes / pm2 log capture never see it. No terminal → None."""
    try:
        return open("/dev/tty", "w", encoding="utf-8")
    except OSError:
        return None


def issue_key(st: State, cfg: dict, profile: str, name: str, *, pw_file: Path = PW_FILE,
              ask=lambda: getpass.getpass("gateway authorization passphrase: "), open_tty=_open_tty) -> int:
    """Issue one long-lived Bearer key. Order: profile → terminal → passphrase → issue → write plaintext to the terminal once → read back. Nothing is issued if any earlier step fails."""
    if profile not in KEY_PROFILES or profile not in (cfg.get("profile") or {}):
        st.audit(ev="key_refused", profile=str(profile)[:20], why="profile")
        print(f"refused: long-lived keys may only be issued to the {'/'.join(KEY_PROFILES)} profile (got {profile!r})")
        return 2
    tty = open_tty()
    if tty is None:
        print("refused: run this in your own terminal (the key is shown only on the terminal, never on stdout)")
        return 2
    with tty:
        try:
            stored = pw_file.read_text("utf-8")
        except OSError:
            print("refused: no authorization passphrase set yet (run passwd first)")
            return 2
        if not check_password(ask(), stored):
            st.audit(ev="key_refused", profile=profile, why="password")
            print("wrong passphrase; nothing issued")
            return 1
        # Two phases: audit first → persist as pending (inactive) → write to the terminal → activate.
        # Any failed step revokes it; if the process is killed midway only an inactive pending record remains (visible in clients, removable via revoke);
        # ⛔ there can never be an active key that left no trace and that nobody received
        key, c = st.issue_key(profile=profile, name=name or f"{profile} long-lived key", pending=True,
                              before=lambda cid, nm: st.audit(ev="key_issued", client=cid, profile=profile, name=nm))
        try:
            tty.write(f"\nKey (shown only this once; paste it as the connector's Bearer token, then clear the screen):\n{key}\n\n")
            tty.flush()
            if not st.activate_key(c["id"]):
                raise RuntimeError("key activation was not written")
        except BaseException:
            st.revoke_client(c["id"])
            try:
                st.audit(ev="revoked", client=c["id"], why="issue_failed")
            except OSError:
                pass
            print(f"not issued (revoked the just-created {c['id']})")
            raise
    ok = (State(st.root).lookup(key, "access") or {}).get("profile") == profile
    del key
    print(f"issued: client {c['id']} (profile {profile}); readback: {'key active' if ok else '⚠ unreadable'}; revoke: {S.CLI} revoke --client {c['id']}")
    return 0 if ok else 1


def _executor():
    from .. import config as C
    from ..core.executor import Executor
    from ..core.store import Store
    reg = C.load()

    def run(cap_id: str, params: dict, profile: str, rid: str | None) -> dict:
        ex = Executor(reg, Store())   # one per call: Store's sqlite connection is bound to a thread and the gateway is multi-threaded
        o = ex.execute(cap_id, params, principal_kind="mcp", principal_id=profile, request_id=rid)
        res = o.receipt.result if o.receipt is not None else None
        return {"status": o.status, "message": o.message, "result": res}
    return reg, run


ALERT_DRAIN_S = 25.0   # max wait before exit for background alerts: > Feishu's 20 s per-request timeout (ecosystem kill_timeout of 30 s must be longer)


def _alert_send(title: str, body: str, rid: str = "", *, state: dict | None = None, mark=None, push=None, now=time.time) -> None:
    """An alert = **one** Lark one-tap shutdown card for the owner, whose content is the plain-language body (previously a push + a card meant two messages per event).
    body was already written by Alerter in the plain three parts, ⛔ never rewritten by a model; called on Alerter's background thread, so slowness doesn't delay requests.

    The flow is the graph `alertflow.AlertFlow`: check ledger → prepare → card → [rejected / Feishu unusable → push] → finish, each downgrade a named edge;
    semantics in the alertflow module docstring and docs/design/notify-flow.md. rid = the fixed id Alerter assigned this alert (same for retries / restart replays);
    state / mark = this alert's channel ledger (record before acting). All failures are raised back to Alerter (which counts and retries later).
    alertflow (→ langgraph) is imported only here: subcommands like `gideon-mcp kill` ⛔ depend on it (the emergency stop must start even if the graph library is broken)."""
    from . import alertflow as AF
    AF.send(title, body, rid, state=state, mark=mark, push=push, now=now)


ALERTS_PENDING = "alerts_pending.json"   # alerts not sent before exit (in the state dir, 600); replayed first at next start


def build_gateway(cfg=None, st: State | None = None, pw_file: Path = PW_FILE):
    cfg = cfg or S.load_config()
    reg, run = _executor()
    probs = S.config_problems(cfg, reg)
    if probs:
        raise SystemExit("config self-check failed, refusing to start:\n  " + "\n  ".join(probs))
    st = st or State()
    alert = S.Alerter(_alert_send, pending_file=st.root / ALERTS_PENDING)   # journal takeover (replay) happens before serve opens the door
    return S.Gateway(cfg, st, reg, run, alert, pw_file=pw_file), cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="gideon-mcp")
    ap.add_argument("--state-dir", help="state dir (default ~/.local/state/gideon/mcpgw; use a temp dir for live tests)")
    ap.add_argument("--pw-file", help="passphrase hash file (default ~/.config/gideon/mcp-gateway.pw)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("serve", "status", "kill", "resume", "clients", "passwd"):
        sub.add_parser(c)
    rv = sub.add_parser("revoke", help="revoke: --client <id> or --all")
    rv.add_argument("--client")
    rv.add_argument("--all", action="store_true")
    ik = sub.add_parser("issue-key", help="issue a long-lived Bearer key (muse profile only; needs the passphrase; plaintext shown once on the terminal)")
    ik.add_argument("--profile", required=True)
    ik.add_argument("--name", default="")
    au = sub.add_parser("audit")
    au.add_argument("-n", type=int, default=30)
    pr = sub.add_parser("probe")
    pr.add_argument("base")
    pr.add_argument("--expect-closed", action="store_true")
    pr.add_argument("--as-stranger", action="store_true", help="without our own probe credential (requests look like a stranger's and still count toward alerts)")
    sub.add_parser("probe-daily", help="daily probe of the public domain (cron mcp-probe); on failure push the owner + a one-tap shutdown card")
    kc = sub.add_parser("killcard", help="send the owner a Lark one-tap shutdown card (dev sessions need --real to really send)")
    kc.add_argument("--real", action="store_true")
    a = ap.parse_args(argv)
    # Own passphrase hash + production state = issuing keys around the gateway passphrase: --pw-file is only allowed with a --state-dir that is **not** the production state dir
    # (compared by resolved real path, so symlinks / ../ can't bypass it)
    # The same path is used for the check and for use: expand ~ and resolve once, then State / the temp passphrase file both use it
    sd = Path(a.state_dir).expanduser().resolve() if a.state_dir else None
    temp = sd is not None and sd != STATE_DIR.resolve()
    if a.pw_file and not temp:
        print("--pw-file may only be used with a --state-dir pointing at a temp dir (temp-state live tests)")
        return 2
    st = State(sd) if sd is not None else State()
    # temp state without --pw-file → the passphrase file also lives in the temp dir, ⛔ never touching the production passphrase
    pw_file = Path(a.pw_file).expanduser() if a.pw_file else (sd / "gateway.pw" if temp else PW_FILE)
    if a.cmd == "serve":
        gw, cfg = build_gateway(st=st, pw_file=pw_file)
        if st.migrate_profiles():
            st.audit(ev="profiles_migrated")
        # Take over the alert journal first (exclusive lock: only obtainable once the old gateway and its exit drain are fully gone), then open the door — no requests before takeover,
        # so no alerts exist only in memory; only one process sends / edits the journal at a time
        print("gideon-mcp: taking over the alert journal (waiting if the old gateway is still exiting)…", flush=True)
        gw.alert.replay()
        srv = S.make_http_server(gw, cfg["server"]["bind"], int(cfg["server"]["port"]))
        print(f"gideon-mcp listening on {cfg['server']['bind']}:{cfg['server']['port']} (killed={st.killed()})", flush=True)
        import signal
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))   # pm2 stop / restart: go through finally to send alerts already received
        try:
            srv.serve_forever()
        finally:
            srv.server_close()                 # stop accepting new connections
            gw.drain(ALERT_DRAIN_S)            # wait for in-flight requests + background alerts
        return 0
    if a.cmd == "kill":
        st.set_kill(True)
        st.audit(ev="kill_on")
        print("entry closed (all requests 403). readback:", "killed" if st.killed() else "⚠ not written")
        return 0 if st.killed() else 1
    if a.cmd == "resume":
        st.set_kill(False)
        st.audit(ev="kill_off")
        print("entry resumed. readback:", "still closed ⚠" if st.killed() else "open")
        return 1 if st.killed() else 0
    if a.cmd == "status":
        cfg = S.load_config()
        print(json.dumps({"killed": st.killed(), "clients": len(st.d["clients"]), "tokens": len(st.d["tokens"]),
                          "keys": len(st.d.get("keys", {})), "password_set": pw_file.exists(), "profiles": {k: v["tools"] for k, v in cfg["profile"].items()}}, ensure_ascii=False))
        return 0
    if a.cmd == "clients":
        for c in st.d["clients"].values():
            toks = [v for v in st.d["tokens"].values() if v["client"] == c["id"] and v["kind"] == "refresh"]
            keys = [f"key:{v['profile']}" for v in st.d.get("keys", {}).values() if v["client"] == c["id"]]
            print(c["id"], c["name"], [v["profile"] for v in toks] + keys)
        return 0
    if a.cmd == "revoke":
        if not a.all and not a.client:
            print("need --client <id> or --all")
            return 2
        n = st.revoke_client(None if a.all else a.client)
        st.audit(ev="revoked", client=a.client or "*", tokens=n)
        left = State(st.root).d
        n_grants, n_keys = len(left["tokens"]), len(left["keys"])
        print(f"revoked {n} grant records" + (" (including all client registrations)" if a.all else "") + f"; readback: {n_grants} grants and {n_keys} long-lived keys remain")
        return 0
    if a.cmd == "passwd":
        pw = getpass.getpass("authorization passphrase (≥ 12 chars): ") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        if len(pw) < 12:
            print("passphrase too short (≥ 12 chars)")
            return 2
        write_private(pw_file, hash_password(pw) + "\n")
        print("written (600). Next step: the \"Secrets\" section of docs/design/public-mcp.md")
        return 0
    if a.cmd == "issue-key":
        return issue_key(st, S.load_config(), a.profile, a.name, pw_file=pw_file)
    if a.cmd == "audit":
        try:
            lines = st.audit_path.read_text("utf-8").splitlines()[-a.n:]
        except OSError:
            lines = []
        print("\n".join(lines))
        return 0
    if a.cmd == "probe":
        from . import probe
        cfg = S.load_config()
        own = {cfg["server"]["public_base"].rstrip("/"), f"http://{cfg['server']['bind']}:{cfg['server']['port']}"}
        if a.as_stranger or a.base.rstrip("/") not in own:   # the credential is sent only to our own entry (public domain / LAN listener), ⛔ never to an arbitrary base
            if not a.as_stranger:
                print(f"{a.base} is not our own entry ({' / '.join(sorted(own))}); not sending the probe credential")
            return probe.main([a.base] + (["--expect-closed"] if a.expect_closed else []))
        with probe.credential(st) as tok:   # our own probe: carries the credential, no alerts, no registration quota
            res = probe.run(a.base, expect_closed=a.expect_closed, token=tok)
        for n, ok, why in res:
            print(("PASS " if ok else "FAIL ") + n + (f"  ({why})" if why and not ok else ""))
        return 0 if all(ok for _, ok, _ in res) else 1
    if a.cmd == "probe-daily":
        from . import daily
        return daily.run(S.load_config(), st)
    if a.cmd == "killcard":
        from . import killswitch as KS
        mid = KS.send_card(KS.kill_card(), KS.card_key("mcpgw-killcard", "manual"), real=a.real)
        print(f"sent: message_id={mid}" if mid else "not sent (dry-run or no message_id)")
        return 0 if mid or not a.real else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
