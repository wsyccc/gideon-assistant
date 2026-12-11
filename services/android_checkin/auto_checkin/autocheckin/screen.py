"""Screen-pixel analysis: uiautomator cannot see X5 WebView content (Wandou's home page is one WebView and dumps
as empty text), so we look at pixels. **Pure functions only**; input is a raw `adb exec-out screencap` frame, and
tests feed the same functions with real-device screenshot fixtures.

- is_blank: almost uniform screen = page still loading (e.g. a grey spinner 10 s after cold start).
- dim_state: the bottom tab bar is white / light grey; a full-screen popup adds a translucent dark overlay that turns it uniformly dark grey.
- find_icon_pair: find the "Share poster | Upload screenshot" row by colour (two same-colour orange round icons side by side);
  the home card renders asynchronously and moves (absent 10 s after cold start, y~1305 after 20 s, sticky at y~324 after scrolling).
"""
from __future__ import annotations

import struct


class Screen:
    """raw screencap: header w,h,format(,colorspace) as little-endian u32, followed by RGBA8888."""

    def __init__(self, w: int, h: int, data: bytes, offset: int = 0):
        self.w, self.h, self.data, self.off = w, h, data, offset

    @classmethod
    def from_raw(cls, raw: bytes) -> "Screen":
        if len(raw) < 12:
            raise ValueError("screencap data too short")
        w, h = struct.unpack_from("<2I", raw, 0)
        off = len(raw) - w * h * 4               # older versions use a 12-byte header, Android 15 uses 16
        if w <= 0 or h <= 0 or off not in (12, 16):
            raise ValueError(f"unrecognised screencap header: {w}x{h} with {off} leftover bytes")
        return cls(w, h, raw, off)

    def rgb(self, x: int, y: int) -> tuple[int, int, int]:
        x = min(max(x, 0), self.w - 1)
        y = min(max(y, 0), self.h - 1)
        i = self.off + (y * self.w + x) * 4
        return self.data[i], self.data[i + 1], self.data[i + 2]


def _close(a, b, tol: int) -> bool:
    return all(abs(p - q) <= tol for p, q in zip(a, b))


def is_blank(scr: Screen, tol: int = 6) -> bool:
    """Grid samples of the content area (below the status bar) all one colour = still loading."""
    pts = [scr.rgb(x, y) for x in range(90, 1000, 180) for y in range(160, 1900, 160)]
    return all(_close(p, pts[0], tol) for p in pts)


#: Blank spots of the bottom tab bar (between icons / labels), 1080x1920
TABBAR_PTS = ((270, 1900), (540, 1900), (810, 1900), (40, 1850), (1040, 1850))


def dim_state(scr: Screen) -> str:
    """'dim' (full-screen popup overlay) / 'clear' (tab bar is bright) / 'unknown' (inconsistent colours).
    Measured: normally 236 or 255; 76 under a promo popup overlay."""
    pts = [scr.rgb(x, y) for x, y in TABBAR_PTS]
    neutral = all(max(p) - min(p) <= 10 for p in pts)
    uniform = all(_close(p, pts[0], 10) for p in pts)
    if not (neutral and uniform):
        return "unknown"
    lum = sum(pts[0]) / 3
    if lum < 170:
        return "dim"
    if lum >= 200:
        return "clear"
    return "unknown"


def _spans(scr: Screen, x: int, rgb, tol: int, y0: int, y1: int, gap: int = 24):
    """Join pixels near `rgb` in column x into y-segments (gaps <= gap merged: icons contain white cut-out lines)."""
    spans: list[list[int]] = []
    for y in range(y0, y1):
        if _close(scr.rgb(x, y), rgb, tol):
            if spans and y - spans[-1][1] <= gap:
                spans[-1][1] = y
            else:
                spans.append([y, y])
    return spans


def find_icon_pair(scr: Screen, x: int, pair_x: int, rgb, *, tol: int = 24,
                   y0: int = 84, y1: int = 1780, size=(40, 80)) -> int | None:
    """Find one same-colour icon segment of length within `size` in each of columns x and pair_x; if their center y
    differ by <= 8 return that y. A hit in only one column (an orange banner button, a red badge...) does not count."""
    lo, hi = size

    def centers(col):
        return [(a + b) // 2 for a, b in _spans(scr, col, rgb, tol, y0, y1) if lo <= b - a <= hi]

    right = centers(pair_x)
    for c in centers(x):
        if any(abs(c - r) <= 8 for r in right):
            return c
    return None


def is_green(p) -> bool:
    """Share-button greens: WeChat friends ~(96,208,115), Moments ~(31,204,145) (measured on the generated page)."""
    r, g, b = p
    return g >= 160 and g - r >= 70 and g - b >= 40


def _blobs(scr: Screen, line, pred, gap: int):
    """Join points along `line` satisfying `pred` into segments (gaps <= gap merged: the white glyph inside a round
    icon is at most ~37 px wide; the white gap between two circles is ~78 px and must not merge).
    Returns [(start, end, hit count)] as indices."""
    out: list[list[int]] = []
    for i, (x, y) in enumerate(line):
        if pred(scr.rgb(x, y)):
            if out and i - out[-1][1] <= gap:
                out[-1][1] = i
                out[-1][2] += 1
            else:
                out.append([i, i, 1])
    return out


def _disc_y(scr: Screen, x: int, y0: int, y1: int, size, fill: float, gap: int) -> list[int]:
    """Green segments in column x that look like solid circles: vertical length within `size`, green ratio >= fill,
    and the horizontal line through the segment center also has a width within `size` (rejects vertical bars /
    full-width bars). Returns the center y of each segment."""
    lo, hi = size
    ys = []
    for a, b, n in _blobs(scr, [(x, y) for y in range(y0, y1)], is_green, gap):
        if not (lo <= b - a <= hi and n >= fill * (b - a + 1)):
            continue
        c = y0 + (a + b) // 2
        row = [(xx, c) for xx in range(max(0, x - hi - gap), min(scr.w, x + hi + gap + 1))]
        mid = x - row[0][0]
        if any(lo <= rb - ra <= hi and n2 >= fill * (rb - ra + 1) and ra <= mid <= rb
               for ra, rb, n2 in _blobs(scr, row, is_green, gap)):
            ys.append(c)
    return ys


def find_share_buttons(scr: Screen, x: int = 426, pair_x: int = 654, *, y0: int = 1400, y1: int = 1910,
                       size=(110, 200), fill: float = 0.45, gap: int = 50) -> int | None:
    """The two side-by-side green round icons "WeChat friends | Moments" at the bottom of the generated page: one solid green
    circle in each column (vertical and horizontal widths within `size` -- the carousel's wide green "Generate my poster"
    button spanning both columns is too wide), center y differing by <= 8 -> return the pair_x circle's center y;
    None if not found. The generated page and the carousel share the "share poster, win rewards" title; while the poster is
    still rendering / failed, these icons are absent."""
    right = _disc_y(scr, pair_x, y0, y1, size, fill, gap)
    for c in _disc_y(scr, x, y0, y1, size, fill, gap):
        for r in right:
            if abs(c - r) <= 8:
                return r
    return None
