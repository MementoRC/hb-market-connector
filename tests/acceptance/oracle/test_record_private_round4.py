"""Red tests for Codex review round 4 of the oracle recorders (PR #388).

Covers the 12 partly fixed round-3 items (1, 2, 3, 4, 6, 7, 8, 10, 11, 12, 13 and 14) and the six
new findings (N1-N6). Item 13 (record_public) and the index half of item 14 live in
test_record_public_tool.py. Test names carry the item: ``test_r4_<item>_...``.

Owner decisions behind the round-4 rows (decisions.md): N1 = OD-008, N2 = OD-009, N3 = OD-010,
item 3b = OD-011, item 8 = OD-012, item 10 = OD-013, item 11 = OD-014, item 13 (public
writer) = OD-015. Each section header below repeats its id. Round 5 (test_record_private_round5.py)
builds on these fakes.

The module reuses the round-3 fakes (``Fake3``) and extends them with a few knobs (``Fake4``).
No network, no keys, no live orders. Tests marked GUARD pass on the current code: they pin a
behaviour the fixes must not lose (they close a coverage gap named in the review).

Interfaces the tests rely on (the implementation must provide them):
  * ``rp.account_lock_path(key)``: a fixed per-user path ``<XDG_STATE_HOME or ~/.local/state>/
    hb-oracle/...`` that does NOT depend on TMPDIR; ``run_lock(key)`` refuses a symlink or a file
    owned by another uid with RuntimeError or OSError; ``main`` turns that into a refusal.
  * ``main`` uses virtual time ONLY when the caller passes ``sleep``/``clock`` explicitly (for
    instance ``rp.virtual_time()``); it is never inferred from the transport (type or injection).
    A falsey injected fake is still used. ``main`` hands its timing to
    ``run_live(t, pair, plan, red, sleep, clock)``.
  * a Ticker without an ``a`` (ask) field refuses live and stops cycle B.
  * the cleanup scan keeps going after a transient OpenOrders failure, and also runs after a
    successful run.
  * historical orders are bounded by the run start time (``opentm``) and by ``descr.pair``.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import signal
import stat
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

R3_PATH = Path(__file__).resolve().parent / "test_record_private_round3.py"
_spec = importlib.util.spec_from_file_location("record_private_round3_tests_for_round4", R3_PATH)
assert _spec is not None and _spec.loader is not None
r3 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r3)
base, rp, Fake3 = r3.base, r3.rp, r3.Fake3

ENTRY, CLOSE, SELL = base.ENTRY, base.CLOSE, base.SELL
ENTRY_B, CLOSE_X = base.ENTRY_B, base.CLOSE_X
SELLX = r3.SELLX
NONCE = r3.NONCE
OLD = "OOOOOO-00000-OOOOOO"  # a historical order of an earlier recording
_UNSET = object()
Json = dict[str, Any]


def _old_buy(**over: Any) -> Json:  # noqa: ANN401
    """A closed buy of an earlier run: same userref -17, the same pair, long ago."""
    info: Json = {
        "status": "closed",
        "vol": "0.0005",
        "vol_exec": "0.0005",
        "userref": -17,
        "opentm": 1.7e9,
        "closetm": 1.7e9,
        "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "market"},
    }
    info.update(over)
    return info


class Fake4(Fake3):
    """Fake3 plus the round-4 knobs; unknown knobs are still rejected by the base class."""

    def __init__(
        self,
        *,
        ticker_before: Any = None,  # noqa: ANN401  callable(info) edits the Ticker before an entry
        ticker_after: Any = None,  # noqa: ANN401  ... and after the first live AddOrder
        sibling_after_s: float | None = None,
        terminal_close: str | None = None,
        empty_query: set[str] | None = None,
        flatten_override: str | None = None,
        sellx_closed: bool = False,
        old_closed: list[tuple[str, Json]] | None = None,
        entry_txid_reply: Any = _UNSET,  # noqa: ANN401
        **opts: Any,  # noqa: ANN401
    ) -> None:
        super().__init__(**opts)
        self.ticker_before = ticker_before
        self.ticker_after = ticker_after
        self.sibling_after_s = sibling_after_s  # CLOSE_X only becomes visible at this virtual time
        self.terminal_close = terminal_close  # a refid-only close already terminal (vol_exec)
        self.empty_query = empty_query or set()  # QueryOrders answers {} for these txids
        self.flatten_override = flatten_override  # SELL reports vol == vol_exec == this
        self.sellx_closed = sellx_closed  # ClosedOrders also lists SELLX (flatten_split leg 2)
        self.old_closed = old_closed or []
        self.entry_txid_reply = entry_txid_reply  # replaces the txid field of the first reply

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        out = super().public(method, params)
        if method == "Ticker":
            (info,) = out.values()
            edit = self.ticker_after if self._live_adds() >= 1 else self.ticker_before
            if edit is not None:
                edit(info)
        return out

    def _add_order(self, params: dict[str, str]) -> dict[str, Any]:
        reply = super()._add_order(params)
        if self.entry_txid_reply is not _UNSET and reply.get("txid") == [ENTRY]:
            reply = {**reply, "txid": self.entry_txid_reply}  # the order IS placed
        return reply

    def _flatten_info(self, txid: str) -> dict[str, Any]:
        info = super()._flatten_info(txid)
        if self.flatten_split and txid == SELL:
            info.update({"vol": "0.00006", "vol_exec": "0.00006"})
        if self.flatten_override is not None and txid == SELL:
            info.update({"vol": self.flatten_override, "vol_exec": self.flatten_override})
        return info

    def _terminal_close_info(self) -> dict[str, Any]:
        assert self.terminal_close is not None
        status = "closed" if Decimal(self.terminal_close) >= Decimal("0.0001") else "canceled"
        return {
            "status": status,
            "vol": "0.0001",
            "vol_exec": self.terminal_close,
            "refid": ENTRY,  # refid only: no userref, no cl_ord_id
            "opentm": time.time(),
            "descr": self._descr(
                {"pair": "XBTUSD", "type": "sell", "ordertype": "limit", "price": "150000.0"}
            ),
        }

    def _query_orders(self, txid: str) -> dict[str, Any]:
        resolved = next((t for t, s in self.sent.items() if s.get("cl_ord_id") == txid), txid)
        if resolved in self.empty_query:
            return {}
        if self.terminal_close is not None and resolved == CLOSE:
            return {CLOSE: self._terminal_close_info()}
        return super()._query_orders(txid)

    def _open_orders(self) -> dict[str, Any]:
        out = super()._open_orders()
        if self.terminal_close is not None:
            out.pop(CLOSE, None)  # already terminal: it is only in ClosedOrders
        if self.sibling_after_s is not None and self.vt["now"] < self.sibling_after_s:
            out.pop(CLOSE_X, None)
        return out

    def _closed_history(self, params: dict[str, str]) -> dict[str, Any]:
        """Old orders first, then this run's; userref and cl_ord_id filter like Kraken does."""
        history: dict[str, Any] = {t: dict(i) for t, i in self.old_closed}
        plain = {k: v for k, v in params.items() if k not in ("userref", "cl_ord_id")}
        for txid, info in super()._closed_history(plain).items():
            history[txid] = {"opentm": time.time(), **info}
        if self.terminal_close is not None and ENTRY in self.sent:
            history[CLOSE] = self._terminal_close_info()
        if self.sellx_closed and SELL in self.sent:
            history[SELLX] = {
                "status": "closed",
                "vol": "0.00004",
                "vol_exec": "0.00004",
                "cl_ord_id": self.sent[SELL]["cl_ord_id"],
                "opentm": time.time(),
                "descr": self._descr({"pair": "XBTUSD", "type": "sell", "ordertype": "market"}),
            }
        if "userref" in params:
            history = {
                t: o for t, o in history.items() if str(o.get("userref")) == params["userref"]
            }
        if "cl_ord_id" in params:
            history = {
                t: o for t, o in history.items() if o.get("cl_ord_id") == params["cl_ord_id"]
            }
        return history


class _FalseyFake(Fake4):
    def __bool__(self) -> bool:
        return False


def _try(
    fake: Fake3,
    sleep: Any = None,  # noqa: ANN401
    clock: Any = None,  # noqa: ANN401
) -> tuple[Any, BaseException | None]:
    """run_live without expecting a failure: (the Run, the exception or None)."""
    if sleep is None or clock is None:
        _, sleep, clock = r3._vt()
    plan = rp.build_plan(fake, "XBTUSD")
    try:
        run = rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=sleep, clock=clock)
    except Exception as exc:  # noqa: BLE001
        return getattr(exc, "run", None), exc
    return run, None


def _entries_b(fake: Fake3) -> list[dict[str, str]]:
    return [
        p
        for p in base._adds(fake)
        if "close[ordertype]" in p and "userref" not in p and p.get("validate") != "true"
    ]


# ---------------------------------------------------------------------------- item 1


def test_r4_01_sigterm_right_after_the_handler_install_never_leaves_it_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM lands between signal.signal() and the restoring try: the old handler must be back."""

    def sentinel(_signum: int, _frame: Any) -> None:  # noqa: ANN401
        return None

    real_signal = signal.signal
    previous = real_signal(signal.SIGTERM, sentinel)
    fired = {"n": 0}

    def racing(signum: int, handler: Any) -> Any:  # noqa: ANN401
        old = real_signal(signum, handler)
        if signum == signal.SIGTERM and handler is not sentinel and not fired["n"]:
            fired["n"] += 1
            os.kill(os.getpid(), signal.SIGTERM)  # delivered right after the install
        return old

    monkeypatch.setattr(signal, "signal", racing)
    try:
        with contextlib.suppress(KeyboardInterrupt), rp.sigterm_raises():
            pass
        monkeypatch.setattr(signal, "signal", real_signal)
        restored = signal.getsignal(signal.SIGTERM)
    finally:
        real_signal(signal.SIGTERM, previous)
    assert fired["n"] == 1
    assert restored is sentinel, "the recorder's SIGTERM handler outlived the run"


# ---------------------------------------------------------------------------- item 2


@pytest.mark.parametrize(
    ("entry_fill", "close_fill", "expected"),
    [("0.0001", "0.0001", []), ("0.0003", "0.00012", [Decimal("0.00018")])],
    ids=["close-filled-all", "close-canceled-after-a-partial-fill"],
)
def test_r4_02_an_already_terminal_refid_only_close_is_found_in_closed_orders(
    entry_fill: str,
    close_fill: str,
    expected: list[Decimal],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Lost entry reply; the released close (refid only) is already terminal: not in OpenOrders."""
    fake = Fake4(
        closed_includes_entries=True,
        entry_vol_exec=entry_fill,
        terminal_close=close_fill,
        close_has_userref=False,
        close_inherits_cl_ord_id=False,
        lose_reply=(2, TimeoutError("timed out")),
    )
    r3._go(fake, TimeoutError)
    err = capsys.readouterr().err
    assert "check whether the released close filled" not in err  # its fill must be known
    assert "sell the filled volume" not in err
    assert base._sell_advice(err) == expected


# ---------------------------------------------------------------------------- item 3 (3b: OD-011)


def test_r4_03a_a_sibling_released_after_the_settle_window_is_cancelled_on_success() -> None:
    """CLOSE_X appears 6 virtual seconds in, long after the settle loop; success must still look."""
    state, sleep, clock = r3._vt()
    fake = Fake4(vt=state, extra_close_fill="0", sibling_after_s=6.0)
    run, _ = _try(fake, sleep, clock)
    assert CLOSE_X in base._cancels(fake)
    assert run is not None


def test_r4_03b_a_late_sibling_that_filled_after_the_flatten_makes_the_run_incomplete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The late close sold 0.00004 on top of the full flatten: the account may be short."""
    state, sleep, clock = r3._vt()
    fake = Fake4(vt=state, extra_close_fill="0.00004", sibling_after_s=6.0)
    run, _ = _try(fake, sleep, clock)
    assert CLOSE_X in base._cancels(fake)
    assert run.sell_done is False
    assert "DID NOT COMPLETE" in capsys.readouterr().err


# ---------------------------------------------------------------------------- item 4


def _open_orders_hook(fail_when: Any) -> Any:  # noqa: ANN401
    seen = {"open": 0}

    def hook(method: str) -> None:
        if method == "OpenOrders":
            seen["open"] += 1
            if fail_when(seen["open"]):
                raise base._api("OpenOrders", ["EService:Unavailable"])

    return hook


def test_r4_04a_one_transient_open_orders_failure_does_not_end_the_cleanup_scan() -> None:
    fake = Fake3(
        closes_visible=True,
        fail_on="QueryOrders",
        on_private=_open_orders_hook(lambda n: n == 1),  # the cleanup's first scan fails once
    )
    r3._go(fake, rp.ApiError)
    assert CLOSE in base._cancels(fake)


def test_r4_04b_a_failing_open_orders_is_retried_but_the_cleanup_still_ends() -> None:
    fake = Fake3(
        closes_visible=True,
        fail_on="QueryOrders",
        on_private=_open_orders_hook(lambda _n: True),  # every scan fails
    )
    r3._go(fake, rp.ApiError)
    assert 2 <= fake.counts["OpenOrders"] <= 60  # retried, and bounded


# ---------------------------------------------------------------------------- item 6


def test_r4_06a_an_empty_query_for_a_known_flatten_txid_falls_back_to_closed_orders(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = Fake4(empty_query={SELL})
    _, run = r3._go(fake, Exception)
    cycle = run.cycles["a_"]
    assert cycle.flatten_exec == Decimal("0.0001")  # learned from ClosedOrders
    assert len(base._sells(fake)) == 1
    assert base._sell_advice(capsys.readouterr().err) == []


def test_r4_06b_a_partial_lookup_by_known_txids_falls_back_for_the_missing_one() -> None:
    """The reply carried [SELL, SELLX]; QueryOrders knows SELL only. SELLX sits in ClosedOrders."""
    fake = Fake4(flatten_split=True, empty_query={SELLX}, sellx_closed=True)
    _, run = r3._go(fake, Exception)
    cycle = run.cycles["a_"]
    assert cycle.flatten_exec == Decimal("0.0001")  # 0.00006 + 0.00004, not 0.00006
    assert cycle.flat is True


def test_r4_06c_the_closed_orders_flatten_lookup_sends_the_cl_ord_id_filter() -> None:
    fake = Fake4(query_by_client_id="empty", lose_reply=(3, TimeoutError("timed out")))
    r3._go(fake, TimeoutError)
    (flatten_id,) = [p["cl_ord_id"] for p in base._adds(fake) if p.get("type") == "sell"]
    closed = [p for m, p in fake.private_calls if m == "ClosedOrders"]
    assert closed
    assert any(p.get("cl_ord_id") == flatten_id for p in closed)


def test_r4_06d_the_closed_orders_entry_lookup_of_cycle_b_sends_the_cl_ord_id_filter() -> None:
    fake = Fake4(
        accept_cl_ord_id_close=True,
        closed_includes_entries=True,
        lose_reply=(4, TimeoutError("timed out")),
    )
    r3._go(fake, TimeoutError)
    (entry_id,) = [p["cl_ord_id"] for p in _entries_b(fake)]
    closed = [p for m, p in fake.private_calls if m == "ClosedOrders"]
    assert any(p.get("cl_ord_id") == entry_id for p in closed)


# ---------------------------------------------------------------------------- item 7


def test_r4_07a_a_flatten_that_sold_less_than_requested_is_not_complete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Requested 0.0001; the order reports vol == vol_exec == 0.00008, closed (Codex repro)."""
    fake = Fake4(flatten_override="0.00008")
    run, _ = _try(fake)
    assert run.sell_done is False
    assert "DID NOT COMPLETE" in capsys.readouterr().err


def test_r4_07b_a_closed_flatten_found_after_a_lost_reply_is_checked_against_the_request() -> None:
    fake = Fake4(
        query_by_client_id="empty",
        lose_reply=(3, TimeoutError("timed out")),
        flatten_override="0.00008",
    )
    _, run = r3._go(fake, TimeoutError)
    cycle = run.cycles["a_"]
    assert cycle.flatten_exec == Decimal("0.00008")
    assert cycle.flat is False  # 0.0001 was requested


# ---------------------------------------------------------------------------- item 8 (OD-012)


_ABSENT = object()  # the Ticker has no `a` field at all


def _set_ask(value: Any) -> Any:  # noqa: ANN401
    def edit(info: Json) -> None:
        if value is _ABSENT:
            info.pop("a", None)
        else:
            info["a"] = value

    return edit


def test_r4_08a_guard_the_cycle_b_recheck_follows_the_ask_not_the_last_trade() -> None:
    """GUARD (green today): only the ask moves above the cap; the last trade stays at 100000."""
    fake = Fake4(accept_cl_ord_id_close=True, ticker_after=_set_ask(["101000.0", "1", "1"]))
    run, _ = _try(fake)
    assert _entries_b(fake) == []
    assert run.sell_done is False


@pytest.mark.parametrize(
    "ask",
    [_ABSENT, [], [""], ["0", "1", "1"], ["-5", "1", "1"]],
    ids=["no-a-field", "empty-list", "empty-string", "zero", "negative"],
)
def test_r4_08b_a_missing_or_unusable_ask_refuses_live_instead_of_using_the_last_trade(
    ask: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake4(ticker_before=lambda info: _set_ask(ask)(info))
    assert base._live_main(fake) != 0
    assert fake.private_calls == []


@pytest.mark.parametrize("ask", [_ABSENT, [""]], ids=["no-a-field", "empty-string"])
def test_r4_08c_a_missing_or_unusable_ask_before_cycle_b_stops_it(ask: Any) -> None:  # noqa: ANN401
    fake = Fake4(accept_cl_ord_id_close=True, ticker_after=_set_ask(ask))
    run, _ = _try(fake)
    assert _entries_b(fake) == []  # a market buy with an unknown fill price is never sent
    assert run.sell_done is False


# ---------------------------------------------------------------------------- item 10 (OD-013)


def test_r4_10a_a_positive_residual_that_rounds_to_zero_is_not_marked_flat(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Entry 0.0001, close sold 0.000099999995: 5e-9 BTC is left, below the 1e-8 lot quantum."""
    fake = Fake4(close_fill="0.000099999995")
    run, _ = _try(fake)
    err = capsys.readouterr().err
    assert base._sells(fake) == []  # it cannot be sold
    assert run.sell_done is False  # but it is not flat either
    assert "DID NOT COMPLETE" in err
    assert "nothing to flatten" not in err


def test_r4_10b_guard_a_residual_under_costmin_but_over_ordermin_is_dust(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GUARD (green today): last 1000, costmin 0.5 USD. 0.0003 BTC >= ordermin, but = 0.3 USD."""
    fake = Fake4(last_prices=["1000.0"], entry_vol_exec="0.0005", close_fill="0.0002")
    run, _ = _try(fake)
    err = capsys.readouterr().err
    assert base._sells(fake) == []
    assert run.sell_done is False
    assert base._sell_advice(err) == []
    assert "minimum" in err.lower()
    assert "0.0003" in err


# ---------------------------------------------------------------------------- item 11 (OD-014)


def _point_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    directory = tmp_path / name
    directory.mkdir(exist_ok=True)
    monkeypatch.setenv("TMPDIR", str(directory))
    monkeypatch.setattr(rp.tempfile, "tempdir", None)  # forget the cached temp dir
    return directory


def test_r4_11a_the_account_lock_path_does_not_depend_on_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_dir = _point_tmpdir(tmp_path, monkeypatch, "tmp-one")
    first = rp.account_lock_path(base.KEY)
    _point_tmpdir(tmp_path, monkeypatch, "tmp-two")
    second = rp.account_lock_path(base.KEY)
    assert first == second
    assert not str(first).startswith(str(first_dir))
    assert rp.account_lock_path("another-key") != first  # still one lock per key


def test_r4_11b_the_account_lock_lives_in_a_private_dir_under_the_xdg_state_dir() -> None:
    state = Path(os.environ["XDG_STATE_HOME"])  # set by the oracle conftest
    path = rp.account_lock_path(base.KEY)
    assert state in path.parents
    with rp.run_lock(base.KEY):
        assert path.exists()
    assert stat.S_IMODE(path.parent.stat().st_mode) & 0o077 == 0  # owner only


def test_r4_11c_without_xdg_state_home_the_lock_is_under_home_local_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = Path(os.environ["HOME"])
    monkeypatch.delenv("XDG_STATE_HOME")
    assert home / ".local" / "state" in rp.account_lock_path(base.KEY).parents


def test_r4_11d_a_symlinked_lock_file_is_refused_and_its_target_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_tmpdir(tmp_path, monkeypatch, "tmp-one")  # confines the old (tmp) location too
    path = rp.account_lock_path(base.KEY)
    path.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    victim.chmod(0o644)
    path.symlink_to(victim)
    with pytest.raises((RuntimeError, OSError)), rp.run_lock(base.KEY):
        pass
    assert victim.read_text(encoding="utf-8") == "keep"
    assert stat.S_IMODE(victim.stat().st_mode) == 0o644


def test_r4_11e_a_lock_file_owned_by_another_uid_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_tmpdir(tmp_path, monkeypatch, "tmp-one")
    path = rp.account_lock_path(base.KEY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    other = os.stat(path).st_uid + 1
    monkeypatch.setattr(os, "geteuid", lambda: other)
    monkeypatch.setattr(os, "getuid", lambda: other)
    with pytest.raises((RuntimeError, OSError)), rp.run_lock(base.KEY):
        pass


def test_r4_11f_main_refuses_instead_of_crashing_on_a_symlinked_account_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    _point_tmpdir(tmp_path, monkeypatch, "tmp-one")
    path = rp.account_lock_path(base.KEY)
    path.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "victim").write_text("keep", encoding="utf-8")
    path.symlink_to(tmp_path / "victim")
    fake = Fake4()
    try:
        code = base._live_main(fake)
    except (RuntimeError, OSError) as exc:
        pytest.fail(f"main must refuse, not crash: {type(exc).__name__}")
    assert code != 0
    assert fake.private_calls == []  # nothing was sent


# ---------------------------------------------------------------------------- item 12


@pytest.mark.parametrize(
    "text",
    [f"EAPI:Invalid nonce.{NONCE}", f"EAPI:Invalid nonce.{NONCE} (retry)", f"a..{NONCE}"],
    ids=["dot-prefixed", "dot-prefixed-in-a-sentence", "double-dot"],
)
def test_r4_12a_a_dot_prefixed_nonce_is_scrubbed_but_decimals_are_kept(text: str) -> None:
    red = rp.Redactor()
    assert NONCE not in rp.scrub_text(text, red)
    for kept in ("vol 0.00010000", "price 100000.1", "x 1.2345678901234567"):
        assert rp.scrub_text(kept, red) == kept  # a digit before the dot: a decimal, not a nonce


def test_r4_12b_numeric_json_values_that_look_like_a_nonce_are_scrubbed() -> None:
    red = rp.Redactor()
    number = int(NONCE)
    assert rp.scrub_value(number, red) != number
    assert rp.scrub_value(float(number), red) != float(number)
    for kept in (-17, 5, 0.0001, 1700000000, True, None):
        assert rp.scrub_value(kept, red) == kept
    descr = rp.redact_descr({"leverage": number, "pair": "XBTUSD"}, red)
    order = rp.redact_order({"userref": number, "vol": "0.0001"}, red)
    assert NONCE not in json.dumps([descr, order])


@pytest.mark.parametrize(
    ("key", "value"),
    [("order", f"buy 0.0001 XBTUSD @ market nonce.{NONCE}"), ("leverage", int(NONCE))],
    ids=["dot-prefixed-text", "numeric"],
)
def test_r4_12c_a_nonce_echoed_in_recorded_order_data_never_reaches_the_fixture(
    key: str, value: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-vacuous: the echoed field IS recorded (the key must be in the fixture)."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake4(extra_descr={key: value})
    assert base._live_main(fake) == 0
    text = base._written(rp.PRIVATE_DIR).read_text(encoding="utf-8")
    assert f'"{key}"' in text
    assert NONCE not in text


def test_r4_12d_a_dot_prefixed_nonce_echoed_in_a_failure_never_reaches_the_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake3(fail_on="QueryOrders", fail_leak=f"nonce.{NONCE}")
    assert base._live_main(fake) != 0
    captured = capsys.readouterr()
    assert "LIVE RUN FAILED" in captured.err
    assert NONCE not in captured.out + captured.err


# ---------------------------------------------------------------------------- item 14


def _fsync_events(monkeypatch: pytest.MonkeyPatch, *names: str) -> list[str]:
    events: list[str] = []
    real_fsync = os.fsync

    def fsync_spy(fd: int) -> None:
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync_spy)
    for name in names:
        real = getattr(os, name)

        def spy(*args: Any, _real: Any = real, _name: str = name, **kwargs: Any) -> Any:  # noqa: ANN401
            events.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(os, name, spy)
    return events


def test_r4_14a_the_fcntl_free_fixture_writer_still_syncs_the_directory_after_the_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    run, red = base._live(base._accepting())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    module = base._load_rp_without_fcntl(monkeypatch)
    assert module.fcntl is None
    private = tmp_path / "nofcntl"
    private.mkdir()
    monkeypatch.setattr(module, "PRIVATE_DIR", private)
    events = _fsync_events(monkeypatch, "link")
    module.write_fixture(fixture, red, base.KEY, base.SECRET, "2026-12-05")
    assert "link" in events
    last_dir_sync = max((i for i, e in enumerate(events) if e == "fsync-dir"), default=-1)
    assert last_dir_sync > events.index("link")


# ---------------------------------------------------------------------------- N1 (OD-008)


@pytest.mark.parametrize(
    "stale",
    ["old", "other-pair"],
    ids=["old-run-time", "other-pair"],
)
def test_r4_n1_a_historical_userref_buy_is_not_taken_for_the_lost_entry(stale: str) -> None:
    """ClosedOrders lists an old buy with userref -17 first; the real entry only shows up later."""
    if stale == "old":
        old = _old_buy()
    else:
        pair = {"pair": "ETHUSD", "type": "buy", "ordertype": "market"}
        old = _old_buy(opentm=time.time() + 5, descr=pair)
    state, sleep, clock = r3._vt()
    fake = Fake4(
        vt=state,
        closes_visible=True,
        closed_includes_entries=True,
        lose_reply=(2, TimeoutError("timed out")),
        delayed_entry_s=6.0,
        old_closed=[(OLD, old)],
    )
    _, run = r3._go(fake, TimeoutError, sleep, clock)
    cycle = run.cycles["a_"]
    assert OLD not in cycle.entries
    assert ENTRY in cycle.entries
    assert cycle.entry_exec == Decimal("0.0001")  # not the old order's 0.0005


# ---------------------------------------------------------------------------- N2 (OD-009)


def test_r4_n2_advice_after_a_late_close_fill_uses_the_residual_that_is_really_left(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Entry 0.0005; the flatten sold 0.00025; a late sibling close had sold 0.00012 (Codex repro).

    0.0005 - 0.00012 - 0.00025 = 0.00013 is left, not 0.00025.
    """
    state, sleep, clock = r3._vt()
    fake = Fake4(
        vt=state,
        entry_vol_exec="0.0005",
        extra_close_fill="0.00012",
        sibling_after_s=10.0,
        flatten_status="open",
        flatten_vol_exec="0.00025",
    )
    r3._go(fake, RuntimeError, sleep, clock)
    err = capsys.readouterr().err
    assert CLOSE_X in base._cancels(fake)
    assert base._sell_advice(err) == [Decimal("0.00013")]


# ---------------------------------------------------------------------------- N3 (OD-010)


class _Stop(Exception):  # noqa: N818
    pass


class _OfflineTransport(rp.Transport):
    """A real Transport (same class) whose HTTP is replaced by a fake: never any network."""

    def __init__(self, fake: Fake3) -> None:
        super().__init__("k", "s")
        self.fake = fake

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        return self.fake.public(method, params)

    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        return self.fake.private(method, params)


def _timing_given_to_run_live(
    monkeypatch: pytest.MonkeyPatch,
    transport: Any,
    **kwargs: Any,  # noqa: ANN401
) -> list[tuple[Any, Any]]:
    seen: list[tuple[Any, Any]] = []

    def spy(
        _t: Any,  # noqa: ANN401
        _pair: str,
        _plan: Json,
        _red: Any,  # noqa: ANN401
        sleep: Any = None,  # noqa: ANN401
        clock: Any = None,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        seen.append((sleep, clock))
        raise _Stop

    monkeypatch.setattr(rp, "run_live", spy)
    rp.main(  # raw main: NO helper may add virtual time here
        ["--pair", "XBTUSD", "--live"],
        transport=transport,
        input_fn=lambda _: "RECORD LIVE",
        env=base.LIVE_ENV,
        **kwargs,
    )
    return seen


def test_r4_n3a_a_real_transport_injected_into_main_gets_real_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    seen = _timing_given_to_run_live(monkeypatch, _OfflineTransport(Fake4()))
    assert len(seen) == 1
    assert seen[0] == (time.sleep, time.monotonic)


class _Proxy:
    """A wrapper around a Transport that is NOT a Transport (a logging proxy, say)."""

    def __init__(self, inner: Any) -> None:  # noqa: ANN401
        self.inner = inner

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        return self.inner.public(method, params)  # type: ignore[no-any-return]

    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        return self.inner.private(method, params)  # type: ignore[no-any-return]


def test_r4_n3b_an_injected_fake_with_no_timing_gets_real_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Virtual time is explicit opt-in: injecting a (non-Transport) fake never implies it."""
    base._sandbox(tmp_path, monkeypatch)
    seen = _timing_given_to_run_live(monkeypatch, Fake4())
    assert seen == [(time.sleep, time.monotonic)]


def test_r4_n3d_a_proxy_around_a_transport_gets_real_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    seen = _timing_given_to_run_live(monkeypatch, _Proxy(_OfflineTransport(Fake4())))
    assert seen == [(time.sleep, time.monotonic)]


def test_r4_n3e_guard_an_explicit_virtual_pair_is_passed_through_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GUARD (green today): the explicit opt-in still works."""
    base._sandbox(tmp_path, monkeypatch)
    pair = rp.virtual_time()
    seen = _timing_given_to_run_live(monkeypatch, Fake4(), sleep=pair[0], clock=pair[1])
    assert seen == [pair]


def test_r4_n3c_a_falsey_injected_transport_is_used_not_replaced_by_a_real_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    network: list[str] = []

    def no_network(request: Any) -> bytes:  # noqa: ANN401
        network.append(request.full_url)
        raise RuntimeError("network is forbidden in tests")

    monkeypatch.setattr(rp, "_open", no_network)
    falsey = _FalseyFake()
    assert not falsey
    with contextlib.suppress(Exception):
        base._live_main(falsey)
    assert network == []  # no real Transport was built
    assert falsey.private_calls  # the injected fake ran the recording


# ---------------------------------------------------------------------------- N4


@pytest.mark.parametrize(
    "reply",
    [[None], [""], [123], ["not-a-txid"]],
    ids=["null-id", "empty-id", "numeric-id", "malformed-id"],
)
def test_r4_n4_a_malformed_id_in_the_add_order_reply_is_not_an_acknowledged_order(
    reply: list[Any],
) -> None:
    """The entry IS placed, but its reply carries junk: recovery must look it up again."""
    fake = Fake4(entry_txid_reply=reply, closed_includes_entries=True, closes_visible=True)
    run, exc = _try(fake)
    assert exc is not None
    cycle = run.cycles["a_"]
    assert cycle.acked is False
    assert not {str(item) for item in reply} & set(run.created)
    assert ENTRY in cycle.entries  # found again through ClosedOrders


def test_r4_n4b_a_null_txid_still_writes_a_valid_partial_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake4(entry_txid_reply=None)  # the reply is {"descr": ..., "txid": null}
    try:
        code = base._live_main(fake)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"main crashed serializing the partial fixture: {type(exc).__name__}")
    assert code != 0
    json.loads(base._written(rp.PRIVATE_DIR, partial=True).read_bytes())


# ---------------------------------------------------------------------------- N5


def _redacted_steps(legs: list[tuple[str, Json]], requested: str = "0.0001") -> list[Json]:
    """Redacted steps of cycle A whose flatten reply carried one txid per leg."""

    def step(name: str, endpoint: str, request: Json, result: Json, error: list[str]) -> Json:
        return {
            "step": name,
            "endpoint": endpoint,
            "request": request,
            "response": {"error": error, "result": result},
        }

    entry = {"status": "closed", "userref": -17, "vol": "0.0001", "vol_exec": "0.0001"}
    close = {"refid": "TXID-1", "userref": -17, "descr": {"type": "sell"}}
    steps = [
        step("probe_add_order", "AddOrder", {"validate": "true"}, {}, [rp.EXCLUSIVE_ERROR]),
        step("a_entry_add_order", "AddOrder", {"userref": "-17"}, {"txid": ["TXID-1"]}, []),
        step("a_entry_query_orders", "QueryOrders", {"txid": "TXID-1"}, {"TXID-1": entry}, []),
        step("a_poll_open_orders", "OpenOrders", {}, {"open": {"TXID-2": close}}, []),
        step(
            "a_flatten_market_sell",
            "AddOrder",
            {"type": "sell", "volume": requested},
            {"txid": [txid for txid, _ in legs]},
            [],
        ),
    ]
    for number, (txid, info) in enumerate(legs, 1):
        name = "a_flatten_query_orders" + ("" if number == 1 else f"_{number}")
        steps.append(step(name, "QueryOrders", {"txid": txid}, {txid: info}, []))
    return steps


_CANCELED_LEG = {"status": "canceled", "vol": "0.00006", "vol_exec": "0.00003"}


def test_r4_n5a_a_filled_last_leg_does_not_hide_an_earlier_canceled_leg() -> None:
    legs = [
        ("TXID-4", _CANCELED_LEG),
        ("TXID-5", {"status": "closed", "vol": "0.00004", "vol_exec": "0.00004"}),
    ]
    assert rp.findings(_redacted_steps(legs))["a_flatten_confirmed"] is False


def test_r4_n5b_the_legs_must_add_up_to_the_requested_flatten_volume() -> None:
    legs = [("TXID-4", {"status": "closed", "vol": "0.00006", "vol_exec": "0.00006"})]
    assert rp.findings(_redacted_steps(legs))["a_flatten_confirmed"] is False  # 0.0001 requested


def test_r4_n5c_guard_closed_legs_that_add_up_to_the_request_are_confirmed() -> None:
    """GUARD (green today): do not over-correct into always-False."""
    legs = [
        ("TXID-4", {"status": "closed", "vol": "0.00006", "vol_exec": "0.00006"}),
        ("TXID-5", {"status": "closed", "vol": "0.00004", "vol_exec": "0.00004"}),
    ]
    assert rp.findings(_redacted_steps(legs))["a_flatten_confirmed"] is True


# ---------------------------------------------------------------------------- N6


def test_r4_n6_the_operator_docstring_names_closed_orders_and_both_cycles() -> None:
    doc = rp.__doc__ or ""
    assert "ClosedOrders" in doc
    assert "recover" in doc.lower()  # ... and what it is used for
    assert "one tiny live round trip" not in doc.lower()  # both cycles can execute
    assert re.search(r"\btwo\b[^.\n]*\b(cycles|round trips)\b", doc, re.IGNORECASE)
