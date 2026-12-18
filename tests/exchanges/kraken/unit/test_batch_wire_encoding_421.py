"""Wire-level acceptance tests for #421: Kraken batch calls must send signed JSON bodies.

Kraken's AddOrderBatch and CancelOrderBatch take a JSON body (``application/json``)
with top-level ``nonce`` and ``orders`` (an array). Interception is at the httpx
boundary (``httpx.MockTransport``), so every assertion is made on the real
``httpx.Request`` the transport built. API-Sign is recomputed over the exact sent bytes:

* ``API-Sign = base64(HMAC-SHA512(b64decode(secret), uri_path + SHA256(nonce + body)))``

Helpers are copied from ``test_private_request_wire_215.py`` on purpose.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_API_KEY = "test-api-key"
_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "rest"
_ADD_ORDER_BATCH_REPLY: dict[str, Any] = json.loads(
    (_FIXTURES / "add_order_batch.json").read_text(encoding="utf-8")
)
_CANCEL_ORDER_BATCH_REPLY: dict[str, Any] = {"error": [], "result": {"count": 2}}

_PAIR = "XBTUSD"
_TXID_1 = "OABCDE-AAAAA-AAAAAA"
_TXID_2 = "OABCDE-BBBBB-BBBBBB"


def _order_one() -> dict[str, object]:
    return {"ordertype": "limit", "type": "buy", "volume": "0.01", "price": "100"}


def _order_two() -> dict[str, object]:
    return {"ordertype": "limit", "type": "sell", "volume": "0.02", "price": "200"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _install_capture(rest: object, reply: dict, sent: list[httpx.Request]) -> None:
    """Replace the transport's httpx client with one backed by a recording MockTransport."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=reply)

    rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[attr-defined]


def _kraken(reply: dict) -> tuple[KrakenGateway, list[httpx.Request]]:
    gateway = KrakenGateway(_API_KEY, _SECRET)
    gateway._started = True  # skip start(): no server_time / WebSocket
    sent: list[httpx.Request] = []
    _install_capture(gateway._rest, reply, sent)
    return gateway, sent


def _assert_json(request: httpx.Request) -> dict[str, Any]:
    """Assert a JSON POST carrying a numeric nonce; return the decoded body."""
    content_type = request.headers.get("content-type", "")
    assert content_type.startswith("application/json"), (
        f"Content-Type is {content_type!r}, body is {request.content!r}"
    )
    body = json.loads(request.content.decode("utf-8"))
    assert isinstance(body, dict), f"JSON body is not an object: {body!r}"
    nonce = body.get("nonce")
    assert (isinstance(nonce, int) and not isinstance(nonce, bool)) or (
        isinstance(nonce, str) and nonce.isdigit()
    ), f"nonce is not numeric: {nonce!r}"
    return body


def _kraken_expected_sign(request: httpx.Request, nonce: str) -> str:
    """Kraken's documented API-Sign over the exact bytes sent."""
    body = request.content.decode("utf-8")
    digest = hashlib.sha256((nonce + body).encode()).digest()
    mac = hmac.new(
        base64.b64decode(_SECRET),
        request.url.path.encode() + digest,
        hashlib.sha512,
    )
    return base64.b64encode(mac.digest()).decode()


# ---------------------------------------------------------------------------
# 1. AddOrderBatch body
# ---------------------------------------------------------------------------


async def test_add_order_batch_sends_json_body() -> None:
    gateway, sent = _kraken(_ADD_ORDER_BATCH_REPLY)

    await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    assert len(sent) == 1
    request = sent[0]
    assert request.url.path == "/0/private/AddOrderBatch"
    body = _assert_json(request)
    assert body["pair"] == _PAIR
    assert body["orders"] == [_order_one(), _order_two()]


# ---------------------------------------------------------------------------
# 2. AddOrderBatch API-Sign over the exact sent bytes
# ---------------------------------------------------------------------------


async def test_add_order_batch_api_sign_covers_exact_sent_bytes() -> None:
    gateway, sent = _kraken(_ADD_ORDER_BATCH_REPLY)

    await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()])

    request = sent[0]
    body = _assert_json(request)
    assert request.headers["API-Key"] == _API_KEY
    assert request.headers["API-Sign"] == _kraken_expected_sign(request, str(body["nonce"]))


# ---------------------------------------------------------------------------
# 3. Nested close object survives as a JSON object
# ---------------------------------------------------------------------------


async def test_add_order_batch_nested_close_is_json_object() -> None:
    order = {**_order_one(), "close": {"ordertype": "stop-loss", "price": "90"}}
    gateway, sent = _kraken(_ADD_ORDER_BATCH_REPLY)

    await gateway.place_orders_batch(_PAIR, [order, _order_two()])

    body = _assert_json(sent[0])
    assert isinstance(body["orders"][0]["close"], dict)
    assert body["orders"][0]["close"] == {"ordertype": "stop-loss", "price": "90"}


# ---------------------------------------------------------------------------
# 4. CancelOrderBatch body and API-Sign
# ---------------------------------------------------------------------------


async def test_cancel_order_batch_sends_json_body() -> None:
    gateway, sent = _kraken(_CANCEL_ORDER_BATCH_REPLY)

    count = await gateway.cancel_orders_batch([(_PAIR, _TXID_1), (_PAIR, _TXID_2)])

    assert len(sent) == 1
    request = sent[0]
    assert request.url.path == "/0/private/CancelOrderBatch"
    body = _assert_json(request)
    orders = body["orders"]
    assert isinstance(orders, list)
    txids = [item["txid"] if isinstance(item, dict) else item for item in orders]
    assert txids == [_TXID_1, _TXID_2]
    assert request.headers["API-Key"] == _API_KEY
    assert request.headers["API-Sign"] == _kraken_expected_sign(request, str(body["nonce"]))
    assert count == 2
