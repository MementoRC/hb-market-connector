"""T7 oracle rows of type ``property`` (invariants and metamorphic relations).

Inputs are the recorded fixtures (or sequences synthesised from them / from the documented
order model); expected values are relations or hand-written constants, never numbers taken
from the connector. The QueryOrders / QueryTrades shapes used by P2 and P3 are hand-written
(there is no private fixture); every field used is tied to a quote id in the row docstrings.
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


def _book_sequence() -> tuple[list[list[Any]], list[tuple[Decimal, Decimal]]]:
    """WS v1 book frames from the depth fixture, and the expected (best bid, best ask) after each.

    Frame layout per Q-KRK-WS1-BOOK-008/009: [channel_id, payload, pair, "book-<depth>"];
    snapshot payload {as, bs}, update payload {a, b}; a level is [price, volume, timestamp];
    volume 0 removes the level (Q-KRK-WS1-BOOK-004/005). The updates resize, remove the best
    level, insert a new best level and refill on each side, never crossing and never holding
    more than 10 levels per side.
    """
    raw = fixture("kraken-depth-XBTUSD-10", DEPTH_SHA)
    (book,) = raw["result"].values()
    asks = [[p, s, str(t)] for p, s, t in book["asks"]]
    bids = [[p, s, str(t)] for p, s, t in book["bids"]]
    tick = _tick()
    ts = "1796339300.000000"
    zero = "0.00000000"
    best_ask, best_bid = Decimal(asks[0][0]), Decimal(bids[0][0])
    second_ask, second_bid = Decimal(asks[1][0]), Decimal(bids[1][0])
    new_ask, new_bid = second_ask - tick, second_bid + tick
    assert second_bid < new_bid < new_ask < second_ask

    def frame(payload: dict[str, Any]) -> list[Any]:
        return [1, payload, "book-10", "XBT/USD"]

    frames = [
        frame({"as": asks, "bs": bids}),
        frame(
            {
                "a": [[asks[0][0], str(Decimal(asks[0][1]) * 2), ts]],
                "b": [[bids[0][0], str(Decimal(bids[0][1]) * 2), ts]],
            }
        ),
        frame({"a": [[asks[0][0], zero, ts]], "b": [[bids[0][0], zero, ts]]}),
        frame(
            {
                "a": [[asks[-1][0], zero, ts], [str(new_ask), "0.70000000", ts]],
                "b": [[bids[-1][0], zero, ts], [str(new_bid), "0.70000000", ts]],
            }
        ),
        frame(
            {
                "a": [[asks[-1][0], "0.30000000", ts]],
                "b": [[bids[-1][0], "0.30000000", ts]],
            }
        ),
    ]
    expected_best = [
        (best_bid, best_ask),
        (best_bid, best_ask),
        (second_bid, second_ask),
        (new_bid, new_ask),
        (new_bid, new_ask),
    ]
    return frames, expected_best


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


def _levels(raw: list[list[str]]) -> list[Level]:
    return [(Decimal(p), Decimal(s)) for p, s, _ in raw]


def _reference_states(frames: list[list[Any]]) -> list[BookState]:
    """The book after each frame by the documented rule: volume 0 removes a level, else sets it."""
    asks: dict[Decimal, Decimal] = {}
    bids: dict[Decimal, Decimal] = {}
    states: list[BookState] = []
    for _, payload, _, _ in frames:
        if "as" in payload or "bs" in payload:
            asks, bids = {}, {}
        _apply(asks, _levels(payload.get("as", payload.get("a", []))))
        _apply(bids, _levels(payload.get("bs", payload.get("b", []))))
        states.append((dict(asks), dict(bids)))
    return states


def test_p1_book_follows_documented_update_rule() -> None:
    """P1 | property | WS v1 book: Q-KRK-WS1-BOOK-001, -004, -005, -008, -009, -010, -011.

    Snapshot from fixture kraken-depth-XBTUSD-10 (sha256 0695661e...87b85), then deltas that
    resize, remove the best level, insert a new best level and refill on each side. After
    every frame: (1) best bid < best ask and the best levels equal the expected ones computed
    from the fixture; (2) the book rebuilt from the connector's emitted updates equals the
    reference book (volume 0 removes, otherwise sets); (3) replaying twice is identical.
    """
    for qid in (
        "Q-KRK-WS1-BOOK-001",
        "Q-KRK-WS1-BOOK-004",
        "Q-KRK-WS1-BOOK-005",
        "Q-KRK-WS1-BOOK-008",
        "Q-KRK-WS1-BOOK-009",
        "Q-KRK-WS1-BOOK-010",
        "Q-KRK-WS1-BOOK-011",
    ):
        quote(qid)
    frames, expected_best = _book_sequence()
    updates, states = _run_stream(frames)
    assert len(updates) == len(frames), "every frame must produce one update"
    for (asks, bids), (best_bid, best_ask) in zip(states, expected_best, strict=True):
        assert max(bids) < min(asks), "crossed book"
        assert (max(bids), min(asks)) == (best_bid, best_ask)
        assert len(asks) <= 10 and len(bids) <= 10
    assert states == _reference_states(frames)
    updates2, states2 = _run_stream(frames)
    assert states2 == states
    assert [(u.is_snapshot, u.asks, u.bids) for u in updates2] == [
        (u.is_snapshot, u.asks, u.bids) for u in updates
    ]


def _trade(price: str, vol: str, cost: str, order_txid: str = "OTX-1") -> dict[str, Any]:
    return {
        "ordertxid": order_txid,
        "pair": "XBTUSD",
        "time": 1700000000.5,
        "type": "buy",
        "ordertype": "limit",
        "price": price,
        "cost": cost,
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


def _tracked_order(
    initial: OrderState = OrderState.PENDING_CREATE,
) -> tuple[Any, InFlightOrder, _Venue]:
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
        initial_state=initial,
    )
    core.in_flight_orders["c1"] = order
    core._txid_to_cid["OTX-1"] = "c1"
    return core, order, venue


def _poll(core: Any) -> None:
    asyncio.run(core.update_order_status("c1"))


def test_p2_fill_volumes_and_quote_amounts_match_the_fills() -> None:
    """P2 | property | fills: Q-KRK-ORDER-VOL-001, -VOLEXEC-001, -TRADES-001, Q-KRK-TRADE-*.

    Hand-written, doc-shaped sequence: order vol 1 (Q-KRK-ORDER-VOL-001) filled by trades
    (ordertxid Q-KRK-TRADE-ORDERTXID-001, price Q-KRK-TRADE-PRICE-001, cost
    Q-KRK-TRADE-COST-001, vol Q-KRK-TRADE-VOL-001): 0.25 @ 100 (cost 25), 0.25 @ 101
    (25.25), 0.5 @ 102 (51). After every status poll (vol_exec per Q-KRK-ORDER-VOLEXEC-001,
    trade ids per Q-KRK-ORDER-TRADES-001) the booked base volume equals vol_exec and the
    cumulative fill volume, the booked quote amount equals the sum of price * vol computed
    in the test from the synthesised fills (no literal expectations), no fill exceeds the
    order volume, and a replayed poll never double-counts.
    """
    for qid in (
        "Q-KRK-ORDER-VOL-001",
        "Q-KRK-ORDER-VOLEXEC-001",
        "Q-KRK-ORDER-TRADES-001",
        "Q-KRK-TRADE-ORDERTXID-001",
        "Q-KRK-TRADE-PRICE-001",
        "Q-KRK-TRADE-COST-001",
        "Q-KRK-TRADE-VOL-001",
    ):
        quote(qid)
    core, order, venue = _tracked_order()
    synth = {
        "T1": (Decimal("100"), Decimal("0.25")),
        "T2": (Decimal("101"), Decimal("0.25")),
        "T3": (Decimal("102"), Decimal("0.5")),
    }  # trade id -> (price, vol); cost = price * vol
    venue.trades = {tid: _trade(str(p), str(v), str(p * v)) for tid, (p, v) in synth.items()}
    steps = [
        ("open", ["T1"]),
        ("open", ["T1", "T2"]),
        ("open", ["T1", "T2"]),  # replayed poll
        ("closed", ["T1", "T2", "T3"]),
    ]
    for status, trades in steps:
        expected_base = sum((synth[t][1] for t in trades), Decimal(0))
        expected_quote = sum((synth[t][0] * synth[t][1] for t in trades), Decimal(0))
        venue.orders["OTX-1"] = _order(status, str(expected_base), trades)
        _poll(core)
        fills = [f.fill_base_amount for f in order.order_fills.values()]
        assert order.executed_amount_base == expected_base
        assert sum(fills, Decimal(0)) == expected_base
        assert all(fill <= order.amount for fill in fills)
        assert order.executed_amount_quote == expected_quote
    assert order.is_filled


@pytest.mark.parametrize(
    "path",
    [["pending", "open", "closed"], ["pending", "open", "canceled"], ["open", "expired"]],
    ids=["pending-open-closed", "pending-open-canceled", "open-expired"],
)
def test_p3_status_transitions_follow_documented_order_model(path: list[str]) -> None:
    """P3 | property | order state machine: Q-KRK-ORDER-STATUS-001..005, OD-001, OD-003.

    Documented progression: pending (not yet on the book) -> open -> closed | canceled |
    expired (end states). A tracked order that was UNKNOWN (outcome not yet known) becomes
    PENDING_CREATE when Kraken reports ``pending`` (OD-001; open question OD-005) and OPEN
    on ``open``; it stays in flight until an end status, then finishes. A fully executed
    ``closed`` order is filled; a ``canceled`` order with nothing executed is done and not
    filled; ``expired`` is CANCELED (OD-003). An end state is absorbing (a later stale
    ``open`` cannot reopen it).
    """
    for qid in range(1, 6):
        quote(f"Q-KRK-ORDER-STATUS-00{qid}")
    start = OrderState.UNKNOWN if path[0] == "pending" else OrderState.PENDING_CREATE
    core, order, venue = _tracked_order(start)
    venue.trades = {"T1": _trade("100", "1", "100")}
    end_states = {"closed", "canceled", "expired"}
    for status in path:
        full = status == "closed"
        venue.orders["OTX-1"] = _order(status, "1" if full else "0", ["T1"] if full else [])
        _poll(core)
        if status not in end_states:
            assert "c1" in core.in_flight_orders
            expected = OrderState.OPEN if status == "open" else OrderState.PENDING_CREATE
            assert order.current_state is expected, f"after {status}: {order.current_state}"
    assert "c1" not in core.in_flight_orders
    assert order.is_done
    if path[-1] == "closed":
        assert order.is_filled
    else:
        assert not order.is_filled
        assert order.executed_amount_base == 0
    if path[-1] == "expired":
        assert order.current_state is OrderState.CANCELED  # OD-003
    final = order.current_state
    venue.orders["OTX-1"] = _order("open", "0", [])
    _poll(core)
    assert order.current_state is final, "end state must be absorbing"


@pytest.mark.parametrize(
    ("status", "expected"),
    [("pending", OrderState.PENDING_CREATE), ("open", OrderState.OPEN)],
    ids=["recovered-pending", "recovered-open"],
)
def test_p4_lost_add_order_recovery_follows_reported_status(
    status: str, expected: OrderState
) -> None:
    """P4 | property | lost-AddOrder recovery: Q-KRK-ORDER-STATUS-001, -002, OD-001, OD-005.

    A placed order whose AddOrder reply is lost (transport error) is tracked UNKNOWN without a
    txid. When the userref lookup finds it on Kraken, the recovered order takes the state of the
    reported status: ``pending`` gives PENDING_CREATE (OD-005), ``open`` gives OPEN. The
    userref comes from the request the connector actually sent; the real placement and
    recovery path is exercised, not a preassigned txid.
    """
    import copy

    import httpx

    quote("Q-KRK-ORDER-STATUS-001")
    quote("Q-KRK-ORDER-STATUS-002")
    pairs = fixture("kraken-assetpairs-XBTUSDETHUSD", ASSETPAIRS_SHA)
    found: dict[str, dict[str, Any]] = {}

    def respond(endpoint: str, _body: dict[str, Any]) -> dict[str, Any]:
        if endpoint == "asset_pairs":
            return copy.deepcopy(pairs)
        if endpoint == "add_order":
            raise httpx.ConnectError("reply lost")
        if endpoint == "open_orders":
            return {"error": [], "result": {"open": copy.deepcopy(found)}}
        if endpoint == "closed_orders":
            return {"error": [], "result": {"closed": {}, "count": 0}}
        raise AssertionError(f"unexpected endpoint {endpoint}")

    rest = FakeRest(respond)
    core = importlib.import_module(CORE_MOD).KrakenConnectorCore(
        make_gateway(rest), event_bus=EventBus(name="oracle-p4")
    )

    async def scenario() -> InFlightOrder:
        await core.update_trading_rules()
        cid = core.buy("BTC-USD", Decimal("0.001"), OrderType.LIMIT, Decimal("100"))
        await asyncio.gather(*list(core._tasks))
        order = core.in_flight_orders[cid]
        assert order.current_state is OrderState.UNKNOWN and order.exchange_order_id is None
        sent = rest.bodies("add_order")[0]
        found["OTX-LOST-1"] = {
            **_order(status, "0", []),
            "userref": sent["userref"],
            "vol": sent["volume"],
            "descr": {
                "pair": "XBTUSD",
                "type": sent["type"],
                "ordertype": sent["ordertype"],
                "price": sent["price"],
            },
        }
        await core._resolve_unknown_orders()
        return order

    order = asyncio.run(scenario())
    assert order.exchange_order_id == "OTX-LOST-1"
    assert order.current_state is expected, f"recovered {status}: {order.current_state}"
