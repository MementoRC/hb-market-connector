# Interactive Brokers Integration

**Status:** Stages 1–3 LANDED (framework, transport, market data); Stages 4–6 planned

## Architecture

This integration follows the TransportAwareGateway sub-protocol pattern.
It uses the `unified_transport` slot (one TCP socket carries both
request/response and streaming traffic) and `PassThroughSigner` for
process-managed authentication (IB Gateway holds the session).

See: `~/.claude/plans/2026-05-02-ib-framework-promotion-design.md` for the
full design rationale.

## Running with IB Gateway via Docker

The recommended deployment uses the `gnzsnz/ib-gateway` Docker image.
A minimal `docker-compose.yml`:

```yaml
services:
  ib-gateway:
    image: gnzsnz/ib-gateway:stable
    environment:
      TWS_USERID: ${IBKR_PAPER_USER}
      TWS_PASSWORD: ${IBKR_PAPER_PASSWORD}
      TRADING_MODE: paper
      VNC_SERVER_PASSWORD: ${VNC_PASSWORD}
    ports:
      - "127.0.0.1:4002:4002"
      - "127.0.0.1:5900:5900"
    restart: unless-stopped
```

## Account requirements

- IBKR Pro account (IBKR Lite has NO API access).
- Paper account: register a separate paper login from the IBKR client portal.
- 2FA: use the IBKR Mobile soft-token (TOTP) for headless automation.

## Read-only mode and READ_ONLY_API

- `IbConnectionSpec(readonly=True)` opens a read-only API session: the all-open-orders
  sync is skipped and `place_order`, `place_bracket`, `place_oca`, `cancel_order` and
  `cancel_all` and `what_if` raise `IbReadOnlyModeError` before any IB call (`what_if` is
  an order-API request, so a `READ_ONLY_API` Gateway never answers it).
- A Gateway run with `READ_ONLY_API=yes` does not answer the startup order sync, so a
  connect with `readonly=False` fails immediately (no retries) with `IbReadOnlyApiError`.
  Either disable `READ_ONLY_API` or connect with `readonly=True`.
- The live tests and `ib-gateway-compat` connect with `readonly=True` when `IB_READONLY` is
  `1`/`true`/`yes`/`on`; order-placing (`ib_orders`) tests are then skipped (#154).

## Client IDs and open-order visibility

- Use one stable, unique `client_id` per bot. Order ids come from ib_async's
  `nextValidId` per client, so two bots sharing a `client_id` will collide on
  order ids.
- `client_id=0` is the master client: it also binds orders placed manually in
  TWS (requires TWS "bind automatic orders" / `reqAutoOpenOrders`). Only one
  client can be 0 at a time.
- `fetch_all_open_orders` (default on) calls `reqAllOpenOrdersAsync` on every
  connect and reconnect, so orders from other clients (and, for client 0, TWS)
  appear in `open_orders()` read-only with `owned=False`. IB does not keep
  other clients' orders live-updated after that snapshot.
- `connect_timeout` (default 15 s; `None` or 0 = none) bounds the handshake and
  each startup sync request. `connect()` retries a timeout up to
  `connect_attempts` (default 3) times with backoff, then raises; other errors
  raise at once. A client-id clash (IB 326) surfaces as a timeout, so it is
  retried too.
- `cancel_order` refuses handles with `owned=False` (`ValueError`), and
  `cancel_all` cancels only orders owned by this client; it never issues a
  global cancel.
- Orders placed by a previous run under a different `client_id` are visible
  (`owned=False`) but cannot be cancelled by this bot: IB only lets the
  originating client cancel an order, so keep one stable `client_id` per bot.
- For a `client_id=0` bot, `cancel_all` will skip manual TWS orders (clientId 0
  with orderId <= 0); cancel them explicitly with `cancel_order` if intended.
- `cancel_all` attempts every owned order and raises `CancelAllError` (an
  `ExceptionGroup` carrying `.cancelled`) if any cancel fails.
- `sync_open_orders(timeout)` is an on-demand refresh from all API clients and manual
  TWS orders, the same request as the connect-time sync but it raises instead of logging:
  `OpenOrdersSyncTimeoutError` after `timeout` seconds, `OpenOrdersSyncError` on any other
  failure. Afterwards `get_open_orders()` includes other clients' orders (`owned=False`) and
  manual TWS orders (`manual=True`). Those are a snapshot that IB does not live-update, and
  `cancel_all` skips both (it cancels only this client's own orders).
- `what_if(ref, order)` previews an order's margin, equity-with-loan and
  commission impact (`IbWhatIfResult`, exact `Decimal`, `None` when IB leaves a
  value unset) without placing anything. It raises `WhatIfTimeoutError` after
  `IbConnectionSpec.what_if_timeout` seconds (default 10).
- `get_pnl()` and `get_position_pnl(ref)` return one-shot PnL snapshots
  (`IbPnL` / `IbPositionPnL`, exact `Decimal`; `None` when IB leaves a value
  unset, zero is a real value) for the resolved account. Each call subscribes
  (`reqPnL` / `reqPnLSingle`), takes the first answer and cancels; concurrent
  calls for the same account/position share one request. They raise
  `PnlTimeoutError` after `IbConnectionSpec.pnl_timeout` seconds (default 10).
  `subscribe_pnl(callback)` and `subscribe_position_pnl(ref, callback)` stream
  every update to the callback and return a `SubscriptionHandle`. There is one
  IB request per account/position, shared by all subscribers and snapshots; it
  is cancelled when the last one leaves. While a stream is active, snapshots
  return its latest value (or wait for the first) instead of requesting again.
  Streams survive reconnects and error 1101 (re-issued) and are released by
  `disconnect()`; closing a handle afterwards is a no-op.
  The first IB answer can be stale (seen: daily_pnl 0.0, then -2.0872 a second
  later); for a settled daily figure take a second reading. `get_position_pnl` for a
  contract with no position still answers (position 0, `unrealized_pnl`/`value`
  `None`); it does not time out.
- `place_bracket(ref, entry, take_profit, stop_loss)` and `place_oca(ref, orders,
  oca_type=OcaType.CANCEL_WITH_BLOCK)` place linked orders (`IbBracket` /
  `IbOcaGroup` of handles). If any leg is rejected or does not acknowledge, every
  other leg not known to be rejected (including an unacknowledged one) is cancelled.
  A rejection then raises `LinkedOrderRejectedError` (`.handles`, `.cancel_errors` for
  any failed rollback cancel); any other failure (e.g. the status timeout) re-raises
  the original error.
  Live paper finding: manually cancelling ONE member of an OCA group makes IB cancel
  ALL members (code 202 per leg), so the other handles also end `CANCELLED` and a
  later `cancel_all()` finds nothing.
- `place_order(ref, order, options=IbOrderOptions(adaptive_priority=AdaptivePriority.NORMAL))`
  opts a single order into IB's Adaptive algo (`Patient`/`Normal`/`Urgent`). Off by
  default; only valid for SMART-routed STK MARKET/LIMIT orders (anything else raises
  `ValueError` before any IB call). `what_if(..., options=...)` previews the same
  order. Bracket and OCA orders do not take options yet.

## Fractional shares (STK)

Order quantities are sent to IB exactly as given (no rounding, no local
`sizeIncrement` check). IB decides per account and order type whether a fractional
size is accepted. When IB refuses, `place_order` and the other placement calls raise
`OrderRejectedError` with `error_code`, `message` (IB's text) and `quantity` (the
submitted size as a plain string, e.g. `"1.5"`). The exact set of refusal codes and a
local size-increment check are pending a live survey (#182).

## Account summary and fill history

- `managed_accounts()` returns the accounts the Gateway session is logged into. It raises
  `ManagedAccountsUnavailableError` when IB reports none. Use it to verify that the configured
  account is paper (`DU...`) before trading.
- `get_account_summary(currency=None)` returns an `IbAccountSummary` (`net_liquidation`,
  `gross_position_value`, `total_cash_value`, exact `Decimal`). `None` selects `"BASE"`, the
  account's base currency; a named code is upper-cased. A figure IB did not report is `None`, never 0.
- `get_fills(since)` returns `[(FillEvent, FeeEvent | None)]`, oldest first. `since` must be
  timezone-aware. It publishes nothing to the fill/fee topics and does not touch live de-duplication.
- IB returns executions for roughly the last 7 days (current day only on some setups); an earlier
  `since` returns fewer fills. The fee is `None` for a fill whose commission report has not arrived yet.
- `ExecutionFilter.time` formats confirmed on the 2026-11-30 live paper probe (ib_async 2.1.0, #338):
  IB honours both `YYYYMMDD HH:MM:SS` and `YYYYMMDD-HH:MM:SS`. The space form was interpreted as
  UTC, but the Gateway container TZ is likely UTC, so verify the TZ before relying on the space
  form. Probe: `scripts/ib_probe_312.py` (`--flatten` offsets the net filled qty after `--place`).

## Per-leg fills (LegFill)

- `subscribe_leg_fills(callback)` pushes a `LegFill` per execution: `cumulative_filled` is the
  execution's `cumQty`, `last_price` its price, `fill_id` its `execId`. It emits only when the
  cumulative strictly increases per `client_order_id`, so corrections, `get_fills` and reconnect
  replays emit nothing new. Sync or async callbacks; errors are logged and swallowed. A slow
  async callback gets the newest pending fill per `client_order_id` (intermediate `fill_id`s may
  be skipped; the cumulative supersedes them).
- Late subscribers receive the latest `LegFill` for every tracked leg (not only the tags they
  trade) on the next loop iteration after `subscribe_leg_fills` returns (#331), provided an asyncio
  loop is running at that call (otherwise the replay is skipped and not retried); earlier
  intermediate fills for a leg are not replayed. Fills are recorded from `start()` (or from the
  first subscribe, if earlier) until `stop()`, and the ledger is kept across a restart; fills
  outside that window are not replayed unless the transport re-emits them. The ledger holds 4096
  legs; when full, the leg whose latest accepted fill is oldest is evicted and is no longer
  replayed (`get_leg` is the catch-up; its observed-cumulative cache is also capped at 4096 keys,
  so for a very old completed order that reports `filled=0` the snapshot can understate the fill).
- `client_order_id` is the link tag, not the numeric orderId. It comes from `Execution.orderRef`,
  else the tag recorded at placement (by orderId, then by permId). Untagged orders never emit.
  `get_leg` / `list_open_legs` snapshots carry the same tag as `client_order_id` whenever the
  `orderRef` is a valid link tag (open and completed orders; #335); otherwise `str(orderId)`.
  `order_handle_for_tag(tag)` resolves a tag to the open order's `OrderHandle` (or `None`).
- Attribution of legs placed by a previous process: verified by the #319 live paper-Gateway
  probe (2026-11-26). `orderRef` and `permId` survive a client reconnect, a read from a different
  clientId, and a Gateway restart, on completed orders and executions.
  Probe: `scripts/ib_probe_312.py` (evidence in #319).
- `get_leg` / `list_open_legs` snapshot `filled = max(orderStatus.filled, observed cumQty)`: the
  transport keeps the highest `Execution.cumQty` per permId and per orderRef (live and
  reconcile). When that reaches the order's `totalQuantity` the state is FILLED whatever the
  venue status (completed orders can report `filled=0`, Cancelled/Inactive; #326, #312). Nothing
  is synthesized when no execution was observed.

## Auction orders (MOC/LOC, MOO/LOO)

STK only, MARKET or LIMIT only:

- Opening (MOO/LOO): set `HBOrder(time_in_force=TimeInForce.OPG, ...)`; sent as tif `OPG`.
- Closing (MOC/LOC): pass `options=IbOrderOptions(auction="close")`; MARKET becomes
  `MOC`, LIMIT becomes `LOC` (keeps `lmtPrice`).
- `ValueError` before any IB call (`place_order` and `what_if`) for: non-STK contract,
  other order types, `outside_rth`, OPG together with `auction`, or `auction` with
  `adaptive_priority`.
- No local cut-off: IB rejects late orders (`OrderRejectedError`); NYSE MOC cut-off is
  about 15:50 ET.
- Bracket and OCA do not support auction orders.

## Gateway compatibility matrix

After each Gateway upgrade, record what the new build negotiates against the pinned
ib_async:

```bash
IB_GATEWAY_HOST=127.0.0.1 IB_GATEWAY_PORT=14002 pixi run ib-gateway-compat --channel stable --gateway-build <x.y>
```

The task connects to a paper Gateway, reads the negotiated server version, runs the
read-only live suite and upserts one row (same channel and build replaces its row).
The read-only suite places no orders. Use `--dry-run` to print the row only.

Build auto-detection: set `IB_GATEWAY_CONTAINER=market-connector-ib-gateway-1` (the
gnzsnz/ib-gateway container) or pass `--container`, and `--gateway-build` can be omitted.
Precedence: `--gateway-build` > `IB_GATEWAY_BUILD` > detection from the container >
`unknown`. Only `IB_GATEWAY_VERSION` is read from the container env (it also holds
credentials, which are never printed).

Markers: `ib_gateway` gates every live test; `ib_orders` additionally marks live tests
that place, modify or cancel orders on the paper account. `pixi run test-ib-gateway`
runs `ib_gateway and not ib_orders`.

Latest channel: to record the `latest` Gateway build, put `IBKR_PAPER_LATEST_USER` /
`IBKR_PAPER_LATEST_PASSWORD` (a different paper username from the stable one) in your
local `.env` next to the compose file, then run:

```bash
docker compose -f ib-gateway-compose.yml --profile latest up -d ib-gateway-latest
IB_READONLY=1 IB_GATEWAY_HOST=127.0.0.1 IB_GATEWAY_PORT=14003 IB_GATEWAY_CONTAINER=market-connector-ib-gateway-latest pixi run ib-gateway-compat --channel latest
docker compose -f ib-gateway-compose.yml --profile latest stop ib-gateway-latest
```

The `ib-gateway-latest` service is off by default (compose profile `latest`) and runs with
`READ_ONLY_API=yes`. The compat run connects read-only via `IB_READONLY=1` (`ib_orders` tests are
skipped) and runs only the read-only suite (no orders). A different account (e.g. an
IRA-linked paper account) may have different permissions and market-data sharing, so a
latest-vs-stable difference should first be checked on the same account.

<!-- ib-compat-matrix:start -->
| Date | Channel | Gateway build | Server version | ib_async max | At ceiling | Read-only suite | Commit |
|---|---|---|---|---|---|---|---|
| 2026-11-05 | stable | 10.50.1f | 226 | 226 | yes | 8 passed, 2 skipped | 7567740 |
| 2026-10-30 | latest | 10.51.1e | 226 | 226 | yes | 6 passed, 4 skipped | e660a56 |
| 2026-10-29 | latest | 10.51.1e | 178 | 178 | yes | 6 passed, 4 skipped | 4f95635 |
| 2026-10-28 | stable | 10.50.1f | 178 | 178 | yes | 9 passed, 1 skipped | eff6e53 |
<!-- ib-compat-matrix:end -->

2026-10-30 latest row: ib_async 3.0 (next-protobuf preview, not yet on PyPI) with IB_READONLY; skips: what-if (read-only), crypto quotes (no permission, IB 10090), L2 depth (no permission).

2026-11-05 stable row: ib_async 3.0.0 (next-protobuf preview, not yet on PyPI) with IB_READONLY; skips: what-if (read-only), L2 depth (no permission at the time; L2 later confirmed live on 3.0 via BX TotalView, #179). The `ib_orders` suite on 3.0 against the writable stable Gateway: 5 passed. The commit column predates development; re-run at the release commit when the #157 pin bump lands.

## Stage roadmap

| Stage | Scope | Status |
|---|---|---|
| 1 | Framework promotion + connector skeleton | ✅ LANDED (#25) |
| 2 | Transport + orders + contract resolver | ✅ LANDED (#26) |
| 3 | Market data + subscriptions mixins | ✅ LANDED (merged) |
| 4 | Accounts (balances, positions, what-if, PnL snapshots, bracket/OCA) | ✅ LANDED |
| 5 | Non-STOCK contracts + subscription multiplexing | Planned |
| 6 | Reconnection / hardening / production polish | Planned |

## Running tests

```bash
# Unit tests (default, no IB Gateway needed)
pixi run test market_connector/exchanges/interactive_brokers/

# Integration tests (requires running IB Gateway)
pixi run -e default pytest -m ib_gateway --no-cov tests/
```

Live tests are gated on `IB_GATEWAY_HOST` and skip when it is unset:

- `IB_GATEWAY_HOST` — Gateway host (default `127.0.0.1` once the gate is enabled).
- `IB_GATEWAY_PORT` — Gateway API port (default `4002`, the paper port).

```bash
IB_GATEWAY_HOST=127.0.0.1 IB_GATEWAY_PORT=4012 pixi run -e default pytest -m ib_gateway --no-cov tests/
```

The `test` task appends `tests/`, so a path argument does not restrict the run. For a single live module, use `pixi run -e default pytest -m ib_gateway --no-cov <file>` instead.

`tests/exchanges/interactive_brokers/test_integration_asset_classes_57.py` is a read-only live check of contract resolution for one stock, crypto, forex and futures contract (default `IB_CLIENT_ID=957`).

Live-port guard: the tests fail before connecting if `IB_GATEWAY_PORT` is a known
live-trading default (4001 IB Gateway live, 7496 TWS live). The guard cannot detect
a live Gateway on a non-default port, so always point `IB_GATEWAY_PORT` at a paper
Gateway.

If 4002 is occupied locally, map the Gateway to another host port and set
`IB_GATEWAY_PORT` accordingly. For gnzsnz/ib-gateway the paper API is relayed on
container port 4004, so e.g. `ports: ["127.0.0.1:4012:4004"]` with
`IB_GATEWAY_PORT=4012`.
