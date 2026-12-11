# -*- coding: utf-8 -*-
""""Revise" loop: the owner taps "改一下" (revise) on a draft card (drafted->revising) and replies with feedback -> identify which draft
-> rewrite per the feedback (title / description by the model; price accepted only if the number is stated in the feedback) -> revising->drafted + new card; the old card is marked as replaced.
Identification is in code: the reply's thread / parent message = the tapped card (draft.revise_card_mid) -> match; otherwise no match (new threads without a link get no fallback; drafts whose old button didn't record a card id ask the owner to tap again).
The model prompt and replies to the owner are Chinese by design."""
from __future__ import annotations

import re

from ..agents.runner import AgentTask, run_agent
from . import draft as D
from . import scrub as S
from .store import Conflict, IdleError, Store



def find_target(store: Store, link_ids: set[str], text: str) -> dict | None:
    """-> the revising draft this message targets, or None. Link mismatch -> not a reply to a draft."""
    rows = store.list("revising")
    link_ids = {x for x in link_ids if x}
    for r in rows:
        if link_ids and (r.get("draft") or {}).get("revise_card_mid") in link_ids:
            return r
    return None


def _num_in(text: str, v) -> bool:
    try:
        n = float(v)
    except (TypeError, ValueError):
        return False
    return any(abs(float(m) - n) < 1e-9 for m in re.findall(r"\d+(?:\.\d+)?", text.replace(",", "")))


def rewrite(item: dict, comment: str, *, runner=run_agent, family_names: tuple[str, ...] = ()) -> dict:
    """-> new draft dict (based on the old one). Model failure / copy fails the privacy gate -> IdleError (state unchanged; owner can reply again)."""
    old = item.get("draft") or {}
    prompt = (
        "你在改一条 Facebook Marketplace 二手广告草稿。当前草稿:\n"
        f"标题:{old.get('title')}\n价格 CAD:{old.get('price_cad')}\n英文描述:{old.get('description_en')}\n中文描述:{old.get('description_zh')}\n"
        f"Alex 的修改意见:{comment}\n"
        '只输出 JSON:{"title":"","description_en":"","description_zh":"","price_cad":数字或null}。'
        "没被要求改的部分原样保留;price_cad 只在意见里明确要改价格时给(必须是意见里写明的数字),否则 null。"
        "⛔ 不写地址 / 电话 / 邮箱 / 家人名 / 取货地点,不夸大。")
    res = runner(AgentTask(name="idle-revise", prompt=S.hide_deal_pickup(prompt, ""), expect="json", required_keys=("title", "description_en", "description_zh"),
                           timeout_sec=300, claude_model="sonnet", priority="interactive"))
    if not res.ok or not isinstance(res.data, dict):
        raise IdleError("模型没改成功,草稿没动,可以再回一次意见")
    d = res.data
    if not all(isinstance(d.get(k), str) and d[k].strip() for k in ("title", "description_en", "description_zh")):
        raise IdleError("模型返回缺字段,草稿没动")
    new = {**old, "title": d["title"].strip()[:D.TITLE_MAX], "description_en": d["description_en"].strip(),
           "description_zh": d["description_zh"].strip(), "template_used": False, **S.pickup_fields(old)}
    new.pop("revise_card_mid", None)
    p = d.get("price_cad")
    if p is not None and _num_in(comment, p) and float(p) > 0:      # price checked in code: the number must appear in the owner's feedback
        new["price_cad"] = int(p) if float(p) == int(float(p)) else round(float(p), 2)
    hits = S.check(f"{new['title']} {new['description_en']} {new['description_zh']}", family_names)
    new["scrub_hits"] = hits
    if hits:
        raise IdleError("改后的文案没过隐私闸(" + "、".join(map(str, hits)) + "),草稿没动")
    return new


def apply(store: Store, item: dict, comment: str, *, runner=run_agent) -> tuple[dict, dict]:
    """revising -> drafted: write new draft -> (new item, new card)."""
    new = rewrite(item, comment, runner=runner)
    row = store.transition(item["id"], "drafted", expect="revising", draft=new)
    return row, D.draft_card(row, new, row.get("research") or {})


def replaced_card(item: dict, old_title: str) -> dict:
    return D.card("✏️ 已被新版替换", "grey", [D.md(f"**{old_title}**\n已按 Alex 的意见改出新草稿({item['id']}),见下方新卡片。")], subtitle=item["id"])


def handle_reply(store: Store | None, ev: dict, *, is_owner: bool, fs, runner=run_agent) -> str | None:
    """Bot entry. -> reply text (handled) or None (not a draft revision; fall through to the normal flow). Only the owner is accepted."""
    if not is_owner or store is None:
        return None
    try:
        item = find_target(store, {ev.get("root_id", ""), ev.get("thread_id", ""), ev.get("parent_id", "")}, ev.get("text", ""))
    except Exception:  # DB unreadable: don't block the normal flow
        return None
    if item is None:
        return None
    old = item.get("draft") or {}
    try:
        row, card = apply(store, item, ev["text"], runner=runner)
    except Conflict:
        return "这条草稿刚被处理过,没再改。"
    except IdleError as e:
        return f"⛔ {e}"
    old_mid = old.get("revise_card_mid")
    if old_mid:
        try:
            fs.update_card(old_mid, replaced_card(row, old.get("title", item["name"])))
        except Exception:  # failing to mark the old card doesn't affect the new draft
            pass
    fs.reply_card(ev["message_id"], card, key=f"idle-rev:{row['id']}:{row['rev']}", in_thread=True)
    return f"已按意见改好({row['id']}),新草稿卡片在上面。"
