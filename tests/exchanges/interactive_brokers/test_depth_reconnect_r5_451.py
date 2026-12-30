"""Acceptance tests for #450/#451 (Codex round 5): failed reconnects, aliases, error 316.

Pinned behaviour:
- A reconnect attempt that fails in the open-orders sync never leaves the transport blind to a
  later socket drop: after drop #2 no stream, even one opened in the sync window, serves a cache.
- Two handles on one instrument through different contract objects (native vs ResolvedContract)
  share ONE depth subscription: one request, one market-data line, one cancel when both are
  closed, a re-request on replay that serves both, and an ``on_error`` resubscribe that the
  error handling for the other alias does not cancel.
- Error 316 in steady state (no reconnect) never leaves a dead handle serving its cached book.
"""

from __future__ import annotations

import asyncio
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
    _drop_and_hold_reopen,
    _finish_reconnect,
    _result,
    _seed,
)
from .test_depth_reconnect_r4_451 import R4Ib
from .test_persistent_market_data import _IB_PATH, FakeResolver, _feed_levels

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_IDLE = 0.03  # IbConnectionSpec.depth_idle_release used by the fixture
_IDLE_WAIT = _IDLE * 4


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    ib = R4Ib()
    spec = IbConnectionSpec(
        market_data_timeout=_TIMEOUT,
        reconnect_initial_delay=0.01,
        reconnect_max_delay=0.01,
        depth_idle_release=_IDLE,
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


def _ib(env: Env) -> R4Ib:
    assert isinstance(env.ib, R4Ib)
    return env.ib


def _alias(env: Env) -> ResolvedContract:
    return ResolvedContract(
        ref=MagicMock(), native=env.contract, contract_id="AAPL-ALIAS", metadata={}
    )


def _halt(env: Env) -> None:
    """Error 316 ends the instrument's depth subscription inside ib_async."""
    (req_id,) = env.ib.issued_req_ids[-1:]
    env.ib.errorEvent(req_id, 316, "Market depth data has been HALTED", None)
    _ib(env).end_subscription(env.contract)


class TestFailedReconnectThenLaterDrop:
    async def test_drop_after_failed_reconnect_still_invalidates_stream_opened_in_sync_window(
        self, env: Env
    ) -> None:
        ib = _ib(env)
        reopened = asyncio.Event()
        gate = asyncio.Event()
        original = ib.connectAsync
        calls = 0

        async def gated_connect(**kwargs: object) -> None:
            nonlocal calls
            await original(**kwargs)
            calls += 1
            if calls == 2:  # reconnect #2: socket open and API ready, connectAsync still syncing
                reopened.set()
                await gate.wait()

        ib.connectAsync = gated_connect  # type: ignore[method-assign]
        ib.drop_during_sync = True  # reconnect #1 drops again inside the open-orders sync
        ib.simulate_drop()  # drop #1
        await asyncio.wait_for(reopened.wait(), timeout=2.0)

        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)  # opened in the sync window
        ib.connect_failures = 10**6  # the socket stays down after drop #2
        ib.simulate_drop()  # drop #2, while the failed attempt has detached the handler
        snap = env.snapshot()

        try:
            with pytest.raises((ConnectionLostError, MarketDataTimeoutError)):
                await _result(snap)
        finally:
            gate.set()
        handle.close()


class TestAliasUnification:
    async def test_two_aliases_issue_one_request_and_use_one_line(self, env: Env) -> None:
        handle_a = env.transport.subscribe("depth", env.contract, lambda book: None)
        handle_b = env.transport.subscribe("depth", _alias(env), lambda book: None)

        assert len(env.ib.req_mkt_depth_calls) == 1, "one instrument was requested twice"
        assert env.transport.market_data_lines_in_use == 1, "one request holds two lines"
        handle_a.close()
        handle_b.close()

    async def test_closing_one_alias_keeps_the_subscription_until_both_are_closed(
        self, env: Env
    ) -> None:
        books: list[Any] = []
        handle_a = env.transport.subscribe("depth", env.contract, lambda book: None)
        handle_b = env.transport.subscribe("depth", _alias(env), books.append)

        handle_a.close()
        await asyncio.sleep(_IDLE_WAIT)

        assert env.ib._cancel_mkt_depth_calls == [], (
            "closing one alias cancelled the shared request"
        )
        assert env.transport.market_data_lines_in_use == 1
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)
        assert books, "the open alias stopped receiving rows"

        handle_b.close()
        await asyncio.sleep(_IDLE_WAIT)

        assert env.ib._cancel_mkt_depth_calls == [env.contract]
        assert env.transport.market_data_lines_in_use == 0

    async def test_error_316_then_reconnect_replays_the_stream_for_both_aliases(
        self, env: Env
    ) -> None:
        books_a: list[Any] = []
        books_b: list[Any] = []
        release = await _drop_and_hold_reopen(env)
        handle_a = env.transport.subscribe("depth", env.contract, books_a.append)  # new connection
        _feed_levels(env.ib.live_ticker(env.contract), _OLD_BIDS, _OLD_ASKS)
        _halt(env)  # ib_async ends the request
        handle_b = env.transport.subscribe("depth", _alias(env), books_b.append)  # replacement
        await _finish_reconnect(env, release)
        await asyncio.sleep(_SETTLE)
        assert env.contract in _ib(env)._live, "the instrument was not re-requested"
        books_a.clear()
        books_b.clear()

        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert books_b, "the alias handle got no fresh rows"
        assert books_a, "the native handle was left on the dead ticker"
        assert await env.transport.depth_snapshot(env.contract) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle_a.close()
        handle_b.close()

    async def test_on_error_resubscribe_is_not_cancelled_by_the_other_alias_failure(
        self, env: Env
    ) -> None:
        replacement_books: list[Any] = []
        replacements: list[Any] = []
        errors_b: list[Exception] = []

        def resubscribe(_exc: Exception) -> None:
            replacements.append(
                env.transport.subscribe("depth", env.contract, replacement_books.append)
            )

        handle_a = env.transport.subscribe(
            "depth", env.contract, lambda book: None, on_error=resubscribe
        )
        handle_b = env.transport.subscribe(
            "depth", _alias(env), lambda book: None, on_error=errors_b.append
        )
        (req_id,) = env.ib.issued_req_ids

        env.ib.errorEvent(req_id, 354, "no market data permissions", None)

        assert isinstance(handle_a.error, MarketDataPermissionError)
        assert isinstance(handle_b.error, MarketDataPermissionError)
        assert len(errors_b) == 1
        assert len(replacements) == 1
        assert env.contract in _ib(env)._live, "the replacement request was cancelled"
        assert env.transport.market_data_lines_in_use == 1, "replacement leaked or lost its line"
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)
        assert replacement_books, "the replacement stream delivers no rows"
        replacements[0].close()


class TestSteadyStateError316:
    async def test_snapshot_after_316_never_returns_the_cached_book(self, env: Env) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)
        _halt(env)

        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        if env.contract in _ib(env)._live:
            _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        try:
            outcome: Any = await _result(snap)
        except MarketDataTimeoutError:
            pytest.fail("snapshot hung to the timeout on a dead depth subscription")
        except Exception as exc:  # noqa: BLE001 - any clear error is acceptable
            outcome = exc
        if not isinstance(outcome, Exception):
            assert outcome == (_NEW_BIDS_OUT, _NEW_ASKS_OUT), "served the pre-316 cached book"
        handle.close()

    async def test_dead_handle_does_not_hold_its_line_indefinitely(self, env: Env) -> None:
        handle = _seed(env, env.contract, _OLD_BIDS, _OLD_ASKS)
        _halt(env)
        await asyncio.sleep(_IDLE_WAIT)

        assert env.contract in _ib(env)._live or env.transport.market_data_lines_in_use == 0, (
            "a handle on an ended subscription keeps holding a market-data line"
        )
        handle.close()
