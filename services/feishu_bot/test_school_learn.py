# -*- coding: utf-8 -*-
"""After bot.remember archives a turn, recurring school arrangements the family mentions are learned into the timetable + cross-thread facts; DB / model are fake. Chinese strings are user inputs."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from feishu_bot import bot as B  # noqa: E402


class FakeMem:
    def __init__(self, bot="elsa"):
        self.bot, self.facts = bot, []

    def void_after_negation(self, *a):
        return 0

    def count(self, key):
        return 1

    def archive(self, *a):
        return 1

    def rollup(self, *a):
        return None

    def add_fact(self, thread, owner, domain, fact):
        self.facts.append((owner, domain, fact))
        return True


class FakeRt:
    def __init__(self):
        self.rows = []

    def add(self, r):
        self.rows.append(r)
        return True


ASK = lambda m: json.dumps({"routines": [{"subject": "library", "weekday": "周二", "klass": ""}], "facts": []})  # noqa: E731


def run(mem, monkeypatch, text="周二是 library day"):
    rt = FakeRt()
    monkeypatch.setattr(B, "ROUTINES_FACTORY", lambda: rt)
    B.remember(mem, None, {"message_id": "m1", "text": text}, "k", "Alex", "好的", [], [], ASK)
    return rt


def test_remember_learns_school_fact_for_elsa(monkeypatch):
    # red: remember doesn't call learning → library day mentioned in thread A never reaches the timetable / cross-thread facts
    mem = FakeMem()
    rt = run(mem, monkeypatch)
    assert rt.rows[0]["weekday"] == 2 and rt.rows[0]["confirmed_by"] == "Alex"
    assert mem.facts and "library day" in mem.facts[0][2] and mem.facts[0][1] == "school"


def test_remember_does_not_learn_for_system_bot(monkeypatch):
    # red: system-bot threads (owner's ops talk) also learned as school facts
    mem = FakeMem(bot="system")
    rt = run(mem, monkeypatch)
    assert rt.rows == [] and mem.facts == []
