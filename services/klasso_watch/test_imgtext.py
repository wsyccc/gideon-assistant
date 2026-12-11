# -*- coding: utf-8 -*-
from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
IT = importlib.import_module("imgtext")


def test_transcribe_returns_text_and_survives_errors(tmp_path):
    # Fails if: a transcription exception breaks watching / an empty image list still calls the model
    p = tmp_path / "a.png"
    p.write_bytes(b"x")
    assert IT.transcribe([p], "ctx", agent=lambda pr, imgs: " 【图1】K | Tuesday ") == "【图1】K | Tuesday"
    assert IT.transcribe([], agent=lambda pr, imgs: 1 / 0) == ""

    def boom(pr, imgs):
        raise OSError("x")
    assert IT.transcribe([p], agent=boom) == ""


def test_archive_ok_and_failure(tmp_path):
    p = tmp_path / "a.png"
    p.write_bytes(b"x")
    calls = []
    d = IT.archive("k", [p], run=lambda argv, data: calls.append(argv) or 0)
    assert d.startswith(IT.NAS_ROOT) and calls
    assert IT.archive("k", [p], run=lambda argv, data: 1) == ""
