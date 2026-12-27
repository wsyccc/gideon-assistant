# -*- coding: utf-8 -*-
"""`bin/gideon say '<text>'`: the upgraded concierge entry. A family member says one sentence; we first query the
expert capability catalog (`gideon.dev.catalog`) for candidate experts, then let the unified agent entry
(`gideon.agents.runner.run_agent`, Qwen -> Codex -> Claude) pick exactly one of those candidates. If one is picked,
we start that expert's session with the same machinery as `bin/gideon-dev ask` (`gideon.dev.ask.ask`) and relay its
answer verbatim. If none can be picked (no candidates, or the model rejects them all) no session is dispatched;
instead the same unified entry produces a direct reply and suggests opening a backlog item or adding an expert.

The flow is graph `say` (nodes in this file, flowchart in `docs/design/say.md`): identify → search catalog → route →
clarify candidates / onboard / dispatch expert / fallback model; each terminal node produces a `SayResult`. No checkpointer (one question, one answer;
replay protection for the onboarding push is in the executor).

Not the same as `gideon ask` (`gateway/agent.py`): that path only invokes `enabled` capabilities (Qwen picks a
tool, the executor runs it). This path dispatches an *expert session* (which may read docs, inspect connectors and
give a judgment), aiming for a sensible plain answer even when no ready-made capability exists.

Decisions are code; only two steps go to a model (registered in `config/agent_uses.toml`, see
`docs/design/agent-use-registry.md`): (1) which candidate expert to pick (the candidate set comes from the catalog
search, not the model; an id outside it counts as no pick); (2) when there are no candidates or none fits, answer
the sentence directly with a suggestion. Both go through `run_agent`, never claude/codex directly.
Expert sessions get no Bash: they have no message_id/request_id and bypass the executor's idempotency / receipts /
read-back, so they get no tool that can run commands. Live data comes from `live_snapshots`: read-only registered
capabilities hit by the candidates are queried once in code via `core.executor.Executor` and put into the prompt.

User-facing reply texts and the LLM prompts below are Chinese by design (the family speaks Chinese).
"""
from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypedDict

from .. import config as C
from ..adapters import flowgraph as FG
from ..agents.runner import AgentResult, AgentTask, run_agent as _run_agent
from ..core import identity
from ..core.executor import Executor
from ..core.store import Store
from ..dev import ask as ASK
from ..dev import backlogdb as BD
from ..dev import catalog as CT
from ..dev import catalog_aliases as AL
from ..dev import onboard as OB
from ..hostid import HostUnknown
from ..timeutil import home_tz

#: Max catalog search rows (only the top N rows used to derive candidate experts; never shown to the user).
SEARCH_LIMIT = 40
#: Max candidate experts fed to the routing model (too many makes the choice harder). Do not set it too tight:
#: with only noise hits (n-gram weight 0) many experts tie on (score, status) and ties are cut alphabetically, so a
#: tight cap systematically drops experts late in the alphabet (e.g. gideon-ubuntu) regardless of relevance.
MAX_CANDIDATES = 12
#: Max catalog hits per candidate included in the prompt (some evidence for the model, not a full summary).
HITS_PER_CANDIDATE = 3
WEEKDAYS = "一二三四五六日"  # Chinese weekday names for the prompts
#: Sentinel for "db not passed" (distinguishes explicit None = no catalog from "use the real default db").
_DEFAULT_DB = object()
#: Tool whitelist for dispatched sessions. say tasks have no message_id/request_id and bypass the executor's
#: idempotency / receipts / read-back, and a prompt telling the expert not to act is not enforcement. So no Bash at
#: all, not even a `bin/gideon run:*` pattern: an expert could invent a `--request-id` to run a write capability or
#: add `--dev`/`--anywhere` to bypass verification / placement. Live data comes from `live_snapshots` (pure code via
#: `core.executor.Executor`), not from handing the agent a shell.
DISPATCH_TOOLS = "Read,Grep,Glob"


@dataclass
class SayResult:
    ok: bool
    text: str
    expert: str = ""                       # expert dispatched; "" = none (direct reply)
    # "" / identity / no_candidate / catalog_unavailable / no_match / invalid_route / route_unavailable /
    # dispatch_failed / fallback_unavailable
    degraded: str = ""
    candidates: tuple[str, ...] = field(default_factory=tuple)
    ask_path: Path | None = None           # ASK.AskResult.path, only when a session was dispatched
    route_summary: str = ""                # attempts summary of the routing run_agent (diagnostics)
    reply_summary: str = ""                # attempts summary of the fallback-reply run_agent (diagnostics)


def _ngrams(raw: str, sizes: tuple[int, ...] = (2, 3)) -> list[str]:
    """Extra search terms for a natural sentence: n-grams of contiguous Chinese character runs.

    `catalog_aliases.expand` was designed for pre-tokenized calls like `bin/gideon catalog search <term...>`;
    it splits on whitespace, and a Chinese sentence has none, so the whole sentence becomes one term that matches
    nothing via ILIKE. Catalog summary words are mostly 2-3 characters, so a sliding-window n-gram will hit them."""
    out: list[str] = []
    for run in re.findall(r"[一-鿿]+", raw):
        for n in sizes:
            out += [run[i:i + n] for i in range(len(run) - n + 1)]
    return out


def search_terms(text: str) -> list[tuple[str, int]]:
    """Routing search terms: `catalog_aliases.expand` (brand / concept aliases; do not reinvent) plus the
    sentence's n-grams at weight 0. Weight-0 terms only widen recall and **do not affect ranking**: giving them
    real weight let generic bigrams match boilerplate in many catalog rows and outscore the truly relevant row.
    `search()`'s WHERE clause ignores weight, so weight-0 terms still pull rows in; ranking comes from the
    weighted `expand()` terms, with `catalog.CatalogDb.search`'s status tie-break (enabled first)."""
    weight = dict(AL.expand(text))
    for g in _ngrams(text):
        weight.setdefault(g, 0)
    return sorted(weight.items())


def candidate_experts(db, text: str, *, limit: int = SEARCH_LIMIT,
                       max_candidates: int = MAX_CANDIDATES) -> list[tuple[str, list[dict]]]:
    """Derive candidate experts from catalog search, preserving `search` order (score / status); at most
    `HITS_PER_CANDIDATE` hits each. `per_expert` is passed to `search()` because entry counts are very uneven
    (`gideon-ha` has thousands, others dozens): without a per-expert quota the biggest expert fills `limit` and small
    relevant experts never make the list. db None (no catalog) -> empty list, not an error (empty candidates is a
    valid outcome; see `say()`). Query errors (`backlogdb.DbError`) are NOT swallowed here: they propagate so `say()`
    reports `catalog_unavailable` rather than pretending no expert exists."""
    if db is None:
        return []
    rows = db.search(search_terms(text), limit=limit, per_expert=HITS_PER_CANDIDATE)
    order: list[str] = []
    by_expert: dict[str, list[dict]] = {}
    for r in rows:
        e = r["expert"]
        if e not in by_expert:
            by_expert[e] = []
            order.append(e)
        if len(by_expert[e]) < HITS_PER_CANDIDATE:
            by_expert[e].append(r)
    return [(e, by_expert[e]) for e in order[:max_candidates]]


def _route_prompt(speaker: str, now: datetime, text: str, cands: list[tuple[str, list[dict]]]) -> str:
    # Routing prompt (Chinese, matching the Chinese user input).
    lines = [f"你是 Gideon 管家的路由判断模块。现在是 {now:%Y-%m-%d %H:%M} 星期{WEEKDAYS[now.weekday()]}。",
             f"{speaker} 说了这句话:{text!r}",
             "下面是专家能力全景库搜出来的候选专家(只能从里面选一个最合适处理这句话的,或者说都不合适):"]
    for i, (expert, items) in enumerate(cands, 1):
        hits = "; ".join(f"{it['id']}({it['item']}:{it.get('summary', '')})" for it in items)
        lines.append(f"{i}. {expert} —— 命中:{hits}")
    lines.append('只输出一个 JSON 对象,不要有多余文字:{"expert": "<上面某个候选的 id,或者 none>", '
                 '"reason": "一句话说明"}')
    return "\n".join(lines)


def live_snapshots(reg: C.Registry, hits: list[dict], *, principal_kind: str, principal_id: str,
                    executor: Executor | None = None) -> list[tuple[str, dict]]:
    """For candidate hits that are `enabled` read-only capabilities with no required params, query the current
    state once in code via the executor, instead of giving the expert session Bash. Queries run as the principal
    `say()` actually authenticated (not the CLI's default `cli:<local user>`, which would attribute the spouse's
    question to the owner). Catalog capability rows have id `<prefix>cap_<capability id>` and
    `category="gideon_capability"` (from `catalog_collect._capability_items`; the "cap_" substring alone is not
    enough). Skipped: wrong category / unknown capability / mismatched `expert` / not enabled / not a read / has
    required params (cannot be filled safely). A single failing capability is skipped too and never breaks `say()`."""
    ex = executor
    if ex is None:
        ex = Executor(reg, Store())
        ex.recover()
    out: list[tuple[str, dict]] = []
    for it in hits:
        # A "cap_" substring is not enough (any collector could produce one); `category == "gideon_capability"`
        # is the marker set by `_capability_items()`. Also check `expert` matches the capability's registered
        # expert, so a stale / misattributed row cannot inject unrelated results into the prompt.
        if it.get("category") != "gideon_capability":
            continue
        raw_id = it.get("id", "")
        cap_id = raw_id.split("cap_", 1)[1] if "cap_" in raw_id else ""
        cap = reg.capability(cap_id) if cap_id else None
        if not cap or cap.expert != it.get("expert") or not cap.enabled or cap.kind != "read" \
                or any(p.required for p in cap.params):
            continue
        try:
            res = ex.execute(cap.id, {}, principal_kind=principal_kind, principal_id=principal_id)
        except Exception:  # noqa: BLE001 - prefetch is best-effort; must not break say()
            continue
        if res.status == "succeeded":
            out.append((cap.id, res.as_dict()))
    return out


def onboard_pool(hits: list[dict]) -> list[dict]:
    """Hits of the picked expert that are in the catalog but not yet Gideon capabilities. Non-empty -> go through
    on-demand onboarding (`onboard.py`) instead of a read-only expert Q&A. If any hit is already a capability
    (`category == "gideon_capability"`, same marker as `live_snapshots`) return empty: `live_snapshots` can answer.

    Remaining hits are those whose `status` is available / configured / unsupported (things `onboard.plan` can
    judge). Prefer non-HACS entries (category not starting with `hacs.`): the question is usually "is it officially
    supported"; otherwise use all. Do **not** re-rank by `onboard.KNOWN_STEPS`: search order can be imprecise (a
    brand word hits several integrations) and overriding it could pick the wrong integration. `KNOWN_STEPS` is only
    used by `onboard.plan()` for the finally chosen entry.

    The pool may have 0 / 1 / many entries: 0 -> read-only Q&A; 1 -> `onboard.request()`; many -> the ranking cannot
    tell which one was meant, so `say()` asks for clarification instead of guessing and firing a notification
    (a side effect that cannot be undone)."""
    if any(h.get("category") == "gideon_capability" for h in hits):
        return []
    todo = [h for h in hits if h.get("status") in ("available", "configured", "unsupported")]
    official = [h for h in todo if not str(h.get("category") or "").startswith(OB.HACS_CATEGORY_PREFIX)]
    return official or todo


def onboard_request(reg: C.Registry, item: dict, *, principal_kind: str, principal_id: str,
                    executor: Executor | None = None) -> OB.OnboardOutcome:
    """Default wiring for `onboard.request()`: like `live_snapshots`, build an executor on the spot if none is
    passed (same `reg`, receipts in the default `Store()`)."""
    ex = executor
    if ex is None:
        ex = Executor(reg, Store())
        ex.recover()
    return OB.request(item, executor=ex, principal_kind=principal_kind, principal_id=principal_id)


#: Size budget per snapshot; over budget -> omit the whole snapshot. Never truncate: half a JSON array reads as
#: "nothing more", leading the model to wrong conclusions like "no events", which is worse than no data.
SNAPSHOT_BUDGET_CHARS = 4000


def _render_snapshot(cap_id: str, data: dict) -> str:
    blob = json.dumps(data, ensure_ascii=False, default=str)
    if len(blob) > SNAPSHOT_BUDGET_CHARS:  # note text goes into the Chinese prompt
        return (f"- {cap_id}: (结果有 {len(blob)} 字,超过能安全带进这轮提示词的上限,没有收进来——"
                f"需要细节的话说明具体要查哪一部分)")
    return f"- {cap_id}: {blob}"


def _expert_task(speaker: str, text: str, snapshots: list[tuple[str, dict]]) -> str:
    # Expert-session task prompt (Chinese; the answer is relayed to the family).
    lines = [f"{speaker} 问:{text}", "",
             "这是日常管家转来的一句话提问,不是开发任务;用简短口语中文直接说结果或判断,"
             "除非确实需要 Alex 决定什么,不用列步骤或建议改代码。你只能读文件,没有任何能执行命令的"
             "工具(没有 Bash);以下是这次能拿到的全部实时信息。"]
    if snapshots:
        lines.append("")
        lines.append("已经帮你查好这些已登记能力的实时结果(不用再跑一遍,也没有工具能再跑一遍)。"
                     "每条结果里的 receipt.params 就是这次实际查询用的参数(比如日期范围)——它只覆盖那个"
                     "范围,⛔ 别假设它覆盖了这句话问的整个范围;问题超出这个范围就如实说看不到那部分:")
        for cap_id, data in snapshots:
            lines.append(_render_snapshot(cap_id, data))
    else:
        lines.append("")
        lines.append("这一轮没有能自动查到的实时数据,只能凭已知信息回答;需要更准的数据就说清楚该查哪个"
                     "能力,⛔ 别瞪眼猜一个数字出来。")
    lines.append("")
    lines.append("如果这句话其实是要改什么东西(日历、HA、文件……),说清楚该用哪个已登记的能力去做"
                 "(带 request_id 和读回),不用假装自己做了。")
    return "\n".join(lines)


#: Candidates existed but none was confirmed (model said none fits / invented an id / routing model unavailable).
#: Distinct from "no candidates": the catalog did find plausible directions, we just could not pick one.
ROUTE_FAILED_REASONS = ("no_match", "invalid_route", "route_unavailable")


def _fallback_prompt(speaker: str, now: datetime, text: str, tried: tuple[str, ...], reason: str) -> str:
    # Three distinct facts must not be conflated: (1) catalog searched, truly no candidates; (2) catalog
    # unavailable this time, so whether an expert exists is unknown; (3) candidates found but none confirmed
    # (model rejected all / invented an id / routing model down) - not "no expert".
    if reason == "catalog_unavailable":
        context = "专家能力全景库这次查不到(库连不上 / 配置有问题),没法判断该交给哪个专家处理——这不是" \
                  "说没有专家能做这件事,只是这一轮没查到。"
    elif reason in ROUTE_FAILED_REASONS and tried:
        context = (f"专家能力全景库查到了几个看起来沾边的方向(候选:{'、'.join(tried)}),但这一轮没能"
                   "确定该交给哪一个处理——这不是说没有专家能做,只是没 confirm 清楚。")
    else:
        context = "这句话在专家能力全景库里没找到足够合适的专家来办。"
    return (f"你是 Gideon,Alex 家的私人管家。现在是 {now:%Y-%m-%d %H:%M} 星期{WEEKDAYS[now.weekday()]}。\n"
            f"{speaker} 说:{text!r}\n{context}\n"
            "请用简短中文口语直接回答这句话本身(超出你的常识范围就如实说不知道,不要编);"
            "最后另起一行,提一句建议——如果是真没有合适的专家,建议让 gideon-dev 开一条排期或者新增一个"
            "专家来接这类问题;如果是全景库这次查不到 / 没能确定该选哪个候选,建议等一会儿再问一次,"
            "⛔ 别说成没人能做。")


def route(text: str, *, cands: list[tuple[str, list[dict]]], speaker: str, now: datetime,
          run_agent: Callable[[AgentTask], AgentResult]) -> tuple[str, str, AgentResult]:
    """-> (picked expert id or ""; degraded reason, "" when picked; the run_agent result).
    The answer is accepted only within the `cands` ids plus {"none"}; any other id counts as no pick. "Pick only
    from candidates" is enforced in code, not by prompt."""
    task = AgentTask(name="say-route", prompt=_route_prompt(speaker, now, text, cands),
                     expect="json", required_keys=("expert",), tools="none")
    res = run_agent(task)
    if not res.ok or not res.data:
        return "", "route_unavailable", res
    picked = str(res.data.get("expert") or "").strip()
    valid = {e for e, _ in cands}
    if picked in valid:
        return picked, "", res
    return "", ("no_match" if picked == "none" else "invalid_route"), res


# ---------------------------------------------------------------- graph `say`

FLOW = "say"


@dataclass
class SayTurn:
    """State of one sentence flowing through the graph: the first part is the input of `say()`, the rest is filled in by nodes. Live object, never checkpointed."""
    text: str
    principal_kind: str
    principal_id: str
    reg: C.Registry
    db: Any
    now: datetime | None
    run_agent: Callable[[AgentTask], AgentResult]
    ask_fn: Callable[..., ASK.AskResult]
    live_snapshots_fn: Callable[..., list]
    onboard_fn: Callable[..., OB.OnboardOutcome]
    speaker: Any = None
    cands: list = field(default_factory=list)
    reason: str = ""                  # why no expert was picked (degraded)
    expert: str = ""
    route_summary: str = ""
    hits: list = field(default_factory=list)
    pool: list = field(default_factory=list)     # candidates not yet onboarded as capabilities (onboard_pool)
    snaps: list = field(default_factory=list)
    out: SayResult | None = None

    @property
    def cand_ids(self) -> tuple[str, ...]:
        return tuple(e for e, _ in self.cands)

    def result(self, ok: bool, text: str, **kw) -> None:
        """Outcomes after an expert was picked (all carry expert / candidates / route summary)."""
        self.out = SayResult(ok, text, expert=self.expert, candidates=self.cand_ids, route_summary=self.route_summary, **kw)


class State(TypedDict, total=False):
    turn: SayTurn
    verdict: str


def identify(state: State) -> dict:
    turn = state["turn"]
    try:
        turn.speaker = identity.actor_for_principal(turn.reg, turn.principal_kind, turn.principal_id)
    except identity.IdentityError as e:
        turn.out = SayResult(False, f"抱歉,我认不出你的身份({e})。", degraded="identity")
        return {"verdict": "denied"}
    turn.now = turn.now or datetime.now(home_tz())
    return {"verdict": "ok"}


def search_catalog(state: State) -> dict:
    """Search the capability catalog for candidate experts."""
    turn = state["turn"]
    try:
        # A catalog query error (db unreachable, config/backlog.toml unreadable or malformed, wrong field types,
        # load_db() cannot identify this host) is not "no matching expert"; report them separately so an
        # infrastructure fault is never presented as "nobody can do this".
        db = CT.load_db()[0] if turn.db is _DEFAULT_DB else turn.db
        if db is None:
            # No catalog configured (no config/backlog.toml, or store=file): nothing was actually searched,
            # so this must not be reported as no_candidate.
            turn.cands, turn.reason = [], "catalog_unavailable"
        else:
            turn.cands, turn.reason = candidate_experts(db, turn.text), "no_candidate"
    except (BD.DbError, HostUnknown, tomllib.TOMLDecodeError, ValueError, TypeError, OSError):
        turn.cands, turn.reason = [], "catalog_unavailable"
    return {"verdict": "candidates" if turn.cands else "none"}


def pick_expert(state: State) -> dict:
    """The model only picks one of the candidates (`route`)."""
    turn = state["turn"]
    turn.expert, turn.reason, res = route(turn.text, cands=turn.cands, speaker=turn.speaker.name, now=turn.now,
                                          run_agent=turn.run_agent)
    turn.route_summary = res.summary()
    return {"verdict": "expert" if turn.expert else "none"}


def triage(state: State) -> dict:
    """Expert picked: on-demand onboarding. If hits include catalog entries that are not capabilities yet, decide in code who
    acts next (notify the owner with concrete steps / tell gideon-dev a capability is missing) via `onboard.plan` (see
    `docs/design/onboard.md`) instead of a Bash-less expert session guessing."""
    turn = state["turn"]
    turn.hits = dict(turn.cands).get(turn.expert, [])
    turn.pool = onboard_pool(turn.hits)
    if len(turn.pool) > 1:
        return {"verdict": "ambiguous"}
    return {"verdict": "onboard" if turn.pool else "ask"}


def ask_which(state: State) -> dict:
    """Ranking cannot tell which one was meant: do not guess and fire a notification (an irreversible side effect:
    appending "maybe you meant another" afterwards cannot undo it); ask first and leave the executor untouched this round."""
    turn = state["turn"]
    names = "、".join(h.get("item", h["id"]) for h in turn.pool)
    turn.result(True, f"全景库里查到好几个还没接的候选:{names}——你问的是哪一个?说清楚一点我再接着查。",
                degraded="onboard_ambiguous")
    return {}


def onboard_item(state: State) -> dict:
    turn = state["turn"]
    todo = turn.pool[0]
    try:
        outcome = turn.onboard_fn(turn.reg, todo, principal_kind=turn.principal_kind, principal_id=turn.principal_id)
    except Exception as e:  # noqa: BLE001 - wiring problem; must not crash say(),
                             # report it like a dispatch failure.
        turn.result(False, f"判断 {todo.get('item', todo['id'])} 该怎么接时出了问题:{e}", degraded="dispatch_failed")
        return {}
    turn.result(True, OB.narrate(outcome), degraded=f"onboard_{outcome.action}")
    return {}


def snapshot(state: State) -> dict:
    """Query the current state of already-onboarded read-only capabilities among the hits (`live_snapshots`)."""
    turn = state["turn"]
    try:
        turn.snaps = turn.live_snapshots_fn(turn.reg, turn.hits, principal_kind=turn.principal_kind,
                                            principal_id=turn.principal_id)
    except Exception:  # noqa: BLE001 - prefetch is best-effort; a bug in Store init or an
        turn.snaps = []      # injected implementation must not crash the whole Q&A
    return {}


def ask_expert(state: State) -> dict:
    """Start a read-only expert session and relay its answer verbatim."""
    turn = state["turn"]
    try:
        r = turn.ask_fn(turn.expert, _expert_task(turn.speaker.name, turn.text, turn.snaps), tools=DISPATCH_TOOLS)
    except TypeError as e:
        # ask_fn is injectable; a signature mismatch must not crash say(): treat it as a dispatch failure,
        # same reporting path as ask_fn returning ok=False.
        turn.result(False, f"派发给 {turn.expert} 时出了问题:{e}", degraded="dispatch_failed")
        return {}
    if r.ok:
        turn.result(True, r.text, ask_path=r.path)
    else:
        turn.result(False, f"已经判断要交给 {turn.expert},但那次专家会话没有应好:{r.detail}", degraded="dispatch_failed")
    return {}


def fallback_reply(state: State) -> dict:
    """No expert picked: the model answers from general knowledge and suggests next steps; say so honestly if the model is unavailable too."""
    turn = state["turn"]
    reason, cand_ids = turn.reason, turn.cand_ids
    fb = turn.run_agent(AgentTask(name="say-fallback",
                                  prompt=_fallback_prompt(turn.speaker.name, turn.now, turn.text, cand_ids, reason),
                                  expect="text", tools="none"))
    if fb.ok and fb.text.strip():
        turn.out = SayResult(True, fb.text.strip(), degraded=reason, candidates=cand_ids,
                             route_summary=turn.route_summary, reply_summary=fb.summary())
        return {}
    # This failure text may claim "no matching expert" only for reason=no_candidate (searched, truly none);
    # catalog_unavailable means we never searched; route failures mean candidates existed but none was confirmed.
    if reason == "catalog_unavailable":
        why = "专家能力全景库这次查不到"
    elif reason in ROUTE_FAILED_REASONS and cand_ids:
        why = f"查到了几个看起来沾边的候选({'、'.join(cand_ids)}),但没能确定该交给哪个"
    else:
        why = "这句话没有对应的专家"
    turn.out = SayResult(False, f"{why},模型暂时也不可用,没法给出回复——可以等模型恢复,"
                                "或者告诉 gideon-dev 这类问题该怎么接。", degraded="fallback_unavailable",
                         candidates=cand_ids, route_summary=turn.route_summary, reply_summary=fb.summary())
    return {}


def by_verdict(state: State) -> str:
    """The node's verdict is the edge to take."""
    return state["verdict"]


NODES = {"identify": identify, "search_catalog": search_catalog, "pick_expert": pick_expert, "triage": triage,
         "ask_which": ask_which, "onboard_item": onboard_item, "snapshot": snapshot, "ask_expert": ask_expert,
         "fallback_reply": fallback_reply}


def build():
    return FG.build(
        State, NODES, entry="identify", name=FLOW,
        edges=[("snapshot", "ask_expert"), ("ask_which", FG.END), ("onboard_item", FG.END), ("ask_expert", FG.END),
               ("fallback_reply", FG.END)],
        branches={
            "identify": (by_verdict, {"ok": "search_catalog", "denied": FG.END}),
            "search_catalog": (by_verdict, {"candidates": "pick_expert", "none": "fallback_reply"}),
            "pick_expert": (by_verdict, {"expert": "triage", "none": "fallback_reply"}),
            "triage": (by_verdict, {"ambiguous": "ask_which", "onboard": "onboard_item", "ask": "snapshot"}),
        })


APP = build()


def say(text: str, *, principal_kind: str, principal_id: str, reg: C.Registry | None = None, db=_DEFAULT_DB,
        now: datetime | None = None, run_agent: Callable[[AgentTask], AgentResult] = _run_agent,
        ask_fn: Callable[..., ASK.AskResult] = ASK.ask,
        live_snapshots_fn: Callable[..., list[tuple[str, dict]]] = live_snapshots,
        onboard_fn: Callable[..., OB.OnboardOutcome] = onboard_request) -> SayResult:
    turn = SayTurn(text=text, principal_kind=principal_kind, principal_id=principal_id, reg=reg or C.registry(), db=db,
                   now=now, run_agent=run_agent, ask_fn=ask_fn, live_snapshots_fn=live_snapshots_fn, onboard_fn=onboard_fn)
    APP.invoke({"turn": turn})
    return turn.out
