"""Codex round-2 follow-ups for #429 (PR #439, comment 8137833199).

- R2-M1: any Kraken spelling of the pair (altname, wsname, internal id) gets the pre-check.
- R2-M2: a relative price (``#5%``) skips the cost check whatever the ambient Decimal traps.
- R2-M3: a malformed minimum is skipped (that pair only); the rest of the table installs.
- L1: internal ids keep their own rule when ``wsname`` is missing or the altname repeats.
- L-nonfinite: NaN/Infinity minimums are not cached.
- M2: zero-volume ``viqc`` is still compared with costmin.
- L3: a zero-volume limit close with a signed non-finite price is a ValueError.
- Neutral error wording, unhashable ``ordertype``, bounded error message size.
"""

from __future__ import annotations

import decimal
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from market_connector.exchanges.kraken import errors
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.exchanges.kraken.pairs import (
    TradingRule,
    check_order_minimums,
    execution_price,
    store_pair_tables,
)
from market_connector.exchanges.kraken.schemas.rest import AssetPairInfo
from tests.exchanges.kraken.unit import test_kraken_min_order_429 as base

_PAIR = base._PAIR
_D = Decimal

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


def _info(altname: str, wsname: str, ordermin: str = "0.01", costmin: str = "5") -> dict[str, Any]:
    return {
        "altname": altname,
        "wsname": wsname,
        "base": "XXBT",
        "quote": "ZUSD",
        "pair_decimals": 1,
        "lot_decimals": 8,
        "ordermin": ordermin,
        "costmin": costmin,
    }


async def _gateway_with(
    result: dict[str, dict[str, Any]],
) -> tuple[KrakenGateway, list[httpx.Request]]:
    gateway = KrakenGateway("test-api-key", base._SECRET)
    gateway._started = True
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path.endswith("/AssetPairs"):
            return httpx.Response(200, json={"error": [], "result": result})
        return httpx.Response(200, json=base._BATCH_REPLY)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await gateway.get_asset_pairs()
    sent.clear()
    return gateway, sent


def _bad_batch() -> list[dict[str, object]]:
    return [base._limit("buy", "0.005", "10000"), base._limit("sell", "0.1", "100")]


def _rule(ordermin: str = "0.01", costmin: str = "5") -> TradingRule:
    return TradingRule("XBT-USD", _D(ordermin), _D(costmin), 8, _D("0.1"))


def _owner(rule: TradingRule | None = None) -> Any:
    return SimpleNamespace(_trading_rules={"XBTUSD": rule or _rule()})


# R2-M1


@pytest.mark.parametrize("spelling", ["XBT/USD", "BTC/USD"])
async def test_slash_pair_spelling_gets_the_precheck(spelling: str) -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(spelling, _bad_batch())

    assert sent == []


# R2-M2


async def test_relative_price_skips_cost_check_with_invalid_operation_trap_off() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    relative: dict[str, object] = {
        "ordertype": "limit",
        "type": "buy",
        "volume": "0.1",
        "price": "#5%",
    }

    with decimal.localcontext() as ctx:
        ctx.traps[InvalidOperation] = False
        await gateway.place_orders_batch(_PAIR, [relative, base._limit("sell", "0.1", "100")])

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


# R2-M3 and non-finite minimums


async def test_malformed_minimum_isolates_that_pair_only() -> None:
    gateway, sent = await _gateway_with(
        {
            "XXBTZUSD": _info("XBTUSD", "XBT/USD"),
            "XETHZUSD": _info("ETHUSD", "ETH/USD", ordermin="not-a-number"),
        }
    )

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(_PAIR, _bad_batch())
    await gateway.place_orders_batch("ETHUSD", _bad_batch())  # no rule: nothing to check

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1"])
async def test_non_finite_or_negative_minimum_is_not_cached(bad: str) -> None:
    gateway, sent = await _gateway_with({"XXBTZUSD": _info("XBTUSD", "XBT/USD", ordermin=bad)})

    await gateway.place_orders_batch(_PAIR, _bad_batch())

    assert [r.url.path for r in sent] == ["/0/private/AddOrderBatch"]


def test_store_pair_tables_installs_valid_pairs_despite_a_malformed_one() -> None:
    owner = SimpleNamespace()
    pairs = {
        "XXBTZUSD": AssetPairInfo(**_info("XBTUSD", "XBT/USD")),
        "XETHZUSD": AssetPairInfo(**_info("ETHUSD", "ETH/USD", costmin="oops")),
    }

    store_pair_tables(owner, pairs, ticket=2)  # type: ignore[arg-type]

    assert "XBTUSD" in owner._trading_rules
    assert "ETHUSD" not in owner._trading_rules
    assert owner._wire_pair_published == 2


# L1


async def test_internal_id_without_wsname_keeps_its_rule() -> None:
    gateway, sent = await _gateway_with({"XXBTZUSD": _info("XBTUSD", "")})

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch("XXBTZUSD", _bad_batch())

    assert sent == []


async def test_duplicate_wsname_keeps_each_entrys_own_rule() -> None:
    gateway, sent = await _gateway_with(
        {
            "XXBTZUSD": _info("XBTUSD", "XBT/USD", ordermin="0.01"),
            "XBTUSD.d": _info("XBTUSD.d", "XBT/USD", ordermin="1"),
        }
    )
    batch = [base._limit("buy", "0.5", "100"), base._limit("sell", "0.5", "100")]

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch("XBTUSD.d", batch)

    assert sent == []


# M2


async def test_zero_volume_viqc_is_compared_with_costmin() -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    zero: dict[str, object] = {
        "ordertype": "market",
        "type": "buy",
        "volume": "0",
        "oflags": "viqc",
    }

    with pytest.raises(errors.KrakenOrderMinimumError, match=r"order 0:"):
        await gateway.place_orders_batch(_PAIR, [zero, base._limit("sell", "0.1", "100")])

    assert sent == []


# L3


@pytest.mark.parametrize("bad", ["-Infinity", "+Infinity", "-NaN"])
async def test_zero_volume_close_with_non_finite_price_is_value_error(bad: str) -> None:
    gateway, sent = await base._gateway(base._BATCH_REPLY)
    close: dict[str, object] = {
        "ordertype": "limit",
        "type": "sell",
        "volume": "0",
        "leverage": "2",
        "price": bad,
    }

    with pytest.raises(ValueError, match=r"order 0"):
        await gateway.place_orders_batch(_PAIR, [close, base._limit("buy", "0.1", "100")])

    assert sent == []


# Wording, ordertype type, message size


@pytest.mark.parametrize("field", ["volume", "price"])
def test_non_finite_error_does_not_say_batch(field: str) -> None:
    volume, price = ("NaN", "100") if field == "volume" else ("1", "Infinity")

    with pytest.raises(ValueError, match=r"not a finite number") as excinfo:
        check_order_minimums(_owner(), "XBTUSD", [(0, volume, price)])

    assert "Batch" not in str(excinfo.value)


@pytest.mark.parametrize("ordertype", [["limit"], {"a": 1}])
def test_unhashable_ordertype_is_not_a_type_error(ordertype: object) -> None:
    assert execution_price({"ordertype": ordertype, "price": "1"}) is None


def test_tiny_cost_gives_a_bounded_error_message() -> None:
    with pytest.raises(errors.KrakenOrderMinimumError) as excinfo:
        check_order_minimums(_owner(), "XBTUSD", [(0, "1E-999999999", "1E-999999999")])

    assert len(str(excinfo.value)) < 1000
