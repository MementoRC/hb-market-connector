"""Red tests: ib_probe_312.py keeps unset (None) distinct from zero on ib_async 3 (#157, PR #404).

* F5: an unset OrderStatus.filled stays distinguishable in the status history and Q3 reports an
  unknown/not-comparable outcome, never YES (unknown vs positive cumQty) or NO (nothing comparable).
* F6: an unset Execution.shares does not abort flatten with TypeError, and the flatten
  completeness check compares Decimal quantities exactly (no float round trip).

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


class UnsetFilledFakeIB:
    """Fake IB: optionally one execution with *cum_qty*, then a status with filled=None."""

    def __init__(self, cum_qty: Decimal | None) -> None:
        self.cum_qty = cum_qty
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
            orderStatus=SimpleNamespace(status="Submitted", filled=None, remaining=None),
            isDone=lambda: True,
        )
        if self.cum_qty is not None:
            execution = SimpleNamespace(
                execId="e1.01",
                orderId=101,
                permId=1101,
                clientId=958,
                orderRef=order.orderRef,
                cumQty=self.cum_qty,
                shares=self.cum_qty,
                price=Decimal("1.5"),
            )
            self.execDetailsEvent.emit(trade, SimpleNamespace(execution=execution))
        self.orderStatusEvent.emit(trade)
        return trade


def _run_live(mod: Any, monkeypatch: pytest.MonkeyPatch, cum_qty: Decimal | None) -> dict[str, Any]:
    pytest.importorskip("ib_async")  # the script builds a real MarketOrder
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float, *_a: Any, **_k: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    args = mod.parse_args(["--place", "--yes"])
    return asyncio.run(mod.place_and_track(UnsetFilledFakeIB(cum_qty), args, "DU1234567"))


def _q3_verdict(mod: Any, live: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> str:
    never = lambda _x: False  # noqa: E731
    matchers = mod.Matchers(never, never, never, never)
    capsys.readouterr()
    mod.print_summary("ref", live, matchers, [], [], [])
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("Q3"))
    return line.rsplit(": ", 1)[-1].strip()


# --------------------------------------------------------------------------- F5


def test_unset_filled_stays_distinguishable_in_status_history(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = _run_live(mod, monkeypatch, cum_qty=None)
    status, filled, _remaining = live["statuses"][-1]
    assert status == "Submitted"
    assert filled is None  # unset, not normalised to 0.0


def test_q3_unknown_filled_vs_positive_cum_qty_is_not_yes(
    mod: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    live = _run_live(mod, monkeypatch, cum_qty=Decimal(5))
    assert live["lag_seen"] is not True
    assert _q3_verdict(mod, live, capsys) not in ("YES", "NO")


def test_q3_nothing_comparable_is_not_no(
    mod: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    live = _run_live(mod, monkeypatch, cum_qty=None)
    assert _q3_verdict(mod, live, capsys) not in ("YES", "NO")


# --------------------------------------------------------------------------- F6


def _trade(*shares: Decimal | None, side: str = "BOT") -> Any:
    fills = [
        SimpleNamespace(execution=SimpleNamespace(execId=f"id{i}", side=side, shares=qty))
        for i, qty in enumerate(shares)
    ]
    return SimpleNamespace(fills=fills)


def test_net_filled_qty_tolerates_unset_shares(mod: Any) -> None:
    net = mod.net_filled_qty([_trade(Decimal(3), None)])  # must not raise TypeError
    assert net == 3


def test_net_filled_qty_is_exact_decimal(mod: Any) -> None:
    net = mod.net_filled_qty([_trade(Decimal("0.1"), Decimal("0.1"), Decimal("0.1"))])
    assert net == Decimal("0.3")


async def test_flatten_net_with_unset_shares_does_not_raise(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_place(*_a: Any, **_k: Any) -> dict[str, Any]:
        status = SimpleNamespace(status="Filled", filled=Decimal(3))
        return {"trade": SimpleNamespace(orderStatus=status)}

    monkeypatch.setattr(mod, "place_and_track", fake_place)
    args = mod.parse_args([])
    assert await mod.flatten_net(None, args, "DU1234567", [_trade(Decimal(3), None)]) is False


async def test_flatten_net_fully_filled_decimal_offset_reports_complete(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # float(Decimal("0.1")) > Decimal("0.1"), so a float total makes an exact fill look short.
    async def fake_place(*_a: Any, **_k: Any) -> dict[str, Any]:
        status = SimpleNamespace(status="Filled", filled=Decimal("0.1"))
        return {"trade": SimpleNamespace(orderStatus=status)}

    monkeypatch.setattr(mod, "place_and_track", fake_place)
    args = mod.parse_args([])
    assert await mod.flatten_net(None, args, "DU1234567", [_trade(Decimal("0.1"))]) is True
