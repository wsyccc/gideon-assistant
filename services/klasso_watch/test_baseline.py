# -*- coding: utf-8 -*-
"""Dedupe-scheme switch baselines; fixtures reused from test_api."""
from __future__ import annotations

import importlib.util
import re
import sys
from datetime import date as _date, datetime as _datetime, timezone as _timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
_s = importlib.util.spec_from_file_location("klasso_test_api_fixtures", HERE / "test_api.py")
T = importlib.util.module_from_spec(_s)
_s.loader.exec_module(T)
W, Env, conv, gmsg, url, OLD, NEW, CID, api_msgs = T.W, T.Env, T.conv, T.gmsg, T.url, T.OLD, T.NEW, T.CID, T.api_msgs


# ---------------------------------------------------------------- dedupe-scheme switch baselines
# Chinese message texts below are realistic class-feed content (family-facing); kept as test data.

def _scrape_conv(sig, text):
    return {"sig": sig, "id": CID, "full": text, "images": [], "api": None}


def test_switch_to_api_after_scrape_pushed_pushes_zero(tmp_path):
    # Guards: messages already pushed by the old path (page scraping) get pushed again as "resend" items on the first round after
    # switching to the API path (conversation not yet in api_convs, with recent attachments never pushed).
    e = Env(tmp_path)
    e.run([_scrape_conv("A", "Ms. Teacher | 2:00 PM\n\n10月的日历请查收,谢谢各位家长")])
    e.run([_scrape_conv("B", "Ms. Teacher | 2:00 PM\n\n10月的日历请查收,谢谢各位家长\n\nMs. Teacher | 6:00 PM\n\n家长会后通知:附件是11月日历,请看")])
    assert len(e.pushed) == 1                                           # old path pushed the new message
    n = len(e.pushed)
    e.run([conv("C", [OLD, NEW])])                                      # switch to API: the old path has seen both messages
    assert len(e.pushed) == n
    # sent: keys back-filled from the old scheme also go into unpushed (cannot tell pushed from baseline), so gmail does
    # not use them as handled evidence for Klasso mail.
    import json
    st = json.loads((tmp_path / "seen.json").read_text())
    sents = [k for k in st["msg_seen"] if k.startswith("sent:")]
    assert sents and set(sents) <= set(st["unpushed"])


def test_sent_key_fallback_blocks_same_sender_time_even_with_new_id(tmp_path):
    # Guards: same conversation, same teacher, same send time but a different message id (resend / other scheme) pushed again.
    e = Env(tmp_path)
    e.run([conv("A", None)])
    e.run([conv("B", [OLD])])
    e.run([conv("C", [OLD, NEW])])
    n = len(e.pushed)
    dup = gmsg("msg.OTHER-ID", "完全不同的措辞:11月日历见附件", "2026-10-31T01:00:00.100", img=url("nov-calendar.jpg", "z"))
    e.run([conv("D", [OLD, NEW, dup])])
    assert len(e.pushed) == n


def test_watch_log_lines_have_timestamp(capsys):
    W.tprint("hello")
    assert re.match(r"^\d\d-\d\d \d\d:\d\d:\d\d hello$", capsys.readouterr().out.strip())


def test_new_message_same_clock_as_old_scrape_ident_still_pushes():
    # Guards: the scraping path recorded "sender|clock time" (no date), so a new message days later at the same clock time is
    # swallowed as old-scheme.
    ident_set = {f"{CID}:id:Ms. Teacher|3:20PM"}
    new = {"id": "msg.PEY3", "sender": "Ms. Teacher", "sender_id": "p", "created": "2026-11-02T22:20:00", "when": "Nov 2, 2026 3:20 PM", "text": "全新的消息"}
    assert W.old_path_seen(CID, new, ident_set) is False
    older = dict(new, created="2026-10-26T22:20:00", when="Oct 26, 2026 3:20 PM")
    assert W.old_path_seen(CID, older, ident_set) is True


def test_watch_log_uses_local_zone(capsys, monkeypatch):
    # tprint uses zoneinfo America/Vancouver (no hard-coded -7/-8, so it follows tzdata rule changes).
    import datetime as dt
    from zoneinfo import ZoneInfo
    assert W.TZ.key == "America/Vancouver"
    fixed = dt.datetime(2026, 11, 2, 22, 30, tzinfo=dt.timezone.utc)
    class FakeDT(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed.astimezone(tz)
    monkeypatch.setattr(dt, "datetime", FakeDT)
    W.tprint("x")
    assert capsys.readouterr().out.startswith(fixed.astimezone(ZoneInfo("America/Vancouver")).strftime("%m-%d %H:%M"))


# ---------------------------------------------------------------- pushed by the scraping fallback -> no re-push when the API recovers
# API content is markdown while the page shows rendered text, so blocks often differ and block hashes would not match,
# causing a re-push. Scraped pushes record "conversation + sender + local date + clock time" and the API path honours it;
# only identities with a resolvable date count (a dateless sender|time would collide with older messages at the same time).


def _utc(y, mo, d, h, mi, sec=0):
    """Local time -> API createDate (UTC ISO); computed via tzdata (never hard-code the offset)."""
    return _datetime(y, mo, d, h, mi, sec, tzinfo=W.TZ).astimezone(_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.100")


SAT_2PM = _utc(2026, 11, 21, 14, 0)                            # local 11-21 (Saturday) 2:00 PM
WEB_BODY = "Hello families,\nPlease bring a blanket on Wednesday.\n\nMs. Lane\n\nReply privately"
API_BODY = "Hello families,\n\nPlease bring a blanket on **Wednesday**.\n\nMs. Lane"      # same message: API markdown, different blocks


def _jitter_env(tmp_path):
    e = Env(tmp_path)
    e.run([conv("A", [OLD])])                                   # first round: API read this conversation (counts as known_conv afterwards)
    return e


@pytest.mark.parametrize("header, web_now", [
    ("Ms. Teacher |2:00 PM", _datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc)),                    # same day: no date part
    ("Ms. Teacher |Yesterday at 2:00 PM", _datetime(2026, 11, 22, 20, 0, tzinfo=_timezone.utc)),
    ("Ms. Teacher |Sat at 2:00 PM", _datetime(2026, 11, 23, 20, 0, tzinfo=_timezone.utc)),             # viewed Monday: last Saturday
    ("Ms. Teacher |11/21/2026 at 2:00 PM", _datetime(2026, 11, 25, 20, 0, tzinfo=_timezone.utc)),
    ("Ms. Teacher |Nov 21, 2026 2:00 PM", _datetime(2026, 11, 25, 20, 0, tzinfo=_timezone.utc)),
])
def test_web_fallback_pushed_then_api_recovers_not_repushed(tmp_path, header, web_now):
    # Guards: old_path_seen ignoring dated identities / scraping path not recording them on push / date part misparsed ->
    # the same message pushed again once the API recovers.
    e = _jitter_env(tmp_path)
    e.run([_scrape_conv("B", f"{header}\n\n{WEB_BODY}")], now=web_now)       # API flakes for one round, scraping fallback pushes
    assert len(e.pushed) == 1 and "blanket" in e.summ[-1][0][0]["text"]
    e.run([conv("C", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM)])], now=web_now)
    assert len(e.pushed) == 1
    import json
    st = json.loads((tmp_path / "seen.json").read_text())
    assert "api:msg.WEB1" in st["msg_seen"] and any(k.startswith("sent:") for k in st["unpushed"])   # recorded only; gmail does not treat it as pushed evidence


def test_api_new_message_same_clock_next_day_still_pushes(tmp_path):
    # Guards: the dated identity loses its date (falls back to sender|time) -> a new message the next day at the same time is
    # swallowed by the old scraped one.
    e = _jitter_env(tmp_path)
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    nxt = gmsg("msg.SUN", "Sunday note: library books due Monday morning", _utc(2026, 11, 22, 14, 0))   # 11-22 2:00 PM
    e.run([conv("C", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM), nxt])], now=_datetime(2026, 11, 22, 23, 0, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and "library" in e.summ[-1][0][0]["text"] and "blanket" not in e.summ[-1][0][0]["text"]


def test_api_second_message_same_minute_still_pushes(tmp_path):
    # Guards: two messages from the same sender in the same minute share one identity (no occurrence index #n) -> scraping
    # pushed only the first, and the second is swallowed after the API recovers.
    e = _jitter_env(tmp_path)
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    second = gmsg("msg.WEB2", "PS: pajama day is Friday, not Thursday", _utc(2026, 11, 21, 14, 0, 40))
    e.run([conv("C", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM), second])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and "pajama" in e.summ[-1][0][0]["text"] and "blanket" not in e.summ[-1][0][0]["text"]


def test_api_pushed_then_web_fallback_not_repushed(tmp_path):
    # Reverse direction. Guards: API pushes not recording the dated identity / scraping path ignoring it -> a message
    # pushed via the API is pushed again by the scraping fallback on the next API flake.
    e = _jitter_env(tmp_path)
    e.run([conv("B", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    assert len(e.pushed) == 1
    e.run([_scrape_conv("C", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == 1


def test_api_silently_recorded_then_web_fallback_not_pushed(tmp_path):
    # Guards: old messages silently marked seen on the first API round get no dated identity -> on a later API flake the
    # scraping fallback pushes them to the family as new.
    e = Env(tmp_path)
    e.run([conv("A", [gmsg("msg.WEB1", API_BODY, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert e.pushed == []


def test_web_fallback_late_night_relative_header_not_trusted(tmp_path):
    # Guards: rounds starting after 23:00 still resolve "today / Yesterday" -> if the page renders after midnight the date is
    # off by one and may swallow another message. Relative-only dates get no dated identity (after API recovery block
    # hashes decide; on mismatch push again: prefer a duplicate over a loss).
    e = _jitter_env(tmp_path)
    late = _datetime(2026, 11, 21, 23, 30, tzinfo=W.TZ)                # local 11-21 23:30
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=late)
    import json
    st = json.loads((tmp_path / "seen.json").read_text())
    assert len(e.pushed) == 1 and [k for k in st["msg_seen"] if ":dt:" in k] == [W.api_dated_keys(CID, api_msgs([OLD]))["msg.OLD"]]   # scraped message still pushed, but no dated identity recorded


def test_header_date_forms():
    # Guards: any date-part format misparsed / guessing when ambiguous (same weekday, nonexistent day, relative date after 23:00).
    sun = _datetime(2026, 11, 22, 12, 0, tzinfo=W.TZ)
    hd = W.header_date
    assert hd("", sun) == _date(2026, 11, 22) and hd("Today at", sun) == _date(2026, 11, 22)
    assert hd("Yesterday at", sun) == _date(2026, 11, 21)
    assert hd("Sat at", sun) == _date(2026, 11, 21) and hd("Mon at", sun) == _date(2026, 11, 16)
    assert hd("Sun at", sun) is None                                     # cannot tell today from 7 days ago
    assert hd("10/20/2026 at", sun) == _date(2026, 10, 20) and hd("2/30/2026 at", sun) is None
    assert hd("Nov 7, 2026", sun) == _date(2026, 11, 7) and hd("Dec 25 at", sun) == _date(2025, 12, 25)   # no year: not later than today
    assert hd("Blah at", sun) is None
    late = _datetime(2026, 11, 22, 23, 5, tzinfo=W.TZ)
    assert hd("", late) is None and hd("Yesterday at", late) is None and hd("11/21/2026 at", late) == _date(2026, 11, 21)


def test_api_dated_keys_local_date_fingerprint_and_occurrence():
    # Guards: using UTC date / 24h clock, no body fingerprint / no occurrence index for equal fingerprints, unrendered markdown
    # -> does not match the scraped message-header scheme.
    ms = api_msgs([gmsg("msg.A", "**First** note: [the form](https://forms.example.com/k2/abc) \\-blankets", _utc(2026, 11, 21, 21, 30)),
                   gmsg("msg.B", "Second note: pajama day", _utc(2026, 11, 21, 21, 30, 20)),
                   gmsg("msg.C", "Second note: pajama day", _utc(2026, 11, 21, 21, 30, 40))])
    k = W.api_dated_keys(CID, ms)
    assert all(v.startswith(f"{CID}:dt:ms. teacher|2026-11-21|9:30PM~") for v in k.values())
    assert len({v.split("#")[0] for v in k.values()}) == 2 and k["msg.B"].endswith("#0") and k["msg.C"].endswith("#1")
    web = ("Ms.  Teacher |Yesterday at 9:30 PM\n\nFirst note: the form -blankets\n\nReply privately\n\n"
           "Ms. Teacher |Yesterday at 9:30 PM\n\nSecond note: pajama day\n\nMs. Teacher |Yesterday at 9:30 PM\n\nSecond note: pajama day")
    assert W.web_dated_keys(CID, web, _datetime(2026, 11, 22, 10, 0, tzinfo=W.TZ)) == list(k.values())


def test_api_same_minute_message_after_first_withdrawn_still_pushes(tmp_path):
    # Guards: identity is only sender|date|time#index -> scraping pushed A (#0), the teacher retracts A and sends B in the same
    # minute; in the API B takes slot #0 and is swallowed as pushed.
    e = _jitter_env(tmp_path)
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    b = gmsg("msg.WEB2", "Correction: please bring a pillow instead", _utc(2026, 11, 21, 14, 0, 50))
    e.run([conv("C", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM, removed=True), b])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and "pillow" in e.summ[-1][0][0]["text"]


def test_web_pushed_text_api_recovers_with_attachment_catchup_once(tmp_path):
    # Guards: the scraping fallback pushed only text (no attachments) and after API recovery the whole message is skipped by
    # dated identity -> attachments never pushed; or the resend re-pushes the text as new, or pushes again next round.
    e = _jitter_env(tmp_path)
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    withimg = gmsg("msg.WEB1", API_BODY, SAT_2PM, img=url("nov-calendar.jpg"))
    e.run([conv("C", [OLD, withimg])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and e.pushed_imgs == [T.IMGS["nov-calendar.jpg"]]
    assert "补发" in e.summ[-1][0][0]["when"]          # family-facing "resend" label (Chinese by design)
    import json
    assert "api:msg.WEB1" in json.loads((tmp_path / "seen.json").read_text())["msg_seen"]     # resend recorded once pushed: no re-download / rebuilt resend item next round
    dl = len(e.dl_urls)
    e.run([conv("D", [OLD, withimg])], now=_datetime(2026, 11, 21, 23, 30, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and len(e.dl_urls) == dl


def test_api_preview_only_not_recorded_web_full_text_still_pushes(tmp_path):
    # Guards: recording a dated identity when the API gave only a preview -> later the scraping fallback gets the full text,
    # filters it as pushed, and the missing content is never pushed.
    e = _jitter_env(tmp_path)
    words = " ".join(f"w{i}" for i in range(30))
    pv = gmsg("msg.PV", "x", SAT_2PM)
    pv["message"].update(content=None, contentPreview=" ".join(words.split()[:20]))     # preview also has 20 words: leading fingerprint equals the full text's
    e.run([conv("B", [OLD, pv])], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    assert n == 1
    e.run([_scrape_conv("C", f"Ms. Teacher |2:00 PM\n\n{words}\n\nMore details after the preview cut")], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1


def test_web_short_message_not_pushed_not_recorded(tmp_path):
    # Guards: scraping records identities for every unseen message segment this round, but the one shorter than MIN_BLOCK was
    # filtered and never pushed -> skipped as pushed after the API recovers.
    e = _jitter_env(tmp_path)
    web = f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}\n\nMs. Teacher |2:05 PM\n\nNo nap"
    e.run([_scrape_conv("B", web)], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    short = gmsg("msg.SHORT", "No nap", _utc(2026, 11, 21, 14, 5))
    e.run([conv("C", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM), short])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and "No nap" in e.summ[-1][0][0]["text"] and "blanket" not in e.summ[-1][0][0]["text"]


def test_pre_upgrade_api_seen_backfills_dated_identity(tmp_path):
    # Guards: API messages recorded by id before the upgrade are not back-filled with dated identities -> the scraping fallback
    # pushes them again on a later API flake.
    import json
    e = _jitter_env(tmp_path)
    e.run([conv("B", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    st = json.loads((tmp_path / "seen.json").read_text())
    st["msg_seen"] = [k for k in st["msg_seen"] if ":dt:" not in k]                # pre-upgrade ledger
    (tmp_path / "seen.json").write_text(json.dumps(st))
    e.run([conv("C", [OLD, gmsg("msg.WEB1", API_BODY, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    e.run([_scrape_conv("D", f"Ms. Teacher |2:00 PM\n\n{WEB_BODY}")], now=_datetime(2026, 11, 21, 23, 30, tzinfo=_timezone.utc))
    assert len(e.pushed) == n


def test_catch_item_not_dropped_by_content_hash_of_web_pushed_text(tmp_path):
    # Guards: attachment resend items still checked against content_seen by body hash -- when the scraped and API body hashes
    # match, the resend item is skipped as a duplicate before downloading, and attachments are never pushed.
    e = _jitter_env(tmp_path)
    same = "Hello families, please bring a blanket on Wednesday morning."
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{same}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    e.run([conv("C", [OLD, gmsg("msg.WEB1", same, SAT_2PM, img=url("nov-calendar.jpg"))])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and e.pushed_imgs == [T.IMGS["nov-calendar.jpg"]]


def test_same_minute_same_opening_words_after_withdrawn_still_pushes(tmp_path):
    # Guards: fingerprint uses only the first few words -> another same-minute message with the same opening but different rest
    # takes the slot after the first is retracted and is swallowed as pushed.
    e = _jitter_env(tmp_path)
    opening = "Hello K2 families, please read the following information in preparation for tomorrow's special event at school."
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{opening} Wear red.")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    b = gmsg("msg.WEB2", f"{opening} Wear green instead.", _utc(2026, 11, 21, 14, 0, 50))
    e.run([conv("C", [OLD, gmsg("msg.WEB1", f"{opening} Wear red.", SAT_2PM, removed=True), b])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and "green" in e.summ[-1][0][0]["text"]


def test_preview_pushed_then_full_text_not_backfilled(tmp_path):
    # Guards: the API first pushed only a preview; later, on reading the full text, the seen-id branch back-fills the full text's
    # dated identity -> the scraping fallback's full text is treated as pushed and never sent.
    import json
    e = _jitter_env(tmp_path)
    full = "Hello families, please bring a blanket on Wednesday. Pickup moves to 2:30 because of the assembly."
    pv = gmsg("msg.PV", "x", SAT_2PM)
    pv["message"].update(content=None, contentPreview=full[:40])
    e.run([conv("B", [OLD, pv])], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    e.run([conv("C", [OLD, gmsg("msg.PV", full, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert not [k for k in json.loads((tmp_path / "seen.json").read_text())["msg_seen"] if ":dt:" in k and "|2026-11-21|" in k]
    e.run([_scrape_conv("D", f"Ms. Teacher |2:00 PM\n\n{full}")], now=_datetime(2026, 11, 21, 23, 30, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1


def test_web_message_with_short_paragraph_not_recorded(tmp_path):
    # Guards: a lone paragraph shorter than MIN_BLOCK ("No nap") in a long message was not pushed by scraping, yet the whole
    # message got a dated identity -> after API recovery it is treated as pushed and the short paragraph is never sent
    # (prefer re-pushing the whole message).
    e = _jitter_env(tmp_path)
    long_p = "Hello families, please bring a blanket on Wednesday for our quiet time."
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{long_p}\n\nNo nap\n\nMs. Lane")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    md = f"**Hello** families, please bring a blanket on Wednesday for our quiet time.\n\nNo nap\n\nMs. Lane"   # markdown: block hashes differ, only the dated identity can match
    e.run([conv("C", [OLD, gmsg("msg.WEB1", md, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1 and "No nap" in e.summ[-1][0][0]["text"]


def test_dated_identity_keeps_currency_symbols():
    # Guards: fingerprint takes only \w+ and drops currency symbols -> "$20" retracted and resent as "€20" shares an identity
    # and is treated as pushed.
    k = W.api_dated_keys(CID, api_msgs([gmsg("msg.A", "Field trip fee is $20", SAT_2PM)]))["msg.A"]
    k2 = W.api_dated_keys(CID, api_msgs([gmsg("msg.A", "Field trip fee is €20", SAT_2PM)]))["msg.A"]
    assert k != k2


def test_dated_identity_keeps_tildes():
    # Guards: once _md_text stopped stripping ~~ as strikethrough, a \w+-only fingerprint drops ~ -> "Code A~~12~~" retracted and
    # resent as "Code A 12" shares an identity and is treated as pushed.
    k = W.api_dated_keys(CID, api_msgs([gmsg("msg.A", "Code A~~12~~ is valid", SAT_2PM)]))["msg.A"]
    k2 = W.api_dated_keys(CID, api_msgs([gmsg("msg.A", "Code A 12 is valid", SAT_2PM)]))["msg.A"]
    assert k != k2


def test_generic_reminder_push_does_not_record_dated_identity(tmp_path):
    # Guards: the scraped message had images but summarizing failed, so only a generic "N new images unreadable" notice was
    # pushed, yet a dated identity was recorded -> after API recovery the body is silently skipped and never reaches the family.
    e = _jitter_env(tmp_path)
    body = "Hello families, please bring a blanket on Wednesday.\n\nMs. Lane"
    e.summarize = lambda items, today, images=(): None
    web = {"sig": "B", "id": CID, "full": f"Ms. Teacher |2:00 PM\n\n{body}", "images": [{"text": body, "urls": [url("nov-calendar.jpg")]}], "api": None}
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": [web], "conv_sigs": ["B"], "feed_images": []}
    W.run(fetch=lambda known: d, summarize=e.summarize, push=e.push, state_path=e.state, today=T.TODAY, sleep=lambda s: None,
          download=e.download, alert_push=e.alert, now=lambda: _datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    assert len(e.pushed) == 1 and "未能读" in e.pushed[-1][0]
    del e.summarize
    e.run([conv("C", [OLD, gmsg("msg.WEB1", "**Hello** families, please bring a blanket on Wednesday.\n\nMs. Lane", SAT_2PM)])],
          now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))                # markdown: block hashes differ, only the dated identity can match
    assert len(e.pushed) == 2 and "blanket" in e.summ[-1][0][0]["text"]


def test_catch_item_push_does_not_release_same_text_waiters(tmp_path):
    # Guards: after an attachment resend succeeds, releasing dup_wait by body hash -- a same-body message in another conversation
    # (waiting for its own normal push) gets marked handled even though its normal push failed, losing its unique
    # attachments / body.
    import json
    c2, c3 = "conv.TESTCONV0002", "conv.TESTCONV0003"

    def apiconv(sig, cid, msgs):
        return {"sig": sig, "id": cid, "full": "x", "images": [], "api": A.parse_captured([{"url": "u", "body": T.PEOPLE}, {"url": "u", "body": T.body(msgs, cid)}])[cid]}

    A = W.A
    e = Env(tmp_path)
    e.run([conv("A", [OLD]), apiconv("A2", c2, [OLD]), apiconv("A3", c3, [OLD])])
    plain = "Hello families, please bring a blanket on Wednesday morning."
    same = "**Hello** families, please bring a blanket on Wednesday morning."     # API body (markdown): hash differs from the scraped body, equals c2 / c3
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{plain}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    calls = []

    def push(t, b, rid, images=()):
        calls.append(1)
        if len(calls) == 2:                                       # 2nd call (c2's normal push) fails
            return "failed"
        return e.__class__.push(e, t, b, rid, images)
    e.push = push
    e.run([conv("C", [OLD, gmsg("msg.WEB1", same, SAT_2PM, img=url("nov-calendar.jpg"))]),
           apiconv("C2", c2, [OLD, gmsg("msg.Y1", same, _utc(2026, 11, 21, 14, 3))]),
           apiconv("C3", c3, [OLD, gmsg("msg.Y2", same, _utc(2026, 11, 21, 14, 3), img=url("oct-calendar.jpg"))])],
          now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(calls) == 2 and len(e.pushed) == n + 1                  # resend pushed; c2 push failed
    assert "api:msg.Y2" not in json.loads((tmp_path / "seen.json").read_text())["msg_seen"]   # c3 not released along with the resend item


def test_web_single_short_message_pushed_is_recorded(tmp_path):
    # Guards: the whole message is a short phrase ("No nap") pushed by scraping as one block, but short segments get no dated
    # identity -> pushed again when the API returns bold markdown.
    e = _jitter_env(tmp_path)
    e.run([_scrape_conv("B", "Ms. Teacher |2:00 PM\n\nNo nap")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    assert n == 1
    e.run([conv("C", [OLD, gmsg("msg.WEB1", "**No nap**", SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n


def test_web_baseline_does_not_record_dated_identity_for_catchup(tmp_path):
    # Guards: the scraping migration baseline (not pushed) also records dated identities -> after API recovery the resend
    # logic treats it as scraped-and-pushed and pushes historical attachments.
    import json
    e = _jitter_env(tmp_path)
    st = json.loads((tmp_path / "seen.json").read_text())
    st.pop("msg_seen")                                                  # no msg_seen before the upgrade = this scraping round only builds a baseline
    (tmp_path / "seen.json").write_text(json.dumps(st))
    body = "Hello families, please bring a blanket on Wednesday.\n\nMs. Lane"
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{body}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    assert e.pushed == []
    e.run([conv("C", [gmsg("msg.WEB1", body, SAT_2PM, img=url("nov-calendar.jpg"))])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert e.pushed == []


def test_web_text_over_prompt_cap_not_recorded(tmp_path):
    # Guards: body exceeds the summary limit so earlier messages never reach the prompt, yet dated identities are recorded ->
    # skipped as pushed after API recovery.
    e = _jitter_env(tmp_path)
    paras = "\n\n".join(f"Paragraph {i}: details about the winter concert schedule and what to bring." for i in range(130))
    assert len(paras) > W.MSG_PROMPT_CHARS
    e.run([_scrape_conv("B", f"Ms. Teacher |2:00 PM\n\n{paras}")], now=_datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    n = len(e.pushed)
    md = paras[:paras.rindex("bring.")] + "**bring**."                 # bold ending: same words (same identity), block / body hashes differ
    e.run([conv("C", [OLD, gmsg("msg.WEB1", md, SAT_2PM)])], now=_datetime(2026, 11, 21, 23, 15, tzinfo=_timezone.utc))
    assert len(e.pushed) == n + 1


def test_generic_push_releases_same_text_waiter_without_dated_identity(tmp_path):
    # Guards: the main push only sent a generic notice, and releasing dup_wait also records the dated identity of the same-body
    # message -> its body is skipped after API recovery.
    import json
    c2 = "conv.TESTCONV0002"
    body = "Hello families, please bring a blanket on Wednesday.\n\nMs. Lane"
    e = _jitter_env(tmp_path)
    e.summarize = lambda items, today, images=(): None
    web1 = {"sig": "B", "id": CID, "full": f"Ms. Teacher |2:00 PM\n\n{body}", "images": [{"text": body, "urls": [url("nov-calendar.jpg")]}], "api": None}
    web2 = {"sig": "B2", "id": c2, "full": f"Ms. Teacher |2:00 PM\n\n{body}", "images": [], "api": None}
    d = {"feed": "Post Feed\n", "notifications": "Notifications\n", "convs": [web1, web2], "conv_sigs": ["B", "B2"], "feed_images": []}
    W.run(fetch=lambda known: d, summarize=e.summarize, push=e.push, state_path=e.state, today=T.TODAY, sleep=lambda s: None,
          download=e.download, alert_push=e.alert, now=lambda: _datetime(2026, 11, 21, 23, 0, tzinfo=_timezone.utc))
    assert len(e.pushed) == 1 and "未能读" in e.pushed[-1][0]
    assert not [k for k in json.loads((tmp_path / "seen.json").read_text())["msg_seen"] if k.startswith(f"{c2}:dt:")]
