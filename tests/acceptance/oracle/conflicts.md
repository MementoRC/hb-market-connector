# Conflict register (documentation vs observed behaviour)

An entry exists when a stored doc quote and a recorded fixture disagree, or the
doc is silent where the connector must act. The owner decides; the decision becomes
an owner-decision row in decisions.md. status: candidate | open | decided | closed.

| id | doc quote id | observed fixture | description | owner decision | status |
|----|--------------|------------------|-------------|----------------|--------|
| C-001 | Q-KRK-ORDER-REFID-001 | (none yet) | #292: `refid` is documented only as "Referral order transaction ID that created this order". It does not say that a released conditional close order carries the entry's `refid`, yet the connector classifies released closes by `refid` or shared `userref`. The observed behaviour must be recorded as a fixture before any rule is written. | (none) | candidate |
| C-002 | Q-KRK-ADD-USERREF-003 | (none yet; private endpoint, cannot be recorded by tools/record_public.py) | The doc types `userref` as `integer`, `format: int32`, which includes negative values, but gives no statement about negative userrefs being accepted and echoed. The connector's linked-order codec relies on negative userrefs (its docstring cites a live check on 2026-11-18, not stored here). | (none) | candidate |
| C-003 | Q-KRK-WS1-BOOK-003 | kraken-depth-XBTUSD-10 (REST, bids descending from best bid) | The WebSocket v1 book doc says bid levels are "ascending from best bid" (snapshot `bs`), while best bids are the highest prices; the recorded REST Depth fixture lists bids descending from the best bid. The WS wording is ambiguous or wrong; P1 does not rely on level order inside a payload. | The doc wording is loose ("going away from the best bid"); the observed best-first bid order wins (2026-12-03, 1 min). No row encodes the ascending reading. | closed |

Phase 2 found no disagreement between the stored AssetPairs, Depth and Ticker fixtures and
the stored spec: field names, array shapes and `tick_size == 10**-pair_decimals` for both
recorded pairs are consistent.
