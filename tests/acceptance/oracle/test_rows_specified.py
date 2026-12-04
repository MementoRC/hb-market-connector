"""T7 oracle rows of type ``specified``.

Source: the stored Kraken OpenAPI spec (sources/files/kraken-openapi-spot-rest.yaml,
https://docs.kraken.com/openapi/spot-rest.yaml). Each row names the quote ids it relies on;
the quote text is asserted to still be present in the stored file.
"""

from __future__ import annotations

import importlib
from decimal import Decimal
from typing import Any

import pytest

from market_connector.exchanges.kraken.mixins.orders import _order_fields
from market_connector.exchanges.kraken.schemas.enums import KrakenOrderState
from tests.acceptance.oracle.oracle_support import (
    FakeRest,
    backticked,
    enum_values,
    fixture,
    make_gateway,
    quote,
    replay,
    spec_block,
)

pytestmark = pytest.mark.oracle

CORE_MOD = "market_connector.exchanges.kraken.hb_compat.kraken_connector_core"
ASSETPAIRS_SHA = "d8cda3a2d1c00acc8647e07501df7fd5a946870c0b792ae3666e53541421cdec"
INT32_MIN, INT32_MAX = -(2**31), 2**31 - 1


def _doc_order_types() -> list[str]:
    block = spec_block(
        r"\n    ordertype:\n      description: \|\n        The execution model", r"\n      example:"
    )
    return enum_values(block)


def _price_roles() -> tuple[set[str], set[str], set[str]]:
    """(limit-price types, trigger-price types, price2 types) from the quotes."""
    limit = backticked(quote("Q-KRK-ADD-PRICE-001"))
    trigger = backticked(quote("Q-KRK-ADD-PRICE-002"))
    price2 = backticked(quote("Q-KRK-ADD-PRICE2-001"))
    return limit, trigger, price2


def _fields(ordertype: str, price: str, limit_price: str | None, *, pct: bool) -> dict[str, Any]:
    return _order_fields(
        ordertype,
        "buy",
        Decimal("1"),
        Decimal(price),
        None if limit_price is None else Decimal(limit_price),
        pct,
        None,
    )


def _supported(ordertype: str) -> bool:
    try:
        _fields(ordertype, "100", "99" if ordertype.endswith("-limit") else None, pct=False)
    except Exception:  # noqa: BLE001 - probing support, any rejection means unsupported
        return False
    return True


def _documented_priced_types() -> list[str]:
    limit, trigger, _ = _price_roles()
    return sorted((limit | trigger) & set(_doc_order_types()))


def test_s1a_add_order_price_price2_by_type() -> None:
    """S1a | specified | Q-KRK-ADD-PRICE-001, -002, Q-KRK-ADD-PRICE2-001.

    ``price`` is the limit price for limit orders and the trigger for the six conditional
    types; ``price2`` is present only for the three ``*-limit`` conditional types.
    Types the connector rejects outright (iceberg) are covered by README note "S1 scope".
    """
    limit_types, trigger_types, price2_types = _price_roles()
    checked = 0
    for ordertype in _documented_priced_types():
        if not _supported(ordertype):
            continue
        checked += 1
        has_price2 = ordertype in price2_types
        trailing = ordertype.startswith("trailing-stop")
        fields = _fields(
            ordertype, "5" if trailing else "90.5", "1" if has_price2 else None, pct=False
        )
        assert fields["ordertype"] == ordertype
        assert ("price2" in fields) == has_price2, f"{ordertype}: price2 presence"
        assert "price" in fields, f"{ordertype}: price missing"
        if ordertype in limit_types:
            assert Decimal(fields["price"]) == Decimal("90.5")
        if ordertype in trigger_types and not trailing:
            assert Decimal(fields["price"]) == Decimal("90.5"), f"{ordertype}: trigger price"
    assert checked >= 7, "fewer documented priced order types exercised than expected"


def test_s1b_trailing_stop_relative_prefixes() -> None:
    """S1b | specified | Q-KRK-ADD-PRICE-005, Q-KRK-ADD-PRICE2-002.

    Trailing stops: ``price`` must be relative with the ``+`` prefix; ``price2`` must carry a
    ``+`` or ``-`` prefix (offset from the trigger to the limit; +0 equals the trigger).
    """
    quote("Q-KRK-ADD-PRICE-005")
    quote("Q-KRK-ADD-PRICE2-002")
    stop = _fields("trailing-stop", "5", None, pct=False)
    assert stop["price"].startswith("+")
    assert "price2" not in stop
    for offset in ("1", "-1", "0"):
        limit = _fields("trailing-stop-limit", "5", offset, pct=False)
        assert limit["price"].startswith("+")
        assert limit["price2"][0] in "+-", f"price2 {limit['price2']!r} lacks +/- prefix"
        assert Decimal(limit["price2"]) == Decimal(offset)


def test_s1c_percent_suffix_and_relative_prefix() -> None:
    """S1c | specified | Q-KRK-ADD-PRICE-003, Q-KRK-ADD-PRICE-004, Q-KRK-ADD-PRICE-005.

    A relative-percentage price carries a relative prefix (``+``, ``-`` or ``#``) and the
    ``%`` suffix; trailing stops use ``+`` ... ``%`` for price and ``+``/``-`` ... ``%`` for price2.
    """
    quote("Q-KRK-ADD-PRICE-003")
    quote("Q-KRK-ADD-PRICE-004")
    _, trigger_types, price2_types = _price_roles()
    for ordertype in sorted(trigger_types & set(_doc_order_types())):
        if not _supported(ordertype):
            continue
        trailing = ordertype.startswith("trailing-stop")
        fields = _fields(ordertype, "2", "1" if ordertype in price2_types else None, pct=True)
        price = fields["price"]
        assert price.endswith("%"), f"{ordertype}: percent price lacks % suffix: {price!r}"
        assert price[0] in "+-#", f"{ordertype}: percent price lacks relative prefix: {price!r}"
        if trailing:
            assert price.startswith("+")
        if trailing and "price2" in fields:
            assert fields["price2"][0] in "+-"
            assert fields["price2"].endswith("%")


def _documented_statuses(schema_anchor: str) -> list[str]:
    block = spec_block(schema_anchor, r"\n        opentm:")
    return enum_values(block)


def test_s2a_documented_statuses_all_mapped() -> None:
    """S2a | specified | Q-KRK-ORDER-STATUS-001..005.

    Every status documented for OpenOrders/QueryOrders (schema ``open``) and ClosedOrders
    (schema ``closed``) is recognised by the connector and has a state mapping.
    """
    for qid in range(1, 6):
        quote(f"Q-KRK-ORDER-STATUS-00{qid}")
    open_values = _documented_statuses(r"\n    open:\n      title: OpenOrder")
    closed_values = _documented_statuses(r"\n    closed:\n      title: txid")
    assert set(open_values) == set(closed_values)
    core = importlib.import_module(CORE_MOD)
    for status in open_values:
        member = KrakenOrderState(status)  # raises on an unhandled documented value
        assert member in core.KRAKEN_ORDER_STATE_MAP, f"{status}: no state mapping"


def test_s2b_terminal_statuses_map_to_terminal_states() -> None:
    """S2b | specified | Q-KRK-ORDER-STATUS-003, -004, -005 (closed, canceled, expired).

    Documented end states (closed order, order canceled, order expired) must map to done
    states; ``pending`` and ``open`` must not.
    """
    core = importlib.import_module(CORE_MOD)
    done = {core.OrderState.FILLED, core.OrderState.CANCELED, core.OrderState.FAILED}
    state_map = core.KRAKEN_ORDER_STATE_MAP
    for status in ("closed", "canceled", "expired"):
        assert state_map[KrakenOrderState(status)] in done, f"{status} must be terminal"
    for status in ("pending", "open"):
        assert state_map[KrakenOrderState(status)] not in done, f"{status} must not be terminal"


def test_s2c_lookup_path_agrees_with_status_map() -> None:
    """S2c | specified | Q-KRK-ORDER-STATUS-001..005 | owner decision OD-001 (decisions.md).

    The leg-lookup snapshot (OpenOrders/ClosedOrders listing) must give each documented status
    the same state as the status map used by the order tracker (zero executed volume);
    in particular ``pending`` is PENDING_CREATE in both paths (OD-001).
    """
    from market_connector.exchanges.kraken.mixins.leg_lookup import _snapshot
    from market_connector.exchanges.kraken.schemas.rest import OrderInfo

    core = importlib.import_module(CORE_MOD)
    open_statuses = {"pending", "open"}
    for status in _documented_statuses(r"\n    open:\n      title: OpenOrder"):
        info = OrderInfo.model_validate(
            {"status": status, "descr": {"pair": "XBTUSD"}, "vol": "1", "vol_exec": "0"}
        )
        snap = _snapshot("TX", info, "tag", open_order=status in open_statuses)
        expected = core.KRAKEN_ORDER_STATE_MAP[KrakenOrderState(status)]
        assert snap.state == expected, f"{status}: lookup {snap.state} vs tracker {expected}"


def test_s3_closed_orders_do_not_use_deprecated_ofs() -> None:
    """S3 | specified | Q-KRK-CLOSED-OFS-001.

    The ClosedOrders ``ofs`` parameter is documented as deprecated; the connector's
    ClosedOrders requests (with and without filters) must not send it.
    """
    quote("Q-KRK-CLOSED-OFS-001")
    block = spec_block(r"title: Get Closed Orders Request Body", r"\n              with_cursor:")
    assert "ofs:" in block
    assert "deprecated: true" in block
    rest = replay({"closed_orders": {"error": [], "result": {"closed": {}, "count": 0}}})
    gateway = make_gateway(rest)

    import asyncio

    async def _run() -> None:
        await gateway.get_closed_orders()
        await gateway.get_closed_orders(7)
        await gateway.get_closed_orders(cl_ord_id="abc")

    asyncio.run(_run())
    bodies = rest.bodies("closed_orders")
    assert len(bodies) == 3
    assert all("ofs" not in body for body in bodies)


def test_s4a_userref_documented_as_int32() -> None:
    """S4a | specified | Q-KRK-ADD-USERREF-001, Q-KRK-ADD-USERREF-003 (document check)."""
    quote("Q-KRK-ADD-USERREF-001")
    quote("Q-KRK-ADD-USERREF-003")
    block = spec_block(
        r"\n        userref:\n          description: \|\n            This is an optional non-unique",  # noqa: E501
        r"\n        cl_ord_id:",
    )
    assert "type: integer" in block
    assert "format: int32" in block


def test_s4b_connector_generated_userrefs_are_int32() -> None:
    """S4b | specified | Q-KRK-ADD-USERREF-003 (int32: -2**31 .. 2**31-1).

    Userrefs the connector generates itself (linked-order codec at its bounds, the per-order
    counter including wrap-around) are all integers within int32.
    """
    from market_connector.exchanges.kraken.linked_order_codec import KrakenUserrefLinkCodec

    codec = KrakenUserrefLinkCodec()
    values = [
        codec.encode(group, leg)
        for group in (0, 1, codec.max_group_id)
        for leg in (0, 1, codec.LEG_INDEX_MAX)
    ]
    core_cls = importlib.import_module(CORE_MOD).KrakenConnectorCore
    from market_connector.hb_compat.event_bus import EventBus

    core = core_cls(make_gateway(replay({})), event_bus=EventBus(name="oracle-s4b"))
    for counter in (0, 1, INT32_MAX - 2, INT32_MAX - 1, INT32_MAX):
        core._userref_counter = counter
        for n in range(3):
            core._assign_userref(f"cid-{counter}-{n}")
    values += list(core._userrefs.values())
    assert values
    for value in values:
        assert type(value) is int
        assert INT32_MIN <= value <= INT32_MAX, f"userref {value} outside int32"
    with pytest.raises(ValueError):
        codec.encode(codec.max_group_id + 1, 0)  # must not wrap or clamp


def _place(rest: FakeRest, **kwargs: Any) -> Exception | None:
    import asyncio

    gateway = make_gateway(rest)

    async def _go() -> None:
        await gateway.place_order("XBTUSD", "limit", "buy", Decimal("1"), Decimal("1"), **kwargs)

    try:
        asyncio.run(_go())
    except Exception as exc:  # noqa: BLE001 - the row inspects what was raised
        return exc
    return None


def _add_order_rest() -> FakeRest:
    return replay({"add_order": {"error": [], "result": {"descr": {"order": "x"}, "txid": ["T1"]}}})


def test_s4c_userref_and_cl_ord_id_mutually_exclusive() -> None:
    """S4c | specified | Q-KRK-ADD-USERREF-002.

    Supplying both userref and cl_ord_id is rejected and nothing is sent.
    """
    quote("Q-KRK-ADD-USERREF-002")
    rest = _add_order_rest()
    error = _place(rest, userref=5, cl_ord_id="abc")
    assert isinstance(error, ValueError)
    assert rest.bodies("add_order") == []


def test_s4d_out_of_int32_userref_is_never_sent() -> None:
    """S4d | specified | Q-KRK-ADD-USERREF-003 | owner decision OD-002 (decisions.md).

    A userref outside the documented int32 range is rejected locally with ValueError
    before anything is sent (OD-002).
    """
    quote("Q-KRK-ADD-USERREF-003")
    for bad in (INT32_MAX + 1, INT32_MIN - 1):
        rest = _add_order_rest()
        error = _place(rest, userref=bad)
        assert isinstance(error, ValueError), f"userref {bad}: expected ValueError, got {error!r}"
        assert rest.bodies("add_order") == [], f"userref {bad} must not be sent"


def test_s5_price_increment_follows_tick_size() -> None:
    """S5 | specified | Q-KRK-PAIR-TICKSIZE-001 on fixture kraken-assetpairs-XBTUSDETHUSD.

    Input: the recorded AssetPairs fixture (sha256 d8cda3a2...cdec) with the XBTUSD
    ``tick_size`` changed to 0.5 (a doc-valid increment; ``pair_decimals`` stays 1).
    The tick size is the minimum increment between valid price levels, so the connector's
    price increment for that pair must be 0.5.
    """
    import asyncio
    import copy

    from market_connector.hb_compat.event_bus import EventBus

    quote("Q-KRK-PAIR-TICKSIZE-001")
    raw = copy.deepcopy(fixture("kraken-assetpairs-XBTUSDETHUSD", ASSETPAIRS_SHA))
    raw["result"]["XXBTZUSD"]["tick_size"] = "0.5"
    gateway = make_gateway(replay({"asset_pairs": raw}))
    core = importlib.import_module(CORE_MOD).KrakenConnectorCore(
        gateway, event_bus=EventBus(name="oracle-s5")
    )
    asyncio.run(core.update_trading_rules())
    hb_pair = next(p for p, wire in core._wire_pairs.items() if wire == "XBTUSD")
    assert core.trading_rules[hb_pair].min_price_increment == Decimal("0.5")
