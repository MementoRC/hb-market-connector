"""Red tests, round 4: ib_probe_312.py flatten safety and revision grouping (#157, PR #404).

* J2: a reconcile timeout never lets --flatten report success while the order status shows a fill.
* J5: only a numeric trailing revision groups executions; non-numeric suffixes stay distinct.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ib_probe_312.py"
BASE_ID = "0001f4e8.6700a1b2.01"


def _load() -> Any:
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


@pytest.fixture
def mod() -> Any:
    return _load()


def _fill(exec_id: str, shares: Decimal | None) -> Any:
    execution = SimpleNamespace(execId=exec_id, orderId=7, clientId=958, side="BOT", shares=shares)
    return SimpleNamespace(execution=execution)


def _trade(*fills: Any, filled: Any = None, status: str = "Submitted") -> Any:
    return SimpleNamespace(
        order=SimpleNamespace(orderId=7, clientId=958),
        orderStatus=SimpleNamespace(status=status, filled=filled),
        fills=list(fills),
    )


# --------------------------------------------------------------------------- J2


async def test_flatten_does_not_report_success_when_reconcile_times_out(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_bounded = mod.bounded

    async def bounded_fast(coro: Any, what: str, timeout: float = 30) -> list[Any]:
        return await real_bounded(coro, what, timeout=0.01)

    monkeypatch.setattr(mod, "bounded", bounded_fast)
    ib = SimpleNamespace(reqExecutionsAsync=lambda: asyncio.Event().wait())
    trade = _trade(filled=Decimal(10), status="Filled")

    await mod.reconcile_fills(ib, [trade])

    assert await mod.flatten_net(ib, None, "DU1111111", [trade]) is False


# --------------------------------------------------------------------------- J5


def test_nonnumeric_revision_suffixes_stay_distinct_executions(mod: Any) -> None:
    trade = _trade(
        _fill(f"{BASE_ID}.A", Decimal(10)),
        _fill(f"{BASE_ID}.B", Decimal(10)),
    )

    assert mod.net_filled_qty([trade]) == 20
