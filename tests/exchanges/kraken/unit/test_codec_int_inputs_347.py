"""Non-int inputs to the slot helpers are rejected (#347 review follow-up)."""

from __future__ import annotations

import pytest

from market_connector.exchanges.kraken.linked_order_codec import KrakenClOrdIdLinkCodec
from market_connector.exchanges.kraken.mixins.leg_lookup import LegLookupMixin


@pytest.mark.parametrize(("slot", "seq"), [(True, 1), (1, True), (1.0, 1), (1, 2.0), ("1", 1)])
def test_compose_rejects_non_int(slot: object, seq: object) -> None:
    with pytest.raises(ValueError, match="must be an int"):
        KrakenClOrdIdLinkCodec().compose_group_id(slot, seq)  # type: ignore[arg-type]


@pytest.mark.parametrize("group_id", [True, 5.0, "5"])
def test_split_rejects_non_int(group_id: object) -> None:
    with pytest.raises(ValueError, match="must be an int"):
        KrakenClOrdIdLinkCodec().split_group_id(group_id)  # type: ignore[arg-type]


@pytest.mark.parametrize("slot", [True, 1.0, "1"])
async def test_max_gid_for_slot_rejects_non_int(slot: object) -> None:
    with pytest.raises(ValueError, match="must be an int"):
        await LegLookupMixin().max_gid_for_slot(slot)  # type: ignore[arg-type]
