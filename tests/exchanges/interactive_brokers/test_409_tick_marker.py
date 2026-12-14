"""Goal-first acceptance tests for #409: no-last-trade marker vs a real IND (-1, 0) tick.

ib_async's wrapper judges each tick-by-tick tick when it ARRIVES (``_isNoLastTrade`` against
``ticker.close`` at that moment): a (-1, 0) tick is the no-last-trade marker iff the contract
is not IND/"" or a close > 0 is known at that moment. A real IND (-1, 0) tick is
value-identical to a marker. The transport's trade subscribers must receive EXACTLY the ticks
ib_async treated as real, even when ``ticker.close`` changes inside one socket batch.

Harness: length-prefixed protobuf frames are fed to the real ``ib_async.Client``
(``_onSocketHasData``, one call == one network batch), decoded by the real ``Decoder`` into the
real ``Wrapper``. No wrapper method is called by a test. Expected deliveries are computed here
from the same frame script with the published rule (verdict at arrival), never by calling
transport internals.

No IB Gateway needed; IB is faked around a real wrapper and client.
"""

from __future__ import annotations

import gc
import math
import struct
import time
import types
from typing import Any
from unittest.mock import patch

import pytest

from market_connector.contracts.instrument import InstrumentRef, InstrumentType
from market_connector.contracts.protocols import ResolvedContract

from ._doubles import FakeClient, FakeEvent, MockIb
from .test_v3_boundary_404_r6 import ACCT

pytest.importorskip("ib_async")

from ib_async import Contract  # noqa: E402
from ib_async._pb import HistoricalTickLast_pb2, TickByTickData_pb2, TickPrice_pb2  # noqa: E402
from ib_async._pb_msgids import PROTOBUF_MSG_ID  # noqa: E402
from ib_async._subscriptions import TickByTickSub  # noqa: E402
from ib_async.client import Client  # noqa: E402
from ib_async.wrapper import Wrapper  # noqa: E402

_BASE_TIME = 1_700_000_000
_TICK_PRICE = 1  # canonical msgId of TickPrice
_TICK_BY_TICK = 99  # canonical msgId of TickByTickData
_CLOSE_TICK_TYPE = 9
_ALL_LAST = 1

Message = tuple[Any, ...]  # ("close", price) | ("trade", wire_id, price, size)


class _WireClient(FakeClient):
    """FakeClient that also accepts the wire cancel a real subscription close sends."""

    def cancelTickByTickData(self, req_id: int) -> None:  # noqa: N802
        self._owner.event_log.append(f"wire-cancel-{req_id}")


class _SocketIb(MockIb):
    """MockIb whose tick-by-tick requests go through a REAL Wrapper/registry, plus the real
    ``Client`` that owns the socket-bytes entry point (built before the transport hooks in)."""

    def __init__(self) -> None:
        super().__init__()
        self.updateEvent = FakeEvent()  # noqa: N815  (read by Wrapper.tcpDataProcessed)
        self.pendingTickersEvent = FakeEvent()  # noqa: N815  (likewise)
        self.client = _WireClient(self)
        self.wrapper = Wrapper(self)
        self.tick_req_id: int | None = None
        self.socket_client = Client(self.wrapper)
        self.socket_client._serverVersion = Client.MaxClientVersion  # noqa: SLF001

    def reqTickByTickData(  # noqa: N802
        self,
        contract: Any,
        tickType: str,  # noqa: N803
        numberOfTicks: int = 0,  # noqa: N803
        ignoreSize: bool = False,  # noqa: N803
    ) -> Any:
        """Mirror of ib_async.IB.reqTickByTickData without the socket send."""
        self.req_tick_by_tick_calls.append(contract)
        registry = self.wrapper.subscriptions
        existing = registry.find_market_data_for_contract(contract, tickType)
        if existing is not None:
            return existing.ticker
        req_id = self.client.getReqId()
        ticker = registry.get_or_create_ticker(contract)
        sub = TickByTickSub(reqId=req_id, contract=contract, ticker=ticker, tickType=tickType)
        with registry.sending(sub):
            pass
        self.tick_req_id = req_id
        return ticker

    def cancelTickByTickData(self, contract: Any, tickType: str) -> None:  # noqa: N802, N803
        """Mirror of ib_async.IB.cancelTickByTickData: closing the last stream ends the ticker."""
        self._cancel_tick_by_tick_calls.append((contract, tickType))
        sub = self.wrapper.subscriptions.find_market_data_for_contract(contract, tickType)
        if sub is not None:
            sub.close()


def _frame(canonical_id: int, message: Any) -> bytes:
    body = struct.pack(">I", PROTOBUF_MSG_ID + canonical_id) + message.SerializeToString()
    return struct.pack(">I", len(body)) + body


def _encode(req_id: int, message: Message) -> bytes:
    if message[0] == "close":
        return _frame(
            _TICK_PRICE,
            TickPrice_pb2.TickPrice(reqId=req_id, tickType=_CLOSE_TICK_TYPE, price=message[1]),
        )
    _, wire_id, price, size = message
    inner = HistoricalTickLast_pb2.HistoricalTickLast(
        time=_BASE_TIME + wire_id, price=price, size=str(size), exchange="", specialConditions=""
    )
    return _frame(
        _TICK_BY_TICK,
        TickByTickData_pb2.TickByTickData(
            reqId=req_id, tickType=_ALL_LAST, historicalTickLast=inner
        ),
    )


def _is_valid_close(close: float | None) -> bool:
    return close is not None and math.isfinite(close) and close > 0


class _Rig:
    """A transport over the socket-path IB, with helpers to subscribe and feed batches."""

    def __init__(self, transport: Any, ib: _SocketIb, sec_type: str) -> None:
        self.transport = transport
        self.ib = ib
        self.sec_type = sec_type
        self.contract = Contract(conId=416904, symbol="SPX", secType=sec_type, exchange="CBOE")
        self.close: float | None = None  # the model of ticker.close for the CURRENT ticker

    def subscribe(self, contract: Any = None) -> tuple[Any, list[Any]]:
        received: list[Any] = []
        handle = self.transport.subscribe("trades", contract or self.contract, received.append)
        return handle, received

    @property
    def ticker(self) -> Any:
        return self.ib.wrapper.subscriptions.get_ticker(self.ib.tick_req_id)

    def encode(self, messages: tuple[Message, ...]) -> bytes:
        return b"".join(_encode(self.ib.tick_req_id, m) for m in messages)

    def expected(self, messages: tuple[Message, ...]) -> list[int]:
        """Wire ids ib_async judges real, verdict at arrival; advances the close model."""
        real: list[int] = []
        for message in messages:
            if message[0] == "close":
                if _is_valid_close(message[1]):
                    self.close = message[1]
                continue
            _, wire_id, price, size = message
            is_marker = (
                price == -1
                and size == 0
                and (self.sec_type not in {"IND", ""} or _is_valid_close(self.close))
            )
            if not is_marker:
                real.append(wire_id)
        return real

    def feed(self, *messages: Message) -> list[int]:
        """Deliver *messages* as ONE socket read; return the ids that should be published."""
        expected = self.expected(messages)
        self.ib.socket_client._onSocketHasData(self.encode(messages))  # noqa: SLF001
        return expected

    def resubscribe(self) -> None:
        """New ticker (no close known), as a transport resubscribe gives."""
        self.transport.resubscribe_all(cancel_old=True)
        self.close = None


def _ids(received: list[Any]) -> list[int]:
    return [int(t.time.timestamp()) - _BASE_TIME for t in received]


async def _open(sec_type: str = "IND") -> _Rig:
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
    rig = _Rig(transport, ib, sec_type)
    return rig


def _resolved(native: Any) -> ResolvedContract:
    return ResolvedContract(
        ref=InstrumentRef(symbol="SPX", instrument_type=InstrumentType.STOCK, quote_currency="USD"),
        native=native,
        contract_id=str(native.conId),
        metadata={},
    )


_REAL = ("trade", 1, -1.0, 0)
_MARKER = ("trade", 2, -1.0, 0)


# --------------------------------------------------------------------------- A1


async def test_a1_ind_first_update_close_arrives_mid_batch() -> None:
    rig = await _open()
    _, received = rig.subscribe()

    expected = rig.feed(("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0))

    assert expected == [1]
    assert _ids(received) == [1]


# --------------------------------------------------------------------------- A2


@pytest.mark.parametrize(
    "batch2",
    [
        (("trade", 1, -1.0, 0), ("trade", 2, 101.5, 3)),
        (("trade", 1, -1.0, 0), ("close", 200.0), ("trade", 2, 101.5, 3)),
        (("trade", 2, 101.5, 3), ("trade", 1, -1.0, 0)),
    ],
    ids=["marker-then-trade", "close-update-between", "trade-then-marker"],
)
async def test_a2_close_known_from_previous_batch_makes_ind_minus_one_a_marker(
    batch2: tuple[Message, ...],
) -> None:
    rig = await _open()
    _, received = rig.subscribe()
    rig.feed(("close", 100.0))

    expected = rig.feed(*batch2)

    assert expected == [2]
    assert _ids(received) == [2]
    trade = received[0]
    assert (float(trade.price), float(trade.size)) == (101.5, 3.0)


# --------------------------------------------------------------------------- A3


@pytest.mark.parametrize("pre_close", [None, 100.0], ids=["no-close", "close-known"])
async def test_a3_non_ind_minus_one_zero_is_never_published(pre_close: float | None) -> None:
    rig = await _open(sec_type="STK")
    _, received = rig.subscribe()
    if pre_close is not None:
        rig.feed(("close", pre_close))

    expected = rig.feed(
        ("trade", 1, -1.0, 0),
        ("trade", 2, 150.5, 10),
        ("close", 100.0),
        ("trade", 3, -1.0, 0),
        ("trade", 4, 151.25, 7),
    )

    assert expected == [2, 4]
    assert _ids(received) == [2, 4]
    assert [(float(t.price), float(t.size)) for t in received] == [(150.5, 10.0), (151.25, 7.0)]


# --------------------------------------------------------------------------- A4


async def test_a4_mixed_batches_publish_exactly_the_ticks_ib_async_judged_real() -> None:
    rig = await _open()
    _, received = rig.subscribe()
    script: list[tuple[Message, ...]] = [
        (("trade", 1, 150.0, 5), ("trade", 2, -1.0, 0), ("close", 100.0), ("trade", 3, -1.0, 0)),
        (("trade", 4, -1.0, 0), ("trade", 5, 151.0, 2), ("close", 120.0), ("trade", 6, -1.0, 0)),
        (("trade", 7, 152.0, 1), ("trade", 8, -1.0, 0), ("trade", 9, 153.0, 4)),
    ]
    expected: list[int] = []

    for batch in script:
        expected.extend(rig.feed(*batch))

    assert expected == [1, 2, 5, 7, 9]
    assert _ids(received) == expected


async def test_a4_fresh_ticker_mixed_first_batch() -> None:
    rig = await _open()
    _, received = rig.subscribe()

    expected = rig.feed(
        ("trade", 1, -1.0, 0),
        ("trade", 2, 150.0, 5),
        ("trade", 3, -1.0, 0),
        ("close", 100.0),
        ("trade", 4, -1.0, 0),
        ("trade", 5, 151.0, 6),
    )

    assert expected == [1, 2, 3, 5]
    assert _ids(received) == expected


# --------------------------------------------------------------------------- A5


async def test_a5_two_subscribers_on_the_same_underlying_ticker_both_get_the_sequence() -> None:
    rig = await _open()
    _, via_native = rig.subscribe(rig.contract)
    _, via_resolved = rig.subscribe(_resolved(rig.contract))

    expected = rig.feed(("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0))

    assert len(rig.ib.req_tick_by_tick_calls) >= 1
    assert expected == [1]
    assert _ids(via_native) == [1]
    assert _ids(via_resolved) == [1]


async def test_a5_two_subscriptions_on_the_same_symbol_both_get_the_sequence() -> None:
    rig = await _open()
    _, first = rig.subscribe()
    _, second = rig.subscribe()

    expected = rig.feed(
        ("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0), ("trade", 3, 150.5, 1)
    )

    assert expected == [1, 3]
    assert _ids(first) == _ids(second) == [1, 3]


# --------------------------------------------------------------------------- A6


async def test_a6_cancelling_one_subscription_leaves_the_other_correct() -> None:
    rig = await _open()
    first_handle, first = rig.subscribe()
    _, second = rig.subscribe()
    rig.feed(("trade", 1, -1.0, 0), ("close", 100.0))
    first_handle.close()
    first.clear()
    second.clear()

    expected = rig.feed(("trade", 2, -1.0, 0), ("trade", 3, 150.5, 4), ("trade", 4, 151.0, 2))

    assert expected == [3, 4]
    assert _ids(second) == [3, 4]
    assert first == []


async def test_a6_ticker_is_not_kept_alive_after_cancelling_all() -> None:
    rig = await _open()
    first_handle, _ = rig.subscribe()
    second_handle, _ = rig.subscribe()
    rig.feed(("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0))
    ticker = rig.ticker

    first_handle.close()
    second_handle.close()
    gc.collect()

    # Ticker has __slots__ without __weakref__, so check reachability from the transport
    # (not through the fake IB, whose real wrapper is ib_async's own business).
    assert not _reaches(rig.transport, ticker, skip=(rig.ib,))


def _reaches(root: Any, target: Any, skip: tuple[Any, ...]) -> bool:
    """True if *target* is reachable from *root* through referents (modules, classes and the
    *skip* objects are not entered; function globals are ignored)."""
    seen = {id(o) for o in skip}
    stack = [root]
    while stack:
        obj = stack.pop()
        if id(obj) in seen:
            continue
        seen.add(id(obj))
        if obj is target:
            return True
        if isinstance(obj, types.ModuleType | type):
            continue
        if isinstance(obj, types.FunctionType):
            stack.extend(obj.__closure__ or ())
            stack.extend(obj.__defaults__ or ())
            continue
        stack.extend(gc.get_referents(obj))
    return False


# --------------------------------------------------------------------------- A7


async def test_a7_resubscribe_after_cancel_follows_first_update_semantics() -> None:
    rig = await _open()
    handle, first = rig.subscribe()
    rig.feed(("close", 100.0), ("trade", 1, -1.0, 0))
    assert first == []
    handle.close()

    rig.close = None
    _, second = rig.subscribe()
    expected = rig.feed(("trade", 1, -1.0, 0), ("close", 100.0), ("trade", 2, -1.0, 0))

    assert expected == [1]
    assert _ids(second) == [1]


async def test_a7_resubscribe_all_gives_a_fresh_ticker_without_a_close() -> None:
    rig = await _open()
    _, received = rig.subscribe()
    rig.feed(("close", 100.0), ("trade", 1, -1.0, 0))
    rig.resubscribe()

    expected = rig.feed(("trade", 2, -1.0, 0), ("close", 100.0), ("trade", 3, -1.0, 0))

    assert expected == [2]
    assert _ids(received) == [2]


# --------------------------------------------------------------------------- A8


def _scale_script(count: int) -> tuple[Message, ...]:
    """*count* ticks (ids 1..count): every third a (-1, 0) marker, the rest real trades."""
    return tuple(
        ("trade", i, -1.0, 0) if i % 3 == 0 else ("trade", i, 100.0 + (i % 7), 1)
        for i in range(1, count + 1)
    )


async def _time_batch(count: int) -> float:
    """Best-of-3 wall time of one socket read of *count* tick frames over the transport path."""
    best = math.inf
    for _ in range(3):
        rig = await _open()
        _, received = rig.subscribe()
        rig.feed(("close", 100.0))
        script = _scale_script(count)
        data = rig.encode(script)
        expected = rig.expected(script)
        gc.collect()
        start = time.perf_counter()
        rig.ib.socket_client._onSocketHasData(data)  # noqa: SLF001
        best = min(best, time.perf_counter() - start)
        assert _ids(received) == expected
    return best


async def test_a8_transport_overhead_is_linear_in_ticks_per_batch() -> None:
    small = await _time_batch(1250)
    large = await _time_batch(5000)

    # Linear scaling is ~4x; quadratic would be ~16x. 10x leaves headroom for noise.
    assert large < 10 * small
