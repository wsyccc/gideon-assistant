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
- Verbatim relay categories (`verbatim`, shared components via `bin/gideon-owner-dm`): card = the body as is in one markdown block
  (`lark_cards.verbatim_card`, ⛔ no reflow by labels); after the DM, the raw cards of the first and continuation messages are read
  back by id (`read_back_verbatim`); `readback=ok` only if every command line (lines inside ``` fences) appears verbatim in a code block
  of some part; verify accepts only ok.
- Back to the original thread (`reply_to`, manual `reply-to-thread.md`): the caller passes the message in which Alex asked
  (`gideon.replyto`) and the copy that would DM Alex becomes a reply_in_thread under it (card first, text if rejected); at most
  `THREAD_TRIES` attempts on the same target (same uuid, Lark dedups for 1 hour, so a retry never double-posts); every attempt
  explicitly rejected by the API (not sent) -> fall back to DM and record `thread_error` in the delivery; any network error = outcome
  unknown, ⛔ no second DM. After replying, read back by id (`replyto.read_back`); delivery carries `readback`, verify accepts only ok.
  Thread on the other bot / images / verbatim / group-thread category -> no reply, normal route (`thread_error` gives the reason).
- Failure semantics: any failure before a message goes out (no secret / no recipient) raises NotifyBefore (= no side
  effect); an error during sending (may have gone out) raises NotifyUnknown with the delivered list, and the caller
  must not re-run.
  Urgent / notify_ctx registration still happen before raising.
- Flow: `deliver` is a thin shell over the graph `notifydeliver.DeliverFlow`; the downgrade chain (card rejected -> text, reply rejected
  -> DM, no group configured -> DM) is all named edges converging on one closing node; nodes and flow chart in docs/design/notify-flow.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import notifycat, replyto
from .connectors.feishu import Feishu, FeishuError, load_secret

CTX_CAP = 500
EV_INLINE = 1200             # evidence longer than this is merged into the body and split along with it
SHOT_EXT = frozenset({".png", ".jpg", ".jpeg", ".webp"})
SHOT_MAX = 20 << 20          # per-screenshot limit (a full-screen phone PNG is ~1-3 MB)
SHOT_CAP = 8                 # max screenshots registered per notification
THREAD_TRIES = 2            # reply in the original thread: attempts on the same target
THREAD_RETRY_S = 2.0
SHOT_KEEP = 30 * 86400       # keep snapshots 30 days (notify_ctx keeps only the latest 500, older threads have no context anyway)


class NotifyBefore(RuntimeError):
    """Failed before sending; no side effect at all."""


class NotifyRejected(NotifyBefore):
    """Refused before sending by content / route validation (over-long command line, a DM-only-Alex category with a wrong route): not Lark being unavailable, ⛔ no Bark fallback."""


VERBATIM_LINE_MAX = 2000     # verbatim relay: max length of one command line — longer and the splitter would cut it across two messages, ⛔ not delivered verbatim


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
    deduped: dict = field(default_factory=dict)   # thread reply failed and the same text was found already DMed before falling back → not sent again

    def as_dict(self) -> dict:
        return {"deliveries": self.deliveries, "urgent": self.urgent, "fallback": self.fallback,
                **({"deduped_dm": self.deduped} if self.deduped else {})}


def state_dir() -> Path:
    base = os.environ.get("GIDEON_STATE_DIR") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "gideon")
    p = Path(base) / "feishu"
    p.mkdir(parents=True, exist_ok=True)
    return p


# The header / footer below are family-facing Chinese and parsed by the bot (keep in sync with services/feishu_bot).
def compose(cat: notifycat.Category, title: str, body: str, *, service: str = "", evidence: str = "", with_title: bool = True) -> str:
    head = ([f"【{title}】"] if with_title else []) + [f"来源专家:{cat.expert}  分类:{cat.id}({cat.title})" if cat.title else f"来源专家:{cat.expert}  分类:{cat.id}"]     # Chinese by design (message text)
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
            klasso: dict | None = None, evidence_files=(), reply_to: dict | None = None, sleep=time.sleep,
            dm_dup=None) -> Result:
    """Send one notification (a thin shell over the flow graph `notifydeliver.DeliverFlow`; nodes and named edges in docs/design/notify-flow.md).
    dm_dup(actor) → dedup info if the same text was already DMed / None: checked again before falling back to DM when a thread reply fails; not given = no check."""
    from . import notifydeliver as ND
    job = ND.Job(cat=cat, table=table, title=title, body=body, rid=rid, reg=reg, service=service, evidence=evidence,
                 images=tuple(images or ()), only=tuple(only or ()), fs_for=fs_for, sdir=sdir or state_dir(), now=now,
                 mail=mail, klasso=klasso, evidence_files=tuple(evidence_files or ()), reply_to=reply_to, sleep=sleep,
                 dm_dup=dm_dup)
    return ND.run(job)


def thread_target(reply_to, cat: notifycat.Category, bot: notifycat.Bot, images) -> tuple[dict | None, str]:
    """→ (source thread to reply in, "") or (None, why not); no reply_to → (None, "")."""
    if not reply_to:
        return None, ""
    rt = replyto.clean(reply_to)
    if rt is None:
        return None, "malformed source thread, sending a DM"
    if cat.feishu_to != "dm" or cat.chat_id:
        return None, "this category does not DM (group thread / dedicated group), not replying in thread"   # ⛔ nor switch to a thread reply when an unconfigured group falls back to DM
    if rt["bot"] != bot.id:
        return None, f"the thread is on the {rt['bot']} bot but this category is sent by {bot.id}, sending a DM"
    if images or cat.verbatim:
        return None, "notifications with images / verbatim relays do not reply in thread, sending a DM"
    return rt, ""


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


_FENCE = re.compile(r"^\s*(```|~~~)")


def command_lines(body: str) -> list[str]:
    """Non-empty lines inside code fences (``` / ~~~) of the body — pasteable fix commands in alerts; read-back must keep every character."""
    out, inside = [], False
    for ln in (body or "").split("\n"):
        if _FENCE.match(ln):
            inside = not inside
        elif inside and ln.strip():
            out.append(ln)
    return out


def _json_obj(v):
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            d = json.loads(v)
        except ValueError:
            return {}
        return d if isinstance(d, dict) else {}
    return {}


def _strings(n):
    if isinstance(n, str):
        yield n
    elif isinstance(n, list):
        for x in n:
            yield from _strings(x)
    elif isinstance(n, dict):
        for k, v in n.items():
            if k in ("text", "content") or isinstance(v, (dict, list)):
                yield from _strings(v)


def _rendered_lines(msg: dict) -> list[str]:
    """Lines of one message that can be checked as command lines, in order of appearance: card → each code_block's tokens joined back into lines (in a raw Lark card one line = one group
    of tokens in contents, spaces are tokens too, so joining gives the original line); text / post → body lines. ⛔ Do not pad with titles / normal paragraphs (they would stand in for a lost command).
    Only the two known layers of nested JSON are unpacked (body.content, json_card); a token that itself looks like JSON (e.g. `[]`) stays text."""
    content = _json_obj((msg.get("body") or {}).get("content"))
    out: list[str] = []

    def walk(n) -> None:
        if isinstance(n, list):
            for x in n:
                walk(x)
        elif isinstance(n, dict):
            if n.get("tag") == "code_block":
                for row in (n.get("property") or {}).get("contents") or []:
                    toks = row.get("contents") if isinstance(row, dict) else None
                    if isinstance(toks, list):
                        out.append("".join(str(t.get("content") or "") for t in toks if isinstance(t, dict)).rstrip())
                return
            for v in n.values():
                walk(v)

    if msg.get("msg_type") == "interactive":
        walk(_json_obj(content.get("json_card")) or content)
    else:                                  # text / post: the body is the original
        for t in _strings(content):
            out.extend(ln.rstrip() for ln in t.split("\n"))
    return out


def _subsequence(need: list[str], have: list[str]) -> int:
    """How many of need match in have, in order and count (greedy subsequence)."""
    it = iter(have)
    n = 0
    for x in need:
        for y in it:
            if y == x:
                n += 1
                break
        else:
            break
    return n


def read_back_verbatim(fs, message_ids, body: str) -> str:
    """Read-back of a verbatim relay → ok / missing / deleted / lines-missing:<n> / error:<type>. Gets the raw card by id (`raw_card=True`;
    a normal read-back only gives a preview); for long notifications pass every part id (first + continuations, in order); command lines of the body (inside fences, only trailing space stripped)
    must appear verbatim in the parts' code blocks in the original order and count (a missing line, one duplicate fewer, or two swapped lines all fail). No raise on read failure; verify judges unknown."""
    have: list[str] = []
    for mid in ([message_ids] if isinstance(message_ids, str) else list(message_ids)):
        try:
            m = fs.get_message_raw(mid, raw_card=True)
        except (FeishuError, OSError, ValueError) as e:
            return f"error:{type(e).__name__}"
        if not m:
            return "missing"
        if m.get("deleted"):
            return "deleted"
        have += _rendered_lines(m)
    need = [ln.rstrip() for ln in command_lines(body)]
    miss = len(need) - _subsequence(need, have)
    return f"lines-missing:{miss}" if miss else "ok"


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
