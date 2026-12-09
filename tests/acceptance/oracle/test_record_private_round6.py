"""Red tests for Codex review round 6 of the oracle recorders (PR #388): the 5 blockers only.

Test names carry the blocker: ``test_r6_<B>_...`` (B1 = OD-035 .. B5 = OD-039, decisions.md). The
owner decided on 2026-12-07 to fix these 5 blockers only; the rest of the round-6 review is
deferred to issue #398 and has no test here. Row header: ``<row id> | <type> | <evidence>``;
expected values come from the stored Kraken spec (quote ids), the owner decisions (OD ids) or the
Fake constants below, never from the recorder.

The module extends the round-5 fakes (``Fake6``). No network, no keys, no live orders. Tests
marked GUARD pass on the current code (v9): they pin behaviour the fixes must not lose.

Interfaces the tests rely on (the implementation must provide them):
  * B1 (OD-035): before EVERY live (non-validate) AddOrder of ``main`` an unresolved-order record
    (a file whose name contains ``unresolved`` under ``<XDG_STATE_HOME>/hb-oracle/``) exists that
    contains that order's ``userref`` or ``cl_ord_id`` (a flatten's own cl_ord_id included). The
    file was fsynced (``os.fsync`` on its fd) and the directory was fsynced (``os.fsync`` on a
    directory fd) after it. When the write or an fsync fails the AddOrder is not sent and ``main``
    exits non-zero.
  * B2 (OD-036): ``main`` deletes a record only when the earlier run is proven settled (entry and
    owned children terminal with known fills, flatten accounted, residual <= dust: below the
    plan's ``ordermin`` or ``costmin``). Otherwise the record file stays and ``main`` exits
    non-zero before any live AddOrder.
  * B3 (OD-037): an order is a child of the run when it passes ONE test in OpenOrders and in
    ClosedOrders: the cycle's identity, the canonical pair and an opentm inside the run window.
    Its ``refid`` is irrelevant. A terminal one counts toward ``close_fills`` and flatten sizing.
  * B4 (OD-038): when ClosedOrders / child reconciliation failed, the abort advice has no
    ``sell <amount>`` instruction, says ``do not sell`` and prints the known fills (``fmt``).
  * B5 (OD-039): ``Run.started`` comes from the public ``Time`` endpoint (``unixtime``; ``"Time"``
    is allowed in ``ALLOWED_PUBLIC`` and called before the first live AddOrder). The module
    constant ``CLOCK_SKEW_TOLERANCE_S`` (seconds, 0 < value <= 600) widens the opentm check:
    ``opentm >= started - CLOCK_SKEW_TOLERANCE_S``. Pairs are compared canonically: the AssetPairs
    key (XXBTZUSD), ``altname`` (XBTUSD) and ``wsname`` (XBT/USD) are one pair. The record of an
    unresolved run keeps its start in exchange time.
"""

from __future__ import annotations

import errno
import importlib.util
import os
import stat
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.acceptance.oracle.oracle_support import quote

R5_PATH = Path(__file__).resolve().parent / "test_record_private_round5.py"
_spec = importlib.util.spec_from_file_location("record_private_round5_tests_for_round6", R5_PATH)
assert _spec is not None and _spec.loader is not None
r5 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r5)
r3, base, rp, Fake5 = r5.r3, r5.base, r5.rp, r5.Fake5

ENTRY, CLOSE, SELL = base.ENTRY, base.CLOSE, base.SELL
CHILD = "OCHILD-66666-CHILDX"  # a child of the run: its identity, but ANOTHER refid
STALE = r5.STALE
OTHER_REFID = "OOTHER-77777-OTHERX"  # an order id that is not an entry of this run
OFFSET_BEHIND = -90.0  # Kraken's clock is 90 s behind the local one (the local one is fast)
OFFSET_AHEAD = 90.0
MAX_TOLERANCE_S = 600  # sanity bound for CLOCK_SKEW_TOLERANCE_S (a "bounded skew")
Json = dict[str, Any]
_BUY = {"pair": "XBTUSD", "type": "buy", "ordertype": "market"}


class Fake6(Fake5):
    """Fake5 plus the round-6 knobs; unknown knobs are still rejected by the base class.

    * ``exchange_offset``: Kraken's clock minus the local clock. Every ``opentm`` the fake reports
      is shifted by it and the public ``Time`` endpoint answers local time + offset.
    * AssetPairs reports ``altname`` and ``wsname`` (Q-KRK-PAIR-ALIAS-001) next to the key.
    * ``prior``: ``{txid: info}`` orders of an EARLIER run (ClosedOrders lists them, QueryOrders
      answers them by txid or cl_ord_id) until the new run places its own first entry.
    * ``fsync_fail``: ``"at-probe"`` or ``"after-first-live-add"``: every fsync (of a spy
      installed with ``_spy_fsync``) fails from that moment.
    * ``add_snaps``: one snapshot per live AddOrder: its params, the unresolved files (text and
      inode) and the successful fsync log as they were BEFORE the order was accepted.
    """

    def __init__(
        self,
        *,
        exchange_offset: float = 0.0,
        prior: dict[str, Json] | None = None,
        fsync_fail: str | None = None,
        **opts: Any,  # noqa: ANN401
    ) -> None:
        super().__init__(**opts)
        self.exchange_offset = exchange_offset
        self.prior = prior or {}
        self.fsync_fail = fsync_fail
        self.fail_fsync = False
        self.fsync_log: list[tuple[str, int]] = []
        self.add_snaps: list[Json] = []
        self.time_calls_at_first_add: int | None = None
        for txid, info in self.prior.items():
            self.extra_closed[txid] = self._prior_factory(info)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _prior_factory(info: Json) -> Any:  # noqa: ANN401
        def factory(fake: Fake5) -> Json | None:
            if ENTRY in fake.sent:  # the new run has started: its own orders take over
                return None
            return {**info, "opentm": time.time()}

        return factory

    def _shift(self, info: Any) -> Any:  # noqa: ANN401
        if isinstance(info, dict) and isinstance(info.get("opentm"), float):
            return {**info, "opentm": info["opentm"] + self.exchange_offset}
        return info

    # ------------------------------------------------------------------ public
    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        if method == "Time":
            self.public_calls.append("Time")
            now = time.time() + self.exchange_offset
            return {"unixtime": int(now), "rfc1123": time.strftime("%a, %d %b %y %H:%M:%S +0000")}
        out = super().public(method, params)
        if method == "AssetPairs":
            (info,) = out.values()
            info.update({"altname": "XBTUSD", "wsname": "XBT/USD"})
        return out

    # ------------------------------------------------------------------ private
    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        out = super().private(method, params)
        if not self.exchange_offset:
            return out
        if method == "QueryOrders":
            return {t: self._shift(i) for t, i in out.items()}
        for key in ("open", "closed"):
            if isinstance(out.get(key), dict):
                out = {**out, key: {t: self._shift(i) for t, i in out[key].items()}}
        return out

    def _query_orders(self, txid: str) -> dict[str, Any]:
        if ENTRY not in self.sent:
            for ptxid, info in self.prior.items():
                if txid in (ptxid, info.get("cl_ord_id")):
                    return {ptxid: {**info, "opentm": time.time()}}
        return super()._query_orders(txid)

    def _add_order(self, params: dict[str, str]) -> dict[str, Any]:
        live = params.get("validate") != "true"
        if live:
            files = [
                (p.read_text(encoding="utf-8"), p.stat().st_ino) for p in r5._unresolved_files()
            ]
            state = r5._state_dir()
            self.add_snaps.append(
                {
                    "params": dict(params),
                    "files": files,
                    "events": list(self.fsync_log),
                    "dir_ino": state.stat().st_ino if state.is_dir() else None,
                }
            )
            if self.time_calls_at_first_add is None:
                self.time_calls_at_first_add = self.public_calls.count("Time")
        elif self.fsync_fail == "at-probe":
            self.fail_fsync = True
        reply = super()._add_order(params)
        if live and self.fsync_fail == "after-first-live-add" and len(self.add_snaps) == 1:
            self.fail_fsync = True
        return reply


def _spy_fsync(monkeypatch: pytest.MonkeyPatch, fake: Fake6) -> None:
    """Log every successful fsync as ("file" | "dir", inode); fail it once `fake.fail_fsync`."""
    real = os.fsync

    def spy(fd: int) -> None:
        if fake.fail_fsync:
            raise OSError(errno.EIO, "injected fsync failure")
        info = os.fstat(fd)
        real(fd)
        fake.fsync_log.append(("dir" if stat.S_ISDIR(info.st_mode) else "file", info.st_ino))

    monkeypatch.setattr(os, "fsync", spy)


def _identity_of(params: Json) -> str:
    return str(params["userref"] if "userref" in params else params["cl_ord_id"])


def _durable(snap: Json) -> bool:
    """A record with the order's identity was fsynced (file), and the directory after it."""
    ident = _identity_of(snap["params"])
    inodes = {ino for text, ino in snap["files"] if ident in text}
    events = snap["events"]
    file_at = [i for i, e in enumerate(events) if e[0] == "file" and e[1] in inodes]
    dir_at = [i for i, e in enumerate(events) if e == ("dir", snap["dir_ino"])]
    return bool(inodes and file_at and dir_at and max(dir_at) > min(file_at))


def _try(fake: Fake5) -> tuple[Any, BaseException | None]:
    return r5._try(fake)


def _sells(fake: Fake5) -> list[Decimal]:
    return base._sells(fake)


# ---------------------------------------------------------------------------- B1 (OD-035)


def test_r6_01a_every_live_add_order_is_preceded_by_a_durable_record_with_its_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-01a | owner-decision | OD-035: file and directory fsynced BEFORE each live AddOrder."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake6(accept_cl_ord_id_close=True)
    _spy_fsync(monkeypatch, fake)
    assert base._live_main(fake) == 0
    assert len(fake.add_snaps) == 4  # entry and flatten of both cycles
    for snap in fake.add_snaps:
        assert _durable(snap), snap["params"]


@pytest.mark.parametrize("mode", ["at-probe", "after-first-live-add"])
def test_r6_01b_an_add_order_whose_record_cannot_be_made_durable_is_never_sent(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-01b | owner-decision | OD-035: a failing fsync stops the run (no warn-and-continue).

    From the moment fsync fails no AddOrder may be sent unless its record was already durable:
    each one that WAS sent had a durable record with its identity.
    """
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake6(accept_cl_ord_id_close=True, fsync_fail=mode)
    _spy_fsync(monkeypatch, fake)
    assert base._live_main(fake) != 0
    assert fake.fail_fsync, "the failure was never armed"
    for snap in fake.add_snaps:
        assert _durable(snap), snap["params"]


def test_r6_01c_guard_a_clean_run_still_leaves_no_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-01c | owner-decision | OD-035. GUARD: the record written up front is cleared."""
    base._sandbox(tmp_path, monkeypatch)
    assert base._live_main(Fake6()) == 0
    assert r5._unresolved_files() == []


# ---------------------------------------------------------------------------- B2 (OD-036)


def _stored_buy(userref: int, vol_exec: Any, status: str = "closed") -> Json:  # noqa: ANN401
    info: Json = {
        "status": status,
        "vol": "0.0003",
        "refid": None,
        "userref": userref,
        "descr": dict(_BUY),
    }
    if vol_exec is not None:
        info["vol_exec"] = vol_exec
    return info


def _earlier_run(
    first: Fake6,
    entry: Any,  # noqa: ANN401
    close: str | None = None,
    flatten: Any = None,  # noqa: ANN401
) -> dict[str, Json]:
    """What Kraken lists of the first run: its entry, a released close, its flatten (if any)."""
    userref = first.run_userref()
    assert userref is not None
    entry_status = "canceled" if entry == "0" else "closed"
    orders: dict[str, Json] = {ENTRY: _stored_buy(userref, entry, entry_status)}
    sell = {"pair": "XBTUSD", "type": "sell", "ordertype": "limit", "price": "150000.0"}
    if close is not None:
        orders[CLOSE] = {
            "status": "canceled",
            "vol": "0.0001",
            "vol_exec": close,
            "refid": ENTRY,
            "userref": userref,
            "descr": sell,
        }
    if flatten is not None:
        orders[SELL] = {
            "status": "canceled" if flatten == "0" else "closed",
            "vol": "0.0003",
            "vol_exec": flatten,
            "refid": None,
            "cl_ord_id": first.sent[SELL]["cl_ord_id"],
            "descr": {"pair": "XBTUSD", "type": "sell", "ordertype": "market"},
        }
    return orders


def _first_run_leaving_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Fake6, list[str]]:
    """A run whose cleanup never succeeded (OpenOrders fails after its flatten) leaves a record."""
    base._sandbox(tmp_path, monkeypatch)
    ref: list[Any] = []
    first = Fake6(on_private=r5._fail_after_the_entry(ref, {"OpenOrders"}, adds=3))
    ref.append(first)
    assert base._live_main(first) != 0
    base._written(rp.PRIVATE_DIR, partial=True).unlink()  # the owner removed the partial fixture
    kept = [p.name for p in r5._unresolved_files()]
    assert kept, "run 1 persisted no record"
    assert first.sent[SELL]["cl_ord_id"]  # its flatten was sent: the fake can list it
    return first, kept


_NOT_SETTLED = [
    pytest.param({"entry": "0.0003"}, id="buy-without-any-flatten"),
    pytest.param({"entry": "0.0003", "flatten": "0"}, id="flatten-listed-but-never-filled"),
    pytest.param(
        {"entry": "0.0003", "close": "0.00005", "flatten": "0.00013"},
        id="residual-0.00012-above-dust",
    ),
    pytest.param({"entry": "garbage", "flatten": "0.0003"}, id="entry-fill-unreadable"),
    pytest.param({"entry": None, "flatten": "0.0001"}, id="entry-fill-missing"),
    pytest.param({"entry": "0.0003", "flatten": "garbage"}, id="flatten-fill-unreadable"),
    pytest.param(
        {"entry": "0.0003", "close": "garbage", "flatten": "0.00025"}, id="close-fill-unreadable"
    ),
]


@pytest.mark.parametrize("earlier", _NOT_SETTLED)
def test_r6_02a_a_record_of_a_run_that_is_not_proven_settled_is_kept_and_blocks_the_new_run(
    earlier: Json, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-02a | owner-decision | OD-036.

    The earlier run's entry bought base (fills from the Fake constants: entry 0.0003 or unknown)
    and nothing proves the position flat: the record stays and no live order is sent.
    """
    first, kept = _first_run_leaving_a_record(tmp_path, monkeypatch)
    second = Fake6(prior=_earlier_run(first, **earlier))
    assert base._live_main(second) != 0
    assert r5._live_adds(second) == []
    assert [p.name for p in r5._unresolved_files()] == kept


_SETTLED = [
    pytest.param({"entry": "0.0003", "flatten": "0.0003"}, id="flatten-sold-it-all"),
    pytest.param(
        {"entry": "0.0003", "close": "0.00005", "flatten": "0.00025"}, id="close-and-flatten"
    ),
    pytest.param({"entry": "0.0003", "flatten": "0.00025"}, id="flatten-leaves-dust-0.00005"),
    pytest.param({"entry": "0"}, id="entry-never-filled"),
]


@pytest.mark.parametrize("earlier", _SETTLED)
def test_r6_02b_guard_a_record_of_a_proven_settled_run_is_deleted_and_the_new_run_goes_on(
    earlier: Json, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-02b | owner-decision | OD-036. GUARD: proven settled (known fills, residual <= dust)."""
    first, _ = _first_run_leaving_a_record(tmp_path, monkeypatch)
    second = Fake6(prior=_earlier_run(first, **earlier))
    assert base._live_main(second) == 0
    assert r5._unresolved_files() == []
    assert r5._live_adds(second)


# ---------------------------------------------------------------------------- B3 (OD-037)


def _child(
    fill: str,
    view: str,
    *,
    refid: str | None = OTHER_REFID,
    pair: str = "XBTUSD",
    age: float = 0.0,
) -> Any:  # noqa: ANN401
    """A sell with THIS run's userref but another refid, opened `age` seconds ago.

    view "open": listed by OpenOrders until cancelled (then it holds `fill`); view "closed":
    already terminal with `fill`, listed only by ClosedOrders.
    """

    def factory(fake: Fake5) -> Json | None:
        userref = fake.run_userref()
        if userref is None:
            return None
        info: Json = {
            "status": "open" if view == "open" else "closed",
            "refid": refid,
            "userref": userref,
            "opentm": time.time() - age,
            "vol": "0.0003",
            "vol_exec": "0" if view == "open" else fill,
            "descr": {"pair": pair, "type": "sell", "ordertype": "limit", "price": "150000.0"},
        }
        if view == "open":
            info["_fill"] = fill
        return info

    return factory


def _with_child(view: str, child: Any, **opts: Any) -> Fake6:  # noqa: ANN401
    """Entry 0.0003, the released close sold 0.00005 before its cancel, plus `child`."""
    key = "extra_open" if view == "open" else "extra_closed"
    return Fake6(entry_vol_exec="0.0003", close_fill="0.00005", **{key: {CHILD: child}}, **opts)


@pytest.mark.parametrize("refid", [OTHER_REFID, None], ids=["other-refid", "no-refid"])
@pytest.mark.parametrize("view", ["open", "closed"])
def test_r6_03a_a_child_with_the_run_identity_and_another_refid_counts_in_both_views(
    view: str, refid: str | None
) -> None:
    """R6-03a | owner-decision | OD-037.

    Held = 0.0003 - 0.00005 (CLOSE) - 0.00012 (the child) = 0.00013. In OpenOrders the child
    already counts today; once terminal (ClosedOrders) it must count the same way.
    """
    fake = _with_child(view, _child("0.00012", view, refid=refid))
    run, exc = _try(fake)
    assert _sells(fake) == [Decimal("0.00013")]
    assert exc is None
    assert run.sell_done is True
    assert (CHILD in base._cancels(fake)) is (view == "open")


def test_r6_03b_a_terminal_child_that_sold_everything_leaves_nothing_to_flatten() -> None:
    """R6-03b | owner-decision | OD-037: the child sold the whole 0.0001, so no flatten is sent."""
    fake = Fake6(
        entry_vol_exec="0.0001",
        extra_closed={CHILD: _child("0.0001", "closed")},
    )
    _try(fake)
    assert _sells(fake) == []


@pytest.mark.parametrize(
    "over",
    [{"pair": "ETHUSD"}, {"age": 3600.0}],
    ids=["other-pair", "opened-an-hour-before-the-run"],
)
def test_r6_03c_guard_a_terminal_order_of_another_pair_or_run_is_not_counted(
    over: Json,
) -> None:
    """R6-03c | owner-decision | OD-037. GUARD: same identity test, so no over-counting.

    The order carries the userref but is on another pair or far older than the run, so the
    flatten still sells 0.0003 - 0.00005 = 0.00025.
    """
    fake = _with_child("closed", _child("0.00012", "closed", **over))
    _try(fake)
    assert _sells(fake) == [Decimal("0.00025")]


# ---------------------------------------------------------------------------- B4 (OD-038)


@pytest.mark.parametrize("close_fill", ["0", "0.00005"], ids=["close-zero-fill", "close-part-fill"])
def test_r6_04a_no_sell_instruction_when_the_closed_orders_lookup_fails(
    close_fill: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """R6-04a | owner-decision | OD-038: ClosedOrders fails, so a close may have sold already.

    The known state is printed (the entry filled 0.0003); no sell amount, "do not sell".
    """
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill=close_fill,
        on_private=r5._always_fail({"ClosedOrders"}),
    )
    _, exc = _try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    assert _sells(fake) == []
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err


def test_r6_04b_no_sell_instruction_when_the_child_lookup_fails_after_the_flatten(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6-04b | owner-decision | OD-038.

    The flatten was sent and executed only 0.00015 of 0.00025; the terminal-children lookup then
    fails, so an unseen child may have sold more: no "sell 0.0001" instruction, the known fills
    (entry 0.0003, flatten 0.00015) are printed.
    """
    ref: list[Any] = []
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        flatten_override="0.00015",
        on_private=r5._fail_after_the_entry(ref, {"ClosedOrders"}, adds=3),
    )
    ref.append(fake)
    _, exc = _try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err
    assert "0.00015" in err


def test_r6_04c_guard_with_every_lookup_working_the_advice_still_names_the_leftover(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6-04c | owner-decision | OD-038. GUARD: the sell advice stays when everything is known.

    A flatten that executed 0.00015 of 0.00025 leaves 0.0003 - 0.00005 - 0.00015 = 0.0001.
    """
    fake = Fake6(entry_vol_exec="0.0003", close_fill="0.00005", flatten_override="0.00015")
    run, _ = _try(fake)
    assert run.sell_done is False
    assert base._sell_advice(capsys.readouterr().err) == [Decimal("0.0001")]


# ---------------------------------------------------------------------------- B5 (OD-039)


def test_r6_05a_the_run_start_is_read_from_krakens_time_endpoint_before_the_first_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-05a | specified | Q-KRK-TIME-001, Q-KRK-TIME-002, OD-039."""
    quote("Q-KRK-TIME-001")
    quote("Q-KRK-TIME-002")
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake6()
    assert base._live_main(fake) == 0
    assert "Time" in rp.ALLOWED_PUBLIC
    assert fake.time_calls_at_first_add is not None
    assert fake.time_calls_at_first_add >= 1


def test_r6_05b_the_clock_skew_tolerance_is_a_bounded_constant() -> None:
    """R6-05b | owner-decision | OD-039: CLOCK_SKEW_TOLERANCE_S is positive seconds, bounded."""
    tolerance = rp.CLOCK_SKEW_TOLERANCE_S
    assert isinstance(tolerance, int | float)
    assert 0 < tolerance <= MAX_TOLERANCE_S


@pytest.mark.parametrize(
    ("view", "offset"),
    [
        pytest.param("open", OFFSET_BEHIND, id="open-kraken-90s-behind"),
        pytest.param("closed", OFFSET_BEHIND, id="closed-kraken-90s-behind"),
        pytest.param("open", OFFSET_AHEAD, id="open-kraken-90s-ahead-GUARD"),
        pytest.param("closed", OFFSET_AHEAD, id="closed-kraken-90s-ahead"),
    ],
)
def test_r6_05c_a_child_is_owned_whatever_the_skew_between_the_local_and_the_exchange_clock(
    view: str, offset: float
) -> None:
    """R6-05c | specified | Q-KRK-TIME-001, Q-KRK-ORDER-OPENTM-001, OD-039.

    The child was opened "now" in EXCHANGE time. Exchange-time run start: it is owned whether the
    local clock runs 90 s fast or slow. Held = 0.0003 - 0.00005 - 0.00012 = 0.00013.
    """
    quote("Q-KRK-ORDER-OPENTM-001")
    fake = _with_child(view, _child("0.00012", view, refid=None), exchange_offset=offset)
    _, exc = _try(fake)
    assert _sells(fake) == [Decimal("0.00013")]
    assert exc is None
    assert (CHILD in base._cancels(fake)) is (view == "open")


@pytest.mark.parametrize("view", ["open", "closed"])
def test_r6_05d_the_opentm_check_allows_the_clock_skew_tolerance(view: str) -> None:
    """R6-05d | owner-decision | OD-039: opened half a tolerance BEFORE the run start (exchange)."""
    age = rp.CLOCK_SKEW_TOLERANCE_S / 2
    fake = _with_child(view, _child("0.00012", view, refid=None, age=age))
    _try(fake)
    assert _sells(fake) == [Decimal("0.00013")]


@pytest.mark.parametrize("view", ["open", "closed"])
def test_r6_05e_guard_an_order_opened_long_before_the_run_is_not_owned(view: str) -> None:
    """R6-05e | owner-decision | OD-039. GUARD: the tolerance is bounded (an hour is far beyond)."""
    fake = _with_child(view, _child("0.00012", view, refid=None, age=3600.0))
    _try(fake)
    assert CHILD not in base._cancels(fake)
    assert _sells(fake) == [Decimal("0.00025")]


@pytest.mark.parametrize("view", ["open", "closed"])
@pytest.mark.parametrize(
    "alias",
    [
        pytest.param("XXBTZUSD", id="assetpairs-key"),
        pytest.param("XBT/USD", id="wsname"),
        pytest.param("XBTUSD", id="altname"),
    ],
)
def test_r6_05f_a_child_reported_under_a_pair_alias_is_cancelled_and_counted(
    alias: str, view: str
) -> None:
    """R6-05f | specified | Q-KRK-PAIR-ALIAS-001, Q-KRK-PAIR-ALTNAME-001, Q-KRK-PAIR-WSNAME-001.

    OD-039: the AssetPairs key, altname and wsname are one pair. The recorder runs on --pair
    XBTUSD; the child reports another spelling. Held = 0.0003 - 0.00005 - 0.00012 = 0.00013.
    """
    quote("Q-KRK-PAIR-ALIAS-001")
    quote("Q-KRK-PAIR-ALTNAME-001")
    quote("Q-KRK-PAIR-WSNAME-001")
    fake = _with_child(view, _child("0.00012", view, refid=None, pair=alias))
    _try(fake)
    assert _sells(fake) == [Decimal("0.00013")]
    assert (CHILD in base._cancels(fake)) is (view == "open")


def test_r6_05g_guard_an_unrelated_pair_is_still_not_an_alias() -> None:
    """R6-05g | owner-decision | OD-039. GUARD: canonical pairs, not a prefix or substring match."""
    fake = _with_child("open", _child("0.00012", "open", refid=None, pair="XBTEUR"))
    _try(fake)
    assert CHILD not in base._cancels(fake)
    assert _sells(fake) == [Decimal("0.00025")]


def test_r6_05h_the_record_of_an_unresolved_run_keeps_its_start_in_exchange_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6-05h | specified | Q-KRK-TIME-001, OD-039: replay owns an order opened in exchange time.

    Run 1 records while Kraken's clock is 90 s behind. The next run finds an open order of run 1
    (its userref, this pair, opened "now" in exchange time) and must cancel it BEFORE any new
    live order.
    """
    base._sandbox(tmp_path, monkeypatch)
    ref: list[Any] = []
    first = Fake6(
        exchange_offset=OFFSET_BEHIND,
        lose_reply=(2, TimeoutError("timed out")),
        on_private=r5._fail_after_the_entry(ref, {"OpenOrders", "ClosedOrders"}),
    )
    ref.append(first)
    assert base._live_main(first) != 0
    base._written(rp.PRIVATE_DIR, partial=True).unlink()
    assert r5._unresolved_files(), "run 1 persisted nothing"
    userref = first.run_userref()
    assert userref is not None
    second = Fake6(exchange_offset=OFFSET_BEHIND, extra_open={STALE: r5._stale_entry(userref)})
    base._live_main(second)
    calls = second.private_calls
    cancelled_at = [
        i for i, (m, p) in enumerate(calls) if (m, p.get("txid")) == ("CancelOrder", STALE)
    ]
    assert cancelled_at, "the stale order of the earlier run was never cancelled"
    live_at = [
        i for i, (m, p) in enumerate(calls) if m == "AddOrder" and p.get("validate") != "true"
    ]
    assert all(i > cancelled_at[0] for i in live_at)
