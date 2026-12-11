# -*- coding: utf-8 -*-
"""Face corrections / naming in Feishu threads, called by `services/feishu_bot/bot.py` before the model; decided purely in code, never sent to the model.

Routing: thread root message id -> `notify_ctx.json` (written by the notify outlet) -> evidence:
- `face:<request_id>` = Klasso push with guesses -> correction ("这不是 Mia" = not Mia, "图2 左边不是 Mia,是妈妈" = image 2 left is not Mia, it's Mom, "是 Mia" = it is Mia);
- `face-enroll:<batch>` = enrollment montage DM -> naming (`enroll.name_reply`).
Other threads, or messages that are not a correction / naming -> return None and fall back to the normal flow (a regular assistant turn). Only Alex / Sam are accepted.

Correction semantics (only family embeddings change; other children's embeddings are never stored):
- "not X, it's Y" (Y is family) -> this face joins Y's gallery; samples previously **added by corrections** to X that resemble this face are removed.
- "not X" -> remove samples as above; raise X's naming threshold above this face's similarity (capped at `gallery.MIN_SIM_CAP`) so future naming is more cautious.
- "it's X" -> confirm the face that was "maybe X" and add it to X's gallery.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import gallery

FIX_ACTORS = ("alex", "sam")
# Chinese correction-phrase parsers (owner input, Chinese by design).
CONNECT = re.compile(r"^\s*[,,、;;。.!!]?\s*(?:而是|应该是|这是|是)\s*")
IS = re.compile(r"(?:^|这|那|她|他|个|位|边|面|的)\s*(?:就|应该|其实)?是\s*")


def _alias_table(reg) -> list[tuple[str, str]]:
    pairs = {(al.lower(), a.id) for a in reg.actors for al in (*a.aliases, a.name, a.id)}
    return sorted(pairs, key=lambda p: -len(p[0]))


def _name_at(text: str, i: int, table) -> tuple[str, int]:
    while i < len(text) and text[i] in " \t":
        i += 1
    low = text[i:].lower()
    for al, mid in table:
        if low.startswith(al):
            return mid, i + len(al)
    return "", i


def parse(text: str, reg) -> dict | None:
    """-> {"img": int|None, "side": 左/中/右 (left/middle/right)|"", "not": member|"", "is": member|""}; not a correction -> None."""
    t = text.strip()
    table = _alias_table(reg)
    m = re.search(r"图\s*(\d+)", t)
    img = int(m.group(1)) if m else None
    sm = re.search(r"(左|中间|右)", t)
    side = {"左": "左", "中间": "中", "右": "右"}[sm.group(1)] if sm else ""
    k = t.find("不是")
    if k >= 0:
        not_m, j = _name_at(t, k + 2, table)
        if not not_m:
            return None
        is_m = ""
        c = CONNECT.match(t[j:])
        if c:
            is_m, _ = _name_at(t, j + c.end(), table)
        return {"img": img, "side": side, "not": not_m, "is": is_m if is_m != not_m else ""}
    if len(t) <= 30:
        for c in IS.finditer(t):
            is_m, _ = _name_at(t, c.end(), table)
            if is_m:
                return {"img": img, "side": side, "not": "", "is": is_m}
    return None


def _pick(faces: list[dict], op: dict, member: str, levels=("named", "maybe")) -> list[dict]:
    out = [f for f in faces if f["member"] == member and f["level"] in levels]
    if op["img"] is not None:
        out = [f for f in out if f["img"] == op["img"]]
    if op["side"]:
        out = [f for f in out if f["pos"].startswith(op["side"])]
    return out


def apply(rid: str, op: dict, actor: str, reg, *, gal: gallery.Gallery | None = None, rec_path: Path | None = None,
          log_path: Path | None = None, now: float | None = None, msg_id: str = "") -> str:
    with gallery.locked((gal.path.parent if gal else None)):
        if gal is not None:
            gal = gallery.Gallery(gal.path)                 # re-read inside the lock; never overwrite someone else's fresh write with stale data
        return _apply(rid, op, actor, reg, gal=gal, rec_path=rec_path, log_path=log_path, now=now, msg_id=msg_id)


def _applied(gal: gallery.Gallery, msg_id: str) -> bool:
    """Whether the correction for this Feishu message (message_id) already took effect (Feishu redelivery / bot restart replaying the same reply -> no duplicate embeddings / threshold bumps).
    Applied ids live in the same file as the gallery, written in the same atomic replace: if the gallery changed the id is recorded, and vice versa.
    Retention is by time (never truncated by count): kept for RECORD_TTL; beyond that the push record has expired and can't be corrected anyway."""
    return msg_id in gal.data.get("applied_msgs", {})


def _apply(rid: str, op: dict, actor: str, reg, *, gal, rec_path, log_path, now, msg_id="") -> str:
    gal = gal or gallery.Gallery()
    lp = log_path or gal.path.with_name("corrections.jsonl")
    if msg_id and _applied(gal, msg_id):
        # Replies to the family below are Chinese by design.
        return "这条纠正之前已经处理过了,这次没再改。"
    gallery.prune_records_unlocked(rec_path, now)          # first delete expired records from disk, inside the lock
    rec = gallery.load_record(rid, path=rec_path, now=now)
    names = {a.id: a.name for a in reg.actors}
    if not rec:
        return "这条推送的人脸记录已过期或不存在,改不了(记录保留 30 天)。"
    now = now or time.time()
    msgs: list[str] = []
    if op["not"]:
        targets = _pick(rec["faces"], op, op["not"])
        if not targets:
            return f"这条推送里没有被认成 {names.get(op['not'], op['not'])} 的脸,没改。"
        if len(targets) > 1:          # change only the face clearly pointed at; if several match the same person, ask for image number / left-center-right
            return f"有 {len(targets)} 张被认成 {names.get(op['not'])} 的脸,说一下是图几 / 左中右哪个,我只改那一张。"
        m = gal.members.setdefault(op["not"], {"embs": []})
        for f in targets:
            before = len(m["embs"])
            m["embs"] = [e for e in m["embs"]
                         if not (e["src"].startswith("fix:") and gallery.cos(e["emb"], f["emb"]) >= gallery.T_MAYBE)]
            dropped = before - len(m["embs"])
            where = f"图{f['img']} {f['pos']}"
            if op["is"]:
                gal.add(op["is"], f["emb"], f"fix:{rid}:{actor}", now)
                msgs.append(f"{where}那位不是 {names.get(op['not'])},已记为 {names.get(op['is'], op['is'])} 进图库")
            else:
                cur = gal.threshold(op["not"])
                m["min_sim"] = round(min(gallery.MIN_SIM_CAP, max(cur, f["sim"] + 0.02)), 3)
                msgs.append(f"{where}那位不是 {names.get(op['not'])};{names.get(op['not'])} 的点名门槛调到 {m['min_sim']}")
            if dropped:
                msgs[-1] += f"(删掉以前纠正进来的相近样本 {dropped} 张)"
    else:
        targets = _pick(rec["faces"], op, op["is"], levels=("maybe",))
        if not targets:
            return f"这条推送里没有「可能是 {names.get(op['is'], op['is'])}」的脸可确认,没改。"
        if len(targets) > 1:
            return f"有 {len(targets)} 张「可能是 {names.get(op['is'])}」的脸,说一下是图几 / 左中右哪个。"
        f = targets[0]
        gal.add(op["is"], f["emb"], f"fix:{rid}:{actor}", now)
        msgs.append(f"图{f['img']} {f['pos']}确认是 {names.get(op['is'])},已进图库")
    if msg_id:
        seen = gal.data.get("applied_msgs")
        seen = seen if isinstance(seen, dict) else {}
        seen = {k: t for k, t in seen.items() if now - t < gallery.RECORD_TTL + 86400}
        seen[msg_id] = int(now)
        gal.data["applied_msgs"] = seen
    gal.save()                  # gallery change and applied message_id written atomically together; the log below is just an audit trail
    with lp.open("a") as fh:
        fh.write(json.dumps({"ts": int(now), "rid": rid, "actor": actor, "mid": msg_id, "op": op, "result": msgs},
                            ensure_ascii=False) + "\n")
    return "已纠正:" + ";".join(msgs) + "。"


def handle_reply(feishu_dir: Path, thread: str, actor: str, text: str, reg, *, gal=None, rec_path=None,
                 enroll_base=None, now=None, msg_id: str = "") -> str | None:
    ctx = gallery.load_json(Path(feishu_dir) / "notify_ctx.json", {}).get(thread) or {}
    ev = str(ctx.get("evidence") or "")
    if not ev.startswith(("face:", "face-enroll:")):
        return None
    if actor not in FIX_ACTORS:
        return None
    if ev.startswith("face-enroll:"):
        from . import enroll
        return enroll.name_reply(text, actor, reg, gal=gal, base=enroll_base, now=now, batch=ev[len("face-enroll:"):])
    op = parse(text, reg)
    if op is None:
        return None
    return apply(ev[len("face:"):], op, actor, reg, gal=gal, rec_path=rec_path, now=now, msg_id=msg_id)
