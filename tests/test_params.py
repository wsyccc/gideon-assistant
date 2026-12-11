from __future__ import annotations



def test_time_accepts_normalized_hhmmss_roundtrip():
    # A normalized HH:MM:SS value fed back in must still parse (pending confirmations store the normalized value and re-run the executor on confirm) -> dropping compat turns this red
    from datetime import time
    from gideon.core.params import _coerce
    from gideon.config import Param
    p = Param(name="start", type="time", required=True)
    assert _coerce(p, "09:00:00", None) == time(9, 0) and _coerce(p, "9:05", None) == time(9, 5)
