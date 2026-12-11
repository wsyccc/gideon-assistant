# -*- coding: utf-8 -*-
"""invest.trades: read-only query of recurring-buy trades: totals by month / symbol (per currency), or details.
Design: docs/design/invest-trades.md."""
from __future__ import annotations

import re

from ..core.executor import BeforeEffectError
from ..invest.store import InvestError, default_store


def trades(params: dict, ctx) -> dict:
    st = getattr(ctx, "invest_store", None) or default_store()
    if st is None:
        raise BeforeEffectError("NAS gideon database not connected")
    month, symbol = str(params.get("month", "") or "").strip(), str(params.get("symbol", "") or "").strip().upper()
    group = str(params.get("group", "") or "month").strip()
    if month and not re.fullmatch(r"\d{4}-\d{2}", month):
        raise BeforeEffectError(f"month must be YYYY-MM: {month!r}")
    if symbol and not re.fullmatch(r"[A-Z0-9.\-]{1,12}", symbol):
        raise BeforeEffectError(f"invalid symbol: {symbol!r}")
    try:
        if group == "detail":
            rows = [r for r in st.rows() if (not symbol or r["symbol"] == symbol)
                    and (not month or (r["executed_at"] or r["email_date"] or "")[:7] == month)]
            return {"group": "detail", "count": len(rows), "trades": [
                {k: r[k] for k in ("executed_at", "account_type", "symbol", "side", "quantity", "price", "amount", "currency", "fee", "flags")}
                for r in rows]}
        return {"group": group, "summary": st.summary(month=month, symbol=symbol, group=group)}
    except InvestError as e:
        raise BeforeEffectError(str(e)) from None
