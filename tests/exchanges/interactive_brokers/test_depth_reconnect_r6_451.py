"""Acceptance tests for #450/#451 (Codex round 6): error 316 packets, deferred re-request, reentry.

Pinned behaviour:
- Depth deltas that arrive from the halted (old) subscription in the same packet as error 316
  never build a book: no subscriber and no snapshot sees a truncated one-level-per-side book.
  Only the fresh rows of the re-request (or a clear error) are ever served.
- The deferred 316 re-request does not overwrite the state of a replay (1101) that ran first:
  a soft 10090 warning on the replacement request survives, and one request / one line remain.
- A stream evicted by a failed replay is not resurrected by a reentrant ``resubscribe_all`` from
  a subscriber's ``on_error``: no uncounted wire request, no doubled deltas afterwards.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import MarketDataPermissionError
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
)
from .test_depth_reconnect_r4_451 import R4Ib
from .test_persistent_market_data import _IB_PATH, FakeResolver, _feed, _feed_levels, _tick

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_TWO_BIDS = [(150.0, 100.0), (149.5, 80.0)]
_TWO_ASKS = [(150.5, 50.0), (151.0, 60.0)]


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


def _ib(env: Env) -> R4Ib:
    assert isinstance(env.ib, R4Ib)
    return env.ib


class TestSamePacket316WithPendingDeltas:
    async def test_deltas_from_the_halted_subscription_never_build_a_book(self, env: Env) -> None:
        books: list[Any] = []
        handle = env.transport.subscribe("depth", env.contract, books.append)
        old_ticker = env.ib.live_ticker(env.contract)
        _feed_levels(old_ticker, _TWO_BIDS, _TWO_ASKS)
        books.clear()
        (req_id,) = env.ib.issued_req_ids

        # One packet: ib_async ends the request on 316, then emits the pending best-level deltas.
        env.ib.errorEvent(req_id, 316, "Market depth data has been HALTED", None)
        _ib(env).end_subscription(env.contract)
        _feed(old_ticker, _tick(1, 1, 0, 150.2, 10.0), _tick(0, 1, 0, 150.3, 11.0))
        snap = env.snapshot()  # queued before the deferred re-request runs

        await asyncio.sleep(_SETTLE)
        built = [b for b in books if b.bids or b.asks]
        assert not built, f"a subscriber got a book built from post-316 deltas: {built}"
        assert env.contract in _ib(env)._live, "the halted stream was not re-requested"
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)

        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        assert await env.transport.depth_snapshot(env.contract) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)
        handle.close()


class TestDeferredRerequestVersusReplay:
    async def test_soft_warning_on_replacement_request_survives_the_deferred_rerequest(
        self, env: Env
    ) -> None:
        handle = env.transport.subscribe("depth", env.contract, lambda book: None)
        _feed_levels(env.ib.live_ticker(env.contract), _TWO_BIDS, _TWO_ASKS)
        (req_id,) = env.ib.issued_req_ids

        halted = "Market depth data has been HALTED"
        env.ib.errorEvent(req_id, 316, halted, None)  # defers the re-request
        _ib(env).end_subscription(env.contract)
        env.ib.errorEvent(-1, 1101, "data lost")  # replay (cancel + re-request) runs first
        new_req_id = env.ib.issued_req_ids[-1]
        assert new_req_id != req_id, "the replay did not issue a replacement request"
        soft = "Part of requested market data is not subscribed"
        env.ib.errorEvent(new_req_id, 10090, soft, None)

        await asyncio.sleep(0)  # the deferred 316 re-request runs now
        snap = env.snapshot()

        with pytest.raises(MarketDataPermissionError):
            await _result(snap)
        assert len(_ib(env)._live) == 1, "more than one live request for the stream"
        assert env.transport.market_data_lines_in_use == 1
        handle.close()


class TestReentrantResubscribeFromOnError:
    @staticmethod
    def _fail_a_then_b_in_nested_replay(env: Env) -> list[Exception]:
        """A's replay fails and its on_error resubscribes all; B fails in that nested replay."""
        errors_b: list[Exception] = []
        env.transport.subscribe(
            "depth",
            env.contract,
            lambda book: None,
            on_error=lambda _exc: env.transport.resubscribe_all(),
        )
        env.transport.subscribe("depth", env.other, lambda book: None, on_error=errors_b.append)
        _ib(env).depth_failures = 2  # A's request fails, then B's request in the nested replay
        env.transport.resubscribe_all(cancel_old=True)
        return errors_b

    async def test_evicted_stream_is_not_requested_by_the_outer_replay(self, env: Env) -> None:
        errors_b = self._fail_a_then_b_in_nested_replay(env)

        assert len(errors_b) == 1, "the failed stream's subscriber was not told"
        assert not _ib(env)._live, f"uncounted wire request left: {list(_ib(env)._live)}"
        assert env.transport.market_data_lines_in_use == 0, "lines do not balance the requests"

    async def test_no_doubled_deltas_and_fresh_subscription_works(self, env: Env) -> None:
        self._fail_a_then_b_in_nested_replay(env)
        books: list[Any] = []

        handle = env.transport.subscribe("depth", env.other, books.append)  # user reopens B
        _feed_levels(env.ib.live_ticker(env.other), _NEW_BIDS, _NEW_ASKS)

        assert books, "the fresh subscription got no rows"
        assert len(books[-1].bids) == 1, "each delta was applied twice"
        assert len(books[-1].asks) == 1, "each delta was applied twice"
        assert env.transport.market_data_lines_in_use == 1
        handle.close()
