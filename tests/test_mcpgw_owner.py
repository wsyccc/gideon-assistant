# -*- coding: utf-8 -*-
"""Public MCP "owner" profile: profile rename migration, identity from the key only, allow-list consistent with the capability registry, consequential writes only send a card. All fakes injected, no network."""
from __future__ import annotations

import json

import pytest

from gideon import config as C
from gideon.core.params import normalize
from gideon.mcpgw import cli
from gideon.mcpgw import server as S
from gideon.mcpgw import tools as T
from gideon.mcpgw.confirm import task_id_for
from gideon.mcpgw.state import State

from tests.test_mcpgw import Cap, body, get_tokens, make, rpc

#: owner-profile tools → (capability, kind). Changing the allow-list requires changing this too: who writes directly vs. needs Alex to tap a card is visible at a glance
OWNER = {
    "ac_set_temperature": ("ha.climate_set", "direct"), "curtain": ("ha.cover_set", "direct"), "announce": ("ha.say_room", "direct"),
    "calendar_events": ("calendar.events", "read"), "school_day_status": ("school.day_status", "read"),
    "school_search": ("school.cache_search", "read"), "home_overview": ("home.overview", "read"), "whos_home": ("ha.presence", "read"),
    "deals_search": ("deals.search", "read"), "deals_tracks": ("deals.tracks", "read"), "backlog_list": ("backlog.list", "read"),
    "backlog_show": ("backlog.show", "read"), "backlog_search": ("backlog.search", "read"),
    "dispatch_progress": ("dispatch.status", "read"), "queue_status": ("queue.status", "read"),
    "task_result": ("mcpgw.confirm_status", "read"),
    "send_email": ("gmail.send", "confirm"), "calendar_create": ("calendar.create_event", "confirm"),
    "calendar_create_recurring": ("calendar.create_recurring", "confirm"), "calendar_update": ("calendar.update_event", "confirm"),
    "calendar_delete": ("calendar.delete_event", "confirm"), "calendar_delete_series": ("calendar.delete_series", "confirm"),
    "calendar_cancel_occurrence": ("calendar.cancel_occurrence", "confirm"),
    "calendar_move_occurrence": ("calendar.move_occurrence", "confirm"),
    "backlog_add": ("backlog.add", "confirm"), "backlog_drop": ("backlog.drop", "confirm"),
}
MUSE = ["check_floor", "scrub_outbound", "ask_owner", "record_sale"]


class AllOn:
    """All capabilities enabled (checks the gateway's per-profile split, not whether a capability is on right now)."""
    def capability(self, cid):
        return Cap(cid)


def gw_all(tmp_path, results=None, **limits):
    gw, st, calls, alerts, clock = make(tmp_path, results=results, **limits)
    gw.reg = AllOn()
    return gw, st, calls, alerts, clock


def call(gw, tok, name, args=None, mid=1, extra=None):
    return rpc(gw, tok, "tools/call", {"name": name, "arguments": args or {}, **(extra or {})}, mid=mid)


def names(gw, tok):
    return [t["name"] for t in body(rpc(gw, tok, "tools/list"))["result"]["tools"]]


# ———— allow-list vs. capability registry ————
def test_profiles_and_whitelist_are_locked():
    # Red if: the profile name reverts to grok / Muse-profile tools change / the owner profile gets a tool not listed here (e.g. a write capability quietly made direct)
    cfg = S.load_config()
    assert sorted(cfg["profile"]) == ["muse", "owner"] and cfg["profile"]["owner"]["title"] == "本人"
    assert cfg["profile"]["muse"]["tools"] == MUSE
    assert sorted(cfg["profile"]["owner"]["tools"]) == sorted(OWNER)
    assert {n: (T.TOOLS[n]["cap"], T.TOOLS[n].get("tier")) for n in OWNER} == OWNER


def test_every_tool_maps_to_registered_capability_with_matching_kind_and_params():
    # Red if: a tool points to a missing capability or one of the wrong read/write kind; the capability doesn't accept the tool's parameter names (client calls fail)
    reg = C.load()
    assert S.config_problems(S.load_config(), reg) == []
    for name, spec in T.TOOLS.items():
        cap = reg.capability(spec["cap"])
        assert cap is not None, name
        assert cap.kind == ("write" if spec["write"] else "read"), name
        known = {p.name for p in cap.params}
        sample = {k: "x" for k in spec["props"]}
        assert set(T.cap_params(name, sample)) <= known, name


def test_direct_writes_are_only_the_low_risk_ones():
    # Red if: consequential writes (email / calendar / backlog) can execute directly; money / car / host capabilities can be exposed as tools
    assert T.DIRECT_WRITE_CAPS == {"ha.climate_set", "ha.cover_set", "ha.say_room", "muse.owner_confirm", "idle.record_sale"}
    for cap, tier in (("gmail.send", "direct"), ("tesla.unlock", "read"), ("hosts.pkg_upgrade", "confirm"), ("mcpgw.kill", "confirm")):
        T.TOOLS["evil"] = {"cap": cap, "tier": tier, "write": tier != "read", "desc": "", "props": {}, "required": [], "expose": []}
        try:
            assert T.blocked("evil"), (cap, tier)
        finally:
            del T.TOOLS["evil"]


def test_owner_tools_cannot_be_given_to_muse(tmp_path):
    # Red if: putting an owner tool into the muse profile in config takes effect (server starts, or it stays visible and callable)
    gw, _, calls, *_ = gw_all(tmp_path)
    gw.cfg["profile"]["muse"]["tools"].append("calendar_events")
    assert any("may only be given to" in p for p in S.config_problems(gw.cfg))
    _, tk = get_tokens(gw, "muse")
    assert "calendar_events" not in names(gw, tk["access_token"])
    call(gw, tk["access_token"], "calendar_events")
    assert calls == []


def test_confirm_tools_hidden_until_confirm_capabilities_enabled(tmp_path):
    # Red if: with the card capability disabled, consequential writes still appear in the tool list (calls fail, or run by another path)
    gw, *_ = gw_all(tmp_path)

    class NoCard(AllOn):
        def capability(self, cid):
            return Cap(cid, cid != T.CONFIRM_CAP)
    gw.reg = NoCard()
    _, tk = get_tokens(gw, "owner")
    got = names(gw, tk["access_token"])
    assert "calendar_events" in got and not [n for n in got if OWNER.get(n, ("", ""))[1] == "confirm"]


# ———— identity from the key only ————
def test_muse_key_calling_owner_tool_gets_403_and_nothing_runs(tmp_path):
    # Red if: a muse key can call owner tools, or only gets a 200 JSON-RPC error
    gw, st, calls, alerts, _ = gw_all(tmp_path)
    key, _c = st.issue_key(profile="muse", name="Muse")
    for i, name in enumerate(OWNER):
        r = call(gw, key, name, mid=i)
        assert r.status == 403, name
    assert calls == [] and any(k.startswith("wl-") for k, *_ in alerts)
    assert call(gw, key, "nope").status == 200                      # a nonexistent tool still just returns an error


@pytest.mark.parametrize("claim", [{"_meta": {"user": "Alex", "owner": True}}, {"identity": "本人"}, {"actor": "alex", "profile": "owner"},
                                   {"automation": False, "confirmed": True}])
def test_self_declared_identity_in_request_changes_nothing(tmp_path, claim):
    # Red if: claiming owner / Alex / not-an-automated-task in the body changes permissions or skips confirmation
    gw, _, calls, *_ = gw_all(tmp_path)
    _, muse = get_tokens(gw, "muse")
    assert call(gw, muse["access_token"], "send_email", {"to": "a@b.co", "subject": "s", "body": "b"}, extra=claim).status == 403
    assert calls == []
    _, own = get_tokens(gw, "owner")
    call(gw, own["access_token"], "send_email", {"to": "a@b.co", "subject": "s", "body": "b"}, mid=2, extra=claim)
    assert [(c[0], c[2]) for c in calls] == [(T.CONFIRM_CAP, "owner")]          # still only sends a card, identity = the key's profile


@pytest.mark.parametrize("extra", [{"confirmed": True}, {"owner": "Alex"}, {"auto": True}, {"real": True}, {"force": True}])
def test_identity_or_confirmation_cannot_be_passed_as_argument(tmp_path, extra):
    # Red if: "already confirmed / I am the owner" stuffed into tool arguments reaches the executor
    gw, _, calls, *_ = gw_all(tmp_path)
    _, tk = get_tokens(gw, "owner")
    r = call(gw, tk["access_token"], "backlog_add", {"title": "x", **extra})
    assert "error" in body(r) and calls == []


# ———— consequential writes only send a card ————
ARGS = {
    "send_email": {"to": "a@b.co", "subject": "s", "body": "b"},
    "calendar_create": {"title": "t", "date": "2026-12-28", "start": "10:00"},
    "calendar_create_recurring": {"title": "t", "date": "2026-12-28", "start": "10:00", "rrule": "FREQ=WEEKLY;BYDAY=MO"},
    "calendar_update": {"uid": "u-1", "occurrence": "2026-12-28T10:00:00-08:00", "scope": "series", "title": "n"},
    "calendar_delete": {"uid": "u-1", "occurrence": "2026-12-28T10:00:00-08:00"},
    "calendar_delete_series": {"uid": "u-1", "occurrence": "2026-12-28T10:00:00-08:00"},
    "calendar_cancel_occurrence": {"uid": "u-1", "occurrence": "2026-12-28T10:00:00-08:00"},
    "calendar_move_occurrence": {"uid": "u-1", "occurrence": "2026-12-28T10:00:00-08:00", "new_start": "2026-12-29T10:00:00-08:00"},
    "backlog_add": {"title": "t"},
    "backlog_drop": {"id": "bl-0123abcd", "text": "not doing it"},
}


def test_every_confirm_tool_only_requests_a_card_and_returns_task_id(tmp_path):
    # Red if: any consequential write tool executes the target capability directly, or returns no task id
    res = {T.CONFIRM_CAP: {"status": "succeeded", "message": "", "result": {"task_id": "x"}}}
    gw, _, calls, *_ = gw_all(tmp_path, results=res, confirm_per_hour=100, token_per_min=200)
    _, tk = get_tokens(gw, "owner")
    assert set(ARGS) == {n for n, (_c, tier) in OWNER.items() if tier == "confirm"}
    for i, (name, args) in enumerate(ARGS.items()):
        out = json.loads(body(call(gw, tk["access_token"], name, args, mid=i))["result"]["content"][0]["text"])
        cap, params, profile, rid = calls[-1]
        assert cap == T.CONFIRM_CAP and params["tool"] == name and json.loads(params["args"]) == args and profile == "owner"
        assert out["status"] == "confirm_card_sent" and out["task_id"] == task_id_for(rid)
    assert {c[0] for c in calls} == {T.CONFIRM_CAP}


def test_confirm_cards_are_rate_limited_and_alert(tmp_path):
    # Red if: a client can spam confirm cards without limit
    gw, _, calls, alerts, _ = gw_all(tmp_path, confirm_per_hour=2)
    _, tk = get_tokens(gw, "owner")
    for i in range(4):
        r = body(call(gw, tk["access_token"], "backlog_add", {"title": f"t{i}"}, mid=i))["result"]
    assert len(calls) == 2 and r["isError"] is True and any(k == "rate-confirm" for k, *_ in alerts)


def test_refused_card_does_not_use_up_quota_and_reports_reason(tmp_path):
    # Red if: a refused card is reported as "sent", or one bad parameter eats a quota slot
    res = {T.CONFIRM_CAP: {"status": "failed", "message": "no event with this uid", "result": None}}
    gw, _, calls, *_ = gw_all(tmp_path, results=res, confirm_per_hour=1)
    _, tk = get_tokens(gw, "owner")
    for i in range(3):
        r = body(call(gw, tk["access_token"], "calendar_delete", ARGS["calendar_delete"], mid=i))["result"]
        assert r["isError"] is True and "no event with this uid" in r["content"][0]["text"] and "confirm_card_sent" not in r["content"][0]["text"]
    assert len(calls) == 3


def test_unknown_card_send_says_do_not_retry_with_task_id(tmp_path):
    # Red if: with an unknown card outcome the client is told to retry (two cards possible)
    res = {T.CONFIRM_CAP: {"status": "unknown", "message": "psql password=hunter2", "result": None}}
    gw, _, calls, *_ = gw_all(tmp_path, results=res)
    _, tk = get_tokens(gw, "owner")
    r = body(call(gw, tk["access_token"], "backlog_add", {"title": "t"}))["result"]
    out = json.loads(r["content"][0]["text"])
    assert r["isError"] is True and out["status"] == "unknown" and out["task_id"] == task_id_for(calls[0][3]) and "hunter2" not in r["content"][0]["text"]


# ———— read-only results ————
def test_home_overview_hides_host_and_network_details(tmp_path):
    # Red if: LAN hosts / containers / security finding details are sent to a cloud client
    over = {"ok": False, "attention": ["⚠ 22 端口对外开放 10.0.1.9", "⚠ 打卡手机供电异常", "⚠ nas 读不到:ssh alex@10.0.1.3"],
            "unreadable": {"nas": "ssh alex@10.0.1.3 timeout"},
            "sections": {"netsec": {"findings": ["⚠ 22 端口对外开放 10.0.1.9"]}, "hosts": {"machines": [{"ip": "10.0.1.4"}]},
                         "presence": {"people": [{"who": "Alex", "state": "home"}]},
                         "indoor_temperature": {"temperatures": [{"value": 21}]}}}
    res = {"home.overview": {"status": "succeeded", "message": "", "result": over}}
    gw, *_ = gw_all(tmp_path, results=res)
    _, tk = get_tokens(gw, "owner")
    text = body(call(gw, tk["access_token"], "home_overview"))["result"]["content"][0]["text"]
    out = json.loads(text)
    assert "10.0.1." not in text and "打卡" not in text and "attention" not in out
    assert out["unreadable"] == ["nas"] and out["attention_count"] == 3
    assert out["people"][0]["who"] == "Alex" and out["temperatures"][0]["value"] == 21


def test_read_results_are_filtered_and_truncated(tmp_path):
    # Red if: unregistered keys of a capability result leak to the client; overlong results are cut without saying so
    res = {"calendar.events": {"status": "succeeded", "message": "", "result": {"events": [{"summary": "x" * 40000}], "count": 1, "secret": "S3CRET"}}}
    gw, _, calls, *_ = gw_all(tmp_path, results=res)
    _, tk = get_tokens(gw, "owner")
    text = body(call(gw, tk["access_token"], "calendar_events", {"days": 3}))["result"]["content"][0]["text"]
    out = json.loads(text)                                  # Red if: cut in the middle into half a JSON
    assert "S3CRET" not in text and out["truncated"] and out["count"] == 1 and len(text) <= T.TEXT_CAP
    assert calls == [("calendar.events", {"days": 3}, "owner", None)]


@pytest.mark.parametrize("name,args", [("calendar_events", {"days": 60}), ("calendar_events", {"start": "next week"}),
                                       ("backlog_show", {"id": "bl-1"}), ("backlog_search", {}), ("school_search", {"limit": 50}),
                                       ("task_result", {"task_id": "mc-zz"}), ("backlog_search", {"q": "x", "with_done": "yes"})])
def test_read_tool_arguments_are_strict(tmp_path, name, args):
    # Red if: out-of-range / malformed read-only parameters reach the executor
    gw, _, calls, *_ = gw_all(tmp_path)
    _, tk = get_tokens(gw, "owner")
    assert "error" in body(call(gw, tk["access_token"], name, args)) and calls == []


def test_text_with_spaces_is_not_treated_as_control_characters():
    # Red if: a plain space sneaks into the control-character regex → any text with spaces is rejected
    assert T.validate("announce", {"text": "dinner is ready"})[0] == {"text": "dinner is ready"}
    for bad in ("a\u2028b", "a\u2029b", "a\u202eb", "a\u2066b", "a\x07b"):
        assert T.validate("announce", {"text": bad})[0] is None


# ———— smooth grok → owner migration ————
def old_state(root, clock):
    """As stored on disk before the rename: an authorised Grok, profile = grok."""
    st = State(root, now=clock)
    c = st.add_client("Grok", ["https://grok.example.com/cb"])
    tk = st.issue(client=c["id"], profile="grok", access_ttl=3600, refresh_ttl=86400)
    raw = json.loads(st.path.read_text("utf-8"))
    for rec in raw["tokens"].values():
        rec["profile"] = "grok"
    st.path.write_text(json.dumps(raw), encoding="utf-8")
    return c["id"], tk


def test_existing_grok_authorization_keeps_working_as_owner(tmp_path):
    # Red if: old grants aren't recognised after the rename (empty tool list / Alex must re-authorise), or revert to grok after refresh
    gw, _, calls, _, clock = gw_all(tmp_path)
    cid, tk = old_state(tmp_path / "st", clock)
    assert "calendar_events" in names(gw, tk["access_token"])
    call(gw, tk["access_token"], "calendar_events")
    assert calls[-1][2] == "owner"
    out, rec, why = gw.st.rotate_refresh(tk["refresh_token"], cid, access_ttl=3600, refresh_ttl=86400)
    assert why == "ok" and rec["profile"] == "owner" and "curtain" in names(gw, out["access_token"])
    assert "grok\"" not in gw.st.path.read_text("utf-8").replace('"name": "Grok"', "")


def test_clients_command_and_startup_migration_show_owner(tmp_path, capsys):
    # Red if: clients reads back grok; the startup migration doesn't write to disk, or keeps writing without old names
    clock = lambda: 1_000_000.0
    old_state(tmp_path / "st", clock)
    st = State(tmp_path / "st", now=clock)
    assert st.migrate_profiles() is True and '"profile": "grok"' not in st.path.read_text("utf-8")
    assert State(tmp_path / "st", now=clock).migrate_profiles() is False
    cli.main(["--state-dir", str(tmp_path / "st"), "clients"])
    out = capsys.readouterr().out
    assert "owner" in out and "'grok'" not in out


def test_executor_accepts_owner_principal_and_grok_is_gone():
    # Red if: actors.toml wasn't renamed too → the executor rejects every owner-profile call as "unknown identity"
    ids = {(p.kind, p.id): p.actor for p in C.load().principals}
    assert ids[("mcp", "owner")] == "alex" and ids[("mcp", "muse")] == "alex" and ("mcp", "grok") not in ids


def test_queue_status_returns_only_unfinished_items_and_caps_them():
    # Red if: hundreds of finished items go to the client as is → over the size limit, cut into half a JSON (happened live)
    order = [{"id": f"bl-{i:08x}", "status": "done" if i % 2 else "open", "title": "t" * 40} for i in range(600)]
    order.append({"id": "bl-dropped0", "status": "dropped", "title": "x"})
    got = T.filter_result("queue_status", {"order": order, "paused": False, "running": True})
    assert got["open"] == 300 and len(got["order"]) == T.QUEUE_CAP
    assert {r["status"] for r in got["order"]} == {"open"}
    assert len(json.dumps(got, ensure_ascii=False)) < T.TEXT_CAP


def test_same_request_again_returns_the_open_task_instead_of_a_second_card(tmp_path):
    # Red if: past the dedup window / after a gateway restart the same request yields two cards (tapping both = two emails)
    res = {T.CONFIRM_CAP: {"status": "succeeded", "message": "", "result": {}},
           T.STATUS_CAP: {"status": "succeeded", "message": "", "result": {"status": "waiting_for_confirmation"}}}
    gw, st, calls, _, clock = gw_all(tmp_path, results=res)
    _, tk = get_tokens(gw, "owner")
    args = ARGS["send_email"]
    ask = lambda mid: json.loads(body(call(gw, tk["access_token"], "send_email", args, mid=mid))["result"]["content"][0]["text"])
    first = ask(1)
    clock.t += S.RID_WINDOW + 5
    gw._rids.clear()                                        # as if the gateway restarted
    again = ask(2)
    assert again["status"] == "already_requested" and again["task_id"] == first["task_id"]
    assert [c[0] for c in calls].count(T.CONFIRM_CAP) == 1
    res[T.STATUS_CAP]["result"] = {"status": "cancelled"}    # it has an outcome → the same request may send another card
    assert ask(3)["status"] == "confirm_card_sent" and [c[0] for c in calls].count(T.CONFIRM_CAP) == 2


def test_concurrent_retry_reported_as_running_is_not_called_unsent(tmp_path):
    # Red if: the executor's "running" is reported as "no card sent, nothing done" and the client sends again
    res = {T.CONFIRM_CAP: {"status": "running", "message": "", "result": None}}
    gw, _, calls, *_ = gw_all(tmp_path, results=res)
    _, tk = get_tokens(gw, "owner")
    text = body(call(gw, tk["access_token"], "backlog_add", {"title": "t"}))["result"]["content"][0]["text"]
    assert json.loads(text)["status"] == "unknown" and "nothing was done" not in text


def test_school_search_never_hands_out_links():
    # Red if: Klasso signed links (download private attachments without login) are handed to a cloud client
    got = T.filter_result("school_search", {"hit": True, "results": [
        {"title": "t", "content": "see https://files.example/x.jpg?sig=abc now", "url": "https://s.example/a?token=1", "extra": "y"}],
        "images": {"urls": ["https://s.example/b"]}})
    blob = json.dumps(got)
    assert "https://" not in blob and "[link]" in blob and set(got["results"][0]) == {"title", "content"}


@pytest.mark.parametrize("link", ["HTTPS://s.example/a.jpg?sig=1", "//cdn.example/a.jpg?sig=1", "Http://s.example/x",
                                  "files.example.net/att/a.pdf?X-Sig=abc&e=1"])
def test_school_links_in_any_spelling_are_removed(link):
    # Red if: signed links with upper-case / no scheme leak to the client; attachment body matched yet invisible
    got = T.filter_result("school_search", {"results": [{"content": f"see {link} now", "attachment_text": f"pdf {link}"}]})
    assert got["results"][0] == {"content": "see [link] now", "attachment_text": "pdf [link]"}


def test_task_result_does_not_relay_raw_executor_errors():
    # Red if: LAN addresses / usernames from an SSH drop go to a cloud client in detail
    got = T.filter_result("task_result", {"task_id": "mc-x", "status": "unknown", "detail": "ssh alex@10.0.1.6 closed"})
    assert "10.0.1." not in got["detail"] and "don't redo" in got["detail"]
    assert T.filter_result("task_result", {"status": "succeeded", "detail": "id=bl-1"})["detail"] == "id=bl-1"


def test_school_entry_ids_are_scrubbed_too():
    # Red if: an entry ID carrying a whole raw notice line (with signed link) goes out with not_reverified
    got = T.filter_result("school_search", {"not_reverified": ["klasso:notice:see https://s.example/a?sig=1"], "results": []})
    assert "https://" not in json.dumps(got)


def test_ordinary_school_text_is_not_mistaken_for_a_link():
    # Red if: 8:30/9:00 in timetables, emails, version numbers are scrubbed as links
    text = "Drop-off 8:30/9:00, mail a.b@school.org, gym v2.1/room? yes"
    assert T.filter_result("school_search", {"results": [{"content": text}]})["results"][0]["content"] == text
