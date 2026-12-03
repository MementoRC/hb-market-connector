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
oracle: specified | derived | property | owner-decision
id: T7-<area>-<nnn>
source: <quote id> | <fixture name> | <decision id> | <relation>
issue: #<n>
```

## Layout

- `sources/INDEX.toml`, `sources/files/`: stored doc copies (id, url, retrieved_utc, sha256, file)
- `quotes.toml`: quote ids (id, source, text, locator)
- `fixtures/`, `fixtures/INDEX.toml`: recorded public responses
- `conflicts.md`, `decisions.md`: registers
- `MANIFEST.sha256`: sha256 and relative path of every file here except itself

## Tools (stdlib only, run with `python -I`)

Network is used only by the two recorders; everything else is offline.

- `pixi run oracle-snapshot -- id=url ...` or `-- --toml pairs.toml`: store doc copies
- `pixi run oracle-record -- ticker --pair XBT/USD`: Kraken PUBLIC REST only
  (AssetPairs, Ticker, Depth). Refuses any `/0/private/` path; no auth headers.
- `pixi run oracle-manifest`: regenerate `MANIFEST.sha256` (run after any intended change)
- `pixi run oracle-verify`: fail on any mismatch, missing or extra file

TODO: public WebSocket v2 book recorder. Not included: the stdlib has no WebSocket
client, and adding a dependency or hand-rolling the protocol is out of scope for phase 1.
