"""#409 review round 2: arrival verdicts survive an IB 1101 re-request in the SAME socket batch.

An L1 (market data) stream on the same contract keeps ib_async's pooled ticker, and its
``tickByTicks`` list, alive while the trades stream is cancelled and re-requested under a new
reqId. The ticks that arrived earlier in the batch must still be judged by the verdict ib_async
reached at their arrival, not by the batch-close ``ticker.close``.

Real protobuf frames go through ``Client._onSocketHasData``, reusing the rig of
``test_409_tick_marker``.
"""

from __future__ import annotations

import pytest

from .test_409_tick_marker import Message, _frame, _ids, _open, _Rig

pytest.importorskip("ib_async")
from ib_async._pb import ErrorMessage_pb2  # noqa: E402
from ib_async._subscriptions import MktDataSub  # noqa: E402

_ERROR = 4  # canonical msgId of ErrorMessage
_DATA_LOST = 1101


def _error_frame(code: int) -> bytes:
    return _frame(
        _ERROR, ErrorMessage_pb2.ErrorMessage(id=-1, errorCode=code, errorMsg="data lost")
    )


def _hold_ticker_with_l1(rig: _Rig) -> None:
    """Register a market-data stream on the contract so the pooled ticker outlives a cancel."""
    ib = rig.ib
    registry = ib.wrapper.subscriptions
    ticker = registry.get_or_create_ticker(rig.contract)
    sub = MktDataSub(reqId=ib.client.getReqId(), contract=rig.contract, ticker=ticker)
    with registry.sending(sub):
        pass


def _feed_then_1101(rig: _Rig, *messages: Message) -> list[int]:
    """One socket read: the *messages* ticks, then the 1101 frame, in that order."""
    expected = rig.expected(messages)
    old_id = rig.ib.tick_req_id
    data = rig.encode(messages) + _error_frame(_DATA_LOST)
    rig.ib.socket_client._onSocketHasData(data)  # noqa: SLF001
    assert rig.ib.tick_req_id != old_id  # the 1101 really re-requested the stream
    return expected


async def test_r2_verdicts_survive_same_batch_1101_rerequest() -> None:
    rig = await _open()
    _hold_ticker_with_l1(rig)
    _, received = rig.subscribe()

    expected = _feed_then_1101(
        rig, ("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0), ("trade", 3, 150.5, 2)
    )

    assert len(rig.ticker.tickByTicks) == 3  # the live list really survived the re-request
    assert expected == [1, 3]
    assert _ids(received) == [1, 3]


async def test_r2_marker_before_close_is_not_published_after_1101_and_next_batch_works() -> None:
    rig = await _open()
    _hold_ticker_with_l1(rig)
    _, received = rig.subscribe()
    rig.feed(("close", 100.0))

    expected = _feed_then_1101(rig, ("trade", 1, -1.0, 0), ("trade", 2, 151.0, 1))
    expected += rig.feed(("trade", 3, -1.0, 0), ("trade", 4, 152.0, 3))

    assert expected == [2, 4]
    assert _ids(received) == [2, 4]
