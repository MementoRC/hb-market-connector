"""#440 (Codex #448): an empty AssetPairs reply must not wipe the connector's rules."""

from __future__ import annotations

import importlib
from typing import Any

import httpx
import pytest

from market_connector.exchanges.kraken.errors import KrakenAPIError
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.hb_compat.event_bus import EventBus
from market_connector.transport.response import Response

_CORE_MOD = "market_connector.exchanges.kraken.hb_compat.kraken_connector_core"


def _pair_info(altname: str, wsname: str, base: str) -> dict[str, Any]:
    return {
        "altname": altname,
        "wsname": wsname,
        "base": base,
        "quote": "ZUSD",
        "pair_decimals": 2,
        "lot_decimals": 4,
        "ordermin": "0.01",
        "costmin": "0.5",
    }


class _FakeRest:
    def __init__(self) -> None:
        self.asset_pairs: dict[str, Any] = {
            "XXBTZUSD": _pair_info("XBTUSD", "XBT/USD", "XXBT"),
            "XETHZUSD": _pair_info("ETHUSD", "ETH/USD", "XETH"),
        }

    async def request(self, endpoint_name: str, **_: Any) -> Response:
        assert endpoint_name == "asset_pairs"
        raw = {"error": [], "result": self.asset_pairs}
        return Response(raw=raw, status_code=200, headers=httpx.Headers(), _endpoint=endpoint_name)


@pytest.fixture
def rest() -> _FakeRest:
    return _FakeRest()


@pytest.fixture
def core(rest: _FakeRest) -> Any:
    gw = KrakenGateway(api_key="k", secret_key="c2VjcmV0")
    gw._rest = rest  # type: ignore[assignment]
    gw._started = True
    cls = importlib.import_module(_CORE_MOD).KrakenConnectorCore
    return cls(gw, event_bus=EventBus(name="empty-asset-pairs-440"))


async def test_empty_refresh_keeps_rules_wire_map_and_loaded_flag(
    core: Any, rest: _FakeRest
) -> None:
    await core.update_trading_rules()
    rules_before = dict(core.trading_rules)
    wire_before = dict(core._wire_pairs)
    assert rules_before
    assert wire_before
    assert core._rules_loaded is True

    rest.asset_pairs = {}
    with pytest.raises(KrakenAPIError):
        await core.update_trading_rules()

    assert core.trading_rules == rules_before
    assert core._wire_pairs == wire_before
    assert core._rules_loaded is True


async def test_cold_start_empty_refresh_does_not_mark_rules_loaded(
    core: Any, rest: _FakeRest
) -> None:
    rest.asset_pairs = {}

    with pytest.raises(KrakenAPIError):
        await core.update_trading_rules()

    assert core._rules_loaded is False
    assert not core.trading_rules
    assert not core._wire_pairs
