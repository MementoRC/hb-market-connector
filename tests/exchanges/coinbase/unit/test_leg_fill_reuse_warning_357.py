"""RED acceptance tests for #357 (Coinbase): the #333 link-tag reuse WARNING.

Recording a second order (new exchange id) under an already-used ``client_order_id`` logs the
same WARNING Interactive Brokers logs (logger ``market_connector.leg_fill_hub``, level
WARNING, message containing "link tag reused across placements" and "#333"). Delivery is
unchanged: the subscriber still receives both fills.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING

from market_connector.exchanges.coinbase.mixins.leg_fills import track_leg_placement
from tests.exchanges.coinbase.unit import test_leg_fills_249 as base

if TYPE_CHECKING:
    import pytest

    from market_connector.exchanges.coinbase.coinbase_gateway import CoinbaseGateway

gateway = base.gateway
rest = base.rest

_D = Decimal
_A = base._A
_LOGGER = "market_connector.leg_fill_hub"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == _LOGGER]


async def test_second_order_under_same_tag_warns_and_still_delivers(
    gateway: CoinbaseGateway,  # noqa: F811
    rest: base._FakeRest,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    xid = await base._place(gateway, _A)
    base._script(rest, xid, base._row("0.6", "FILLED"))
    sink = base.Sink()
    unsub = gateway.subscribe_leg_fills(sink.on_fill)
    try:
        assert await base._wait_until(lambda: sink.cumulative == [_D("0.6")])
        await base._quiet()

        rest.scripts["X-new"] = [base._row("0.1")]
        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            track_leg_placement(gateway, _A, "X-new")  # same tag, new exchange id
            assert await base._wait_until(lambda: sink.cumulative[-1:] == [_D("0.1")])
            await base._quiet()

        assert sink.cumulative == [_D("0.6"), _D("0.1")]  # unchanged behaviour
        (rec,) = _warnings(caplog)
        message = rec.getMessage()
        assert "link tag reused across placements" in message
        assert "#333" in message
        assert _A in message
    finally:
        unsub()


async def test_same_order_progressing_does_not_warn(
    gateway: CoinbaseGateway,  # noqa: F811
    rest: base._FakeRest,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    xid = await base._place(gateway, _A)
    base._script(rest, xid, base._row("0.2"), base._row("0.5", "FILLED"))
    sink = base.Sink()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        unsub = gateway.subscribe_leg_fills(sink.on_fill)
        try:
            assert await base._wait_until(lambda: sink.cumulative == [_D("0.2"), _D("0.5")])
            await base._quiet()
        finally:
            unsub()

    assert _warnings(caplog) == []


async def test_distinct_tags_do_not_warn(
    gateway: CoinbaseGateway,  # noqa: F811
    rest: base._FakeRest,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    xa = await base._place(gateway, base._A)
    xb = await base._place(gateway, base._B)
    base._script(rest, xa, base._row("0.2", "FILLED"))
    base._script(rest, xb, base._row("0.1", "FILLED"))
    sink = base.Sink()

    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        unsub = gateway.subscribe_leg_fills(sink.on_fill)
        try:
            assert await base._wait_until(lambda: len(sink.fills) == 2)
            await base._quiet()
        finally:
            unsub()

    assert _warnings(caplog) == []
