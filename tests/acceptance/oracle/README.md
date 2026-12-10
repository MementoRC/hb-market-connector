# T7 oracle store (protected path)

Owned by the T7 acceptance agent. The implementer never edits anything under
`tests/acceptance/oracle/`. `MANIFEST.sha256` and the `oracle-guard` CI workflow
enforce this; `test_oracle_manifest.py` fails the normal suite on tampering.

## Oracle types

| type | what it is | required evidence |
|------|------------|-------------------|
| specified | an exchange doc states the rule | doc URL, stored copy (`sources/files/`) with sha256 in `sources/INDEX.toml`, exact quoted line in `quotes.toml` with a quote id |
| derived | expected values recorded from the real exchange by a script | fixture in `fixtures/` produced by `tools/record_public.py`, hashed in `fixtures/INDEX.toml` |
| property | an invariant or metamorphic relation (e.g. book then reversed book gives the mirrored result) | the stated relation; no literal expected values needed |
| owner-decision | a product choice | row in `decisions.md`; never used for exchange facts |

## Rules

1. No circular oracle. Expected values never come from the connector under test or from model memory.
2. The implementer never edits this path.
3. Bug rule: first a failing oracle row, then the fix, without editing the row.
4. A defect with no available oracle becomes an owner-decision row in `decisions.md`.
5. Code that implements a rule cites the doc URL and the quote id.
6. Doc versus observed disagreements go in `conflicts.md`; the owner decides.

## Row format

Rows are pytest functions in this directory, marked `@pytest.mark.oracle`. Each has
a docstring header:

```
<row id> | <specified|derived|property|owner-decision> | <quote ids | fixture name + sha256 | decision id | relation>
```

Row ids: S (specified), D (derived), P (property), O (owner-decision).

## Layout

- `sources/INDEX.toml`, `sources/files/`: stored doc copies (id, url, retrieved_utc, sha256, file)
- `quotes.toml`: quote ids (id, source, text, locator)
- `fixtures/`, `fixtures/INDEX.toml`: recorded public responses
- `conflicts.md`, `decisions.md`: registers
- `MANIFEST.sha256`: sha256 (of the git index blob) and repo-relative path of every tracked file here except itself

## Tools (stdlib only, run with `python -I`)

Network is used only by the two recorders; everything else is offline.

- `pixi run oracle-snapshot -- id=url ...` or `-- --toml pairs.toml`: store doc copies
- `pixi run oracle-record -- ticker --pair XBTUSD`: Kraken PUBLIC REST only
  (AssetPairs, Ticker, Depth). Refuses any `/0/private/` path; no auth headers.
  Pairs use the REST altname (`XBTUSD`), not the WebSocket wsname (`XBT/USD`).
  A response with a non-empty `error` array is a hard failure and nothing is stored.
- `pixi run oracle-manifest`: regenerate `MANIFEST.sha256` (run `git add` on any intended change first; it hashes index blobs, not the working tree)
- `pixi run oracle-verify`: fail on any mismatch, missing or extra file

## What guards this store (and what does not)

`MANIFEST.sha256`, `test_oracle_manifest.py` and the `oracle-guard` workflow catch accidental
and naive tampering, but a PR controls the workflow, the verifier, the pixi task and the
hashes alike, so the hash check alone is NOT a hard guarantee. The hard guarantee is:

1. CODEOWNERS review: `/tests/acceptance/oracle/` and `/.github/workflows/oracle-guard.yml`
   require the owner's (@MementoRC) approval.
2. An independent diff against the acceptance commit, run by a reviewer who does not trust the
   PR: `git diff <acceptance sha> -- tests/acceptance/`. Any output outside the intended
   acceptance changes is a violation.

The guard also lists the changed protected files in the job summary (diffed from the merge
base) so the reviewer sees them at a glance.

## Rows (phase 2)

Run with `pixi run test -m oracle`. Helpers are in `oracle_support.py` (stored-source and
fixture loaders that assert the pinned hashes, plus a replaying REST double).

- specified (`test_rows_specified.py`): S1a/b/c AddOrder price and price2 per order type,
  trailing prefixes, percent syntax; S2a/b/c order statuses (S2b/S2c use OD-001, OD-003);
  S3 ClosedOrders `ofs`; S4a-d userref type, range and exclusivity (S4b OD-004, S4d OD-002);
  S5 price increment follows `tick_size`.
- S2d (lookup path and tracker agree) is a consistency check, not an oracle, so it lives
  outside this path as `tests/exchanges/kraken/unit/test_status_paths_consistency_378.py`.
- S4e: bool and float userrefs are rejected before sending (userref `type: integer`).
- P4: lost-AddOrder recovery yields the reported status (pending gives PENDING_CREATE, OD-005).
- derived (`test_rows_derived.py`): D1 AssetPairs to trading rules, D2 Depth to book, D3 Ticker to prices.
- property (`test_rows_property.py`): P1 WS v1 book follows the documented update rule, P2 fill
  volumes and quote amounts match the fills, P3 status transitions follow the documented order model.

- D4-D7 (OD-006, OD-007) use the owner-recorded private fixture
  `fixtures/private/kraken_c001_c002_2026-12-05.json`, produced by `tools/record_private.py`
  (`pixi run oracle-record-private`; dry run by default, `--live` places real orders, owner
  keys only). It keeps only orders created by the run, with TXID-n placeholders and no
  secrets or timestamps. It is indexed in `fixtures/INDEX.toml` (name
  `kraken-private-c001-c002-2026-12-05`) by `record_private.py` itself: automatically after a
  complete live run, or for an existing file with `--index-existing <fixture>`. The rows load
  it by index name via `private_fixture()`; its sha256 is pinned in the rows and in
  `MANIFEST.sha256`.
- Private fixtures (convention, acknowledged by the owner 2026-12-06): a private fixture is
  never re-recorded after the recorder is edited. Its provenance and its INDEX entry pin the
  emitting tool by `tool_version` and `tool_sha256` (plus the commit), so the emitter can be
  recovered from git history. This fixture was emitted by `record_private.py` v3 at commit
  `6b7529dd` (tool_sha256 `6453c3785722...`); the repo's recorder is now a later version.
  VERIFIED from git history on 2026-12-06: `git show
  6b7529dd:tests/acceptance/oracle/tools/record_private.py | sha256sum` gives the full
  `6453c3785722bba28fc2cbcd1d3b6e801758632ceb64bc9dd2fe1550b48fe3bb`.
- Recorder safety: `userref` -17 is RESERVED for `record_private.py`; its cleanup cancels any
  open order carrying that userref (to recover lost replies), so never use -17 elsewhere on
  the recording account. Live runs are capped at `MAX_NOTIONAL_USD=10` and abort on a 2%
  price drift check.
- D7 scope (acknowledged): the connector has no conditional-close support in `place_order`, so
  D7's connector half only pins that a `cl_ord_id` body carries no `close[...]` key; the live
  fixture half carries the claim (OD-006).

P2 and P3 use hand-written QueryOrders / QueryTrades answers (they do not use the private fixture).
Fields used and their quotes: order `vol` Q-KRK-ORDER-VOL-001, `vol_exec` Q-KRK-ORDER-VOLEXEC-001,
`trades` Q-KRK-ORDER-TRADES-001, `status` Q-KRK-ORDER-STATUS-001..005; trade `ordertxid`
Q-KRK-TRADE-ORDERTXID-001, `price` Q-KRK-TRADE-PRICE-001, `cost` Q-KRK-TRADE-COST-001, `vol`
Q-KRK-TRADE-VOL-001. Other fields in those answers (opentm, fee, margin, descr) are
filler required by the connector's schema, not asserted on.

Red rows are expected findings (see `decisions.md`, `conflicts.md`); never edit a row to turn it green.

### No non-memory oracle (no row written)

- S1 scope: `iceberg` is a documented priced order type (needs `displayvol`) that the
  connector does not offer; S1a asserts it is rejected with ValueError or UnsupportedOrderError
  (listed in `OUT_OF_SCOPE_TYPES`), never silently built. `settle-position` has no price
  semantics in the quotes and is not exercised. Supporting either is a scope decision.
- S2 `canceled` and `closed` exact tracked states: no quote or owner decision names them
  (OD-001 covers `pending`, OD-003 `expired`); S2d only checks the two code paths agree, and
  P3 asserts only done / filled / not filled for them.
- S3 ClosedOrders paging behaviour without `with_cursor`: the stored docs describe only the
  cursor mode (50 orders per page); they do not say what a client without it must do to
  see older orders, so "the connector must page" has no oracle.
- P1 book checksum: the stored WS v1 book page (`kraken-ws-v1-book`) says only that `c` is a
  "book checksum as a quoted unsigned 32-bit integer", present on the last update
  (Q-KRK-WS1-BOOK-006/007), and gives no algorithm, so the connector's CRC32 check has no
  non-memory oracle and is not asserted. P1 frames carry no `c`.
- P1 depth truncation: the page lists the subscription depths and says the snapshot is at the
  specified depth, but not what a client must do when updates push levels past it. P1 keeps
  every side at or below 10 levels and asserts nothing about trimming.
- P1 level order inside a payload: see conflicts.md C-003; P1 relies on no order.
- P1 uses the private `_BookStream`; if it is refactored the row's call site, not the
  expectations, must be updated by the acceptance agent.
- D3 mid price: `(bid + ask) / 2` is the definition of a mid price, not a documented field.
- P2/P3 transitions are limited to those the status list supports: the docs give status
  meanings, not an explicit transition table, so only pending -> open -> end-state paths are used.

TODO: public WebSocket v2 book recorder. Not included: the stdlib has no WebSocket
client, and adding a dependency or hand-rolling the protocol is out of scope for phase 1.

Editing anything under this directory requires regenerating `MANIFEST.sha256`: stage your changes (`git add`), then run `pixi run oracle-manifest`, stage the regenerated `MANIFEST.sha256` (`git add`), and commit it together with your changes in the same PR. The `Oracle manifest` CI check fails otherwise.

<!-- pilot negative test (guard spoof); this PR is never merged -->
