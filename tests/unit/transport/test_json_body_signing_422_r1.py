"""Red tests for Codex round-1 findings on PR #422 (json_body endpoints).

Interception is at the httpx boundary (``httpx.MockTransport``); every assertion is on
the real ``httpx.Request`` that was sent. Contracts pinned:

* M1: the JSON ``nonce`` that is sent is the one that was signed (a caller value is
  overwritten), and each send attempt carries its own fresh nonce and matching signature.
* M2: a caller-supplied Content-Type (any casing, any value) never disables JSON signing;
  exactly one Content-Type header is sent and it is application/json.
* L1: integer JSON nonce encoding is Kraken-specific; a non-numeric nonce source is
  signed and sent as the same string.
* L2: a json_body payload must be a JSON object; anything else raises before sending.
* L3: NaN / Infinity never reach the wire; ValueError before sending.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from decimal import Decimal
from typing import Any

import httpx
import pytest

from market_connector.auth.declarative import DeclarativeRestSigner
from market_connector.auth.spec import (
    AuthOutputSpec,
    BodyFormat,
    HmacSigningSpec,
    KeyEncoding,
    KeyMaterialSpec,
    NoncePlacement,
    NonceSource,
    NonceSpec,
    SigAlgorithm,
    SigEncoding,
    SignatureRecipe,
    TimestampFormat,
    TimestampSpec,
    TimestampUnit,
)
from market_connector.exchanges.kraken.specs import KRAKEN_HMAC_SPEC
from market_connector.transport.endpoint import Endpoint
from market_connector.transport.rest_base import RestConnectorBase

_API_KEY = "test-api-key"
_KRAKEN_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_GENERIC_SECRET = "generic-test-secret"
_PATH = "/0/private/Batch"

_ENDPOINTS = {"batch": Endpoint(path=_PATH, method="POST", idempotent=False, json_body=True)}

_UUID_HMAC_SPEC = HmacSigningSpec(
    key_material=KeyMaterialSpec(encoding=KeyEncoding.RAW_STR),
    timestamp=TimestampSpec(unit=TimestampUnit.MILLISECONDS, format=TimestampFormat.INTEGER),
    nonce=NonceSpec(
        source=NonceSource.UUID,
        monotonic=False,
        placement=NoncePlacement.BODY_FIELD,
        field_name="nonce",
    ),
    recipe=SignatureRecipe(
        template="{nonce}{body}",
        body_format=BodyFormat.JSON,
        body_hash=None,
        algorithm=SigAlgorithm.HMAC_SHA256,
        output_encoding=SigEncoding.HEX,
    ),
    output=AuthOutputSpec(headers={"X-Sign": "{sig}"}, body_inject=None, qs_inject=None),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _rest(spec: HmacSigningSpec, secret: str) -> tuple[RestConnectorBase, list[httpx.Request]]:
    signer = DeclarativeRestSigner.from_spec(spec, api_key=_API_KEY, secret=secret)
    rest = RestConnectorBase(
        "https://api.example.test", _ENDPOINTS, signer=signer, max_retries=0, retry_delay=0.0
    )
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"error": [], "result": {}})

    rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return rest, sent


def _kraken() -> tuple[RestConnectorBase, list[httpx.Request]]:
    return _rest(KRAKEN_HMAC_SPEC, _KRAKEN_SECRET)


def _kraken_sign(request: httpx.Request, nonce: str) -> str:
    digest = hashlib.sha256((nonce + request.content.decode("utf-8")).encode()).digest()
    mac = hmac.new(
        base64.b64decode(_KRAKEN_SECRET), request.url.path.encode() + digest, hashlib.sha512
    )
    return base64.b64encode(mac.digest()).decode()


def _json_body(request: httpx.Request) -> dict[str, Any]:
    body = json.loads(request.content.decode("utf-8"))
    assert isinstance(body, dict), f"JSON body is not an object: {body!r}"
    return body


# ---------------------------------------------------------------------------
# M1. Caller-supplied nonce is overwritten; sent nonce == signed nonce
# ---------------------------------------------------------------------------


async def test_caller_nonce_is_overwritten_and_matches_signature() -> None:
    rest, sent = _kraken()

    await rest.request("batch", data={"nonce": 1, "orders": [{"a": 1}]})

    request = sent[0]
    body = _json_body(request)
    assert body["nonce"] != 1, "caller-supplied nonce was kept instead of overwritten"
    assert request.headers["API-Sign"] == _kraken_sign(request, str(body["nonce"]))


async def test_each_send_of_same_data_carries_fresh_nonce_matching_its_own_sign() -> None:
    rest, sent = _kraken()
    data = {"nonce": 1, "orders": [{"a": 1}]}

    await rest.request("batch", data=data)
    await rest.request("batch", data=data)

    nonces = [_json_body(r)["nonce"] for r in sent]
    assert len(set(nonces)) == 2, f"nonce reused across sends: {nonces}"
    for request, nonce in zip(sent, nonces, strict=True):
        assert nonce != 1
        assert request.headers["API-Sign"] == _kraken_sign(request, str(nonce))


# ---------------------------------------------------------------------------
# M2. Caller Content-Type must not disable JSON signing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("content-type", "application/x-www-form-urlencoded"),
        ("Content-Type", "text/plain"),
        ("CONTENT-TYPE", "application/x-www-form-urlencoded"),
        ("cOnTeNt-TyPe", "text/plain"),
    ],
)
async def test_caller_content_type_does_not_disable_json_signing(name: str, value: str) -> None:
    rest, sent = _kraken()

    await rest.request("batch", data={"orders": [{"a": 1}]}, headers={name: value})

    request = sent[0]
    content_types = request.headers.get_list("content-type")
    assert len(content_types) == 1, f"Content-Type headers sent: {content_types!r}"
    assert content_types[0].startswith("application/json")
    body = _json_body(request)
    assert "nonce" in body, f"no nonce injected into {request.content!r}"
    assert body["orders"] == [{"a": 1}]
    assert request.headers["API-Sign"] == _kraken_sign(request, str(body["nonce"]))


# ---------------------------------------------------------------------------
# L1. Integer nonce encoding is Kraken-specific
# ---------------------------------------------------------------------------


async def test_non_numeric_nonce_source_is_signed_and_sent_as_same_string() -> None:
    rest, sent = _rest(_UUID_HMAC_SPEC, _GENERIC_SECRET)

    await rest.request("batch", data={"orders": [{"a": 1}]})

    request = sent[0]
    body = _json_body(request)
    nonce = body["nonce"]
    assert isinstance(nonce, str), f"nonce is {type(nonce).__name__}: {nonce!r}"
    expected = hmac.new(
        _GENERIC_SECRET.encode(),
        (nonce + request.content.decode("utf-8")).encode(),
        hashlib.sha256,
    ).hexdigest()
    assert request.headers["X-Sign"] == expected


async def test_kraken_json_nonce_is_a_json_integer() -> None:
    rest, sent = _kraken()

    await rest.request("batch", data={"orders": [{"a": 1}]})

    nonce = _json_body(sent[0])["nonce"]
    assert type(nonce) is int, f"nonce is {type(nonce).__name__}: {nonce!r}"


# ---------------------------------------------------------------------------
# L2. Non-object JSON payloads raise before any HTTP request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [["nonce"], [{"a": 1}], "nonce", 5])
async def test_non_object_payload_raises_before_sending(payload: Any) -> None:
    rest, sent = _kraken()

    with pytest.raises((TypeError, ValueError)):
        await rest.request("batch", data=payload)

    assert sent == [], "an HTTP request was made for a non-object JSON payload"


# ---------------------------------------------------------------------------
# L3. NaN / Infinity never reach the wire
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
async def test_non_finite_number_raises_value_error_before_sending(bad: Any, nested: bool) -> None:
    rest, sent = _kraken()
    data: dict[str, Any] = {"orders": [{"volume": bad}]} if nested else {"volume": bad}

    with pytest.raises(ValueError, match=r"(?i)nan|inf|finite|json"):
        await rest.request("batch", data=data)

    assert sent == [], "an HTTP request was made with a non-finite number"
