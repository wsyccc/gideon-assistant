# -*- coding: utf-8 -*-
"""Build the family face gallery: NAS reference photos -> extract faces -> cluster -> DM one montage per cluster to the owner -> owner replies "1 Mia,3 Sam" in the thread -> into the gallery.

- Photo source `config/face.toml [enroll]` (design decision: only iPhone/2026, skip videos / HEIC / @eaDir); ssh cat one by one into a server temp dir,
  originals deleted after each batch; read-only, never modifies the originals. Resumable (`faces.json` records processed photos).
- Intermediate artifacts (all face embeddings, 112px face crops, montages) live only in `<state dir>/face/enroll/` and **the whole directory is deleted right after naming**:
  embeddings of unnamed clusters (other children, passers-by) are never kept.
- Naming accepts only family in `config/actors.toml`; thread replies are routed by `feedback.handle_reply` to `name_reply`, only from Alex / Sam.
"""
from __future__ import annotations

import json
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
import tomllib
from pathlib import Path

from .. import config as C
from . import engine, gallery

BATCH = 20
MIN_SCORE = 0.6        # detection confidence
MIN_SIDE = 40          # minimum face size in reference photos to be clustered
CLUSTER_SIM = 0.5
MIN_CLUSTER = 4        # clusters with fewer faces are not asked about (chance encounters)
TOP_CLUSTERS = 12
MONTAGE_N = 6


def edir() -> Path:
    return engine.base_dir() / "enroll"


def load_cfg(root: Path | None = None) -> dict:
    with open((root or C.REPO_ROOT) / "config" / "face.toml", "rb") as f:
        return tomllib.load(f)["enroll"]


def list_photos(host: str, src: str, *, run=subprocess.run) -> list[str]:
    cmd = (f"find {shlex.quote(src)} -path '*@eaDir*' -prune -o -type f "
           r"\( -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.png' \) -print")
    p = run(["ssh", "-o", "BatchMode=yes", host, cmd], capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"listing photos failed (rc={p.returncode}): {(p.stderr or '')[-200:]}")
    return sorted(line for line in p.stdout.splitlines() if line.strip())


def fetch(host: str, path: str, dest: Path, *, run=subprocess.run) -> bool:
    with open(dest, "wb") as out:
        p = run(["ssh", "-o", "BatchMode=yes", host, f"cat -- {shlex.quote(path)}"], stdout=out, stderr=subprocess.PIPE, timeout=120)
    return p.returncode == 0 and dest.stat().st_size > 0


def scan(*, host: str, src: str, limit: int = 0, run=subprocess.run, embed=engine.embed, base: Path | None = None,
         log=print) -> dict:
    """Extract faces (resumable). -> {"photos": total, "done": processed, "faces": faces kept}."""
    base = gallery.private_dir(base or edir())      # 0700: holds face crops of unidentified children / passers-by
    st_path = base / "faces.json"
    st = gallery.load_json(st_path, {"done": [], "faces": []})
    photos = list_photos(host, src, run=run)
    done = set(st["done"])
    todo = [p for p in photos if p not in done]
    if limit:
        todo = todo[:limit]
    for bi in range(0, len(todo), BATCH):
        chunk = todo[bi:bi + BATCH]
        crop_dir = base / "crops" / f"b{len(st['done'])}"
        crop_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(prefix="face-enroll-") as td:
            local = {}
            for i, p in enumerate(chunk):
                dest = Path(td) / f"{i}{Path(p).suffix.lower()}"
                if fetch(host, p, dest, run=run):
                    local[str(dest)] = p
            res = embed(list(local), crop_dir=crop_dir) if local else []
        for im in res:
            for f in im.get("faces", []):
                x1, y1, x2, y2 = f["bbox"]
                if f["score"] >= MIN_SCORE and min(x2 - x1, y2 - y1) >= MIN_SIDE:
                    st["faces"].append({"src": local.get(im["path"], ""), "bbox": f["bbox"], "score": f["score"],
                                        "emb": f["emb"], "crop": f.get("crop")})
        st["done"].extend(local.values())       # record only fetched photos; failed ssh fetches retry next run (undecodable HEIC etc. count as processed)
        gallery.save_json(st_path, st)
        log(f"processed {len(st['done'])}/{len(photos)} photos, kept {len(st['faces'])} faces")
    return {"photos": len(photos), "done": len(st["done"]), "faces": len(st["faces"])}


def make_clusters(*, base: Path | None = None, cluster=engine.cluster, montage=engine.montage) -> list[dict]:
    """Cluster + one montage per cluster. -> [{"n": index (from 1), "size", "idx": [face indices], "montage"}], sorted by size desc, keeping only the first TOP_CLUSTERS large-enough ones."""
    base = base or edir()
    st = gallery.load_json(base / "faces.json", {"faces": []})
    faces = st["faces"]
    labels = cluster([f["emb"] for f in faces], CLUSTER_SIM)
    groups: dict[int, list[int]] = {}
    for i, lab in enumerate(labels):
        groups.setdefault(lab, []).append(i)
    big = sorted((g for g in groups.values() if len(g) >= MIN_CLUSTER), key=len, reverse=True)[:TOP_CLUSTERS]
    crops = [[faces[i]["crop"] for i in sorted(g, key=lambda i: -faces[i]["score"])[:MONTAGE_N] if faces[i].get("crop")] for g in big]
    batch = f"{int(time.time())}-{secrets.token_hex(4)}"
    # Montages go into this batch's own directory: re-clustering never overwrites an older batch's files, so propose / naming of an old batch always sees the same images and numbers
    files = montage(crops, gallery.private_dir(base / "montage" / batch))
    out = [{"n": k + 1, "size": len(g), "idx": g, "montage": files[k] if k < len(files) else None} for k, g in enumerate(big)]
    with gallery.locked():           # same lock as naming / propose: clusters.json switches to the new batch atomically
        gallery.save_json(base / "clusters.json", {"batch": batch, "clusters": out})
    return out


ENROLL_CATEGORY = "face.enroll"


class UnsafeRoute(RuntimeError):
    """Notification categories for enrollment montages that are not "owner DM only" (montages contain other children / passers-by)."""


def check_route(cat) -> None:
    """Montages may only be sent via Elsa DM to the owner: group chats / dedicated groups / also sending to Sam / Bark fallback are all refused.
    The criterion lives only in `notifycat.alex_dm_only_problems`; config loading and the Feishu outlet (with the config actually used) each check it again."""
    from .. import notifycat
    if bad := notifycat.alex_dm_only_problems(cat):
        raise UnsafeRoute(f"notification category {cat.id} is not owner-DM-only: {', '.join(bad)}")


def sent_receipt(batch: str, store=None):
    """Push receipt for this montage batch if it was really sent, else None. Matched by evidence `face-enroll:<batch>`, not request_id:
    the id scheme changed once (added `-real`), which re-sent the same batch. "Really sent" reuses the push capability's own criterion (succeeded / unknown / running,
    not a dedup short-circuit); dry-run produces a failed receipt and doesn't count. No time window: enrollment data doesn't expire, so it's the same batch however long ago."""
    from ..connectors import notify
    from ..core.store import Store
    store = store or Store()
    ev = f"face-enroll:{batch}"
    return next((r for r in store.recent_for_capability(notify.CAP_ID, since_iso="")
                 if r.params.get("evidence") == ev and notify._is_real_send(r)), None)


def propose(*, real: bool = False, push=None, base: Path | None = None, reg=None, cat=None, store=None) -> str:
    """DM the montages to the owner (owner only; check_route verifies the category route in code before sending). Returns push status. Thread replies are routed by feedback to name_reply.
    Batch already really sent (whatever request_id was used then) -> not re-sent; returns `already-sent:<receipt id>`."""
    base = base or edir()
    with gallery.locked():           # same lock as re-clustering: batch id and montage paths come from the same clusters.json
        cl = gallery.load_json(base / "clusters.json", {})
    clusters = [c for c in cl.get("clusters", []) if c.get("montage")]
    if not clusters:
        return "nothing"
    if prev := sent_receipt(cl["batch"], store):
        return f"already-sent:{prev.request_id}"
    if cat is None:
        from .. import notifycat
        cat = notifycat.get(ENROLL_CATEGORY)
    check_route(cat)
    if push is None:
        from .. import notifyclient
        push = notifyclient.push
    reg = reg or C.load(check_handlers=False)
    fam = "、".join(a.name for a in reg.actors)
    # Owner-facing DM text (Chinese by design).
    body = (f"从 iPhone 2026 年照片里聚出 {len(clusters)} 组人脸(每组一张拼图)。在这条消息的话题里回复编号和名字,"
            f"如「1 Mia,3 Sam」。只认登记的家人({fam});没起名的组(其他小朋友 / 路人)起完名后连同全部中间特征一起删除。")
    images = [(Path(c["montage"]), f"组{c['n']}:{c['size']} 张脸") for c in clusters]
    # dry-run and real send pass different executor args (real=true); a shared request_id would be rejected as "used for another request", so real sends would never go out;
    # real sends get their own id (re-running a real send for the same batch reuses that id -> executor replay, never a duplicate send)
    rid = f"face-enroll-{cl['batch']}" + ("-real" if real else "")
    return push("Gideon 认家人:给人脸分组起名", body, cat.id, rid, images=images,
                to="alex", evidence=f"face-enroll:{cl['batch']}", real=real)


def resolve_pairs(pairs: list[str], reg) -> dict[int, str]:
    """CLI `name 1=mia 3=妈妈` (妈妈 = mom) -> {1: "mia", 3: "sam"}. Names accept only actors.toml family ids / aliases (whole word, case-insensitive);
    typos / non-family / non-numeric index -> ValueError, nothing written."""
    alias = {al.lower(): a.id for a in reg.actors for al in (*a.aliases, a.name, a.id)}
    out, bad = {}, []
    for x in pairs:
        k, sep, v = x.partition("=")
        mid = alias.get(v.strip().lower())
        if not sep or not re.fullmatch(r"[0-9]{1,3}", k.strip()) or not mid:
            bad.append(x)
        else:
            out[int(k)] = mid
    if bad:
        raise ValueError(f"unrecognized: {', '.join(bad)} (format index=member; members come only from config/actors.toml: "
                         + ", ".join(a.id for a in reg.actors) + ")")
    return out


def parse_names(text: str, reg) -> dict[int, str]:
    """"1 Mia,3 Sam", "组2是妈妈" (group 2 is mom), "4=mia" -> {1: "mia", …}; unrecognized names are skipped. The parser is Chinese by design (owner replies)."""
    alias = {al.lower(): a.id for a in reg.actors for al in (*a.aliases, a.name, a.id)}
    out = {}
    for m in re.finditer(r"(?:组|簇|#)?\s*(\d{1,2})\s*(?:号|组)?\s*(?:[=::]|是|就是)?\s*([A-Za-z]+|[一-鿿]{1,4})", text):
        name = m.group(2).lower()
        hit = next((alias[k] for k in sorted(alias, key=len, reverse=True) if name.startswith(k)), "")
        if hit:
            out[int(m.group(1))] = hit
    return out


class StaleBatch(RuntimeError):
    """Reply is for an old montage (re-clustered since / already named and intermediate data deleted)."""


def apply_names(mapping: dict[int, str], *, gal: gallery.Gallery | None = None, base: Path | None = None,
                now: float | None = None, batch: str = "") -> dict[str, int]:
    """Add named clusters to the gallery (top MAX_EXEMPLARS per person by detection score), then delete the whole enroll directory. -> {member: count added}.
    Batch check, cluster read, gallery write and intermediate-data deletion happen under one lock (re-clustering takes it too); replies to old montages -> StaleBatch."""
    with gallery.locked(gal.path.parent if gal else None):
        return _apply_names(mapping, gal=gallery.Gallery(gal.path) if gal else gallery.Gallery(), base=base or edir(),
                            now=now, batch=batch)


def _apply_names(mapping: dict[int, str], *, gal: gallery.Gallery, base: Path, now: float | None, batch: str) -> dict[str, int]:
    cl = gallery.load_json(base / "clusters.json", {})
    if not cl or (batch and str(cl.get("batch")) != batch):
        raise StaleBatch(str(cl.get("batch", "")))
    faces = gallery.load_json(base / "faces.json", {"faces": []})["faces"]
    added: dict[str, int] = {}
    by_n = {c["n"]: c for c in cl.get("clusters", [])}
    for n, member in mapping.items():
        c = by_n.get(n)
        if not c:
            continue
        for i in sorted(c["idx"], key=lambda i: -faces[i]["score"])[:gallery.MAX_EXEMPLARS]:
            gal.add(member, faces[i]["emb"], f"enroll:{cl['batch']}:{n}", now)
            added[member] = added.get(member, 0) + 1
    if added:
        gal.save()
        purge(base)
    return added


def purge(base: Path | None = None) -> None:
    shutil.rmtree(base or edir(), ignore_errors=True)


def name_reply(text: str, actor: str, reg, *, gal=None, base: Path | None = None, now=None, batch: str = "") -> str | None:
    mapping = parse_names(text, reg)
    if not mapping:
        return None
    try:
        added = apply_names(mapping, gal=gal, base=base, now=now, batch=batch)
    except StaleBatch as e:
        if not str(e):
            return "这批人脸分组已经处理过(中间数据已删)。要重来:在 server 跑 bin/gideon face enroll 再 propose。"
        return "这条拼图已经过期(之后重新分过组),编号对不上了;请在最新那条「给人脸分组起名」里回复。"
    if not added:
        return "没对上编号(" + "、".join(str(n) for n in mapping) + "),什么都没改。"
    names = {a.id: a.name for a in reg.actors}
    return ("已进图库:" + ";".join(f"{names.get(m, m)} {k} 张" for m, k in added.items())
            + "。其余分组和全部中间特征已删除。")


def status(base: Path | None = None) -> dict:
    base = base or edir()
    st = gallery.load_json(base / "faces.json", {"done": [], "faces": []})
    cl = gallery.load_json(base / "clusters.json", {})
    return {"done": len(st["done"]), "faces": len(st["faces"]), "clusters": len(cl.get("clusters", [])),
            "gallery": gallery.Gallery().summary()}


def dump(obj) -> str:  # for CLI printing
    return json.dumps(obj, ensure_ascii=False)
