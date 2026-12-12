"""Red tests, round 7: depth alignment, fill revision dedup, probe unset filled (#157, PR #404).

* M1: an unset depth insert/update must keep later row positions aligned with IB's view and must
  never publish a placeholder level; an unset update removes the stale level.
* M4: ``get_fills`` returns one fill per execution base id, the highest revision winning.
* M6: ``ib_probe_312._status_exceeds_executions`` treats an unset ``orderStatus.filled`` as not
  provably flat, except a Cancelled/Inactive order with no executions at all.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import MarketDataTimeoutError
from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

from ._doubles import MockIb, make_fill
from .test_v3_boundary_404_r6 import (
    _IB_PATH,
    ACCT,
    FILL_DAY,
    FINITE_UNSET_SIZE,
    UNSET_DOUBLE,
    _make,
)

pytest.importorskip("ib_async")

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "ib_probe_312.py"
BASE = "0001f4e8.6700a1b2.01"
OTHER_BASE = "0001f4e8.6700a1b9.01"


# --------------------------------------------------------------------------- M1


def _row(operation: int, position: int, price: float = 0.0, size: float = 0.0) -> SimpleNamespace:
    """Raw bid-side depth update shaped like ib_async MktDepthData."""
    return SimpleNamespace(side=1, operation=operation, position=position, price=price, size=size)


async def _publish(*batches: list[SimpleNamespace]) -> list[Any]:
    """Subscribe to depth, push each batch as one update, return the published books."""
    from ib_async import Contract  # noqa: PLC0415

    transport, ib = _make()
    await transport.connect()
    books: list[Any] = []
    handle = transport.subscribe(
        "depth",
        Contract(conId=265598, symbol="AAPL", secType="STK", exchange="SMART"),
        books.append,
    )
    ticker = ib._depth_ticker  # noqa: SLF001
    for batch in batches:
        ticker.domTicks = batch
        ticker.updateEvent(ticker)
    handle.close()
    return books


def _levels(book: Any) -> list[tuple[Decimal, Decimal]]:
    return list(book.bids)


@pytest.mark.parametrize(
    "unset_row",
    [
        pytest.param(_row(0, 1, 149.0, FINITE_UNSET_SIZE), id="unset-size"),
        pytest.param(_row(0, 1, UNSET_DOUBLE, 50.0), id="unset-price"),
    ],
)
async def test_unset_insert_keeps_later_inserts_position_aligned(
    unset_row: SimpleNamespace,
) -> None:
    books = await _publish([_row(0, 0, 150.0, 100.0), unset_row, _row(0, 2, 148.0, 30.0)])

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100)), (Decimal("148"), Decimal(30))]


async def test_update_after_unset_insert_addresses_the_right_level() -> None:
    books = await _publish(
        [_row(0, 0, 150.0, 100.0), _row(0, 1, 149.0, FINITE_UNSET_SIZE), _row(0, 2, 148.0, 30.0)],
        [_row(1, 2, 147.5, 31.0)],
    )

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100)), (Decimal("147.5"), Decimal(31))]


async def test_delete_after_unset_insert_removes_the_right_level() -> None:
    books = await _publish(
        [_row(0, 0, 150.0, 100.0), _row(0, 1, 149.0, FINITE_UNSET_SIZE), _row(0, 2, 148.0, 30.0)],
        [_row(2, 2)],
    )

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100))]


async def test_real_insert_shifts_the_unset_placeholder_down_with_the_rest() -> None:
    books = await _publish(
        [_row(0, 0, 150.0, 100.0), _row(0, 1, 149.0, FINITE_UNSET_SIZE), _row(0, 2, 148.0, 30.0)],
        [_row(0, 1, 149.5, 20.0)],
        [_row(1, 3, 147.0, 33.0)],
    )

    assert _levels(books[-1]) == [
        (Decimal("150"), Decimal(100)),
        (Decimal("149.5"), Decimal(20)),
        (Decimal("147"), Decimal(33)),
    ]


@pytest.mark.parametrize(
    "unset_row",
    [
        pytest.param(_row(1, 1, 149.0, FINITE_UNSET_SIZE), id="unset-size"),
        pytest.param(_row(1, 1, UNSET_DOUBLE, 50.0), id="unset-price"),
    ],
)
async def test_unset_update_removes_the_stale_level(unset_row: SimpleNamespace) -> None:
    books = await _publish(
        [_row(0, 0, 150.0, 100.0), _row(0, 1, 149.0, 50.0)],
        [unset_row],
    )

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100))]


# ib_async 3.1 ``DepthBook.apply`` (ib_async/depth.py): an UPDATE at ``position == len(rows)``
# is "TWS's next row" and is APPENDED (``rows.append(...)``); only an update beyond that is
# dropped. The connector's book mirrors IB's positions, so it must append too (a None
# placeholder for an unset value), or every later position is misaligned.
async def test_update_at_end_of_book_appends_a_valid_level() -> None:
    books = await _publish(
        [_row(0, 0, 150.0, 100.0)],
        [_row(1, 1, 149.0, 50.0)],
    )

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100)), (Decimal("149"), Decimal(50))]


async def test_update_at_end_of_empty_book_appends_a_valid_level() -> None:
    books = await _publish([_row(1, 0, 150.0, 100.0)])

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100))]


@pytest.mark.parametrize(
    "unset_row",
    [
        pytest.param(_row(1, 1, 149.0, FINITE_UNSET_SIZE), id="unset-size"),
        pytest.param(_row(1, 1, UNSET_DOUBLE, 50.0), id="unset-price"),
    ],
)
async def test_unset_update_at_end_keeps_a_placeholder_so_later_insert_stays_aligned(
    unset_row: SimpleNamespace,
) -> None:
    """ib_async holds [r0, unset-row1] then appends r2 by insert at 2; the connector must agree."""
    books = await _publish(
        [_row(0, 0, 150.0, 100.0)],
        [unset_row],
        [_row(0, 2, 148.0, 30.0)],
    )

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100)), (Decimal("148"), Decimal(30))]


async def test_update_beyond_end_of_book_is_still_dropped() -> None:
    """Guard: ib_async drops an update more than one row past the end."""
    books = await _publish(
        [_row(0, 0, 150.0, 100.0)],
        [_row(1, 2, 148.0, 30.0)],
    )

    assert _levels(books[-1]) == [(Decimal("150"), Decimal(100))]


def _filled_book_with_placeholder_at(index: int) -> list[SimpleNamespace]:
    """Ten rows, price 150-n and size 100+n, with the row at *index* an unset-size placeholder."""
    return [
        _row(0, n, 150.0 - n, FINITE_UNSET_SIZE if n == index else 100.0 + n) for n in range(10)
    ]


def _level(n: int) -> tuple[Decimal, Decimal]:
    return (Decimal(150 - n), Decimal(100 + n))


async def test_tail_truncation_drops_last_valid_row_and_keeps_inner_placeholder_aligned() -> None:
    """Insert at the top of a full 10-row book: the last row falls off, the placeholder shifts."""
    books = await _publish(
        _filled_book_with_placeholder_at(3),
        [_row(0, 0, 151.0, 99.0)],
        [_row(1, 4, 146.5, 7.0)],  # row 4 is the shifted placeholder: must become a real level
    )

    assert _levels(books[-1]) == [
        (Decimal("151"), Decimal(99)),
        _level(0),
        _level(1),
        _level(2),
        (Decimal("146.5"), Decimal(7)),
        _level(4),
        _level(5),
        _level(6),
        _level(7),
        _level(8),
    ]


async def test_placeholder_pushed_off_the_tail_does_not_leak_or_hide_a_level() -> None:
    books = await _publish(
        _filled_book_with_placeholder_at(9),
        [_row(0, 0, 151.0, 99.0)],
    )

    assert _levels(books[-1]) == [(Decimal("151"), Decimal(99)), *(_level(n) for n in range(9))]


async def test_placeholder_inside_a_full_book_does_not_consume_a_published_slot() -> None:
    books = await _publish(_filled_book_with_placeholder_at(3))

    assert _levels(books[-1]) == [_level(n) for n in range(10) if n != 3]


async def _snapshot(*batches: list[SimpleNamespace]) -> Any:
    from ib_async import Contract  # noqa: PLC0415

    ib = MockIb()
    ib.managed_accounts = [ACCT]
    with patch(_IB_PATH, return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT, market_data_timeout=0.2))
    await transport.connect()
    task = asyncio.ensure_future(
        transport.depth_snapshot(Contract(conId=265598, symbol="AAPL", secType="STK"))
    )
    await asyncio.sleep(0)
    ticker = ib._depth_ticker  # noqa: SLF001
    for batch in batches:
        ticker.domTicks = batch
        ticker.updateEvent(ticker)
    return await task


async def test_depth_snapshot_is_not_ready_when_every_row_is_a_placeholder() -> None:
    """Conservative: unset rows publish nothing, so there is no depth to return (timeout)."""
    with pytest.raises(MarketDataTimeoutError):
        await _snapshot(
            [_row(0, 0, 149.0, FINITE_UNSET_SIZE), _row(0, 1, UNSET_DOUBLE, 50.0)],
        )


async def test_depth_snapshot_ready_once_a_real_level_follows_placeholders() -> None:
    bids, asks = await _snapshot(
        [_row(0, 0, 149.0, FINITE_UNSET_SIZE)],
        [_row(0, 1, 148.0, 30.0)],
    )

    assert bids == [(Decimal("148"), Decimal(30))]
    assert asks == []


async def test_depth_snapshot_excludes_placeholders_from_content() -> None:
    bids, _asks = await _snapshot(
        _filled_book_with_placeholder_at(3),
        [_row(0, 0, 151.0, 99.0)],
    )

    assert len(bids) == 9
    assert (Decimal("147"), Decimal(103)) not in bids


async def test_valid_depth_rows_still_apply_in_order() -> None:
    """Guard: the fix must not change fully valid insert/update/delete behaviour."""
    books = await _publish(
        [_row(0, 0, 150.0, 100.0), _row(0, 1, 149.0, 50.0)],
        [_row(1, 0, 150.5, 90.0)],
        [_row(2, 1)],
    )

    assert _levels(books[-1]) == [(Decimal("150.5"), Decimal(90))]


# --------------------------------------------------------------------------- M4


async def _fills(*raw: Any) -> list[str]:
    transport, ib = _make()
    await transport.connect()
    ib.executions_result = list(raw)
    return [fill.exec_id for fill, _fee in await transport.get_fills(FILL_DAY)]


@pytest.mark.parametrize("reverse", [False, True], ids=["ascending", "descending"])
async def test_get_fills_keeps_only_the_highest_revision(reverse: bool) -> None:
    rows = [make_fill(f"{BASE}.01", price=100.0), make_fill(f"{BASE}.02", price=101.0)]
    if reverse:
        rows.reverse()

    assert await _fills(*rows) == [f"{BASE}.02"]


async def test_get_fills_keeps_the_highest_of_three_revisions() -> None:
    rows = [make_fill(f"{BASE}.0{n}", price=100.0 + n) for n in (2, 1, 3)]

    assert await _fills(*rows) == [f"{BASE}.03"]


async def test_get_fills_equal_revision_duplicates_collapse_to_one_complete_fill() -> None:
    incomplete = make_fill(f"{BASE}.01", price=UNSET_DOUBLE)
    complete = make_fill(f"{BASE}.01", price=100.0)

    assert await _fills(incomplete, complete) == [f"{BASE}.01"]
    assert await _fills(complete, make_fill(f"{BASE}.01", price=100.0)) == [f"{BASE}.01"]


_INCOMPLETE = [
    pytest.param({"price": UNSET_DOUBLE}, id="unset-price"),
    pytest.param({"shares": FINITE_UNSET_SIZE}, id="unset-size"),
]


@pytest.mark.parametrize("incomplete", _INCOMPLETE)
@pytest.mark.parametrize("reverse", [False, True], ids=["ascending", "descending"])
async def test_get_fills_omits_a_base_whose_highest_revision_is_incomplete(
    incomplete: dict[str, float], reverse: bool
) -> None:
    """Never publish a superseded revision: complete .01 + incomplete .02 -> base omitted."""
    rows = [make_fill(f"{BASE}.01", price=100.0), make_fill(f"{BASE}.02", **incomplete)]
    if reverse:
        rows.reverse()

    assert await _fills(*rows) == []


async def test_get_fills_incomplete_latest_revision_does_not_drop_other_bases() -> None:
    rows = [
        make_fill(f"{BASE}.01", price=100.0),
        make_fill(f"{BASE}.02", price=UNSET_DOUBLE),
        make_fill(f"{OTHER_BASE}.01", price=100.0),
    ]

    assert await _fills(*rows) == [f"{OTHER_BASE}.01"]


@pytest.mark.parametrize("reverse", [False, True], ids=["ascending", "descending"])
async def test_get_fills_complete_revisions_pick_the_highest(reverse: bool) -> None:
    rows = [make_fill(f"{BASE}.01", price=100.0), make_fill(f"{BASE}.02", price=101.0)]
    if reverse:
        rows.reverse()

    assert await _fills(*rows) == [f"{BASE}.02"]


async def test_get_fills_distinct_bases_are_all_kept_in_stable_order() -> None:
    """Guard: only revisions of the SAME base collapse; output follows execution time."""
    early = dt.datetime(2026, 1, 2, 9, 0, tzinfo=dt.UTC)
    late = dt.datetime(2026, 1, 2, 10, 0, tzinfo=dt.UTC)
    other = make_fill(f"{OTHER_BASE}.01")
    other.execution.time = late
    superseded = make_fill(f"{BASE}.01")
    superseded.execution.time = late
    winner = make_fill(f"{BASE}.02")
    winner.execution.time = early

    # Arrival order is other, superseded, winner; time order puts the winner first.
    assert await _fills(other, superseded, winner) == [f"{BASE}.02", f"{OTHER_BASE}.01"]


# --------------------------------------------------------------------------- M6


@pytest.fixture
def mod() -> Any:
    spec = importlib.util.spec_from_file_location("ib_probe_312", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def _exec(exec_id: str, shares: Decimal | None) -> Any:
    execution = SimpleNamespace(execId=exec_id, orderId=7, clientId=958, side="BOT", shares=shares)
    return SimpleNamespace(execution=execution)


def _probe_trade(
    status: str,
    *fills: Any,
    filled: Any = None,
    remaining: Any = None,
    total: Any = Decimal(10),
) -> Any:
    return SimpleNamespace(
        order=SimpleNamespace(orderId=7, clientId=958, totalQuantity=total),
        orderStatus=SimpleNamespace(status=status, filled=filled, remaining=remaining),
        fills=list(fills),
    )


@pytest.mark.parametrize("status", ["Cancelled", "Inactive"])
def test_unset_filled_dead_order_without_zero_fill_evidence_is_not_provably_flat(
    mod: Any, status: str
) -> None:
    """Cancelled with unset filled and no executions may have partly filled."""
    assert mod._status_exceeds_executions(_probe_trade(status)) is True  # noqa: SLF001


@pytest.mark.parametrize("status", ["Cancelled", "Inactive"])
def test_unset_filled_dead_order_with_remaining_equal_total_is_flat(mod: Any, status: str) -> None:
    """Guard: remaining == totalQuantity (both set) is independent zero-fill evidence."""
    trade = _probe_trade(status, remaining=Decimal(10), total=Decimal(10))

    assert mod._status_exceeds_executions(trade) is False  # noqa: SLF001


@pytest.mark.parametrize("status", ["Cancelled", "Inactive"])
def test_unset_filled_with_a_known_execution_is_not_provably_flat(mod: Any, status: str) -> None:
    trade = _probe_trade(status, _exec(f"{BASE}.01", Decimal(5)))

    assert mod._status_exceeds_executions(trade) is True  # noqa: SLF001


@pytest.mark.parametrize("status", ["Cancelled", "Inactive"])
def test_unset_filled_with_an_unknown_size_execution_is_not_provably_flat(
    mod: Any, status: str
) -> None:
    trade = _probe_trade(status, _exec(f"{BASE}.01", None))

    assert mod._status_exceeds_executions(trade) is True  # noqa: SLF001


@pytest.mark.parametrize("status", ["Submitted", "PreSubmitted", "PartiallyFilled", "Filled"])
def test_unset_filled_on_a_live_or_filled_order_is_not_provably_flat(mod: Any, status: str) -> None:
    assert mod._status_exceeds_executions(_probe_trade(status)) is True  # noqa: SLF001
