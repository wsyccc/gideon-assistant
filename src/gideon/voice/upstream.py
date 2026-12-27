# -*- coding: utf-8 -*-
"""Check for new upstream versions: mlx-audio on PyPI, OmniVoice weights on Hugging Face. Reads public metadata only, no weight download.

Only final version numbers, not yanked, published at least `min_age_days` days ago (installing right after release leaves no time to notice a yank / poisoning).
"Major jump": the major number changed; for 0.x a minor change counts too."""
from __future__ import annotations

import json
import re
import urllib.request
from datetime import datetime, timedelta, timezone

from . import VoiceFail

PYPI = "https://pypi.org/pypi/mlx-audio/json"
HF = "https://huggingface.co"
RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:\.post(\d+))?")
SKIP_FILES = re.compile(r"(^|/)\.|\.md$", re.I)


def get_json(url: str) -> object:
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.load(r)
    except (OSError, ValueError) as e:
        raise VoiceFail("unreachable", f"cannot read upstream {url.split('/')[2]} ({type(e).__name__})", "upgrade") from None


def version_key(v: str) -> tuple[int, ...] | None:
    m = RELEASE.fullmatch(v or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def major_key(v: str) -> tuple[int, ...]:
    k = version_key(v) or (0, 0)
    return (k[0],) if k[0] else (0, k[1])


def _old_enough(stamp: str, now: datetime, days: int) -> bool:
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")) <= now - timedelta(days=days)
    except (ValueError, AttributeError, TypeError):
        return False


def mlx_audio_versions(*, min_age_days: int, now: datetime | None = None, get=get_json) -> list[str]:
    """Installable versions, oldest to newest."""
    now = now or datetime.now(timezone.utc)
    data = get(PYPI)
    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, dict):
        raise VoiceFail("unreachable", "unrecognized reply from PyPI", "upgrade")
    # every file must be old enough and not yanked: which wheel pip installs isn't chosen here
    ok = [v for v, files in releases.items() if version_key(v) and files and all(
        not f.get("yanked") and _old_enough(f.get("upload_time_iso_8601"), now, min_age_days) for f in files)]
    return sorted(ok, key=version_key)


def series(v: str) -> str:
    """Name of a major version (used to ask the owner and in `--allow`): 0.7.3 -> mlx-audio-0.7, 2.1.0 -> mlx-audio-2."""
    return "mlx-audio-" + ".".join(str(x) for x in major_key(v))


def pick(current: str, versions: list[str], allowed: set[str] = frozenset()) -> tuple[str, str]:
    """-> (latest directly installable version, latest of higher majors that need asking first); empty string if none. allowed = majors the owner approved."""
    mine = version_key(current) or (0, 0, 0, 0)
    newer = [v for v in versions if version_key(v) > mine]
    ok = [v for v in newer if major_key(v) == major_key(current) or series(v) in allowed]
    target = ok[-1] if ok else ""
    higher = [v for v in newer if major_key(v) > major_key(target or current)]
    return target, (higher[-1] if higher else "")


def model_head(repo: str, *, min_age_days: int, now: datetime | None = None, get=get_json) -> dict | None:
    """Current version of the weights repo -> {"revision", "model_type", "tree": {file: {"sha256"} | {"git_sha1"}}}; not yet old enough -> None."""
    now = now or datetime.now(timezone.utc)
    info = get(f"{HF}/api/models/{repo}")
    rev = info.get("sha") if isinstance(info, dict) else None
    if not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{40}", rev):
        raise VoiceFail("unreachable", "unrecognized reply from Hugging Face", "upgrade")
    if not _old_enough(info.get("lastModified"), now, min_age_days):
        return None
    listing = get(f"{HF}/api/models/{repo}/tree/{rev}?recursive=true")
    if not isinstance(listing, list):
        raise VoiceFail("unreachable", "unrecognized Hugging Face file list", "upgrade")
    tree = {}
    for e in listing:
        path = e.get("path", "")
        if path.startswith("/") or ".." in path.split("/"):      # before the skip rules: `../x` also looks like a hidden file
            raise VoiceFail("engine_error", "out-of-bounds file name in the weights repo", "upgrade")
        if e.get("type") != "file" or SKIP_FILES.search(path):
            continue
        lfs = e.get("lfs") or {}
        tree[path] = {"sha256": lfs["oid"]} if lfs.get("oid") else {"git_sha1": e.get("oid", "")}
    return {"revision": rev, "model_type": str((info.get("config") or {}).get("model_type") or ""), "tree": tree}
