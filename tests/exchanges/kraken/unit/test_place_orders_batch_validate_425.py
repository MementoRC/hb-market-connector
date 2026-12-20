"""Acceptance tests for #425: ``KrakenGateway.place_orders_batch(..., validate=...)``.

Criteria (numbers are referenced in each test name):

1. Default (omitted or ``False``): the body is unchanged, with no ``validate`` key.
2. ``validate=True``: top-level JSON boolean ``"validate": true`` on the signed JSON
   path; API-Sign is computed over the body that contains it.
3. ``validate`` is keyword-only; a non-bool raises TypeError/ValueError before any
   request or rate-limiter call.
4. The #389 guards still raise with ``validate=True``, and nothing is sent.
5. A validate response (order descriptions, no txid) is handled without error.

Interception is at the httpx boundary (``httpx.MockTransport``), as in
``test_batch_wire_encoding_421.py``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.exchanges.kraken.mixins import orders as orders_mod

_API_KEY = "test-api-key"
_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "rest"
_ADD_ORDER_BATCH_REPLY: dict[str, Any] = json.loads(
    (_FIXTURES / "add_order_batch.json").read_text(encoding="utf-8")
)
_VALIDATE_REPLY: dict[str, Any] = {
    "error": [],
    "result": {
        "orders": [
            {"order": "buy 0.01000000 XBTUSD @ limit 100.0"},
            {"order": "sell 0.02000000 XBTUSD @ limit 200.0"},
        ]
    },
}

_PAIR = "XBTUSD"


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


def _json_body(request: httpx.Request) -> dict[str, Any]:
    assert request.headers.get("content-type", "").startswith("application/json")
    body = json.loads(request.content.decode("utf-8"))
    assert isinstance(body, dict)
    return body


def _expected_sign(request: httpx.Request, nonce: str) -> str:
    digest = hashlib.sha256((nonce + request.content.decode("utf-8")).encode()).digest()
    mac = hmac.new(base64.b64decode(_SECRET), request.url.path.encode() + digest, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()


# 1. Default body unchanged (regression guards)


_NONCE = 1_700_000_000_000_000


def _pinned_nonce() -> Any:
    return patch("market_connector.auth.declarative._next_time_nonce", return_value=_NONCE)


def _pre_425_body() -> bytes:
    """The exact wire body the default call sent before #425."""
    return json.dumps(
        {"nonce": _NONCE, "pair": _PAIR, "orders": [_order_one(), _order_two()]}
    ).encode("utf-8")


async def test_criterion_1_default_has_no_validate_key() -> None:
    gateway, sent = _kraken(_ADD_ORDER_BATCH_REPLY)

    with _pinned_nonce():
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    assert "validate" not in _json_body(sent[0])
    assert sent[0].content == _pre_425_body()


async def test_criterion_1_explicit_false_has_no_validate_key() -> None:
    gateway, sent = _kraken(_ADD_ORDER_BATCH_REPLY)

    with _pinned_nonce():
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=False)

    assert "validate" not in _json_body(sent[0])
    assert sent[0].content == _pre_425_body()


# 2. validate=True body and signature


async def test_criterion_2_validate_true_sends_json_boolean() -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)

    await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert len(sent) == 1
    assert sent[0].url.path == "/0/private/AddOrderBatch"
    body = _json_body(sent[0])
    assert body["validate"] is True
    assert body["pair"] == _PAIR
    assert body["orders"] == [_order_one(), _order_two()]


async def test_criterion_2_signature_covers_validate_body() -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)

    await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    request = sent[0]
    body = _json_body(request)
    assert body["validate"] is True
    assert request.headers["API-Key"] == _API_KEY
    assert request.headers["API-Sign"] == _expected_sign(request, str(body["nonce"]))


# 3. keyword-only and strictly bool


def test_criterion_3_validate_is_keyword_only() -> None:
    param = inspect.signature(KrakenGateway.place_orders_batch).parameters.get("validate")

    assert param is not None, "place_orders_batch has no 'validate' parameter"
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is False


async def test_criterion_3_validate_cannot_be_positional() -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)

    with pytest.raises(TypeError):
        await gateway.place_orders_batch(  # type: ignore[call-arg]
            _PAIR, [_order_one(), _order_two()], True
        )

    assert sent == []


@pytest.mark.parametrize("bad", ["true", 1, 0, None, "", [True]])
async def test_criterion_3_non_bool_raises_before_any_request(bad: object) -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)

    with (
        patch.object(orders_mod, "_ensure_room", new=AsyncMock()) as ensure_room,
        patch.object(orders_mod, "_request_keyed", new=AsyncMock()) as request_keyed,
        pytest.raises((TypeError, ValueError)) as excinfo,
    ):
        await gateway.place_orders_batch(
            _PAIR,
            [_order_one(), _order_two()],
            validate=bad,  # type: ignore[arg-type]
        )

    # An "unexpected keyword" TypeError is the pre-feature failure, not the contract.
    assert "unexpected keyword" not in str(excinfo.value)
    assert sent == []
    ensure_room.assert_not_awaited()
    request_keyed.assert_not_awaited()
    ensure_room.assert_not_called()
    request_keyed.assert_not_called()


# 4. #389 guards still fire with validate=True


@pytest.mark.parametrize(
    "bad_order",
    [
        {**_order_one(), "userref": 7, "cl_ord_id": "cl-425-a"},
        {**_order_one(), "cl_ord_id": "cl-425-b", "close[ordertype]": "stop-loss"},
        {**_order_one(), "cl_ord_id": "cl-425-c", "close": {"ordertype": "stop-loss"}},
    ],
    ids=["userref+cl_ord_id", "cl_ord_id+close[...]", "cl_ord_id+nested-close"],
)
async def test_criterion_4_389_guards_still_raise_with_validate(
    bad_order: dict[str, object],
) -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)

    with pytest.raises(ValueError, match=r"cl_ord_id"):
        await gateway.place_orders_batch(_PAIR, [bad_order, _order_two()], validate=True)

    assert sent == []


async def test_criterion_4_guard_fires_on_non_dict_entry_with_validate() -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)
    orders: list[Any] = [_order_one(), "not-a-dict"]

    with pytest.raises(ValueError, match=r"index 1 must be a dict"):
        await gateway.place_orders_batch(_PAIR, orders, validate=True)

    assert sent == []


@pytest.mark.parametrize(
    "bad_order",
    [
        {**_order_two(), "userref": 7, "cl_ord_id": "cl-425-d"},
        {**_order_two(), "cl_ord_id": "cl-425-e", "close[ordertype]": "stop-loss"},
        {**_order_two(), "cl_ord_id": "cl-425-f", "close": {"ordertype": "stop-loss"}},
    ],
    ids=["userref+cl_ord_id", "cl_ord_id+close[...]", "cl_ord_id+nested-close"],
)
async def test_criterion_4_guard_fires_on_conflict_after_a_valid_first_order(
    bad_order: dict[str, object],
) -> None:
    gateway, sent = _kraken(_VALIDATE_REPLY)

    with pytest.raises(ValueError, match=r"cl_ord_id"):
        await gateway.place_orders_batch(_PAIR, [_order_one(), bad_order], validate=True)

    assert sent == []


# 5. validate response (descriptions, no txid)

_DOCUMENTED_VALIDATE_REPLY: dict[str, Any] = {
    "error": [],
    "result": {
        "orders": [
            {"descr": {"order": "buy 0.01000000 XBTUSD @ limit 100.0"}},
            {"descr": {"order": "sell 0.02000000 XBTUSD @ limit 200.0"}},
        ]
    },
}


async def test_criterion_5_validate_response_without_txid_is_handled() -> None:
    gateway, sent = _kraken(_DOCUMENTED_VALIDATE_REPLY)

    result = await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert len(sent) == 1
    assert _json_body(sent[0])["validate"] is True
    assert result == []  # a validate call places nothing, so no txids


async def test_criterion_5_validate_response_with_flat_order_entries_is_handled() -> None:
    gateway, _ = _kraken(_VALIDATE_REPLY)

    result = await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert result == []


async def test_validate_per_entry_error_raises_instead_of_false_success() -> None:
    reply = {
        "error": [],
        "result": {
            "orders": [
                {"descr": {"order": "buy 0.01000000 XBTUSD @ limit 100.0"}},
                {"error": "EOrder:Invalid price"},
            ]
        },
    }
    gateway, sent = _kraken(reply)

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert len(sent) == 1
    assert excinfo.value.placed == {}
    assert excinfo.value.errors == {1: "EOrder:Invalid price"}
    assert excinfo.value.booked is False
    assert "dry run" in str(excinfo.value)


@pytest.mark.parametrize(
    "entry", [{}, {"txid": ""}, {"txid": None}], ids=["empty", "txid-empty", "txid-none"]
)
async def test_validate_unknown_entry_without_descr_raises(entry: dict[str, Any]) -> None:
    reply = {
        "error": [],
        "result": {"orders": [{"descr": {"order": "buy 0.01000000 XBTUSD @ limit 100.0"}}, entry]},
    }
    gateway, _ = _kraken(reply)

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.placed == {}
    assert excinfo.value.errors == {}
    assert excinfo.value.unknown == [1]
    assert excinfo.value.booked is False
    assert "dry run" in str(excinfo.value)


_DESCR_A = {"descr": {"order": "buy 0.01000000 XBTUSD @ limit 100.0"}}
_DESCR_B = {"descr": {"order": "sell 0.02000000 XBTUSD @ limit 200.0"}}


def _reply(*entries: Any) -> dict[str, Any]:
    return {"error": [], "result": {"orders": list(entries)}}


async def test_validate_txid_entry_raises_and_is_not_booked() -> None:
    gateway, _ = _kraken(_reply(_DESCR_A, {"txid": "OLIVE-1", **_DESCR_B}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.observed_txids == ["OLIVE-1"]
    assert excinfo.value.placed == {}
    assert excinfo.value.booked is False
    assert "NOT booked" in str(excinfo.value)
    assert orders_mod._placed_at(gateway) == {}


async def test_validate_txid_with_count_mismatch_reports_unknown_mapping() -> None:
    gateway, _ = _kraken(_reply({"txid": "OLIVE-2"}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.observed_txids == ["OLIVE-2"]
    assert excinfo.value.index_mapping_known is False
    assert excinfo.value.booked is False
    assert orders_mod._placed_at(gateway) == {}


@pytest.mark.parametrize(
    "entries",
    [[_DESCR_A], [_DESCR_A, _DESCR_B, _DESCR_B]],
    ids=["short", "long"],
)
async def test_validate_count_mismatch_raises_with_unknown_mapping(entries: list[Any]) -> None:
    gateway, _ = _kraken(_reply(*entries))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    err = excinfo.value
    assert err.index_mapping_known is False
    assert err.booked is False
    assert (err.submitted, err.received) == (2, len(entries))
    assert err.errors == {}
    assert err.unknown == []


@pytest.mark.parametrize(
    "entry",
    [
        {"descr": {"order": ""}},
        {"descr": {}},
        {"descr": "text"},
        {"order": 42},
        {"order": ""},
        {"descr": {"order": 42}},
        "not-a-dict",
    ],
)
async def test_validate_entry_without_description_text_is_unknown(entry: Any) -> None:
    gateway, _ = _kraken(_reply(_DESCR_A, entry))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.unknown == [1]
    assert excinfo.value.errors == {}
    assert excinfo.value.booked is False


@pytest.mark.parametrize("bad", [{"txid": 7}, "junk", 5, None])
async def test_validate_malformed_sibling_is_unknown_not_parse_error(bad: Any) -> None:
    gateway, _ = _kraken(_reply(_DESCR_A, bad))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.unknown == [1]
    assert excinfo.value.booked is False


@pytest.mark.parametrize("bad", [{"txid": 7}, "junk", None])
async def test_placing_malformed_sibling_still_books_valid_txid(bad: Any) -> None:
    gateway, _ = _kraken(_reply({"txid": "OGOOD-1"}, bad))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    assert excinfo.value.placed == {0: "OGOOD-1"}
    assert excinfo.value.unknown == [1]
    assert list(orders_mod._placed_at(gateway)) == ["OGOOD-1"]


@pytest.mark.parametrize("bad", [{"txid": 7}, "junk", None])
async def test_placing_malformed_sibling_with_count_mismatch_books_valid_txid(bad: Any) -> None:
    gateway, _ = _kraken(_reply({"txid": "OGOOD-2"}, bad, {"txid": "OGOOD-3"}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    assert excinfo.value.index_mapping_known is False
    assert excinfo.value.observed_txids == ["OGOOD-2", "OGOOD-3"]
    assert sorted(orders_mod._placed_at(gateway)) == ["OGOOD-2", "OGOOD-3"]


async def test_criterion_5_validate_response_with_omitted_orders_is_handled() -> None:
    gateway, sent = _kraken({"error": [], "result": {}})

    result = await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert len(sent) == 1
    assert result == []
