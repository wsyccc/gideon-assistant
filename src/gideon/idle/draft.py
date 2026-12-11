# -*- coding: utf-8 -*-
"""Listing draft: title / description written by the model (English first, with Chinese), **price, condition, pickup method, images and category decided by code**;
copy passes the privacy gate (scrub); a hit or model failure -> code template. The draft card has two buttons "同意 / 改一下" (approve / revise); state lives in the DB.
Model prompts, owner-facing cards, toasts and the DraftError text are Chinese by design."""
from __future__ import annotations

from ..agents.runner import AgentTask, run_agent
from . import scrub as S
from .store import Conflict, Store

MAX_IMAGES = 10
TITLE_MAX = 100


def md(content: str) -> dict:
    return {"tag": "div", "text": {"tag": "lark_md", "content": content or " "}}


def card(title: str, template: str, els: list[dict], subtitle: str = "") -> dict:
    """Cards with buttons must use the legacy structure (config + header + elements); schema 2.0 rejects action tags (Feishu returns 230099 on real sends)."""
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title[:60]}, "template": template},
            "elements": els}


ACTIONS = {"approve": ("approved", "drafted"), "revise": ("revising", "drafted")}


class DraftError(Exception):
    pass


def template(item: dict, ident: dict) -> tuple[str, str, str]:
    name = " ".join(str(ident.get(k, "")).strip() for k in ("brand", "model") if ident.get(k)).strip() or item["name"]
    cond = item.get("condition") or "used"
    return (f"{name} - {cond}"[:TITLE_MAX], f"{name}. Condition: {cond}.",
            f"{name},成色:{cond}。照片为实物。")


def _model_text(item: dict, research: dict, runner) -> tuple[str, str, str] | None:
    ident = research.get("identified", {})
    prompt = (
        "给 Facebook Marketplace 写一条二手出售广告文案。物品:" f"{ident.get('brand', '')} {ident.get('model', '')}(用户说:{item['name']})。"
        f"成色:{item.get('condition') or 'used'}。备注:{item.get('notes') or '无'}。\n"
        '只输出 JSON:{"title":"英文标题≤90字符","description_en":"简洁英文描述","description_zh":"对应中文简述"}。\n'
        "不写价格、地址、电话、邮箱、家人名或取货地点。" + S.COPY_STYLE)
    res = runner(AgentTask(name="idle-draft", prompt=S.hide_deal_pickup(prompt, ""), expect="json", required_keys=("title", "description_en", "description_zh"),
                           timeout_sec=300, claude_model="sonnet", priority="background"))
    if not res.ok or not isinstance(res.data, dict):
        return None
    d = res.data
    if not all(isinstance(d.get(k), str) and d[k].strip() for k in ("title", "description_en", "description_zh")):
        return None
    return d["title"].strip()[:TITLE_MAX], d["description_en"].strip(), d["description_zh"].strip()


def build(item: dict, research: dict, images: list[str], *, runner=run_agent, family_names: tuple[str, ...] = ()) -> dict:
    sug = research.get("suggestion") or {}
    if not sug.get("ok"):
        raise DraftError("调研没给出可信建议价(" + str(sug.get("basis", "无调研")) + "),先补调研或让 Alex 定价")
    ident = research.get("identified", {})
    txt = _model_text(item, research, runner)
    used_template = txt is None
    if txt is not None:
        hits = S.check(" ".join(txt), family_names)
        if hits or any(S.missing_information(t) for t in txt):
            txt, used_template = None, True
    title, en, zh = txt or template(item, ident)
    title, en, zh = (S.hide_deal_pickup(t, "") for t in (title, en, zh))
    return {"title": title, "price_cad": sug["list_cad"], "price_range_cad": [sug["low_cad"], sug["high_cad"]],
            "floor_cad": sug["floor_cad"], "description_en": en, "description_zh": zh,
            "category": str(ident.get("category") or "Other")[:60], "condition": item.get("condition") or "Used",
            **S.pickup_fields(), "images": list(images)[:MAX_IMAGES],
            "template_used": used_template, "scrub_hits": S.check(f"{title} {en} {zh}", family_names)}


def draft_card(item: dict, d: dict, research: dict) -> dict:
    sug = research.get("suggestion", {})
    srcs = "\n".join(f"· [{c['source']}] {c['price']:g} {c['currency']} ≈ C${c['price_cad']:.0f} — {c['url']}"
                     for c in research.get("comps", [])[:12]) or "(无)"
    fx = item.get("fx") or {}
    orig = (f"{item['orig_price']:g} {item['orig_currency']} ≈ C${item['orig_cad']:.0f}"
            if item.get("orig_price") is not None and item.get("orig_cad") is not None else "未登记")
    els = [md(f"**{d['title']}**\n**C${d['price_cad']}**(调研区间 {d['price_range_cad'][0]}–{d['price_range_cad'][1]};"
              f"底价 C${d['floor_cad']}〔仅你可见,不进广告〕)"),
           md(f"**类别** {d['category']}  **成色** {d['condition']}\n**取货** {S.pickup_line(d)}"),
           md(f"**Description**\n{d['description_en']}\n\n{d['description_zh']}"),
           md(f"**选用的图** {len(d['images'])} 张" + (":" + "、".join(d["images"][:MAX_IMAGES]) if d["images"] else "(没有放图,发布前补)")),
           md(f"草稿编号 {item['id']}")]
    if d.get("template_used"):
        els.append(md("⚠️ 文案用了代码模板(模型失败或文案过不了隐私闸)"))
    els.append({"tag": "hr"})
    els.append(md(f"**定价依据与来源**\n{sug.get('basis', '')}\n原价 {orig};汇率 "
                     + (f"1 {fx['src']} = {fx['rate']} CAD({fx.get('date', '')},{fx.get('source', '')})" if fx.get("rate") else "(原价已是 CAD / 未登记)")
                     + "\n" + "\n".join("⚠ " + w for w in sug.get("warnings", [])) + f"\n{srcs}"))
    base = {"idle": item["id"]}
    actions = [{"tag": "button", "type": "default", "text": {"tag": "plain_text", "content": "✏️ 改一下"},
                "value": {**base, "act": "revise"}}]
    if d.get("pickup_en") and d["pickup_en"] != S.pickup_line(d):
        els.append(md("取货地点已更新。点「改一下」并回复出新版，再同意发布。"))
    else:
        actions.insert(0, {"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": "✅ 同意"},
                           "value": {**base, "act": "approve"}})
    els.append({"tag": "action", "actions": actions})
    for el in els:
        if el.get("tag") == "div" and el.get("text", {}).get("tag") == "lark_md":
            el["text"]["content"] = S.hide_deal_pickup(el["text"]["content"])
    return card(S.hide_deal_pickup(f"闲置广告草稿:{item['name']}")[:60], "blue", els, subtitle=item["id"])


def result_card(item: dict, d: dict, status: str) -> dict:
    head = {"approved": ("✅ 已同意:交 Muse 审一遍再发布", "green"), "revising": ("✏️ 要改:回复要改哪里", "orange")}[status]
    title = S.hide_deal_pickup(d.get("title", item["name"]))
    return card(head[0], head[1], [md(f"**{title}**  C${d.get('price_cad', '')}\n状态:{status}({item['id']})")], subtitle=item["id"])


def handle_action(store: Store, value: dict, *, is_owner: bool, message_id: str = "") -> tuple[dict, dict | None]:
    """Card button -> (toast response, replacement card or None). Owner only; status must still be drafted (repeat tap / expired -> notice, nothing written)."""
    iid, act = str(value.get("idle", "")), str(value.get("act", ""))
    if act.startswith("pub_"):               # publishing-stage card buttons
        from . import publish as P
        return P.handle_action(store, value, is_owner=is_owner)
    if act.startswith("ask_"):               # confirmation-request buttons for Muse decisions
        from . import buyers as B
        return B.handle_action(store, value, is_owner=is_owner)
    if not is_owner:
        return {"toast": {"type": "error", "content": "无权限:只有 Alex 能审广告"}}, None
    if act not in ACTIONS:
        return {"toast": {"type": "error", "content": "未知操作"}}, None
    to, frm = ACTIONS[act]
    extra = {}
    if act == "revise" and message_id:      # record the tapped card id: the owner's later feedback in that card's thread is matched to this draft by it
        try:
            cur = store.get(iid)
        except Exception:  # unreadable: don't record; matching falls back to "the only revising draft"
            cur = None
        if cur and cur.get("draft"):
            extra["draft"] = {**cur["draft"], "revise_card_mid": message_id}
    try:
        rev = None
        if act == "approve":
            cur = store.get(iid)
            if cur and cur["status"] == frm:
                d = cur.get("draft") or {}
                if d.get("pickup_en") and d["pickup_en"] != S.pickup_line(d):
                    return {"toast": {"type": "info", "content": "取货地点已更新，请点「改一下」并回复出新版"}}, None
                rev = cur["rev"]
        row = store.transition(iid, to, expect=frm, expect_rev=rev, **extra)
    except Conflict:
        return {"toast": {"type": "info", "content": "这条草稿已处理过或已失效,不会重复操作"}}, None
    except Exception as e:  # e.g. DB unreachable: report honestly, never pretend success
        return {"toast": {"type": "error", "content": f"没记成功:{type(e).__name__}"}}, None
    return {"toast": {"type": "success", "content": "已记录"}}, result_card(row, row.get("draft") or {}, to)
