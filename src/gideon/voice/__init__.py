# -*- coding: utf-8 -*-
"""Local speech synthesis (design: docs/design/voice-engine.md). Public entry points are only `gideon.voice.client.speak` or `bin/gideon-voice`.

⛔ No third-party imports here: this package's director / textcheck / wavpost are also imported by the worker inside the engine venv."""
from __future__ import annotations


class VoiceFail(Exception):
    """Explicit failure: the caller falls back to the Xiaoxiao voice by code. All codes in `CODES` (same table as the design doc)."""

    def __init__(self, code: str, message: str, stage: str = ""):
        super().__init__(message)
        assert code in CODES, code
        self.code, self.message, self.stage = code, message, stage


CODES = {
    "bad_request": "invalid input (no text, too long, bad voice name, output location not allowed)",
    "disabled": "turned off by disable",
    "not_installed": "engine not installed / incomplete",
    "profile_missing": "this voice is not on the NAS",
    "profile_bad": "bad voice profile format or missing reference recordings",
    "nas_unavailable": "NAS unreadable and no local cache of this voice",
    "low_memory": "free memory below the floor, model not loaded",
    "mem_guard": "memory crossed the line while running, own processes stopped",
    "timeout": "timed out, own processes stopped",
    "busy": "previous item not finished, queue wait timed out",
    "engine_error": "synthesis / recognition process failed",
    "verify_failed": "spoken words do not match the text",
    "unreachable": "cannot reach the engine machine",
}
