"""Review follow-ups for #335 (PR #355): handle scoping, effective status, tag round-trip."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from market_connector.exchanges.interactive_brokers.order_handle import OrderHandle

from .test_leg_cid_is_tag_335 import OWN, SYMBOL, TAG, _build, _trade

pytest.importorskip("ib_async")


class TestOrderHandleForTagScoping:
    async def test_foreign_client_handle_is_not_owned(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, perm_id=987, client_id=OWN + 1)])

        handle = await gateway.order_handle_for_tag(TAG)

        assert isinstance(handle, OrderHandle)
        assert handle.owned is False

    async def test_own_client_handle_is_owned(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, perm_id=987)])

        handle = await gateway.order_handle_for_tag(TAG)

        assert handle is not None
        assert handle.owned is True

    async def test_configured_account_selects_matching_trade(self) -> None:
        other = _trade(11, ref=TAG, perm_id=987)
        other.order.account = "DU2"
        mine = _trade(12, ref=TAG, perm_id=988)
        gateway, _ = _build([other, mine])
        gateway._transport._account = "DU1"

        handle = await gateway.order_handle_for_tag(TAG)

        assert handle is not None
        assert handle._trade is mine


class TestOrderHandleForTagStatus:
    async def test_validation_error_over_terminal_log_is_none(self) -> None:
        trade = _trade(11, ref=TAG, status="ValidationError", perm_id=987)
        trade.log = [SimpleNamespace(status="Filled", errorCode=0)]
        gateway, _ = _build([trade])

        assert await gateway.order_handle_for_tag(TAG) is None

    async def test_synthetic_cancel_is_still_returned(self) -> None:
        trade = _trade(11, ref=TAG, status="Cancelled", perm_id=0)
        trade.log = [SimpleNamespace(status="Cancelled", errorCode=10349)]
        gateway, _ = _build([trade])

        handle = await gateway.order_handle_for_tag(TAG)

        assert handle is not None
        assert handle._trade is trade


class TestGetLegTagRoundTrip:
    async def test_snapshot_cid_round_trips_through_get_leg(self) -> None:
        gateway, _ = _build([_trade(11, ref=TAG, perm_id=987)])
        snap = await gateway.get_leg(SYMBOL, link_tag=TAG)
        assert snap is not None

        again = await gateway.get_leg(SYMBOL, client_order_id=snap.client_order_id)

        assert again is not None
        assert again.client_order_id == TAG

    async def test_tag_cid_finds_completed_order(self) -> None:
        done = _trade(0, ref=TAG, status="Filled", perm_id=987, client_id=0)
        gateway, _ = _build([], [done])

        snap = await gateway.get_leg(SYMBOL, client_order_id=TAG)

        assert snap is not None
        assert snap.client_order_id == TAG
