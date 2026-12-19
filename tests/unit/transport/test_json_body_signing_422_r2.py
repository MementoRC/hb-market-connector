"""Red tests for Codex round-2 findings on PR #422.

Interception is at the httpx boundary (``httpx.MockTransport``).

* R2-M: a caller-supplied JSON Content-Type (any casing) on a FORM (non-json_body)
  endpoint must not change signing: the body is form-urlencoded with the nonce, exactly
  one Content-Type (form) is sent, API-Sign verifies over the sent bytes, nothing raises.
* R2-L: a retried json_body request (CancelOrderBatch is idempotent, so it is retried)
  re-signs each attempt over that attempt's exact bytes with its own fresh integer nonce,
  and the caller's input is left unchanged.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import urllib.parse

import httpx
import pytest

from market_connector.auth.declarative import DeclarativeRestSigner
from market_connector.exchanges.kraken.endpoints import ENDPOINT_REGISTRY
from market_connector.exchanges.kraken.specs import KRAKEN_HMAC_SPEC
from market_connector.transport.rest_base import RestConnectorBase

_API_KEY = "test-api-key"
_KRAKEN_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()


def _rest(handler: httpx.MockTransport | None = None, *, max_retries: int = 0) -> RestConnectorBase:
    signer = DeclarativeRestSigner.from_spec(
        KRAKEN_HMAC_SPEC, api_key=_API_KEY, secret=_KRAKEN_SECRET
    )
    rest = RestConnectorBase(
        "https://api.example.test",
        ENDPOINT_REGISTRY,
        signer=signer,
        max_retries=max_retries,
        retry_delay=0.0,
    )
    rest._client = httpx.AsyncClient(transport=handler)
    return rest


def _kraken_sign(request: httpx.Request, nonce: str) -> str:
    digest = hashlib.sha256((nonce + request.content.decode("utf-8")).encode()).digest()
    mac = hmac.new(
        base64.b64decode(_KRAKEN_SECRET), request.url.path.encode() + digest, hashlib.sha512
    )
    return base64.b64encode(mac.digest()).decode()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Content-Type", "application/json"),
        ("content-type", "application/json"),
        ("CONTENT-TYPE", "Application/JSON; charset=utf-8"),
        ("cOnTeNt-TyPe", "application/json"),
    ],
)
async def test_caller_json_content_type_on_form_endpoint_does_not_change_signing(
    name: str, value: str
) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"error": [], "result": {}})

    rest = _rest(httpx.MockTransport(handler))

    await rest.request(
        "add_order",
        data={"pair": "XBTUSD", "type": "buy", "ordertype": "limit", "volume": "1"},
        headers={name: value},
    )

    request = sent[0]
    content_types = request.headers.get_list("content-type")
    assert content_types == ["application/x-www-form-urlencoded"], content_types
    fields = urllib.parse.parse_qs(request.content.decode("utf-8"), strict_parsing=True)
    assert fields["pair"] == ["XBTUSD"]
    assert len(fields["nonce"]) == 1
    assert request.headers["API-Sign"] == _kraken_sign(request, fields["nonce"][0])


async def test_retry_of_json_batch_resigns_each_attempt_with_fresh_nonce() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if len(sent) == 1:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"error": [], "result": {"count": 2}})

    rest = _rest(httpx.MockTransport(handler), max_retries=1)
    data = {"orders": [{"pair": "XBTUSD", "txid": "OAAAAA-BBBBB-CCCCCC"}]}
    original = copy.deepcopy(data)

    await rest.request("cancel_order_batch", data=data)

    assert len(sent) == 2
    nonces = []
    for request in sent:
        body = json.loads(request.content.decode("utf-8"))
        content_types = request.headers.get_list("content-type")
        assert len(content_types) == 1, content_types
        assert content_types[0].startswith("application/json"), content_types
        assert body["orders"] == data["orders"]
        assert type(body["nonce"]) is int
        assert request.headers["API-Sign"] == _kraken_sign(request, str(body["nonce"]))
        nonces.append(body["nonce"])
    assert nonces[0] < nonces[1], nonces
    assert data == original
