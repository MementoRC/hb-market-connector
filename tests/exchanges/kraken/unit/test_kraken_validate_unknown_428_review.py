"""Review follow-ups for #428 (PR #438): malformed fields win and survive the txid raise."""

from __future__ import annotations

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


async def _validate(*entries: object) -> orders_mod.KrakenBatchPartialFailureError:
    gateway, _ = _kraken(_reply(*entries))
    with pytest.raises(orders_mod.KrakenBatchPartialFailureError) as excinfo:
        await gateway.place_orders_batch(_PAIR, [_order_one(), _order_two()], validate=True)
    return excinfo.value


async def test_malformed_txid_with_error_text_is_unknown_not_rejected() -> None:
    exc = await _validate(_DESCR_A, {**_DESCR_B, "error": "EOrder:Bad", "txid": 7})

    assert exc.unknown == [1]
    assert exc.errors == {}


async def test_valid_error_text_still_rejected() -> None:
    exc = await _validate(_DESCR_A, {**_DESCR_B, "error": "EOrder:Bad"})

    assert exc.errors == {1: "EOrder:Bad"}
    assert exc.unknown == []


async def test_malformed_index_kept_when_sibling_has_observed_txid() -> None:
    exc = await _validate({**_DESCR_A, "txid": "OABC"}, {**_DESCR_B, "error": False})

    assert exc.observed_txids == ["OABC"]
    assert exc.unknown == [1]
    assert exc.errors == {}


async def test_message_does_not_claim_no_description_for_malformed() -> None:
    exc = await _validate(_DESCR_A, {**_DESCR_B, "txid": 7})

    assert "malformed" in str(exc)
    assert "no description 1" not in str(exc)
