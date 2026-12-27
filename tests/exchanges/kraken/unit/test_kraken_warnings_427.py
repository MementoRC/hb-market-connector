"""Acceptance for #427: only E-prefixed Kraken errors are fatal; W-prefixed warnings are not."""

from __future__ import annotations

import base64
import logging
from decimal import Decimal
from typing import Any

import httpx
import pytest

from market_connector.exchanges.kraken.errors import KrakenAPIError, raise_on_kraken_error
from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway

_SECRET = base64.b64encode(b"fixed-test-secret-0123456789abcdef").decode()
_PAIR = "XBTUSD"
_TXID = "OAAAAA-AAAAA-AAAAAA"
_TXIDS = ["O1AAAA-AAAAA-AAAAAA", "O2AAAA-AAAAA-AAAAAA"]
_WARNING = "WGeneral:Deprecated field"
_ERROR = "EOrder:Insufficient funds"


def _gateway(reply: dict[str, Any]) -> KrakenGateway:
    gateway = KrakenGateway("test-api-key", _SECRET)
    gateway._started = True

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=reply)

    gateway._rest._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return gateway


def _orders(n: int = 2) -> list[dict[str, object]]:
    return [
        {"ordertype": "limit", "type": "buy", "volume": "0.01", "price": str(100 + i)}
        for i in range(n)
    ]


def _add_order_reply(error: list[str]) -> dict[str, Any]:
    return {
        "error": error,
        "result": {"descr": {"order": "buy 0.01 XBTUSD @ limit 100"}, "txid": [_TXID]},
    }


def _batch_reply(error: list[str]) -> dict[str, Any]:
    return {"error": error, "result": {"orders": [{"txid": t} for t in _TXIDS]}}


async def _place_one(gateway: KrakenGateway) -> str:
    return await gateway.place_order(_PAIR, "limit", "buy", Decimal("0.01"), Decimal("100"))


def _assert_booked(gateway: KrakenGateway, txids: list[str]) -> None:
    assert set(vars(gateway)["_order_placed_at"]) == set(txids)
    assert vars(gateway)["_open_order_counts"][_PAIR] == len(txids)


# ---------------------------------------------------------------------------
# Shared helper
# ---------------------------------------------------------------------------


def test_helper_warnings_only_do_not_raise_and_are_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        raise_on_kraken_error([_WARNING])  # must not raise

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(_WARNING in r.getMessage() for r in warnings)


def test_helper_multiple_warnings_do_not_raise() -> None:
    raise_on_kraken_error([_WARNING, "WOrder:Another"])


def test_helper_empty_list_does_not_raise() -> None:
    raise_on_kraken_error([])


def test_helper_error_and_warning_raises_with_both_in_message() -> None:
    with pytest.raises(Exception) as excinfo:  # noqa: B017 - type depends on the E code
        raise_on_kraken_error([_WARNING, _ERROR])

    assert _WARNING in str(excinfo.value)
    assert _ERROR in str(excinfo.value)


def test_helper_error_then_warning_raises_with_both_in_message() -> None:
    with pytest.raises(Exception) as excinfo:  # noqa: B017 - type depends on the E code
        raise_on_kraken_error([_ERROR, _WARNING])

    assert _WARNING in str(excinfo.value)
    assert _ERROR in str(excinfo.value)


@pytest.mark.parametrize(
    "code", ["XFoo:bar", "no prefix at all", "wlowercase:x", "1numeric"], ids=repr
)
def test_helper_unknown_prefix_stays_fatal(code: str) -> None:
    with pytest.raises(KrakenAPIError):
        raise_on_kraken_error([code])


def test_helper_unknown_prefix_next_to_warning_stays_fatal() -> None:
    with pytest.raises(KrakenAPIError):
        raise_on_kraken_error([_WARNING, "XFoo:bar"])


# ---------------------------------------------------------------------------
# place_order (-> str)
# ---------------------------------------------------------------------------


async def test_place_order_with_warning_books_like_clean_success() -> None:
    clean = _gateway(_add_order_reply([]))
    warned = _gateway(_add_order_reply([_WARNING]))

    clean_txid = await _place_one(clean)
    warned_txid = await _place_one(warned)

    assert warned_txid == clean_txid == _TXID
    _assert_booked(warned, [_TXID])
    _assert_booked(clean, [_TXID])


async def test_place_order_with_warning_logs_at_warning_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway = _gateway(_add_order_reply([_WARNING]))

    with caplog.at_level(logging.WARNING):
        await _place_one(gateway)

    assert any(r.levelno == logging.WARNING and _WARNING in r.getMessage() for r in caplog.records)


async def test_place_order_error_and_warning_raises_with_both_in_message() -> None:
    gateway = _gateway({"error": [_WARNING, _ERROR]})

    with pytest.raises(Exception) as excinfo:  # noqa: B017 - type depends on the E code
        await _place_one(gateway)

    assert _WARNING in str(excinfo.value)
    assert _ERROR in str(excinfo.value)
    assert vars(gateway).get("_order_placed_at", {}) == {}


async def test_place_order_unknown_prefix_with_txid_stays_fatal() -> None:
    gateway = _gateway(_add_order_reply(["XFoo:bar"]))

    with pytest.raises(KrakenAPIError):
        await _place_one(gateway)

    assert vars(gateway).get("_order_placed_at", {}) == {}


# ---------------------------------------------------------------------------
# place_orders_batch (-> list[str])
# ---------------------------------------------------------------------------


async def test_place_orders_batch_with_warning_books_like_clean_success() -> None:
    clean = _gateway(_batch_reply([]))
    warned = _gateway(_batch_reply([_WARNING]))

    clean_txids = await clean.place_orders_batch(_PAIR, _orders())
    warned_txids = await warned.place_orders_batch(_PAIR, _orders())

    assert warned_txids == clean_txids == _TXIDS
    _assert_booked(warned, _TXIDS)
    _assert_booked(clean, _TXIDS)


async def test_place_orders_batch_with_warning_logs_at_warning_level(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gateway = _gateway(_batch_reply([_WARNING]))

    with caplog.at_level(logging.WARNING):
        await gateway.place_orders_batch(_PAIR, _orders())

    assert any(r.levelno == logging.WARNING and _WARNING in r.getMessage() for r in caplog.records)


async def test_place_orders_batch_error_and_warning_raises_with_both_in_message() -> None:
    gateway = _gateway({"error": [_WARNING, _ERROR]})

    with pytest.raises(Exception) as excinfo:  # noqa: B017 - type depends on the E code
        await gateway.place_orders_batch(_PAIR, _orders())

    assert _WARNING in str(excinfo.value)
    assert _ERROR in str(excinfo.value)
    assert vars(gateway).get("_order_placed_at", {}) == {}


async def test_place_orders_batch_unknown_prefix_with_txids_stays_fatal() -> None:
    gateway = _gateway(_batch_reply(["XFoo:bar"]))

    with pytest.raises(KrakenAPIError):
        await gateway.place_orders_batch(_PAIR, _orders())
