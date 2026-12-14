"""Unit tests for the #409 verdict hook around ``Wrapper.tickByTickAllLast``."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from market_connector.exchanges.interactive_brokers.transport import (
    _install_trade_verdict_hook,
    _TradeVerdicts,
)


class _FakeWrapper:
    def __init__(self) -> None:
        self.ticker = SimpleNamespace(tickByTicks=[])
        self.calls: list[tuple[Any, ...]] = []
        self.no_last = False
        self.raise_in_verdict = False

    def _get_ticker(self, req_id: int) -> Any:
        return self.ticker if req_id == 7 else None

    def _isNoLastTrade(self, ticker: Any, price: float, size: float) -> bool:  # noqa: N802
        if self.raise_in_verdict:
            raise RuntimeError("boom")
        return self.no_last

    def tickByTickAllLast(  # noqa: N802
        self,
        reqId: int,  # noqa: N803
        tickType: int,  # noqa: N803
        time: int,
        price: float,
        size: float,
        tickAttribLast: Any = None,  # noqa: N803
        exchange: str = "",
        specialConditions: str = "",  # noqa: N803
    ) -> None:
        args = (tickType, time, price, size, tickAttribLast, exchange, specialConditions)
        self.calls.append((reqId, *args))
        if self._get_ticker(reqId) is not None:
            self.ticker.tickByTicks.append(args)


_ARGS = (1, 123, -1.0, 0, None, "", "")


def _setup(tracked: bool = True) -> tuple[_FakeWrapper, _TradeVerdicts]:
    wrapper = _FakeWrapper()
    store = _TradeVerdicts(lambda req_id: tracked)
    _install_trade_verdict_hook(wrapper, store)
    return wrapper, store


def test_install_is_idempotent() -> None:
    wrapper, store = _setup()
    first = wrapper.tickByTickAllLast

    _install_trade_verdict_hook(wrapper, store)

    assert wrapper.tickByTickAllLast is first
    wrapper.tickByTickAllLast(7, *_ARGS)
    assert len(wrapper.calls) == 1


def test_records_verdict_per_tick_and_delegates_unchanged() -> None:
    wrapper, store = _setup()
    wrapper.no_last = True
    wrapper.tickByTickAllLast(7, *_ARGS)
    wrapper.no_last = False
    wrapper.tickByTickAllLast(7, *_ARGS)

    assert wrapper.calls == [(7, *_ARGS), (7, *_ARGS)]
    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {0: True, 1: False}


def test_verdict_is_keyed_by_the_real_index_when_other_entries_interleave() -> None:
    wrapper, store = _setup()
    wrapper.ticker.tickByTicks.append("midpoint")  # appended by a different callback
    wrapper.no_last = True
    wrapper.tickByTickAllLast(7, *_ARGS)

    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {1: True}


def test_keyword_call_is_delegated_once_unchanged_and_recorded() -> None:
    wrapper, store = _setup()
    wrapper.no_last = True

    wrapper.tickByTickAllLast(reqId=7, tickType=1, time=123, price=-1.0, size=0)

    assert wrapper.calls == [(7, 1, 123, -1.0, 0, None, "", "")]
    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {0: True}


def test_mixed_positional_and_keyword_call_is_recorded() -> None:
    wrapper, store = _setup()

    wrapper.tickByTickAllLast(7, 1, 123, price=-1.0, size=0)

    assert wrapper.calls == [(7, 1, 123, -1.0, 0, None, "", "")]
    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {0: False}


def test_new_batch_list_resets_verdicts() -> None:
    wrapper, store = _setup()
    wrapper.tickByTickAllLast(7, *_ARGS)
    wrapper.ticker.tickByTicks = []
    wrapper.tickByTickAllLast(7, *_ARGS)

    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {0: False}


def test_original_called_once_even_if_bookkeeping_raises() -> None:
    wrapper, store = _setup()
    wrapper.raise_in_verdict = True

    wrapper.tickByTickAllLast(7, *_ARGS)

    assert wrapper.calls == [(7, *_ARGS)]
    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {}


def test_unknown_req_id_records_nothing_and_does_not_crash() -> None:
    wrapper, store = _setup()

    wrapper.tickByTickAllLast(99, *_ARGS)

    assert wrapper.calls == [(99, *_ARGS)]
    assert store.verdicts_for(99, wrapper.ticker.tickByTicks) == {}


def test_untracked_req_id_records_nothing() -> None:
    wrapper, store = _setup(tracked=False)

    wrapper.tickByTickAllLast(7, *_ARGS)

    assert len(wrapper.calls) == 1
    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {}


def test_discard_forgets_the_entry() -> None:
    wrapper, store = _setup()
    wrapper.tickByTickAllLast(7, *_ARGS)

    store.discard(7)

    assert store.verdicts_for(7, wrapper.ticker.tickByTicks) == {}


def test_missing_hook_points_log_one_warning_at_install(caplog: Any) -> None:
    from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

    owner = SimpleNamespace(_trade_verdicts=_TradeVerdicts(lambda req_id: True))

    with caplog.at_level(logging.WARNING):
        IbGatewayTransport._install_verdict_hook(owner, SimpleNamespace())  # type: ignore[arg-type]  # noqa: SLF001

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "batch-close classification" in warnings[0].getMessage()


def test_present_hook_points_install_without_warning(caplog: Any) -> None:
    from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

    wrapper = _FakeWrapper()
    owner = SimpleNamespace(_trade_verdicts=_TradeVerdicts(lambda req_id: True))

    with caplog.at_level(logging.WARNING):
        IbGatewayTransport._install_verdict_hook(owner, wrapper)  # type: ignore[arg-type]  # noqa: SLF001

    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    assert hasattr(wrapper.tickByTickAllLast, "_hb_store")


async def test_misaligned_verdicts_fall_back_to_the_mirror(
    caplog: Any,
) -> None:
    pytest.importorskip("ib_async")
    from market_connector.exchanges.interactive_brokers.specs import IbConnectionSpec
    from market_connector.exchanges.interactive_brokers.transport import IbGatewayTransport

    from ._doubles import MockIb
    from .test_v3_boundary_404_r6 import ACCT

    ib = MockIb()
    ib.managed_accounts = [ACCT]
    from unittest.mock import patch

    with patch("market_connector.exchanges.interactive_brokers.transport.IB", return_value=ib):
        transport = IbGatewayTransport(IbConnectionSpec(account_id=ACCT))
    await transport.connect()
    from ib_async import Contract

    contract = Contract(conId=1, symbol="X", secType="STK", exchange="SMART")
    received: list[Any] = []
    transport.subscribe("trades", contract, received.append)
    stream = next(iter(transport._trades_streams.values()))  # noqa: SLF001
    ticks = [
        SimpleNamespace(price=-1.0, size=0.0),  # mirror: STK marker -> dropped
        SimpleNamespace(price=10.0, size=1.0),
    ]
    ticker = SimpleNamespace(tickByTicks=ticks, contract=contract, close=None)

    with caplog.at_level(logging.DEBUG):
        stream.hook(ticker)

    assert received == [ticks[1]]
    assert "no recorded trade verdict" in caplog.text
