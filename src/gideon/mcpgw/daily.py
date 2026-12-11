# -*- coding: utf-8 -*-
"""Daily external probe of the public domain (cron `mcp-probe`, server). Design doc docs/design/public-mcp.md, "External probe".

- Entry not live yet (`config/mcp_gateway.toml [probe] public_live = false`) → record skipped, rc 0, ⛔ no push (otherwise daily false alarms before launch).
- Once live: pick the checklist by the current kill-switch flag (flag set → `--expect-closed`, passes only if everything is 403) and run `probe.run` against `server.public_base`.
  Path = server resolves the public domain → public IP → router hairpin → NPM → gateway, the same NPM rule external clients use;
  not a true "outside the home" view (ISP / router WAN-side problems are invisible); this boundary is documented.
- Connection-level failures (`status=0`: can't connect / timeout / reset, no HTTP response at all) trigger a full re-probe after `RETRY_GAP_S` seconds, at most `RETRIES` times;
  each item takes the latest round's result, but real failures (non-status=0) seen in any round stick, ⛔ never washed out by a later round (checks derived from the same request, like "no tool list",
  pass vacuously at status=0 and only really see the response in the re-probe, so you can't just replace the connection-failed item); only persistent connection failures count as FAIL (single-item flakes were seen in back-to-back runs; without retries the owner would get false pushes).
  ⛔ A wrong status code (e.g. 200 where 401 is expected) is FAIL at once, no retry — the entry really has a problem.
- Any item fails → push the owner (`netsec.risk`, via executor notify.owner_push) + a Lark one-tap shutdown card. The push title / body are owner-facing Chinese by design.
  rc: push succeeded = 0 (it's in the owner's hands; service-health won't report it again); push failed = 1 (service-health reports as a backstop).
- Each result goes to `<state dir>/probe-daily.json` plus one audit line (`probe_daily`).
- The whole round (including re-probes) carries our own probe credential (`probe.credential`): the gateway still rejects and results are judged honestly, but nothing counts toward scans / alerts,
  and registrations don't use the global quota; afterwards the credential and the clients it registered are deleted."""
from __future__ import annotations

import json
import time

from . import killswitch as KS
from . import probe
from .state import State, write_private

TITLE = "公网 MCP 入口每日探测没过"
RETRIES = 2          # max re-probes per item for connection failures (counted per item: items that first fail in the last round also get a re-probe)
MAX_ROUNDS = 4       # cap on total re-probe rounds (bounded even when different items flake in turn)
RETRY_GAP_S = 5.0    # seconds to wait before each re-probe round


def _conn_fail(ok: bool, why: str) -> bool:
    """Connection-level failure = no HTTP response at all (probe._req records status=0)."""
    return not ok and why == "status=0"


def _probe_with_retry(prober, base: str, closed: bool, sleep, token: str | None = None) -> tuple[list, list]:
    """Probe once; on any connection-level failure re-probe the whole round (item names are stable). Each item takes the latest round, but real failures (non-status=0) always stick.
    Returns (results, names of items that had connection failures before re-probing)."""
    res = list(prober(base, expect_closed=closed, token=token))
    real = {r[0]: r for r in res if not r[1] and not _conn_fail(r[1], r[2])}   # real failures: sticky
    retried: list[str] = []
    tries: dict[str, int] = {}
    for _ in range(MAX_ROUNDS):
        flaky = [n for n, ok, why in res if _conn_fail(ok, why)]
        if real or not any(tries.get(n, 0) < RETRIES for n in flaky):   # a real failure exists: don't wait on other items' flakes, alert now
            break
        flaky_now = [n for n in flaky if tries.get(n, 0) < RETRIES]   # items to really re-probe this round
        for n in flaky_now:
            tries[n] = tries.get(n, 0) + 1
        retried += [n for n in flaky if n not in retried]
        sleep(RETRY_GAP_S)
        fresh = {r[0]: r for r in prober(base, expect_closed=closed, token=token)}
        real.update({n: r for n, r in fresh.items() if n not in real and not r[1] and not _conn_fail(r[1], r[2])})
        # items still unreachable after all retries are frozen as FAIL: extra rounds run for other items don't overwrite them (over-report rather than miss)
        res = [real.get(r[0]) or (r if _conn_fail(r[1], r[2]) and r[0] not in flaky_now else fresh.get(r[0], r))
               for r in res]
    return res, retried


def body_for(base: str, res: list, closed: bool) -> str:
    fails = [(n, why) for n, ok, why in res if not ok]
    head = f"{base} 每日外部探测 {len(fails)}/{len(res)} 项没过({'入口关着,应全 403' if closed else '入口开着'})。"
    rows = ";".join(f"{n}{f'({w})' if w else ''}" for n, w in fails[:8])
    return f"{head}没过的:{rows}。要先关入口:点一键关闭卡片,或 server 上 bin/gideon-mcp kill;再看 bin/gideon-mcp audit。"


def run(cfg: dict, st: State, *, prober=probe.run, push=None, send=None, now=time.time, sleep=time.sleep) -> int:
    out = st.root / "probe-daily.json"
    if not (cfg.get("probe") or {}).get("public_live"):
        write_private(out, json.dumps({"at": int(now()), "skipped": "public_live=false"}) + "\n")
        print("public entry not live yet ([probe] public_live = false), skipped")
        return 0
    base = cfg["server"]["public_base"]
    closed = st.killed()
    with probe.credential(st) as tok:
        res, retried = _probe_with_retry(prober, base, closed, sleep, tok)
    fails = [n for n, ok, _ in res if not ok]
    write_private(out, json.dumps({"at": int(now()), "base": base, "expect_closed": closed, "total": len(res),
                                   "fails": fails, "retried": retried}, ensure_ascii=False) + "\n")
    st.audit(ev="probe_daily", ok=not fails, fails=len(fails), total=len(res), retried=len(retried))
    if retried:
        print(f"re-probed after connection failures: {', '.join(retried)}")
    for n, ok, why in res:
        print(("PASS " if ok else "FAIL ") + n + (f"  ({why})" if why and not ok else ""))
    if not fails:
        return 0
    body = body_for(base, res, closed)
    try:          # push and card don't block each other: even if the push raises, the card is still sent
        status = (push or _push)(TITLE, body)
    except Exception as e:
        status = f"error:{type(e).__name__}"
    try:
        (send or KS.send_card)(KS.kill_card(body), KS.card_key("mcpgw-probe", body, bucket_s=86400, now=now))
    except Exception as e:  # a failed card doesn't block the push; the push body already includes the fallback command
        print(f"one-tap shutdown card not sent: {type(e).__name__}")
    print(f"pushed to owner: {status}")
    return 0 if status == "succeeded" else 1


def _push(title: str, body: str) -> str:
    from .. import notifyclient
    return notifyclient.push(title, body, KS.NOTIFY_CATEGORY)
