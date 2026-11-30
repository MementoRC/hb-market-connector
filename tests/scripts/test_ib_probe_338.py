"""Acceptance tests for the IB probe look-back + orderRef limits (#338).

Target module: scripts/ib_probe_312.py (no IB Gateway needed; IB is faked).

Helper API contract the implementation must provide:

* parse_args(argv: Sequence[str] | None = None) -> Namespace
  adds --api-only {true,false,both} (default "true"), --exec-time (default "all"),
  --tag-lengths (comma list -> list[int], default [18, 32, 64, 128]) and --probe-tags.
  --probe-tags places orders: without BOTH --place and --yes it exits via parser.error.
  Read-only stays the default (place False, yes False).
* build_probe_tags(lengths, gid=1) -> list[str]
  len(tag)==n; 18 -> canonical DECIMAL `mcl-{gid:011d}-00`; longer -> "mcl-" prefix, padded
  with [0-9a-z-] only; n < 18 raises ValueError. build_exec_time_variants(now) ->
  list[tuple[label, time_str]], first is ("none", ""). Every look-back window yields exactly
  two entries at the same instant: label "<window>-sp" -> "%Y%m%d %H:%M:%S" (space form) and
  label "<window>-hy" -> "%Y%m%d-%H:%M:%S" (hyphen form). All instants are strictly < now.
* summarize_ages(timestamps: Sequence[datetime], now) -> AgeSummary(count, oldest_s, newest_s)
  ages in seconds as float; empty -> count 0 and both None.
* check_tag_roundtrip(sent, observed: str | None) -> TagCheck(sent, observed, status)
  status in {"ok","truncated","mangled","missing"} (observed None/"" -> missing, strict
  prefix of sent -> truncated, otherwise different -> mangled);
  check_tag_sources(sent, {source: observed}) -> dict[source, TagCheck].
* render_table(rows: Sequence[Mapping[str, object]]) -> str  (header from first row keys,
  columns padded to widest cell, deterministic; empty -> "(no rows)").
  async collect_completed(ib, api_only: str) -> dict[str, list] keyed "true"/"false";
  async fetch_executions(ib, time_str: str) -> list  (ExecutionFilter(time=time_str)).
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "ib_probe_312.py"
NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)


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


class FakeIB:
    def __init__(self) -> None:
        self.completed_calls: list[bool] = []
        self.exec_filters: list[Any] = []

    async def reqCompletedOrdersAsync(self, apiOnly: bool) -> list[str]:  # noqa: N802, N803
        self.completed_calls.append(apiOnly)
        return ["api"] if apiOnly else ["api", "manual"]

    async def reqExecutionsAsync(self, execFilter: Any = None) -> list[str]:  # noqa: N802, N803
        self.exec_filters.append(execFilter)
        return ["fill"]


# --- parse_args / safety -----------------------------------------------------------


def test_parse_args_defaults_read_only(mod: Any) -> None:
    args = mod.parse_args([])
    assert not args.place
    assert not args.yes
    assert args.api_only == "true"
    assert args.tag_lengths == [18, 32, 64, 128]


@pytest.mark.parametrize("value", ["true", "false", "both"])
def test_api_only_accepts_values(mod: Any, value: str) -> None:
    assert mod.parse_args(["--api-only", value]).api_only == value


def test_api_only_rejects_other(mod: Any) -> None:
    with pytest.raises(SystemExit):
        mod.parse_args(["--api-only", "maybe"])


def test_tag_lengths_parsed(mod: Any) -> None:
    assert mod.parse_args(["--tag-lengths", "18,40"]).tag_lengths == [18, 40]


@pytest.mark.parametrize(
    "argv", [["--probe-tags"], ["--probe-tags", "--place"], ["--probe-tags", "--yes"]]
)
def test_probe_tags_requires_place_and_yes(mod: Any, argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        mod.parse_args(argv)


def test_probe_tags_with_place_and_yes_ok(mod: Any) -> None:
    args = mod.parse_args(["--probe-tags", "--place", "--yes"])
    assert args.probe_tags
    assert args.place
    assert args.yes


# --- tags --------------------------------------------------------------------------


def test_build_probe_tags_lengths(mod: Any) -> None:
    tags = mod.build_probe_tags([18, 32, 64, 128])
    assert [len(t) for t in tags] == [18, 32, 64, 128]
    assert len(set(tags)) == 4


def test_canonical_tag_is_decimal_padded(mod: Any) -> None:
    tag = mod.build_probe_tags([18], gid=1234)[0]
    assert tag == "mcl-00000001234-00"
    assert re.fullmatch(r"mcl-\d{11}-\d{2}", tag)


def test_long_tags_charset_and_prefix(mod: Any) -> None:
    for tag in mod.build_probe_tags([32, 64, 128]):
        assert tag.startswith("mcl-")
        assert re.fullmatch(r"[0-9a-z-]+", tag)


def test_build_probe_tags_too_short(mod: Any) -> None:
    with pytest.raises(ValueError):
        mod.build_probe_tags([10])


# --- roundtrip ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sent", "observed", "status"),
    [
        ("mcl-00000000001-00", "mcl-00000000001-00", "ok"),
        ("mcl-" + "1" * 60, "mcl-" + "1" * 28, "truncated"),
        ("mcl-00000000001-00", "MCL-00000000001-00", "mangled"),
        ("mcl-00000000001-00", "mcl-00000000002-00", "mangled"),
        ("mcl-00000000001-00", None, "missing"),
        ("mcl-00000000001-00", "", "missing"),
    ],
)
def test_check_tag_roundtrip(mod: Any, sent: str, observed: str | None, status: str) -> None:
    res = mod.check_tag_roundtrip(sent, observed)
    assert res.status == status
    assert res.sent == sent
    assert res.observed == observed


def test_check_tag_sources(mod: Any) -> None:
    sent = "mcl-" + "7" * 40
    res = mod.check_tag_sources(sent, {"open": sent, "completed": sent[:20], "executions": None})
    assert {k: v.status for k, v in res.items()} == {
        "open": "ok",
        "completed": "truncated",
        "executions": "missing",
    }


# --- ages --------------------------------------------------------------------------


def test_summarize_ages(mod: Any) -> None:
    ts = [NOW - timedelta(hours=2), NOW - timedelta(seconds=30), NOW - timedelta(days=1)]
    s = mod.summarize_ages(ts, NOW)
    assert s.count == 3
    assert s.oldest_s == pytest.approx(86400.0)
    assert s.newest_s == pytest.approx(30.0)


def test_summarize_ages_empty(mod: Any) -> None:
    s = mod.summarize_ages([], NOW)
    assert (s.count, s.oldest_s, s.newest_s) == (0, None, None)


# --- exec time variants + fake IB --------------------------------------------------


def test_exec_time_variants(mod: Any) -> None:
    variants = mod.build_exec_time_variants(NOW)
    assert variants[0] == ("none", "")
    assert len(variants) >= 3
    assert len({label for label, _ in variants}) == len(variants)
    windows: dict[str, dict[str, str]] = {}
    for label, value in variants[1:]:
        stem, _, fmt = label.rpartition("-")
        assert fmt in {"sp", "hy"}, label
        windows.setdefault(stem, {})[fmt] = value
    assert windows
    for stem, pair in windows.items():
        assert set(pair) == {"sp", "hy"}, stem
        space, hyphen = pair["sp"], pair["hy"]
        assert re.fullmatch(r"\d{8} \d{2}:\d{2}:\d{2}", space), space
        assert re.fullmatch(r"\d{8}-\d{2}:\d{2}:\d{2}", hyphen), hyphen
        parsed_space = datetime.strptime(space, "%Y%m%d %H:%M:%S").replace(tzinfo=UTC)
        parsed_hyphen = datetime.strptime(hyphen, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC)
        assert parsed_space == parsed_hyphen, stem
        assert parsed_space < NOW


async def test_collect_completed_both(mod: Any) -> None:
    ib = FakeIB()
    out = await mod.collect_completed(ib, "both")
    assert out == {"true": ["api"], "false": ["api", "manual"]}
    assert sorted(ib.completed_calls) == [False, True]


async def test_collect_completed_single(mod: Any) -> None:
    ib = FakeIB()
    out = await mod.collect_completed(ib, "false")
    assert list(out) == ["false"]
    assert ib.completed_calls == [False]


async def test_fetch_executions_sets_filter_time(mod: Any) -> None:
    ib_async = pytest.importorskip("ib_async")  # fetch_executions lazily imports ExecutionFilter
    ib = FakeIB()
    assert await mod.fetch_executions(ib, "20261128 12:00:00") == ["fill"]
    assert isinstance(ib.exec_filters[0], ib_async.ExecutionFilter)
    assert ib.exec_filters[0].time == "20261128 12:00:00"


# --- table -------------------------------------------------------------------------


def test_render_table_stable(mod: Any) -> None:
    rows = [
        {"probe": "completed apiOnly=True", "count": 3, "oldest_s": 86400},
        {"probe": "exec none", "count": 12, "oldest_s": 5},
    ]
    out = mod.render_table(rows)
    assert out == mod.render_table(rows)
    lines = out.splitlines()
    assert lines[0].split() == ["probe", "count", "oldest_s"]
    assert any("completed apiOnly=True" in line and "86400" in line for line in lines)
    body = [ln for ln in lines if "exec none" in ln]
    assert len(body) == 1
    assert len({len(ln.rstrip()) for ln in lines[:1]}) == 1


def test_render_table_empty(mod: Any) -> None:
    assert mod.render_table([]) == "(no rows)"


# --- #338 follow-ups: explicit DAY tif + --flatten ---------------------------------
#
# Contract for scripts/ib_probe_312.py:
# * every order handed to ib.placeOrder (the --place order, each --probe-tags order and the
#   flatten order) has order.tif == "DAY" set before placeOrder is called (avoids IB Error
#   10349 "TIF set to DAY by preset", which ib_async 2.1.0 logs as Cancelled although filled).
# * --flatten: store_true, default False, only valid with --place (rejected via parser.error
#   with --read-only or without --place). After the placement/probe phase the script sums the
#   net FILLED quantity of the orders placed in this run from fills/executions (BUY +, SELL -;
#   never the requested qty) and places ONE offsetting MarketOrder for abs(net) on the same
#   contract (SELL if net > 0, BUY if net < 0), tif DAY. Net 0 -> no flatten order. Without
#   --flatten no offsetting order is placed. The flatten result is reported on a line
#   containing "flatten".


class _Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any) -> _Event:
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Any) -> _Event:
        self.handlers.remove(handler)
        return self


class PlacingFakeIB:
    """Fake IB for main_async. Every placed order is immediately done; fills come from `plan`.

    plan[i] is the filled quantity of the i-th placed order (default: filled completely).
    A partly filled order ends Cancelled, as after a cancel in the real probe.
    """

    def __init__(self, plan: list[float]) -> None:
        self.plan = plan
        self.placed: list[SimpleNamespace] = []  # contract, order, tif_at_place
        self.fills: list[Any] = []
        self.execDetailsEvent = _Event()  # noqa: N815
        self.orderStatusEvent = _Event()  # noqa: N815
        self._next_id = 100

    def managedAccounts(self) -> list[str]:  # noqa: N802
        return ["DU1234567"]

    async def qualifyContractsAsync(self, *contracts: Any) -> list[Any]:  # noqa: N802
        return list(contracts)

    def placeOrder(self, contract: Any, order: Any) -> Any:  # noqa: N802
        index = len(self.placed)
        self.placed.append(
            SimpleNamespace(
                contract=contract, order=order, tif_at_place=getattr(order, "tif", None)
            )
        )
        total = float(order.totalQuantity)
        filled = self.plan[index] if index < len(self.plan) else total
        self._next_id += 1
        order.orderId = self._next_id
        order.permId = self._next_id + 1000
        order.clientId = 958
        trade_fills = []
        if filled > 0:
            execution = SimpleNamespace(
                execId=f"e{order.orderId}",
                orderId=order.orderId,
                clientId=order.clientId,
                permId=order.permId,
                orderRef=order.orderRef,
                side="BOT" if order.action == "BUY" else "SLD",
                shares=filled,
                cumQty=filled,
                price=1.1,
            )
            trade_fills.append(SimpleNamespace(execution=execution, time=None, contract=contract))
        self.fills.extend(trade_fills)
        status = "Filled" if filled >= total else "Cancelled"
        return SimpleNamespace(
            order=order,
            contract=contract,
            fills=trade_fills,
            orderStatus=SimpleNamespace(status=status, filled=filled, remaining=total - filled),
            isDone=lambda: True,
        )

    def cancelOrder(self, order: Any) -> None:  # noqa: N802
        return None

    async def reqAllOpenOrdersAsync(self) -> list[Any]:  # noqa: N802
        return []

    async def reqCompletedOrdersAsync(self, apiOnly: bool = True) -> list[Any]:  # noqa: N802, N803
        return []

    async def reqExecutionsAsync(self, execFilter: Any = None) -> list[Any]:  # noqa: N802, N803
        return list(self.fills)

    def disconnect(self) -> None:
        return None


def _run_main(
    mod: Any, monkeypatch: pytest.MonkeyPatch, argv: list[str], plan: list[float] | None = None
) -> PlacingFakeIB:
    pytest.importorskip("ib_async")  # the script builds real MarketOrder / Forex objects
    fake = PlacingFakeIB(plan or [])

    async def fake_connect(args: Any, readonly: bool) -> PlacingFakeIB:
        return fake

    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float, *_a: Any, **_k: Any) -> None:
        await real_sleep(0)

    monkeypatch.setattr(mod, "connect", fake_connect)
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    asyncio.run(_drive(mod, argv))
    return fake


async def _drive(mod: Any, argv: list[str]) -> None:
    assert await mod.main_async(mod.parse_args(argv)) == 0


PLACE = ["--place", "--yes"]
PROBE = ["--place", "--yes", "--probe-tags", "--tag-lengths", "18,32,64"]


def test_flatten_flag_parses_only_with_place(mod: Any) -> None:
    assert mod.parse_args(PLACE).flatten is False
    assert mod.parse_args([*PLACE, "--flatten"]).flatten is True
    assert mod.parse_args(["--place", "--flatten"]).flatten is True


@pytest.mark.parametrize(
    "argv", [["--flatten"], ["--read-only", "--flatten"], ["--flatten", "--yes"]]
)
def test_flatten_rejected_without_place(mod: Any, argv: list[str]) -> None:
    assert mod.parse_args(["--place", "--flatten"]).flatten is True  # flag must exist first
    with pytest.raises(SystemExit) as exc:
        mod.parse_args(argv)
    assert exc.value.code == 2


def test_place_order_has_explicit_day_tif(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _run_main(mod, monkeypatch, PLACE)
    assert [p.tif_at_place for p in fake.placed] == ["DAY"]


def test_probe_tag_orders_have_explicit_day_tif(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _run_main(mod, monkeypatch, PROBE)
    assert len(fake.placed) == 3
    assert [p.tif_at_place for p in fake.placed] == ["DAY"] * 3


def test_flatten_places_offsetting_day_market_order(
    mod: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = _run_main(mod, monkeypatch, [*PLACE, "--flatten"], plan=[20000])
    assert len(fake.placed) == 2
    first, flat = fake.placed
    assert flat.order.orderType == "MKT"
    assert flat.order.action == "SELL"
    assert flat.order.totalQuantity == 20000
    assert flat.tif_at_place == "DAY"
    assert (flat.contract.symbol, flat.contract.currency) == (
        first.contract.symbol,
        first.contract.currency,
    )
    assert "flatten" in capsys.readouterr().out.lower()


def test_no_flatten_order_without_flag(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(_run_main(mod, monkeypatch, PLACE, plan=[20000]).placed) == 1
    assert len(_run_main(mod, monkeypatch, PROBE, plan=[20000, 20000, 20000]).placed) == 3


def test_flatten_skipped_when_nothing_filled(mod: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _run_main(mod, monkeypatch, [*PLACE, "--flatten"], plan=[0])
    assert len(fake.placed) == 1
    fake = _run_main(mod, monkeypatch, [*PROBE, "--flatten"], plan=[0, 0, 0])
    assert len(fake.placed) == 3


def test_flatten_sums_probe_orders_into_one_order(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _run_main(mod, monkeypatch, [*PROBE, "--flatten"], plan=[20000, 0, 20000])
    assert len(fake.placed) == 4
    flat = fake.placed[-1]
    assert (flat.order.action, flat.order.totalQuantity) == ("SELL", 40000)
    assert flat.tif_at_place == "DAY"
    assert [p.tif_at_place for p in fake.placed] == ["DAY"] * 4


def test_net_filled_qty_uses_latest_execution_revision(mod: Any) -> None:
    def fill(exec_id: str, shares: float) -> Any:
        return SimpleNamespace(execution=SimpleNamespace(execId=exec_id, side="BOT", shares=shares))

    trade = SimpleNamespace(
        fills=[fill("0001f4e8.6a3b.01.01", 100), fill("0001f4e8.6a3b.01.02", 80)]
    )
    assert mod.net_filled_qty([trade]) == 80


def test_flatten_only_filled_part_of_partial_fill(
    mod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _run_main(mod, monkeypatch, [*PROBE, "--flatten"], plan=[20000, 7500, 0])
    assert len(fake.placed) == 4
    flat = fake.placed[-1]
    assert (flat.order.action, flat.order.totalQuantity) == ("SELL", 27500)

    single = _run_main(mod, monkeypatch, [*PLACE, "--flatten"], plan=[5000])
    assert len(single.placed) == 2
    assert single.placed[-1].order.totalQuantity == 5000
