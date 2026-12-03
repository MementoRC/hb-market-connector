"""T7 oracle rows of type ``property`` (invariants and metamorphic relations).

Inputs are the recorded fixtures (or sequences synthesised from them / from the documented
order model); expected values are relations, never numbers taken from the connector.
"""

from __future__ import annotations

import asyncio
import importlib
from decimal import Decimal
from typing import Any

import pytest
from data_type_primitives.common import OrderType, TradeType
from data_type_primitives.in_flight_order import InFlightOrder, OrderState

from market_connector.exchanges.kraken.mixins.subscriptions import _BookStream
from market_connector.hb_compat.event_bus import EventBus
from tests.acceptance.oracle.oracle_support import FakeRest, fixture, make_gateway, quote

pytestmark = pytest.mark.oracle

CORE_MOD = "market_connector.exchanges.kraken.hb_compat.kraken_connector_core"
ASSETPAIRS_SHA = "d8cda3a2d1c00acc8647e07501df7fd5a946870c0b792ae3666e53541421cdec"
DEPTH_SHA = "0695661e2d78c37fe86d98ecfd2820243c245c36163b4439b16dfc9007987b85"

Level = tuple[Decimal, Decimal]
BookState = tuple[dict[Decimal, Decimal], dict[Decimal, Decimal]]


def _tick() -> Decimal:
    raw = fixture("kraken-assetpairs-XBTUSDETHUSD", ASSETPAIRS_SHA)
    return Decimal(raw["result"]["XXBTZUSD"]["tick_size"])


def _book_frames() -> list[list[Any]]:
    """Kraken book snapshot frame from the depth fixture plus deltas derived from it.

    Deltas only resize, delete and re-add levels away from the spread, so no delta crosses
    the book; each keeps at most 10 levels per side.
    """
    raw = fixture("kraken-depth-XBTUSD-10", DEPTH_SHA)
    (book,) = raw["result"].values()
    asks = [[p, s, str(t)] for p, s, t in book["asks"]]
    bids = [[p, s, str(t)] for p, s, t in book["bids"]]
    tick = _tick()
    best_ask, best_bid = asks[0], bids[0]
    worst_ask = Decimal(asks[-1][0]) + tick
    worst_bid = Decimal(bids[-1][0]) - tick
    ts = "1796339300.000000"

    def frame(payload: dict[str, Any]) -> list[Any]:
        return [1, payload, "book-10", "XBT/USD"]

    return [
        frame({"as": asks, "bs": bids}),
        frame(
            {
                "a": [[best_ask[0], str(Decimal(best_ask[1]) * 2), ts]],
                "b": [[best_bid[0], str(Decimal(best_bid[1]) * 2), ts]],
            }
        ),
        frame({"a": [[best_ask[0], "0.00000000", ts]]}),
        frame({"a": [[str(worst_ask), "0.50000000", ts]]}),
        frame({"b": [[best_bid[0], "0.00000000", ts]]}),
        frame({"b": [[str(worst_bid), "0.50000000", ts]]}),
    ]


def _apply(side: dict[Decimal, Decimal], levels: list[Level]) -> None:
    for price, size in levels:
        if size == 0:
            side.pop(price, None)
        else:
            side[price] = size


def _run_stream(frames: list[list[Any]]) -> tuple[list[Any], list[BookState]]:
    """Feed ``frames`` to the connector's book stream; return its updates and, after each
    update, the book rebuilt from the emitted updates alone."""
    updates: list[Any] = []
    stream = _BookStream("XBT/USD", 10, lambda: 0, updates.append, lambda: None)
    for frame in frames:
        stream.on_frame(frame)
    asks: dict[Decimal, Decimal] = {}
    bids: dict[Decimal, Decimal] = {}
    states: list[BookState] = []
    for update in updates:
        if update.is_snapshot:
            asks.clear()
            bids.clear()
        _apply(asks, update.asks)
        _apply(bids, update.bids)
        states.append((dict(asks), dict(bids)))
    return updates, states


def _reference_states(frames: list[list[Any]]) -> list[BookState]:
    """The book after each frame by the plain rule: size 0 deletes a level, otherwise sets it."""
    asks: dict[Decimal, Decimal] = {}
    bids: dict[Decimal, Decimal] = {}
    states: list[BookState] = []
    for _, payload, _, _ in frames:
        if "as" in payload or "bs" in payload:
            asks, bids = {}, {}
        _apply(
            asks, [(Decimal(p), Decimal(s)) for p, s, _ in payload.get("as", payload.get("a", []))]
        )
        _apply(
            bids, [(Decimal(p), Decimal(s)) for p, s, _ in payload.get("bs", payload.get("b", []))]
        )
        states.append((dict(asks), dict(bids)))
    return states


def test_p1_book_never_crossed_and_replay_deterministic() -> None:
    """P1 | property | order book (snapshot from fixture kraken-depth-XBTUSD-10, then deltas).

    (1) After the snapshot and after every delta, best bid < best ask. (2) The book rebuilt
    from the connector's emitted updates equals the reference book after every frame.
    (3) Replaying the same snapshot and deltas twice gives identical updates and books.
    """
    frames = _book_frames()
    updates, states = _run_stream(frames)
    assert len(updates) == len(frames), "every frame must produce one update"
    for asks, bids in states:
        assert bids and asks
        assert max(bids) < min(asks), "crossed book"
    assert states == _reference_states(frames)
    updates2, states2 = _run_stream(frames)
    assert states2 == states
    assert [(u.is_snapshot, u.asks, u.bids) for u in updates2] == [
        (u.is_snapshot, u.asks, u.bids) for u in updates
    ]


def _trade(price: str, vol: str, order_txid: str = "OTX-1") -> dict[str, Any]:
    cost = Decimal(price) * Decimal(vol)
    return {
        "ordertxid": order_txid,
        "pair": "XBTUSD",
        "time": 1700000000.5,
        "type": "buy",
        "ordertype": "limit",
        "price": price,
        "cost": str(cost),
        "fee": "0",
        "vol": vol,
        "margin": "0",
    }


def _order(status: str, vol_exec: str, trades: list[str], vol: str = "1") -> dict[str, Any]:
    return {
        "status": status,
        "opentm": 1700000000.0,
        "vol": vol,
        "vol_exec": vol_exec,
        "cost": "0",
        "fee": "0",
        "price": "0",
        "trades": trades,
        "descr": {"pair": "XBTUSD", "type": "buy", "ordertype": "limit", "price": "100"},
    }


class _Venue:
    """Mutable QueryOrders / QueryTrades answers the scenarios steer."""

    def __init__(self) -> None:
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: dict[str, dict[str, Any]] = {}

    def respond(self, endpoint: str, body: dict[str, Any]) -> dict[str, Any]:
        ids = str(body.get("txid", "")).split(",")
        table = self.orders if endpoint == "query_orders" else self.trades
        assert endpoint in ("query_orders", "query_trades"), endpoint
        return {"error": [], "result": {i: table[i] for i in ids if i in table}}


def _tracked_order() -> tuple[Any, InFlightOrder, _Venue]:
    venue = _Venue()
    gateway = make_gateway(FakeRest(venue.respond))
    core = importlib.import_module(CORE_MOD).KrakenConnectorCore(
        gateway, event_bus=EventBus(name="oracle-property")
    )
    order = InFlightOrder(
        client_order_id="c1",
        trading_pair="BTC-USD",
        order_type=OrderType.LIMIT,
        trade_type=TradeType.BUY,
        amount=Decimal("1"),
        creation_timestamp=0.0,
        price=Decimal("100"),
        exchange_order_id="OTX-1",
        initial_state=OrderState.PENDING_CREATE,
    )
    core.in_flight_orders["c1"] = order
    core._txid_to_cid["OTX-1"] = "c1"
    return core, order, venue


def _poll(core: Any) -> None:
    asyncio.run(core.update_order_status("c1"))


def test_p2_fill_volumes_sum_to_vol_exec() -> None:
    """P2 | property | fills (synthesised sequence consistent with Q-KRK-ORDER-VOLEXEC-001).

    Order vol 1 filled by trades 0.25 + 0.25 + 0.5. After every status poll the booked
    volume equals the polled vol_exec and the sum of the booked fills, and no fill exceeds
    the order volume; replaying a poll never double-counts; the quote amount equals the sum
    of the fills' costs.
    """
    quote("Q-KRK-ORDER-VOLEXEC-001")
    core, order, venue = _tracked_order()
    venue.trades = {
        "T1": _trade("100", "0.25"),
        "T2": _trade("101", "0.25"),
        "T3": _trade("102", "0.5"),
    }
    steps = [
        ("open", "0.25", ["T1"]),
        ("open", "0.5", ["T1", "T2"]),
        ("open", "0.5", ["T1", "T2"]),  # replayed poll
        ("closed", "1", ["T1", "T2", "T3"]),
    ]
    for status, vol_exec, trades in steps:
        venue.orders["OTX-1"] = _order(status, vol_exec, trades)
        _poll(core)
        fills = [f.fill_base_amount for f in order.order_fills.values()]
        assert order.executed_amount_base == Decimal(vol_exec)
        assert sum(fills, Decimal(0)) == Decimal(vol_exec)
        assert all(fill <= order.amount for fill in fills)
        assert order.executed_amount_quote == sum(
            (f.fill_quote_amount for f in order.order_fills.values()), Decimal(0)
        )
    assert Decimal(0) < order.executed_amount_base <= order.amount
    assert order.current_state is OrderState.FILLED


@pytest.mark.parametrize(
    ("path", "final"),
    [
        (["pending", "open", "closed"], OrderState.FILLED),
        (["pending", "open", "canceled"], OrderState.CANCELED),
        (["open", "expired"], OrderState.CANCELED),
    ],
    ids=["pending-open-closed", "pending-open-canceled", "open-expired"],
)
def test_p3_status_transitions_follow_documented_order_model(
    path: list[str], final: OrderState
) -> None:
    """P3 | property | order state machine from Q-KRK-ORDER-STATUS-001..005.

    Documented progression: pending (not yet on the book) -> open -> closed | canceled |
    expired (end states). Along a documented path the tracked order stays in flight and
    non-terminal until the end status, then finishes; an end state is absorbing (a later
    stale ``open`` status cannot reopen it). A fully executed closed order is FILLED; a
    canceled or expired order with nothing executed is not.
    """
    for qid in range(1, 6):
        quote(f"Q-KRK-ORDER-STATUS-00{qid}")
    core, order, venue = _tracked_order()
    venue.trades = {"T1": _trade("100", "1")}
    end_states = {"closed", "canceled", "expired"}
    for status in path:
        done = status in end_states
        full = status == "closed"
        venue.orders["OTX-1"] = _order(status, "1" if full else "0", ["T1"] if full else [])
        _poll(core)
        if not done:
            assert "c1" in core.in_flight_orders
            assert order.current_state in {OrderState.PENDING_CREATE, OrderState.OPEN}
            assert order.current_state is (
                OrderState.OPEN if status == "open" else OrderState.PENDING_CREATE
            )
    assert "c1" not in core.in_flight_orders
    assert order.current_state is final
    venue.orders["OTX-1"] = _order("open", "0", [])
    _poll(core)
    assert order.current_state is final, "end state must be absorbing"
