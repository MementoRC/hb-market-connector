"""RED acceptance tests for #310 PR 4: user-channel events feed the Coinbase LegFill hub.

New API pinned here (does not exist yet):

* ``CoinbaseConfig.leg_fill_reconcile_interval`` (float, ``gt=0``, default larger than
  ``leg_fill_poll_interval``): seconds between REST polls while the user channel is healthy.
* ``_LegFillHub.on_user_event(event: UserEvent) -> None``: for every order of a snapshot or
  update event, ``observe(order.client_order_id, order.cumulative_quantity, order.avg_price,
  order.order_id)``. An empty ``client_order_id`` resolves through the registered order.
* ``CoinbaseGateway.subscribe_user_leg_fills(*, product_ids=None)``: like
  ``subscribe_user_orders`` (async call returning an async context manager) but wired to the
  hub: events go to ``on_user_event``; while the socket is connected the poll loop sleeps
  ``leg_fill_reconcile_interval`` instead of ``leg_fill_poll_interval``; a sequence gap, a
  disconnect and a reconnect each trigger one immediate REST poll of every tracked leg.
  An order absent from a snapshot is never treated as terminal.

Probe facts (2026-11-28): seq0 ack, seq1 user snapshot, seq2 ack, seq3 empty user snapshot,
then heartbeats; OPEN twice then FILLED twice with the same cumulative_quantity.
Sockets are fakes behind ``websockets.connect``; no network.
"""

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
from pydantic import ValidationError

from market_connector.exchanges.coinbase.coinbase_gateway import CoinbaseGateway
from market_connector.exchanges.coinbase.config import CoinbaseConfig
from market_connector.exchanges.coinbase.linked_order_codec import (
    CoinbaseClientOrderIdLinkCodec,
)
from market_connector.exchanges.coinbase.mixins.leg_fills import _hub
from market_connector.exchanges.coinbase.schemas.ws import UserEvent
from market_connector.transport.response import Response

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from market_connector.protocols import LegFill

_CONNECT_TARGET = "market_connector.transport.ws_base.websockets.connect"
_PAIR = "BTC-USD"
_CODEC = CoinbaseClientOrderIdLinkCodec()
_A = _CODEC.encode(7, 0)
_D = Decimal
_FAST = 0.02
_RECONCILE = 3600.0  # a poll at this interval never happens inside a test: polls are triggers
_PROBE_FILL = "0.00003359"


def _xid(cid: str) -> str:
    return f"X-{cid}"


def _row(filled: str, status: str = "OPEN", price: str = "50000") -> dict[str, Any]:
    return {"filled_size": filled, "average_filled_price": price, "status": status}


def _user_order(
    cid: str, cumulative: str, status: str = "OPEN", price: str = "50000", **extra: Any
) -> dict[str, Any]:
    return {
        "order_id": _xid(cid),
        "client_order_id": cid,
        "product_id": _PAIR,
        "cumulative_quantity": cumulative,
        "leaves_quantity": "0.001",
        "avg_price": price,
        "total_fees": "0",
        "status": status,
        "creation_time": "2026-11-28T16:28:09Z",
        "order_side": "BUY",
        "order_type": "Limit",
        **extra,
    }


def _event(orders: list[dict[str, Any]], type_: str = "update") -> UserEvent:
    return UserEvent.model_validate({"type": type_, "orders": orders})


def _frame(seq: int, channel: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "channel": channel,
        "client_id": "",
        "timestamp": "2026-11-28T16:28:10.123456789Z",
        "sequence_num": seq,
        "events": events,
    }


def _user_frame(seq: int, orders: list[dict[str, Any]], type_: str = "update") -> dict[str, Any]:
    return _frame(seq, "user", [{"type": type_, "orders": orders}])


def _ack(seq: int) -> dict[str, Any]:
    return _frame(seq, "subscriptions", [{"subscriptions": {"heartbeats": ["heartbeats"]}}])


def _heartbeat(seq: int) -> dict[str, Any]:
    return _frame(seq, "heartbeats", [{"current_time": "t", "heartbeat_counter": "1"}])


class _FakeRest:
    """Answers ``place_order`` (exchange id ``X-<cid>``) and scripted ``order_status`` GETs."""

    def __init__(self) -> None:
        self.scripts: dict[str, list[dict[str, Any]]] = {}
        self.status_calls: list[str] = []

    async def request(self, endpoint_name: str, **kwargs: Any) -> Response:
        if endpoint_name == "place_order":
            cid = kwargs["data"]["client_order_id"]
            return self._resp({"success": True, "order_id": _xid(cid)})
        if endpoint_name == "order_status":
            oid = (kwargs.get("params") or {})["order_id"]
            self.status_calls.append(oid)
            script = self.scripts.get(oid) or [_row("0", price="0")]
            item = script.pop(0) if len(script) > 1 else script[0]
            order = {
                "order_id": oid,
                "client_order_id": oid.removeprefix("X-"),
                "product_id": _PAIR,
                "side": "BUY",
                **item,
            }
            return self._resp({"order": order})
        raise AssertionError(f"unexpected endpoint {endpoint_name}")

    async def close(self) -> None:
        return None

    @staticmethod
    def _resp(body: dict[str, Any]) -> Response:
        return Response(raw=body, status_code=200, headers=httpx.Headers(), _endpoint="x")


class _FakeMarketWs:
    async def disconnect(self) -> None:
        return None


class FakeWs:
    """Async-iterable fake user socket; ``drop()`` ends the iteration like a lost connection."""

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

    def start_frames(self, first_snapshot: list[dict[str, Any]] | None = None) -> None:
        """The live connection-start sequence: ack, snapshot, ack, empty snapshot, heartbeats."""
        self.push(_ack(0))
        self.push(_user_frame(1, first_snapshot or [], "snapshot"))
        self.push(_ack(2))
        self.push(_user_frame(3, [], "snapshot"))
        self.push(_heartbeat(4))
        self.push(_heartbeat(5))


class Sink:
    def __init__(self) -> None:
        self.fills: list[LegFill] = []

    def on_fill(self, fill: LegFill) -> None:
        self.fills.append(fill)

    def cumulative(self) -> list[Decimal]:
        return [f.cumulative_filled for f in self.fills]


class Rig:
    def __init__(self, gateway: CoinbaseGateway, rest: _FakeRest, sink: Sink) -> None:
        self.gateway = gateway
        self.rest = rest
        self.sink = sink
        self.sockets: dict[str, list[FakeWs]] = defaultdict(list)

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

    async def place(self, cid: str = _A) -> str:
        await self.gateway.place_order(
            _PAIR, "limit", "buy", _D("10"), _D("50000"), client_order_id=cid
        )
        return _xid(cid)

    async def connected_with_start_frames(self) -> FakeWs:
        """The user socket after the live start sequence; the poll loop is not running yet."""
        ws = await self.socket()
        ws.start_frames()
        await asyncio.sleep(0.1)
        return ws


async def until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async def _poll() -> None:
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(_poll(), timeout)


async def settle(seconds: float = 0.2) -> None:
    await asyncio.sleep(seconds)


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
    sink = Sink()
    unsub = gateway.subscribe_leg_fills(sink.on_fill)
    the_rig = Rig(gateway, rest, sink)
    with patch(_CONNECT_TARGET, AsyncMock(side_effect=the_rig.connect)):
        try:
            yield the_rig
        finally:
            unsub()
            await gateway.stop()


@pytest.fixture
def hub_gateway() -> CoinbaseGateway:
    """A gateway for hub-level tests (no sockets): fake REST, started."""
    gateway = CoinbaseGateway(CoinbaseConfig(api_key="k", secret_key="s"))
    gateway._rest = _FakeRest()  # type: ignore[assignment]
    gateway._ws = _FakeMarketWs()  # type: ignore[assignment]
    gateway._started = True
    return gateway


# ---------------------------------------------------------------------------
# 1. user events feed the hub with a strictly increasing cumulative contract
# ---------------------------------------------------------------------------


async def test_user_snapshot_order_feeds_the_hub(rig: Rig) -> None:
    await rig.place()

    _hub(rig.gateway).on_user_event(_event([_user_order(_A, "0.4", price="50010")], "snapshot"))

    assert rig.sink.cumulative()[-1] == _D("0.4")
    assert rig.sink.fills[-1].last_price == _D("50010")


async def test_user_update_order_feeds_the_hub(rig: Rig) -> None:
    await rig.place()

    _hub(rig.gateway).on_user_event(_event([_user_order(_A, "0.4")], "update"))

    assert rig.sink.cumulative() == [_D("0.4")]


async def test_probe_pattern_open_twice_then_filled_twice_emits_exactly_one_fill(
    rig: Rig,
) -> None:
    await rig.place()
    hub = _hub(rig.gateway)

    hub.on_user_event(_event([_user_order(_A, "0", limit_price="50000")]))
    hub.on_user_event(_event([_user_order(_A, "0", limit_price="50100")]))
    hub.on_user_event(_event([_user_order(_A, _PROBE_FILL, "FILLED", outstanding_hold_amount="1")]))
    hub.on_user_event(_event([_user_order(_A, _PROBE_FILL, "FILLED", outstanding_hold_amount="0")]))

    assert rig.sink.cumulative() == [_D(_PROBE_FILL)]


async def test_increasing_cumulative_updates_each_emit_a_running_total(rig: Rig) -> None:
    await rig.place()
    hub = _hub(rig.gateway)

    for cumulative in ("0.1", "0.1", "0.3", "0.2", "0.5"):
        hub.on_user_event(_event([_user_order(_A, cumulative)]))

    assert rig.sink.cumulative() == [_D("0.1"), _D("0.3"), _D("0.5")]


async def test_one_event_with_several_orders_feeds_each_order(rig: Rig) -> None:
    other = _CODEC.encode(7, 1)
    await rig.place(_A)
    await rig.place(other)

    _hub(rig.gateway).on_user_event(
        _event([_user_order(_A, "1"), _user_order(other, "2")], "snapshot")
    )

    got = {f.client_order_id: f.cumulative_filled for f in rig.sink.fills}
    assert got == {_A: _D("1"), other: _D("2")}


async def test_ws_then_rest_at_the_same_cumulative_emits_one_fill(rig: Rig) -> None:
    xid = await rig.place()
    _hub(rig.gateway).on_user_event(_event([_user_order(_A, "1.5")]))
    rig.rest.scripts[xid] = [_row("1.5")]
    hub = _hub(rig.gateway)

    await hub._poll_leg(_A, hub.legs[_A])

    assert rig.sink.cumulative() == [_D("1.5")]


async def test_rest_then_ws_at_the_same_cumulative_emits_one_fill(rig: Rig) -> None:
    xid = await rig.place()
    hub = _hub(rig.gateway)
    rig.rest.scripts[xid] = [_row("1.5")]
    await hub._poll_leg(_A, hub.legs[_A])

    hub.on_user_event(_event([_user_order(_A, "1.5")]))

    assert rig.sink.cumulative() == [_D("1.5")]


# ---------------------------------------------------------------------------
# 5. client_order_id maps the event to the leg
# ---------------------------------------------------------------------------


async def test_user_event_client_order_id_is_the_leg_link_tag(rig: Rig) -> None:
    await rig.place()

    _hub(rig.gateway).on_user_event(_event([_user_order(_A, "0.2")]))

    assert [f.client_order_id for f in rig.sink.fills] == [_A]
    assert _CODEC.decode(rig.sink.fills[0].client_order_id) is not None


async def test_user_event_without_client_order_id_resolves_through_the_registered_order(
    rig: Rig,
) -> None:
    await rig.place()

    _hub(rig.gateway).on_user_event(_event([_user_order("", "0.2", order_id=_xid(_A))]))

    assert [f.client_order_id for f in rig.sink.fills] == [_A]


async def test_user_event_of_a_foreign_order_emits_nothing(rig: Rig) -> None:
    await rig.place()

    _hub(rig.gateway).on_user_event(_event([_user_order("not-a-link-id", "3")], "snapshot"))

    assert rig.sink.fills == []


# ---------------------------------------------------------------------------
# 2. wire level: live connection-start frame order
# ---------------------------------------------------------------------------


async def test_wire_probe_frames_emit_exactly_one_fill(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.connected_with_start_frames()
        await rig.place()
        await settle()
        ws.push(_user_frame(6, [_user_order(_A, "0", limit_price="50000")]))
        ws.push(_user_frame(7, [_user_order(_A, "0", limit_price="50100")]))
        ws.push(_user_frame(8, [_user_order(_A, _PROBE_FILL, "FILLED")]))
        ws.push(_user_frame(9, [_user_order(_A, _PROBE_FILL, "FILLED")]))
        await until(lambda: len(rig.sink.fills) >= 1)
        await settle()

    assert rig.sink.cumulative() == [_D(_PROBE_FILL)]


async def test_wire_client_order_id_maps_to_the_leg(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.connected_with_start_frames()
        await rig.place()
        ws.push(_user_frame(6, [_user_order(_A, "0.25")]))
        await until(lambda: len(rig.sink.fills) >= 1)

    assert rig.sink.fills[0].client_order_id == _A
    assert rig.sink.fills[0].cumulative_filled == _D("0.25")


async def test_connection_start_frames_cause_no_gap_and_no_fast_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.connected_with_start_frames()
        await rig.place()
        await settle()
        before = len(rig.rest.status_calls)

        ws.push(_heartbeat(6))  # contiguous after the start frames: no gap
        ws.push(_heartbeat(7))
        await settle()

        assert len(rig.rest.status_calls) == before == 1


async def test_empty_second_snapshot_does_not_make_an_order_terminal(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.socket()
        await rig.place()
        ws.start_frames(first_snapshot=[_user_order(_A, "0")])  # then seq3 empty: order absent
        await settle()

        ws.push(_user_frame(6, [_user_order(_A, "0.1")]))
        await until(lambda: len(rig.sink.fills) >= 1)

    assert rig.sink.cumulative() == [_D("0.1")]
    assert _A in _hub(rig.gateway).legs


# ---------------------------------------------------------------------------
# 3. reconcile interval
# ---------------------------------------------------------------------------


def test_reconcile_interval_defaults_above_the_fast_interval_and_is_positive() -> None:
    cfg = CoinbaseConfig(api_key="k", secret_key="s")

    assert cfg.leg_fill_reconcile_interval > cfg.leg_fill_poll_interval
    with pytest.raises(ValidationError):
        CoinbaseConfig(api_key="k", secret_key="s", leg_fill_reconcile_interval=0)


async def test_healthy_user_channel_polls_at_the_reconcile_interval(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        await rig.connected_with_start_frames()

        await rig.place()
        await settle(0.3)  # fast interval would poll ~15 times; only the initial poll is made

        assert len(rig.rest.status_calls) == 1


async def test_without_a_user_channel_the_poller_keeps_the_fast_interval(rig: Rig) -> None:
    await rig.place()

    await until(lambda: len(rig.rest.status_calls) >= 3, timeout=2.0)


# ---------------------------------------------------------------------------
# 4. gap, disconnect and reconnect each trigger one fast reconcile poll
# ---------------------------------------------------------------------------


async def test_sequence_gap_triggers_one_immediate_reconcile_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.connected_with_start_frames()
        await rig.place()
        await settle()
        before = len(rig.rest.status_calls)

        ws.push(_heartbeat(9))  # expected 6: a dropped message
        await until(lambda: len(rig.rest.status_calls) > before, timeout=1.0)
        await settle()

        assert len(rig.rest.status_calls) == before + 1


async def test_disconnect_triggers_an_immediate_reconcile_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        ws = await rig.connected_with_start_frames()
        await rig.place()
        await settle()
        before = len(rig.rest.status_calls)

        ws.drop()

        await until(lambda: len(rig.rest.status_calls) > before, timeout=0.5)


async def test_reconnect_triggers_a_reconcile_poll(rig: Rig) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        first = await rig.connected_with_start_frames()
        await rig.place()
        await settle()
        first.drop()
        second = await rig.socket(1)
        await settle()
        before = len(rig.rest.status_calls)

        second.start_frames()  # the reconnect snapshots are empty: the order is not shown
        await until(lambda: len(rig.rest.status_calls) > before, timeout=1.0)


async def test_fill_missed_while_disconnected_is_recovered_by_the_reconcile_poll(
    rig: Rig,
) -> None:
    async with await rig.gateway.subscribe_user_leg_fills():
        first = await rig.connected_with_start_frames()
        xid = await rig.place()
        await settle()
        assert rig.sink.fills == []
        rig.rest.scripts[xid] = [_row("0.5", "FILLED")]  # filled while the socket was down

        first.drop()
        second = await rig.socket(1)
        second.start_frames()  # empty reconnect snapshots never mention the filled order
        await until(lambda: len(rig.sink.fills) >= 1, timeout=3.0)

    assert rig.sink.cumulative() == [_D("0.5")]
