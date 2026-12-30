"""Acceptance tests for #450/#451 (Codex round 4): depth streams across messy reconnects.

Pinned behaviour:
- A second socket drop while the reconnect supervisor is already running invalidates the streams
  opened since the first drop: no pre-drop rows are ever served, and the replay re-subscribes them.
- A drop during the all-open-orders sync never lets the supervisor finish "connected" on a dead
  socket; once truly reconnected the depth streams are replayed.
- A subscription ib_async already ended (error 316) is re-requested or evicted at replay, never
  left as a dead handle holding a market-data line.
- Two handles on one instrument through different contract objects (native vs ResolvedContract)
  share the reqId route: an error 354 fails both.
- An ``on_error`` callback raising ``CancelledError`` during a failed replay does not abort the
  reconnect supervisor.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from market_connector.contracts.protocols import ResolvedContract
from market_connector.exchanges.interactive_brokers.exceptions import (
    ConnectionLostError,
    MarketDataPermissionError,
    MarketDataTimeoutError,
)
from market_connector.exchanges.interactive_brokers.ib_gateway import IbGatewayGateway
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from .test_depth_reconnect_lifecycle_451 import (
    _NEW_ASKS,
    _NEW_ASKS_OUT,
    _NEW_BIDS,
    _NEW_BIDS_OUT,
    _OLD_ASKS,
    _OLD_BIDS,
    _SETTLE,
    _TIMEOUT,
    Env,
    V3Ib,
    _drop_and_hold_reopen,
    _finish_reconnect,
    _is_pending,
    _result,
    _seed,
)
from .test_persistent_market_data import _IB_PATH, FakeResolver, _feed_levels

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from ._doubles import FakeTicker


class R4Ib(V3Ib):
    """V3Ib plus: a wrapper subscription registry, connected-only requests, ended subscriptions.

    - ``wrapper.subscriptions.find_market_data_for_contract`` answers like ib_async 3.1: the
      reqId of the live subscription for a contract.
    - ``reqMktDepth`` raises while the socket is closed, as ib_async does.
    - ``end_subscription`` models ib_async dropping a subscription itself (error 316).
    - ``drop_during_sync`` makes the next ``reqAllOpenOrdersAsync`` drop the socket mid-request.
    """

    def __init__(self) -> None:
        super().__init__()
        self._req_ids: dict[Any, int] = {}
        self.drop_during_sync = False
        self.wrapper = SimpleNamespace(
            subscriptions=SimpleNamespace(find_market_data_for_contract=self._find)
        )

    def _find(self, contract: Any, _kind: str) -> Any:
        req_id = self._req_ids.get(contract)
        if req_id is None or contract not in self._live:
            return None
        return SimpleNamespace(reqId=req_id)

    def reqMktDepth(  # noqa: N802, N803
        self,
        contract: object,
        numRows: int = 10,  # noqa: N803
        isSmartDepth: bool = True,  # noqa: N803
    ) -> FakeTicker:
        if not self.connected:
            raise ConnectionError("not connected")
        issued_before = len(self.issued_req_ids)
        ticker = super().reqMktDepth(contract, numRows, isSmartDepth)
        if len(self.issued_req_ids) > issued_before:
            self._req_ids[contract] = self.issued_req_ids[-1]
        return ticker

    def end_subscription(self, contract: Any) -> None:
        self._live.pop(contract, None)

    async def reqAllOpenOrdersAsync(self) -> list[object]:  # noqa: N802
        if self.drop_during_sync:
            self.drop_during_sync = False
            self.simulate_drop()
            raise ConnectionError("socket dropped during all-open-orders sync")
        return []


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    ib = R4Ib()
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


def _r4(env: Env) -> R4Ib:
    assert isinstance(env.ib, R4Ib)
    return env.ib


class TestSecondDropDuringReconnect:
    async def test_stream_opened_during_reconnect_is_invalidated_and_replayed_after_second_drop(
        self, env: Env
    ) -> None:
        release = await _drop_and_hold_reopen(env)  # drop #1; supervisor running, replay held
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)  # opened + populated meanwhile
        env.ib.simulate_drop()  # drop #2 before the replay completes
        await _finish_reconnect(env, release)

        assert env.contract in _r4(env)._live, "stream was not re-subscribed after the second drop"
        snap = env.snapshot()
        assert await _is_pending(snap), "snapshot served pre-drop rows after the second drop"
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle.close()

    async def test_snapshot_while_down_after_second_drop_never_returns_old_rows(
        self, env: Env
    ) -> None:
        await _drop_and_hold_reopen(env)  # drop #1; supervisor running, replay held
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)
        env.ib.simulate_drop()  # drop #2: socket is down and stays down for this test

        snap = env.snapshot()

        with pytest.raises((ConnectionLostError, MarketDataTimeoutError)):
            await _result(snap)
        handle.close()


class TestDropDuringOpenOrdersSync:
    async def test_supervisor_retries_after_sync_drop_and_replays_depth(self, env: Env) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)
        _r4(env).drop_during_sync = True
        env.ib.simulate_drop()  # drop #1; the reconnect's open-orders sync drops the socket again
        supervisor = env.transport._supervisor
        assert supervisor is not None
        await asyncio.wait_for(supervisor, timeout=2.0)

        assert env.ib.isConnected(), "supervisor finished on a dead socket"
        assert env.contract in _r4(env)._live, "depth stream was evicted, not replayed"
        assert env.transport.market_data_lines_in_use == 1
        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle.close()


class TestEndedSubscriptionBeforeReplay:
    async def test_subscription_ended_by_error_316_is_re_requested_or_evicted(
        self, env: Env
    ) -> None:
        release = await _drop_and_hold_reopen(env)
        snap = env.snapshot()  # opens a stream on the new connection
        await asyncio.sleep(_SETTLE)
        (req_id,) = env.ib.issued_req_ids
        env.ib.errorEvent(req_id, 316, "Market depth data has been HALTED", None)
        _r4(env).end_subscription(env.contract)  # ib_async removed the subscription itself
        await _finish_reconnect(env, release)
        await asyncio.sleep(_SETTLE)
        if env.contract in _r4(env)._live:
            _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        try:
            outcome: Any = await _result(snap)
        except MarketDataTimeoutError:
            pytest.fail("snapshot hung to the timeout on a dead depth subscription")
        except Exception as exc:  # noqa: BLE001 - any clear error is acceptable
            outcome = exc
        if not isinstance(outcome, Exception):
            assert outcome == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        assert env.contract in _r4(env)._live or env.transport.market_data_lines_in_use == 0, (
            "a dead handle keeps holding a market-data line"
        )


class TestContractAliasRouting:
    async def test_error_354_fails_both_handles_of_one_instrument(self, env: Env) -> None:
        native = env.contract
        resolved = ResolvedContract(
            ref=MagicMock(), native=native, contract_id="AAPL-ALIAS", metadata={}
        )
        errors_a: list[Exception] = []
        errors_b: list[Exception] = []
        handle_a = env.transport.subscribe(
            "depth", native, lambda book: None, on_error=errors_a.append
        )
        handle_b = env.transport.subscribe(
            "depth", resolved, lambda book: None, on_error=errors_b.append
        )
        (req_id,) = env.ib.issued_req_ids  # one ib_async subscription behind both handles

        env.ib.errorEvent(req_id, 354, "no market data permissions", None)

        assert isinstance(handle_a.error, MarketDataPermissionError), "first handle not failed"
        assert isinstance(handle_b.error, MarketDataPermissionError), "second handle not failed"
        assert len(errors_a) == 1
        assert len(errors_b) == 1
        assert env.transport.market_data_lines_in_use == 0


class TestOnErrorRaisingDuringFailedReplay:
    async def test_cancelled_error_from_on_error_does_not_abort_the_supervisor(
        self, env: Env
    ) -> None:
        def cancelling(_exc: Exception) -> None:
            raise asyncio.CancelledError

        errors_sibling: list[Exception] = []
        handle_a1 = env.transport.subscribe(
            "depth", env.contract, lambda book: None, on_error=cancelling
        )
        handle_a2 = env.transport.subscribe(
            "depth", env.contract, lambda book: None, on_error=errors_sibling.append
        )
        handle_b = _seed(env, env.other, [], [])
        release = await _drop_and_hold_reopen(env)
        env.ib.depth_failures = 1  # the first replay request (stream A) raises

        release.set()
        supervisor = env.transport._supervisor
        assert supervisor is not None
        await asyncio.wait({supervisor}, timeout=2.0)

        assert supervisor.done()
        assert not supervisor.cancelled(), "on_error CancelledError aborted the supervisor"
        assert supervisor.exception() is None
        assert handle_a1.closed
        assert handle_a2.closed, "sibling handle on the failed stream stayed open"
        assert len(errors_sibling) == 1
        assert env.other in _r4(env)._live, "later stream was not replayed"
        snap = env.snapshot(env.other)
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.other), _NEW_BIDS, _NEW_ASKS)
        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle_b.close()
