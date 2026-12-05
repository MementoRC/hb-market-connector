"""Publication guards for the shared Kraken pair tables (review feedback on #386)."""

from __future__ import annotations

from typing import Any

from market_connector.exchanges.kraken.pairs import begin_pair_fetch, store_pair_tables
from market_connector.exchanges.kraken.schemas.rest import AssetPairInfo


class _Owner:
    pass


def _pairs(*names: str) -> dict[str, AssetPairInfo]:
    out: dict[str, AssetPairInfo] = {}
    for name in names:
        data: dict[str, Any] = {
            "altname": f"{name}USD",
            "wsname": f"{name}/USD",
            "base": f"X{name}",
            "quote": "ZUSD",
            "pair_decimals": 2,
            "lot_decimals": 4,
            "ordermin": "0.01",
            "costmin": "0.5",
        }
        out[f"X{name}ZUSD"] = AssetPairInfo.model_validate(data)
    return out


def test_empty_result_keeps_last_good_tables() -> None:
    owner = _Owner()
    store_pair_tables(owner, _pairs("ABC"), begin_pair_fetch(owner))  # type: ignore[arg-type]
    good = dict(owner._wire_pair_map)  # type: ignore[attr-defined]
    assert good

    store_pair_tables(owner, {}, begin_pair_fetch(owner))  # type: ignore[arg-type]

    assert owner._wire_pair_map == good  # type: ignore[attr-defined]
    assert owner._wire_pair_internal  # type: ignore[attr-defined]


def test_older_response_cannot_overwrite_newer_publish() -> None:
    owner = _Owner()
    old_ticket = begin_pair_fetch(owner)  # type: ignore[arg-type]
    new_ticket = begin_pair_fetch(owner)  # type: ignore[arg-type]

    store_pair_tables(owner, _pairs("ABC", "NEW"), new_ticket)  # type: ignore[arg-type]
    store_pair_tables(owner, _pairs("ABC"), old_ticket)  # type: ignore[arg-type]

    assert "NEW-USD" in owner._wire_pair_map  # type: ignore[attr-defined]
