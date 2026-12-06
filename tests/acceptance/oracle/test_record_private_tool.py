"""Offline tests for tools/record_private.py (no network, no keys, fake transport only)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import tomllib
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
CYCLE_METHODS = ["AddOrder", "QueryOrders", "OpenOrders", "CancelOrder", "AddOrder", "QueryOrders"]
CLOSES = {ENTRY: CLOSE, ENTRY_B: CLOSE_B}
FLATTENS = (SELL, SELL_B)


class FakeKraken:
    """Scripted transport mirroring the live rules: userref and cl_ord_id are mutually exclusive.

    `fail_on` makes the `fail_at`-th call to that private method raise. Live AddOrders get the
    txids ENTRY, SELL (cycle A) then ENTRY_B, SELL_B (cycle B); `validate=true` places nothing.
    """

    def __init__(
        self,
        fail_on: str | None = None,
        fail_at: int = 1,
        probe_ok: bool = False,
        close_inherits_cl_ord_id: bool = True,
        flatten_vol_exec: str = "0.0001",
        reject_cl_ord_id_close: bool = True,
        cl_ord_id_close_error: str = CL_ORD_ID_CLOSE_ERROR,
    ) -> None:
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

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        self.public_calls.append(method)
        if method == "AssetPairs":
            return {"XXBTZUSD": PAIR_INFO}
        return {"XXBTZUSD": {"c": ["100000.0", "0.1"]}}

    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        self.private_calls.append((method, dict(params)))
        self.counts[method] = self.counts.get(method, 0) + 1
        if self.fail_on == method and self.counts[method] == self.fail_at:
            raise rp.ApiError(f"{method} returned error ['EGeneral:Injected']")
        if method == "AddOrder":
            return self._add_order(params)
        if method == "QueryOrders":
            return self._query_orders(params["txid"])
        if method == "OpenOrders":
            return {"open": self._open_orders()}
        if method == "CancelOrder":
            self.cancelled.add(params["txid"])
            return {"count": 1}
        raise AssertionError(method)

    def _add_order(self, params: dict[str, str]) -> dict[str, Any]:
        both = "userref" in params and "cl_ord_id" in params
        validate = params.get("validate") == "true"
        if both and not (validate and self.probe_ok):
            raise rp.ApiError(f"AddOrder returned error ['{EXCLUSIVE_ERROR}']")
        has_close = any(k.startswith("close[") for k in params)
        if "cl_ord_id" in params and has_close and self.reject_cl_ord_id_close:
            raise rp.ApiError(f"AddOrder returned error ['{self.cl_ord_id_close_error}']")
        if validate:
            return {"descr": {"order": "buy 0.00010000 XBTUSD @ market"}}
        txid = self.live_txids.pop(0)
        self.sent[txid] = dict(params)
        return {"descr": {"order": f"order {txid}"}, "txid": [txid]}

    def _identity(self, entry: str) -> dict[str, Any]:
        sent = self.sent[entry]
        out: dict[str, Any] = {}
        if "userref" in sent:
            out["userref"] = int(sent["userref"])
        if "cl_ord_id" in sent:
            out["cl_ord_id"] = sent["cl_ord_id"]
        return out

    def _query_orders(self, txid: str) -> dict[str, Any]:
        self.queried.add(txid)
        info: dict[str, Any] = {
            "status": "closed",
            "vol": "0.0001",
            "vol_exec": self.flatten_vol_exec if txid in FLATTENS else "0.0001",
            "opentm": 1.7e9,
            "fee": "0.04",
            "trades": ["TRADE-ID-1"],
            "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "market"},
        }
        if txid in CLOSES:
            info.update(self._identity(txid))
        return {txid: info}

    def _open_orders(self) -> dict[str, Any]:
        open_orders: dict[str, Any] = {
            FOREIGN: {
                "status": "open",
                "refid": None,
                "userref": 5,
                "descr": {"pair": "ETHUSD"},
            }
        }
        for entry, close in CLOSES.items():
            if entry not in self.queried or close in self.cancelled:
                continue
            identity = self._identity(entry)
            if not self.close_inherits_cl_ord_id:
                identity.pop("cl_ord_id", None)
            open_orders[close] = {
                "status": "open",
                "refid": entry,
                "opentm": 1.7e9,
                **identity,
                "descr": {
                    "pair": "XBTUSD",
                    "type": "sell",
                    "ordertype": "limit",
                    "price": "150000.0",
                },
            }
        return open_orders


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
    assert orders[close_ph]["userref"] == -17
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
    assert "AddOrder" in out and "-17" in out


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
    assert probe["userref"] == "-17"
    assert probe["cl_ord_id"]
    assert a_entry["userref"] == "-17"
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
    assert "-17" in lines[0] and "cl_ord_id" in lines[0]
    assert "-17" in lines[1] and "cl_ord_id" not in lines[1]
    assert "cl_ord_id" in lines[7] and "userref" not in lines[7]
    assert all("validate" not in ln for ln in lines[1:])
    assert fake.private_calls == []


def test_probe_is_first_private_call_and_is_validate_only() -> None:
    fake = FakeKraken()
    _fixture(fake)
    method, params = fake.private_calls[0]
    assert method == "AddOrder"
    assert params["validate"] == "true"
    assert params["userref"] == "-17"
    assert params["cl_ord_id"]


def test_no_non_probe_add_order_carries_both_userref_and_cl_ord_id() -> None:
    fake = _accepting()
    _fixture(fake)
    adds = _adds(fake)
    assert len(adds) == 5  # probe, A entry, A flatten, B entry, B flatten
    for params in adds[1:]:
        assert not ("userref" in params and "cl_ord_id" in params)
        assert "validate" not in params
    assert adds[1]["userref"] == "-17" and "cl_ord_id" not in adds[1]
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
    assert len(_steps(fixture, "a_")) == 6
    assert len(_steps(fixture, "b_")) == 6


def test_accepted_probe_makes_finding_false_without_aborting() -> None:
    fixture = _fixture(_accepting(probe_ok=True))
    (probe,) = _steps(fixture, "probe_")
    assert probe["response"]["error"] == []
    assert fixture["findings"]["userref_and_cl_ord_id_mutually_exclusive"] is False
    assert fixture["provenance"]["complete"] is True


def test_step_names_are_unique_and_prefixed_per_cycle() -> None:
    fixture = _fixture(_accepting())
    names = [s["step"] for s in fixture["steps"]]
    assert len(names) == len(set(names)) == 13
    assert names[0].startswith("probe_")
    assert all(n.startswith("a_") for n in names[1:7])
    assert all(n.startswith("b_") for n in names[7:])
    assert [s["endpoint"] for s in fixture["steps"][1:7]] == CYCLE_METHODS
    assert [s["endpoint"] for s in fixture["steps"][7:]] == CYCLE_METHODS


def test_placeholders_are_consistent_across_both_cycles() -> None:
    fixture = _fixture(_accepting())
    a_add = _steps(fixture, "a_", "AddOrder")
    b_add = _steps(fixture, "b_", "AddOrder")
    a_entry, a_flat = (s["response"]["result"]["txid"][0] for s in a_add)
    b_entry, b_flat = (s["response"]["result"]["txid"][0] for s in b_add)
    assert a_entry == "TXID-1"
    assert len({a_entry, a_flat, b_entry, b_flat}) == 4
    assert _steps(fixture, "b_", "QueryOrders")[0]["request"]["txid"] == b_entry
    assert _steps(fixture, "b_", "QueryOrders")[1]["request"]["txid"] == b_flat
    assert list(_steps(fixture, "b_", "QueryOrders")[1]["response"]["result"]) == [b_flat]
    assert _steps(fixture, "a_", "QueryOrders")[1]["request"]["txid"] == a_flat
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


def test_unconfirmed_flatten_is_reported_false() -> None:
    findings = _fixture(_accepting(flatten_vol_exec="0.00005"))["findings"]
    assert findings["a_flatten_confirmed"] is False
    assert findings["b_flatten_confirmed"] is False


def test_failure_in_cycle_b_cleans_up_only_unsettled_orders_and_names_both_cycles(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = _accepting(fail_on="QueryOrders", fail_at=3)  # entry B query, after cycle A completed
    plan = rp.build_plan(fake, "XBTUSD")
    with pytest.raises(rp.ApiError):
        rp.run_live(fake, "XBTUSD", plan, rp.Redactor(), sleep=_no_sleep)
    cancels = [p["txid"] for m, p in fake.private_calls if m == "CancelOrder"]
    assert cancels == [CLOSE, ENTRY_B]  # A's close once (normal flow), then B's open entry
    assert FOREIGN not in cancels
    err = capsys.readouterr().err
    assert "flatten" in err
    assert "-17" in err
    assert "cl_ord_id" in err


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
    assert len(fixture["steps"]) == 8  # probe + 6 cycle A steps + the rejected B entry
    methods = [m for m, _ in fake.private_calls]
    assert methods.count("QueryOrders") == 2  # cycle A only
    assert methods.count("OpenOrders") == 1  # cycle A only
    assert len(_adds(fake)) == 4  # probe, A entry, A flatten, rejected B entry (no B flatten)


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
    assert methods.count("OpenOrders") == 2  # cycle A poll + the cleanup scan
    assert all(m != "CancelAll" for m in methods)
    err = capsys.readouterr().err
    assert "DID NOT COMPLETE" in err
    assert "-17" in err and "cl_ord_id" in err
    run = excinfo.value.run  # type: ignore[attr-defined]
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    assert fixture["provenance"]["complete"] is False
    path = rp.write_fixture(fixture, red, KEY, SECRET, "2026-12-05")
    assert path.name == "kraken_c001_c002_2026-12-05_partial.json"


def test_accepted_cycle_b_entry_runs_full_cycle_and_flag_is_false() -> None:
    fixture = _fixture(_accepting())
    assert len(_steps(fixture, "b_")) == 6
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
    fake = _accepting(fail_on="QueryOrders", fail_at=3)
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
    # url is a non-http marker; recorded_utc is derived (no invented time) from recorded_date.
    assert entry["url"].startswith("private:")
    assert entry["recorded_utc"] == f"{provenance['recorded_date']}T00:00:00Z"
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
    assert _live_main(_accepting(fail_on="QueryOrders", fail_at=3)) == 1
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
    assert entry["recorded_utc"] == "2026-12-05T00:00:00Z"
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


def test_private_methods_are_allowlisted() -> None:
    transport = rp.Transport(KEY, SECRET)
    for method in ("CancelAll", "Balance", "AddOrderBatch"):
        with pytest.raises(ValueError, match="refusing"):
            transport.private(method, {})
    with pytest.raises(ValueError, match="refusing"):
        transport.public("Depth", {})
