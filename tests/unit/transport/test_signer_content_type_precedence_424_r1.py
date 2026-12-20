"""Red tests for PR #424 Codex r1.

Content-Type precedence must depend on what the signer CHANGED, not on dict order, and
caller-only pre-sign selection must match development (first supplied value wins).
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
    from collections.abc import Callable

    from market_connector.auth.protocols import Request

_ENDPOINTS = {
    "form": Endpoint(path="/form", method="POST"),
    "batch": Endpoint(path="/batch", method="POST", idempotent=False, json_body=True),
}
# (endpoint, body format, bare required type, parameterized variant)
_CASES = [
    pytest.param(
        "form",
        BodyFormat.FORM_URLENCODED,
        "application/x-www-form-urlencoded",
        "application/x-www-form-urlencoded; charset=UTF-8",
        id="form",
    ),
    pytest.param(
        "batch",
        BodyFormat.JSON,
        "application/json",
        "application/json; charset=UTF-8",
        id="json_body",
    ),
]


class _Signer:
    def __init__(
        self, body_format: BodyFormat, change: Callable[[Request], dict[str, str]] | None
    ) -> None:
        self.body_format = body_format
        self._change = change

    async def sign(self, request: Request) -> Request:
        if self._change is None:
            return request
        return replace(request, headers=self._change(request))


async def _send(endpoint: str, signer: _Signer, headers: dict[str, str]) -> httpx.Request:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    rest = RestConnectorBase(
        "https://api.example.test", _ENDPOINTS, signer=signer, max_retries=0, retry_delay=0.0
    )
    rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await rest.request(endpoint, data={"a": "1"}, headers=headers)
    return sent[0]


@pytest.mark.parametrize(("endpoint", "fmt", "bare", "param"), _CASES)
async def test_signer_first_merge_signer_value_wins(
    endpoint: str, fmt: BodyFormat, bare: str, param: str
) -> None:
    signer = _Signer(fmt, lambda r: {"content-type": param, **r.headers})

    request = await _send(endpoint, signer, {"Content-Type": bare})

    assert request.headers.get_list("content-type") == [param]


@pytest.mark.parametrize(("endpoint", "fmt", "bare", "param"), _CASES)
async def test_signer_in_place_same_casing_mutation_wins(
    endpoint: str, fmt: BodyFormat, bare: str, param: str
) -> None:
    def change(request: Request) -> dict[str, str]:
        request.headers["Content-Type"] = param
        return request.headers

    request = await _send(endpoint, _Signer(fmt, change), {"Content-Type": bare})

    assert request.headers.get_list("content-type") == [param]


@pytest.mark.parametrize(("endpoint", "fmt", "bare", "param"), _CASES)
async def test_signer_leaving_content_type_unchanged_keeps_caller_value(
    endpoint: str, fmt: BodyFormat, bare: str, param: str
) -> None:
    signer = _Signer(fmt, lambda r: {**r.headers, "X-Sig": "sig"})

    request = await _send(endpoint, signer, {"Content-Type": param})

    assert request.headers.get_list("content-type") == [param]


@pytest.mark.parametrize(("endpoint", "fmt", "bare", "param"), _CASES)
async def test_signer_added_mismatched_media_type_sends_bare_required(
    endpoint: str, fmt: BodyFormat, bare: str, param: str
) -> None:
    signer = _Signer(fmt, lambda r: {**r.headers, "content-type": "text/plain"})

    request = await _send(endpoint, signer, {"Content-Type": bare})

    assert request.headers.get_list("content-type") == [bare]


@pytest.mark.parametrize(("endpoint", "fmt", "bare", "param"), _CASES)
async def test_caller_only_duplicate_selection_matches_development(
    endpoint: str, fmt: BodyFormat, bare: str, param: str
) -> None:
    signer = _Signer(fmt, None)

    request = await _send(endpoint, signer, {"Content-Type": param, "content-type": "text/plain"})

    assert request.headers.get_list("content-type") == [param]
