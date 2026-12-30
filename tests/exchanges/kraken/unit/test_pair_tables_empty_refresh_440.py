"""#440: an empty AssetPairs refresh is a failed refresh; it must keep the previous rules."""

from __future__ import annotations

from typing import Any

import pytest

from market_connector.exchanges.kraken.errors import KrakenAPIError
from market_connector.exchanges.kraken.mixins.market_data import MarketDataMixin
from market_connector.exchanges.kraken.pairs import (
    _load_pair_tables,
    begin_pair_fetch,
    store_pair_tables,
)
from market_connector.exchanges.kraken.schemas.rest import AssetPairInfo
from market_connector.testing.mock_transport import MockRestClient


class _Gateway(MarketDataMixin):
    def __init__(self, rest: MockRestClient) -> None:
        self._rest = rest
        self._endpoints: dict[str, Any] = {}

    @property
    def ready(self) -> bool:
        return True


class _Owner:
    pass


def _info(altname: str, wsname: str) -> dict[str, Any]:
    return {
        "altname": altname,
        "wsname": wsname,
        "base": "XABC",
        "quote": "ZUSD",
        "pair_decimals": 2,
        "lot_decimals": 4,
        "ordermin": "0.01",
        "costmin": "0.5",
    }


def _valid_raw() -> dict[str, dict[str, Any]]:
    return {"XABCZUSD": _info("ABCUSD", "ABC/USD")}


def _valid() -> dict[str, AssetPairInfo]:
    return {k: AssetPairInfo.model_validate(v) for k, v in _valid_raw().items()}


def _native_only() -> dict[str, AssetPairInfo]:
    """An entry without a usable wsname: it yields native rules but no hb map entry."""
    return {"XNATZUSD": AssetPairInfo.model_validate(_info("NATUSD", "NOSLASH"))}


def _snapshot(owner: Any) -> tuple[Any, ...]:
    return (
        dict(owner._trading_rules),
        dict(owner._wire_pair_internal),
        dict(owner._wire_pair_map),
        owner._wire_pair_published,
    )


class _Reply:
    def __init__(self, result: dict[str, Any]) -> None:
        self.raw = {"error": [], "result": result}


class _Rest:
    def __init__(self, *results: dict[str, Any]) -> None:
        self._results = list(results)
        self.calls = 0

    async def request(self, name: str, *args: Any, **kwargs: Any) -> _Reply:
        assert name == "asset_pairs"
        result = self._results[min(self.calls, len(self._results) - 1)]
        self.calls += 1
        return _Reply(result)


def test_empty_refresh_keeps_native_only_cache() -> None:
    owner = _Owner()
    store_pair_tables(owner, _native_only(), begin_pair_fetch(owner))  # type: ignore[arg-type]
    assert owner._trading_rules  # type: ignore[attr-defined]
    assert owner._wire_pair_map == {}  # type: ignore[attr-defined]
    before = _snapshot(owner)

    store_pair_tables(owner, {}, begin_pair_fetch(owner))  # type: ignore[arg-type]

    assert _snapshot(owner) == before


def test_cold_start_empty_newer_does_not_block_older_valid() -> None:
    owner = _Owner()
    t_old = begin_pair_fetch(owner)  # type: ignore[arg-type]
    t_new = begin_pair_fetch(owner)  # type: ignore[arg-type]

    store_pair_tables(owner, {}, t_new)  # type: ignore[arg-type]
    store_pair_tables(owner, _valid(), t_old)  # type: ignore[arg-type]

    assert owner._wire_pair_map == {"ABC-USD": "ABCUSD"}  # type: ignore[attr-defined]
    assert "ABC-USD" in owner._trading_rules  # type: ignore[attr-defined]


def test_cold_start_empty_result_is_not_published() -> None:
    owner = _Owner()

    store_pair_tables(owner, {}, begin_pair_fetch(owner))  # type: ignore[arg-type]

    assert getattr(owner, "_wire_pair_map", None) is None
    assert not getattr(owner, "_trading_rules", None)


async def test_lazy_load_retries_after_empty_result() -> None:
    owner = _Owner()
    owner._rest = _Rest({}, _valid_raw())  # type: ignore[attr-defined]

    with pytest.raises(KrakenAPIError):
        await _load_pair_tables(owner)  # type: ignore[arg-type]

    await _load_pair_tables(owner)  # type: ignore[arg-type]

    assert owner._rest.calls == 2  # type: ignore[attr-defined]
    assert owner._wire_pair_map == {"ABC-USD": "ABCUSD"}  # type: ignore[attr-defined]
    assert "ABC-USD" in owner._trading_rules  # type: ignore[attr-defined]


async def test_cold_start_load_empty_reply_fails_and_publishes_nothing() -> None:
    owner = _Owner()
    owner._rest = _Rest({}, _valid_raw())  # type: ignore[attr-defined]

    with pytest.raises(KrakenAPIError):
        await _load_pair_tables(owner)  # type: ignore[arg-type]

    assert getattr(owner, "_wire_pair_map", None) is None

    await _load_pair_tables(owner)  # type: ignore[arg-type]

    assert owner._wire_pair_map == {"ABC-USD": "ABCUSD"}  # type: ignore[attr-defined]
    assert "ABC-USD" in owner._trading_rules  # type: ignore[attr-defined]


async def test_get_asset_pairs_empty_reply_is_a_failed_refresh() -> None:
    rest = MockRestClient()
    rest.register("asset_pairs", {"error": [], "result": {}})
    mixin = _Gateway(rest)

    with pytest.raises(KrakenAPIError):
        await mixin.get_asset_pairs()


def test_empty_refresh_keeps_non_empty_hb_map() -> None:
    owner = _Owner()
    store_pair_tables(owner, _valid(), begin_pair_fetch(owner))  # type: ignore[arg-type]
    before = _snapshot(owner)
    assert before[2]

    store_pair_tables(owner, {}, begin_pair_fetch(owner))  # type: ignore[arg-type]

    assert _snapshot(owner) == before
