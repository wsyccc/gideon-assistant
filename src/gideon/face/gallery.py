# -*- coding: utf-8 -*-
"""Family face gallery and matching. Pure stdlib (runs in the repo 3.15 venv); embeddings come from `engine.embed`.

All criteria live in code:
- **Only registered family members**: members = actors in `config/actors.toml` (Mia / Alex / Sam …); the gallery stores only their embeddings;
  every other face is a "classmate" and its embedding is never stored (push records keep only the named / "maybe" faces).
- **Thresholds**: best family cosine >= `T_NAME`, beating the runner-up family member by `MARGIN`, and face large enough (>= `MIN_FACE_PX`) -> named;
  >= `T_MAYBE` (or similar enough but too small / ambiguous) -> "maybe"; lower -> not mentioned. Corrections raise a member's own naming threshold (`min_sim`).
- The gallery lives only on the server at `<state dir>/face/gallery.json`; it never leaves home, never enters the repo, never goes to cloud models.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import tempfile
import time
from pathlib import Path

from . import engine

T_NAME = 0.45          # name the person
T_MAYBE = 0.33         # "maybe"
MARGIN = 0.05          # don't name when two family members are too close
MIN_FACE_PX = 36       # faces this small (short side, px) are at most "maybe"
MAX_EXEMPLARS = 40     # max embeddings stored per person
MIN_SIM_CAP = 0.6      # ceiling for correction-raised thresholds (higher would recognize almost nobody)
RECORD_CAP = 300
RECORD_TTL = 30 * 86400


def cos(a: list, b: list) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def private_dir(path: Path) -> Path:
    """All face directories are 0700 (they hold family embeddings / crops of unconfirmed faces; other local users must not read them)."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def save_json(path: Path, data) -> None:
    private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")     # unique temp name each time so concurrent writers don't move each other's file
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(data, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def locked(base: Path | None = None):
    """Serialize read-modify-write of gallery / records (Klasso writing records, bot corrections and naming may happen concurrently)."""
    d = private_dir(base or engine.base_dir())
    with open(d / ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


class Gallery:
    def __init__(self, path: Path | None = None):
        self.path = path or engine.base_dir() / "gallery.json"
        self.data = load_json(self.path, {"members": {}})
        self.data.setdefault("members", {})

    def save(self) -> None:
        save_json(self.path, self.data)

    @property
    def members(self) -> dict:
        return self.data["members"]

    def empty(self) -> bool:
        return not any(m.get("embs") for m in self.members.values())

    def add(self, member: str, emb: list, src: str, now: float | None = None) -> None:
        m = self.members.setdefault(member, {"embs": []})
        m["embs"].append({"emb": [round(float(v), 5) for v in emb], "src": src, "ts": int(now or time.time())})
        m["embs"] = m["embs"][-MAX_EXEMPLARS:]

    def scores(self, emb: list) -> list[tuple[str, float]]:
        """Highest similarity per family member, descending."""
        out = [(mid, max(cos(emb, e["emb"]) for e in m["embs"])) for mid, m in self.members.items() if m.get("embs")]
        return sorted(out, key=lambda x: -x[1])

    def threshold(self, member: str) -> float:
        return max(T_NAME, float(self.members.get(member, {}).get("min_sim") or 0))

    def summary(self) -> dict:
        return {mid: len(m.get("embs", [])) for mid, m in self.members.items()}


def position(bbox: list, w: int, h: int) -> str:
    x1, y1, x2, y2 = bbox
    cx = (x1 + x2) / 2 / max(w, 1)
    side = "左侧" if cx < 1 / 3 else ("右侧" if cx > 2 / 3 else "中间")   # Position labels shown to the family (Chinese by design).
    frac = (x2 - x1) * (y2 - y1) / max(w * h, 1)
    return side + ("近景" if frac >= 0.04 else ("远处" if frac < 0.004 else ""))


def classify(gal: Gallery, face: dict) -> tuple[str, str, float]:
    """→ (level, member, sim):level = named / maybe / none。"""
    sc = gal.scores(face["emb"])
    if not sc:
        return "none", "", 0.0
    best, sim = sc[0]
    second = sc[1][1] if len(sc) > 1 else -1.0
    x1, y1, x2, y2 = face["bbox"]
    big = min(x2 - x1, y2 - y1) >= MIN_FACE_PX
    if sim >= gal.threshold(best) and sim - second >= MARGIN and big:
        return "named", best, sim
    if sim >= T_MAYBE:
        return "maybe", best, sim
    return "none", "", sim


def match(gal: Gallery, images: list[dict], names: dict) -> list[dict]:
    """images = engine.embed results (in image order). -> per face {img, pos, level, member, name, sim, emb?, bbox};
    faces with level=none carry no emb (other children's embeddings are never kept)."""
    out = []
    for i, im in enumerate(images, 1):
        for f in im.get("faces", []):
            level, member, sim = classify(gal, f)
            d = {"img": i, "pos": position(f["bbox"], im.get("w", 1), im.get("h", 1)), "level": level,
                 "member": member, "name": names.get(member, member), "sim": round(sim, 3), "bbox": f["bbox"]}
            if level != "none":
                d["emb"] = f["emb"]
            out.append(d)
    return out


def family_hint(faces: list[dict]) -> str:
    """Hint for Qwen (lists only named / maybe family members; others only as a count). Empty = no family recognized.
    The hint and the push line below are Chinese by design: they feed a Chinese message to the family."""
    fam = [f for f in faces if f["level"] != "none"]
    if not fam:
        return ""
    lines = [f"图{f['img']} {f['pos']}:" + (f"{f['name']}(比对把握较高)" if f["level"] == "named" else f"可能是 {f['name']}(把握一般)")
             for f in fam]
    others = len(faces) - len(fam)
    if others:
        lines.append(f"其余 {others} 张脸:同学(不点名)")
    return "\n".join(lines)


def names_line(faces: list[dict]) -> str:
    """Code-written line in the push: who was recognized (which image, where)."""
    named = [f"{f['name']}(图{f['img']} {f['pos']})" for f in faces if f["level"] == "named"]
    maybe = [f"{f['name']}(图{f['img']} {f['pos']})" for f in faces if f["level"] == "maybe"]
    parts = (["认出:" + "、".join(named)] if named else []) + (["可能是:" + "、".join(maybe)] if maybe else [])
    return ";".join(parts)


# ---------------------------------------------------------------- push records (used for corrections)

def records_path() -> Path:
    return engine.base_dir() / "records.json"


def save_record(rid: str, faces: list[dict], *, path: Path | None = None, now: float | None = None) -> None:
    """Store only family-candidate (named / maybe) faces; drop expired / excess old records."""
    path = path or records_path()
    now = now or time.time()
    with locked(path.parent):
        _save_record(path, rid, faces, now)


def _fresh(recs: dict, now: float) -> dict:
    return {k: v for k, v in recs.items() if now - v.get("ts", 0) < RECORD_TTL}


def _save_record(path: Path, rid: str, faces: list[dict], now: float) -> None:
    recs = _fresh(load_json(path, {}), now)
    recs[rid] = {"ts": int(now), "faces": [{k: f[k] for k in ("img", "pos", "level", "member", "name", "sim", "emb")}
                                           for f in faces if f["level"] != "none"]}
    if len(recs) > RECORD_CAP:
        for k in sorted(recs, key=lambda k: recs[k]["ts"])[: len(recs) - RECORD_CAP]:
            recs.pop(k)
    save_json(path, recs)


def prune_records_unlocked(path: Path | None = None, now: float | None = None) -> int:
    """Delete push records older than RECORD_TTL (incl. family-candidate embeddings) from disk. -> number deleted. Caller already holds `locked()`."""
    path = path or records_path()
    if not path.exists():
        return 0
    recs = load_json(path, {})
    keep = _fresh(recs, now or time.time())
    if len(keep) != len(recs):
        save_json(path, keep)
    return len(recs) - len(keep)


def prune_records(path: Path | None = None, now: float | None = None) -> int:
    """Periodic cleanup entry (klasso-watch calls it every round instead of relying on the next record write)."""
    path = path or records_path()
    if not path.exists():
        return 0
    with locked(path.parent):
        return prune_records_unlocked(path, now)


def load_record(rid: str, *, path: Path | None = None, now: float | None = None) -> dict | None:
    """Expired records (RECORD_TTL) count as absent: stale embeddings can no longer be used for corrections. Physical deletion: prune_records (corrections prune inside the lock first)."""
    rec = load_json(path or records_path(), {}).get(rid)
    if rec and (now or time.time()) - rec.get("ts", 0) >= RECORD_TTL:
        return None
    return rec


def recognize(paths: list, *, gal: Gallery | None = None, embed=engine.embed, reg=None) -> list[dict] | None:
    """For Klasso: empty gallery -> None (no worker spawned, saves memory); otherwise match every image. Caller handles engine.FaceUnavailable."""
    gal = gal or Gallery()
    if gal.empty() or not paths:
        return None
    if reg is None:
        from .. import config as C
        reg = C.load(check_handlers=False)
    return match(gal, embed(paths), {a.id: a.name for a in reg.actors})
