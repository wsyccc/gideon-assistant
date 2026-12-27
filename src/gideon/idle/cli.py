# -*- coding: utf-8 -*-
"""Idle pipeline entry: `bin/gideon-python services/idle_run/run.py <register|research|draft|run|show|list|scan|publish|buyers|keepalive|keepalive-release|sell>`.
run = scheduled job: for each registered item, research -> draft -> send a card to the owner (Elsa DM); one failure doesn't block others; the reason is printed and the item stays in its state.
Dev sessions (dispatch) don't really send cards by default; --real sends (avoids disturbing the owner, same as notify.owner_push)."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from ..core.executor import DISPATCH_SESSION_ENV
from . import draft as D
from . import fx as FX
from . import media as M
from . import research as R
from .store import IdleError, Store, default_store


def register(store: Store, *, name: str, folder: str = "", price: float | None = None, currency: str = "CAD",
             condition: str = "", floor_cad: float | None = None, notes: str = "", fetch=FX._http) -> dict:
    """Register one item. With an original price, convert to CAD at today's rate and store the rate (value / date / source URL); no rate -> refuse (never invent a rate)."""
    cur = currency.upper().replace("CNY", "RMB")
    if price is not None and cur not in ("CAD", "RMB"):
        raise IdleError(f"currency must be CAD / RMB: {currency}")
    cad, fx = (None, {})
    if price is not None:
        if price < 0:
            raise IdleError("original price cannot be negative")
        cad, fx = FX.to_cad(price, cur, fetch)
    if floor_cad is not None and floor_cad < 0:
        raise IdleError("floor price cannot be negative")
    return store.add(name=name, folder=M.folder_of(folder) if folder else "", orig_price=price,
                     orig_currency=cur if price is not None else None, fx=fx, orig_cad=cad, condition=condition,
                     floor_cad=floor_cad, notes=notes)


def media_for(item: dict, tmp: Path, run=M._run) -> tuple[list[str], list[str]]:
    """-> (local image paths for recognition, image filenames chosen for the listing). No folder / can't list -> empty (research uses text only; the draft honestly has no images)."""
    if not item.get("folder"):
        return [], []
    try:
        names = M.list_media(item["folder"], run)["images"]
    except M.MediaError:
        return [], []
    return M.fetch_images(item["folder"], names, tmp, run=run), names


def process(store: Store, item_id: str, *, send=None, runner=None, search=None, fetch=FX._http, run=M._run) -> dict:
    """Research + draft + send the card (if send is given). send(card, item) raising = draft saved but not sent; reported as such."""
    kw = {k: v for k, v in (("runner", runner), ("search", search)) if v is not None}
    item = store.get(item_id)
    if not item:
        raise IdleError(f"no such item {item_id}")
    with tempfile.TemporaryDirectory(prefix="idle-") as td:
        local, names = media_for(item, Path(td), run)
        research = R.run(store, item_id, local, fetch=fetch, **kw)
    item = store.get(item_id)
    d = D.build(item, research, names, **({"runner": runner} if runner else {}))
    item = store.transition(item_id, "drafted", draft=d)
    if send:
        send(D.draft_card(item, d, research), item)
    return {"id": item_id, "title": d["title"], "price_cad": d["price_cad"], "sent": bool(send)}


def elsa_sender(real: bool):
    """-> send(card, item) or None (dry-run). Elsa DM to the owner; the key includes item id + rev so reruns don't re-send."""
    if not real:
        return None

    def send(card: dict, item: dict) -> None:
        from .. import notifycat, notifyfeishu as NF
        from ..config import registry
        table = notifycat.load()
        cat = table.categories["idle"]
        bot = table.bots[cat.bot]
        t = NF.targets_for(cat, bot, registry(), only=("alex",))[0]
        r = NF.default_fs_for(bot).send_card(t.receive_id, card, key=f"idle:{item['id']}:{item['rev']}", id_type=t.id_type)
        if not r.get("message_id"):
            raise IdleError("card send returned no message_id; outcome unknown, do not resend")
        print(f"card sent {item['id']} message_id={r['message_id']}")
    return send


def publish_deps(real: bool):
    """Real-device dependencies for publishing: muse.chat goes through the executor (receipt + archive + read-back); peek / photo push drive the phone directly; cards via Elsa DM to the owner.
    real=False (dev session) -> None: no phone, no cards."""
    if not real:
        return None
    import getpass
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from .. import config as CFG
    from ..connectors import musechat as MC
    from ..core.executor import Executor, run_cmd
    from ..core.store import Store as ReceiptStore
    from ..connectors.muse import _send as send_idle_card   # Elsa DM to the owner (idle category), same as muse.owner_confirm
    from . import publish as P
    from . import publishheal as H
    from . import publishrepair as PR

    def chat(text: str, rid: str, **photos):
        out = Executor(CFG.load(), ReceiptStore()).execute("muse.chat", {"text": text, **photos}, principal_kind="cli",
                                                          principal_id=getpass.getuser(), request_id=rid)
        res = out.receipt.result if out.receipt is not None and isinstance(out.receipt.result, dict) else {}
        return out.status, res or {}, str(out.message)

    def approve(expect: dict, rid: str):        # tap only after verifying Muse's approval sheet: executor receipt + verify read-back that the sheet is gone
        out = Executor(CFG.load(), ReceiptStore()).execute("muse.approve", expect, principal_kind="cli",
                                                          principal_id=getpass.getuser(), request_id=rid)
        res = out.receipt.result if out.receipt is not None and isinstance(out.receipt.result, dict) else {}
        return out.status, res or {}, str(out.message)

    def send_photos(text: str, album: str, n: int, rid: str):   # send photos first (chat attachments): verify checks photos_seen == n
        return chat(text, rid, album=album, photos=n)

    def ctx(rid: str):
        return SimpleNamespace(run=run_cmd, request_id=rid, actor="alex", now=lambda: datetime.now(timezone.utc))

    def update_card(mid: str, card: dict):      # replace the old manual-publish card entirely (only the bot that sent it can edit it)
        from .. import notifycat, notifyfeishu as NF
        table = notifycat.load()
        NF.default_fs_for(table.bots[table.categories["idle"].bot]).update_card(mid, card)

    def receipt(rid: str):                      # read the old receipt after an interrupted photo send: status in the local executor receipt, none -> None
        rec = ReceiptStore().get(rid)
        return rec.status if rec is not None else None

    return P.Deps(chat=chat, peek=lambda sent, rid: MC.peek(sent, ctx(rid)),
                  push_photos=lambda it: P.push_photos(it, ctx(f"idle-photos-{it['id']}")), send_card=send_idle_card,
                  busy=MC.phone_busy, archive=MC.archive_peek, send_photos=send_photos, approve=approve, receipt=receipt,
                  agent=H.live_agent, file_fix=PR.file_fix, fix_status=PR.fix_status, update_card=update_card)


def sell_tick(store: Store, real: bool, *, ctx=None) -> dict:
    """One-message selling: write copy for items being finalized / price items without a price via research / resend previews that failed to send.
    real=False (dev session) and no injected ctx -> no previews, nothing runs."""
    from . import sell as SELL
    if ctx is None:
        if not real:
            return {}
        from .. import notifycat, notifyfeishu as NF
        table = notifycat.load()
        fs = NF.default_fs_for(table.bots[table.categories["idle"].bot])
        ctx = SELL.real_ctx(store, fs, research=SELL.research_price)
    out = {f"sell:{k}": v for k, v in SELL.tick(ctx).items()}
    for line in ctx.log:
        print(f"sell: {line}")
    return out


class _Busy(Exception):
    pass


def _idle_lock():
    """One lock shared by publishing / buyers (non-blocking): scheduled and manual runs never drive the phone at once. Not acquired -> _Busy."""
    import contextlib
    import fcntl

    @contextlib.contextmanager
    def cm():
        lock = Path(os.environ.get("GIDEON_STATE_DIR", Path("~/.local/state/gideon").expanduser())) / "idle-publish.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise _Busy() from None
            yield
    return cm()


def publish_tick(store: Store, deps, item_id: str = "", *, buyers: bool = True) -> int:
    """Advance approved / reviewing / publishing (+ listed with pending cards) by one step each (only that item if item_id is given);
    then one round of buyer conversations and sales (buyers.tick: resend confirmation cards, standing rules, relay decisions, sale cards, read conversations);
    only one run at a time (non-blocking lock shared by scheduled and manual runs)."""
    from . import publish as P
    try:
        with _idle_lock():
            out = {item_id: P.step(store, item_id, deps)} if item_id else P.tick(store, deps)
            if not item_id and buyers:       # buyer conversations and sales: same lock, so the phone is never used by both
                out.update(buyers_tick(store, deps, locked=True))
                out.update(keepalive_tick(store, deps, locked=True))   # listing keepalive: check expiry / renew / price-drop suggestions
    except _Busy:
        print("previous idle publish / buyers round still running; skipping this round")
        return 0
    for k, v in out.items():
        print(f"publish {k}: {v}")
    return 1 if any(str(v).startswith("error:") for v in out.values()) else 0


def buyers_tick(store: Store, deps, *, locked: bool = False) -> dict:
    """One round of buyer conversations and sales -> {step: result} (keys prefixed buyers:). With locked=False takes the lock itself; returns empty if busy."""
    from . import buyers as B
    if not locked:
        try:
            with _idle_lock():
                return buyers_tick(store, deps, locked=True)
        except _Busy:
            print("previous idle publish / buyers round still running; skipping this round")
            return {}
    return {f"buyers:{k}": v for k, v in B.tick(store, deps).items()}


def keepalive_tick(store: Store, deps, *, locked: bool = False, market=None) -> dict:
    """One round of listing keepalive -> {step: result} (keys prefixed keepalive:). market defaults to research.refresh_market (re-search comparables via the runner).
    With locked=False takes the lock itself; returns empty if busy."""
    from . import keepalive as K
    if not locked:
        try:
            with _idle_lock():
                return keepalive_tick(store, deps, locked=True, market=market)
        except _Busy:
            print("previous idle publish / buyers / keepalive round still running; skipping this round")
            return {}
    return {f"keepalive:{k}": v for k, v in K.tick(store, deps, market=market or R.refresh_market).items()}


def main(argv=None, *, store: Store | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gideon.idle")
    sub = ap.add_subparsers(dest="cmd", required=True)
    x = sub.add_parser("register")
    x.add_argument("--name", required=True)
    x.add_argument("--folder", default="", help="subfolder name under /volume1/家/闲置/")
    x.add_argument("--price", type=float)
    x.add_argument("--currency", default="CAD")
    x.add_argument("--condition", default="")
    x.add_argument("--floor", type=float, help="floor price (CAD), optional")
    x.add_argument("--notes", default="")
    for c in ("research", "show"):
        sub.add_parser(c).add_argument("id")
    d = sub.add_parser("draft")
    d.add_argument("id")
    sub.add_parser("list").add_argument("--status", default="")
    sub.add_parser("scan", help="list item folders in the NAS idle directory")
    r = sub.add_parser("run", help="scheduled job: process all registered items, then advance publishing (after approved)")
    sub.add_parser("buyers", help="run one round of buyer conversations and sales only (resend confirmation cards / standing rules / relay decisions / sale cards / read conversations)").add_argument(
        "--real", action="store_true", help="really drive the phone and send cards (dev sessions skip by default)")
    sub.add_parser("keepalive", help="run one round of listing keepalive only (check expiry / renew / read back / price-drop suggestions)").add_argument(
        "--real", action="store_true", help="really drive the phone and send cards (dev sessions skip by default)")
    sub.add_parser("keepalive-release", help="owner confirms the last renewal did not happen -> allow the next renewal (only for unknown / read-back-timeout outcomes)").add_argument("id")
    pb = sub.add_parser("publish", help="advance publishing only (one item or all)")
    pb.add_argument("id", nargs="?", default="")
    sub.add_parser("sell", help="run one round of one-message selling only (write copy / research pricing / resend previews)").add_argument(
        "--real", action="store_true", help="really send previews to the owner (dev sessions skip by default)")
    pv = sub.add_parser("publish-preview", help="print the review / publish text sent to Muse (no DB change, no phone)")
    pv.add_argument("id")
    for c in (r, d, pb):
        c.add_argument("--real", action="store_true", help="really send the card to the owner (dev sessions only save the draft by default)")
    a = ap.parse_args(argv)
    if a.cmd == "scan":
        try:
            print("\n".join(M.list_items()) or "(empty)")
        except M.MediaError as e:
            print(f"⛔ {e}", file=sys.stderr)
            return 1
        return 0
    store = store or default_store()
    if store is None:
        print("⛔ NAS DB not configured (config/backlog.toml store=db)", file=sys.stderr)
        return 2
    real = getattr(a, "real", False) or not os.environ.get(DISPATCH_SESSION_ENV)
    try:
        if a.cmd == "register":
            it = register(store, name=a.name, folder=a.folder, price=a.price, currency=a.currency, condition=a.condition,
                          floor_cad=a.floor, notes=a.notes)
            print(json.dumps(it, ensure_ascii=False))
        elif a.cmd == "list":
            for it in store.list(a.status):
                print(f"{it['id']}  {it['status']:<10} {it['name']}")
        elif a.cmd == "show":
            print(json.dumps(store.get(a.id), ensure_ascii=False, indent=1))
        elif a.cmd in ("research", "draft"):
            print(json.dumps(process(store, a.id, send=elsa_sender(real) if a.cmd == "draft" else None), ensure_ascii=False))
        elif a.cmd == "publish-preview":
            from . import publish as P
            it = store.get(a.id)
            if not it or not it.get("draft"):
                raise IdleError(f"{a.id} has no draft")
            c = P.copy_of(it["draft"])
            n = len(it["draft"].get("images") or ((it["draft"].get("chat") or {}).get("photos")) or [])
            print(json.dumps({"problem": P.copy_problem(c, draft=it["draft"]), "review": P.review_prompt(it["id"], c),
                              "photos": P.photos_prompt(it["id"], n), "publish": P.publish_prompt(it["id"], c, n)},
                             ensure_ascii=False, indent=1))
        elif a.cmd == "publish":
            deps = publish_deps(real)
            if deps is None:
                print("dev sessions don't drive the phone or send cards by default; add --real to run for real")
                return 0
            return publish_tick(store, deps, a.id)
        elif a.cmd == "buyers":
            deps = publish_deps(real)
            if deps is None:
                print("dev sessions don't drive the phone or send cards by default; add --real to run for real")
                return 0
            out = buyers_tick(store, deps)
            print(json.dumps(out, ensure_ascii=False))
            return 1 if any(str(v).startswith("error:") for v in out.values()) else 0
        elif a.cmd == "sell":
            if not real:
                print("dev sessions don't send previews by default; add --real to run for real")
                return 0
            out = sell_tick(store, real)
            print(json.dumps(out, ensure_ascii=False))
            return 1 if any(str(v).startswith("error:") for v in out.values()) else 0
        elif a.cmd == "keepalive-release":
            from . import keepalive as K
            try:
                print(json.dumps(K.release_renew(store, a.id), ensure_ascii=False))
            except ValueError as e:
                print(f"⛔ {e}", file=sys.stderr)
                return 1
        elif a.cmd == "keepalive":
            deps = publish_deps(real)
            if deps is None:
                print("dev sessions don't drive the phone or send cards by default; add --real to run for real")
                return 0
            out = keepalive_tick(store, deps)
            print(json.dumps(out, ensure_ascii=False))
            return 1 if any(str(v).startswith("error:") for v in out.values()) else 0
        elif a.cmd == "run":
            bad = 0
            for it in store.list("registered"):
                try:
                    print(json.dumps(process(store, it["id"], send=elsa_sender(real)), ensure_ascii=False))
                except Exception as e:  # one failure doesn't block others; the reason must be visible
                    bad += 1
                    print(f"⛔ {it['id']} {it['name']}:{type(e).__name__}: {e}", file=sys.stderr)
            deps = publish_deps(real)
            if deps is not None:
                bad += publish_tick(store, deps)
            try:                             # publishing may send Muse's edits back to the chat (reviewing -> chatting): send the new preview in the same round
                so = sell_tick(store, real)
            except Exception as e:  # a selling failure doesn't block other stages; the reason must be visible
                so = {"sell": f"error:{type(e).__name__}"}
                print(f"⛔ sell: {type(e).__name__}: {e}", file=sys.stderr)
            for k, v in so.items():
                print(f"sell {k}: {v}")
            bad += any(str(v).startswith("error:") for v in so.values())
            return 1 if bad else 0
    except (IdleError, M.MediaError, FX.FxError, R.ResearchError, D.DraftError) as e:
        print(f"⛔ {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
