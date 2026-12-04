# Owner-decision register

Product choices only, never exchange facts. Each row is a decision the owner made
once; rows that need it cite the decision id. Empty `decision` means undecided.

| id | question | options | decision | owner minutes | date |
|----|----------|---------|----------|---------------|------|
| OD-001 | Row S2c: a status `pending` ("order pending book entry") listed by OpenOrders is reported by the leg lookup (`leg_lookup._snapshot`) as OPEN, while the order tracker maps it to PENDING_CREATE. Which state must the leg lookup report? | (a) PENDING_CREATE, same as the tracker (row S2c stays as written); (b) OPEN is intended, because a leg snapshot has no pending notion (then S2c is rewritten to expect OPEN for pending) | (a): `pending` maps to PENDING_CREATE in both the leg-lookup and tracker paths; row S2c stands as written | 1 | 2026-12-03 |
| OD-002 | Row S4d: a caller-supplied `userref` outside int32 is sent to Kraken unchanged (2147483648 reaches the wire). Must the connector reject it before sending? | (a) reject locally with ValueError, nothing sent (row S4d stays as written); (b) leave validation to the exchange error (then S4d is dropped) | (a): a userref outside the documented int32 range is rejected locally with ValueError before anything is sent; row S4d (tightened to require ValueError and no request) | 1 | 2026-12-03 |
| OD-003 | Rows S2b, S2c, P3: which tracked state does Kraken status `expired` ("order expired") map to? | (a) CANCELED; (b) a separate expired state or FAILED | (a): `expired` maps to CANCELED | 1 | 2026-12-03 |
| OD-005 | Row P3 (pending paths): the tracker receives status `pending` for an order it holds as UNKNOWN (outcome of AddOrder not yet known) and currently leaves it UNKNOWN. Must it become PENDING_CREATE? | (a) yes, adopt PENDING_CREATE (row P3 stays as written); (b) no, UNKNOWN is also an unresolved state and may stay until `open` or an end status (then P3 starts the pending paths from PENDING_CREATE and the pending step is dropped as unobservable) | | | |
| OD-004 | Row S4b: what happens when a linked-order userref group id is above the codec maximum? | (a) raise ValueError (no wrap, no clamp); (b) wrap or clamp into range | (a): raises ValueError, never wraps or clamps | 1 | 2026-12-03 |
