"""Codex r2 on #427: check raw errors before parsing; require ``result`` on query paths."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from market_connector.exceptions import AuthenticationError, OrderNotFoundError
from market_connector.exchanges.kraken.errors import KrakenAPIError
from market_connector.exchanges.kraken.hb_compat.kraken_startup_cleanup import (
    reconcile_stale_orders,
)
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"
_TXID = "OAAAAA-AAAAA-AAAAAA"
_WARNING = "WGeneral:Deprecated field"


def _gateway(reply: dict[str, Any]) -> KrakenGateway:
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return gateway


@pytest.mark.parametrize("result", [{}, {"count": "bad"}, "junk", None])
async def test_cancel_order_error_plus_warning_raises_mapped_type(result: object) -> None:
    reply: dict[str, Any] = {"error": [_WARNING, "EOrder:Unknown order"], "result": result}
    gateway = _gateway(reply)
    with pytest.raises(OrderNotFoundError):
        await gateway.cancel_order(_PAIR, txid=_TXID)


@pytest.mark.parametrize("bad_error", [None, "EGeneral:x", {"a": 1}, [None]])
async def test_cancel_order_malformed_error_is_kraken_api_error(bad_error: object) -> None:
    gateway = _gateway({"error": bad_error, "result": {}})
    with pytest.raises(KrakenAPIError):
        await gateway.cancel_order(_PAIR, txid=_TXID)


@pytest.mark.parametrize("call", ["get_balance", "get_balances", "get_balances_ex"])
async def test_account_error_plus_warning_with_malformed_result_raises_mapped(call: str) -> None:
    gateway = _gateway({"error": [_WARNING, "EAPI:Invalid key"], "result": "junk"})
    args = ("XXBT",) if call == "get_balance" else ()
    with pytest.raises(AuthenticationError) as exc_info:
        await getattr(gateway, call)(*args)
    assert "EAPI:Invalid key" in str(exc_info.value)


@pytest.mark.parametrize("reply", [{"error": []}, {"error": [_WARNING]}, {"result": None}])
async def test_open_orders_missing_result_raises(reply: dict[str, Any]) -> None:
    with pytest.raises(KrakenAPIError):
        await _gateway(reply).get_open_orders()


async def test_open_orders_empty_result_is_valid() -> None:
    assert await _gateway({"error": [], "result": {"open": {}}}).get_open_orders() == {}


async def test_startup_cleanup_missing_result_does_not_mark_cancelled() -> None:
    gateway = _gateway({"error": [_WARNING]})
    order = SimpleNamespace(exchange_order_id=_TXID)
    in_flight = {"c1": order}
    connector = SimpleNamespace(in_flight_orders=in_flight)
    reconciled = await reconcile_stale_orders(gateway, connector)
    assert reconciled == 0
    assert in_flight == {"c1": order}
    assert vars(order) == {"exchange_order_id": _TXID}


@pytest.mark.parametrize("name", ["get_closed_orders", "query_orders", "query_trades"])
@pytest.mark.parametrize("reply", [{"error": []}, {"error": [_WARNING]}, {"result": None}])
async def test_query_paths_missing_result_raise(name: str, reply: dict[str, Any]) -> None:
    gateway = _gateway(reply)
    args: tuple[Any, ...] = () if name == "get_closed_orders" else ([_TXID],)
    with pytest.raises(KrakenAPIError):
        await getattr(gateway, name)(*args)


@pytest.mark.parametrize("name", ["get_closed_orders", "query_orders", "query_trades"])
async def test_query_paths_empty_result_is_valid(name: str) -> None:
    reply: dict[str, Any] = {
        "error": [],
        "result": {"closed": {}} if name == "get_closed_orders" else {},
    }
    gateway = _gateway(reply)
    args: tuple[Any, ...] = () if name == "get_closed_orders" else ([_TXID],)
    assert await getattr(gateway, name)(*args) == {}


@pytest.mark.parametrize("reply", [{"error": []}, {"error": [_WARNING]}, {"result": None}])
async def test_get_trade_volume_missing_result_raises(reply: dict[str, Any]) -> None:
    with pytest.raises(KrakenAPIError):
        await _gateway(reply).get_trade_volume([_PAIR])


async def test_get_trade_volume_error_plus_warning_raises_mapped() -> None:
    gateway = _gateway({"error": [_WARNING, "EAPI:Invalid key"], "result": "junk"})
    with pytest.raises(AuthenticationError):
        await gateway.get_trade_volume([_PAIR])
