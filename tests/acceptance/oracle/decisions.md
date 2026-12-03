# Owner-decision register

Product choices only, never exchange facts. Each row is a decision the owner made
once; rows that need it cite the decision id. Empty `decision` means undecided.

| id | question | options | decision | owner minutes | date |
|----|----------|---------|----------|---------------|------|
| OD-001 | Row S2c: a status `pending` ("order pending book entry") listed by OpenOrders is reported by the leg lookup (`leg_lookup._snapshot`) as OPEN, while the order tracker maps it to PENDING_CREATE. Which state must the leg lookup report? | (a) PENDING_CREATE, same as the tracker (row S2c stays as written); (b) OPEN is intended, because a leg snapshot has no pending notion (then S2c is rewritten to expect OPEN for pending) | | | |
| OD-002 | Row S4d: a caller-supplied `userref` outside int32 is sent to Kraken unchanged (2147483648 reaches the wire). Must the connector reject it before sending? | (a) reject locally with ValueError, nothing sent (row S4d stays as written); (b) leave validation to the exchange error (then S4d is dropped) | | | |
