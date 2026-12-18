"""Acceptance tests: local guard in Kraken ``place_orders_batch`` (#389).

Kraken rejects, live-verified, an order carrying both ``userref`` and ``cl_ord_id``
(``EGeneral:Invalid arguments``), and an order carrying ``cl_ord_id`` together with any
``close[...]`` key (``EOrder:cl_ord_id is not supported on conditional close``).

Contract the implementation must provide on ``OrdersMixin.place_orders_batch``:

- Any order dict with both ``userref`` and ``cl_ord_id`` raises ``ValueError`` before a request.
- Any order dict with ``cl_ord_id`` and a ``close[...]`` key raises ``ValueError`` before a request.
- Any order dict with ``cl_ord_id`` and a nested ``close`` key raises ``ValueError``
  before a request.
- Non-dict batch entries raise ``ValueError`` naming the index before a request.
- Non-str keys in an order dict never crash the guard; the conflict is still reported
  as ``ValueError``.
- Every order in the batch is checked, not only the first.
- Valid combinations are sent unchanged, and the caller's input is not mutated.

Fixtures and transport mocking are copied from ``test_amend_edit_batch_117.py``.
"""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from rate_limit.testing import ManualClock

from market_connector.exchanges.kraken.endpoints import ENDPOINT_REGISTRY
from market_connector.exchanges.kraken.mixins import orders as orders_mod
from market_connector.exchanges.kraken.mixins.orders import OrdersMixin
from market_connector.exchanges.kraken.specs import KRAKEN_RATE_LIMIT_SPEC
from market_connector.rate_limits.limiter import limiter_from_tiered_spec
from market_connector.transport.rest_base import RestConnectorBase

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rate_limit import RateLimiter

_FIXTURES = Path(__file__).parent.parent / "fixtures" / "rest"
PAIR = "XBTUSD"
CL_ORD_ID = "cl-389-client-1"
CLOSE_KEYS = ("close[ordertype]", "close[price]", "close[price2]")


def _load(name: str) -> dict:
    with (_FIXTURES / name).open() as fh:
        return json.load(fh)


def _body(call: Any) -> dict:
    """The JSON body of a recorded transport call (plain or pre-serialised)."""
    if call.kwargs.get("json") is not None:
        return call.kwargs["json"]
    return json.loads(call.kwargs["content"])


def _respond(*, url: str, **kwargs: Any) -> httpx.Response:
    name = url.rsplit("/", 1)[-1]
    if name == "AddOrderBatch":
        body = kwargs.get("json") or json.loads(kwargs["content"])
        template = _load("add_order_batch.json")
        entry = template["result"]["orders"][0]
        template["result"]["orders"] = [
            {"txid": f"{entry['txid'][:-2]}{i:02d}"} for i in range(len(body["orders"]))
        ]
        return httpx.Response(200, json=template)
    return httpx.Response(200, json=_load("add_order.json"))


class _Orders(OrdersMixin):
    def __init__(self, rest: RestConnectorBase, clock: ManualClock) -> None:
        self._rest = rest
        self._endpoints: dict = {}
        self._order_clock = clock

    @property
    def ready(self) -> bool:
        return True


@pytest.fixture
def order_clock() -> ManualClock:
    """Order-age clock; kept separate so ageing does not refill the limiter's pools."""
    return ManualClock()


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
def orders(rest: RestConnectorBase, order_clock: ManualClock, send: AsyncMock) -> _Orders:
    return _Orders(rest, order_clock)


def _plain(**extra: str) -> dict[str, object]:
    return {"type": "buy", "ordertype": "limit", "volume": "1", "price": "30000", **extra}


def _calls_to(send: AsyncMock, suffix: str) -> list[Any]:
    return [c for c in send.call_args_list if c.kwargs["url"].endswith(suffix)]


class TestUserrefWithClOrdId:
    """Rule 1: ``userref`` and ``cl_ord_id`` on the same order is rejected before any request."""

    async def test_single_bad_order_rejected_before_send(
        self, orders: _Orders, send: AsyncMock, limiter: RateLimiter
    ) -> None:
        batch = [_plain(userref="7", cl_ord_id=CL_ORD_ID), _plain()]

        with (
            patch.object(limiter, "reserve", new_callable=AsyncMock) as reserve,
            pytest.raises(ValueError, match="userref"),
        ):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()
        reserve.assert_not_called()

    async def test_bad_order_in_second_position_rejected_before_send(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        batch = [_plain(), _plain(userref="7", cl_ord_id=CL_ORD_ID)]

        with pytest.raises(ValueError, match="userref"):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()


class TestClOrdIdWithCloseKey:
    """Rule 2: ``cl_ord_id`` with any ``close[...]`` key is rejected before any request."""

    @pytest.mark.parametrize("close_key", CLOSE_KEYS)
    async def test_cl_ord_id_with_close_key_rejected_before_send(
        self, orders: _Orders, send: AsyncMock, close_key: str
    ) -> None:
        batch = [_plain(cl_ord_id=CL_ORD_ID, **{close_key: "limit"}), _plain()]

        with pytest.raises(ValueError, match="close"):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()


class TestNonStrKeyBeforeCloseKey:
    """A non-str key must not crash the guard; the cl_ord_id/close conflict is still reported."""

    async def test_non_str_key_before_close_key_raises_conflict(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        bad: dict[Any, Any] = {
            1: "x",
            **_plain(cl_ord_id=CL_ORD_ID, **{"close[ordertype]": "limit"}),
        }
        batch = [bad, _plain()]

        with pytest.raises(ValueError, match="cl_ord_id|close"):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()


class TestNonDictEntry:
    """A batch entry that is not a dict is rejected before any request, naming its index."""

    @pytest.mark.parametrize("entry", [None, ["cl_ord_id", CL_ORD_ID]])
    async def test_non_dict_entry_rejected_naming_index(
        self, orders: _Orders, send: AsyncMock, entry: object
    ) -> None:
        batch: list[Any] = [_plain(), entry]

        with pytest.raises(ValueError, match=r"\b1\b"):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()


class TestNestedCloseForm:
    """Nested ``close`` dict is treated like ``close[...]`` keys for the cl_ord_id rule."""

    async def test_cl_ord_id_with_nested_close_rejected_before_send(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        bad = {**_plain(cl_ord_id=CL_ORD_ID), "close": {"ordertype": "limit", "price": "1"}}
        batch = [bad, _plain()]

        with pytest.raises(ValueError, match="cl_ord_id|close"):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()

    async def test_userref_with_nested_close_sent_unchanged(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        batch = [
            {**_plain(userref="7"), "close": {"ordertype": "limit", "price": "31000"}},
            _plain(userref="8"),
        ]
        expected = copy.deepcopy(batch)

        txids = await orders.place_orders_batch(PAIR, batch)

        assert len(txids) == 2
        sent = _body(_calls_to(send, "AddOrderBatch")[0])
        assert sent["orders"] == expected
        assert batch == expected


class TestEveryOrderChecked:
    """Rule 3: the guard covers every order in the batch, not only the first."""

    async def test_close_conflict_in_second_order_rejected_before_send(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        batch = [
            _plain(),
            _plain(cl_ord_id=CL_ORD_ID, **{"close[ordertype]": "limit"}),
        ]

        with pytest.raises(ValueError, match="close"):
            await orders.place_orders_batch(PAIR, batch)

        send.assert_not_called()


class TestValidCombinationsUnchanged:
    """Rule 4: valid combinations are sent, payload equals input, input is not mutated."""

    async def test_userref_with_close_key_sent_unchanged(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        batch = [
            _plain(userref="7", **{"close[ordertype]": "limit", "close[price]": "31000"}),
            _plain(userref="8"),
        ]
        expected = copy.deepcopy(batch)

        txids = await orders.place_orders_batch(PAIR, batch)

        assert len(txids) == 2
        sent = _body(_calls_to(send, "AddOrderBatch")[0])
        assert sent["orders"] == expected
        assert batch == expected

    async def test_cl_ord_id_alone_sent_unchanged(self, orders: _Orders, send: AsyncMock) -> None:
        batch = [_plain(cl_ord_id=CL_ORD_ID), _plain(cl_ord_id="cl-389-client-2")]
        expected = copy.deepcopy(batch)

        txids = await orders.place_orders_batch(PAIR, batch)

        assert len(txids) == 2
        sent = _body(_calls_to(send, "AddOrderBatch")[0])
        assert sent["orders"] == expected
        assert batch == expected

    async def test_userref_alone_sent_unchanged(self, orders: _Orders, send: AsyncMock) -> None:
        batch = [_plain(userref="7"), _plain(userref="8")]
        expected = copy.deepcopy(batch)

        txids = await orders.place_orders_batch(PAIR, batch)

        assert len(txids) == 2
        sent = _body(_calls_to(send, "AddOrderBatch")[0])
        assert sent["orders"] == expected
        assert batch == expected


class TestPayloadSnapshotAfterValidation:
    """The sent payload must be the validated snapshot, not the live caller dicts.

    A caller mutation that lands while the rate limiter is awaited must not reach the wire.
    """

    async def test_mutation_during_reserve_not_sent(
        self, orders: _Orders, send: AsyncMock, limiter: RateLimiter
    ) -> None:
        batch: list[Any] = [_plain(cl_ord_id=CL_ORD_ID), _plain()]
        expected = copy.deepcopy(batch)

        def _mutate_caller_input(*_args: Any, **_kwargs: Any) -> None:
            batch[0]["userref"] = 7

        with patch.object(
            limiter, "reserve", new_callable=AsyncMock, side_effect=_mutate_caller_input
        ) as reserve:
            txids = await orders.place_orders_batch(PAIR, batch)

        # The mutation hook must actually have run, else the snapshot is never challenged.
        reserve.assert_awaited()
        assert batch[0].get("userref") == 7
        assert len(txids) == 2
        sent = _body(_calls_to(send, "AddOrderBatch")[0])
        assert "userref" not in sent["orders"][0]
        assert sent["orders"][0] == expected[0]


class _LockedDict(dict):  # type: ignore[type-arg]
    """A dict subclass carrying a non-copyable attribute (#420 Codex r3)."""


class TestMatchingUnitsFromSnapshot:
    """Matching units must come from the validated snapshot, not the caller's list (#420 r3)."""

    async def test_units_computed_from_snapshot_after_room_await(
        self, orders: _Orders, rest: RestConnectorBase
    ) -> None:
        batch: list[Any] = [_plain() for _ in range(5)]

        def _clear_caller_input(*_args: Any, **_kwargs: Any) -> None:
            batch.clear()

        with (
            patch.object(
                orders_mod,
                "_ensure_room",
                new_callable=AsyncMock,
                side_effect=_clear_caller_input,
            ),
            patch.object(rest, "request", wraps=rest.request) as request_spy,
        ):
            txids = await orders.place_orders_batch(PAIR, batch)

        assert len(txids) == 5
        batch_calls = [c for c in request_spy.call_args_list if c.args[0] == "add_order_batch"]
        # ceil(5 / 2) == 3 matching units; a caller list cleared mid-await would give 0.
        assert batch_calls[0].kwargs["pools"] == {f"matching:{PAIR}": 3}


class TestPlainDictSnapshot:
    """Dict subclasses with non-copyable attributes are snapshotted as plain dicts (#420 r3)."""

    async def test_dict_subclass_with_lock_attr_sent_as_plain_dict(
        self, orders: _Orders, send: AsyncMock
    ) -> None:
        locked = _LockedDict(_plain(userref="7"))
        locked.lock = threading.Lock()  # type: ignore[attr-defined]
        batch: list[Any] = [locked, _plain(userref="8")]

        txids = await orders.place_orders_batch(PAIR, batch)

        assert len(txids) == 2
        sent = _body(_calls_to(send, "AddOrderBatch")[0])
        assert type(sent["orders"][0]) is dict
        assert sent["orders"][0] == dict(locked)
        assert sent["orders"][1] == _plain(userref="8")
