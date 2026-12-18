"""Red test for Codex round-3 finding R3-a on PR #422.

On the generic JSON signer path (not ``Endpoint.json_body``), a caller- or signer-supplied
Content-Type such as ``application/merge-patch+json`` is sent as given, exactly once
(development behaviour: ``{"Content-Type": default, **req.headers}``).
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
    from collections.abc import Mapping

    from market_connector.auth.protocols import Request

_OVERRIDE = "application/merge-patch+json"
_ENDPOINTS = {"patch_thing": Endpoint(path="/things/1", method="PATCH")}


class _JsonSigner:
    """Minimal non-Kraken signer with JSON body format; optionally sets headers."""

    body_format = BodyFormat.JSON

    def __init__(self, extra_headers: Mapping[str, str] | None = None) -> None:
        self._extra = dict(extra_headers or {})

    async def sign(self, request: Request) -> Request:
        return replace(request, headers={**request.headers, "X-Sig": "sig", **self._extra})


async def _send(signer: _JsonSigner, headers: dict[str, str] | None) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    rest = RestConnectorBase(
        "https://api.example.test", _ENDPOINTS, signer=signer, max_retries=0, retry_delay=0.0
    )
    rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await rest.request("patch_thing", data={"a": 1}, headers=headers)
    return sent


@pytest.mark.parametrize("source", ["caller", "signer"])
async def test_generic_json_signer_keeps_supplied_content_type(source: str) -> None:
    if source == "caller":
        signer = _JsonSigner()
        headers: dict[str, str] | None = {"Content-Type": _OVERRIDE}
    else:
        signer = _JsonSigner({"Content-Type": _OVERRIDE})
        headers = None

    sent = await _send(signer, headers)

    request = sent[0]
    assert request.headers.get_list("content-type") == [_OVERRIDE]
    assert request.content == b'{"a": 1}'
    assert request.headers["X-Sig"] == "sig"


async def test_generic_json_signer_defaults_to_application_json() -> None:
    sent = await _send(_JsonSigner(), None)

    assert sent[0].headers.get_list("content-type") == ["application/json"]
