"""Extra #428 cases: a present-but-empty ``txid`` on a described dry-run entry is UNKNOWN."""

from __future__ import annotations

from typing import Any

import pytest

from market_connector.exchanges.kraken.mixins import orders as orders_mod
from tests.exchanges.kraken.unit.test_kraken_validate_unknown_428 import (
    _DESCR_A,
    _DESCR_B,
    _PAIR,
    _kraken,
    _order_one,
    _order_two,
    _reply,
)


@pytest.mark.parametrize("txid", ["", None], ids=repr)
async def test_validate_described_entry_with_empty_txid_is_unknown(txid: Any) -> None:
    gateway, _ = _kraken(_reply(_DESCR_A, {**_DESCR_B, "txid": txid}))

    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)

    assert excinfo.value.booked is False
    assert 1 in excinfo.value.unknown
    assert excinfo.value.placed == {}
