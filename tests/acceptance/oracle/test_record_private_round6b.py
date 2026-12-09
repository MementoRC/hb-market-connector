"""Red tests for Codex review round 6b of the oracle recorders (PR #388): gaps in the 5 blockers.

Test names carry the gap: ``test_r6b_<NN>_...`` (01 = OD-040 .. 06 = OD-045, decisions.md). The
owner decided on 2026-12-07 to fix the 5 round-6 blockers fully; everything that is not one of
them is deferred to issue #398 and has no test here. Row header: ``<row id> | <type> |
<evidence>``; expected values come from the stored Kraken spec (quote ids), the owner decisions
(OD ids) or the Fake constants, never from the recorder.

The module extends the round-6 fakes (``Fake6``). No network, no keys, no live orders. Tests
marked GUARD pass on the current code (v10): they pin behaviour the fixes must not lose.

Interfaces the tests rely on (the implementation must provide them):
  * B1 (OD-040): when ``<XDG_STATE_HOME>/hb-oracle`` is newly created, the directory above it is
    fsynced (``os.fsync`` on a directory fd) after the creation and before the first live
    AddOrder. When that fsync fails no live AddOrder is sent and ``main`` exits non-zero.
  * B2 (OD-041): the unresolved record names what replay needs to LOCATE an acknowledged entry
    (its txid) and its flatten; empty discovery of such an entry keeps the record and sends
    nothing. After cancelling an open order of the earlier run, replay reads OpenOrders and
    ClosedOrders again before it decides; a child released by the cancel is cancelled before any
    live AddOrder, or the record is kept.
  * B3 (OD-042): the child predicate never accepts the run's own flatten (its txid or its
    cl_ord_id). A same-identity child that is open when the terminal children are read never
    stays open next to the flatten: the flatten is not sent, or it is sized after the child was
    cancelled and its fill read.
  * B4 (OD-043): when the OpenOrders cleanup is unconfirmed the abort advice has no
    ``sell <amount>`` text, says ``do not sell`` and prints the known entry fill.
  * B5 (OD-044): a live run (``main`` and ``run_live``) refuses when the public ``Time`` reply
    has no usable integer ``unixtime`` (missing, null, text, bool, float, non-positive, not a
    dict) or the call fails: nothing is sent, ``main`` exits non-zero. A dry run is unaffected.
  * Clock (OD-045): every live AddOrder ``deadline`` is exchange time + 2 .. 60 s (exchange time =
    local time + the offset measured with the Time endpoint). Replay waits until exchange time
    has passed the recorded deadline: its total wait before the first live AddOrder is at least
    (recorded deadline - exchange time at the start of the replay), through the injected sleep.
"""

from __future__ import annotations

import calendar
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

R6_PATH = Path(__file__).resolve().parent / "test_record_private_round6.py"
_spec = importlib.util.spec_from_file_location("record_private_round6_tests_for_round6b", R6_PATH)
assert _spec is not None and _spec.loader is not None
r6 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r6)
r5, r3, base, rp, Fake6 = r6.r5, r6.r3, r6.base, r6.rp, r6.Fake6

ENTRY, CLOSE, SELL = base.ENTRY, base.CLOSE, base.SELL
STALE, CHILD = r5.STALE, r6.CHILD
SELLY = "OSELLY-12121-SELLYY"  # a terminal order that carries the run's flatten cl_ord_id
OFFSET_BEHIND, OFFSET_AHEAD = r6.OFFSET_BEHIND, r6.OFFSET_AHEAD
Json = dict[str, Any]
_SELL_LIMIT = {"pair": "XBTUSD", "type": "sell", "ordertype": "limit", "price": "150000.0"}
_DEFAULT: Any = object()
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class Fake6b(Fake6):
    """Fake6 plus the round-6b knobs.

    * ``time_reply``: what the public Time endpoint answers instead of a proper ``unixtime``.
    * ``time_error``: an exception the Time endpoint raises.
    * QueryOrders answers ``EOrder:Unknown order`` for an order of an earlier run that nothing
      lists (as Kraken does for an unknown txid) until this run places its own first entry.
    """

    def __init__(
        self,
        *,
        time_reply: Any = _DEFAULT,  # noqa: ANN401
        time_error: BaseException | None = None,
        **opts: Any,  # noqa: ANN401
    ) -> None:
        super().__init__(**opts)
        self.time_reply = time_reply
        self.time_error = time_error

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        if method == "Time" and (self.time_error is not None or self.time_reply is not _DEFAULT):
            self.public_calls.append("Time")
            if self.time_error is not None:
                raise self.time_error
            return self.time_reply  # type: ignore[no-any-return]
        return super().public(method, params)

    def _query_orders(self, txid: str) -> dict[str, Any]:
        listed = txid in self.extra_open or any(
            txid in (t, i.get("cl_ord_id")) for t, i in self.prior.items()
        )
        if ENTRY not in self.sent and not listed:
            raise base._api("QueryOrders", ["EOrder:Unknown order"])
        return super()._query_orders(txid)


def _try(fake: Fake6) -> tuple[Any, BaseException | None]:
    return r5._try(fake)


def _sells(fake: Fake6) -> list[Decimal]:
    return base._sells(fake)


def _deadline_epoch(params: Json) -> int:
    return calendar.timegm(time.strptime(params["deadline"], _TIME_FORMAT))


# ---------------------------------------------------------------------------- B1 (OD-040)


def _watch_state_parent(
    monkeypatch: pytest.MonkeyPatch, fake: Fake6, parent: Path, *, fail: bool
) -> list[tuple[int, bool]]:
    """Log every fsync of the directory `parent` as (live AddOrders so far, hb-oracle exists)."""
    parent.mkdir(mode=0o700, exist_ok=True)
    ino = parent.stat().st_ino
    seen: list[tuple[int, bool]] = []
    inner = os.fsync

    def spy(fd: int) -> None:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and info.st_ino == ino:
            seen.append((len(fake.add_snaps), (parent / rp.STATE_DIR_NAME).is_dir()))
            if fail:
                raise OSError(errno.EIO, "injected fsync failure of the state parent")
        inner(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return seen


def test_r6b_01a_the_parent_of_a_new_state_dir_is_fsynced_before_the_first_live_add_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-01a | owner-decision | OD-040 (refines OD-035): the new directory entry is durable."""
    base._sandbox(tmp_path, monkeypatch)
    parent = Path(os.environ["XDG_STATE_HOME"])
    fake = Fake6()
    r6._spy_fsync(monkeypatch, fake)
    seen = _watch_state_parent(monkeypatch, fake, parent, fail=False)
    assert not (parent / rp.STATE_DIR_NAME).exists()  # the state dir is NEW
    assert base._live_main(fake) == 0
    assert fake.add_snaps, "no live AddOrder was sent"
    # synced after hb-oracle/ existed, and before the first live AddOrder
    assert any(adds == 0 and created for adds, created in seen), seen


def test_r6b_01b_a_failing_fsync_of_the_state_parent_stops_every_live_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-01b | owner-decision | OD-040: when the parent cannot be synced nothing live is sent."""
    base._sandbox(tmp_path, monkeypatch)
    parent = Path(os.environ["XDG_STATE_HOME"])
    fake = Fake6()
    r6._spy_fsync(monkeypatch, fake)
    seen = _watch_state_parent(monkeypatch, fake, parent, fail=True)
    assert base._live_main(fake) != 0
    assert seen, "the parent of the state dir was never synced"
    assert r5._live_adds(fake) == []


# ---------------------------------------------------------------------------- B2 (OD-041)


def _kept_names() -> list[str]:
    return [p.name for p in r5._unresolved_files()]


def test_r6b_02a_an_acknowledged_entry_that_replay_cannot_locate_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-02a | owner-decision | OD-041 (refines OD-036): empty discovery is not proof.

    Run 1 placed and filled its cycle-A entry (it saw ENTRY). Now ClosedOrders, OpenOrders and
    QueryOrders list nothing of it: the position cannot be proven flat, so the record stays and
    no live order is sent.
    """
    first, kept = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = Fake6b(prior={})
    assert base._live_main(second) != 0
    assert r5._live_adds(second) == []
    assert _kept_names() == kept


def _released_after(trigger: str, userref: int, view: str, fill: str) -> Any:  # noqa: ANN401
    """A close released by the cancel of `trigger`: it only exists once `trigger` is cancelled."""

    def factory(fake: Fake6) -> Json | None:
        if trigger not in fake.cancelled:
            return None
        info: Json = {
            "status": "open" if view == "open" else "closed",
            "refid": trigger,
            "userref": userref,
            "opentm": time.time(),
            "vol": "0.0001",
            "vol_exec": "0" if view == "open" else fill,
            "descr": dict(_SELL_LIMIT),
        }
        if view == "open":
            info["_fill"] = fill
        return info

    return factory


def _second_after_an_open_buy(first: Fake6, view: str | None, fill: str = "0") -> Fake6b:
    """Earlier run flat (entry 0.0003, flatten sold 0.0003) plus an open buy of it (STALE).

    Cancelling STALE releases CHILD (a sell with the run's userref, refid STALE): it is open
    (`view` "open") or already terminal with `fill` (`view` "closed"); None releases nothing.
    """
    userref = first.run_userref()
    assert userref is not None
    opts: Json = {"extra_open": {STALE: r5._stale_entry(userref)}}
    if view == "open":
        opts["extra_open"][CHILD] = _released_after(STALE, userref, view, fill)
    elif view == "closed":
        opts["extra_closed"] = {CHILD: _released_after(STALE, userref, view, fill)}
    prior = r6._earlier_run(first, entry="0.0003", flatten="0.0003")
    return Fake6b(prior=prior, **opts)


def _calls_of(fake: Fake6, method: str, txid: str | None = None) -> list[int]:
    return [
        i
        for i, (m, p) in enumerate(fake.private_calls)
        if m == method and (txid is None or p.get("txid") == txid)
    ]


def test_r6b_02b_a_close_released_by_the_cancel_is_cancelled_before_any_live_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-02b | owner-decision | OD-041: accounted for (cancelled), or the record is kept."""
    first, _ = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = _second_after_an_open_buy(first, "open")
    base._live_main(second)
    live_at = [
        i
        for i, (m, p) in enumerate(second.private_calls)
        if m == "AddOrder" and p.get("validate") != "true"
    ]
    if live_at:
        child_cancel_at = _calls_of(second, "CancelOrder", CHILD)
        assert child_cancel_at, "the close released by the cancel was left open"
        assert child_cancel_at[0] < live_at[0]
    else:
        assert _kept_names(), "no live order was sent and the record is gone"


def test_r6b_02c_a_child_that_turns_up_terminal_after_the_cancel_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-02c | owner-decision | OD-041.

    The cancel released a close that is already terminal and filled 0.00005: with the flatten
    that sold all 0.0003 the position is 0.0003 - 0.0003 - 0.00005 < 0 (maybe SHORT), which only
    the rescan of ClosedOrders after the cancel shows. Not proven settled: record kept.
    """
    first, kept = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = _second_after_an_open_buy(first, "closed", fill="0.00005")
    assert base._live_main(second) != 0
    assert r5._live_adds(second) == []
    assert _kept_names() == kept


def test_r6b_02d_guard_nothing_released_by_the_cancel_the_settled_record_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-02d | owner-decision | OD-041. GUARD: the rescan must not block a settled run."""
    first, _ = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = _second_after_an_open_buy(first, None)
    assert base._live_main(second) == 0
    assert r5._unresolved_files() == []
    assert STALE in base._cancels(second)
    assert r5._live_adds(second)


def test_r6b_02e_replay_reads_open_and_closed_orders_again_after_it_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-02e | owner-decision | OD-041: rescan OpenOrders and ClosedOrders before deciding."""
    first, _ = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = _second_after_an_open_buy(first, None)
    base._live_main(second)
    names = [m for m, _ in second.private_calls]
    live_at = next(
        (
            i
            for i, (m, p) in enumerate(second.private_calls)
            if m == "AddOrder" and p.get("validate") != "true"
        ),
        len(names),
    )
    cancel_at = names.index("CancelOrder")
    after_the_cancel = names[cancel_at + 1 : live_at]
    assert "OpenOrders" in after_the_cancel
    assert "ClosedOrders" in after_the_cancel


# ---------------------------------------------------------------------------- B3 (OD-042)


def _flatten_echo(*, with_cl_ord_id: bool) -> Any:  # noqa: ANN401
    """The run's own flatten as ClosedOrders could list it WITH the run's userref (a sell, same
    pair, in the window): only its txid or its cl_ord_id tell it from a child."""

    def factory(fake: Fake6) -> Json | None:
        if SELL not in fake.sent:
            return None
        info: Json = dict(fake._flatten_info(SELL))
        info.update({"refid": None, "userref": fake.run_userref()})
        if not with_cl_ord_id:
            info.pop("cl_ord_id", None)
        return info

    return factory


@pytest.mark.parametrize(
    ("closed", "expected"),
    [
        pytest.param(
            {SELLY: _flatten_echo(with_cl_ord_id=True)},
            [Decimal("0.00025")],
            id="by-cl_ord_id",
        ),
        pytest.param(
            {SELL: _flatten_echo(with_cl_ord_id=False)},
            [Decimal("0.00025")],
            id="by-txid",
        ),
        pytest.param(
            {
                SELL: _flatten_echo(with_cl_ord_id=False),
                CHILD: r6._child("0.00012", "closed", refid=None),
            },
            [Decimal("0.00013")],
            id="by-txid-next-to-a-real-terminal-child",
        ),
    ],
)
def test_r6b_03a_the_runs_own_flatten_is_never_counted_as_a_child(
    closed: Json, expected: list[Decimal]
) -> None:
    """R6B-03a | owner-decision | OD-042 (refines OD-037).

    Held = 0.0003 - 0.00005 (CLOSE) = 0.00025, or 0.00013 with a real child that sold 0.00012.
    The flatten sells exactly that. Listed afterwards with the run's userref it is NOT a close:
    were it counted, the run would report a late close fill and stay incomplete.
    """
    fake = Fake6(entry_vol_exec="0.0003", close_fill="0.00005", extra_closed=closed)
    run, exc = _try(fake)
    assert _sells(fake) == expected
    assert exc is None
    assert run.sell_done is True


def _after_the_closed_scan(inner: Any) -> Any:  # noqa: ANN401
    """Visible in OpenOrders only from the first ClosedOrders read on (after the last open scan)."""

    def factory(fake: Fake6) -> Json | None:
        return inner(fake) if fake.counts.get("ClosedOrders", 0) >= 1 else None

    return factory


def test_r6b_03b_a_child_open_at_the_closed_scan_is_never_oversold_with_the_flatten() -> None:
    """R6B-03b | owner-decision | OD-042.

    CHILD (the run's userref, another refid) is not in any OpenOrders scan before the terminal
    children are read, is open at that moment (so not in ClosedOrders either) and sells 0.00012
    before it is cancelled. The flatten must not be sent next to it with 0.00025: it is not sent
    at all, or it is sized after the child was cancelled and counted (0.0003 - 0.00005 - 0.00012).
    """
    child = _after_the_closed_scan(r6._child("0.00012", "open", refid=None))
    fake = Fake6(entry_vol_exec="0.0003", close_fill="0.00005", extra_open={CHILD: child})
    _try(fake)
    assert _sells(fake) in ([], [Decimal("0.00013")]), _sells(fake)
    assert CHILD in base._cancels(fake)  # never left open


# ---------------------------------------------------------------------------- B4 (OD-043)


def _open_orders_fail(ref: list[Any], *, from_call: int, only_that_call: bool = False) -> Any:  # noqa: ANN401
    """on_private hook: OpenOrders fails from its `from_call`-th call on (or only on that one)."""

    def hook(method: str) -> None:
        if method != "OpenOrders":
            return
        n = ref[0].counts.get("OpenOrders", 0)
        if (n == from_call) if only_that_call else (n >= from_call):
            raise base._api(method, ["EService:Unavailable"])

    return hook


def test_r6b_04a_no_sell_instruction_when_the_cleanup_cannot_read_open_orders_after_a_flatten(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6B-04a | owner-decision | OD-043 (refines OD-038).

    The flatten executed only 0.00015 of 0.00025 and every later OpenOrders read fails, so an
    unseen open child may still sell: the advice must not say "sell 0.0001". Known: entry 0.0003.
    """
    ref: list[Any] = []
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        flatten_override="0.00015",
        on_private=r5._fail_after_the_entry(ref, {"OpenOrders"}, adds=3),
    )
    ref.append(fake)
    run, exc = _try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    assert run.cleaned is False
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err


def test_r6b_04b_no_sell_instruction_when_the_cleanup_cannot_read_open_orders_before_a_flatten(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6B-04b | owner-decision | OD-043.

    OpenOrders fails from its second call: the close was cancelled (it sold 0.00005) but no
    flatten was sent and the cleanup cannot confirm that nothing else is open: no "sell 0.00025".
    """
    ref: list[Any] = []
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        on_private=_open_orders_fail(ref, from_call=2),
    )
    ref.append(fake)
    run, exc = _try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    assert run.cleaned is False
    assert _sells(fake) == []
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err


def test_r6b_04c_guard_a_confirmed_cleanup_still_names_the_leftover(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6B-04c | owner-decision | OD-043. GUARD.

    One OpenOrders read fails, the cleanup reads again and confirms: nothing unseen is open, so
    the advice still names 0.0003 - 0.00005 = 0.00025.
    """
    ref: list[Any] = []
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        on_private=_open_orders_fail(ref, from_call=2, only_that_call=True),
    )
    ref.append(fake)
    run, exc = _try(fake)
    assert exc is not None
    assert run.cleaned is True
    assert base._sell_advice(capsys.readouterr().err) == [Decimal("0.00025")]


# ---------------------------------------------------------------------------- B5 (OD-044)

_BAD_TIME = [
    pytest.param({}, id="no-unixtime"),
    pytest.param({"rfc1123": "Mon, 07 Dec 26 00:00:00 +0000"}, id="only-rfc1123"),
    pytest.param({"unixtime": None}, id="null"),
    pytest.param({"unixtime": "1796601600"}, id="text"),
    pytest.param({"unixtime": True}, id="bool"),
    pytest.param({"unixtime": 1.7966016e9}, id="float"),
    pytest.param({"unixtime": 0}, id="zero"),
    pytest.param({"unixtime": -5}, id="negative"),
    pytest.param([], id="not-a-dict"),
    pytest.param(None, id="none"),
]


@pytest.mark.parametrize("reply", _BAD_TIME)
def test_r6b_05a_main_refuses_a_live_run_without_a_usable_exchange_time(
    reply: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6B-05a | specified | Q-KRK-TIME-002, OD-044: no local-clock fallback for a live run."""
    quote("Q-KRK-TIME-002")
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake6b(time_reply=reply)
    assert base._live_main(fake) != 0
    assert "Time" in fake.public_calls
    assert fake.private_calls == []  # no AddOrder (the probe included), no query
    assert list(rp.PRIVATE_DIR.glob("*.json")) == []


@pytest.mark.parametrize("reply", _BAD_TIME)
def test_r6b_05b_run_live_refuses_without_a_usable_exchange_time(
    reply: Any,  # noqa: ANN401
) -> None:
    """R6B-05b | specified | Q-KRK-TIME-002, OD-044."""
    fake = Fake6b(time_reply=reply)
    plan = rp.build_plan(fake, "XBTUSD")
    _, sleep, clock = r3._vt()
    with pytest.raises(Exception):  # noqa: B017, PT011
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=sleep, clock=clock)
    assert fake.private_calls == []


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(rp.ApiError("Time returned error", ["EGeneral:Internal error"]), id="api"),
        pytest.param(TimeoutError("timed out"), id="timeout"),
    ],
)
def test_r6b_05c_guard_a_failing_time_call_refuses_a_live_run(
    error: BaseException, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-05c | owner-decision | OD-044. GUARD: a failed call is no clock either."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake6b(time_error=error)
    assert base._live_main(fake) != 0
    assert fake.private_calls == []


def test_r6b_05d_guard_a_dry_run_sends_nothing_and_does_not_need_the_exchange_time(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6B-05d | owner-decision | OD-044. GUARD: a dry run may use the local clock."""
    fake = Fake6b(time_reply={})
    assert base._cli(["--pair", "XBTUSD"], transport=fake) == 0
    assert fake.private_calls == []
    assert "DRY RUN" in capsys.readouterr().out


# ---------------------------------------------------------------------------- clock (OD-045)


@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(OFFSET_BEHIND, id="host-90s-fast"),
        pytest.param(OFFSET_AHEAD, id="host-90s-slow"),
        pytest.param(0.0, id="no-skew-GUARD"),
    ],
)
def test_r6b_06a_every_deadline_is_two_to_sixty_seconds_ahead_in_exchange_time(
    offset: float,
) -> None:
    """R6B-06a | specified | Q-KRK-ADD-DEADLINE-001, Q-KRK-TIME-001, OD-045.

    Kraken's clock is `offset` seconds off the host's; each live AddOrder is sent at host time
    `sent_at`, so Kraken reads sent_at + offset. The matching engine compares the deadline with
    ITS clock: it must lie in (exchange now + 2 s, exchange now + 60 s).
    """
    quote("Q-KRK-ADD-DEADLINE-001")
    quote("Q-KRK-TIME-001")
    fake = Fake6b(exchange_offset=offset)
    _try(fake)
    assert len(fake.add_log) >= 2  # cycle A's entry and flatten at least
    for params, sent_at in fake.add_log:
        assert 2 <= _deadline_epoch(params) - (sent_at + offset) <= 60, (params, sent_at)


def test_r6b_06b_replay_waits_until_exchange_time_has_passed_the_recorded_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6B-06b | specified | Q-KRK-ADD-DEADLINE-001, Q-KRK-TIME-001, OD-045 (refines OD-020).

    Run 1 (host and Kraken agree) sent its last live AddOrder with deadline D. Before run 2 the
    host clock jumps: Kraken now reads host time - 90 s (a FAST host). Kraken can accept the
    queued order until D, which is D - (host now - 90) from now: a replay that waits only until
    D on the host clock clears the record 90 s too early.
    """
    quote("Q-KRK-ADD-DEADLINE-001")
    first, _ = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    last_deadline = max(_deadline_epoch(p) for p, _ in first.add_log)
    second = Fake6b(
        exchange_offset=OFFSET_BEHIND,
        prior=r6._earlier_run(first, entry="0.0003", flatten="0.0003"),
    )
    virtual_sleep, virtual_clock = rp.virtual_time()
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        if not r5._live_adds(second):  # only the replay, before the first live AddOrder
            slept.append(seconds)
        virtual_sleep(seconds)

    started = time.time()
    base._cli(
        ["--pair", "XBTUSD", "--live"],
        transport=second,
        input_fn=lambda _: "RECORD LIVE",
        env=base.LIVE_ENV,
        sleep=sleep,
        clock=virtual_clock,
    )
    needed = last_deadline - (started + OFFSET_BEHIND)  # about 30 + 90 s
    assert needed > 100
    assert sum(slept) >= needed - 2  # 2 s: Time is whole seconds
