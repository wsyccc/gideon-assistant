# -*- coding: utf-8 -*-
"""Tool definitions + strict parameter validation + result filtering. ⛔ Allow-lists live in config/mcp_gateway.toml (one per client); this only defines "which tools can be named".
One tool = one executor capability; if the capability isn't enabled → the tool is invisible to every client (not in tools/list, treated as nonexistent by tools/call).
Parameters: extra keys always rejected, strict types (bool isn't int), ranges / enums / lengths locked by the schemas here; free text may not contain control characters."""
from __future__ import annotations

import re

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f  ‪-‮⁦-⁩]")
ROOMS = ["bedroom", "mia", "master_bathroom", "kitchen", "living_room", "working_room", "laundry", "closet", "second_bathroom"]

#: name → {cap, desc, write, props{name: schema}, required[], expose[] (only these keys pass through in results)}
TOOLS: dict[str, dict] = {
    "ac_set_temperature": {
        "cap": "ha.climate_set", "write": True, "desc": "Set the home air-conditioner target temperature (18-26 C).",
        "props": {"temp_c": {"type": "integer", "minimum": 18, "maximum": 26}}, "required": ["temp_c"],
        "expose": ["ok", "temp_c"],
    },
    "curtain": {
        "cap": "ha.cover_set", "write": True, "desc": "Open or close the living-room curtains.",
        "props": {"action": {"type": "string", "enum": ["open", "close"]}}, "required": ["action"],
        "expose": ["ok", "action"],
    },
    "announce": {
        "cap": "ha.say_room", "write": True, "desc": "Speak a short message through the speaker of a room (or where someone is).",
        "props": {"text": {"type": "string", "minLength": 1, "maxLength": 120}, "room": {"type": "string", "enum": ROOMS}},
        "required": ["text"], "expose": ["ok", "room"],
    },
    "check_floor": {
        "cap": "idle.floor_check", "write": False, "desc": "Does an offer (CAD) meet the owner's floor price for a listing? Answers only yes/no.",
        "props": {"item_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{3,40}$"},
                  "offer_cad": {"type": "number", "minimum": 0, "maximum": 1000000}},
        "required": ["item_id", "offer_cad"], "expose": ["satisfied"],
    },
    "scrub_outbound": {
        "cap": "idle.scrub_text", "write": False,
        "desc": "Check an outgoing draft before sending. Only for a private meetup approved in an OWNER DECISION, "
                "supply that ask_id, item_id, exact buyer and the active private Messenger buyer_thread ID.",
        "props": {"text": {"type": "string", "minLength": 1, "maxLength": 2000},
                  "ask_id": {"type": "string", "pattern": r"^ask-[0-9a-f]{8}$"},
                  "item_id": {"type": "string", "pattern": r"^idle-[0-9a-f]{8}$"},
                  "buyer_thread": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{3,80}$"},
                  "buyer": {"type": "string", "minLength": 1, "maxLength": 60}},
        "required": ["text"],
        "expose": ["clean", "categories"],
    },
    "ask_owner": {
        "cap": "muse.owner_confirm", "write": True,
        "desc": "Ask the owner to decide (price concession, meeting time/place, listing price change, marking sold). Sends him a "
                "card with approve / decline buttons; you will get an OWNER DECISION message from Gideon. Never agree "
                "before that. For a meetup, include the buyer's full displayed name, original private Messenger buyer_thread ID "
                "and proposed time/place in pickup. "
                "Does not act on anything itself.",
        "props": {"item_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{3,40}$"},
                  "summary": {"type": "string", "minLength": 1, "maxLength": 300},
                  "kind": {"type": "string", "enum": ["concession", "meetup", "price_change", "mark_sold", "other"]},
                  "buyer": {"type": "string", "minLength": 1, "maxLength": 60},
                  "buyer_thread": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{3,80}$"},
                  "amount_cad": {"type": "number", "minimum": 0, "maximum": 1000000},
                  "pickup": {"type": "string", "minLength": 1, "maxLength": 200}},
        "required": ["item_id", "summary"], "expose": ["ok", "queued"],
    },
    "record_sale": {
        "cap": "idle.record_sale", "write": True,
        "desc": "Report that a buyer wants to complete the purchase at a price (CAD). This asks the owner to confirm the "
                "sale; only after his OWNER DECISION mark the listing sold.",
        "props": {"item_id": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{3,40}$"},
                  "price_cad": {"type": "number", "minimum": 0, "maximum": 1000000},
                  "buyer": {"type": "string", "minLength": 1, "maxLength": 60},
                  "pickup": {"type": "string", "minLength": 1, "maxLength": 200}},
        "required": ["item_id", "price_cad"], "expose": ["ok", "queued"],
    },
}

#: Capability prefixes that may never be allow-listed (spending money / vehicle control / deletion / internal interfaces); listed in config → refuses to start (config_problems)
FORBIDDEN_CAPS = ("mcpgw.", "tesla.", "calendar.delete", "calendar.cancel", "nas.", "hosts.", "netsec.", "android.", "web.", "school.")


def input_schema(t: dict) -> dict:
    return {"type": "object", "properties": t["props"], "required": t["required"], "additionalProperties": False}


def validate(tool: str, args) -> tuple[dict | None, str]:
    """→ (normalized params, error). Strict: unknown keys, wrong types, out-of-range values and control characters are all rejected."""
    t = TOOLS[tool]
    if not isinstance(args, dict):
        return None, "arguments must be an object"
    extra = set(args) - set(t["props"])
    if extra:
        return None, f"unknown argument(s): {sorted(extra)[:3]}"
    out = {}
    for k in t["required"]:
        if k not in args:
            return None, f"missing argument: {k}"
    for k, v in args.items():
        s = t["props"][k]
        ty = s["type"]
        if ty == "integer":
            if isinstance(v, bool) or not isinstance(v, int):
                return None, f"{k} must be an integer"
        elif ty == "number":
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
                return None, f"{k} must be a finite number"
        elif ty == "string":
            if not isinstance(v, str):
                return None, f"{k} must be a string"
            if _CTRL.search(v):
                return None, f"{k} contains control characters"
            if "pattern" not in s:   # formatted values (ids etc.) aren't stripped: a trailing newline also fails the format
                v = v.strip()
            if len(v) < s.get("minLength", 0):
                return None, f"{k} too short"
            if len(v) > s.get("maxLength", 200):
                return None, f"{k} too long"
            if "pattern" in s and not re.fullmatch(s["pattern"], v):
                return None, f"{k} has an invalid format"
        if "enum" in s and v not in s["enum"]:
            return None, f"{k} must be one of {s['enum']}"
        if "minimum" in s and v < s["minimum"]:
            return None, f"{k} below {s['minimum']}"
        if "maximum" in s and v > s["maximum"]:
            return None, f"{k} above {s['maximum']}"
        out[k] = v
    return out, ""


def filter_result(tool: str, result) -> dict:
    """Only registered keys pass (Muse's check_floor returns only satisfied, never the floor price)."""
    keys = TOOLS[tool]["expose"]
    return {k: result[k] for k in keys if isinstance(result, dict) and k in result}
