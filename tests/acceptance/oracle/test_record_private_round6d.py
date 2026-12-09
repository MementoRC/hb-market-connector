"""Red tests for Codex review round 6c of the oracle recorders (PR #388): the last 4 edges.

Test names carry the edge: ``test_r6d_<NN>_...`` (01 = OD-046 .. 04 = OD-049, decisions.md). The
owner decided on 2026-12-07 that this is the LAST round: only these 4 edges are pinned, everything
else stays deferred to issue #398. Row header: ``<row id> | <type> | <evidence>``; expected values
come from the owner decisions (OD ids) or the Fake constants, never from the recorder.

The module extends the round-6 / 6b fakes (``Fake6``, ``Fake6b``). No network, no keys, no live
orders. Tests marked GUARD pass on the current code (v10.1): they pin behaviour the fixes must keep.

Interfaces the tests rely on (the implementation must provide them):
  * B1 (OD-046): after ANY failed fsync while the state directory is prepared, the next live run
    syncs again every directory the earlier attempt created (the missing ancestors of
    ``hb-oracle/`` and ``hb-oracle/``'s parent), not only the direct parent. No live AddOrder is
    sent until every one of them has synced successfully. Retries are separate ``main`` calls.
  * B2 (OD-047): replay counts the fill (``vol_exec``) of an acknowledged entry, found by its
    txid, even when the reply carries neither ``userref`` nor ``cl_ord_id``. The record is deleted
    only when the run is settled WITH that fill counted; otherwise it is kept and nothing is sent.
  * B3 (OD-048): before the flatten the recorder reads ClosedOrders and OpenOrders again and
    again until two consecutive passes agree (same children, same fills). When they do not agree
    within a fixed bound no flatten is sent and the advice says ``do not sell``.
  * B4 (OD-049): an OpenOrders reply without the ``open`` key, or whose ``open`` is not a dict, is
    an unconfirmed cleanup exactly like a failing OpenOrders read: no flatten after it, the advice
    has no ``sell <amount>`` text, says ``do not sell`` and prints the known fills.
"""

from __future__ import annotations

import errno
import importlib.util
import os
import stat
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

R6B_PATH = Path(__file__).resolve().parent / "test_record_private_round6b.py"
_spec = importlib.util.spec_from_file_location("record_private_round6b_tests_for_round6d", R6B_PATH)
assert _spec is not None and _spec.loader is not None
r6b = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r6b)
r6, r5, base, rp, Fake6, Fake6b = r6b.r6, r6b.r5, r6b.base, r6b.rp, r6b.Fake6, r6b.Fake6b

ENTRY, CLOSE, SELL = base.ENTRY, base.CLOSE, base.SELL
CHILD = r6.CHILD
Json = dict[str, Any]
MAX_CLOSED_READS = 60  # sanity bound: a "fixed bound" of read passes is far below this
CHURN_CHILDREN = 90  # more than any sane bound of passes


# ---------------------------------------------------------------------------- B1 (OD-046)


class _DirSyncs:
    """Spy on os.fsync of three directories the first run creates above ``hb-oracle/``.

    ``p``, ``q`` and ``state`` (``<root>/p/q/state``, the state home) do not exist before run 1;
    ``hb-oracle/`` is created inside ``state``. Every successful fsync of one of them is logged as
    ``(run, name, live AddOrders sent so far)``; ``fail_on`` makes fsyncs of that directory fail.
    """

    NAMES = ("p", "q", "state")

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        root = Path(os.environ["XDG_STATE_HOME"]).parent  # exists: made by the oracle conftest
        self.dirs = {
            "p": root / "p",
            "q": root / "p" / "q",
            "state": root / "p" / "q" / "state",
        }
        monkeypatch.setenv("XDG_STATE_HOME", str(self.dirs["state"]))
        self.run = 0
        self.fail_on: str | None = None
        self.fake: Fake6 | None = None
        self.log: list[tuple[int, str, int]] = []
        real = os.fsync

        def spy(fd: int) -> None:
            info = os.fstat(fd)
            name = self._name_of(info) if stat.S_ISDIR(info.st_mode) else None
            if name is not None and name == self.fail_on:
                raise OSError(errno.EIO, f"injected fsync failure of {name}")
            real(fd)
            if name is not None:
                adds = len(self.fake.add_snaps) if self.fake is not None else 0
                self.log.append((self.run, name, adds))

        monkeypatch.setattr(os, "fsync", spy)

    def _name_of(self, info: os.stat_result) -> str | None:
        for name, path in self.dirs.items():
            if path.exists() and path.stat().st_ino == info.st_ino:
                return name
        return None

    def attempt(self, fail_on: str | None) -> tuple[int, Fake6]:
        """One live ``main`` (a fresh fake each time); returns (exit code, the fake)."""
        self.run += 1
        self.fail_on = fail_on
        self.fake = Fake6()
        return base._live_main(self.fake), self.fake

    def synced_before_first_add(self, run: int) -> set[str]:
        return {name for r, name, adds in self.log if r == run and adds == 0}

    def synced(self, run: int) -> set[str]:
        return {name for r, name, _ in self.log if r == run}


@pytest.mark.parametrize("failing", _DirSyncs.NAMES)
def test_r6d_01a_a_retry_after_a_failed_fsync_syncs_every_created_directory_before_any_order(
    failing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-01a | owner-decision | OD-046 (refines OD-040).

    Run 1 creates ``p/q/state/hb-oracle`` and its fsync of one directory fails: nothing is sent.
    Run 2 (the retry, nothing fails) finds every directory already there, yet must sync p, q and
    state again (the earlier call created them) before its first live AddOrder.
    """
    base._sandbox(tmp_path, monkeypatch)
    spy = _DirSyncs(monkeypatch)
    code, first = spy.attempt(failing)
    assert code != 0
    assert r5._live_adds(first) == []
    assert spy.dirs["state"].is_dir(), "run 1 never created the state home"
    code, second = spy.attempt(None)
    assert code == 0
    assert second.add_snaps, "the retry sent no live AddOrder"
    assert spy.synced_before_first_add(2) >= set(_DirSyncs.NAMES), spy.log


def test_r6d_01b_no_live_order_is_sent_while_any_created_directory_is_still_unsynced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-01b | owner-decision | OD-046.

    Run 1 fails at ``p``; the retry fails at ``q``: it must send nothing either (p, q and state
    are not all synced yet). Run 3 succeeds: everything that no run synced successfully before
    is synced before its first live AddOrder, and every directory was synced at some point.
    """
    base._sandbox(tmp_path, monkeypatch)
    spy = _DirSyncs(monkeypatch)
    code, first = spy.attempt("p")
    assert code != 0
    assert r5._live_adds(first) == []
    code, second = spy.attempt("q")
    assert code != 0, "the retry went on although q could not be synced"
    assert r5._live_adds(second) == []
    code, third = spy.attempt(None)
    assert code == 0
    assert third.add_snaps
    missing = set(_DirSyncs.NAMES) - spy.synced(2)
    assert "q" in missing
    assert spy.synced_before_first_add(3) >= missing, spy.log


def test_r6d_01c_guard_a_first_run_without_any_failure_syncs_the_directories_before_the_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-01c | owner-decision | OD-046. GUARD: the happy path still syncs the new directories."""
    base._sandbox(tmp_path, monkeypatch)
    spy = _DirSyncs(monkeypatch)
    code, fake = spy.attempt(None)
    assert code == 0
    assert fake.add_snaps
    assert spy.synced_before_first_add(1) >= {"p", "q", "state"}, spy.log


# ---------------------------------------------------------------------------- B2 (OD-047)


def _anonymous_entry_run(first: Fake6, **earlier: Any) -> dict[str, Json]:  # noqa: ANN401
    """The earlier run as Kraken lists it, but its ENTRY reply carries no client identity."""
    orders = r6._earlier_run(first, **earlier)
    assert ENTRY in orders
    orders[ENTRY].pop("userref", None)
    orders[ENTRY].pop("cl_ord_id", None)
    return orders


def test_r6d_02a_an_acknowledged_entry_without_client_identity_keeps_its_fill_in_the_residual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-02a | owner-decision | OD-047 (refines OD-041).

    The record names the acknowledged txid ENTRY. Kraken answers its QueryOrders without
    userref and cl_ord_id; its fill is 0.0003 and nothing sold any of it. 0.0003 base is held:
    the record stays, nothing is sent.
    """
    first, kept = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = Fake6b(prior=_anonymous_entry_run(first, entry="0.0003"))
    assert base._live_main(second) != 0
    assert r5._live_adds(second) == []
    assert [p.name for p in r5._unresolved_files()] == kept


def test_r6d_02b_a_flatten_that_sold_only_part_of_an_anonymous_entry_keeps_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-02b | owner-decision | OD-047.

    Entry 0.0003 (no client identity), close 0.00005, flatten 0.00013: 0.00012 is still held,
    far above dust (ordermin 0.0001 or costmin 0.5): kept, nothing sent.
    """
    first, kept = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    prior = _anonymous_entry_run(first, entry="0.0003", close="0.00005", flatten="0.00013")
    second = Fake6b(prior=prior)
    assert base._live_main(second) != 0
    assert r5._live_adds(second) == []
    assert [p.name for p in r5._unresolved_files()] == kept


@pytest.mark.parametrize(
    "earlier",
    [
        pytest.param({"entry": "0.0003", "flatten": "0.0003"}, id="flatten-sold-it-all"),
        pytest.param(
            {"entry": "0.0003", "close": "0.00005", "flatten": "0.00025"}, id="close-and-flatten"
        ),
        pytest.param({"entry": "0.0003", "flatten": "0.00025"}, id="flatten-leaves-dust-0.00005"),
    ],
)
def test_r6d_02c_an_anonymous_entry_that_was_sold_in_full_is_settled_and_the_record_deleted(
    earlier: Json, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-02c | owner-decision | OD-047.

    The entry's fill counts (0.0003 held) and the sells in the same listing take it to <= dust
    (0.0003 - 0.0003, 0.0003 - 0.00005 - 0.00025, 0.0003 - 0.00025 = 0.00005 < ordermin): settled.
    Without the entry's fill the position would read as SHORT and the record would be kept.
    """
    first, _ = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = Fake6b(prior=_anonymous_entry_run(first, **earlier))
    assert base._live_main(second) == 0
    assert r5._unresolved_files() == []
    assert r5._live_adds(second)


def test_r6d_02d_guard_an_entry_with_its_identity_and_no_flatten_is_still_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R6D-02d | owner-decision | OD-047. GUARD (OD-036): the identified entry counted already."""
    first, kept = r6._first_run_leaving_a_record(tmp_path, monkeypatch)
    second = Fake6b(prior=r6._earlier_run(first, entry="0.0003"))
    assert base._live_main(second) != 0
    assert r5._live_adds(second) == []
    assert [p.name for p in r5._unresolved_files()] == kept


# ---------------------------------------------------------------------------- B3 (OD-048)


def _after_the_first_closed_then_open_pair(fake: Fake6) -> bool:
    """True once the cleanup read OpenOrders after its first ClosedOrders that followed the cancel
    of the released close: the moment a child can have filled between those two reads."""
    calls = fake.private_calls
    now = len(calls) - 1  # the ClosedOrders call being answered
    cancel = next(
        (i for i, (m, p) in enumerate(calls) if (m, p.get("txid")) == ("CancelOrder", CLOSE)),
        None,
    )
    if cancel is None:
        return False
    closed = next((i for i in range(cancel + 1, now + 1) if calls[i][0] == "ClosedOrders"), None)
    if closed is None:
        return False
    return any(calls[j][0] == "OpenOrders" for j in range(closed + 1, now))


def _late_child(fill_before: str | None, fill_after: str) -> Any:  # noqa: ANN401
    """A terminal child of the run, listed by ClosedOrders only (never open).

    It is invisible (`fill_before` None) or filled `fill_before` until the first OpenOrders read
    that follows the first post-cancel ClosedOrders read; from then on it reads `fill_after`.
    """
    inner = r6._child(fill_after, "closed", refid=None)

    def factory(fake: Fake6) -> Json | None:
        info = inner(fake)
        if info is None:
            return None
        if _after_the_first_closed_then_open_pair(fake):
            return info
        if fill_before is None:
            return None
        return {**info, "vol_exec": fill_before}

    return factory


def test_r6d_03a_a_child_that_fills_between_the_closed_and_the_open_read_is_counted() -> None:
    """R6D-03a | owner-decision | OD-048 (refines OD-042).

    The child (the run's userref, sells 0.00012) is in neither the ClosedOrders read nor the
    OpenOrders read that follow the cancel of the close. One more pass shows it terminal. Held
    = 0.0003 - 0.00005 (CLOSE) - 0.00012 = 0.00013: the flatten sells exactly that, never 0.00025.
    """
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        extra_closed={CHILD: _late_child(None, "0.00012")},
    )
    run, exc = r6b._try(fake)
    assert r6b._sells(fake) == [Decimal("0.00013")]
    assert exc is None
    assert run.sell_done is True


def test_r6d_03b_a_fill_that_changes_between_two_passes_is_read_again_before_the_flatten() -> None:
    """R6D-03b | owner-decision | OD-048: "no fill change" between two consecutive passes.

    The child is listed from the first read on but shows 0.00004 until the closed/open window,
    then 0.00012. Two passes only agree once the fill is the later one: 0.00013 is flattened.
    """
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        extra_closed={CHILD: _late_child("0.00004", "0.00012")},
    )
    run, exc = r6b._try(fake)
    assert r6b._sells(fake) == [Decimal("0.00013")]
    assert exc is None
    assert run.sell_done is True


def test_r6d_03c_the_flatten_follows_at_least_two_full_read_passes() -> None:
    """R6D-03c | owner-decision | OD-048: "until two consecutive passes agree" needs two passes.

    Nothing changes, so two passes agree; but there are two of them: ClosedOrders and
    OpenOrders are each read at least twice between the cancel of the close and the flatten.
    """
    fake = Fake6(entry_vol_exec="0.0003", close_fill="0.00005")
    run, exc = r6b._try(fake)
    assert exc is None
    assert run.sell_done is True
    calls = fake.private_calls
    cancel = next(
        i for i, (m, p) in enumerate(calls) if (m, p.get("txid")) == ("CancelOrder", CLOSE)
    )
    flatten = next(
        i
        for i, (m, p) in enumerate(calls)
        if m == "AddOrder" and p.get("type") == "sell" and p.get("validate") != "true"
    )
    between = [m for m, _ in calls[cancel + 1 : flatten]]
    assert between.count("ClosedOrders") >= 2, between
    assert between.count("OpenOrders") >= 2, between


def _churn() -> dict[str, Any]:
    """CHURN_CHILDREN terminal children of the run; the k-th turns up with the k-th ClosedOrders
    read, so every new pass lists one more child than the one before: it never settles."""
    out: dict[str, Any] = {}
    for k in range(1, CHURN_CHILDREN + 1):
        inner = r6._child("0.00000001", "closed", refid=None)

        def factory(fake: Fake6, inner: Any = inner, k: int = k) -> Json | None:  # noqa: ANN401
            return inner(fake) if fake.counts.get("ClosedOrders", 0) >= k else None

        out[f"OCH{k:03d}-CHURN-CH{k:04d}"] = factory
    return out


def test_r6d_03d_passes_that_never_agree_send_no_flatten_and_say_do_not_sell(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6D-03d | owner-decision | OD-048: a fixed bound, then "do not sell" and no flatten."""
    fake = Fake6(entry_vol_exec="0.0003", close_fill="0.00005", extra_closed=_churn())
    _, exc = r6b._try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    assert r6b._sells(fake) == []
    assert fake.counts.get("ClosedOrders", 0) <= MAX_CLOSED_READS, "no fixed bound on the passes"
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err  # the known entry fill


def test_r6d_03e_guard_a_stable_late_child_is_still_cancelled_and_never_oversold() -> None:
    """R6D-03e | owner-decision | OD-048. GUARD: an OPEN child seen from the start is cancelled.

    OD-037 / OD-042: the open child (sells 0.00012 before its cancel) counts, held 0.00013.
    """
    fake = Fake6(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        extra_open={CHILD: r6._child("0.00012", "open", refid=None)},
    )
    run, exc = r6b._try(fake)
    assert r6b._sells(fake) == [Decimal("0.00013")]
    assert CHILD in base._cancels(fake)
    assert exc is None
    assert run.sell_done is True


# ---------------------------------------------------------------------------- B4 (OD-049)


class FakeOpenReply(Fake6):
    """Fake6 whose OpenOrders answers ``reply`` instead of ``{"open": {...}}``.

    ``from_adds``: only once that many AddOrder calls were made (probe included); ``from_call``:
    only from that OpenOrders call number on. Either condition alone arms it.
    """

    def __init__(
        self,
        reply: Any,  # noqa: ANN401
        *,
        from_adds: int = 0,
        from_call: int = 1,
        **opts: Any,  # noqa: ANN401
    ) -> None:
        super().__init__(**opts)
        self.bad_reply = reply
        self.from_adds = from_adds
        self.from_call = from_call

    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        out = super().private(method, params)
        if (
            method == "OpenOrders"
            and self.counts.get("AddOrder", 0) >= self.from_adds
            and self.counts.get("OpenOrders", 0) >= self.from_call
        ):
            return self.bad_reply  # type: ignore[no-any-return]
        return out


_NOT_A_CLEAN_REPLY = [
    # RED on v10.1: a reply without the `open` key still counts as clean
    pytest.param({}, id="empty-reply"),
    pytest.param({"count": 0}, id="no-open-key"),
    # GUARD on v10.1: a non-dict `open` is already unconfirmed; the fix must keep it so
    pytest.param({"open": None}, id="open-null-GUARD"),
    pytest.param({"open": []}, id="open-list-GUARD"),
    pytest.param({"open": "none"}, id="open-text-GUARD"),
    pytest.param({"open": 0}, id="open-number-GUARD"),
]


@pytest.mark.parametrize("reply", _NOT_A_CLEAN_REPLY)
def test_r6d_04a_no_sell_instruction_when_open_orders_is_malformed_after_a_flatten(
    reply: Any,  # noqa: ANN401
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6D-04a | owner-decision | OD-049 (refines OD-043).

    The flatten executed only 0.00015 of 0.00025, then every OpenOrders reply is malformed: an
    unseen open child may still sell, so the advice must not say "sell 0.0001". Known: entry
    0.0003.
    """
    fake = FakeOpenReply(
        reply,
        from_adds=3,
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        flatten_override="0.00015",
    )
    run, exc = r6b._try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    assert run.cleaned is False
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err


@pytest.mark.parametrize("reply", _NOT_A_CLEAN_REPLY)
def test_r6d_04b_a_malformed_open_orders_reply_before_the_flatten_stops_the_run_like_a_failure(
    reply: Any,  # noqa: ANN401
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6D-04b | owner-decision | OD-049.

    From its second call on every OpenOrders reply is malformed: the close was cancelled (it
    sold 0.00005) but nothing confirms that no other order is open. As for a failing read
    (R6B-04b) no flatten is sent and there is no "sell 0.00025".
    """
    fake = FakeOpenReply(reply, from_call=2, entry_vol_exec="0.0003", close_fill="0.00005")
    run, exc = r6b._try(fake)
    err = capsys.readouterr().err
    assert exc is not None
    assert run.cleaned is False
    assert r6b._sells(fake) == []
    r5._no_sell_instruction(err)
    assert base._sell_advice(err) == []
    assert "0.0003" in err


def test_r6d_04c_guard_an_empty_open_dict_is_a_clean_reply_and_the_leftover_is_named(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R6D-04c | owner-decision | OD-049. GUARD: ``{"open": {}}`` is a valid, empty listing.

    The flatten executed 0.00015 of 0.00025 and every later OpenOrders says nothing is open: the
    advice names 0.0003 - 0.00005 - 0.00015 = 0.0001.
    """
    fake = FakeOpenReply(
        {"open": {}},
        from_adds=3,
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        flatten_override="0.00015",
    )
    run, _ = r6b._try(fake)
    assert run.cleaned is True
    assert base._sell_advice(capsys.readouterr().err) == [Decimal("0.0001")]
