"""Kraken-specific enum types."""

from collections.abc import Mapping
from enum import StrEnum

from data_type_primitives import OrderState


class _StrValue(StrEnum):
    """Base mixin: str(member) returns the value."""


class KrakenAPITier(_StrValue):
    """Kraken rate-limit tier profiles.

    Maps to the tier keys in ``KRAKEN_RATE_LIMIT_SPEC``.  Higher tiers have
    greater private and matching pool capacity.
    """

    STARTER = "STARTER"
    INTERMEDIATE = "INTERMEDIATE"
    PRO = "PRO"


class KrakenOrderState(_StrValue):
    """Kraken native order status strings.

    Returned by /0/private/OpenOrders, QueryOrders, etc.
    """

    PENDING = "pending"
    OPEN = "open"
    CLOSED = "closed"
    CANCELED = "canceled"
    EXPIRED = "expired"


# One status mapping for the order tracker and the leg lookup (OD-001, decisions.md).
# Q-KRK-ORDER-STATUS-001..005 (tests/acceptance/oracle/quotes.toml; source
# https://docs.kraken.com/openapi/spot-rest.yaml): "pending = order pending book entry".
KRAKEN_ORDER_STATE_MAP: Mapping[KrakenOrderState, OrderState] = {
    KrakenOrderState.PENDING: OrderState.PENDING_CREATE,
    KrakenOrderState.OPEN: OrderState.OPEN,
    KrakenOrderState.CLOSED: OrderState.FILLED,
    KrakenOrderState.CANCELED: OrderState.CANCELED,
    KrakenOrderState.EXPIRED: OrderState.CANCELED,
}
