# -*- coding: utf-8 -*-
"""Read view of the model panel: one row per level, one per feature. Design doc docs/design/model-panel.md. Shared by the CLI and the (later) HA interface.

Feature list = `config/agent_uses.toml` (call-site registry, new features appear automatically; missing Chinese name / level → red test) + dev sessions not going through run_agent (`BUILTIN`).
Pure assembly: order / models are read from the settings and the tier table each time, this module stores no value.
"""
from __future__ import annotations

from pathlib import Path

from . import modelprefs as MP

#: features not using run_agent and absent from the registry (dev sessions), attached by level; labels below are Chinese by design (panel Alex reads)
BUILTIN: dict[str, tuple[str, ...]] = {"dev": ("派活开发会话",), "ops": ("只读排查会话", "问领域专家的会话")}
SOURCE_DEFAULT, SOURCE_CHANGED, SOURCE_EXCEPTION = "默认", "改过", "例外"
SOURCE_IDLE = "改过(号全停用,暂按默认)"      # matches actual calls (`modelprefs.override`)


def _engines(order, tier: str, table: dict) -> list[dict]:
    out = []
    for engine in order:
        t = table.get(f"{engine}.{tier}") or table.get(f"{engine}.default")
        model = t.model if t else ""
        out.append({"engine": engine, "label": MP.ENGINE_LABELS.get(engine, engine), "tier": f"{engine}.{tier}",
                    "model": "本地网关默认" if engine == "qwen" else model, "effort": "" if engine == "qwen" or not t else t.effort})
    return out


def features(root: Path) -> list:
    from ..dev import agentuse
    return agentuse.load_uses(root)


def build(root: Path | None = None, *, prefs: MP.ModelPrefs | None = None, now: float | None = None) -> dict:
    """→ {source, levels:[…], features:[…]}. `source` = order read from db / cache / default."""
    from ..config import REPO_ROOT
    root = root or REPO_ROOT
    prefs = prefs or MP.ModelPrefs(root)
    overrides = prefs.orders()
    table = prefs.tiers.table()
    uses = features(root)
    levels, order_of = [], {}
    for lv in MP.LEVELS.values():
        changed = MP.pick(lv.id, overrides)
        usable = bool(changed) and MP.any_usable(changed)
        order = changed if usable else MP.default_order(lv.id, now)
        source = SOURCE_CHANGED if usable else SOURCE_IDLE if changed else SOURCE_DEFAULT
        order_of[lv.id] = (order, source)
        levels.append({"id": lv.id, "label": lv.label, "editable": lv.editable, "note": lv.note, "source": source,
                       "choices": list(lv.engines), "engines": _engines(order, lv.tier, table),
                       "features": [u.label for u in uses if u.level == lv.id] + list(BUILTIN.get(lv.id, ()))})
    rows = []
    for u in uses:
        lv = MP.LEVELS.get(u.level)
        if lv is None:
            continue
        order, source = (u.order, SOURCE_EXCEPTION) if u.order else order_of[lv.id]
        rows.append({"label": u.label, "level": lv.label, "source": source,
                     "engines": _engines(order, u.tier or lv.tier, table)})
    for level, names in BUILTIN.items():
        order, source = order_of[level]
        rows += [{"label": n, "level": MP.LEVELS[level].label, "source": source,
                  "engines": _engines(order, MP.LEVELS[level].tier, table)} for n in names]
    return {"source": prefs.source, "levels": levels, "features": rows}


def _chain_text(engines: list[dict]) -> str:
    return " → ".join(e["label"] + (f"({e['model']}{' ' + e['effort'] if e['effort'] else ''})" if e["model"] else "")
                      for e in engines)


def render(view: dict) -> str:
    """Text version for people (plain Chinese, nothing internal beyond level ids; ids only at the start of level rows for the CLI)."""
    out = [f"顺序读自:{ {'db': '群晖', 'cache': '本机缓存', 'default': '仓内默认'}.get(view['source'], view['source']) }", "", "== 档位 =="]
    for lv in view["levels"]:
        out.append(f"[{lv['id']}] {lv['label']}({lv['source']}{';' + lv['note'] if lv['note'] else ''})")
        out.append(f"    {_chain_text(lv['engines'])}")
    out += ["", "== 功能 =="]
    out += [f"{f['label']} | {f['level']} | {f['source']} | {_chain_text(f['engines'])}" for f in view["features"]]
    return "\n".join(out)
