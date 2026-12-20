"""Regression for #425: placing-batch replies are strict and partial failures keep bookkeeping."""

from __future__ import annotations

import base64
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from pydantic import ValidationError

from market_connector.exceptions import OrderRejectedError
from market_connector.exchanges.kraken.errors import (
    KrakenAPIError,
    KrakenBatchPartialFailureError,
)
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.exchanges.kraken.mixins import orders as orders_mod

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"
_TXID = "OAAAAA-AAAAA-AAAAAA"


def _gateway(reply: dict[str, Any]) -> tuple[KrakenGateway, list[httpx.Request]]:
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return gateway, sent


def _orders(n: int = 2) -> list[dict[str, object]]:
    return [
        {"ordertype": "limit", "type": "buy", "volume": "0.01", "price": str(100 + i)}
        for i in range(n)
    ]


async def test_partial_failure_records_placed_and_raises_with_both_maps() -> None:
    gateway, _ = _gateway(
        {
            "error": [],
            "result": {"orders": [{"txid": _TXID}, {"error": "EOrder:Insufficient funds"}]},
        }
    )

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert isinstance(excinfo.value, OrderRejectedError)
    assert excinfo.value.placed == {0: _TXID}
    assert excinfo.value.errors == {1: "EOrder:Insufficient funds"}
    assert set(vars(gateway)["_order_placed_at"]) == {_TXID}
    assert vars(gateway)["_open_order_counts"][_PAIR] == 1


async def test_failure_before_a_placed_entry_keeps_the_later_index() -> None:
    gateway, _ = _gateway(
        {"error": [], "result": {"orders": [{"error": "EOrder:Invalid price"}, {"txid": _TXID}]}}
    )

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert excinfo.value.placed == {1: _TXID}
    assert excinfo.value.errors == {0: "EOrder:Invalid price"}
    assert set(vars(gateway)["_order_placed_at"]) == {_TXID}


async def test_no_entry_placed_raises_with_empty_placed_and_no_bookkeeping() -> None:
    gateway, _ = _gateway(
        {"error": [], "result": {"orders": [{"error": "EOrder:A"}, {"error": "EOrder:B"}]}}
    )

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert excinfo.value.placed == {}
    assert excinfo.value.errors == {0: "EOrder:A", 1: "EOrder:B"}
    assert vars(gateway).get("_order_placed_at", {}) == {}
    assert vars(gateway).get("_open_order_counts", {}).get(_PAIR, 0) == 0


async def test_placing_reply_without_result_raises_domain_error() -> None:
    gateway, _ = _gateway({"error": []})

    with pytest.raises(KrakenAPIError, match="no result"):
        await gateway.place_orders_batch(_PAIR, _orders())


@pytest.mark.parametrize(
    "entries",
    [[], [{"txid": _TXID}], [{"txid": "O1"}, {"txid": "O2"}, {"txid": "O3"}]],
    ids=["empty", "short", "long"],
)
async def test_placing_reply_entry_count_must_match_orders(entries: list[dict[str, str]]) -> None:
    gateway, _ = _gateway({"error": [], "result": {"orders": entries}})

    with pytest.raises(KrakenAPIError, match="entries for 2 orders"):
        await gateway.place_orders_batch(_PAIR, _orders())

    assert vars(gateway).get("_order_placed_at", {}) == {}


async def test_placing_reply_with_omitted_orders_raises() -> None:
    gateway, _ = _gateway({"error": [], "result": {}})

    with pytest.raises(KrakenAPIError, match="entries for 2 orders"):
        await gateway.place_orders_batch(_PAIR, _orders())


async def test_validate_reply_without_result_raises() -> None:
    gateway, _ = _gateway({"error": []})

    with pytest.raises(KrakenAPIError, match="no result"):
        await gateway.place_orders_batch(_PAIR, _orders(), validate=True)


@pytest.mark.parametrize("result", [{}, {"orders": []}], ids=["omitted", "empty"])
async def test_validate_reply_with_omitted_or_empty_orders_returns_empty(
    result: dict[str, Any],
) -> None:
    gateway, _ = _gateway({"error": [], "result": result})

    assert await gateway.place_orders_batch(_PAIR, _orders(), validate=True) == []


async def test_validate_reply_with_null_orders_raises() -> None:
    gateway, _ = _gateway({"error": [], "result": {"orders": None}})

    with pytest.raises(ValidationError):
        await gateway.place_orders_batch(_PAIR, _orders(), validate=True)


async def test_validate_at_open_order_cap_skips_room_check_but_charges_matching_units() -> None:
    gateway, sent = _gateway({"error": [], "result": {"orders": [{"order": "x"}] * 3}})
    vars(gateway)["_open_order_counts"] = {_PAIR: 10_000}  # far past any tier cap

    with patch.object(
        orders_mod, "_request_keyed", wraps=orders_mod._request_keyed
    ) as request_keyed:
        result = await gateway.place_orders_batch(_PAIR, _orders(3), validate=True)

    assert result == []
    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]  # no OpenOrders refresh
    request_keyed.assert_called_once()
    assert request_keyed.call_args.args[4] == 2  # ceil(3 / 2) matching units still charged
    assert vars(gateway).get("_order_placed_at", {}) == {}
    assert vars(gateway)["_open_order_counts"][_PAIR] == 10_000
