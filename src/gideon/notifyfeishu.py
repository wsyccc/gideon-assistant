# -*- coding: utf-8 -*-
"""Lark outlet of notify.owner_push: routes a notification to DM / group thread / Sam per config/notify.toml.

- Two bots (`[bot.*]`): system ("Gideon System") messages Alex only; elsa messages Alex + Sam (child-related). open_id
  is per-app.
- urgent (feishu_to=dm): after the DM, call the "urgent" API; an urgent failure is not a send failure (the message
  arrived), the result records the urgent status.
- Group threads: `<state dir>/feishu/notify_threads.json` maps `<bot>:<thread>` -> thread root message id; later
  notifications in that thread use reply_in_thread. No group chat_id configured -> fall back to DMing Alex (result
  carries fallback=dm, never dropped silently).
- Dedicated groups (category sets `chat_id`, e.g. exs -> the EXS family group): every message goes straight into that
  group (new message, no thread root), nobody is DMed and `to` is ignored; after sending it is read back by
  message_id to confirm it is in that group (delivery carries `readback`, verify accepts only ok).
- Structured context: the body always starts with a fixed "source expert / category / service / evidence" header
  (Chinese, parsed by the bot's thread-reply channel when Alex replies in the thread); `notify_ctx.json` also keeps a
  JSON copy per message id (latest 500).
- Evidence screenshots for this run (`evidence_files`): only images inside the category's `evidence_paths` dirs are
  accepted; before sending they are copied to read-only snapshots `<state dir>/feishu/evshots/<time>-<hash prefix>.<ext>`
  (fixed-name originals get overwritten by the next run); snapshot paths go into notify_ctx `evidence_paths` and
  content sha256 into `evidence_sha`; the system bot only accepts screenshots whose hash matches as fix evidence.
  Uncopyable files are skipped without blocking the notification.
- Long bodies are never truncated: if the whole thing (header + body) does not fit one message it is split with
  `lark_long.split`; the first message (card / text / post) carries the first part plus a "not finished" notice, the
  rest are replied in order in a thread under **each recipient's message** (category card layout reused, title
  prefixed "续 k/m" = "cont. k/m"; rejected cards fall back to text); delivery records `parts` (ids, first first) and
  `parts_readback` (per-part read back), verify accepts only all ok.
- Failure semantics: any failure before a message goes out (no secret / no recipient) raises NotifyBefore (= no side
  effect); an error during sending (may have gone out) raises NotifyUnknown with the delivered list, and the caller
  must not re-run.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import lark_cards, lark_long, notifycat
from .connectors.feishu import Feishu, FeishuError, load_secret

CTX_CAP = 500
EV_INLINE = 1200             # evidence longer than this is merged into the body and split along with it
SHOT_EXT = frozenset({".png", ".jpg", ".jpeg", ".webp"})
SHOT_MAX = 20 << 20          # per-screenshot limit (a full-screen phone PNG is ~1-3 MB)
SHOT_CAP = 8                 # max screenshots registered per notification
SHOT_KEEP = 30 * 86400       # keep snapshots 30 days (notify_ctx keeps only the latest 500, older threads have no context anyway)


class NotifyBefore(RuntimeError):
    """Failed before sending; no side effect at all."""


class NotifyUnknown(RuntimeError):
    def __init__(self, msg: str, deliveries: list):
        super().__init__(msg)
        self.deliveries = deliveries


@dataclass
class Target:
    actor: str
    receive_id: str
    id_type: str = "open_id"


@dataclass
class Result:
    deliveries: list = field(default_factory=list)
    urgent: str = ""
    fallback: str = ""

    def as_dict(self) -> dict:
        return {"deliveries": self.deliveries, "urgent": self.urgent, "fallback": self.fallback}


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    p = Path(base) / "feishu"
    p.mkdir(parents=True, exist_ok=True)
    return p


# The header / footer below are family-facing Chinese and parsed by the bot (keep in sync with services/feishu_bot).
def compose(cat: notifycat.Category, title: str, body: str, *, service: str = "", evidence: str = "", with_title: bool = True) -> str:
    head = ([f"【{title}】"] if with_title else []) + [f"来源专家:{cat.expert}  分类:{cat.id}({cat.title})" if cat.title else f"来源专家:{cat.expert}  分类:{cat.id}"]
    if service:
        head.append(f"服务:{service}")
    if evidence:
        head.append(f"证据:{evidence}")
    text = "\n".join(head) + (f"\n\n{body}" if body else "")
    return text + "\n\n— 在本条消息的话题里回复,我会接着办。"


def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _save(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, path)


def default_fs_for(bot: notifycat.Bot) -> Feishu:
    return Feishu(app_id=bot.app_id, secret_fn=lambda: load_secret(bot.secret_name))


def targets_for(cat: notifycat.Category, bot: notifycat.Bot, reg, only=()) -> list[Target]:
    actors = ["alex"] + (["sam"] if cat.notify_sam else [])
    if only:
        actors = [a for a in actors if a in only]
    out = []
    for a in actors:
        if bot.id == "system":
            if a == "alex" and bot.alex_union_id:
                out.append(Target(a, bot.alex_union_id, "union_id"))
                continue
            rid = bot.alex_open_id if a == "alex" else ""
        else:
            rid = next((p.id for p in reg.principals if p.kind == "feishu" and p.actor == a), "")
        if not rid:
            raise NotifyBefore(f"{a} has no open_id under bot {bot.id} (system: config/notify.toml [bot.system].alex_union_id / alex_open_id; "
                               "elsa: config/actors.toml)")
        out.append(Target(a, rid))
    if not out:
        raise NotifyBefore(f"no recipients (only={list(only)})")
    return out


def snapshot_evidence(cat: notifycat.Category, files, sdir: Path, now=time.time) -> list[tuple[str, str]]:
    """This run's evidence screenshots -> [(read-only snapshot path, sha256)]. Only regular image files inside the
    category's registered evidence dirs are accepted (symlinks judged by their resolved location); any other path is
    skipped (so a pusher cannot place arbitrary files within the system bot's readable scope); uncopyable files are
    skipped, never raised."""
    bases = []
    for raw in cat.evidence_paths:
        b = Path(os.path.expanduser(str(raw)))
        if b.is_dir() and not b.is_symlink():
            bases.append(b.resolve())
    d = sdir / "evshots"
    out: list[tuple[str, str]] = []
    for f in list(files or ())[:SHOT_CAP]:
        try:
            src = Path(os.path.expanduser(str(f)))
            if src.suffix.lower() not in SHOT_EXT:
                continue
            rp = src.resolve()                 # judge scope after resolving links: links pointing outside the evidence dirs are rejected
            if not any(b in rp.parents for b in bases) or not rp.is_file() or rp.stat().st_size > SHOT_MAX:
                continue
            data = rp.read_bytes()             # read once: snapshot content = recorded hash, independent of later overwrites of the original
            sha = hashlib.sha256(data).hexdigest()
            if any(s == sha for _, s in out):
                continue
            d.mkdir(parents=True, exist_ok=True)
            dst = d / f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(now()))}-{sha[:16]}{rp.suffix.lower()}"
            if not dst.exists():
                tmp = d / f".{dst.name}.{os.getpid()}.tmp"
                tmp.write_bytes(data)
                tmp.chmod(0o444)
                os.replace(tmp, dst)
            out.append((str(dst), sha))
        except (OSError, ValueError, RuntimeError):
            continue
    _prune_shots(d, now)
    return out


def _prune_shots(d: Path, now=time.time) -> None:
    try:
        olds = [p for p in d.iterdir() if p.is_file() and p.stat().st_mtime < now() - SHOT_KEEP]
    except OSError:
        return
    for p in olds:
        try:
            p.unlink()
        except OSError:
            pass


def deliver(cat: notifycat.Category, table: notifycat.Table, *, title: str, body: str, rid: str, reg,
            service: str = "", evidence: str = "", images=(), only=(), fs_for=default_fs_for,
            sdir: Path | None = None, now=time.time, mail: dict | None = None,
            klasso: dict | None = None, evidence_files=()) -> Result:
    bot = table.bots[cat.bot]
    sdir = sdir or state_dir()
    if cat.id in notifycat.ALEX_DM_ONLY or evidence.startswith("face-enroll:"):
        # re-check with the very cat being sent: a caller's earlier check does not count, config may change between reads
        bad = notifycat.alex_dm_only_problems(cat)
        if bad:
            raise NotifyBefore(f"{cat.id} may only DM Alex; this route violates: {', '.join(bad)}")
        only = ("alex",)          # notify_sam already checked false: the only recipient is Alex, pinned again here
    tg = [] if cat.chat_id else targets_for(cat, bot, reg, only)
    # long-body splitting: very long evidence is appended to the body and split with it (never stuffed whole into the first header / card evidence panel)
    body_all, ev_head = (((body + "\n\n") if body else "") + f"证据:{evidence}", "") if len(evidence) > EV_INLINE else (body, evidence)
    head = len(compose(cat, title, "", service=service, evidence=ev_head)) + sum(len(c) + 4 for _, c in images)   # image captions are in the first message too
    parts = lark_long.split(body_all, limit=lark_long.PART_BODY - head, whole=lark_long.PART_CHARS - head)
    m = len(parts) - 1                    # number of continuation parts (0 = fits in one, as before)
    body0 = lark_long.with_more(parts[0], m) if m else parts[0]
    text = compose(cat, title, body0, service=service, evidence=ev_head)
    shots = snapshot_evidence(cat, evidence_files, sdir, now) if evidence_files else []   # copy before sending: snapshot time precedes the push ts
    res = Result()
    try:
        fs = fs_for(bot)
        keys = [fs.upload_image(Path(path).read_bytes(), Path(path).name) for path, _ in images]
        card = lark_cards.card_for(cat.id, title, parts[0], service=service, evidence=ev_head,
                                   images=[(k, c) for k, (_, c) in zip(keys, images)])
        if card and m:
            card = lark_cards.mark_more(card, m)
        # continuation parts use the generic layout: category layouts re-parse "label: content" and would drop a half-line carried over from the previous part
        conts = [(f"{lark_long.cont_head(k, m)}\n{part}",
                  lark_cards.mark_part(lark_cards.notice_card(title, part, service=service), k, m) if card else None)
                 for k, part in enumerate(parts[1:], 1)]
        blocks: list = [("text", compose(cat, title, body0, service=service, evidence=ev_head, with_title=False) if images else text)]
        for i, (path, cap) in enumerate(images, 1):
            blocks.append(("text", f"图{i}:{cap}"))
            blocks.append(("img", keys[i - 1]))
    except (FeishuError, OSError) as e:
        raise NotifyBefore(f"{bot.id} bot cannot send: {e}") from None

    def one(kind: str, send, actor: str, key: str) -> None:
        try:
            r = send()
        except FeishuError as e:        # error during sending: may have gone out
            got = list((getattr(e, "partial", None) or {}).get("parts") or [])
            if got:                     # the connector split the first message and failed mid-way: sent first message and parts go into the delivered list
                res.deliveries.append({"to": actor, "via": kind, "message_id": got[0], "thread_id": "", "parts": got})
            raise NotifyUnknown(f"{actor}: send outcome unknown: {e}", list(res.deliveries)) from None
        mid = r.get("message_id", "")
        if not mid:
            raise NotifyUnknown(f"{actor}: send returned no message_id", list(res.deliveries))
        d = {"to": actor, "via": kind, "message_id": mid, "thread_id": r.get("thread_id", "")}
        if r.get("parts"):              # the connector already split the first message itself (very long header / evidence)
            d["parts"], d["parts_readback"] = list(r["parts"]), list(r.get("readback") or [])
        res.deliveries.append(d)
        if not conts:
            return
        try:                            # remaining parts continue in this recipient's thread; keys use their own namespace so they never collide with the connector's inner split uuids
            t = fs.thread_parts(mid, conts, key=f"{key}:body")
        except FeishuError as e:
            sent = list((getattr(e, "partial", None) or {}).get("parts") or [mid])
            d["parts"] = list(d.get("parts") or [mid]) + sent[1:]
            raise NotifyUnknown(f"{actor}: continuation outcome unknown: {e}", list(res.deliveries)) from None
        d["parts"] = list(d.get("parts") or [mid]) + list(t["parts"][1:])
        d["parts_readback"] = list(d.get("parts_readback") or t["readback"][:1]) + list(t["readback"][1:])

    def carded(send_card, send_old):
        """Category card first; only a definite API rejection (not sent) falls back to text / post; network errors are outcome-unknown and propagate."""
        try:
            return send_card()
        except FeishuError as e:
            if not getattr(e, "api", False):
                raise
            return send_old()

    def dm(t: Target, kind="dm") -> None:
        key = f"{rid}:{t.actor}"
        if card:
            old = (lambda: fs.send_post(t.receive_id, title, blocks, key=key, id_type=t.id_type)) if images else \
                  (lambda: fs.send_text(t.receive_id, text, key=key, id_type=t.id_type))
            one(kind, lambda: carded(lambda: fs.send_card(t.receive_id, card, key=key, id_type=t.id_type), old), t.actor, key)
        elif images:
            one(kind, lambda: fs.send_post(t.receive_id, title, blocks, key=key, id_type=t.id_type), t.actor, key)
        else:
            one(kind, lambda: fs.send_text(t.receive_id, text, key=key, id_type=t.id_type), t.actor, key)

    if cat.chat_id:
        _chat(fs, cat, title, text, blocks, images, rid, one, res, card, carded)
        _record(sdir, res, cat, bot, title, service, evidence, now, body, mail, klasso, shots)
        return res
    to_group = cat.feishu_to == "group"
    if to_group and bot.group_chat_id and (not only or "alex" in only):
        _group(fs, bot, cat, title, text, blocks, images, rid, sdir, one, res, card, carded)
        dm_targets = [t for t in tg if t.actor != "alex"]
    else:
        if to_group:
            res.fallback = "dm"     # no group configured: fall back to DM, never drop silently
        dm_targets = tg
    for t in dm_targets:
        dm(t, "dm(fallback)" if res.fallback else "dm")
    if cat.feishu_to == "dm" and cat.tier == "urgent":
        res.urgent = _urgent(fs, res.deliveries, tg)
    _record(sdir, res, cat, bot, title, service, evidence, now, body, mail, klasso, shots)
    return res


def _chat(fs, cat, title, text, blocks, images, rid, one, res, card, carded) -> None:
    """Dedicated group: send one new message into cat.chat_id (card first, rejection falls back to post / text), then read back by id to confirm the chat."""
    key, cid = f"{rid}:chat", cat.chat_id
    old = (lambda: fs.send_post(cid, title, blocks, key=key, id_type="chat_id")) if images else \
          (lambda: fs.send_text(cid, text, key=key, id_type="chat_id"))
    one("chat", (lambda: carded(lambda: fs.send_card(cid, card, key=key, id_type="chat_id"), old)) if card else old, "chat", key)
    d = res.deliveries[-1]
    d["chat_id"] = cid
    d["readback"] = read_back_in_chat(fs, d["message_id"], cid)


def read_back_in_chat(fs, message_id: str, chat_id: str) -> str:
    """-> ok / missing / wrong-chat:<id> / error:<type>. Never raises on read failure (the message may have gone out); verify treats it as unknown."""
    try:
        m = fs.get_message_raw(message_id)
    except (FeishuError, OSError) as e:
        return f"error:{type(e).__name__}"
    if not m:
        return "missing"
    got = m.get("chat_id", "")
    return "ok" if got == chat_id else f"wrong-chat:{got or '?'}"


def _group(fs, bot, cat, title, text, blocks, images, rid, sdir, one, res, card, carded) -> None:
    tpath = sdir / "notify_threads.json"
    threads = _load(tpath, {})
    tkey = f"{bot.id}:{cat.thread}"
    root = threads.get(tkey, "")
    if root and (card or not images):
        def old():
            return fs.reply_text(root, text, key=f"{rid}:group")
        one("group-reply", lambda: carded(lambda: fs.reply_card(root, card, key=f"{rid}:group"), old) if card else old(), "group",
            f"{rid}:group")
        return
    if card:
        old = (lambda: fs.send_post(bot.group_chat_id, title, blocks, key=f"{rid}:group", id_type="chat_id")) if images else \
              (lambda: fs.send_text(bot.group_chat_id, f"〔话题:{cat.thread}〕\n" + text, key=f"{rid}:group", id_type="chat_id"))
        one("group", lambda: carded(lambda: fs.send_card(bot.group_chat_id, card, key=f"{rid}:group", id_type="chat_id"), old), "group",
            f"{rid}:group")
    elif images:
        one("group", lambda: fs.send_post(bot.group_chat_id, title, blocks, key=f"{rid}:group", id_type="chat_id"), "group", f"{rid}:group")
    else:
        one("group", lambda: fs.send_text(bot.group_chat_id, f"〔话题:{cat.thread}〕\n" + text, key=f"{rid}:group", id_type="chat_id"),
            "group", f"{rid}:group")
    if not root:
        mid = res.deliveries[-1]["message_id"]
        if mid:
            threads[tkey] = mid
            _save(tpath, threads)


def _urgent(fs, deliveries: list, tg: list) -> str:
    ids = {t.actor: (t.receive_id, t.id_type) for t in tg}
    outs = []
    for d in deliveries:
        if d["to"] in ids and d["message_id"]:
            try:
                fs.urgent(d["message_id"], [ids[d["to"]][0]], id_type=ids[d["to"]][1])
                outs.append("ok")
            except FeishuError as e:
                outs.append(f"failed:{str(e)[:80]}")
    return ",".join(outs) or "none"


CTX_BODY_MAX = 1500


def _ctx_body(body: str) -> str:
    """Store the notification body in notify_ctx for thread diagnosis: scrub secrets first, then truncate."""
    from .agents.high import scrub_for_cloud as scrub
    return scrub(body or "")[:CTX_BODY_MAX]


MAIL_KEYS = ("from_addr", "from_name", "message_id", "subject")
_MAIL_ADDR = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(\.[A-Za-z0-9\-]+)+")
_MAIL_ID = re.compile(r"<[^<>\s\"\\]{3,250}>")


def parse_mail(raw) -> dict:
    """The mail param (JSON) of notify.owner_push -> keep only MAIL_KEYS, drop malformed addresses / Message-IDs.
    Unparsable = {} (never blocks the notification; the thread just lacks the structured source email)."""
    if not raw:
        return {}
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    if not isinstance(v, dict):
        return {}
    out = {k: str(v.get(k) or "").strip()[:300] for k in MAIL_KEYS if str(v.get(k) or "").strip()}
    if "from_addr" in out and not _MAIL_ADDR.fullmatch(out["from_addr"]):
        out.pop("from_addr")
    if "message_id" in out and not _MAIL_ID.fullmatch(out["message_id"]):
        out.pop("message_id")
    return out if ("from_addr" in out or "message_id" in out) else {}


KLASSO_CONV = re.compile(r"conv\.[A-Za-z0-9]{10,40}")
KLASSO_PERSON = re.compile(r"person\.[0-9a-f-]{36}")


def parse_klasso(raw) -> dict:
    """The klasso param (JSON) of notify.owner_push -> {conv_id[, teacher, teacher_id]}; invalid conversation id = {}.
    Unparsable never blocks the notification; the thread just cannot reply to the teacher on the user's behalf."""
    if not raw:
        return {}
    try:
        v = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    if not isinstance(v, dict) or not KLASSO_CONV.fullmatch(str(v.get("conv_id") or "")):
        return {}
    out = {"conv_id": v["conv_id"]}
    t = re.sub(r"\s+", " ", str(v.get("teacher") or "")).strip()[:80]
    if t:
        out["teacher"] = t
    if KLASSO_PERSON.fullmatch(str(v.get("teacher_id") or "")):
        out["teacher_id"] = v["teacher_id"]
    return out


def _record(sdir: Path, res: Result, cat, bot, title, service, evidence, now, body: str = "", mail: dict | None = None,
            klasso: dict | None = None, shots=()) -> None:
    path = sdir / "notify_ctx.json"
    ctx = _load(path, {})
    for d in res.deliveries:
        ctx[d["message_id"]] = {"category": cat.id, "expert": cat.expert, "bot": bot.id, "to": d["to"], "title": title,
                                "service": service, "evidence": evidence, "ts": int(now()),
                                "evidence_paths": [*cat.evidence_paths, *(p for p, _ in shots)], "body": _ctx_body(body),
                                **({"evidence_sha": {p: h for p, h in shots}} if shots else {}),
                                **({"mail": dict(mail)} if mail else {}), **({"klasso": dict(klasso)} if klasso else {})}
    if len(ctx) > CTX_CAP:
        for k in sorted(ctx, key=lambda k: ctx[k].get("ts", 0))[: len(ctx) - CTX_CAP]:
            ctx.pop(k)
    _save(path, ctx)
