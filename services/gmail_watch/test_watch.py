# -*- coding: utf-8 -*-
"""gmail-watch: read-only IMAP / parsing / baseline / dedup / ads not pushed / child routing / calendar gate / login
alerts / model chain. IMAP, model, search, push and calendar writes are all injected fakes (network sealed).
Model verdict fixtures and push assertions are Chinese because the product's family-facing output is Chinese."""
from __future__ import annotations

import imaplib
import importlib.util
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("gmail_watch", HERE / "watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)
IM = W.IM
TODAY = date(2026, 11, 1)
CONF = {"child": {"keywords": ["piano"], "school": {"domains": ["exampleschool.example"]},
                  "course": {"domains": ["exampledance.example"], "addresses": ["teacher@gmail.com"]}},
        "known_orgs": {"domains": ["cityoval.example"]}, "limits": {"max_per_run": 6, "max_images": 4}}


def hdr(mid, frm="a@shop.com", subj="Hi", bulk=False, date="Sun, 1 Nov 2026 10:00:00 -0700"):
    return (f"From: Shop <{frm}>\r\nTo: alex@example.com\r\nSubject: {subj}\r\nDate: {date}\r\n"
            f"Message-ID: {mid}\r\n" + ("List-Unsubscribe: <mailto:u@x>\r\n" if bulk else "") + "\r\n").encode()


def msg(mid, frm="a@shop.com", subj="Hi", text="hello", bulk=False, date="Sun, 1 Nov 2026 10:00:00 -0700"):
    return hdr(mid, frm, subj, bulk, date)[:-2] + b"Content-Type: text/plain; charset=utf-8\r\n\r\n" + text.encode()


class FakeConn:
    """Records every IMAP command sent, to assert read-only use (no STORE / COPY / EXPUNGE, every select readonly)."""
    def __init__(self, mails: dict, uv=7, sent_to=()):
        self.mails, self.uv, self.sent_to = mails, uv, set(sent_to)
        self.log: list = []
        self.since_hits: list[int] | None = None

    def select(self, box, readonly=False):
        self.log.append(("select", box, readonly))
        return "OK", [b"1"]

    def response(self, key):
        return "OK", [str(self.uv if key == "UIDVALIDITY" else max(self.mails, default=0) + 1).encode()]

    def uid(self, cmd, *a):
        self.log.append((cmd, *a))
        if cmd == "SEARCH" and a[1] == "SINCE":
            return "OK", [" ".join(map(str, self.since_hits or sorted(self.mails))).encode()]
        if cmd == "SEARCH" and a[1].startswith("UID "):
            lo = int(a[1].split()[1].split(":")[0])
            ids = [u for u in self.mails if u >= lo] or [max(self.mails)]          # real IMAP: N:* returns the last mail when no larger UID exists
            return "OK", [" ".join(map(str, ids)).encode()]
        if cmd == "SEARCH" and a[1] == "TO":
            return "OK", [b"1" if a[2].strip('"') in self.sent_to else b""]
        if cmd == "FETCH":
            raw = self.mails[int(a[0])]
            if "HEADER" in a[1]:
                raw = raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            return "OK", [(b"x", raw), b")"]
        raise AssertionError(f"unexpected IMAP command {cmd}")

    def logout(self):
        pass


class Env:
    def __init__(self, mails, verdict=None, qwen=True, uv=7, push_status=None, cal_status="succeeded", sent_to=()):
        self.conn = FakeConn(mails, uv, sent_to)
        self.verdict, self.qwen = verdict or {}, qwen
        self.pushes, self.alerts, self.cals, self.prompts, self.searches, self.mails = [], [], [], [], [], []
        self.push_status, self.cal_status = push_status or {}, cal_status

    def classify(self, prompt, images=()):
        self.prompts.append(prompt)
        if not self.qwen:
            return None
        base = {"kind": "action", "need_search": False, "child_related": False, "title": "标题", "org": "某机构", "summary": "说了啥",
                "key": ["地点 社区中心"], "todo": ["报名"], "deadline": "", "links": ["https://x.example/reg"], "calendar": {"action": "none"}}
        return {**base, **self.verdict}

    def web(self, q):
        self.searches.append(q)
        return "- Foo Org (https://foo): a community club"

    def push(self, title, body, rid, images=(), skip=(), actors=("alex",), mail=None):
        self.pushes.append((title, body, rid, list(actors), list(skip)))
        self.mails.append(mail)
        return {a: self.push_status.get(a, "succeeded") for a in actors if a not in skip}

    def alert_push(self, title, body, rid):
        self.alerts.append((title, body, rid))
        return "succeeded"

    def cal_write(self, params, rid):
        self.cals.append((params, rid))
        return self.cal_status, "msg"

    def run(self, path, connect=None, now=None, conf=None, **kw):
        return W.run(now=now, connect=connect or (lambda: self.conn), classify=self.classify, web=self.web, push=self.push, alert_push=self.alert_push,
                     cal_write=self.cal_write, state_path=path, today=TODAY, conf=conf or CONF, **{"convo": {}, **kw})


def test_first_run_baseline_no_push_and_readonly(tmp_path):
    # Red if: the first run pushes old mail, or select is not readonly / a write command such as STORE is sent
    e = Env({1: msg("<1@x>"), 2: msg("<2@x>")})
    assert e.run(tmp_path / "s.json") == 0
    assert e.pushes == [] and W.load_state(tmp_path / "s.json")["last_uid"] == 2
    e.run(tmp_path / "s.json")
    assert all(x[2] is True for x in e.conn.log if x[0] == "select")
    assert not [x for x in e.conn.log if x[0] in ("STORE", "COPY", "EXPUNGE")]


def test_new_mail_pushed_once_and_dedup_by_message_id(tmp_path):
    # Red if: the same Message-ID (UID rewind replay) is pushed again
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", subj="Winter registration")
    assert e.run(p) == 0 and len(e.pushes) == 1 and e.pushes[0][3] == ["alex"]
    st = W.load_state(p)
    st["last_uid"] = 1                                       # simulate a UID rewind
    W.save_state(p, st)
    e.run(p)
    assert len(e.pushes) == 1


def test_ad_not_pushed_but_marked_seen(tmp_path):
    # Red if: a pure ad is pushed to Alex / ads are not marked seen and get re-judged every run
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"kind": "ad"})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", bulk=True)
    assert e.run(p) == 0 and e.pushes == [] and "<2@x>" in W.load_state(p)["seen"]


def test_child_sender_goes_to_its_group_even_if_model_says_ad(tmp_path):
    # Red if: listed child-org mail goes only to Alex / is DMed to Alex + Sam / is swallowed when the model says ad;
    # course-list mail (exampledance) misses the courses group, school-list mail misses the EXS group
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"kind": "ad", "child_group": "school"})   # the model saying school cannot override the list
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", frm="info@exampledance.example", subj="Recital")
    e.conn.mails[3] = msg("<3@x>", frm="office@exampleschool.example", subj="PD day")
    e.run(p)
    assert [x[3] for x in e.pushes] == [["course"], ["group"]] and all(x[0].startswith("[疑似广告]") for x in e.pushes)


@pytest.mark.parametrize("group,want", [("course", ["course"]), ("school", ["group"]), (" School", ["group"]), ("other", ["alex"]),
                                        ("", ["alex"]), ("COURSE ", ["course"]), ("dance", ["alex"]), (None, ["alex"]),
                                        (["school"], ["alex"])])
def test_off_list_child_mail_routed_by_model_group_unsure_goes_alex(tmp_path, group, want):
    # Red if: unlisted child mail the model clearly calls course / school misses the courses / EXS group;
    # or other / missing / unreadable lands in a group (uncertain → Alex only: nothing lost, no wrong-group noise)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": group})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", frm="hello@newswimclub.ca", subj="Lesson change")
    assert e.run(p) == 0 and [x[3] for x in e.pushes] == [want]


STUBHUB = {"kind": "action", "child_related": True, "child_group": "other", "title": "StubHub 迪士尼冰上秀确认·待收票",
           "calendar": {"action": "create", "confidence": "high", "title": "Disney On Ice", "date": "2026-11-29", "start": "15:00"}}


@pytest.mark.parametrize("group", ["other", "school", "course"])
def test_replay_stubhub_disney_on_ice_tickets_go_alex_only_calendar_unchanged(tmp_path, group):
    # Replays two ticket-order mails (child_related=true, child_group=other) with the real config.
    # Red if: they go to the EXS family group / courses group / are dropped; are passed to family_cal;
    # the [alex_only] ticketing platforms do not override a model misjudgment of school / course (prompt alone is not enough);
    # or the routing change also altered the calendar decision (child-related + create/high still writes the calendar)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={**STUBHUB, "child_group": group})
    fam_calls = []
    run = lambda: W.run(connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push, cal_write=e.cal_write,
                        state_path=p, today=date(2026, 11, 28), conf=W.load_conf(), klasso_state=lambda: {}, convo={},
                        family_cal=lambda raw, mt, td: fam_calls.append(raw) or [],
                        now=datetime(2026, 11, 28, 20, 0, tzinfo=timezone.utc))
    run()
    for uid, subj, text in ((28771, "Thanks for your order - Order #100000001",
                             "Alex, your order is confirmed! Next, you'll receive an email with a request to accept your tickets "
                             "by Sunday, November 29, 2026. Disney On Ice: Jump In! Sun, Nov 29, 2026 3:00pm"),
                            (28775, "Action required: Accept your ticket transfer",
                             "Alex, your tickets are ready! Accept the ticket transfer as soon as possible. Disney On Ice Nov 29, 2026")):
        raw = msg(f"<stubhub-{uid}@stubhub.com>", frm="noreply@stubhub.com", subj=subj, text=text, date="Sat, 28 Nov 2026 19:00:00 +0000")
        e.conn.mails[uid] = raw.replace(b"From: Shop <", b"From: StubHub <")
    assert run() == 0
    assert [x[3] for x in e.pushes] == [["alex"], ["alex"]] and fam_calls == [] and e.alerts == []
    assert [c[0]["date"] for c in e.cals] == ["2026-11-29"] and W.CAL_DONE in e.pushes[0][1]   # second mail for the same event does not recreate it


def test_real_config_school_mail_still_exs_and_course_still_course_group(tmp_path):
    # Red if: listed school mail no longer reaches the EXS group / course-list mail no longer reaches the courses group —
    # a model child_group of other / missing must not override the list
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "other"})
    run = lambda: W.run(connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push, cal_write=e.cal_write,
                        state_path=p, today=TODAY, conf=W.load_conf(), klasso_state=lambda: {}, convo={},
                        now=datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc))
    run()
    e.conn.mails[2] = msg("<2@x>", frm="office@exampleschool.example", subj="PD Day reminder")
    e.conn.mails[3] = msg("<3@x>", frm="info@exampledance.example", subj="Recital rehearsal")
    assert run() == 0
    e.verdict = {"child_related": True}                       # model returned no child_group
    e.conn.mails[4] = msg("<4@x>", frm="x@exampleschool.example", subj="Field trip form")
    assert run() == 0
    assert [x[3] for x in e.pushes] == [["group"], ["course"], ["group"]]


def test_alex_only_platform_loses_to_child_list_and_needs_list_hit():
    # Red if: [alex_only] overrides the child lists (school / course providers' own mail rerouted to Alex); or non-[alex_only] senders are forced to Alex
    conf = {**CONF, "alex_only": {"domains": ["stubhub.com"]}}
    sh = {"from_addr": "noreply@stubhub.com", "from_name": "StubHub", "subject": ""}
    other = {"from_addr": "hello@newswimclub.ca", "from_name": "", "subject": ""}
    assert W.alex_only_sender(sh, conf) and not W.alex_only_sender(other, conf)
    assert W.child_route("school", {"child_group": "other"}, True) == W.ACTORS_CHILD
    assert W.child_route("course", {}, True) == W.ACTORS_COURSE
    assert W.child_route("", {"child_group": "school"}, True) == W.ACTORS_ALEX
    assert W.child_route("", {"child_group": "school"}, False) == W.ACTORS_CHILD


def test_prompt_says_self_bought_tickets_are_not_school_or_course():
    # Red if: the prompt does not tell the model that Alex's own ticket / shopping / order / parking confirmations are not school / course even with the child
    # → unlisted family-event ticket confirmations get classified as school again and land in the EXS group
    h = {"from_name": "a", "from_addr": "a@b.c", "subject": "s", "date": "", "bulk": False}
    pr = W.build_prompt(h, {"text": "x"}, {"child_sender": False, "child_kw": False, "known_org": False, "sent_before": False}, TODAY, 0)
    line = next(x for x in pr.splitlines() if x.strip().startswith('"child_group"'))
    assert all(w in line for w in ("票务", "购物", "订单", "停车", "带孩子", '"other"')), line
    assert "报名、缴费通知仍按 school / course" in line            # a course provider's own registration / fee confirmation must not be pushed to other by the "order" sentence


def test_non_child_mail_still_only_alex_even_if_model_says_course(tmp_path):
    # Red if: with child_related=false, child_group=course alone sends non-child mail to a group
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": False, "child_group": "course"})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", frm="bill@hydro.ca", subj="Bill")
    e.run(p)
    assert [x[3] for x in e.pushes] == [["alex"]]


def test_prompt_asks_model_for_child_group():
    # Red if: the prompt stops asking for child_group → unlisted course mail all lands in the EXS group
    h = {"from_name": "a", "from_addr": "a@b.c", "subject": "s", "date": "", "bulk": False}
    pr = W.build_prompt(h, {"text": "x"}, {"child_sender": False, "child_kw": False, "known_org": False, "sent_before": False}, TODAY, 0)
    assert '"child_group"' in pr and '"course"' in pr and '"school"' in pr


def test_real_config_splits_school_and_course_lists():
    # Red if: the course providers in config/gmail_watch.toml are not in the course group, or school / Klasso not in the school group
    conf = W.load_conf()
    h = lambda a: {"from_addr": a, "from_name": "", "subject": ""}
    # exampledance.example: a feedback mail came from admin@ on this domain, which was not on the list
    for a in ("info@exampledancecentre.example", "x@exampledance-ca.example", "office@examplemusic.example", "teacher.jamie@example.org",
              "admin@exampledance.example"):
        assert W.child_group_by_sender(h(a), conf) == "course", a
    for a in ("office@exampleschool.example", "x@exampleschool.example", "no-reply@klasso.example"):
        assert W.child_group_by_sender(h(a), conf) == "school", a
    assert W.child_group_by_sender(h("someone@gmail.com"), conf) == ""


def test_platform_sender_needs_both_domain_and_display_name():
    # Red if: dance-studio mail via classportal.example is not recognized (domain list only); or platform domain alone / display name alone counts as course
    conf = W.load_conf()
    h = lambda n, a: {"from_addr": a, "from_name": n, "subject": ""}
    assert W.child_group_by_sender(h("The Example Dance Centre", "noreply@classportal.example"), conf) == "course"
    assert W.child_group_by_sender(h("  the example  DANCE centre ", "noreply@classportal.example"), conf) == "course"
    assert W.child_group_by_sender(h("Other Dance Studio", "noreply@classportal.example"), conf) == ""
    assert W.child_group_by_sender(h("The Example Dance Centre", "spoof@evil.com"), conf) == ""
    assert W.child_group_by_sender(h("", "noreply@classportal.example"), conf) == ""


def test_real_config_exs_msm_platform_senders_are_school():
    # Red if: EXS newsletters via the school platform (noreply@schoolportal.example) are not on the school list →
    # school mail with a missing child_group misses the EXS group and family days; or the platform domain alone counts other schools as EXS
    conf = W.load_conf()
    h = lambda n: {"from_addr": "noreply@schoolportal.example", "from_name": n, "subject": ""}
    for n in ("Example Christian School", "Communications, EXS", " administration,  EXS ", "Board Clerk, EXS", "Admissions, EXS"):
        assert W.child_group_by_sender(h(n), conf) == "school", n
    assert W.child_group_by_sender(h("Other Christian Academy"), conf) == ""
    assert W.child_group_by_sender(h(""), conf) == ""


def test_replay_landing_dance_fall_break_reminder_one_push_in_course_group(tmp_path):
    # Replays a dance-studio reminder sent via the platform (The Example Dance Centre <noreply@classportal.example>) with the real config.
    # Red if: it misses the courses group (EXS group / Alex) / more than one push / a model school misjudgment changes the route
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "school", "kind": "info"})
    real = W.load_conf()
    run = lambda: W.run(connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push, cal_write=e.cal_write,
                        state_path=p, today=TODAY, conf=real, klasso_state=lambda: {},
                        now=datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc))   # pin the clock: a real clock hitting the weekly-reminder window would add a push
    run()
    raw = msg("<edc-28309@classportal.example>", frm="noreply@classportal.example", subj="EDC | Fall Break Reminder",
              text="Reminder: the studio is closed for Fall Break Nov 10-13th 2026.", date="Sun, 08 Nov 2026 16:51:51 +0000")
    e.conn.mails[28309] = raw.replace(b"From: Shop <", b"From: The Example Dance Centre <")
    assert run() == 0 and run() == 0
    assert [x[3] for x in e.pushes] == [["course"]] and e.alerts == []


def test_legacy_flat_child_list_counts_as_school():
    # Red if: a legacy top-level [child] domains entry is treated as non-child (school mail falls back to Alex only after upgrade)
    h = {"from_addr": "x@old.ca", "from_name": "", "subject": ""}
    assert W.child_group_by_sender(h, {"child": {"domains": ["old.ca"]}}) == "school"


def test_partial_delivery_retries_group_and_legacy_dm_state_still_goes_to_group(tmp_path):
    # Red if: undelivered group pushes are not retried / marked seen; legacy per-person state (alex / sam DMed) counts as group-delivered
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "school"}, push_status={"group": "failed"})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>")
    assert e.run(p) == 1 and "<2@x>" not in W.load_state(p)["seen"]
    st = W.load_state(p)
    st["sent"]["<2@x>"] = ["alex", "sam"]                  # legacy per-person delivery record
    W.save_state(p, st)
    e.push_status = {}
    assert e.run(p) == 0
    assert e.pushes[1][3] == ["group"] and e.pushes[1][4] == ["alex", "sam"] and "<2@x>" in W.load_state(p)["seen"]


def test_qwen_down_no_push_no_advance(tmp_path):
    # Red if: the raw mail is pushed / marked seen when the model is unavailable
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, qwen=False)
    e.run(p)
    e.conn.mails[2] = msg("<2@x>")
    assert e.run(p) == 1 and e.pushes == [] and W.load_state(p)["last_uid"] == 1
    e.qwen = True
    assert e.run(p) == 0 and len(e.pushes) == 1


def test_search_query_only_domain_and_only_when_model_asks(tmp_path):
    # Red if: the search query contains subject / body / family names; or it searches without the model asking
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"need_search": True})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", frm="x@foo.org", subj="Mia piano", text="Mia secret")
    e.run(p)
    assert e.searches == ["foo.org organization who is"]
    assert any("联网查到" in q for q in e.prompts)
    e2 = Env({1: msg("<1@x>")})
    e2.run(tmp_path / "t.json")
    e2.conn.mails[2] = msg("<2@x>")
    e2.run(tmp_path / "t.json")
    assert e2.searches == []


def test_calendar_gate():
    # Red if: low confidence / non-child / past date / missing start time still writes the calendar
    cal = lambda **k: {"calendar": {"action": "create", "confidence": "high", "title": "钢琴课", "date": "2026-11-02", "start": "14:15", "end": "14:45", **k}}
    assert W.calendar_decision(cal(), True, TODAY)[0] == "create"
    assert W.calendar_decision(cal(confidence="low"), True, TODAY)[0] == "suggest"
    assert W.calendar_decision(cal(), False, TODAY)[0] == "suggest"
    assert W.calendar_decision(cal(date="2026-10-01"), True, TODAY)[0] == "suggest"
    assert W.calendar_decision(cal(start=""), True, TODAY)[0] == "suggest"
    assert W.calendar_decision(cal(date="2099-01-01"), True, TODAY)[0] == "suggest"
    assert W.calendar_decision({"calendar": {"action": "none"}}, True, TODAY)[0] == "none"
    assert W.calendar_decision({"calendar": {"action": "suggest", "title": "x", "date": "2026-11-02", "start": "10:00"}}, True, TODAY)[0] == "suggest"


def test_calendar_created_once_and_unknown_not_retried(tmp_path):
    # Red if: the same event is created again from a second mail; the side effect is rerun after unknown
    p = tmp_path / "s.json"
    v = {"child_related": True, "calendar": {"action": "create", "confidence": "high", "title": "钢琴课", "date": "2026-11-02", "start": "14:15", "end": "14:45"}}
    piano = "Piano lesson on Nov 2 at 2:15pm"                 # the calendar date must appear in the source (date-check gate)
    e = Env({1: msg("<1@x>")}, verdict=v)
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", text=piano)
    e.conn.mails[3] = msg("<3@x>", subj="Re: 钢琴课", text=piano)
    e.run(p)
    assert len(e.cals) == 1 and e.cals[0][1].startswith("gmail-cal-") and "已写入" in e.pushes[0][1] and "已处理过" in e.pushes[1][1]
    e3 = Env({1: msg("<1@x>")}, verdict=v, cal_status="unknown")
    e3.run(tmp_path / "u.json")
    e3.conn.mails.update({2: msg("<2@x>", text=piano), 3: msg("<3@x>", text=piano)})
    e3.run(tmp_path / "u.json")
    assert len(e3.cals) == 1


def test_login_failure_alerts_once_only_to_ops(tmp_path):
    # Red if: an invalid password alerts every run / the alert contains the password
    p = tmp_path / "s.json"

    def bad():
        raise IM.MailError("登录被拒", "login")
    e = Env({1: msg("<1@x>")})
    assert e.run(p, connect=bad) == 1 and e.run(p, connect=bad) == 1
    assert len(e.alerts) == 1 and "gmail.app_password" in e.alerts[0][1] and e.pushes == []


def test_fetch_fail_alerts_after_two_rounds(tmp_path):
    # Red if: a single network blip alerts / repeated failures never alert
    p = tmp_path / "s.json"

    def bad():
        raise IM.MailError("连不上", "fetch")
    e = Env({1: msg("<1@x>")})
    e.run(p, connect=bad)
    assert e.alerts == []
    e.run(p, connect=bad)
    assert len(e.alerts) == 1


def test_uidvalidity_change_backfills_new_mail_only(tmp_path):
    # Red if: a UIDVALIDITY change re-pushes baseline mail / already-pushed mail, or misses new mail from that period
    from datetime import datetime, timezone
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>", date="Sat, 1 Aug 2026 10:00:00 -0700")})
    e.run(p, now=datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc))
    e.conn.mails[2] = msg("<2@x>")
    e.run(p, now=datetime(2026, 11, 1, 16, 30, tzinfo=timezone.utc))
    assert len(e.pushes) == 1
    e.conn.mails[3] = msg("<3@x>")
    e.conn.uv = 8
    e.run(p, now=datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc))
    assert len(e.pushes) == 2 and W.load_state(p)["uidvalidity"] == 8
    assert any("SINCE" in x for x in e.conn.log)


def test_max_per_run_leaves_rest_for_next_round(tmp_path):
    # Red if: the whole backlog goes to the model in one run / the overflow is dropped
    p = tmp_path / "s.json"
    e = Env({1: msg("<0@x>")})
    e.run(p)
    for i in range(2, 10):
        e.conn.mails[i] = msg(f"<{i}@x>")
    e.run(p)
    assert len(e.pushes) == 6
    e.run(p)
    assert len(e.pushes) == 8


def test_parse_body_html_and_image_attachment():
    # Red if: HTML mail is not converted to text / image attachments are not passed through
    raw = (b"From: a@b.c\r\nSubject: x\r\nMIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary=B\r\n\r\n--B\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hello <a href='https://r.example/x'>reg</a></p><style>x{}</style>\r\n--B\r\n"
           b"Content-Type: image/png; name=a.png\r\nContent-Transfer-Encoding: base64\r\nContent-Disposition: attachment; filename=a.png\r\n\r\niVBORw0KGgo=\r\n--B--\r\n")
    b = IM.parse_body(raw)
    assert "Hello" in b["text"] and "https://r.example/x" in b["text"] and "x{}" not in b["text"]
    assert b["attachments"][0]["data"].startswith(b"\x89PNG")


def test_login_rejected_maps_to_login_kind():
    # Red if: an IMAP login rejection is treated as a retryable network error (Alex is never reminded) / the error text contains the password
    class F:
        def __init__(self, *a, **k): pass
        def login(self, *a): raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
    with pytest.raises(IM.MailError) as ei:
        IM.connect("pw-secret", factory=F)
    assert ei.value.kind == "login" and "pw-secret" not in str(ei.value)


def test_sent_history_hint_and_address_sanitized():
    # Red if: the correspondence check cannot read Sent; a sender address with quotes / spaces is spliced into the IMAP command (injection)
    c = FakeConn({1: msg("<1@x>")}, sent_to={"a@b.com"})
    assert IM.has_sent_to(c, "a@b.com") is True and IM.has_sent_to(c, "z@b.com") is False
    n = len(c.log)
    assert IM.has_sent_to(c, 'a@b.com" OR ALL') is False and len(c.log) == n


def test_is_child_sender_and_known_org():
    # Red if: domain-suffix matching is wrong (evil-exampledance.example counted as a child org)
    h = lambda a: {"from_addr": a, "from_name": "", "subject": ""}
    assert W.is_child_sender(h("x@mail.exampledance.example"), CONF) and W.is_child_sender(h("teacher@gmail.com"), CONF)
    assert W.is_child_sender(h("a@exampleschool.example"), CONF) and not W.is_child_sender(h("a@gmail.com"), CONF)
    assert not W.is_child_sender(h("x@evil-exampledance.example"), CONF)
    assert W.known_org(h("tbarn@cityoval.example"), CONF)


def test_parse_body_placeholder_plain_uses_html():
    # Red if: a plain-text placeholder ("best viewed in HTML") is still all that gets pushed (regression)
    raw = (b"From: a@b.c\r\nSubject: x\r\nMIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary=B\r\n\r\n--B\r\n"
           b"Content-Type: text/plain; charset=utf-8\r\n\r\nThis email is best viewed in HTML.\r\n--B\r\n"
           b"Content-Type: text/html; charset=utf-8\r\n\r\n<p>Hello K Families, picnic on Friday.</p>\r\n--B--\r\n")
    assert "Hello K Families" in IM.parse_body(raw)["text"]
    ok = b"From: a@b.c\r\nSubject: x\r\nContent-Type: text/plain\r\n\r\nreal plain body"
    assert IM.parse_body(ok)["text"] == "real plain body"


def test_web_real_never_crashes_and_no_deleted_module(monkeypatch):
    # Red if: web_real imports the removed gideon.gateway.websearch / a search failure crashes the run
    import sys
    assert "gateway import websearch" not in (HERE / "watch.py").read_text()
    import gideon.connectors.web as web
    monkeypatch.setattr(web, "web_search", lambda q, **k: (_ for _ in ()).throw(web.SearchError("x")))
    assert W.web_real("q") == ""
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "gideon.connectors.web", None)  # module missing
        assert W.web_real("q") == ""
    monkeypatch.setattr(web, "web_search", lambda q, **k: {"results": [{"title": "T", "url": "u", "content": "c"}]})
    assert "T (u)" in W.web_real("q")



def test_org_names_keep_english_original(tmp_path):
    # Red if: the model's literal translation of Example City Oval is not mapped back in the push title / summary; or the prompt lacks the keep-original-names rule
    e = Env({1: msg("<1@x>")}, verdict={"title": "示例市椭圆冬季滑冰课开放报名", "summary": "示例市椭圆的学习滑冰开始报名",
                                         "key": ["地点:示例市椭圆"]})
    p = tmp_path / "s.json"
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", subj="Example City Oval Learn to Skate")
    e.run(p)
    title, body = e.pushes[0][0], e.pushes[0][1]
    assert "Example City Oval" in title and "示例市椭圆" not in title + body
    assert "Learn to Skate" in body
    assert "保留英文原名" in e.prompts[-1]


def _fam_env(verdict, frm="office@exampleschool.example"):
    from gideon import school_family_day as F
    p_calls = []

    def fam(raw, mt, td):
        p_calls.append(raw)
        return [F.Result(d, "succeeded") for d in F.detect(raw, td, model_text=mt)]
    e = Env({1: msg("<1@x>")}, verdict=verdict)
    return e, fam, p_calls, frm


def _run_fam(e, fam, p):
    return W.run(connect=lambda: e.conn, classify=e.classify, web=e.web, push=e.push, alert_push=e.alert_push,
                 cal_write=e.cal_write, state_path=p, today=TODAY, conf=CONF, family_cal=fam)


def test_school_mail_family_day_written_and_model_timed_duplicate_dropped(tmp_path):
    # Red if: family days in school mail are not passed to family_cal / the push lacks the calendar line; the model's timed event on the same day
    # is created again via cal_write; other suggested dates are swallowed
    v = {"child_related": True, "calendar": {"action": "create", "confidence": "high", "title": "Family Morning",
                                             "date": "2026-11-25", "start": "08:10"}}
    e, fam, calls, frm = _fam_env(v)
    p = tmp_path / "s.json"
    _run_fam(e, fam, p)
    e.conn.mails[2] = msg("<2@x>", frm=frm, subj="EC News", text="Upcoming Key Dates\nFamily Morning - Wed, November 25th\nHero Day - Nov 13")
    assert _run_fam(e, fam, p) == 0
    assert "Family Morning - Wed, November 25th" in calls[0] and e.cals == []
    assert e.pushes[-1][3] == ["group"] and "已加日历:2026-11-25 Mia 学校家庭日(EXS)(全天)" in e.pushes[-1][1]


def test_non_school_mail_family_day_not_written(tmp_path):
    # Red if: non-child / extracurricular mail (a dance school's Family Day) is also written as a school family day
    e, fam, calls, _ = _fam_env({"child_related": False})
    p = tmp_path / "s.json"
    _run_fam(e, fam, p)
    e.conn.mails[2] = msg("<2@x>", subj="Family Day sale", text="Family Day: Nov 25")
    e.conn.mails[3] = msg("<3@x>", frm="info@exampledance.example", subj="EDC", text="Family Day: Nov 25")
    _run_fam(e, fam, p)
    assert calls == [] and all("已加日历" not in b for _, b, *_ in e.pushes)


def test_failed_family_write_keeps_model_calendar_and_suggestion(tmp_path):
    # Red if: a family day that was not written (failed / dry-run) still suppresses the model's same-day event and suggestion → nothing in the calendar
    from gideon import school_family_day as F
    v = {"child_related": True, "calendar": {"action": "create", "confidence": "high", "title": "Family Morning",
                                             "date": "2026-11-25", "start": "08:10"}}
    e = Env({1: msg("<1@x>")}, verdict=v)

    def fam(raw, mt, td):
        return [F.Result(d, "failed", "iCloud 拒绝") for d in F.detect(raw, td)]
    p = tmp_path / "s.json"
    _run_fam(e, fam, p)
    e.conn.mails[2] = msg("<2@x>", frm="office@exampleschool.example", subj="EC News", text="Family Morning - Wed, November 25th")
    _run_fam(e, fam, p)
    assert len(e.cals) == 1 and e.cals[0][0]["date"] == "2026-11-25" and "没写成" in e.pushes[-1][1]


def test_push_carries_structured_original_mail(tmp_path):
    # Red if: the push lacks the source mail's sender address / Message-ID / subject (left only in body text, lost when the model rewrites)
    # → when Alex says "reply for me" in the thread, Elsa cannot find the mail and asks him for the address
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", subj="Makeup lesson")
    e.run(p)
    assert e.mails == [{"from_addr": e.mails[0]["from_addr"], "from_name": "Shop", "message_id": "<2@x>", "subject": "Makeup lesson"}]
    assert "@" in e.mails[0]["from_addr"]


def test_push_all_forwards_mail_to_every_route():
    # Red if: a group route (courses / EXS) or the DM omits mail → that card's notify_ctx has no source mail
    calls = []

    def push(title, body, cat, rid, **kw):
        calls.append((cat, kw.get("mail")))
        return "succeeded"
    m = {"from_addr": "t@x.com", "message_id": "<a@b>"}
    W.push_all("t", "b", "gmail-z", actors=("course", "alex", "group"), push=push, mail=m)
    assert calls == [("gmail.course", m), ("gmail", m), ("gmail.child", m)]


# ---------------------------------------------------------------- self-sent mail / already in calendar / sender from one header

def self_msg(mid, frm="alex@example.com", name="Gideon self-test"):
    return (f"From: {name} <{frm}>\r\nTo: alex@example.com\r\nSubject: Re: Makeup lesson for Saturday, December 5th\r\n"
            f"Date: Wed, 11 Nov 2026 09:00:00 -0800\r\nMessage-ID: {mid}\r\nIn-Reply-To: <mel@x>\r\n"
            "Content-Type: text/plain; charset=utf-8\r\n\r\n[Gideon self-test bl-17ab109c] Confirmed, Dec 6 2:15pm.").encode()


def test_self_sent_mail_never_pushed_nor_classified(tmp_path):
    # Red if: mail From our own address (self-test / Alex's reply) still goes to the model and is pushed as a course card; or is not marked seen and blocks last_uid
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "course", "title": "Mia 补课确认 2026 年 12 月 6 日"})
    e.run(p)
    e.conn.mails[2] = self_msg("<self@gmail.com>")
    e.conn.mails[3] = self_msg("<self2@x>", frm="ALEX@Example.com", name="Alex")      # different case is still us
    assert e.run(p) == 0
    assert e.pushes == [] and e.prompts == []
    st = W.load_state(p)
    assert {"<self@gmail.com>", "<self2@x>"} <= set(st["seen"]) and st["last_uid"] == 3
    assert "alex@example.com" not in st["known"]                    # not evidence of a known correspondent


def test_self_addresses_from_account_registry(monkeypatch):
    # Red if (own addresses now come from config/actors.toml [[account]]): mail from Alex's other registered address
    # (an alternate mailbox, display name Sam Lee) is still pushed; someone else's address counts as ours; an unreadable registry rejects even this mailbox
    monkeypatch.setattr(W, "_MAILBOX", [])
    assert W.is_self_mail({"from_addr": "alex.alt@example.com"}, CONF) and W.is_self_mail({"from_addr": "alex@example.com"}, CONF)
    assert not W.is_self_mail({"from_addr": "teacher.jamie@example.org"}, CONF)
    from gideon import config as C

    def boom(*a, **k):
        raise C.ConfigError("坏了")
    monkeypatch.setattr(W, "_MAILBOX", [])
    monkeypatch.setattr(C, "load_people", boom)
    assert W.is_self_mail({"from_addr": "alex@example.com"}, CONF) and not W.is_self_mail({"from_addr": "alex.alt@example.com"}, CONF)
    assert W.mailbox().owner is None


def raw_to(mid, to, text, frm="dse_na2@docusign.net", name="Example Residential via Docusign", subj="Agreement Signature is needed"):
    return (f"From: {name} <{frm}>\r\nTo: {to}\r\nSubject: {subj}\r\nDate: Tue, 1 Dec 2026 03:44:40 +0000\r\n"
            f"Message-ID: {mid}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{text}").encode()


DOCUSIGN = {"kind": "action", "title": "Example Residential待签协议", "summary": "Example Residential 发来一份协议,需要 Sam Lee 签字。",
            "key": ["签署人 Sam Lee"], "todo": ["请 Sam Lee 打开邮件里的链接,看完协议后在线签字"]}


def test_mail_addressed_to_sam_lee_at_alex_mailbox_is_for_alex(tmp_path, monkeypatch):
    # Case: an e-signature request "To: Sam Lee <alex@example.com>", "Hello Sam Lee," that Alex signed himself; the old push said
    # "Sam Lee needs to sign". Red if: the push still asks Sam Lee to sign /
    # the prompt does not say the mailbox is Alex's and Sam Lee is him / only one of the To header or salutation is recognized
    monkeypatch.setattr(W, "_MAILBOX", [])
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict=DOCUSIGN)
    e.run(p)
    e.conn.mails[2] = raw_to("<ds@x>", "Sam Lee <alex@example.com>", "Hello Sam Lee,\r\nExample Residential has sent you a new "
                             "Docusign document to view and sign.")
    e.conn.mails[3] = raw_to("<ds2@x>", "alex@example.com", "Hello Sam Lee,\r\nPlease review and sign.")     # salutation only
    e.conn.mails[4] = raw_to("<ds3@x>", "Sam Lee <alex@example.com>", "Please review and sign.")               # To header only
    assert e.run(p) == 0 and len(e.pushes) == 3
    for title, body, *_ in e.pushes:
        assert "Sam" not in title + body, body
        assert "需要 Alex 签字" in body and "请 Alex 打开邮件里的链接" in body and "签署人 Alex" in body
    assert all("收件邮箱 alex@example.com 是 Alex 的" in x and "「Sam Lee」" in x for x in e.prompts[-3:])


def test_owner_fix_leaves_calendar_fields(monkeypatch):
    # Red if: calendar title / notes are renamed too — the calendar idempotency key uses the title, so a retry of an already-written mail writes a second event
    monkeypatch.setattr(W, "_MAILBOX", [])
    s = {"title": "Sam Lee 面谈", "summary": "Sam Lee 要去面谈", "key": [], "todo": ["Sam 带材料"],
         "calendar": {"action": "create", "title": "Sam Lee 面谈", "notes": "Sam 带材料", "date": "2026-12-09", "start": "10:00"}}
    h = {"from_name": "Office", "from_addr": "o@x.example", "to": ["alex@example.com"], "to_named": []}
    out = W.owner_fix(s, h, {"text": "Hi Sam,\nsee you"})
    assert out["summary"] == "Alex 要去面谈" and out["todo"] == ["Alex 带材料"]
    assert out["calendar"] == s["calendar"]
    h_cc = {**h, "to": ["someone@x.example"]}                       # only in Cc: no rename
    assert W.owner_fix(s, h_cc, {"text": "Hi Sam,\nsee you"}) == s


def test_greeting_read_from_body_not_subject(monkeypatch):
    # Red if: subject and body are joined to find the salutation — an "On … wrote:" in the subject cuts the body, a long subject pushes it out of the 500-char window
    monkeypatch.setattr(W, "_MAILBOX", [])
    box = W.mailbox()
    for subj in ("Re: On Monday the coach wrote: practice moved", "x" * 600):
        h = {"subject": subj, "from_name": "Example Residential", "from_addr": "s@x.example", "to_named": []}
        assert W.addressed(box, h, {"text": "Hello Sam Lee,\nplease sign"}) == ("Sam Lee", "Sam"), subj[:20]


def test_sam_mentioned_but_not_addressed_is_left_alone(tmp_path, monkeypatch):
    # Red if: a body that merely mentions Sam Lee (not addressing the recipient) is rewritten to Alex — Sam's real business would be attributed to Alex
    monkeypatch.setattr(W, "_MAILBOX", [])
    p = tmp_path / "s.json"
    v = {"title": "牙医预约提醒", "summary": "Sam Lee 12 月 9 日 10:00 看牙。", "todo": ["提醒 Sam 准时到"]}
    e = Env({1: msg("<1@x>")}, verdict=v)
    e.run(p)
    e.conn.mails[2] = raw_to("<dent@x>", "alex@example.com", "Reminder: appointment for patient Sam Lee on Dec 9 at 10:00.",
                             frm="clinic@dental.example", name="Smile Dental", subj="Appointment reminder")
    assert e.run(p) == 0 and len(e.pushes) == 1
    body = e.pushes[0][1]
    assert "Sam Lee 2026 年 12 月 9 日 10:00 看牙" in body and "提醒 Sam 准时到" in body and "Alex" not in body
    assert "Sam" not in [ln for ln in e.prompts[-1].splitlines() if ln.startswith("收件邮箱")][0]   # the owner line ⛔ must not say Sam Lee is Alex


MEL = "teacher.jamie@example.org"
CONVO = {"contact": [{"emails": [MEL], "keywords": ["钢琴", "piano"]}]}
SUGGEST = {"child_related": True, "child_group": "course", "title": "Mia 补课确认", "org": "Jamie Lee",
           "todo": ["确认要不要把这条写进家庭出行日历", "带 Mia 去上课"],
           "calendar": {"action": "suggest", "confidence": "low", "title": "Mia 补课", "date": "2026-12-06", "start": "14:15", "end": ""}}
CAL_1206 = [{"uid": "gideon-schoolday-20261206", "summary": "上学", "start": "2026-12-06T08:30:00-08:00", "end": "2026-12-06T15:00:00-08:00"},
            {"uid": "gideon-mel-1206-makeup-cal-20261111", "summary": "钢琴补课", "start": "2026-12-06T14:15:00-08:00",
             "end": "2026-12-06T14:45:00-08:00"}]


def _mel_run(tmp_path, lookup, convo=CONVO):
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict=SUGGEST)
    e.run(p)
    e.conn.mails[2] = msg("<mel@x>", frm=MEL, subj="Makeup lesson for Saturday, December 5th", text="Dec 6 at 2:15pm works.")
    asked = []

    def look(day):
        asked.append(day)
        return lookup
    e.run(p, cal_lookup=look, convo=convo)
    return e, asked


def test_replay_1111_calendar_already_has_it_no_question(tmp_path):
    # Replay: the piano makeup lesson is already in the family calendar (written by convo-cal)
    # Red if: no calendar lookup and still "suggest adding (needs confirmation)" / the to-dos still ask about the calendar / a school-day block counts as existing
    e, asked = _mel_run(tmp_path, CAL_1206)
    assert asked == [date(2026, 12, 6)] and len(e.pushes) == 1
    body = e.pushes[0][1]
    assert "已有「钢琴补课」" in body and "14:15-14:45" in body
    assert "建议加入" not in body and "需你确认" not in body and "写进家庭出行日历" not in body
    assert "带 Mia 去上课" in body


def test_calendar_empty_still_suggests_and_says_convo_cal_follows(tmp_path):
    # Red if: "already there" is claimed when the calendar is empty (or only has school days) → a missing event goes unasked
    e, _ = _mel_run(tmp_path, CAL_1206[:1])
    body = e.pushes[0][1]
    assert "建议加入家庭出行日历" in body and "对话日历" in body and "已有" not in body


def test_calendar_unreadable_falls_back_to_asking(tmp_path):
    # Red if: a calendar read failure (None) counts as "already there", or crashes the run
    e, _ = _mel_run(tmp_path, None, convo={})
    body = e.pushes[0][1]
    assert "建议加入家庭出行日历" in body and "对话日历" not in body


def test_cal_already_matching_rules():
    # Red if: same day but different time / unrelated title / no start time (there may be a regular class) counts as existing → the question is swallowed
    s = {"title": "补课", "calendar": {"title": "Mia 钢琴补课", "date": "2026-12-06", "start": "14:15"}}
    other = [{"summary": "牙医", "start": "2026-12-06T14:15:00-08:00"}]
    late = [{"summary": "钢琴补课", "start": "2026-12-06T16:00:00-08:00"}]
    assert W.cal_already(s, other) is None and W.cal_already(s, late) is None
    assert W.cal_already(s, CAL_1206)["uid"].startswith("gideon-mel")
    no_start = {"title": "Lesson", "calendar": {"title": "Makeup lesson", "date": "2026-12-06"}}
    assert W.cal_already(no_start, [{"summary": "钢琴课", "start": "2026-12-06T10:00:00-08:00"}], ["钢琴"]) is None
    assert W.cal_already(no_start, [{"summary": "钢琴课", "start": "2026-12-06"}], ["钢琴"]) is None      # an all-day event of the same kind does not count either
    assert W.cal_already({"calendar": {"title": "Piano makeup", "date": "2026-12-06", "start": "14:15"}}, CAL_1206, ["钢琴", "piano"]) is not None
    # Red if: a suggested title unrelated to this teacher's keywords (another activity) counts as existing just because of the same time + a piano lesson
    assert W.cal_already({"calendar": {"title": "Gala rehearsal", "date": "2026-12-06", "start": "14:15"}}, CAL_1206, ["钢琴", "piano"]) is None
    assert W.cal_already({"calendar": {"date": "下周"}}, CAL_1206) is None
    sd = [{"uid": "gideon-schoolday-20261206", "summary": "学校上学日", "start": "2026-12-06T08:30:00-08:00"}]
    op = {"calendar": {"title": "学校开放日", "date": "2026-12-06", "start": "08:30"}}
    assert W.cal_already(op, sd) is None and W.cal_already(op, [{**sd[0], "uid": "x"}]) is not None   # school-day blocks do not count as existing


def test_drop_cal_todo_only_this_arrangement():
    # Red if: one event is already in the calendar and calendar to-dos about other dates are deleted too (a mail may cover several things)
    s = {"todo": ["把 12 月 6 日补课写进日历", "确认要不要写进家庭出行日历", "12/3 演出要不要加日历", "带 Mia 去上课"]}
    assert W.drop_cal_todo(s, "2026-12-06")["todo"] == ["12/3 演出要不要加日历", "带 Mia 去上课"]
    # Red if: to-dos to delete / change events, or for the same month-day in another year, are deleted too
    s2 = {"todo": ["把取消的那节从日历删掉", "改日历里 Gala 的时间", "2027 年 12 月 6 日的课也写进日历", "2026-12-06 写进日历"]}
    assert W.drop_cal_todo(s2, "2026-12-06")["todo"] == s2["todo"][:3]


def test_sender_name_and_address_from_same_from_header():
    # Red if: the "from" line pairs the model's org (Jamie) with the From address (our own) → "Jamie <alex@example.com>"
    h = {"from_name": "Gideon self-test", "from_addr": "alex@example.com", "subject": "x"}
    _, body = W.render(h, {"org": "Jamie", "summary": "s"}, "")
    first = body.splitlines()[0]
    assert first.startswith("来自:Gideon self-test <alex@example.com>") and "机构:Jamie" in first
    assert "Jamie <" not in body and "Jamie(" not in first.split("<")[0]
    _, body = W.render({"from_name": "", "from_addr": "a@b.com", "subject": "x"}, {"org": "", "summary": "s"}, "")
    assert body.splitlines()[0] == "来自:<a@b.com>"


class GoneConn(FakeConn):
    """Simulates Gmail mail archived / deleted after UID SEARCH: FETCH of a UID no longer in INBOX returns OK [None].
    gone_hdr: neither headers nor body available; gone_body: headers fetched, archived before the body; all_mail:
    {gm_msgid: original} in All Mail."""
    def __init__(self, mails, gone_hdr=(), gone_body=(), all_mail=None, gm=None):
        super().__init__(mails)
        self.gone_hdr, self.gone_body, self.all_mail, self.gm = set(gone_hdr), set(gone_body), all_mail or {}, gm or {}
        self.box = "INBOX"

    def select(self, box, readonly=False):
        self.box = box.strip('"')
        return super().select(box, readonly)

    def uid(self, cmd, *a):
        if self.box == IM.ALL_MAIL:
            self.log.append((cmd, *a, "@all"))
            if cmd == "SEARCH":
                assert a[1] == "X-GM-MSGID"
                return "OK", [b"900" if a[2] in self.all_mail else b""]
            assert cmd == "FETCH" and int(a[0]) == 900
            return "OK", [(b"900 (BODY[] {1}", next(iter(self.all_mail.values()))), b")"]
        if cmd == "FETCH":
            u = int(a[0])
            if u in self.gone_hdr or (u in self.gone_body and "HEADER" not in a[1]):
                self.log.append((cmd, *a))
                return "OK", [None]
            if "HEADER" in a[1] and u in self.gm:
                self.log.append((cmd, *a))
                return "OK", [(f"{u} (X-GM-MSGID {self.gm[u]} UID {u} BODY[HEADER.FIELDS] {{1}}".encode(),
                               self.mails[u].split(b"\r\n\r\n")[0] + b"\r\n\r\n"), b")"]
        return super().uid(cmd, *a)


def test_fetch_none_is_gone_not_empty_mail(tmp_path):
    # Red if: FETCH returning [None] (mail left the inbox) is classified and pushed as an empty mail; or last_uid is not advanced after gone (retried forever)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn = GoneConn({1: msg("<1@x>"), 2: msg("<2@x>"), 3: msg("<3@x>", subj="Real one")}, gone_hdr={2})
    assert e.run(p) == 0
    assert len(e.pushes) == 1 and len(e.prompts) == 1 and "Real one" in e.prompts[0]      # only UID 3 reached the model and was pushed
    assert W.load_state(p)["last_uid"] == 3
    assert not [x for x in e.conn.log if x[0] in ("STORE", "COPY", "EXPUNGE")]


def test_body_gone_reads_original_from_all_mail(tmp_path):
    # Red if: mail archived after the header read is classified with an empty body / dropped; it must be read from All Mail by X-GM-MSGID, then INBOX reselected
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    orig = msg("<2@x>", subj="Winter registration", text="Registration opens Dec 1 at the community centre")
    e.conn = GoneConn({1: msg("<1@x>"), 2: orig}, gone_body={2}, all_mail={"1849": orig}, gm={2: "1849"})
    assert e.run(p) == 0
    assert len(e.pushes) == 1 and "Registration opens Dec 1" in e.prompts[0]
    assert ("SEARCH", None, "X-GM-MSGID", "1849", "@all") in e.conn.log
    assert e.conn.box == "INBOX"
    assert all(x[2] is True for x in e.conn.log if x[0] == "select")


def test_body_gone_everywhere_not_pushed_but_seen(tmp_path):
    # Red if: mail missing from both INBOX and All Mail (deleted) is still pushed; or not recorded in seen / last_uid not advanced
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn = GoneConn({1: msg("<1@x>"), 2: msg("<2@x>")}, gone_body={2}, all_mail={}, gm={2: "77"})
    assert e.run(p) == 0
    assert e.pushes == [] and e.prompts == []
    st = W.load_state(p)
    assert st["last_uid"] == 2 and "<2@x>" in st["seen"]


def test_blank_headers_never_pushed_but_real_mail_without_subject_is(tmp_path):
    # Red if: fully blank headers (no From / Subject / Date / Message-ID / Received) reach the model / push;
    # or a really delivered mail (has Received) with no subject / body is dropped as an "empty mail"
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn.mails[2] = b"X-Other: 1\r\n\r\n"
    e.conn.mails[3] = b"Received: from mx.example by mx.google.com; Sun, 1 Nov 2026 10:00:00 -0700\r\n\r\n"
    assert e.run(p) == 0
    assert len(e.prompts) == 1 and len(e.pushes) == 1
    assert W.load_state(p)["last_uid"] == 3


def test_fetch_headers_reads_gm_msgid_and_flags_gone():
    # Red if: fetch_headers does not mark gone on FETCH [None] (callers cannot tell "gone" from "empty"), or X-GM-MSGID is not parsed
    c = GoneConn({5: msg("<5@x>")}, gone_hdr={6}, gm={5: "123456"})
    h = IM.fetch_headers(c, 5)
    assert (h["gone"], h["gm_msgid"], h["message_id"]) == (False, "123456", "<5@x>") and not IM.headers_blank(h)
    g = IM.fetch_headers(c, 6)
    assert g["gone"] is True and IM.headers_blank(g)
    assert IM.fetch_body(c, 6)["gone"] is True


def test_fetch_body_any_switches_back_to_inbox():
    # Red if: INBOX is not reselected after reading All Mail → later INBOX UIDs fetch other mail from All Mail
    orig = msg("<2@x>", text="original body")
    c = GoneConn({2: orig}, gone_body={2}, all_mail={"9": orig}, gm={2: "9"})
    b = IM.fetch_body_any(c, 2, IM.fetch_headers(c, 2))
    assert b["text"] == "original body" and b["from_all_mail"] is True and b["gone"] is False
    assert c.box == "INBOX"
    c2 = GoneConn({2: orig}, gone_body={2}, all_mail={}, gm={2: "9"})
    assert IM.fetch_body_any(c2, 2, IM.fetch_headers(c2, 2))["gone"] is True and c2.box == "INBOX"


class AllMailConn(GoneConn):
    """Configurable All Mail side: search_typ not OK = search failure; by_mid = Message-ID substring search results {uid: original}."""
    def __init__(self, mails, search_typ="OK", by_mid=None, **kw):
        super().__init__(mails, **kw)
        self.search_typ, self.by_mid = search_typ, by_mid or {}

    def uid(self, cmd, *a):
        if self.box != IM.ALL_MAIL:
            return super().uid(cmd, *a)
        self.log.append((cmd, *a, "@all"))
        if cmd == "SEARCH":
            return self.search_typ, [" ".join(map(str, sorted(self.by_mid))).encode()]
        raw = self.by_mid[int(a[0])]
        if "HEADER" in a[1]:
            raw = raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
        return "OK", [(b"x", raw), b")"]


def test_all_mail_search_failure_retries_not_gone(tmp_path):
    # Red if: a non-OK All Mail search counts as "not found" → marked seen, UID advanced, a transient failure loses mail forever
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn = AllMailConn({1: msg("<1@x>"), 2: msg("<2@x>")}, search_typ="NO", gone_body={2}, gm={2: "5"})
    assert e.run(p) == 1
    st = W.load_state(p)
    assert e.pushes == [] and st["last_uid"] == 1 and "<2@x>" not in st["seen"] and e.conn.box == "INBOX"


def test_all_mail_message_id_fallback_checks_exact_id():
    # Red if: without X-GM-MSGID, the last Message-ID substring search hit is taken as-is and another mail's body is read
    orig = msg("<abc@x>", text="the real one")
    other = msg("<abc@x.evil>", text="someone else")
    c = AllMailConn({2: orig}, by_mid={40: orig, 41: other}, gone_body={2})
    h = {**IM.fetch_headers(c, 2), "gm_msgid": ""}
    b = IM.fetch_body_any(c, 2, h)
    assert b["text"] == "the real one" and b["from_all_mail"] is True
    c2 = AllMailConn({2: orig}, by_mid={41: other}, gone_body={2})
    assert IM.fetch_body_any(c2, 2, {**IM.fetch_headers(c2, 2), "gm_msgid": ""})["gone"] is True


def test_gm_msgid_after_literal_is_parsed():
    # Red if: X-GM-MSGID after the header literal (trailing segment) is not parsed, so archived mail cannot be read back
    class C:
        def uid(self, cmd, *a):
            return "OK", [(b"5 (UID 5 BODY[HEADER.FIELDS (FROM)] {20}", b"From: a@b.com\r\n\r\n"), b" X-GM-MSGID 987654)"]
    assert IM.fetch_headers(C(), 5)["gm_msgid"] == "987654"


def test_all_mail_select_failure_raises_not_gone():
    # Red if: a failed select of All Mail counts as "not found" (gone) → the caller marks seen and a transient failure loses mail forever
    class C(AllMailConn):
        def select(self, box, readonly=False):
            super().select(box, readonly)
            return ("NO" if box.strip('"') == IM.ALL_MAIL else "OK"), [b""]
    c = C({2: msg("<2@x>")}, gone_body={2}, gm={2: "5"})
    with pytest.raises(IM.MailError):
        IM.fetch_body_any(c, 2, IM.fetch_headers(c, 2))
    assert c.box == "INBOX"


def test_retry_after_archive_reads_saved_headers_from_all_mail(tmp_path):
    # Red if: mail left for next run (backfill failed / model unavailable) gets archived meanwhile → INBOX SEARCH misses it, header FETCH [None],
    # and it is lost as gone; the headers must be stored (state.refetch) and the next run reads it from All Mail, then clears it
    p = tmp_path / "s.json"
    orig = msg("<2@x>", subj="Field trip form", text="Please sign the field trip form by Friday")
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn = AllMailConn({1: msg("<1@x>"), 2: orig}, search_typ="NO", gone_body={2}, gm={2: "88"})
    assert e.run(p) == 1 and W.load_state(p)["refetch"].get("2", {}).get("message_id") == "<2@x>"
    e.conn = GoneConn({1: msg("<1@x>")}, gone_hdr={2}, all_mail={"88": orig})     # next run: UID 2 is no longer in the inbox
    assert e.run(p) == 0
    st = W.load_state(p)
    assert len(e.pushes) == 1 and "sign the field trip form" in e.prompts[-1]
    assert st["refetch"] == {} and "<2@x>" in st["seen"] and st["last_uid"] == 2
    # same for a model-unavailable run: headers stored, readable from All Mail even if archived
    p2 = tmp_path / "s2.json"
    e2 = Env({1: msg("<1@x>")}, qwen=False)
    e2.run(p2)
    e2.conn = GoneConn({1: msg("<1@x>"), 2: orig}, gm={2: "88"})
    assert e2.run(p2) == 1 and e2.pushes == []
    e2.qwen, e2.conn = True, GoneConn({1: msg("<1@x>")}, gone_hdr={2}, all_mail={"88": orig})
    assert e2.run(p2) == 0 and len(e2.pushes) == 1


def test_long_newsletter_tail_reaches_model_and_date_check():
    # Red if: the body is cut at 6000 chars again (a ~10k-char school newsletter has a report-card date after that),
    # or watch and the reader use different limits — late dates never reach the prompt and are flagged "not in the source"
    tail = "Term One Progress Reports will be published on December 8, 2026."
    raw = msg("<ec@exs>", frm="news@exampleschool.example", subj="EC NEWS", text="Week news. " * 800 + tail)
    body = IM.parse_body(raw)
    assert len(body["text"]) > 8000 and tail in body["text"] and W.BODY_CHARS == IM.BODY_CHARS >= 12_000
    h = IM.parse_headers(raw)
    hints = {"child_sender": True, "child_kw": False, "known_org": False, "sent_before": False}
    assert tail in W.build_prompt(h, body, hints, TODAY, 0)
    s = {"kind": "info", "title": "EC NEWS", "summary": "成绩单 2026 年 12 月 8 日发布", "key": [], "todo": [], "deadline": ""}
    out = W.date_gate(s, h, body, TODAY, "p", [], classify=lambda p, i: None)
    assert out["_date_problems"] == []


def test_classify_real_pins_medium_thinking(monkeypatch):
    # Red if: gmail-watch uses the background default high thinking (12 mails per run, 42–200 s each with no better judgment)
    from gideon.agents import runner as R
    seen = []
    monkeypatch.setattr(R, "run_agent", lambda t, *a, **k: seen.append(t) or R.AgentResult(ok=False))
    W.classify_real("p")
    assert seen[0].think == "medium" and seen[0].priority == "background"


def test_makeup_lesson_mistranslation_fixed_by_code():
    # Red if: the proper-noun table lacks the bad translation of "makeup lesson" (a local model rendered it as a cosmetics class in a parent push)
    out = W.fix_names("Mia 美妆课改期确认;Jamie 化妆课时间")
    assert "美妆课" not in out and "化妆课" not in out and out.count("makeup lesson(补课)") == 2


def test_clip_never_leaves_half_a_date_and_marks_truncation():
    # Red if: the body is hard-cut at BODY_CHARS so "Family Day: December 17" becomes "December 1" and is taken as a source date;
    # or a cut is not flagged (the PayPower routine rule would think it saw everything)
    head = "a " * ((IM.BODY_CHARS - 22) // 2)
    text = head + "Family Day: December 17 tail"
    assert text[:IM.BODY_CHARS].endswith("December 1")
    cut, was = IM.clip(text)
    assert was and not cut.endswith("December 1") and cut.endswith("December") and IM.clip("短正文") == ("短正文", False)
    assert IM.clip("9" * (IM.BODY_CHARS + 5))[0] == ""                       # no whitespace at all: drop the trailing digit run
    body = IM.parse_body(msg("<fd@exs>", text=text))
    assert body["truncated"] is True and "December 1\n" not in body["text"] + "\n"


def test_family_day_ignores_model_dates_when_date_check_failed(tmp_path):
    # Red if: a summary that failed the date check (the source has no date here) still feeds the model text to family days —
    # with only "Family Day" and no date in the source, family days would fall back to the model's invented date as an all-day event
    mts = []
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "summary": "家庭日 2026 年 12 月 4 日,不上课"})
    p = tmp_path / "s.json"

    def fam(raw, mt, td):
        mts.append(mt)
        return []
    _run_fam(e, fam, p)
    e.conn.mails[2] = msg("<2@x>", frm="office@exampleschool.example", subj="Family Day", text="Family Day is coming. No school that day.")
    _run_fam(e, fam, p)
    assert mts == [""] and "日期核对没过" in e.pushes[-1][1]


# ---------------------------------------------------------------- action links

EXS_AWS = ("https://track.example.net/L0/https:%2F%2Fwww.signupgenius.com%2Fgo%2FEXAMPLE-0000-campus"
           "/1/010d01a2514cc34b-ef0c320a-52c8-47d7-85c9-b55bc47baac5-000000/LmA4TlCsN76yo496pXpwEUVIhbI=258")
EXS_SIGNUP = "https://www.signupgenius.com/go/EXAMPLE-0000-campus"


def html_msg(mid, plain, html, frm="office@exampleschool.example", subj="REMINDER - Campus Facility Planning Update"):
    """multipart/alternative: the plain text has no URL (as in a real school mail); the URL is only in the HTML <a href>."""
    b = "BOUNDARY42"
    return hdr(mid, frm, subj)[:-2] + (f'MIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary="{b}"\r\n\r\n'
                                       f"--{b}\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n{plain}\r\n"
                                       f"--{b}\r\nContent-Type: text/html; charset=utf-8\r\n\r\n{html}\r\n--{b}--\r\n").encode()


EXS_PLAIN = "Dear EXS Families,\nREMINDER\nJoin us Wednesday, December 9.\nSIGN-UP FOR CAMPUS FACILITY PLANNING UPDATE\nUnsubscribe\n" + "x " * 200
EXS_HTML = (f'<p>Dear EXS Families,</p><a href="mailto:boardclerk@portal.exampleschool.example">Reply</a>'
            f'<p><a href="{EXS_AWS}">SIGN-UP FOR CAMPUS FACILITY PLANNING UPDATE</a></p>'
            '<a href="https://track.example.net/L0/https:%2F%2Fexs.schoolportal.example%2Fannouncements%2Finbox/1/x/y=258">'
            'Unsubscribe</a>')


def test_replay_exs_signup_link_goes_to_group_unwrapped(tmp_path):
    # Red if (requirement: links in a notification must be included): with the plain-text body chosen, HTML hrefs are lost and the push only says "click SIGN-UP in the mail";
    # or the awstrack tracking URL is sent; or unsubscribe / mailto links are included
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "school", "todo": ["点邮件里的 SIGN-UP 链接报名"], "links": []})
    e.run(p)
    e.conn.mails[2] = html_msg("<2@x>", EXS_PLAIN, EXS_HTML)
    assert e.run(p) == 0
    title, body, rid, actors, _ = e.pushes[-1]
    assert actors == ["group"]
    assert f"点 SIGN-UP 链接报名 {EXS_SIGNUP}" in body
    assert "awstrack" not in body and "mailto" not in body and "announcements" not in body
    assert EXS_SIGNUP in e.prompts[-1] and "awstrack" not in e.prompts[-1]      # the model sees the real URL so it can copy it


def test_model_invented_link_dropped_and_action_link_listed(tmp_path):
    # Red if: an invented URL (not in the source) is sent; or with no click in the to-dos and no model links, the signup link is missing
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"todo": [], "links": ["https://x.example/reg"]})
    e.run(p)
    e.conn.mails[2] = html_msg("<2@x>", "hello", '<a href="https://club.example.org/register?season=w">Register now</a>', frm="a@club.example.org")
    e.run(p)
    body = e.pushes[-1][1]
    assert "x.example/reg" not in body
    assert "链接:\n· Register now: https://club.example.org/register?season=w" in body


PAY = "https://pay.example.com/invoice/8f3KzQ2mX9pLr7Tn"


def test_private_link_not_in_group_sent_to_alex_once(tmp_path):
    # Red if: a credential-bearing invoice link reaches the EXS family group (including one repeated in the model summary); or Alex gets no separate DM;
    # a failed DM is resent with the same request_id (the executor only replays the failure); the group is pushed again on resend
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "school", "todo": ["点链接付款"], "links": [],
                                        "summary": f"热午餐账单,付款页 {PAY}"}, push_status={"alex.pl": "failed"})
    e.run(p)
    e.conn.mails[2] = html_msg("<2@x>", "Hot lunch invoice", f'<a href="{PAY}">Pay invoice</a>', subj="Hot lunch invoice")
    assert e.run(p) == 1                                        # DM not delivered: unfinished, retried next run
    grp = [x for x in e.pushes if x[3] == ["group"]]
    assert len(grp) == 1 and PAY not in grp[0][1] and "单独私信 Alex" in grp[0][1]
    assert PAY not in e.prompts[-1]                             # credential URL ⛔ never goes to the model chain (may run in the cloud)
    e.push_status = {}
    assert e.run(p) == 0
    pl = [x for x in e.pushes if x[3] == ["alex.pl"]]
    assert [x[2] for x in pl] == [f"{grp[0][2]}:pl", f"{grp[0][2]}:pl1"]   # resend with a new id after failure
    assert PAY in pl[-1][1]
    assert e.pushes[-2][4][:1] == ["group"]                     # the group was delivered on the resend run; only the DM is retried
    assert "<2@x>" in W.load_state(p)["seen"]


def test_private_dm_gives_up_after_tries():
    # Red if: a DM that keeps failing keeps the mail "unfinished" forever, retried every run
    calls = []

    def push(title, body, rid, images=(), skip=(), actors=("alex",), mail=None):
        calls.append(rid)
        return {a: "failed" for a in actors}
    done: list = []
    for _ in range(W.PRIV_TRIES + 2):
        W.push_private(push, "t", "x", "r", done)
    assert calls == ["r:pl", "r:pl1", "r:pl2"] and W.PRIV_MARK in done


def test_push_all_private_actor_goes_dm_category():
    # Red if: the private-link DM uses the gmail category (feishu_to=group, so configuring a group for Elsa would post it there)
    calls = []

    def push(title, body, cat, rid, **kw):
        calls.append((cat, rid, kw.get("to")))
        return "succeeded"
    W.push_all("t", "b", "r", actors=("alex.pl",), push=push)
    assert calls == [("gmail.private", "r:alex.pl", "alex")]
    cats = {c["id"]: c for c in W.tomllib.loads((W.ROOT / "config" / "notify.toml").read_text())["category"]}
    assert cats["gmail.private"]["feishu_to"] == "dm" and "chat_id" not in cats["gmail.private"]


def test_alex_only_mail_sends_private_link_by_dm_not_summary(tmp_path):
    # Red if: an Alex-only summary carries a credential URL — the summary goes through the plain-language model rewrite (may be cloud), and the gmail category may post to a group;
    # or nothing reaches Alex at all (he does want the invoice link)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"todo": ["点链接付款"], "links": []})
    e.run(p)
    e.conn.mails[2] = html_msg("<2@x>", "Your invoice", f'<a href="{PAY}">Pay invoice</a>', frm="billing@shop.com")
    assert e.run(p) == 0
    main = [x for x in e.pushes if x[3] == ["alex"]]
    dm = [x for x in e.pushes if x[3] == ["alex.pl"]]
    assert len(main) == 1 and PAY not in main[0][1] and "单独私信 Alex" in main[0][1]
    assert len(dm) == 1 and PAY in dm[0][1]


def test_private_dm_rejected_retries_with_new_id():
    # Red if: interrupted after the receipt but before recording delivery, the rerun text changes → same id rejected by the executor and, without a new id, stuck forever
    calls, st = [], iter(["rejected", "succeeded"])

    def push(title, body, rid, images=(), skip=(), actors=("alex",), mail=None):
        calls.append(rid)
        return {a: next(st) for a in actors}
    done: list = []
    W.push_private(push, "t", "x", "r", done)
    W.push_private(push, "t", "x", "r", done)
    W.push_private(push, "t", "x", "r", done)
    assert calls == ["r:pl", "r:pl1"] and W.PRIV_MARK in done


def test_malformed_href_does_not_break_round(tmp_path):
    # Red if: an unclosed [ in an href makes urlsplit raise ValueError, aborting the run without advancing the UID and blocking later mail
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn.mails[2] = html_msg("<2@x>", "hi", '<a href="https://[bad/x">Register</a><a href="https://x.org/reg">Register now</a>', frm="a@club.org")
    assert e.run(p) == 0 and len(e.pushes) == 1


def test_private_url_kept_out_of_model_text(tmp_path):
    # Red if: credential URLs in plain-text mail enter the prompt verbatim; credential hrefs inlined by HTML-to-text enter the body (sent to the model chain, maybe cloud)
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")})
    e.run(p)
    e.conn.mails[2] = msg("<2@x>", frm="billing@shop.com", text=f"Pay here: {PAY} thanks")
    e.run(p)
    assert PAY not in e.prompts[-1] and "(个人链接)" in e.prompts[-1]
    b = IM.parse_body(html_msg("<3@x>", "", f'<p>Bill</p><a href="{PAY}">Pay invoice</a>' + "<p>word</p>" * 50))
    assert PAY not in b["text"] and [ln.url for ln in b["actions"]] == [PAY]


def test_private_dm_text_passes_plain_gate_as_is():
    # Red if: the DM body is not in the three-section form → the push exit sends it through a model rewrite, leaking the credential URL to the cloud or corrupting it
    from gideon import plainout as PO
    held = [W.AL.Link("Pay invoice", PAY, True, True), W.AL.Link("", "https://x.org/a?token=1", False, True)]
    text = W.private_text("EXS 热午餐账单(Hot_lunch.py)", held)
    assert PO.problem(text, family=True) is None
    assert PO.gate(text, title="t", rewrite=lambda p: 1 / 0) == text.strip()
    assert PAY in text
    t2 = W.private_text("x", [W.AL.Link("config.toml 付款", PAY, True, True)])      # anchor text is itself a technical identifier: address only
    assert PO.problem(t2, family=True) is None and PAY in t2


def test_calendar_notes_scrubbed_before_calendar_decision(tmp_path):
    # Red if: the calendar decision runs before private links are scrubbed, so an invoice URL in the model's calendar notes reaches the shared family calendar / the group's calendar suggestion
    p = tmp_path / "s.json"
    e = Env({1: msg("<1@x>")}, verdict={"child_related": True, "child_group": "school", "todo": [], "links": [],
                                        "calendar": {"action": "suggest", "confidence": "low", "title": "热午餐", "date": "2026-11-20",
                                                     "start": "", "notes": f"付款 {PAY}"}})
    e.run(p)
    e.conn.mails[2] = html_msg("<2@x>", "Hot lunch", f'<a href="{PAY}">Pay invoice</a>', subj="Hot lunch")
    e.run(p)
    grp = [x for x in e.pushes if x[3] == ["group"]][0]
    assert "建议加入家庭出行日历" in grp[1] and PAY not in grp[1]
