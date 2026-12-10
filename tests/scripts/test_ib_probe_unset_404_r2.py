"""Red tests, round 2: ib_probe_312.py unset (None) handling (#157, PR #404).

* G3: a complete same-execId replacement supersedes the incomplete execution, and flatten never
  reports success while a share quantity is still unknown.
* G6: Q3 is UNKNOWN (never NO) when any comparison was impossible.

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


def _trade(*fills: Any) -> Any:
    return SimpleNamespace(order=SimpleNamespace(orderId=7, clientId=958), fills=list(fills))


class _ReplayIB:
    def __init__(self, fills: list[Any]) -> None:
        self._fills = fills

    async def reqExecutionsAsync(self) -> list[Any]:  # noqa: N802
        return list(self._fills)


# --------------------------------------------------------------------------- G3


async def test_reconcile_replaces_incomplete_execution_with_same_id(mod: Any) -> None:
    trade = _trade(_fill("e1.01", None))
    await mod.reconcile_fills(_ReplayIB([_fill("e1.01", Decimal(3))]), [trade])
    assert mod.net_filled_qty([trade]) == 3


async def test_flatten_with_unknown_share_qty_does_not_report_success(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_place(*_a: Any, **_k: Any) -> dict[str, Any]:
        status = SimpleNamespace(status="Filled", filled=Decimal(3))
        return {"trade": SimpleNamespace(orderStatus=status)}

    monkeypatch.setattr(mod, "place_and_track", fake_place)
    args = mod.parse_args([])
    trade = _trade(_fill("e1.01", Decimal(3)), _fill("e2.01", None))
    assert await mod.flatten_net(None, args, "DU1234567", [trade]) is False


async def test_flatten_with_only_unknown_share_qty_does_not_report_success(mod: Any) -> None:
    args = mod.parse_args([])
    trade = _trade(_fill("e1.01", None))
    assert await mod.flatten_net(None, args, "DU1234567", [trade]) is False


# --------------------------------------------------------------------------- G6


class _MixedFakeIB:
    """One execution with a known cumQty (no lag), then one with cumQty unset."""

    def __init__(self) -> None:
        self.execDetailsEvent = _Event()  # noqa: N815
        self.orderStatusEvent = _Event()  # noqa: N815
        self.errorEvent = _Event()  # noqa: N815

    async def qualifyContractsAsync(self, *contracts: Any) -> list[Any]:  # noqa: N802
        return list(contracts)

    def placeOrder(self, contract: Any, order: Any) -> Any:  # noqa: N802
        order.orderId = 101
        order.permId = 1101
        order.clientId = 958
        trade = SimpleNamespace(
            order=order,
            contract=contract,
            fills=[],
            orderStatus=SimpleNamespace(status="Filled", filled=Decimal(5), remaining=Decimal(0)),
            isDone=lambda: True,
        )
        for exec_id, cum in (("e1.01", Decimal(5)), ("e2.01", None)):
            execution = SimpleNamespace(
                execId=exec_id,
                orderId=101,
                permId=1101,
                clientId=958,
                orderRef=order.orderRef,
                cumQty=cum,
                shares=Decimal(5),
                price=Decimal("1.5"),
            )
            self.execDetailsEvent.emit(trade, SimpleNamespace(execution=execution))
        self.orderStatusEvent.emit(trade)
        return trade


class _Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any) -> _Event:
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Any) -> _Event:
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def emit(self, *args: Any) -> None:
        for handler in list(self.handlers):
            handler(*args)


def test_q3_never_no_when_any_comparison_was_unknown(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("ib_async")
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float, *_a: Any, **_k: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    args = mod.parse_args(["--place", "--yes"])
    live = asyncio.run(mod.place_and_track(_MixedFakeIB(), args, "DU1234567"))

    assert live["lag_seen"] is False
    assert mod.q3_verdict(live) not in ("YES", "NO")
