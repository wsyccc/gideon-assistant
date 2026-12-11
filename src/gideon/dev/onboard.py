# -*- coding: utf-8 -*-
"""On-demand onboarding: if a capability the owner's request needs is in the expert capability catalog (`catalog`) as
`available` (officially supported, not configured) or `configured` (configured in the system, not yet wired into Gideon), ⛔ never just answer "we don't have that" —
first decide who acts next, then spell out the concrete steps.

All criteria live in code (`plan`), not in an expert LLM deciding whether to install or what to tell the owner (`workflow.code-over-prose`:
what can be decided in code is not left to prompts) — expert sessions (as dispatched by `gateway.say`) have no Bash and cannot install integrations, so this decision
must be made in code before dispatch.

One catalog entry (a row of `catalog.CatalogDb`, see the `catalog` card) maps to the next action:

- `status == "enabled"`: already a Gideon capability; should never reach this path (`gateway.say` already excludes
  `category == "gideon_capability"` when selecting; this is a defensive branch).
- `status == "unsupported"`: officially impossible (no API, or `catalog_collect.py` documents the risk as too high); explain why honestly
  and don't recommend it.
- `status == "configured"`: the target system (HA/Synology/Ubuntu4…) is configured; only the Gideon capability is missing —
  that's gideon-dev's job (new capability + handler + tests + on-target acceptance before enabled), **nothing for the owner to do**.
- `status == "available"`: not configured yet. This version only goes as far as "tell the owner exactly what to do" — actually installing the official integration or
  HACS default repo, writing `secrets.yaml` keys and reading back entities is the next step (`run` doesn't automate that yet; most HA
  integrations require OAuth in the UI, which Gideon can't click through anyway; see `KNOWN_STEPS` and "Known boundaries" in `docs/design/onboard.md`).
  The owner must reply once installed / authorized before the original task continues (outside this `gateway.say` call; currently that relies on
  the owner asking the same thing again).

Bark pushes go through `notify.owner_push` (a registered write capability with request_id and `core.executor.Executor` readback); ⛔ no
separate push path here. Dedup of an unresolved onboarding request uses a local state file (same pattern as `svchealth.py`'s "one push per silent
period"), not request_id idempotency itself (⛔ that would mistake the owner's earlier "not done yet" for still waiting on the same thing;
see `request`).
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..core.executor import Executor

#: HA iot_class → domain (used by `catalog_collect._ha_item` to build requires) is too generic; for well-known integrations where "what to do" isn't clear
#: from it, precise steps are hand-written here (domain = catalog id minus the "<expert prefix>:" part). Currently only Tesla Fleet —
#: it needs an extra "register an app on the developer portal first" step that the generic text would miss.
#: Step text below is read by the owner in Bark / chat replies (Chinese by design).
KNOWN_STEPS: dict[str, str] = {
    "tesla_fleet": (
        "Tesla Fleet 要先去 developer.tesla.com 注册开发者账号、建一个 App 拿 Client ID/Secret"
        "(可能要验证一个你控制的域名),在 HA 设置 → 应用凭据 里登记,再到 设置 → 设备与服务 → "
        "添加集成 → Tesla Fleet 走一遍 OAuth 授权(车不会被这步唤醒多次,但首次授权本身可能唤醒一次,"
        "knowledge/gideon-ha/tesla-no-wake.md)。装好后告诉我「好了」,我接着查电量。"
    ),
}

#: HACS entries in `catalog_collect.collect_ha` all have category "hacs.<kind>" (see `catalog_collect.HACS_KINDS`).
HACS_CATEGORY_PREFIX = "hacs."


@dataclass(frozen=True)
class OnboardPlan:
    item_id: str
    action: str                 # connected / needs_dev / needs_human / unsupported
    summary: str                # one-line status, shared by the owner-facing reply (Chinese) and logs
    bark_title: str = ""        # only when action == needs_human
    bark_body: str = ""         # same: the concrete steps


def plan(item: dict) -> OnboardPlan:
    """Pure function; looks only at the catalog row (the slim fields from `CatalogDb.search()` suffice: id/item/status/category/
    requires; no extra `get()` call). The summaries / Bark texts it builds are owner-facing (Chinese by design)."""
    item_id = item["id"]
    name = item.get("item") or item_id
    status = item.get("status", "available")
    category = item.get("category") or ""
    requires = item.get("requires") or ""
    domain = item_id.partition(":")[2]

    if status == "enabled":
        return OnboardPlan(item_id, "connected", f"{name} 已经是 Gideon 能力。")
    if status == "unsupported":
        return OnboardPlan(item_id, "unsupported",
                            f"{name}:{requires or '官方没有支持的办法,风险太高不建议接'}")
    if status == "configured":
        return OnboardPlan(item_id, "needs_dev",
                            f"{name} 在系统里已经配好了,Gideon 还没把它做成能力——"
                            "这是 gideon-dev 接下来的事(写能力 + 测试 + 实机验收才能启用),不用 Alex 操心。")

    # status == "available": not configured yet; must be installed / configured, so this goes to the owner. ⛔ The text must branch on this entry's own
    # expert — a non-`hacs.*` category doesn't mean "this is an HA integration"; available entries of gideon-nas/gideon-ubuntu/
    # gideon-android/gideon-calendar land here too (otherwise NAS/Ubuntu/phone/calendar entries would be
    # told to go install something in HA).
    expert = item.get("expert") or ""
    steps = KNOWN_STEPS.get(domain)
    if category.startswith(HACS_CATEGORY_PREFIX):
        body = steps or (f"先确认 HACS 商店已经装了;在 HACS 里搜「{name}」装上"
                         f"(HACS 默认库收录的第三方集成,{requires or '装完看它自己的文档还要不要再配 key'})。"
                         "装完告诉我「好了」,我接着查。")
        return OnboardPlan(item_id, "needs_human", f"{name} 是 HACS 第三方集成,还没装。",
                           bark_title=f"Gideon 需要你装一个 HA 集成:{name}", bark_body=body)
    if expert == "gideon-ha":
        body = steps or (f"在 HA 设置 → 设备与服务 → 添加集成,搜「{name}」;要:{requires or '看该集成自己的文档'}。"
                         "配好 / 授权后告诉我「好了」,我接着查。")
        bark_title = f"Gideon 需要你在 HA 里配一个集成:{name}"
    else:
        body = steps or f"{name} 还没配:{requires or '看它自己的文档'}。弄好后告诉我「好了」,我接着查。"
        bark_title = f"Gideon 需要你配一下:{name}"
    return OnboardPlan(item_id, "needs_human", f"{name} 官方支持,但系统里还没配。",
                       bark_title=bark_title, bark_body=body)


@dataclass
class OnboardOutcome:
    item_id: str
    action: str
    summary: str
    detail: str = ""             # concrete steps when action == needs_human (the part spoken to the owner)
    bark_sent: bool = False
    already_asked: bool = False  # the same bark_body was asked before and the owner hasn't said "done" yet


def state_dir() -> Path:
    """`onboard/` under the same state root as the receipt store (`GIDEON_STATE_DIR` → XDG → `~/.local/state/gideon`)."""
    from ..agents.base import state_dir as root
    return root() / "onboard"


def _read(p: Path) -> dict:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def _asked_path(d: Path) -> Path:
    return d / "asked.json"


@contextmanager
def _file_lock(path: Path):
    """On one machine, different processes handling the same item concurrently (two family members asking about the same unconnected thing at once, or a retry overlapping
    the previous round) must not both pass the "not asked yet" check and each push Bark — `fcntl.flock` serializes the whole
    read state → (real executor call) → write state, same pattern as `core.executor.Executor._lock`. Without the lock, switching to a random
    `uuid` request_id reopened the window where "both sides read 'not asked' concurrently and each push with different request_ids" — the old
    deterministic request_id accidentally blocked that via executor idempotency, but also blocked legitimate retries; you can't have both,
    so ordering is now guaranteed by the lock.
    The two-phase window "push just succeeded, process killed before recording it" is handled by pre-writing and
    reusing `rid` in `request()` (see there), not by the lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def request(item: dict, *, executor: Executor, principal_kind: str, principal_id: str,
            d: Path | None = None) -> OnboardOutcome:
    """Compute this entry's onboarding plan; only `action == "needs_human"` actually pushes Bark. Dedup uses a local state file recording "which bark_body
    was last asked for this item_id", not request_id idempotency — an item may first be asked with one version of steps (e.g. before we found out
    Tesla needs a developer account first), and refined steps must be pushable again; a changed version (different `bark_body`) is a new question,
    an unchanged one (owner not done yet, asked the same thing again) isn't re-pushed; the reply just says "still waiting for you". When the action becomes
    something other than needs_human (configured / became unsupported) the record is cleared; switching back to needs_human later is a new question.
    The whole read state → decide → (real executor call) → write state is serialized with `_file_lock` (see there)."""
    p = plan(item)
    d = d or state_dir()
    path = _asked_path(d)
    with _file_lock(d / "asked.lock"):
        state = _read(path)
        entry = state.get(item["id"])
        # ⛔ Entries that aren't dicts (a leftover plain string from an old format, or a value broken for another reason) count as never asked — this format
        # was introduced with this code, so there's no real "upgrade" case, but the state file can be hand-edited / corrupted at any time;
        # validating against the known structure is safer than letting `.get("body")` raise AttributeError.
        if not isinstance(entry, dict):
            entry = None
        if p.action != "needs_human":
            if entry is not None:
                state.pop(item["id"], None)
                _write(path, state)
            return OnboardOutcome(item["id"], p.action, p.summary)
        if entry and entry.get("body") == p.bark_body and entry.get("sent"):
            return OnboardOutcome(item["id"], p.action, p.summary, detail=p.bark_body, already_asked=True)
        # ⛔ Can't use a hash of item_id + bark_body as request_id: then every call for the same unresolved problem computes
        # the same request_id, and the real `core.executor.Executor` is idempotent by request_id — if the previous attempt failed (not accepted,
        # failed before BeforeEffect), the same request_id just replays that failed receipt, ⛔ never rerunning
        # the handler, so "not delivered → not recorded → retry next time" would be defeated by executor idempotency
        # (verified against a real DB). So after a confirmed failure a brand-new rid is needed to actually retry. But fully
        # random rids open another hole: the previous round may have actually pushed successfully and been killed before recording it in `asked.json`
        # — the "intended rid" left no record, so the next call generates a new rid, which the executor sees as a
        # new request and really pushes again. Fix: before calling the executor, persist the intended
        # rid (`"rid": rid`, without a `"sent"` mark); if next time the same `bark_body` still carries this
        # unconfirmed `rid`, reuse it — if the previous call actually succeeded, executor idempotency returns that
        # succeeded receipt, ⛔ no real resend; if it died before reaching the executor, this is its first real call.
        if entry and entry.get("body") == p.bark_body and entry.get("rid"):
            rid = entry["rid"]
        else:
            rid = (f"onboard-{item['id']}-{hashlib.sha256(p.bark_body.encode('utf-8')).hexdigest()[:8]}"
                  f"-{uuid.uuid4().hex[:8]}")
            state[item["id"]] = {"body": p.bark_body, "rid": rid}
            _write(path, state)
        res = executor.execute("notify.owner_push", {"title": p.bark_title, "body": p.bark_body, "category": "onboard"},
                               principal_kind=principal_kind, principal_id=principal_id, request_id=rid)
        # succeeded / unknown both count as "already asked" (as in svchealth: unclear results aren't re-pushed; ⛔ that doesn't mean Bark arrived —
        # whether it arrived is for readback / a person to confirm; this only avoids repeat nagging). Only terminal states "confirmed no side effect" (failed —
        # failed before BeforeEffect; rejected/needs_clarification — never reached the executor, see
        # `core.executor.Executor.execute`; neither writes a receipt row) clear the pending rid and retry with a new one;
        # `running` (process crashed while the handler was really executing; receipt undecided) ⛔ must not be treated as "confirmed failure" —
        # clearing it would generate a new rid, and if that attempt actually succeeded later, the same thing would be pushed twice.
        # Keep pending as is; the next call reuses the same rid and asks the executor for the current result.
        sent = res.status in ("succeeded", "unknown")
        if sent:
            state[item["id"]] = {"body": p.bark_body, "sent": True}
            _write(path, state)
        elif res.status in ("failed", "rejected", "needs_clarification"):
            state.pop(item["id"], None)
            _write(path, state)
        return OnboardOutcome(item["id"], p.action, p.summary, detail=p.bark_body, bark_sent=sent)


def narrate(outcome: OnboardOutcome) -> str:
    """`request()` result → a Chinese sentence spoken directly to the owner (user-facing, Chinese by design). The push is only a backup channel — this text is the reply itself,
    ⛔ so it must not just say "pushed" without the steps, in case Bark didn't arrive or the owner is waiting for the answer right now."""
    if outcome.action in ("connected", "needs_dev", "unsupported"):
        return outcome.summary
    if outcome.already_asked:
        return f"{outcome.summary}之前已经告诉过该怎么配,还在等弄好——弄好后说一声,我再查一次。\n{outcome.detail}"
    tail = "已经推送提醒了。" if outcome.bark_sent else "推送没发出去,这段请直接转告:"
    return f"{outcome.summary}{tail}\n{outcome.detail}"
