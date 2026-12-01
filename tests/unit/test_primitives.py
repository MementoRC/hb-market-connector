from decimal import Decimal

import pytest
from pydantic import ValidationError

from market_connector.primitives import (
    OpenOrder,
    OrderBookSnapshot,
    OrderBookUpdate,
    OrderType,
    TradeEvent,
    TradeType,
)


class TestEnums:
    def test_order_types(self) -> None:
        assert OrderType.LIMIT == "LIMIT"
        assert OrderType.MARKET == "MARKET"
        assert OrderType.LIMIT_MAKER == "LIMIT_MAKER"

    def test_trade_types(self) -> None:
        assert TradeType.BUY == "BUY"
        assert TradeType.SELL == "SELL"


class TestOpenOrder:
    def test_create(self) -> None:
        order = OpenOrder(
            client_order_id="c1",
            exchange_order_id="e1",
            trading_pair="BTC-USDT",
            order_type=OrderType.LIMIT,
            side=TradeType.BUY,
            amount=Decimal("1.5"),
            price=Decimal("50000"),
            filled_amount=Decimal("0"),
            status="OPEN",
        )
        assert order.trading_pair == "BTC-USDT"
        assert order.amount == Decimal("1.5")

    def test_frozen(self) -> None:
        order = OpenOrder(
            client_order_id="c1",
            exchange_order_id="e1",
            trading_pair="BTC-USDT",
            order_type=OrderType.LIMIT,
            side=TradeType.BUY,
            amount=Decimal("1.5"),
            price=Decimal("50000"),
            filled_amount=Decimal("0"),
            status="OPEN",
        )
        with pytest.raises(ValidationError):
            order.status = "FILLED"


class TestTradeEvent:
    def test_create(self) -> None:
        event = TradeEvent(
            exchange_trade_id="t1",
            trading_pair="ETH-USD",
            price=Decimal("3000.50"),
            amount=Decimal("2.0"),
            side=TradeType.SELL,
            timestamp=1700000000.0,
        )
        assert event.exchange_trade_id == "t1"
        assert event.side == TradeType.SELL

    def test_frozen(self) -> None:
        event = TradeEvent(
            exchange_trade_id="t1",
            trading_pair="ETH-USD",
            price=Decimal("3000"),
            amount=Decimal("1"),
            side=TradeType.BUY,
            timestamp=1700000000.0,
        )
        with pytest.raises(ValidationError):
            event.price = Decimal("9999")


class TestOrderBookSnapshot:
    def test_create(self) -> None:
        snap = OrderBookSnapshot(
            trading_pair="BTC-USDT",
            bids=[(Decimal("50000"), Decimal("1.0"))],
            asks=[(Decimal("50001"), Decimal("0.5"))],
            timestamp=1700000000.0,
        )
        assert len(snap.bids) == 1
        assert snap.bids[0] == (Decimal("50000"), Decimal("1.0"))

    def test_empty_book(self) -> None:
        snap = OrderBookSnapshot(
            trading_pair="BTC-USDT",
            bids=[],
            asks=[],
            timestamp=0.0,
        )
        assert snap.bids == []

    def test_frozen(self) -> None:
        snap = OrderBookSnapshot(
            trading_pair="BTC-USDT",
            bids=[],
            asks=[],
            timestamp=0.0,
        )
        with pytest.raises(ValidationError):
            snap.timestamp = 999.0


class TestOrderBookUpdate:
    def test_create(self) -> None:
        update = OrderBookUpdate(
            trading_pair="BTC-USDT",
            bids=[(Decimal("49999"), Decimal("2.0"))],
            asks=[],
            update_id=42,
        )
        assert update.update_id == 42

    def test_frozen(self) -> None:
        update = OrderBookUpdate(
            trading_pair="BTC-USDT",
            bids=[],
            asks=[],
            update_id=1,
        )
        with pytest.raises(ValidationError):
            update.update_id = 99

    def test_new_fields_default_for_old_style_construction(self) -> None:
        update = OrderBookUpdate(trading_pair="BTC-USDT", bids=[], asks=[], update_id=1)
        assert update.recv_ts_ns is None
        assert update.exch_ts_ns is None
        assert update.venue_seq is None
        assert update.is_snapshot is False
        assert update.gap_before is False

    def test_new_fields_roundtrip(self) -> None:
        update = OrderBookUpdate(
            trading_pair="BTC-USDT",
            bids=[(Decimal("1"), Decimal("2"))],
            asks=[],
            update_id=1,
            recv_ts_ns=1_700_000_000_000_000_001,
            exch_ts_ns=1_700_000_000_000_000_000,
            venue_seq=777,
            is_snapshot=True,
            gap_before=True,
        )
        assert update.recv_ts_ns == 1_700_000_000_000_000_001
        assert update.exch_ts_ns == 1_700_000_000_000_000_000
        assert update.venue_seq == 777
        assert update.update_id == 1  # distinct from venue_seq
        assert update.is_snapshot is True
        assert update.gap_before is True

    @pytest.mark.parametrize(
        "field", ["recv_ts_ns", "exch_ts_ns", "venue_seq", "is_snapshot", "gap_before"]
    )
    def test_new_fields_frozen(self, field: str) -> None:
        update = OrderBookUpdate(trading_pair="BTC-USDT", bids=[], asks=[], update_id=1)
        with pytest.raises(ValidationError):
            setattr(update, field, 5)

    def test_zero_size_level_allowed_as_delete(self) -> None:
        update = OrderBookUpdate(
            trading_pair="BTC-USDT",
            bids=[(Decimal("100"), Decimal("0"))],
            asks=[],
            update_id=1,
        )
        assert update.bids[0][1] == Decimal("0")

    @pytest.mark.parametrize("side", ["bids", "asks"])
    def test_negative_size_rejected(self, side: str) -> None:
        levels = {"bids": [], "asks": []}
        levels[side] = [(Decimal("100"), Decimal("-1"))]
        with pytest.raises(ValidationError):
            OrderBookUpdate(trading_pair="BTC-USDT", update_id=1, **levels)

    @pytest.mark.parametrize("field", ["recv_ts_ns", "exch_ts_ns"])
    def test_negative_timestamp_rejected(self, field: str) -> None:
        with pytest.raises(ValidationError):
            OrderBookUpdate(trading_pair="BTC-USDT", bids=[], asks=[], update_id=1, **{field: -1})

    @pytest.mark.parametrize("field", ["recv_ts_ns", "exch_ts_ns"])
    def test_zero_timestamp_allowed(self, field: str) -> None:
        update = OrderBookUpdate(
            trading_pair="BTC-USDT", bids=[], asks=[], update_id=1, **{field: 0}
        )
        assert getattr(update, field) == 0

    def test_docstring_documents_level_semantics(self) -> None:
        doc = (OrderBookUpdate.__doc__ or "").lower()
        assert "absolute" in doc
        assert "snapshot" in doc


class TestTradeEventTimestamps:
    @staticmethod
    def _make(**extra: int) -> TradeEvent:
        return TradeEvent(
            exchange_trade_id="t1",
            trading_pair="BTC-USDT",
            price=Decimal("1"),
            amount=Decimal("1"),
            side=TradeType.BUY,
            timestamp=1.5,
            **extra,
        )

    def test_defaults_for_old_style_construction(self) -> None:
        trade = self._make()
        assert trade.recv_ts_ns is None
        assert trade.exch_ts_ns is None
        assert trade.timestamp == 1.5

    def test_ns_fields_roundtrip(self) -> None:
        trade = self._make(recv_ts_ns=2, exch_ts_ns=1)
        assert trade.recv_ts_ns == 2
        assert trade.exch_ts_ns == 1

    @pytest.mark.parametrize("field", ["recv_ts_ns", "exch_ts_ns"])
    def test_frozen(self, field: str) -> None:
        trade = self._make()
        with pytest.raises(ValidationError):
            setattr(trade, field, 5)
