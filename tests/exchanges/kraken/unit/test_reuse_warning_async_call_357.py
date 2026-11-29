"""RED acceptance tests for #357 (Kraken): reuse WARNING and ``async def __call__`` callbacks.

* Recording a second order instance under an already-used link tag logs the same WARNING IB
  logs (logger ``market_connector.leg_fill_hub``, level WARNING, message containing
  "link tag reused across placements" and "#333"). Delivery is unchanged: the subscriber still
  receives both fills.
* A callable object whose ``__call__`` is ``async def`` is driven like an ``async def``
  callback: one at a time, in order, newest fill per tag when backlogged.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from tests.exchanges.kraken.unit import test_leg_fill_replay_323 as r323

if TYPE_CHECKING:
    from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

gateway = r323.gateway
bus = r323.bus
seen = r323.seen
rest = r323.rest
core = r323.core

_D = Decimal
_LOGGER = "market_connector.leg_fill_hub"


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING and r.name == _LOGGER]


class TestReuseWarning:
    async def test_second_order_instance_under_same_tag_warns_and_still_delivers(
        self,
        gateway: KrakenGateway,  # noqa: F811
        core: Any,  # noqa: F811
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        first = await r323._place(gateway, r323.TAG_A)
        sink = r323.Sink()
        gateway.subscribe_leg_fills(sink.on_fill)
        r323._trade(core, first, "T1", "0.5", "27000", seq=1)
        await r323._settle()
        second = await r323._place(gateway, r323.TAG_A)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            r323._trade(core, second, "T2", "0.1", "27010", seq=2)
            await r323._settle()

        assert sink.cumulative == [_D("0.5"), _D("0.1")]  # unchanged behaviour
        (rec,) = _warnings(caplog)
        message = rec.getMessage()
        assert "link tag reused across placements" in message
        assert "#333" in message
        assert r323.TAG_A in message

    async def test_same_order_progressing_does_not_warn(
        self,
        gateway: KrakenGateway,  # noqa: F811
        core: Any,  # noqa: F811
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        txid = await r323._place(gateway, r323.TAG_A)
        sink = r323.Sink()
        gateway.subscribe_leg_fills(sink.on_fill)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            r323._trade(core, txid, "T1", "0.2", "27000", seq=1)
            r323._trade(core, txid, "T2", "0.1", "27001", seq=2)
            await r323._settle()

        assert sink.cumulative == [_D("0.2"), _D("0.3")]
        assert _warnings(caplog) == []

    async def test_distinct_tags_do_not_warn(
        self,
        gateway: KrakenGateway,  # noqa: F811
        core: Any,  # noqa: F811
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        first = await r323._place(gateway, r323.TAG_A)
        second = await r323._place(gateway, r323.TAG_B)
        sink = r323.Sink()
        gateway.subscribe_leg_fills(sink.on_fill)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            r323._trade(core, first, "T1", "0.2", "27000", seq=1)
            r323._trade(core, second, "T2", "0.1", "27001", seq=2)
            await r323._settle()

        assert sink.cumulative == [_D("0.2"), _D("0.1")]
        assert _warnings(caplog) == []


class _Gated:
    """Records fills; the first call blocks on ``gate`` and concurrency is measured."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.active = 0
        self.max_active = 0
        self.cumulative: list[Decimal] = []
        self._first = True

    async def handle(self, fill: Any) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self._first:
                self._first = False
                await self.gate.wait()
            self.cumulative.append(fill.cumulative_filled)
        finally:
            self.active -= 1


class _GatedCallable(_Gated):
    async def __call__(self, fill: Any) -> None:
        await self.handle(fill)


class _Recorder:
    def __init__(self) -> None:
        self.cumulative: list[Decimal] = []


class _AsyncCallRecorder(_Recorder):
    async def __call__(self, fill: Any) -> None:
        self.cumulative.append(fill.cumulative_filled)


class _SyncCallRecorder(_Recorder):
    def __call__(self, fill: Any) -> None:
        self.cumulative.append(fill.cumulative_filled)


async def _async_record(rec: _Recorder, fill: Any) -> None:
    rec.cumulative.append(fill.cumulative_filled)


def _sync_record(rec: _Recorder, fill: Any) -> None:
    rec.cumulative.append(fill.cumulative_filled)


def _make_callback(kind: str) -> tuple[Any, _Recorder]:
    """Return ``(callback, recorder)`` for one callback form."""
    if kind == "async_call_object":
        rec: _Recorder = _AsyncCallRecorder()
        return rec, rec
    if kind == "sync_call_object":
        rec = _SyncCallRecorder()
        return rec, rec
    rec = _Recorder()
    if kind == "sync_function":

        def sync_cb(fill: Any) -> None:
            _sync_record(rec, fill)

        return sync_cb, rec
    if kind == "async_function":

        async def async_cb(fill: Any) -> None:
            await _async_record(rec, fill)

        return async_cb, rec
    return functools.partial(_async_record, rec), rec


class TestAsyncCallableObject:
    @pytest.mark.parametrize(
        "kind",
        [
            "async_call_object",
            "sync_call_object",
            "sync_function",
            "async_function",
            "partial_async_function",
        ],
    )
    async def test_every_callback_form_receives_the_fill(
        self,
        gateway: KrakenGateway,  # noqa: F811
        core: Any,  # noqa: F811
        kind: str,
    ) -> None:
        callback, rec = _make_callback(kind)
        txid = await r323._place(gateway, r323.TAG_A)
        gateway.subscribe_leg_fills(callback)

        r323._trade(core, txid, "T1", "0.2", "27000", seq=1)
        await r323._settle()

        assert rec.cumulative == [_D("0.2")]

    @pytest.mark.parametrize("kind", ["async_function", "async_call_object"])
    async def test_async_callback_runs_one_at_a_time_in_order(
        self,
        gateway: KrakenGateway,  # noqa: F811
        core: Any,  # noqa: F811
        kind: str,
    ) -> None:
        probe = _GatedCallable() if kind == "async_call_object" else _Gated()
        callback = probe if kind == "async_call_object" else probe.handle
        txid = await r323._place(gateway, r323.TAG_A)
        gateway.subscribe_leg_fills(callback)

        r323._trade(core, txid, "T1", "0.1", "27000", seq=1)  # blocks in the callback
        await r323._settle()
        r323._trade(core, txid, "T2", "0.1", "27001", seq=2)
        await r323._settle()
        assert probe.max_active == 1  # the second fill waits for the first
        probe.gate.set()
        await r323._settle()

        assert probe.cumulative == [_D("0.1"), _D("0.2")]
        assert probe.max_active == 1

    @pytest.mark.parametrize("kind", ["async_function", "async_call_object"])
    async def test_backlog_keeps_only_newest_fill_per_tag(
        self,
        gateway: KrakenGateway,  # noqa: F811
        core: Any,  # noqa: F811
        kind: str,
    ) -> None:
        probe = _GatedCallable() if kind == "async_call_object" else _Gated()
        callback = probe if kind == "async_call_object" else probe.handle
        txid = await r323._place(gateway, r323.TAG_A)
        gateway.subscribe_leg_fills(callback)

        r323._trade(core, txid, "T1", "0.1", "27000", seq=1)  # in flight, blocked
        await r323._settle()
        r323._trade(core, txid, "T2", "0.1", "27001", seq=2)  # pending
        r323._trade(core, txid, "T3", "0.1", "27002", seq=3)  # replaces the pending one
        await r323._settle()
        probe.gate.set()
        await r323._settle()

        assert probe.cumulative == [_D("0.1"), _D("0.3")]
