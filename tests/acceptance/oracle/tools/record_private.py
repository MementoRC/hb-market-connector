"""Record undocumented Kraken behaviours with two tiny live round trips (stdlib only).

Two cycles run, one after the other: cycle A identifies its orders by a negative `userref`,
cycle B by a `cl_ord_id`. Each buys a tiny volume with a conditional close, cancels the
released close and sells what is left, so both can execute real orders.

Records, as an oracle fixture under fixtures/private/:
  C-001 (#292): when an entry order with a conditional close FILLS, Kraken releases the
        close as a new order whose `refid` is the entry's txid and which inherits the
        entry's `userref` (and perhaps `cl_ord_id`).
  C-002: Kraken accepts a NEGATIVE `userref` on AddOrder and echoes it in
        QueryOrders / OpenOrders.

This tool is run by the OWNER only. It is independent of market_connector (own signing,
own HTTP); it never imports the implementation. It talks to these private endpoints only:
GetApiKeyInfo, AddOrder, QueryOrders, OpenOrders, ClosedOrders, CancelOrder (never CancelAll).
GetApiKeyInfo is read first: the key needs query-open-trades, query-closed-trades and
modify-trades, and the account id (iban) it reports names the run lock. ClosedOrders is used to
recover orders whose AddOrder reply was lost (the entry, its released close, the flatten) and to
read terminal children before the flatten is sized; it is paged with `with_cursor`/`cursor`,
filtered by userref or cl_ord_id where possible and bounded by the run start (Kraken's own clock,
public Time, with a bounded skew tolerance) and the pair (key, altname and wsname are one pair).
Public AssetPairs, Ticker and Time are used to size the order and to date the run. The entry
orders are IOC limit buys priced at the highest tick within MAX_NOTIONAL_USD, every live AddOrder
carries a short `deadline`, and the userref is a random negative number per run. An unresolved
record <XDG_STATE_HOME>/hb-oracle/unresolved-*.json is made durable (file and directory fsynced)
BEFORE every live AddOrder, and is deleted only when the run proves clean; the next live run
reconciles it and deletes it only when every order of that run is terminal with a known fill and
the position is flat (residual below the minimum order size).

Keys come only from the environment: KRAKEN_API_KEY, KRAKEN_API_SECRET. They, the nonce
and the signature are never printed, logged or written.

DRY RUN IS THE DEFAULT: it prints the plan (redacted) and exits. Live mode needs BOTH
--live and typing the exact phrase "RECORD LIVE" at the prompt. Live mode refuses a plan
above MAX_NOTIONAL_USD and aborts when the price drifts more than MAX_PRICE_DRIFT_PCT between
the plan and the confirmation.

Usage:
    python -I tests/acceptance/oracle/tools/record_private.py --pair XBTUSD
    python -I tests/acceptance/oracle/tools/record_private.py --pair XBTUSD --live
    python -I tests/acceptance/oracle/tools/record_private.py --index-existing PATH
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import signal
import stat
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
import uuid
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

try:
    import fcntl
except ImportError:  # Windows: a lock file replaces flock
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

ORACLE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = ORACLE_DIR / "fixtures"
PRIVATE_DIR = FIXTURES_DIR / "private"
TOOL_VERSION = "10.2"
LOCK_NAME = ".record_private.lock"
JOURNAL_NAME = ".record.journal"  # record_public's index journal: every index writer repairs it
UNRESOLVED_PREFIX = "unresolved-"
REQUIRED_PERMISSIONS = ("query-open-trades", "query-closed-trades", "modify-trades")
ADD_DEADLINE_S = 30  # every live AddOrder: the matching engine rejects it after this (2..60 s)
STATE_DIR_NAME = "hb-oracle"  # per-user: <XDG_STATE_HOME or ~/.local/state>/hb-oracle/
ACCOUNT_LOCK_PREFIX = "record-private-"
ACCOUNT_DIGEST_VERSION = "p1"  # the digest format: lock and record names and the record field
ACCOUNT_DIGEST_SALT = b"hb-oracle-account-digest-salt-p1"
ACCOUNT_DIGEST_ITERATIONS = 200_000
# a whole current-format digest only: \Z, not $, so a trailing newline never matches
_ACCOUNT_DIGEST_RE = re.compile(rf"^{re.escape(ACCOUNT_DIGEST_VERSION)}-[0-9a-f]{{24}}\Z")
LOCK_WAIT_S = 10.0
MAX_CLEANUP_SCANS = 60
CLEAN_SCANS_TO_STOP = 2
CLEANUP_SETTLE_S = 8.0  # the cleanup keeps looking this long (injected sleep/clock)
CLEANUP_POLL_TIMEOUT_S = 30.0
CLOSE_SETTLE_S = 2.0  # after the first released close, keep looking for siblings this long
CLOSE_SETTLE_POLL_S = 1.0
CLOSE_QUIET_POLLS = 2
MAX_SETTLE_POLLS = 20
MAX_FINAL_PASSES = 20  # pre-flatten ClosedOrders+OpenOrders passes (<= 60 ClosedOrders reads)
CLOSED_PAGE_LIMIT = 200
CHILD_LOOKUP_TRIES = 3
REPLAY_PASSES = 5  # replay: open/closed re-reads until a cancel releases nothing new
NONCE_RE = re.compile(r"(?<!\d)(?<!\d\.)\d{13,}(?!\d)")  # not the digits of a decimal number
NONCE_DIGITS = 13
USD_QUOTES = frozenset({"ZUSD", "USD"})
LOCK_BUSY = "another live recording holds the run lock"
INDEX_PATH = FIXTURES_DIR / "INDEX.toml"
INDEX_HEADER = (
    "# Recorded public fixtures (raw response bytes). Managed by tools/record_public.py.\n"
    "# Fields: name, url, recorded_utc, sha256, file.\n"
)
INDEX_CORE_KEYS = ("name", "url", "recorded_utc", "sha256", "file")
INDEX_SOURCE = "kraken private REST: AddOrder, QueryOrders, OpenOrders, CancelOrder"
TXID_RE = re.compile(r"O[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{6}")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TOKEN_RE = re.compile(r"[A-Za-z0-9+/=_-]{20,}")
PLACEHOLDER_RE = re.compile(r"TXID-\d+")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
FILE_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")
VERSION_RE = re.compile(r"[A-Za-z0-9._-]{1,32}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
EXCLUSIVE_ERROR = "EGeneral:Invalid arguments:request cannot contain both userref and cl_ord_id"
CL_ORD_ID_CLOSE_ERROR = "EOrder:cl_ord_id is not supported on conditional close"
HOST = "https://api.kraken.com"
PUBLIC_PREFIX = "/0/public/"
PRIVATE_PREFIX = "/0/private/"
ALLOWED_PUBLIC = frozenset({"AssetPairs", "Ticker", "Time"})
CLOCK_SKEW_TOLERANCE_S = (
    120  # an order opened this long before the run start (exchange time) counts
)
RECORD_VERSION = 2
ALLOWED_PRIVATE = frozenset(
    {"GetApiKeyInfo", "AddOrder", "QueryOrders", "OpenOrders", "ClosedOrders", "CancelOrder"}
)
LIVE_PHRASE = "RECORD LIVE"
CLOSE_MARKUP = Decimal("1.5")
WORST_CASE_TAKER_FEE_PCT = Decimal("0.40")
MAX_NOTIONAL_USD = Decimal(10)
MAX_PRICE_DRIFT_PCT = Decimal(2)
ENTRY_TIMEOUT_S = 30.0
CLOSE_TIMEOUT_S = 60.0
POLL_INTERVAL_S = 2.0
FINAL_STATUSES = ("closed", "canceled", "expired")
PAIR_RE = re.compile(r"^[A-Z0-9]+$")
REDACTION_NOTE = (
    "txid/ordertxid replaced by TXID-n placeholders (relations kept); account data, "
    "fills, fees, trade ids, balances, IPs, nonces, signatures and all timestamps dropped "
    "(only the recording date is kept); only orders created by this run are kept; "
    "order info is a whitelist of fields."
)

Params = dict[str, str]
Json = dict[str, Any]


class Terminated(KeyboardInterrupt):  # noqa: N818
    """SIGTERM turned into an interrupt, so the finally-cleanup runs like it does for Ctrl-C."""


def _raise_terminated(_signum: int, _frame: object) -> None:
    raise Terminated


@contextlib.contextmanager
def sigterm_raises() -> Iterator[None]:
    """Install a SIGTERM handler that raises; the previous handler comes back afterwards.

    The previous handler is read BEFORE the install and the install sits inside the try, so a
    SIGTERM landing right after it still reaches the restoring `finally`.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # signals cannot be installed here
        return
    previous = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, _raise_terminated)
        yield
    finally:
        signal.signal(signal.SIGTERM, previous if previous is not None else signal.SIG_DFL)


class LockError(RuntimeError):
    """A run lock could not be taken (busy, foreign owner, symlink, unusable directory)."""


class ApiError(RuntimeError):
    """Kraken returned a non-empty error array (only the array is ever shown)."""

    def __init__(
        self, message: str, errors: list[str] | None = None, txids: list[str] | None = None
    ) -> None:
        super().__init__(message)
        self.errors: list[str] = errors if errors is not None else [message]
        self.txids: list[str] = list(txids or [])  # an error reply may still carry orders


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
    if not isinstance(body, dict):
        raise RuntimeError(f"unexpected response shape from {method}")
    error = body.get("error")
    if not (isinstance(error, list) and all(isinstance(e, str) for e in error)):
        raise RuntimeError(f"malformed error field in the response from {method}")
    if error:
        raise ApiError(f"{method} returned error {error!r}", list(error), _reply_txids(body))
    result = body.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"unexpected response shape from {method}")
    return result


def _reply_txids(body: Json) -> list[str]:
    """Txids an error reply still carries (the order may exist): well-formed ones only."""
    result = body.get("result")
    txids = result.get("txid") if isinstance(result, dict) else None
    return [t for t in txids if is_txid(t)] if isinstance(txids, list) else []


def is_txid(value: Any) -> bool:  # noqa: ANN401
    """A Kraken order id: exactly the TXID_RE shape (anything else is not an order id)."""
    return isinstance(value, str) and TXID_RE.fullmatch(value) is not None


# --------------------------------------------------------------------------- redaction


class Redactor:
    """Maps every real txid to a stable TXID-n placeholder, keeping relations."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        self._map: dict[str, str] = {}
        self._secrets = sorted({s for s in (secrets or []) if s}, key=len, reverse=True)

    def txid(self, real: str) -> str:
        if real not in self._map:
            self._map[real] = f"TXID-{len(self._map) + 1}"
        return self._map[real]

    def known(self, real: str) -> bool:
        return real in self._map

    def scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, "<redacted>")
        for real, placeholder in self._map.items():
            text = text.replace(real, placeholder)
        return text

    def leaks(self, serialized: str) -> list[str]:
        return [real for real in self._map if real in serialized]


def scrub_text(text: str, red: Redactor) -> str:
    """Known txids become placeholders; any other txid-like or long credential-like token goes."""
    cleaned = TOKEN_RE.sub("<redacted>", TXID_RE.sub("<redacted>", red.scrub(text)))
    return NONCE_RE.sub("<redacted>", cleaned)  # a server-echoed microsecond nonce


ORDER_KEEP = ("status", "reason", "userref", "cl_ord_id", "vol", "vol_exec", "oflags")
DESCR_KEEP = ("order", "close", "type", "ordertype", "pair", "price", "price2", "leverage")


def _nonce_like(value: Any) -> bool:  # noqa: ANN401
    """A JSON number with NONCE_DIGITS or more integer digits (a nonce echoed as a number)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    return math.isfinite(value) and len(str(int(abs(value)))) >= NONCE_DIGITS


def scrub_value(value: Any, red: Redactor) -> Any:  # noqa: ANN401
    """Scrub every string of a (possibly nested) JSON value; nonce-like numbers go too."""
    if _nonce_like(value):
        return "<redacted>"
    if isinstance(value, str):
        return scrub_text(value, red)
    if isinstance(value, list):
        return [scrub_value(v, red) for v in value]
    if isinstance(value, dict):
        return {scrub_value(k, red): scrub_value(v, red) for k, v in value.items()}
    return value


def redact_descr(descr: Any, red: Redactor) -> Json:  # noqa: ANN401
    """Whitelist of descr fields, with every string scrubbed (recursively)."""
    if not isinstance(descr, dict):
        return {}
    return {k: scrub_value(v, red) for k, v in descr.items() if k in DESCR_KEEP}


def redact_order(info: Json, red: Redactor) -> Json:
    """Whitelist of order fields (scrubbed; only a plain UUID cl_ord_id is kept raw); refid mapped.

    A string refid becomes a placeholder; a refid of any other type is scrubbed like the rest.
    """
    out: Json = {
        k: info[k] if k == "cl_ord_id" and _is_uuid(info[k]) else scrub_value(info[k], red)
        for k in ORDER_KEEP
        if k in info
    }
    refid = info.get("refid")
    out["refid"] = red.txid(refid) if isinstance(refid, str) and refid else scrub_value(refid, red)
    if isinstance(info.get("descr"), dict):
        out["descr"] = redact_descr(info["descr"], red)
    return out


def _is_uuid(value: Any) -> bool:  # noqa: ANN401
    """The recorder's own client ids are plain lower-case UUIDs; nothing else is kept raw."""
    return isinstance(value, str) and UUID_RE.fullmatch(value) is not None


def _redact_txid_item(item: Any, red: Redactor) -> Any:  # noqa: ANN401
    """A real txid becomes its placeholder; anything else in the reply is scrubbed junk."""
    if is_txid(item):
        return red.txid(item)
    return scrub_value(item, red) if isinstance(item, str | int | float | None) else "<malformed>"


def redact_add_order(result: Json, red: Redactor) -> Json:
    raw = result.get("txid")
    return {
        "descr": redact_descr(result.get("descr"), red),
        "txid": [_redact_txid_item(t, red) for t in raw] if isinstance(raw, list) else [],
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


def new_userref() -> int:
    """A random negative int32 for this run (never the old fixed -17, so runs cannot collide)."""
    while True:
        value = -(secrets.randbelow(2**31 - 1) + 1)  # -(2**31 - 1) .. -1
        if value != -17:
            return value


def plan_order(pair_info: Json, last: Decimal) -> Json:
    """Volume = max(ordermin, volume for costmin) rounded UP to lot_decimals; close price +50%.

    The entry is an IOC limit buy at the highest tick whose cost for this volume stays within
    MAX_NOTIONAL_USD. The plan also carries this run's random negative `userref`.
    """
    lot_decimals = int(pair_info["lot_decimals"])
    pair_decimals = int(pair_info["pair_decimals"])
    ordermin = decimals(pair_info["ordermin"])
    costmin = decimals(pair_info.get("costmin", "0"))
    quantum = Decimal(1).scaleb(-lot_decimals)
    volume = max(ordermin, costmin / last).quantize(quantum, rounding=ROUND_UP)
    tick = Decimal(1).scaleb(-pair_decimals)
    close_price = (last * CLOSE_MARKUP).quantize(tick, rounding=ROUND_DOWN)
    entry_price = (MAX_NOTIONAL_USD / volume).quantize(tick, rounding=ROUND_DOWN)
    fee_known = bool(pair_info.get("fees"))
    fee_pct = decimals(pair_info["fees"][0][1]) if fee_known else WORST_CASE_TAKER_FEE_PCT
    cost = volume * last
    fee_each = cost * fee_pct / 100
    return {
        "cl_ord_id": str(uuid.uuid4()),
        "userref": new_userref(),
        "entry_price": entry_price,
        "quote": pair_info.get("quote"),
        "fee_known": fee_known,
        "lot_decimals": lot_decimals,
        "ordermin": ordermin,
        "costmin": costmin,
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
            ("AddOrder", flatten_params(pair, plan, cl_ord_id=f"<{label} flatten cl_ord_id>")),
            ("QueryOrders", {"txid": f"<{label} flatten txid>"}),
        ]
    return out


def entry_params(pair: str, plan: Json, userref: bool = False, cl_ord_id: bool = False) -> Params:
    """Entry AddOrder with a conditional close. Only the probe may carry both identifiers.

    An IOC limit buy: it fills at once at or below the capped price, or not at all.
    """
    params: Params = {
        "pair": pair,
        "type": "buy",
        "ordertype": "limit",
        "price": fmt(plan["entry_price"]),
        "timeinforce": "IOC",
        "volume": fmt(plan["volume"]),
    }
    if userref:
        params["userref"] = str(plan["userref"])
    if cl_ord_id:
        params["cl_ord_id"] = plan["cl_ord_id"]
    params["close[ordertype]"] = "limit"
    params["close[price]"] = fmt(plan["close_price"])
    return params


def flatten_params(
    pair: str, plan: Json, volume: Decimal | None = None, cl_ord_id: str | None = None
) -> Params:
    """Market sell with its OWN client id (never the entry's), so a lost reply is recoverable."""
    vol = plan["volume"] if volume is None else volume
    params: Params = {"pair": pair, "type": "sell", "ordertype": "market", "volume": fmt(vol)}
    params["cl_ord_id"] = cl_ord_id if cl_ord_id is not None else str(uuid.uuid4())
    return params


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


def exclusive_rejected(errors: list[str]) -> bool:
    """The probe is tolerated only when Kraken's sole error is the mutual-exclusion rule."""
    return errors == [EXCLUSIVE_ERROR]


def cl_ord_id_close_rejected(errors: list[str]) -> bool:
    """True only for Kraken's exact conditional-close rejection as the SOLE error."""
    return errors == [CL_ORD_ID_CLOSE_ERROR]


class Cycle:
    """Tracked state of one cycle; created BEFORE its entry order is sent."""

    def __init__(self, prefix: str, key: str, value: Any) -> None:  # noqa: ANN401
        self.prefix = prefix
        self.label = prefix.rstrip("_").upper()
        self.key = key
        self.value = value
        self.txids: list[str] = []
        self.sent = False  # the entry AddOrder was (about to be) sent
        self.acked = False  # its reply carried the order ids
        self.entries: list[str] = []  # entry txids, from the reply or found again afterwards
        self.entry_exec: Decimal | None = None
        self.base_fee = Decimal(0)
        self.closes: set[str] = set()  # released closes seen for this cycle
        self.close_fills: dict[str, Decimal] = {}  # what each of them executed, once read back
        self.close_fees: dict[str, Decimal] = {}  # base fees (fcib) their fills were debited
        self.close_fill: Decimal | None = None
        self.residual: Decimal | None = None
        self.held: Decimal | None = None  # what was held before the flatten, before rounding
        self.flatten_id: str | None = None  # the flatten's own cl_ord_id, set BEFORE it is sent
        self.flatten_txids: list[str] = []
        self.flatten_exec: Decimal | None = None
        self.flat = False
        self.children_unknown = (
            False  # the last read of the terminal children (ClosedOrders) failed
        )
        self.children_unstable = False  # the pre-flatten passes never agreed

    def matches(self, order: Json) -> bool:
        return bool(order.get(self.key) == self.value)

    def owns(self, order: Json) -> bool:
        """This cycle's identity, or its flatten order's client id."""
        return self.matches(order) or (
            self.flatten_id is not None and order.get("cl_ord_id") == self.flatten_id
        )

    def describe(self) -> str:
        return f"{self.key} {self.value}"

    def close_debit(self) -> Decimal:
        """Base the closes took out of the position: what they sold plus their base fees."""
        return sum(self.close_fills.values(), Decimal(0)) + sum(
            self.close_fees.values(), Decimal(0)
        )

    def learn_close(self, txid: str, info: Json, what: str) -> None:
        """Record what a terminal close executed and its base fee; raises when unreadable."""
        fill = required_vol_exec(info, what)
        fee = base_fee_of(info)
        self.close_fills[txid] = fill
        self.close_fees[txid] = fee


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
        self.cycles: dict[str, Cycle] = {}
        self.sell_done = False
        self.cleaned = False  # the cleanup affirmatively saw nothing of this run left open
        self.lookup_failed = False  # the last lookup of a lost entry failed (fate unknown)
        # epoch seconds in EXCHANGE time (public Time, set before the first order): orders opened
        # before it (less the clock skew tolerance) are not this run's
        self.started = time.time()
        self.clock_offset = 0.0  # exchange time minus the host clock, measured with Time
        self.aliases = frozenset(plan.get("pair_aliases", ())) | {pair}  # one pair, every spelling
        self.journal: UnresolvedJournal | None = None  # made durable before every live AddOrder
        self.last_deadline = 0.0  # epoch seconds after which the last live AddOrder is void
        self._attempts: dict[str, int] = {}

    def name(self, base: str) -> str:
        """A unique step name: the first attempt keeps the base, later ones get a suffix."""
        n = self._attempts.get(base, 0) + 1
        self._attempts[base] = n
        return base if n == 1 else f"{base}_{n}"

    def start_cycle(self, prefix: str, entry_request: Params) -> Cycle:
        if "userref" in entry_request:
            cycle = Cycle(prefix, "userref", int(entry_request["userref"]))
        else:
            cycle = Cycle(prefix, "cl_ord_id", entry_request["cl_ord_id"])
        self.cycles[prefix] = cycle
        return cycle

    def call(
        self,
        step: str,
        method: str,
        params: Params,
        tolerate: Callable[[list[str]], bool] | None = None,
        cycle: Cycle | None = None,
    ) -> Json:
        """One private call; a tolerated rejection comes back as `{}`."""
        return self._send(step, method, params, tolerate, cycle) or {}

    def _send(
        self,
        step: str,
        method: str,
        params: Params,
        tolerate: Callable[[list[str]], bool] | None,
        cycle: Cycle | None,
    ) -> Json | None:
        """One private call. An API error `tolerate` accepts is recorded as the step's error.

        None means a tolerated rejection. An error reply that still carries txids is never
        tolerated: those orders are tracked. A live AddOrder carries a matching-engine
        `deadline` (not recorded: the fixture keeps no timestamps), and its unresolved record is
        durable BEFORE it is sent: when that fails the order is not sent.
        """
        wire = params
        if method == "AddOrder" and params.get("validate") != "true":
            wire = {**params, "deadline": self._deadline()}
            if self.journal is not None:
                self.journal.save(self)
        try:
            result = self.t.private(method, wire)
        except ApiError as exc:
            for txid in exc.txids:
                self.track(txid, cycle)
            if exc.txids or tolerate is None or not tolerate(exc.errors):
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
            return None
        self.steps.append(
            {"step": step, "endpoint": method, "_request": dict(params), "_result": result}
        )
        return result

    def _deadline(self) -> str:
        """EXCHANGE now + ADD_DEADLINE_S as RFC3339 UTC (Kraken accepts now + 2 s .. now + 60 s).

        The matching engine compares the deadline with its own clock: the host clock plus the
        offset measured from Time.
        """
        moment = int(time.time() + self.clock_offset) + ADD_DEADLINE_S
        self.last_deadline = float(moment)
        return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def track(self, txid: str, cycle: Cycle | None = None) -> None:
        self.red.txid(txid)
        if txid not in self.created:
            self.created.append(txid)
        if cycle is not None and txid not in cycle.txids:
            cycle.txids.append(txid)

    def add_tolerant(
        self,
        step: str,
        params: Params,
        tolerate: Callable[[list[str]], bool],
        cycle: Cycle | None = None,
    ) -> list[str] | None:
        """AddOrder; None when `tolerate` accepted the rejection. Every reply txid is tracked."""
        result = self._send(step, "AddOrder", params, tolerate, cycle)
        if result is None:
            return None
        raw = result.get("txid")
        items = raw if isinstance(raw, list) else []
        txids = [t for t in items if is_txid(t)]
        for txid in txids:
            self.track(txid, cycle)
        if not txids or len(txids) != len(items):  # placed or not, nobody knows: look it up
            raise RuntimeError(f"AddOrder {step} returned no usable order id")
        return list(dict.fromkeys(txids))  # one order listed twice is still one order

    def add(self, step: str, params: Params, cycle: Cycle | None = None) -> list[str]:
        txids = self.add_tolerant(step, params, _never, cycle)
        if txids is None:
            raise RuntimeError(f"AddOrder {step} returned no order")
        return txids


def wait_final(
    run: Run,
    base: str,
    txid: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Json:
    """Poll QueryOrders (one distinct step per attempt) until the order reaches a final status."""
    deadline = clock() + ENTRY_TIMEOUT_S
    while True:
        info = run.call(run.name(base), "QueryOrders", {"txid": txid}).get(txid)
        if not isinstance(info, dict):
            raise RuntimeError("QueryOrders returned nothing for an order of this run")
        if info.get("status") in FINAL_STATUSES:
            return info
        if clock() > deadline:
            raise RuntimeError("timeout waiting for an order to reach a final status")
        sleep(POLL_INTERVAL_S)


def fill_amount(value: Any) -> Decimal | None:  # noqa: ANN401
    """A fill as a finite, non-negative number; None for anything else (unknown, never zero)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and number >= 0 else None


def required_vol_exec(info: Json, what: str) -> Decimal:
    """The executed volume; a missing or malformed value is UNKNOWN and never assumed zero."""
    value = info.get("vol_exec")
    if value is None:
        raise RuntimeError(f"{what}: QueryOrders returned no vol_exec, so the fill is unknown")
    amount = fill_amount(value)
    if amount is None:
        raise RuntimeError(f"{what}: vol_exec is not a finite non-negative number: unknown")
    return amount


def _positive(value: Any) -> Decimal | None:  # noqa: ANN401
    number = None if value is None else decimals(value)
    return number if number is not None and number > 0 else None


def base_fee_of(info: Json) -> Decimal:
    """The fee taken from the base currency (oflags fcib), converted from the quote `fee`.

    Kraken reports `fee` in the QUOTE currency: base fee = fee / price, or when the average
    price is absent fee / (cost / vol_exec). With neither it cannot be converted: fatal.
    Entry and close (sell) fills are both debited this way (Q-KRK-ADD-OFLAGS-FCIB-001).
    """
    if "fcib" not in str(info.get("oflags", "")).split(","):
        return Decimal(0)
    if info.get("fee") is None:
        raise RuntimeError("an order pays its fee in base but QueryOrders returned no fee")
    price = _positive(info.get("price"))
    if price is None:
        cost, executed = _positive(info.get("cost")), _positive(info.get("vol_exec"))
        if cost is None or executed is None:
            raise RuntimeError("cannot convert the quote fee of a base-fee order: no price or cost")
        price = cost / executed
    return decimals(info["fee"]) / price


def is_dust(plan: Json, amount: Decimal) -> bool:
    """Below Kraken's minimum order volume or minimum order cost: it cannot be sold."""
    return bool(amount < plan["ordermin"] or amount * plan["last"] < plan["costmin"])


def dust_advice(run: Run, amount: Decimal, entry_exec: Decimal, sold: Decimal) -> str:
    """The leftover cannot be sold: name it, the minimums, and how it came about."""
    return (
        f"the leftover {fmt(amount)} {run.pair} is below Kraken's minimum order size "
        f"(ordermin {fmt(run.plan['ordermin'])}, costmin {fmt(run.plan['costmin'])}), so it "
        f"cannot be sold and nothing was sent (the entry filled {fmt(entry_exec)}, its closes "
        f"executed {fmt(sold)}): deal with it by hand, do not retry."
    )


def is_child(run: Run, cycle: Cycle, order: Json) -> bool:
    """THE ownership test of a child (released close) of a cycle, in OpenOrders and ClosedOrders.

    On the run's pair (any spelling), opened inside the run window, and carrying the cycle's
    identity on a sell. Its refid never disqualifies it; an order that echoes no identity at all
    is still linked to the cycle by the refid of one of its entries. The cycle's own flatten is
    never a child (its cl_ord_id; its txid is excluded where the txid is known), even when it
    echoes the run's userref.
    """
    if not in_scope(run, order):
        return False
    if cycle.flatten_id is not None and order.get("cl_ord_id") == cycle.flatten_id:
        return False
    side = order["descr"].get("type")
    return bool((cycle.matches(order) and side == "sell") or order.get("refid") in cycle.entries)


def wait_released_closes(
    run: Run,
    cycle: Cycle,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> list[str]:
    """Poll OpenOrders until a close released by the entry appears; every one listed is returned."""
    deadline = clock() + CLOSE_TIMEOUT_S
    while True:
        found = _poll_closes(run, cycle, "poll_open_orders")
        if found:
            return found
        if clock() > deadline:
            raise RuntimeError("timeout waiting for the released close order in OpenOrders")
        sleep(POLL_INTERVAL_S)


def open_map(reply: Any) -> Json:  # noqa: ANN401
    """The `open` dict of an OpenOrders reply; a reply without one is a failed read, not "none"."""
    open_orders = reply.get("open") if isinstance(reply, dict) else None
    if not isinstance(open_orders, dict):
        raise RuntimeError("OpenOrders answered without an `open` dict")
    return open_orders


def _poll_closes(run: Run, cycle: Cycle, base: str) -> list[str]:
    """One OpenOrders snapshot (its own recorded step): the unsettled closes of this cycle."""
    open_orders = open_map(run.call(run.name(f"{cycle.prefix}{base}"), "OpenOrders", {}))
    found = [
        str(txid)
        for txid, order in open_orders.items()
        if is_txid(txid)
        and txid not in run.settled
        and txid not in cycle.flatten_txids
        and is_child(run, cycle, order)
    ]
    for txid in found:
        run.track(txid, cycle)
        cycle.closes.add(txid)
    return found


def settle_closes(
    run: Run,
    cycle: Cycle,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Decimal:
    """Keep looking for further released closes for a settle window; cancel each, sum the fills.

    A close that shows up after the first snapshot must never stay live next to the flatten.
    Time is measured with the injected sleep/clock (whichever has advanced further).
    """
    start, slept, quiet, total = clock(), 0.0, 0, Decimal(0)
    for _ in range(MAX_SETTLE_POLLS):
        if quiet >= CLOSE_QUIET_POLLS and max(clock() - start, slept) >= CLOSE_SETTLE_S:
            break
        sleep(CLOSE_SETTLE_POLL_S)
        slept += CLOSE_SETTLE_POLL_S
        found = _poll_closes(run, cycle, "settle_open_orders")
        quiet = 0 if found else quiet + 1
        for close in found:
            total += cancel_released_close(run, cycle, close, sleep, clock)
    return total


def cancel_released_close(
    run: Run,
    cycle: Cycle,
    close: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Decimal:
    """Cancel one close, read it back until terminal (settled only then), return what it filled."""
    run.call(run.name(f"{cycle.prefix}cancel_released_close"), "CancelOrder", {"txid": close})
    info = wait_final(run, f"{cycle.prefix}close_query_orders", close, sleep, clock)
    run.settled.add(close)
    cycle.learn_close(close, info, "released close")
    return cycle.close_fills[close]


def cancel_open_children(
    run: Run,
    cycle: Cycle,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Read ClosedOrders and OpenOrders again and again until two consecutive passes agree.

    A pass reads the terminal children (fills refreshed), then OpenOrders; a child open now is
    cancelled and read back (so it is counted) and that pass never agrees. Two passes agree when
    they list the same children with the same fills. When that does not happen within
    MAX_FINAL_PASSES the flatten is not sent and the advice says not to sell.
    """
    previous: tuple[frozenset[str], frozenset[tuple[str, Decimal]]] | None = None
    for _ in range(MAX_FINAL_PASSES):
        _learn_closed_closes(run, cycle, strict=True, refresh=True)
        found = _poll_closes(run, cycle, "final_open_orders")
        for close in found:
            cancel_released_close(run, cycle, close, sleep, clock)
        current = (frozenset(cycle.closes), frozenset(cycle.close_fills.items()))
        if not found and current == previous:
            return
        previous = None if found else current
    cycle.children_unstable = True
    raise RuntimeError("the children of the cycle keep changing: the flatten is not sent")


def flatten_residual(
    run: Run,
    cycle: Cycle,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Sell exactly what is held: entry fill and every close's fill and base fee, never short."""
    held = (cycle.entry_exec or Decimal(0)) - cycle.base_fee - cycle.close_debit()
    quantum = Decimal(1).scaleb(-int(run.plan["lot_decimals"]))
    cycle.held = max(Decimal(0), held)
    cycle.residual = cycle.held.quantize(quantum, rounding=ROUND_DOWN)
    if cycle.held > 0:
        if is_dust(run.plan, cycle.residual):  # also a residual that rounds down to zero
            raise RuntimeError("the leftover is below the exchange minimum order size")
        cycle.flatten_id = str(uuid.uuid4())  # tracked BEFORE the order is sent
        params = flatten_params(run.pair, run.plan, cycle.residual, cycle.flatten_id)
        cycle.flatten_txids = run.add(f"{cycle.prefix}flatten_market_sell", params, cycle)
        verify_flatten(run, cycle, sleep, clock)
    cycle.flat = True


def flatten_filled(infos: list[Json], requested: Decimal) -> bool:
    """Every leg is terminal, closed and filled in full, and the legs add up to the request."""
    legs_filled = all(
        i.get("status") == "closed"
        and i.get("vol") is not None
        and i.get("vol_exec") is not None
        and decimals(i["vol_exec"]) == decimals(i["vol"])
        for i in infos
    )
    executed = sum((decimals(i["vol_exec"]) for i in infos if i.get("vol_exec") is not None), 0)
    return bool(infos) and legs_filled and executed == requested


def verify_flatten(
    run: Run,
    cycle: Cycle,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Every txid of the flatten must be terminal; together they must fill the request exactly."""
    infos: list[Json] = []
    for txid in cycle.flatten_txids:
        infos.append(wait_final(run, f"{cycle.prefix}flatten_query_orders", txid, sleep, clock))
        run.settled.add(txid)  # terminal
    cycle.flatten_exec = sum((required_vol_exec(i, "flatten order") for i in infos), Decimal(0))
    if not flatten_filled(infos, cycle.residual or Decimal(0)):
        raise RuntimeError("flatten order ended without filling the requested volume")


def run_cycle(
    run: Run,
    prefix: str,
    entry_request: Params,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
    tolerate_entry: Callable[[list[str]], bool] = _never,
) -> None:
    """Entry (with close) -> fill -> released close -> cancel it -> flatten the residual.

    The cycle is tracked before the entry is sent. A rejection of the entry accepted by
    `tolerate_entry` is recorded and ends the cycle (nothing was placed).
    """
    cycle = run.start_cycle(prefix, entry_request)
    cycle.sent = True  # from here on a lost reply may hide a placed order
    entries = run.add_tolerant(f"{prefix}entry_add_order", entry_request, tolerate_entry, cycle)
    if entries is None:
        cycle.flat = True
        return
    cycle.acked = True
    cycle.entries = list(entries)
    settle_entries(run, cycle, entries, sleep, clock)
    closes = wait_released_closes(run, cycle, sleep, clock)
    for close in closes:
        cancel_released_close(run, cycle, close, sleep, clock)
    settle_closes(run, cycle, sleep, clock)
    # A close can fill between two OpenOrders snapshots and then only be in ClosedOrders: read
    # both lists until two passes agree, and send no sell when that cannot be done.
    cancel_open_children(run, cycle, sleep, clock)  # the last look, right before the flatten
    cycle.close_fill = sum(cycle.close_fills.values(), Decimal(0))
    flatten_residual(run, cycle, sleep, clock)


def settle_entries(
    run: Run,
    cycle: Cycle,
    entries: list[str],
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Query EVERY entry txid to a final status and add up what they executed."""
    infos = []
    for txid in entries:
        info = wait_final(run, f"{cycle.prefix}entry_query_orders", txid, sleep, clock)
        run.settled.add(txid)
        infos.append(info)
    executed = sum((required_vol_exec(i, "entry order") for i in infos), Decimal(0))
    cycle.base_fee = sum((base_fee_of(i) for i in infos), Decimal(0))  # fatal when unconvertible
    cycle.entry_exec = executed
    for info in infos:
        if info.get("status") != "closed":
            raise RuntimeError(f"entry order ended as {info.get('status')!r} before filling")


def run_lock_path() -> Path:
    return PRIVATE_DIR / LOCK_NAME


def _state_home() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "")
    return Path(xdg) if xdg and Path(xdg).is_absolute() else Path.home() / ".local" / "state"


def state_dir() -> Path:
    """Per user, shared by every checkout: <XDG_STATE_HOME or ~/.local/state>/hb-oracle.

    Never inside a shared temp dir (an attacker could pre-create it there), and independent of
    TMPDIR.
    """
    return _state_home() / STATE_DIR_NAME


def _lock_named(digest: str) -> Path:
    return state_dir() / f"{ACCOUNT_LOCK_PREFIX}{digest}.lock"


def account_lock_path(account: str) -> Path:
    """The lock file of one account id (the GetApiKeyInfo iban; the API key for the key lock)."""
    return _lock_named(_account_digest(account))


def _euid() -> int | None:
    geteuid = getattr(os, "geteuid", None)
    return int(geteuid()) if geteuid is not None else None


def _owned_by_us(path: Path) -> bool:
    euid = _euid()
    return euid is None or path.stat().st_uid == euid


def _private_state_dir(directory: Path) -> None:
    """The state directory: a real directory of this user, mode 0700 (no symlink, no stranger).

    The state home above it must not be a symlink either (nothing is created through one), and
    a directory that is not exactly 0700 is made so, or refused when that fails.
    """
    if directory.parent.is_symlink():
        raise LockError(f"the state home {directory.parent} is a symlink; refusing")
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        # a new entry is only durable once its parent is synced. An earlier attempt may have
        # created any ancestor and failed to sync it, and nothing is persisted about that: so
        # every ancestor of this user is synced every time (the first one of another user, which
        # this tool cannot have created, ends the walk)
        for parent in directory.parents:
            if parent != directory.parent and not _owned_by_us(parent):
                break
            _fsync_dir(parent)
        info = directory.lstat()
    except OSError as exc:
        raise LockError(f"cannot prepare the lock directory: {exc.strerror}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise LockError(f"the lock directory {directory} is not a plain directory; refusing")
    if _euid() is not None and info.st_uid != _euid():
        raise LockError(f"the lock directory {directory} belongs to another user; refusing")
    if stat.S_IMODE(info.st_mode) != 0o700:
        try:
            directory.chmod(0o700)
        except OSError as exc:
            raise LockError(f"cannot make {directory} owner-only: {exc.strerror}") from None


def _open_account_lock(path: Path) -> int:
    """Open (create) the lock file without following a symlink; it must be ours and regular."""
    _private_state_dir(path.parent)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError as exc:
        raise LockError(f"cannot open the account lock {path.name}: {exc.strerror}") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or (_euid() is not None and info.st_uid != _euid()):
        os.close(fd)
        raise LockError(f"the account lock {path.name} is not a regular file of this user")
    return fd


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists. Windows cannot tell safely: always True there."""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists but belongs to someone else
    return True


def _lock_holder_gone(lock_path: Path) -> int | None:
    """The pid in a fallback lock file when that process is dead; None when held or unreadable."""
    try:
        pid = int(lock_path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and not _pid_alive(pid) else None


def acquire_lock_file(lock_path: Path, wait_s: float) -> None:
    """Take the fcntl-free lock: a file holding our pid, created whole (never empty) by a link.

    A lock whose holder died (SIGKILL leaves no finally) is detected by its pid and broken, so a
    crashed process never strands it. FileExistsError when it stays held for `wait_s`.
    """
    deadline = time.monotonic() + wait_s
    while True:
        fd, tmp = tempfile.mkstemp(
            dir=lock_path.parent, prefix=f".{lock_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(str(os.getpid()))
            os.link(tmp, lock_path)
            return
        except FileExistsError:
            dead = _lock_holder_gone(lock_path)
            if dead is not None and _lock_holder_gone(lock_path) == dead:
                with contextlib.suppress(FileNotFoundError):
                    lock_path.unlink()
                continue
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
        finally:
            os.unlink(tmp)


@contextlib.contextmanager
def _single_lock(path: Path, *, checkout: bool = False) -> Iterator[None]:
    """Hold one lock file (or, for the checkout, the fixture directory); LockError when held.

    A checkout lock is an fd on the fixture directory (`path.parent`) plus the fallback file
    `path`; an account lock is the file itself.
    """
    if fcntl is not None:
        fd = _open_checkout_lock(path.parent) if checkout else _open_account_lock(path)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise LockError(LOCK_BUSY) from None
            yield
        finally:
            os.close(fd)  # closing the descriptor releases the lock
        return
    if not checkout:
        _private_state_dir(path.parent)
    try:
        acquire_lock_file(path, 0.0)
    except FileExistsError:
        raise LockError(LOCK_BUSY) from None
    try:
        yield
    finally:
        os.unlink(path)


@contextlib.contextmanager
def run_lock(account: str | None = None) -> Iterator[None]:
    """Exclusive process lock for a live run; LockError when it cannot be taken.

    Without an id it guards this checkout's fixture directory; with one (the API key, or the
    account's iban from GetApiKeyInfo) it is a lock that every checkout of this user shares: the
    current-format name AND the legacy names of the same account, all held for the run.
    A symlinked lock file or one owned by another user is refused, never followed.
    """
    if account is None:
        PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
        with _single_lock(run_lock_path(), checkout=True):
            yield
        return
    paths = [account_lock_path(account), *(_lock_named(d) for d in _legacy_lock_digests(account))]
    with contextlib.ExitStack() as stack:
        for path in paths:
            stack.enter_context(_single_lock(path))
        yield


def _open_checkout_lock(directory: Path) -> int:
    try:
        return os.open(directory, os.O_RDONLY)
    except OSError as exc:
        raise LockError(f"cannot open the checkout lock: {exc.strerror}") from None


def virtual_time() -> tuple[Callable[[float], None], Callable[[], float]]:
    """A (sleep, clock) pair where only sleep advances time: windows pass without waiting."""
    state = {"now": 0.0}

    def sleep(seconds: float) -> None:
        state["now"] += seconds

    return sleep, lambda: state["now"]


def run_live(
    transport: Any,  # noqa: ANN401
    pair: str,
    plan: Json,
    red: Redactor,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Run:
    """Execute the live sequence; SIGTERM ends it like Ctrl-C (the finally-cleanup runs).

    A `plan["journal"]` (an UnresolvedJournal, set by main) is made durable before every live
    AddOrder.
    """
    with sigterm_raises():
        return _run_live(transport, pair, plan, red, sleep, clock)


def exchange_now(transport: Any) -> float:  # noqa: ANN401
    """Kraken's clock in epoch seconds (public Time, `unixtime`; Q-KRK-TIME-001).

    Order times (`opentm`) and AddOrder deadlines are exchange time. A failed call or a reply
    without a usable integer `unixtime` raises RefusedError: a live run has no local-clock
    fallback.
    """
    try:
        reply = transport.public("Time", {})
    except Exception as exc:  # noqa: BLE001
        raise RefusedError(f"the Time call failed ({type(exc).__name__})") from None
    unixtime = reply.get("unixtime") if isinstance(reply, dict) else None
    if isinstance(unixtime, int) and not isinstance(unixtime, bool) and unixtime > 0:
        return float(unixtime)
    raise RefusedError("the Time reply has no usable integer unixtime")


def recheck_price(run: Run) -> None:
    """Repeat the notional cap with a freshly fetched ask before cycle B (never skipped)."""
    _, ask = fetch_prices(run.t, run.pair)
    if ask is None:
        raise RuntimeError("the Ticker has no usable ask: cycle B's market buy is not sent")
    notional = run.plan["volume"] * ask
    if notional > MAX_NOTIONAL_USD:
        raise RuntimeError(f"refreshed notional {fmt(notional)} USD exceeds {MAX_NOTIONAL_USD}")


def late_close_cycles(run: Run) -> list[Cycle]:
    """Cycles with a released close that executed AFTER the flatten was sized (maybe short)."""
    return [
        c
        for c in run.cycles.values()
        if c.flat and sum(c.close_fills.values(), Decimal(0)) != (c.close_fill or Decimal(0))
    ]


def _run_live(
    transport: Any,  # noqa: ANN401
    pair: str,
    plan: Json,
    red: Redactor,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Run:
    """Execute the live sequence; ALWAYS clean up in finally. The Run carries the evidence."""
    run = Run(transport, pair, plan, red)
    run.journal = plan.get("journal")
    ok = False
    try:
        run.started = exchange_now(transport)  # before the first order, in the clock of its opentm
        run.clock_offset = run.started - time.time()
        probe = entry_params(pair, plan, userref=True, cl_ord_id=True)
        probe["validate"] = "true"
        reply = run.call("probe_add_order", "AddOrder", probe, tolerate=exclusive_rejected)
        if reply.get("txid"):  # a validate-only request must never create an order
            ids = reply["txid"] if isinstance(reply["txid"], list) else []
            for txid in ids:
                if is_txid(txid):  # CancelOrder also takes a userref: only real order ids go on
                    run.track(txid)
            raise RuntimeError("the validate probe returned an order id; stopping")
        run_cycle(run, "a_", entry_params(pair, plan, userref=True), sleep, clock)
        recheck_price(run)  # the market buy of cycle B fills at the CURRENT ask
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
    except BaseException as exc:
        exc.run = run  # type: ignore[attr-defined]  # evidence of a partial run is still stored
        raise
    finally:
        interrupt = cleanup(run, True, sleep, clock)  # the scan also runs after a success
        late = late_close_cycles(run)  # also after a failure: leg B must not hide leg A's fill
        unconfirmed = ok and not run.cleaned
        if late:
            run.sell_done = False
            for cycle in late:
                cycle.flat = False
        if unconfirmed:
            run.sell_done = False  # success needs an affirmative cleanup
        if not ok or late or unconfirmed:
            print_manual_instructions(run)
        if interrupt is not None:
            interrupt.run = run  # type: ignore[attr-defined]
            raise interrupt  # noqa: B012
    if late or unconfirmed:
        failure = RuntimeError(
            "a released close filled after the flatten was sized"
            if late
            else "the cleanup could not confirm that no order of this run is left open"
        )
        failure.run = run  # type: ignore[attr-defined]
        raise failure
    return run


def _poll_terminal(
    t: Any,  # noqa: ANN401
    txid: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Json | None:
    """Read QueryOrders until `txid` is terminal; None when the deadline passes first."""
    deadline = clock() + CLEANUP_POLL_TIMEOUT_S
    while True:
        info = t.private("QueryOrders", {"txid": txid}).get(txid)
        if isinstance(info, dict) and info.get("status") in FINAL_STATUSES:
            return info
        if clock() > deadline:
            return None
        sleep(POLL_INTERVAL_S)


def _cancel(
    run: Run,
    txid: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> BaseException | None:
    """Cancel one order. It is settled only once cancelled for sure or seen terminal.

    A KeyboardInterrupt does not stop the cleanup: it is returned and re-raised at the end.
    """
    label = run.red.txid(txid)
    try:
        result = run.t.private("CancelOrder", {"txid": txid})
        clean = int(result.get("count") or 0) >= 1 and not result.get("pending")
        confirmed = clean or _poll_terminal(run.t, txid, sleep, clock) is not None
    except Exception as exc:  # noqa: BLE001
        print(f"cleanup: FAILED to cancel {label} ({type(exc).__name__}); cancel it manually")
        return None
    except BaseException as exc:  # noqa: BLE001
        print(f"cleanup: interrupted while cancelling {label}; cancel it manually")
        return exc
    if confirmed:
        run.settled.add(txid)
        print(f"cleanup: cancelled {label}")
        return _read_close_fill(run, txid, sleep, clock)
    print(f"cleanup: cancel of {label} is not confirmed; verify it manually")
    return None


def _read_close_fill(
    run: Run,
    txid: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> BaseException | None:
    """After a cleanup cancel of a released close: learn what it executed (else unknown)."""
    cycle = next((c for c in run.cycles.values() if txid in c.closes), None)
    if cycle is None or txid in cycle.close_fills:
        return None
    try:
        info = _poll_terminal(run.t, txid, sleep, clock)
        if info is not None:
            cycle.learn_close(txid, info, "released close")
    except Exception:  # noqa: BLE001
        return None  # unreadable or malformed: the fill stays UNKNOWN, the cleanup goes on
    except BaseException as exc:  # noqa: BLE001
        return exc
    return None


def _owner_of(run: Run, order: Json) -> Cycle | None:
    """The cycle an open order belongs to: by identity, or by the refid of one of its entries."""
    cycles = list(run.cycles.values())
    by_identity = next((c for c in cycles if c.owns(order)), None)
    return by_identity or next((c for c in cycles if order.get("refid") in c.entries), None)


def _classify(owner: Cycle, txid: str, order: Json) -> None:
    """Remember what a found order is, so the advice can count what each one executed."""
    if owner.flatten_id is not None and order.get("cl_ord_id") == owner.flatten_id:
        if txid not in owner.flatten_txids:
            owner.flatten_txids.append(txid)
    elif txid not in owner.entries and (order.get("descr") or {}).get("type") == "sell":
        owner.closes.add(txid)


def _on_pair(order: Json, aliases: Collection[str]) -> bool:
    """The order's pair is one of the spellings (AssetPairs key, altname, wsname) of the pair."""
    descr = order.get("descr")
    pair = descr.get("pair") if isinstance(descr, dict) else None
    return isinstance(pair, str) and pair in aliases


def in_scope(run: Run, order: Json) -> bool:
    """An order of the run's own pair opened inside the run window (nothing older, no alien).

    Only these are ever cancelled or counted: an earlier recording or another pair can carry
    the same userref.
    """
    return (
        isinstance(order, dict)
        and _on_pair(order, run.aliases)
        and _opened_since(order, run.started)
    )


def _scan(run: Run) -> list[str]:
    """Open orders of THIS run not yet settled: known refid, a cycle identity or its flatten id."""
    found: list[str] = []
    for txid, order in open_map(run.t.private("OpenOrders", {})).items():
        if not is_txid(txid) or txid in run.settled or not in_scope(run, order):
            continue
        owner = _owner_of(run, order)
        if owner is not None or order.get("refid") in run.created:
            run.track(txid, owner)
            if owner is not None:
                _classify(owner, txid, order)
            found.append(txid)
    return found


def closed_search(t: Any, params: Params, wanted: Callable[[Json], bool]) -> Json:  # noqa: ANN401
    """Page through ClosedOrders by cursor and keep the orders `wanted` accepts.

    `count` is not the total (Q-KRK-CLOSED-CURSOR-001): `with_cursor` is sent, each `cursor.next`
    comes back as `cursor`, and the search ends when a reply has none. `ofs` is never sent. A
    key that is not a txid is never an order id. Too many pages is an error, not a short answer.
    """
    out: Json = {}
    cursor: str | None = None
    for _ in range(CLOSED_PAGE_LIMIT):
        page: Params = {**params, "with_cursor": "true"}
        if cursor is not None:
            page["cursor"] = cursor
        reply = t.private("ClosedOrders", page)
        closed = reply.get("closed", {})
        out.update(
            {k: o for k, o in closed.items() if is_txid(k) and isinstance(o, dict) and wanted(o)}
        )
        nxt = (reply.get("cursor") or {}).get("next")
        if not nxt:
            return out
        cursor = str(nxt)
    raise RuntimeError("ClosedOrders has more pages than the search limit")


def _closed_search(run: Run, params: Params, wanted: Callable[[Json], bool]) -> Json:
    return closed_search(run.t, params, wanted)


def _opened_since(order: Json, started: float) -> bool:
    """Opened inside the run window: at or after `started` (EXCHANGE time) less the clock skew
    tolerance. A missing, null or malformed opentm is rejected."""
    opened = order.get("opentm")
    if opened is None or isinstance(opened, bool):
        return False
    try:
        moment = float(opened)
    except (TypeError, ValueError):
        return False
    return math.isfinite(moment) and moment >= started - CLOCK_SKEW_TOLERANCE_S


def _lookup_entries(run: Run, cycle: Cycle) -> Json:
    """Buy orders of a cycle whose AddOrder reply was lost: found again by their identity.

    An earlier recording shares the userref, so an entry must also be on this pair and have been
    opened no earlier than the start of this run. The identity is sent as the server-side filter.
    """
    params: Params = {cycle.key: str(cycle.value)}

    def is_entry(order: Json) -> bool:
        descr = order.get("descr") or {}
        return (
            cycle.matches(order)
            and descr.get("type") == "buy"
            and _on_pair(order, run.aliases)
            and _opened_since(order, run.started)
        )

    return _closed_search(run, params, is_entry)


def _learn_closed_closes(
    run: Run, cycle: Cycle, strict: bool = False, refresh: bool = False
) -> None:
    """Closes released by an entry that are already terminal are only in ClosedOrders.

    Each child is counted once, by txid (a cancelled close is listed there too). When `strict`
    (before the flatten is sized) a child whose fill cannot be read raises, so nothing is sold
    on a guess; otherwise its fill stays unknown. A failed lookup always raises, and the cycle
    then has children nobody has seen (`children_unknown`: the advice must not name a sell).
    The children are those `is_child` accepts, the same test OpenOrders goes through.
    """
    try:
        children = _closed_search(run, {}, lambda order: is_child(run, cycle, order))
    except BaseException:
        cycle.children_unknown = True
        raise
    cycle.children_unknown = False
    for txid, info in children.items():
        if txid in cycle.flatten_txids:
            continue  # the run's own flatten, not a close
        run.track(txid, cycle)
        run.settled.add(txid)  # ClosedOrders lists terminal orders only
        cycle.closes.add(txid)
        if txid in cycle.close_fills and not refresh:
            continue
        try:
            cycle.learn_close(txid, info, "terminal close")
        except (RuntimeError, ArithmeticError):
            if strict:
                raise


def _learn_entries(run: Run, cycle: Cycle, found: Json) -> None:
    """Track the found entries; their fill is learned only when it is fully known."""
    for txid in found:
        cycle.entries.append(txid)
        run.track(txid, cycle)
        run.settled.add(txid)  # ClosedOrders lists terminal orders only
    try:
        executed = sum((required_vol_exec(i, "entry order") for i in found.values()), Decimal(0))
        fee = sum((base_fee_of(i) for i in found.values()), Decimal(0))
    except RuntimeError:
        return  # the fill is unknown: the advice says so
    cycle.entry_exec, cycle.base_fee = executed, fee


def _reconcile_entries(run: Run) -> BaseException | None:
    """Look again for the entry of every cycle whose reply was lost, until it is found.

    Once found, the closes it released that are already terminal are read from ClosedOrders too.
    """
    run.lookup_failed = False
    for cycle in run.cycles.values():
        if not cycle.sent or cycle.acked or cycle.flat:
            continue
        try:
            if not cycle.entries:
                found = _lookup_entries(run, cycle)
                if found:
                    _learn_entries(run, cycle, found)
            if cycle.entries:
                _learn_closed_closes(run, cycle)
        except Exception:  # noqa: BLE001
            run.lookup_failed = True  # this scan cannot count as a clean one
            continue
        except BaseException as exc:  # noqa: BLE001
            return exc
    return None


def _reconcile_children(run: Run) -> BaseException | None:
    """Terminal children of every acknowledged entry (a late sibling is only in ClosedOrders).

    A lookup that fails every time leaves the cleanup unconfirmed: nothing can then be said
    about a late fill.
    """
    for cycle in run.cycles.values():
        if not cycle.entries:
            continue
        for attempt in range(CHILD_LOOKUP_TRIES):
            try:
                _learn_closed_closes(run, cycle)
                break
            except Exception:  # noqa: BLE001
                if attempt == CHILD_LOOKUP_TRIES - 1:
                    run.cleaned = False
            except BaseException as exc:  # noqa: BLE001
                run.cleaned = False
                return exc
    return None


def _scan_until_clean(
    run: Run, sleep: Callable[[float], None], clock: Callable[[], float]
) -> BaseException | None:
    """Scan, cancel what is found; stop after a settle window AND two consecutive clean scans.

    A delayed AddOrder or a late released close can appear well after the failure, so the scan
    goes on for CLEANUP_SETTLE_S (measured with the injected sleep/clock). A failed scan (a
    transient API error) is not a clean one: it is retried, at most MAX_CLEANUP_SCANS times in
    all. An interrupt never ends it: it is kept and re-raised once the cleanup is done.
    """
    interrupt: BaseException | None = None
    clean, slept, start, failures = 0, 0.0, clock(), 0
    for _ in range(MAX_CLEANUP_SCANS):
        found: list[str] = []
        unclean = False
        try:
            interrupt = _reconcile_entries(run) or interrupt
            found = _scan(run)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            unclean = True
            if failures == 1:
                print(f"cleanup: cannot scan open orders ({type(exc).__name__}); retrying")
        except BaseException as exc:  # noqa: BLE001
            interrupt, unclean = exc, True  # not a clean scan: look again
        unclean = unclean or run.lookup_failed
        clean = 0 if found or unclean else clean + 1
        if clean >= CLEAN_SCANS_TO_STOP and max(clock() - start, slept) >= CLEANUP_SETTLE_S:
            run.cleaned = True  # the only affirmative end: consecutive clean scans past the window
            return interrupt
        for txid in found:
            interrupt = _cancel(run, txid, sleep, clock) or interrupt
        try:
            sleep(POLL_INTERVAL_S)
        except BaseException as exc:  # noqa: BLE001
            interrupt = exc
        slept += POLL_INTERVAL_S
    print("cleanup: orders of this run may still be open after cancelling; see below")
    return interrupt


def _closed_by_client_id(run: Run, ident: str) -> Json:
    """ClosedOrders filtered by `cl_ord_id` on the server and checked again here."""
    return _closed_search(run, {"cl_ord_id": ident}, lambda o: o.get("cl_ord_id") == ident)


def _lookup_flatten(run: Run, cycle: Cycle) -> Json:
    """The flatten orders by txid, or (reply lost) by their own cl_ord_id.

    QueryOrders is tried first; whatever it answers nothing for (every txid when the reply was
    lost, or just the missing ones) is looked up in ClosedOrders by the flatten's cl_ord_id. An
    API error on a known txid is not an answer: it propagates and what was executed stays unknown.
    """
    txids = cycle.flatten_txids
    found: Json = {}
    for txid in txids:
        found.update(run.t.private("QueryOrders", {"txid": txid}))
    if not txids:  # reply lost: the cl_ord_id is the only handle, and an unknown id is an error
        try:
            found = run.t.private("QueryOrders", {"txid": str(cycle.flatten_id)})
        except ApiError:
            found = {}
    if found and all(t in found for t in txids):
        return found
    return {**_closed_by_client_id(run, str(cycle.flatten_id)), **found}


def _reconcile_flattens(run: Run) -> BaseException | None:
    """Learn what each sent flatten executed (it may have been sent with a lost reply)."""
    for cycle in run.cycles.values():
        if cycle.flatten_id is None or cycle.flat or cycle.flatten_exec is not None:
            continue
        try:
            found = _lookup_flatten(run, cycle)
        except Exception:  # noqa: BLE001
            continue  # what it executed stays unknown and is reported as such
        except BaseException as exc:  # noqa: BLE001
            return exc
        for txid in found:
            run.track(txid, cycle)
            if txid not in cycle.flatten_txids:
                cycle.flatten_txids.append(txid)
        infos = list(found.values())
        known = all(t in found for t in cycle.flatten_txids)
        if known and infos and all(_is_final_with_fill(i) for i in infos):
            run.settled.update(found)
            cycle.flatten_exec = sum((decimals(i["vol_exec"]) for i in infos), Decimal(0))
            cycle.flat = flatten_filled(infos, cycle.residual or Decimal(0))
    return None


def _is_final_with_fill(info: Json) -> bool:
    return info.get("status") in FINAL_STATUSES and info.get("vol_exec") is not None


def cleanup(
    run: Run,
    scan: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> BaseException | None:
    """Best effort, never CancelAll. Returns a KeyboardInterrupt met on the way, to re-raise."""
    interrupt: BaseException | None = None
    for txid in [t for t in run.created if t not in run.settled]:
        interrupt = _cancel(run, txid, sleep, clock) or interrupt
    if scan and (run.cycles or run.created):
        interrupt = _scan_until_clean(run, sleep, clock) or interrupt
        interrupt = _reconcile_children(run) or interrupt
        interrupt = _reconcile_flattens(run) or interrupt
    elif scan:
        run.cleaned = True  # nothing was placed, so there is nothing to confirm
    return interrupt


def _sent_flatten_advice(run: Run, cycle: Cycle) -> str:
    """Advice for a cycle whose flatten was sent: built from what it is known to have executed."""
    if cycle.flatten_exec is None or cycle.residual is None:
        return (
            f"the flatten order (cl_ord_id {cycle.flatten_id}) was sent but what it executed "
            "is unknown: look it up and check the balance. Do not sell anything until what the "
            "flatten and the closes executed is known."
        )
    if any(t not in cycle.close_fills for t in cycle.closes):
        return (
            f"the flatten order (cl_ord_id {cycle.flatten_id}) executed {fmt(cycle.flatten_exec)} "
            "but what a released close executed is unknown: check it and the balance. Do not "
            "sell anything until the close is known."
        )
    entry_exec = cycle.entry_exec or Decimal(0)
    closes = cycle.close_debit()
    # entry fill - base fee - EVERY close fill and its base fee (a late sibling too) - the flatten
    raw = entry_exec - cycle.base_fee - closes - cycle.flatten_exec
    quantum = Decimal(1).scaleb(-int(run.plan["lot_decimals"]))
    if raw <= -quantum:
        return (
            f"the closes and the flatten sold {fmt(-raw)} {run.pair} more than the entry bought "
            "(a close filled after the flatten was sized): you may be SHORT, check the balance."
        )
    left = max(Decimal(0), raw).quantize(quantum, rounding=ROUND_DOWN)
    if left > 0 and is_dust(run.plan, left):
        return dust_advice(run, left, entry_exec, closes + cycle.flatten_exec)
    if left > 0:
        return (
            f"sell {fmt(left)} {run.pair} at market to flatten "
            f"(the flatten order cl_ord_id {cycle.flatten_id} executed {fmt(cycle.flatten_exec)})."
        )
    return f"nothing left to sell (the flatten order cl_ord_id {cycle.flatten_id} filled)."


def _held_advice(run: Run, cycle: Cycle, entry_exec: Decimal) -> str:
    """No flatten was sent: the entry fill minus base fees minus what its closes executed."""
    known = bool(cycle.closes) and all(t in cycle.close_fills for t in cycle.closes)
    if not known:
        return (
            f"the entry filled {fmt(entry_exec)} but what its released close executed is "
            "unknown: check the close order and the balance. Do not sell anything until the "
            "close is known."
        )
    sold = sum(cycle.close_fills.values(), Decimal(0))
    quantum = Decimal(1).scaleb(-int(run.plan["lot_decimals"]))
    raw = max(Decimal(0), entry_exec - cycle.base_fee - cycle.close_debit())
    left = raw.quantize(quantum, rounding=ROUND_DOWN)
    if raw <= 0:
        return f"nothing left to sell (entry filled {fmt(entry_exec)}, its close sold {fmt(sold)})."
    if is_dust(run.plan, left):  # also a leftover that rounds down to zero
        return dust_advice(run, left if left > 0 else raw, entry_exec, sold)
    return (
        f"sell {fmt(left)} {run.pair} at market to flatten "
        f"(the entry filled {fmt(entry_exec)}, its close executed {fmt(sold)})."
    )


def _unseen_orders_advice(cycle: Cycle, why: str) -> str:
    """Something unseen may have sold part of the position, so no amount is advised."""
    known = []
    if cycle.entry_exec is not None:
        known.append(f"the entry filled {fmt(cycle.entry_exec)}")
    if cycle.close_fills:
        executed = ", ".join(fmt(fill) for fill in cycle.close_fills.values())
        known.append(f"the closes read so far executed {executed}")
    if cycle.flatten_exec is not None:
        known.append(
            f"the flatten order (cl_ord_id {cycle.flatten_id}) executed {fmt(cycle.flatten_exec)}"
        )
    return (
        f"{why}, so a close or another child may already have sold part of the position or "
        f"still sell it. Known fills: {'; '.join(known) or 'none'}. Do not sell anything until "
        "the open and closed orders can be read and the fills are added up in your Kraken "
        "account."
    )


def _flatten_advice(run: Run, cycle: Cycle) -> str:
    if not run.cleaned:
        return _unseen_orders_advice(
            cycle, "the cleanup could not confirm from OpenOrders that nothing else is open"
        )
    if cycle.children_unstable:
        return _unseen_orders_advice(
            cycle, "the children of this cycle kept changing between two reads before the flatten"
        )
    if cycle.children_unknown:
        return _unseen_orders_advice(
            cycle, "the terminal orders of this cycle could not be read back from ClosedOrders"
        )
    if cycle.flatten_id is not None:
        return _sent_flatten_advice(run, cycle)
    if cycle.entry_exec is not None:
        # the leftover is recomputed from everything known NOW (a cleanup may have found more)
        return _held_advice(run, cycle, cycle.entry_exec)
    return (
        "what the entry executed is unknown (a lost reply or an unreadable order), so you may "
        "be LONG, and a released close may already have sold some of it: look up the entry "
        "and its closes in your Kraken account before you flatten. Do not sell anything "
        "until they are known."
    )


def print_manual_instructions(run: Run) -> None:
    """Built from this run's tracked state only: unresolved cycles, their orders, the residual."""
    print("RUN DID NOT COMPLETE. Check your Kraken account manually:", file=sys.stderr)
    open_cycles = [c for c in run.cycles.values() if not c.flat]
    if not run.cleaned:
        print(
            "  The cleanup could not confirm that no order of this run is still open: look at "
            "the open orders of this pair yourself.",
            file=sys.stderr,
        )
    elif not open_cycles:
        print("  No order of this run is outstanding.", file=sys.stderr)
    for c in open_cycles:
        known = ", ".join(c.txids) or "none acknowledged (a lost reply may still hide one)"
        print(f"  Cycle {c.label} ({c.describe()}): orders {known}.", file=sys.stderr)
        pending = [t for t in c.txids if t not in run.settled]
        if pending:
            print(f"    cancel if still open: {', '.join(pending)}.", file=sys.stderr)
        print(f"    {_flatten_advice(run, c)}", file=sys.stderr)
    if open_cycles:
        print("  Re-run the recorder only after the account is flat.", file=sys.stderr)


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
        else:  # CancelOrder (an echoed nonce could sit in either field)
            body = {"count": scrub_value(result.get("count"), red)}
            if "pending" in result:
                body["pending"] = scrub_value(result["pending"], red)
        steps.append(
            {
                "step": s["step"],
                "endpoint": s["endpoint"],
                "request": req,
                "response": {
                    "error": [scrub_text(e, red) for e in s.get("_error", [])],
                    "result": body,
                },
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
            "userref": run.plan["userref"],
            "complete": run.sell_done,
            "redaction": REDACTION_NOTE,
        },
        "findings": findings(steps),
        "steps": steps,
    }


def _same_identity(order: Json, entry_req: Json) -> bool:
    if "userref" in entry_req:
        return bool(order.get("userref") == int(entry_req["userref"]))
    return "cl_ord_id" in entry_req and order.get("cl_ord_id") == entry_req["cl_ord_id"]


def _cycle_facts(steps: list[Json], prefix: str) -> Json:
    """Entry request/info, released close order and flatten confirmation of one cycle."""
    entry_add = next((s for s in steps if s["step"] == f"{prefix}entry_add_order"), None)
    txids = entry_add["response"]["result"]["txid"] if entry_add else []
    facts: Json = {
        "started": entry_add is not None,
        "entry_id": txids[0] if txids else None,
        "entry_req": entry_add["request"] if entry_add else {},
        "entry_info": {},
        "close": None,
        "flatten": None,
    }
    legs: dict[str, Json] = {}  # the last read of every flatten txid (a leg is polled repeatedly)
    for s in steps:
        name, result = s["step"], s["response"]["result"]
        if name.startswith(f"{prefix}entry_query_orders") and facts["entry_id"]:
            facts["entry_info"] = result.get(facts["entry_id"], facts["entry_info"])
        elif name.startswith(f"{prefix}poll_open_orders"):
            for order in result["open"].values():
                sell = (order.get("descr") or {}).get("type") == "sell"
                if order.get("refid") == facts["entry_id"] or (
                    sell and _same_identity(order, facts["entry_req"])
                ):
                    facts["close"] = order
        elif name.startswith(f"{prefix}flatten_query_orders"):
            legs[str(s["request"].get("txid"))] = next(iter(result.values()), {})
    if legs:
        facts["flatten"] = _flatten_confirmed(steps, prefix, legs)
    return facts


def _flatten_confirmed(steps: list[Json], prefix: str, legs: dict[str, Json]) -> bool:
    """Every txid of the flatten reply is a closed, filled leg; together they equal the order."""
    sell = next((s for s in steps if s["step"] == f"{prefix}flatten_market_sell"), None)
    if sell is None or not sell["response"]["result"].get("txid"):
        return False
    try:
        requested = decimals(sell["request"]["volume"])
        # a txid listed twice is one order: its fill counts once
        infos = [legs[txid] for txid in dict.fromkeys(sell["response"]["result"]["txid"])]
    except (KeyError, TypeError, ArithmeticError):
        return False  # a leg was never read back, or the request is unreadable
    return flatten_filled(infos, requested)


def _userref_is(order: Json, expected: Any) -> bool | None:  # noqa: ANN401
    """None when the order carries no userref at all (unknown), else whether it equals."""
    return None if "userref" not in order else bool(order["userref"] == expected)


def _sent_userref(entry_req: Json) -> int | None:
    """The userref the entry AddOrder was sent with; None when it carried none (or junk)."""
    try:
        return int(entry_req["userref"])
    except (KeyError, TypeError, ValueError):
        return None


def findings(steps: list[Json]) -> Json:
    """Derived facts, computed from the redacted steps only. None means 'not observed'."""
    out: Json = {}
    probe = next((s for s in steps if s["step"] == "probe_add_order"), None)
    if probe is not None:
        out["userref_and_cl_ord_id_mutually_exclusive"] = exclusive_rejected(
            probe["response"]["error"]
        )
    a = _cycle_facts(steps, "a_")
    a_close, a_entry = a["close"], a["entry_info"]
    sent_userref = _sent_userref(a["entry_req"])  # the userref the entry really carried
    out["entry_userref_echoed_in_query_orders"] = (
        None if sent_userref is None else _userref_is(a_entry, sent_userref)
    )
    out["C-001_released_close_refid_equals_entry_txid"] = (
        a_close is not None and a_close.get("refid") == a["entry_id"]
    )
    entry_userref = a_entry.get("userref")
    out["C-001_released_close_inherits_userref"] = (
        None if a_close is None or entry_userref is None else _userref_is(a_close, entry_userref)
    )
    out["C-002_negative_userref_echoed_in_open_orders"] = (
        None if a_close is None or sent_userref is None else _userref_is(a_close, sent_userref)
    )
    out["a_flatten_confirmed"] = a["flatten"]
    b = _cycle_facts(steps, "b_")
    b_entry = next((s for s in steps if s["step"] == "b_entry_add_order"), None)
    rejected = b_entry is not None and cl_ord_id_close_rejected(b_entry["response"]["error"])
    out["cl_ord_id_rejected_on_conditional_close"] = rejected
    b_close, sent = b["close"], b["entry_req"].get("cl_ord_id")
    unobserved = rejected or not b["started"]
    refid_ok = b_close is not None and b_close.get("refid") == b["entry_id"]
    present = b_close is not None and "cl_ord_id" in b_close
    equal = b_close is not None and sent is not None and b_close.get("cl_ord_id") == sent
    out["C-001_cl_ord_id_cycle_released_close_refid_equals_entry_txid"] = (
        None if unobserved else refid_ok
    )
    out["C-001_released_close_cl_ord_id_present"] = None if unobserved else present
    out["C-001_released_close_cl_ord_id_equals_entry"] = None if unobserved else equal
    out["b_flatten_confirmed"] = None if unobserved else b["flatten"]
    return out


def write_fixture(fixture: Json, red: Redactor, key: str, secret: str, today: str) -> Path:
    """Write the fixture once. Never overwrite a different file; identical bytes are a no-op."""
    text = json.dumps(fixture, indent=2, sort_keys=True) + "\n"
    if red.leaks(text):
        raise RuntimeError("redaction leak: a real txid is still present; nothing stored")
    for secret_value in (key, secret):
        if secret_value and secret_value in text:
            raise RuntimeError("a credential is present in the fixture; nothing stored")
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    suffix = "" if fixture["provenance"]["complete"] else "_partial"
    path = PRIVATE_DIR / f"kraken_c001_c002_{today}{suffix}.json"
    data = text.encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=PRIVATE_DIR, prefix=".fixture.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())  # the contents are durable before the name exists
        try:
            os.link(tmp, path)  # atomic, and it never replaces an existing file
        except FileExistsError:
            if path.read_bytes() != data:
                raise FileExistsError(
                    f"refusing to overwrite a different fixture: {path.name}"
                ) from None
    finally:
        os.unlink(tmp)
    _fsync_dir(PRIVATE_DIR)  # then the directory entry
    return path


# --------------------------------------------------------------------------- index


def _toml_str(value: str) -> str:
    escapes = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r", "\b": "\\b"}
    escapes["\f"] = "\\f"
    out = []
    for ch in value:
        if ch in escapes:
            out.append(escapes[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_value(value: Any) -> str:  # noqa: ANN401
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise ValueError(f"cannot write {type(value).__name__} to INDEX.toml")


def _toml_key(key: str) -> str:
    return key if BARE_KEY_RE.fullmatch(key) else _toml_str(key)


def _index_block(entry: dict[str, Any]) -> str:
    """One INDEX.toml block: core keys first, then every other key of the entry."""
    keys = [*INDEX_CORE_KEYS, *(k for k in entry if k not in INDEX_CORE_KEYS)]
    return "\n[[fixture]]\n" + "".join(f"{_toml_key(k)} = {_toml_value(entry[k])}\n" for k in keys)


def _fsync_dir(directory: Path) -> None:
    """Make a rename durable. Windows cannot open a directory; everywhere else it is synced."""
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_atomically(path: Path, data: bytes) -> None:
    """Temp file next to `path`, fsync, os.replace, then fsync the directory."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


@contextlib.contextmanager
def index_lock(path: Path) -> Iterator[None]:
    """Exclusive lock for the directory of `path` (flock; a lock file where fcntl is absent)."""
    if fcntl is not None:
        lock_fd = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock_fd)  # closing the descriptor releases the lock
        return
    lock_path = path.parent / f".{path.name}.lock"
    try:
        acquire_lock_file(lock_path, LOCK_WAIT_S)  # a killed holder's lock is broken by its pid
    except FileExistsError:
        raise RuntimeError("the index is locked by another writer") from None
    try:
        yield
    finally:
        os.unlink(lock_path)


def _read_entries(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {e["name"]: e for e in data.get("fixture", [])}


def _write_entries(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    text = INDEX_HEADER + "".join(_index_block(entries[n]) for n in sorted(entries))
    _replace_atomically(path, text.encode("utf-8"))


def _sha_of(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def repair_journal(index_path: Path) -> None:
    """Finish or undo an interrupted record_public record(); the caller holds the lock.

    Same recovery as record_public.py: the journal names the entry being written and the one it
    replaces; the fixture file is the truth (new bytes there: the new entry, else the old one).
    """
    journal = index_path.parent / JOURNAL_NAME
    if not journal.is_file():
        return
    data = json.loads(journal.read_text(encoding="utf-8"))
    entry, old = data["entry"], data["old"]
    name = entry["name"]
    written = _sha_of(index_path.parent / f"{name}.json") == entry["sha256"]
    wanted = entry if written else old
    entries = _read_entries(index_path)
    if entries.get(name) != wanted:
        if wanted is None:
            del entries[name]
        else:
            entries[name] = wanted
        _write_entries(index_path, entries)
    journal.unlink()
    _fsync_dir(index_path.parent)


def update_index(entry: dict[str, Any], path: Path) -> None:
    """Merge `entry` into the index: exclusive lock, journal recovery, re-read, atomic replace.

    On a name collision the incoming fields win and the existing extra fields are kept.
    """
    with index_lock(path):
        repair_journal(path)
        entries = _read_entries(path)
        entries[entry["name"]] = {**entries.get(entry["name"], {}), **entry}
        _write_entries(path, entries)


def _fixture_txids(data: Json) -> list[str]:
    """Every txid-like value of a recorded fixture (requests, results, refids)."""
    ids: list[str] = []
    for s in data["steps"]:
        request, result = s["request"], s["response"]["result"]
        ids += [request["txid"]] if "txid" in request else []
        orders: list[Any] = []
        if s["endpoint"] == "AddOrder":
            ids += list(result["txid"])
        elif s["endpoint"] == "QueryOrders":
            ids += list(result)
            orders = list(result.values())
        elif s["endpoint"] == "OpenOrders":
            ids += list(result["open"])
            orders = list(result["open"].values())
        ids += [o["refid"] for o in orders if o.get("refid") is not None]
    return ids


def index_entry(path: Path, key: str, secret: str) -> dict[str, str]:
    """Validate a recorded fixture and build its INDEX entry. Raises ValueError on refusal."""
    resolved = path.resolve()
    if resolved.parent != PRIVATE_DIR.resolve():
        raise ValueError(f"refusing {path.name!r}: not directly inside {PRIVATE_DIR}")
    if not FILE_NAME_RE.fullmatch(resolved.name):
        raise ValueError("refusing a file name with unexpected characters")
    raw = resolved.read_bytes()
    text = raw.decode("utf-8")
    data = json.loads(text)
    provenance = data["provenance"]
    if provenance.get("complete") is not True:
        raise ValueError(f"refusing {path.name}: provenance.complete is not true")
    if not (isinstance(provenance.get("redaction"), str) and provenance["redaction"]):
        raise ValueError(f"refusing {path.name}: no redaction marker")
    if TXID_RE.search(text):
        raise ValueError(f"refusing {path.name}: a real-looking txid is present")
    if any(v and v in text for v in (key, secret)):
        raise ValueError(f"refusing {path.name}: a credential is present")
    if not all(PLACEHOLDER_RE.fullmatch(t) for t in _fixture_txids(data)):
        raise ValueError(f"refusing {path.name}: a txid is not a TXID-n placeholder")
    date, version, sha = (
        provenance["recorded_date"],
        provenance["tool_version"],
        provenance["tool_sha256"],
    )
    for value, pattern, what in (
        (date, DATE_RE, "recorded_date"),
        (version, VERSION_RE, "tool_version"),
        (sha, SHA256_RE, "tool_sha256"),
    ):
        if not (isinstance(value, str) and pattern.fullmatch(value)):
            raise ValueError(f"refusing {path.name}: bad {what}")
    return {
        "name": f"kraken-private-c001-c002-{date}",
        "url": f"private:kraken-rest-private-c001-c002-{date}",
        "recorded_utc": date,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file": resolved.relative_to(ORACLE_DIR.resolve()).as_posix(),
        "source": INDEX_SOURCE,
        "tool": "tools/record_private.py",
        "tool_version": version,
        "tool_sha256": sha,
    }


def index_existing(path: Path, key: str, secret: str) -> int:
    """Register one fixture in INDEX.toml; the index is untouched unless every check passes."""
    try:
        entry = index_entry(path, key, secret)
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        print(f"NOT INDEXED: {type(exc).__name__}: {exc}", file=sys.stderr)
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


def _usable_ask(ticker: Json) -> Decimal | None:
    """The ask a[0] as a positive finite number; None when absent or unusable (never guessed)."""
    ask = ticker.get("a")
    if not (isinstance(ask, list) and ask and isinstance(ask[0], str | int | float)):
        return None
    try:
        price = Decimal(str(ask[0]))
    except ArithmeticError:
        return None
    return price if price.is_finite() and price > 0 else None


def fetch_prices(transport: Any, pair: str) -> tuple[Decimal, Decimal | None]:  # noqa: ANN401
    """(last trade c[0], the price a market buy pays: the ask a[0], or None when unusable)."""
    ticker = next(iter(transport.public("Ticker", {"pair": pair}).values()))
    return Decimal(ticker["c"][0]), _usable_ask(ticker)


def fetch_last(transport: Any, pair: str) -> Decimal:  # noqa: ANN401
    return fetch_prices(transport, pair)[0]


def build_plan(transport: Any, pair: str) -> Json:  # noqa: ANN401
    pairs = transport.public("AssetPairs", {"pair": pair})
    key, info = next(iter(pairs.items()))
    plan = plan_order(info, fetch_last(transport, pair))
    spellings = {pair, key, info.get("altname"), info.get("wsname")}  # Q-KRK-PAIR-ALIAS-001
    plan["pair_aliases"] = sorted(s for s in spellings if isinstance(s, str))
    return plan


def _price_drift_pct(first: Decimal, second: Decimal) -> Decimal:
    return abs(second - first) / first * 100


class RefusedError(RuntimeError):
    """A precondition of the live run failed; nothing was sent that could place an order."""


def preflight_account(t: Any, credentials: list[str]) -> str:  # noqa: ANN401
    """GetApiKeyInfo before any AddOrder: the account id (iban) of a key that may record.

    The key needs query-open-trades, query-closed-trades and modify-trades (CancelOrder is
    covered by modify-trades, so close-trades is not required). An API error, a malformed reply
    or a missing permission refuses the run.
    """
    red = Redactor(secrets=credentials)
    try:
        info = t.private("GetApiKeyInfo", {})
    except ApiError as exc:
        detail = "; ".join(scrub_text(e, red) for e in exc.errors)
        raise RefusedError(f"GetApiKeyInfo failed: {detail}") from None
    except Exception as exc:  # noqa: BLE001
        raise RefusedError(f"GetApiKeyInfo failed ({type(exc).__name__})") from None
    permissions = info.get("permissions") if isinstance(info, dict) else None
    if not (isinstance(permissions, list) and all(isinstance(p, str) for p in permissions)):
        raise RefusedError("GetApiKeyInfo returned no usable permission list")
    missing = [p for p in REQUIRED_PERMISSIONS if p not in permissions]
    if missing:
        raise RefusedError(f"the API key lacks the permissions: {', '.join(missing)}")
    iban = info.get("iban")
    if not (isinstance(iban, str) and iban):
        raise RefusedError("GetApiKeyInfo returned no account id (iban)")
    return iban


def _account_digest(account: str) -> str:
    # An identifier for lock/record file names, not a secret store: the stretched hash only keeps
    # the raw account id (iban or API key) out of the path. Deliberately not cached: a process
    # lifetime cache would keep every raw account string in memory.
    stretched = hashlib.pbkdf2_hmac(
        "sha256", account.encode(), ACCOUNT_DIGEST_SALT, ACCOUNT_DIGEST_ITERATIONS
    )
    return f"{ACCOUNT_DIGEST_VERSION}-" + stretched.hex()[:24]


def _is_current_digest(value: object) -> bool:
    """True only for a whole string in the current digest format (no prefix-only match)."""
    return isinstance(value, str) and _ACCOUNT_DIGEST_RE.match(value) is not None


def _legacy_lock_digests(account: str) -> tuple[str, ...]:
    """The digests of the earlier formats (plain SHA-256; HMAC-SHA256 of v10.2), lock names only.

    Only for lock names during the transition: old checkouts still hold these names, so a new run
    takes them too. Nothing is read or written under a legacy record name.
    """
    plain = hashlib.sha256(account.encode()).hexdigest()[:24]
    keyed = hmac.new(b"hb-oracle-account-v1", account.encode(), hashlib.sha256).hexdigest()[:24]
    return (plain, keyed)


def unresolved_orders(run: Run) -> list[Json]:
    """Identities of orders whose fate this run could not settle (what the next run must check).

    A cycle whose entry reply was lost and never found; every cycle (and unsent-confirmation
    flatten) when the cleanup never confirmed; any tracked order not seen terminal.
    """
    items: list[Json] = []
    for c in run.cycles.values():
        if not c.sent:
            continue
        if (not c.acked and not c.entries and not c.flat) or not run.cleaned:
            items.append({c.key: c.value})
        if c.flatten_id is not None and not c.flat and (c.flatten_exec is None or not run.cleaned):
            items.append({"cl_ord_id": c.flatten_id})
    items += [{"txid": t} for t in run.created if t not in run.settled]
    return [dict(t) for t in {tuple(sorted(i.items())) for i in items}]


def needs_record(run: Run) -> bool:
    """The record stays when an order is unresolved or a sent cycle is not known to be flat."""
    return bool(unresolved_orders(run)) or any(c.sent and not c.flat for c in run.cycles.values())


def build_record(run: Run, digest: str) -> Json:
    """Everything the next live run needs to prove this run settled (no credentials).

    `orders` are the identities to look up (every cycle's userref or cl_ord_id, every flatten's
    own cl_ord_id, every unsettled txid); `cycles` say which flatten belongs to which entry.
    `started` is in exchange time (Run.started), like the opentm it is compared with.
    """
    cycles = [
        {
            "identity": {c.key: c.value},
            "flatten": [c.flatten_id] if c.flatten_id else [],
            "entries": list(c.entries),  # acknowledged entry txids: replay must locate each
        }
        for c in run.cycles.values()
        if c.sent
    ]
    items = [
        *(c["identity"] for c in cycles),
        *({"cl_ord_id": ident} for c in cycles for ident in c["flatten"]),
        *unresolved_orders(run),
    ]
    return {
        "version": RECORD_VERSION,
        "account": digest,
        "pair": run.pair,
        "aliases": sorted(run.aliases),
        "started": run.started,
        "safe_after": run.last_deadline + 2,  # no queued AddOrder of this run can run later
        "dust": {
            "ordermin": fmt(run.plan["ordermin"]),
            "costmin": fmt(run.plan["costmin"]),
            "last": fmt(run.plan["last"]),
            "lot_decimals": int(run.plan["lot_decimals"]),
        },
        "cycles": cycles,
        "orders": [dict(t) for t in dict.fromkeys(tuple(sorted(i.items())) for i in items)],
    }


class UnresolvedJournal:
    """The unresolved-order record of one live run: ONE file, rewritten atomically (0600).

    `save` makes the current record durable (the file fsynced, then its directory) and raises
    when it cannot. The run calls it BEFORE every live AddOrder, so no order is ever sent
    without a durable record that names it; `clear` removes it once the run proved clean.
    """

    def __init__(self, account: str) -> None:
        self.digest = _account_digest(account)  # computed once; the raw account id is not kept
        self.path = state_dir() / f"{UNRESOLVED_PREFIX}{uuid.uuid4().hex}.json"

    def save(self, run: Run) -> None:
        directory = self.path.parent
        _private_state_dir(directory)
        data = (json.dumps(build_record(run, self.digest), sort_keys=True) + "\n").encode()
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".record.", suffix=".tmp")  # mode 0600
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())  # the contents are durable before the name exists
            os.replace(tmp, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)
            raise
        _fsync_dir(directory)  # then the directory entry

    def clear(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return
        _fsync_dir(self.path.parent)


def _unresolved_files() -> list[Path]:
    directory = state_dir()
    return sorted(directory.glob("*unresolved*")) if directory.is_dir() else []


def _matches_identity(order: Json, identity: Json) -> bool:
    return all(order.get(k) == v for k, v in identity.items() if k in ("userref", "cl_ord_id"))


def _side(order: Json) -> Any:  # noqa: ANN401
    descr = order.get("descr")
    return descr.get("type") if isinstance(descr, dict) else None


def _fills(order: Json) -> tuple[Decimal, Decimal] | None:
    """(executed, base fee) of a TERMINAL order with a readable fill; None when unknown."""
    if order.get("status") not in FINAL_STATUSES:
        return None
    executed = fill_amount(order.get("vol_exec"))
    if executed is None:
        return None
    try:
        return executed, base_fee_of(order)
    except (RuntimeError, ArithmeticError, TypeError):
        return None


def _cycle_position(cycle: Json, orders: Json) -> Decimal | None:
    """Base still held after one cycle: what its entries bought less every owned sell and fee.

    Owned: the cycle's identity, its flatten's own cl_ord_id, or the refid of one of its entries.
    None when an owned order is unreadable (its side or fill is unknown).
    """
    identity, flattens = cycle["identity"], set(cycle["flatten"])
    entries = {t for t, o in orders.items() if _matches_identity(o, identity) and _side(o) == "buy"}
    entries |= {t for t in cycle.get("entries", ()) if t in orders}  # named by the record itself
    held = Decimal(0)
    for txid, order in orders.items():
        owned = (
            txid in entries
            or order.get("cl_ord_id") in flattens
            or _matches_identity(order, identity)
            or order.get("refid") in entries
        )
        if not owned:
            continue
        fills = _fills(order)
        if fills is None or _side(order) not in ("buy", "sell"):
            return None
        executed, fee = fills
        held += executed - fee if txid in entries else -(executed + fee)
    return held


def _record_settled(record: Json, orders: Json) -> bool:
    """Every order terminal with a known fill, and what each cycle still holds is dust or less."""
    if any(_fills(order) is None for order in orders.values()):
        return False
    dust = record["dust"]
    plan = {k: Decimal(dust[k]) for k in ("ordermin", "costmin", "last")}
    quantum = Decimal(1).scaleb(-int(dust["lot_decimals"]))
    for cycle in record["cycles"]:
        held = _cycle_position(cycle, orders)
        if held is None or held <= -quantum:  # unknown, or sold more than bought (maybe SHORT)
            return False
        left = max(held, Decimal(0)).quantize(quantum, rounding=ROUND_DOWN)
        if left > 0 and not is_dust(plan, left):
            return False
    return True


def _cancel_and_read(
    t: Any,  # noqa: ANN401
    txid: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Json:
    """Cancel an order of an earlier run and read it back terminal (so its fill is known)."""
    t.private("CancelOrder", {"txid": txid})
    info = _poll_terminal(t, txid, sleep, clock)
    if info is None:
        raise RefusedError("an order of an earlier run could not be confirmed cancelled")
    return info


def _earlier_orders(
    t: Any,  # noqa: ANN401
    record: Json,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Json:
    """Every order of the earlier run, terminal: ClosedOrders by identity, open ones cancelled.

    One ownership test for both lists: the record's identity, the pair (any spelling) and an
    opentm inside the window of its start (exchange time). A txid the record names that neither
    list shows is read with QueryOrders. Raises when anything cannot be established.
    """
    started = float(record["started"])
    aliases = {*(record.get("aliases") or ()), record["pair"]}
    identities: list[Json] = [i for i in record["orders"] if "txid" not in i]

    def mine(order: Json) -> bool:
        return (
            _on_pair(order, aliases)
            and _opened_since(order, started)
            and any(_matches_identity(order, i) for i in identities)
        )

    orders: Json = {}
    entries = {e for c in record["cycles"] for e in c.get("entries", ()) if is_txid(e)}
    known = {i["txid"] for i in record["orders"] if is_txid(i.get("txid"))} | entries
    for _ in range(REPLAY_PASSES):
        # What a cancel releases (a close) can only be seen by reading both lists again.
        for identity in identities:
            orders.update(closed_search(t, {k: str(v) for k, v in identity.items()}, mine))
        known |= set(orders)
        opened = open_map(t.private("OpenOrders", {}))
        known |= {x for x, o in opened.items() if is_txid(x) and isinstance(o, dict) and mine(o)}
        fresh = [
            txid
            for txid, order in opened.items()
            if is_txid(txid)
            and isinstance(order, dict)
            and txid not in orders
            and (txid in known or order.get("refid") in known)
        ]
        if not fresh:
            break
        for txid in fresh:
            orders[txid] = _cancel_and_read(t, txid, sleep, clock)
    else:
        raise RefusedError("orders of an earlier run keep turning up open after the cancels")
    for txid in sorted(known - set(orders)):
        info = t.private("QueryOrders", {"txid": txid}).get(txid)
        orders[txid] = info if isinstance(info, dict) else {}
    return orders


def _reconcile_record(
    t: Any,  # noqa: ANN401
    record: Json,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> None:
    """Settle one earlier run: wait out its queued orders, cancel what is open, prove it flat.

    Returns only when the entry and every owned child are terminal with known fills, the
    flatten is accounted for and the residual is dust (below ordermin or costmin). Raises
    otherwise, and the record is kept.
    """
    # safe_after is in EXCHANGE time (the deadline is compared with Kraken's clock): measure how
    # far Kraken is from it now, never by the host clock
    wait = float(record["safe_after"]) - exchange_now(t)
    if wait > 0:  # a queued AddOrder of that run may still land until its deadline
        sleep(wait)
    if not _record_settled(record, _earlier_orders(t, record, sleep, clock)):
        raise RefusedError("an earlier run is not proven settled (fills unknown or not flat)")


def reconcile_unresolved(
    t: Any,  # noqa: ANN401
    account: str,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> str | None:
    """Settle the unresolved orders of earlier runs of this account BEFORE any live AddOrder.

    Returns the reason to refuse, or None. A record is deleted only when its run is proven
    settled (see `_reconcile_record`); an unreadable record, a failing lookup or a run that is
    not proven flat keeps the record and refuses.
    """
    digest = _account_digest(account)
    # Phase 1: read and validate EVERY record before any private call, cancel or deletion.
    ours: list[tuple[Path, Json]] = []
    for path in _unresolved_files():
        try:
            if path.is_symlink() or not path.is_file():
                raise RefusedError("not a plain file")
            record = json.loads(path.read_text(encoding="utf-8"))
            owner = record.get("account")
            if not _is_current_digest(owner):
                raise RefusedError("a record has no current-format account digest; keeping it")
            if owner == digest:
                ours.append((path, record))  # another account's record: not ours to settle
        except Exception as exc:  # noqa: BLE001
            return _unreconciled(path, exc)
    # Phase 2: settle this account's records only.
    for path, record in ours:
        try:
            _reconcile_record(t, record, sleep, clock)
            path.unlink()
            _fsync_dir(path.parent)
        except Exception as exc:  # noqa: BLE001
            return _unreconciled(path, exc)
    return None


def _unreconciled(path: Path, exc: Exception) -> str:
    return (
        f"cannot reconcile the unresolved record {path.name} ({type(exc).__name__}); "
        "check the open orders of this account by hand, then remove the record"
    )


def _fixture_paths(today: str) -> list[Path]:
    return [PRIVATE_DIR / f"kraken_c001_c002_{today}{suffix}.json" for suffix in ("", "_partial")]


def _live_refusal(
    t: Any,  # noqa: ANN401
    pair: str,
    plan: Json,
    today: str,
    input_fn: Callable[[str], str],
) -> str | None:
    """Everything that must hold before the first private call; the reason, or None to go."""
    if plan["cost"] > MAX_NOTIONAL_USD:
        return (
            f"planned notional {fmt(plan['cost'])} USD exceeds MAX_NOTIONAL_USD {MAX_NOTIONAL_USD}"
        )
    if plan.get("quote") not in USD_QUOTES:
        return f"the pair's quote currency {plan.get('quote')!r} is not USD; nothing was sent"
    if any(p.exists() for p in _fixture_paths(today)):
        return f"a fixture for {today} already exists in {PRIVATE_DIR}; nothing was sent"
    if not live_confirmed(True, input_fn):
        return "Phrase not confirmed: aborting, nothing was sent."
    latest, ask = fetch_prices(t, pair)
    drift = _price_drift_pct(plan["last"], latest)
    if drift > MAX_PRICE_DRIFT_PCT:
        return (
            f"price moved {drift:.2f}% since the plan (limit {MAX_PRICE_DRIFT_PCT}%); nothing sent"
        )
    if ask is None:  # the market buy fills at the ask: without one the cost is unknown
        return "the Ticker has no usable ask price; nothing was sent"
    if plan["volume"] * ask > MAX_NOTIONAL_USD:  # a market buy fills at the ask
        return (
            f"refreshed notional {fmt(plan['volume'] * ask)} USD (ask) exceeds "
            f"MAX_NOTIONAL_USD {MAX_NOTIONAL_USD}; nothing sent"
        )
    return None


def _finish(run: Run, pair: str, today: str, key: str, secret: str, red: Redactor) -> int:
    """Write the fixture of a (possibly partial) run and index it when complete."""
    tool_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    fixture = build_fixture(run, pair, today, tool_sha)
    try:
        path = write_fixture(fixture, red, key, secret, today)
    except (RuntimeError, OSError) as exc:
        print(f"FIXTURE NOT WRITTEN: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"recorded {path.relative_to(ORACLE_DIR.parent.parent.parent)}")
    if run.sell_done:  # only a COMPLETE fixture is ever indexed
        code = index_existing(path, key, secret)
        if code:
            return code
    print("now run: pixi run oracle-manifest, then commit the fixture and manifest.")
    return 0


def main(
    argv: list[str] | None = None,
    transport: Any = None,  # noqa: ANN401
    input_fn: Callable[[str], str] = input,
    env: dict[str, str] | None = None,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """Run the CLI. Real time (time.sleep, time.monotonic) unless sleep/clock are given.

    Virtual time is an explicit opt-in (e.g. `virtual_time()`); it is never inferred from the
    transport, so no injected object, whatever its type, can shorten a live window.
    """
    sleep = time.sleep if sleep is None else sleep
    clock = time.monotonic if clock is None else clock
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

    t = transport if transport is not None else Transport(key or None, secret or None)
    plan = build_plan(t, args.pair)
    print_plan(args.pair, plan)

    if not args.live:
        print("DRY RUN: nothing was sent to any private endpoint. Add --live to record.")
        return 0
    if not (key and secret):
        print("KRAKEN_API_KEY and KRAKEN_API_SECRET must be set for --live.", file=sys.stderr)
        return 2
    try:
        exchange_now(t)  # no private call without a usable exchange clock
    except RefusedError as exc:
        print(f"REFUSED: {exc}; nothing was sent", file=sys.stderr)
        return 2
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    try:
        with run_lock(), run_lock(key):  # this checkout, then this key
            account = preflight_account(t, [key, secret])  # before any order, the probe included
            with run_lock(account):  # one lock per ACCOUNT: a second key shares it
                refusal = _live_refusal(t, args.pair, plan, today, input_fn)
                refusal = refusal or reconcile_unresolved(t, account, sleep, clock)
                if refusal:
                    print(f"REFUSED: {refusal}", file=sys.stderr)
                    return 2
                ident = (today, key, secret, account)
                return _record_session(t, args.pair, plan, ident, (sleep, clock))
    except (LockError, RefusedError) as exc:
        print(f"REFUSED: {exc}; nothing was sent", file=sys.stderr)
        return 2


def _report_failure(exc: Exception, red: Redactor) -> None:
    detail = "; ".join(scrub_text(e, red) for e in exc.errors) if isinstance(exc, ApiError) else ""
    print(
        f"LIVE RUN FAILED: {type(exc).__name__}{': ' + detail if detail else ''}",
        file=sys.stderr,
    )


def _record_session(
    t: Any,  # noqa: ANN401
    pair: str,
    plan: Json,
    ident: tuple[str, str, str, str],
    timing: tuple[Callable[[float], None], Callable[[], float]],
) -> int:
    """Run live and store the (possibly partial) fixture, even when an interrupt propagates.

    The unresolved record is durable before every live order; at the end it is rewritten with
    the final state (the next live run reconciles it) or deleted when the run proved clean.
    """
    today, key, secret, account = ident
    red = Redactor(secrets=[key, secret])
    journal = UnresolvedJournal(account)
    try:
        run = run_live(t, pair, {**plan, "journal": journal}, red, *timing)
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, Exception):
            _report_failure(exc, red)
        run = getattr(exc, "run", None)
        if run is not None:
            _persist(run, journal)
        if run is not None and run.steps:
            _finish(run, pair, today, key, secret, red)
        if not isinstance(exc, Exception):
            raise
        return 1
    _persist(run, journal)
    return _finish(run, pair, today, key, secret, red) if run.steps else 0


def _persist(run: Run, journal: UnresolvedJournal) -> None:
    """Keep the record of a run that is not provably clean, delete it otherwise.

    Failing to is reported, never hidden: the record written before the last live order stays.
    """
    try:
        if needs_record(run):
            journal.save(run)
        else:
            journal.clear()
    except (LockError, OSError) as exc:
        print(
            f"UNRESOLVED ORDERS NOT SAVED ({type(exc).__name__}): check the open orders of this "
            "account by hand before the next run",
            file=sys.stderr,
        )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Terminated:
        sys.exit(143)  # SIGTERM: the cleanup has run
