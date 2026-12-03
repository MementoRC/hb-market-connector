"""Tests for Kraken AccountsMixin — Stage 4a."""

from __future__ import annotations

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
        "trade_volume",
        _trade_volume_fixture({"XXBTZUSD": "0.4000"}, {"XXBTZUSD": "0.2500"}),
    )
    mixin = _TestableAccounts(rest)
    fees = await mixin.get_trade_volume(["XBTUSD"])
    assert fees == {"XBTUSD": (Decimal("0.0025"), Decimal("0.0040"))}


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
