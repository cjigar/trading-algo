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

    assert order_row_tag({"tag": "alg-1"}) == ("alg-1", "tag")
    assert order_row_tag({"usrOrdId": " alg-2 "}) == ("alg-2", "usrOrdId")
    assert order_row_tag({"USRORDID": "alg-3"}) == ("alg-3", "usrOrdId")
    assert order_row_tag({"client_tag": "alg-4"}) == ("alg-4", "client_tag")
    # Candidate order decides, not the row's key order: rmk/exUsrInfo outrank the guessed names.
    assert order_row_tag({"tag": "alg-5", "rmk": "alg-6"}) == ("alg-6", "rmk")


def test_order_row_tag_is_empty_when_the_row_carries_none():
    # Load-bearing: a row with no tag cannot prove one of OUR orders is absent.
    from algo_trading.broker.report_normalize import order_row_tag

    assert order_row_tag({"nOrdNo": "B1", "trdSym": "NIFTY23200CE"}) == ("", "")
    assert order_row_tag({"tag": None}) == ("", "")
    assert order_row_tag({"tag": ""}) == ("", "")


# -- Fix round 1: the fields the LIVE order_report actually carries -------------------------

# One row in the shape probed read-only against the real account. None of `tag`, `usrOrdId`,
# `client_tag` or `userOrderId` exists on it; `rmk` and `exUsrInfo` are where our place_order
# `tag` plausibly lands, and `GuiOrdId` is per-order.
_LIVE_ROW = {
    "exOrdId": "1795060609626487572",
    "nOrdNo": "251119000012345",
    "GuiOrdId": "ZXYTU-cc3d95bc-032b-4cab-aaf3-4ecb784c70f3",
    "symOrdId": "NA",
    "exUsrInfo": "",
    "strategyCode": "",
    "rmk": "NA",
    "trdSym": "NIFTY23200CE",
    "tok": "43210",
    "trnsTp": "S",
    "qty": "75",
    "fldQty": "0",
    "ordSt": "open",
    "ordDtTm": "19-Nov-2026 14:32:05",
    "ordSrc": "ADMINCPPAPI_MOB",
}


def test_order_row_tag_reads_the_live_responses_candidates():
    from algo_trading.broker.report_normalize import order_row_tag

    assert order_row_tag({**_LIVE_ROW, "rmk": "alg-1"}) == ("alg-1", "rmk")
    assert order_row_tag({**_LIVE_ROW, "rmk": "", "exUsrInfo": "alg-2"}) == ("alg-2", "exUsrInfo")
    # A REAL row carries no tag of ours at all. GuiOrdId and symOrdId are identifiers the broker
    # invents, so they must NOT stand in for one: treating GuiOrdId (distinct on every row) as a
    # tag made every live report look fully tagged and silently disabled the fail-closed guard
    # that holds a block when nothing can identify the order.
    assert order_row_tag(_LIVE_ROW) == ("", "")
    assert order_row_tag({**_LIVE_ROW, "rmk": "", "exUsrInfo": ""}) == ("", "")
    # The broker's placeholders are not tags either.
    assert order_row_tag({"rmk": "NA", "symOrdId": "NA"}) == ("", "")
    for placeholder in ("--", "nil", "0.0", "N.A.", "none", "FALSE"):
        assert order_row_tag({"rmk": placeholder}) == ("", ""), placeholder


def test_order_row_time_is_converted_from_ist_to_naive_utc():
    from datetime import datetime

    from algo_trading.broker.report_normalize import order_row_time_utc

    # Kotak stamps IST wall-clock with no offset. Comparing it to a UTC instant without
    # converting would be wrong by 5h30m in the direction that silently accepts stale rows.
    assert order_row_time_utc(_LIVE_ROW) == datetime(2026, 11, 19, 9, 2, 5)
    assert order_row_time_utc({"ordEntTm": "2026-11-19 14:32:05"}) == datetime(
        2026, 11, 19, 9, 2, 5)


def test_order_row_time_is_none_when_it_cannot_be_read():
    from algo_trading.broker.report_normalize import order_row_time_utc

    assert order_row_time_utc({}) is None
    assert order_row_time_utc({"ordDtTm": ""}) is None
    assert order_row_time_utc({"ordDtTm": "garbage"}) is None
    # A time with no date would parse to 1900-01-01 and refuse every row in the window.
    assert order_row_time_utc({"ordDtTm": "14:32:05"}) is None


def test_order_row_identity_carries_what_a_window_match_needs():
    from datetime import datetime

    from algo_trading.broker.report_normalize import order_row_identity

    assert order_row_identity(_LIVE_ROW) == {
        "instrument_token": "43210",
        "trading_symbol": "NIFTY23200CE",
        "side": "S",
        "quantity": 75,
        "at": datetime(2026, 11, 19, 9, 2, 5),
    }
