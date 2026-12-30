"""Acceptance tests for #450: a depth snapshot must include both sides when asks trail bids.

Live, IB sends bid rows before ask rows, so a snapshot that returns on the first non-empty
update is one-sided. Pinned behaviour: when asks follow the bids shortly after (well inside
``market_data_timeout``) the snapshot contains both sides; a book that is genuinely one-sided
still returns within ``market_data_timeout`` with the bids and ``asks == []`` (no hang, no raise).
"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import TYPE_CHECKING

from .test_persistent_market_data import _call_later, _feed, _rig, _tick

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
