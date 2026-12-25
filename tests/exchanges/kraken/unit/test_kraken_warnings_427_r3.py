"""Codex r3 on #427: query_trades chunk errors, explicit open/closed maps, WS auth reply."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from market_connector.exceptions import AuthenticationError
from market_connector.exchanges.kraken.errors import KrakenAPIError
from market_connector.exchanges.kraken.factory import KrakenTokenRestAdapter
from market_connector.exchanges.kraken.hb_compat.kraken_startup_cleanup import (
    reconcile_stale_orders,
)
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.exchanges.kraken.mixins.orders import QUERY_TRADES_MAX_IDS

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_WARNING = "WGeneral:Deprecated field"
_TXID = "OAAAAA-AAAAA-AAAAAA"


def _gateway(*replies: dict[str, Any]) -> KrakenGateway:
    """Gateway whose REST replies are served in order (the last one repeats)."""
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True
    queue = list(replies)

    def handler(request: httpx.Request) -> httpx.Response:
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return gateway


_BAD_SECOND_CHUNKS: list[tuple[dict[str, Any], type[Exception]]] = [
    ({"error": ["EAPI:Invalid key"], "result": {}}, AuthenticationError),
    ({"error": "EGeneral:x", "result": {}}, KrakenAPIError),
    ({"error": []}, KrakenAPIError),
    ({"error": [], "result": None}, KrakenAPIError),
]


@pytest.mark.parametrize(("bad", "exc"), _BAD_SECOND_CHUNKS)
async def test_query_trades_later_chunk_bad_reply_raises(
    bad: dict[str, Any], exc: type[Exception]
) -> None:
    gateway = _gateway({"error": [], "result": {"T0": {}}}, bad)
    txids = [f"T{i}" for i in range(QUERY_TRADES_MAX_IDS + 1)]
    with pytest.raises(exc):
        await gateway.query_trades(txids)


@pytest.mark.parametrize("name", ["get_open_orders", "get_closed_orders"])
@pytest.mark.parametrize("result", [{}, {"other": {}}])
async def test_orders_snapshot_without_map_raises(name: str, result: dict[str, Any]) -> None:
    with pytest.raises(KrakenAPIError):
        await getattr(_gateway({"error": [], "result": result}), name)()


@pytest.mark.parametrize(
    ("name", "key"), [("get_open_orders", "open"), ("get_closed_orders", "closed")]
)
async def test_orders_snapshot_with_empty_map_is_valid(name: str, key: str) -> None:
    assert await getattr(_gateway({"error": [], "result": {key: {}}}), name)() == {}


async def test_startup_cleanup_with_normal_open_reply_proceeds() -> None:
    gateway = _gateway({"error": [], "result": {"open": {}}})
    in_flight: dict[str, Any] = {}
    connector = SimpleNamespace(in_flight_orders=in_flight)
    assert await reconcile_stale_orders(gateway, connector) == 0


async def test_startup_cleanup_open_without_map_does_not_cancel() -> None:
    gateway = _gateway({"error": [], "result": {}})
    order = SimpleNamespace(exchange_order_id=_TXID)
    in_flight = {"c1": order}
    connector = SimpleNamespace(in_flight_orders=in_flight)
    assert await reconcile_stale_orders(gateway, connector) == 0
    assert in_flight == {"c1": order}
    assert vars(order) == {"exchange_order_id": _TXID}


class _Rest:
    def __init__(self, raw: Any) -> None:
        self._raw = raw

    async def request(self, _name: str) -> Any:
        return SimpleNamespace(raw=self._raw)


@pytest.mark.parametrize(
    ("raw", "exc"),
    [
        ({"error": ["EAPI:Invalid key"]}, AuthenticationError),
        ({"error": [_WARNING]}, KrakenAPIError),
        ({"error": "EGeneral:x", "result": {"token": "t"}}, KrakenAPIError),
        ({"error": [], "result": None}, KrakenAPIError),
    ],
)
async def test_ws_token_adapter_checks_raw_reply(raw: dict[str, Any], exc: type[Exception]) -> None:
    adapter = KrakenTokenRestAdapter(lambda: _Rest(raw))
    with pytest.raises(exc):
        await adapter.get("ignored")


async def test_ws_token_adapter_returns_good_reply() -> None:
    raw = {"error": [_WARNING], "result": {"token": "tok", "expires": 900}}
    assert await KrakenTokenRestAdapter(lambda: _Rest(raw)).get("x") == raw
