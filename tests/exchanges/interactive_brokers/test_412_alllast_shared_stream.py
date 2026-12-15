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
from typing import Any

import pytest

from market_connector.exchanges.interactive_brokers.exceptions import (
    MarketDataLinesExhaustedError,
    MarketDataPermissionError,
)

from .test_409_tick_marker import _ids, _open, _resolved, _Rig

pytest.importorskip("ib_async")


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
