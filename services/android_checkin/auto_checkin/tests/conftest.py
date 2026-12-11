"""Shared fixtures: the share-target app's screen coordinates are device-specific and not shipped
(apps/_share_target.json is recorded per phone), so tests provide a synthetic set."""
import json
import sys

import pytest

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
