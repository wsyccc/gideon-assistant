# -*- coding: utf-8 -*-
"""Caller side of the face-inference engine: spawns `worker.py` on demand (the face venv interpreter), exits when done; never resident.

This is the **only** entry point in Gideon that uses another interpreter (an approved `runtime.venv-only` exception; machine gate
`tests/test_face.py::test_face_interpreter_only_used_here`). Missing venv / models -> `FaceUnavailable`; callers fall back themselves
(Klasso still pushes, just without guesses). Images are passed only as local paths and never leave the host.
"""
from __future__ import annotations

import json
import os
import resource
import subprocess
from pathlib import Path

WORKER = Path(__file__).with_name("worker.py")
DET_SIZE = 640


class FaceUnavailable(RuntimeError):
    """Face venv not installed / model missing / worker error."""


def base_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    return Path(base) / "face"


def face_python() -> Path:
    return base_dir() / "venv" / "bin" / "python"


def model_root() -> Path:
    return base_dir() / "models"


def call(req: dict, *, run=subprocess.run, timeout: int = 900) -> dict:
    py = face_python()
    if not py.exists():
        raise FaceUnavailable(f"face venv not installed: {py} (run bin/gideon-face-venv ensure on the server)")
    try:
        p = run([str(py), "-I", str(WORKER)], input=json.dumps(req), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise FaceUnavailable(f"worker failed to start / timed out: {type(e).__name__}") from None
    try:
        data = json.loads(p.stdout)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise FaceUnavailable(f"worker exit code {p.returncode}, output is not JSON: {(p.stderr or '')[-300:]}")
    if p.returncode != 0 or not data.get("ok"):
        raise FaceUnavailable(f"worker failed (exit code {p.returncode}): {data.get('error', '')}")
    return data


def peak_child_rss_mb() -> float:
    """Peak resident memory over all exited child processes of this process (Linux ru_maxrss, in KB). Acceptance records peak memory."""
    return resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024


def embed(paths: list, *, crop_dir: Path | None = None, run=subprocess.run) -> list[dict]:
    """-> per image {path, w, h, faces:[{bbox, score, emb, crop}]} or {path, error}."""
    if not paths:
        return []
    req = {"op": "embed", "model_root": str(model_root()), "images": [str(p) for p in paths],
           "crop_dir": str(crop_dir) if crop_dir else None, "det_size": DET_SIZE}
    return call(req, run=run)["images"]


def cluster(embs: list, sim: float, *, run=subprocess.run) -> list[int]:
    return call({"op": "cluster", "embs": embs, "sim": sim}, run=run)["labels"] if embs else []


def montage(crops: list[list[str]], out_dir: Path, *, run=subprocess.run) -> list:
    return call({"op": "montage", "crops": crops, "out_dir": str(out_dir)}, run=run)["files"] if crops else []
