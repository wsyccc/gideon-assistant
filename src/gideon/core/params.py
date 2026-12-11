# -*- coding: utf-8 -*-
"""Validate / normalize parameters against the capability declaration. Missing required params are listed for the butler to ask about, ⛔ never guessed.
Accepted Chinese words (是 / 否 = yes / no, 今天 / 明天 / 昨天 = today / tomorrow / yesterday) are family-typed input (Chinese by design)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from ..config import Capability, Param


@dataclass
class ParamProblem:
    missing: list[str]
    invalid: dict[str, str]

    def __bool__(self) -> bool:
        return bool(self.missing or self.invalid)


def _coerce(p: Param, v: object, today: date, tz=None) -> object:
    if p.type == "str":
        s = str(v)
        if p.pattern and not re.fullmatch(p.pattern, s):
            raise ValueError(f"does not match pattern {p.pattern}")
        return s
    if p.type == "int":
        if isinstance(v, bool):
            raise ValueError("not an integer")
        n = int(v)
        if p.min is not None and n < p.min:
            raise ValueError(f"must not be less than {p.min}")
        if p.max is not None and n > p.max:
            raise ValueError(f"must not be greater than {p.max}")
        return n
    if p.type == "bool":
        if isinstance(v, bool):
            return v
        s = str(v).strip().lower()
        if s in ("1", "true", "yes", "y", "是"):
            return True
        if s in ("0", "false", "no", "n", "否"):
            return False
        raise ValueError("not a boolean")
    if p.type == "date":
        if isinstance(v, date) and not isinstance(v, datetime):
            return v
        s = str(v).strip().lower()
        rel = {"today": 0, "今天": 0, "tomorrow": 1, "明天": 1, "yesterday": -1, "昨天": -1}
        if s in rel:
            return today + timedelta(days=rel[s])
        return date.fromisoformat(s)
    if p.type == "time":
        if isinstance(v, time):
            return v
        s = str(v).strip().replace("：", ":")
        hh, _, rest = s.partition(":")
        mm = rest.split(":")[0]            # accept normalized HH:MM:SS fed back
        return time(int(hh), int(mm or 0))
    if p.type == "datetime":
        d = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).strip())
        if d.tzinfo is None:
            if tz is None:
                raise ValueError("missing time zone")
            d = d.replace(tzinfo=tz)
        return d
    if p.type == "enum":
        s = str(v)
        if s not in p.values:
            raise ValueError(f"must be one of {list(p.values)}")
        return s
    raise ValueError(f"unknown type {p.type}")


def normalize(cap: Capability, raw: dict, *, today: date, tz=None) -> tuple[dict, ParamProblem]:
    """-> (normalized params, problems). Unregistered params are always invalid (so the model can't inject extra fields)."""
    out: dict = {}
    prob = ParamProblem(missing=[], invalid={})
    known = {p.name for p in cap.params}
    for k in raw:
        if k not in known:
            prob.invalid[k] = "this capability has no such parameter"
    for p in cap.params:
        v = raw.get(p.name)
        if v is None or v == "":
            if p.required:
                prob.missing.append(p.name)
                continue
            if p.default is None:
                continue
            v = p.default
        try:
            out[p.name] = _coerce(p, v, today, tz)
        except (ValueError, TypeError) as e:
            prob.invalid[p.name] = str(e)
    return out, prob


def to_jsonable(params: dict) -> dict:
    return {k: (v.isoformat() if isinstance(v, (date, datetime, time)) else v) for k, v in params.items()}
