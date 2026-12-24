"""Acceptance tests for #429: client-side ordermin/costmin pre-check on Kraken placement.

Decisions pinned here:

- ``place_orders_batch`` (``validate=False`` and ``validate=True``) and single-order
  ``place_order`` check each order against the pair's ``ordermin`` / ``costmin``
  (``AssetPairs``) before any request.
- ``volume < ordermin`` is rejected. A limit-priced order with ``price * volume < costmin``
  is rejected. A MARKET order (no price) gets the ``ordermin`` check only: no cost check
  and no extra network call.
- A batch with offenders raises ONE ``KrakenOrderMinimumError`` (a ``ValueError``
  subclass in ``market_connector.exchanges.kraken.errors``) naming every offending index,
  its value and the minimum. No HTTP call is made.
- A compliant batch is sent unchanged; an order exactly at the minimum is accepted.

Batch order dicts carry ``volume`` and ``price`` (strings). Pair info is served by an
``httpx.MockTransport`` answering ``/0/public/AssetPairs``, and loaded through the public
``get_asset_pairs()`` before the request log is cleared, so "no HTTP call" is observable.
The error class is imported inside each test so collection succeeds before it exists.
"""

from __future__ import annotations

import base64
import importlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "rest"
_BATCH_REPLY: dict[str, Any] = json.loads(
    (_FIXTURES / "add_order_batch.json").read_text(encoding="utf-8")
)
_ADD_ORDER_REPLY: dict[str, Any] = json.loads(
    (_FIXTURES / "add_order.json").read_text(encoding="utf-8")
)
_VALIDATE_REPLY: dict[str, Any] = {
    "error": [],
    "result": {
        "orders": [
            {"descr": {"order": "buy 0.10000000 XBTUSD @ limit 100.0"}},
            {"descr": {"order": "sell 0.10000000 XBTUSD @ limit 100.0"}},
        ]
    },
}

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"
_ORDERMIN = "0.01"
_COSTMIN = "5"
_ASSET_PAIRS_REPLY: dict[str, Any] = {
    "error": [],
    "result": {
        "XXBTZUSD": {
            "altname": "XBTUSD",
            "wsname": "XBT/USD",
            "base": "XXBT",
            "quote": "ZUSD",
            "pair_decimals": 1,
            "lot_decimals": 8,
            "ordermin": _ORDERMIN,
            "costmin": _COSTMIN,
        }
    },
}


def _limit(side: str, volume: str, price: str) -> dict[str, object]:
    return {"ordertype": "limit", "type": side, "volume": volume, "price": price}


def _market(side: str, volume: str) -> dict[str, object]:
    return {"ordertype": "market", "type": side, "volume": volume}


def _compliant_batch() -> list[dict[str, object]]:
    # cost 10 >= 5 and volume 0.1 >= 0.01
    return [_limit("buy", "0.1", "100"), _limit("sell", "0.1", "100")]


def _min_error_cls() -> type[ValueError]:
    errors = importlib.import_module("market_connector.exchanges.kraken.errors")
    return errors.KrakenOrderMinimumError  # AttributeError until implemented


async def _gateway(reply: dict[str, Any]) -> tuple[KrakenGateway, list[httpx.Request]]:
    """Gateway whose AssetPairs are already loaded; returns the post-load request log."""
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True  # skip start(): no server_time / WebSocket
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path.endswith("/AssetPairs"):
            return httpx.Response(200, json=_ASSET_PAIRS_REPLY)
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await gateway.get_asset_pairs()
    sent.clear()
    return gateway, sent


def _body(request: httpx.Request) -> dict[str, Any]:
    return json.loads(request.content.decode("utf-8"))  # type: ignore[no-any-return]


def test_error_class_is_a_value_error_subclass() -> None:
    cls = _min_error_cls()

    assert issubclass(cls, ValueError)
    assert cls is not ValueError


@pytest.mark.parametrize("validate", [False, True])
async def test_batch_rejects_below_ordermin_and_below_costmin_before_any_http(
    validate: bool,
) -> None:
    cls = _min_error_cls()
    reply = _VALIDATE_REPLY if validate else _BATCH_REPLY
    gateway, sent = await _gateway(reply)
    batch = [
        _limit("buy", "0.005", "10000"),  # index 0: volume 0.005 < ordermin 0.01 (cost 50 ok)
        _limit("sell", "0.02", "100"),  # index 1: cost 2 < costmin 5 (volume ok)
    ]

    with pytest.raises(cls) as excinfo:
        await gateway.place_orders_batch(_PAIR, batch, validate=validate)

    assert isinstance(excinfo.value, ValueError)
    message = str(excinfo.value)
    assert "0.005" in message
    assert _ORDERMIN in message
    assert _COSTMIN in message
    assert "0" in message
    assert "1" in message
    assert sent == []


async def test_batch_names_index_of_every_offender_not_only_the_first() -> None:
    cls = _min_error_cls()
    gateway, sent = await _gateway(_BATCH_REPLY)
    batch = [
        _limit("buy", "0.1", "100"),  # index 0 fine
        _limit("buy", "0.001", "100000"),  # index 1: below ordermin
        _limit("sell", "0.1", "100"),  # index 2 fine
        _limit("sell", "0.02", "100"),  # index 3: below costmin (cost 2)
    ]

    with pytest.raises(cls) as excinfo:
        await gateway.place_orders_batch(_PAIR, batch)

    message = str(excinfo.value)
    assert "0.001" in message
    assert "0.02" in message or "2" in message
    assert "3" in message
    assert "1" in message
    assert sent == []


async def test_market_order_below_ordermin_rejected_without_network() -> None:
    cls = _min_error_cls()
    gateway, sent = await _gateway(_BATCH_REPLY)
    batch = [_market("buy", "0.001"), _limit("sell", "0.1", "100")]

    with pytest.raises(cls) as excinfo:
        await gateway.place_orders_batch(_PAIR, batch)

    assert "0.001" in str(excinfo.value)
    assert sent == []


async def test_market_order_at_ordermin_has_no_cost_check_and_no_extra_call() -> None:
    gateway, sent = await _gateway(_BATCH_REPLY)
    batch = [_market("buy", _ORDERMIN), _market("sell", _ORDERMIN)]

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]
    assert _body(sent[0])["orders"] == batch


@pytest.mark.parametrize("validate", [False, True])
async def test_compliant_batch_sent_unchanged(validate: bool) -> None:
    reply = _VALIDATE_REPLY if validate else _BATCH_REPLY
    gateway, sent = await _gateway(reply)
    batch = _compliant_batch()

    await gateway.place_orders_batch(_PAIR, batch, validate=validate)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]
    body = _body(sent[0])
    assert body["pair"] == _PAIR
    assert body["orders"] == _compliant_batch()
    assert ("validate" in body) is validate


async def test_batch_exactly_at_minimums_is_accepted() -> None:
    gateway, sent = await _gateway(_BATCH_REPLY)
    batch = [
        _limit("buy", _ORDERMIN, "500"),  # volume == ordermin, cost 5 == costmin
        _limit("sell", "0.05", "100"),  # cost 5 == costmin
    ]

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]
    assert _body(sent[0])["orders"] == batch


# Single-order placement


@pytest.mark.parametrize("pair", ["XBTUSD", "BTC-USD"])
async def test_single_below_ordermin_rejected_before_any_http(pair: str) -> None:
    cls = _min_error_cls()
    gateway, sent = await _gateway(_ADD_ORDER_REPLY)

    with pytest.raises(cls) as excinfo:
        await gateway.place_order(pair, "limit", "buy", Decimal("0.005"), Decimal("10000"))

    assert "0.005" in str(excinfo.value)
    assert _ORDERMIN in str(excinfo.value)
    assert sent == []


@pytest.mark.parametrize("pair", ["XBTUSD", "BTC-USD"])
async def test_single_below_costmin_rejected_before_any_http(pair: str) -> None:
    cls = _min_error_cls()
    gateway, sent = await _gateway(_ADD_ORDER_REPLY)

    with pytest.raises(cls) as excinfo:
        await gateway.place_order(pair, "limit", "buy", Decimal("0.02"), Decimal("100"))

    assert _COSTMIN in str(excinfo.value)
    assert sent == []


async def test_single_market_below_ordermin_rejected_without_network() -> None:
    cls = _min_error_cls()
    gateway, sent = await _gateway(_ADD_ORDER_REPLY)

    with pytest.raises(cls):
        await gateway.place_order(_PAIR, "market", "buy", Decimal("0.001"))

    assert sent == []


async def test_single_market_at_ordermin_sent_with_no_extra_call() -> None:
    gateway, sent = await _gateway(_ADD_ORDER_REPLY)

    await gateway.place_order(_PAIR, "market", "buy", Decimal(_ORDERMIN))

    assert [r.url.path for r in sent] == ["/0/private/AddOrder"]


async def test_single_exactly_at_minimums_is_accepted() -> None:
    gateway, sent = await _gateway(_ADD_ORDER_REPLY)

    await gateway.place_order(_PAIR, "limit", "buy", Decimal(_ORDERMIN), Decimal("500"))

    assert [r.url.path for r in sent] == ["/0/private/AddOrder"]
