"""Acceptance tests for #384: the Kraken AssetPairs table must not go stale.

Derived from the issue text. A pair listed after the first AssetPairs load must be
known to ``get_trade_volume`` (fee-key mapping) and ``resolve_wire_pair`` once the
trading rules have been refreshed (``update_trading_rules``), without a restart or a
new gateway. Tests only use public / adapter-level entry points and the fake REST
transport; they do not assume how the shared table is invalidated or refreshed.
"""

from __future__ import annotations

import importlib
import logging
from decimal import Decimal
from typing import Any

import httpx
import pytest

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.exchanges.kraken.pairs import resolve_wire_pair
from market_connector.hb_compat.event_bus import EventBus
from market_connector.transport.response import Response

_CORE_MOD = "market_connector.exchanges.kraken.hb_compat.kraken_connector_core"


def _pair_info(altname: str, wsname: str, base: str, quote: str = "ZUSD") -> dict[str, Any]:
    return {
        "altname": altname,
        "wsname": wsname,
        "base": base,
        "quote": quote,
        "pair_decimals": 2,
        "lot_decimals": 4,
        "ordermin": "0.01",
        "costmin": "0.5",
    }


# The new pair deliberately has an internal key that differs from its altname, so a
# fee key can only be mapped through a current AssetPairs table.
_NEW_KEY = "XNEWZUSD"
_NEW_ALTNAME = "NEWUSD"
_NEW_PAIR = "NEW-USD"
_BTC_KEY = "XXBTZUSD"


class FakeKrakenRest:
    """Serves AssetPairs / TradeVolume from mutable tables and records every call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.asset_pairs: dict[str, Any] = {
            _BTC_KEY: _pair_info("XBTUSD", "XBT/USD", "XXBT"),
            "XETHZUSD": _pair_info("ETHUSD", "ETH/USD", "XETH"),
        }
        self.fees: dict[str, str] = {_BTC_KEY: "0.2600", "XETHZUSD": "0.4000"}
        self.fees_maker: dict[str, str] = {_BTC_KEY: "0.1600", "XETHZUSD": "0.2500"}

    def list_new_pair(self, taker: str = "0.3000", maker: str = "0.2000") -> None:
        self.asset_pairs[_NEW_KEY] = _pair_info(_NEW_ALTNAME, "NEW/USD", "XNEW")
        self.fees[_NEW_KEY] = taker
        self.fees_maker[_NEW_KEY] = maker

    def count(self, endpoint: str) -> int:
        return self.calls.count(endpoint)

    async def request(self, endpoint_name: str, **_: Any) -> Response:
        self.calls.append(endpoint_name)
        if endpoint_name == "asset_pairs":
            raw: dict[str, Any] = {"error": [], "result": self.asset_pairs}
        elif endpoint_name == "trade_volume":
            raw = {
                "error": [],
                "result": {
                    "currency": "ZUSD",
                    "volume": "612.1234",
                    "fees": {k: {"fee": v, "minfee": "0.1"} for k, v in self.fees.items()},
                    "fees_maker": {
                        k: {"fee": v, "minfee": "0.0"} for k, v in self.fees_maker.items()
                    },
                },
            }
        else:
            raise AssertionError(f"unexpected endpoint {endpoint_name}")
        return Response(raw=raw, status_code=200, headers=httpx.Headers(), _endpoint=endpoint_name)


@pytest.fixture
def rest() -> FakeKrakenRest:
    return FakeKrakenRest()


@pytest.fixture
def gateway(rest: FakeKrakenRest) -> KrakenGateway:
    gw = KrakenGateway(api_key="k", secret_key="c2VjcmV0")
    gw._rest = rest  # type: ignore[assignment]
    gw._started = True
    return gw


@pytest.fixture
def core(gateway: KrakenGateway) -> Any:
    cls = importlib.import_module(_CORE_MOD).KrakenConnectorCore
    return cls(gateway, event_bus=EventBus(name="assetpairs-384"))


async def test_get_trade_volume_384_maps_pair_listed_after_first_load(
    core: Any, gateway: KrakenGateway, rest: FakeKrakenRest
) -> None:
    await core.update_trading_rules()
    # First fee mapping through an internal key: the pair table is in use from here on.
    first = await gateway.get_trade_volume(["XBTUSD"])
    assert first == {"XBTUSD": (Decimal("0.0016"), Decimal("0.0026"))}

    rest.list_new_pair()
    await core.update_trading_rules()
    fees = await gateway.get_trade_volume(["XBTUSD", _NEW_ALTNAME])

    assert fees.get(_NEW_ALTNAME) == (Decimal("0.0020"), Decimal("0.0030"))
    assert fees["XBTUSD"] == (Decimal("0.0016"), Decimal("0.0026"))


async def test_update_fees_384_new_pair_gets_account_fees_after_rules_refresh(
    core: Any, rest: FakeKrakenRest
) -> None:
    await core.update_trading_rules()
    await core.update_fees()
    assert core.get_fee_rates("BTC-USD") == (Decimal("0.0016"), Decimal("0.0026"))

    rest.list_new_pair()
    await core.update_trading_rules()
    await core.update_fees()

    assert core.get_fee_rates(_NEW_PAIR) == (Decimal("0.0020"), Decimal("0.0030"))


async def test_resolve_wire_pair_384_knows_pair_listed_after_first_load(
    core: Any, gateway: KrakenGateway, rest: FakeKrakenRest
) -> None:
    await core.update_trading_rules()
    assert await resolve_wire_pair(gateway, "BTC-USD") == "XBTUSD"

    rest.list_new_pair()
    await core.update_trading_rules()
    try:
        wire: str | None = await resolve_wire_pair(gateway, _NEW_PAIR)
    except ValueError:
        wire = None

    assert wire == _NEW_ALTNAME


async def test_assetpairs_384_cold_refresh_cycle_makes_no_more_requests_than_before(
    core: Any, gateway: KrakenGateway, rest: FakeKrakenRest
) -> None:
    # Before the fix a cold cycle costs 2 AssetPairs requests (rules + a second cache).
    await core.update_trading_rules()
    await gateway.get_trade_volume(["XBTUSD"])  # internal key -> needs the pair table
    assert rest.count("asset_pairs") <= 2


async def test_assetpairs_384_warm_refresh_cycle_makes_at_most_one_request(
    core: Any, gateway: KrakenGateway, rest: FakeKrakenRest
) -> None:
    # Warm cycle costs 1 AssetPairs request today: rules and gateway must share one table.
    await core.update_trading_rules()
    await gateway.get_trade_volume(["XBTUSD"])  # prime: one full cycle
    rest.calls.clear()

    await core.update_trading_rules()
    fees = await gateway.get_trade_volume(["XBTUSD"])

    assert fees == {"XBTUSD": (Decimal("0.0016"), Decimal("0.0026"))}
    assert rest.count("asset_pairs") <= 1


async def test_assetpairs_384_refresh_cycle_with_new_pair_makes_bounded_requests(
    core: Any, gateway: KrakenGateway, rest: FakeKrakenRest
) -> None:
    await core.update_trading_rules()
    await gateway.get_trade_volume(["XBTUSD"])
    rest.list_new_pair()
    before = rest.count("asset_pairs")

    await core.update_trading_rules()
    fees = await gateway.get_trade_volume(["XBTUSD", _NEW_ALTNAME])

    # The new pair is mapped (behaviour) and one cycle costs no more than a cold start (2).
    assert _NEW_ALTNAME in fees
    assert rest.count("asset_pairs") - before <= 2


async def test_get_trade_volume_384_key_absent_after_refresh_is_skipped_and_warned(
    core: Any,
    gateway: KrakenGateway,
    rest: FakeKrakenRest,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await core.update_trading_rules()
    await gateway.get_trade_volume(["XBTUSD"])
    rest.list_new_pair()
    rest.fees["GHOSTZUSD"] = "0.9000"
    rest.fees_maker["GHOSTZUSD"] = "0.8000"
    await core.update_trading_rules()

    with caplog.at_level(logging.WARNING):
        fees = await gateway.get_trade_volume(["XBTUSD", _NEW_ALTNAME, "GHOSTUSD"])

    assert set(fees) <= {"XBTUSD", _NEW_ALTNAME}
    assert any(
        r.levelno == logging.WARNING and "GHOSTZUSD" in r.getMessage() for r in caplog.records
    )
