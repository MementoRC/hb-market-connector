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

import importlib.util
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
