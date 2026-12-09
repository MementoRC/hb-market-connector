"""Red tests for Codex review round 5 of the oracle recorders (PR #388).

Test names carry the OWNER's item number (1-18, see decisions.md OD-016 .. OD-033):
``test_r5_<item>_...``. Items 1-10 are the new findings (Codex B-1 .. B-10), items 11-18 the
partly fixed round-4 items. Item 16 (the INDEX writers) lives in test_record_public_tool.py.
Row header: ``<row id> | <type> | <evidence>``; expected values come from the stored Kraken
spec (quote ids), the owner decisions (OD ids) or the Fake constants, never from the recorder.

The module extends the round-4 fakes (``Fake5``). No network, no keys, no live orders.
Tests marked GUARD pass on the current code: they pin behaviour the fixes must not lose.

Interfaces the tests rely on (the implementation must provide them):
  * ``plan["userref"]``: a per-run random negative int32 (never -17); every entry AddOrder of the
    run (probe included) carries ``userref = str(plan["userref"])``. ``request_plan`` and the dry
    run print it. ``rp.findings`` compares with the userref the entry really carried.
  * entry orders (cycle A and B) are ``ordertype=limit``, ``timeinforce=IOC``, ``price`` = the
    highest tick (AssetPairs ``pair_decimals``) with ``volume * price <= MAX_NOTIONAL_USD``.
  * every live (non-validate) AddOrder carries ``deadline`` (``%Y-%m-%dT%H:%M:%SZ``, UTC,
    now + 2 s .. now + 60 s).
  * ``main`` (live) first calls private ``GetApiKeyInfo`` (no params needed): it needs the
    permissions ``query-open-trades``, ``query-closed-trades`` and ``modify-trades`` and refuses
    (exit != 0, no order, no AddOrder) otherwise, also on an API error or a malformed reply.
    The account lock is derived from the reply's ``iban`` (``account_lock_path(<account id>)``
    keeps taking one string), so two keys of one account share a lock.
  * unresolved orders: a file whose name contains ``unresolved`` under
    ``<XDG_STATE_HOME>/hb-oracle/`` (mode 0600, no credentials). The next live ``main`` reconciles
    it BEFORE any live AddOrder (looks the identity up in OpenOrders/ClosedOrders, cancels what is
    still open, deletes the file) and refuses when it cannot.
  * ClosedOrders recovery sends ``with_cursor=true`` and follows ``cursor.next`` (never ``ofs``).
  * before the flatten sell the recorder reconciles terminal children (ClosedOrders) of every
    entry, and sends no sell when that fails; cleanup success is affirmative (a run in which
    every cleanup scan failed is incomplete: ``sell_done`` False, nothing indexed).
  * abort advice withholds any sell instruction (``do not sell``) while the entry fill or a
    close fill is unknown.
  * ``run_lock``/``main`` refuse (``LockError``/exit 2) a symlinked XDG state dir, wrap chmod
    errors, and make an existing state dir 0700 or refuse it.
  * ``TXID_RE`` gates validate-probe reply ids and order-map keys (OpenOrders, ClosedOrders).
"""

from __future__ import annotations

import calendar
import importlib.util
import json
import os
import re
import stat
import time
import uuid
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any

import pytest

from tests.acceptance.oracle.oracle_support import quote

R4_PATH = Path(__file__).resolve().parent / "test_record_private_round4.py"
_spec = importlib.util.spec_from_file_location("record_private_round4_tests_for_round5", R4_PATH)
assert _spec is not None and _spec.loader is not None
r4 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r4)
r3, base, rp, Fake4 = r4.r3, r4.base, r4.rp, r4.Fake4

ENTRY, CLOSE, SELL, CLOSE_X = base.ENTRY, base.CLOSE, base.SELL, base.CLOSE_X
ENTRY_B, PROBE_TXID = base.ENTRY_B, base.PROBE_TXID
GHOST = "OGHOST-00001-GHOSTX"  # a released close that filled between two OpenOrders snapshots
STALE = "OSTALE-00002-STALEX"  # an order of an earlier, unresolved run
ALIEN = "OALIEN-00003-ALIENX"  # an order of ANOTHER pair or run that shares the userref
NONCE = r3.NONCE
Json = dict[str, Any]
_PAIR_X = {"pair": "XBTUSD", "type": "sell", "ordertype": "limit", "price": "150000.0"}


class Fake5(Fake4):
    """Fake4 plus the round-5 knobs; unknown knobs are still rejected by the base class.

    * ``ghost_close=(txid, vol_exec)``: a released close of ENTRY that is terminal and only in
      ClosedOrders (never in OpenOrders); ``ghost_after_flatten`` shows it only once SELL is sent.
    * ``cursor_only``: the deprecated ``ofs`` is ignored (the spec says it will be removed).
    * ``userref_filler``: that many old closed orders with the REQUESTED userref come first.
    * ``extra_open`` / ``extra_closed``: ``{txid: info or callable(fake) -> info | None}``.
      An open one is listed until cancelled (``_fill`` is its vol_exec once cancelled).
    * ``old_orders``: ``[(txid, info)]`` closed orders that get the run's userref when listed.
    * ``close_oflags/close_fee/close_price/close_cost/close_vol_exec_text``: what QueryOrders
      reports for the released close CLOSE. ``flatten_dup``: the flatten reply lists SELL twice.
    * ``cancel_reply``: replaces the CancelOrder reply. ``ordermin``: AssetPairs override.
    """

    def __init__(  # noqa: PLR0913
        self,
        *,
        ghost_close: tuple[str, str] | None = None,
        ghost_after_flatten: bool = False,
        cursor_only: bool = False,
        userref_filler: int = 0,
        extra_open: dict[str, Any] | None = None,
        extra_closed: dict[str, Any] | None = None,
        old_orders: list[tuple[str, Json]] | None = None,
        close_oflags: str | None = None,
        close_fee: str | None = None,
        close_price: str | None = None,
        close_cost: str | None = None,
        close_vol_exec_text: str | None = None,
        flatten_dup: bool = False,
        cancel_reply: Json | None = None,
        ordermin: str | None = None,
        **opts: Any,  # noqa: ANN401
    ) -> None:
        super().__init__(**opts)
        self.ghost_close = ghost_close
        self.ghost_after_flatten = ghost_after_flatten
        self.cursor_only = cursor_only
        self.userref_filler = userref_filler
        self.extra_open = extra_open or {}
        self.extra_closed = extra_closed or {}
        self.old_orders = old_orders or []
        self.close_oflags, self.close_fee = close_oflags, close_fee
        self.close_price, self.close_cost = close_price, close_cost
        self.close_vol_exec_text = close_vol_exec_text
        self.flatten_dup = flatten_dup
        self.cancel_reply = cancel_reply
        self.ordermin = ordermin
        self.add_log: list[tuple[Json, float]] = []  # (params, wall time) of live AddOrders

    # ------------------------------------------------------------------ helpers
    def run_userref(self) -> int | None:
        sent = self.sent.get(ENTRY, {})
        return int(sent["userref"]) if "userref" in sent else None

    def _materialize(self, raw: Any) -> Json | None:  # noqa: ANN401
        return raw(self) if callable(raw) else dict(raw)

    def _extra_open_info(self, txid: str) -> Json | None:
        info = self._materialize(self.extra_open[txid])
        if info is None:
            return None
        fill = info.pop("_fill", "0")
        if txid in self.cancelled:
            return {**info, "status": "canceled", "vol_exec": fill}
        return info

    def _ghost_visible(self) -> bool:
        if self.ghost_close is None or ENTRY not in self.sent:
            return False
        return SELL in self.sent or not self.ghost_after_flatten

    def _ghost_info(self) -> Json:
        assert self.ghost_close is not None
        fill = self.ghost_close[1]
        info: Json = {
            "status": "closed" if Decimal(fill) >= Decimal("0.0001") else "canceled",
            "vol": "0.0001",
            "vol_exec": fill,
            "refid": ENTRY,
            "opentm": time.time(),
            "descr": self._descr(dict(_PAIR_X)),
        }
        if self.run_userref() is not None:
            info["userref"] = self.run_userref()
        return info

    # ------------------------------------------------------------------ public
    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        out = super().public(method, params)
        if method == "AssetPairs" and self.ordermin is not None:
            (info,) = out.values()
            info["ordermin"] = self.ordermin
        return out

    # ------------------------------------------------------------------ private
    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        out = super().private(method, params)
        if method == "CancelOrder" and self.cancel_reply is not None:
            return dict(self.cancel_reply)
        return out

    def _add_order(self, params: dict[str, str]) -> dict[str, Any]:
        if params.get("validate") != "true":
            self.add_log.append((dict(params), time.time()))
        reply = super()._add_order(params)
        if self.flatten_dup and reply.get("txid") == [SELL]:
            reply = {**reply, "txid": [SELL, SELL]}
        return reply

    def _close_info(self, txid: str) -> dict[str, Any]:
        info = super()._close_info(txid)
        info["opentm"] = time.time()
        if txid == CLOSE:
            for key, value in (
                ("oflags", self.close_oflags),
                ("fee", self.close_fee),
                ("price", self.close_price),
                ("cost", self.close_cost),
                ("vol_exec", self.close_vol_exec_text),
            ):
                if value is not None:
                    info[key] = value
        return info

    def _query_orders(self, txid: str) -> dict[str, Any]:
        if txid in self.extra_open:
            info = self._extra_open_info(txid)
            if info is not None:
                return {txid: info}
        if self.ghost_close is not None and txid == self.ghost_close[0]:
            if not self._ghost_visible():
                raise base._api("QueryOrders", ["EOrder:Unknown order"])
            return {txid: self._ghost_info()}
        return super()._query_orders(txid)

    def _open_orders(self) -> dict[str, Any]:
        out = super()._open_orders()
        for txid in self.extra_open:
            info = self._extra_open_info(txid)
            if info is not None and info["status"] == "open":
                out[txid] = info
        return out

    def _closed_history(self, params: dict[str, str]) -> dict[str, Any]:
        plain = {k: v for k, v in params.items() if k not in ("userref", "cl_ord_id")}
        history = super()._closed_history(plain)
        userref = int(params["userref"]) if "userref" in params else self.run_userref()
        early: Json = {}
        for i in range(self.userref_filler if userref is not None else 0):
            early[f"O{i:05d}-FILLR-{i:06d}"] = {
                "status": "closed",
                "vol": "0.0001",
                "vol_exec": "0.0001",
                "userref": userref,
                "opentm": 1.7e9,
                "closetm": 1.7e9,
                "descr": {"pair": "ETHUSD", "type": "buy", "ordertype": "market"},
            }
        for txid, info in self.old_orders:
            early[txid] = {**info, **({"userref": userref} if userref is not None else {})}
        late: Json = {}
        if self.ghost_close is not None and self._ghost_visible():
            late[self.ghost_close[0]] = self._ghost_info()
            if CLOSE in self.cancelled:  # the cancelled close is listed too (no double count)
                late[CLOSE] = {**self._close_info(CLOSE), "refid": ENTRY, "userref": userref}
        for txid, raw in self.extra_closed.items():
            info = self._materialize(raw)
            if info is not None:
                late[txid] = info
        out = {**early, **history, **late}
        if "userref" in params:
            out = {t: o for t, o in out.items() if str(o.get("userref")) == params["userref"]}
        if "cl_ord_id" in params:
            out = {t: o for t, o in out.items() if o.get("cl_ord_id") == params["cl_ord_id"]}
        return out


def _try(
    fake: Fake4,
    sleep: Any = None,  # noqa: ANN401
    clock: Any = None,  # noqa: ANN401
) -> tuple[Any, BaseException | None]:
    return r4._try(fake, sleep, clock)


def _live_adds(fake: Fake4) -> list[Json]:
    return [p for m, p in fake.private_calls if m == "AddOrder" and p.get("validate") != "true"]


def _entries(fake: Fake4) -> list[Json]:
    return [p for p in _live_adds(fake) if "close[ordertype]" in p]


def _state_dir() -> Path:
    return Path(os.environ["XDG_STATE_HOME"]) / rp.STATE_DIR_NAME


def _unresolved_files() -> list[Path]:
    state = _state_dir()
    return sorted(state.glob("*unresolved*")) if state.is_dir() else []


def _fail_after_the_entry(fake_ref: list[Fake4], methods: set[str], adds: int = 2) -> Any:  # noqa: ANN401
    """on_private hook: `methods` fail once `adds` AddOrder calls were made (probe included)."""

    def hook(method: str) -> None:
        if method in methods and fake_ref[0].counts.get("AddOrder", 0) >= adds:
            raise base._api(method, ["EService:Unavailable"])

    return hook


def _always_fail(methods: set[str]) -> Any:  # noqa: ANN401
    def hook(method: str) -> None:
        if method in methods:
            raise base._api(method, ["EService:Unavailable"])

    return hook


# ---------------------------------------------------------------------------- item 1 (B-1)


def test_r5_01a_a_sibling_that_filled_between_snapshots_is_subtracted_before_the_flatten() -> None:
    """R5-01a | owner-decision | OD-016 (Codex B-1).

    CLOSE filled 0.00005 before its cancel; GHOST filled 0.00012 between two OpenOrders snapshots
    and is only in ClosedOrders. Held = 0.0003 - 0.00005 - 0.00012 = 0.00013 (the cancelled CLOSE
    is listed in ClosedOrders too and must not count twice).
    """
    fake = Fake5(entry_vol_exec="0.0003", close_fill="0.00005", ghost_close=(GHOST, "0.00012"))
    run, exc = _try(fake)
    assert base._sells(fake) == [Decimal("0.00013")]
    assert exc is None
    assert run.sell_done is True


def test_r5_01b_when_a_childs_settlement_is_uncertain_no_flatten_is_sent() -> None:
    """R5-01b | owner-decision | OD-016: terminal children cannot be read, so nothing is sold."""
    fake = Fake5(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        on_private=_always_fail({"ClosedOrders"}),
    )
    run, exc = _try(fake)
    assert base._sells(fake) == []
    assert exc is not None
    assert run.sell_done is False


# ---------------------------------------------------------------------------- item 2 (B-2)


def test_r5_02a_a_cleanup_in_which_every_scan_failed_is_not_a_success(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-02a | owner-decision | OD-017: no affirmative cleanup, so no sell_done."""
    ref: list[Fake4] = []
    fake = Fake5(on_private=_fail_after_the_entry(ref, {"OpenOrders"}, adds=3))
    ref.append(fake)
    run, exc = _try(fake)
    assert fake.counts["OpenOrders"] >= 2  # the cleanup really scanned (and failed)
    assert exc is not None
    assert run.sell_done is False
    assert "DID NOT COMPLETE" in capsys.readouterr().err


def test_r5_02b_main_does_not_index_a_run_whose_cleanup_never_succeeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-02b | owner-decision | OD-017: a partial fixture, a non-zero exit, nothing indexed."""
    index = base._sandbox(tmp_path, monkeypatch)
    ref: list[Fake4] = []
    fake = Fake5(on_private=_fail_after_the_entry(ref, {"OpenOrders"}, adds=3))
    ref.append(fake)
    assert base._live_main(fake) != 0
    assert base._private_entries(index) == []
    base._written(rp.PRIVATE_DIR, partial=True)  # exactly one partial fixture, no complete one


# ---------------------------------------------------------------------------- item 3 (B-3)


def test_r5_03_the_entry_is_an_ioc_limit_at_the_highest_tick_within_the_cap() -> None:
    """R5-03 | specified | Q-KRK-ADD-IOC-001, OD-018.

    ordermin 0.00012 gives volume 0.00012; the cap price is 10 / 0.00012 = 83333.33..., so the
    highest 0.1 tick with volume * price <= 10 is 83333.3 (83333.4 would cost 10.0000008).
    """
    quote("Q-KRK-ADD-IOC-001")
    fake = Fake5(
        accept_cl_ord_id_close=True,
        ordermin="0.00012",
        last_prices=["83000.0"],
        entry_vol_exec="0.00012",
    )
    r3._complete(fake)
    entries = _entries(fake)
    assert len(entries) == 2  # cycle A (userref) and cycle B (cl_ord_id)
    volume, tick = Decimal("0.00012"), Decimal("0.1")
    cap_price = (Decimal(10) / volume / tick).to_integral_value(ROUND_FLOOR) * tick
    for params in entries:
        assert params["ordertype"] == "limit"
        assert params["timeinforce"] == "IOC"
        assert Decimal(params["volume"]) == volume
        assert Decimal(params["price"]) == cap_price == Decimal("83333.3")
        assert volume * Decimal(params["price"]) <= 10 < volume * (Decimal(params["price"]) + tick)


# ---------------------------------------------------------------------------- item 4 (B-4)


def test_r5_04a_the_userref_is_negative_per_run_and_carried_by_the_plan() -> None:
    """R5-04a | owner-decision | OD-019 (OD-007 keeps negative int32 userrefs)."""
    plans = [rp.build_plan(Fake5(), "XBTUSD") for _ in range(2)]
    refs = [plan["userref"] for plan in plans]
    assert all(isinstance(r, int) and -(2**31) <= r < 0 for r in refs)
    assert -17 not in refs
    assert refs[0] != refs[1]  # one per run
    fake = Fake5()
    run = rp.run_live(fake, "XBTUSD", plans[0], rp.Redactor(), *r3._vt()[1:])
    assert run.sell_done is True
    assert {p["userref"] for p in base._adds(fake) if "userref" in p} == {str(refs[0])}


def _alien(over: Json) -> Any:  # noqa: ANN401
    """An open sell that carries THIS run's userref but is not this run's order."""

    def factory(fake: Fake5) -> Json | None:
        if fake.run_userref() is None:
            return None
        info: Json = {
            "status": "open",
            "refid": None,
            "userref": fake.run_userref(),
            "opentm": time.time(),
            "vol": "0.0001",
            "vol_exec": "0",
            "_fill": "0.00004",
            "descr": {"pair": "ETHUSD", "type": "sell", "ordertype": "limit", "price": "3000.0"},
        }
        info.update(over)
        return info

    return factory


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"opentm": 1.7e9, "descr": dict(_PAIR_X)},
    ],
    ids=["other-pair", "same-pair-opened-before-the-run"],
)
def test_r5_04b_an_order_of_another_pair_or_run_with_our_userref_is_neither_cancelled_nor_counted(
    over: Json,
) -> None:
    """R5-04b | owner-decision | OD-019: canonical pair and current-run ownership first."""
    fake = Fake5(extra_open={ALIEN: _alien(over)})
    run, _ = _try(fake)
    assert ALIEN not in base._cancels(fake)
    assert ALIEN not in run.created
    assert base._sells(fake) == [Decimal("0.0001")]  # its 0.00004 fill was not subtracted


def _same_account_second_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, iban: str
) -> dict[str, Any]:
    """Checkout 2 holds its lock (during its prompt); checkout 1 runs ANOTHER key."""
    base._sandbox(tmp_path, monkeypatch)
    tools = tmp_path / "checkout2" / "tools"
    tools.mkdir(parents=True)
    copy = tools / "record_private.py"
    copy.write_bytes(base.TOOL.read_bytes())
    spec = importlib.util.spec_from_file_location("record_private_checkout2_r5", copy)
    assert spec is not None and spec.loader is not None
    other = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(other)
    inner: dict[str, Any] = {}
    other_key = {
        "KRAKEN_API_KEY": "ANOTHER-key-same-account-0123456789",
        "KRAKEN_API_SECRET": "c2s=",
    }

    def while_checkout2_holds_its_lock(_prompt: str) -> str:
        first = Fake5()
        first.key_info["iban"] = iban
        inner["code"] = base._cli(
            ["--pair", "XBTUSD", "--live"],
            transport=first,
            input_fn=lambda _: "RECORD LIVE",
            env=other_key,  # a DIFFERENT key
        )
        inner["calls"] = list(first.private_calls)
        return "no"

    virtual = other.virtual_time()
    other.main(
        ["--pair", "XBTUSD", "--live"],
        transport=Fake5(),  # the default iban
        input_fn=while_checkout2_holds_its_lock,
        env=base.LIVE_ENV,
        sleep=virtual[0],
        clock=virtual[1],
    )
    return inner


def test_r5_04c_a_second_key_of_the_same_account_gets_the_same_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-04c | specified | Q-KRK-APIKEY-IBAN-001, OD-019: the lock is per account (iban)."""
    quote("Q-KRK-APIKEY-IBAN-001")
    inner = _same_account_second_run(tmp_path, monkeypatch, base.ACCOUNT_IBAN)
    assert inner["code"] != 0
    assert inner["calls"] == []


def test_r5_04d_guard_a_key_of_another_account_is_not_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-04d | owner-decision | OD-019. GUARD: the per-account lock must not over-block."""
    inner = _same_account_second_run(tmp_path, monkeypatch, "ZZ99 OTHER 0000 0002")
    assert inner["code"] == 0
    assert inner["calls"]


# ---------------------------------------------------------------------------- item 5 (B-5)


def test_r5_05a_every_live_add_order_carries_a_matching_engine_deadline() -> None:
    """R5-05a | specified | Q-KRK-ADD-DEADLINE-001, OD-020: now + 2 s .. now + 60 s, RFC3339."""
    quote("Q-KRK-ADD-DEADLINE-001")
    fake = Fake5(accept_cl_ord_id_close=True)
    r3._complete(fake)
    assert len(fake.add_log) == 4  # entry and flatten of both cycles
    for params, sent_at in fake.add_log:
        text = params.get("deadline", "")
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", text), params
        deadline = calendar.timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))  # UTC
        assert 2 <= deadline - sent_at <= 60, (text, sent_at)


def _first_run_with_an_unresolved_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Fake5, Path]:
    """The entry reply is lost and every scan fails: the order's fate stays unknown."""
    base._sandbox(tmp_path, monkeypatch)
    ref: list[Fake4] = []
    fake = Fake5(
        lose_reply=(2, TimeoutError("timed out")),
        on_private=_fail_after_the_entry(ref, {"OpenOrders", "ClosedOrders"}),
    )
    ref.append(fake)
    assert base._live_main(fake) != 0
    return fake, base._written(rp.PRIVATE_DIR, partial=True)


def test_r5_05b_an_unresolved_order_is_persisted_owner_only_and_without_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-05b | owner-decision | OD-020."""
    _first_run_with_an_unresolved_entry(tmp_path, monkeypatch)
    (record,) = _unresolved_files()
    assert stat.S_IMODE(record.stat().st_mode) & 0o077 == 0
    text = record.read_text(encoding="utf-8")
    assert base.KEY not in text and base.SECRET not in text


def test_r5_05c_guard_a_clean_run_leaves_no_unresolved_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-05c | owner-decision | OD-020. GUARD."""
    base._sandbox(tmp_path, monkeypatch)
    assert base._live_main(Fake5()) == 0
    assert _unresolved_files() == []


def _stale_entry(userref: int) -> Json:
    return {
        "status": "open",
        "refid": None,
        "userref": userref,
        "opentm": time.time(),
        "vol": "0.0001",
        "vol_exec": "0",
        "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "limit", "price": "1.0"},
    }


def test_r5_05d_the_next_live_run_cancels_the_stale_order_before_any_new_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-05d | owner-decision | OD-020: reconcile first, trade after."""
    first, partial = _first_run_with_an_unresolved_entry(tmp_path, monkeypatch)
    assert _unresolved_files(), "run 1 persisted nothing"
    partial.unlink()  # the owner removed the partial fixture of run 1
    userref = first.run_userref()
    assert userref is not None
    second = Fake5(extra_open={STALE: _stale_entry(userref)})
    base._live_main(second)
    calls = second.private_calls
    cancels_at = [
        i for i, (m, p) in enumerate(calls) if (m, p.get("txid")) == ("CancelOrder", STALE)
    ]
    assert cancels_at, "the stale order of the earlier run was never cancelled"
    live_at = [
        i for i, (m, p) in enumerate(calls) if m == "AddOrder" and p.get("validate") != "true"
    ]
    assert all(i > cancels_at[0] for i in live_at)


def test_r5_05e_a_record_that_cannot_be_reconciled_blocks_the_next_live_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-05e | owner-decision | OD-020."""
    _, partial = _first_run_with_an_unresolved_entry(tmp_path, monkeypatch)
    assert _unresolved_files(), "run 1 persisted nothing"
    partial.unlink()
    second = Fake5(on_private=_always_fail({"OpenOrders", "ClosedOrders"}))
    assert base._live_main(second) != 0
    assert _live_adds(second) == []


def test_r5_05f_a_reconciled_record_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-05f | owner-decision | OD-020: nothing of run 1 is open any more: the record goes."""
    _, partial = _first_run_with_an_unresolved_entry(tmp_path, monkeypatch)
    assert _unresolved_files(), "run 1 persisted nothing"
    partial.unlink()
    assert base._live_main(Fake5()) == 0
    assert _unresolved_files() == []


# ---------------------------------------------------------------------------- item 6 (B-6)


def _lost_entry_beyond_the_first_page() -> Fake5:
    return Fake5(
        closes_visible=True,
        closed_includes_entries=True,
        lose_reply=(2, TimeoutError("timed out")),
        userref_filler=120,  # three pages of old orders carry the same userref
        cursor_only=True,  # the deprecated `ofs` is gone
    )


def test_r5_06a_the_entry_of_a_lost_reply_is_found_beyond_the_first_closed_orders_page() -> None:
    """R5-06a | specified | Q-KRK-CLOSED-CURSOR-001, -002, OD-021: pages are chained by cursor."""
    quote("Q-KRK-CLOSED-CURSOR-001")
    quote("Q-KRK-CLOSED-CURSOR-002")
    fake = _lost_entry_beyond_the_first_page()
    _, run = r3._go(fake, TimeoutError)
    assert ENTRY in run.cycles["a_"].entries


def test_r5_06b_closed_orders_requests_use_with_cursor_and_the_returned_cursor() -> None:
    """R5-06b | specified | Q-KRK-CLOSED-CURSOR-001, OD-021: no `ofs`; tokens from cursor.next."""
    quote("Q-KRK-CLOSED-CURSOR-001")
    fake = _lost_entry_beyond_the_first_page()
    r3._go(fake, TimeoutError)
    calls = [p for m, p in fake.private_calls if m == "ClosedOrders"]
    assert calls
    assert all(p.get("with_cursor") == "true" for p in calls)
    assert all(p.get("ofs", "0") == "0" for p in calls)
    issued = {f"cur-{50 * k}" for k in range(1, 20)}  # what Fake3 hands out as cursor.next
    cursors = {p["cursor"] for p in calls if "cursor" in p}
    assert cursors <= issued
    assert "cur-100" in cursors  # it reached the third page of 120 old orders


def test_r5_06c_a_terminal_close_behind_a_full_first_page_is_learned(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-06c | specified | Q-KRK-CLOSED-CURSOR-001, OD-021: the unfiltered lookup pages too."""
    fake = Fake5(
        closed_includes_entries=True,
        closed_filler=120,
        terminal_close="0.0001",
        close_has_userref=False,
        close_inherits_cl_ord_id=False,
        lose_reply=(2, TimeoutError("timed out")),
        cursor_only=True,
    )
    r3._go(fake, TimeoutError)
    err = capsys.readouterr().err
    assert "check whether the released close filled" not in err
    assert base._sell_advice(err) == []


# ---------------------------------------------------------------------------- item 7 (B-7)


@pytest.mark.parametrize("missing", list(base.REQUIRED_PERMISSIONS))
def test_r5_07a_a_key_without_a_required_permission_is_refused_before_any_order(
    missing: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-07a | specified | Q-KRK-APIKEY-PERM-001, -002, -003, OD-022."""
    for quote_id in ("Q-KRK-APIKEY-PERM-001", "Q-KRK-APIKEY-PERM-002", "Q-KRK-APIKEY-PERM-003"):
        quote(quote_id)
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake5()
    fake.key_info["permissions"] = [p for p in fake.key_info["permissions"] if p != missing]
    assert base._live_main(fake) != 0
    assert fake.key_info_at, "GetApiKeyInfo was never asked"
    assert fake.private_calls == []  # no AddOrder (the probe included), no query


def test_r5_07b_the_permissions_are_read_before_the_first_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-07b | owner-decision | OD-022."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake5()
    assert base._live_main(fake) == 0
    first_add = next(i for i, (m, _) in enumerate(fake.private_calls) if m == "AddOrder")
    assert fake.key_info_at
    assert fake.key_info_at[0] <= first_add


@pytest.mark.parametrize("reply", [{}, {"permissions": None}, {"permissions": "everything"}])
def test_r5_07c_a_malformed_key_info_reply_is_refused(
    reply: Json, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-07c | owner-decision | OD-022."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake5()
    fake.key_info = reply
    assert base._live_main(fake) != 0
    assert fake.private_calls == []


def test_r5_07d_a_failing_key_info_call_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-07d | owner-decision | OD-022."""
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake5()
    fake.key_info_error = base._api("GetApiKeyInfo", ["EGeneral:Permission denied"])
    assert base._live_main(fake) != 0
    assert fake.key_info_at
    assert fake.private_calls == []


def test_r5_07e_guard_cancel_and_close_orders_permission_is_not_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-07e | specified | Q-KRK-CANCEL-PERM-001, OD-022. GUARD.

    CancelOrder needs `Create & modify orders` OR `Cancel & close orders`; `modify-trades` is
    already required for AddOrder, so a key without `close-trades` may record.
    """
    quote("Q-KRK-CANCEL-PERM-001")
    base._sandbox(tmp_path, monkeypatch)
    fake = Fake5()
    fake.key_info["permissions"] = [p for p in fake.key_info["permissions"] if p != "close-trades"]
    assert base._live_main(fake) == 0


# ---------------------------------------------------------------------------- item 8 (B-8)


@pytest.mark.parametrize(
    "bad", ["abc", "nan", "inf", "-0.5"], ids=["text", "nan", "inf", "negative"]
)
def test_r5_08_a_malformed_close_fill_does_not_stop_the_cleanup_of_its_siblings(bad: str) -> None:
    """R5-08 | owner-decision | OD-023: finite, non-negative, checked in the per-order handler."""
    fake = Fake5(
        closes_visible=True,
        fail_on="QueryOrders",
        extra_close_fill="0",
        close_vol_exec_text=bad,
    )
    _, run = r3._go(fake, rp.ApiError)
    assert CLOSE_X in base._cancels(fake)  # the later sibling was still cancelled
    assert CLOSE not in run.cycles["a_"].close_fills  # and the bad fill stays UNKNOWN


# ---------------------------------------------------------------------------- item 9 (B-9)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"close_price": "150000.0"}, [Decimal("0.0002498")]),
        ({"close_cost": "7.5"}, [Decimal("0.0002498")]),
        ({"close_oflags": "fciq", "close_price": "150000.0"}, [Decimal("0.00025")]),
    ],
    ids=["fee-over-price", "fee-over-cost-per-volume", "guard-quote-fee-costs-no-base"],
)
def test_r5_09_a_base_fee_on_the_close_fill_is_debited_before_sizing_the_flatten(
    kwargs: Json, expected: list[Decimal]
) -> None:
    """R5-09 | specified | Q-KRK-ADD-OFLAGS-FCIB-001, OD-024.

    The close sold 0.00005 and paid fee 0.03 USD in base (fcib): 0.03 / 150000 = 0.0000002 BTC
    (or cost 7.5 / vol_exec 0.00005 = 150000). Held = 0.0003 - 0.00005 - 0.0000002 = 0.0002498.
    """
    quote("Q-KRK-ADD-OFLAGS-FCIB-001")
    fake = Fake5(
        entry_vol_exec="0.0003",
        close_fill="0.00005",
        close_oflags=kwargs.get("close_oflags", "fcib"),
        close_fee="0.03",
        **{k: v for k, v in kwargs.items() if k != "close_oflags"},
    )
    _try(fake)
    assert base._sells(fake) == expected


# ---------------------------------------------------------------------------- item 10 (B-10)

_SELL_INSTRUCTION = re.compile(r"\bsell (?:the|[0-9])", re.IGNORECASE)


def _no_sell_instruction(err: str) -> None:
    text = err.lower().replace("do not sell", "")
    assert not _SELL_INSTRUCTION.search(text), err
    assert "do not sell" in err.lower()


def test_r5_10a_no_sell_advice_while_the_entry_fill_is_unknown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-10a | owner-decision | OD-025: the entry cannot be looked up, a close may have sold."""
    fake = Fake5(
        closes_visible=True,
        closed_includes_entries=True,
        lose_reply=(2, TimeoutError("timed out")),
        on_private=_always_fail({"ClosedOrders"}),
    )
    r3._go(fake, TimeoutError)
    _no_sell_instruction(capsys.readouterr().err)


def test_r5_10b_no_sell_advice_while_a_close_fill_is_unknown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-10b | owner-decision | OD-025: the entry is known, the close's fill is not."""
    fake = Fake5(closes_visible=True, fail_query_txid=CLOSE)
    r3._go(fake, rp.ApiError)
    _no_sell_instruction(capsys.readouterr().err)


# ---------------------------------------------------------------------------- item 11 (A-1)


def test_r5_11a_a_symlinked_state_dir_is_refused_and_nothing_is_created_through_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-11a | owner-decision | OD-026."""
    real = tmp_path / "real-state"
    real.mkdir()
    link = tmp_path / "link-state"
    link.symlink_to(real)
    monkeypatch.setenv("XDG_STATE_HOME", str(link))
    with pytest.raises(rp.LockError), rp.run_lock(base.KEY):
        pass
    assert list(real.iterdir()) == []


def _boom(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
    raise PermissionError(1, "Operation not permitted")


def _loose_state_dir(mode: int = 0o755) -> Path:
    state = _state_dir()
    state.mkdir(parents=True, mode=0o700)
    state.chmod(mode)
    return state


def test_r5_11b_a_chmod_failure_is_a_lock_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """R5-11b | owner-decision | OD-026: `LockError`, not a bare PermissionError."""
    _loose_state_dir()
    monkeypatch.setattr(os, "chmod", _boom)
    monkeypatch.setattr(os, "fchmod", _boom, raising=False)
    monkeypatch.setattr(Path, "chmod", _boom)
    with pytest.raises(rp.LockError), rp.run_lock(base.KEY):
        pass


def test_r5_11c_main_refuses_with_exit_2_when_chmod_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-11c | owner-decision | OD-026."""
    base._sandbox(tmp_path, monkeypatch)
    _loose_state_dir()
    monkeypatch.setattr(os, "chmod", _boom)
    monkeypatch.setattr(os, "fchmod", _boom, raising=False)
    monkeypatch.setattr(Path, "chmod", _boom)
    fake = Fake5()
    assert base._live_main(fake) == 2
    assert fake.private_calls == []


def test_r5_11d_an_existing_state_dir_with_looser_permissions_is_fixed_or_refused() -> None:
    """R5-11d | owner-decision | OD-026. GUARD (a 0755 dir is already fixed today)."""
    state = _loose_state_dir(0o755)
    try:
        with rp.run_lock(base.KEY):
            pass
    except rp.LockError:
        return
    assert stat.S_IMODE(state.stat().st_mode) == 0o700


def test_r5_11e_an_existing_0500_state_dir_is_fixed_or_refused() -> None:
    """R5-11e | owner-decision | OD-026: it must not stay 0500 and be used."""
    state = _loose_state_dir(0o700)
    rp.account_lock_path(base.KEY).touch(mode=0o600)  # so that opening it needs no new entry
    state.chmod(0o500)
    used_with_mode: int | None = None
    try:
        with rp.run_lock(base.KEY):
            used_with_mode = stat.S_IMODE(state.stat().st_mode)
    except rp.LockError:
        return  # refusing is allowed
    finally:
        state.chmod(0o700)  # let the temp dir be cleaned up
    assert used_with_mode == 0o700


# ---------------------------------------------------------------------------- item 12 (A-5, N1)


@pytest.mark.parametrize("opentm", ["missing", "null", "malformed"])
def test_r5_12_a_historical_buy_without_a_usable_opentm_is_not_the_lost_entry(opentm: str) -> None:
    """R5-12 | owner-decision | OD-027 (OD-008): missing and null are rejected like malformed.

    "malformed" is a GUARD (rejected today). The old buy carries THIS run's userref, the same
    pair and a missing/null/garbage opentm; the real entry only shows up 6 virtual seconds later.
    """
    old: Json = {
        "status": "closed",
        "vol": "0.0005",
        "vol_exec": "0.0005",
        "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "market"},
    }
    if opentm == "null":
        old["opentm"] = None
    elif opentm == "malformed":
        old["opentm"] = "not-a-time"
    state, sleep, clock = r3._vt()
    fake = Fake5(
        vt=state,
        closes_visible=True,
        closed_includes_entries=True,
        lose_reply=(2, TimeoutError("timed out")),
        delayed_entry_s=6.0,
        old_orders=[(r4.OLD, old)],
    )
    _, run = r3._go(fake, TimeoutError, sleep, clock)
    cycle = run.cycles["a_"]
    assert r4.OLD not in cycle.entries
    assert ENTRY in cycle.entries
    assert cycle.entry_exec == Decimal("0.0001")  # not the old order's 0.0005


# ---------------------------------------------------------------------------- item 13 (A-7)


def test_r5_13a_one_half_fill_listed_twice_in_the_flatten_reply_counts_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-13a | owner-decision | OD-028: 0.00005 of the requested 0.0001 is not a flat position."""
    fake = Fake5(flatten_override="0.00005", flatten_dup=True)
    run, _ = _try(fake)
    assert run.sell_done is False
    assert run.cycles["a_"].flatten_exec == Decimal("0.00005")
    assert "DID NOT COMPLETE" in capsys.readouterr().err


def test_r5_13b_the_fixture_findings_dedupe_the_flatten_legs() -> None:
    """R5-13b | owner-decision | OD-028."""
    half = {"status": "closed", "vol": "0.00005", "vol_exec": "0.00005"}
    steps = r4._redacted_steps([("TXID-4", half), ("TXID-4", half)])  # requested 0.0001
    assert rp.findings(steps)["a_flatten_confirmed"] is False


# ---------------------------------------------------------------------------- item 14 (A-8)


def test_r5_14a_a_sibling_visible_only_in_closed_orders_after_the_flatten_makes_the_run_incomplete(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-14a | owner-decision | OD-029: acknowledged cycles look in ClosedOrders for children."""
    fake = Fake5(ghost_close=(GHOST, "0.00004"), ghost_after_flatten=True)
    run, _ = _try(fake)
    assert run.sell_done is False
    assert "DID NOT COMPLETE" in capsys.readouterr().err


def test_r5_14b_a_failure_of_leg_b_does_not_hide_the_late_fill_of_leg_a(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-14b | owner-decision | OD-029: leg A's late sibling sold 0.00004 on top of its flatten."""
    state, sleep, clock = r3._vt()
    fake = Fake5(
        vt=state,
        accept_cl_ord_id_close=True,
        extra_close_fill="0.00004",
        sibling_after_s=6.0,
        fail_query_txid=ENTRY_B,
    )
    _, run = r3._go(fake, rp.ApiError, sleep, clock)
    assert CLOSE_X in base._cancels(fake)
    assert run.cycles["a_"].flat is False
    assert "Cycle A" in capsys.readouterr().err


# ---------------------------------------------------------------------------- item 15 (A-9)


def test_r5_15_unsent_dust_advice_names_the_residual_left_after_the_cleanup(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """R5-15 | owner-decision | OD-030 (OD-009).

    0.0003 bought, CLOSE sold 0.00025 (0.00005 left: dust, nothing sent), then a late sibling
    sold 0.00003: really left 0.00002, not 0.00005.
    """
    state, sleep, clock = r3._vt()
    fake = Fake5(
        vt=state,
        entry_vol_exec="0.0003",
        close_fill="0.00025",
        extra_close_fill="0.00003",
        sibling_after_s=6.0,
    )
    r3._go(fake, RuntimeError, sleep, clock)
    err = capsys.readouterr().err
    assert CLOSE_X in base._cancels(fake)
    match = re.search(r"leftover ([0-9.]+)", err)
    assert match is not None, err
    assert Decimal(match.group(1)) == Decimal("0.00002")


# ---------------------------------------------------------------------------- item 17 (A-11)


@pytest.mark.parametrize("junk", ["5", "-17", "not-a-txid", "OAAAAA-11111"])
def test_r5_17a_a_validate_probe_reply_id_that_is_not_a_txid_never_reaches_cancel_order(
    junk: str,
) -> None:
    """R5-17a | specified | Q-KRK-CANCEL-001, OD-032: CancelOrder also accepts a userref."""
    quote("Q-KRK-CANCEL-001")
    fake = Fake5(probe_ok=True, probe_txids=[junk], accept_cl_ord_id_close=True)
    _, exc = _try(fake)
    assert exc is not None  # the probe returned an order id: the run stops
    assert junk not in base._cancels(fake)
    assert all(rp.TXID_RE.fullmatch(txid) for txid in base._cancels(fake))


def test_r5_17b_guard_a_well_formed_probe_reply_id_is_still_cancelled() -> None:
    """R5-17b | owner-decision | OD-032. GUARD."""
    fake = Fake5(probe_ok=True, probe_txids=[PROBE_TXID], accept_cl_ord_id_close=True)
    _try(fake)
    assert PROBE_TXID in base._cancels(fake)


def _junk_key_order(side: str) -> Any:  # noqa: ANN401
    def factory(fake: Fake5) -> Json | None:
        if fake.run_userref() is None:
            return None
        return {
            "status": "open" if side == "sell" else "closed",
            "refid": None,
            "userref": fake.run_userref(),
            "opentm": time.time(),
            "vol": "0.0001",
            "vol_exec": "0.0001" if side == "buy" else "0",
            "descr": {"pair": "XBTUSD", "type": side, "ordertype": "limit", "price": "1.0"},
        }

    return factory


def test_r5_17c_an_open_orders_key_that_is_not_a_txid_is_never_tracked_or_cancelled() -> None:
    """R5-17c | owner-decision | OD-032: a key `5` is a user reference, not an order id."""
    fake = Fake5(extra_open={"5": _junk_key_order("sell")})
    run, _ = _try(fake)
    assert "5" not in base._cancels(fake)
    assert "5" not in run.created


def test_r5_17d_a_closed_orders_key_that_is_not_a_txid_is_never_taken_for_the_entry() -> None:
    """R5-17d | owner-decision | OD-032."""
    fake = Fake5(
        closes_visible=True,
        closed_includes_entries=True,
        lose_reply=(2, TimeoutError("timed out")),
        extra_closed={"5": _junk_key_order("buy")},
    )
    _, run = r3._go(fake, TimeoutError)
    cycle = run.cycles["a_"]
    assert "5" not in cycle.entries
    assert "5" not in run.created
    assert all(rp.TXID_RE.fullmatch(txid) for txid in base._cancels(fake))


# ---------------------------------------------------------------------------- item 18 (A-13)


@pytest.mark.parametrize(
    "echoed",
    [f"x{NONCE}", "OXXXXX-11111-XXXXXX", "A" * 40],
    ids=["nonce", "unknown-txid", "credential-like"],
)
def test_r5_18a_a_cl_ord_id_that_is_not_ours_is_scrubbed(echoed: str) -> None:
    """R5-18a | owner-decision | OD-033: only a plain UUID (the recorder's own) is kept raw."""
    red = rp.Redactor()
    out = rp.redact_order({"status": "open", "cl_ord_id": echoed}, red)
    assert echoed not in json.dumps(out)
    assert "cl_ord_id" in out  # still recorded, scrubbed


def test_r5_18b_guard_our_own_uuid_cl_ord_id_is_kept() -> None:
    """R5-18b | owner-decision | OD-033. GUARD."""
    own = str(uuid.uuid4())
    out = rp.redact_order({"status": "open", "cl_ord_id": own}, rp.Redactor())
    assert out["cl_ord_id"] == own


@pytest.mark.parametrize(
    "refid",
    [int(NONCE), float(NONCE), [NONCE], {"k": NONCE}, f"nonce.{NONCE}"],
    ids=["int", "float", "list", "dict", "text"],
)
def test_r5_18c_a_non_string_or_nonce_carrying_refid_is_scrubbed(refid: Any) -> None:  # noqa: ANN401
    """R5-18c | owner-decision | OD-033 ("text" is a GUARD: a string refid is a placeholder)."""
    out = rp.redact_order({"status": "open", "refid": refid}, rp.Redactor())
    assert NONCE not in json.dumps(out)


@pytest.mark.parametrize(
    "reply",
    [
        {"count": int(NONCE), "pending": True},
        {"count": 1, "pending": f"nonce.{NONCE}"},
        {"count": NONCE, "pending": [NONCE]},
    ],
    ids=["count", "pending", "both-as-text"],
)
def test_r5_18d_cancel_order_count_and_pending_never_carry_a_nonce_into_the_fixture(
    reply: Json,
) -> None:
    """R5-18d | owner-decision | OD-033. Non-vacuous: the cancel step IS recorded."""
    fake = Fake5(cancel_reply=reply)
    run = r3._complete(fake)
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    cancels = [s for s in fixture["steps"] if s["endpoint"] == "CancelOrder"]
    assert cancels
    assert all("count" in s["response"]["result"] for s in cancels)
    assert NONCE not in json.dumps(fixture)


def test_r5_18e_guard_an_ordinary_cancel_reply_is_recorded_unchanged() -> None:
    """R5-18e | owner-decision | OD-033. GUARD."""
    fake = Fake5(cancel_reply={"count": 1, "pending": True})
    run = r3._complete(fake)
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    cancels = [s for s in fixture["steps"] if s["endpoint"] == "CancelOrder"]
    assert cancels
    assert all(s["response"]["result"] == {"count": 1, "pending": True} for s in cancels)
