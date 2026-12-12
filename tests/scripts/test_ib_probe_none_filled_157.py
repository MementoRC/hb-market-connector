"""Regression: probe on_status must handle OrderStatus.filled=None (ib_async 3.0, #157).

On ib_async 3.0 an unset OrderStatus.filled is None (e.g. an order cancelled before any
fill). scripts/ib_probe_312.py compared it with `<` and raised TypeError in the handler.
No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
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


class NoneFilledFakeIB:
    """Fake IB: order is cancelled at once with no executions and filled=None."""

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
            orderStatus=SimpleNamespace(status="Cancelled", filled=None, remaining=0.0),
            isDone=lambda: True,
        )
        self.orderStatusEvent.emit(trade)
        return trade


def test_on_status_treats_none_filled_as_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pytest.importorskip("ib_async")  # the script builds a real MarketOrder
    mod = _load()
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float, *_a: Any, **_k: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    args = mod.parse_args(["--place", "--yes"])

    live = asyncio.run(mod.place_and_track(NoneFilledFakeIB(), args, "DU1234567"))

    assert live["last_filled"] is None  # unset stays distinguishable from 0
    assert live["lag_seen"] is False
    out = capsys.readouterr().out
    assert "orderStatus status=Cancelled" in out
    assert "lag_vs_cumQty=False" in out
