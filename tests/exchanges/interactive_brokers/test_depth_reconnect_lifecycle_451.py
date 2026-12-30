"""Acceptance tests for #450/#451 (Codex round 3): the depth stream across disconnect and reconnect.

Pinned behaviour:
- A snapshot never serves rows from before a disconnect. Once the socket reopens, cached and
  uncached contracts alike wait for the re-subscribed stream, then return only its fresh rows.
- ib_async 3 models: ``reqMktDepth`` on a contract with a live depth subscription returns the
  existing ticker and issues NO new reqId; a closed connection drops every subscription and the
  client reqId sequence restarts, so ids repeat after a reconnect. Error routing must survive both.
- A re-subscription that fails must not leave a dead stream cached holding a market-data line.
- A late tick on a pre-disconnect ticker never feeds the book.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import (
    ConnectionLostError,
    MarketDataPermissionError,
    MarketDataTimeoutError,
)
from market_connector.exchanges.interactive_brokers.ib_gateway import IbGatewayGateway
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from ._doubles import FakeTicker, MockIb
from .test_persistent_market_data import (
    _IB_PATH,
    FakeContract,
    FakeResolver,
    _call_later,
    _feed,
    _feed_levels,
    _tick,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine

_TIMEOUT = 0.5  # IbConnectionSpec.market_data_timeout used by the fixture
_SETTLE = 0.05  # how long a snapshot must demonstrably stay pending

_OLD_BIDS = [(150.0, 100.0)]
_OLD_ASKS = [(150.5, 50.0)]
_NEW_BIDS = [(200.0, 1.0)]
_NEW_ASKS = [(201.0, 2.0)]
_NEW_BIDS_OUT = [(Decimal("200.0"), Decimal("1.0"))]
_NEW_ASKS_OUT = [(Decimal("201.0"), Decimal("2.0"))]


class V3Ib(MockIb):
    """MockIb with the ib_async 3.1 depth semantics that matter for reconnects.

    - ``reqMktDepth`` on a contract with a live subscription returns the existing ticker and
      draws no reqId (ib.py:2307-2314).
    - The reqId comes from ``client.getReqId()`` (no ``wrapper.ticker2ReqId`` registry), and a
      closed connection drops every subscription and restarts the sequence (wrapper.py:764-796,
      client.py:144).
    - ``depth_failures`` makes the next N ``reqMktDepth`` calls raise.
    """

    def __init__(self) -> None:
        super().__init__()
        self.wrapper = SimpleNamespace()
        self.client.next_req_id = 1
        self._live: dict[Any, FakeTicker] = {}
        self.issued_req_ids: list[int] = []
        self.depth_failures = 0

    def live_ticker(self, contract: Any) -> FakeTicker:
        return self._live[contract]

    def reqMktDepth(  # noqa: N802, N803
        self,
        contract: object,
        numRows: int = 10,  # noqa: N803
        isSmartDepth: bool = True,  # noqa: N803
    ) -> FakeTicker:
        self.req_mkt_depth_calls.append(contract)
        if self.depth_failures > 0:
            self.depth_failures -= 1
            raise RuntimeError("simulated reqMktDepth failure")
        live = self._live.get(contract)
        if live is not None:
            return live  # ib_async 3: existing subscription, no new reqId
        ticker = FakeTicker()
        self._live[contract] = ticker
        self.issued_req_ids.append(self.client.getReqId())
        return ticker

    def cancelMktDepth(self, contract: object, isSmartDepth: bool = True) -> None:  # noqa: N802, N803
        self._live.pop(contract, None)
        super().cancelMktDepth(contract, isSmartDepth)

    def simulate_drop(self) -> None:
        self._live.clear()  # connectionClosed: every subscription is gone
        self.client.next_req_id = 1  # and the reqId sequence restarts
        super().simulate_drop()


@dataclass
class Env:
    gateway: IbGatewayGateway
    transport: IbGatewayTransport
    ib: V3Ib
    contract: FakeContract
    other: FakeContract
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def snapshot(self, contract: FakeContract | None = None) -> asyncio.Task[Any]:
        return self.spawn(self.transport.depth_snapshot(contract or self.contract))


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    ib = V3Ib()
    spec = IbConnectionSpec(
        market_data_timeout=_TIMEOUT, reconnect_initial_delay=0.01, reconnect_max_delay=0.01
    )
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(spec)
    resolver = FakeResolver()
    gateway = IbGatewayGateway(transport=transport, signer=MagicMock(), contract_resolver=resolver)
    await gateway.start()
    contract = await resolver.resolve_from_pair("AAPL-USD")
    other = await resolver.resolve_from_pair("MSFT-USD")
    world = Env(gateway, transport, ib, contract, other)
    yield world
    for task in world.tasks:
        task.cancel()
    await gateway.stop()


def _seed(env: Env, contract: FakeContract, bids: list, asks: list) -> Any:
    """Open (and hold) a depth stream for *contract*, then deliver the given pre-drop rows."""
    handle = env.transport.subscribe("depth", contract, lambda book: None)
    if bids or asks:
        _feed_levels(env.ib.live_ticker(contract), bids, asks)
    return handle


async def _drop_and_hold_reopen(env: Env, *, failed_attempts: int = 0) -> asyncio.Event:
    """Drop the socket; return once it is open again with the replay (re-subscribe) still held.

    The first *failed_attempts* reconnect attempts raise. Setting the returned event lets the
    reconnect finish, which re-subscribes every stream.
    """
    reopened = asyncio.Event()
    release = asyncio.Event()
    original = env.ib.connectAsync

    async def gated_connect(**kwargs: object) -> None:
        await original(**kwargs)
        reopened.set()
        await release.wait()

    env.ib.connectAsync = gated_connect  # type: ignore[method-assign]
    env.ib.connect_failures = failed_attempts
    env.ib.simulate_drop()
    await asyncio.wait_for(reopened.wait(), timeout=2.0)
    return release


async def _finish_reconnect(env: Env, release: asyncio.Event) -> None:
    release.set()
    supervisor = env.transport._supervisor
    assert supervisor is not None
    await asyncio.wait_for(supervisor, timeout=2.0)


async def _is_pending(task: asyncio.Task[Any]) -> bool:
    await asyncio.sleep(_SETTLE)
    return not task.done()


async def _result(task: asyncio.Task[Any]) -> Any:
    return await asyncio.wait_for(task, timeout=_TIMEOUT + 1.0)


class TestReopenedSocketBeforeReplay:
    async def test_cached_full_book_is_not_returned_until_replay_delivers_new_rows(
        self, env: Env
    ) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)
        release = await _drop_and_hold_reopen(env)

        snap = env.snapshot()
        assert await _is_pending(snap), "snapshot served pre-disconnect rows after socket reopen"
        await _finish_reconnect(env, release)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle.close()

    async def test_cached_bids_only_book_never_returned_when_replay_never_delivers(
        self, env: Env
    ) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, [])
        await _drop_and_hold_reopen(env)  # the replay stays held past the deadline

        snap = env.snapshot()

        with pytest.raises((ConnectionLostError, MarketDataTimeoutError)):
            await _result(snap)
        handle.close()

    @pytest.mark.parametrize("cached", [True, False], ids=["cached", "uncached"])
    async def test_cached_and_uncached_contracts_wait_for_fresh_rows(
        self, env: Env, cached: bool
    ) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS) if cached else None
        release = await _drop_and_hold_reopen(env)

        snap = env.snapshot()
        assert await _is_pending(snap), "snapshot returned before any fresh row arrived"
        await _finish_reconnect(env, release)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        if handle is not None:
            handle.close()

    async def test_failed_reconnect_attempt_then_success_still_serves_only_fresh_rows(
        self, env: Env
    ) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)
        release = await _drop_and_hold_reopen(env, failed_attempts=1)
        assert env.ib.connect_failures == 0  # the first attempt failed, the second reopened

        snap = env.snapshot()
        assert await _is_pending(snap), "snapshot served pre-disconnect rows after the retry"
        await _finish_reconnect(env, release)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle.close()


class TestLateTickOnOldTicker:
    @pytest.mark.parametrize("phase", ["before_replay", "after_replay"])
    async def test_late_tick_on_pre_disconnect_ticker_applies_no_rows(
        self, env: Env, phase: str
    ) -> None:
        handle = _seed(env, env.contract, [], [])
        old_ticker = env.ib.live_ticker(env.contract)
        release = await _drop_and_hold_reopen(env)
        if phase == "after_replay":
            await _finish_reconnect(env, release)

        _feed_levels(old_ticker, _OLD_BIDS, _OLD_ASKS)  # late tick on the dead session's ticker
        snap = env.snapshot()
        assert await _is_pending(snap), "a late tick on the old ticker fed the book"
        if phase == "before_replay":
            await _finish_reconnect(env, release)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle.close()


class TestIbAsync3ReplayReuse:
    async def test_error_354_for_the_original_reqid_still_fails_the_snapshot(
        self, env: Env
    ) -> None:
        release = await _drop_and_hold_reopen(env)
        snap = env.snapshot()  # opens a stream on the NEW connection
        await asyncio.sleep(_SETTLE)
        (req_id,) = env.ib.issued_req_ids
        await _finish_reconnect(env, release)
        assert env.ib.issued_req_ids == [req_id], "the double must reuse the live ticker"

        env.ib.errorEvent(req_id, 354, "no market data permissions", None)

        with pytest.raises(MarketDataPermissionError):
            await _result(snap)

    async def test_replay_of_an_already_live_stream_keeps_its_rows(self, env: Env) -> None:
        release = await _drop_and_hold_reopen(env)
        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.contract), _OLD_BIDS, [])  # bids already on the stream
        await _finish_reconnect(env, release)

        _feed(env.ib.live_ticker(env.contract), _tick(0, 0, 0, 150.5, 50.0))  # the ask follows

        assert await _result(snap) == (
            [(Decimal("150.0"), Decimal("100.0"))],
            [(Decimal("150.5"), Decimal("50.0"))],
        )


class TestFailedReplay:
    async def test_failed_replay_fails_waiter_releases_line_and_next_snapshot_reopens(
        self, env: Env
    ) -> None:
        contract = env.contract
        handle = _seed(env, contract, [], [])
        release = await _drop_and_hold_reopen(env)
        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        env.ib.depth_failures = 1  # the replay's reqMktDepth raises

        await _finish_reconnect(env, release)

        with pytest.raises(ConnectionLostError):
            await _result(snap)
        assert env.ib._cancel_mkt_depth_calls == [contract]
        assert env.transport.market_data_lines_in_use == 0

        requests_before = len(env.ib.req_mkt_depth_calls)
        _call_later(0.02, lambda: _feed_levels(env.ib.live_ticker(contract), _NEW_BIDS, _NEW_ASKS))
        assert await env.transport.depth_snapshot(contract) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        assert len(env.ib.req_mkt_depth_calls) == requests_before + 1
        handle.close()


class TestReqIdCollision:
    async def test_error_354_for_a_reused_reqid_fails_only_the_stream_that_owns_it(
        self, env: Env
    ) -> None:
        handle_a = _seed(env, env.contract, [], [])  # stream A holds reqId 1
        assert env.ib.issued_req_ids == [1]
        release = await _drop_and_hold_reopen(env)
        snap_b = env.snapshot(env.other)  # stream B gets reqId 1 on the new connection
        await asyncio.sleep(_SETTLE)
        assert env.ib.issued_req_ids == [1, 1], "the double must restart the reqId sequence"
        await _finish_reconnect(env, release)

        env.ib.errorEvent(1, 354, "no market data permissions", None)

        with pytest.raises(MarketDataPermissionError):
            await _result(snap_b)
        # A was re-subscribed and is unaffected: it still serves fresh rows
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)
        assert await env.transport.depth_snapshot(env.contract) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle_a.close()
