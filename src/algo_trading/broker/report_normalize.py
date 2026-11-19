"""Pure normalizers mapping raw Kotak order/trade-report rows into DB fields.

The broker's report field names vary by SDK version, so each of our fields is matched against a
list of candidate keys (case-insensitive, first match wins). These functions are pure — raw dict
in, fields dict (or ``None``) out — with no broker or DB dependency, so they are shared by both the
one-shot import CLIs (``tools/import_orders``, ``tools/import_trades``) and the live broker-account
poller (``Orchestrator.refresh_broker_account``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

# our-field -> candidate order-report column names (case-insensitive, first match wins)
ORDER_FIELD_CANDIDATES: dict[str, list[str]] = {
    "order_id": ["nOrdNo", "order_id", "orderId", "ordNo", "nsOrdNo"],
    "trading_symbol": ["trdSym", "pTrdSymbol", "tradingsymbol", "sym", "symbol"],
    "side": ["trnsTp", "buySell", "transaction_type", "side", "bs"],
    "quantity": ["qty", "quantity", "ordQty", "totQty"],
    "filled_quantity": ["fldQty", "filledQty", "fillQty", "cumQty"],
    "price": ["prc", "avgPrc", "price", "ordPrc"],
    "order_type": ["prcTp", "order_type", "ordTyp", "prctype"],
    "product": ["prod", "product", "prodType"],
    "status": ["ordSt", "status", "orderStatus"],
    "order_time": ["ordDtTm", "flDtTm", "orderTime", "ordEntTm", "hsUpTm"],
}

# our-field -> candidate trade-report column names (case-insensitive, first match wins)
TRADE_FIELD_CANDIDATES: dict[str, list[str]] = {
    "trading_symbol": ["pTrdSymbol", "trdSym", "tradingsymbol", "trdSymbol", "sym", "symbol"],
    "instrument_token": ["tok", "instrument_token", "token", "pSymbol"],
    "exchange_segment": ["exSeg", "exchange_segment", "exch", "seg"],
    "side": ["trnsTp", "buySell", "transaction_type", "side", "bs"],
    "quantity": ["fldQty", "trdQty", "qty", "filledQty", "fillQty", "quantity"],
    "price": ["avgPrc", "fldPrc", "trdPrc", "fillPrice", "price"],
    "order_id": ["nOrdNo", "order_id", "orderId", "ordNo"],
    "fill_id": ["flTrdId", "trdNo", "fillId", "tradeId", "flId", "exchOrdId"],
    "timestamp": ["flDtTm", "exchTime", "fillTime", "trdTime", "exch_time", "time"],
}


# our-field -> candidate position-report column names (case-insensitive, first match wins).
# Covers both the Kotak shape (flBuyQty/flSellQty/tok/exSeg) and the PaperBroker shape
# (netQty/trading_symbol). Net qty prefers an explicit ``net_qty`` field, else buy - sell.
POSITION_FIELD_CANDIDATES: dict[str, list[str]] = {
    "trading_symbol": ["trdSym", "pTrdSymbol", "tradingsymbol", "trading_symbol", "trdSymbol", "sym", "symbol"],
    "instrument_token": ["tok", "instrument_token", "token", "pSymbol"],
    "exchange_segment": ["exSeg", "exchange_segment", "exch", "seg"],
    "net_qty": ["netQty", "net_qty", "netqty"],
    "buy_qty": ["flBuyQty", "buyQty", "cfBuyQty", "dayBuyQty"],
    "sell_qty": ["flSellQty", "sellQty", "cfSellQty", "daySellQty"],
}


def _pick(raw: dict, candidates: list[str]) -> Any:
    lower = {k.lower(): k for k in raw}
    for cand in candidates:
        if cand.lower() in lower:
            return raw[lower[cand.lower()]]
    return None


def _to_int(v: Any) -> int:
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return 0


def _to_decimal(v: Any) -> Decimal:
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def _norm_side(v: Any) -> str:
    s = str(v).strip().upper()
    if s in ("B", "BUY", "1", "+1"):
        return "B"
    if s in ("S", "SELL", "-1"):
        return "S"
    return s[:1] or "B"


def _parse_symbol(symbol: str) -> tuple[str, str, str]:
    """Best-effort (underlying, option_type, strike) from a trading symbol (strike always '0')."""
    up = (symbol or "").upper()
    underlying = "SENSEX" if "SENSEX" in up else ("NIFTY" if "NIFTY" in up else "NA")
    option_type = "CE" if up.endswith("CE") else ("PE" if up.endswith("PE") else "NA")
    return underlying, option_type, "0"


def _parse_ts(v: Any) -> datetime | None:
    if not v:
        return None
    text = str(v).strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


# Candidate columns that can carry OUR place_order ``tag`` on an order-report row, best first.
#
# The LIVE response was probed read-only against the real account and carries NONE of the names
# this list originally guessed (`tag`, `usrOrdId`, ...). Its tag-ish columns are `rmk` and
# `exUsrInfo` -- the plausible landing spots for the ``tag`` our client sends -- plus the
# per-order `GuiOrdId`. That could not be confirmed from the probe because every order in the
# account that day came from the mobile app (`ordSrc=ADMINCPPAPI_MOB`), not through this API, so
# ``order_row_tag`` reports WHICH column matched: one order placed through us settles it for good.
# The originally-guessed names are kept at the end -- they cost nothing and cover an SDK that
# does echo them.
ORDER_TAG_CANDIDATES = [
    "rmk", "exUsrInfo", "strategyCode",
    "tag", "usrOrdId", "client_tag", "userOrderId",
]
# DELIBERATELY NOT candidates: ``GuiOrdId`` and ``symOrdId`` are identifiers the BROKER invents
# (``GuiOrdId`` is a distinct "ZXYTU-<uuid>" on every row), so our tag can never land in them.
# Treating them as tags made every real report look fully tagged, which silently disabled the
# "neither channel could identify the order -> hold" guard downstream.

# Values these columns carry when the broker means "nothing here". Treating one as a tag would
# map every untagged row onto a single key and make an unmatched order look provably absent.
_TAG_PLACEHOLDERS = frozenset({
    "na", "n/a", "n.a.", "none", "null", "nil", "-", "--", "---", "0", "0.0", "false",
})

# Where an order-report row carries the instrument token (absent from ORDER_FIELD_CANDIDATES,
# which feeds the dashboard's order table and never needed it).
ORDER_TOKEN_CANDIDATES = ["tok", "instrument_token", "token", "pSymbol"]

# Kotak stamps report timestamps in IST wall-clock with NO offset.
_IST = ZoneInfo("Asia/Kolkata")


def order_row_tag(raw: dict) -> tuple[str, str]:
    """``(tag, column)`` for the client tag an order-report row echoes, or ``("", "")``.

    The empty result is load-bearing. A report whose rows carry no tag cannot prove that a given
    order of OURS is absent, and a caller deciding whether a possibly-live order exists has to
    fail closed on that rather than read absence into it. ``column`` is returned so the matching
    field can be logged: the live response's tag column is not yet confirmed, and one order
    placed through this API will name it.
    """
    lower = {k.lower(): k for k in raw}
    for cand in ORDER_TAG_CANDIDATES:
        key = lower.get(cand.lower())
        if key is None:
            continue
        text = "" if raw[key] is None else str(raw[key]).strip()
        if text and text.lower() not in _TAG_PLACEHOLDERS:
            return text, cand
    return "", ""


def order_row_time_utc(raw: dict) -> datetime | None:
    """An order-report row's entry time as NAIVE UTC, or None when it cannot be read.

    The stored value is IST wall-clock with no offset (``19-Nov-2026 14:32:05``), so it is
    localized to Asia/Kolkata and converted. Comparing it to a UTC instant without converting
    would be wrong by 5h30m in the direction that silently accepts rows from before the window.

    A value carrying a time but no date is a parse failure, NOT midnight 1900: the latter is
    earlier than every window and would refuse every row while looking like a successful read.
    """
    parsed = _parse_ts(_pick(raw, ORDER_FIELD_CANDIDATES["order_time"]))
    if parsed is None or parsed.year < 2000:
        return None
    return parsed.replace(tzinfo=_IST).astimezone(UTC).replace(tzinfo=None)


def order_row_identity(raw: dict) -> dict:
    """What a time-window match needs from an order-report row.

    ``at`` is naive UTC (or None when unreadable); ``side`` is normalized to ``B``/``S``.
    """
    return {
        "instrument_token": str(_pick(raw, ORDER_TOKEN_CANDIDATES) or ""),
        "trading_symbol": str(_pick(raw, ORDER_FIELD_CANDIDATES["trading_symbol"]) or ""),
        "side": _norm_side(_pick(raw, ORDER_FIELD_CANDIDATES["side"])),
        "quantity": _to_int(_pick(raw, ORDER_FIELD_CANDIDATES["quantity"])),
        "at": order_row_time_utc(raw),
    }


def normalize_order_row(raw: dict) -> dict | None:
    """Normalize a broker order-report row into fields for record_broker_order, or None."""
    order_id = _pick(raw, ORDER_FIELD_CANDIDATES["order_id"])
    symbol = _pick(raw, ORDER_FIELD_CANDIDATES["trading_symbol"])
    if not order_id or not symbol:
        return None
    return {
        "order_id": str(order_id),
        "trading_symbol": str(symbol),
        "side": _norm_side(_pick(raw, ORDER_FIELD_CANDIDATES["side"])),
        "quantity": _to_int(_pick(raw, ORDER_FIELD_CANDIDATES["quantity"])),
        "filled_quantity": _to_int(_pick(raw, ORDER_FIELD_CANDIDATES["filled_quantity"])),
        "price": str(_pick(raw, ORDER_FIELD_CANDIDATES["price"]) or "0"),
        "order_type": str(_pick(raw, ORDER_FIELD_CANDIDATES["order_type"]) or ""),
        "product": str(_pick(raw, ORDER_FIELD_CANDIDATES["product"]) or ""),
        "status": str(_pick(raw, ORDER_FIELD_CANDIDATES["status"]) or ""),
        "order_time": str(_pick(raw, ORDER_FIELD_CANDIDATES["order_time"]) or ""),
    }


def normalize_trade_row(raw: dict) -> dict | None:
    """Normalize a broker trade-report row into fields for record_broker_trade, or None."""
    symbol = _pick(raw, TRADE_FIELD_CANDIDATES["trading_symbol"])
    qty = _pick(raw, TRADE_FIELD_CANDIDATES["quantity"])
    price = _pick(raw, TRADE_FIELD_CANDIDATES["price"])
    if not symbol or qty is None or price is None:
        return None
    underlying, option_type, strike = _parse_symbol(str(symbol))
    fill_id = _pick(raw, TRADE_FIELD_CANDIDATES["fill_id"])
    order_id = _pick(raw, TRADE_FIELD_CANDIDATES["order_id"])
    tag_seed = fill_id or f"{order_id}-{symbol}-{qty}-{price}"
    return {
        "client_tag": f"trd-{tag_seed}",
        "broker_order_id": str(order_id) if order_id else None,
        "trading_symbol": str(symbol),
        "instrument_token": str(_pick(raw, TRADE_FIELD_CANDIDATES["instrument_token"]) or ""),
        "exchange_segment": str(_pick(raw, TRADE_FIELD_CANDIDATES["exchange_segment"]) or "nse_fo"),
        "underlying": underlying,
        "option_type": option_type,
        "strike": strike,
        "side": _norm_side(_pick(raw, TRADE_FIELD_CANDIDATES["side"])),
        "quantity": _to_int(qty),
        "price": _to_decimal(price),
        "timestamp": _parse_ts(_pick(raw, TRADE_FIELD_CANDIDATES["timestamp"])),
    }


def normalize_position_row(raw: dict) -> dict | None:
    """Normalize a broker position row into the fields a flatten needs, or None.

    ``net_qty`` is signed (positive = long, negative = short); it comes from an explicit ``netQty``
    when present, otherwise ``buy_qty - sell_qty``. A row with ``net_qty == 0`` (squared intraday) is
    returned as-is — the caller decides to skip it. Returns None only when the trading symbol is
    missing, since without it no exit order can be placed.
    """
    symbol = _pick(raw, POSITION_FIELD_CANDIDATES["trading_symbol"])
    if not symbol:
        return None
    net_raw = _pick(raw, POSITION_FIELD_CANDIDATES["net_qty"])
    if net_raw is not None and str(net_raw).strip() != "":
        net_qty = _to_int(net_raw)
    else:
        net_qty = _to_int(_pick(raw, POSITION_FIELD_CANDIDATES["buy_qty"])) - _to_int(
            _pick(raw, POSITION_FIELD_CANDIDATES["sell_qty"])
        )
    underlying, option_type, _strike = _parse_symbol(str(symbol))
    return {
        "instrument_token": str(_pick(raw, POSITION_FIELD_CANDIDATES["instrument_token"]) or ""),
        "trading_symbol": str(symbol),
        "exchange_segment": str(_pick(raw, POSITION_FIELD_CANDIDATES["exchange_segment"]) or "nse_fo"),
        "underlying": underlying,
        "option_type": option_type,
        "net_qty": net_qty,
    }
