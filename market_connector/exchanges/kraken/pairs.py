"""Kraken pair-name conversion: hb pair (``BTC-USD``) -> AssetPairs ``altname`` (``XBTUSD``).

Pure helpers plus the gateway's lazy, cached pair map. Kept free of hummingbot and
``hb_compat`` imports so the REST mixins can use it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation
from typing import TYPE_CHECKING

from market_connector.exchanges.kraken.errors import KrakenOrderMinimumError, raise_on_raw_reply
from market_connector.exchanges.kraken.schemas.rest import AssetPairInfo, KrakenResponse
from market_connector.exchanges.kraken.specs import KRAKEN_SYMBOL_MAPPER

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from market_connector.exchanges.kraken.mixins.protocols import HasRest

logger = logging.getLogger(__name__)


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
        rules[hb_pair] = TradingRule(
            trading_pair=hb_pair,
            min_order_size=Decimal(info.ordermin),
            min_notional_size=Decimal(info.costmin),
            amount_decimals=info.lot_decimals,
            # Q-KRK-PAIR-TICKSIZE-001 (tests/acceptance/oracle/quotes.toml; source
            # https://docs.kraken.com/openapi/spot-rest.yaml): tick_size is the "Minimum
            # increment between valid price levels"; pair_decimals only when it is absent.
            price_increment=(
                Decimal(info.tick_size) if info.tick_size else Decimal(10) ** -info.pair_decimals
            ),
        )
    return rules, wire_pairs


def execution_price(order: Mapping[str, object]) -> object | None:
    """The price an order executes at, for the cost check; ``None`` if it has none.

    ``price`` for ``limit``; ``price2`` for ``*-limit`` conditional types (their ``price`` is
    the trigger). Market-like types (market, stop-loss, take-profit, trailing-stop) have no
    execution price, so only ordermin applies to them.
    """
    ordertype = order.get("ordertype")
    if ordertype in {"limit", "iceberg"}:  # iceberg's ``price`` is its limit price
        return order.get("price")
    if isinstance(ordertype, str) and ordertype.endswith("-limit"):
        return order.get("price2")
    return None


def _is_relative_price(price: object) -> bool:
    """Kraken relative/offset price: leading ``+``, ``-`` or ``#``, or trailing ``%``."""
    text = str(price).strip()
    return text.startswith(("+", "-", "#")) or text.endswith("%")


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
    if rule is None:
        return
    problems: list[str] = []
    for index, volume, price in orders:
        try:
            vol = Decimal(str(volume))
        except InvalidOperation:
            continue
        if not vol.is_finite():
            raise ValueError(f"Batch order {index}: volume {volume!r} is not a finite number")
        if vol.is_zero():  # volume 0 closes a margin position at its remaining size
            continue
        if index in quote_volume:
            if vol < rule.min_notional_size:
                problems.append(
                    f"order {index}: quote volume {volume} < costmin {rule.min_notional_size:f}"
                )
            continue
        if vol < rule.min_order_size:
            problems.append(f"order {index}: volume {volume} < ordermin {rule.min_order_size:f}")
            continue
        if price is None:
            continue
        px: Decimal | None
        try:
            px = Decimal(str(price))
        except InvalidOperation:  # not a plain price: not ours to judge
            px = None
        if px is not None and not px.is_finite():  # before the relative shortcut: "-Infinity"
            raise ValueError(f"Batch order {index}: price {price!r} is not a finite number")
        if px is None or _is_relative_price(price):
            continue
        # Exact product: the caller's Decimal context precision must not round it up.
        digits = len(px.as_tuple().digits) + len(vol.as_tuple().digits)
        cost = Context(prec=digits + 1).multiply(px, vol)
        if cost < rule.min_notional_size:
            problems.append(
                f"order {index}: cost {cost:f} (price {price} * volume {volume})"
                f" < costmin {rule.min_notional_size:f}"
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
                pairs = envelope.result or {}
                table = store_pair_tables(owner, pairs, ticket)
    return table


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
    A response is not published when it is empty while a table already exists (a bad
    response must not wipe the last good mapping), nor when a request started later has
    already published (``ticket`` older than the last published one).
    """
    current: dict[str, str] | None = getattr(owner, "_wire_pair_map", None)
    if ticket is not None and ticket < getattr(owner, "_wire_pair_published", 0):
        return current if current is not None else {}
    if not pairs and current:
        return current
    if ticket is not None:
        owner._wire_pair_published = ticket  # type: ignore[attr-defined]
    rules, table = build_pair_tables(pairs)
    # Rules are reachable by hb pair, by wire name (batch requests send the altname) and by
    # the AssetPairs internal key (``XXBTZUSD``).
    by_altname = {table[hb]: rule for hb, rule in rules.items()}
    owner._trading_rules = {  # type: ignore[attr-defined]
        **{
            key: by_altname[info.altname]
            for key, info in pairs.items()
            if info.altname in by_altname
        },
        **by_altname,
        **rules,
    }
    owner._wire_pair_internal = {  # type: ignore[attr-defined]
        info.altname: key for key, info in pairs.items() if info.altname
    }
    owner._wire_pair_map = table  # type: ignore[attr-defined]
    return table
