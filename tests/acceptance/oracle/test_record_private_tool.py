"""Offline tests for tools/record_private.py (no network, no keys, fake transport only)."""

from __future__ import annotations

import importlib.util
import json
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


class FakeKraken:
    """Scripted transport. `fail_on` makes the first call to that private method raise."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.private_calls: list[tuple[str, dict[str, str]]] = []
        self.fail_on = fail_on
        self.adds = 0
        self.entry_done = False

    def public(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        if method == "AssetPairs":
            return {"XXBTZUSD": PAIR_INFO}
        return {"XXBTZUSD": {"c": ["100000.0", "0.1"]}}

    def private(self, method: str, params: dict[str, str]) -> dict[str, Any]:
        self.private_calls.append((method, dict(params)))
        if self.fail_on == method:
            self.fail_on = None
            raise rp.ApiError(f"{method} returned error ['EGeneral:Injected']")
        if method == "AddOrder":
            self.adds += 1
            return {
                "descr": {"order": f"order {ENTRY}"},
                "txid": [ENTRY if self.adds == 1 else SELL],
            }
        if method == "QueryOrders":
            self.entry_done = True
            return {
                ENTRY: {
                    "status": "closed",
                    "userref": -17,
                    "vol": "0.0001",
                    "vol_exec": "0.0001",
                    "opentm": 1.7e9,
                    "fee": "0.04",
                    "trades": ["TRADE-ID-1"],
                    "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "market"},
                }
            }
        if method == "OpenOrders":
            open_orders: dict[str, Any] = {
                FOREIGN: {
                    "status": "open",
                    "refid": None,
                    "userref": 5,
                    "descr": {"pair": "ETHUSD"},
                }
            }
            if self.entry_done:
                open_orders[CLOSE] = {
                    "status": "open",
                    "refid": ENTRY,
                    "userref": -17,
                    "cl_ord_id": "abc",
                    "opentm": 1.7e9,
                    "descr": {
                        "pair": "XBTUSD",
                        "type": "sell",
                        "ordertype": "limit",
                        "price": "150000.0",
                    },
                }
            return {"open": open_orders}
        if method == "CancelOrder":
            return {"count": 1}
        raise AssertionError(method)


def _no_sleep(_: float) -> None:
    return None


def _live(fake: FakeKraken) -> Any:  # noqa: ANN401
    red = rp.Redactor()
    plan = rp.build_plan(fake, "XBTUSD")
    return rp.run_live(fake, "XBTUSD", plan, red, sleep=_no_sleep), red


def test_plan_volume_is_max_of_ordermin_and_costmin_rounded_up() -> None:
    high = rp.plan_order(PAIR_INFO, rp.Decimal("100000.0"))  # costmin volume 0.000005 < ordermin
    assert high["volume"] == rp.Decimal("0.0001")
    low = rp.plan_order(
        PAIR_INFO, rp.Decimal("3")
    )  # costmin volume 0.1666... > ordermin, rounded up
    assert low["volume"] == rp.Decimal("0.16666667")
    assert high["close_price"] == rp.Decimal("150000.0")


def test_redaction_keeps_refid_to_entry_placeholder_and_strips_secrets() -> None:
    fake = FakeKraken()
    run, red = _live(fake)
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    text = json.dumps(fixture)
    open_step = next(s for s in fixture["steps"] if s["step"] == "poll_open_orders")
    orders = open_step["response"]["result"]["open"]
    entry_ph = fixture["steps"][0]["response"]["result"]["txid"][0]
    assert entry_ph == "TXID-1"
    (close_ph,) = orders
    assert orders[close_ph]["refid"] == entry_ph
    assert orders[close_ph]["userref"] == -17
    assert orders[close_ph]["cl_ord_id"] == "abc"
    assert "other_open_orders_dropped" not in open_step["response"]["result"]
    for leaked in (
        ENTRY,
        CLOSE,
        SELL,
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
    assert fixture["provenance"]["recorded_by"] == "owner"
    assert fixture["provenance"]["complete"] is True


def test_write_fixture_refuses_leaks_and_writes_clean_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rp, "PRIVATE_DIR", tmp_path)
    run, red = _live(FakeKraken())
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


def test_entry_add_order_sends_non_empty_cl_ord_id_and_fixture_keeps_it() -> None:
    plan = rp.plan_order(PAIR_INFO, rp.Decimal("100000.0"))
    method, params = rp.request_plan("XBTUSD", plan)[0]
    assert method == "AddOrder"
    assert params.get("cl_ord_id")

    fake = FakeKraken()
    run, _ = _live(fake)
    sent = next(p for m, p in fake.private_calls if m == "AddOrder")
    assert sent.get("cl_ord_id")
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    entry_step = next(s for s in fixture["steps"] if s["step"] == "entry_add_order")
    assert entry_step["request"].get("cl_ord_id") == sent["cl_ord_id"]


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
    run, _ = _live(FakeKraken())
    fixture = rp.build_fixture(run, "XBTUSD", "2026-12-05", "0" * 64)
    open_steps = [s for s in fixture["steps"] if s["endpoint"] == "OpenOrders"]
    assert open_steps
    assert "other_open_orders_dropped" not in json.dumps(fixture)


def test_private_methods_are_allowlisted() -> None:
    transport = rp.Transport(KEY, SECRET)
    for method in ("CancelAll", "Balance", "AddOrderBatch"):
        with pytest.raises(ValueError, match="refusing"):
            transport.private(method, {})
    with pytest.raises(ValueError, match="refusing"):
        transport.public("Depth", {})
