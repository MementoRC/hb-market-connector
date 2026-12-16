"""Goal-first acceptance tests for #412: native and resolved aliases share one AllLast request.

A subscription through a native ib_async ``Contract`` and one through a ``ResolvedContract`` of
the same instrument share ONE ib_async ticker and ONE tick-by-tick ``AllLast`` wire request.
Closing or resubscribing one alias must neither starve the other nor cancel/reissue the wire
request more than once. Frames go through the real ``Client._onSocketHasData`` (rig of
``test_409_tick_marker``); wire cancels are counted from the cancel frames the real
subscription close sends.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import patch

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import (
    MarketDataLinesExhaustedError,
    MarketDataPermissionError,
)

from .test_409_tick_marker import (
    Message,
    _encode,
    _ids,
    _open,
    _resolved,
    _Rig,
    _SocketIb,
)
from .test_v3_boundary_404_r6 import ACCT

pytest.importorskip("ib_async")

from ib_async import ComboLeg, Contract  # noqa: E402


def _wire_cancels(rig: _Rig) -> list[str]:
    return [e for e in rig.ib.event_log if str(e).startswith("wire-cancel-")]


async def _two_aliases() -> tuple[_Rig, Any, list[Any], Any, list[Any]]:
    rig = await _open()
    native_handle, native = rig.subscribe(rig.contract)
    resolved_handle, resolved = rig.subscribe(_resolved(rig.contract))
    return rig, native_handle, native, resolved_handle, resolved


@pytest.mark.parametrize(
    "close_native_first", [True, False], ids=["close-native", "close-resolved"]
)
async def test_closing_one_alias_keeps_the_other_receiving_and_does_not_cancel_the_wire(
    close_native_first: bool,
) -> None:
    rig, native_handle, native, resolved_handle, resolved = await _two_aliases()
    rig.feed(("trade", 1, 150.0, 1))
    assert _ids(native) == _ids(resolved) == [1]

    if close_native_first:
        native_handle.close()
        survivor, closed = resolved, native
    else:
        resolved_handle.close()
        survivor, closed = native, resolved
    survivor.clear()
    closed.clear()

    rig.feed(("trade", 2, 151.0, 2), ("trade", 3, 152.0, 3))

    assert _wire_cancels(rig) == []
    assert _ids(survivor) == [2, 3]
    assert closed == []


async def test_closing_both_aliases_cancels_the_wire_request_exactly_once() -> None:
    rig, native_handle, _, resolved_handle, _ = await _two_aliases()
    rig.feed(("trade", 1, 150.0, 1))

    native_handle.close()
    resolved_handle.close()

    assert len(rig.ib._cancel_tick_by_tick_calls) == 1  # noqa: SLF001
    assert len(_wire_cancels(rig)) == 1


async def test_resubscribe_all_cancel_old_leaves_both_aliases_on_one_live_request() -> None:
    rig, _, native, _, resolved = await _two_aliases()
    rig.feed(("trade", 1, 150.0, 1))
    native.clear()
    resolved.clear()

    rig.resubscribe()
    rig.feed(("trade", 2, 151.0, 2), ("trade", 3, 152.0, 3))

    registry = rig.ib.wrapper.subscriptions
    assert registry.find_market_data_for_contract(rig.contract, "AllLast") is not None
    assert len(_wire_cancels(rig)) == 1
    assert _ids(native) == [2, 3]
    assert _ids(resolved) == [2, 3]


@pytest.mark.parametrize(
    ("code", "expected"),
    [(354, MarketDataPermissionError), (101, MarketDataLinesExhaustedError)],
)
async def test_ib_error_on_shared_request_fails_both_aliases(
    code: int, expected: type[Exception]
) -> None:
    rig = await _open()
    native_errors: list[Exception] = []
    resolved_errors: list[Exception] = []
    native_handle = rig.transport.subscribe(
        "trades", rig.contract, lambda _t: None, on_error=native_errors.append
    )
    resolved_handle = rig.transport.subscribe(
        "trades", _resolved(rig.contract), lambda _t: None, on_error=resolved_errors.append
    )
    assert len(rig.ib.req_tick_by_tick_calls) >= 1
    assert rig.ib.tick_req_id is not None

    rig.ib.errorEvent(rig.ib.tick_req_id, code, "IB rejected the AllLast request", None)
    await asyncio.sleep(0.05)

    assert isinstance(native_handle.error, expected), repr(native_handle.error)
    assert isinstance(resolved_handle.error, expected), repr(resolved_handle.error)
    assert native_handle.closed is True
    assert resolved_handle.closed is True
    assert native_errors == [native_handle.error]
    assert resolved_errors == [resolved_handle.error]


# ------------------------------------------------------------------ #417 Codex round-1 findings


def _subscribe_watched(rig: _Rig, contract: Any) -> tuple[Any, list[Any], list[Exception]]:
    """Subscribe to trades on *contract*, collecting ticks and on_error calls."""
    ticks: list[Any] = []
    errors: list[Exception] = []
    handle = rig.transport.subscribe("trades", contract, ticks.append, on_error=errors.append)
    return handle, ticks, errors


def _feed_to(rig: _Rig, req_id: int, *messages: Message) -> None:
    rig.ib.socket_client._onSocketHasData(  # noqa: SLF001
        b"".join(_encode(req_id, m) for m in messages)
    )


def _bag(leg_con_id: int, con_id: int) -> Contract:
    return Contract(
        secType="BAG",
        symbol="SPX",
        exchange="SMART",
        currency="USD",
        conId=con_id,
        comboLegs=[ComboLeg(conId=leg_con_id, ratio=1, action="BUY", exchange="SMART")],
    )


async def test_m1_closing_the_issuing_alias_keeps_error_routing_for_the_survivor() -> None:
    rig = await _open("STK")
    native_handle, _, _ = _subscribe_watched(rig, rig.contract)
    req_id = rig.ib.tick_req_id
    resolved_handle, _, resolved_errors = _subscribe_watched(rig, _resolved(rig.contract))
    native_handle.close()  # the alias that issued the wire request goes away
    assert _wire_cancels(rig) == []

    rig.ib.errorEvent(req_id, 101, "max tickers", None)
    await asyncio.sleep(0.05)

    assert isinstance(resolved_handle.error, MarketDataLinesExhaustedError), repr(
        resolved_handle.error
    )
    assert resolved_handle.closed is True
    assert resolved_errors == [resolved_handle.error]


async def test_m1_alias_opened_after_the_issuer_closed_gets_trades_and_error_verdicts() -> None:
    rig = await _open("STK")
    native_handle, _, _ = _subscribe_watched(rig, rig.contract)
    req_id = rig.ib.tick_req_id
    _, resolved, _ = _subscribe_watched(rig, _resolved(rig.contract))
    native_handle.close()
    rejoin_handle, rejoined, rejoin_errors = _subscribe_watched(rig, rig.contract)

    # ib_async judges the (-1, 0) tick a no-last-trade marker on a STK; only id 2 is real.
    rig.feed(("trade", 1, -1.0, 0), ("trade", 2, 150.0, 1))
    assert _ids(resolved) == [2]
    assert _ids(rejoined) == [2]

    rig.ib.errorEvent(req_id, 354, "no subscription", None)
    await asyncio.sleep(0.05)

    assert isinstance(rejoin_handle.error, MarketDataPermissionError), repr(rejoin_handle.error)
    assert rejoin_errors == [rejoin_handle.error]


async def test_m2a_distinct_bags_sharing_a_con_id_are_independent_requests() -> None:
    rig = await _open("BAG")
    bag_a, bag_b = _bag(111, con_id=999), _bag(222, con_id=999)
    handle_a, _, errors_a = _subscribe_watched(rig, bag_a)
    req_a = rig.ib.tick_req_id
    handle_b, ticks_b, errors_b = _subscribe_watched(rig, bag_b)
    req_b = rig.ib.tick_req_id
    assert req_a != req_b  # ib_async hashes a bag by its legs: two requests

    handle_a.close()
    assert _wire_cancels(rig) == [f"wire-cancel-{req_a}"]
    _feed_to(rig, req_b, ("trade", 1, 150.0, 1))
    assert _ids(ticks_b) == [1]

    rig.ib.errorEvent(req_b, 101, "max tickers", None)
    await asyncio.sleep(0.05)
    assert isinstance(handle_b.error, MarketDataLinesExhaustedError), repr(handle_b.error)
    assert errors_a == []
    assert errors_b == [handle_b.error]


async def test_m2a_error_on_one_bag_does_not_fail_the_other_bag_with_the_same_con_id() -> None:
    rig = await _open("BAG")
    handle_a, _, errors_a = _subscribe_watched(rig, _bag(111, con_id=999))
    req_a = rig.ib.tick_req_id
    handle_b, _, errors_b = _subscribe_watched(rig, _bag(222, con_id=999))

    rig.ib.errorEvent(req_a, 354, "no subscription", None)
    await asyncio.sleep(0.05)

    assert isinstance(handle_a.error, MarketDataPermissionError), repr(handle_a.error)
    assert handle_b.error is None
    assert handle_b.closed is False
    assert errors_b == []
    assert errors_a == [handle_a.error]


async def test_m2b_same_bag_with_zero_and_assigned_con_id_shares_one_wire_request() -> None:
    rig = await _open("BAG")
    unassigned = _bag(111, con_id=0)
    assigned = _bag(111, con_id=555)
    handle_a, _, _ = _subscribe_watched(rig, unassigned)
    req_id = rig.ib.tick_req_id
    # ib_async keys a bag by its legs, whatever its conId: the second subscribe reuses the
    # first request (no new reqId drawn).
    calls_before = rig.ib.client.req_id_calls
    _, ticks_b, _ = _subscribe_watched(rig, _resolved(assigned))
    assert rig.ib.client.req_id_calls == calls_before

    handle_a.close()
    _feed_to(rig, req_id, ("trade", 1, 150.0, 1))

    assert _wire_cancels(rig) == []
    assert _ids(ticks_b) == [1]


async def _open_capped(lines: int) -> _Rig:
    from market_connector.exchanges.interactive_brokers.specs import (  # noqa: PLC0415
        IbConnectionSpec,
    )
    from market_connector.exchanges.interactive_brokers.transport import (  # noqa: PLC0415
        IbGatewayTransport,
    )

    ib = _SocketIb()
    ib.managed_accounts = [ACCT]
    with patch("market_connector.exchanges.interactive_brokers.transport.IB", return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT, market_data_lines=lines))
    await transport.connect()
    return _Rig(transport, ib, "IND")


async def test_m3_two_aliases_of_one_request_consume_one_market_data_line() -> None:
    rig = await _open_capped(1)
    failures: list[Exception] = []
    handles: list[Any] = []
    for contract in (rig.contract, _resolved(rig.contract)):
        try:
            handles.append(rig.subscribe(contract)[0])
        except MarketDataLinesExhaustedError as exc:
            failures.append(exc)
    assert failures == []
    assert len(handles) == 2

    for handle in handles:
        handle.close()
    other = Contract(conId=7, symbol="OTHER", secType="STK", exchange="SMART")
    try:
        rig.subscribe(other)
    except MarketDataLinesExhaustedError as exc:
        failures.append(exc)
    assert failures == []


async def test_m4_failed_replacement_request_leaves_no_alias_open_and_detached() -> None:
    rig = await _open()
    native_handle, native = rig.subscribe(rig.contract)
    resolved_handle, resolved = rig.subscribe(_resolved(rig.contract))
    real_request = rig.ib.reqTickByTickData
    attempts: list[int] = []

    def flaky(*args: Any, **kwargs: Any) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("simulated send failure")
        return real_request(*args, **kwargs)

    rig.ib.reqTickByTickData = flaky  # type: ignore[method-assign]
    rig.resubscribe()
    rig.feed(("trade", 2, 151.0, 2), ("trade", 3, 152.0, 3))

    for handle, received in ((native_handle, native), (resolved_handle, resolved)):
        on_live_request = _ids(received) == [2, 3] and not handle.closed
        failed = handle.closed and handle.error is not None
        assert on_live_request or failed, (
            f"open-but-detached alias: closed={handle.closed} error={handle.error!r} "
            f"received={_ids(received)}"
        )


async def test_m5_reconnect_reusing_a_later_streams_old_req_id_keeps_the_fresh_error_route() -> (
    None
):
    rig = await _open("STK")
    contract_b = Contract(conId=7, symbol="OTHER", secType="STK", exchange="SMART")
    handle_a, _, errors_a = _subscribe_watched(rig, rig.contract)
    handle_b, _, errors_b = _subscribe_watched(rig, contract_b)
    req_b = rig.ib.tick_req_id

    # Full reconnect: the server forgot every request and ib_async reset its registry; the
    # next reqId drawn is stream B's old one, so stream A's replacement reuses it.
    rig.ib.wrapper.reset()
    rig.ib.client.next_req_id = req_b
    rig.transport.resubscribe_all(cancel_old=False)

    rig.ib.errorEvent(req_b, 354, "no subscription", None)
    await asyncio.sleep(0.05)

    assert isinstance(handle_a.error, MarketDataPermissionError), repr(handle_a.error)
    assert errors_a == [handle_a.error]
    assert handle_b.error is None
    assert errors_b == []


async def test_m1_minor_on_error_closing_a_sibling_alias_still_fails_the_sibling() -> None:
    rig = await _open()
    siblings: dict[str, Any] = {}
    native_handle = rig.transport.subscribe(
        "trades",
        rig.contract,
        lambda _t: None,
        on_error=lambda _exc: siblings["resolved"].close(),
    )
    resolved_handle = rig.transport.subscribe(
        "trades", _resolved(rig.contract), lambda _t: None, on_error=lambda _exc: None
    )
    siblings["resolved"] = resolved_handle

    rig.ib.errorEvent(rig.ib.tick_req_id, 354, "no subscription", None)
    await asyncio.sleep(0.05)

    assert isinstance(native_handle.error, MarketDataPermissionError)
    assert isinstance(resolved_handle.error, MarketDataPermissionError), repr(resolved_handle.error)


async def test_m2_minor_resubscribe_issues_exactly_one_replacement_and_cancels_old_once() -> None:
    rig = await _open()
    calls_start = rig.ib.client.req_id_calls
    _, native = rig.subscribe(rig.contract)
    _, resolved = rig.subscribe(_resolved(rig.contract))
    initial_id = rig.ib.tick_req_id
    assert rig.ib.client.req_id_calls - calls_start == 1  # one initial wire request

    rig.resubscribe()
    replacement_id = rig.ib.tick_req_id
    assert rig.ib.client.req_id_calls - calls_start == 2  # exactly one replacement
    assert replacement_id != initial_id
    assert _wire_cancels(rig) == [f"wire-cancel-{initial_id}"]  # old cancelled once

    native.clear()
    resolved.clear()
    _feed_to(rig, initial_id, ("trade", 1, 150.0, 1))  # the old request no longer feeds anyone
    rig.feed(("trade", 2, 151.0, 2))
    assert _ids(native) == [2]
    assert _ids(resolved) == [2]


# ------------------------------------------------------------------ #417 Codex round-2 findings


async def test_r3_bag_alias_lookup_resolved_bags_sharing_a_con_id_do_not_share_a_stream() -> None:
    rig = await _open("BAG")
    _, ticks_a, _ = _subscribe_watched(rig, _resolved(_bag(111, con_id=999)))
    req_a = rig.ib.tick_req_id
    _, ticks_b, _ = _subscribe_watched(rig, _resolved(_bag(222, con_id=999)))
    req_b = rig.ib.tick_req_id
    assert req_a != req_b  # ib_async hashes a bag by its legs: two requests

    _feed_to(rig, req_a, ("trade", 1, 150.0, 1))
    _feed_to(rig, req_b, ("trade", 2, 151.0, 2))

    assert _ids(ticks_a) == [1]
    assert _ids(ticks_b) == [2]


async def test_r3_issuer_contract_mutation_does_not_change_the_reissued_request() -> None:
    rig = await _open("STK")
    issuer_contract = rig.contract
    twin = Contract(conId=416904, symbol="SPX", secType="STK", exchange="CBOE")
    handle_a, _, _ = _subscribe_watched(rig, issuer_contract)
    _, ticks_b, _ = _subscribe_watched(rig, _resolved(twin))
    handle_a.close()  # the issuing alias leaves; B keeps the wire request
    issuer_contract.conId = 999  # the caller recycles its object for another instrument
    issuer_contract.symbol = "OTHER"

    rig.ib.wrapper.reset()
    rig.transport.resubscribe_all(cancel_old=False)

    requested = rig.ib.req_tick_by_tick_calls[-1]
    assert (requested.conId, requested.symbol) == (416904, "SPX")
    rig.feed(("trade", 1, 150.0, 1))
    assert _ids(ticks_b) == [1]


async def test_r3_subscribe_during_reconciliation_keeps_error_route_and_trades() -> None:
    rig = await _open("STK")
    rig.ib.wrapper.reset()  # the new socket: ib_async forgot every request
    handle, ticks, errors = _subscribe_watched(rig, rig.contract)  # opened while reconciling
    req_id = rig.ib.tick_req_id

    rig.transport.resubscribe_all(cancel_old=False)  # the reconnect's replay

    _feed_to(rig, req_id, ("trade", 1, 150.0, 1))
    assert _ids(ticks) == [1]
    rig.ib.errorEvent(req_id, 354, "no subscription", None)
    await asyncio.sleep(0.05)
    assert isinstance(handle.error, MarketDataPermissionError), repr(handle.error)
    assert handle.closed is True
    assert errors == [handle.error]


async def test_r3_close_during_replacement_leaves_no_live_orphan_request() -> None:
    rig = await _open_capped(1)
    handle, _ = rig.subscribe(rig.contract)
    real_request = rig.ib.reqTickByTickData

    def close_then_request(*args: Any, **kwargs: Any) -> Any:
        handle.close()  # the caller thread closes the last alias mid-replacement
        return real_request(*args, **kwargs)

    rig.ib.reqTickByTickData = close_then_request  # type: ignore[method-assign]
    rig.resubscribe()
    replacement_id = rig.ib.tick_req_id

    registry = rig.ib.wrapper.subscriptions
    assert registry.find_market_data_for_contract(rig.contract, "AllLast") is None
    assert _wire_cancels(rig).count(f"wire-cancel-{replacement_id}") == 1
    other = Contract(conId=7, symbol="OTHER", secType="STK", exchange="SMART")
    rig.subscribe(other)  # the market-data line is free again (cap is one line)


async def test_r3_minor_stale_verdict_of_a_reused_req_id_is_not_retained() -> None:
    import gc  # noqa: PLC0415
    import weakref  # noqa: PLC0415

    rig = await _open("STK")
    contract_b = Contract(conId=7, symbol="OTHER", secType="STK", exchange="SMART")
    _subscribe_watched(rig, rig.contract)
    _, ticks_b, _ = _subscribe_watched(rig, contract_b)
    req_b = rig.ib.tick_req_id

    class _TrackedList(list):  # type: ignore[type-arg]  # a list that can be weakly referenced
        pass

    ticker_b = rig.ib.wrapper.subscriptions.get_ticker(req_b)
    ticker_b.tickByTicks = _TrackedList()
    _feed_to(rig, req_b, ("trade", 1, 150.0, 1))
    assert _ids(ticks_b) == [1]
    old_batch = weakref.ref(ticker_b.tickByTicks)
    del ticker_b
    ticks_b.clear()

    rig.ib.wrapper.reset()
    rig.ib.client.next_req_id = req_b  # A's replacement takes B's old reqId
    rig.transport.resubscribe_all(cancel_old=False)
    del contract_b
    gc.collect()

    # B's last tick batch must not be kept alive by a verdict entry under the reused reqId.
    assert old_batch() is None


async def test_r3_minor_cancelled_error_in_on_error_does_not_abort_the_drain() -> None:
    rig = await _open()
    ran: list[str] = []

    def cancelled(_exc: Exception) -> None:
        ran.append("cancelled")
        raise asyncio.CancelledError

    def broken(_exc: Exception) -> None:
        ran.append("broken")
        raise RuntimeError("callback bug")

    def fine(_exc: Exception) -> None:
        ran.append("fine")

    rig.transport.subscribe("trades", rig.contract, lambda _t: None, on_error=cancelled)
    resolved = _resolved(rig.contract)
    rig.transport.subscribe("trades", resolved, lambda _t: None, on_error=broken)
    rig.transport.subscribe("trades", resolved, lambda _t: None, on_error=fine)

    with contextlib.suppress(asyncio.CancelledError):
        rig.ib.errorEvent(rig.ib.tick_req_id, 354, "no subscription", None)
    await asyncio.sleep(0.05)

    assert sorted(ran) == ["broken", "cancelled", "fine"]
