"""Acceptance tests for #428: validate=True classifies malformed ``error``/``txid`` UNKNOWN.

1. A described dry-run entry whose ``error`` field is present but not a non-empty
   str (``False``, ``0``, ``None``, ``[]``, ``{}``) is UNKNOWN, not clean.
2. A described dry-run entry whose ``txid`` is present but malformed (e.g. ``7``)
   is UNKNOWN, not clean. An absent ``txid`` (the normal dry-run shape) stays clean.

Both raise ``KrakenBatchPartialFailureError`` (``booked=False``) with the entry
index in ``unknown``. Placing mode (``validate=False``) is unchanged.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx
import pytest

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.exchanges.kraken.mixins import orders as orders_mod

_API_KEY = "test-api-key"
_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"

_DESCR_A = {"descr": {"order": "buy 0.01000000 XBTUSD @ limit 100.0"}}
_DESCR_B = {"descr": {"order": "sell 0.02000000 XBTUSD @ limit 200.0"}}


def _order_one() -> dict[str, object]:
    return {"ordertype": "limit", "type": "buy", "volume": "0.01", "price": "100"}


def _order_two() -> dict[str, object]:
    return {"ordertype": "limit", "type": "sell", "volume": "0.02", "price": "200"}


def _kraken(reply: dict) -> tuple[KrakenGateway, list[httpx.Request]]:
    gateway = KrakenGateway(_API_KEY, _SECRET)
    gateway._started = True  # skip start(): no server_time / WebSocket
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return gateway, sent


def _reply(*entries: Any) -> dict[str, Any]:
    return {"error": [], "result": {"orders": list(entries)}}


@pytest.mark.parametrize("error", [False, 0, None, [], {}], ids=repr)
async def test_validate_described_entry_with_malformed_error_is_unknown(error: Any) -> None:
    gateway, _ = _kraken(_reply(_DESCR_A, {**_DESCR_B, "error": error}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.booked is False
    assert 1 in excinfo.value.unknown
    assert excinfo.value.errors == {}
    assert excinfo.value.placed == {}


@pytest.mark.parametrize("txid", [7, True, 1.5, [], {}, ["a"]], ids=repr)
async def test_validate_described_entry_with_malformed_txid_is_unknown(txid: Any) -> None:
    gateway, _ = _kraken(_reply(_DESCR_A, {**_DESCR_B, "txid": txid}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.booked is False
    assert 1 in excinfo.value.unknown
    assert excinfo.value.placed == {}


async def test_validate_described_entries_without_error_or_txid_stay_clean() -> None:
    gateway, sent = _kraken(_reply(_DESCR_A, _DESCR_B))

    await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert len(sent) == 1


@pytest.mark.parametrize("error", [False, None], ids=repr)
async def test_placing_mode_ignores_malformed_error_on_placed_entry(error: Any) -> None:
    gateway, _ = _kraken(_reply({"txid": "OGOOD-1", "error": error}, {"txid": "OGOOD-2"}))

    await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    assert sorted(orders_mod._placed_at(gateway)) == ["OGOOD-1", "OGOOD-2"]


@pytest.mark.parametrize("bad", [7, []], ids=repr)
async def test_placing_mode_malformed_txid_stays_unknown(bad: Any) -> None:
    gateway, _ = _kraken(_reply({"txid": "OGOOD-3"}, {**_DESCR_B, "txid": bad}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    assert excinfo.value.placed == {0: "OGOOD-3"}
    assert excinfo.value.unknown == [1]
    assert list(orders_mod._placed_at(gateway)) == ["OGOOD-3"]
