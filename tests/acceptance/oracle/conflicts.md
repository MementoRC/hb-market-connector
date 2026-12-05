# Conflict register (documentation vs observed behaviour)

An entry exists when a stored doc quote and a recorded fixture disagree, or the
doc is silent where the connector must act. The owner decides; the decision becomes
an owner-decision row in decisions.md. status: candidate | open | decided | closed.

| id | doc quote id | observed fixture | description | owner decision | status |
|----|--------------|------------------|-------------|----------------|--------|
| C-001 | Q-KRK-ORDER-REFID-001 | kraken_c001_c002_2026-12-05 (private, `steps[a_poll_open_orders].response.result.open["TXID-2"].refid` equals the entry txid) | #292: `refid` is documented only as "Referral order transaction ID that created this order". It does not say that a released conditional close order carries the entry's `refid`, yet the connector classifies released closes by `refid` or shared `userref`. Observed live 2026-12-05: the released close's `refid` is the entry txid; Kraken rejects `cl_ord_id` on a conditional close. | Keep `refid` (OD-006, 2026-12-05); `cl_ord_id` cannot identify a conditional close. Rows D4, D7. | decided |
| C-002 | Q-KRK-ADD-USERREF-003 | kraken_c001_c002_2026-12-05 (private, `steps[a_entry_query_orders]` and `steps[a_poll_open_orders]` echo `userref` -17 as int) | The doc types `userref` as `integer`, `format: int32`, which includes negative values, but gives no statement about negative userrefs being accepted and echoed. The connector's linked-order codec relies on negative userrefs. Observed live 2026-12-05: -17 accepted, echoed as int on the entry and inherited by the released close; `userref` and `cl_ord_id` are mutually exclusive. | Keep negative userrefs, with the caveat that they are undocumented (OD-007, 2026-12-05). Rows S4a, S4b, D5, D6. | decided |
| C-003 | Q-KRK-WS1-BOOK-003 | kraken-depth-XBTUSD-10 (REST, bids descending from best bid) | The WebSocket v1 book doc says bid levels are "ascending from best bid" (snapshot `bs`), while best bids are the highest prices; the recorded REST Depth fixture lists bids descending from the best bid. The WS wording is ambiguous or wrong; P1 does not rely on level order inside a payload. | The doc wording is loose ("going away from the best bid"); the observed best-first bid order wins (2026-12-03, 1 min). No row encodes the ascending reading. | closed |

Phase 2 found no disagreement between the stored AssetPairs, Depth and Ticker fixtures and
the stored spec: field names, array shapes and `tick_size == 10**-pair_decimals` for both
recorded pairs are consistent.
