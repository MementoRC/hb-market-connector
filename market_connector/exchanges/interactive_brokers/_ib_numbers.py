"""Shared IB number conversion: floats to exact Decimal, mapping "not provided" to None."""

from __future__ import annotations

import sys
from decimal import Decimal, InvalidOperation
from typing import Any

UNSET_DOUBLE = sys.float_info.max
# ib_async 3 util.UNSET_DECIMAL: IB's "not provided" for decimal fields (2**127 - 1).
UNSET_DECIMAL = Decimal(2**127 - 1)

# Any magnitude at or above this is IB's "not provided" (UNSET_DOUBLE, UNSET_DECIMAL and the
# finite ~1.7e38 sizes ib_async produces for unset depth and trade sizes).
# Real values are far below.
_UNSET_CUTOFF = Decimal("1e38")


def _exact(value: Any) -> Decimal:
    """Exact Decimal of a numeric value; float and int convert without context rounding.

    A float goes through ``Decimal.from_float`` (exact, and it never signals ``FloatOperation``,
    unlike ``Decimal(float)``, so a caller-enabled trap cannot fire). A string parses directly.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal.from_float(value)
    return Decimal(value)


def is_unset(value: Any) -> bool:
    """True for None, NaN, infinities, unparsable strings and magnitudes at or above the cutoff.

    Comparison is exact (``copy_abs`` plus ``>=``, which never rounds to the context precision).
    Zero and negative values are real values.
    """
    if value is None:
        return True
    try:
        exact = _exact(value)
    except InvalidOperation:
        return True
    return not exact.is_finite() or exact.copy_abs() >= _UNSET_CUTOFF


def decimal_from_str_or_none(value: Any) -> Decimal | None:
    """Parse an IB numeric string; None when not a string, empty, unparsable, non-finite or unset.

    Zero is a real value.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = Decimal(value.strip())
    except InvalidOperation:
        return None
    if is_unset(parsed):
        return None
    return parsed


def decimal_or_none(value: Any) -> Decimal | None:
    """Convert an IB number to an exact Decimal; None when unset (see :func:`is_unset`).

    A ``Decimal`` (ib_async 3) is returned as-is, never round-tripped through float. A numeric
    string parses straight to Decimal (see :func:`decimal_from_str_or_none`), also with no float
    round trip; an unparsable string is None.
    """
    if isinstance(value, str):
        return decimal_from_str_or_none(value)
    if is_unset(value):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    return Decimal(repr(float(value)))


def size_or_none(value: Any) -> Decimal | None:
    """Convert an IB quantity that cannot be negative; None when unset or negative."""
    number = decimal_or_none(value)
    if number is None or number < 0:
        return None
    return number
