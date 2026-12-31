"""Acceptance tests for #450/#451 (Codex round 7): bounded reentrant replay, consistent 10090.

Pinned behaviour:
- ``resubscribe_all`` returns promptly even when every replay request fails and each subscriber's
  ``on_error`` reopens the depth subscription and calls ``resubscribe_all`` again: the number of
  wire requests is bounded, the transport stays consistent (lines balance the live requests) and
  a later ``resubscribe_all`` restores the subscription once requests succeed.
- Concurrent waiters on one stream with a soft 10090 warning and no data all raise
  ``MarketDataPermissionError`` (L1 and depth): the first deadline releasing the stream must not
  turn the remaining waiters' error into ``MarketDataTimeoutError``.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import (
    MarketDataPermissionError,
)
from market_connector.exchanges.interactive_brokers.ib_gateway import IbGatewayGateway
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from ._doubles import FakeTicker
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
from .test_persistent_market_data import _IB_PATH, FakeResolver, _feed_levels

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_CALL_BUDGET = 10  # wire requests one resubscribe_all may issue, however the subscribers react
_RUNAWAY_CAP = 60  # the double stops failing here so a runaway implementation still terminates
_SOFT = "Part of requested market data is not subscribed"


class R7Ib(R4Ib):
    """R4Ib plus alternating replay failures and an L1 request that draws a reqId.

    With ``alternate`` on, every odd ``reqMktDepth`` call fails and every even one succeeds: the
    failing call is a replay request, the succeeding one is the subscriber's reopen from
    ``on_error``. Failures stop by themselves after ``_RUNAWAY_CAP`` calls.
    """

    def __init__(self) -> None:
        super().__init__()
        self.alternate = False
        self.depth_calls = 0
        self._alt_n = 0
        self.l1_req_ids: list[int] = []

    def reqMktDepth(  # noqa: N802, N803
        self,
        contract: object,
        numRows: int = 10,  # noqa: N803
        isSmartDepth: bool = True,  # noqa: N803
    ) -> FakeTicker:
        self.depth_calls += 1
        if self.alternate:
            self._alt_n += 1
            if self.depth_calls >= _RUNAWAY_CAP:
                self.alternate = False
            elif self._alt_n % 2 == 1:
                raise RuntimeError("simulated replay failure")
        return super().reqMktDepth(contract, numRows, isSmartDepth)

    def reqMktData(  # noqa: N802, N803
        self,
        contract: object,
        genericTickList: str = "",  # noqa: N803
        snapshot: bool = False,
        regulatorySnapshot: bool = False,  # noqa: N803
        mktDataOptions: object = None,  # noqa: N803
    ) -> FakeTicker:
        self.req_mkt_data_calls.append(contract)
        self.l1_req_ids.append(self.client.getReqId())
        return FakeTicker()


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    ib = R7Ib()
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


def _ib(env: Env) -> R7Ib:
    assert isinstance(env.ib, R7Ib)
    return env.ib


class TestBoundedReentrantReplay:
    @staticmethod
    def _open_self_reopening_stream(env: Env) -> list[Any]:
        """A depth subscriber whose on_error reopens the subscription and replays everything."""
        keep: list[Any] = []

        def reopen(_exc: Exception) -> None:
            keep.append(
                env.transport.subscribe("depth", env.contract, lambda book: None, on_error=reopen)
            )
            env.transport.resubscribe_all()

        keep.append(env.transport.subscribe("depth", env.contract, lambda b: None, on_error=reopen))
        return keep

    async def test_resubscribe_all_returns_with_a_bounded_number_of_requests(
        self, env: Env
    ) -> None:
        self._open_self_reopening_stream(env)
        before = _ib(env).depth_calls
        _ib(env).alternate = True

        env.transport.resubscribe_all(cancel_old=True)

        issued = _ib(env).depth_calls - before
        assert issued <= _CALL_BUDGET, f"resubscribe_all issued {issued} requests (runaway replay)"
        await asyncio.sleep(_SETTLE)  # deferred follow-ups must not run away either
        issued = _ib(env).depth_calls - before
        assert issued <= _CALL_BUDGET, f"follow-up passes issued {issued} requests in total"

    async def test_transport_is_consistent_after_the_bounded_replay(self, env: Env) -> None:
        self._open_self_reopening_stream(env)
        _ib(env).alternate = True

        env.transport.resubscribe_all(cancel_old=True)
        await asyncio.sleep(_SETTLE)
        _ib(env).alternate = False

        live = len(_ib(env)._live)
        assert env.transport.market_data_lines_in_use == live, (
            f"lines {env.transport.market_data_lines_in_use} do not balance live requests {live}"
        )

    async def test_a_fresh_resubscribe_all_restores_the_subscription(self, env: Env) -> None:
        self._open_self_reopening_stream(env)
        _ib(env).alternate = True
        env.transport.resubscribe_all(cancel_old=True)
        await asyncio.sleep(_SETTLE)
        _ib(env).alternate = False  # requests succeed again

        env.transport.resubscribe_all(cancel_old=True)
        await asyncio.sleep(_SETTLE)

        assert env.contract in _ib(env)._live, "the subscription was not restored"
        assert env.transport.market_data_lines_in_use == len(_ib(env)._live)
        snap = env.snapshot()
        await asyncio.sleep(_SETTLE)
        _feed_levels(env.ib.live_ticker(env.contract), _NEW_BIDS, _NEW_ASKS)
        assert await _result(snap) == (_NEW_BIDS_OUT, _NEW_ASKS_OUT)


class TestConcurrentWaitersWith10090:
    async def test_two_top_of_book_callers_both_raise_permission_error(self, env: Env) -> None:
        first = env.spawn(env.transport.top_of_book(env.contract))
        second = env.spawn(env.transport.top_of_book(env.contract))
        await asyncio.sleep(_SETTLE)
        (req_id,) = _ib(env).l1_req_ids
        env.ib.errorEvent(req_id, 10090, _SOFT, None)  # soft warning, no quotes ever arrive

        outcomes = await asyncio.gather(
            *(asyncio.wait_for(t, timeout=_TIMEOUT + 1.0) for t in (first, second)),
            return_exceptions=True,
        )

        for outcome in outcomes:
            assert isinstance(outcome, MarketDataPermissionError), f"got {outcome!r}"

    async def test_two_depth_snapshot_callers_both_raise_permission_error(self, env: Env) -> None:
        first = env.snapshot()
        second = env.snapshot()
        await asyncio.sleep(_SETTLE)
        (req_id,) = env.ib.issued_req_ids
        env.ib.errorEvent(req_id, 10090, _SOFT, None)  # soft warning, no rows ever arrive

        outcomes = await asyncio.gather(
            *(asyncio.wait_for(t, timeout=_TIMEOUT + 1.0) for t in (first, second)),
            return_exceptions=True,
        )

        for outcome in outcomes:
            assert isinstance(outcome, MarketDataPermissionError), f"got {outcome!r}"
