"""Real socket-path tests for the no-last-trade capture (#408, Codex round 3 HIGH).

The rig-based tests in ``test_406_funds_fallback_and_trade_close`` call the wrapper's methods
(``tcpDataArrived``, ``tickByTickAllLast``, ...) directly, so they pass even when the real
``ib_async.Client`` never reaches the transport's patched wrapper methods. ``Client.__init__``
caches ``wrapper.tcpDataArrived`` / ``wrapper.tcpDataProcessed`` (client.py:122-123) BEFORE the
transport hooks the wrapper, so a patched ``tcpDataArrived`` is bypassed on the real path.

Here the bytes are fed to ``Client._onSocketHasData``: length-prefixed protobuf frames, decoded
by the real ``Decoder`` into the real ``Wrapper``. The ``Client`` is built before the transport
exists, exactly as ``ib_async.IB.__init__`` does, and no wrapper method is called by a test.
One ``_onSocketHasData`` call is one network batch (arrive, decode every frame, process).

Assertions are on what the transport's subscribers receive, never on hook internals, except
the bounded-state test, which measures everything reachable from the transport.
"""

from __future__ import annotations

import gc
import struct
import sys
import types
from typing import Any
from unittest.mock import patch

import pytest

from .test_406_funds_fallback_and_trade_close import _BASE_TIME, _Stream, _WireIb
from .test_v3_boundary_404_r6 import ACCT

pytest.importorskip("ib_async")

from ib_async import Contract  # noqa: E402
from ib_async._pb import (  # noqa: E402
    HistoricalTickLast_pb2,
    TickByTickData_pb2,
    TickPrice_pb2,
)
from ib_async._pb_msgids import PROTOBUF_MSG_ID  # noqa: E402
from ib_async.client import Client  # noqa: E402

_TICK_PRICE = 1  # canonical msgId of TickPrice
_TICK_BY_TICK = 99  # canonical msgId of TickByTickData
_CLOSE_TICK_TYPE = 9
_ALL_LAST = 1

_MARKER_BATCHES = 50
_ROUNDS = 12


class _SocketIb(_WireIb):
    """_WireIb plus the real ``ib_async.Client`` that owns the socket-bytes entry point.

    Built in ``__init__`` before the transport hooks the wrapper, like ``IB.__init__``. The
    handshake is not replayed (it would start the API and send on a socket); the negotiated
    server version is set so ``_onSocketHasData`` treats every frame as post-handshake."""

    def __init__(self) -> None:
        super().__init__()
        self.socket_client = Client(self.wrapper)
        self.socket_client._serverVersion = Client.MaxClientVersion  # noqa: SLF001


def _frame(canonical_id: int, message: Any) -> bytes:
    body = struct.pack(">I", PROTOBUF_MSG_ID + canonical_id) + message.SerializeToString()
    return struct.pack(">I", len(body)) + body


def _close_frame(req_id: int, close: float) -> bytes:
    return _frame(
        _TICK_PRICE,
        TickPrice_pb2.TickPrice(reqId=req_id, tickType=_CLOSE_TICK_TYPE, price=close),
    )


def _trade_frame(req_id: int, wire_id: int, price: float, size: int) -> bytes:
    inner = HistoricalTickLast_pb2.HistoricalTickLast(
        time=_BASE_TIME + wire_id, price=price, size=str(size), exchange="", specialConditions=""
    )
    return _frame(
        _TICK_BY_TICK,
        TickByTickData_pb2.TickByTickData(
            reqId=req_id, tickType=_ALL_LAST, historicalTickLast=inner
        ),
    )


class _SocketStream(_Stream):
    """A trades subscription fed only through ``Client._onSocketHasData``."""

    def feed(self, *messages: tuple[Any, ...]) -> None:
        """Deliver *messages* (``("close", c)`` / ``("trade", wire_id, price, size)``) as one
        network batch through the real client."""
        req_id = self.ib.tick_req_id
        frames = []
        for message in messages:
            if message[0] == "close":
                frames.append(_close_frame(req_id, message[1]))
            else:
                _, wire_id, price, size = message
                frames.append(_trade_frame(req_id, wire_id, price, size))
        self.ib.socket_client._onSocketHasData(b"".join(frames))  # noqa: SLF001

    def resubscribe(self) -> None:
        """New ticker (no close known), as a transport resubscribe gives."""
        self.transport.resubscribe_all(cancel_old=True)


async def _open_socket(sec_type: str = "IND") -> _SocketStream:
    from market_connector.exchanges.interactive_brokers.specs import (  # noqa: PLC0415
        IbConnectionSpec,
    )
    from market_connector.exchanges.interactive_brokers.transport import (  # noqa: PLC0415
        IbGatewayTransport,
    )

    ib = _SocketIb()
    ib.managed_accounts = [ACCT]
    with patch("market_connector.exchanges.interactive_brokers.transport.IB", return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))
    await transport.connect()
    contract = Contract(conId=416904, symbol="SPX", secType=sec_type, exchange="CBOE")
    return _SocketStream(transport, ib, contract)


def _marker_batches(stream: _SocketStream, count: int, first_wire_id: int = 1000) -> None:
    """*count* batches that each hold only a no-last-trade marker (close known: (-1, 0))."""
    for i in range(count):
        stream.feed(("trade", first_wire_id + i, -1.0, 0))


# --------------------------------------------------------------------------- premise


async def test_the_client_has_cached_the_unhooked_tcp_callbacks() -> None:
    """Premise: the real Client reaches the wrapper through callbacks it cached at construction
    (client.py:122-123), so the real-path tests below exercise something the rig does not."""
    stream = await _open_socket()
    client = stream.ib.socket_client

    assert client._tcpDataArrived is not None  # noqa: SLF001
    assert client._tcpDataProcessed is not None  # noqa: SLF001
    stream.feed(("close", 100.0))
    assert stream.ticker.close == 100.0  # the real decode path reached the real wrapper


async def test_real_path_marker_is_judged_by_the_wrapper_and_not_delivered() -> None:
    stream = await _open_socket()
    stream.feed(("close", 100.0))

    stream.feed(("trade", 1, -1.0, 0), ("trade", 2, 150.5, 10))

    assert stream.delivered == [2]


# --------------------------------------------------------------------------- 1. delivery


async def test_valid_trade_after_many_marker_batches_is_delivered_every_time() -> None:
    """Markers freed between batches make id reuse likely; a stale marker id must never
    swallow a later valid trade."""
    stream = await _open_socket()
    stream.feed(("close", 100.0))
    expected: list[int] = []

    for round_no in range(_ROUNDS):
        _marker_batches(stream, _MARKER_BATCHES, first_wire_id=1000 * (round_no + 1))
        wire_id = round_no + 1
        stream.feed(("trade", wire_id, 150.5 + round_no, 10))
        expected.append(wire_id)

    assert stream.delivered == expected


async def test_valid_trade_directly_after_each_marker_batch_is_delivered() -> None:
    """Alternating marker / valid batches: the valid tick is allocated right after the marker
    tick was freed, the likeliest id reuse."""
    stream = await _open_socket()
    stream.feed(("close", 100.0))
    expected: list[int] = []

    for i in range(_MARKER_BATCHES * 2):
        stream.feed(("trade", 5000 + i, -1.0, 0))
        stream.feed(("trade", i + 1, 150.5, 10))
        expected.append(i + 1)

    assert stream.delivered == expected


async def test_real_index_minus_one_tick_is_delivered_after_many_marker_batches() -> None:
    """A fresh ticker (resubscribe) has no close, so its (-1, 0) is a real index value; markers
    recorded on the previous ticker must not swallow it."""
    stream = await _open_socket()
    expected: list[int] = []

    for round_no in range(_ROUNDS):
        stream.feed(("close", 100.0))
        _marker_batches(stream, _MARKER_BATCHES, first_wire_id=1000 * (round_no + 1))
        stream.resubscribe()
        wire_id = round_no + 1
        stream.feed(("trade", wire_id, -1.0, 0))  # no close on the new ticker: real
        expected.append(wire_id)

    assert stream.delivered == expected


# --------------------------------------------------------------------------- 2. never a marker


@pytest.mark.parametrize("marker_first", [True, False], ids=["marker-first", "valid-first"])
async def test_marker_is_never_delivered_when_sharing_a_batch_with_a_valid_trade(
    marker_first: bool,
) -> None:
    stream = await _open_socket()
    stream.feed(("close", 100.0))
    expected: list[int] = []

    for i in range(_MARKER_BATCHES):
        marker = ("trade", 5000 + i, -1.0, 0)
        valid = ("trade", i + 1, 150.5, 10)
        stream.feed(*((marker, valid) if marker_first else (valid, marker)))
        expected.append(i + 1)

    assert stream.delivered == expected


async def test_markers_are_never_delivered_after_the_hook_has_seen_many_batches() -> None:
    stream = await _open_socket()
    stream.feed(("close", 100.0))

    _marker_batches(stream, _MARKER_BATCHES * 4)

    assert stream.delivered == []


async def test_non_index_markers_are_never_delivered_and_valid_trades_always_are() -> None:
    stream = await _open_socket(sec_type="STK")
    expected: list[int] = []

    for i in range(_MARKER_BATCHES * 2):
        stream.feed(("trade", 5000 + i, -1.0, 0))
        stream.feed(("trade", i + 1, 150.5, 10))
        expected.append(i + 1)

    assert stream.delivered == expected


# --------------------------------------------------------------------------- 3. bounded state


def _footprint(root: Any, skip: tuple[Any, ...]) -> int:
    """Total number of elements held by the containers, closures and instances reachable from
    *root*, not descending into modules, classes or the objects in *skip*."""
    seen = {id(o) for o in skip}
    stack = [root]
    total = 0
    while stack:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if isinstance(obj, types.ModuleType | type | types.BuiltinFunctionType):
            continue
        if isinstance(obj, types.MethodType):
            stack.extend((obj.__self__, obj.__func__))
        elif isinstance(obj, types.FunctionType):
            stack.extend(obj.__closure__ or ())
            stack.extend(obj.__defaults__ or ())
        elif isinstance(obj, types.CellType):
            try:
                stack.append(obj.cell_contents)
            except ValueError:
                continue
        elif isinstance(obj, list | tuple | set | frozenset):
            total += len(obj)
            stack.extend(obj)
        elif isinstance(obj, dict):
            total += len(obj)
            stack.extend(obj.keys())
            stack.extend(obj.values())
        elif hasattr(obj, "__dict__"):
            stack.append(vars(obj))
    return total


async def test_hook_state_reachable_from_the_transport_does_not_grow_with_marker_batches() -> None:
    """Another consumer keeps every tick it sees alive (so ids cannot be reused), then many
    marker batches go through the real client. What the transport can reach must not grow."""
    stream = await _open_socket()
    kept: list[Any] = []
    stream.ticker.updateEvent += lambda ticker: kept.extend(ticker.tickByTicks)
    stream.feed(("close", 100.0))
    _marker_batches(stream, _MARKER_BATCHES)
    gc.collect()
    skip = (kept, stream.received)
    baseline = _footprint(stream.transport, skip)

    _marker_batches(stream, _MARKER_BATCHES * 10, first_wire_id=100_000)
    gc.collect()

    assert len(kept) >= _MARKER_BATCHES * 11  # the control really kept every marker tick alive
    assert _footprint(stream.transport, skip) == baseline


async def _refs_to_a_ticker_after_reset(*, markers: bool) -> int:
    """References still held to a ticker after a wrapper reset and a fresh subscription, for
    the same real-client traffic; only whether the ticks are markers differs."""
    stream = await _open_socket(sec_type="STK")
    for i in range(10):
        stream.feed(("trade", i + 1, *((-1.0, 0) if markers else (100.0, 1))))
    old = stream.ticker

    stream.ib.drop_connection()  # connectionClosed(): the wrapper and registry reset
    stream.transport.resubscribe_all(cancel_old=False)
    gc.collect()

    return sys.getrefcount(old)


async def test_a_wrapper_reset_after_real_path_markers_leaves_no_extra_references() -> None:
    control = await _refs_to_a_ticker_after_reset(markers=False)

    assert await _refs_to_a_ticker_after_reset(markers=True) == control


# --------------------------------------------------------------------------- 4. other consumers


async def test_other_consumers_see_ib_asyncs_ticks_unchanged_through_the_real_path() -> None:
    """After many marker batches, a listener on the ticker still reads the marker as (-1, 0)
    and a real IND (-1, 0) as (-1, 0), while transport subscribers get only the real ones."""
    stream = await _open_socket()
    seen: list[list[tuple[float, float]]] = []
    stream.ticker.updateEvent += lambda ticker: seen.append(
        [(t.price, t.size) for t in ticker.tickByTicks]
    )
    stream.feed(("close", 100.0))
    _marker_batches(stream, _MARKER_BATCHES)
    seen.clear()

    stream.feed(("trade", 1, -1.0, 0), ("trade", 2, 150.5, 10))

    assert seen == [[(-1.0, 0.0), (150.5, 10.0)]]
    assert stream.delivered == [2]

    stream.resubscribe()
    seen.clear()
    stream.ticker.updateEvent += lambda ticker: seen.append(
        [(t.price, t.size) for t in ticker.tickByTicks]
    )
    stream.feed(("trade", 3, -1.0, 0))  # no close on the new ticker: a real index value

    assert seen == [[(-1.0, 0.0)]]
    assert stream.delivered == [2, 3]
