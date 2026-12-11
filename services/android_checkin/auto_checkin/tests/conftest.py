"""Shared fixtures: the share-target app's screen coordinates are device-specific and not shipped
(apps/_share_target.json is recorded per phone), so tests provide a synthetic set."""
import json
import os
import sys
import tempfile

import pytest

# The package lives one level up (``autocheckin/``), not on the installed path. Put it on sys.path and
# point state / screenshots / AGENT.md / clock at a temp dir *before any test module is imported*, so
# the isolation does not depend on collection order (``autocheckin.adb`` freezes these paths at import).
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)
_TMP = os.environ.setdefault("AUTOCHECKIN_TEST_TMP", tempfile.mkdtemp(prefix="autockin_test_"))
os.environ["AUTOCHECKIN_STATE"] = os.path.join(_TMP, "state")
os.environ["AUTOCHECKIN_SHOTS"] = os.path.join(_TMP, "shots")
os.environ["AUTOCHECKIN_AGENT_MD"] = os.path.join(_TMP, "AGENT.md")
os.environ["SLEEP_SCALE"] = "0"

#: Synthetic share-target coordinates (1080x1920 portrait); values only need to be distinct.
FAKE_SHARE_TARGET = {
    "package": "com.example.sharetarget",
    "coords": {
        "wx_text_field": [290, 308],
        "wx_publish": [966, 149],
        "wx_discover": [675, 1840],
        "wx_moments": [220, 293],
    },
}


@pytest.fixture(autouse=True)
def _share_target(tmp_path, monkeypatch):
    st = sys.modules.get("autocheckin.state")
    if st is not None:
        p = tmp_path / "_share_target.json"
        p.write_text(json.dumps(FAKE_SHARE_TARGET))
        monkeypatch.setattr(st, "SHARE_TARGET_FILE", p)
    yield
