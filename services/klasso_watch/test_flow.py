# -*- coding: utf-8 -*-
"""One klasso-watch round as a LangGraph graph (klasso_flow.KlassoFlow): a walk for every conditional edge, missing_edges == [],
graph vs. spec check; regression locks for two fixes along the way (stuck alert replaying a running receipt / fallback mail matched by message send time).
Fake fetch / download / summary / push / clock throughout, no network. Each test's comment states when it goes red."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from gideon.adapters import flowgraph as GR
from gideon.msgentry import ledger as L
from services.klasso_watch import klasso_flow as SF
from services.klasso_watch.test_api import CID, NEW, NOW, OLD, W, Env, conv, gmsg, url
from services.klasso_watch.test_conv_ok import _base, _round

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "design" / "klasso-watch-flow.md"


def data(convs=(), feed_api=None, **extra):
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": list(convs), "conv_sigs": [c["sig"] for c in convs],
         "feed_images": [], **extra}
    if feed_api is not None:
        d["feed_api"] = feed_api
    return d


def walk(e, d, now=NOW, summarize=None, push=None, ledger=None, **video_options):
    """Run the whole graph for one round -> (final state, nodes walked). d = fetch result or a fetch that raises."""
    fetch = d if callable(d) else (lambda known: d)
    f = SF.KlassoFlow(W._Here(), fetch=fetch, summarize=summarize or e.summarize, push=push or e.push, state_path=e.state,
                      today=now.date(), sleep=lambda s: None, download=e.download, alert_push=e.alert, now=lambda: now, ledger=ledger,
                      **video_options)
    try:
        return GR.trace(f.build(), {}, {"recursion_limit": SF.RECURSION})
    finally:
        f.cleanup()


def state(e) -> dict:
    return json.loads(e.state.read_text())


def feed_item(n, *, text="", total=0, img="oct-calendar.jpg"):
    return {"kind": "动态", "key": f"item:item.{n}", "when": "Oct 31, 2026 4:00 AM", "caption": "", "created": NOW.timestamp() - 3600,
            "text": text, "images": [url(img)], "pages_total": 1, "images_total": total, "pages_missing": 0}


TEXT_ONLY = gmsg("msg.TXT", "明天带图书馆的书来,谢谢各位家长配合", "2026-10-31T02:00:00.100")


def _scenarios(tmp_path) -> list:
    """Rounds replayed to cover every conditional edge: the Walk list returned by trace (each walk is asserted too)."""
    paths = []

    def fresh(name):
        d = tmp_path / name
        d.mkdir()
        e = Env(d)
        _, p = walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(hours=1))           # first-round baseline: read web posts -> baseline only
        assert p[-3:] == ["convs", "conv_health", "baseline"] and "feed_page" in p
        paths.append(p)
        _, p = walk(e, data([conv("A", [OLD])]))                                           # nothing new: finish, ok_ts advances
        assert p[-2:] == ["notifs", "finish"] and state(e)["ok_ts"] == NOW.timestamp()
        paths.append(p)
        return e

    e = fresh("push")                                                                       # new message with picture: pushed -> recorded
    _, p = walk(e, data([conv("B", [OLD, NEW])]), now=NOW + timedelta(minutes=15))
    assert p[p.index("fingerprint"):] == ["fingerprint", "summarize", "compose", "links", "push", "record", "next_unit", "finish"] and len(e.pushed) == 1
    paths.append(p)

    e = fresh("fail")                                                                       # push failed -> next round retries; stuck under 3 h, no alert
    final, p = walk(e, data([conv("B", [OLD, NEW])]), now=NOW + timedelta(minutes=15), push=lambda t, b, rid, images=(): "failed")
    assert final["rc"] == 1 and p[-5:] == ["push", "unit_failed", "next_unit", "finish", "stale_check"] and e.alerts == []
    paths.append(p)

    e = fresh("retry")                                                                      # text only, model down -> don't push the original, retry next round
    final, p = walk(e, data([conv("B", [OLD, TEXT_ONLY])]), now=NOW + timedelta(minutes=15), summarize=lambda items, today, images=(): None)
    assert final["rc"] == 1 and "unit_failed" in p and "push" not in p
    paths.append(p)

    e = fresh("generic")                                                                    # pictures unreadable -> only push "N new pictures unread"
    _, p = walk(e, data([conv("B", [OLD, NEW])]), now=NOW + timedelta(minutes=15), summarize=lambda items, today, images=(): None)
    assert ["summarize", "generic", "links", "push", "record"] == p[p.index("summarize"):p.index("record") + 1] and "未能读" in e.pushed[0][0]
    paths.append(p)

    e = fresh("feed")                                                                       # posts via the API (cutover window) + three kinds of units not pushed
    st = state(e)
    st["img_assets"] = [W.A.asset_id(url("oct-calendar.jpg"))]                             # this picture was pushed before
    e.state.write_text(json.dumps(st))
    useless = lambda items, today, images=(): {"title": "T", "summary": "S", "images": [{"useful": False, "caption": "logo"} for _ in images]}
    _, p = walk(e, data([conv("A", [OLD])], feed_api=[feed_item(1, total=1), feed_item(2), feed_item(3, img="nov-calendar.jpg")]),
                now=NOW + timedelta(minutes=15), summarize=useless)
    assert p[:6] == ["load", "fetch", "feed_api", "feed_switch", "feed_migrate", "convs"]
    assert p.count("skip_unit") == 2 and p.count("img_lost") == 1 and e.pushed == [] and e.alerts == ["Klasso 推送被拦:有图但要推的图为 0"]
    paths.append(p)

    e = fresh("stale")                                                                      # stuck 3 h 15 min: tell Alex once
    _, p = walk(e, data([], conv_unopened=4), now=NOW + timedelta(hours=3, minutes=15))
    assert p[-3:] == ["finish", "stale_check", "stale_send"] and e.alerts == ["Klasso 监看好几个小时没完整跑完一轮"]
    paths.append(p)

    e = fresh("down")                                                                       # fetch failed
    final, p = walk(e, lambda known: (_ for _ in ()).throw(W.FetchError("tunnel down")), now=NOW + timedelta(minutes=15))
    assert final["rc"] == 1 and p == ["load", "fetch", "fetch_failed"] and state(e)["fails"] == 1
    paths.append(p)
    return paths


def _video_scenarios(tmp_path, monkeypatch):
    from services.klasso_watch import video
    from services.klasso_watch.test_video import COVER, VIDEO

    class Delivery:
        def __init__(self, mode):
            self.mode = mode
            self.calls = []
            self.pending = False

        def existing(self, asset):
            return self.pending

        def media(self, asset, path, duration):
            assert duration == 1500 and path.is_file()
            self.calls.append(("media", asset, path.name))
            self.pending = self.mode == "pending"
            return {"pending": "unknown", "upload_failed": "failed"}.get(self.mode, "verified")

        def fallback(self, asset, poster):
            self.calls.append(("cover", asset, poster.name))
            return "verified"

        def reconcile(self, asset):
            self.calls.append(("verify", asset, ""))
            return "verified"

    paths = []
    for mode in ("ready", "compressed", "too_large", "download_failed", "upload_failed", "pending", "baseline"):
        directory = tmp_path / mode
        directory.mkdir()
        e = Env(directory)
        post = {**feed_item(1), "images": [COVER], "videos": [W.A.video_attachment({"videoUrl": VIDEO, "compositeImageUrl": COVER})],
                "video_has_text": False}
        d = data(feed_api=[post])
        empty = data(feed_api=[])
        delivery = Delivery(mode)
        archived = []

        def archive(asset, path):
            archived.append(path.read_bytes())
            return True

        def download(url, path):
            assert url.startswith(VIDEO)
            path.write_bytes(b"original")
            return mode != "download_failed"

        def inspect(path):
            if (mode in ("compressed", "too_large") and path.name == "original.mp4") or mode == "too_large":
                return "compress", 1500
            return "ready", 1500

        def compress(src, dest, duration):
            assert src.read_bytes() == b"original" and duration == 1500
            dest.write_bytes(b"compressed")
            return True

        def cover(attachment, source, folder):
            assert attachment["cover"] == COVER and (source is None) == (mode == "download_failed")
            return folder / "cover.jpg"

        monkeypatch.setattr(video, "download", download)
        monkeypatch.setattr(video, "inspect_video", inspect)
        monkeypatch.setattr(video, "compress", compress)
        monkeypatch.setattr(video, "cover", cover)
        kwargs = {"video_delivery": delivery, "video_archive": archive}
        walk(e, d if mode == "baseline" else empty, now=NOW - timedelta(hours=1), **kwargs)
        out, p = walk(e, d, **kwargs)
        paths.append(p)
        assert ("video_download" in p) is (mode != "baseline")
        assert ("video_compress" in p) is (mode in ("compressed", "too_large"))
        assert ("video_fallback" in p) is (mode in ("too_large", "download_failed", "upload_failed"))
        assert archived == ([] if mode in ("baseline", "download_failed") else [b"original"])
        if mode == "pending":
            assert out["rc"] == 1 and "item:item.1" not in state(e)["seen"]
            out, p = walk(e, d, **kwargs)
            paths.append(p)
            assert "video_read" in p and "video_download" not in p
        assert out["rc"] == 0 and "item:item.1" in state(e)["seen"] and e.pushed == []
        duplicate = {**post, "key": "item:item.copy", "videos": [{**post["videos"][0], "url": VIDEO + "?new=signature"}]}
        count = len(delivery.calls)
        walk(e, data(feed_api=[duplicate]), **kwargs)
        assert len(delivery.calls) == count and W.A.asset_id(VIDEO) in state(e)["video_seen"]
    return paths


def test_every_conditional_edge_walked(tmp_path, monkeypatch):
    # Red if: a conditional edge changed (or added) with no replay reaching it; or a scenario's path changed (node renamed / rerouted)
    paths = _scenarios(tmp_path) + _video_scenarios(tmp_path, monkeypatch)
    app = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=tmp_path / "x", today=NOW.date(),
                        sleep=None, download=None).build()
    assert GR.missing_edges(app, paths) == []


def test_routes_one_by_one(tmp_path):
    # Red if: a routing function's criterion changed (some result goes the wrong way); one assertion per conditional edge
    f = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=tmp_path / "x", today=NOW.date(), sleep=None, download=None)
    app = f.build()
    assert [GR.route(app, "fetch", {"fetch": k}) for k in ("api", "page", "failed")] == ["feed_api", "feed_page", "fetch_failed"]
    f.r.feed_path, f.r.switch = "api", {"ts": 1.0, "to": "api"}
    assert GR.route(app, "feed_switch", {}) == "feed_migrate"
    f.r.switch = {}
    assert GR.route(app, "feed_switch", {}) == "convs"
    assert GR.route(app, "conv_health", {"first": True}) == "baseline" and GR.route(app, "conv_health", {"first": False}) == "notifs"
    assert GR.route(app, "notifs", {"fresh_n": 2}) == "dedup" and GR.route(app, "notifs", {"fresh_n": 0}) == "finish"
    assert GR.route(app, "next_unit", {"ui": 0, "n_units": 1}) == "fingerprint" and GR.route(app, "next_unit", {"ui": 1, "n_units": 1}) == "finish"
    assert GR.route(app, "next_unit", {"ui": 0, "n_units": 1, "videos": True}) == "video_next"
    for node, routes in {
        "video_next": {"done": "fingerprint", "download": "video_download", "read": "video_read"},
        "video_download": {"check": "video_check", "download_failed": "video_fallback"},
        "video_check": {"ready": "video_send", "compress": "video_compress"},
        "video_compress": {"ready": "video_send", "fallback": "video_fallback"},
        "video_send": {"fallback": "video_fallback", "verified": "video_record", "unknown": "video_record"},
        "video_record": {"verified": "video_next", "unknown": "unit_failed", "failed": "unit_failed"},
    }.items():
        for result, target in routes.items():
            assert GR.route(app, node, {"video_step": result}) == target
    assert [GR.route(app, "fingerprint", {"gate": g}) for g in ("block", "known", "go")] == ["img_lost", "skip_unit", "summarize"]
    assert [GR.route(app, "summarize", {"summary": k}) for k in ("compose", "generic", "retry")] == ["compose", "generic", "unit_failed"]
    assert GR.route(app, "compose", {"useless": True}) == "skip_unit" and GR.route(app, "compose", {"useless": False}) == "links"
    assert [GR.route(app, "push", {"st": k}) for k in ("succeeded", "unknown", "failed", "retry", "running")] == ["record", "record"] + ["unit_failed"] * 3
    assert GR.route(app, "finish", {"advanced": True}) == "__end__" and GR.route(app, "finish", {"advanced": False}) == "stale_check"
    assert GR.route(app, "stale_check", {"stale": "quiet"}) == "__end__" and GR.route(app, "stale_check", {"stale": "send"}) == "stale_send"


def test_flowchart_in_design_doc(tmp_path):
    # Red if: the graph changed (nodes / edges) but the mermaid block in the spec didn't
    app = SF.KlassoFlow(W._Here(), fetch=None, summarize=None, push=None, state_path=tmp_path / "x", today=NOW.date(), sleep=None, download=None).build()
    assert GR.doc_problem(app, DOC, "klasso-watch") is None


def test_watch_run_is_thin_shell_over_graph():
    # Red if: flow code is stuffed back into watch.run (back to a 700-line monolith), or it no longer runs through the graph
    import inspect
    src = inspect.getsource(W.run)
    assert "SF.run_round" in src and len(src.splitlines()) < 40


# ---------------------------------------------------------------- stuck alert replaying a running receipt

def test_stale_alert_running_replay_keeps_request_id(tmp_path):
    # Red if: the executor replays a running receipt left by a mid-crash, it is recorded as failed -> next round a new request_id and recomputed text are pushed
    # (the last one may have been delivered -> duplicate alert); it should stay "sending", asked again with the same id and text until the executor gives a final state
    e = Env(tmp_path)
    _base(e)
    calls = []
    e.alert = lambda t, b, rid: (calls.append((t, b, rid)), "running")[1]
    _round(e, [], NOW.replace(hour=15, minute=15), conv_unopened=4)
    assert state(e)["ok_stale"]["st"] == "sending"
    e.alert = lambda t, b, rid: (calls.append((t, b, rid)), "succeeded")[1]
    _round(e, [], NOW.replace(hour=15, minute=30), conv_unopened=4)
    _round(e, [], NOW.replace(hour=16), conv_unopened=4)
    assert len(calls) == 2 and calls[0] == calls[1] and calls[0][2].endswith("-a1") and state(e)["ok_stale"]["st"] == "done"


def test_stale_alert_real_failure_still_retries_with_new_request_id(tmp_path):
    # Red if: the running fix treats a real failure as "sending" too -> the executor only replays the failed receipt and the stall is never reported
    e = Env(tmp_path)
    _base(e)
    calls = []
    e.alert = lambda t, b, rid: (calls.append(rid), "failed")[1]
    _round(e, [], NOW.replace(hour=15, minute=15), conv_unopened=4)
    e.alert = lambda t, b, rid: (calls.append(rid), "succeeded")[1]
    _round(e, [], NOW.replace(hour=15, minute=30), conv_unopened=4)
    assert [r[-3:] for r in calls] == ["-a1", "-a2"]


# ---------------------------------------------------------------- fallback mail matched by message send time

SAME = "Reminder: please bring your library book tomorrow, thank you parents!"


def _covered_round(tmp_path, msg_created: str, mail_at: float) -> list:
    """Gmail pushed SAME at mail_at via notification-mail fallback (ledger); klasso-watch at NOW reads SAME sent at msg_created in the conversation -> how many were pushed."""
    box: dict = {}
    L.memory_ledger(now=mail_at, data=box)
    with L.memory_ledger(now=mail_at, data=box)() as lg:
        lg.add_body("Klasso: Ms. Teacher: " + SAME, by="gmail-fallback", ref=CID, at=mail_at)
    lg_now = L.memory_ledger(now=NOW.timestamp(), data=box)
    e = Env(tmp_path)
    walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(days=2), ledger=lg_now)
    walk(e, data([conv("B", [OLD, gmsg("msg.SAME", SAME, msg_created)])]), ledger=lg_now)
    return e.pushed


def test_same_reminder_resent_next_day_is_pushed(tmp_path):
    # Red if: snip_covered compares fallback bodies only by conversation + 36 h without message identity: a teacher resending the same reminder next day in the same conversation
    # is offset by yesterday's fallback mail and marked seen forever (the family never gets today's)
    day1 = W._iso("2026-10-30T11:30:00.000")
    assert len(_covered_round(tmp_path, "2026-10-31T11:30:00.000", day1 + 300)) == 1


def test_same_message_covered_by_its_own_fallback_mail_not_repushed(tmp_path):
    # Red if: over-fixed: the fallback mail is this very message (within minutes) yet pushed again (Gmail fallback + klasso-watch duplicate)
    t = W._iso("2026-10-31T11:30:00.000")
    assert _covered_round(tmp_path, "2026-10-31T11:30:00.000", t + 300) == []


def test_ledger_keeps_separate_fallback_records_per_mail_time():
    # Red if: a second fallback mail with the same text and conversation (next day) overwrites the first mail time -> the first day's message no longer matches when read later and is re-pushed
    box: dict = {}
    with L.memory_ledger(now=1_000_000.0, data=box)() as lg:
        lg.add_body(SAME, by="gmail-fallback", ref=CID, at=1_000_000.0)
        lg.add_body(SAME, by="gmail-fallback", ref=CID, at=1_000_000.0 + 86400)
        lg.add_body(SAME, by="gmail-fallback", ref=CID, at=1_000_000.0 + 86400 + 60)      # same mail recorded again: no new entry
        assert sorted(s["mt"] for s in lg.d["snips"]) == [1_000_000.0, 1_000_000.0 + 86400]
        assert lg.covered([SAME], by="gmail-fallback", ref=CID, msg_at=[1_000_000.0 - 120])
        assert not lg.covered([SAME], by="gmail-fallback", ref=CID, msg_at=[1_000_000.0 + 43200])
        assert lg.covered([SAME], by="gmail-fallback", ref=CID)                              # send time unknown: old rule


def test_legacy_fallback_record_without_mail_time_checked_by_record_time():
    # Red if (dev-review round 1): a pre-upgrade fallback record without mt is passed as "unknown" -> during the 36 h transition a next-day resend is still offset;
    # or over-fixed: the message's own fallback (recorded an hour or two after it) no longer matches and is re-pushed
    box: dict = {}
    t0 = 1_000_000.0
    with L.memory_ledger(now=t0 + 3600, data=box)() as lg:
        lg.add_body(SAME, by="gmail-fallback", ref=CID)                                   # before the upgrade: only the record time ts
        assert "mt" not in lg.d["snips"][0]
        assert lg.covered([SAME], by="gmail-fallback", ref=CID, msg_at=[t0])               # message -> fallback an hour later: the same one
        assert lg.covered([SAME], by="gmail-fallback", ref=CID, msg_at=[t0 + 3600 + 120])  # clock skew between the two machines
    with L.memory_ledger(now=t0 + 86400, data=box)() as lg:
        assert not lg.covered([SAME], by="gmail-fallback", ref=CID, msg_at=[t0 + 86400])  # resent next day: the fallback was recorded before it


class _BusySnips:
    """Ledger: queries work, recording a snippet hits a busy lock."""
    def __init__(self, inner):
        self.inner = inner

    def __call__(self):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            with self.inner() as lg:
                yield self._wrap(lg)
        return cm()

    @staticmethod
    def _wrap(lg):
        class P:
            def __getattr__(self, k):
                return getattr(lg, k)

            def add_snips(self, *a, **kw):
                raise L.LedgerBusy("held by gmail-watch")
        return P()


def test_ledger_busy_recording_snips_does_not_abort_round(tmp_path):
    # Red if (dev-review round 1): after pushing, recording the snippet hits a busy ledger lock and the exception aborts the round -> the unit isn't marked seen and is pushed again next round
    e = Env(tmp_path)
    lg = _BusySnips(L.memory_ledger(now=NOW.timestamp()))
    walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(days=2), ledger=lg)
    walk(e, data([conv("B", [OLD, NEW])]), ledger=lg)
    assert len(e.pushed) == 1
    walk(e, data([conv("C", [OLD, NEW])]), ledger=lg)
    assert len(e.pushed) == 1                                                             # marked seen: not re-pushed


def test_alerted_keeps_only_today(tmp_path):
    # Red if (dev-review round 1): alerted is recorded per day per alert type and never cleared -> the state file grows (once a day only needs today)
    e = Env(tmp_path)
    walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(days=2))
    st = state(e)
    st["alerted"] = {"login": "2026-10-01", "api": NOW.date().isoformat()}
    e.state.write_text(json.dumps(st))
    walk(e, data([conv("A", [OLD])]))
    assert state(e)["alerted"] == {"api": NOW.date().isoformat()}


def test_fallback_without_mail_time_not_merged_into_dated_record():
    # Red if (dev-review round 2 low): a fallback with an unreadable Date (at=None) merges into yesterday's record with mt and only refreshes ts ->
    # today's message doesn't match by mt and what Gmail already pushed is pushed again
    box: dict = {}
    t0 = 1_000_000.0
    with L.memory_ledger(now=t0, data=box)() as lg:
        lg.add_body(SAME, by="gmail-fallback", ref=CID, at=t0)
    with L.memory_ledger(now=t0 + 86400 + 3600, data=box)() as lg:
        lg.add_body(SAME, by="gmail-fallback", ref=CID)
        assert len(lg.d["snips"]) == 2
        assert lg.covered([SAME], by="gmail-fallback", ref=CID, msg_at=[t0 + 86400])


class _BusyLookup(_BusySnips):
    @staticmethod
    def _wrap(lg):
        class P:
            def __getattr__(self, k):
                return getattr(lg, k)

            def covered(self, *a, **kw):
                raise L.LedgerBusy("held by gmail-watch")
        return P()


def test_ledger_busy_checking_gmail_fallback_pushes_instead_of_aborting(tmp_path):
    # Red if (dev-review round 2 low): dedup check against the Gmail fallback hits a busy lock and the exception aborts the round (seen not saved, rc != 0, every round if it stays busy)
    e = Env(tmp_path)
    lg = _BusyLookup(L.memory_ledger(now=NOW.timestamp()))
    walk(e, data([conv("A", [OLD])]), now=NOW - timedelta(days=2), ledger=lg)
    walk(e, data([conv("B", [OLD, gmsg("msg.SAME", SAME, "2026-10-31T11:30:00.000")])]), ledger=lg)   # only text consults the ledger
    assert len(e.pushed) == 1 and state(e)["msg_seen"]
