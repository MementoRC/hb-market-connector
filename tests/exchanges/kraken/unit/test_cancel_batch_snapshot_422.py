"""Cancel batch snapshots ``orders`` at entry (#421, #422 Sourcery).

``cancel_orders_batch`` awaits the rate limiter while the caller still owns the
``orders`` sequence. A caller mutation landing during that await must not change the sent
body, the penalty/limiter units, or the post-response bookkeeping: all of them use the
entry snapshot. Pattern mirrors ``TestPayloadSnapshotAfterValidation`` in
``test_389_batch_param_guard.py``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from rate_limit.testing import ManualClock

from market_connector.exchanges.kraken.endpoints import ENDPOINT_REGISTRY
from market_connector.exchanges.kraken.mixins.orders import OrdersMixin
from market_connector.exchanges.kraken.specs import KRAKEN_RATE_LIMIT_SPEC
from market_connector.rate_limits.limiter import limiter_from_tiered_spec
from market_connector.transport.rest_base import RestConnectorBase

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from rate_limit import RateLimiter

PAIR = "XBTUSD"
TXIDS = ("OAAAAA-AAAAA-AAAAA1", "OAAAAA-AAAAA-AAAAA2")
EXTRA = ("ETHUSD", "OEXTRA-AAAAA-AAAAA3")


def _body(call: Any) -> dict:
    if call.kwargs.get("json") is not None:
        return call.kwargs["json"]
    return json.loads(call.kwargs["content"])


def _respond(*, url: str, **kwargs: Any) -> httpx.Response:
    body = kwargs.get("json") or json.loads(kwargs["content"])
    return httpx.Response(200, json={"error": [], "result": {"count": len(body["orders"])}})


class _Orders(OrdersMixin):
    def __init__(self, rest: RestConnectorBase, clock: ManualClock) -> None:
        self._rest = rest
        self._endpoints: dict = {}
        self._order_clock = clock

    @property
    def ready(self) -> bool:
        return True


@pytest.fixture
def limiter() -> RateLimiter:
    frozen = ManualClock()
    return limiter_from_tiered_spec(
        KRAKEN_RATE_LIMIT_SPEC, "STARTER", clock=frozen, sleep=frozen.sleep
    )


@pytest.fixture
def rest(limiter: RateLimiter) -> RestConnectorBase:
    return RestConnectorBase(
        "https://api.kraken.com", endpoints=ENDPOINT_REGISTRY, rate_limiter=limiter
    )


@pytest.fixture
def send(rest: RestConnectorBase) -> Iterator[AsyncMock]:
    with patch.object(rest, "_client") as mock_client:
        mock_client.request = AsyncMock(side_effect=_respond)
        yield mock_client.request


@pytest.fixture
def orders(rest: RestConnectorBase, send: AsyncMock) -> _Orders:
    clock = ManualClock()
    owner = _Orders(rest, clock)
    # Placed "now": cancel penalty is the worst case (age 0), and the txids are tracked.
    owner._order_placed_at = dict.fromkeys(TXIDS, clock())  # type: ignore[attr-defined]
    owner._open_order_counts = {PAIR: 5}  # type: ignore[attr-defined]
    return owner


def _mutators() -> dict[str, Callable[[list[Any]], None]]:
    return {"clear": lambda b: b.clear(), "append": lambda b: b.append(EXTRA)}


@pytest.mark.parametrize("mutation", ["clear", "append"])
async def test_mutation_during_reserve_uses_entry_snapshot(
    orders: _Orders,
    rest: RestConnectorBase,
    send: AsyncMock,
    limiter: RateLimiter,
    mutation: str,
) -> None:
    batch: list[Any] = [(PAIR, txid) for txid in TXIDS]
    mutate = _mutators()[mutation]

    def _mutate_caller_input(*_args: Any, **_kwargs: Any) -> None:
        mutate(batch)

    with (
        patch.object(
            limiter, "reserve", new_callable=AsyncMock, side_effect=_mutate_caller_input
        ) as reserve,
        patch.object(rest, "request", wraps=rest.request) as request_spy,
    ):
        count = await orders.cancel_orders_batch(batch)

    # The hook must have run, else the snapshot is never challenged.
    reserve.assert_awaited()
    assert batch != [(PAIR, txid) for txid in TXIDS]

    # Sent body and charged units: the two entry orders only.
    assert count == 2
    assert _body(send.call_args_list[0])["orders"] == list(TXIDS)
    cancel_calls = [c for c in request_spy.call_args_list if c.args[0] == "cancel_order_batch"]
    assert cancel_calls[0].kwargs["pools"] == {f"matching:{PAIR}": 16}

    # Bookkeeping: both entry orders forgotten and the open count lowered by exactly 2.
    assert not set(TXIDS) & set(orders._order_placed_at)  # type: ignore[attr-defined]
    assert orders._open_order_counts == {PAIR: 3}  # type: ignore[attr-defined]
