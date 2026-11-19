"""Unit tests for ``normalize_position_row`` — the pure broker-position normalizer used by the
broker-sourced flatten. Covers the Kotak shape, the PaperBroker shape, net-zero, and bad input."""

from __future__ import annotations

from algo_trading.broker.report_normalize import normalize_position_row


def test_normalizes_kotak_long_position():
    row = normalize_position_row(
        {"trdSym": "NIFTY23200CE", "tok": "23200-CE", "exSeg": "nse_fo",
         "flBuyQty": "75", "flSellQty": "0"}
    )
    assert row == {
        "instrument_token": "23200-CE",
        "trading_symbol": "NIFTY23200CE",
        "exchange_segment": "nse_fo",
        "underlying": "NIFTY",
        "option_type": "CE",
        "net_qty": 75,
    }


def test_normalizes_kotak_short_position_as_negative_net():
    row = normalize_position_row(
        {"trdSym": "SENSEX80000PE", "tok": "t1", "exSeg": "bse_fo",
         "flBuyQty": "0", "flSellQty": "20"}
    )
    assert row["net_qty"] == -20
    assert row["underlying"] == "SENSEX"
    assert row["option_type"] == "PE"
    assert row["exchange_segment"] == "bse_fo"


def test_normalizes_paperbroker_shape_via_explicit_netqty():
    # PaperBroker positions carry a signed ``netQty`` and no token/segment.
    row = normalize_position_row({"trading_symbol": "NIFTY23200CE", "netQty": 75, "avg": "100"})
    assert row["net_qty"] == 75
    assert row["trading_symbol"] == "NIFTY23200CE"
    assert row["instrument_token"] == ""          # no token in the paper shape
    assert row["exchange_segment"] == "nse_fo"     # default when absent


def test_explicit_netqty_takes_precedence_over_buy_sell():
    row = normalize_position_row(
        {"trdSym": "X", "netQty": -5, "flBuyQty": "10", "flSellQty": "0"}
    )
    assert row["net_qty"] == -5


def test_net_zero_position_is_returned_not_dropped():
    row = normalize_position_row({"trdSym": "X", "flBuyQty": "75", "flSellQty": "75"})
    assert row is not None
    assert row["net_qty"] == 0


def test_missing_trading_symbol_returns_none():
    assert normalize_position_row({"tok": "t1", "flBuyQty": "75"}) is None


# -- order_row_tag: proving an order is OURS (or that absence is unprovable) ----------------


def test_order_row_tag_reads_every_candidate_column_case_insensitively():
    from algo_trading.broker.report_normalize import order_row_tag

    assert order_row_tag({"tag": "alg-1"}) == "alg-1"
    assert order_row_tag({"usrOrdId": " alg-2 "}) == "alg-2"
    assert order_row_tag({"USRORDID": "alg-3"}) == "alg-3"
    assert order_row_tag({"client_tag": "alg-4"}) == "alg-4"
    assert order_row_tag({"tag": "alg-5", "usrOrdId": "alg-6"}) == "alg-5"  # first match wins


def test_order_row_tag_is_empty_when_the_row_carries_none():
    # Load-bearing: a row with no tag cannot prove one of OUR orders is absent.
    from algo_trading.broker.report_normalize import order_row_tag

    assert order_row_tag({"nOrdNo": "B1", "trdSym": "NIFTY23200CE"}) == ""
    assert order_row_tag({"tag": None}) == ""
    assert order_row_tag({"tag": ""}) == ""
