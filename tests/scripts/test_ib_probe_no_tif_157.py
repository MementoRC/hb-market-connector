"""Acceptance tests for `--no-tif` on the IB probe (#157 step 4: live 10349 check).

Target module: scripts/ib_probe_312.py (no IB Gateway needed; IB is faked).

Contract the implementation must provide:

* parse_args: `--no-tif` store_true, default False; only valid with `--place` (otherwise
  parser.error -> SystemExit(2), before anything connects).
* With `--no-tif` every order handed to ib.placeOrder has order.tif == "" (ib_async default;
  the probe must not set "DAY"). Without it tif stays "DAY".
* With `--no-tif` the probe subscribes to `ib.errorEvent` (handlers called as
  (reqId, errorCode, errorString, contract)) and prints, per placed order, a line containing
  "10349" stating whether that code was received, plus the order's final status.
* Pure helper `summarize_tif_probe(error_codes: Iterable[int], final_status: str) -> str`
  returns one line containing "10349" and the final status; it says "received" when 10349 is
  among error_codes and "not received" otherwise.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ib_probe_312.py"
PLACE = ["--place", "--yes"]
PROBE = ["--place", "--yes", "--probe-tags", "--tag-lengths", "18,32"]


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
        self.handlers.remove(handler)
        return self

    def emit(self, *args: Any) -> None:
        for handler in list(self.handlers):
            handler(*args)


class ErrorFakeIB:
    """Fake IB: every order is immediately done; error 10349 fires when tif is unset."""

    def __init__(self) -> None:
        self.placed: list[SimpleNamespace] = []
        self.execDetailsEvent = _Event()  # noqa: N815
        self.orderStatusEvent = _Event()  # noqa: N815
        self.errorEvent = _Event()  # noqa: N815
        self._next_id = 100

    def managedAccounts(self) -> list[str]:  # noqa: N802
        return ["DU1234567"]

    async def qualifyContractsAsync(self, *contracts: Any) -> list[Any]:  # noqa: N802
        return list(contracts)

    def placeOrder(self, contract: Any, order: Any) -> Any:  # noqa: N802
        self.placed.append(
            SimpleNamespace(
                contract=contract, order=order, tif_at_place=getattr(order, "tif", None)
            )
        )
        self._next_id += 1
        order.orderId = self._next_id
        order.permId = self._next_id + 1000
        order.clientId = 958
        trade = SimpleNamespace(
            order=order,
            contract=contract,
            fills=[],
            orderStatus=SimpleNamespace(
                status="Cancelled", filled=0.0, remaining=float(order.totalQuantity)
            ),
            isDone=lambda: True,
        )
        if not order.tif:
            self.errorEvent.emit(order.orderId, 10349, "Order TIF was set to DAY", contract)
        self.orderStatusEvent.emit(trade)
        return trade

    def cancelOrder(self, order: Any) -> None:  # noqa: N802
        return None

    async def reqAllOpenOrdersAsync(self) -> list[Any]:  # noqa: N802
        return []

    async def reqCompletedOrdersAsync(self, apiOnly: bool = True) -> list[Any]:  # noqa: N802, N803
        return []

    async def reqExecutionsAsync(self, execFilter: Any = None) -> list[Any]:  # noqa: N802, N803
        return []

    def disconnect(self) -> None:
        return None


def _run_main(mod: Any, monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> ErrorFakeIB:
    pytest.importorskip("ib_async")  # the script builds real MarketOrder / Forex objects
    fake = ErrorFakeIB()

    async def fake_connect(args: Any, readonly: bool) -> ErrorFakeIB:
        return fake

    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float, *_a: Any, **_k: Any) -> None:
        await real_sleep(0)

    async def drive() -> None:
        assert await mod.main_async(mod.parse_args(argv)) == 0

    monkeypatch.setattr(mod, "connect", fake_connect)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    asyncio.run(drive())
    return fake


# --- parser ------------------------------------------------------------------------


def test_no_tif_defaults_false_and_parses(mod: Any) -> None:
    assert mod.parse_args(PLACE).no_tif is False
    assert mod.parse_args([*PLACE, "--no-tif"]).no_tif is True


@pytest.mark.parametrize("argv", [["--no-tif"], ["--read-only", "--no-tif"], ["--no-tif", "--yes"]])
def test_no_tif_rejected_without_place(mod: Any, argv: list[str]) -> None:
    assert mod.parse_args([*PLACE, "--no-tif"]).no_tif is True  # flag must exist first
    with pytest.raises(SystemExit) as exc:
        mod.parse_args(argv)
    assert exc.value.code == 2


# --- tif on placed orders ----------------------------------------------------------


def test_no_tif_leaves_tif_unset(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _run_main(mod, monkeypatch, [*PLACE, "--no-tif"])
    assert [p.tif_at_place for p in fake.placed] == [""]


def test_no_tif_probe_tag_orders_leave_tif_unset(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _run_main(mod, monkeypatch, [*PROBE, "--no-tif"])
    assert len(fake.placed) == 2
    assert [p.tif_at_place for p in fake.placed] == ["", ""]


def test_default_still_sets_day_tif(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _run_main(mod, monkeypatch, PLACE)
    assert [p.tif_at_place for p in fake.placed] == ["DAY"]


# --- 10349 reporting ---------------------------------------------------------------


def test_no_tif_run_reports_10349_and_final_status(
    mod: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _run_main(mod, monkeypatch, [*PLACE, "--no-tif"])
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "10349" in ln]
    assert lines, "no line mentions 10349"
    assert any("Cancelled" in ln and "error 10349 received;" in ln for ln in lines)
    assert not any("not received" in ln for ln in lines)


def test_summarize_tif_probe_received(mod: Any) -> None:
    """Pure reporter: summarize_tif_probe(error_codes, final_status) -> one line."""
    line = mod.summarize_tif_probe([2104, 10349], "Filled")
    assert "10349" in line
    assert "Filled" in line
    assert "not received" not in line
    assert "received" in line


def test_summarize_tif_probe_not_received(mod: Any) -> None:
    line = mod.summarize_tif_probe([2104], "Filled")
    assert "10349" in line
    assert "Filled" in line
    assert "not received" in line


def test_summarize_tif_probe_empty_error_codes_not_received(mod: Any) -> None:
    line = mod.summarize_tif_probe([], "Cancelled")
    assert "error 10349 not received;" in line
    assert "Cancelled" in line
