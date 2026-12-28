"""Kraken error-code mapping and response error raiser.

Kraken REST responses carry a top-level ``error`` field that is a list of
strings (e.g. ``["EOrder:Unknown order"]``).  This module maps those strings
to typed framework exceptions and provides ``raise_on_kraken_error()`` which
should be called after parsing any ``KrakenResponse`` envelope.

Error semantics:
  - Empty list  → success, no exception raised.
  - Known code  → typed framework exception (see ``ERROR_CODE_MAPPING``).
  - Unknown code → ``KrakenAPIError`` (catch-all) containing the raw code list.
"""

from __future__ import annotations

import logging
from typing import Any

from market_connector.exceptions import (
    AuthenticationError,
    ExchangeCancelOnlyError,
    ExchangePermissionError,
    ExchangePostOnlyError,
    InvalidNonceError,
    OrderNotFoundError,
    OrderRejectedError,
    RateLimitError,
    ServiceUnavailableError,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Kraken-specific catch-all exception
# ---------------------------------------------------------------------------


class KrakenAPIError(Exception):
    """Raised when a Kraken response contains error codes not in ERROR_CODE_MAPPING."""

    def __init__(self, error_codes: list[str]) -> None:
        self.error_codes = error_codes
        super().__init__(f"Kraken API error: {error_codes!r}")


class KrakenOrderMinimumError(ValueError):
    """An order is below the pair's ``ordermin`` / ``costmin``; raised before any request (#429)."""


class OpenOrdersLimitError(OrderRejectedError):
    """The pair already has the maximum number of open orders for the account tier.

    Raised client-side before sending (see ``OrdersMixin``) and mapped from Kraken's
    ``EOrder:Orders limit exceeded``. The caps are in ``KRAKEN_MAX_OPEN_ORDERS_PER_PAIR``.
    """


class KrakenBatchPartialFailureError(OrderRejectedError):
    """An AddOrderBatch reply did not place every entry cleanly (#425).

    Each reply entry is PLACED (non-empty ``txid``), REJECTED (non-empty per-entry
    ``error``) or UNKNOWN (neither). ``placed`` maps batch index -> txid for the live
    orders (already recorded by the gateway); ``errors`` maps batch index -> Kraken's
    error text; ``unknown`` lists the indexes whose outcome the reply does not state
    (they may or may not be live: reconcile via open orders). Do not retry the whole
    batch: the ``placed`` orders exist.

    When the reply entry count differs from the submitted count the index mapping is
    unknown: ``index_mapping_known`` is False, ``placed``/``errors`` are empty, and
    ``observed_txids`` lists every non-empty txid in reply order (all already
    recorded by the gateway) with ``submitted``/``received`` entry counts.

    Dry runs (``validate=True``) raise it too: for a per-entry ``error`` (``errors``),
    an entry without description text or with a present but empty/malformed
    ``error``/``txid`` field (``unknown``; a malformed field wins over any error
    text), a count mismatch, or any non-empty ``txid``. In the txid case
    ``observed_txids`` lists them, ``booked`` is False and nothing was recorded (we
    did not intend to place them): reconcile via open orders. When the counts match,
    ``errors``/``unknown`` are filled in that case too.

    Attributes: ``placed`` index -> txid; ``errors`` index -> Kraken error text;
    ``unknown`` indexes with no stated outcome; ``observed_txids`` txids seen in the
    reply; ``submitted``/``received`` entry counts (None unless a count was checked);
    ``index_mapping_known`` False when the counts differ; ``booked`` True when the
    gateway recorded ``placed``/``observed_txids``, False for a dry run.
    """

    def __init__(
        self,
        placed: dict[int, str],
        errors: dict[int, str],
        unknown: list[int] | None = None,
        *,
        observed_txids: list[str] | None = None,
        submitted: int | None = None,
        received: int | None = None,
        booked: bool = True,
    ) -> None:
        self.booked = booked
        self.placed = placed
        self.errors = errors
        self.unknown: list[int] = list(unknown or [])
        self.observed_txids: list[str] = list(observed_txids or [])
        self.submitted = submitted
        self.received = received
        self.index_mapping_known = submitted is None or submitted == received
        if not booked and submitted is None:
            message = (
                f"AddOrderBatch dry run reply is not clean: rejected {len(errors)}: "
                f"{errors!r}, unknown (no description, or empty/malformed error/txid) "
                f"{self.unknown!r} (nothing booked: a dry run "
                "places no orders)"
            )
        elif not booked:
            message = (
                f"AddOrderBatch dry run reply is not clean: {received} entries for "
                f"{submitted} orders, observed txids {self.observed_txids!r} (orders may be "
                "live; NOT booked because none were intended; reconcile via open orders)"
            )
        elif self.index_mapping_known:
            message = (
                f"AddOrderBatch placed {len(placed)} order(s) {placed!r}, "
                f"rejected {len(errors)}: {errors!r}, unknown {self.unknown!r}"
            )
        else:
            message = (
                f"AddOrderBatch reply has {received} entries for {submitted} orders; "
                f"index mapping unknown, observed txids {self.observed_txids!r}"
            )
        super().__init__(message)


# ---------------------------------------------------------------------------
# Error code → exception type mapping
# ---------------------------------------------------------------------------

ERROR_CODE_MAPPING: dict[str, type[Exception]] = {
    # Order errors
    "EOrder:Unknown order": OrderNotFoundError,
    "EOrder:Rate limit exceeded": RateLimitError,
    "EOrder:Insufficient funds": OrderNotFoundError,
    "EOrder:Orders limit exceeded": OpenOrdersLimitError,
    # API / authentication errors
    "EAPI:Invalid key": AuthenticationError,
    "EAPI:Invalid signature": AuthenticationError,
    "EAPI:Invalid nonce": InvalidNonceError,
    "EAPI:Rate limit exceeded": RateLimitError,
    "EGeneral:Temporary lockout": RateLimitError,
    # Permission errors
    "EGeneral:Permission denied": ExchangePermissionError,
    # Service availability errors
    "EService:Unavailable": ServiceUnavailableError,
    "EService:Market in cancel_only mode": ExchangeCancelOnlyError,
    "EService:Market in post_only mode": ExchangePostOnlyError,
    "EService:Busy": ServiceUnavailableError,
}


_NONCE_GUIDANCE = (
    "set the nonce window of the API key to 10 or more (Kraken key settings), "
    "or regenerate the API key if another client shares it"
)

# Conservative back-off hints (seconds); Kraken's lockout lasts about 15 minutes at most
# but a minute is the shortest sensible wait.
_RETRY_AFTER_HINT: dict[str, float] = {
    "EAPI:Rate limit exceeded": 5.0,
    "EOrder:Rate limit exceeded": 5.0,
    "EGeneral:Temporary lockout": 60.0,
}


# ---------------------------------------------------------------------------
# raise_on_kraken_error
# ---------------------------------------------------------------------------


def _is_warning(code: object) -> bool:
    """True only for a string with Kraken's uppercase ``W`` warning prefix (#427)."""
    return isinstance(code, str) and code.startswith("W")


_UNSET: Any = object()


def raise_on_kraken_error(error_codes: list[str], *, result: Any = _UNSET) -> list[str]:
    """Raise a typed exception if ``error_codes`` holds any fatal entry.

    Only ``W``-prefixed entries are warnings (#427); everything else, including
    ``E`` codes, unknown prefixes and non-string entries, is fatal (fail closed).
    An ``error_codes`` value that is not a list (``None``, dict, str, ...) is fatal.

    Args:
        error_codes: The ``error`` field from a ``KrakenResponse`` envelope.
        result: Pass the envelope's ``result`` when the caller consumes it. A reply
            with no fatal error but a missing or ``None`` result then raises
            ``KrakenAPIError`` (warnings included in its codes) instead of reading
            as success. Omit it for endpoints whose result is not consumed.

    Returns:
        The warning strings (logged once at WARNING); empty when the list is empty.

    Raises:
        A typed exception from ``ERROR_CODE_MAPPING`` if the first fatal code
        is a known Kraken error.  ``KrakenAPIError`` if that code is unmapped,
        ``error_codes`` is not a list, or a required ``result`` is missing.

    Note:
        When multiple errors are present, the first *fatal* code (warnings are
        skipped) determines the exception type (matching Kraken's documented
        precedence).  All codes, warnings included, are preserved in the
        exception message or ``KrakenAPIError.error_codes``.
    """
    if not isinstance(error_codes, list):
        raise KrakenAPIError([f"malformed Kraken reply: error field is {error_codes!r}"])

    if not error_codes:
        if result is None:
            raise KrakenAPIError(["malformed Kraken reply: no result"])
        return []

    if all(_is_warning(code) for code in error_codes):
        if result is None:
            raise KrakenAPIError([*error_codes, "malformed Kraken reply: no result"])
        logger.warning("Kraken warnings: %s", error_codes)
        return list(error_codes)

    # Dispatch on the first fatal code so a leading warning does not mask a mapped error.
    first_code = next(code for code in error_codes if not _is_warning(code))
    exc_type = ERROR_CODE_MAPPING.get(first_code) if isinstance(first_code, str) else None
    message = first_code if len(error_codes) == 1 else str(error_codes)
    if exc_type is InvalidNonceError:
        raise InvalidNonceError(f"{message}: {_NONCE_GUIDANCE}")
    if exc_type is RateLimitError:
        raise RateLimitError(message, retry_after=_RETRY_AFTER_HINT.get(first_code, 5.0))
    if exc_type is not None:
        raise exc_type(message)

    raise KrakenAPIError(error_codes)


def raise_on_raw_reply(raw: Any) -> None:
    """Check a raw reply dict before parsing it (#427 r2).

    Raises the mapped typed error for any fatal ``error`` entry, and ``KrakenAPIError``
    for a non-list ``error``, a missing or ``None`` ``result``, or a non-dict reply, so
    a Pydantic ``ValidationError`` never masks the real Kraken error.
    """
    if not isinstance(raw, dict):
        raise KrakenAPIError([f"malformed Kraken reply: {type(raw).__name__}"])
    raise_on_kraken_error(raw.get("error", []), result=raw.get("result"))
