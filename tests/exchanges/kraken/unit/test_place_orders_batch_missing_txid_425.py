"""Regression for #425: a placing (non-validate) batch reply must not drop txid-less entries."""

from __future__ import annotations

import base64

import httpx
import pytest
from pydantic import ValidationError

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"
_REPLY = {
    "error": [],
    "result": {"orders": [{"txid": "OAAAAA-AAAAA-AAAAAA"}, {"error": "EOrder:Insufficient funds"}]},
}


async def test_entry_without_txid_raises_and_records_nothing() -> None:
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True
    gateway._rest._client = httpx.AsyncClient(  # type: ignore[attr-defined]
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=_REPLY))
    )
    orders: list[dict[str, object]] = [
        {"ordertype": "limit", "type": "buy", "volume": "0.01", "price": "100"},
        {"ordertype": "limit", "type": "sell", "volume": "0.02", "price": "200"},
    ]

    with pytest.raises(ValidationError, match=r"entry 1 has no txid.*Insufficient funds"):
        await gateway.place_orders_batch(_PAIR, orders)

    assert vars(gateway).get("_order_placed_at", {}) == {}
    assert vars(gateway).get("_open_order_counts", {}).get(_PAIR, 0) == 0
