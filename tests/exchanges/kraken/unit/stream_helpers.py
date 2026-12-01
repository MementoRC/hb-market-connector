"""Shared helpers for the Kraken stream conformance tests (#368, PR 2).

Contract the implementer must honour (pinned by these tests):

* Clock injection point: the host object exposes a callable attribute ``_now_ns`` with the
  signature ``() -> int``.  ``SubscriptionsMixin`` must define a class-level default of
  ``staticmethod(time.time_ns)`` (so hosts that never set it, like the pre-existing
  ``_TestableSubs``, keep working).  Tests override it per instance: ``host._now_ns = fn``.
* Both the order-book and the trade handlers call ``self._now_ns()`` for ``recv_ts_ns``.
"""

from __future__ import annotations

import asyncio
import zlib
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

from market_connector.exchanges.kraken.mixins.subscriptions import SubscriptionsMixin

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

PAIR = "XBT/USD"
FIXED_NS = 1_700_000_000_123_456_789

Level = list[str]


class MockWs:
    """WS stub: records routes and sent frames; ``deliver`` feeds a raw frame to a route."""

    def __init__(self) -> None:
        self._handlers: dict[tuple[str, str | None], Any] = {}
        self.send = AsyncMock()

    def subscribe(self, channel: str, pair: str | None, handler: Any) -> None:
        self._handlers[(channel, pair)] = handler

    def unsubscribe(self, channel: str, pair: str | None) -> None:
        self._handlers.pop((channel, pair), None)

    def deliver(self, channel: str, pair: str | None, raw: Any) -> None:
        handler = self._handlers.get((channel, pair))
        if handler is not None:
            handler(raw)

    def sent_frames(self) -> list[dict[str, Any]]:
        return [c.args[0] for c in self.send.call_args_list]

    def subscribe_frames(self, name: str, pair: str = PAIR) -> list[dict[str, Any]]:
        return [
            f
            for f in self.sent_frames()
            if f.get("event") == "subscribe"
            and f.get("subscription", {}).get("name") == name
            and f.get("pair") == [pair]
        ]


class Host(SubscriptionsMixin):
    """Minimal ready host; ``now_ns`` overrides the injectable ns clock (``_now_ns``)."""

    def __init__(self, ws: MockWs, now_ns: Callable[[], int] | None = None) -> None:
        self._ws = ws
        if now_ns is not None:
            self._now_ns = now_ns

    @property
    def ready(self) -> bool:
        return True


async def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    """Poll until ``predicate`` holds (resubscribe may be scheduled as a task)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached within timeout")
        await asyncio.sleep(0.005)


async def settle(cycles: int = 20) -> None:
    """Let any scheduled tasks run, to assert that something did NOT happen."""
    for _ in range(cycles):
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# Independent reference implementation of Kraken's book + checksum algorithm
# ---------------------------------------------------------------------------


def _clean(text: str) -> str:
    return text.replace(".", "").lstrip("0")


def kraken_checksum(asks: Iterable[Level], bids: Iterable[Level]) -> int:
    """CRC32 over the top 10 asks (ascending) then top 10 bids (descending)."""
    top_asks = sorted(asks, key=lambda lv: Decimal(lv[0]))[:10]
    top_bids = sorted(bids, key=lambda lv: Decimal(lv[0]), reverse=True)[:10]
    payload = "".join(_clean(lv[0]) + _clean(lv[1]) for lv in [*top_asks, *top_bids])
    return zlib.crc32(payload.encode())


class BookFeed:
    """Builds consistent Kraken v1 book frames (with valid ``c``) for one pair."""

    def __init__(self, pair: str = PAIR, depth: int = 25) -> None:
        self.pair = pair
        self.depth = depth
        self.channel = f"book-{depth}"
        self._asks: dict[Decimal, Level] = {}
        self._bids: dict[Decimal, Level] = {}

    def snapshot(self, asks: list[Level], bids: list[Level]) -> list[Any]:
        """A snapshot frame; also resets the reference book (new subscription epoch)."""
        self._asks = {Decimal(lv[0]): lv[:2] for lv in asks}
        self._bids = {Decimal(lv[0]): lv[:2] for lv in bids}
        return [0, {"as": asks, "bs": bids}, self.channel, self.pair]

    def _apply(self, book: dict[Decimal, Level], levels: list[Level], *, keep_low: bool) -> None:
        for lv in levels:
            if Decimal(lv[1]) == 0:
                book.pop(Decimal(lv[0]), None)
            else:
                book[Decimal(lv[0])] = lv[:2]
        keep = sorted(book, reverse=not keep_low)[: self.depth]
        for price in [p for p in book if p not in keep]:
            del book[price]

    def update(
        self,
        asks: list[Level] | None = None,
        bids: list[Level] | None = None,
        *,
        bad_crc: bool = False,
    ) -> list[Any]:
        """An update frame in the real wire shape (4 elems one side, 5 elems both sides)."""
        self._apply(self._asks, asks or [], keep_low=True)
        self._apply(self._bids, bids or [], keep_low=False)
        crc = kraken_checksum(self._asks.values(), self._bids.values())
        crc_str = str((crc + 1) % 2**32 if bad_crc else crc)
        if asks and bids:
            return [0, {"a": asks}, {"b": bids, "c": crc_str}, self.channel, self.pair]
        side = {"a": asks} if asks else {"b": bids}
        return [0, {**side, "c": crc_str}, self.channel, self.pair]


# ---------------------------------------------------------------------------
# Canonical data
# ---------------------------------------------------------------------------

SNAP_ASKS: list[Level] = [
    ["5541.30000", "2.50700000", "1534614248.123678"],
    ["5541.80000", "0.33000000", "1534614098.345543"],
    ["5542.70000", "0.64700000", "1534614244.654432"],
]
SNAP_BIDS: list[Level] = [
    ["5541.20000", "1.52900000", "1534614248.765567"],
    ["5539.90000", "0.30000000", "1534613831.243486"],
    ["5539.50000", "5.00000000", "1534613831.243486"],
]

TRADE_FRAME: list[Any] = [
    0,
    [
        ["5541.20000", "0.15850568", "1534614057.321597", "s", "l", ""],
        ["6060.00000", "0.02455000", "1534614057.324998", "b", "m", ""],
    ],
    "trade",
    PAIR,
]
