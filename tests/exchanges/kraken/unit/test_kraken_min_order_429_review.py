"""Review follow-ups for #429 (PR #439): behaviours the first pass got wrong.

- Conditional ordertypes: ``price`` is a trigger, not the execution price. The cost check uses
  ``price`` for ``limit`` and ``price2`` for ``*-limit``; market-like conditional types
  (stop-loss, take-profit, trailing-stop) get the ordermin check only. Single and batch agree.
- Kraken relative prices (leading ``+``/``-``/``#``, trailing ``%``) are not absolute prices:
  the cost check is skipped for them, the ordermin check stays.
- NaN / Infinity volume or price is invalid input: ``ValueError``, nothing sent.
- ``place_bracket`` entries get the same pre-check.
- A batch is re-checked against the rules current right before it is sent (after the
  open-order room wait).
- Offenders are named as ``order <index>:``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from data_type_primitives import (
    LegRole,
    LegSpec,
    LinkedOrderSpec,
    LinkKind,
    TriggerKind,
    TriggerSpec,
)
from data_type_primitives.common import OrderType, TradeType

from market_connector.exchanges.kraken import errors
from market_connector.exchanges.kraken.mixins import orders as orders_mod
from tests.exchanges.kraken.unit import test_kraken_min_order_429 as base

if TYPE_CHECKING:
    import httpx

    from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_PAIR = base._PAIR
_D = Decimal

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


async def _gateway(reply: dict[str, Any]) -> tuple[KrakenGateway, list[httpx.Request]]:
    return await base._gateway(reply)


def _cond(ordertype: str, volume: str, price: str, price2: str | None = None) -> dict[str, object]:
    order: dict[str, object] = {
        "ordertype": ordertype,
        "type": "sell",
        "volume": volume,
        "price": price,
    }
    if price2 is not None:
        order["price2"] = price2
    return order


# Conditional types: trigger price is not the execution price


async def test_batch_market_like_conditional_gets_ordermin_check_only() -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    # trigger 100 * volume 0.02 = 2 < costmin 5, but a stop-loss is market-like on trigger
    batch = [_cond("stop-loss", "0.02", "100"), _cond("take-profit", "0.02", "100")]

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


async def test_batch_market_like_conditional_below_ordermin_rejected() -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    batch = [_cond("stop-loss", "0.005", "100000"), _cond("take-profit", "0.02", "100")]

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(_PAIR, batch)

    assert sent == []


async def test_batch_limit_conditional_uses_price2_for_cost_ok_case() -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    # trigger 100 would give cost 2 (< 5); the limit price2 10000 gives cost 200
    batch = [
        _cond("stop-loss-limit", "0.02", "100", "10000"),
        _cond("take-profit-limit", "0.02", "100", "10000"),
    ]

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


async def test_batch_limit_conditional_uses_price2_for_cost_reject_case() -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    # trigger 10000 would give cost 200; the limit price2 100 gives cost 2 < 5
    batch = [
        _cond("stop-loss-limit", "0.02", "10000", "100"),
        _cond("take-profit-limit", "0.1", "100", "100"),
    ]

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:") as excinfo:
        await gateway.place_orders_batch(_PAIR, batch)

    assert "order 1:" not in str(excinfo.value)
    assert sent == []


async def test_single_market_like_conditional_gets_ordermin_check_only() -> None:
    gateway, sent = await _gateway(base._ADD_ORDER_REPLY)

    await gateway.place_order(_PAIR, OrderType.STOP_LOSS, TradeType.SELL, _D("0.02"), _D("100"))

    assert [r.url.path for r in sent] == ["/0/private/AddOrder"]


async def test_single_limit_conditional_uses_price2_for_cost() -> None:
    gateway, sent = await _gateway(base._ADD_ORDER_REPLY)

    with pytest.raises(errors.KrakenOrderMinimumError):
        await gateway.place_order(
            _PAIR,
            OrderType.STOP_LOSS_LIMIT,
            TradeType.SELL,
            _D("0.02"),
            _D("10000"),  # trigger
            limit_price=_D("100"),  # price2: cost 2 < 5
        )

    assert sent == []


async def test_single_limit_conditional_accepted_when_price2_cost_ok() -> None:
    gateway, sent = await _gateway(base._ADD_ORDER_REPLY)

    await gateway.place_order(
        _PAIR,
        OrderType.STOP_LOSS_LIMIT,
        TradeType.SELL,
        _D("0.02"),
        _D("100"),  # trigger: cost 2 would reject
        limit_price=_D("10000"),  # price2: cost 200
    )

    assert [r.url.path for r in sent] == ["/0/private/AddOrder"]


# Relative prices


@pytest.mark.parametrize("price", ["+5", "-5", "#5", "5%", "+5%", "-0.5%", "#5%"])
async def test_batch_relative_price_skips_cost_check(price: str) -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    batch = [base._limit("buy", "0.02", price), base._limit("sell", "0.02", price)]

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


@pytest.mark.parametrize("price", ["+5", "#5", "5%"])
async def test_batch_relative_price_keeps_ordermin_check(price: str) -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    batch = [base._limit("buy", "0.005", price), base._limit("sell", "0.02", "10000")]

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(_PAIR, batch)

    assert sent == []


# NaN / Infinity


@pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity", "-Infinity"])
async def test_batch_non_finite_volume_is_value_error(bad: str) -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    batch = [base._limit("buy", bad, "100"), base._limit("sell", "0.1", "100")]

    with pytest.raises(ValueError, match=r"order 0"):
        await gateway.place_orders_batch(_PAIR, batch)

    assert sent == []


@pytest.mark.parametrize("bad", ["NaN", "Infinity"])
async def test_batch_non_finite_price_is_value_error(bad: str) -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)
    batch = [base._limit("buy", "0.1", "100"), base._limit("sell", "0.1", bad)]

    with pytest.raises(ValueError, match=r"order 1"):
        await gateway.place_orders_batch(_PAIR, batch)

    assert sent == []


async def test_single_nan_volume_is_value_error() -> None:
    gateway, sent = await _gateway(base._ADD_ORDER_REPLY)

    with pytest.raises(ValueError):  # noqa: PT011
        await gateway.place_order(_PAIR, "limit", "buy", _D("NaN"), _D("100"))

    assert sent == []


# Bracket entry


def _bracket(amount: str, price: str) -> LinkedOrderSpec:
    entry = LegSpec(
        role=LegRole.ENTRY,
        order_type=OrderType.LIMIT,
        trade_type=TradeType.BUY,
        amount=_D(amount),
        price=_D(price),
    )
    stop = LegSpec(
        role=LegRole.STOP_LOSS,
        order_type=OrderType.STOP_LOSS,
        trade_type=TradeType.SELL,
        amount=_D(amount),
        trigger=TriggerSpec(kind=TriggerKind.ABSOLUTE, value=_D("1")),
    )
    return LinkedOrderSpec(kind=LinkKind.BRACKET, legs=(entry, stop))


@pytest.mark.parametrize(
    ("amount", "price"),
    [("0.005", "10000"), ("0.02", "100")],
    ids=["below-ordermin", "below-costmin"],
)
async def test_bracket_entry_below_minimum_rejected_before_any_http(
    amount: str, price: str
) -> None:
    gateway, sent = await _gateway(base._ADD_ORDER_REPLY)

    with pytest.raises(errors.KrakenOrderMinimumError):
        await gateway.place_bracket(_PAIR, _bracket(amount, price))

    assert sent == []


async def test_bracket_entry_at_minimum_is_sent() -> None:
    gateway, sent = await _gateway(base._ADD_ORDER_REPLY)

    await gateway.place_bracket(_PAIR, _bracket("0.05", "100"))

    assert [r.url.path for r in sent] == ["/0/private/AddOrder"]


# Re-check after the open-order room wait


async def test_batch_rechecks_against_rules_current_after_room_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway, sent = await _gateway(base._BATCH_REPLY)

    async def refresh_during_wait(owner: Any, pair: str, count: int) -> None:
        raised = {}
        for key, rule in owner._trading_rules.items():
            raised[key] = type(rule)(
                trading_pair=rule.trading_pair,
                min_order_size=_D("1"),
                min_notional_size=rule.min_notional_size,
                amount_decimals=rule.amount_decimals,
                price_increment=rule.price_increment,
            )
        owner._trading_rules = raised

    monkeypatch.setattr(orders_mod, "_ensure_room", refresh_during_wait)

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(_PAIR, base._compliant_batch())

    assert sent == []


# Offenders are named by index in a form values cannot imitate


async def test_every_offender_named_as_order_index() -> None:
    gateway, _ = await _gateway(base._BATCH_REPLY)
    batch = [
        base._limit("buy", "0.005", "10000"),
        base._limit("sell", "0.02", "100"),
        base._limit("buy", "0.1", "100"),
    ]

    with pytest.raises(errors.KrakenOrderMinimumError) as excinfo:
        await gateway.place_orders_batch(_PAIR, batch)

    message = str(excinfo.value)
    assert "order 0:" in message
    assert "order 1:" in message
    assert "order 2:" not in message
