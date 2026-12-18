"""Per-endpoint rate limit configuration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pydantic import BaseModel


@dataclass(frozen=True)
class Endpoint:
    """Declares a REST endpoint with its rate limit budget and optional typed response."""

    path: str
    method: str
    weight: int = 1
    limit: int = 10
    window: float = 1.0
    response_type: type[BaseModel] | None = None
    # False for calls that create or modify an order: the REST loop sends them once and
    # never retries (a lost reply may hide an accepted order).
    idempotent: bool = True
    # True for a signed call whose body is JSON even when the signer's default body format
    # is form-urlencoded (Kraken batch endpoints). ``data`` is serialised once to a JSON
    # string (Decimal as plain str, other non-JSON values raise TypeError) that is signed
    # and sent verbatim. A BODY_FIELD nonce is a top-level JSON integer only when the signer's
    # NonceSpec sets json_integer=True (Kraken); otherwise it stays the string the signer generated.
    json_body: bool = False
