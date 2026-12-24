"""#429 extra: with no pair rule known, the min-order pre-check is skipped (today's behaviour)."""

from __future__ import annotations

import base64
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "rest"
_ADD_ORDER_REPLY: dict[str, Any] = json.loads(
    (_FIXTURES / "add_order.json").read_text(encoding="utf-8")
)
_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()


async def test_single_order_not_blocked_and_no_load_when_tables_not_loaded() -> None:
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_ADD_ORDER_REPLY)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    await gateway.place_order("XBTUSD", "limit", "buy", Decimal("0.00000001"), Decimal("1"))

    assert [r.url.path for r in sent] == ["/0/private/AddOrder"]
