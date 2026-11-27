"""Every limit price must sit on the exchange's tick grid.

Live, 2026-11-27: the exit for a short NIFTY call was priced at 94.74 and the exchange
answered `16283 : Order price is not a multiple of tick size`. Nothing retried it, so a
naked short ran unmanaged for fifteen minutes and the day closed -2,398.50.

The cause is that `(ltp * 0.01).quantize(Decimal("0.05"))` rounds to two DECIMAL PLACES,
not to a multiple of 0.05 -- quantize takes its exponent from the argument, and 0.05's
exponent is -2. An on-grid price was therefore a coincidence of the LTP, not a property
of the code: of the twenty LTPs below, most produced an off-grid price before this fix.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from algo_trading.config.settings import get_settings
from algo_trading.domain.enums import OptionType, OrderType, Side, Underlying
from algo_trading.domain.models import Instrument
from algo_trading.execution.signal_translator import SignalTranslator

from datetime import date

TICK = Decimal("0.05")


def _instrument() -> Instrument:
    from algo_trading.domain.enums import ExchangeSegment

    return Instrument(
        underlying=Underlying.NIFTY,
        exchange_segment=ExchangeSegment.NSE_FO,
        trading_symbol="NIFTY26D0125800CE",
        instrument_token="47839",
        expiry=date(2026, 12, 1),
        strike=Decimal("25800"),
        option_type=OptionType.CE,
        lot_size=65,
    )


def _translator() -> SignalTranslator:
    return SignalTranslator(get_settings(), resolver=None)  # type: ignore[arg-type]


def test_the_exact_price_the_exchange_rejected_is_now_on_grid():
    # The live case: short call, LTP 93.8, BUY to close -> was 94.74, rejected.
    req = _translator().build_exit(_instrument(), 65, Decimal("93.8"), position_side=Side.SELL)
    assert req.side is Side.BUY
    assert req.price % TICK == 0, f"off-grid price {req.price}"
    assert req.price >= Decimal("93.8"), "a buy-to-close must stay marketable"


@pytest.mark.parametrize(
    "ltp",
    ["0.05", "1.03", "7.77", "13.42", "19.99", "23.33", "31.17", "47.46", "56.61", "68.3",
     "73.72", "81.19", "93.8", "100.3", "117.63", "128.88", "243.21", "519.07", "1004.44",
     "2371.11"],
)
@pytest.mark.parametrize("position_side", [Side.BUY, Side.SELL])
def test_every_exit_price_sits_on_the_tick_grid(ltp, position_side):
    req = _translator().build_exit(_instrument(), 65, Decimal(ltp), position_side=position_side)
    assert req.order_type is OrderType.LIMIT
    assert req.price % TICK == 0, f"off-grid price {req.price} for ltp={ltp}"
    assert req.price > 0


@pytest.mark.parametrize("ltp", ["2.07", "41.23", "93.8", "612.49"])
def test_rounding_keeps_a_marketable_limit_marketable(ltp):
    """Snapping must not round a crossing order back to the wrong side of the market."""
    t, price = _translator(), Decimal(ltp)
    buy = t.build_exit(_instrument(), 65, price, position_side=Side.SELL)   # BUY to close
    sell = t.build_exit(_instrument(), 65, price, position_side=Side.BUY)   # SELL to close
    assert buy.price >= price, "a buy must not round down through the market"
    assert sell.price <= price, "a sell must not round up through the market"
    assert sell.price >= TICK, "never price below the minimum tick"
