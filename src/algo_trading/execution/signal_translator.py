"""Translate strategy signals into concrete, broker-ready option order requests.

Resolves the option contract, applies fixed lot sizing, chooses order type/limit price, and
attaches a unique client tag (idempotency key). If an option LTP is available a marketable
limit is used; otherwise the entry falls back to a market order.
"""

from __future__ import annotations

import uuid
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from algo_trading.config.settings import Settings
from algo_trading.domain.enums import OrderType, Side, Validity
from algo_trading.domain.models import Instrument, OrderRequest, Signal
from algo_trading.instruments.option_resolver import WeeklyOptionResolver
from algo_trading.observability.logging import get_logger

log = get_logger("execution.translator")


def _snap_to_tick(price: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    """``price`` moved to the nearest multiple of ``tick``, upward when ``up``.

    The direction is the point: a buy rounds UP and a sell rounds DOWN, so snapping can never
    push a crossing order back to the passive side of the market it was meant to cross.
    """
    if tick <= 0:
        return price
    steps = (price / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return (steps * tick).quantize(Decimal("0.01"))


def new_client_tag(prefix: str = "alg") -> str:
    """Short unique idempotency tag (fits Kotak's tag length limits)."""
    return f"{prefix}{uuid.uuid4().hex[:12]}"


class SignalTranslator:
    def __init__(self, settings: Settings, resolver: WeeklyOptionResolver) -> None:
        self._settings = settings
        self._resolver = resolver

    def translate(self, signal: Signal, option_ltp: Decimal | None = None) -> OrderRequest:
        if signal.target_strike is not None:
            # explicit strike (e.g. OI strategy's 3-OTM); snap to nearest if absent
            instrument = self._resolver.find_at_strike(
                signal.underlying, signal.target_strike, signal.option_type
            )
            if instrument is None:
                raise ValueError(
                    f"No contract at strike {signal.target_strike} for "
                    f"{signal.underlying.value} {signal.option_type.value}"
                )
        else:
            instrument = self._resolver.resolve(
                underlying=signal.underlying,
                spot=signal.reference_price,
                option_type=signal.option_type,
                selection=self._settings.strike_selection,
            )
        lot_size = self._settings.effective_lot_size(signal.underlying, instrument.lot_size)
        quantity = self._settings.lots * lot_size
        return self._build(instrument, signal.side, quantity, option_ltp, is_exit=False)

    def build_exit(
        self, instrument: Instrument, quantity: int, ltp: Decimal | None,
        position_side: Side = Side.BUY,
    ) -> OrderRequest:
        """Build an order to flatten a position: SELL to close a long, BUY to close a short."""
        close_side = Side.SELL if position_side is Side.BUY else Side.BUY
        return self._build(instrument, close_side, quantity, ltp, is_exit=True)

    def _build(
        self,
        instrument: Instrument,
        side: Side,
        quantity: int,
        ltp: Decimal | None,
        *,
        is_exit: bool,
    ) -> OrderRequest:
        if ltp is not None and ltp > 0:
            # marketable limit: pay up a touch to cross the spread on entry/exit
            slippage = ltp * Decimal("0.01")
            raw = ltp + slippage if side is Side.BUY else ltp - slippage
            # Snap to the exchange grid AWAY from the market, so the order stays both legal and
            # marketable. Without this the price was off-grid for most LTPs and the exchange
            # rejected it outright: quantize(Decimal("0.05")) only sets two decimal places, it
            # does not round to a multiple of 0.05.
            tick = self._settings.tick_size
            price = max(_snap_to_tick(raw, tick, up=side is Side.BUY), tick)
            order_type = OrderType.LIMIT
        else:
            price = Decimal(0)
            order_type = OrderType.MARKET
        return OrderRequest(
            client_tag=new_client_tag(),
            instrument=instrument,
            side=side,
            quantity=quantity,
            order_type=order_type,
            price=price,
            validity=Validity.DAY,
            is_exit=is_exit,
        )
