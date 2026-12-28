"""Codex r1 on #427: fail closed on a missing result or non-list ``error``; check errors first."""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest

from market_connector.exceptions import OrderNotFoundError
from market_connector.exchanges.kraken.errors import KrakenAPIError, raise_on_kraken_error
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"
_TXID = "OAAAAA-AAAAA-AAAAAA"
_WARNING = "WGeneral:Deprecated field"
_ERROR = "EOrder:Insufficient funds"


def _gateway(reply: dict[str, Any]) -> KrakenGateway:
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return gateway


def _orders() -> list[dict[str, object]]:
    return [
        {"ordertype": "limit", "type": "buy", "volume": "0.01", "price": str(100 + i)}
        for i in range(2)
    ]


_Call = Callable[[KrakenGateway], Awaitable[object]]

_CALLS: dict[str, _Call] = {
    "place_order": lambda g: g.place_order(_PAIR, "limit", "buy", Decimal("0.01"), Decimal("100")),
    "place_orders_batch": lambda g: g.place_orders_batch(_PAIR, _orders()),
    "cancel_order": lambda g: g.cancel_order(_PAIR, txid=_TXID),
    "cancel_orders_batch": lambda g: g.cancel_orders_batch([(_PAIR, _TXID)]),
    "edit_order": lambda g: g.edit_order(_PAIR, _TXID, price=Decimal("101")),
    "amend_order": lambda g: g.amend_order(_PAIR, _TXID, price=Decimal("101")),
    "get_balance": lambda g: g.get_balance("XXBT"),
    "get_balances": lambda g: g.get_balances(),
    "get_balances_ex": lambda g: g.get_balances_ex(),
    "get_websockets_token": lambda g: g.get_websockets_token(),
    "get_server_time": lambda g: g.get_server_time(),
    "get_asset_pairs": lambda g: g.get_asset_pairs(),
}

_STATE_CALLS = ["cancel_order", "cancel_orders_batch", "edit_order", "amend_order"]


@pytest.mark.parametrize(
    "reply", [{"error": []}, {"error": [_WARNING]}, {"error": [_WARNING], "result": None}]
)
@pytest.mark.parametrize("name", list(_CALLS))
async def test_missing_result_raises_kraken_api_error(name: str, reply: dict[str, Any]) -> None:
    gateway = _gateway(reply)
    with pytest.raises(KrakenAPIError) as exc_info:
        await _CALLS[name](gateway)
    if reply["error"]:
        assert _WARNING in str(exc_info.value)


@pytest.mark.parametrize("name", _STATE_CALLS)
async def test_missing_result_leaves_order_state_untouched(name: str) -> None:
    gateway = _gateway({"error": [_WARNING]})
    vars(gateway)["_order_placed_at"] = {_TXID: 1.0}
    vars(gateway)["_open_order_counts"] = {_PAIR: 3}
    with pytest.raises(KrakenAPIError):
        await _CALLS[name](gateway)
    assert vars(gateway)["_order_placed_at"] == {_TXID: 1.0}
    assert vars(gateway)["_open_order_counts"] == {_PAIR: 3}


@pytest.mark.parametrize("bad", [{}, {"EGeneral:x": 1}, "EGeneral:x", "", False, 0, 7, None])
def test_non_list_error_is_fatal(bad: Any) -> None:
    with pytest.raises(KrakenAPIError):
        raise_on_kraken_error(bad)


def test_absent_error_key_stays_clean_via_default() -> None:
    assert raise_on_kraken_error({}.get("error", [])) == []


async def test_batch_error_and_warning_survive_null_orders() -> None:
    gateway = _gateway({"error": [_WARNING, _ERROR], "result": {"orders": None}})
    with pytest.raises(OrderNotFoundError) as exc_info:  # the mapped type, not a ValidationError
        await gateway.place_orders_batch(_PAIR, _orders())
    assert _ERROR in str(exc_info.value)
    assert _WARNING in str(exc_info.value)
