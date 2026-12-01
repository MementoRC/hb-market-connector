"""Review follow-up for #368 PR 4 (#372): Kraken replays each subscription exactly once."""
# ruff: noqa: F811  (the imported ``rig`` fixture is re-requested by name as a test argument)

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.exchanges.kraken.unit.stream_helpers import PAIR
from tests.exchanges.kraken.unit.test_private_ws_274 import until
from tests.exchanges.kraken.unit.test_reconnect_368_pr4 import WAIT, DropWs, rig  # noqa: F401

if TYPE_CHECKING:
    from tests.exchanges.kraken.unit.test_private_ws_274 import Rig


async def test_each_subscription_is_replayed_exactly_once_per_reconnect(
    rig: tuple[Rig, list[DropWs]],
) -> None:
    import asyncio

    the_rig, pubs = rig
    async with (
        await the_rig.gw.subscribe_orderbook(PAIR, lambda _: None, depth=25),
        await the_rig.gw.subscribe_trades(PAIR, lambda _: None),
    ):
        for generation in (2, 3):
            pubs[generation - 2].drop()

            def replayed(g: int = generation) -> bool:
                return len(pubs) >= g and bool(
                    pubs[g - 1].subscribed("book") and pubs[g - 1].subscribed("trade")
                )

            await until(replayed, WAIT)
            await asyncio.sleep(0.2)  # let any (wrong) duplicate replay frames arrive
            new = pubs[generation - 1]
            assert len(new.subscribed("book")) == 1
            assert len(new.subscribed("trade")) == 1
            assert new.subscribed("book")[0]["pair"] == [PAIR]
            assert new.subscribed("trade")[0]["pair"] == [PAIR]
