# tests/unit/test_subscription_contract.py
"""Self-tests for MarketDataSubscriptionContract (issue #368, PR 1).

Mixin hook contract: a venue test class subclasses the mixin and provides
three fixtures: ``trading_pair`` (str), ``orderbook_updates`` (list of every
orderbook callback arg, in arrival order, collected after subscribing) and
``trade_events`` (list of every trade callback arg). The mixin's test methods
take those fixtures by name.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from market_connector.primitives import OrderBookUpdate, TradeEvent, TradeType
from market_connector.testing.contract import MarketDataSubscriptionContract

PAIR = "BTC-USDT"


def _book(
    *, snapshot: bool, recv: int | None = 10, size: str = "1", pair: str = PAIR
) -> OrderBookUpdate:
    return OrderBookUpdate(
        trading_pair=pair,
        bids=[(Decimal("100"), Decimal(size))],
        asks=[(Decimal("101"), Decimal("0"))],
        update_id=1,
        recv_ts_ns=recv,
        is_snapshot=snapshot,
    )


def _trade(side: TradeType = TradeType.BUY) -> TradeEvent:
    return TradeEvent(
        exchange_trade_id="t1",
        trading_pair=PAIR,
        price=Decimal("100"),
        amount=Decimal("1"),
        side=side,
        timestamp=1.0,
        recv_ts_ns=5,
    )


def _good_books() -> list[OrderBookUpdate]:
    return [_book(snapshot=True), _book(snapshot=False)]


class TestConformingVenue(MarketDataSubscriptionContract):
    """Real pytest usage: a conforming fake venue passes every inherited test."""

    @pytest.fixture
    def trading_pair(self) -> str:
        return PAIR

    @pytest.fixture
    def orderbook_updates(self) -> list[Any]:
        return _good_books()

    @pytest.fixture
    def trade_events(self) -> list[Any]:
        return [_trade(TradeType.BUY), _trade(TradeType.SELL)]


class _Contract(MarketDataSubscriptionContract):
    """Uncollected driver used to call mixin checks directly with bad data."""


def _run_all(books: list[Any], trades: list[Any], pair: str = PAIR) -> None:
    c = _Contract()
    c.test_orderbook_updates_are_typed(books, pair)
    c.test_first_orderbook_update_is_snapshot(books)
    c.test_orderbook_recv_ts_ns_set(books)
    c.test_orderbook_level_sizes_non_negative(books)
    c.test_trades_are_typed(trades, pair)


def test_conforming_outputs_pass() -> None:
    _run_all(_good_books(), [_trade()])


def test_wrong_orderbook_type_fails() -> None:
    with pytest.raises(AssertionError):
        _Contract().test_orderbook_updates_are_typed([_book(snapshot=True), {"bids": []}], PAIR)


def test_wrong_trading_pair_fails() -> None:
    with pytest.raises(AssertionError):
        _Contract().test_orderbook_updates_are_typed(_good_books(), "ETH-USDT")


def test_first_update_not_snapshot_fails() -> None:
    with pytest.raises(AssertionError):
        _Contract().test_first_orderbook_update_is_snapshot(
            [_book(snapshot=False), _book(snapshot=True)]
        )


def test_missing_recv_ts_ns_fails() -> None:
    with pytest.raises(AssertionError):
        _Contract().test_orderbook_recv_ts_ns_set(
            [_book(snapshot=True), _book(snapshot=False, recv=None)]
        )


def test_no_orderbook_updates_fails() -> None:
    """A venue that emitted nothing must not pass vacuously."""
    with pytest.raises(AssertionError):
        _Contract().test_first_orderbook_update_is_snapshot([])


def test_negative_level_size_fails() -> None:
    # The model rejects negative sizes, so smuggle one in past validation.
    bad = _book(snapshot=True).model_copy(update={"bids": [(Decimal("100"), Decimal("-1"))]})
    with pytest.raises(AssertionError):
        _Contract().test_orderbook_level_sizes_non_negative([bad])


def test_trade_wrong_type_fails() -> None:
    with pytest.raises(AssertionError):
        _Contract().test_trades_are_typed([_trade(), {"price": 1}], PAIR)


def test_trade_side_not_buy_sell_fails() -> None:
    bad = _trade().model_copy(update={"side": "HOLD"})
    with pytest.raises(AssertionError):
        _Contract().test_trades_are_typed([bad], PAIR)


def test_trade_wrong_pair_fails() -> None:
    bad = _trade().model_copy(update={"trading_pair": "ETH-USDT"})
    with pytest.raises(AssertionError):
        _Contract().test_trades_are_typed([bad], PAIR)


def test_trade_missing_recv_ts_ns_fails() -> None:
    bad = _trade().model_copy(update={"recv_ts_ns": None})
    with pytest.raises(AssertionError):
        _Contract().test_trades_are_typed([bad], PAIR)


def test_trade_non_int_recv_ts_ns_fails() -> None:
    bad = _trade().model_copy(update={"recv_ts_ns": 1.5})
    with pytest.raises(AssertionError):
        _Contract().test_trades_are_typed([bad], PAIR)


def test_empty_trade_stream_fails() -> None:
    """A venue that emitted no trades must not pass vacuously."""
    with pytest.raises(AssertionError):
        _Contract().test_trades_are_typed([], PAIR)
