"""Acceptance tests for #450: a depth snapshot must include both sides when asks trail bids.

Live, IB sends bid rows before ask rows, so a snapshot that returns on the first non-empty
update is one-sided. Pinned behaviour: when asks follow the bids shortly after (well inside
``market_data_timeout``) the snapshot contains both sides; a book that is genuinely one-sided
still returns within ``market_data_timeout`` with the bids and ``asks == []`` (no hang, no raise).
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import (
    ConnectionLostError,
    MarketDataPermissionError,
)

from .test_persistent_market_data import (
    _IDLE_SHORT,
    _PAST_IDLE,
    _call_later,
    _feed,
    _rig,
    _tick,
)

if TYPE_CHECKING:
    from ._doubles import FakeTicker
    from .test_persistent_market_data import Rig

_TIMEOUT = 1.0  # IbConnectionSpec.market_data_timeout used by the rig (default is 5.0)
_MARGIN = 0.5  # allowed overshoot past the timeout
_ASK_LAG = 0.05  # asks arrive this long after the bids

_BID = Decimal("338.12")
_BID_SIZE = Decimal("120")
_ASK = Decimal("338.15")
_ASK_SIZE = Decimal("80")


def _feed_bid(ticker: FakeTicker) -> None:
    _feed(ticker, _tick(1, 0, 0, 338.12, 120.0))


def _feed_ask(ticker: FakeTicker) -> None:
    _feed(ticker, _tick(0, 0, 0, 338.15, 80.0))


async def _open(rig: Rig) -> object:
    return await rig.resolver.resolve_from_pair("AAPL-USD")


class TestDepthSnapshotBothSides:
    async def test_asks_trailing_bids_are_included(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        contract = await _open(rig)
        ticker = rig.ib._depth_ticker
        _call_later(0.01, lambda: _feed_bid(ticker))
        _call_later(0.01 + _ASK_LAG, lambda: _feed_ask(ticker))

        bids, asks = await rig.transport.depth_snapshot(contract)

        assert bids == [(_BID, _BID_SIZE)]
        assert asks == [(_ASK, _ASK_SIZE)], "snapshot returned after bids only; asks were dropped"

    async def test_one_sided_book_returns_bids_and_empty_asks_within_timeout(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        contract = await _open(rig)
        _call_later(0.01, lambda: _feed_bid(rig.ib._depth_ticker))

        started = time.monotonic()
        bids, asks = await rig.transport.depth_snapshot(contract)

        assert time.monotonic() - started < _TIMEOUT + _MARGIN
        assert bids == [(_BID, _BID_SIZE)]
        assert asks == []

    async def test_both_sides_together_return_promptly(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        contract = await _open(rig)
        ticker = rig.ib._depth_ticker
        _call_later(
            0.01,
            lambda: _feed(ticker, _tick(1, 0, 0, 338.12, 120.0), _tick(0, 0, 0, 338.15, 80.0)),
        )

        started = time.monotonic()
        bids, asks = await rig.transport.depth_snapshot(contract)

        assert time.monotonic() - started < _TIMEOUT / 2
        assert bids == [(_BID, _BID_SIZE)]
        assert asks == [(_ASK, _ASK_SIZE)]

    async def test_second_snapshot_on_populated_stream_returns_both_sides_immediately(
        self,
    ) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        contract = await _open(rig)
        ticker = rig.ib._depth_ticker
        handle = rig.transport.subscribe("depth", contract, lambda book: None)  # opens the stream
        _feed_bid(ticker)
        _feed_ask(ticker)  # the stream is fully populated before any snapshot is taken

        started = time.monotonic()
        bids, asks = await rig.transport.depth_snapshot(contract)

        handle.close()
        assert time.monotonic() - started < 0.2
        assert bids == [(_BID, _BID_SIZE)]
        assert asks == [(_ASK, _ASK_SIZE)]


def _depth_error(rig: Rig, code: int) -> None:
    """Fire IB error *code* against the depth stream's reqId (the stream is open by now)."""
    rig.ib.errorEvent(rig.ib._depth_req_ids[-1], code, "injected", None)


class TestDepthSnapshotFailureAndWarnings:
    """Codex review of #451: stream failure and soft warnings versus the one-sided fallback."""

    async def test_stream_failure_354_after_bids_raises_not_partial_book(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)
        _call_later(0.01, lambda: _feed_bid(rig.ib._depth_ticker))
        _call_later(0.05, lambda: _depth_error(rig, 354))

        with pytest.raises(MarketDataPermissionError):
            await rig.transport.depth_snapshot(contract)
        await rig.gateway.stop()

    async def test_stream_failure_between_waiter_cycles_must_not_yield_stale_depth(self) -> None:
        rig = _rig(market_data_timeout=0.2)
        await rig.gateway.start()
        contract = await _open(rig)

        def bid_then_failure() -> None:
            _feed_bid(rig.ib._depth_ticker)  # resolves the snapshot's current waiter
            _depth_error(rig, 354)  # lands before the wait loop registers its next waiter

        _call_later(0.01, bid_then_failure)

        with pytest.raises(MarketDataPermissionError):
            await rig.transport.depth_snapshot(contract)
        await rig.gateway.stop()

    async def test_disconnect_after_bids_raises_not_partial_book(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)
        _call_later(0.01, lambda: _feed_bid(rig.ib._depth_ticker))
        _call_later(0.05, rig.ib.simulate_drop)

        with pytest.raises(ConnectionLostError):
            await rig.transport.depth_snapshot(contract)
        await rig.gateway.stop()

    async def test_soft_warning_with_bids_only_returns_bids(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)
        _call_later(0.01, lambda: _feed_bid(rig.ib._depth_ticker))
        _call_later(0.02, lambda: _depth_error(rig, 10090))

        bids, asks = await rig.transport.depth_snapshot(contract)

        assert bids == [(_BID, _BID_SIZE)]
        assert asks == []
        await rig.gateway.stop()

    async def test_soft_warning_with_no_rows_still_raises_permission_error(self) -> None:
        rig = _rig(market_data_timeout=0.2)
        await rig.gateway.start()
        contract = await _open(rig)
        _call_later(0.01, lambda: _depth_error(rig, 10090))

        with pytest.raises(MarketDataPermissionError):
            await rig.transport.depth_snapshot(contract)
        await rig.gateway.stop()

    async def test_same_callback_complete_book_then_354_raises_not_stale_book(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)

        def complete_book_then_failure() -> None:
            _feed(rig.ib._depth_ticker, _tick(1, 0, 0, 338.12, 120.0), _tick(0, 0, 0, 338.15, 80.0))
            _depth_error(rig, 354)  # same callback: the snapshot has not resumed yet

        _call_later(0.01, complete_book_then_failure)

        with pytest.raises(MarketDataPermissionError):
            await rig.transport.depth_snapshot(contract)
        await rig.gateway.stop()

    async def test_same_callback_complete_book_then_drop_raises_not_stale_book(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)

        def complete_book_then_drop() -> None:
            _feed(rig.ib._depth_ticker, _tick(1, 0, 0, 338.12, 120.0), _tick(0, 0, 0, 338.15, 80.0))
            rig.ib.simulate_drop()  # same callback: the snapshot has not resumed yet

        _call_later(0.01, complete_book_then_drop)

        with pytest.raises(ConnectionLostError):
            await rig.transport.depth_snapshot(contract)
        await rig.gateway.stop()

    @pytest.mark.parametrize("cached", [True, False], ids=["cached_stream_A", "uncached_B"])
    async def test_snapshot_after_reopened_socket_returns_fresh_book_cached_or_not(
        self, cached: bool
    ) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)
        handle = None
        if cached:  # a bid-only stream is already cached for the contract
            handle = rig.transport.subscribe("depth", contract, lambda book: None)
            _feed_bid(rig.ib._depth_ticker)

        reopened = asyncio.Event()
        release = asyncio.Event()
        original = rig.ib.connectAsync

        async def gated_connect(**kwargs: object) -> None:
            await original(**kwargs)
            reopened.set()  # socket is open again ...
            await release.wait()  # ... but streams are not yet reconciled

        rig.ib.connectAsync = gated_connect  # type: ignore[method-assign]
        rig.ib.simulate_drop()
        await asyncio.wait_for(reopened.wait(), timeout=_TIMEOUT)

        ticker = rig.ib._depth_ticker
        _call_later(0.02, release.set)  # reconcile (resubscribe) happens after the snapshot starts
        _call_later(
            0.06, lambda: _feed(ticker, _tick(1, 0, 0, 338.12, 120.0), _tick(0, 0, 0, 338.15, 80.0))
        )

        bids, asks = await rig.transport.depth_snapshot(contract)

        assert bids == [(_BID, _BID_SIZE)]
        assert asks == [(_ASK, _ASK_SIZE)]
        if handle is not None:
            handle.close()
        await rig.gateway.stop()

    async def test_same_failure_raises_fresh_exception_per_snapshot(self) -> None:
        rig = _rig(market_data_timeout=_TIMEOUT)
        await rig.gateway.start()
        contract = await _open(rig)
        first = asyncio.ensure_future(rig.transport.depth_snapshot(contract))
        second = asyncio.ensure_future(rig.transport.depth_snapshot(contract))
        _call_later(0.02, lambda: _depth_error(rig, 354))

        results = await asyncio.gather(first, second, return_exceptions=True)

        exc1, exc2 = results
        assert isinstance(exc1, MarketDataPermissionError)
        assert type(exc2) is type(exc1)
        assert str(exc1) == str(exc2)
        assert exc1 is not exc2, (
            "one exception instance shared across callers accumulates tracebacks"
        )
        await rig.gateway.stop()

    @pytest.mark.parametrize("side", ["bids", "asks"])
    async def test_one_sided_book_returns_populated_side_and_releases_stream(
        self, side: str
    ) -> None:
        rig = _rig(market_data_timeout=0.2, depth_idle_release=_IDLE_SHORT)
        contract = await _open(rig)
        feed = _feed_bid if side == "bids" else _feed_ask
        _call_later(0.01, lambda: feed(rig.ib._depth_ticker))

        bids, asks = await rig.transport.depth_snapshot(contract)

        expected = [(_BID, _BID_SIZE)] if side == "bids" else [(_ASK, _ASK_SIZE)]
        assert (bids if side == "bids" else asks) == expected
        assert (asks if side == "bids" else bids) == []
        assert rig.ib._cancel_mkt_depth_calls == []  # idle window not yet elapsed
        await asyncio.sleep(_PAST_IDLE)
        assert rig.ib._cancel_mkt_depth_calls == [contract], "stream ref leaked on fallback path"
