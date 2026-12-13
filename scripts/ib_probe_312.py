"""Paper-account probe for IB issues #312, #319, #326. Uses ib_async only.

Default is --read-only (places nothing). --place sends ONE small marketable order.
--flatten (with --place) then offsets the net filled quantity of the orders placed in this run
with ONE DAY market order (skipped if nothing filled).
--no-tif (with --place) leaves order.tif unset and reports whether IB error 10349 arrives.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict

from market_connector.exchanges.interactive_brokers._exec_ids import (
    effective_fill_time,
    parse_exec_id,
)
from market_connector.exchanges.interactive_brokers._ib_numbers import (
    decimal_or_none,
    size_or_none,
)

if TYPE_CHECKING:
    # ib_async is imported lazily inside the functions that talk to IB, so the pure
    # helpers stay importable (and testable) where ib_async is not installed.
    from ib_async import IB, Execution, Fill, Forex, Trade

T0 = time.monotonic()

TradePred = Callable[["Trade"], bool]
FillPred = Callable[["Fill"], bool]

# Query labels. bounded() appends a label to TIMED_OUT when that query times out.
EXEC_SAME_CONN = "reqExecutions (same conn)"
COMPLETED_AFTER = "reqCompletedOrders (after reconnect)"
EXEC_AFTER = "reqExecutions (after reconnect)"
EXEC_RECONCILE = "reqExecutions (reconcile before flatten)"
TIMED_OUT: list[str] = []


def _dec(value: Any) -> Decimal | None:
    """Exact Decimal of an IB number (ib_async 3 Decimal or 2.x float); None when unset."""
    return decimal_or_none(value)


class LiveState(TypedDict, total=False):
    execs: list[Execution]
    statuses: list[tuple[str, Decimal | None, Decimal | None]]  # None = unset, never 0
    lag_seen: bool
    lag_unknown: bool  # orderStatus.filled was unset while a cumQty existed
    compared: bool  # filled and cumQty were both known at least once
    max_cum: Decimal | None
    last_filled: Decimal | None
    trade: Trade
    order_id: int
    perm_id: int


class Matchers(NamedTuple):
    """Independent predicates: permId and orderRef are matched separately."""

    trade_perm: TradePred
    fill_perm: FillPred
    trade_ref: TradePred
    fill_ref: FillPred


def ts() -> str:
    return f"{time.monotonic() - T0:7.3f}s"


def make_contract(symbol: str) -> Forex:
    base, _, quote = symbol.partition(".")
    if not quote:
        raise SystemExit(f"--symbol must look like EUR.USD, got {symbol!r}")
    from ib_async import Forex  # noqa: PLC0415 - lazy, ib_async is optional

    return Forex(base + quote)


async def connect(args: argparse.Namespace, readonly: bool) -> IB:
    from ib_async import IB  # noqa: PLC0415 - lazy, ib_async is optional

    ib = IB()
    await ib.connectAsync(
        args.host, args.port, clientId=args.client_id, readonly=readonly, timeout=15
    )
    return ib


def fmt_trade(t: Trade) -> str:
    o, s = t.order, t.orderStatus
    return (
        f"orderId={o.orderId} clientId={o.clientId} permId={o.permId} orderRef={o.orderRef!r} "
        f"sym={t.contract.symbol} status={s.status!r} filled={s.filled!r} "
        f"remaining={s.remaining!r} fills={len(t.fills)}"
    )


def fmt_fill(f: Fill) -> str:
    e = f.execution
    return (
        f"execId={e.execId} orderId={e.orderId} clientId={e.clientId} permId={e.permId} "
        f"orderRef={e.orderRef!r} cumQty={e.cumQty} shares={e.shares} price={e.price}"
    )


async def dump_existing(ib: IB, limit: int = 10) -> tuple[list[Trade], list[Fill]]:
    trades = await bounded(ib.reqCompletedOrdersAsync(apiOnly=True), "reqCompletedOrders")
    fills = await bounded(ib.reqExecutionsAsync(), "reqExecutions")
    print(f"-- reqCompletedOrders(apiOnly=True): {len(trades)} trades (last {limit})")
    for t in trades[-limit:]:
        print("  " + fmt_trade(t))
    print(f"-- reqExecutions: {len(fills)} fills (last {limit})")
    for f in fills[-limit:]:
        print("  " + fmt_fill(f))
    return trades, fills


async def cancel_and_wait(ib: IB, trade: Trade) -> None:
    ib.cancelOrder(trade.order)
    for _ in range(20):
        await asyncio.sleep(0.5)
        if trade.isDone():
            break
    print(f"[{ts()}] after cancel: status={trade.orderStatus.status}")
    if not trade.isDone():
        print(
            f"[{ts()}] WARNING: order {trade.order.orderId} still active after cancel; "
            "check and cancel it manually in the paper account"
        )


async def bounded(coro: Awaitable[list[Any]], what: str, timeout: float = 30) -> list[Any]:
    """Await an IB query with a timeout; report and return [] if it never completes."""
    try:
        return await asyncio.wait_for(coro, timeout)
    except TimeoutError:
        print(f"[{ts()}] WARNING: {what} timed out after {timeout:.0f}s")
        TIMED_OUT.append(what)
        return []


async def place_and_track(
    ib: IB,
    args: argparse.Namespace,
    account: str,
    observe_open: Callable[[Trade], Awaitable[None]] | None = None,
    action: str = "BUY",
    quantity: Decimal | float | None = None,
) -> LiveState:
    """Place one order and track it. `observe_open` runs while the order is still working."""
    from ib_async import MarketOrder  # noqa: PLC0415 - lazy, ib_async is optional

    contract = make_contract(args.symbol)
    # Bounded: a stalled Gateway must raise TimeoutError, not hang the script.
    await asyncio.wait_for(ib.qualifyContractsAsync(contract), 30)
    order = MarketOrder(action, args.qty if quantity is None else quantity)
    order.orderRef = args.order_ref
    order.account = account
    if not args.no_tif:
        order.tif = "DAY"

    error_codes: list[int] = []

    def on_error(req_id: int, error_code: int, error_string: str, contract: Any) -> None:
        if req_id == order.orderId:
            error_codes.append(error_code)

    live: LiveState = {
        "execs": [],
        "statuses": [],
        "lag_seen": False,
        "lag_unknown": False,
        "compared": False,
        "max_cum": None,
        "last_filled": None,
    }

    def on_exec(trade: Trade, fill: Fill) -> None:
        if trade.order is not order:  # ignore other orders' events
            return
        e = fill.execution
        live["execs"].append(e)
        cum_qty = _dec(e.cumQty)
        if cum_qty is None:
            live["lag_unknown"] = True  # an execution whose cumQty cannot be compared
        max_cum = live["max_cum"]
        if cum_qty is not None and (max_cum is None or cum_qty > max_cum):
            live["max_cum"] = cum_qty
        lag = _note_lag(live, _dec(trade.orderStatus.filled), cum_qty)
        print(
            f"[{ts()}] execDetails execId={e.execId} orderId={e.orderId} permId={e.permId} "
            f"orderRef={e.orderRef!r} cumQty={e.cumQty} shares={e.shares} price={e.price} "
            f"| orderStatus.filled_now={trade.orderStatus.filled} lag={_lag_text(lag)}"
        )

    def on_status(trade: Trade) -> None:
        if trade.order is not order:  # ignore other orders' events
            return
        s = trade.orderStatus
        filled, remaining = _dec(s.filled), _dec(s.remaining)  # ib_async 3: unset is None
        live["statuses"].append((s.status, filled, remaining))
        live["last_filled"] = filled
        lag = _note_lag(live, filled, live["max_cum"])
        print(
            f"[{ts()}] orderStatus status={s.status} filled={s.filled} "
            f"remaining={s.remaining} lag_vs_cumQty={_lag_text(lag)}"
        )

    ib.execDetailsEvent += on_exec
    ib.orderStatusEvent += on_status
    if args.no_tif:
        ib.errorEvent += on_error

    trade = ib.placeOrder(contract, order)
    print(f"[{ts()}] placed orderId={trade.order.orderId} orderRef={args.order_ref!r}")
    try:
        if observe_open is not None:
            # Let the order get acknowledged, then observe it while it may still be open.
            ack_deadline = time.monotonic() + 5
            while (
                not trade.isDone()
                and trade.orderStatus.status in ("", "PendingSubmit", "ApiPending")
                and time.monotonic() < ack_deadline
            ):
                await asyncio.sleep(0.1)
            await observe_open(trade)
        deadline = time.monotonic() + 60
        while not trade.isDone() and time.monotonic() < deadline:
            await asyncio.sleep(0.25)
        await asyncio.sleep(1.0)  # let trailing events arrive
        if not trade.isDone():
            print(f"[{ts()}] TIMEOUT: cancelling order")
            await cancel_and_wait(ib, trade)
    except asyncio.CancelledError:
        # Interrupted while waiting: do not leave the DAY order working.
        if not trade.isDone():
            print(f"[{ts()}] INTERRUPTED: cancelling order")
            ib.cancelOrder(trade.order)
            # Give the cancel request time to reach the gateway before disconnecting.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.shield(asyncio.sleep(1))
        ib.disconnect()
        raise
    except Exception:
        # Any other failure while waiting: never leave the order working.
        if not trade.isDone():
            print(f"[{ts()}] ERROR: cancelling order")
            with contextlib.suppress(Exception):
                await cancel_and_wait(ib, trade)
        raise
    finally:
        ib.execDetailsEvent -= on_exec
        ib.orderStatusEvent -= on_status
        if args.no_tif:
            ib.errorEvent -= on_error
    if args.no_tif:
        print(f"[{ts()}] {summarize_tif_probe(error_codes, trade.orderStatus.status)}")
    live["trade"] = trade
    live["order_id"] = trade.order.orderId
    live["perm_id"] = trade.order.permId or (live["execs"][0].permId if live["execs"] else 0)
    return live


def _note_lag(live: LiveState, filled: Decimal | None, cum: Decimal | None) -> bool | None:
    """Compare orderStatus.filled with Execution.cumQty; None when filled is unset but cumQty known.

    With no known cumQty there is nothing to compare, so no lag (and not "compared").
    """
    if cum is None:
        return False
    if filled is None:
        live["lag_unknown"] = True
        return None
    live["compared"] = True
    lag = filled < cum
    if lag:
        live["lag_seen"] = True
    return lag


def _lag_text(lag: bool | None) -> str:
    return "unknown" if lag is None else str(lag)


def q3_verdict(live: LiveState) -> str:
    """YES if filled lagged cumQty; UNKNOWN/NOT COMPARABLE when unset values hide the answer."""
    if live["lag_seen"]:
        return "YES"
    if live["lag_unknown"]:
        return "UNKNOWN (orderStatus.filled or cumQty unset)"
    return "NO" if live["compared"] else "NOT COMPARABLE (no cumQty and filled to compare)"


def summarize_tif_probe(error_codes: Iterable[int], final_status: str) -> str:
    """One line: whether IB error 10349 (TIF reset to DAY) arrived, and the final order status."""
    got = "received" if 10349 in set(error_codes) else "not received"
    return f"no-TIF probe: error 10349 {got}; final status={final_status}"


def match(order_ref: str, perm_id: int) -> Matchers:
    def trade_perm(t: Trade) -> bool:
        return perm_id != 0 and t.order.permId == perm_id

    def fill_perm(f: Fill) -> bool:
        return perm_id != 0 and f.execution.permId == perm_id

    def trade_ref(t: Trade) -> bool:
        return t.order.orderRef == order_ref

    def fill_ref(f: Fill) -> bool:
        return f.execution.orderRef == order_ref

    return Matchers(trade_perm, fill_perm, trade_ref, fill_ref)


def how(by_perm: bool, by_ref: bool) -> str:
    if by_perm and by_ref:
        return "both"
    return "permId" if by_perm else "orderRef"


def tagged[T](
    items: Sequence[T], by_perm: Callable[[T], bool], by_ref: Callable[[T], bool]
) -> list[tuple[T, str]]:
    """Return every item matched by either predicate, tagged with how it matched."""
    out: list[tuple[T, str]] = []
    for item in items:
        p, r = by_perm(item), by_ref(item)
        if p or r:
            out.append((item, how(p, r)))
    return out


def tally[T](
    label: str, items: Sequence[T], by_perm: Callable[[T], bool], by_ref: Callable[[T], bool]
) -> str:
    perm = [by_perm(x) for x in items]
    ref = [by_ref(x) for x in items]
    n_both = sum(p and r for p, r in zip(perm, ref, strict=True))
    return f"{label}: matched by permId: {sum(perm)}, by orderRef: {sum(ref)}, by both: {n_both}"


def verdict(found: bool, *deps: str) -> str:
    """YES if found; INCONCLUSIVE if not found and a dependent query timed out; else NO."""
    if found:
        return "YES"
    if any(d in TIMED_OUT for d in deps):
        return "INCONCLUSIVE"
    return "NO"


def print_summary(
    ref: str,
    live: LiveState,
    m: Matchers,
    same_fills: list[Fill],
    trades: list[Trade],
    fills: list[Fill],
) -> None:
    perm_id = live["perm_id"]
    execs = live["execs"]
    t_ref = [t for t in trades if m.trade_ref(t)]
    f_ref = [f for f in fills if m.fill_ref(f)]
    t_targets = tagged(trades, m.trade_perm, m.trade_ref)
    f_targets = tagged(fills, m.fill_perm, m.fill_ref)
    q1_live = bool(execs) and all(e.orderRef == ref for e in execs)
    q1_req = any(m.fill_ref(f) for f in same_fills)
    # Unset sentinels and NaN are not quantities: _dec maps them to None, so max() never sees them.
    max_cum = max(
        (c for f, _ in f_targets if (c := _dec(f.execution.cumQty)) is not None),
        default=None,
    )

    print("\n=== SUMMARY ===")
    if TIMED_OUT:
        print(f"TIMED OUT (results below INCONCLUSIVE): {', '.join(TIMED_OUT)}")
    print(f"Q1 execDetails live carries orderRef: {verdict(q1_live)}")
    print(f"Q1 reqExecutions (same conn) carries orderRef: {verdict(q1_req, EXEC_SAME_CONN)}")
    print(
        f"Q1 reqExecutions (after reconnect) carries orderRef: {verdict(bool(f_ref), EXEC_AFTER)}"
    )
    print(
        f"Q2 completed found by orderRef: {verdict(bool(t_ref), COMPLETED_AFTER)} "
        f"status={[t.orderStatus.status for t in t_ref]} "
        f"filled={[t.orderStatus.filled for t in t_ref]} "
        f"orderRef={[t.order.orderRef for t in t_ref]}"
    )
    if perm_id == 0:
        perm_verdict = "INCONCLUSIVE (permId unknown)"
    else:
        perm_found = any(m.trade_perm(t) for t in trades)
        perm_verdict = verdict(perm_found, COMPLETED_AFTER)
    print(f"Q2 completed found by permId: {perm_verdict}")
    print(tally("completed orders", trades, m.trade_perm, m.trade_ref))
    print(tally("executions", fills, m.fill_perm, m.fill_ref))
    print(f"Q3 open-order orderStatus.filled lagged Execution.cumQty: {q3_verdict(live)}")
    for t, tag in t_targets:
        o = t.order
        print(
            f"Q4 completed [{tag}]: orderId={o.orderId} clientId={o.clientId} "
            f"permId={o.permId} orderRef={o.orderRef!r} "
            f"filled={t.orderStatus.filled} status={t.orderStatus.status}"
        )
    for f, tag in f_targets:
        e = f.execution
        print(
            f"Q4 execution [{tag}]: orderId={e.orderId} clientId={e.clientId} "
            f"permId={e.permId} orderRef={e.orderRef!r} cumQty={e.cumQty}"
        )
    if not t_targets and not f_targets:
        found = verdict(False, COMPLETED_AFTER, EXEC_AFTER)
        print(f"Q4 target found after reconnect: {found}")
    print(
        f"(max cumQty after reconnect={max_cum}, live orderId={live['order_id']}, permId={perm_id})"
    )


@dataclass(frozen=True)
class AgeSummary:
    count: int
    oldest_s: float | None
    newest_s: float | None


class TagCheck(NamedTuple):
    sent: str
    observed: str | None
    status: str  # ok | truncated | mangled | missing


CANONICAL_TAG_LEN = 18
_TAG_FILL = "0123456789abcdefghijklmnopqrstuvwxyz"
_TIME_FMT = "%Y%m%d %H:%M:%S"
_TIME_FMT_HYPHEN = "%Y%m%d-%H:%M:%S"
_EXEC_LOOKBACKS = (
    ("-1h", timedelta(hours=1)),
    ("-1d", timedelta(days=1)),
    ("-7d", timedelta(days=7)),
)


def parse_tag_lengths(text: str) -> list[int]:
    try:
        return [int(x) for x in text.split(",") if x.strip()]
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--tag-lengths must be comma-separated ints: {text!r}"
        ) from exc


def build_probe_tags(lengths: Sequence[int], gid: int = 1) -> list[str]:
    """Tags of exact lengths: 18 is canonical decimal `mcl-{gid:011d}-00`; longer extend it."""
    base = f"mcl-{gid:011d}-00"
    tags: list[str] = []
    for n in lengths:
        if n < CANONICAL_TAG_LEN:
            raise ValueError(f"tag length must be >= {CANONICAL_TAG_LEN}, got {n}")
        fill = (_TAG_FILL * (n // len(_TAG_FILL) + 1))[: n - CANONICAL_TAG_LEN - 1]
        tags.append(f"{base}-{fill}" if n > CANONICAL_TAG_LEN else base)
    return tags


def build_exec_time_variants(now: datetime) -> list[tuple[str, str]]:
    """ExecutionFilter.time variants: unfiltered plus, per look-back, space and hyphen forms."""
    variants = [("none", "")]
    for label, delta in _EXEC_LOOKBACKS:
        at = now - delta
        variants.append((f"{label}-sp", at.strftime(_TIME_FMT)))
        variants.append((f"{label}-hy", at.strftime(_TIME_FMT_HYPHEN)))
    return variants


def select_exec_times(now: datetime, spec: str) -> list[tuple[str, str]]:
    if spec == "all":
        return build_exec_time_variants(now)
    return [("none", "")] if spec == "none" else [(spec, spec)]


def summarize_ages(timestamps: Sequence[datetime], now: datetime) -> AgeSummary:
    # IB may hand back naive datetimes; treat them as UTC so subtraction cannot raise.
    ages = [(now - (t if t.tzinfo else t.replace(tzinfo=UTC))).total_seconds() for t in timestamps]
    if not ages:
        return AgeSummary(0, None, None)
    return AgeSummary(len(ages), max(ages), min(ages))


def check_tag_roundtrip(sent: str, observed: str | None) -> TagCheck:
    if not observed:
        status = "missing"
    elif observed == sent:
        status = "ok"
    elif sent.startswith(observed):
        status = "truncated"
    else:
        status = "mangled"
    return TagCheck(sent, observed, status)


def check_tag_sources(sent: str, observed: Mapping[str, str | None]) -> dict[str, TagCheck]:
    return {source: check_tag_roundtrip(sent, obs) for source, obs in observed.items()}


def render_table(rows: Sequence[Mapping[str, object]]) -> str:
    if not rows:
        return "(no rows)"
    cols = list(rows[0])
    cells = [[str(r.get(c, "")) for c in cols] for r in rows]
    widths = [max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(cols)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(cols, widths, strict=True)).rstrip()]
    lines += [
        "  ".join(v.ljust(w) for v, w in zip(row, widths, strict=True)).rstrip() for row in cells
    ]
    return "\n".join(lines)


async def collect_completed(ib: Any, api_only: str) -> dict[str, list[Any]]:
    """reqCompletedOrders for apiOnly true/false/both, keyed 'true'/'false'."""
    keys = ["true", "false"] if api_only == "both" else [api_only]
    return {
        k: await bounded(ib.reqCompletedOrdersAsync(apiOnly=(k == "true")), _completed_label(k))
        for k in keys
    }


async def fetch_executions(ib: Any, time_str: str) -> list[Any]:
    from ib_async import ExecutionFilter  # noqa: PLC0415 - lazy, ib_async is optional

    return await bounded(
        ib.reqExecutionsAsync(ExecutionFilter(time=time_str)), _exec_label(time_str)
    )


def _exec_label(time_str: str) -> str:
    return f"reqExecutions(time={time_str!r})"


def _completed_label(key: str) -> str:
    return f"reqCompletedOrders(apiOnly={key})"


def _age_row(
    probe: str,
    stamps: list[datetime],
    now: datetime,
    total: int,
    timed_out: bool = False,
) -> dict[str, object]:
    if timed_out:  # bounded() returned its [] fallback: not a real empty response
        return {
            "probe": probe,
            "count": "INCONCLUSIVE (timed out)",
            "dated": "-",
            "oldest_s": "-",
            "newest_s": "-",
        }
    s = summarize_ages(stamps, now)
    return {
        "probe": probe,
        "count": total,
        "dated": s.count,
        "oldest_s": "-" if s.oldest_s is None else round(s.oldest_s),
        "newest_s": "-" if s.newest_s is None else round(s.newest_s),
    }


async def lookback_table(ib: Any, args: argparse.Namespace) -> list[dict[str, object]]:
    """Look-back depth: completed orders by apiOnly and executions by ExecutionFilter.time.

    Completed orders carry no broker timestamp in ib_async (Trade.log is local and empty for
    them), so only their count is reported; ages are reported for executions (Execution.time,
    else Fill.time).
    """
    now = datetime.now(UTC)
    rows: list[dict[str, object]] = []
    mark = len(TIMED_OUT)
    for key, trades in (await collect_completed(ib, args.api_only)).items():
        timed_out = _completed_label(key) in TIMED_OUT[mark:]
        rows.append(_age_row(f"completed apiOnly={key}", [], now, len(trades), timed_out))
    for label, time_str in select_exec_times(now, args.exec_time):
        mark = len(TIMED_OUT)
        fills = await fetch_executions(ib, time_str)
        timed_out = _exec_label(time_str) in TIMED_OUT[mark:]
        # Ages use the broker execution time (Execution.time), falling back to Fill.time (receipt
        # time); an unset or epoch time is not a dated execution.
        stamps = [
            s
            for f in fills
            if (
                s := effective_fill_time(
                    getattr(getattr(f, "execution", None), "time", None), f.time
                )
            )
            is not None
        ]
        rows.append(_age_row(f"exec time={label}", stamps, now, len(fills), timed_out))
    return rows


def _observed_ref(items: Sequence[Any], perm_id: int, order_of: Callable[[Any], Any]) -> str | None:
    """orderRef of the first item whose order/execution carries `perm_id`."""
    for item in items:
        if perm_id != 0 and order_of(item).permId == perm_id:
            return str(order_of(item).orderRef)
    return None


FLATTEN_REF = "mcl-probe-flatten"


def net_filled_qty(trades: Sequence[Trade]) -> Decimal:
    """Exact net filled quantity: BUY (BOT) positive, SELL (SLD) negative; unset shares skipped."""
    # IB execution corrections share the execId prefix (last dotted segment is the revision);
    # keep only the latest revision of each execution.
    net = Decimal(0)
    for e in _latest_executions(trades):
        shares = size_or_none(e.shares)
        if shares is not None:
            net += shares if e.side == "BOT" else -shares
    return net


def _exec_rank(e: Any) -> tuple[int, bool]:
    """Revision of an execution, then whether its share quantity is known (complete)."""
    return parse_exec_id(str(e.execId))[1], size_or_none(e.shares) is not None


def _latest_executions(trades: Sequence[Trade]) -> list[Any]:
    """One execution per execId base: the highest numeric revision wins.

    Only a numeric trailing revision groups executions; a non-numeric suffix is distinct.
    Within one revision a complete payload beats an incomplete one. A newer revision with unknown
    shares beats an older complete one, so a stale quantity is never netted; the unknown quantity
    is reported instead.
    """
    latest: dict[str, tuple[tuple[int, bool], Any]] = {}
    for trade in trades:
        for fill in trade.fills:
            e = fill.execution
            base = parse_exec_id(str(e.execId))[0]
            rank = _exec_rank(e)
            held = latest.get(base)
            if held is None or rank >= held[0]:
                latest[base] = (rank, e)
    return [e for _, e in latest.values()]


def has_unknown_shares(trades: Sequence[Trade]) -> bool:
    """True when any execution's share quantity is unset, so the net quantity is unreliable."""
    return any(size_or_none(e.shares) is None for e in _latest_executions(trades))


def _status_exceeds_executions(trade: Any) -> bool:
    """True when the order's fill is not covered by known executions.

    An unset orderStatus.filled is unknown, so it is not provably flat. The one exception is a
    Cancelled/Inactive order with no executions whose set remaining equals its set totalQuantity
    (zero-fill evidence). A Filled status with no known executions is unknown too.
    """
    status = getattr(trade, "orderStatus", None)
    if status is None:
        return False  # no order status at all: nothing claims a fill
    filled = decimal_or_none(getattr(status, "filled", None))
    known = [e for e in _latest_executions([trade]) if size_or_none(e.shares) is not None]
    if filled is None:
        if getattr(status, "status", "") not in ("Cancelled", "Inactive") or trade.fills:
            return True
        remaining = decimal_or_none(getattr(status, "remaining", None))
        total = decimal_or_none(getattr(getattr(trade, "order", None), "totalQuantity", None))
        return remaining is None or total is None or remaining != total
    if getattr(status, "status", "") == "Filled" and not known:
        return True
    covered = sum((size_or_none(e.shares) or Decimal(0) for e in known), Decimal(0))
    return filled > covered


async def reconcile_fills(ib: IB, trades: Sequence[Trade]) -> None:
    """Add late executions (not in trade.fills) via reqExecutions before netting.

    A complete execution replaces an incomplete one (unset shares) with the same execId.

    Known ib_async 3.1 limit (H1): a same-connection replay returns the first cached payload per
    execId, so a complete revision of an incomplete fill is only recoverable after reconnect.
    Flatten reports that case explicitly as an unknown quantity (FLATTEN INCOMPLETE).
    """
    fills = await bounded(ib.reqExecutionsAsync(), EXEC_RECONCILE)
    for trade in trades:
        index = {parse_exec_id(str(f.execution.execId))[0]: i for i, f in enumerate(trade.fills)}
        for f in fills:
            e = f.execution
            same_order = e.orderId == trade.order.orderId and e.clientId == trade.order.clientId
            if not same_order:
                continue
            base = parse_exec_id(str(e.execId))[0]
            pos = index.get(base)
            if pos is None:
                trade.fills.append(f)
                index[base] = len(trade.fills) - 1
            elif _exec_rank(e) > _exec_rank(trade.fills[pos].execution):
                trade.fills[pos] = f


async def flatten_net(
    ib: IB, args: argparse.Namespace, account: str, trades: Sequence[Trade]
) -> bool:
    """Offset the net filled quantity of `trades` with ONE DAY market order (none if net is 0).

    Returns True when nothing needed offsetting or the offset order filled completely, and
    every share quantity was known. Unknown quantities mean exposure may remain: False. A status
    fill not covered by reconciled executions (e.g. a reconcile timeout) is unknown too.
    """
    unknown = has_unknown_shares(trades)
    if unknown:
        print(f"[{ts()}] FLATTEN INCOMPLETE: an execution has unknown share quantity")
    if any(_status_exceeds_executions(t) for t in trades):
        unknown = True
        print(f"[{ts()}] FLATTEN INCOMPLETE: order status shows fills not reconciled to executions")
    net = net_filled_qty(trades)
    if net == 0:
        if not unknown:
            print(f"[{ts()}] flatten skipped: net filled quantity is 0")
        return not unknown
    action = "SELL" if net > 0 else "BUY"
    sub = argparse.Namespace(**{**vars(args), "order_ref": FLATTEN_REF, "no_tif": False})
    try:
        live = await place_and_track(ib, sub, account, action=action, quantity=abs(net))
    except TimeoutError:
        print(f"[{ts()}] FLATTEN FAILED: contract qualification timed out; exposure remains")
        return False
    t = live["trade"]
    print(
        f"[{ts()}] flatten result {action} {abs(net)} {args.symbol}: "
        f"status={t.orderStatus.status} filled={t.orderStatus.filled}"
    )
    filled = _dec(t.orderStatus.filled)
    complete = t.orderStatus.status == "Filled" and filled is not None and filled >= abs(net)
    complete = complete and not unknown
    if not complete:
        print(f"[{ts()}] FLATTEN INCOMPLETE: exposure may remain open; check the account")
    return complete


async def probe_tags(
    ib: IB, args: argparse.Namespace, account: str, placed: list[Trade] | None = None
) -> bool:
    """Place one tiny order per tag length, then check each tag across open/completed/executions.

    Returns False (and stops placing) if a probe order is still active after its cancel wait.
    Trades placed are appended to `placed` when given.
    """
    rows: list[dict[str, object]] = []
    ok = True
    open_label = "reqAllOpenOrders"
    for tag in build_probe_tags(args.tag_lengths):
        sub = argparse.Namespace(**{**vars(args), "order_ref": tag})
        open_seen: dict[str, str | None] = {}
        open_mark = len(TIMED_OUT)

        async def observe_open(trade: Trade, open_seen: dict[str, str | None] = open_seen) -> None:
            # Query open orders while the probe order is still working; match by orderId.
            for t in await bounded(ib.reqAllOpenOrdersAsync(), open_label):
                if t.order.orderId == trade.order.orderId and t.order.clientId == args.client_id:
                    open_seen["ref"] = str(t.order.orderRef)
                    return

        live = await place_and_track(ib, sub, account, observe_open)
        if placed is not None:
            placed.append(live["trade"])
        open_timed_out = open_label in TIMED_OUT[open_mark:]
        perm_id = live["perm_id"]
        mark = len(TIMED_OUT)
        completed = (await collect_completed(ib, "true"))["true"]
        fills = await fetch_executions(ib, "")
        new_timeouts = TIMED_OUT[mark:]
        observed = {
            "open": open_seen.get("ref"),
            "completed": _observed_ref(completed, perm_id, lambda t: t.order),
            "executions": _observed_ref(fills, perm_id, lambda f: f.execution),
        }
        checks = check_tag_sources(tag, observed)
        statuses = {k: v.status for k, v in checks.items()}
        if open_timed_out:
            statuses["open"] = "inconclusive"
        if _completed_label("true") in new_timeouts:
            statuses["completed"] = "inconclusive"
        if _exec_label("") in new_timeouts:
            statuses["executions"] = "inconclusive"
        rows.append({"len": len(tag), **statuses})
        if not live["trade"].isDone():
            print(
                f"[{ts()}] STOPPING: probe order {live['order_id']} is still active after cancel; "
                "not placing further probe orders"
            )
            ok = False
            break
    print("-- orderRef round-trip by length:")
    print(render_table(rows))
    return ok


async def main_async(args: argparse.Namespace) -> int:
    if not args.place:
        ib = await connect(args, readonly=True)
        print(f"accounts={ib.managedAccounts()} (read-only mode, nothing placed)")
        await dump_existing(ib, args.limit)
        print(render_table(await lookback_table(ib, args)))
        ib.disconnect()
        return 0

    ib = await connect(args, readonly=False)
    accounts = ib.managedAccounts()
    print(f"account(s)={accounts}")
    if not accounts or not all(a.startswith("D") for a in accounts):
        print("REFUSING: account id does not start with 'D' (not a paper account)")
        ib.disconnect()
        return 2
    if args.probe_tags:
        print(
            f"PLAN: {len(args.tag_lengths)} tag-probe BUY {args.qty} {args.symbol} MKT orders "
            f"(orderRef lengths {args.tag_lengths}) on {accounts[0]} @ {args.host}:{args.port} "
            f"clientId={args.client_id}; each waits<=60s (cancel on timeout); no other order"
        )
    else:
        print(
            f"PLAN: BUY {args.qty} {args.symbol} MKT orderRef={args.order_ref!r} on {accounts[0]} "
            f"@ {args.host}:{args.port} clientId={args.client_id}; wait<=60s (cancel on timeout); "
            f"then reconnect same clientId and query completed orders + executions"
        )
    if args.flatten:
        print(
            f"PLAN (--flatten): afterwards ONE extra DAY MKT order (SELL if net long, BUY if net "
            f"short) for the net FILLED quantity, orderRef={FLATTEN_REF!r}; none if net is 0"
        )
    if not args.yes and input("Type 'yes' to proceed: ").strip().lower() != "yes":
        print("aborted")
        ib.disconnect()
        return 1

    if args.probe_tags:
        # Tag probes place only their own orders (no extra ordinary order).
        placed: list[Trade] = []
        flat_ok = True
        try:
            ok = await probe_tags(ib, args, accounts[0], placed)
        finally:
            # Also runs when a later probe step raises, so filled probes are still offset.
            if args.flatten:
                await reconcile_fills(ib, placed)
                flat_ok = await flatten_net(ib, args, accounts[0], placed)
        print(render_table(await lookback_table(ib, args)))
        ib.disconnect()
        if not flat_ok:
            return 4
        return 0 if ok else 3

    live = await place_and_track(ib, args, accounts[0])
    trade = live["trade"]
    print(f"[{ts()}] live final: {fmt_trade(trade)}")
    flat_ok = True
    if args.flatten:
        await reconcile_fills(ib, [trade])
        flat_ok = await flatten_net(ib, args, accounts[0], [trade])
    perm_id = live["perm_id"]
    m = match(args.order_ref, perm_id)

    # Same-connection reqExecutions (Q1 second half) before disconnecting.
    same_fills: list[Fill] = await bounded(ib.reqExecutionsAsync(), EXEC_SAME_CONN)
    print("-- reqExecutions (same connection), target:")
    for f, tag in tagged(same_fills, m.fill_perm, m.fill_ref):
        print(f"  [{tag}] {fmt_fill(f)}")
    print(render_table(await lookback_table(ib, args)))

    ib.disconnect()
    await asyncio.sleep(2)
    print(f"[{ts()}] reconnecting as NEW IB() clientId={args.client_id}")
    ib2 = await connect(args, readonly=True)
    trades: list[Trade] = await bounded(ib2.reqCompletedOrdersAsync(apiOnly=True), COMPLETED_AFTER)
    fills: list[Fill] = await bounded(ib2.reqExecutionsAsync(), EXEC_AFTER)
    ib2.disconnect()
    print(f"-- after reconnect: completed={len(trades)} executions={len(fills)}")
    print("-- target completed order(s):")
    for t, tag in tagged(trades, m.trade_perm, m.trade_ref):
        print(f"  [{tag}] {fmt_trade(t)}")
    print("-- target execution(s):")
    for f, tag in tagged(fills, m.fill_perm, m.fill_ref):
        print(f"  [{tag}] {fmt_fill(f)}")

    print_summary(args.order_ref, live, m, same_fills, trades, fills)
    return 0 if flat_ok else 4


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--host", default=os.environ.get("IB_GATEWAY_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("IB_GATEWAY_PORT", "4002")))
    p.add_argument("--client-id", type=int, default=int(os.environ.get("IB_CLIENT_ID", "958")))
    p.add_argument("--symbol", default="EUR.USD", help="forex pair on IDEALPRO, e.g. EUR.USD")
    p.add_argument(
        "--qty", type=float, default=20000, help="IDEALPRO minimum is typically 20000 base units"
    )
    p.add_argument("--order-ref", default=f"probe312-{datetime.now():%Y%m%d%H%M%S}")
    p.add_argument("--limit", type=int, default=10, help="rows per table in the read-only dump")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--read-only", action="store_true", help="default: place nothing")
    mode.add_argument("--place", action="store_true", help="place ONE small marketable order")
    p.add_argument("--yes", action="store_true", help="skip interactive confirmation for --place")
    p.add_argument("--api-only", choices=["true", "false", "both"], default="true")
    p.add_argument(
        "--exec-time",
        default="all",
        help="ExecutionFilter.time: 'all' (variants), 'none', or 'YYYYMMDD HH:MM:SS'",
    )
    p.add_argument("--tag-lengths", type=parse_tag_lengths, default=[18, 32, 64, 128])
    p.add_argument(
        "--probe-tags",
        action="store_true",
        help="place one tiny order per --tag-lengths orderRef length (needs --place --yes)",
    )
    p.add_argument(
        "--flatten",
        action="store_true",
        help="after placing, offset the net filled qty with ONE DAY market order (needs --place)",
    )
    p.add_argument(
        "--no-tif",
        action="store_true",
        help="leave order.tif unset and report whether IB error 10349 arrives (needs --place)",
    )
    args = p.parse_args(argv)
    if args.no_tif and not args.place:
        p.error("--no-tif places an order: requires --place")
    if args.flatten and not args.place:
        p.error("--flatten places an order: requires --place")
    if args.probe_tags and not (args.place and args.yes):
        p.error("--probe-tags places orders: requires both --place and --yes")
    # Validate before main_async can place anything.
    if not args.tag_lengths:
        p.error("--tag-lengths must list at least one length")
    if any(n < CANONICAL_TAG_LEN for n in args.tag_lengths):
        p.error(f"--tag-lengths values must be >= {CANONICAL_TAG_LEN}, got {args.tag_lengths}")
    return args


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async(parse_args())))
