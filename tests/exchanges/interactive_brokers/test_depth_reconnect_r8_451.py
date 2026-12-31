"""Acceptance tests for #450/#451 (Codex round 8): reconnect supervisor and replay edge cases.

Pinned behaviour:
- A second socket drop while the reconnect supervisor replays depth (delivered from a
  subscriber's ``on_error``) never lets the supervisor publish ``connected`` on a dead socket:
  it retries, and only a real reconnect publishes ``connected``; depth then serves fresh rows.
- A genuine 1101 that arrives while a follow-up replay pass runs is not lost: the stream opened
  by that pass's ``on_error`` is re-requested, and the total request count stays bounded.
- Changing a resolved contract's native ``conId`` after its depth handle opened never leaks the
  market-data line: closing releases it and a later subscribe is not refused.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from market_connector.contracts.protocols import ResolvedContract
from market_connector.exchanges.interactive_brokers.ib_gateway import IbGatewayGateway
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from .test_depth_reconnect_lifecycle_451 import (
    _NEW_ASKS,
    _NEW_ASKS_OUT,
    _NEW_BIDS,
    _NEW_BIDS_OUT,
    _SETTLE,
    _TIMEOUT,
    Env,
    _result,
    _seed,
)
from .test_depth_reconnect_r7_451 import _CALL_BUDGET, R7Ib
from .test_persistent_market_data import _IB_PATH, FakeResolver, _feed_levels

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = pytest.mark.timeout(15)  # a hang fails fast

_IDLE = 0.05  # depth_idle_release of the line-leak fixture


async def _build_env(spec: IbConnectionSpec) -> tuple[Env, IbGatewayGateway]:
    ib = R7Ib()
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(spec)
    resolver = FakeResolver()
    gateway = IbGatewayGateway(transport=transport, signer=MagicMock(), contract_resolver=resolver)
    await gateway.start()
    contract = await resolver.resolve_from_pair("AAPL-USD")
    other = await resolver.resolve_from_pair("MSFT-USD")
    return Env(gateway, transport, ib, contract, other), gateway


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    spec = IbConnectionSpec(
        market_data_timeout=_TIMEOUT, reconnect_initial_delay=0.01, reconnect_max_delay=0.01
    )
    world, gateway = await _build_env(spec)
    yield world
    for task in world.tasks:
        task.cancel()
    await gateway.stop()


@pytest.fixture
async def one_line_env() -> AsyncIterator[Env]:
    spec = IbConnectionSpec(
        market_data_timeout=_TIMEOUT,
        market_data_lines=1,
        depth_idle_release=_IDLE,
        reconnect_initial_delay=0.01,
        reconnect_max_delay=0.01,
    )
    world, gateway = await _build_env(spec)
    yield world
    for task in world.tasks:
        task.cancel()
    await gateway.stop()


def _ib(env: Env) -> R7Ib:
    assert isinstance(env.ib, R7Ib)
    return env.ib


async def _until(predicate: Callable[[], bool], timeout: float = 2.0) -> bool:
    """Poll *predicate* every few ms; False when it never became true within *timeout*."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return predicate()


class TestSecondDropDuringReplay:
    async def test_supervisor_never_publishes_connected_on_a_dead_socket(self, env: Env) -> None:
        states: list[tuple[str, bool]] = []
        publish = env.transport._publish_state

        def record(state: str, code: int | None = None, message: str = "") -> None:
            states.append((state, env.ib.isConnected()))
            publish(state, code, message)

        env.transport._publish_state = record  # type: ignore[method-assign]
        dropped = False

        def drop_again(_exc: Exception) -> None:
            nonlocal dropped
            if not dropped:
                dropped = True
                env.ib.simulate_drop()  # drop #2, delivered from inside the replay

        failing = env.transport.subscribe(
            "depth", env.contract, lambda b: None, on_error=drop_again
        )
        healthy = _seed(env, env.other, [], [])
        _ib(env).depth_failures = 1  # the first replay request (stream A) raises

        env.ib.simulate_drop()  # drop #1 starts the supervisor

        reconnected = await _until(
            lambda: (
                env.ib.isConnected() and any(state == "connected" and up for state, up in states)
            )
        )
        bogus = [s for s in states if s[0] == "connected" and not s[1]]
        assert not bogus, f"'connected' published while the socket was down: {states}"
        assert dropped, "the second drop was never delivered"
        assert reconnected, f"never really reconnected after the second drop: {states}"

        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)
        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        snap_other = env.snapshot(env.other)
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.other), _NEW_BIDS, _NEW_ASKS)
        assert await _result(snap_other) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        failing.close()
        healthy.close()


class TestFresh1101DuringFollowUp:
    async def test_stream_reopened_in_the_follow_up_is_re_requested_after_a_1101(
        self, env: Env
    ) -> None:
        keep: list[Any] = []
        calls = 0
        calls_at_1101: list[int] = []

        def reopen(_exc: Exception) -> None:
            nonlocal calls
            calls += 1
            keep.append(
                env.transport.subscribe("depth", env.contract, lambda b: None, on_error=reopen)
            )
            if calls == 1:
                env.transport.resubscribe_all(cancel_old=True)  # asks for the follow-up pass
            elif calls == 2:
                # Inside the follow-up: replays now succeed and a genuine 1101 arrives, which
                # invalidates the server-side request of the stream just reopened.
                _ib(env).alternate = False
                _ib(env)._live.clear()
                calls_at_1101.append(_ib(env).depth_calls)
                env.ib.errorEvent(-1, 1101, "data lost", None)

        keep.append(env.transport.subscribe("depth", env.contract, lambda b: None, on_error=reopen))
        before = _ib(env).depth_calls
        _ib(env).alternate = True  # replay requests fail, the reopens succeed

        env.transport.resubscribe_all(cancel_old=True)
        for _ in range(5):  # let the loop run a few turns
            await asyncio.sleep(_SETTLE / 5)

        assert calls == 2, f"expected the two on_error reopens, saw {calls}"
        assert _ib(env).depth_calls > calls_at_1101[0], "the 1101 never re-requested the stream"
        assert env.contract in _ib(env)._live, "reopened stream stayed dead after the 1101"
        issued = _ib(env).depth_calls - before
        assert issued <= _CALL_BUDGET, f"replay issued {issued} requests (runaway)"
        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)
        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)


class TestNativeConIdChangeLeak:
    @pytest.mark.parametrize("mutate_before_close", [True, False], ids=["before", "after_close"])
    async def test_changing_the_native_con_id_does_not_leak_the_line(
        self, one_line_env: Env, mutate_before_close: bool
    ) -> None:
        env = one_line_env
        native = env.contract
        resolved = ResolvedContract(
            ref=MagicMock(), native=native, contract_id="AAPL-RES", metadata={}
        )
        handle = env.transport.subscribe("depth", resolved, lambda b: None)
        assert env.transport.market_data_lines_in_use == 1

        if mutate_before_close:
            native.conId = 999
        handle.close()
        if not mutate_before_close:
            native.conId = 999  # changed before the idle expiry
        await asyncio.sleep(_IDLE * 4)  # idle release fires

        assert env.transport.market_data_lines_in_use == 0, "line leaked after the conId change"
        # A leaked line makes this raise MarketDataLinesExhaustedError.
        again = env.transport.subscribe("depth", env.other, lambda b: None)
        again.close()
