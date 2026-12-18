"""Red tests for Codex round-4 MEDIUM on PR #422.

A supplied Content-Type with parameters (for example ``; charset=UTF-8``) must be sent
verbatim, exactly once, and must equal the value the signer saw at signing time.

The mismatched-media-type rule for ``json_body`` endpoints (text/plain -> application/json)
is covered by the r1 M2 tests and is not duplicated here.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import httpx
import pytest

from market_connector.auth.spec import BodyFormat
from market_connector.transport.endpoint import Endpoint
from market_connector.transport.rest_base import RestConnectorBase

if TYPE_CHECKING:
    from market_connector.auth.protocols import Request

_FORM_CT = "application/x-www-form-urlencoded; charset=UTF-8"
_JSON_CT = "application/json; charset=utf-8"
_ENDPOINTS = {
    "form": Endpoint(path="/form", method="POST"),
    "batch": Endpoint(path="/batch", method="POST", idempotent=False, json_body=True),
}


class _RecordingSigner:
    """Signer that optionally sets Content-Type and records the one it signed over."""

    def __init__(self, body_format: BodyFormat, set_content_type: str | None = None) -> None:
        self.body_format = body_format
        self._set = set_content_type
        self.signed_content_types: list[str] = []

    async def sign(self, request: Request) -> Request:
        headers = dict(request.headers)
        if self._set is not None:
            headers["content-type"] = self._set
        self.signed_content_types.extend(
            v for k, v in headers.items() if k.lower() == "content-type"
        )
        headers["X-Sig"] = "sig"
        return replace(request, headers=headers)


async def _send(
    endpoint_name: str, signer: _RecordingSigner, headers: dict[str, str] | None
) -> httpx.Request:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    rest = RestConnectorBase(
        "https://api.example.test", _ENDPOINTS, signer=signer, max_retries=0, retry_delay=0.0
    )
    rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await rest.request(endpoint_name, data={"a": "1"}, headers=headers)
    return sent[0]


def _setup(
    source: str, casing: str, body_format: BodyFormat, value: str
) -> tuple[_RecordingSigner, dict[str, str] | None]:
    if source == "caller":
        return _RecordingSigner(body_format), {casing: value}
    return _RecordingSigner(body_format, set_content_type=value), None


@pytest.mark.parametrize("casing", ["Content-Type", "content-type"])
@pytest.mark.parametrize("source", ["caller", "signer"])
async def test_form_keeps_supplied_content_type_verbatim(source: str, casing: str) -> None:
    signer, headers = _setup(source, casing, BodyFormat.FORM_URLENCODED, _FORM_CT)

    request = await _send("form", signer, headers)

    assert request.headers.get_list("content-type") == [_FORM_CT]
    assert request.content == b"a=1"


@pytest.mark.parametrize("casing", ["Content-Type", "content-type"])
@pytest.mark.parametrize("source", ["caller", "signer"])
async def test_form_signed_content_type_equals_sent(source: str, casing: str) -> None:
    signer, headers = _setup(source, casing, BodyFormat.FORM_URLENCODED, _FORM_CT)

    request = await _send("form", signer, headers)

    sent = request.headers.get_list("content-type")
    assert len(sent) == 1
    assert signer.signed_content_types == sent


@pytest.mark.parametrize("casing", ["Content-Type", "content-type"])
async def test_json_body_keeps_supplied_charset_content_type(casing: str) -> None:
    signer, headers = _setup("caller", casing, BodyFormat.JSON, _JSON_CT)

    request = await _send("batch", signer, headers)

    assert request.headers.get_list("content-type") == [_JSON_CT]


@pytest.mark.parametrize("casing", ["Content-Type", "content-type"])
async def test_json_body_signed_content_type_equals_sent(casing: str) -> None:
    signer, headers = _setup("caller", casing, BodyFormat.JSON, _JSON_CT)

    request = await _send("batch", signer, headers)

    sent = request.headers.get_list("content-type")
    assert len(sent) == 1
    assert signer.signed_content_types == sent


async def test_form_without_supplied_content_type_sends_bare_form_type() -> None:
    signer = _RecordingSigner(BodyFormat.FORM_URLENCODED)

    request = await _send("form", signer, None)

    assert request.headers.get_list("content-type") == ["application/x-www-form-urlencoded"]
