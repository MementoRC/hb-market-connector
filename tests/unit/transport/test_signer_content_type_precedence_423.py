"""Red tests for issue #423 (Codex r5 LOW, rest_base.py:348).

When a signer adds its own Content-Type while signing and the caller also supplied one,
the signer's value (it signed over that value) must be the one sent, exactly once, as
long as the media type matches the required one. A different media type falls back to
the required bare type.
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

_FORM_BARE = "application/x-www-form-urlencoded"
_FORM_SIGNER = "application/x-www-form-urlencoded; charset=UTF-8"
_JSON_BARE = "application/json"
_JSON_SIGNER = "application/json; charset=utf-8"
_ENDPOINTS = {
    "form": Endpoint(path="/form", method="POST"),
    "batch": Endpoint(path="/batch", method="POST", idempotent=False, json_body=True),
}


class _AddingSigner:
    """Signer that adds a Content-Type header (under a chosen casing) while signing."""

    def __init__(self, body_format: BodyFormat, name: str, value: str) -> None:
        self.body_format = body_format
        self._name = name
        self._value = value

    async def sign(self, request: Request) -> Request:
        headers = dict(request.headers)
        headers[self._name] = self._value
        headers["X-Sig"] = "sig"
        return replace(request, headers=headers)


async def _send(
    endpoint_name: str, signer: _AddingSigner, headers: dict[str, str] | None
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


_CASINGS = ["content-type", "Content-Type"]


@pytest.mark.parametrize("caller_casing", _CASINGS)
@pytest.mark.parametrize("signer_casing", _CASINGS)
async def test_form_signer_content_type_wins_over_caller(
    signer_casing: str, caller_casing: str
) -> None:
    signer = _AddingSigner(BodyFormat.FORM_URLENCODED, signer_casing, _FORM_SIGNER)

    request = await _send("form", signer, {caller_casing: _FORM_BARE})

    assert request.headers.get_list("content-type") == [_FORM_SIGNER]


@pytest.mark.parametrize("caller_casing", _CASINGS)
@pytest.mark.parametrize("signer_casing", _CASINGS)
async def test_json_body_signer_content_type_wins_over_caller(
    signer_casing: str, caller_casing: str
) -> None:
    signer = _AddingSigner(BodyFormat.JSON, signer_casing, _JSON_SIGNER)

    request = await _send("batch", signer, {caller_casing: _JSON_BARE})

    assert request.headers.get_list("content-type") == [_JSON_SIGNER]


@pytest.mark.parametrize("signer_casing", _CASINGS)
async def test_form_signer_mismatched_media_type_sends_required_bare_type(
    signer_casing: str,
) -> None:
    signer = _AddingSigner(BodyFormat.FORM_URLENCODED, signer_casing, "text/plain")

    # Caller's value differs from the expected wire value, so ignoring the signer's
    # mismatched value would send the parameterised caller value and fail.
    request = await _send("form", signer, {"Content-Type": _FORM_SIGNER})

    assert request.headers.get_list("content-type") == [_FORM_BARE]


@pytest.mark.parametrize("signer_casing", _CASINGS)
async def test_json_body_signer_mismatched_media_type_sends_required_bare_type(
    signer_casing: str,
) -> None:
    signer = _AddingSigner(BodyFormat.JSON, signer_casing, "text/plain")

    # Caller's value differs from the expected wire value (see form variant above).
    request = await _send("batch", signer, {"Content-Type": _JSON_SIGNER})

    assert request.headers.get_list("content-type") == [_JSON_BARE]


@pytest.mark.parametrize("signer_casing", _CASINGS)
async def test_form_signer_value_without_caller_value_sent_verbatim_once(
    signer_casing: str,
) -> None:
    signer = _AddingSigner(BodyFormat.FORM_URLENCODED, signer_casing, _FORM_SIGNER)

    request = await _send("form", signer, None)

    assert request.headers.get_list("content-type") == [_FORM_SIGNER]


@pytest.mark.parametrize("signer_casing", _CASINGS)
async def test_json_body_signer_value_without_caller_value_sent_verbatim_once(
    signer_casing: str,
) -> None:
    signer = _AddingSigner(BodyFormat.JSON, signer_casing, _JSON_SIGNER)

    request = await _send("batch", signer, None)

    assert request.headers.get_list("content-type") == [_JSON_SIGNER]
