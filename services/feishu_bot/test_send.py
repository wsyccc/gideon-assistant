"""Sender send.py (split out of test_bot.py to stay within the read budget). Test inputs / expected replies are Chinese by design."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from feishu_bot import send as S
from feishu_bot.test_bot import ALEX
from feishu_bot.test_bot import reg

class SendFs:
    def __init__(self, mid="om_s"):
        self.sent, self.mid = [], mid

    def send_text(self, open_id, text, *, key):
        self.sent.append((open_id, text, key))
        return {"message_id": self.mid, "thread_id": ""}


def test_send_resolves_open_id_from_registry_and_reads_back(reg, monkeypatch, capsys):
    monkeypatch.delenv(S.DISPATCH_SESSION_ENV, raising=False)
    fs = SendFs()
    assert S.main(["--title", "T", "--body", "B", "--source", "gideon-hosts"], fs=fs, reg=reg) == 0
    assert fs.sent[0][0] == ALEX and "来源:gideon-hosts" in fs.sent[0][1] and "om_s" in capsys.readouterr().out
    assert S.main(["--title", "T", "--body", "B"], fs=SendFs(mid=""), reg=reg) == 2        # No message_id read back -> unknown


def test_send_dry_run_in_dispatch_session(reg, monkeypatch, capsys):
    # Dev sessions do not really send by default, so verification never disturbs the family
    monkeypatch.setenv(S.DISPATCH_SESSION_ENV, "s1")
    fs = SendFs()
    assert S.main(["--title", "T", "--body", "B"], fs=fs, reg=reg) == 0 and fs.sent == []
    assert "dry-run" in capsys.readouterr().out


def test_send_unregistered_actor_refused(reg, monkeypatch):
    monkeypatch.delenv(S.DISPATCH_SESSION_ENV, raising=False)
    with pytest.raises(SystemExit):
        S.main(["--to", "sam", "--title", "T", "--body", "B"], fs=SendFs(), reg=reg)
