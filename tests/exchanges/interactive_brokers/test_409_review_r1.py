"""#409 review round 1: verdict alignment when the ticker also receives non-AllLast
tick-by-tick entries (MidPoint / BidAsk from another subscription on the same ticker).

Real protobuf frames go through ``Client._onSocketHasData``, reusing the rig of
``test_409_tick_marker``. Only the ticks ib_async judges real AllLast trades may be published.
"""

from __future__ import annotations

from typing import Any

import pytest

from .test_409_tick_marker import (
    _BASE_TIME,
    _TICK_BY_TICK,
    Message,
    _frame,
    _ids,
    _open,
    _Rig,
)

pytest.importorskip("ib_async")
from ib_async._pb import HistoricalTick_pb2, TickByTickData_pb2  # noqa: E402

_MID_POINT = 4  # IB tick-by-tick type of a MidPoint entry


def _mid_frame(req_id: int, wire_id: int, price: float) -> bytes:
    inner = HistoricalTick_pb2.HistoricalTick(time=_BASE_TIME + wire_id, price=price, size="0")
    return _frame(
        _TICK_BY_TICK,
        TickByTickData_pb2.TickByTickData(
            reqId=req_id, tickType=_MID_POINT, historicalTickMidPoint=inner
        ),
    )


def _feed_with_mid(rig: _Rig, *messages: Message) -> list[int]:
    """One socket read; ``("mid", id, price)`` entries are non-AllLast ticks on the ticker."""
    req_id = rig.ib.tick_req_id
    assert req_id is not None
    trades = tuple(m for m in messages if m[0] != "mid")
    expected = rig.expected(trades)
    chunks = [
        _mid_frame(req_id, m[1], m[2]) if m[0] == "mid" else rig.encode((m,)) for m in messages
    ]
    rig.ib.socket_client._onSocketHasData(b"".join(chunks))  # noqa: SLF001
    return expected


def _non_all_last(rig: _Rig) -> list[Any]:
    return [t for t in rig.ticker.tickByTicks if type(t).__name__ != "TickByTickAllLast"]


async def test_r1_midpoint_before_marker_and_real_trade_publishes_only_the_real_trade() -> None:
    rig = await _open()
    _, received = rig.subscribe()
    rig.feed(("close", 100.0))

    expected = _feed_with_mid(rig, ("mid", 10, 99.5), ("trade", 2, -1.0, 0), ("trade", 3, 101.5, 3))

    assert len(_non_all_last(rig)) == 1  # the MidPoint really sits in tickByTicks
    assert expected == [3]
    assert _ids(received) == [3]
    assert 10 not in _ids(received)


async def test_r1_midpoint_then_ind_trade_is_published_and_midpoint_never_is() -> None:
    rig = await _open()
    _, received = rig.subscribe()

    expected = _feed_with_mid(
        rig, ("mid", 10, 99.5), ("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0)
    )

    assert len(_non_all_last(rig)) == 1
    assert expected == [1]
    assert _ids(received) == [1]


async def test_r1_midpoint_between_trades_across_batches() -> None:
    rig = await _open()
    _, received = rig.subscribe()
    rig.feed(("close", 100.0))
    expected = _feed_with_mid(rig, ("trade", 1, -1.0, 0), ("mid", 10, 99.5), ("trade", 2, 5.0, 1))
    expected += _feed_with_mid(rig, ("mid", 11, 99.6), ("trade", 3, -1.0, 0), ("trade", 4, 6.0, 2))

    assert expected == [2, 4]
    assert _ids(received) == [2, 4]
