"""Red tests, round 7: depth alignment, fill revision dedup, probe unset filled (#157, PR #404).

* M1: an unset depth insert/update must keep later row positions aligned with IB's view and must
  never publish a placeholder level; an unset update removes the stale level.
* M4: ``get_fills`` returns one fill per execution base id, the highest revision winning.
* M6: ``ib_probe_312._status_exceeds_executions`` treats an unset ``orderStatus.filled`` as not
  provably flat, except a Cancelled/Inactive order with no executions at all.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from ._doubles import make_fill
from .test_v3_boundary_404_r6 import (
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


async def test_get_fills_distinct_bases_are_all_kept_in_stable_order() -> None:
    """Guard: only revisions of the SAME base collapse."""
    rows = [
        make_fill(f"{OTHER_BASE}.01"),
        make_fill(f"{BASE}.01"),
        make_fill(f"{BASE}.02"),
    ]

    assert sorted(await _fills(*rows)) == sorted([f"{OTHER_BASE}.01", f"{BASE}.02"])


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
