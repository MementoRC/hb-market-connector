"""Kraken pair-name conversion: hb pair (``BTC-USD``) -> AssetPairs ``altname`` (``XBTUSD``).

Pure helpers plus the gateway's lazy, cached pair map. Kept free of hummingbot and
``hb_compat`` imports so the REST mixins can use it.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal, InvalidOperation
from typing import TYPE_CHECKING

from market_connector.exchanges.kraken.errors import (
    KrakenAPIError,
    KrakenOrderMinimumError,
    raise_on_raw_reply,
)
from market_connector.exchanges.kraken.schemas.rest import AssetPairInfo, KrakenResponse
from market_connector.exchanges.kraken.specs import KRAKEN_SYMBOL_MAPPER

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from market_connector.exchanges.kraken.mixins.protocols import HasRest

logger = logging.getLogger(__name__)

# Parsing context: traps InvalidOperation whatever the caller's ambient Decimal context is.
_STRICT_PARSE = Context(traps=[InvalidOperation])
_NON_FINITE = re.compile(r"(inf(inity)?|s?nan\d*)", re.IGNORECASE)


@dataclass(frozen=True)
class TradingRule:
    """Per-pair order limits derived from Kraken ``AssetPairs``."""

    trading_pair: str
    min_order_size: Decimal
    min_notional_size: Decimal
    amount_decimals: int
    price_increment: Decimal


def hb_pair_from_wsname(wsname: str) -> str | None:
    """``"XBT/USD"`` -> ``"BTC-USD"`` via the per-asset aliases; ``None`` if not ``BASE/QUOTE``."""
    parts = wsname.split("/")
    if len(parts) != 2 or not all(parts):  # noqa: PLR2004
        return None
    base, quote = (KRAKEN_SYMBOL_MAPPER.from_exchange_asset(p) for p in parts)
    return f"{base}-{quote}"


def build_pair_tables(
    asset_pairs: dict[str, AssetPairInfo],
) -> tuple[dict[str, TradingRule], dict[str, str]]:
    """Return ``(rules, wire_pairs)`` keyed by hummingbot pair; wire pair is the ``altname``.

    Entries without a usable ``wsname`` are skipped; for duplicates the first one wins.
    """
    rules: dict[str, TradingRule] = {}
    wire_pairs: dict[str, str] = {}
    for info in asset_pairs.values():
        hb_pair = hb_pair_from_wsname(info.wsname)
        if hb_pair is None or not info.altname:
            continue
        if hb_pair in wire_pairs:
            logger.debug("duplicate AssetPairs entry for %s (%s) ignored", hb_pair, info.altname)
            continue
        wire_pairs[hb_pair] = info.altname
        rule = _rule_from_info(hb_pair, info)
        if rule is not None:
            rules[hb_pair] = rule
    return rules, wire_pairs


def _strict_decimal(value: object) -> Decimal | None:
    """``Decimal(str(value))``, or ``None`` if it is not a number; independent of the ambient
    Decimal context (its ``InvalidOperation`` trap may be off, which would yield NaN)."""
    try:
        return Decimal(str(value).strip(), _STRICT_PARSE)
    except InvalidOperation:
        return None


def _rule_from_info(hb_pair: str, info: AssetPairInfo) -> TradingRule | None:
    """The rule for one ``AssetPairs`` entry; ``None`` (logged) if its numbers are unusable.

    One malformed or non-finite minimum must not abort the whole table build.
    """
    ordermin = _strict_decimal(info.ordermin)
    costmin = _strict_decimal(info.costmin)
    tick = _strict_decimal(info.tick_size) if info.tick_size else None
    if (
        ordermin is None
        or costmin is None
        or not ordermin.is_finite()
        or not costmin.is_finite()
        or ordermin < 0
        or costmin < 0
        or (info.tick_size and (tick is None or not tick.is_finite()))
    ):
        logger.warning(
            "AssetPairs entry %s (%s) has unusable ordermin/costmin/tick_size; skipped",
            hb_pair,
            info.altname,
        )
        return None
    return TradingRule(
        trading_pair=hb_pair,
        min_order_size=ordermin,
        min_notional_size=costmin,
        amount_decimals=info.lot_decimals,
        # Q-KRK-PAIR-TICKSIZE-001 (tests/acceptance/oracle/quotes.toml; source
        # https://docs.kraken.com/openapi/spot-rest.yaml): tick_size is the "Minimum
        # increment between valid price levels"; pair_decimals only when it is absent.
        price_increment=tick if tick is not None else Decimal(10) ** -info.pair_decimals,
    )


def execution_price(order: Mapping[str, object]) -> object | None:
    """The price an order executes at, for the cost check; ``None`` if it has none.

    ``price`` for ``limit``; ``price2`` for ``*-limit`` conditional types (their ``price`` is
    the trigger). Market-like types (market, stop-loss, take-profit, trailing-stop) have no
    execution price, so only ordermin applies to them.
    """
    ordertype = order.get("ordertype")
    if not isinstance(ordertype, str):  # e.g. an unhashable value: Kraken will reject it
        return None
    if ordertype in {"limit", "iceberg"}:  # iceberg's ``price`` is its limit price
        return order.get("price")
    if ordertype.endswith("-limit"):
        return order.get("price2")
    return None


def _is_relative_price(text: str) -> bool:
    """Kraken relative/offset price: leading ``+``, ``-`` or ``#``, or trailing ``%``."""
    return text.startswith(("+", "-", "#")) or text.endswith("%")


def _is_non_finite_text(text: str) -> bool:
    """``Infinity``/``NaN`` spelling, optionally signed or ``#``-prefixed."""
    return _NON_FINITE.fullmatch(text.lstrip("+-#")) is not None


def _fmt(value: Decimal) -> str:
    """Plain notation, but exponent form for extreme magnitudes (bounded message size)."""
    return f"{value:f}" if -40 < value.adjusted() < 40 else f"{value:e}"  # noqa: PLR2004


def _execution_price_value(index: int, price: object) -> Decimal | None:
    """The price to multiply by, or ``None`` when there is none to check.

    ``None`` for no price, a relative price (``+5``, ``#5%``) or text that is not a number
    (not ours to judge). Raises ``ValueError`` for NaN/Infinity, signed or not.
    """
    if price is None:
        return None
    text = str(price).strip()
    if _is_non_finite_text(text):
        raise ValueError(f"order {index}: price {price!r} is not a finite number")
    if _is_relative_price(text):
        return None
    px = _strict_decimal(text)
    return px if px is not None and px.is_finite() else None


def is_quote_volume(order: Mapping[str, object]) -> bool:
    """True when ``oflags`` has ``viqc``: the volume is in the quote currency."""
    flags = order.get("oflags")
    return isinstance(flags, str) and "viqc" in {f.strip() for f in flags.split(",")}


def check_order_minimums(
    owner: HasRest,
    pair: str,
    orders: Sequence[tuple[int, object, object]],
    quote_volume: Collection[int] = (),
) -> None:
    """Raise ``KrakenOrderMinimumError`` if an order is below the pair's ordermin/costmin.

    *orders* holds ``(index, volume, price)``; ``price`` is the execution price (see
    ``execution_price``), or ``None`` for orders without one (ordermin only). Relative
    prices skip the cost check. A zero volume (Kraken's margin close at the remaining
    size) is not checked. Indexes in *quote_volume* (``viqc``) have a quote-currency
    volume: it is compared with costmin, not ordermin, and gets no cost check. Does
    nothing, and makes no request, if no rule is known for *pair*.

    Raises:
        ValueError: A volume or price that is NaN or infinite (nothing is sent).
    """
    rules: dict[str, TradingRule] = getattr(owner, "_trading_rules", None) or {}
    rule = rules.get(pair)
    if rule is None and "/" in pair:  # wsname-style spelling, e.g. "BTC/USD"
        hb_pair = hb_pair_from_wsname(pair)
        rule = rules.get(hb_pair) if hb_pair else None
    if rule is None:
        return
    min_cost = _fmt(rule.min_notional_size)
    problems: list[str] = []
    for index, volume, price in orders:
        vol = _strict_decimal(volume)
        if vol is None:
            continue
        if not vol.is_finite():
            raise ValueError(f"order {index}: volume {volume!r} is not a finite number")
        px = _execution_price_value(index, price)  # also for a zero volume: never send NaN/Inf
        if vol.is_zero() and index not in quote_volume:
            continue  # volume 0 closes a margin position at its remaining size
        if index in quote_volume:
            if vol < rule.min_notional_size:
                problems.append(f"order {index}: quote volume {volume} < costmin {min_cost}")
            continue
        if vol < rule.min_order_size:
            problems.append(
                f"order {index}: volume {volume} < ordermin {_fmt(rule.min_order_size)}"
            )
            continue
        if px is None:
            continue
        # Exact product, whatever the caller's Decimal precision and exponent limits.
        digits = len(px.as_tuple().digits) + len(vol.as_tuple().digits)
        cost = Context(prec=digits + 1, Emin=MIN_EMIN, Emax=MAX_EMAX, traps=[]).multiply(px, vol)
        if cost < rule.min_notional_size:
            problems.append(
                f"order {index}: cost {_fmt(cost)} (price {price} * volume {volume})"
                f" < costmin {min_cost}"
            )
    if problems:
        raise KrakenOrderMinimumError(f"{pair} below Kraken minimum: " + "; ".join(problems))


def pair_names(owner: HasRest, wire_pair: str) -> frozenset[str]:
    """Names a Kraken order's ``descr.pair`` may use for *wire_pair* (altname + internal key).

    The internal key (``XXBTZUSD``) is known only once ``AssetPairs`` was loaded by
    ``resolve_wire_pair``; no request is made here.
    """
    internal: dict[str, str] = getattr(owner, "_wire_pair_internal", None) or {}
    names = {wire_pair.replace("/", "")}
    if wire_pair in internal:
        names.add(internal[wire_pair].replace("/", ""))
    return frozenset(names)


async def resolve_wire_pair(owner: HasRest, pair: str) -> str:
    """Kraken wire pair for *pair*.

    Native pairs (no dash) pass through. A dashed hb pair is looked up in the
    ``AssetPairs`` map, fetched once per *owner* and cached on it.

    Raises:
        ValueError: If a dashed pair is not in ``AssetPairs`` (nothing is guessed).
    """
    if "-" not in pair:
        return pair
    table = await _load_pair_tables(owner)
    try:
        return table[pair]
    except KeyError:
        raise ValueError(f"Unknown Kraken trading pair {pair!r}: not in AssetPairs") from None


async def internal_key_altnames(owner: HasRest) -> dict[str, str]:
    """AssetPairs internal key (``XXBTZUSD``) -> ``altname`` map, from the owner's cache."""
    await _load_pair_tables(owner)
    internal: dict[str, str] = owner._wire_pair_internal  # type: ignore[attr-defined]
    return {key: altname for altname, key in internal.items()}


async def _load_pair_tables(owner: HasRest) -> dict[str, str]:
    """Fetch ``AssetPairs`` once per *owner*; cache the wire-pair map and key tables on it."""
    table: dict[str, str] | None = getattr(owner, "_wire_pair_map", None)
    if table is None:
        lock: asyncio.Lock | None = getattr(owner, "_wire_pair_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            owner._wire_pair_lock = lock  # type: ignore[attr-defined]
        async with lock:
            table = getattr(owner, "_wire_pair_map", None)
            if table is None:
                ticket = begin_pair_fetch(owner)
                response = await owner._rest.request("asset_pairs")
                raise_on_raw_reply(response.raw)
                envelope = KrakenResponse[dict[str, AssetPairInfo]].model_validate(response.raw)
                pairs = require_pairs(envelope.result)
                table = store_pair_tables(owner, pairs, ticket)
    return table


def require_pairs(result: dict[str, AssetPairInfo] | None) -> dict[str, AssetPairInfo]:
    """Return a non-empty ``AssetPairs`` result; an empty one is a failed refresh (#440).

    Raises:
        KrakenAPIError: The reply carried no pairs (nothing may be published).
    """
    if not result:
        raise KrakenAPIError(["EAPI:Empty AssetPairs reply: no pairs returned"])
    return result


def begin_pair_fetch(owner: HasRest) -> int:
    """Take a monotonically increasing ticket just before an ``AssetPairs`` request."""
    ticket: int = getattr(owner, "_wire_pair_ticket", 0) + 1
    owner._wire_pair_ticket = ticket  # type: ignore[attr-defined]
    return ticket


def store_pair_tables(
    owner: HasRest, pairs: dict[str, AssetPairInfo], ticket: int | None = None
) -> dict[str, str]:
    """(Re)populate *owner*'s pair tables from one ``AssetPairs`` result; return the wire map.

    Shared by the lazy load and the ``get_asset_pairs`` refresh so both use one table.
    A response is not published when it is empty (a bad response must not wipe the last
    good rules, and an unset map stays unset so the next load retries), nor when a
    request started later has already published (``ticket`` older than the last one).
    """
    current: dict[str, str] | None = getattr(owner, "_wire_pair_map", None)
    if ticket is not None and ticket < getattr(owner, "_wire_pair_published", 0):
        return current if current is not None else {}
    # #440: an empty result is a failed refresh whatever the current state. A native-only
    # cache (map == {}) or a cold start (map is None) must not be wiped or marked published,
    # else an older valid response is blocked and _load_pair_tables never retries.
    if not pairs:
        logger.debug("AssetPairs refresh returned no pairs; previous rules were kept")
        return current if current is not None else {}
    rules, table = build_pair_tables(pairs)
    # Rules are reachable by hb pair, and by each entry's own native names (batch requests
    # send the altname, wsname or internal key such as ``XXBTZUSD``). Each entry keeps its
    # own rule: a missing wsname or a repeated hb pair must not drop it. hb keys win.
    native: dict[str, TradingRule] = {}
    for key, info in pairs.items():
        rule = _rule_from_info(hb_pair_from_wsname(info.wsname) or info.altname or key, info)
        if rule is None:
            continue
        for name in (key, info.altname, info.wsname):
            if name:
                native.setdefault(name, rule)
    # Published only after the build: a failure above must not discard an older valid refresh.
    if ticket is not None:
        owner._wire_pair_published = ticket  # type: ignore[attr-defined]
    owner._trading_rules = {**native, **rules}  # type: ignore[attr-defined]
    owner._wire_pair_internal = {  # type: ignore[attr-defined]
        info.altname: key for key, info in pairs.items() if info.altname
    }
    owner._wire_pair_map = table  # type: ignore[attr-defined]
    return table
