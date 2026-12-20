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
    assert excinfo.value.booked is True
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
    ("entries", "observed"),
    [
        ([], []),
        ([{"txid": _TXID}], [_TXID]),
        ([{"txid": "O1"}, {"txid": "O2"}, {"txid": "O3"}], ["O1", "O2", "O3"]),
        ([{"error": "EOrder:A"}, {"txid": "O2"}, {"txid": ""}], ["O2"]),
    ],
    ids=["empty", "short", "long", "long-mixed"],
)
async def test_placing_reply_count_mismatch_books_observed_txids_and_raises(
    entries: list[dict[str, str]], observed: list[str]
) -> None:
    gateway, _ = _gateway({"error": [], "result": {"orders": entries}})

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    err = excinfo.value
    assert isinstance(err, OrderRejectedError)
    assert err.observed_txids == observed
    assert (err.submitted, err.received) == (2, len(entries))
    assert err.index_mapping_known is False
    assert err.placed == {}
    assert "entries for 2 orders" in str(err)
    assert set(vars(gateway).get("_order_placed_at", {})) == set(observed)
    assert vars(gateway).get("_open_order_counts", {}).get(_PAIR, 0) == len(observed)


async def test_placing_reply_with_omitted_orders_raises() -> None:
    gateway, _ = _gateway({"error": [], "result": {}})

    with pytest.raises(KrakenBatchPartialFailureError, match="entries for 2 orders") as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert excinfo.value.observed_txids == []
    assert vars(gateway).get("_order_placed_at", {}) == {}


async def test_empty_string_txid_is_unknown_not_placed() -> None:
    gateway, _ = _gateway({"error": [], "result": {"orders": [{"txid": _TXID}, {"txid": ""}]}})

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert excinfo.value.placed == {0: _TXID}
    assert excinfo.value.errors == {}
    assert excinfo.value.unknown == [1]
    assert set(vars(gateway)["_order_placed_at"]) == {_TXID}


async def test_missing_txid_without_error_is_unknown() -> None:
    gateway, _ = _gateway({"error": [], "result": {"orders": [{"txid": _TXID}, {}]}})

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert excinfo.value.placed == {0: _TXID}
    assert excinfo.value.errors == {}
    assert excinfo.value.unknown == [1]


async def test_mixed_placed_rejected_unknown_entries() -> None:
    gateway, _ = _gateway(
        {
            "error": [],
            "result": {"orders": [{"txid": _TXID}, {"error": "EOrder:A"}, {"txid": None}]},
        }
    )

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders(3))

    assert excinfo.value.placed == {0: _TXID}
    assert excinfo.value.errors == {1: "EOrder:A"}
    assert excinfo.value.unknown == [2]
    assert set(vars(gateway)["_order_placed_at"]) == {_TXID}
    assert vars(gateway)["_open_order_counts"][_PAIR] == 1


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


@pytest.mark.parametrize("bad", [True, 1, {"msg": "x"}, ["EOrder:A"], ""], ids=repr)
async def test_placing_non_str_entry_error_is_unknown_not_rejected(bad: Any) -> None:
    gateway, _ = _gateway({"error": [], "result": {"orders": [{"txid": _TXID}, {"error": bad}]}})

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders())

    assert excinfo.value.placed == {0: _TXID}
    assert excinfo.value.errors == {}
    assert excinfo.value.unknown == [1]
    assert excinfo.value.booked is True


@pytest.mark.parametrize("bad", [True, 1, {"msg": "x"}, ["EOrder:A"]], ids=repr)
async def test_validate_non_str_entry_error_is_unknown_not_rejected(bad: Any) -> None:
    descr = {"descr": {"order": "buy 0.01 XBTUSD @ limit 100"}}
    gateway, _ = _gateway({"error": [], "result": {"orders": [descr, {"error": bad, **descr}]}})

    with pytest.raises(KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, _orders(), validate=True)

    assert excinfo.value.errors == {}
    assert excinfo.value.unknown == [1]
    assert excinfo.value.booked is False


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
