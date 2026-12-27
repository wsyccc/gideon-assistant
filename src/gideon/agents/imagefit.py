# -*- coding: utf-8 -*-
"""Shrink images to a token budget before the local model: one phone original is about 16k tokens, 4 exceed the local window (context_overflow).
Only the bytes sent to the local model change; original files and cloud tiers untouched. Can't shrink (unknown format / no pillow) → send as is, degrade down the chain."""
from __future__ import annotations

import io
import logging
import math

LOG = logging.getLogger(__name__)

IMAGE_BUDGET_TOKENS = 16000      # max input tokens for all images in one call together
HEADER_BYTES = 48000             # the client estimate only looks at this much of the image head (huge EXIF = size unknown, counted as max): same view here
_PIXELS_PER_TOKEN = 32 * 32


def fit_images(datas: list[bytes], est, budget: int = IMAGE_BUDGET_TOKENS) -> list[bytes]:
    """Total within budget and all sizes recognised → unchanged; otherwise those over the even share (or of unknown size) are shrunk to JPEG.
    `est` = the local model client's estimator module (`image_size` / `image_tokens`), passed in by the runner: same yardstick as the pre-send gate."""
    if not datas:
        return datas
    sizes = [est.image_size(d[:HEADER_BYTES]) for d in datas]
    costs = [est.image_tokens(*s) if s else None for s in sizes]
    if all(c is not None for c in costs) and sum(costs) <= budget:
        return datas
    share = max(1, budget // len(datas))
    return [d if c is not None and c <= share else _shrink(d, share, est) for d, c in zip(datas, costs)]


def _shrink(data: bytes, share: int, est) -> bytes:
    try:
        from PIL import Image, ImageOps
        with Image.open(io.BytesIO(data)) as src:
            im = ImageOps.exif_transpose(src)        # phone photos mark orientation in EXIF: rotate first, the mark is lost on re-save
            if im.has_transparency_data:             # flatten transparency onto white: dropping alpha turns black text on transparent into solid black
                rgba = im.convert("RGBA")
                im = Image.alpha_composite(Image.new("RGBA", rgba.size, "white"), rgba)
            im = im.convert("RGB")
        scale = min(1.0, math.sqrt(share * _PIXELS_PER_TOKEN / (im.width * im.height)))
        while True:          # both sides round up to 32 px (big difference for long thin images): re-measure with the estimator, shrink again if over
            w, h = max(1, int(im.width * scale)), max(1, int(im.height * scale))
            if est.image_tokens(h, w) <= share or max(w, h) <= 32:
                break
            scale *= 0.95
        if (w, h) != im.size:
            im = im.resize((w, h), Image.LANCZOS)
        out = io.BytesIO()
        im.save(out, "JPEG", quality=85)
        return out.getvalue()
    except Exception as e:  # can't shrink: send as is (if it doesn't fit, degrade down the chain)
        LOG.warning("image shrink failed, sending original: %s", type(e).__name__)
        return data
