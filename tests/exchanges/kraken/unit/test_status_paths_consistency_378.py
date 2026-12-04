"""#378: the leg-lookup and the order tracker agree on every Kraken order status.

A plain consistency check (not an acceptance oracle): both code paths are the connector's own,
so no expected value here is independent of it. The independent expectations for ``pending``
and ``expired`` (OD-001, OD-003) live in the oracle row S2c.
"""

from __future__ import annotations

import pytest

from market_connector.exchanges.kraken.hb_compat.kraken_connector_core import (
    KRAKEN_ORDER_STATE_MAP,
)
from market_connector.exchanges.kraken.mixins.leg_lookup import _snapshot
from market_connector.exchanges.kraken.schemas.enums import KrakenOrderState
from market_connector.exchanges.kraken.schemas.rest import OrderInfo


@pytest.mark.parametrize("status", list(KrakenOrderState))
def test_lookup_state_matches_tracker_state(status: KrakenOrderState) -> None:
    info = OrderInfo.model_validate(
        {"status": status.value, "descr": {"pair": "XBTUSD"}, "vol": "1", "vol_exec": "0"}
    )
    open_listed = status in {KrakenOrderState.PENDING, KrakenOrderState.OPEN}
    snapshot = _snapshot("TX", info, "tag", open_order=open_listed)
    assert snapshot.state == KRAKEN_ORDER_STATE_MAP[status]
