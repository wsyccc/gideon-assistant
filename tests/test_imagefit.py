# -*- coding: utf-8 -*-
"""Shrink images before the local model (bl-5d6f8560): 4 full phone photos are ~65k tokens, the local window takes only 60k."""
from __future__ import annotations

import base64
import io

from local_llm.client import context as X
from PIL import Image

from gideon.agents import imagefit as F
from gideon.agents import runner as R


def jpeg(w, h, *, orientation=0) -> bytes:
    im = Image.new("RGB", (w, h), (120, 90, 60))
    out = io.BytesIO()
    kw = {}
    if orientation:
        ex = Image.Exif()
        ex[0x0112] = orientation
        kw["exif"] = ex.tobytes()
    im.save(out, "JPEG", **kw)
    return out.getvalue()


def test_four_phone_photos_fit_the_local_window(tmp_path):
    # Acceptance: 4 × 4284×5712 in a runner-built message fit the image budget by the client's own estimate. Unshrunk → ~65k, red
    paths = []
    for i in range(4):
        p = tmp_path / f"{i}.jpg"
        p.write_bytes(jpeg(4284, 5712))
        paths.append(str(p))
    content = R.user_content(R.AgentTask(name="t", prompt="look at the images", images=tuple(paths)))
    tokens, problems = X.message_tokens([{"role": "user", "content": content}])
    assert not problems and tokens <= F.IMAGE_BUDGET_TOKENS + 100
    assert (tmp_path / "0.jpg").read_bytes() == jpeg(4284, 5712)                 # originals untouched
    sent = [base64.b64decode(c["image_url"]["url"].split(",", 1)[1]) for c in content[1:]]
    assert all(min(Image.open(io.BytesIO(d)).size) > 1000 for d in sent)        # still legible after shrinking


def test_small_images_are_sent_untouched():
    # a phone screenshot (check-in watcher reading the screen) is within budget: ⛔ recompress
    shot = jpeg(1080, 2400)
    assert F.fit_images([shot], X) == [shot]


def test_rotated_phone_photo_is_turned_upright():
    # EXIF says rotated 90°: upright after shrinking (the tag is gone after resave)
    big = jpeg(5712, 4284, orientation=6)
    out = F.fit_images([big] * 4, X)[0]
    w, h = Image.open(io.BytesIO(out)).size
    assert h > w


def test_unreadable_image_is_passed_through():
    # unrecognized / unshrinkable: send as is and degrade down the chain, ⛔ raise here
    assert F.fit_images([b"not an image"], X) == [b"not an image"]


def test_elongated_images_stay_within_share():
    # long thin images can exceed after rounding up to 32 px: re-measure after shrinking
    strip = jpeg(10000, 330)
    out = F.fit_images([strip] * 4, X, budget=400)
    assert all(X.image_tokens(*X.image_size(d)) <= 100 for d in out)


def test_transparent_png_keeps_white_background():
    # black text on transparent: flatten onto white, ⛔ turn all black
    out = io.BytesIO()
    Image.new("RGBA", (6000, 6000), (0, 0, 0, 0)).save(out, "PNG")
    small = F.fit_images([out.getvalue()] * 4, X)[0]
    assert Image.open(io.BytesIO(small)).getpixel((10, 10))[0] > 240
