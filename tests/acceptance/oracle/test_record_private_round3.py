"""Red tests for Codex review round 3 of the oracle recorders (PR #388, findings 1-12, 14, 15).

Finding 13 (record_public) lives in test_record_public_tool.py. Every test name carries its
finding number (``test_r3_NN...``). The module reuses the fakes of test_record_private_tool.py
(``base``) and extends them with a few knobs (``Fake3``). No network, no keys, no live orders.

Interfaces the tests rely on (the implementation must provide them):
  * run_live / main install a SIGTERM handler that turns the signal into an exception, so the
    ``finally`` cleanup runs; the previous handler is restored afterwards.
  * run_live refreshes the price (public Ticker, ask ``a[0]`` when present, else last ``c[0]``)
    before the entry of cycle B.
  * the cleanup keeps scanning for a settle WINDOW measured with the injected ``sleep``/``clock``.
  * the run lock is account level (derived from the API key), not checkout-local.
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
import tomllib
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

BASE_PATH = Path(__file__).resolve().parent / "test_record_private_tool.py"
_spec = importlib.util.spec_from_file_location("record_private_round2_tests_base", BASE_PATH)
assert _spec is not None and _spec.loader is not None
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
rp = base.rp

ENTRY, CLOSE, SELL = base.ENTRY, base.CLOSE, base.SELL
ENTRY_B, CLOSE_B = base.ENTRY_B, base.CLOSE_B
CLOSE_X = base.CLOSE_X
SELLX = "OJJJJJ-99999-JJJJJJ"  # a second txid in ONE flatten AddOrder reply (finding 7)
NONCE = "1733587200123456"  # a microsecond nonce as the recorder sends it (16 digits)
ORACLE_DIR = Path(__file__).resolve().parent
CLIENT_ID_MODES = ("info", "empty", "error")


class Fake3(base.FakeKraken):
    """FakeKraken plus the round-3 knobs; unknown knobs are still rejected by the base class."""

    def __init__(
        self,
        *,
        ask: str | None = None,
        price_after_entry: str | None = None,
        closed_filler: int = 0,
        closed_includes_entries: bool = False,
        query_by_client_id: str = "info",
        empty_add_at: int | None = None,
        flatten_split: bool = False,
        delayed_entry_s: float | None = None,
        visible_after_s: float | None = None,
        vt: dict[str, float] | None = None,
        accept_cl_ord_id_close: bool = False,
        **opts: Any,  # noqa: ANN401
    ) -> None:
        assert query_by_client_id in CLIENT_ID_MODES
        super().__init__(reject_cl_ord_id_close=not accept_cl_ord_id_close, **opts)
        self.ask = ask
        self.price_after_entry = price_after_entry
        self.closed_filler = closed_filler
        self.closed_includes_entries = closed_includes_entries
        self.query_by_client_id = query_by_client_id
        self.empty_add_at = empty_add_at
        self.flatten_split = flatten_split
        self.delayed_entry_s = delayed_entry_s
        self.delayed: tuple[str, dict[str, str]] | None = None
        self.visible_after_s = visible_after_s
        self.vt = vt if vt is not None else {"now": 0.0}

    # ---------------------------------------------------------------- public (Ticker)
    def _live_adds(self) -> int:
        return sum(
            1 for m, p in self.private_calls if m == "AddOrder" and p.get("validate") != "true"
        )

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        out = super().public(method, params)
        if method != "Ticker":
            return out
        (info,) = out.values()
        if self.price_after_entry is not None and self._live_adds() >= 1:
            info["c"] = [self.price_after_entry, "0.1"]
            info["a"] = [self.price_after_entry, "1", "1"]
        elif self.ask is not None:
            info["a"] = [self.ask, "1", "1"]
        return out

    # ---------------------------------------------------------------- private
    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        if len(self.private_calls) > 3000:
            raise RuntimeError("runaway: more than 3000 private calls")
        if self.delayed is not None and self.vt["now"] >= (self.delayed_entry_s or 0.0):
            txid, sent = self.delayed  # the late AddOrder is finally processed
            self.sent[txid] = sent
            self.delayed = None
        if method == "ClosedOrders":
            return self._closed_page(params)
        return super().private(method, params)

    def _closed_page(self, params: dict[str, str]) -> dict[str, Any]:
        """ClosedOrders as the stored Kraken spec describes it (round 5, OD-021).

        50 orders per page. `count` is NOT the total (Q-KRK-CLOSED-CURSOR-001, -002): on a page
        with fewer than 50 orders it is `ofs` plus the number returned, on a full page it is
        250000 (one more than ofs + returned from 250000 on), and 0 with `with_cursor`. With
        `with_cursor` true the reply carries `cursor.next` while more orders are available, and
        `ofs` must be absent or 0. `cursor_only` (a Fake4 knob) simulates the removal of the
        deprecated `ofs`: it is then ignored.
        """
        self.private_calls.append(("ClosedOrders", dict(params)))
        self.counts["ClosedOrders"] = self.counts.get("ClosedOrders", 0) + 1
        if self.o["on_private"] is not None:
            self.o["on_private"]("ClosedOrders")
        self._maybe_fail("ClosedOrders", params)
        items = list(self._closed_history(params).items())
        if params.get("with_cursor") == "true":
            if params.get("ofs", "0") != "0":
                raise base._api("ClosedOrders", ["EGeneral:Invalid arguments:ofs"])
            start = int(params["cursor"].removeprefix("cur-")) if "cursor" in params else 0
            reply: dict[str, Any] = {"closed": dict(items[start : start + 50]), "count": 0}
            if start + 50 < len(items):
                reply["cursor"] = {"next": f"cur-{start + 50}"}
            return reply
        offset = 0 if getattr(self, "cursor_only", False) else int(params.get("ofs", "0"))
        page = dict(items[offset : offset + 50])
        count = offset + len(page) if len(page) < 50 else 250000
        return {"closed": page, "count": count}

    def _closed_history(self, params: dict[str, str]) -> dict[str, Any]:
        history: dict[str, Any] = {}
        for i in range(self.closed_filler):  # foreign orders, listed before ours
            history[f"OFI{i:03d}-00000-FILLER"] = {
                "status": "closed",
                "vol": "1",
                "vol_exec": "1",
                "userref": 99,
                "cl_ord_id": f"foreign-{i}",
                "descr": self._descr({"pair": "ETHUSD", "type": "buy", "ordertype": "market"}),
            }
        if self.closed_includes_entries:
            for txid in (ENTRY, ENTRY_B):
                if txid in self.sent:
                    history[txid] = {
                        "status": "closed",
                        "vol": "0.0001",
                        "vol_exec": self.o["entry_vol_exec"],
                        "opentm": time.time(),  # round 5 (OD-027): a missing opentm is rejected
                        "descr": self._descr(
                            {"pair": "XBTUSD", "type": "buy", "ordertype": "market"}
                        ),
                        **self._identity(txid),
                    }
        history.update(self._closed_orders())  # terminal flatten orders of this run
        if "userref" in params:
            history = {
                t: o for t, o in history.items() if str(o.get("userref")) == params["userref"]
            }
        return history

    def _add_order(self, params: dict[str, str]) -> dict[str, Any]:
        try:
            reply = super()._add_order(params)
        except BaseException:
            if self.delayed_entry_s is not None and ENTRY in self.sent:
                self.delayed = (ENTRY, self.sent.pop(ENTRY))  # accepted, but not visible yet
            raise
        if self.empty_add_at == self.counts["AddOrder"]:
            return {}  # placed, but the reply carries no descr and no txid
        if self.flatten_split and reply.get("txid") == [SELL]:
            reply["txid"] = [SELL, SELLX]
        return reply

    def _query_orders(self, txid: str) -> dict[str, Any]:
        if txid == SELLX:
            status = "canceled" if SELLX in self.cancelled else "open"
            return {
                SELLX: {
                    "status": status,
                    "vol": "0.00004",
                    "vol_exec": "0",
                    "descr": self._descr({"pair": "XBTUSD", "type": "sell", "ordertype": "market"}),
                }
            }
        by_client_id = any(s.get("cl_ord_id") == txid for s in self.sent.values())
        if by_client_id and self.query_by_client_id == "empty":
            return {}
        if by_client_id and self.query_by_client_id == "error":
            raise base._api("QueryOrders", ["EOrder:Unknown order"])
        out = super()._query_orders(txid)
        if self.flatten_split and txid == SELL:
            out[SELL].update({"vol": "0.00006", "vol_exec": "0.00006"})
        return out

    def _open_orders(self) -> dict[str, Any]:
        out = super()._open_orders()
        if self.visible_after_s is not None and self.vt["now"] < self.visible_after_s:
            return {t: o for t, o in out.items() if t not in base.CLOSE_OF}
        return out


def _vt() -> tuple[dict[str, float], Any, Any]:
    """Virtual time: only `sleep` advances it, so settle windows pass without real waiting."""
    state = {"now": 0.0}

    def sleep(seconds: float) -> None:
        state["now"] += seconds

    def clock() -> float:
        return state["now"]

    return state, sleep, clock


def _go(
    fake: Fake3,
    exc_type: type[BaseException] = Exception,
    sleep: Any = None,  # noqa: ANN401
    clock: Any = None,  # noqa: ANN401
) -> tuple[Any, Any]:
    """run_live, expecting `exc_type`; returns (plan, the partial Run carried by the exception)."""
    if sleep is None or clock is None:
        _, sleep, clock = _vt()
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(exc_type) as excinfo:
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=sleep, clock=clock)
    return plan, getattr(excinfo.value, "run", None)


def _complete(fake: Fake3, sleep: Any = None, clock: Any = None) -> Any:  # noqa: ANN401
    if sleep is None or clock is None:
        _, sleep, clock = _vt()
    plan = rp.build_plan(fake, "XBTUSD")
    return rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=sleep, clock=clock)


def _call_names(fake: Fake3) -> list[tuple[str, str | None]]:
    return [(m, p.get("txid")) for m, p in fake.private_calls]


# ---------------------------------------------------------------------------- finding 1


def test_r3_01a_sigterm_during_a_live_run_runs_the_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """SIGTERM must end the run through the same finally/cleanup path as Ctrl-C."""
    base._sandbox(tmp_path, monkeypatch)
    delivered: list[int] = []

    def sentinel(signum: int, _frame: Any) -> None:  # noqa: ANN401
        delivered.append(signum)  # the OLD behaviour: nothing converts the signal

    previous = signal.signal(signal.SIGTERM, sentinel)
    fired = {"done": False}

    def hook(method: str) -> None:
        if method == "QueryOrders" and not fired["done"]:
            fired["done"] = True
            os.kill(os.getpid(), signal.SIGTERM)

    fake = Fake3(on_private=hook)
    try:
        with contextlib.suppress(KeyboardInterrupt, SystemExit):
            code = base._live_main(fake)
            assert code != 0, "a SIGTERM-ed run must not report success"
        restored = signal.getsignal(signal.SIGTERM)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert delivered == [], "the recorder must replace the SIGTERM handler while it runs"
    assert ENTRY in base._cancels(fake)  # cleanup ran: the entry was cancelled
    assert "DID NOT COMPLETE" in capsys.readouterr().err
    assert restored is sentinel  # and the previous handler is back afterwards
    json.loads(base._written(rp.PRIVATE_DIR, partial=True).read_bytes())  # partial fixture kept


def test_r3_01b_interrupt_during_the_cleanup_scan_does_not_end_the_scan() -> None:
    """Ctrl-C in the first cleanup OpenOrders call: the scan goes on and the close is cancelled."""
    seen = {"open": 0}

    def hook(method: str) -> None:
        if method == "OpenOrders":
            seen["open"] += 1
            if seen["open"] == 1:  # the first OpenOrders call is the cleanup's own first scan
                raise KeyboardInterrupt

    fake = Fake3(closes_visible=True, fail_on="QueryOrders", on_private=hook)
    _go(fake, KeyboardInterrupt)  # the interrupt is re-raised AFTER the cleanup finished
    assert CLOSE in base._cancels(fake)


# ---------------------------------------------------------------------------- finding 2


@pytest.mark.parametrize(
    ("accepting", "lose_at", "close"),
    [(False, 2, CLOSE), (True, 4, CLOSE_B)],
    ids=["cycle-a-userref", "cycle-b-cl-ord-id"],
)
def test_r3_02a_lost_entry_reply_the_filled_entry_is_looked_up_and_its_refid_close_cancelled(
    accepting: bool, lose_at: int, close: str
) -> None:
    """The entry (a market buy) is no longer open; its close carries only `refid`."""
    fake = Fake3(
        accept_cl_ord_id_close=accepting,
        closes_visible=True,
        close_has_userref=False,
        close_inherits_cl_ord_id=False,
        closed_includes_entries=True,
        lose_reply=(lose_at, TimeoutError("timed out")),
    )
    _go(fake, TimeoutError)
    assert close in base._cancels(fake)
    assert base.FOREIGN not in base._cancels(fake)


def test_r3_02b_advice_after_a_lost_entry_reply_subtracts_what_the_close_already_sold(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = Fake3(
        closes_visible=True,
        close_has_userref=False,
        close_inherits_cl_ord_id=False,
        closed_includes_entries=True,
        entry_vol_exec="0.0003",
        close_fill="0.00012",
        lose_reply=(2, TimeoutError("timed out")),
    )
    _go(fake, TimeoutError)
    err = capsys.readouterr().err
    assert base._sells(fake) == []  # cleanup never sells
    # 0.0003 bought - 0.00012 sold by the close (the leftover is above ordermin, so it is advised)
    assert base._sell_advice(err) == [Decimal("0.00018")]


def test_r3_02c_advice_does_not_say_to_sell_when_the_close_sold_everything(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = Fake3(
        closes_visible=True,
        close_has_userref=False,
        close_inherits_cl_ord_id=False,
        closed_includes_entries=True,
        close_fill="0.0001",
        lose_reply=(2, TimeoutError("timed out")),
    )
    _go(fake, TimeoutError)
    err = capsys.readouterr().err
    assert base._sell_advice(err) == []
    assert "sell the filled volume" not in err  # the entry AND its close fill are known


# ---------------------------------------------------------------------------- finding 3


def test_r3_03_a_close_released_after_the_first_snapshot_is_cancelled_before_the_flatten() -> None:
    """CLOSE shows at OpenOrders poll 1; its sibling CLOSE_X only from poll 3."""
    state, sleep, clock = _vt()
    fake = Fake3(vt=state, extra_close_fill="0", extra_close_delay=2)
    _complete(fake, sleep, clock)
    assert CLOSE_X in base._cancels(fake)
    calls = _call_names(fake)
    first_sell = next(
        i
        for i, (m, p) in enumerate(fake.private_calls)
        if m == "AddOrder" and p.get("type") == "sell"
    )
    assert calls.index(("CancelOrder", CLOSE_X)) < first_sell  # never live next to the flatten


# ---------------------------------------------------------------------------- finding 4


def test_r3_04_cleanup_keeps_looking_for_a_settle_window_not_just_two_empty_scans() -> None:
    """The released close only becomes visible 6 virtual seconds after the failure."""
    state, sleep, clock = _vt()
    fake = Fake3(closes_visible=True, fail_on="QueryOrders", visible_after_s=6.0, vt=state)
    _go(fake, rp.ApiError, sleep, clock)
    assert CLOSE in base._cancels(fake)


# ---------------------------------------------------------------------------- finding 5


def test_r3_05_an_empty_successful_add_order_result_is_not_a_tolerated_rejection() -> None:
    """The entry was placed but its reply is `{}`: recover (cancel) and never report success."""
    fake = Fake3(closes_visible=True, empty_add_at=2)
    _, run = _go(fake, RuntimeError)
    assert run.sell_done is False
    assert CLOSE in base._cancels(fake)  # recovery found the unacknowledged order's close


# ---------------------------------------------------------------------------- finding 6


def test_r3_06a_an_empty_query_orders_reply_falls_back_to_closed_orders(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = Fake3(query_by_client_id="empty", lose_reply=(3, TimeoutError("timed out")))
    _, run = _go(fake, TimeoutError)
    assert any(m == "ClosedOrders" for m, _ in fake.private_calls)
    cycle = run.cycles["a_"]
    assert cycle.flatten_exec == Decimal("0.0001")  # found, so the advice is based on it
    assert len(base._sells(fake)) == 1  # never sold twice
    assert base._sell_advice(capsys.readouterr().err) == []


def test_r3_06b_the_closed_orders_fallback_reads_past_the_first_page() -> None:
    """50 foreign closed orders fill page 1; the flatten sits on page 2."""
    fake = Fake3(
        query_by_client_id="error",
        closed_filler=50,
        lose_reply=(3, TimeoutError("timed out")),
    )
    _, run = _go(fake, TimeoutError)
    cycle = run.cycles["a_"]
    assert cycle.flatten_exec == Decimal("0.0001")
    assert cycle.flat is True
    assert len(base._sells(fake)) == 1


# ---------------------------------------------------------------------------- finding 7


def test_r3_07_every_txid_of_a_flatten_is_verified_not_only_the_first() -> None:
    """One flatten AddOrder returns [SELL (0.00006 filled), SELLX (0.00004 still open)]."""
    fake = Fake3(flatten_split=True)
    _, run = _go(fake, RuntimeError)
    assert run.sell_done is False  # 0.00006 of 0.0001 sold is NOT a flat position
    assert SELLX in base._queried(fake)
    assert SELLX in base._cancels(fake)


# ---------------------------------------------------------------------------- finding 8


def test_r3_08a_the_cap_is_checked_against_the_ask_not_the_last_trade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design: a market buy fills at the ask, so notional = volume * ask (last when no ask)."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake3(ask="100500.0")  # last 100000.0 -> 10.0; ask -> 10.05 > 10
    assert base._live_main(fake) != 0
    assert fake.private_calls == []


def test_r3_08b_the_cap_is_rechecked_with_a_fresh_price_before_cycle_b() -> None:
    """Design: the price is refetched before each entry; cycle B never starts above the cap."""
    state, sleep, clock = _vt()
    fake = Fake3(accept_cl_ord_id_close=True, price_after_entry="101000.0", vt=state)
    _, run = _go(fake, RuntimeError, sleep, clock)  # 0.0001 * 101000 = 10.1 > 10
    entries_b = [
        p
        for p in base._adds(fake)
        if "close[ordertype]" in p and "userref" not in p and p.get("validate") != "true"
    ]
    assert entries_b == []  # cycle B's market buy was never sent
    assert run.sell_done is False


# ---------------------------------------------------------------------------- finding 9


def test_r3_09_a_quote_denominated_fcib_fee_is_converted_before_leaving_the_base_volume() -> None:
    """QueryOrders `fee` is in QUOTE (USD): 0.12 USD at 100000 is 0.0000012 BTC, not 0.12 BTC."""
    fake = Fake3(
        entry_fee="0.12",
        entry_oflags="fcib",
        entry_price="100000.0",
        entry_cost="30.0",
        entry_vol_exec="0.0003",
    )
    _complete(fake)
    assert base._sells(fake) == [Decimal("0.0002988")]  # 0.0003 - 0.0000012


def test_r3_09b_cost_over_vol_exec_is_used_when_price_is_absent() -> None:
    """Owner decision: base fee = fee / price, or fee / (cost / vol_exec) when only cost exists."""
    fake = Fake3(entry_fee="0.12", entry_oflags="fcib", entry_cost="30.0", entry_vol_exec="0.0003")
    _complete(fake)
    assert base._sells(fake) == [Decimal("0.0002988")]


def test_r3_09c_fcib_without_price_or_cost_is_fatal_and_sells_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Owner decision: the quote fee cannot be converted, so abort (no guessing, no sell)."""
    fake = Fake3(entry_fee="0.12", entry_oflags="fcib", entry_vol_exec="0.0003")
    _, run = _go(fake, RuntimeError)
    assert base._sells(fake) == []
    assert run.sell_done is False
    assert "DID NOT COMPLETE" in capsys.readouterr().err


# ---------------------------------------------------------------------------- finding 10


def test_r3_10_a_residual_below_the_order_minimums_is_not_submitted_or_advised(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Design: stop, send nothing, never advise a retry of an untradeable amount.

    entry 0.0001, close sold 0.000098 -> residual 0.000002 BTC = 0.2 USD, below costmin 0.5 USD
    (and below ordermin 0.0001). Existing tests that flatten residuals under ordermin are
    unaffected by this costmin-based case.
    """
    fake = Fake3(close_fill="0.000098")
    _, run = _go(fake, RuntimeError)
    assert base._sells(fake) == []
    assert run.sell_done is False
    err = capsys.readouterr().err
    assert base._sell_advice(err) == []  # no "sell 0.000002 XBTUSD at market" retry advice
    assert "minimum" in err.lower()
    assert "0.000002" in err  # the dust amount is named so the owner can deal with it


def test_r3_10b_a_residual_below_ordermin_but_above_costmin_is_dust_too(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Owner decision: ordermin alone stops the sale. 0.00006 BTC = 6 USD > costmin 0.5 USD,
    but it is below ordermin 0.0001 BTC, so nothing is sold and no retry is advised.
    Entry 0.0001 minus close fill 0.00004 leaves exactly 0.00006."""
    fake = Fake3(close_fill="0.00004")
    _, run = _go(fake, RuntimeError)
    assert base._sells(fake) == []
    assert run.sell_done is False
    err = capsys.readouterr().err
    assert base._sell_advice(err) == []
    assert "minimum" in err.lower()
    assert "0.00006" in err


# ---------------------------------------------------------------------------- finding 4 (AddOrder)


def test_r3_04b_a_delayed_add_order_is_still_found_and_its_close_cancelled() -> None:
    """The entry reply is lost and the order only becomes visible after 6 virtual seconds
    (more than two empty scans): cleanup must keep looking and cancel its released close."""
    state, sleep, clock = _vt()
    fake = Fake3(
        closes_visible=True,
        lose_reply=(2, TimeoutError("timed out")),
        delayed_entry_s=6.0,
        vt=state,
    )
    _go(fake, TimeoutError, sleep, clock)
    assert CLOSE in base._cancels(fake)


# ---------------------------------------------------------------------------- finding 11


def test_r3_11_the_run_lock_is_account_level_not_checkout_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checkout 2 holds the lock (during its confirmation prompt); checkout 1 must refuse."""
    base._sandbox(tmp_path, monkeypatch)  # checkout 1: rp with its own PRIVATE_DIR
    tools = tmp_path / "checkout2" / "tools"
    tools.mkdir(parents=True)
    copy = tools / "record_private.py"
    copy.write_bytes(base.TOOL.read_bytes())
    spec = importlib.util.spec_from_file_location("record_private_checkout2", copy)
    assert spec is not None and spec.loader is not None
    other = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(other)  # its PRIVATE_DIR is tmp_path/checkout2/fixtures/private
    assert other.PRIVATE_DIR != rp.PRIVATE_DIR
    inner: dict[str, Any] = {}

    def while_checkout2_holds_its_lock(_prompt: str) -> str:
        first = Fake3()
        inner["code"] = base._cli(
            ["--pair", "XBTUSD", "--live"],
            transport=first,
            input_fn=lambda _: "RECORD LIVE",
            env=base.LIVE_ENV,  # the SAME Kraken account
        )
        inner["calls"] = list(first.private_calls)
        return "no"

    second = Fake3()
    virtual = other.virtual_time()
    other.main(
        ["--pair", "XBTUSD", "--live"],
        transport=second,
        input_fn=while_checkout2_holds_its_lock,
        env=base.LIVE_ENV,
        sleep=virtual[0],  # explicit virtual time (never inferred)
        clock=virtual[1],
    )
    assert inner["code"] != 0
    assert inner["calls"] == []  # nothing was sent from checkout 1


# ---------------------------------------------------------------------------- finding 12


def test_r3_12a_a_server_echoed_nonce_is_scrubbed_and_ordinary_numbers_are_kept() -> None:
    red = rp.Redactor()
    out = rp.scrub_text(f"EAPI:Invalid nonce {NONCE} (retry)", red)
    assert NONCE not in out
    assert not re.search(r"\d{13,}", out)
    kept = "buy 0.00010000 XBTUSD @ limit 150000.0 userref -17 vol 0.0001"
    assert rp.scrub_text(kept, red) == kept  # prices, volumes and userrefs are not nonces


def test_r3_12b_a_nonce_echoed_in_a_failure_never_reaches_the_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake3(fail_on="QueryOrders", fail_leak=f"nonce {NONCE}")
    assert base._live_main(fake) != 0
    captured = capsys.readouterr()
    assert "LIVE RUN FAILED" in captured.err
    assert NONCE not in captured.out + captured.err
    partial = base._written(rp.PRIVATE_DIR, partial=True)
    assert NONCE not in partial.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- finding 14


def test_r3_14_the_private_fixture_is_fsynced_before_the_link_and_its_directory_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base._sandbox(tmp_path, monkeypatch)
    run, red = base._live(base._accepting())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    real_fsync, real_link = os.fsync, os.link
    events: list[str] = []

    def fsync_spy(fd: int) -> None:
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    def link_spy(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        events.append("link")
        real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync_spy)
    monkeypatch.setattr(os, "link", link_spy)
    rp.write_fixture(fixture, red, base.KEY, base.SECRET, "2026-12-05")
    assert "fsync-file" in events and "link" in events and "fsync-dir" in events
    link_at = events.index("link")
    assert events.index("fsync-file") < link_at  # contents are durable before the name exists
    assert max(i for i, e in enumerate(events) if e == "fsync-dir") > link_at  # then the directory


# ---------------------------------------------------------------------------- finding 15


def test_r3_15_the_private_index_entry_claims_only_the_recorded_date() -> None:
    """Design: date-only (no fabricated midnight); matches provenance.recorded_date."""
    index = tomllib.loads((ORACLE_DIR / "fixtures" / "INDEX.toml").read_text(encoding="utf-8"))
    (entry,) = [e for e in index["fixture"] if e["name"].startswith("kraken-private-")]
    fixture = json.loads((ORACLE_DIR / entry["file"]).read_text(encoding="utf-8"))
    recorded_date = fixture["provenance"]["recorded_date"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", recorded_date)
    assert entry["recorded_utc"] == recorded_date
