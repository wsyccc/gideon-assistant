# -*- coding: utf-8 -*-
"""Consequential writes of the public MCP owner profile (send email / calendar add-edit-delete / backlog add-drop): the gateway only sends a system-bot button card,
and it really happens only after Alex taps 「确认执行」. Guide docs/design/public-mcp-profiles.md, consequential writes.

Graph `mcp-confirm` (thread = `mcp-confirm:<task id>`, NAS PG checkpointer): check (tool / args / capability, find which entry would change, dev-session dry-run)
→ generic decision node `decidegraph` (record → send → wait → recheck → execute → result card).
- capability `mcpgw.confirm_request` (write): start the graph, send the card, return the task id; no side effect besides sending the card.
- capability `mcpgw.confirm_status` (read): task id → waiting / done / cancelled / expired / unknown.
- button → `bot.handle_card_action` → `handle_action`: Alex only; re-checked at tap time: entry not killed, initiating client not revoked, not expired,
  target unchanged (calendar event / backlog item). Execution goes through the executor as the tapping Alex, with a stable request_id.
- The "which entry" shown on the card is looked up by code from uid / item id, never from the client's description; args are shown verbatim as plain text (client text
  is not rendered as Markdown); too long = refuse to send, never truncate."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .. import decidegraph as DG
from ..timeutil import home_tz
from . import tools as T

log = logging.getLogger(__name__)

FLOW = "mcp-confirm"
BUTTON_KEY = "mcpconfirm"
CHOICES = (DG.Choice("do", "确认执行", "primary"), DG.Choice("skip", "取消"))
NOTIFY_CATEGORY = "mcpgw.alert"      # same inbox: system bot DM to Alex
TTL = 24 * 3600                      # same as other confirm cards (cards needing a tap expire after 1 day); email cards don't expire
NO_EXPIRY = ("gmail.send",)
PARAMS_MAX = 5000                    # the card must hold it verbatim; over = refuse (no truncation: deciding without the tail = deciding on partial content)
CARD_PIECE = 1800                    # characters per plain_text block

#: tool → card title (plain words); Chinese by design: card text the owner reads
TITLES = {"send_email": "发邮件", "calendar_create": "加日历", "calendar_create_recurring": "加重复日历",
          "calendar_update": "改日历", "calendar_delete": "删日历", "calendar_delete_series": "删整个重复日历",
          "calendar_cancel_occurrence": "取消重复日历里的一次", "calendar_move_occurrence": "挪重复日历里的一次",
          "backlog_add": "新增开发排期", "backlog_drop": "撤开发排期"}
LABELS = {"to": "收件人", "cc": "抄送", "subject": "主题", "body": "正文", "title": "标题", "date": "日期", "start": "开始",
          "end": "结束", "duration_min": "时长(分钟)", "location": "地点", "notes": "备注", "all_day": "全天",
          "rrule": "重复规则", "until": "到哪天", "uid": "事件号", "occurrence": "哪一次", "scope": "改哪些",
          "new_start": "新开始", "new_end": "新结束", "kind": "类型", "priority": "优先级", "expert": "归谁做",
          "acceptance": "验收", "id": "排期号", "text": "原因"}
CALENDAR_UID_TOOLS = ("calendar_update", "calendar_delete", "calendar_delete_series", "calendar_cancel_occurrence",
                      "calendar_move_occurrence")


def task_id_for(request_id: str) -> str:
    return "mc-" + hashlib.sha256(request_id.encode()).hexdigest()[:12]


def _digest(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:12]


class Refused(Exception):
    """No card this time (bad args / target not found); the message goes back to the caller."""


def prepare(tool: str, args: Any, reg, today: date) -> tuple[dict, dict]:
    """→ (tool args, capability args). Never trust the caller: the tool must be of the confirm class, args re-validated against the schema, then normalized per capability
    registration (relative dates fixed to absolute now: the card shows exactly the date)."""
    from ..core.params import normalize, to_jsonable
    spec = T.TOOLS.get(tool)
    if not spec or spec.get("tier") != T.CONFIRM or T.blocked(tool):
        raise Refused(f"{str(tool)[:40]} is not a tool that needs confirmation")
    clean, bad = T.validate(tool, args)
    if clean is None:
        raise Refused(bad)
    cap = reg.capability(spec["cap"])
    if cap is None or not cap.enabled:
        raise Refused(f"capability {spec['cap']} is not enabled")
    raw = T.cap_params(tool, clean)
    if tool == "calendar_delete_series":
        raw["title"] = "(looked up)"                      # the title the capability needs is looked up before sending (cap_params_at_send), never from the client
    params, prob = normalize(cap, raw, today=today, tz=home_tz())
    if prob:
        raise Refused(f"bad args: missing {prob.missing} / {prob.invalid}")
    params = to_jsonable(params)
    if len(json.dumps(params, ensure_ascii=False)) > PARAMS_MAX:
        raise Refused(f"content over {PARAMS_MAX} characters does not fit on the confirm card (not truncating); please shorten it")
    if tool == "calendar_update" and not any(k in clean for k in ("title", "location", "notes", "start", "end")):
        raise Refused("no field to change (give at least one of title / location / notes / start / end)")
    if tool == "send_email":
        from ..connectors.gmail_send import _check
        try:
            _check(params)
        except Exception as e:  # BeforeEffectError: recipient / subject invalid
            raise Refused(str(e)[:200]) from None
    return clean, params


# ---------------------------------------------------------------- which entry would change (looked up now, identified on the card + version)

def _occurrence(text: str) -> datetime:
    try:
        d = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise Refused(f"occurrence is not a time: {text[:40]}") from None
    return d.astimezone(home_tz()) if d.tzinfo else d.replace(tzinfo=home_tz())


def _same_start(event: dict, occurrence: str) -> bool:
    start = str(event.get("start", ""))
    if len(occurrence) == 10:                                # all-day event: start is a bare date
        return len(start) == 10 and start == occurrence
    return len(start) > 10 and _occurrence(start) == _occurrence(occurrence)


def _moved(event: dict) -> bool:
    """Whether this is an instance whose time was changed: recurrence_id (original start) differs from the current start. All-day compares dates."""
    rid, start = str(event.get("recurrence_id") or ""), str(event.get("start", ""))
    if not rid:
        return False
    try:
        if len(start) == 10:
            return rid.replace("-", "")[:8] != start.replace("-", "")
        return _occurrence(rid) != _occurrence(start)
    except Refused:
        return True                                          # unrecognized = treat as moved (never guess)


def _occurrence_problem(tool: str, args: dict, event: dict) -> str:
    """The connector locates by occurrence as "original start time" and deletes a whole series by the one-off test: in these mismatches no card is sent."""
    one = tool in ("calendar_cancel_occurrence", "calendar_move_occurrence") or (
        tool == "calendar_update" and args.get("scope") != "series")
    if tool == "calendar_delete" and event.get("recurrence_id"):
        return "this is an occurrence of a recurring event and cannot be deleted as a one-off (cancel the occurrence / delete the series)"
    if one and _moved(event):
        return "this occurrence's time was changed before, so the current time would hit a different one; ask Elsa to change it, or edit it in the calendar"
    if event.get("all_day") and (tool == "calendar_move_occurrence" or (one and tool == "calendar_update")):
        return "single-occurrence edits of all-day recurring events are not supported yet; ask Elsa, or edit it in the calendar"
    return ""


def target_of(tool: str, args: dict, read: Callable[[str, dict], dict]) -> tuple[list[tuple[str, str]], str]:
    """Tools that change / delete existing things → ([(label, current value)] shown on the card, fingerprint); others → ([], "").
    The fingerprint comes from the write side's source of truth: calendar = ETag of that iCloud resource (any change to the series changes it; HA expansion lags),
    backlog = the whole record. read("calendar", {uid, when}) → {events, etag}; read("backlog", {id}) → the record. Raises if unreadable."""
    if tool in CALENDAR_UID_TOOLS:
        when = _occurrence(args["occurrence"])
        got = read("calendar", {"uid": args["uid"], "when": when})
        same = [e for e in got.get("events") or [] if e.get("uid") == args["uid"]]
        e = next((x for x in same if _same_start(x, args["occurrence"])), None)
        if e is None:                                        # never substitute another occurrence of the same day: card and actual target would differ
            starts = "、".join(str(x.get("start", "")) for x in same[:5])
            raise Refused(f"no event with this uid starting at {args['occurrence']} on {when.date()}" +
                          (f" (start times that exist: {starts})" if starts else "; first confirm uid and start time with calendar_events"))
        why = _occurrence_problem(tool, args, {**e, "recurrence_id": e.get("recurrence_id") or ("series" if got.get("recurring") else "")}
                                  if tool == "calendar_delete" else e)
        if why:
            raise Refused(why)
        title = got.get("title") if tool == "calendar_delete_series" and got.get("title") else e.get("summary", "")
        new_day = str(args.get("start", ""))[:10]
        if tool == "calendar_update" and args.get("scope") == "series" and got.get("recurring") and new_day and \
                new_day != args["occurrence"][:10]:          # a series change only applies clock time and duration; the new date on the card would not happen
            raise Refused("changing a whole series only changes the clock time, cannot change the date; the date of start must equal that of occurrence")
        out = [("现在的标题", str(title)), ("现在的时间", f"{e.get('start', '')} – {e.get('end', '')}")]
        if e.get("location"):
            out.append(("现在的地点", str(e["location"])))
        if tool == "calendar_delete_series":
            out.append(("注意", "整个系列都会删掉,不只这一次"))
        if tool == "calendar_move_occurrence":
            out.append(("注意", "这一次若单独改过标题 / 地点 / 备注,挪时间后会变回系列原样"))
        return out, _digest([got.get("etag"), e])
    if tool == "backlog_drop":
        it = read("backlog", {"id": args["id"]})
        return [("排期", f"{it.get('title', '')}"), ("现在状态", str(it.get("status", "")))], _digest(it)
    return [], ""


def cap_params_at_send(tool: str, params: dict, target: list) -> dict:
    """Deleting a whole series needs the exact title (the connector's second lock): use the looked-up title, never the client's."""
    if tool == "calendar_delete_series":
        return {**params, "title": dict(target)["现在的标题"]}
    return params


# ---------------------------------------------------------------- card

def _plain(label: str, value: str) -> list[dict]:
    pieces = [value[i:i + CARD_PIECE] for i in range(0, len(value), CARD_PIECE)] or [""]
    return [{"tag": "div", "text": {"tag": "plain_text", "content": (f"{label}:\n" if i == 0 else "") + p}}
            for i, p in enumerate(pieces)]


def _rows(rec: dict) -> list[dict]:
    els: list[dict] = []
    if rec.get("tool") == "backlog_add":
        els += _plain("注意", "查重认出是同一件事时,会把内容并进已有那条排期(它可能正在做),不另建")
    for label, value in rec.get("target") or []:
        els += _plain(label, value)
    for k, v in (rec.get("params") or {}).items():
        if k == "title" and rec.get("tool") == "calendar_delete_series":
            continue                                        # 「现在的标题」 already written
        els += _plain(LABELS.get(k, k), v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))
    return els


def _card(title: str, color: str, elements: list) -> dict:
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title[:60]}, "template": color}, "elements": elements}


def confirm_card(rec: dict, buttons: list[dict], note: str = "") -> dict:
    who = rec.get("client_name") or "未知应用"
    els = _plain("来自", f"公网 MCP 客户端「{who}」(本人档)要你确认;不是你让它做的就点取消") + _rows(rec)
    if note:
        els += _plain("说明", note)
    els.append({"tag": "action", "actions": buttons})
    life = "不过期" if rec.get("cap") in NO_EXPIRY else f"{TTL // 3600} 小时内可点"
    els.append({"tag": "note", "elements": [{"tag": "plain_text", "content": f"点「确认执行」才会做;{life}。任务号 {rec.get('ask', '')}"}]})
    return _card(f"待确认:{TITLES.get(rec.get('tool', ''), rec.get('tool', ''))}", "orange", els)


def outcome_of(rec: dict) -> tuple[str, str]:
    """Thread values → (status, detail); status words = the set task_result returns to clients."""
    state, choice, status, detail = rec.get("state", ""), rec.get("choice", ""), rec.get("status", ""), rec.get("detail") or ""
    if state in ("sending", "pending"):
        return "waiting_for_confirmation", ""
    if state in ("claimed", "pushing"):
        return "running", ""
    if state == "rejected":
        return "not_sent", detail
    if choice == "skip" and status == "succeeded":
        return "cancelled", ""
    if status == "succeeded":
        return "succeeded", detail
    if status in ("skipped", "stale"):
        return "not_executed", detail
    return "unknown", detail


def result_card(rec: dict) -> dict:
    status, detail = outcome_of(rec)
    head, color = {"succeeded": ("✅ 已完成", "green"), "cancelled": ("已取消(没有执行)", "grey"),
                   "not_executed": ("⚠️ 没有执行", "yellow")}.get(status, ("⚠️ 结果不明(别重复执行)", "yellow"))
    els = _rows(rec)
    if detail:
        els += _plain("结果", detail[:600])
    return _card(f"{head}:{TITLES.get(rec.get('tool', ''), '')}", color, els)


# ---------------------------------------------------------------- graph

class State(DG.DecideState, total=False):
    tool: str
    cap: str
    args: dict
    params: dict
    target: list
    client: str
    client_name: str
    family: str              # which grant initiated it (revoke / replay-revoke work by family)
    fp: str                  # fingerprint of the target
    created: float
    real: bool


@dataclass
class Hooks:
    """Hooks of this flow (one instance per call). read(capability, args) → result; run(capability, args, request_id) → executor Outcome."""
    ctx: Any = None
    channel: Any = None                  # (Lark client, recipient); None = fetch alex_target() now
    read: Callable | None = None
    run: Callable | None = None
    patcher: Callable | None = None
    gate: Any = None                     # gateway state (kill flag / client registry); None = read State() now
    receipt: Callable | None = None      # request_id → executor receipt or None; None = read the local Store
    now: Callable = time.time
    send_called: bool = False
    flow: str = FLOW
    button_key: str = BUTTON_KEY
    choices: tuple = CHOICES

    # ---- check node ----
    def check(self, s: State) -> dict:
        try:
            today = datetime.fromtimestamp(self.now(), home_tz()).date()
            args, params = prepare(s.get("tool", ""), s.get("args"), self.ctx.registry, today)
            target, fp = target_of(s["tool"], args, self.read)
            params = cap_params_at_send(s["tool"], params, target)
            _session_guard(self.ctx, f"{s['tool']}", bool(s.get("real")))
        except Refused as e:
            return {"state": "refused", "detail": str(e)}
        except Exception as e:  # deliberate broad catch — target lookup failed = no card sent yet
            return {"state": "refused", "detail": f"cannot read the entry to change ({type(e).__name__}), no card sent"}
        return {"cap": T.TOOLS[s["tool"]]["cap"], "args": args, "params": params, "target": target,
                "fp": fp, "version": _digest([params, target, fp]), "detail": ""}

    # ---- hooks of the generic decision node ----
    def card(self, s: dict, buttons: list[dict], note: str) -> dict:
        return confirm_card(s, buttons, note)

    def result_card(self, s: dict) -> dict:
        return result_card(s)

    def send(self, s: dict, card: dict) -> str:
        from ..connectors.feishu import FeishuError
        try:
            fs, tg = self.channel or alex_target()
        except Exception as e:  # cannot get key / recipient: nothing sent yet
            raise DG.SendRejected(f"system bot cannot send: {type(e).__name__}") from None
        self.send_called = True
        try:
            r = fs.send_card(tg.receive_id, card, key=f"{FLOW}:{s['ask']}", id_type=tg.id_type)
        except FeishuError as e:
            if getattr(e, "api", False):
                raise DG.SendRejected(f"Lark rejected the confirm card: {e}") from None
            raise
        return (r or {}).get("message_id") or ""

    def patch(self, message_id: str, card: dict) -> None:
        if not self.patcher or self.patcher(message_id, card) is False:
            raise RuntimeError("card update failed")

    def recheck(self, s: dict) -> tuple[str, str]:
        """Checked only after 「确认执行」: entry open, initiator not revoked, not expired, target unchanged. 「取消」 is not checked."""
        if s.get("choice") != "do":
            return "ok", ""
        if s.get("target"):
            rows, fp = target_of(s["tool"], s["args"], self.read)
            if fp != s.get("fp") or [list(x) for x in rows] != [list(x) for x in s["target"]]:
                return "changed", "要动的那条在发卡后变过了,没执行;要做请重新让它发一张"
        gate = self.gate or _gate()   # these go last: the remote read above takes seconds, closing the entry meanwhile must still stop it
        if gate.killed():
            return "closed", "公网入口已经关闭,这张卡作废,没执行"
        if s.get("client") and gate.client(s["client"]) is None:
            return "closed", "发起它的应用授权已经收回,这张卡作废,没执行"
        if s.get("family") and not gate.family_alive(s["family"]):
            return "closed", "发起它的那次授权已经失效,这张卡作废,没执行"
        if s.get("cap") not in NO_EXPIRY and self.now() - float(s.get("created") or 0) > TTL:
            return "closed", f"卡发出超过 {TTL // 3600} 小时,已过期,没执行"
        return "ok", ""

    def _receipt(self, rid: str):
        if self.receipt is not None:
            return self.receipt(rid)
        from ..core.store import Store
        return Store().get(rid)

    def execute(self, s: dict) -> tuple[str, str]:
        """Only reached after claim → pushing; a re-entry (process died) uses the same request_id and the executor replays the receipt (no rerun)."""
        if s.get("choice") != "do":
            return "succeeded", ""
        if self._receipt(s["request_id"]) is None:   # not in the executor yet (normal first run / process died before start): re-check before starting
            try:
                verdict, why = self.recheck(s)
            except Exception as e:  # deliberate broad catch — not in the executor yet: record failed-before-effect, never "unknown"
                return "failed", f"读不了要改的那条({type(e).__name__}),这次没执行"
            if verdict != "ok":
                return {"changed": "stale", "closed": "skipped"}.get(verdict, "failed"), why
        out = self.run(s["cap"], s["params"], s["request_id"])
        status, msg = out.status, out.message or ""
        if status == "succeeded":
            res = getattr(getattr(out, "receipt", None), "result", None) or {}
            msg = " ".join(f"{k}={res[k]}" for k in ("id", "uid", "message_id", "message") if res.get(k))
        return ("unknown" if status == "running" else status), msg[:600]


_SPEC = Hooks()


def check_route(s: State) -> str:
    return "refused" if s.get("state") == "refused" else "ok"


def build(hooks: Hooks, cp: Any):
    from ..adapters import flowgraph as FG
    d = DG.Decide(hooks)
    return FG.build(State, {"check": hooks.check, **d.nodes()}, entry="check", edges=d.edges(FG.END),
                    branches={"check": (check_route, {"ok": "record", "refused": FG.END}), **d.branches(FG.END)},
                    checkpointer=cp, name=FLOW)


def alex_target():
    """→ (system bot client, Alex's recipient). Reads config only, sends nothing."""
    from .. import notifycat, notifyfeishu as NF
    from ..config import registry
    table = notifycat.load()
    cat = table.categories[NOTIFY_CATEGORY]
    bot = table.bots[cat.bot]
    return NF.default_fs_for(bot), NF.targets_for(cat, bot, registry(), only=("alex",))[0]


def _session_guard(ctx, preview: str, real: bool) -> None:
    """Dev sessions don't really send cards by default (like notify.owner_push); real=true allows at most 2 per session."""
    from ..core.executor import DISPATCH_SESSION_ENV
    sid = os.environ.get(DISPATCH_SESSION_ENV)
    if not sid:
        return
    if not real:
        raise Refused(f"dry-run (dev sessions don't send confirm cards by default): would send {preview}; add real=true to really test (max 2 per session)")
    store = getattr(ctx, "store", None)
    if store is not None:
        since = datetime.fromtimestamp(time.time() - 30 * 86400, timezone.utc).isoformat(timespec="seconds")
        if store.count_attempts(T.CONFIRM_CAP, sid, since_iso=since) >= 2:
            raise Refused("this dev session already sent 2 real confirm cards; no more allowed")
        store.mark_attempt(T.CONFIRM_CAP, sid)


def _gate():
    """Gateway state (kill flag, client registry): the gateway and the Lark bot are both on server and read the same one."""
    from .state import State
    return State()


def _checkpoints(ctx) -> DG.Checkpoints:
    return getattr(ctx, "mcp_confirm_checkpoints", None) or DG.default_checkpoints


def _series_facts(ics_text: str) -> dict:
    """The iCloud resource itself: whether recurring (HA expansion misses some: RDATE-only series have no recurrence_id), master title (the series-delete title lock uses it)."""
    from ..connectors import ics as I
    cal = I.parse(ics_text)
    recurring = any(e.get(k) is not None for e in cal.events() for k in ("RRULE", "RDATE", "RECURRENCE-ID"))
    summary = I.master(cal).get("SUMMARY")
    return {"recurring": recurring, "title": summary.value if summary is not None else ""}


def _reader(ctx) -> Callable[[str, dict], dict]:
    """Look up the target: call the connector directly (not via calendar.events: a failed read starts model diagnosis + push; here unreadable just means don't proceed)."""
    def read(what: str, params: dict) -> dict:
        fake = getattr(ctx, "mcp_confirm_read", None)
        if fake:
            return fake(what, params)
        if what == "calendar":
            from ..connectors import calendar as Cal
            from ..connectors import calendar_write as W
            start = datetime.combine(params["when"].date(), datetime.min.time(), tzinfo=home_tz())
            events = Cal.read_range(ctx, start, start + timedelta(days=1), "family")
            res = W._find_series(ctx, params["uid"], params["when"])
            return {"events": events, "etag": res["etag"], **_series_facts(res["ics"])}
        from dataclasses import asdict

        from ..connectors.coord import _bl
        return asdict(_bl(ctx).get(params["id"]))
    return read


def _click_ctx():
    """Context (read-only) for looking up the target in the button callback."""
    from ..config import registry
    from ..core.executor import Context
    from ..core.store import Store
    return Context(registry=registry(), actor="alex", principal="mcp:owner", request_id=f"mcp-confirm-read-{time.time_ns()}",
                   store=Store())


# ---------------------------------------------------------------- capabilities

def request(params: dict, ctx) -> dict:
    """Capability mcpgw.confirm_request: start the graph, send the confirm card → {task_id, message_id}. No side effect besides sending the card."""
    from ..adapters import flowgraph as FG
    from ..connectors._remote import RemoteOutcomeUnknown
    from ..core.executor import BeforeEffectError
    try:
        args = json.loads(params.get("args") or "{}")
    except ValueError:
        raise BeforeEffectError("args is not JSON") from None
    if not str(getattr(ctx, "principal", "")).startswith("mcp:"):   # no chat / CLI path around the profiles and card limits
        raise BeforeEffectError("only for the public MCP gateway; in chat use the corresponding write capability directly")
    rid = ctx.request_id
    ask = task_id_for(rid)
    client = str(params.get("client") or "")
    name = ""
    if client:
        gate = getattr(ctx, "mcp_confirm_gate", None) or _gate()
        name = str((gate.client(client) or {}).get("name") or "")
    init = {"ask": ask, "tool": str(params.get("tool") or ""), "args": args, "client": client, "client_name": name,
            "family": str(params.get("family") or ""), "created": time.time(), "real": bool(params.get("real"))}
    hooks = Hooks(ctx=ctx, channel=getattr(ctx, "mcp_confirm_target", None), read=_reader(ctx))
    try:
        with _checkpoints(ctx)(FLOW) as cp:
            try:
                r = FG.run_thread(build(hooks, cp), FLOW, ask, init)
            except Exception as e:  # deliberate broad catch — error before the card = not sent; after = unknown
                if hooks.send_called:
                    raise RemoteOutcomeUnknown(f"graph failed after sending the confirm card, outcome unknown: {type(e).__name__}") from None
                log.warning("confirmation %s did not run: %s: %s", ask, type(e).__name__, str(e)[:300])
                raise BeforeEffectError(f"confirm graph did not run (no card sent): {type(e).__name__}") from None
            v = r.values
            if v.get("state") in ("refused", "rejected"):
                try:
                    DG.drop_thread(cp, FLOW, ask, r.checkpoint_id)
                except Exception as e:  # deliberate broad catch — failing to delete the thread doesn't change "not sent"
                    log.warning("confirmation %s: deleting the thread after refusal failed: %s", ask, type(e).__name__)
                raise BeforeEffectError(v.get("detail") or "no card sent")
    except FG.FlowError as e:
        log.warning("confirmation %s: checkpointer unavailable: %s", ask, str(e)[:300])
        raise BeforeEffectError("confirm graph checkpointer unavailable (no card sent)") from None
    if v.get("sent") == "unknown" and not v.get("message_id"):
        raise RemoteOutcomeUnknown(f"confirm card send outcome unknown: {v.get('detail') or ''}")
    return {"task_id": ask, "message_id": v.get("message_id", "")}


def load(task: str, checkpoints: DG.Checkpoints | None = None) -> dict | None:
    with (checkpoints or DG.default_checkpoints)(FLOW) as cp:
        snap, v = DG.peek(build(Hooks(), cp), FLOW, task)
    return None if snap.created_at is None else v


def verify_request(params: dict, result: dict, ctx) -> tuple[bool, dict]:
    """Thread snapshot message_id matches + the message exists when read back by id."""
    mid = result.get("message_id") or ""
    try:
        rec = load(result.get("task_id") or "", _checkpoints(ctx)) or {}
    except Exception as e:  # deliberate broad catch — unreadable snapshot: not a successful read-back
        rec = {"state": f"error:{type(e).__name__}"}
    on_disk = bool(mid) and rec.get("message_id") == mid
    try:
        fs, _tg = getattr(ctx, "mcp_confirm_target", None) or alex_target()
        m = fs.get_message_raw(mid)
        seen = "ok" if (m and not m.get("deleted") and m.get("message_id", mid) == mid) else "missing"
    except Exception as e:
        seen = f"error:{type(e).__name__}"
    return on_disk and seen == "ok", {"task_id": result.get("task_id"), "message_id": mid, "readback": seen}


def status(params: dict, ctx) -> dict:
    """Capability mcpgw.confirm_status: task id → current step. If the write graph queued a later read-back, the executor receipt's latest verdict wins."""
    from ..core.executor import BeforeEffectError
    task = str(params.get("task_id") or "")
    rec = load(task, _checkpoints(ctx))
    if rec is None:
        raise BeforeEffectError(f"no such task id: {task[:20]}")
    state, detail = outcome_of(rec)
    if state in ("unknown", "running") and ctx.store is not None and rec.get("request_id"):
        got = ctx.store.get(rec["request_id"])
        if got is not None and got.status == "succeeded":
            state, detail = "succeeded", "a later read-back confirmed it is done"
    created = float(rec.get("created") or 0)
    if state == "waiting_for_confirmation" and not rec.get("message_id") and (rec.get("sent") == "unknown" or time.time() - created > 120):
        state, detail = "unknown", f"confirm card send outcome unknown, it may not have reached the owner; don't just retry, first ask the owner whether it arrived."
    if state == "waiting_for_confirmation" and rec.get("cap") not in NO_EXPIRY and time.time() - float(rec.get("created") or 0) > TTL:
        state, detail = "expired", "not tapped within the time limit; not executed"
    return {"task_id": task, "status": state, "action": TITLES.get(rec.get("tool", ""), rec.get("tool", "")), "detail": detail}


# ---------------------------------------------------------------- buttons

TOASTS = {"bad": ("warning", "不认识的按钮"), "legacy": ("warning", "这张卡已失效,没执行"),
          "missing": ("warning", "这张卡对应的确认单找不到了,没执行"),
          "mismatch": ("warning", "这张卡对应的确认单找不到了,没执行"), "dup-event": ("info", "这次点击已经处理过了")}


def _toast(kind: str, text: str) -> dict:
    return {"toast": {"type": kind, "content": text}}


def handle_action(value: dict, *, is_owner: bool, message_id: str, run, patch=None, event_id: str = "",
                  checkpoints: DG.Checkpoints | None = None, gate=None, now=time.time, read=None):
    """Button callback → (callback response dict, job or None). run(capability, args, request_id) → executor Outcome (the executor is built in the worker thread).
    Alex only; reads a snapshot synchronously for the toast; resuming that one interrupt in job is the claim (double taps / redelivery: only the first counts)."""
    if not str(value.get(BUTTON_KEY) or "") or value.get("choice") not in {c.key for c in CHOICES}:
        return _toast(*TOASTS["bad"]), None
    if not is_owner:
        return _toast("error", "无权限:只有 Alex 能确认"), None

    ask, cps = str(value[BUTTON_KEY]), checkpoints or DG.default_checkpoints
    hooks = Hooks(read=read or (lambda what, args: _reader(_click_ctx())(what, args)), run=run, patcher=patch, gate=gate, now=now)
    try:
        with cps(FLOW) as cp:
            c = DG.judge_click(hooks, build(hooks, cp), value, message_id=message_id, event_id=event_id)
    except Exception as e:  # deliberate broad catch — DB unreachable: don't execute this time
        return _toast("error", f"确认单读不了({type(e).__name__}),这次没执行"), None
    if c.verdict in TOASTS:
        return _toast(*TOASTS[c.verdict]), None
    if c.verdict == "error":
        return _toast("error", f"确认单读不了({c.values.get('error')}),这次没执行"), None
    if c.verdict == "handled":
        return _toast("info", "已经处理过了"), None

    def job() -> None:
        try:
            with cps(FLOW) as cp:
                DG.resume(hooks, build(hooks, cp), ask, c, value, message_id=message_id, event_id=event_id)
        except Exception as e:  # deliberate broad catch — background thread: log, card unchanged, Alex can tap again
            log.warning("confirmation %s: processing error: %s: %s", ask, type(e).__name__, str(e)[:200])
    if c.verdict == "continue" and not c.values.get("choice"):
        return _toast("info", "卡片还在发送收尾,这次没执行;过几秒再点一次"), job
    if c.verdict == "continue":
        return _toast("info", "上次的点击还没落结果,接着处理…"), job
    return _toast("info", "执行中…" if value["choice"] == "do" else "正在取消…"), job
