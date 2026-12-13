"""Red tests for the ib_probe_312.py carry-overs of #406 (#157, PR #404).

* P1: the reconnect summary's max cumQty ignores unset sentinels and NaN (never aborts).
* P2: look-back ages use the broker execution time, falling back to the receipt time.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ib_probe_312.py"
UNSET_DECIMAL = Decimal(2**127 - 1)
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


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


# --------------------------------------------------------------------------- P1


def _exec_fill(cum_qty: Any) -> Any:
    execution = SimpleNamespace(
        execId="e1.01", orderId=7, permId=1101, clientId=958, orderRef="ref", cumQty=cum_qty
    )
    return SimpleNamespace(execution=execution)


def _max_cum_line(mod: Any, capsys: pytest.CaptureFixture[str], *cum_qtys: Any) -> str:
    live = {
        "perm_id": 1101,
        "order_id": 7,
        "execs": [],
        "lag_seen": False,
        "lag_unknown": False,
        "compared": False,
    }
    never = lambda _x: False  # noqa: E731
    matchers = mod.Matchers(never, never, never, lambda _f: True)
    capsys.readouterr()
    mod.print_summary("ref", live, matchers, [], [], [_exec_fill(q) for q in cum_qtys])
    return next(ln for ln in capsys.readouterr().out.splitlines() if "max cumQty" in ln)


@pytest.mark.parametrize(
    "unset",
    [
        pytest.param(UNSET_DECIMAL, id="unset-decimal"),
        pytest.param(sys.float_info.max, id="unset-double"),
        pytest.param(1.7e38, id="finite-unset-size"),
    ],
)
def test_summary_max_cum_qty_ignores_an_unset_sentinel(
    mod: Any, capsys: pytest.CaptureFixture[str], unset: Any
) -> None:
    line = _max_cum_line(mod, capsys, Decimal(5), unset)

    assert "max cumQty after reconnect=5," in line


@pytest.mark.parametrize("bad", [Decimal("NaN"), float("nan")], ids=["decimal-nan", "float-nan"])
def test_summary_max_cum_qty_survives_a_nan(
    mod: Any, capsys: pytest.CaptureFixture[str], bad: Any
) -> None:
    line = _max_cum_line(mod, capsys, bad, Decimal(5))

    assert "max cumQty after reconnect=5," in line


def test_summary_max_cum_qty_is_none_when_every_cum_qty_is_unset(
    mod: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    line = _max_cum_line(mod, capsys, UNSET_DECIMAL, Decimal("NaN"))

    assert "max cumQty after reconnect=None," in line


def test_summary_max_cum_qty_keeps_the_largest_real_value(
    mod: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Guard: ordinary values still pick the maximum."""
    line = _max_cum_line(mod, capsys, Decimal(3), Decimal(7), Decimal(5))

    assert "max cumQty after reconnect=7," in line


# --------------------------------------------------------------------------- P2


async def _execution_row(mod: Any, *fills: Any) -> dict[str, Any]:
    async def completed(apiOnly: bool = False) -> list:  # noqa: N803
        return []

    async def executions(execFilter: object = None) -> list:  # noqa: N803
        return list(fills)

    ib = SimpleNamespace(reqCompletedOrdersAsync=completed, reqExecutionsAsync=executions)
    args = argparse.Namespace(api_only="false", exec_time="none")
    rows = await mod.lookback_table(ib, args)
    return next(row for row in rows if row["probe"] == "exec time=none")


def _fill(execution_time: dt.datetime | None, receipt: dt.datetime) -> Any:
    return SimpleNamespace(time=receipt, execution=SimpleNamespace(time=execution_time))


async def test_lookback_age_uses_the_broker_execution_time_not_the_receipt_time(mod: Any) -> None:
    """A cached live fill is stamped with its local receipt time; the age is the execution's."""
    now = dt.datetime.now(dt.UTC)
    two_days_ago = now - dt.timedelta(days=2)

    row = await _execution_row(mod, _fill(two_days_ago, now - dt.timedelta(minutes=1)))

    assert row["dated"] == 1
    assert row["oldest_s"] >= 2 * 86400 - 5


@pytest.mark.parametrize("execution_time", [None, EPOCH], ids=["none", "epoch"])
async def test_lookback_age_falls_back_to_the_receipt_time(
    mod: Any, execution_time: dt.datetime | None
) -> None:
    """Guard: without a usable execution time the receipt time still dates the fill."""
    now = dt.datetime.now(dt.UTC)

    row = await _execution_row(mod, _fill(execution_time, now - dt.timedelta(hours=1)))

    assert row["dated"] == 1
    assert 3600 - 5 <= row["oldest_s"] <= 3600 + 60
