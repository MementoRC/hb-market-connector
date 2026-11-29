"""Shared late-subscriber replay of ``LegFill`` (#323).

``LegFillLedger`` remembers the latest ``LegFill`` per leg in a bounded table. A venue hub
records into it as fills are accepted and, when a new subscriber joins, calls
``schedule_replay`` to deliver the latest known cumulative per leg to that subscriber only,
after ``subscribe_leg_fills`` has returned.
"""

from __future__ import annotations

import asyncio
import inspect
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from market_connector.hb_compat.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from decimal import Decimal

    from market_connector.protocols import LegFill

logger = get_logger(__name__)

DEFAULT_MAX_LEG_FILLS = 4096


def is_async_callable(callback: object) -> bool:
    """True for a coroutine function or a callable object whose ``__call__`` is ``async def``."""
    return inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(
        getattr(callback, "__call__", None)  # noqa: B004 - callable object, async __call__
    )


class LegFillLedger:
    """Latest ``LegFill`` per ``client_order_id``; the oldest leg is evicted when full.

    Link tags must be unique per placement (#344): this ledger keys on ``client_order_id``
    only, and ``LegFill`` has no placement identity. See ``LegFill`` for the reuse window.
    ``placement_id`` passed to ``record`` is an opaque
    per-placement identifier (Interactive Brokers uses permId, and passes none while permId is
    still 0). Reuse is detected only while the tag is retained (``max_entries``); an evicted
    tag is forgotten, which keeps memory bounded.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_LEG_FILLS) -> None:
        self._max_entries = max_entries
        self._latest: OrderedDict[str, LegFill] = OrderedDict()
        # Evicted together with its ``_latest`` entry, so it never outgrows ``max_entries``.
        self._placements: dict[str, str] = {}

    def record(self, fill: LegFill, *, placement_id: str | None = None) -> bool:
        """Keep ``fill``; True only if its cumulative rises. WARN once if placement_id changes."""
        cid = fill.client_order_id
        self._warn_if_reused(cid, placement_id)
        previous = self._latest.get(cid)
        if previous is not None and fill.cumulative_filled <= previous.cumulative_filled:
            if placement_id is not None:
                self._placements[cid] = placement_id
            logger.debug(
                "Dropped leg fill for %s at cumulative %s (previous %s)",
                cid,
                fill.cumulative_filled,
                previous.cumulative_filled,
            )
            return False
        self.put(fill)
        if placement_id is not None and cid in self._latest:  # not if put() evicted it at once
            self._placements[cid] = placement_id
        return True

    def _warn_if_reused(self, cid: str, placement_id: str | None) -> None:
        if placement_id is None:
            return
        known = self._placements.get(cid)
        if known is not None and known != placement_id:
            logger.warning(
                "Leg fill for %r: link tag reused across placements "
                "(placement %r then %r); unique tag per placement required, see #333",
                cid,
                known,
                placement_id,
            )

    def put_placed(self, fill: LegFill, placement_id: str | None) -> None:
        """``put`` that also WARNs on reuse; delivery is unchanged (the caller deduped)."""
        self._warn_if_reused(fill.client_order_id, placement_id)
        self.put(fill)
        if placement_id is not None and fill.client_order_id in self._latest:
            self._placements[fill.client_order_id] = placement_id

    def put(self, fill: LegFill) -> None:
        """Keep ``fill`` as the latest of its leg unconditionally (caller already deduped)."""
        self._latest[fill.client_order_id] = fill
        self._latest.move_to_end(fill.client_order_id)
        while len(self._latest) > self._max_entries:
            evicted, _ = self._latest.popitem(last=False)
            self._placements.pop(evicted, None)

    def latest(self) -> Iterator[LegFill]:
        return iter(list(self._latest.values()))


class ReplaySubscriber:
    """Base of a venue ``_Subscriber``: tracks what its replay promised.

    ``floor`` holds, per leg, the cumulative it was replayed (raised by later live
    deliveries); ``admit`` drops a live fill that is not above it.

    The floor is keyed by ``client_order_id``: while a replay is pending, a reused tag's
    lower cumulative is dropped as a regression (#344; unique tags required).
    """

    def __init__(self) -> None:
        self.floor: dict[str, Decimal] = {}
        self.closed = False

    def admit(self, fill: LegFill) -> bool:
        floor = self.floor.get(fill.client_order_id)
        if floor is None:
            return True
        if fill.cumulative_filled <= floor:
            return False
        self.floor[fill.client_order_id] = fill.cumulative_filled
        return True


def schedule_replay(
    ledger: LegFillLedger, sub: ReplaySubscriber, deliver: Callable[[Any, LegFill], None]
) -> None:
    """Replay ``ledger.latest()`` to ``sub`` alone, on the next loop iteration.

    The snapshot is taken now and becomes the subscriber's floor until the replay runs, so
    a live fill at or below it is dropped; a leg that advanced live before the replay runs
    is skipped. Once the replay has run the floor is cleared. Without a running loop the
    replay is skipped and no floor is set.
    """
    snapshot = list(ledger.latest())
    if not snapshot:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("no running event loop; late-subscriber replay skipped")
        return
    for fill in snapshot:
        sub.floor[fill.client_order_id] = fill.cumulative_filled

    def run() -> None:
        for fill in snapshot:
            cid = fill.client_order_id
            current = sub.floor.pop(cid, None)
            if sub.closed or current != fill.cumulative_filled:
                continue
            try:
                deliver(sub, fill)
            except Exception:
                logger.exception("leg fill replay failed for %r", cid)

    loop.call_soon(run)
