"""Tests for Kraken AccountsMixin — Stage 4a."""

from __future__ import annotations

import logging
from decimal import Decimal

import pytest

from market_connector.exceptions import (
    AuthenticationError,
    ExchangePermissionError,
    GatewayNotStartedError,
)
from market_connector.exchanges.kraken.mixins.accounts import AccountsMixin
from market_connector.testing.mock_transport import MockRestClient

# ---------------------------------------------------------------------------
# Concrete test double
# ---------------------------------------------------------------------------


class _TestableAccounts(AccountsMixin):
    def __init__(self, rest: MockRestClient) -> None:
        self._rest = rest
        self._endpoints: dict = {}  # satisfies HasEndpoints, not used by mixin
        self._started = True

    @property
    def ready(self) -> bool:
        return self._started


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_BALANCE_FIXTURE = {
    "error": [],
    "result": {
        "ZUSD": "171288.6158",
        "ZEUR": "504861.8946",
        "XXBT": "1011.1908877900",
        "XETH": "818.5500000000",
    },
}

_WS_TOKEN_FIXTURE = {
    "error": [],
    "result": {
        "token": "NMxvFC0z8OtYhKmYL/5dXoP7iXrW2izLsogu4FUzBPg",
        "expires": 900,
    },
}

_KRAKEN_ERROR_FIXTURE = {
    "error": ["EAPI:Invalid key"],
    "result": None,
}


# ---------------------------------------------------------------------------
# get_balance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_balance_finds_currency():
    rest = MockRestClient()
    rest.register("balance", _BALANCE_FIXTURE)
    mixin = _TestableAccounts(rest)
    assert await mixin.get_balance("XXBT") == Decimal("1011.1908877900")
    assert await mixin.get_balance("ZUSD") == Decimal("171288.6158")


@pytest.mark.asyncio
async def test_get_balance_missing_returns_zero():
    rest = MockRestClient()
    rest.register("balance", _BALANCE_FIXTURE)
    mixin = _TestableAccounts(rest)
    assert await mixin.get_balance("XDOGE") == Decimal("0")


@pytest.mark.asyncio
async def test_get_balance_not_ready_raises():
    rest = MockRestClient()
    mixin = _TestableAccounts(rest)
    mixin._started = False
    with pytest.raises(GatewayNotStartedError):
        await mixin.get_balance("XXBT")


# ---------------------------------------------------------------------------
# get_balances
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_balances_returns_all():
    rest = MockRestClient()
    rest.register("balance", _BALANCE_FIXTURE)
    mixin = _TestableAccounts(rest)
    balances = await mixin.get_balances()
    assert balances == {
        "ZUSD": Decimal("171288.6158"),
        "ZEUR": Decimal("504861.8946"),
        "XXBT": Decimal("1011.1908877900"),
        "XETH": Decimal("818.5500000000"),
    }


@pytest.mark.asyncio
async def test_get_balances_not_ready_raises():
    rest = MockRestClient()
    mixin = _TestableAccounts(rest)
    mixin._started = False
    with pytest.raises(GatewayNotStartedError):
        await mixin.get_balances()


# ---------------------------------------------------------------------------
# get_trade_volume (#375): TradeVolume fee schedule, percent strings -> fractions
# ---------------------------------------------------------------------------


class _RecordingRest(MockRestClient):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[str, dict]] = []

    async def request(self, endpoint_name, params=None, data=None, headers=None):  # type: ignore[no-untyped-def]
        self.requests.append((endpoint_name, dict(data or params or {})))
        return await super().request(endpoint_name, params=params, data=data, headers=headers)


def _trade_volume_fixture(fees: dict, fees_maker: dict) -> dict:
    return {
        "error": [],
        "result": {
            "currency": "ZUSD",
            "volume": "612.1234",
            "fees": {k: {"fee": v, "minfee": "0.1000"} for k, v in fees.items()},
            "fees_maker": {k: {"fee": v, "minfee": "0.0000"} for k, v in fees_maker.items()},
        },
    }


async def test_get_trade_volume_375_posts_comma_joined_pairs_and_parses_fractions():
    rest = _RecordingRest()
    rest.register(
        "trade_volume",
        _trade_volume_fixture(
            {"XBTUSD": "0.2600", "ETHUSD": "0.4000"},
            {"XBTUSD": "0.1600", "ETHUSD": "0.2500"},
        ),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XBTUSD", "ETHUSD"])
    assert rest.requests == [("trade_volume", {"pair": "XBTUSD,ETHUSD"})]
    # value is (maker, taker) as Decimal fractions (percent / 100), keyed by requested pair
    assert fees == {
        "XBTUSD": (Decimal("0.0016"), Decimal("0.0026")),
        "ETHUSD": (Decimal("0.0025"), Decimal("0.0040")),
    }
    for maker, taker in fees.values():
        assert isinstance(maker, Decimal)
        assert isinstance(taker, Decimal)


async def test_get_trade_volume_375_maps_internal_keys_back_to_requested_pair():
    rest = _RecordingRest()
    rest.register(
        "asset_pairs",
        {"error": [], "result": {"XXBTZUSD": {"altname": "XBTUSD", "wsname": "XBT/USD"}}},
    )
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"XXBTZUSD": "0.4000"}, {"XXBTZUSD": "0.2500"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XBTUSD"])
    assert fees == {"XBTUSD": (Decimal("0.0025"), Decimal("0.0040"))}


# --- #377: map TradeVolume keys via the AssetPairs table (key <-> altname <-> wsname) ---
# The AssetPairs table is served by the same transport ("asset_pairs" endpoint); the
# X/Z-prefix heuristic must not be needed to map response keys to requested pairs.

_ASSET_PAIRS_377 = {
    "error": [],
    "result": {
        "XXBTZUSD": {"altname": "XBTUSD", "wsname": "XBT/USD"},
        "ZEURZUSD": {"altname": "EURUSD", "wsname": "EUR/USD"},
        "USDTZUSD": {"altname": "USDTUSD", "wsname": "USDT/USD"},
        "SOLUSD": {"altname": "SOLUSD", "wsname": "SOL/USD"},
        "XTZUSD": {"altname": "XTZUSD", "wsname": "XTZ/USD"},
    },
}


async def test_get_trade_volume_377_maps_non_xz_internal_key_via_asset_pairs():
    # USDTZUSD is 8 chars but does not start with X/Z: the heuristic cannot map it.
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"USDTZUSD": "0.2000"}, {"USDTZUSD": "0.1000"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["USDTUSD"])
    assert fees == {"USDTUSD": (Decimal("0.0010"), Decimal("0.0020"))}


async def test_get_trade_volume_377_maps_z_prefixed_internal_key_via_asset_pairs():
    # ZEURZUSD -> altname EURUSD: Z-prefixed base, outside the heuristic's X-only check.
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"ZEURZUSD": "0.3000"}, {"ZEURZUSD": "0.2000"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["EURUSD"])
    assert fees == {"EURUSD": (Decimal("0.0020"), Decimal("0.0030"))}


async def test_get_trade_volume_377_legacy_prefixed_key_still_maps_to_altname():
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"XXBTZUSD": "0.4000"}, {"XXBTZUSD": "0.2500"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XBTUSD"])
    assert fees == {"XBTUSD": (Decimal("0.0025"), Decimal("0.0040"))}


async def test_get_trade_volume_377_unprefixed_modern_key_maps_to_altname():
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"SOLUSD": "0.2600"}, {"SOLUSD": "0.1600"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["SOLUSD"])
    assert fees == {"SOLUSD": (Decimal("0.0016"), Decimal("0.0026"))}


async def test_get_trade_volume_377_does_not_collapse_xz_lookalike_keys():
    # XTZUSD is a real altname that merely looks X-prefixed; it must resolve to itself
    # via the table, not be mangled by prefix stripping.
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"XTZUSD": "0.2600"}, {"XTZUSD": "0.1600"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XTZUSD"])
    assert fees == {"XTZUSD": (Decimal("0.0016"), Decimal("0.0026"))}


async def test_get_trade_volume_377_unknown_key_is_skipped_and_warned(caplog):
    # User decision: a fee key absent from AssetPairs is skipped + WARNING naming the key;
    # other pairs in the same response still map normally.
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture(
            {"XXBTZUSD": "0.4000", "FOOZUSD": "0.9000"},
            {"XXBTZUSD": "0.2500", "FOOZUSD": "0.8000"},
        ),
    )
    mixin = _TestableAccounts(rest)
    with caplog.at_level(logging.WARNING):
        fees = await mixin.get_trade_volume(["XBTUSD", "FOOUSD"])
    assert fees == {"XBTUSD": (Decimal("0.0025"), Decimal("0.0040"))}
    assert any(r.levelno == logging.WARNING and "FOOZUSD" in r.getMessage() for r in caplog.records)


async def test_get_trade_volume_383_internal_key_requested_altname_returned():
    rest = _RecordingRest()
    rest.register("asset_pairs", _ASSET_PAIRS_377)
    rest.register(
        "trade_volume",
        _trade_volume_fixture({"XBTUSD": "0.4000"}, {"XBTUSD": "0.2500"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XXBTZUSD"])
    assert fees == {"XXBTZUSD": (Decimal("0.0025"), Decimal("0.0040"))}


async def test_get_trade_volume_383_asset_pairs_failure_keeps_direct_fees():
    rest = _RecordingRest()  # no "asset_pairs" registered: the lookup fails
    rest.register(
        "trade_volume",
        _trade_volume_fixture(
            {"XBTUSD": "0.2600", "XXBTZUSD": "0.4000"},
            {"XBTUSD": "0.1600", "XXBTZUSD": "0.2500"},
        ),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XBTUSD", "ETHUSD"])
    assert fees == {"XBTUSD": (Decimal("0.0016"), Decimal("0.0026"))}


async def test_get_trade_volume_375_not_ready_raises():
    rest = _RecordingRest()
    mixin = _TestableAccounts(rest)
    mixin._started = False
    with pytest.raises(GatewayNotStartedError):
        await mixin.get_trade_volume(["XBTUSD"])


async def test_get_trade_volume_375_permission_error_raises():
    rest = _RecordingRest()
    rest.register("trade_volume", {"error": ["EGeneral:Permission denied"], "result": None})
    mixin = _TestableAccounts(rest)
    with pytest.raises(ExchangePermissionError):
        await mixin.get_trade_volume(["XBTUSD"])


# ---------------------------------------------------------------------------
# get_websockets_token
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_websockets_token_returns_token_and_expiry():
    rest = MockRestClient()
    rest.register("get_websockets_token", _WS_TOKEN_FIXTURE)
    mixin = _TestableAccounts(rest)
    token, expires = await mixin.get_websockets_token()
    assert token == "NMxvFC0z8OtYhKmYL/5dXoP7iXrW2izLsogu4FUzBPg"
    assert expires == 900


@pytest.mark.asyncio
async def test_get_websockets_token_not_ready_raises():
    rest = MockRestClient()
    mixin = _TestableAccounts(rest)
    mixin._started = False
    with pytest.raises(GatewayNotStartedError):
        await mixin.get_websockets_token()


# ---------------------------------------------------------------------------
# Kraken error propagation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kraken_error_raises():
    rest = MockRestClient()
    rest.register("balance", _KRAKEN_ERROR_FIXTURE)
    mixin = _TestableAccounts(rest)
    # "EAPI:Invalid key" maps to AuthenticationError via raise_on_kraken_error
    with pytest.raises(AuthenticationError):
        await mixin.get_balance("XXBT")
