"""Klasso video download, original-file archive and pre-upload checks for Feishu."""
from __future__ import annotations

import hashlib
import math
import shlex
import shutil
import struct
import subprocess
from pathlib import Path
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import imgtext, klasso_api

MAX_BYTES = 30_000_000   # Feishu IM upload limit 30 MB, decimal
MAX_SOURCE_BYTES = 256 * 1024 * 1024
MAX_COVER_BYTES = 8 * 1024 * 1024
MAX_DURATION_MS = 2**31 - 1  # the Feishu upload API's duration is int32 milliseconds
FALLBACK = "视频太大,去 Klasso 看"


class AssetRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not klasso_api.asset_ok(newurl):
            raise URLError("Klasso asset redirect outside allowed hosts")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, path: Path, limit: int = MAX_SOURCE_BYTES, *, opener=None) -> bool:
    try:
        if not klasso_api.asset_ok(url):
            return False
        opener = opener or build_opener(AssetRedirect())
        with opener.open(Request(url), timeout=30) as response, path.open("wb") as out:
            size = 0
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    return False
                out.write(chunk)
        return size > 0
    except (OSError, ValueError):
        return False


def resource_key(asset: str) -> str:
    return hashlib.sha256(asset.encode()).hexdigest()


def archive(asset: str, path: Path, *, run=subprocess.run) -> bool:
    """Originals are addressed by resource id: upload to a temp name, rename atomically, verify size and SHA-256."""
    folder = f"gideon/school-videos/{resource_key(asset)}"
    dest = shlex.quote(f"{folder}/original")
    tmp = shlex.quote(f"{folder}/original.part")
    with path.open("rb") as raw:
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
        raw.seek(0)
        check = f'check() {{ sum=$(sha256sum < {dest}) && test "${{sum%% *}}" = {digest}; }}'
        cmd = f"{check}; mkdir -p {shlex.quote(folder)} && ( check 2>/dev/null || (cat > {tmp} && mv -f {tmp} {dest} && check) )"
        try:
            return run([*imgtext.SSH, imgtext.NAS, cmd], stdin=raw, capture_output=True, timeout=120).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


def _boxes(stream, start: int, end: int):
    """Walk ISO BMFF boxes, skipping mdat by offset; the video is never read into memory."""
    while end - start >= 8:
        stream.seek(start)
        size, name = struct.unpack(">I4s", stream.read(8))
        header = 8
        if size == 1:
            size = int.from_bytes(stream.read(8), "big")
            header = 16
        elif size == 0:
            size = end - start
        if not header <= size <= end - start:
            raise ValueError("invalid MP4 box length")
        yield name, start + header, start + size
        start += size


def _is_video(stream, start: int, end: int) -> bool:
    for name, lo, hi in _boxes(stream, start, end):
        if name == b"mdia":
            for tag, body, stop in _boxes(stream, lo, hi):
                if tag == b"hdlr" and stop - body >= 12:
                    stream.seek(body + 8)
                    return stream.read(4) == b"vide"
    return False


def duration_ms(path: Path) -> int:
    """mvhd duration of a plain MP4. Returns 0 for unknown formats, non-video tracks and missing valid duration."""
    try:
        with path.open("rb") as stream:
            movie = None
            compatible = False
            for tag, start, end in _boxes(stream, 0, path.stat().st_size):
                if tag == b"ftyp" and 8 <= end - start <= 1024:
                    stream.seek(start)
                    brands = stream.read(end - start)
                    compatible = any(brands[i:i + 4] in {b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"dash", b"M4V "}
                                     for i in [0, *range(8, len(brands), 4)])
                elif tag == b"moov":
                    movie = (start, end)
            if compatible and movie:
                children = list(_boxes(stream, *movie))
                for tag, start, end in children:
                    if tag == b"mvhd" and end - start >= 20:
                        stream.seek(start)
                        hd = stream.read(min(32, end - start))
                        if hd[0] == 0:
                            scale, duration = struct.unpack_from(">II", hd, 12)
                        elif hd[0] == 1:
                            scale, duration = struct.unpack_from(">IQ", hd, 20)
                        else:
                            return 0
                        if scale and duration and any(t == b"trak" and _is_video(stream, a, b) for t, a, b in children):
                            return math.ceil(duration * 1000 / scale)
    except (OSError, ValueError, struct.error):
        pass
    return 0


def inspect_video(path: Path) -> tuple[str, int]:
    duration = duration_ms(path)
    if duration and duration <= MAX_DURATION_MS and 0 < path.stat().st_size <= MAX_BYTES:
        return "ready", duration
    return "compress", duration


def _ffmpeg(args: list[str], *, run=subprocess.run, which=shutil.which) -> bool:
    exe = which("ffmpeg")
    if not exe:
        return False
    try:
        return run([exe, "-nostdin", "-v", "error", *args], capture_output=True, timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def compress(src: Path, dest: Path, duration: int) -> bool:
    # leave room for the container and audio bitrate; after compression re-check size and real duration with the same functions
    kbps = min(1600, (MAX_BYTES * 7 // duration - 64)) if duration else 700
    if kbps < 100:
        return False
    return _ffmpeg(["-protocol_whitelist", "file", "-f", "mov", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "-1",
                    "-vf", "scale='min(960,iw)':-2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-b:v", f"{kbps}k",
                    "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k", "-c:a", "aac", "-b:a", "64k",
                    "-movflags", "+faststart", str(dest)])


def cover(video: dict, src: Path | None, directory: Path) -> Path | None:
    from PIL import Image

    dest = directory / "cover.jpg"
    raw = directory / "poster"
    if video.get("cover") and download(video["cover"], raw, MAX_COVER_BYTES):
        try:
            with Image.open(raw) as img:
                img.thumbnail((1280, 1280))
                img.convert("RGB").save(dest, "JPEG")
            return dest
        except (OSError, ValueError, Image.DecompressionBombError):
            pass
    if src and _ffmpeg(["-protocol_whitelist", "file", "-f", "mov", "-i", str(src), "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", str(dest)]):
        return dest
    return None
