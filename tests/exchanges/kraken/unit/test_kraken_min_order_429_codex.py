"""Codex review follow-ups for #429 (PR #439, comment 8137608047).

- M1: ``volume="0"`` is how Kraken closes a margin position at its remaining size: not an
  ordermin violation.
- M2: ``oflags`` containing ``viqc`` means volume is in the quote currency, so it is compared
  with ``costmin`` and never with the base-currency ``ordermin``.
- L1: rules are reachable by the AssetPairs internal key (``XXBTZUSD``) too.
- L2: ``iceberg`` orders execute at ``price``, so they get the cost check.
- L3: a signed non-finite price (``-Infinity``) is invalid input, not a relative price.
- L4: the cost product is exact whatever the caller's Decimal context precision.
- L5: single and bracket orders are re-checked after the open-order room wait.
"""

from __future__ import annotations

import decimal
from decimal import Decimal
from typing import Any

import pytest

from market_connector.exchanges.kraken import errors
from market_connector.exchanges.kraken.mixins import orders as orders_mod
from tests.exchanges.kraken.unit import test_kraken_min_order_429 as base
from tests.exchanges.kraken.unit import test_kraken_min_order_429_review as review

_PAIR = base._PAIR
_D = Decimal

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _set_ordermin(owner: Any, value: str) -> None:
    rules = {}
    for key, rule in owner._trading_rules.items():
        rules[key] = type(rule)(
            trading_pair=rule.trading_pair,
            min_order_size=_D(value),
            min_notional_size=rule.min_notional_size,
            amount_decimals=rule.amount_decimals,
            price_increment=rule.price_increment,
        )
    owner._trading_rules = rules


# M1


@pytest.mark.parametrize("ordertype", ["market", "limit"])
async def test_batch_zero_volume_margin_close_is_not_rejected(ordertype: str) -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    close: dict[str, object] = {
        "ordertype": ordertype,
        "type": "sell",
        "volume": "0",
        "leverage": "2",
    }
    if ordertype == "limit":
        close["price"] = "100"
    batch = [close, base._limit("buy", "0.1", "100")]

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


# M2


async def test_batch_viqc_volume_not_compared_with_base_ordermin() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    _set_ordermin(gateway, "100")  # base ordermin far above the quote-currency volume
    buy: dict[str, object] = {
        "ordertype": "market",
        "type": "buy",
        "volume": "10",
        "oflags": "viqc",
    }
    batch = [buy, {**buy, "oflags": "fciq,viqc"}]  # fee-currency flag is valid on a market order

    await gateway.place_orders_batch(_PAIR, batch)

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


async def test_batch_viqc_volume_below_costmin_rejected() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    buy: dict[str, object] = {"ordertype": "market", "type": "buy", "volume": "4", "oflags": "viqc"}
    batch = [buy, {**buy, "volume": "10"}]

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:") as excinfo:
        await gateway.place_orders_batch(_PAIR, batch)

    assert "order 1:" not in str(excinfo.value)
    assert sent == []


# L1


async def test_batch_internal_pair_id_gets_the_precheck() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    batch = [base._limit("buy", "0.005", "10000"), base._limit("sell", "0.1", "100")]

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch("XXBTZUSD", batch)

    assert sent == []


# L2


async def test_batch_iceberg_gets_the_cost_check() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    iceberg: dict[str, object] = {
        "ordertype": "iceberg",
        "type": "buy",
        "volume": "0.02",
        "price": "100",  # cost 2 < costmin 5
        "displayvol": "0.01",
    }

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(_PAIR, [iceberg, base._limit("buy", "0.1", "100")])

    assert sent == []


# L3


@pytest.mark.parametrize("bad", ["-Infinity", "+Infinity", "-NaN", "+inf"])
async def test_batch_signed_non_finite_price_is_value_error(bad: str) -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    batch = [base._limit("buy", "0.1", "100"), base._limit("sell", "0.1", bad)]

    with pytest.raises(ValueError, match=r"order 1"):
        await gateway.place_orders_batch(_PAIR, batch)

    assert sent == []


# L4


async def test_cost_is_exact_under_low_caller_precision() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    # cost 499.999 * 0.01 = 4.99999 < costmin 5, but rounds to 5.00 at precision 3
    batch = [base._limit("buy", "0.01", "499.999"), base._limit("sell", "0.1", "100")]

    with decimal.localcontext() as ctx:
        ctx.prec = 3
        with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
            await gateway.place_orders_batch(_PAIR, batch)

    assert sent == []


# L5


async def _raise_ordermin_during_room_wait(owner: Any, pair: str, count: int) -> None:
    _set_ordermin(owner, "1")


async def test_single_order_rechecked_after_room_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway, sent = await base._gateway(base._ADD_ORDER_REPLY)
    monkeypatch.setattr(orders_mod, "_ensure_room", _raise_ordermin_during_room_wait)

    with pytest.raises(errors.KrakenOrderMinimumError):
        await gateway.place_order(_PAIR, "limit", "buy", _D("0.1"), _D("100"))

    assert sent == []


async def test_bracket_entry_rechecked_after_room_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway, sent = await base._gateway(base._ADD_ORDER_REPLY)
    monkeypatch.setattr(orders_mod, "_ensure_room", _raise_ordermin_during_room_wait)

    with pytest.raises(errors.KrakenOrderMinimumError):
        await gateway.place_bracket(_PAIR, review._bracket("0.05", "100"))

    assert sent == []
