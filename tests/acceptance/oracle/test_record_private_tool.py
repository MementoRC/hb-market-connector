"""Offline tests for tools/record_private.py (no network, no keys, fake transport only)."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import importlib.util
import json
import re
import sys
import time
import tomllib
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

TOOL = Path(__file__).resolve().parent / "tools" / "record_private.py"
spec = importlib.util.spec_from_file_location("record_private_under_test", TOOL)
assert spec is not None and spec.loader is not None
rp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rp)

KEY = "TESTKEY-not-a-real-key-1234567890"
SECRET = "VEVTVFNFQ1JFVC1ub3QtcmVhbC0xMjM0NTY3ODkw"
ENTRY = "OAAAAA-11111-AAAAAA"
CLOSE = "OBBBBB-22222-BBBBBB"
SELL = "OCCCCC-33333-CCCCCC"
FOREIGN = "OZZZZZ-99999-ZZZZZZ"

PAIR_INFO = {
    "base": "XXBT",
    "quote": "ZUSD",
    "lot_decimals": 8,
    "pair_decimals": 1,
    "ordermin": "0.0001",
    "costmin": "0.5",
    "fees": [[0, 0.4], [10000, 0.35]],
}


ENTRY_B = "ODDDDD-44444-DDDDDD"
CLOSE_B = "OEEEEE-55555-EEEEEE"
SELL_B = "OFFFFF-66666-FFFFFF"
EXCLUSIVE_ERROR = "EGeneral:Invalid arguments:request cannot contain both userref and cl_ord_id"
CL_ORD_ID_CLOSE_ERROR = "EOrder:cl_ord_id is not supported on conditional close"
CLOSE_X = "OHHHHH-88888-HHHHHH"  # a second released close of cycle A's entry (N2)
PROBE_TXID = "OPPPPP-00000-PPPPPP"
# The planned (dry-run) request list: unchanged by round 2.
CYCLE_METHODS = ["AddOrder", "QueryOrders", "OpenOrders", "CancelOrder", "AddOrder", "QueryOrders"]
# What a recorded cycle must contain, in this order, as a SUBSEQUENCE of its steps: round 2 reads
# the close back (a_close_query_orders) after EVERY cancel, so extra recorded steps are allowed.
RECORDED_CYCLE = [*CYCLE_METHODS[:4], "QueryOrders", "AddOrder", "QueryOrders"]
CLOSES = {ENTRY: CLOSE, ENTRY_B: CLOSE_B}
FLATTENS = (SELL, SELL_B)


CLOSE_OF = {close: entry for entry, close in CLOSES.items()}
# Round 5 (OD-022, OD-019): the answer of GetApiKeyInfo. Permission names and the `iban` field come
# from the stored Kraken spec (Q-KRK-APIKEY-PERM-001..003, Q-KRK-APIKEY-IBAN-001).
ACCOUNT_IBAN = "AA00 TEST 0000 0001"
REQUIRED_PERMISSIONS = ("query-open-trades", "query-closed-trades", "modify-trades")
KEY_INFO = {
    "api_key_name": "oracle-test",
    "permissions": ["query-funds", *REQUIRED_PERMISSIONS, "close-trades"],
    "iban": ACCOUNT_IBAN,
}
FAKE_DEFAULTS: dict[str, Any] = {
    "last_prices": ["100000.0"],  # one price per Ticker call (the last one repeats)
    "probe_errors": None,  # error list for a validate probe (None: the live mutual-exclusion rule)
    "close_errors": None,  # error list for the rejected cl_ord_id + close entry
    "lose_reply": None,  # (n, exception): the n-th AddOrder is PLACED, then the reply is lost
    "closes_visible": False,  # released closes show in OpenOrders without an entry query
    "extra_entry_txid": None,  # the first live AddOrder reply carries a second txid
    "cancel_count": 1,
    "cancel_pending": False,
    "close_fill": "0",  # volume the released close executed before it was cancelled
    "entry_vol_exec": "0.0001",
    "flatten_status": "closed",
    "fail_query_txid": None,  # every QueryOrders of this txid raises
    "fail_exc": None,  # raised instead of the injected ApiError
    "fail_leak": "",  # text appended to the injected error (response data)
    "extra_descr": None,  # extra keys added to every descr the exchange returns
    "echo_userref_on_entry": True,
    "close_has_userref": True,
    "entry_open_polls": 0,  # QueryOrders answers "open" this many times per entry
    "close_visible_after": 0,  # OpenOrders calls that do not yet show the released close
    "close_refid": None,  # refid the released close carries (None: its entry txid)
    "quote": "ZUSD",  # quote currency AssetPairs reports (None: the key is omitted)
    "on_private": None,  # callable(method) run at the start of every private call
    "extra_entry_vol_exec": "0",  # vol_exec of the second entry txid (extra_entry_txid)
    "extra_close_fill": None,  # a SECOND released close (CLOSE_X) of entry A that filled this much
    "extra_close_delay": 0,  # OpenOrders calls CLOSE_X stays hidden beyond close_visible_after
    "entry_omit_vol_exec": False,  # QueryOrders of an entry has no vol_exec key
    "close_omit_vol_exec": False,  # QueryOrders of a released close has no vol_exec key
    "entry_fee": None,  # fee string on the entry QueryOrders (None: the default quote fee)
    "entry_oflags": None,  # oflags string on the entry QueryOrders ("fcib": fee in base)
    "cancel_pending_polls": 0,  # with cancel_pending: reads that still show a cancelled order open
    "cancel_exc": None,  # {txid: exception} raised ONCE by the first CancelOrder of that txid
    "close_error_txids": None,  # txids the tolerated cl_ord_id rejection ALSO carries
    "probe_txids": None,  # txids a validate=true success reply carries
    "entry_price": None,  # round 3 (#9): average price string on the entry QueryOrders
    "entry_cost": None,  # round 3 (#9): total cost string on the entry QueryOrders
}


def _api(method: str, errors: list[str]) -> Any:  # noqa: ANN401
    return rp.ApiError(f"{method} returned error {errors!r}", list(errors))


class FakeKraken:
    """Scripted transport mirroring the live rules: userref and cl_ord_id are mutually exclusive.

    `fail_on` makes the `fail_at`-th call to that private method raise. Live AddOrders get the
    txids ENTRY, SELL (cycle A) then ENTRY_B, SELL_B (cycle B); `validate=true` places nothing.
    Further knobs are listed in FAKE_DEFAULTS. Round 2 (N14): a cancelled order stays queryable
    (status "canceled" and its vol_exec, after `cancel_pending_polls` reads when the cancel is
    pending), open flatten orders are listed in OpenOrders, and ClosedOrders / QueryOrders answer
    for a flatten by its cl_ord_id.
    """

    def __init__(
        self,
        fail_on: str | None = None,
        fail_at: int = 1,
        probe_ok: bool = False,
        close_inherits_cl_ord_id: bool = True,
        flatten_vol_exec: str | None = None,
        reject_cl_ord_id_close: bool = True,
        cl_ord_id_close_error: str = CL_ORD_ID_CLOSE_ERROR,
        **opts: Any,  # noqa: ANN401
    ) -> None:
        unknown = set(opts) - set(FAKE_DEFAULTS)
        assert not unknown, unknown
        self.o: dict[str, Any] = {**FAKE_DEFAULTS, **opts}
        self.reject_cl_ord_id_close = reject_cl_ord_id_close
        self.cl_ord_id_close_error = cl_ord_id_close_error
        self.private_calls: list[tuple[str, dict[str, str]]] = []
        self.public_calls: list[str] = []
        self.fail_on = fail_on
        self.fail_at = fail_at
        self.probe_ok = probe_ok
        self.close_inherits_cl_ord_id = close_inherits_cl_ord_id
        self.flatten_vol_exec = flatten_vol_exec
        self.counts: dict[str, int] = {}
        self.live_txids = [ENTRY, SELL, ENTRY_B, SELL_B]
        self.sent: dict[str, dict[str, str]] = {}
        self.queried: set[str] = set()
        self.cancelled: set[str] = set()
        self.entry_polls: dict[str, int] = {}
        self.pending_reads: dict[str, int] = {}
        self.open_log: list[set[str]] = []  # the txids every OpenOrders reply listed
        self.cancel_exc_used: set[str] = set()
        # GetApiKeyInfo is a read-only preflight: it is NOT in private_calls (which keeps meaning
        # "orders and account data"); key_info_at has len(private_calls) at each such call.
        self.key_info: dict[str, Any] = copy.deepcopy(KEY_INFO)
        self.key_info_error: BaseException | None = None
        self.key_info_at: list[int] = []

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        self.public_calls.append(method)
        if method == "Time":
            # Round 6b (OD-044): a live run needs a usable integer `unixtime` (Q-KRK-TIME-002);
            # this base fake used to answer Time with Ticker data, which the recorder ignored.
            return {"unixtime": int(time.time()), "rfc1123": "Mon, 07 Dec 26 00:00:00 +0000"}
        if method == "AssetPairs":
            info = {**PAIR_INFO, "quote": self.o["quote"]}
            if self.o["quote"] is None:
                info.pop("quote")
            return {"XXBTZUSD": info}
        prices = self.o["last_prices"]
        price = prices[min(self.public_calls.count("Ticker") - 1, len(prices) - 1)]
        return {"XXBTZUSD": {"c": [price, "0.1"], "a": [price, "1", "1"]}}  # ask == last

    def _descr(self, base: dict[str, Any]) -> dict[str, Any]:
        return {**base, **(self.o["extra_descr"] or {})}

    def _maybe_fail(self, method: str, params: dict[str, str]) -> None:
        by_call = self.fail_on == method and self.counts[method] == self.fail_at
        by_txid = (
            method == "QueryOrders"
            and self.o["fail_query_txid"] is not None
            and params.get("txid") == self.o["fail_query_txid"]
        )
        if not (by_call or by_txid):
            return
        if self.o["fail_exc"] is not None:
            raise self.o["fail_exc"]
        text = f"EGeneral:Injected {self.o['fail_leak']}".strip()
        raise _api(method, [text])

    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        if method == "GetApiKeyInfo":
            self.key_info_at.append(len(self.private_calls))
            if self.key_info_error is not None:
                raise self.key_info_error
            return copy.deepcopy(self.key_info)
        self.private_calls.append((method, dict(params)))
        self.counts[method] = self.counts.get(method, 0) + 1
        if self.o["on_private"] is not None:
            self.o["on_private"](method)
        self._maybe_fail(method, params)
        if method == "AddOrder":
            return self._add_order(params)
        if method == "QueryOrders":
            return self._query_orders(params["txid"])
        if method == "OpenOrders":
            listing = self._open_orders()
            self.open_log.append(set(listing))
            return {"open": listing}
        if method == "ClosedOrders":
            closed = self._closed_orders()
            return {"closed": closed, "count": len(closed)}
        if method == "CancelOrder":
            exc = (self.o["cancel_exc"] or {}).get(params["txid"])
            if exc is not None and params["txid"] not in self.cancel_exc_used:
                self.cancel_exc_used.add(params["txid"])
                raise exc
            self.cancelled.add(params["txid"])
            out: dict[str, Any] = {"count": self.o["cancel_count"]}
            if self.o["cancel_pending"]:
                out["pending"] = True
            return out
        raise AssertionError(method)

    def _add_order(self, params: dict[str, str]) -> dict[str, Any]:
        both = "userref" in params and "cl_ord_id" in params
        validate = params.get("validate") == "true"
        if validate and self.o["probe_errors"] is not None:
            raise _api("AddOrder", self.o["probe_errors"])
        if both and not (validate and self.probe_ok):
            raise _api("AddOrder", [EXCLUSIVE_ERROR])
        has_close = any(k.startswith("close[") for k in params)
        if "cl_ord_id" in params and has_close and self.reject_cl_ord_id_close:
            err = _api("AddOrder", self.o["close_errors"] or [self.cl_ord_id_close_error])
            if self.o["close_error_txids"]:
                err.txids = list(self.o["close_error_txids"])
            raise err
        if validate:
            probe_reply: dict[str, Any] = {
                "descr": self._descr({"order": "buy 0.00010000 XBTUSD @ market"})
            }
            if self.o["probe_txids"]:
                probe_reply["txid"] = list(self.o["probe_txids"])
            return probe_reply
        txid = self.live_txids.pop(0)
        self.sent[txid] = dict(params)
        reply: dict[str, Any] = {"descr": self._descr({"order": f"order {txid}"}), "txid": [txid]}
        if self.o["extra_entry_txid"] and txid == ENTRY:
            reply["txid"].append(self.o["extra_entry_txid"])
        lose = self.o["lose_reply"]
        if lose is not None and self.counts["AddOrder"] == lose[0]:
            raise lose[1]
        return reply

    def _identity(self, entry: str) -> dict[str, Any]:
        sent = self.sent[entry]
        out: dict[str, Any] = {}
        if "userref" in sent:
            out["userref"] = int(sent["userref"])
        if "cl_ord_id" in sent:
            out["cl_ord_id"] = sent["cl_ord_id"]
        return out

    def _final(self, txid: str) -> bool:
        """True once a cancelled order is terminal; each earlier read still shows it open."""
        if txid not in self.cancelled:
            return False
        polls = self.o["cancel_pending_polls"] if self.o["cancel_pending"] else 0
        seen = self.pending_reads.get(txid, 0)
        if seen >= polls:
            return True
        self.pending_reads[txid] = seen + 1
        return False

    def _flatten_info(self, txid: str) -> dict[str, Any]:
        sent = self.sent[txid]
        status = self.o["flatten_status"]
        if status == "open" and self._final(txid):
            status = "canceled"
        info: dict[str, Any] = {
            "status": status,
            "vol": sent["volume"],
            "vol_exec": self.flatten_vol_exec or sent["volume"],
            "opentm": time.time(),
            "descr": self._descr({"pair": "XBTUSD", "type": "sell", "ordertype": "market"}),
        }
        if "cl_ord_id" in sent:
            info["cl_ord_id"] = sent["cl_ord_id"]
        return info

    def _close_info(self, txid: str) -> dict[str, Any]:
        fill = self.o["extra_close_fill"] if txid == CLOSE_X else self.o["close_fill"]
        filled = Decimal(fill) >= Decimal("0.0001")
        status = "closed" if filled else ("canceled" if self._final(txid) else "open")
        info: dict[str, Any] = {
            "status": status,
            "vol": "0.0001",
            "vol_exec": fill,
            "descr": self._descr({"pair": "XBTUSD", "type": "sell", "ordertype": "limit"}),
        }
        if self.o["close_omit_vol_exec"]:
            info.pop("vol_exec")
        return info

    def _closed_orders(self) -> dict[str, Any]:
        """Terminal flatten orders of this run (with their cl_ord_id), as ClosedOrders lists."""
        out: dict[str, Any] = {}
        for txid in FLATTENS:
            if txid in self.sent:
                info = self._flatten_info(txid)
                if info["status"] in ("closed", "canceled"):
                    out[txid] = info
        return out

    def _query_orders(self, txid: str) -> dict[str, Any]:
        txid = next((t for t, s in self.sent.items() if s.get("cl_ord_id") == txid), txid)
        descr = self._descr({"pair": "XBTUSD", "type": "buy", "ordertype": "market"})
        extra = self.o["extra_entry_txid"]
        known = {ENTRY, ENTRY_B, *FLATTENS, *CLOSE_OF, CLOSE_X, extra}
        if txid not in known or (txid in FLATTENS and txid not in self.sent):
            raise _api("QueryOrders", ["EOrder:Unknown order"])
        if txid in FLATTENS:
            return {txid: self._flatten_info(txid)}
        if txid in CLOSE_OF or txid == CLOSE_X:
            return {txid: self._close_info(txid)}
        self.entry_polls[txid] = self.entry_polls.get(txid, 0) + 1
        vol_exec = self.o["extra_entry_vol_exec"] if txid == extra else self.o["entry_vol_exec"]
        info: dict[str, Any] = {
            "status": "open" if self.entry_polls[txid] <= self.o["entry_open_polls"] else "closed",
            "vol": "0.0001",
            "vol_exec": vol_exec,
            "opentm": time.time(),  # round 5 (OD-027): orders of this run are opened "now"
            "fee": self.o["entry_fee"] or "0.04",
            "trades": ["TRADE-ID-1"],
            "descr": descr,
        }
        if self.o["entry_oflags"]:
            info["oflags"] = self.o["entry_oflags"]
        if self.o["entry_price"] is not None:
            info["price"] = self.o["entry_price"]
        if self.o["entry_cost"] is not None:
            info["cost"] = self.o["entry_cost"]
        if self.o["entry_omit_vol_exec"]:
            info.pop("vol_exec")
        if info["status"] == "closed":
            self.queried.add(txid)
        if txid in CLOSES:
            info.update(self._identity(txid))
            if not self.o["echo_userref_on_entry"]:
                info.pop("userref", None)
        return {txid: info}

    def _open_orders(self) -> dict[str, Any]:
        open_orders: dict[str, Any] = {
            FOREIGN: {
                "status": "open",
                "refid": None,
                "userref": 5,
                "descr": self._descr({"pair": "ETHUSD"}),
            }
        }
        polls = self.counts.get("OpenOrders", 0)
        pairs = list(CLOSES.items())
        if self.o["extra_close_fill"] is not None:
            pairs.append((ENTRY, CLOSE_X))
        for entry, close in pairs:
            placed = entry in (self.sent if self.o["closes_visible"] else self.queried)
            delay = self.o["close_visible_after"] + (
                self.o["extra_close_delay"] if close == CLOSE_X else 0
            )
            if not placed or polls <= delay or self._final(close):
                continue
            identity = self._identity(entry)
            if not self.close_inherits_cl_ord_id:
                identity.pop("cl_ord_id", None)
            if not self.o["close_has_userref"]:
                identity.pop("userref", None)
            open_orders[close] = {
                "status": "open",
                "refid": self.o["close_refid"] or entry,
                "opentm": time.time(),
                **identity,
                "descr": self._descr(
                    {"pair": "XBTUSD", "type": "sell", "ordertype": "limit", "price": "150000.0"}
                ),
            }
        for txid in FLATTENS:
            if txid in self.sent and self.o["flatten_status"] == "open":
                info = self._flatten_info(txid)
                if info["status"] == "open":
                    open_orders[txid] = {**info, "refid": None, "opentm": time.time()}
        return open_orders


def _ticking_clock(step: float) -> Any:  # noqa: ANN401
    """A clock that advances `step` seconds per call, so poll timeouts expire without sleeping."""
    state = {"now": 0.0}

    def clock() -> float:
        state["now"] += step
        return state["now"]

    return clock


def _no_sleep(_: float) -> None:
    return None


def _live(fake: FakeKraken) -> Any:  # noqa: ANN401
    red = rp.Redactor()
    plan = rp.build_plan(fake, "XBTUSD")
    return rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep), red


def _accepting(**kwargs: Any) -> FakeKraken:  # noqa: ANN401
    """A fake that ACCEPTS cl_ord_id on a conditional close, so cycle B runs in full."""
    return FakeKraken(reject_cl_ord_id_close=False, **kwargs)


def _fixture(fake: FakeKraken) -> Any:  # noqa: ANN401
    run, _ = _live(fake)
    return rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)


def _steps(fixture: Any, prefix: str, endpoint: str | None = None) -> list[Any]:  # noqa: ANN401
    return [
        s
        for s in fixture["steps"]
        if s["step"].startswith(prefix) and (endpoint is None or s["endpoint"] == endpoint)
    ]


def _adds(fake: FakeKraken) -> list[dict[str, str]]:
    return [p for m, p in fake.private_calls if m == "AddOrder"]


def _endpoints(fixture: Any, prefix: str) -> list[str]:  # noqa: ANN401
    return [s["endpoint"] for s in _steps(fixture, prefix)]


def _contains_in_order(have: list[str], want: list[str]) -> bool:
    it = iter(have)
    return all(item in it for item in want)


def _step(fixture: Any, name: str) -> Any:  # noqa: ANN401
    (found,) = [s for s in fixture["steps"] if s["step"] == name]
    return found


def test_plan_volume_is_max_of_ordermin_and_costmin_rounded_up() -> None:
    high = rp.plan_order(PAIR_INFO, rp.Decimal("100000.0"))  # costmin volume 0.000005 < ordermin
    assert high["volume"] == rp.Decimal("0.0001")
    low = rp.plan_order(
        PAIR_INFO, rp.Decimal("3")
    )  # costmin volume 0.1666... > ordermin, rounded up
    assert low["volume"] == rp.Decimal("0.16666667")
    assert high["close_price"] == rp.Decimal("150000.0")


def test_redaction_keeps_refid_to_entry_placeholder_and_strips_secrets() -> None:
    fake = _accepting()
    run, red = _live(fake)
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    text = json.dumps(fixture)
    open_step = _steps(fixture, "a_", "OpenOrders")[0]
    orders = open_step["response"]["result"]["open"]
    entry_ph = _steps(fixture, "a_", "AddOrder")[0]["response"]["result"]["txid"][0]
    assert entry_ph == "TXID-1"
    (close_ph,) = orders
    assert orders[close_ph]["refid"] == entry_ph
    assert orders[close_ph]["userref"] == int(_adds(fake)[1]["userref"])  # round 5 (OD-019)
    assert "cl_ord_id" not in orders[close_ph]
    assert "other_open_orders_dropped" not in open_step["response"]["result"]
    b_open = _steps(fixture, "b_", "OpenOrders")[0]["response"]["result"]["open"]
    b_entry_ph = _steps(fixture, "b_", "AddOrder")[0]["response"]["result"]["txid"][0]
    (b_close_ph,) = b_open
    assert b_entry_ph not in (entry_ph, close_ph)
    assert b_open[b_close_ph]["refid"] == b_entry_ph
    assert "userref" not in b_open[b_close_ph]
    assert b_open[b_close_ph]["cl_ord_id"] == _adds(fake)[3]["cl_ord_id"]
    for leaked in (
        ENTRY,
        CLOSE,
        SELL,
        ENTRY_B,
        CLOSE_B,
        SELL_B,
        FOREIGN,
        "TRADE-ID-1",
        KEY,
        SECRET,
        '"opentm"',
        '"fee"',
        '"trades"',
        '"API-Sign"',
    ):
        assert leaked not in text
    assert fixture["findings"]["C-001_released_close_refid_equals_entry_txid"] is True
    assert fixture["findings"]["C-001_released_close_inherits_userref"] is True
    assert fixture["findings"]["C-001_released_close_cl_ord_id_present"] is True
    assert fixture["findings"]["C-002_negative_userref_echoed_in_open_orders"] is True
    assert fixture["findings"]["userref_and_cl_ord_id_mutually_exclusive"] is True
    assert fixture["provenance"]["recorded_by"] == "owner"
    assert fixture["provenance"]["complete"] is True


def test_write_fixture_refuses_leaks_and_writes_clean_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rp, "PRIVATE_DIR", tmp_path)
    run, red = _live(_accepting())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    path = rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")
    assert path.name == "kraken_c001_c002_2026-12-05.json"
    leaky = {**fixture, "note": ENTRY}
    with pytest.raises(RuntimeError, match="leak"):
        rp.write_fixture(leaky, red, KEY, SECRET, "2026-12-05")
    with pytest.raises(RuntimeError, match="credential"):
        rp.write_fixture({**fixture, "note": SECRET}, red, KEY, SECRET, "2026-12-05")


def test_dry_run_makes_no_private_calls(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeKraken()
    code = rp.main(["--pair", "XBTUSD"], transport=fake, env={})
    out = capsys.readouterr().out
    assert code == 0
    assert fake.private_calls == []
    assert "DRY RUN" in out
    assert "AddOrder" in out and '"userref": "-' in out  # round 5 (OD-019): a per-run negative ref


def test_live_gate_needs_flag_and_exact_phrase() -> None:
    def refuse(_: str) -> str:
        raise AssertionError("must not prompt without --live")

    assert rp.live_confirmed(False, refuse) is False
    assert rp.live_confirmed(True, lambda _: "record live") is False
    assert rp.live_confirmed(True, lambda _: "RECORD LIVE ") is False
    assert rp.live_confirmed(True, lambda _: "RECORD LIVE") is True


def test_live_with_wrong_phrase_sends_nothing() -> None:
    fake = FakeKraken()
    env = {"KRAKEN_API_KEY": KEY, "KRAKEN_API_SECRET": SECRET}
    code = rp.main(
        ["--pair", "XBTUSD", "--live"], transport=fake, input_fn=lambda _: "yes", env=env
    )
    assert code == 2
    assert fake.private_calls == []


def test_live_without_keys_sends_nothing() -> None:
    fake = FakeKraken()
    code = rp.main(
        ["--pair", "XBTUSD", "--live"], transport=fake, input_fn=lambda _: "RECORD LIVE", env={}
    )
    assert code == 2
    assert fake.private_calls == []


def test_finally_cancels_created_orders_on_injected_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(fail_on="QueryOrders")
    red = rp.Redactor()
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError):
        rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep)
    cancels = [p for m, p in fake.private_calls if m == "CancelOrder"]
    assert cancels == [{"txid": ENTRY}]
    assert all(m != "CancelAll" for m, _ in fake.private_calls)
    assert "flatten" in capsys.readouterr().err


def test_finally_cancels_unseen_released_close_by_refid() -> None:
    fake = FakeKraken(fail_on="CancelOrder")  # the cancel of the close fails first
    red = rp.Redactor()
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError):
        rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep)
    cancels = [p["txid"] for m, p in fake.private_calls if m == "CancelOrder"]
    assert cancels == [CLOSE, CLOSE]  # the failed attempt, then the cleanup retry
    assert FOREIGN not in cancels  # foreign orders are never touched


def test_cycle_b_entry_sends_non_empty_cl_ord_id_and_fixture_keeps_it() -> None:
    fake = _accepting()
    fixture = _fixture(fake)
    sent = _adds(fake)[3]  # probe, A entry, A flatten, B entry, B flatten
    assert sent.get("cl_ord_id")
    entry_step = _steps(fixture, "b_", "AddOrder")[0]
    assert entry_step["request"].get("cl_ord_id") == sent["cl_ord_id"]


def test_request_plan_is_probe_then_two_cycles_in_order() -> None:
    plan = rp.plan_order(PAIR_INFO, rp.Decimal("100000.0"))
    reqs = rp.request_plan("XBTUSD", plan)
    assert [m for m, _ in reqs] == ["AddOrder", *CYCLE_METHODS, *CYCLE_METHODS]
    probe, a_entry, b_entry = reqs[0][1], reqs[1][1], reqs[7][1]
    assert probe["validate"] == "true"
    assert probe["userref"] == str(plan["userref"])  # round 5 (OD-019): per run, not -17
    assert probe["cl_ord_id"]
    assert a_entry["userref"] == str(plan["userref"])
    assert "cl_ord_id" not in a_entry
    assert "validate" not in a_entry
    assert b_entry["cl_ord_id"]
    assert "userref" not in b_entry
    assert "validate" not in b_entry


def test_dry_run_lists_all_requests_and_probe_shows_validate_true(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken()
    assert rp.main(["--pair", "XBTUSD"], transport=fake, env={}) == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "POST /0/private/" in ln]
    assert len(lines) == 13
    assert "AddOrder" in lines[0]
    assert '"validate": "true"' in lines[0]
    assert '"userref": "-' in lines[0] and "cl_ord_id" in lines[0]  # round 5 (OD-019)
    assert '"userref": "-' in lines[1] and "cl_ord_id" not in lines[1]
    assert "cl_ord_id" in lines[7] and "userref" not in lines[7]
    assert all("validate" not in ln for ln in lines[1:])
    assert fake.private_calls == []


def test_probe_is_first_private_call_and_is_validate_only() -> None:
    fake = FakeKraken()
    _fixture(fake)
    method, params = fake.private_calls[0]
    assert method == "AddOrder"
    assert params["validate"] == "true"
    assert -(2**31) <= int(params["userref"]) < 0  # round 5 (OD-019): per-run negative int32
    assert params["cl_ord_id"]


def test_no_non_probe_add_order_carries_both_userref_and_cl_ord_id() -> None:
    fake = _accepting()
    _fixture(fake)
    adds = _adds(fake)
    assert len(adds) == 5  # probe, A entry, A flatten, B entry, B flatten
    for params in adds[1:]:
        assert not ("userref" in params and "cl_ord_id" in params)
        assert "validate" not in params
    assert -(2**31) <= int(adds[1]["userref"]) < 0  # round 5 (OD-019)
    assert "cl_ord_id" not in adds[1]
    assert adds[3]["cl_ord_id"] and "userref" not in adds[3]


def test_rejected_probe_is_recorded_with_error_and_does_not_abort() -> None:
    fake = _accepting()
    fixture = _fixture(fake)
    (probe,) = _steps(fixture, "probe_")
    assert probe["endpoint"] == "AddOrder"
    assert probe["request"]["validate"] == "true"
    errors = probe["response"]["error"]
    assert any("cannot contain both userref and cl_ord_id" in e for e in errors)
    assert fixture["findings"]["userref_and_cl_ord_id_mutually_exclusive"] is True
    assert fixture["provenance"]["complete"] is True
    assert _contains_in_order(_endpoints(fixture, "a_"), RECORDED_CYCLE)
    assert _contains_in_order(_endpoints(fixture, "b_"), RECORDED_CYCLE)


def test_accepted_probe_makes_finding_false_without_aborting() -> None:
    fixture = _fixture(_accepting(probe_ok=True))
    (probe,) = _steps(fixture, "probe_")
    assert probe["response"]["error"] == []
    assert fixture["findings"]["userref_and_cl_ord_id_mutually_exclusive"] is False
    assert fixture["provenance"]["complete"] is True


def test_step_names_are_unique_and_prefixed_per_cycle() -> None:
    fixture = _fixture(_accepting())
    names = [s["step"] for s in fixture["steps"]]
    assert len(names) == len(set(names))
    assert names[0].startswith("probe_")
    prefixes = [n[:2] for n in names[1:]]
    assert prefixes == sorted(prefixes)  # all a_ steps, then all b_ steps
    assert {"a_", "b_"} == set(prefixes)
    assert _contains_in_order(_endpoints(fixture, "a_"), RECORDED_CYCLE)
    assert _contains_in_order(_endpoints(fixture, "b_"), RECORDED_CYCLE)
    assert "a_close_query_orders" in names and "b_close_query_orders" in names


def test_placeholders_are_consistent_across_both_cycles() -> None:
    fixture = _fixture(_accepting())
    a_add = _steps(fixture, "a_", "AddOrder")
    b_add = _steps(fixture, "b_", "AddOrder")
    a_entry, a_flat = (s["response"]["result"]["txid"][0] for s in a_add)
    b_entry, b_flat = (s["response"]["result"]["txid"][0] for s in b_add)
    assert a_entry == "TXID-1"
    assert len({a_entry, a_flat, b_entry, b_flat}) == 4
    assert _step(fixture, "b_entry_query_orders")["request"]["txid"] == b_entry
    b_flat_query = _step(fixture, "b_flatten_query_orders")
    assert b_flat_query["request"]["txid"] == b_flat
    assert list(b_flat_query["response"]["result"]) == [b_flat]
    assert _step(fixture, "a_flatten_query_orders")["request"]["txid"] == a_flat
    a_close = _steps(fixture, "a_", "CancelOrder")[0]["request"]["txid"]
    b_close = _steps(fixture, "b_", "CancelOrder")[0]["request"]["txid"]
    assert a_close in _steps(fixture, "a_", "OpenOrders")[0]["response"]["result"]["open"]
    assert b_close in _steps(fixture, "b_", "OpenOrders")[0]["response"]["result"]["open"]
    assert a_close != b_close


def test_cycle_a_findings_userref_cycle() -> None:
    findings = _fixture(FakeKraken())["findings"]
    assert findings["entry_userref_echoed_in_query_orders"] is True
    assert findings["C-001_released_close_refid_equals_entry_txid"] is True
    assert findings["C-001_released_close_inherits_userref"] is True
    assert findings["C-002_negative_userref_echoed_in_open_orders"] is True
    assert findings["a_flatten_confirmed"] is True


def test_cycle_b_findings_cl_ord_id_cycle() -> None:
    findings = _fixture(_accepting())["findings"]
    assert findings["cl_ord_id_rejected_on_conditional_close"] is False
    assert findings["C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid"] is True
    assert findings["C-001_released_close_cl_ord_id_present"] is True
    assert findings["C-001_released_close_cl_ord_id_equals_entry"] is True
    assert findings["b_flatten_confirmed"] is True


def test_cycle_b_close_without_cl_ord_id_is_not_present_and_not_equal() -> None:
    findings = _fixture(_accepting(close_inherits_cl_ord_id=False))["findings"]
    assert findings["C-001_released_close_cl_ord_id_present"] is False
    assert findings["C-001_released_close_cl_ord_id_equals_entry"] is False
    assert findings["C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid"] is True


def test_failure_in_cycle_b_cleans_up_only_unsettled_orders_and_names_both_cycles(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _accepting(fail_query_txid=ENTRY_B)  # entry B query, after cycle A completed
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError):
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep)
    cancels = [p["txid"] for m, p in fake.private_calls if m == "CancelOrder"]
    assert cancels == [CLOSE, ENTRY_B]  # A's close once (normal flow), then B's open entry
    assert FOREIGN not in cancels
    err = capsys.readouterr().err
    assert "flatten" in err
    assert ENTRY_B in err  # tracked state of THIS run (H7 replaces the generic userref text)
    assert plan["cl_ord_id"] in err


def test_failed_cancel_in_cycle_b_is_retried_by_cleanup_without_touching_cycle_a() -> None:
    fake = _accepting(fail_on="CancelOrder", fail_at=2)
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError):
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep)
    cancels = [p["txid"] for m, p in fake.private_calls if m == "CancelOrder"]
    assert cancels == [CLOSE, CLOSE_B, CLOSE_B]


B_NULL_FINDINGS = (
    "b_flatten_confirmed",
    "C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid",
    "C-001_released_close_cl_ord_id_present",
    "C-001_released_close_cl_ord_id_equals_entry",
)


def test_rejected_cycle_b_entry_is_recorded_with_its_error_list() -> None:
    fixture = _fixture(FakeKraken())
    (entry,) = _steps(fixture, "b_")
    assert entry["step"] == "b_entry_add_order"
    assert entry["endpoint"] == "AddOrder"
    assert entry["request"]["cl_ord_id"]
    assert "close[ordertype]" in entry["request"]
    assert "userref" not in entry["request"]
    errors = entry["response"]["error"]
    assert isinstance(errors, list)
    assert any("cl_ord_id is not supported on conditional close" in e for e in errors)


def test_rejected_cycle_b_entry_stops_b_steps_and_places_nothing_more() -> None:
    fake = FakeKraken()
    fixture = _fixture(fake)
    assert [s["step"] for s in fixture["steps"]][-1] == "b_entry_add_order"
    assert [s["step"] for s in fixture["steps"]].count("b_entry_add_order") == 1
    assert len(_steps(fixture, "b_")) == 1  # the rejected entry is the only B step
    assert _contains_in_order(_endpoints(fixture, "a_"), RECORDED_CYCLE)  # cycle A in full
    assert len(_adds(fake)) == 4  # probe, A entry, A flatten, rejected B entry (no B flatten)
    assert ENTRY_B not in {p.get("txid") for m, p in fake.private_calls if m == "QueryOrders"}


def test_rejected_cycle_b_entry_attempts_no_cancel_and_prints_no_manual_instructions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken()
    plan = rp.build_plan(fake, "XBTUSD")
    run = rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep)
    cancels = [p["txid"] for m, p in fake.private_calls if m == "CancelOrder"]
    assert cancels == [CLOSE]  # cycle A's released close only; nothing for the rejected B entry
    assert run.sell_done is True
    assert "DID NOT COMPLETE" not in capsys.readouterr().err


def test_rejected_cycle_b_run_is_complete_and_written_under_the_normal_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rp, "PRIVATE_DIR", tmp_path)
    run, red = _live(FakeKraken())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    assert fixture["provenance"]["complete"] is True
    path = rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")
    assert path.name == "kraken_c001_c002_2026-12-05.json"


def test_rejected_cycle_b_sets_flag_true_and_cycle_b_findings_null() -> None:
    findings = _fixture(FakeKraken())["findings"]
    assert findings["cl_ord_id_rejected_on_conditional_close"] is True
    for name in B_NULL_FINDINGS:
        assert name in findings
        assert findings[name] is None
    # cycle A findings are unaffected
    assert findings["C-001_released_close_refid_equals_entry_txid"] is True
    assert findings["C-001_released_close_inherits_userref"] is True
    assert findings["a_flatten_confirmed"] is True
    assert findings["userref_and_cl_ord_id_mutually_exclusive"] is True


def test_ambiguous_cycle_b_entry_error_is_fatal_runs_cleanup_and_is_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # EService:Unavailable may mean the order WAS placed: only the exact conditional-close
    # rejection is tolerated, anything else on the cycle B entry aborts like any other error.
    monkeypatch.setattr(rp, "PRIVATE_DIR", tmp_path)
    fake = FakeKraken(cl_ord_id_close_error="EService:Unavailable")
    red = rp.Redactor()
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError, match="EService:Unavailable") as excinfo:
        rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep)
    methods = [m for m, _ in fake.private_calls]
    assert methods.count("OpenOrders") >= 2  # cycle A poll + the cleanup scan(s)
    assert all(m != "CancelAll" for m in methods)
    err = capsys.readouterr().err
    assert "DID NOT COMPLETE" in err
    assert plan["cl_ord_id"] in err  # the order may exist: name this run's cl_ord_id
    run = excinfo.value.run  # type: ignore[attr-defined]
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    assert fixture["provenance"]["complete"] is False
    path = rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")
    assert path.name == "kraken_c001_c002_2026-12-05_partial.json"


def test_accepted_cycle_b_entry_runs_full_cycle_and_flag_is_false() -> None:
    fixture = _fixture(_accepting())
    assert _contains_in_order(_endpoints(fixture, "b_"), RECORDED_CYCLE)
    assert fixture["findings"]["cl_ord_id_rejected_on_conditional_close"] is False
    assert fixture["findings"]["b_flatten_confirmed"] is True


@pytest.mark.parametrize("fail_at", [2, 3])  # 2 = cycle A entry, 3 = cycle A flatten
def test_non_probe_non_b_entry_add_order_error_is_still_fatal(fail_at: int) -> None:
    fake = FakeKraken(fail_on="AddOrder", fail_at=fail_at)
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError):
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep)


def test_empty_fee_schedule_is_flagged_with_worst_case_fee() -> None:
    plan = rp.plan_order({**PAIR_INFO, "fees": []}, rp.Decimal("100000.0"))
    assert plan["fee_known"] is False
    assert plan["fee_pct"] == rp.Decimal("0.40")
    assert plan["fee_each"] > 0


def test_empty_fee_schedule_summary_says_unavailable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = rp.plan_order({**PAIR_INFO, "fees": []}, rp.Decimal("100000.0"))
    rp.print_plan("XBTUSD", plan)
    assert "unavailable" in capsys.readouterr().out.lower()


def test_populated_fee_schedule_is_known_and_uses_first_tier() -> None:
    plan = rp.plan_order(PAIR_INFO, rp.Decimal("100000.0"))
    assert plan["fee_known"] is True
    assert plan["fee_pct"] == rp.Decimal("0.4")


def test_redacted_open_orders_do_not_expose_other_open_order_count() -> None:
    run, _ = _live(_accepting())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    open_steps = [s for s in fixture["steps"] if s["endpoint"] == "OpenOrders"]
    assert open_steps
    assert "other_open_orders_dropped" not in json.dumps(fixture)


# ---------------------------------------------------------------- INDEX.toml registration

PUBLIC_INDEX = """\
# Recorded public fixtures (raw response bytes). Managed by tools/record_public.py.
# Fields: name, url, recorded_utc, sha256, file.

[[fixture]]
name = "kraken-assetpairs-XBTUSDETHUSD"
url = "https://api.kraken.com/0/public/AssetPairs?pair=XBTUSD%2CETHUSD"
recorded_utc = "2026-12-03T23:08:00Z"
sha256 = "d8cda3a2d1c00acc8647e07501df7fd5a946870c0b792ae3666e53541421cdec"
file = "fixtures/kraken-assetpairs-XBTUSDETHUSD.json"

[[fixture]]
name = "kraken-depth-XBTUSD-10"
url = "https://api.kraken.com/0/public/Depth?pair=XBTUSD&count=10"
recorded_utc = "2026-12-03T23:07:54Z"
sha256 = "0695661e2d78c37fe86d98ecfd2820243c245c36163b4439b16dfc9007987b85"
file = "fixtures/kraken-depth-XBTUSD-10.json"

[[fixture]]
name = "kraken-ticker-XBTUSD"
url = "https://api.kraken.com/0/public/Ticker?pair=XBTUSD"
recorded_utc = "2026-12-03T23:07:47Z"
sha256 = "db91d0ff319dc6d14ec043455fc5dc44479775562e4c72d659895f5a8c6f02ae"
file = "fixtures/kraken-ticker-XBTUSD.json"
"""
PUBLIC_NAMES = [
    "kraken-assetpairs-XBTUSDETHUSD",
    "kraken-depth-XBTUSD-10",
    "kraken-ticker-XBTUSD",
]
PRIVATE_SOURCE = "kraken private REST: AddOrder, QueryOrders, OpenOrders, CancelOrder"
LIVE_ENV = {"KRAKEN_API_KEY": KEY, "KRAKEN_API_SECRET": SECRET}
RECORD_PUBLIC = Path(__file__).resolve().parent / "tools" / "record_public.py"


def _sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throw-away oracle tree with a copy of the public INDEX.toml; returns the INDEX path.

    The recorder must locate the index through the module constant ``INDEX_PATH`` (like
    record_public.py) and the ``file`` field relative to ``ORACLE_DIR``.
    """
    oracle = tmp_path / "a" / "b" / "oracle"
    (oracle / "fixtures" / "private").mkdir(parents=True)
    index = oracle / "fixtures" / "INDEX.toml"
    index.write_text(PUBLIC_INDEX, encoding="utf-8")
    monkeypatch.setattr(rp, "ORACLE_DIR", oracle)
    monkeypatch.setattr(rp, "FIXTURES_DIR", oracle / "fixtures")
    monkeypatch.setattr(rp, "PRIVATE_DIR", oracle / "fixtures" / "private")
    monkeypatch.setattr(rp, "INDEX_PATH", index, raising=False)  # new constant to be added
    return index


def _cli(argv: list[str], **kwargs: Any) -> int:  # noqa: ANN401
    """rp.main with EXPLICIT virtual time (main never infers it from an injected transport)."""
    if "sleep" not in kwargs and "clock" not in kwargs:
        kwargs["sleep"], kwargs["clock"] = rp.virtual_time()
    try:
        return int(rp.main(argv, **kwargs))
    except SystemExit as exc:  # argparse errors exit with 2
        return exc.code if isinstance(exc.code, int) else 1


def _live_main(fake: FakeKraken) -> int:
    return _cli(
        ["--pair", "XBTUSD", "--live"],
        transport=fake,
        input_fn=lambda _: "RECORD LIVE",
        env=LIVE_ENV,
    )


def _entries(index: Path) -> list[dict[str, str]]:
    return list(tomllib.loads(index.read_text(encoding="utf-8")).get("fixture", []))


def _private_entries(index: Path) -> list[dict[str, str]]:
    return [e for e in _entries(index) if e["name"].startswith("kraken-private-")]


def _written(private_dir: Path, partial: bool = False) -> Path:
    (path,) = [p for p in private_dir.glob("*.json") if p.stem.endswith("_partial") == partial]
    return path


def _recorded_complete_fixture() -> Path:
    """Write a complete private fixture into the (sandboxed) PRIVATE_DIR, no INDEX touched."""
    run, red = _live(_accepting())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    return rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")


def _recorded_partial_fixture() -> Path:
    fake = _accepting(fail_query_txid=ENTRY_B)
    red = rp.Redactor()
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError) as excinfo:
        rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep)
    fixture = rp.build_fixture(excinfo.value.run, "XBTUSD", "2026-12-05", "0" * 64)  # type: ignore[attr-defined]
    return rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")


def test_live_run_registers_the_complete_fixture_in_the_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken()) == 0
    path = _written(rp.PRIVATE_DIR)
    provenance = json.loads(path.read_bytes())["provenance"]
    assert provenance["complete"] is True
    (entry,) = _private_entries(index)
    assert entry["name"] == f"kraken-private-c001-c002-{provenance['recorded_date']}"
    assert entry["file"] == f"fixtures/private/{path.name}"  # relative to ORACLE_DIR, as public
    assert (rp.ORACLE_DIR / entry["file"]).read_bytes() == path.read_bytes()
    assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    # record_public.update_index requires url and recorded_utc on EVERY entry, so both stay:
    # url is a non-http marker; recorded_utc is the date only (M9: no fabricated time).
    assert entry["url"].startswith("private:")
    assert entry["recorded_utc"] == provenance["recorded_date"]
    assert entry["source"] == PRIVATE_SOURCE
    assert entry["tool"] == "tools/record_private.py"
    assert entry["tool_version"] == provenance["tool_version"]
    assert entry["tool_sha256"] == provenance["tool_sha256"]


def test_live_run_keeps_public_entries_byte_for_byte_and_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken()) == 0
    text = index.read_text(encoding="utf-8")
    for block in PUBLIC_INDEX.split("\n[[fixture]]\n")[1:]:
        assert "[[fixture]]\n" + block.rstrip("\n") + "\n" in text
    names = [e["name"] for e in _entries(index) if e["name"] in PUBLIC_NAMES]
    assert names == PUBLIC_NAMES


def test_partial_run_is_never_indexed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    assert _live_main(_accepting(fail_query_txid=ENTRY_B)) == 1
    assert _written(rp.PRIVATE_DIR, partial=True).name.endswith("_partial.json")
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_dry_run_never_touches_the_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    assert _cli(["--pair", "XBTUSD"], transport=FakeKraken(), env={}) == 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_index_existing_registers_without_any_network_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    fake = FakeKraken()
    assert _cli(["--index-existing", str(path)], transport=fake, env=LIVE_ENV) == 0
    assert fake.public_calls == [] and fake.private_calls == []
    (entry,) = _private_entries(index)
    assert entry["name"] == "kraken-private-c001-c002-2026-12-05"
    assert entry["file"] == f"fixtures/private/{path.name}"
    assert entry["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert entry["recorded_utc"] == "2026-12-05"
    assert entry["source"] == PRIVATE_SOURCE
    assert [e["name"] for e in _entries(index) if e["name"] in PUBLIC_NAMES] == PUBLIC_NAMES


def test_index_existing_is_idempotent_with_no_duplicate_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) == 0
    first = index.read_bytes()
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) == 0
    assert index.read_bytes() == first
    assert len(_private_entries(index)) == 1
    assert len(_entries(index)) == 4


def test_index_existing_refuses_a_file_outside_fixtures_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    inside = _recorded_complete_fixture()
    outside = rp.FIXTURES_DIR / inside.name
    outside.write_bytes(inside.read_bytes())
    elsewhere = tmp_path / inside.name
    elsewhere.write_bytes(inside.read_bytes())
    for candidate in (outside, elsewhere):
        assert _cli(["--index-existing", str(candidate)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_index_existing_refuses_an_incomplete_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    partial = _recorded_partial_fixture()
    assert json.loads(partial.read_bytes())["provenance"]["complete"] is False
    assert _cli(["--index-existing", str(partial)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_index_existing_refuses_a_fixture_with_a_real_txid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    leaky = json.loads(path.read_bytes())
    leaky["note"] = ENTRY  # a real-looking txid (OXXXXX-XXXXX-XXXXXX), not a TXID-n placeholder
    path.write_text(json.dumps(leaky, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_index_existing_refuses_a_fixture_containing_a_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    leaky = json.loads(path.read_bytes())
    leaky["note"] = SECRET
    path.write_text(json.dumps(leaky, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env=LIVE_ENV) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_public_recorder_still_rewrites_the_index_with_a_private_entry_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) == 0
    (before,) = _private_entries(index)
    pub_spec = importlib.util.spec_from_file_location("record_public_under_test", RECORD_PUBLIC)
    assert pub_spec is not None and pub_spec.loader is not None
    pub = importlib.util.module_from_spec(pub_spec)
    pub_spec.loader.exec_module(pub)
    new_public = {
        "name": "kraken-ticker-ETHUSD",
        "url": "https://api.kraken.com/0/public/Ticker?pair=ETHUSD",
        "recorded_utc": "2026-12-06T00:00:00Z",
        "sha256": "0" * 64,
        "file": "fixtures/kraken-ticker-ETHUSD.json",
    }
    pub.update_index(new_public, index)  # must not raise on the private entry
    after = {e["name"]: e for e in _entries(index)}
    assert "kraken-ticker-ETHUSD" in after
    assert after[before["name"]]["file"] == before["file"]
    assert after[before["name"]]["sha256"] == before["sha256"]


def test_public_index_rewrite_preserves_every_private_entry_field_and_public_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) == 0
    (before,) = _private_entries(index)
    for extra in ("source", "tool", "tool_version", "tool_sha256"):
        assert extra in before  # precondition: the recorder wrote them
    public_before = [e for e in _entries(index) if e["name"] in PUBLIC_NAMES]
    pub_spec = importlib.util.spec_from_file_location("record_public_under_test", RECORD_PUBLIC)
    assert pub_spec is not None and pub_spec.loader is not None
    pub = importlib.util.module_from_spec(pub_spec)
    pub_spec.loader.exec_module(pub)
    new_public = {
        "name": "kraken-ticker-ETHUSD",
        "url": "https://api.kraken.com/0/public/Ticker?pair=ETHUSD",
        "recorded_utc": "2026-12-06T00:00:00Z",
        "sha256": "0" * 64,
        "file": "fixtures/kraken-ticker-ETHUSD.json",
    }
    pub.update_index(new_public, index)
    after = {e["name"]: e for e in _entries(index)}
    assert after[before["name"]] == before  # every field, including the extras, unchanged
    assert [after[e["name"]] for e in public_before] == public_before
    assert after["kraken-ticker-ETHUSD"] == new_public


# ------------------------------------------------ hardening (Codex + Sourcery review of #388)
# Test names carry the review item: h = high (live safety), m = medium. Each item is red today
# unless noted. Shared helpers first.

EXTRA = "OGGGGG-77777-GGGGGG"
SAFE_DESCR_KEYS = {"order", "close", "type", "ordertype", "pair", "price", "price2", "leverage"}


def _abort(
    fake: FakeKraken,
    exc_type: type[BaseException] = Exception,
    clock: Any = None,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    """Run live, expect `exc_type`, and return the plan (the cleanup has run by then)."""
    plan = rp.build_plan(fake, "XBTUSD")
    kwargs: dict[str, Any] = {"sleep": _no_sleep}
    if clock is not None:
        kwargs["clock"] = clock
    with pytest.raises(exc_type):
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), **kwargs)
    return plan


def _cancels(fake: FakeKraken) -> list[str]:
    return [p["txid"] for m, p in fake.private_calls if m == "CancelOrder"]


def _sells(fake: FakeKraken) -> list[Decimal]:
    return [Decimal(p["volume"]) for p in _adds(fake) if p.get("type") == "sell"]


def _live_main_args() -> list[str]:
    return ["--pair", "XBTUSD", "--live"]


def _sell_advice(err: str) -> list[Decimal]:
    """Amounts the abort instructions tell the operator to sell, as `sell <amount> XBTUSD`."""
    return [Decimal(m) for m in re.findall(r"sell ([0-9]+\.[0-9]+) XBTUSD", err, re.IGNORECASE)]


def _run(fake: FakeKraken, **kwargs: Any) -> tuple[Any, Any]:  # noqa: ANN401
    plan = rp.build_plan(fake, "XBTUSD")
    run = rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep, **kwargs)
    return run, plan


# H1: every order is tracked BEFORE it is sent; a lost reply is found again by userref/cl_ord_id


def test_h1_reply_lost_after_accept_cycle_a_close_is_found_by_userref() -> None:
    fake = FakeKraken(closes_visible=True, lose_reply=(2, TimeoutError("timed out")))
    _abort(fake, TimeoutError)
    assert CLOSE in _cancels(fake)
    assert FOREIGN not in _cancels(fake)  # userref 5 is not this run's


def test_h1_reply_lost_after_accept_cycle_b_close_is_found_by_cl_ord_id() -> None:
    fake = _accepting(closes_visible=True, lose_reply=(4, ConnectionError("connection lost")))
    _abort(fake, ConnectionError)
    assert CLOSE_B in _cancels(fake)
    assert FOREIGN not in _cancels(fake)


def test_h1_keyboard_interrupt_after_send_still_cleans_up_by_userref() -> None:
    fake = FakeKraken(closes_visible=True, lose_reply=(2, KeyboardInterrupt()))
    _abort(fake, KeyboardInterrupt)
    assert CLOSE in _cancels(fake)


def test_h1_all_txids_of_an_add_order_reply_are_tracked_and_cancelled() -> None:
    fake = FakeKraken(extra_entry_txid=EXTRA, fail_on="QueryOrders")
    _abort(fake, rp.ApiError)
    assert {ENTRY, EXTRA} <= set(_cancels(fake))


# H2: cancel known orders first, then rescan, cancel what the rescan found, rescan to confirm


def test_h2_cleanup_cancels_known_then_rescans_then_cancels_released_then_rescans() -> None:
    fake = FakeKraken(closes_visible=True, fail_on="QueryOrders")
    _abort(fake, rp.ApiError)
    first_query = next(i for i, (m, _) in enumerate(fake.private_calls) if m == "QueryOrders")
    tail = [(m, p.get("txid")) for m, p in fake.private_calls[first_query + 1 :]]
    # Round 2 (R2): the scan loop no longer stops after one rescan; it ends only after two
    # consecutive clean scans, so the exact tail is replaced by its ordering invariants.
    assert tail[0] == ("CancelOrder", ENTRY)  # known orders first
    close_cancel = tail.index(("CancelOrder", CLOSE))
    assert ("OpenOrders", None) in tail[1:close_cancel]  # found by a scan, not by name
    assert [m for m, _ in tail[close_cancel + 1 :]].count("OpenOrders") >= 2  # confirm: 2 clean


# H3 + H4: honour CancelOrder count/pending; flatten only the residual from QueryOrders vol_exec


@pytest.mark.parametrize(
    ("cancel_count", "pending", "entry_exec", "close_fill", "expected_sells"),
    [
        (0, False, "0.0001", "0.0001", []),  # the close filled: nothing to sell
        # Round 3 (#10, owner decision): a leftover under ordermin 0.0001 is never sold, so the
        # partial cases now use volumes whose leftover is at or above ordermin (same intent).
        (0, False, "0.0003", "0.0001", ["0.0002"]),
        (1, True, "0.0003", "0.0001", ["0.0002"]),  # cancel pending: re-query, then residual
        (1, True, "0.00025", "0.00015", ["0.0001"]),
    ],
    ids=["close-filled", "count-0-partial", "pending-partial", "pending-short-entry"],
)
def test_h3_flatten_only_the_residual_and_never_open_a_short(
    cancel_count: int,
    pending: bool,
    entry_exec: str,
    close_fill: str,
    expected_sells: list[str],
) -> None:
    fake = FakeKraken(
        cancel_count=cancel_count,
        cancel_pending=pending,
        entry_vol_exec=entry_exec,
        close_fill=close_fill,
    )
    _fixture(fake)
    assert _sells(fake) == [Decimal(v) for v in expected_sells]
    assert sum(_sells(fake)) <= Decimal(entry_exec) - Decimal(close_fill)


def test_h4_flatten_volume_is_the_executed_entry_volume_not_the_planned_one() -> None:
    # Round 3 (#10): 0.00008 is below ordermin; use an executed volume above the planned 0.0001.
    fake = FakeKraken(entry_vol_exec="0.00012")
    _fixture(fake)
    assert _sells(fake) == [Decimal("0.00012")]


# H5: a flatten is settled only once QueryOrders confirms closed AND vol_exec == vol


def test_h5_open_flatten_stays_tracked_and_cleanup_cancels_it() -> None:
    fake = FakeKraken(flatten_status="open", flatten_vol_exec="0.00005")
    _abort(fake, RuntimeError, clock=_ticking_clock(10.0))
    assert SELL in _cancels(fake)


def test_h5_closed_but_underfilled_flatten_is_not_confirmed() -> None:
    fake = FakeKraken(flatten_vol_exec="0.00005")
    _abort(fake, RuntimeError, clock=_ticking_clock(10.0))


def test_h5_failed_confirming_query_keeps_the_flatten_unsettled() -> None:
    fake = FakeKraken(fail_query_txid=SELL)
    _abort(fake, rp.ApiError)
    assert SELL in _cancels(fake)


# H6: notional cap and price drift


def test_h6_limits_are_module_constants() -> None:
    assert rp.MAX_NOTIONAL_USD == 10
    assert rp.MAX_PRICE_DRIFT_PCT == 2


def test_h6_planned_notional_over_the_cap_refuses_live_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(last_prices=["100001.0"])  # 0.0001 * 100001 = 10.0001 > 10
    assert _live_main(fake) != 0
    assert fake.private_calls == []


def test_h6_price_drift_after_the_confirmation_aborts_before_any_private_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(last_prices=["100000.0", "103000.0"])  # +3% > 2%
    tickers_at_confirmation: list[int] = []

    def confirm(_: str) -> str:
        tickers_at_confirmation.append(fake.public_calls.count("Ticker"))
        return "RECORD LIVE"

    code = _cli(_live_main_args(), transport=fake, input_fn=confirm, env=LIVE_ENV)
    assert code != 0
    assert tickers_at_confirmation == [1]
    assert fake.public_calls.count("Ticker") == 2  # re-fetched AFTER the confirmation
    assert fake.private_calls == []


def test_h6_drift_within_the_limit_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Round 2 (R6/N7): was +1% (101000.0), which makes the refreshed notional 10.1 > 10; a
    # drop of 1% keeps the refreshed notional under the cap and still proceeds.
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(last_prices=["100000.0", "99000.0"])  # -1%
    assert _live_main(fake) == 0
    # Round 3 (#8): plan + refresh after the confirmation + a fresh price before cycle B's entry.
    assert fake.public_calls.count("Ticker") == 3


# H7: the abort instructions come from tracked state


def test_h7_instructions_name_this_runs_orders_and_the_exact_residual(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Round 3 (#10): 0.00008 would be dust; 0.0002 keeps every leftover above ordermin (and the
    # text "0.0001" below still only ever means the planned volume).
    fake = _accepting(fail_query_txid=SELL_B, entry_vol_exec="0.0002")
    plan = _abort(fake, rp.ApiError)
    err = capsys.readouterr().err
    assert "DID NOT COMPLETE" in err
    assert ENTRY_B in err or SELL_B in err
    assert plan["cl_ord_id"] in err
    # Round 2 (N14): the flatten was sent but its confirmation failed, so what it executed is
    # unknown. The advice must name the flatten (its own cl_ord_id) and never say "sell 0.00008".
    assert fake.sent[SELL_B]["cl_ord_id"] in err
    assert _sell_advice(err) == []
    assert "0.0001" not in err  # never the planned volume when the residual is known
    assert ENTRY not in err and SELL not in err  # cycle A is flat: do not tell the user to sell
    assert f"userref {plan.get('userref', -17)}" not in err  # round 5 (OD-019)
    assert "cancel any order" not in err.lower()


# H8 + M1: only the exact, sole error is tolerated


@pytest.mark.parametrize(
    ("errors", "tolerated"),
    [
        ([CL_ORD_ID_CLOSE_ERROR], True),
        ([CL_ORD_ID_CLOSE_ERROR, "EService:Busy"], False),
        ([f"{CL_ORD_ID_CLOSE_ERROR} (retry later)"], False),
        ([f"wrapped[{CL_ORD_ID_CLOSE_ERROR}]"], False),
        (["EService:Unavailable"], False),
        ([], False),
    ],
)
def test_h8_only_one_exactly_equal_error_is_the_tolerated_rejection(
    errors: list[str], tolerated: bool
) -> None:
    assert rp.cl_ord_id_close_rejected(errors) is tolerated


def test_h8_extra_errors_next_to_the_rejection_make_the_b_entry_fatal() -> None:
    fake = FakeKraken(close_errors=[CL_ORD_ID_CLOSE_ERROR, "EService:Busy"])
    _abort(fake, rp.ApiError)


@pytest.mark.parametrize(
    "errors",
    [
        ["EService:Unavailable"],
        [EXCLUSIVE_ERROR, "EService:Busy"],
        [f"wrapped {EXCLUSIVE_ERROR}"],
        ["EGeneral:Invalid arguments:userref cl_ord_id"],
    ],
)
def test_m1_any_other_probe_error_aborts_before_any_real_order(errors: list[str]) -> None:
    fake = FakeKraken(probe_errors=errors)
    _abort(fake, rp.ApiError)
    assert [p for p in _adds(fake) if p.get("validate") != "true"] == []


# M2 + M3: redaction and failure output


def test_m2_descr_fields_are_whitelisted() -> None:
    fixture = _fixture(_accepting(extra_descr={"misc": "ACCT-SECRET-123", "account": "acct-9"}))
    text = json.dumps(fixture)
    assert "ACCT-SECRET-123" not in text and "acct-9" not in text
    descrs: list[dict[str, Any]] = []
    for s in fixture["steps"]:
        result = s["response"]["result"]
        if s["endpoint"] == "AddOrder":
            descrs.append(result.get("descr", {}))
        elif s["endpoint"] == "QueryOrders":
            descrs += [o.get("descr", {}) for o in result.values()]
        elif s["endpoint"] == "OpenOrders":
            descrs += [o.get("descr", {}) for o in result["open"].values()]
    assert descrs
    for descr in descrs:
        assert set(descr) <= SAFE_DESCR_KEYS


def test_m2_error_strings_are_scrubbed_of_txid_and_credential_like_tokens() -> None:
    fake = FakeKraken()
    plan = rp.build_plan(fake, "XBTUSD")
    run = rp.Run(fake, "XBTUSD", plan, rp.Redactor())
    leak = f"EGeneral:oops {FOREIGN} {SECRET} {KEY}"
    run.steps.append(
        {
            "step": "probe_add_order",
            "endpoint": "AddOrder",
            "_request": {},
            "_result": {},
            "_error": [leak],
        }
    )
    text = json.dumps(rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64))
    for token in (FOREIGN, SECRET, KEY):
        assert token not in text
    assert "EGeneral:oops" in text


@pytest.mark.parametrize("kind", ["api-error", "plain-exception"])
def test_m3_failure_output_never_prints_raw_exception_text(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _sandbox(tmp_path, monkeypatch)
    leak = f"{FOREIGN} {SECRET} {KEY}"
    if kind == "api-error":
        fake = FakeKraken(fail_on="QueryOrders", fail_leak=leak)
    else:
        fake = FakeKraken(fail_on="QueryOrders", fail_exc=RuntimeError(f"bad response {leak}"))
    assert _live_main(fake) != 0
    captured = capsys.readouterr()
    for token in (FOREIGN, SECRET, KEY):
        assert token not in captured.out + captured.err
    assert "LIVE RUN FAILED" in captured.err


# M4: missing userref means "unknown" (None), never a comparison of None == None


def test_m4_close_without_userref_makes_inherit_and_echo_findings_none() -> None:
    findings = _fixture(FakeKraken(close_has_userref=False))["findings"]
    assert findings["C-001_released_close_inherits_userref"] is None
    assert findings["C-002_negative_userref_echoed_in_open_orders"] is None


def test_m4_entry_and_close_without_userref_is_not_an_inherited_userref() -> None:
    fake = FakeKraken(echo_userref_on_entry=False, close_has_userref=False)
    findings = _fixture(fake)["findings"]
    assert findings["entry_userref_echoed_in_query_orders"] is None
    assert findings["C-001_released_close_inherits_userref"] is None


def test_m4_entry_without_userref_makes_inheritance_unknown() -> None:
    findings = _fixture(FakeKraken(echo_userref_on_entry=False))["findings"]
    assert findings["C-001_released_close_inherits_userref"] is None


# M5 + M6: distinct poll steps; a released close with another refid is still found


def test_m5_every_poll_is_a_distinct_step() -> None:
    fixture = _fixture(FakeKraken(entry_open_polls=2, close_visible_after=2))
    names = [s["step"] for s in fixture["steps"]]
    assert len(names) == len(set(names))
    assert len([n for n in names if n.startswith("a_poll_open_orders")]) == 3
    assert len([n for n in names if n.startswith("a_entry_query_orders")]) == 3


def test_m6_released_close_with_a_different_refid_is_found_by_userref_and_side() -> None:
    fake = FakeKraken(close_refid="OREFID-00000-REFIDX")
    plan = rp.build_plan(fake, "XBTUSD")
    red = rp.Redactor()
    run = rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep, clock=_ticking_clock(10.0))
    assert CLOSE in _cancels(fake)
    findings = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)["findings"]
    assert findings["C-001_released_close_refid_equals_entry_txid"] is False


# M7: never overwrite an existing, different fixture


def test_m7_write_fixture_refuses_to_overwrite_a_different_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    original = path.read_bytes()
    run, red = _live(_accepting())  # a new run: another cl_ord_id, so different bytes
    other = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    with pytest.raises((RuntimeError, FileExistsError, ValueError)):
        rp.write_fixture(other, red, KEY, SECRET, "2026-12-05")
    assert path.read_bytes() == original


def test_m7_write_fixture_accepts_identical_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    run, red = _live(_accepting())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    first = rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")
    before = first.read_bytes()
    assert rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05") == first
    assert first.read_bytes() == before


def test_m7_live_run_exits_nonzero_and_changes_nothing_when_the_path_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    existing = rp.PRIVATE_DIR / f"kraken_c001_c002_{today}.json"
    existing.write_bytes(b"{}\n")
    assert _live_main(FakeKraken()) != 0
    assert existing.read_bytes() == b"{}\n"
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


# M8 + M9: --index-existing validation


def _rewrite(path: Path, mutate: Any) -> None:  # noqa: ANN401
    data = json.loads(path.read_bytes())
    mutate(data)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def test_m8_index_existing_refuses_txids_that_are_not_placeholders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()

    def mutate(data: dict[str, Any]) -> None:
        step = next(s for s in data["steps"] if s["step"] == "a_entry_add_order")
        step["response"]["result"]["txid"][0] = "not-a-placeholder"

    _rewrite(path, mutate)
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_m8_index_existing_refuses_a_fixture_without_the_redaction_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    _rewrite(path, lambda data: data["provenance"].pop("redaction"))
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


@pytest.mark.parametrize("bad_date", ['2026-12-05\nname = "x"', "2026-12-05\r", "2026-12-05\x07"])
def test_m9_index_existing_refuses_control_characters_in_recorded_date(
    bad_date: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    _rewrite(path, lambda data: data["provenance"].__setitem__("recorded_date", bad_date))
    assert _cli(["--index-existing", str(path)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_m9_index_existing_refuses_control_characters_in_the_file_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    path = _recorded_complete_fixture()
    bad = path.with_name("kraken_c001_c002_2026-12-05\nx.json")
    bad.write_bytes(path.read_bytes())
    assert _cli(["--index-existing", str(bad)], transport=FakeKraken(), env={}) != 0
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


def test_private_methods_are_allowlisted() -> None:
    transport = rp.Transport(KEY, SECRET)
    for method in ("CancelAll", "Balance", "AddOrderBatch"):
        with pytest.raises(ValueError, match="refusing"):
            transport.private(method, {})
    with pytest.raises(ValueError, match="refusing"):
        transport.public("Depth", {})


# ------------------------------------------------ round 2 (Codex re-review of #388)
# test_r<n>_ = a PARTIAL finding of round 1 (R9/R10 aside), test_n<n>_ = a NEW finding.
# SEAMS the implementation must provide (see the hand-off): run_lock(), Redactor(secrets=...),
# ApiError.txids, a "ClosedOrders" private method, a module attribute `fcntl` (None when absent).

SHORT_KEY = "K-SHRT1"
SHORT_SECRET = "c2hvcnQ="  # short: far below the 20-char token scrubber
SHORT_ENV = {"KRAKEN_API_KEY": SHORT_KEY, "KRAKEN_API_SECRET": SHORT_SECRET}


def _abort_run(
    fake: FakeKraken,
    exc_type: type[BaseException] = Exception,
    clock: Any = None,  # noqa: ANN401
) -> tuple[Any, Any]:  # noqa: ANN401
    """Like _abort, but returns (plan, the partial Run carried by the exception)."""
    plan = rp.build_plan(fake, "XBTUSD")
    kwargs: dict[str, Any] = {"sleep": _no_sleep}
    if clock is not None:
        kwargs["clock"] = clock
    with pytest.raises(exc_type) as excinfo:
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), **kwargs)
    return plan, getattr(excinfo.value, "run", None)


def _to_cancel_by_hand(err: str, txid: str) -> bool:
    """True when the abort instructions list `txid` after the phrase "cancel if still open:"."""
    return re.search(r"cancel if still open:[^\n]*" + re.escape(txid), err) is not None


def _queried(fake: FakeKraken) -> list[str]:
    return [p["txid"] for m, p in fake.private_calls if m == "QueryOrders"]


# R1: every flatten has its own client identity, so a lost reply is recoverable


def test_r1_every_flatten_carries_its_own_uuid_cl_ord_id_and_no_userref() -> None:
    fake = _accepting()
    plan = rp.build_plan(fake, "XBTUSD")
    rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep)
    flattens = [p for p in _adds(fake) if p.get("type") == "sell"]
    assert len(flattens) == 2
    for params in flattens:
        assert str(uuid.UUID(params["cl_ord_id"])) == params["cl_ord_id"]
        assert "userref" not in params
        assert not any(k.startswith("close[") for k in params)
    ids = {p["cl_ord_id"] for p in flattens}
    assert len(ids) == 2
    assert plan["cl_ord_id"] not in ids


def test_r1_lost_flatten_reply_is_found_by_cl_ord_id_and_never_sold_twice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(lose_reply=(3, TimeoutError("timed out")))  # the A flatten is placed
    _abort(fake, TimeoutError)
    err = capsys.readouterr().err
    assert len(_sells(fake)) == 1  # cleanup never sells again
    ident = fake.sent[SELL]["cl_ord_id"]
    lookups = [
        m
        for m, p in fake.private_calls
        if m == "ClosedOrders" or (m == "QueryOrders" and p.get("txid") == ident)
    ]
    assert lookups  # terminal fills are searched by the flatten identity
    assert _sell_advice(err) == []  # the flatten filled: nothing left to sell


def test_r1_lost_open_flatten_reply_is_found_in_open_orders_and_cancelled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Round 3 (#10): the leftover after the partial must stay at or above ordermin.
    fake = FakeKraken(
        flatten_status="open",
        flatten_vol_exec="0.00015",
        entry_vol_exec="0.0003",
        lose_reply=(3, TimeoutError("lost")),
    )
    _abort(fake, TimeoutError)
    assert SELL in _cancels(fake)
    assert FOREIGN not in _cancels(fake)
    assert _sell_advice(capsys.readouterr().err) == [Decimal("0.00015")]  # R7: after the partial


# R2: cleanup scans until two consecutive clean scans and reports every order it found


def test_r2_cleanup_keeps_scanning_past_an_empty_first_scan() -> None:
    fake = FakeKraken(closes_visible=True, close_visible_after=1, fail_on="QueryOrders")
    _abort(fake, rp.ApiError)  # scan 1 is empty, scan 2 shows the released close
    assert CLOSE in _cancels(fake)


def test_r2_every_order_found_across_all_scans_is_cancelled_and_reported(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(
        closes_visible=True, extra_close_fill="0", extra_close_delay=2, fail_on="QueryOrders"
    )
    _abort(fake, rp.ApiError)  # CLOSE at scan 1, a clean scan 2, then CLOSE_X at scan 3
    assert {CLOSE, CLOSE_X} <= set(_cancels(fake))
    err = capsys.readouterr().err
    assert CLOSE in err and CLOSE_X in err
    assert len(fake.open_log) >= 5  # two clean scans after the last find
    assert all(not ({CLOSE, CLOSE_X} & s) for s in fake.open_log[-2:])


# R3 + N3: a pending cancel is never settled until terminal; it stays in later scans


def test_n3_pending_cancel_stays_in_later_scans_until_it_is_terminal() -> None:
    fake = FakeKraken(
        closes_visible=True, fail_on="QueryOrders", cancel_pending=True, cancel_pending_polls=3
    )
    _abort(fake, rp.ApiError)
    assert fake.pending_reads[CLOSE] == 3  # read until Kraken showed it terminal
    assert len(fake.open_log) >= 2
    assert all(CLOSE not in s for s in fake.open_log[-2:])


def test_r3_pending_cancel_that_never_terminates_stays_unsettled_and_is_reported(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(
        closes_visible=True,
        fail_on="QueryOrders",
        cancel_pending=True,
        cancel_pending_polls=10**6,
    )
    _abort(fake, rp.ApiError, clock=_ticking_clock(10.0))  # the deadline ends the polling
    assert _to_cancel_by_hand(capsys.readouterr().err, CLOSE)  # still unsettled: check by hand


# R4 + N1: a close that partly filled before a SUCCESSFUL cancel is read back, never assumed 0


def test_r4_cancelled_close_that_partly_filled_is_queried_and_subtracted() -> None:
    # Round 3 (#10): volumes chosen so the leftover (0.00018) is above ordermin.
    fake = FakeKraken(entry_vol_exec="0.0003", close_fill="0.00012")  # count 1, not pending
    _fixture(fake)
    assert _sells(fake) == [Decimal("0.00018")]
    calls = [(m, p.get("txid")) for m, p in fake.private_calls]
    cancel_at = calls.index(("CancelOrder", CLOSE))
    assert ("QueryOrders", CLOSE) in calls[cancel_at + 1 :]


def test_n1_residual_is_entry_vol_exec_minus_close_vol_exec_after_a_clean_cancel() -> None:
    # Round 3 (#10): leftover 0.00018 is above ordermin (the old 0.00005 would be dust).
    fake = FakeKraken(entry_vol_exec="0.0003", close_fill="0.00012")
    fixture = _fixture(fake)
    assert _sells(fake) == [Decimal("0.00018")]
    assert sum(_sells(fake)) <= Decimal("0.0003") - Decimal("0.00012")
    assert fixture["provenance"]["complete"] is True


def test_n1_unreadable_close_fill_never_oversells_and_is_not_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(fail_query_txid=CLOSE)  # the cancel succeeds; what it filled is unknown
    assert _live_main(fake) != 0
    assert _sells(fake) == []  # never sells the full entry volume on an uncertain fill
    assert _written(rp.PRIVATE_DIR, partial=True)
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


# R5: after a failed poll or an interrupt a pending cancel is not marked settled


def test_r5_failed_poll_after_a_pending_cancel_leaves_it_unsettled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(cancel_pending=True, cancel_pending_polls=10**6, fail_query_txid=CLOSE)
    _abort(fake, rp.ApiError, clock=_ticking_clock(10.0))
    assert _to_cancel_by_hand(capsys.readouterr().err, CLOSE)


def test_r5_interrupt_while_polling_a_pending_cancel_leaves_it_unsettled(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(
        cancel_pending=True,
        cancel_pending_polls=10**6,
        fail_query_txid=CLOSE,
        fail_exc=KeyboardInterrupt(),
    )
    _abort(fake, KeyboardInterrupt, clock=_ticking_clock(10.0))
    assert _to_cancel_by_hand(capsys.readouterr().err, CLOSE)


# R6 + N7: the cap applies to the REFRESHED price; market orders need a USD quote


def test_r6_refreshed_notional_over_the_cap_refuses_before_any_private_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(last_prices=["100000.0", "100001.0"])  # drift 0.001%, notional 10.0001
    assert _live_main(fake) != 0
    assert fake.private_calls == []


def test_n7_a_one_percent_move_cannot_push_a_ten_dollar_plan_over_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(last_prices=["100000.0", "101000.0"])  # +1%: 0.0001 * 101000 = 10.1
    assert _live_main(fake) != 0
    assert fake.private_calls == []


def test_r6_refreshed_notional_exactly_at_the_cap_proceeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken(last_prices=["100000.0", "100000.0"])) == 0


@pytest.mark.parametrize("quote", ["ZEUR", "XXBT", "USDT", "ZJPY", None])
def test_n7_non_usd_or_unknown_quote_is_refused_before_any_private_call(
    quote: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(quote=quote)
    assert _live_main(fake) != 0
    assert fake.private_calls == []


@pytest.mark.parametrize("quote", ["ZUSD", "USD"])
def test_n7_usd_quote_proceeds(quote: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken(quote=quote)) == 0


# R7: abort advice uses the residual AFTER whatever the flatten executed


def test_r7_abort_advice_uses_the_residual_left_after_a_partial_flatten(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Round 3 (#10): the leftover 0.00015 must stay at or above ordermin, so the entry is 0.0003.
    fake = FakeKraken(flatten_status="open", flatten_vol_exec="0.00015", entry_vol_exec="0.0003")
    _abort(fake, RuntimeError, clock=_ticking_clock(10.0))  # the flatten never completes
    assert SELL in _cancels(fake)
    assert _sell_advice(capsys.readouterr().err) == [Decimal("0.00015")]  # not the pre-sell 0.0003


# R8: redaction catches short secrets and nested values in allowed fields


def test_r8_scrub_text_removes_short_credentials() -> None:
    red = rp.Redactor(secrets=[SHORT_KEY, SHORT_SECRET])
    out = rp.scrub_text(f"EGeneral:bad {SHORT_KEY} / {SHORT_SECRET} ok", red)
    assert SHORT_KEY not in out and SHORT_SECRET not in out
    assert "EGeneral:bad" in out


def test_r8_nested_values_in_allowed_descr_fields_are_scrubbed_recursively() -> None:
    red = rp.Redactor(secrets=[SHORT_KEY, SHORT_SECRET])
    descr = {
        "order": {"x": [FOREIGN, SHORT_KEY], "y": {"z": f"id {SHORT_SECRET}"}},
        "close": [{"deep": [SHORT_SECRET]}],
        "price": 5,
    }
    text = json.dumps(rp.redact_descr(descr, red))
    for leaked in (FOREIGN, SHORT_KEY, SHORT_SECRET):
        assert leaked not in text


def test_r8_allowed_order_fields_are_scrubbed_too() -> None:
    red = rp.Redactor(secrets=[SHORT_KEY])
    info = {"status": "canceled", "reason": {"detail": [FOREIGN, f"x {SHORT_KEY}"]}}
    assert FOREIGN not in json.dumps(rp.redact_order(info, red))
    assert SHORT_KEY not in json.dumps(rp.redact_order(info, red))
    plain = {"status": "canceled", "reason": f"User requested {SHORT_KEY} {FOREIGN}"}
    text = json.dumps(rp.redact_order(plain, red))
    assert SHORT_KEY not in text and FOREIGN not in text


def test_r8_failure_output_and_partial_fixture_hold_no_short_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(fail_on="QueryOrders", fail_leak=f"{SHORT_KEY} {SHORT_SECRET} {FOREIGN}")
    code = _cli(_live_main_args(), transport=fake, input_fn=lambda _: "RECORD LIVE", env=SHORT_ENV)
    assert code != 0
    captured = capsys.readouterr()
    for token in (SHORT_KEY, SHORT_SECRET, FOREIGN):
        assert token not in captured.out + captured.err
    assert "LIVE RUN FAILED" in captured.err
    assert SHORT_KEY not in _written(rp.PRIVATE_DIR, partial=True).read_text(encoding="utf-8")


# N2: every entry txid and every released close is reconciled


def test_n2_every_entry_txid_is_queried_and_its_fill_counted() -> None:
    fake = FakeKraken(extra_entry_txid=EXTRA, extra_entry_vol_exec="0.00003")
    _fixture(fake)
    assert {ENTRY, EXTRA} <= set(_queried(fake))
    assert _sells(fake) == [Decimal("0.00013")]  # 0.0001 + 0.00003, nothing left held


def test_n2_every_released_close_is_cancelled_queried_and_subtracted() -> None:
    # CLOSE (fill 0) and CLOSE_X (fill 0.00012); round 3 (#10): entry 0.0003 keeps the leftover
    # (0.00018) above ordermin.
    fake = FakeKraken(entry_vol_exec="0.0003", extra_close_fill="0.00012")
    _fixture(fake)
    assert {CLOSE, CLOSE_X} <= set(_cancels(fake))
    calls = [(m, p.get("txid")) for m, p in fake.private_calls]
    for close in (CLOSE, CLOSE_X):
        assert ("QueryOrders", close) in calls[calls.index(("CancelOrder", close)) + 1 :]
    assert _sells(fake) == [Decimal("0.00018")]


# N4: the flatten identity is covered by test_r1_*.
# N5: a missing vol_exec is UNKNOWN, never zero


@pytest.mark.parametrize("knob", ["entry_omit_vol_exec", "close_omit_vol_exec"])
def test_n5_missing_vol_exec_aborts_never_sells_and_is_never_complete(
    knob: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeKraken(**{knob: True})
    _, run = _abort_run(fake, RuntimeError)
    assert run.sell_done is False
    assert _sells(fake) == []  # no guess: zero fill is not assumed
    assert "DID NOT COMPLETE" in capsys.readouterr().err


@pytest.mark.parametrize("knob", ["entry_omit_vol_exec", "close_omit_vol_exec"])
def test_n5_missing_vol_exec_is_a_partial_unindexed_fixture(
    knob: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken(**{knob: True})) != 0
    assert (
        json.loads(_written(rp.PRIVATE_DIR, partial=True).read_bytes())["provenance"]["complete"]
        is False
    )
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


# N6: an exclusive process lock before any private call


def test_n6_a_second_live_process_refuses_before_sending_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken()
    with rp.run_lock():  # another live process holds the lock
        assert _live_main(fake) != 0
    assert fake.private_calls == []


def test_n6_the_lock_is_held_during_every_private_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    held: list[bool] = []

    def probe(_method: str) -> None:
        try:
            with rp.run_lock():
                held.append(False)
        except RuntimeError:
            held.append(True)

    assert _live_main(FakeKraken(on_private=probe)) == 0
    assert held
    assert all(held)


def test_n6_the_lock_is_released_after_a_failed_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken(fail_query_txid=ENTRY)) != 0
    with rp.run_lock():  # released after a failed run
        pass


def test_n6_the_lock_is_released_after_a_successful_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sandbox(tmp_path, monkeypatch)
    assert _live_main(FakeKraken()) == 0
    with rp.run_lock():
        pass


# N8: fees in the base currency come off what the flatten may sell


@pytest.mark.parametrize(
    ("fee", "oflags", "close_fill", "expected"),
    [
        # Round 3 (#9, #10): `fee` is QUOTE-denominated (USD); with fcib the base fee is
        # fee / price = 0.2 / 100000 = 0.000002. The entry is 0.0003 so every leftover is
        # at or above ordermin.
        ("0.2", "fcib", "0", "0.000298"),
        ("0.2", "fciq", "0", "0.0003"),  # a quote-currency fee does not reduce the base
        ("0.2", "fcib", "0.0001", "0.000198"),
    ],
    ids=["base-fee", "quote-fee", "base-fee-and-partial-close"],
)
def test_n8_flatten_never_sells_more_than_the_net_base_after_base_fees(
    fee: str, oflags: str, close_fill: str, expected: str
) -> None:
    fake = FakeKraken(
        entry_fee=fee,
        entry_oflags=oflags,
        close_fill=close_fill,
        entry_vol_exec="0.0003",
        entry_price="100000.0",
        entry_cost="30.0",
    )
    _fixture(fake)
    assert _sells(fake) == [Decimal(expected)]
    base_fee = Decimal(fee) / Decimal("100000.0") if oflags == "fcib" else Decimal(0)
    assert sum(_sells(fake)) <= Decimal("0.0003") - base_fee - Decimal(close_fill)


# N9: Ctrl-C during cleanup


def test_n9_ctrl_c_during_cleanup_still_cancels_the_rest_and_prints_instructions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeKraken(
        extra_entry_txid=EXTRA, fail_on="QueryOrders", cancel_exc={ENTRY: KeyboardInterrupt()}
    )
    _abort(fake, BaseException)
    assert EXTRA in _cancels(fake)  # the remaining cancellation still runs
    assert "DID NOT COMPLETE" in capsys.readouterr().err


def test_n9_cli_writes_the_partial_fixture_even_when_keyboard_interrupt_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _sandbox(tmp_path, monkeypatch)
    fake = FakeKraken(closes_visible=True, lose_reply=(2, KeyboardInterrupt()))
    with contextlib.suppress(KeyboardInterrupt):
        _live_main(fake)
    assert (
        json.loads(_written(rp.PRIVATE_DIR, partial=True).read_bytes())["provenance"]["complete"]
        is False
    )
    assert index.read_text(encoding="utf-8") == PUBLIC_INDEX


# N10: strict error parsing


@pytest.mark.parametrize(
    "error",
    [
        EXCLUSIVE_ERROR,
        {EXCLUSIVE_ERROR: 1},
        [1, 2],
        [[EXCLUSIVE_ERROR]],
        None,
        [EXCLUSIVE_ERROR, 7],
    ],
    ids=["string", "dict", "ints", "nested-list", "null", "mixed"],
)
def test_n10_malformed_error_object_is_fatal_and_never_a_tolerable_singleton(
    error: Any,  # noqa: ANN401
) -> None:
    raw = json.dumps({"error": error, "result": {}}).encode()
    with pytest.raises(RuntimeError) as excinfo:
        rp._checked(raw, "AddOrder")
    errors = getattr(excinfo.value, "errors", [])
    assert not rp.exclusive_rejected(errors)
    assert not rp.cl_ord_id_close_rejected(errors)


def test_n10_error_response_that_also_carries_txids_exposes_them() -> None:
    raw = json.dumps({"error": [CL_ORD_ID_CLOSE_ERROR], "result": {"txid": [ENTRY_B]}}).encode()
    with pytest.raises(rp.ApiError) as excinfo:
        rp._checked(raw, "AddOrder")
    assert excinfo.value.txids == [ENTRY_B]


def test_n10_tolerated_rejection_with_txids_is_fatal_and_its_order_is_cancelled() -> None:
    fake = FakeKraken(close_error_txids=[ENTRY_B])
    _, run = _abort_run(fake, RuntimeError)
    assert ENTRY_B in _cancels(fake)
    assert run.sell_done is False


def test_n10_validate_probe_success_with_txids_is_fatal() -> None:
    fake = _accepting(probe_ok=True, probe_txids=[PROBE_TXID])
    _abort(fake, RuntimeError)
    assert [p for p in _adds(fake) if p.get("validate") != "true"] == []


# N13: no unconditional fcntl import; a Windows-like host still imports and locks


def _load_rp_without_fcntl(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    monkeypatch.setitem(sys.modules, "fcntl", None)  # `import fcntl` raises ImportError
    spec_ = importlib.util.spec_from_file_location("record_private_no_fcntl", TOOL)
    assert spec_ is not None and spec_.loader is not None
    module = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(module)
    return module


def test_n13_the_recorder_imports_without_fcntl(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_rp_without_fcntl(monkeypatch)
    assert module.fcntl is None


def test_n13_no_module_level_fcntl_import() -> None:
    text = TOOL.read_text(encoding="utf-8")
    assert not re.search(r"^import fcntl", text, re.MULTILINE)


def test_n13_fallback_lock_excludes_a_second_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_rp_without_fcntl(monkeypatch)
    monkeypatch.setattr(module, "PRIVATE_DIR", tmp_path)
    with module.run_lock(), pytest.raises(RuntimeError), module.run_lock():
        pass
    with module.run_lock():  # released: acquirable again
        pass
