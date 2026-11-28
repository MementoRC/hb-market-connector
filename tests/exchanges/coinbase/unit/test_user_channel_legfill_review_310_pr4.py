"""Review fixes for #310 PR 4: drop on explicit disconnect, reconcile on reopen, gap throttle,
ignore non-positive avg_price."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from market_connector.exchanges.coinbase.coinbase_gateway import CoinbaseGateway
from market_connector.exchanges.coinbase.config import CoinbaseConfig
from market_connector.exchanges.coinbase.linked_order_codec import (
    CoinbaseClientOrderIdLinkCodec,
)
from market_connector.exchanges.coinbase.mixins.leg_fills import _hub
from market_connector.exchanges.coinbase.mixins.user_orders import stop_user_orders
from market_connector.transport.response import Response

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from market_connector.protocols import LegFill

_CONNECT_TARGET = "market_connector.transport.ws_base.websockets.connect"
_WAIT_FOR_TARGET = "market_connector.exchanges.coinbase.mixins.leg_fills.asyncio.wait_for"
_PAIR = "BTC-USD"
_A = CoinbaseClientOrderIdLinkCodec().encode(7, 0)
_D = Decimal
_FAST = 0.02
_RECONCILE = 3600.0


def _xid(cid: str) -> str:
    return f"X-{cid}"


def _frame(seq: int, channel: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "channel": channel,
        "client_id": "",
        "timestamp": "2026-11-28T16:28:10.123456789Z",
        "sequence_num": seq,
        "events": events,
    }


def _ack(seq: int) -> dict[str, Any]:
    return _frame(seq, "subscriptions", [{"subscriptions": {"heartbeats": ["heartbeats"]}}])


def _heartbeat(seq: int) -> dict[str, Any]:
    return _frame(seq, "heartbeats", [{"current_time": "t", "heartbeat_counter": "1"}])


class _FakeRest:
    def __init__(self) -> None:
        self.status_calls: list[str] = []
        self.filled: str = "0"  # reported filled_size of every order_status

    async def request(self, endpoint_name: str, **kwargs: Any) -> Response:
        if endpoint_name == "place_order":
            body: dict[str, Any] = {
                "success": True,
                "order_id": _xid(kwargs["data"]["client_order_id"]),
            }
        elif endpoint_name == "order_status":
            oid = kwargs["params"]["order_id"]
            self.status_calls.append(oid)
            body = {
                "order": {
                    "order_id": oid,
                    "client_order_id": oid.removeprefix("X-"),
                    "product_id": _PAIR,
                    "side": "BUY",
                    "filled_size": self.filled,
                    "average_filled_price": "50000" if self.filled != "0" else "0",
                    "status": "OPEN",
                }
            }
        else:
            raise AssertionError(endpoint_name)
        return Response(raw=body, status_code=200, headers=httpx.Headers(), _endpoint="x")

    async def close(self) -> None:
        return None


class _FakeMarketWs:
    async def disconnect(self) -> None:
        return None


class FakeWs:
    def __init__(self, url: str) -> None:
        self.url = url
        self.sent: list[str] = []
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()

    def push(self, frame: dict[str, Any]) -> None:
        self._queue.put_nowait(json.dumps(frame))

    def drop(self) -> None:
        self._queue.put_nowait(None)

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        return None

    async def ping(self) -> None:
        return None

    def __aiter__(self) -> FakeWs:
        return self

    async def __anext__(self) -> str:
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def subscribed(self) -> bool:
        channels = {json.loads(s).get("channel") for s in self.sent}
        return {"user", "heartbeats"} <= channels


class Rig:
    def __init__(self, gateway: CoinbaseGateway, rest: _FakeRest) -> None:
        self.gateway = gateway
        self.rest = rest
        self.sockets: dict[str, list[FakeWs]] = defaultdict(list)
        self.fills: list[LegFill] = []

    def connect(self, url: str, *_: Any, **__: Any) -> FakeWs:
        ws = FakeWs(url)
        self.sockets[url].append(ws)
        return ws

    async def socket(self, index: int = 0) -> FakeWs:
        url = self.gateway._config.ws_user_url
        await until(
            lambda: len(self.sockets[url]) > index and self.sockets[url][index].subscribed()
        )
        return self.sockets[url][index]

    async def place(self) -> None:
        await self.gateway.place_order(
            _PAIR, "limit", "buy", _D("10"), _D("50000"), client_order_id=_A
        )

    async def connected(self) -> FakeWs:
        ws = await self.socket()
        ws.push(_ack(0))
        ws.push(_heartbeat(1))
        await asyncio.sleep(0.1)
        return ws


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout)


@pytest.fixture(scope="module")
def secret() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
async def rig(secret: str) -> AsyncIterator[Rig]:
    rest = _FakeRest()
    cfg = CoinbaseConfig(
        api_key="organizations/org-1/apiKeys/key-1",
        secret_key=secret,
        leg_fill_poll_interval=_FAST,
        leg_fill_reconcile_interval=_RECONCILE,
    )
    gateway = CoinbaseGateway(cfg)
    gateway._rest = rest  # type: ignore[assignment]
    gateway._ws = _FakeMarketWs()  # type: ignore[assignment]
    gateway._started = True
    unsub = gateway.subscribe_leg_fills(lambda _fill: None)
    the_rig = Rig(gateway, rest)
    with patch(_CONNECT_TARGET, AsyncMock(side_effect=the_rig.connect)):
        try:
            yield the_rig
        finally:
            unsub()
            await gateway.stop()


@pytest.fixture
async def slow_rig(secret: str) -> AsyncIterator[Rig]:
    """Like ``rig`` but the fast interval is also huge: only wakes cause polls."""
    rest = _FakeRest()
    cfg = CoinbaseConfig(
        api_key="organizations/org-1/apiKeys/key-1",
        secret_key=secret,
        leg_fill_poll_interval=_RECONCILE,
        leg_fill_reconcile_interval=_RECONCILE,
    )
    gateway = CoinbaseGateway(cfg)
    gateway._rest = rest  # type: ignore[assignment]
    gateway._ws = _FakeMarketWs()  # type: ignore[assignment]
    gateway._started = True
    fills: list[LegFill] = []
    unsub = gateway.subscribe_leg_fills(fills.append)
    the_rig = Rig(gateway, rest)
    the_rig.fills = fills
    with patch(_CONNECT_TARGET, AsyncMock(side_effect=the_rig.connect)):
        try:
            yield the_rig
        finally:
            unsub()
            await gateway.stop()


async def _sleep_interval(hub: Any) -> float:
    """The timeout ``_sleep_or_wake`` would sleep (the wait itself is stubbed)."""
    seen: list[float] = []

    async def _fake_wait_for(awaitable: Any, timeout: float) -> None:
        awaitable.close()
        seen.append(timeout)

    with patch(_WAIT_FOR_TARGET, _fake_wait_for):
        await hub._sleep_or_wake()
    return seen[0]


def _hub_with(poll: float, reconcile: float) -> Any:
    gateway = CoinbaseGateway(
        CoinbaseConfig(
            api_key="k",
            secret_key="s",
            leg_fill_poll_interval=poll,
            leg_fill_reconcile_interval=reconcile,
        )
    )
    return _hub(gateway)


# 0b. sleep interval choice


async def test_failed_poll_retries_at_the_fast_interval_even_when_healthy() -> None:
    hub = _hub_with(poll=1.0, reconcile=30.0)
    hub.user_links = 1
    assert await _sleep_interval(hub) == 30.0

    hub.poll_failed = True

    assert await _sleep_interval(hub) == 1.0
    assert await _sleep_interval(hub) == 30.0  # one retry only: the flag is consumed


async def test_poll_error_sets_the_failed_flag() -> None:
    class _Boom:
        async def request(self, *_: Any, **__: Any) -> Response:
            raise RuntimeError("503")

    hub = _hub_with(poll=1.0, reconcile=30.0)
    hub.gateway._rest = _Boom()
    hub.track(_A, _xid(_A))
    hub.stopped = True  # no poll task: drive one poll by hand

    await hub._poll_leg(_A, hub.legs[_A])

    assert hub.poll_failed is True


async def test_healthy_interval_is_never_faster_than_the_fast_interval() -> None:
    hub = _hub_with(poll=5.0, reconcile=1.0)
    hub.user_links = 1

    assert await _sleep_interval(hub) == 5.0


async def test_product_filtered_socket_does_not_slow_the_poller(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills(product_ids=[_PAIR]):
        await rig.connected()

        assert _hub(rig.gateway).user_links == 0
        await rig.place()
        await until(lambda: len(rig.rest.status_calls) >= 3, timeout=2.0)


async def test_unfiltered_socket_counts_as_a_healthy_link(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        await rig.connected()

        assert _hub(rig.gateway).user_links == 1


# 0. reconnect recovery is proven by the reconnect itself, not by the disconnect poll


async def test_fill_after_the_disconnect_poll_is_recovered_by_the_reconnect(
    slow_rig: Rig,
) -> None:
    rig = slow_rig
    async with await rig.gateway.subscribe_user_leg_fills():
        first = await rig.connected()
        await rig.place()
        await asyncio.sleep(0.2)
        before = len(rig.rest.status_calls)
        first.drop()
        await until(lambda: len(rig.rest.status_calls) > before)  # the disconnect poll ran
        assert rig.fills == []
        rig.rest.filled = "0.5"  # filled only now, after the disconnect poll completed

        second = await rig.socket(1)
        second.push(_heartbeat(0))

        await until(lambda: len(rig.fills) == 1)
        assert rig.fills[0].cumulative_filled == _D("0.5")


# 1. explicit disconnect drops the link


async def test_stop_user_orders_drops_the_link_and_restores_the_fast_poller(rig: Rig) -> None:
    ctx = await rig.gateway.subscribe_user_leg_fills()
    await ctx.__aenter__()
    await rig.connected()
    await rig.place()
    assert _hub(rig.gateway).user_links == 1
    await asyncio.sleep(0.2)
    healthy_polls = len(rig.rest.status_calls)

    await stop_user_orders(rig.gateway)

    assert _hub(rig.gateway).user_links == 0
    await until(lambda: len(rig.rest.status_calls) >= healthy_polls + 3, timeout=2.0)
    await ctx.__aexit__(None, None, None)
    assert _hub(rig.gateway).user_links == 0  # context exit after stop: no second decrement


async def test_context_exit_still_decrements_exactly_once(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        await rig.connected()
        assert _hub(rig.gateway).user_links == 1

    assert _hub(rig.gateway).user_links == 0


# 2. a reconnect without any snapshot still reconciles


async def test_reconnect_without_snapshot_frames_triggers_a_reconcile_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        first = await rig.connected()
        await rig.place()
        await asyncio.sleep(0.2)
        first.drop()
        await asyncio.sleep(0.3)  # the drop's own wake has been served
        before = len(rig.rest.status_calls)

        second = await rig.socket(1)
        second.push(_heartbeat(0))  # updates only, never a snapshot

        await until(lambda: len(rig.rest.status_calls) > before, timeout=1.0)


async def test_first_connection_adds_no_extra_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        await rig.connected()
        await rig.place()
        await asyncio.sleep(0.3)

        assert len(rig.rest.status_calls) == 1


# 3. gap wakes are throttled


async def test_many_consecutive_gaps_give_at_most_one_extra_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.connected()
        await rig.place()
        await asyncio.sleep(0.2)
        before = len(rig.rest.status_calls)

        for i in range(100):
            ws.push(_heartbeat(10 + 2 * i))  # every frame skips one number
        await asyncio.sleep(0.4)

        assert len(rig.rest.status_calls) - before <= 1


async def test_gap_wake_spacing_expires_and_other_wakes_are_not_limited() -> None:
    gateway = CoinbaseGateway(CoinbaseConfig(api_key="k", secret_key="s"))
    hub = _hub(gateway)
    now = [100.0]
    hub.clock = lambda: now[0]
    wakes: list[int] = []
    hub.wake.set = lambda: wakes.append(1)  # type: ignore[method-assign]

    for _ in range(100):
        hub.reconcile_on_gap()
    assert len(wakes) == 1

    now[0] += hub.gap_wake_spacing + 0.01
    hub.reconcile_on_gap()
    assert len(wakes) == 2

    hub.reconcile_now()
    hub.reconcile_now()
    assert len(wakes) == 4


# 4. a non-positive avg_price is unknown, never recorded


async def test_zero_avg_price_is_not_recorded_and_a_valid_price_still_emits_once() -> None:
    gateway = CoinbaseGateway(CoinbaseConfig(api_key="k", secret_key="s"))
    gateway._rest = _FakeRest()  # type: ignore[assignment]
    gateway._ws = _FakeMarketWs()  # type: ignore[assignment]
    gateway._started = True
    fills: list[LegFill] = []
    unsub = gateway.subscribe_leg_fills(fills.append)
    hub = _hub(gateway)
    hub.track(_A, _xid(_A))
    try:
        hub.observe(_A, "0.1", "0", _xid(_A))
        hub.observe(_A, "0.1", None, _xid(_A))  # type: ignore[arg-type]
        assert fills == []

        hub.observe(_A, "0.1", "50000", _xid(_A))
        hub.observe(_A, "0.1", "50001", _xid(_A))

        assert [(f.cumulative_filled, f.last_price) for f in fills] == [(_D("0.1"), _D("50000"))]
    finally:
        unsub()
        await hub.shutdown()
