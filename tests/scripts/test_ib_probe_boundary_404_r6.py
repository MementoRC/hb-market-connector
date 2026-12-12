"""Red tests, round 6: ib_probe_312.py numeric, revision and time boundary (#157, PR #404).

* B15a: an unset execution share quantity is unknown; flatten never sends ~1.7e38 as a size.
* B15b: a Filled order with unset orderStatus.filled and no executions is not a flatten success.
* B15c: 'e1.01' and 'e1.02' are one execution (netted once, newest revision wins).
* B15d: a fill with the epoch time is not counted as a dated execution.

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
BASE_ID = "0001f4e8.6700a1b2.01"
ACCT = "DU1111111"
UNSET_DECIMAL = Decimal(2**127 - 1)
UNSET_SIZE_LIMIT = Decimal("1e38")
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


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


# --------------------------------------------------------------------------- B15a


async def test_flatten_never_sends_unset_share_quantity_as_a_size(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Decimal] = []

    async def fake_place(_ib: Any, _args: Any, _account: str, *, action: str, quantity: Any) -> Any:
        sent.append(quantity)
        return {
            "trade": SimpleNamespace(orderStatus=SimpleNamespace(status="Submitted", filled=None))
        }

    monkeypatch.setattr(mod, "place_and_track", fake_place)
    trade = _trade(_fill(f"{BASE_ID}.01", UNSET_DECIMAL))

    result = await mod.flatten_net(
        SimpleNamespace(), argparse.Namespace(symbol="AAPL"), ACCT, [trade]
    )

    assert result is False
    assert all(quantity < UNSET_SIZE_LIMIT for quantity in sent)


# --------------------------------------------------------------------------- B15b


async def test_filled_status_with_unset_fill_and_no_executions_is_not_flatten_success(
    mod: Any,
) -> None:
    trade = _trade(status="Filled", filled=None)

    result = await mod.flatten_net(SimpleNamespace(), argparse.Namespace(), ACCT, [trade])

    assert result is False


# --------------------------------------------------------------------------- B15c


def test_e1_01_and_e1_02_revisions_net_once_as_the_newest(mod: Any) -> None:
    trade = _trade(_fill("e1.01", Decimal(10)), _fill("e1.02", Decimal(6)))

    assert mod.net_filled_qty([trade]) == 6


# --------------------------------------------------------------------------- B15d


async def test_epoch_fill_time_is_not_counted_as_a_dated_execution(mod: Any) -> None:
    async def completed(apiOnly: bool = False) -> list:  # noqa: N803
        return []

    async def executions(execFilter: object = None) -> list:  # noqa: N803
        return [SimpleNamespace(time=EPOCH)]

    ib = SimpleNamespace(reqCompletedOrdersAsync=completed, reqExecutionsAsync=executions)
    args = argparse.Namespace(api_only="false", exec_time="none")

    rows = await mod.lookback_table(ib, args)

    execution_row = next(row for row in rows if row["probe"] == "exec time=none")
    assert execution_row["dated"] == 0
