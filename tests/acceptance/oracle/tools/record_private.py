"""Record two undocumented Kraken behaviours with ONE tiny live round trip (stdlib only).

Records, as an oracle fixture under fixtures/private/:
  C-001 (#292): when an entry order with a conditional close FILLS, Kraken releases the
        close as a new order whose `refid` is the entry's txid and which inherits the
        entry's `userref` (and perhaps `cl_ord_id`).
  C-002: Kraken accepts a NEGATIVE `userref` on AddOrder and echoes it in
        QueryOrders / OpenOrders.

This tool is run by the OWNER only. It is independent of market_connector (own signing,
own HTTP); it never imports the implementation. It talks to these private endpoints only:
AddOrder, QueryOrders, OpenOrders, CancelOrder (never CancelAll). Public AssetPairs and
Ticker are used to size the order.

Keys come only from the environment: KRAKEN_API_KEY, KRAKEN_API_SECRET. They, the nonce
and the signature are never printed, logged or written.

DRY RUN IS THE DEFAULT: it prints the plan (redacted) and exits. Live mode needs BOTH
--live and typing the exact phrase "RECORD LIVE" at the prompt.

Usage:
    python -I tests/acceptance/oracle/tools/record_private.py --pair XBTUSD
    python -I tests/acceptance/oracle/tools/record_private.py --pair XBTUSD --live
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import time
import tomllib
import urllib.request
import uuid
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

if TYPE_CHECKING:
    from collections.abc import Callable

ORACLE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = ORACLE_DIR / "fixtures"
PRIVATE_DIR = FIXTURES_DIR / "private"
TOOL_VERSION = "4"
INDEX_PATH = FIXTURES_DIR / "INDEX.toml"
INDEX_HEADER = (
    "# Recorded public fixtures (raw response bytes). Managed by tools/record_public.py.\n"
    "# Fields: name, url, recorded_utc, sha256, file.\n"
)
INDEX_CORE_KEYS = ("name", "url", "recorded_utc", "sha256", "file")
INDEX_SOURCE = "kraken private REST: AddOrder, QueryOrders, OpenOrders, CancelOrder"
TXID_RE = re.compile(r"O[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{6}")
CL_ORD_ID_CLOSE_ERROR = "EOrder:cl_ord_id is not supported on conditional close"
HOST = "https://api.kraken.com"
PUBLIC_PREFIX = "/0/public/"
PRIVATE_PREFIX = "/0/private/"
ALLOWED_PUBLIC = frozenset({"AssetPairs", "Ticker"})
ALLOWED_PRIVATE = frozenset({"AddOrder", "QueryOrders", "OpenOrders", "CancelOrder"})
LIVE_PHRASE = "RECORD LIVE"
TEST_USERREF = -17
CLOSE_MARKUP = Decimal("1.5")
WORST_CASE_TAKER_FEE_PCT = Decimal("0.40")
ENTRY_TIMEOUT_S = 30.0
CLOSE_TIMEOUT_S = 60.0
POLL_INTERVAL_S = 2.0
PAIR_RE = re.compile(r"^[A-Z0-9]+$")
REDACTION_NOTE = (
    "txid/ordertxid replaced by TXID-n placeholders (relations kept); account data, "
    "fills, fees, trade ids, balances, IPs, nonces, signatures and all timestamps dropped "
    "(only the recording date is kept); only orders created by this run are kept; "
    "order info is a whitelist of fields."
)

Params = dict[str, str]
Json = dict[str, Any]


class ApiError(RuntimeError):
    """Kraken returned a non-empty error array (only the array is ever shown)."""

    def __init__(self, message: str, errors: list[str] | None = None) -> None:
        super().__init__(message)
        self.errors: list[str] = errors if errors is not None else [message]


# --------------------------------------------------------------------------- transport


def sign(secret_b64: str, path: str, nonce: str, postdata: str) -> str:
    """Kraken scheme: b64(HMAC-SHA512(b64decode(secret), path + SHA256(nonce + postdata)))."""
    digest = hashlib.sha256((nonce + postdata).encode()).digest()
    mac = hmac.new(base64.b64decode(secret_b64), path.encode() + digest, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN201
        raise RuntimeError(f"refusing redirect ({code})")


def _open(request: urllib.request.Request) -> bytes:
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=30) as response:
        data: bytes = response.read()
    return data


class Transport:
    """Real HTTP transport. Tests replace it with a fake exposing the same two methods."""

    def __init__(self, key: str | None = None, secret: str | None = None) -> None:
        self._key = key
        self._secret = secret
        self._last_nonce = 0

    def public(self, method: str, params: Params) -> Json:
        if method not in ALLOWED_PUBLIC:
            raise ValueError(f"refusing public method {method!r}")
        url = f"{HOST}{PUBLIC_PREFIX}{method}?{urlencode(params)}"
        request = urllib.request.Request(
            url, method="GET", headers={"User-Agent": "oracle-record-private/1"}
        )  # noqa: S310
        return _checked(_open(request), method)

    def private(self, method: str, params: Params) -> Json:
        if method not in ALLOWED_PRIVATE:
            raise ValueError(f"refusing private method {method!r}")
        if not self._key or not self._secret:
            raise RuntimeError("API keys are not loaded")
        path = f"{PRIVATE_PREFIX}{method}"
        self._last_nonce = max(self._last_nonce + 1, time.time_ns() // 1000)
        nonce = str(self._last_nonce)
        postdata = urlencode({"nonce": nonce, **params})
        headers = {
            "API-Key": self._key,
            "API-Sign": sign(self._secret, path, nonce, postdata),
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "oracle-record-private/1",
        }
        request = urllib.request.Request(
            f"{HOST}{path}", data=postdata.encode(), method="POST", headers=headers
        )  # noqa: S310
        return _checked(_open(request), method)


def _checked(raw: bytes, method: str) -> Json:
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"non-JSON response from {method}") from exc
    if not isinstance(body, dict) or "result" not in body and body.get("error") == []:
        raise RuntimeError(f"unexpected response shape from {method}")
    if body.get("error") != []:
        raise ApiError(f"{method} returned error {body.get('error')!r}", list(body["error"]))
    result: Json = body["result"]
    return result


# --------------------------------------------------------------------------- redaction


class Redactor:
    """Maps every real txid to a stable TXID-n placeholder, keeping relations."""

    def __init__(self) -> None:
        self._map: dict[str, str] = {}

    def txid(self, real: str) -> str:
        if real not in self._map:
            self._map[real] = f"TXID-{len(self._map) + 1}"
        return self._map[real]

    def known(self, real: str) -> bool:
        return real in self._map

    def scrub(self, text: str) -> str:
        for real, placeholder in self._map.items():
            text = text.replace(real, placeholder)
        return text

    def leaks(self, serialized: str) -> list[str]:
        return [real for real in self._map if real in serialized]


ORDER_KEEP = ("status", "reason", "userref", "cl_ord_id", "vol", "vol_exec", "oflags")


def redact_order(info: Json, red: Redactor) -> Json:
    """Whitelist of order fields; refid mapped to the entry placeholder; descr scrubbed."""
    out: Json = {k: info[k] for k in ORDER_KEEP if k in info}
    refid = info.get("refid")
    out["refid"] = red.txid(refid) if isinstance(refid, str) and refid else refid
    descr = info.get("descr")
    if isinstance(descr, dict):
        out["descr"] = {k: red.scrub(v) if isinstance(v, str) else v for k, v in descr.items()}
    return out


def redact_add_order(result: Json, red: Redactor) -> Json:
    descr = result.get("descr") if isinstance(result.get("descr"), dict) else {}
    return {
        "descr": {k: red.scrub(v) if isinstance(v, str) else v for k, v in descr.items()},
        "txid": [red.txid(t) for t in result.get("txid", [])],
    }


def redact_orders_map(orders: Json, red: Redactor, only_known: bool) -> tuple[Json, int]:
    """Redact {txid: info}. With only_known, orders not made by this run are dropped (counted)."""
    kept: Json = {}
    dropped = 0
    for txid, info in orders.items():
        refid = info.get("refid") if isinstance(info, dict) else None
        mine = red.known(txid) or (isinstance(refid, str) and red.known(refid))
        if only_known and not mine:
            dropped += 1
            continue
        kept[red.txid(txid)] = redact_order(info, red)
    return kept, dropped


# --------------------------------------------------------------------------- planning


def decimals(value: str | int) -> Decimal:
    return Decimal(str(value))


def plan_order(pair_info: Json, last: Decimal) -> Json:
    """Volume = max(ordermin, volume for costmin) rounded UP to lot_decimals; close price +50%."""
    lot_decimals = int(pair_info["lot_decimals"])
    pair_decimals = int(pair_info["pair_decimals"])
    ordermin = decimals(pair_info["ordermin"])
    costmin = decimals(pair_info.get("costmin", "0"))
    quantum = Decimal(1).scaleb(-lot_decimals)
    volume = max(ordermin, costmin / last).quantize(quantum, rounding=ROUND_UP)
    tick = Decimal(1).scaleb(-pair_decimals)
    close_price = (last * CLOSE_MARKUP).quantize(tick, rounding=ROUND_DOWN)
    fee_known = bool(pair_info.get("fees"))
    fee_pct = decimals(pair_info["fees"][0][1]) if fee_known else WORST_CASE_TAKER_FEE_PCT
    cost = volume * last
    fee_each = cost * fee_pct / 100
    return {
        "cl_ord_id": str(uuid.uuid4()),
        "fee_known": fee_known,
        "volume": volume,
        "last": last,
        "close_price": close_price,
        "cost": cost,
        "fee_pct": fee_pct,
        "fee_each": fee_each,
    }


def fmt(value: Decimal) -> str:
    return format(value, "f")


def request_plan(pair: str, plan: Json) -> list[tuple[str, Params]]:
    """The ordered private requests (placeholders for txids; never contains secrets)."""
    probe = entry_params(pair, plan, userref=True, cl_ord_id=True)
    probe["validate"] = "true"
    out: list[tuple[str, Params]] = [("AddOrder", probe)]
    for label, identity in (("A", {"userref": True}), ("B", {"cl_ord_id": True})):
        out += [
            ("AddOrder", entry_params(pair, plan, **identity)),
            ("QueryOrders", {"txid": f"<{label} entry txid>"}),
            ("OpenOrders", {}),
            ("CancelOrder", {"txid": f"<{label} released close txid>"}),
            ("AddOrder", flatten_params(pair, plan)),
            ("QueryOrders", {"txid": f"<{label} flatten txid>"}),
        ]
    return out


def entry_params(pair: str, plan: Json, userref: bool = False, cl_ord_id: bool = False) -> Params:
    """Entry AddOrder with a conditional close. Only the probe may carry both identifiers."""
    params: Params = {
        "pair": pair,
        "type": "buy",
        "ordertype": "market",
        "volume": fmt(plan["volume"]),
    }
    if userref:
        params["userref"] = str(TEST_USERREF)
    if cl_ord_id:
        params["cl_ord_id"] = plan["cl_ord_id"]
    params["close[ordertype]"] = "limit"
    params["close[price]"] = fmt(plan["close_price"])
    return params


def flatten_params(pair: str, plan: Json) -> Params:
    return {"pair": pair, "type": "sell", "ordertype": "market", "volume": fmt(plan["volume"])}


def print_plan(pair: str, plan: Json) -> None:
    print(f"pair={pair} last={fmt(plan['last'])} volume={fmt(plan['volume'])}")
    if not plan["fee_known"]:
        print(
            "fee schedule unavailable (AssetPairs fees empty): using the worst-case taker fee "
            f"{fmt(plan['fee_pct'])}%"
        )
    print(
        f"estimated entry cost={fmt(plan['cost'])} fee each leg at {fmt(plan['fee_pct'])}% "
        f"={fmt(plan['fee_each'])}; round trip fees ~ {fmt(plan['fee_each'] * 2)} "
        "(plus spread; the position is flattened at the end)"
    )
    print("planned private requests (nonce, signature and keys are never shown):")
    for i, (method, params) in enumerate(request_plan(pair, plan), 1):
        print(f"  {i}. POST {PRIVATE_PREFIX}{method} {json.dumps(params, sort_keys=True)}")


# --------------------------------------------------------------------------- live flow


def _never(_errors: list[str]) -> bool:
    return False


def _always(_errors: list[str]) -> bool:
    return True


def cl_ord_id_close_rejected(errors: list[str]) -> bool:
    """True only for Kraken's exact conditional-close rejection (anything else is ambiguous)."""
    return any(CL_ORD_ID_CLOSE_ERROR in e for e in errors)


class Run:
    """State of one live run: what was created, what is settled, what was observed."""

    def __init__(self, transport: Any, pair: str, plan: Json, red: Redactor) -> None:  # noqa: ANN401
        self.t = transport
        self.pair = pair
        self.plan = plan
        self.red = red
        self.steps: list[Json] = []
        self.created: list[str] = []
        self.settled: set[str] = set()
        self.sell_done = False

    def call(
        self,
        step: str,
        method: str,
        params: Params,
        tolerate: Callable[[list[str]], bool] | None = None,
    ) -> Json:
        """One private call. An API error `tolerate` accepts is recorded as the step's error."""
        try:
            result = self.t.private(method, params)
        except ApiError as exc:
            if tolerate is None or not tolerate(exc.errors):
                raise
            self.steps.append(
                {
                    "step": step,
                    "endpoint": method,
                    "_request": dict(params),
                    "_result": {},
                    "_error": list(exc.errors),
                }
            )
            return {}
        self.steps.append(
            {"step": step, "endpoint": method, "_request": dict(params), "_result": result}
        )
        return result

    def add_tolerant(
        self, step: str, params: Params, tolerate: Callable[[list[str]], bool]
    ) -> str | None:
        """AddOrder; returns None when `tolerate` accepted the rejection (nothing was placed)."""
        result = self.call(step, "AddOrder", params, tolerate)
        if not result:
            return None
        txid = result["txid"][0]
        self.red.txid(txid)
        self.created.append(txid)
        return str(txid)

    def add(self, step: str, params: Params) -> str:
        txid = self.add_tolerant(step, params, _never)
        if txid is None:
            raise RuntimeError(f"AddOrder {step} returned no order")
        return txid


def wait_closed(
    run: Run,
    step: str,
    txid: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Poll QueryOrders until the order is closed; settled orders are never cancelled later."""
    deadline = clock() + ENTRY_TIMEOUT_S
    while True:
        info = run.call(step, "QueryOrders", {"txid": txid})[txid]
        status = info.get("status")
        if status == "closed":
            run.settled.add(txid)
            return
        if status in ("canceled", "expired"):
            run.settled.add(txid)
            raise RuntimeError(f"order ended as {status!r} before filling")
        if clock() > deadline:
            raise RuntimeError("timeout waiting for an order to close")
        sleep(POLL_INTERVAL_S)


def wait_released_close(
    run: Run, prefix: str, entry: str, sleep: Callable[[float], None], clock: Callable[[], float]
) -> str:
    """Poll OpenOrders until the close released by the entry (refid == entry txid) appears."""
    deadline = clock() + CLOSE_TIMEOUT_S
    while True:
        open_orders = run.call(f"{prefix}poll_open_orders", "OpenOrders", {}).get("open", {})
        for txid, order in open_orders.items():
            if order.get("refid") == entry:
                run.red.txid(txid)
                run.created.append(txid)
                return str(txid)
        if clock() > deadline:
            raise RuntimeError("timeout waiting for the released close order in OpenOrders")
        sleep(POLL_INTERVAL_S)


def run_cycle(
    run: Run,
    prefix: str,
    entry_request: Params,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    tolerate_entry: Callable[[list[str]], bool] = _never,
) -> None:
    """Entry (with close) -> fill -> released close -> cancel it -> flatten -> confirm flatten.

    A rejection of the entry accepted by `tolerate_entry` is recorded and ends the cycle.
    """
    entry = run.add_tolerant(f"{prefix}entry_add_order", entry_request, tolerate_entry)
    if entry is None:
        return
    wait_closed(run, f"{prefix}entry_query_orders", entry, sleep, clock)
    close_txid = wait_released_close(run, prefix, entry, sleep, clock)
    run.call(f"{prefix}cancel_released_close", "CancelOrder", {"txid": close_txid})
    run.settled.add(close_txid)
    sell = run.add(f"{prefix}flatten_market_sell", flatten_params(run.pair, run.plan))
    run.settled.add(sell)
    wait_closed(run, f"{prefix}flatten_query_orders", sell, sleep, clock)


def run_live(
    transport: Any,  # noqa: ANN401
    pair: str,
    plan: Json,
    red: Redactor,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Run:
    """Execute the live sequence; ALWAYS clean up in finally. The Run carries the evidence."""
    run = Run(transport, pair, plan, red)
    ok = False
    try:
        probe = entry_params(pair, plan, userref=True, cl_ord_id=True)
        probe["validate"] = "true"
        run.call("probe_add_order", "AddOrder", probe, tolerate=_always)
        run_cycle(run, "a_", entry_params(pair, plan, userref=True), sleep, clock)
        run_cycle(
            run,
            "b_",
            entry_params(pair, plan, cl_ord_id=True),
            sleep,
            clock,
            tolerate_entry=cl_ord_id_close_rejected,
        )
        run.sell_done = True
        ok = True
    except Exception as exc:
        exc.run = run  # type: ignore[attr-defined]  # evidence of a partial run is still stored
        raise
    finally:
        cleanup(run, scan=not ok)
        if not ok:
            print_manual_instructions(run)
    return run


def cleanup(run: Run, scan: bool = True) -> None:
    """Best effort: cancel each still-open order THIS run created, by txid (never CancelAll)."""
    targets = [t for t in run.created if t not in run.settled]
    try:  # a released close may exist that we never saw; find it by refid
        open_orders = run.t.private("OpenOrders", {}).get("open", {}) if scan else {}
        for txid, order in open_orders.items():
            if (
                order.get("refid") in run.created
                and txid not in targets
                and txid not in run.settled
            ):
                run.red.txid(txid)
                run.created.append(txid)
                targets.append(txid)
    except Exception as exc:  # noqa: BLE001
        print(
            f"cleanup: cannot list open orders ({type(exc).__name__}); cancelling known txids only"
        )
    for txid in targets:
        try:
            run.t.private("CancelOrder", {"txid": txid})
            run.settled.add(txid)
            print(f"cleanup: cancelled {run.red.txid(txid)}")
        except Exception as exc:  # noqa: BLE001
            print(
                f"cleanup: FAILED to cancel {run.red.txid(txid)} ({type(exc).__name__}); "
                "cancel it manually"
            )


def print_manual_instructions(run: Run) -> None:
    print("RUN DID NOT COMPLETE. Check your Kraken account manually:", file=sys.stderr)
    print(
        f"  1. Open Orders: cancel any order on {run.pair} with userref {TEST_USERREF} "
        f"or cl_ord_id {run.plan['cl_ord_id']}.",
        file=sys.stderr,
    )
    if not run.sell_done:
        print(
            f"  2. For each entry buy of {fmt(run.plan['volume'])} {run.pair} that filled "
            "(userref cycle and cl_ord_id cycle), you may be LONG: "
            "sell that volume at market to flatten.",
            file=sys.stderr,
        )
    print("  3. Re-run the recorder only after the account is flat.", file=sys.stderr)


# --------------------------------------------------------------------------- fixture


def build_fixture(run: Run, args_pair: str, today: str, tool_sha: str) -> Json:
    red = run.red
    steps: list[Json] = []
    for s in run.steps:
        req = {k: (red.txid(v) if red.known(v) else v) for k, v in s["_request"].items()}
        result = s["_result"]
        if s["endpoint"] == "AddOrder":
            body: Json = redact_add_order(result, red)
        elif s["endpoint"] == "QueryOrders":
            body, _ = redact_orders_map(result, red, only_known=True)
        elif s["endpoint"] == "OpenOrders":
            kept, _dropped = redact_orders_map(result.get("open", {}), red, only_known=True)
            body = {"open": kept}
        else:  # CancelOrder
            body = {"count": result.get("count")}
        steps.append(
            {
                "step": s["step"],
                "endpoint": s["endpoint"],
                "request": req,
                "response": {"error": [red.scrub(e) for e in s.get("_error", [])], "result": body},
            }
        )
    return {
        "provenance": {
            "recorded_date": today,
            "recorded_by": "owner",
            "tool": "tests/acceptance/oracle/tools/record_private.py",
            "tool_version": TOOL_VERSION,
            "tool_sha256": tool_sha,
            "endpoints": sorted({s["endpoint"] for s in steps}),
            "pair": args_pair,
            "volume": fmt(run.plan["volume"]),
            "userref": TEST_USERREF,
            "complete": run.sell_done,
            "redaction": REDACTION_NOTE,
        },
        "findings": findings(steps),
        "steps": steps,
    }


def _cycle_facts(steps: list[Json], prefix: str) -> tuple[Json, Json | None, Json, bool]:
    """(entry request, released close order, entry query info, flatten confirmed) of one cycle."""
    entry_add = next((s for s in steps if s["step"] == f"{prefix}entry_add_order"), None)
    entry_txids = entry_add["response"]["result"]["txid"] if entry_add else []
    entry_id = entry_txids[0] if entry_txids else None
    entry_req: Json = entry_add["request"] if entry_add else {}
    entry_info: Json = {}
    released: Json | None = None
    flatten_ok = False
    for s in steps:
        result = s["response"]["result"]
        if s["step"] == f"{prefix}entry_query_orders" and entry_id:
            entry_info = result.get(entry_id, {})
        elif s["step"] == f"{prefix}poll_open_orders":
            for order in result["open"].values():
                if order.get("refid") == entry_id:
                    released = order
        elif s["step"] == f"{prefix}flatten_query_orders":
            info = next(iter(result.values()), {})
            flatten_ok = (
                info.get("status") == "closed"
                and "vol" in info
                and "vol_exec" in info
                and decimals(info["vol_exec"]) >= decimals(info["vol"])
            )
    return entry_req, released, entry_info, flatten_ok


def findings(steps: list[Json]) -> Json:
    """Derived facts, computed from the redacted steps only."""
    out: Json = {}
    probe = next((s for s in steps if s["step"] == "probe_add_order"), None)
    if probe is not None:
        errors = probe["response"]["error"]
        out["userref_and_cl_ord_id_mutually_exclusive"] = any(
            "userref" in e and "cl_ord_id" in e for e in errors
        )
    _, a_close, a_entry, a_flat = _cycle_facts(steps, "a_")
    out["entry_userref_echoed_in_query_orders"] = a_entry.get("userref") == TEST_USERREF
    out["C-001_released_close_refid_equals_entry_txid"] = a_close is not None
    out["C-001_released_close_inherits_userref"] = a_close is not None and a_close.get(
        "userref"
    ) == a_entry.get("userref")
    out["C-002_negative_userref_echoed_in_open_orders"] = (
        a_close is not None and a_close.get("userref") == TEST_USERREF
    )
    out["a_flatten_confirmed"] = a_flat
    b_req, b_close, _, b_flat = _cycle_facts(steps, "b_")
    sent_cl_ord_id = b_req.get("cl_ord_id")
    b_entry = next((s for s in steps if s["step"] == "b_entry_add_order"), None)
    rejected = b_entry is not None and cl_ord_id_close_rejected(b_entry["response"]["error"])
    out["cl_ord_id_rejected_on_conditional_close"] = rejected
    if rejected:  # nothing was placed, so there is no cycle B outcome to report
        out["C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid"] = None
        out["C-001_released_close_cl_ord_id_present"] = None
        out["C-001_released_close_cl_ord_id_equals_entry"] = None
        out["b_flatten_confirmed"] = None
        return out
    out["C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid"] = b_close is not None
    out["C-001_released_close_cl_ord_id_present"] = b_close is not None and "cl_ord_id" in b_close
    out["C-001_released_close_cl_ord_id_equals_entry"] = (
        b_close is not None
        and sent_cl_ord_id is not None
        and b_close.get("cl_ord_id") == sent_cl_ord_id
    )
    out["b_flatten_confirmed"] = b_flat
    return out


def write_fixture(fixture: Json, red: Redactor, key: str, secret: str, today: str) -> Path:
    text = json.dumps(fixture, indent=2, sort_keys=True) + "\n"
    if red.leaks(text):
        raise RuntimeError("redaction leak: a real txid is still present; nothing stored")
    for secret_value in (key, secret):
        if secret_value and secret_value in text:
            raise RuntimeError("a credential is present in the fixture; nothing stored")
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    suffix = "" if fixture["provenance"]["complete"] else "_partial"
    path = PRIVATE_DIR / f"kraken_c001_c002_{today}{suffix}.json"
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- index


def _index_block(entry: dict[str, str]) -> str:
    """One INDEX.toml block, in record_public's style: core keys first, unknown keys kept."""
    keys = [*INDEX_CORE_KEYS, *(k for k in entry if k not in INDEX_CORE_KEYS)]

    def esc(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')

    return "\n[[fixture]]\n" + "".join(f'{k} = "{esc(entry[k])}"\n' for k in keys)


def update_index(entry: dict[str, str], path: Path) -> None:
    entries: dict[str, dict[str, str]] = {}
    if path.is_file():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        entries = {e["name"]: e for e in data.get("fixture", [])}
    entries[entry["name"]] = entry
    text = INDEX_HEADER + "".join(_index_block(entries[n]) for n in sorted(entries))
    path.write_text(text, encoding="utf-8")


def index_entry(path: Path, key: str, secret: str) -> dict[str, str]:
    """Validate a recorded fixture and build its INDEX entry. Raises ValueError on refusal."""
    resolved = path.resolve()
    if resolved.parent != PRIVATE_DIR.resolve():
        raise ValueError(f"refusing {path}: not directly inside {PRIVATE_DIR}")
    raw = resolved.read_bytes()
    text = raw.decode("utf-8")
    provenance = json.loads(text).get("provenance", {})
    if provenance.get("complete") is not True:
        raise ValueError(f"refusing {path.name}: provenance.complete is not true")
    if TXID_RE.search(text):
        raise ValueError(f"refusing {path.name}: a real-looking txid is present")
    if any(secret_value and secret_value in text for secret_value in (key, secret)):
        raise ValueError(f"refusing {path.name}: a credential is present")
    date = provenance["recorded_date"]
    return {
        "name": f"kraken-private-c001-c002-{date}",
        "url": f"private:kraken-rest-private-c001-c002-{date}",
        "recorded_utc": f"{date}T00:00:00Z",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file": resolved.relative_to(ORACLE_DIR.resolve()).as_posix(),
        "source": INDEX_SOURCE,
        "tool": "tools/record_private.py",
        "tool_version": str(provenance["tool_version"]),
        "tool_sha256": str(provenance["tool_sha256"]),
    }


def index_existing(path: Path, key: str, secret: str) -> int:
    """Register one fixture in INDEX.toml; the index is untouched unless every check passes."""
    try:
        entry = index_entry(path, key, secret)
    except (ValueError, OSError, KeyError) as exc:
        print(f"NOT INDEXED: {exc}", file=sys.stderr)
        return 2
    update_index(entry, INDEX_PATH)
    print(f"indexed {entry['name']} in {INDEX_PATH.name}")
    return 0


# --------------------------------------------------------------------------- main


def live_confirmed(live: bool, input_fn: Callable[[str], str] = input) -> bool:
    """Live needs BOTH the --live flag and the exact phrase. Without the flag, never even prompt."""
    if not live:
        return False
    return (
        input_fn(f'Type "{LIVE_PHRASE}" to place REAL orders on your Kraken account: ')
        == LIVE_PHRASE
    )


def build_plan(transport: Any, pair: str) -> Json:  # noqa: ANN401
    pairs = transport.public("AssetPairs", {"pair": pair})
    info = next(iter(pairs.values()))
    ticker = next(iter(transport.public("Ticker", {"pair": pair}).values()))
    return plan_order(info, Decimal(ticker["c"][0]))


def main(
    argv: list[str] | None = None,
    transport: Any = None,  # noqa: ANN401
    input_fn: Callable[[str], str] = input,
    env: dict[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--pair", help="REST altname, e.g. XBTUSD (required unless indexing)")
    parser.add_argument(
        "--live", action="store_true", help="place REAL orders (also needs the typed phrase)"
    )
    parser.add_argument(
        "--index-existing",
        metavar="PATH",
        help="register an already recorded COMPLETE fixture in INDEX.toml (no network)",
    )
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    key, secret = env.get("KRAKEN_API_KEY", ""), env.get("KRAKEN_API_SECRET", "")
    if args.index_existing:
        return index_existing(Path(args.index_existing), key, secret)
    if not args.pair or not PAIR_RE.match(args.pair):
        parser.error("--pair must be a REST altname like XBTUSD")

    t = transport or Transport(key or None, secret or None)
    plan = build_plan(t, args.pair)
    print_plan(args.pair, plan)

    if not args.live:
        print("DRY RUN: nothing was sent to any private endpoint. Add --live to record.")
        return 0
    if not (key and secret):
        print("KRAKEN_API_KEY and KRAKEN_API_SECRET must be set for --live.", file=sys.stderr)
        return 2
    if not live_confirmed(args.live, input_fn):
        print("Phrase not confirmed: aborting, nothing was sent.", file=sys.stderr)
        return 2

    red = Redactor()
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    failed = False
    try:
        run = run_live(t, args.pair, plan, red)
    except Exception as exc:  # noqa: BLE001
        print(f"LIVE RUN FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        run, failed = getattr(exc, "run", None), True
    if run is not None and run.steps:
        tool_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        path = write_fixture(
            build_fixture(run, args.pair, today, tool_sha), red, key, secret, today
        )
        print(f"recorded {path.relative_to(ORACLE_DIR.parent.parent.parent)}")
        if run.sell_done:  # only a COMPLETE fixture is ever indexed
            code = index_existing(path, key, secret)
            if code:
                return code
        print("now run: pixi run oracle-manifest, then commit the fixture and manifest.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
