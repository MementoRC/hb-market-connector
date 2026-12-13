"""Red tests for #406 M5 and account-level rows on PR #408.

* M5: a currency whose ``AvailableFunds`` is unparseable/unset falls back to that same
  currency's ``TotalCashValue`` (never to 0, unless that is unparseable too). Other
  currencies are unaffected.
* Model codes: ib_async caches account values per modelCode. A model-specific row
  (non-empty ``modelCode``) never overrides the account-level row (``modelCode == ""``),
  whichever order the rows arrive in.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from .test_v3_boundary_404_r6 import ACCT, UNSET_DOUBLE, _make

# --------------------------------------------------------------------------- M5


def _row(currency: str, tag: str, value: str, model_code: str | None = None) -> SimpleNamespace:
    row = SimpleNamespace(account=ACCT, currency=currency, tag=tag, value=value)
    if model_code is not None:
        row.modelCode = model_code
    return row


async def _balance(rows: list[SimpleNamespace], currency: str) -> Decimal:
    transport, ib = _make()
    await transport.connect()
    ib.account_value_rows = rows
    return await transport.get_balance(currency)


@pytest.mark.parametrize("bad", ["", "abc", repr(UNSET_DOUBLE)])
async def test_unparseable_available_funds_falls_back_to_total_cash_value(bad: str) -> None:
    rows = [_row("USD", "AvailableFunds", bad), _row("USD", "TotalCashValue", "1500.25")]

    assert await _balance(rows, "USD") == Decimal("1500.25")


async def test_fallback_is_per_currency_and_leaves_parseable_currencies_alone() -> None:
    rows = [
        _row("USD", "AvailableFunds", "abc"),
        _row("USD", "TotalCashValue", "1500.25"),
        _row("EUR", "AvailableFunds", "700"),
        _row("EUR", "TotalCashValue", "900"),
    ]

    assert await _balance(rows, "USD") == Decimal("1500.25")
    assert await _balance(rows, "EUR") == Decimal(700)


async def test_fallback_uses_the_same_currencys_total_cash_value_only() -> None:
    rows = [
        _row("USD", "AvailableFunds", "abc"),
        _row("EUR", "TotalCashValue", "900"),
    ]

    assert await _balance(rows, "USD") == Decimal(0)


@pytest.mark.parametrize("bad", ["", "abc", repr(UNSET_DOUBLE)])
async def test_both_unparseable_keeps_zero(bad: str) -> None:
    rows = [_row("USD", "AvailableFunds", bad), _row("USD", "TotalCashValue", bad)]

    assert await _balance(rows, "USD") == Decimal(0)


async def test_parseable_available_funds_still_wins_over_total_cash_value() -> None:
    rows = [_row("USD", "AvailableFunds", "100"), _row("USD", "TotalCashValue", "1500.25")]

    assert await _balance(rows, "USD") == Decimal(100)


# --------------------------------------------------------------------------- model codes


def _ordered(
    account_level: list[SimpleNamespace], model: list[SimpleNamespace], model_first: bool
) -> list[SimpleNamespace]:
    return [*model, *account_level] if model_first else [*account_level, *model]


@pytest.mark.parametrize("model_first", [False, True], ids=["account-first", "model-first"])
async def test_model_available_funds_row_never_overrides_the_account_level_row(
    model_first: bool,
) -> None:
    account_level = [
        _row("USD", "AvailableFunds", "100", ""),
        _row("USD", "TotalCashValue", "1500", ""),
    ]
    model = [_row("USD", "AvailableFunds", "999", "MODEL1")]

    rows = _ordered(account_level, model, model_first)

    assert await _balance(rows, "USD") == Decimal(100)


@pytest.mark.parametrize("model_first", [False, True], ids=["account-first", "model-first"])
async def test_model_total_cash_value_row_never_overrides_the_account_level_row(
    model_first: bool,
) -> None:
    account_level = [
        _row("USD", "AvailableFunds", "abc", ""),
        _row("USD", "TotalCashValue", "1500", ""),
    ]
    model = [_row("USD", "TotalCashValue", "9999", "MODEL1")]

    rows = _ordered(account_level, model, model_first)

    assert await _balance(rows, "USD") == Decimal(1500)


@pytest.mark.parametrize("model_first", [False, True], ids=["account-first", "model-first"])
async def test_unparseable_account_funds_with_valid_model_funds_uses_account_total_cash(
    model_first: bool,
) -> None:
    """The account-level AvailableFunds is unparseable, so the fallback is the account-level
    TotalCashValue; the model row's valid AvailableFunds and TotalCashValue are not used."""
    account_level = [
        _row("USD", "AvailableFunds", "abc", ""),
        _row("USD", "TotalCashValue", "1500", ""),
    ]
    model = [
        _row("USD", "AvailableFunds", "777", "MODEL1"),
        _row("USD", "TotalCashValue", "8888", "MODEL1"),
    ]

    rows = _ordered(account_level, model, model_first)

    assert await _balance(rows, "USD") == Decimal(1500)
