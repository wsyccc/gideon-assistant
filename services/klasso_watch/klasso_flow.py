# -*- coding: utf-8 -*-
"""The LangGraph graph of one klasso-watch round (flowgraph:klasso-watch block in docs/design/klasso-watch-flow.md).

The former 700-line `watch.run` split into a graph: fetch [API / page fallback] → dedup and file items → follow notifications to works → split units → image fingerprints → self-check gate [block / push] → summarize
→ entry-graph push → bookkeeping → stuck alert. Behaviour as before the split (old tests green + replay comparison); rule functions remain in watch.py.
- One cron run is one graph, ⛔ no checkpoint: cross-round state is only seen.json (saved after each pushed / handled push unit = the old commit);
  push idempotency relies on the entry graph ledger + executor request_id; the stuck alert is saved as "sending" before pushing (claim → pushing → result).
- Node = small method; this round's books (seen / msg_seen / unpushed …) hang on `Round`, graph state holds only facts routing looks at.
- Helpers are always taken via the watch module object W (test monkeypatching W.xxx keeps working); ⛔ no direct langgraph import (only via adapters/flowgraph).
"""
from __future__ import annotations

import collections
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TypedDict

from gideon.adapters import flowgraph as GR
from . import video

FLOW = "klasso-watch"
RECURSION = 400                 # about 6 steps per push unit, at most MAX_UNITS + 2 units per round


class KlassoState(TypedDict, total=False):
    rc: int                     # exit code (push failed / not summarized = 1)
    fetch: str                  # fetch: api / page / failed
    first: bool                 # first run (baseline only)
    fresh_n: int                # number of new items to handle
    ui: int                     # index of the current push unit
    n_units: int
    gate: str                   # self-check gate: block (has images but 0 to push) / known (all images pushed before) / go
    summary: str                # compose / generic / retry (text only, model unavailable)
    useless: bool               # no image is informative and there is no text
    st: str                     # entry graph push result
    advanced: bool              # ok_ts advanced this round
    stale: str                  # quiet / send
    videos: bool
    video_step: str


class KlassoFlow:
    """Fetch → feed path → dedup and file conversations → API health → follow notifications → same-body / fallback dedup → split units → (per unit) image fingerprint → self-check gate → summarize
    → compose → entry-graph push → bookkeeping → wrap up → stuck alert."""

    def __init__(self, W, *, fetch, summarize, push, state_path: Path, today, sleep, download, alert_push=None, now=None,
                 transcribe=None, archive=None, faces=None, family_cal=None, convo_spool=None, pin_reply: bool = False,
                 cal_lookup=None, ledger=None, convo_branch=None, video_delivery=None, video_archive=None):
        self.W = W
        self.fetch, self.summarize, self.push, self.state_path, self.today = fetch, summarize, push, state_path, today
        self.sleep, self.download, self.alert_push, self.now = sleep, download, alert_push, now
        self.transcribe, self.archive, self.faces, self.family_cal = transcribe, archive, faces, family_cal
        self.convo_spool, self.pin_reply, self.cal_lookup = convo_spool, pin_reply, cal_lookup
        self.ledger, self.convo_branch = ledger, convo_branch
        self.video_delivery, self.video_archive = video_delivery, video_archive
        self.r = SimpleNamespace()
        self.u: SimpleNamespace | None = None
        self.units: list[list[dict]] = []

    # ---------------------------------------------------------------- helpers

    def log(self, msg: str) -> None:
        self.W.tprint(msg)

    def ops_push(self, title: str, body: str, rid: str) -> str:
        return (self.alert_push or self.push)(title, body, rid)

    def alert(self, kind: str, title: str, body: str) -> None:
        """Ops alerts go to Alex only: one per kind per day (request_id by day; if not delivered, re-pushed next round with the same id, the executor replays)."""
        r = self.r
        if r.alerted.get(kind) == r.day:
            return
        st = self.ops_push(title, body, f"klasso-alert-{kind}-{r.day}")
        self.log(f"alert push: {st} —— {title}")
        if st in ("succeeded", "unknown"):
            r.alerted[kind] = r.day

    def api_alert(self, title: str, body: str, rid: str) -> str:
        """API ops alerts (feed / conversation API unreadable): Alex only; one per kind per day (including school.klasso_search ones)."""
        W = self.W
        st = W.ops_alert_once("klasso-api", self.r.day, lambda: self.ops_push(title, body, rid),
                              ledger=self.state_path.parent / W.OPS_LEDGER)
        self.log(f"alert push: {st} —— {title}")
        return st

    def cleanup(self) -> None:
        u, self.u = self.u, None
        if u is not None and getattr(u, "tmp", None) is not None:
            u.tmp.cleanup()

    # ---------------------------------------------------------------- read state / fetch

    def load(self, s: KlassoState) -> KlassoState:
        from gideon.msgentry import ledger as L
        W, r = self.W, self.r
        r.lg_open = self.ledger or L.memory_ledger()
        st = r.state = W.load_state(self.state_path)
        r.seen = list(st.get("seen", []))
        r.conv_sigs = set(st.get("conv_sigs", []))
        r.first = "seen" not in st
        r.content_seen = list(st.get("content_seen", []))          # body hashes of pushed messages (one notice sent to several conversations is pushed once)
        r.fails = int(st.get("fails", 0))
        r.day = self.today.isoformat()
        r.alerted = {k: v for k, v in dict(st.get("alerted", {})).items() if v == r.day}   # once a day: other days' records are useless (⛔ they only pile up)
        r.shell_counts = {k: int(v) for k, v in st.get("shell_counts", {}).items()}   # conversation → consecutive rounds that fetched only the shell
        r.api_convs = set(st.get("api_convs", []))                  # conversations already read via API (first API read only backfills recent days with new attachments)
        r.unpushed = list(st.get("unpushed", []))                   # message identities blocked by self-check / not pushed as this item / recorded silently
        r.img_seen = [x for x in st.get("img_seen", []) if isinstance(x, dict)]   # image content fingerprint ledger {sha, ph}
        r.img_assets = list(st.get("img_assets", []))               # asset ids pushed
        r.video_seen = dict.fromkeys(st.get("video_seen", []))
        r.api_alerted = bool(st.get("api_alerted", False))
        r.api_fail_rounds = int(st.get("api_fail_rounds", 0))      # consecutive rounds where the conversation API missed some conversation
        r.feed_snap = {k: v for k, v in st.get("feed_snap", {}).items() if isinstance(v, dict)}
        r.notif_wait = {k: float(v) for k, v in (st.get("notif_wait") or {}).items() if isinstance(v, (int, float))}
        r.t_now = (self.now or (lambda: datetime.now(timezone.utc)))()
        r.unpushed_since = float(st.get("unpushed_since") or r.t_now.timestamp())
        # rounds where a "You:" conversation was not opened: [time skipped, start time of the latest complete round without blind spots before it (0 = unknown)]
        r.blind_ts = [[float(b), 0.0] if isinstance(b, (int, float)) else [float(b[0]), float(b[1])] for b in st.get("blind_ts", [])
                      if isinstance(b, (int, float)) or (isinstance(b, list) and len(b) == 2 and all(isinstance(x, (int, float)) for x in b))]
        r.clean_ts = float(st.get("clean_ts") or 0)
        # conversation → the latest round where the API read it whole and its new messages were all handled: {t, old, n, sig}
        r.conv_ok = {str(k): dict(v) for k, v in (st.get("conv_ok") or {}).items()
                     if isinstance(v, dict) and all(isinstance(v.get(x), (int, float)) for x in ("t", "old", "n"))}
        r.ok_stale = dict(st.get("ok_stale") or {}) if isinstance(st.get("ok_stale"), dict) else {}
        r.ok_wait_since = float(st.get("ok_wait_since") or 0)
        r.convo_tries = {str(k): int(v) for k, v in (st.get("convo_tries") or {}).items() if isinstance(v, int)}
        r.silent_ids = []                                           # conversation message ids read via API, recorded but not pushed
        if "blind_ts" not in st:                                    # this ledger did not exist before the upgrade: move its start to now
            r.unpushed_since = max(r.unpushed_since, r.t_now.timestamp())
        r.feed_api_alerted = bool(st.get("feed_api_alerted", False))
        r.feed_api_fails = int(st.get("feed_api_fails", 0))
        r.feed_when = {k: v for k, v in st.get("feed_when", {}).items() if isinstance(v, str)}
        r.msg_seen = list(st.get("msg_seen", []))
        r.msg_baseline = "msg_seen" not in st
        r.msg_set = set(r.msg_seen)
        r.msg_pending, r.shell_sigs, r.reread_sigs = {}, set(), set()
        r.reread_prev = set(st.get("reread_sigs", []))
        r.api_ok = r.api_fail = 0
        r.api_read = {}
        r.pushed_keys, r.waiting, r.fresh = [], [], []
        r.snap_refresh, r.waiting_targets, r.dup_wait = {}, {}, {}
        r.ok_ts, r.unhandled, r.saved = 0.0, [], None
        return {"rc": 0, "first": r.first}

    def fetch_node(self, s: KlassoState) -> KlassoState:
        W, r = self.W, self.r
        try:
            r.data = W.fetch_with_retry(r.conv_sigs, fetch=self.fetch, sleep=self.sleep)
        except W.FetchError as e:
            r.err = e
            r.fails += 1
            self.log(f"Klasso fetch failed (consecutive round {r.fails}): {e}")
            return {"fetch": "failed"}
        return {"fetch": "api" if r.data.get("feed_api") is not None else "page"}

    def fetch_failed(self, s: KlassoState) -> KlassoState:
        W, r, e = self.W, self.r, self.r.err
        if e.kind == "login":
            if r.fails >= W.FAIL_ALERT_AFTER:
                self.alert("login", "Klasso 登录失效", "friday 上 Gideon 专用窗口需要重新登录 Klasso(Google 登录)。" + str(e)[:80])      # alerts to Alex: Chinese by design
        elif r.fails >= W.FAIL_ALERT_AFTER:
            self.alert("fetch", "Klasso 监看连续抓不到", f"已连续 {r.fails} 轮抓取失败:{str(e)[:120]}")
        W.save_state(self.state_path, {**r.state, "fails": r.fails, "alerted": r.alerted})
        return {"rc": 1}

    def feed_api(self, s: KlassoState) -> KlassoState:
        """Read the feed through the site API: key = item:<site id>, images of all pages."""
        r = self.r
        r.feed_path = "api"
        r.feed_items = [dict(it) for it in r.data["feed_api"]]
        for it in r.feed_items:
            r.feed_when.pop(it["key"], None)
            r.feed_when[it["key"]] = it.get("when", "")
        r.feed_api_alerted, r.feed_api_fails = False, 0
        return {}

    def feed_page(self, s: KlassoState) -> KlassoState:
        """Feed API not read / the fetcher does not read APIs: read the web page; alert only after API_FAIL_ALERT_AFTER consecutive rounds (one blip is silent)."""
        W, r = self.W, self.r
        r.feed_path = "page"
        r.feed_items = W.parse_feed(r.data.get("feed", ""))
        W.attach_feed_images(r.feed_items, r.data.get("feed_images", []))
        if "feed_api" not in r.data:                       # key absent = this fetcher does not read the API
            return {}
        r.feed_api_fails += 1
        if r.first or r.feed_api_alerted:
            pass
        elif r.feed_api_fails < W.API_FAIL_ALERT_AFTER:
            self.log(f"feed API not read this round (consecutive round {r.feed_api_fails}), fell back to the web page; no alert for a single blip, alert after {W.API_FAIL_ALERT_AFTER} consecutive rounds")
        else:
            st = self.api_alert("Klasso 动态接口读不到,已退回读网页",
                                f"动态接口(api/person/parent/feed)已连续 {r.feed_api_fails} 轮没截到或形状变了,已退回读网页(多页帖可能只拿到第 1 张图)。"
                                "触发:klasso-watch 定时轮。请开发看一眼接口解析。", f"klasso-alert-feedapi-{r.day}-r{r.feed_api_fails}")
            r.feed_api_alerted = st in ("succeeded", "unknown", "merged")
        return {}

    def feed_switch(self, s: KlassoState) -> KlassoState:
        """Did the feed path (web page ↔ API) switch: the latest switch {ts, to}; posts recorded as switched → time of recording."""
        r = self.r
        prev = r.state.get("feed_path", "page")           # key absent = it always read the web page before
        r.switch = dict(r.state.get("feed_switch") or {})
        if r.first:
            r.switch = {}
        elif r.feed_path != prev:
            r.switch = {"ts": r.t_now.timestamp(), "to": r.feed_path}
        fm = r.state.get("feed_migrated") or {}
        r.migrated = {k: float(v) for k, v in (fm.items() if isinstance(fm, dict) else ())
                      if isinstance(k, str) and isinstance(v, (int, float))}
        return {}

    def feed_migrate(self, s: KlassoState) -> KlassoState:
        """In the switch window: posts older than the switch that the timestamp shows were pushed by the other path are only recorded; unrecognised ones older than CATCHUP_DAYS before the switch are only recorded too.
        Within one minute, count "pushed by the other path − already matched by this one" and push the surplus; posts appearing after the switch are not matched by time. The window spans rounds."""
        W, r = self.W, self.r
        seen0 = set(r.seen)                                # only those really pushed / handled (in seen) count
        page_seen = [k[len("feed:"):].rpartition("#")[0] for k in r.seen if k.startswith("feed:")]
        api_seen = [v for k, v in r.feed_when.items() if k in seen0]
        other, same = (page_seen, api_seen) if r.feed_path == "api" else (api_seen, page_seen)
        budget = collections.Counter(other)
        budget.subtract(collections.Counter(same))
        sw_ts = float(r.switch["ts"])
        for it in r.feed_items:
            if it["key"] in seen0:
                continue
            created = it.get("created") or W._when_epoch(it.get("when", "")) or r.t_now.timestamp()
            if created > sw_ts:                            # ⛔ no margin: a post made after the switch is not matched by time even within the same minute
                continue
            if it.get("created") is None and created > sw_ts - 60:     # the web path is minute-precise: for the switch minute rather push twice than miss
                continue
            w = it.get("when", "")
            matched = budget[w] > 0
            if matched or created < sw_ts - W.CATCHUP_DAYS * 86400:
                if matched:
                    budget[w] -= 1
                r.seen.append(it["key"])
                r.migrated[it["key"]] = r.t_now.timestamp()
                self.log(f"feed {w} path switch (→{r.feed_path}): " + ("timestamp matches one pushed by the other path" if matched else "old post") + ", recorded, not pushed")
        return {}

    # ---------------------------------------------------------------- dedup and file items

    def convs(self, s: KlassoState) -> KlassoState:
        """Feed + notifications + conversations form this round's items; conversations dedup by message id (API) / single content block (page fallback), keeping only new messages."""
        W, r = self.W, self.r
        items = r.feed_items + W.parse_notifications(r.data["notifications"])
        items += [{**W.conv_item(c["sig"], c["id"], c["full"], c.get("images"), c.get("api"), c.get("api_note", "")),
                   "api_page": int(c.get("api_page") or 0), "api_idless": int(c.get("api_idless") or 0)} for c in r.data["convs"]]
        r.new_sigs = set(r.data.get("conv_sigs", []))
        if r.data.get("you_skipped"):                      # after a parent replies the preview reads "You:": not opened this round, an adjacent new teacher message may be missed
            r.blind_ts.append([max(r.t_now.timestamp(), float(r.data.get("you_skipped_at") or 0)), r.clean_ts])
            self.log(f"{r.data['you_skipped']} conversations have our own message as latest preview, not opened; recorded in blind_ts this round (gmail does not use this round as evidence)")
        kept: list[dict] = []
        for it in items:
            if it["kind"] != "消息":
                kept.append(it)
            elif it.get("api") is not None:
                self.conv_api(it, it["key"].split(":")[1], kept)
            else:
                self.conv_web(it, it["key"].split(":")[1], kept)
        r.items = kept
        return {}

    def _api_new(self, cid: str, msgs: list[dict], dated: dict, known_conv: bool) -> tuple[list[dict], list[dict]]:
        """One conversation read via API → (new messages, resend items whose text the page fallback pushed without attachments); old-path / first-time / pre-API ones are only recorded."""
        W, r, A = self.W, self.r, self.W.A
        new, catch = [], []
        for m in msgs:
            mid = f"api:{m['id']}"
            dk = dated.get(m["id"], "")
            sk = W.sent_key(cid, m)
            if mid in r.msg_set:
                if m.get("preview_only") and sk not in r.unpushed:     # preview messages recorded by id before the upgrade: add to unpushed (not full-text evidence)
                    r.unpushed.append(sk)
                if dk and dk not in r.msg_set and sk not in r.unpushed:   # backfill the dated identity (not for preview-only / not surely pushed ones)
                    r.msg_seen.append(dk)
                    r.msg_set.add(dk)
                continue
            fresh_atts = [a for a in m["attachments"] if a["asset"] not in (r.video_seen if a.get("kind") == "video" else r.img_assets)]
            web_pushed = bool(dk and dk in r.msg_set) and sk not in r.msg_set   # only the dated identity counts
            if web_pushed and fresh_atts and A.age_days(m, r.t_now) <= W.CATCHUP_DAYS:
                catch.append(m)                            # page fallback pushed text only: attachment missed → resend item
                continue
            if sk in r.msg_set or W.old_path_seen(cid, m, r.msg_set, dk):   # baseline for the dedup switch: pushed by the old path → record only
                r.msg_seen.extend([mid, sk])
                r.msg_set.update((mid, sk))
                r.unpushed.append(sk)                      # recorded by the old path ≠ surely pushed: gmail does not use it as evidence
                r.silent_ids.append(m["id"])
                self.log(f"conversation {cid[:18]} message {m['id'][-8:]} already pushed by the old path, API path records only")
                continue
            if r.first or (not known_conv and not (fresh_atts and A.age_days(m, r.t_now) <= W.CATCHUP_DAYS)):
                r.msg_seen.append(mid)                     # first time / pre-API old messages: silently marked seen
                r.msg_set.add(mid)
                if dk:                                     # record the dated identity too: an API blip falling back to the page must not push it as new
                    r.msg_seen.append(dk)
                    r.msg_set.add(dk)
                r.unpushed.append(sk)
                r.img_assets.extend(x["asset"] for x in fresh_atts if x.get("kind") != "video")
                r.video_seen.update(dict.fromkeys(x["asset"] for x in fresh_atts if x.get("kind") == "video"))
                r.silent_ids.append(m["id"])
                continue
            new.append(m)
        return new, catch

    def conv_api(self, it: dict, cid: str, kept: list[dict]) -> None:
        """Conversation read via API: identity is the message id, attachments only those of that message."""
        W, r, A = self.W, self.r, self.W.A
        r.api_ok += 1
        r.shell_counts.pop(cid, None)                      # read by API = no longer "consecutively shell only"
        msgs, known_conv = it["api"], cid in r.api_convs
        dated = W.api_dated_keys(cid, msgs)
        if self.convo_spool is not None:                   # the whole exchange goes to convo-cal every round; it never raises
            self.convo_spool(cid, msgs)
        new, catch = self._api_new(cid, msgs, dated, known_conv)
        r.api_convs.add(cid)
        # a new message came as preview only (no full text): what goes out is incomplete → record in unpushed
        r.unpushed.extend(k for k in (W.sent_key(cid, m) for m in new if m.get("preview_only")) if k not in r.unpushed)
        ts = [W._iso(m.get("created", "")) for m in msgs]
        old = min(ts) if ts and all(ts) else r.t_now.timestamp()   # none / some with unreadable time: treat this page as starting now
        n_page = max(len(msgs), it.get("api_page") or 0) if ts and all(ts) else W.API_PAGE_MSGS
        if it.get("api_idless"):                           # messages without id: this round does not count as fully read (signature not recorded, ok_ts not advanced)
            r.shell_sigs.add(it.get("sig", ""))
            self.log(f"conversation {cid[:18]}: {it['api_idless']} messages without id in the API, round not counted as fully read (signature not recorded, ok_ts not advanced)")
        else:
            r.api_read[cid] = {"old": old, "n": n_page, "sig": it.get("sig", "")}
        if r.first:
            it["text"], it["images"] = "\n\n".join(A.message_text(m) for m in msgs)[-8000:], []
            kept.append(it)
            return
        if catch:                                          # text pushed by page fallback but attachments not: a separate "resend missed attachments" item
            ck = f"conv:{cid}:api-catch:{W._h('|'.join(m['id'] for m in catch))}"
            kept.append({**it, "key": ck, "text": "\n\n".join(A.message_text(m) for m in catch), "catchup": True, "att_catch": True, "reply_to": {},
                         **self._message_media(catch)})
            r.msg_pending[ck] = [f"api:{m['id']}" for m in catch] + [W.sent_key(cid, m) for m in catch]
            self.log(f"conversation {cid[:18]}: {len(catch)} messages had text pushed by page fallback without attachments, resending attachments")
        if not new:
            if not catch:
                self.log(f"conversation {cid[:18]}: no new message in the API (by message id), not pushing")
            return
        full = [m for m in new if not m.get("preview_only")]
        it["text"] = "\n\n".join(A.message_text(m) for m in new)
        it.update(self._message_media(new))
        it["catchup"] = not known_conv                     # recent image messages on the first API read: resend missed attachments
        it["reply_to"] = {k: v for k, v in (("teacher", new[-1].get("sender")), ("teacher_id", new[-1].get("sender_id"))) if v}
        it["key"] = f"conv:{cid}:api:{W._h('|'.join(m['id'] for m in new))}"
        it["snip_texts"] = [A._md_text(m.get("text", "")) for m in full]   # each message's text: identifies the same one across sources
        it["snip_at"] = [W._iso(m.get("created", "")) or None for m in full]   # send time of each: the fallback mail must line up
        it["snip_preview"] = len(full) < len(new)          # preview only: ⛔ neither record nor compare as full text
        it["msg_ids"] = [m["id"] for m in new]             # the entry graph recognises by message id
        r.msg_pending[it["key"]] = ([f"api:{m['id']}" for m in new] + [W.sent_key(cid, m) for m in new]
                                    + [f"{cid}:{k}" for m in new for k, _ in W.conv_blocks(m["text"])]
                                    + [dated[m["id"]] for m in new if m["id"] in dated])
        kept.append(it)

    def _message_media(self, messages: list[dict]) -> dict:
        attachments = [a for m in messages for a in m["attachments"]]
        videos = [a for a in attachments if a.get("kind") == "video"]
        return {"images": list(dict.fromkeys(a["url"] for a in attachments if a.get("kind") != "video" and a["asset"] not in self.r.img_assets)),
                **({"videos": videos, "video_has_text": any(self.W.meaningful_text(m["text"]) for m in messages)} if videos else {})}

    def conv_web(self, it: dict, cid: str, kept: list[dict]) -> None:
        """Conversation the API did not read: fall back to page scraping, dedup by "sender + clock time / dated identity + single content block"; shell only → no push, refetch next round."""
        W, r = self.W, self.r
        r.api_fail += 1
        if it.get("sig", "") not in r.reread_prev:         # reopen next round for the API to read (one already reopened and still unread is recorded)
            r.reread_sigs.add(it.get("sig", ""))
        self.log(f"conversation {cid[:18]} not read by API" + (f" ({it['api_note']})" if it.get("api_note") else "") + ", falling back to page scraping")
        dts = W.web_dated_keys(cid, it["text"], r.t_now.astimezone(W.TZ))
        clean, segs, n_shell = W.strip_shell(it["text"])
        if not segs:                                       # content missing (shell only / no message header): no push, not marked read, refetch next round
            r.shell_counts[cid] = r.shell_counts.get(cid, 0) + 1
            r.shell_sigs.add(it.get("sig", ""))
            what = "title bar / shell only" if n_shell else "no message with a \"sender |time\" header, the right pane probably did not load"
            self.log(f"conversation {cid[:18]} content missing ({what}, consecutive round {r.shell_counts[cid]}), not pushing, not marking read, refetch next round")
            if r.shell_counts[cid] >= W.SHELL_ALERT_AFTER:
                self.alert(f"shell-{cid}", "Klasso 会话抓不到正文", f"会话 {cid[:24]} 连续 {r.shell_counts[cid]} 轮只抓到标题栏没有正文(没推给家人),可能需要在 Klasso 里点开看。")
            if r.first:
                it["text"] = ""
                kept.append(it)
            return
        r.shell_counts.pop(cid, None)
        it["text"] = clean if n_shell else W.drop_preamble(it["text"])
        idents = [f"{cid}:id:{g['ident']}" for g in segs]
        ignore_h: set[str] = set()
        # stable identity: pushed ones (conversation + sender + clock time, or dated identity) are not pushed again when refetched; edited ones are not blocked
        done = [not g["edited"] and (i in r.msg_set or bool(dk and dk in r.msg_set)) for g, i, dk in zip(segs, idents, dts)]
        if any(done):
            done_ids = {i for i, dn in zip(idents, done) if dn}
            idents = [i for i in idents if i not in done_ids]
            done_h = {W._bh(k) for g, dn in zip(segs, done) if dn for k, _ in W.conv_blocks(g["body"])}
            live_h = {W._bh(k) for g, dn in zip(segs, done) if not dn for k, _ in W.conv_blocks(g["body"])}
            ignore_h = done_h - live_h
        blocks = [(f"{cid}:{k}", b) for k, b in W.conv_blocks(it["text"])] if it["text"].strip() else []
        newb = [(k, b) for k, b in blocks if k not in r.msg_set and W._bh(k) not in ignore_h]
        # the dated identity is given only to message segments whose body blocks are all in "pushed now + seen long ago" and have no landing field shorter than MIN_BLOCK
        covered = {W._bh(k) for k, _ in newb} | {W._bh(k) for k, _ in blocks if k in r.msg_set}
        covered_texts = [re.sub(r"\s+", " ", b) for k, b in blocks if W._bh(k) in covered]
        idents += [dk for g, dk, dn in zip(segs, dts, done)
                   if dk and not dn and (hs := {W._bh(k) for k, _ in W.conv_blocks(g["body"])}) and hs <= covered
                   and not W._short_paras(g["body"], covered_texts)]
        if r.msg_baseline or r.first:
            it["images"] = W.block_images(it.get("images"), blocks, {k for k, _ in blocks}) if r.first else []
            r.msg_seen.extend(k for k, _ in newb)
            r.msg_seen.extend(i for i in idents if ":dt:" not in i)   # baseline not pushed: ⛔ no dated identity
            if not r.first:
                self.log(f"conversation {cid[:18]} migration: {len(newb)} blocks recorded as seen, not pushed")
                return
            kept.append(it)
            return
        if not newb:
            self.log(f"conversation {cid[:18]} has no new message (signature drift / image count change does not count), not pushing")
            return
        it["images"] = W.block_images(it.get("images"), blocks, {k for k, _ in newb})   # images of old blocks are not pushed along
        it["text"] = "\n\n".join(b for _, b in newb)
        it["titled"] = False                               # only new message blocks left: no conversation title line
        it["key"] = f"conv:{cid}:{W._h(it['text'])}"
        r.msg_pending[it["key"]] = [k for k, _ in newb] + idents
        kept.append(it)

    def conv_health(self, s: KlassoState) -> KlassoState:
        """Conversation API not read: tell Alex once only after API_FAIL_ALERT_AFTER consecutive rounds (rounds that opened conversations), reset on recovery; then into the school content cache."""
        W, r = self.W, self.r
        if r.api_fail:
            r.api_fail_rounds += 1
            if r.api_alerted:
                pass
            elif r.api_fail_rounds < W.API_FAIL_ALERT_AFTER:
                self.log(f"conversation API missed {r.api_fail} conversations this round (consecutive round {r.api_fail_rounds}); no alert for a single blip, alert after {W.API_FAIL_ALERT_AFTER} consecutive rounds")
            else:
                st = self.api_alert("Klasso 接口读取失败,已退回网页抓取",
                                    f"已连续 {r.api_fail_rounds} 轮有会话没能从 Klasso 自己的接口读到消息(这轮 {r.api_fail} 个;页面接口可能变了),"
                                    "已退回网页抓取 + 图片指纹账本(不会重推旧图,网页没认出消息的不推家人)。触发:klasso-watch 定时轮,详情见 watch.log。"
                                    "请开发看一眼接口解析。", f"klasso-alert-api-{r.day}-r{r.api_fail_rounds}")
                r.api_alerted = st in ("succeeded", "unknown", "merged")
        elif r.api_ok:
            r.api_alerted, r.api_fail_rounds = False, 0
        W._cache(r.items, self.today)                      # everything scanned goes into the school content cache; a failure does not affect watching
        seen = set(r.seen)
        r.fresh = [it for it in r.items if it["key"] not in seen]
        return {"fresh_n": len(r.fresh)}

    def baseline(self, s: KlassoState) -> KlassoState:
        W, r = self.W, self.r
        self.log(f"first run, building the baseline ({len(r.items)} items), not pushing")
        r.feed_snap.update({it["key"]: W.feed_snapshot(it) for it in r.feed_items})
        r.video_seen.update(dict.fromkeys(a["asset"] for it in r.feed_items for a in it.get("videos", ())))
        keys = [it["key"] for it in r.items]
        hs = [h for h in (W.content_hash(it["text"], it.get("titled", True)) for it in r.items if it["kind"] == "消息") if h]
        W.save_state(self.state_path, {"seen": keys[-W.SEEN_CAP:], "conv_sigs": sorted(r.new_sigs - r.shell_sigs - r.reread_sigs),
                                       "shell_counts": r.shell_counts, "content_seen": hs[-W.SEEN_CAP:], "msg_seen": r.msg_seen[-W.MSG_SEEN_CAP:],
                                       "fails": 0, "alerted": r.alerted, **self.extras()})
        W.mark_quiet(r.lg_open, r.silent_ids)
        return {"rc": 0}

    # ---------------------------------------------------------------- follow notifications / dedup / split units

    def notifs(self, s: KlassoState) -> KlassoState:
        """Notification = pointer: follow to the item it refers to, push only additions; unread comments wait NOTIF_WAIT first; not found → log, no push."""
        W, r = self.W, self.r
        fresh_feed = {it["key"] for it in r.fresh if it["kind"] == "动态"}
        resolved = []
        migrating = {k for k, ts in r.migrated.items() if r.t_now.timestamp() - ts < W.MIGRATE_GRACE}
        now_ts = r.t_now.timestamp()
        for it in r.fresh:
            if it["kind"] != "通知":
                resolved.append(it)
                continue
            why, tgt = W.notif_target(it, r.feed_items, fresh_feed, r.feed_snap, r.img_assets, r.migrated, migrating)
            if why == W.UNREAD:
                t0 = r.notif_wait.setdefault(it["key"], now_ts)
                if now_ts - t0 < W.NOTIF_WAIT:
                    self.log(f"notification 「{it['text'][:60]}」: comment not read this round, look again next round (waited {int(now_ts - t0)}s)")
                    r.waiting.append(it)
                    if tgt and tgt.get("target"):
                        r.waiting_targets.setdefault(tgt["target"], set()).add(tgt["comment"]["actor"])
                    continue                               # not in pushed_keys: still new next round
                self.log(f"notification 「{it['text'][:60]}」: comment still unread after {W.NOTIF_WAIT // 60} min, pushing that it was not read")
            if tgt is None:
                self.log(f"notification 「{it['text'][:60]}」 not pushed: {why}")
                r.pushed_keys.append(it["key"])
                r.notif_wait.pop(it["key"], None)
                continue
            self.log(f"notification 「{it['text'][:60]}」 " + (f"followed to {tgt['target']}, pushing additions only" if tgt.get("target") else f"push: {why}"))
            resolved.append(tgt)
        r.fresh = resolved
        if not resolved:
            self.log("no new Klasso content")
        return {"fresh_n": len(resolved)}

    def _settle_silent(self, it: dict, *, sent_only: bool) -> None:
        """Not pushed this round (same body pushed elsewhere / covered by a fallback / images all pushed / blocked…): mark seen; identity into unpushed, gmail does not use it as evidence."""
        r = self.r
        r.msg_seen.extend(r.msg_pending.get(it["key"], []))
        sent = [k for k in r.msg_pending.get(it["key"], []) if k.startswith("sent:")]
        r.unpushed.extend(sent if sent_only else [it["key"], *sent])

    def dedup(self, s: KlassoState) -> KlassoState:
        """One notice (same body hash) in several conversations is pushed once; ones Gmail already pushed from a notification mail, or the EXS group as an announcement of identical text, are not re-pushed."""
        W, r = self.W, self.r
        ordered = sorted(r.fresh, key=lambda it: W.KIND_ORDER.get(it["kind"], 9))
        round_hashes: set[str] = set()
        out = []
        for it in ordered:
            if self.video_delivery is not None and it.get("videos"):
                out.append(it)  # an identical notice or Gmail summary cannot replace the attachment; videos are deduped by resource
                continue
            h = W.content_hash(it["text"], it.get("titled", True)) if it["kind"] == "消息" and not it.get("att_catch") else ""
            if h and h in round_hashes:                   # another identical body this round: mark seen only after that one is really pushed (if it fails, this one retries)
                self.log(f"conversation {it['key'][:30]} has the same body as another this round (hash {h}), mark seen after that one is pushed")
                r.dup_wait.setdefault(h, []).append(it)
                continue
            who = "" if it.get("catchup") else self.covered(it)
            if who:
                self.log(f"{it['kind']} {it['key'][:30]} {who} (ledger), not pushing again")
                r.pushed_keys.append(it["key"])
                self._settle_silent(it, sent_only=True)
                continue
            if h and h in r.content_seen:
                self.log(f"conversation {it['key'][:30]} duplicates pushed content (hash {h}), not pushing again")
                r.pushed_keys.append(it["key"])
                self._settle_silent(it, sent_only=True)
                continue
            if h:
                round_hashes.add(h)
            out.append(it)
        r.ordered = out
        return {}

    def split_units(self, s: KlassoState) -> KlassoState:
        """Push units: each message and feed post is its own (with its images, at most MAX_UNITS); notifications merge into one; ones with neither text nor image merge into one reminder."""
        W, r = self.W, self.r
        notifs = [it for it in r.ordered if it["kind"] == "通知"][:W.MAX_PER_PUSH]
        items = [it for it in r.ordered if it["kind"] != "通知"]
        full = [it for it in items if W.meaningful_text(it["text"]) or it.get("images") or it.get("videos")]
        empties = [it for it in items if it not in full]
        units = [[it] for it in full[:W.MAX_UNITS]]
        if notifs:
            units.append(notifs)
        if empties:
            units.append(empties)
        self.units = units
        return {"ui": -1, "n_units": len(units)}

    def next_unit(self, s: KlassoState) -> KlassoState:
        self.cleanup()                                    # the previous unit's temp image dir is deleted once used
        ui = s.get("ui", -1) + 1
        self.videos = iter({})
        has_videos = False
        if self.video_delivery is not None and ui < len(self.units):
            assets = {v["asset"]: v for it in self.units[ui] for v in it.get("videos", ()) if v["asset"] not in self.r.video_seen}
            self.videos = iter(assets.values())
            has_videos = bool(assets)
        return {"ui": ui, "gate": "", "summary": "", "useless": False, "st": "", "videos": has_videos}

    def video_next(self, s: KlassoState) -> KlassoState:
        self.clip = next(self.videos, None)
        if not self.clip:
            return {"video_step": "done"}
        if self.video_delivery.existing(self.clip["asset"]):
            return {"video_step": "read"}
        if self.u is None:
            self.u = SimpleNamespace(tmp=tempfile.TemporaryDirectory(prefix="klasso-media-"))
        self.clip_dir = Path(self.u.tmp.name) / video.resource_key(self.clip["asset"])
        self.clip_dir.mkdir()
        return {"video_step": "download"}

    def video_download(self, s: KlassoState) -> KlassoState:
        self.clip_source = self.clip_dir / "original.mp4"
        return {"video_step": "check" if video.download(self.clip["url"], self.clip_source) else "download_failed"}

    def video_check(self, s: KlassoState) -> KlassoState:
        self.clip_path = self.clip_source
        if self.video_archive and not self.video_archive(self.clip["asset"], self.clip_source):
            self.log("saving the original Klasso video to the NAS failed")
        step, self.clip_duration = video.inspect_video(self.clip_path)
        return {"video_step": step}

    def video_compress(self, s: KlassoState) -> KlassoState:
        self.clip_path = self.clip_dir / "compressed.mp4"
        if video.compress(self.clip_source, self.clip_path, self.clip_duration):
            step, self.clip_duration = video.inspect_video(self.clip_path)
            if step == "ready":
                return {"video_step": "ready"}
        return {"video_step": "fallback"}

    def video_send(self, s: KlassoState) -> KlassoState:
        result = self.video_delivery.media(self.clip["asset"], self.clip_path, self.clip_duration)
        return {"video_step": "fallback" if result == "failed" else result}

    def video_fallback(self, s: KlassoState) -> KlassoState:
        source = self.clip_source if s["video_step"] != "download_failed" else None
        poster = video.cover(self.clip, source, self.clip_dir)
        return {"video_step": self.video_delivery.fallback(self.clip["asset"], poster)}

    def video_read(self, s: KlassoState) -> KlassoState:
        return {"video_step": self.video_delivery.reconcile(self.clip["asset"])}

    def video_record(self, s: KlassoState) -> KlassoState:
        st = s["video_step"]
        self.log(f"Klasso video delivery {st} ({video.resource_key(self.clip['asset'])[:12]})")
        if st == "verified":
            self.r.video_seen[self.clip["asset"]] = None
        return {}

    # ---------------------------------------------------------------- per unit: image fingerprint → self-check gate → summarize → compose → push → record

    def fingerprint(self, s: KlassoState) -> KlassoState:
        """Download new images (pushed asset ids are not) → dedup by content fingerprint (in the ledger / batch already); comment notifications attach the referred item's photos (deduped within the batch only)."""
        W, A = self.W, self.W.A
        r = self.r
        unit = self.units[s["ui"]]
        self.cleanup()                                      # video temp files are done with
        u = self.u = SimpleNamespace(unit=unit, kind=unit[0]["kind"], generic=False, rendered=None, pdf_chars=0, pdf_cut=False,
                                     attach=[], evidence="", summary=None, found=[], title="", body="")
        u.tmp = tempfile.TemporaryDirectory(prefix="klasso-img-")
        td = Path(u.tmp.name)
        u.urls_all = list(dict.fromkeys(x for it in unit for x in it.get("images", [])))
        videos = [v for it in unit for v in it.get("videos", ())] if self.video_delivery is not None else []
        if videos:
            covers = {A.asset_id(v.get("cover", "")) for v in videos}
            u.urls_all = [x for x in u.urls_all if A.asset_id(x) not in covers]
        urls_new = [x for x in u.urls_all if not A.asset_id(x) or A.asset_id(x) not in r.img_assets]
        u.urls, u.over = urls_new[:W.MAX_IMAGES], len(urls_new) - W.MAX_IMAGES
        u.has_text = any(W.meaningful_text(it["text"]) for it in unit)
        if videos:
            u.has_text = any(it.get("video_has_text", W.meaningful_text(it["text"])) for it in unit)
        u.label = W.KIND_LABEL.get(u.kind, u.kind)
        got = self.download(u.urls, td) if u.urls else []
        dl, u.docs = got if isinstance(got, tuple) else (got, [])
        u.batch, u.paths, u.dup = [], [], 0
        for p in dl:
            fp = A.fingerprint(p.read_bytes())
            if A.fp_known(fp, r.img_seen + u.batch):
                u.dup += 1
                continue
            u.batch.append(fp)
            u.paths.append(p)
        u.fails = len(u.urls) - len(dl) - len(u.docs)
        u.n_known = (len(u.urls_all) - len(u.urls)) + u.dup
        ctx_urls = list(dict.fromkeys(x for it in unit for x in it.get("ctx_images", []) if x not in u.urls_all))[:max(0, W.MAX_IMAGES - len(u.paths))]
        u.ctx_fail = 0
        if ctx_urls:                                       # comment notification attaches the referred item's photos: again even if pushed before, ⛔ not recorded in the push ledger
            (td / "ctx").mkdir()
            cgot = self.download(ctx_urls, td / "ctx")
            cdl = cgot[0] if isinstance(cgot, tuple) else cgot
            u.ctx_fail = len(ctx_urls) - len(cdl)
            ctx_fps: list[dict] = []
            for p in cdl:
                fp = A.fingerprint(p.read_bytes())
                if not A.fp_known(fp, u.batch + ctx_fps):
                    ctx_fps.append(fp)
                    u.paths.append(p)
        if videos and not (u.has_text or u.urls_all or ctx_urls):
            u.why = "视频附件已单独处理"
            return {"gate": "known"}
        return {"gate": self._gate(u)}

    def _gate(self, u: SimpleNamespace) -> str:
        """Pre-send self-check: the page reports images but 0 are to be pushed → block (alert Alex, ⛔ not silent); all images pushed → known; otherwise go."""
        clear = not u.paths and not u.docs and not u.fails
        reported = sum(int(it.get("images_total") or 0) for it in u.unit)   # only the image count the page reports (feed)
        if reported > 0 and not u.has_text and clear and not u.unit[0].get("catchup"):
            u.why = f"页面报告 {reported} 张图,账本过滤后 0 张(资源 id 已推 {len(u.urls_all) - len(u.urls)} / 指纹重复 {u.dup})"
            return "block"
        if u.n_known and clear and (u.unit[0].get("catchup") or not u.has_text):
            u.why = f"{u.label}的图都是推过的(指纹 / 资源 id 已在账本),不重发" + ("(补发项无新图,不推)" if u.unit[0].get("catchup") else "")
            return "known"
        return "go"

    def record_imgs(self) -> None:
        """This unit's images count as pushed: fingerprints into the ledger; asset ids only if all images downloaded."""
        r, u, A = self.r, self.u, self.W.A
        r.img_seen.extend(f for f in u.batch if f not in r.img_seen)
        if not u.fails:
            r.img_assets.extend(a for a in (A.asset_id(x) for x in u.urls_all) if a and a not in r.img_assets)

    def img_lost(self, s: KlassoState) -> KlassoState:
        r, u = self.r, self.u
        self.log(f"{u.label} self-check failed: {u.why}, not pushed to the family, alerting")
        self.alert("imglost-" + self.W._h(u.unit[0]["key"]), "Klasso 推送被拦:有图但要推的图为 0",
                   f"{u.label} {u.unit[0].get('when', '')} {u.why}。没推给家人,可能是图片账本误滤,请开发看一眼。key={u.unit[0]['key'][:60]}")
        r.pushed_keys.extend(it["key"] for it in u.unit)
        for it in u.unit:                                  # seen but not pushed to the family: gmail's Klasso mail still falls back
            self._settle_silent(it, sent_only=False)
        self.commit()
        return {}

    def skip_unit(self, s: KlassoState) -> KlassoState:
        """Whole unit not pushed (images all pushed / no informative image and no text): record images, mark items seen, gmail does not use it as evidence."""
        r, u = self.r, self.u
        self.log(u.why)
        self.record_imgs()
        r.pushed_keys.extend(it["key"] for it in u.unit)
        for it in u.unit:
            self._settle_silent(it, sent_only=False)
        self.commit()
        return {}

    def summarize_node(self, s: KlassoState) -> KlassoState:
        """PDF text / image transcriptions into the cache, recognise family faces, summarize with a model (Qwen first). → compose / generic (images not readable / images only) / retry (text only, model unavailable)."""
        W, u = self.W, self.u
        unit = u.unit
        su = unit if u.has_text else [{**it, "text": ""} for it in unit]   # body is only button labels: treat as an image-only unit
        if u.docs:                                         # text from PDF attachments goes into the summary (and the school content cache)
            extra = "".join(f"\n\n[PDF 附件 {n}]\n{t}" for n, t in u.docs)
            u.pdf_chars = len(extra)
            u.pdf_cut = any(t.endswith(W.PDF_CUT_MARK) for _, t in u.docs)
            su = [{**unit[0], "text": unit[0]["text"] + extra}] + unit[1:]
            W._cache(su, self.today)
        if u.paths and self.transcribe:                    # transcribe attached images into the school content cache, originals to the NAS
            itx = self.transcribe(u.paths, (unit[0].get("when", "") + " " + unit[0]["text"][:200]).strip())
            if itx:
                su = [{**su[0], "image_text": itx}] + su[1:]
                W._cache(su, self.today)
                self.log(f"{u.label}: attached image transcription of {len(itx)} chars cached")
            else:
                self.log(f"{u.label}: attached image transcription failed (vision model unavailable / unreadable), the cache lacks the text in the images")
            if self.archive:
                self.log("original images to the NAS: " + (self.archive(unit[0]["key"], u.paths) or "not saved"))
        if unit[0].get("catchup"):
            su = [{**su[0], "when": (su[0].get("when", "") + " 补发漏推的附件").strip()}] + su[1:]
        u.su = su
        u.found = (self.faces(u.paths) if (self.faces and u.paths) else None) or []
        hint = W.FG.family_hint(u.found)
        if not (u.has_text or u.paths):
            u.summary = None
        elif hint:
            u.summary = self.summarize(su, self.today, u.paths, face_hint=hint)
        else:
            u.summary = self.summarize(su, self.today, u.paths)
        if u.summary is not None:
            return {"summary": "compose"}
        if u.urls or not u.has_text:
            return {"summary": "generic"}
        self.log(f"{len(unit)} {u.label} items not summarized (Qwen unavailable?), raw text not pushed, not marked read, retry next round")
        return {"summary": "retry"}

    def compose(self, s: KlassoState) -> KlassoState:
        """Summary → push body: the family day writes the calendar before pushing, items already in the calendar lose "add to calendar", comments are written verbatim by code,
        uninformative images are filtered by vision, images with recognised family get a guess section."""
        W, u = self.W, self.u
        unit, summary = u.unit, u.summary
        fam = ("", "")
        if self.family_cal is not None and (u.has_text or u.docs):
            try:
                fam = self.family_cal("\n".join(str(it.get("text") or "") for it in u.su), W.model_text(summary), self.today)
            except W.FD.ERRORS as e:                       # a calendar error does not block the push, only the suggestion is given as before
                self.log(f"family day calendar write error: {type(e).__name__}: {e}")
        summary = W.drop_known_cal(summary, self.today, self.cal_lookup)   # already in the calendar: no more "add to calendar"
        u.title, body = W.render(summary, len(unit), u.kind, family=fam)
        u.rendered = (summary, fam, body)                  # re-rendered with drop_handled when the conversation calendar handled some days (entry graph base_render)
        if any(it.get("comment") for it in unit):         # comment notification: the comment / the not-read line is written by code
            body = W.comment_card(unit, summary, body)
        verdicts = W.image_verdicts(summary, len(u.paths)) if u.paths else []
        u.attach = [(p, c) for p, (c, ok) in zip(u.paths, verdicts) if ok]   # logos / icons / decoration / ads / stickers are not sent
        shown_no = {u.paths.index(pp) + 1: k for k, (pp, _) in enumerate(u.attach, 1)}   # guess-section image numbers follow the images actually sent
        shown = [{**f, "img": shown_no[f["img"]]} for f in u.found if f["img"] in shown_no]
        names = W.FG.names_line(shown)
        if names:                                          # appended to the caption of the first image with a recognised family member (the body is rewritten by the exit gate)
            k = min(f["img"] for f in shown if f["level"] != "none") - 1
            u.attach[k] = (u.attach[k][0], u.attach[k][1] + W.guess_section(summary, names))
            W.FG.save_record(W.request_id_for(unit), shown)   # used to find the face when someone replies 「这不是 Mia」 in the thread
            u.evidence = f"face:{W.request_id_for(unit)}"
        if verdicts and not u.attach and not u.has_text:
            u.why = f"{u.label}的 {len(u.paths)} 张图都没有信息量且无文字,不推"
            return {"useless": True}
        if u.fails > 0:                                    # count only those really not downloaded
            body += f"\n(另有 {u.fails} 张图没下载到)"
        if u.ctx_fail > 0:
            body += f"\n(作品照片有 {u.ctx_fail} 张没下载到,见之前那条 Klasso 推送)"
        u.body = body
        return {"useless": False}

    def generic(self, s: KlassoState) -> KlassoState:
        """Not summarized: unreadable images → only say how many; image / video-only posts just ask to look (no raw text or originals); PDF-only posts still detect the family day from PDF text."""
        W, u = self.W, self.u
        u.generic = True
        if u.urls:
            u.title, u.body = f"Klasso·{u.label}:有 {len(u.urls)} 张新图未能读", f"有 {len(u.urls)} 张新图本地 Qwen 没能读(不可用或下载失败),去 Klasso 看。"
        else:
            u.title, u.body = "Klasso:新动态", f"{len(u.unit)} 条只有图片 / 视频的新动态,去 Klasso 看。"
        if u.docs and self.family_cal is not None:
            try:
                u.body += "".join("\n" + x for x in self.family_cal("\n".join(str(it.get("text") or "") for it in u.su), "", self.today) if x)
            except W.FD.ERRORS as e:
                self.log(f"family day calendar write error: {type(e).__name__}: {e}")
        return {}

    def links(self, s: KlassoState) -> KlassoState:
        """Links are extracted verbatim from the original by code: URLs in teacher text / comments / PDF text are unwrapped and deduped; a model-written URL not matching the original →
        replaced by the closest original one or removed (body, image captions and the summary used for re-rendering alike); a separate 「链接」 line is appended. ⛔ No model."""
        W, u = self.W, self.u
        LK = W.LK
        texts = [it.get("text") or "" for it in u.unit] + [c for it in u.unit for c in ((it.get("comment") or {}).get("comments") or [])]
        src = LK.source_links(texts + [t for _, t in (u.docs or [])])
        also = LK.source_links(str(x.get("image_text") or "") for x in (getattr(u, "su", None) or []))   # image transcriptions: only used to "keep if matching"
        hide = LK.private(src + also)                      # with personal credentials: pushes go to the family group, ⛔ never into the group
        u.body, bad = LK.fix_text(u.body, src, hide, also)
        u.title, tb = LK.fix_text(u.title, src, hide, also)
        bad += tb
        cap_bad = []
        for k, (p, c) in enumerate(u.attach):
            c2, b = LK.fix_text(c, src, hide, also)
            u.attach[k], cap_bad = (p, c2), cap_bad + b
        if u.rendered is not None:
            u.rendered = tuple(LK.fix_summary(x, src, hide, also) for x in u.rendered)   # (summary, family-day lines, body): used by every re-render
        for wrong, right in bad + cap_bad:
            self.log(f"model-written link differs from the original / is a personal link: {wrong[:80]} → {right or 'removed'}")
        pub = [x for x in src if x not in hide]
        if src:
            u.body += ("" if u.body.endswith("\n") else "\n") + LK.lines(pub, len(src) - len(pub))   # ⛔ no rstrip: the body must still start with rendered[2] (re-render relies on it)
        return {}

    def push_node(self, s: KlassoState) -> KlassoState:
        """Push footnotes (pages not read / too many images) → push via the family message entry graph (new conversation messages take the conversation-calendar branch, a calendar change is merged in)."""
        W, u = self.W, self.u
        unit = u.unit
        u.missing_pages = sum(int(it.get("pages_missing") or 0) for it in unit)
        if u.missing_pages:
            u.body += f"\n(另有 {u.missing_pages} 页没读到,去 Klasso 看)"
        if u.over > 0:
            u.body += f"\n(另有 {u.over} 张图这次没发,一次最多 {W.MAX_IMAGES} 张,去 Klasso 看)"
        extra = {"evidence": u.evidence} if u.evidence else {}
        if self.pin_reply and (tgt := W.reply_target(unit)):   # conversation message: record conversation / teacher, code pins the teacher for replies in the thread
            extra["klasso"] = tgt
        rid = W.request_id_for(unit)
        rerender = None
        if u.rendered is not None and u.body.startswith(u.rendered[2]):
            rerender = _rerender(W, u.rendered, u.body[len(u.rendered[2]):], len(unit), u.kind)
        attach, push = u.attach, self.push

        def send(t: str, b: str) -> str:
            return push(t, b, rid, attach, **extra) if attach else push(t, b, rid, **extra)
        st, sent = W.entry_push(unit, u.title, u.body, rid, send, ledger=self.r.lg_open, convo_branch=self.convo_branch,
                                tries=self.r.convo_tries, base_render=rerender)
        u.title = sent.get("title") or u.title             # retry (conversation-calendar branch unfinished) = not pushed: not marked read, redone next round
        self.log(f"push: {st} —— {u.title} ({len(unit)} items, {len(u.attach)} images)")
        return {"st": st}

    def record(self, s: KlassoState) -> KlassoState:
        """Pushed (succeeded / unknown): record images, mark items seen, notifications refresh the referred item's snapshot; excerpts of fully pushed content go into the ledger (Gmail recognises their notification mail)."""
        W, r, u = self.W, self.r, self.u
        unit, st = u.unit, s["st"]
        self.record_imgs()
        r.pushed_keys.extend(it["key"] for it in unit)
        for it in unit:
            if it.get("target"):                           # comment notification takes only this person's lines; other notifications refresh the whole copy
                cur = r.snap_refresh.get(it["target"])
                actor = (it.get("comment") or {}).get("actor")
                r.snap_refresh[it["target"]] = set() if (not actor or cur == set()) else (cur or set()) | {actor}
            r.notif_wait.pop(it["key"], None)
        full = []
        for it in unit:
            cut = u.generic or (it["kind"] == "消息" and len(it["text"]) + u.pdf_chars > W.MSG_PROMPT_CHARS)
            r.msg_seen.extend(k for k in r.msg_pending.get(it["key"], []) if not (cut and ":dt:" in k))   # body not fully pushed: ⛔ no dated identity
            if st == "unknown" or cut or u.fails or u.over > 0 or u.missing_pages or u.pdf_cut:   # content not fully pushed: gmail does not use it as evidence
                r.unpushed.extend([it["key"], *(k for k in r.msg_pending.get(it["key"], []) if k.startswith("sent:"))])
            elif it["kind"] != "通知" and not it.get("att_catch"):
                full.append(it)
        if full:                                           # each message excerpt goes into the ledger (by conversation), Gmail recognises its notification mail by it
            self.add_snips(full)
        hs = [h for h in (W.content_hash(it["text"], it.get("titled", True)) for it in unit if it["kind"] == "消息" and not it.get("att_catch")) if h]
        r.content_seen.extend(hs)
        for w in (w for h in hs for w in r.dup_wait.pop(h, [])):   # the ones with the same body count as handled only now
            r.pushed_keys.append(w["key"])
            r.msg_seen.extend(k for k in r.msg_pending.get(w["key"], []) if not (u.generic and ":dt:" in k))
            r.unpushed.extend(k for k in r.msg_pending.get(w["key"], []) if k.startswith("sent:"))
        self.commit()
        return {}

    def covered(self, it: dict) -> str:
        """Did another source push the same one? → who (one sentence) / "". Gmail pushed it as fallback from the Klasso notification mail (excerpt); an EXS announcement exs-watch pushed with
        identical text. Ledger busy = treat as not covered (rather push once more), ⛔ never raise and break the whole round."""
        from gideon.msgentry import ledger as L
        at = self.r.t_now.timestamp()
        try:
            if self.W.snip_covered(it, self.r.lg_open, at):
                return "Gmail already pushed the same one as fallback from the Klasso notification mail"
            if self.W.exs_covered(it, self.r.lg_open, at):
                return "the EXS group already got an announcement with identical text"
        except L.LedgerBusy as e:
            self.log(f"ledger busy, {it['key'][:30]} not checked against Gmail fallback / EXS announcements, pushing: {e}")
        return ""

    def add_snips(self, full: list[dict]) -> None:
        """Already pushed: ledger busy only logs (Gmail may fall back once more), ⛔ never raise and break the round (the unit would not be marked seen and pushed again next round)."""
        from gideon.msgentry import ledger as L
        W, r = self.W, self.r
        try:
            with r.lg_open() as lg:
                for it in full:
                    lg.add_snips(W.snip_texts(it), by="klasso", ref=W.snip_ref(it))
        except L.LedgerBusy as e:
            self.log(f"ledger busy, {len(full)} pushed excerpts not recorded (Gmail may push the fallback again): {e}")

    def unit_failed(self, s: KlassoState) -> KlassoState:
        """Not summarized / not pushed: not marked read, nothing recorded, the whole item again next round; this round exits 1."""
        return {"rc": 1}

    # ---------------------------------------------------------------- record / wrap up / stuck alert

    def extras(self) -> dict:
        W, r = self.W, self.r
        snap = dict(list(r.feed_snap.items())[-W.FEED_SNAP_CAP:])
        since = max([r.unpushed_since, *map(W._sent_ts, r.unpushed[:-W.MSG_SEEN_CAP]), *map(W._sent_ts, r.msg_seen[:-W.MSG_SEEN_CAP]),
                     *(b[0] + W.BLIND_REACH_S for b in r.blind_ts[:-W.BLIND_CAP])])   # truncated records: move the start past them
        return {"unpushed": r.unpushed[-W.MSG_SEEN_CAP:], "unpushed_since": since, "blind_ts": r.blind_ts[-W.BLIND_CAP:], "clean_ts": r.clean_ts,
                "video_seen": list(r.video_seen)[-W.IMG_LEDGER_CAP:],
                "api_convs": sorted(r.api_convs), "reread_sigs": sorted(r.reread_sigs), "img_seen": r.img_seen[-W.IMG_LEDGER_CAP:],
                "img_assets": r.img_assets[-W.IMG_LEDGER_CAP:], "api_alerted": r.api_alerted, "api_fail_rounds": r.api_fail_rounds,
                "feed_api_fails": r.feed_api_fails, "feed_snap": snap, "feed_path": r.feed_path, "feed_api_alerted": r.feed_api_alerted,
                "feed_switch": r.switch, "feed_when": dict(list(r.feed_when.items())[-W.FEED_SNAP_CAP:]),
                "feed_migrated": dict(sorted(r.migrated.items(), key=lambda kv: kv[1])[-W.FEED_SNAP_CAP:]),
                "notif_wait": dict(list(r.notif_wait.items())[-W.NOTIF_WAIT_CAP:]),
                "conv_ok": dict(sorted(r.conv_ok.items(), key=lambda kv: kv[1]["t"])[-W.CONV_OK_CAP:]), "ok_stale": r.ok_stale,
                "ok_wait_since": r.ok_wait_since, "convo_tries": dict(list(r.convo_tries.items())[-W.CONVO_TRIES_CAP:])}

    def _refresh_snaps(self, done: set[str]) -> None:
        """Snapshot = what Alex has been told: newly pushed posts / pre-migration old posts recorded once; after a notification pushed additions, refresh the referred item (only comment lines of the pushed people)."""
        W, r = self.W, self.r
        for it in r.feed_items:
            if not (it["key"] in done and (it["key"] not in r.feed_snap or it["key"] in r.snap_refresh)):
                continue
            snap = W.feed_snapshot(it)
            acts = r.snap_refresh.get(it["key"])
            lines = [(ln, h) for ln in W._lines(it.get("text", "")) if not W._BUTTON_LINE.match(ln) and (h := W._h(W._norm(ln)))]
            if it["key"] in r.feed_snap and acts:          # only these people's comments were pushed: keep those of others whose notification has not arrived
                old_l = set(r.feed_snap[it["key"]].get("l", []))
                snap = {**r.feed_snap[it["key"]], "l": [h for ln, h in lines if h in old_l or any(W.by_actor(ln, a) for a in acts)]}
            elif acts := r.waiting_targets.get(it["key"]):  # a notification is still waiting for this person's comment: their new lines stay out of the snapshot
                old_l = set(r.feed_snap.get(it["key"], {}).get("l", []))
                snap["l"] = [h for ln, h in lines if h in old_l or not any(W.by_actor(ln, a) for a in acts)]
            r.feed_snap.pop(it["key"], None)
            r.feed_snap[it["key"]] = snap
        r.snap_refresh.clear()

    def commit(self, final: bool = False, rc: int = 0) -> None:
        """Save: pushed / handled ones into seen; conversation signatures advance only when this round's conversations are all handled; ok_ts advances only in a round fully pushed."""
        W, r = self.W, self.r
        dedup = list(dict.fromkeys(r.seen + r.pushed_keys))   # not pushed / beyond one round's cap do not enter seen, redone next round
        unhandled = [it for it in r.fresh if it["key"] not in r.pushed_keys] + r.waiting   # notifications waiting for comments also count as unhandled
        keep = r.new_sigs if not any(it["kind"] == "消息" for it in unhandled) else r.conv_sigs
        self._refresh_snaps(set(dedup))
        now_ts = r.t_now.timestamp()
        ok_ts = now_ts if (final and rc == 0 and not unhandled and not r.shell_sigs and not r.api_fail
                           and not r.data.get("conv_truncated") and not r.data.get("conv_unopened")) else r.state.get("ok_ts", 0)
        if ok_ts == now_ts and not r.data.get("you_skipped"):   # complete round without blind spots
            r.clean_ts = now_ts
        if final:                                          # complete round per conversation: read whole by API + none of its new messages left for next round
            stuck = {it["key"].split(":")[1] for it in unhandled if it["kind"] == "消息"}
            for cid, v in r.api_read.items():
                if cid not in stuck:
                    r.conv_ok[cid] = {**v, "t": now_ts}
        r.saved = (dedup, keep if final else r.conv_sigs, ok_ts)
        self.save()
        if final:                                          # handled conversation messages not pushed via the entry graph are marked seen (pushed ones are already recorded)
            W.mark_quiet(r.lg_open, r.silent_ids + [i for it in r.fresh if it["key"] in r.pushed_keys for i in it.get("msg_ids") or ()])
            r.ok_ts, r.unhandled = ok_ts, unhandled

    def save(self) -> None:
        W, r = self.W, self.r
        dedup, sigs, ok_ts = r.saved
        W.save_state(self.state_path, {"seen": dedup[-W.SEEN_CAP:], "conv_sigs": sorted(sigs - r.shell_sigs - r.reread_sigs),
                                       "shell_counts": r.shell_counts, "content_seen": r.content_seen[-W.SEEN_CAP:],
                                       "msg_seen": r.msg_seen[-W.MSG_SEEN_CAP:], "fails": 0, "alerted": r.alerted, "ok_ts": ok_ts, **self.extras()})

    def finish(self, s: KlassoState) -> KlassoState:
        r = self.r
        self.commit(final=True, rc=s.get("rc", 0))
        advanced = r.ok_ts == r.t_now.timestamp()
        if advanced and r.ok_wait_since:                   # recovered: clear the stuck start
            r.ok_wait_since = 0.0
            self.save()
        return {"advanced": advanced}

    def stale_check(self, s: KlassoState) -> KlassoState:
        """ok_ts not advancing for more than OK_STALE_S → the system bot tells Alex once (keyed by the stuck start, said again only after recovering and sticking again).
        claim: a new one is saved as "sending" (title / body / request_id together) before pushing; if a saved "sending" never got a final state → resend unchanged with the same request_id."""
        W, r = self.W, self.r
        now_ts = r.t_now.timestamp()
        last = float(r.state.get("ok_ts") or 0)
        if last <= 0:                                      # never completed a round since the baseline: count from the first non-advancing round
            if not r.ok_wait_since:
                r.ok_wait_since = now_ts
                self.save()
            last = r.ok_wait_since
        same = r.ok_stale.get("since") == last
        if same and r.ok_stale.get("st") == "done":
            return {"stale": "quiet"}
        if same and r.ok_stale.get("st") == "sending":
            return {"stale": "send"}
        if now_ts - last <= W.OK_STALE_S:
            return {"stale": "quiet"}
        data, rc = r.data, s.get("rc", 0)
        why = [x for x in (
            f"列表 {data['conv_unopened']} 个会话点不开" if data.get("conv_unopened") else "",
            "会话列表超过一次看的上限" if data.get("conv_truncated") else "",
            f"{len(r.shell_sigs)} 个会话没读全(只抓到壳 / 有没 id 的消息)" if r.shell_sigs else "",
            f"{r.api_fail} 个会话接口没读到" if r.api_fail else "",
            f"{len(r.unhandled)} 条没推完留到下轮" if r.unhandled else "",
            "有推送失败" if rc else "") if x] or ["原因没认出来"]
        since = datetime.fromtimestamp(last, W.TZ).strftime("%m-%d %H:%M")
        n = int(r.ok_stale.get("n") or 0) + 1 if same else 1
        body = (f"从 {since} 起(已 {(now_ts - last) / 3600:.0f} 小时)没完整跑完一轮;这轮卡在:{'、'.join(why)}。"
                "这段时间 Klasso 的通知邮件核对不上的,Gmail 会兜底再推一次,家里可能收到重复的。"
                "触发:klasso-watch 定时轮,详情见 watch.log。请开发看一眼。")
        r.ok_stale = {"since": last, "n": n, "st": "sending", "title": "Klasso 监看好几个小时没完整跑完一轮", "body": body,
                      "rid": f"klasso-alert-okstale-{int(last)}-a{n}"}   # after an explicit failed, change the id next time (same id only replays the failure receipt)
        self.save()
        return {"stale": "send"}

    def stale_send(self, s: KlassoState) -> KlassoState:
        """Push the saved one (same request_id and body; the executor replays receipts without resending). running = the executor replayed a receipt of a run that crashed midway:
        still waiting for its final state, keep "sending" and ask again next round with the same id (⛔ never treat as failed and resend with a new id, it may have been delivered)."""
        r = self.r
        o = r.ok_stale
        st = self.ops_push(o.get("title", ""), o.get("body", ""), o.get("rid", ""))
        self.log(f"alert push: {st} —— ok_ts stuck for {(r.t_now.timestamp() - float(o.get('since') or 0)) / 3600:.1f} h")
        res = "done" if st in ("succeeded", "unknown", "merged") else "sending" if st == "running" else "failed"
        r.ok_stale = {**o, "st": res}
        self.save()
        return {}

    # ---------------------------------------------------------------- routing (named conditional edges)

    def after_fetch(self, s: KlassoState) -> str:
        return s["fetch"]

    def after_switch(self, s: KlassoState) -> str:
        return "migrating" if self.r.switch.get("to") == self.r.feed_path else "steady"

    def after_health(self, s: KlassoState) -> str:
        return "baseline" if s.get("first") else "round"

    def after_notifs(self, s: KlassoState) -> str:
        return "work" if s.get("fresh_n") else "idle"

    def after_next(self, s: KlassoState) -> str:
        return "videos" if s.get("videos") else "more" if s["ui"] < s.get("n_units", 0) else "done"

    def after_video_step(self, s: KlassoState) -> str:
        return s["video_step"]

    def after_video_send(self, s: KlassoState) -> str:
        return "fallback" if s["video_step"] == "fallback" else "record"

    def after_video_record(self, s: KlassoState) -> str:
        return "verified" if s["video_step"] == "verified" else "retry"

    def after_gate(self, s: KlassoState) -> str:
        return s["gate"]

    def after_summary(self, s: KlassoState) -> str:
        return s["summary"]

    def after_compose(self, s: KlassoState) -> str:
        return "useless" if s.get("useless") else "push"

    def after_push(self, s: KlassoState) -> str:
        return "sent" if s.get("st") in ("succeeded", "unknown") else "failed"

    def after_finish(self, s: KlassoState) -> str:
        return "advanced" if s.get("advanced") else "stuck"

    def after_stale(self, s: KlassoState) -> str:
        return s["stale"]

    def build(self):
        nodes = {"load": self.load, "fetch": self.fetch_node, "fetch_failed": self.fetch_failed, "feed_api": self.feed_api,
                 "feed_page": self.feed_page, "feed_switch": self.feed_switch, "feed_migrate": self.feed_migrate, "convs": self.convs,
                 "conv_health": self.conv_health, "baseline": self.baseline, "notifs": self.notifs, "dedup": self.dedup,
                 "split_units": self.split_units, "next_unit": self.next_unit, "fingerprint": self.fingerprint, "img_lost": self.img_lost,
                 "skip_unit": self.skip_unit, "summarize": self.summarize_node, "compose": self.compose, "generic": self.generic,
                 "links": self.links, "push": self.push_node, "record": self.record, "unit_failed": self.unit_failed, "finish": self.finish,
                 "video_next": self.video_next, "video_download": self.video_download, "video_check": self.video_check,
                 "video_compress": self.video_compress, "video_send": self.video_send, "video_fallback": self.video_fallback,
                 "video_read": self.video_read, "video_record": self.video_record,
                 "stale_check": self.stale_check, "stale_send": self.stale_send}
        return GR.build(KlassoState, nodes, entry="load", name=FLOW,
                        edges=[("load", "fetch"), ("fetch_failed", GR.END), ("feed_api", "feed_switch"), ("feed_page", "feed_switch"),
                               ("feed_migrate", "convs"), ("convs", "conv_health"), ("baseline", GR.END), ("dedup", "split_units"),
                               ("split_units", "next_unit"), ("img_lost", "next_unit"), ("skip_unit", "next_unit"), ("generic", "links"), ("links", "push"),
                               ("record", "next_unit"), ("unit_failed", "next_unit"), ("stale_send", GR.END),
                               ("video_fallback", "video_record"), ("video_read", "video_record")],
                        branches={
                            "fetch": (self.after_fetch, {"api": "feed_api", "page": "feed_page", "failed": "fetch_failed"}),
                            "feed_switch": (self.after_switch, {"migrating": "feed_migrate", "steady": "convs"}),
                            "conv_health": (self.after_health, {"baseline": "baseline", "round": "notifs"}),
                            "notifs": (self.after_notifs, {"work": "dedup", "idle": "finish"}),
                            "next_unit": (self.after_next, {"more": "fingerprint", "done": "finish", "videos": "video_next"}),
                            "video_next": (self.after_video_step, {"done": "fingerprint", "download": "video_download", "read": "video_read"}),
                            "video_download": (self.after_video_step, {"check": "video_check", "download_failed": "video_fallback"}),
                            "video_check": (self.after_video_step, {"ready": "video_send", "compress": "video_compress"}),
                            "video_compress": (self.after_video_step, {"ready": "video_send", "fallback": "video_fallback"}),
                            "video_send": (self.after_video_send, {"fallback": "video_fallback", "record": "video_record"}),
                            "video_record": (self.after_video_record, {"verified": "video_next", "retry": "unit_failed"}),
                            "fingerprint": (self.after_gate, {"block": "img_lost", "known": "skip_unit", "go": "summarize"}),
                            "summarize": (self.after_summary, {"compose": "compose", "generic": "generic", "retry": "unit_failed"}),
                            "compose": (self.after_compose, {"useless": "skip_unit", "push": "links"}),
                            "push": (self.after_push, {"sent": "record", "failed": "unit_failed"}),
                            "finish": (self.after_finish, {"advanced": GR.END, "stuck": "stale_check"}),
                            "stale_check": (self.after_stale, {"quiet": GR.END, "send": "stale_send"}),
                        })


def _rerender(W, rendered: tuple, tail: str, n: int, kind: str):
    """Re-render the summary with drop_handled when the conversation calendar handled some days; push footnotes (images not downloaded…) stay."""
    def rerender(days):
        t, b = W.render(W.drop_handled(rendered[0], days), n, kind, family=rendered[1])
        return t, b + tail
    return rerender


def run_round(W, **kw) -> int:
    """Run one round (the thin shell watch.run calls this). Returns the exit code. The temp image dir is deleted however it ends."""
    flow = KlassoFlow(W, **kw)
    try:
        final = flow.build().invoke({}, {"recursion_limit": RECURSION})
    finally:
        flow.cleanup()
    return int(final.get("rc", 0))
