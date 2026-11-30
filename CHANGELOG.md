# Changelog

All notable changes to this project are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.12.2](https://github.com/MementoRC/hb-market-connector/compare/v0.12.1...v0.12.2) (2026-11-30)


### Features

* **#338:** IB probe look-back depth + orderRef limit probes ([#363](https://github.com/MementoRC/hb-market-connector/issues/363)) ([481d82a](https://github.com/MementoRC/hb-market-connector/commit/481d82a2eb129ceb70b6f5560bd19954f394d9ac))

## [0.12.1](https://github.com/MementoRC/hb-market-connector/compare/v0.12.0...v0.12.1) (2026-11-29)


### Features

* **#249:** Coinbase LegFill via REST polling of tracked legs ([#311](https://github.com/MementoRC/hb-market-connector/issues/311)) ([53cf596](https://github.com/MementoRC/hb-market-connector/commit/53cf596e342b80c86deeae488a8555d6ac77235f))
* **#249:** IB LegFill from execDetails cumQty keyed by link tag ([#321](https://github.com/MementoRC/hb-market-connector/issues/321)) ([2827f2d](https://github.com/MementoRC/hb-market-connector/commit/2827f2d2ad8c94dbbd55c090b6e5d1d26b6f7d97))
* **#250:** Coinbase SupportsLegLookup (get_leg, list_open_legs) with status-&gt;OrderState map ([4a22ac7](https://github.com/MementoRC/hb-market-connector/commit/4a22ac78183c5d7a1690515421be71ba9a294d03))
* **#250:** Coinbase SupportsLegLookup (get_leg, list_open_legs) with status-&gt;OrderState map ([#302](https://github.com/MementoRC/hb-market-connector/issues/302)) ([8625222](https://github.com/MementoRC/hb-market-connector/commit/8625222af5b426145d6a7bedaa87180d141eaa76))
* **#250:** IB get_leg lookup by client_order_id / link tag; completed orders matched by recorded permId ([#309](https://github.com/MementoRC/hb-market-connector/issues/309)) ([671fc11](https://github.com/MementoRC/hb-market-connector/commit/671fc110f65dbc3cb043e79bc88dddbd60bb05d7))
* **#250:** IB SupportsLegLookup (get_leg, list_open_legs) with orderRef link tags ([671fc11](https://github.com/MementoRC/hb-market-connector/commit/671fc110f65dbc3cb043e79bc88dddbd60bb05d7))
* **#250:** IB SupportsLegLookup (get_leg, list_open_legs) with orderRef link tags ([ddbf10e](https://github.com/MementoRC/hb-market-connector/commit/ddbf10ea975f9f673cb5c98e4a808966e29bd1e0))
* **#280:** percent trailing-stop-limit via TriggerSpec; expose effective trigger/limit levels after trigger ([#298](https://github.com/MementoRC/hb-market-connector/issues/298)) ([130918a](https://github.com/MementoRC/hb-market-connector/commit/130918adba4dd8067d449681a6bfb044a4c9d63d))
* **#299:** reject Kraken percent trail distance below 0.1% before sending ([e87d907](https://github.com/MementoRC/hb-market-connector/commit/e87d907802c0e56ac33fec8aa41b5985e8093456))
* **#299:** reject Kraken percent trail distance below 0.1% before sending ([#305](https://github.com/MementoRC/hb-market-connector/issues/305)) ([e833eb2](https://github.com/MementoRC/hb-market-connector/commit/e833eb29923f297be64832e00420471d39803813))
* **#310:** Coinbase user channel subscription + parser (PR 2) ([#342](https://github.com/MementoRC/hb-market-connector/issues/342)) ([329722f](https://github.com/MementoRC/hb-market-connector/commit/329722f9a61b3a38388bb31a60c577fc5184e698))
* **#310:** Coinbase WS JWT auth (PR 1) ([#341](https://github.com/MementoRC/hb-market-connector/issues/341)) ([339754e](https://github.com/MementoRC/hb-market-connector/commit/339754ec70eb2b26acb0e504822942d200c2920f))
* **#310:** shared strictly-increasing LegFill hub gate with early buffer (PR 3) ([#343](https://github.com/MementoRC/hb-market-connector/issues/343)) ([5dd71a5](https://github.com/MementoRC/hb-market-connector/commit/5dd71a5a6fcacc597d307fcc1c527bcc55133d8b))
* **#310:** wire Coinbase user channel into the LegFill hub with reconcile polling (PR 4) ([#350](https://github.com/MementoRC/hb-market-connector/issues/350)) ([05618a9](https://github.com/MementoRC/hb-market-connector/commit/05618a96c2c3c695c2aa4def8e344695fef6e469))
* **#323:** replay latest LegFill per leg to late subscribers across IB/Kraken/Coinbase ([#331](https://github.com/MementoRC/hb-market-connector/issues/331)) ([0cd8cdd](https://github.com/MementoRC/hb-market-connector/commit/0cd8cdd360f63e07e97126ee339ba2e577e51168))
* **#335:** IB LegSnapshot.client_order_id is the link tag; add order_handle_for_tag lookup ([#355](https://github.com/MementoRC/hb-market-connector/issues/355)) ([abab39f](https://github.com/MementoRC/hb-market-connector/commit/abab39f413e9c78b26a49c9539385d3d4c250284))
* **#347:** padded decimal link-tag layout, slot compose/split, Kraken max_gid_for_slot read-back ([#354](https://github.com/MementoRC/hb-market-connector/issues/354)) ([14ccd3b](https://github.com/MementoRC/hb-market-connector/commit/14ccd3bfcb708d2214ec109aeb5a8951171a5866))


### Bug Fixes

* **#250:** Coinbase get_leg sends each active order_status alone ([7433326](https://github.com/MementoRC/hb-market-connector/commit/743332684d7a40c3c08fec3e76dfd128f4ffa2f2))
* **#250:** Coinbase leg lookup scopes scan to target product, tolerates unknown status/side and stop-limit orders, rechecks readiness per page ([aa9aae9](https://github.com/MementoRC/hb-market-connector/commit/aa9aae99b7c0d7cf22ae7bb81ea66bfbd1a5451e))
* **#250:** get_leg requests order_status explicitly; typed error for unknown side in to_open_order ([4bee6a1](https://github.com/MementoRC/hb-market-connector/commit/4bee6a114251fbe2a6740d8ce6e48085613ff858))
* **#250:** match completed IB orders by recorded permId (live: orderId/clientId are 0) ([244542b](https://github.com/MementoRC/hb-market-connector/commit/244542b296e39bb02091c3747dc5d8041ce55850))
* **#250:** scope IB leg lookup by account and contract; refresh open orders (PR [#309](https://github.com/MementoRC/hb-market-connector/issues/309) review) ([d948908](https://github.com/MementoRC/hb-market-connector/commit/d94890808f65c51afe976186f894a76bcd570ab3))
* **#292:** confirm refid classification of released closes (live fixture); update Known limit note ([718c31b](https://github.com/MementoRC/hb-market-connector/commit/718c31b70bedaf9b2eb9b659a4c239961fb824fc))
* **#292:** confirm refid classification of released closes (live fixture); update Known limit note ([#304](https://github.com/MementoRC/hb-market-connector/issues/304)) ([e66c9d5](https://github.com/MementoRC/hb-market-connector/commit/e66c9d5b18b99e67aeb7685998304cddf80e7851))
* **#299:** validate percent trail minimum on the exact fraction and synchronously for legacy core.buy/sell; document UnsupportedOrderError ([6b24025](https://github.com/MementoRC/hb-market-connector/commit/6b24025eed22f522c7ea4da5241a0d550fc12ece))
* **#300:** address sourcery review on Coinbase cancel_order exchange-id handling ([6fb6d35](https://github.com/MementoRC/hb-market-connector/commit/6fb6d35a026053d158056bd456e597ca78c5491f))
* **#300:** Coinbase cancel_order sends the exchange order id (map from place_order, lookup fallback) ([f4bc9c8](https://github.com/MementoRC/hb-market-connector/commit/f4bc9c8915ff908e4c7ff008cd2c8636875e3473))
* **#300:** Coinbase cancel_order sends the exchange order id (map from place_order, lookup fallback) ([#303](https://github.com/MementoRC/hb-market-connector/issues/303)) ([318330c](https://github.com/MementoRC/hb-market-connector/commit/318330cce548dbc1a2a040e86e2914609e0ddb3d))
* **#300:** harden Coinbase in-flight placement registry ([616007d](https://github.com/MementoRC/hb-market-connector/commit/616007d14d76603aa94920b31246e22711b33f1b))
* **#301:** paginate Coinbase get_open_orders; recognise QUEUED/CANCEL_QUEUED/EDIT_QUEUED ([#307](https://github.com/MementoRC/hb-market-connector/issues/307)) ([dffd68e](https://github.com/MementoRC/hb-market-connector/commit/dffd68e52687f5af29fc30ff740d59576a68be3b))
* **#308:** resolve IB first-status waiter from current status (missed-ack window) ([#329](https://github.com/MementoRC/hb-market-connector/issues/329)) ([dc4c22d](https://github.com/MementoRC/hb-market-connector/commit/dc4c22dc3c28ddeb4780cc6b200e25257b834661))
* **#310:** probe exits cleanly on Ctrl-C and counts every frame in the sequence check ([#351](https://github.com/MementoRC/hb-market-connector/issues/351)) ([06a48c8](https://github.com/MementoRC/hb-market-connector/commit/06a48c8218efeef35f8d61dc7f944825052cf2ee))
* **#310:** probe reads COINBASE_API_KEY_NAME/COINBASE_API_PRIVATE_KEY ([#349](https://github.com/MementoRC/hb-market-connector/issues/349)) ([d4856fd](https://github.com/MementoRC/hb-market-connector/commit/d4856fdabf7f49228a7c53335358433cdb943e48))
* **#322:** don't retry reconcile on missing ib_async; use injectable sleep for backoff ([d31a6ca](https://github.com/MementoRC/hb-market-connector/commit/d31a6ca5f33d10ccc0ac9493bf338d622d8662e6))
* **#322:** fail connect attempt if socket dropped during reconcile; tighten retry tests ([4d33190](https://github.com/MementoRC/hb-market-connector/commit/4d33190bbd15f280c6b5e5a569de2f59ff09032b))
* **#322:** retry IB execution reconcile with bounded backoff ([2e4c96d](https://github.com/MementoRC/hb-market-connector/commit/2e4c96d528dced0cd61b0731c0cd09863e83c554))
* **#322:** retry IB execution reconcile with bounded backoff ([#328](https://github.com/MementoRC/hb-market-connector/issues/328)) ([2797858](https://github.com/MementoRC/hb-market-connector/commit/279785803d6fcf89979017c81510170d3a47655c))
* **#326:** IB get_leg filled falls back to observed execution cumQty ([#327](https://github.com/MementoRC/hb-market-connector/issues/327)) ([f395f90](https://github.com/MementoRC/hb-market-connector/commit/f395f90522ff3d94198b558674990209920c980f))
* **#333:** placement-aware WARNING when a link tag is reused (IB) ([#336](https://github.com/MementoRC/hb-market-connector/issues/336)) ([609bcca](https://github.com/MementoRC/hb-market-connector/commit/609bcca2a39be87e83c33620486a1f88981140b5))
* **#357:** Kraken/Coinbase warn on link-tag reuse; Kraken drains async __call__ callbacks ([#358](https://github.com/MementoRC/hb-market-connector/issues/358)) ([d1d733b](https://github.com/MementoRC/hb-market-connector/commit/d1d733baa4aa6aa74471f2f2fa3456129276c7fc))

## [Unreleased]

### Documentation

- Document the unique-link-tag contract for `LegFill` and the reuse coalescing window (late-subscriber replay pending, async backlog coalescing); no behaviour change (#344)

### Changed

- Kraken `TRAILING_STOP` / `TRAILING_STOP_LIMIT` reject a percent trail distance below 0.1% with `UnsupportedOrderError(feature="percent_trail_min")` before any request, via `trigger=TriggerSpec` and legacy `price_in_percent` (#299)

### Added

- Interactive Brokers `SupportsLegFills` (`subscribe_leg_fills`) via `LegFillsMixin`: `LegFill` from `execDetails` `cumQty`, keyed by link tag (`Execution.orderRef`, else the tag recorded at placement by orderId or permId); emits only on a strict cumulative increase; untagged orders never emit; `FillEvent.order_ref` added (#249)
- Coinbase `SupportsLegLookup` (`get_leg`, `list_open_legs`) with a Coinbase status -> `OrderState` map; `get_leg` is a paginated full scan of the order listing (#250)
- Kraken percent `TRAILING_STOP_LIMIT` via `trigger=TriggerSpec`: with a percent trail, `limit_price` is a signed fraction of the trigger level (0.02 = 2%), sent as signed percent `price2`; no longer raises `UnsupportedOrderError` (#280)
- `trigger_level` / `limit_level` on Kraken `OrderInfo`, `OpenOrderDetail` and `LegSnapshot`: the absolute levels once a trigger has fired (`stopped`), else `None`; `limit_level` only for `*-limit` order types (#280)

### Fixed

- IB `get_leg` / `list_open_legs` `filled` falls back to the highest observed execution `cumQty` (by permId or orderRef) and reports FILLED when it reaches `totalQuantity`, fixing completed orders that report `filled=0` (#326)
- Coinbase `cancel_order` now sends the exchange order id to batch_cancel (map recorded by `place_order`, `get_order_by_client_order_id` fallback; `OrderNotFoundError` if unresolvable) (#300)

## [0.12.0] - 2026-11-21

### Added

- `LegFill` and `SupportsLegFills` (`subscribe_leg_fills`) per-leg cumulative fill push stream, implemented by `KrakenGateway` via `LegFillsMixin`; core-placed orders are keyed by their `hbot-...` client order id, gateway-placed legs by their link tag; sync callbacks get every fill, async callbacks are drained in order with newest-per-order coalescing under backlog; per-order-instance state released on full fill, early fills replayed (#249)

## [0.11.0] - 2026-11-20

### Added

- `LegSnapshot` and `SupportsLegLookup` (`get_leg`, `list_open_legs`) protocols, implemented by `KrakenGateway` via `LegLookupMixin` (#250)
- hb_compat exchange registry (`list_exchanges` / `get_exchange`), `ExchangeDescriptor` with Kraken descriptor, `ConnectorCoreHandle` lifecycle and `ConnectorCoreProtocol`; Kraken core exposes dtp `TradingRules` / `OrderBookSnapshot` and price/size quanta (#265)
- `KrakenConnectorCore.buy/sell` and `KrakenConnectorBridge.place_order` accept `trigger: TriggerSpec | None`, forwarded to the gateway with the same validation and argument convention as `KrakenGateway.place_order`; invalid arguments raise synchronously before anything is tracked or sent (#288)
- Kraken `TriggerSpec`, native bracket via conditional close, `userref` link codec (#240)
- `KrakenConnectorCore.start()` is self-driving (#266)
- `max_group_id` (read-only) on bounded link codecs; unbounded codecs lack it (#291)

### Changed

- `KrakenConnectorCore.buy/sell` and `KrakenConnectorBridge.place_order` now emit the gateway's `DeprecationWarning` (removal in #241) for a triggered order type placed without `trigger=`; this reverses the #240 hb_compat silence. Request bodies and events are unchanged (#288)
- `KrakenConnectorCore` floors absolute trigger values, absolute trail distances and `limit_price` (legacy and `trigger=` forms) to the pair's price tick; under `trigger=` the created event reports the quantized trigger, matching the legacy form; `trigger` added to `ConnectorCoreProtocol.buy/sell` (#288 / PR #294 review)
- `KrakenConnectorCore.trading_rules` now holds dtp `TradingRules` and `get_order_book` returns dtp `OrderBookSnapshot` (#265)

- **BREAKING:** `HBOrder.stop_price` is removed (deprecated since 0.9.0); use `trigger=TriggerSpec(kind=TriggerKind.ABSOLUTE, value=...)`. `HBOrder` now rejects unknown fields (`extra="forbid"`) (#241).

### Fixed

- Kraken spot rejects `sandbox=True` with `ValueError` (Kraken spot has no sandbox; REST previously pointed at demo-futures while WS stayed on production) (#260)
- Kraken converter maps `TAKE_PROFIT_LIMIT` and `TRAILING_STOP_LIMIT` (#261)
- Age+count finished-order retention; late trades are surfaced for evicted orders (#284)
- Kraken `QueryOrders` requests `trades=true`, `QueryTrades` is chunked, and terminal orders are held until fills are reconciled (#286)
- EventKey int event-id contract, requires hb-event-bus>=0.4 (#262)
- Kraken single-owner WS reconnect, with `is_connected` and a connection generation (#273)
- Kraken private WS is wired, with ack-gated private subscribes and private-frame decode (#274)

## [0.10.0] - 2026-11-16

### Added

- `SupportsBracket` / `SupportsOco` protocols and read-only `BracketHandle` / `OcoHandle` handle protocols (#239); `check_linked_protocol_capabilities` contract helper.
- `cancel_linked(handle) -> LinkedCancelOutcome` on `SupportsBracket` / `SupportsOco` (#251); IB cancels each placed leg natively and reports per-leg outcomes, signed residual fill and status (dtp v0.13.0). Coinbase unchanged.
- IB: `place_oco`, and `place_bracket(target, spec)` taking a `LinkedOrderSpec` (single-exit brackets supported). `IbBracket` / `IbOcaGroup` expose the handle members.
- Per-exchange `LinkedOrderIdCodec` (Kraken `cl_ord_id`, Coinbase `client_order_id`) (#248)
- Kraken `cl_ord_id` primitives for emulated linked legs (#255)
- `KrakenConnectorCore.buy/sell` keyword-only `limit_price`, `price_in_percent`, `position_action`, `expiration_ts`; stop/take-profit/trailing `*_LIMIT` orders require `limit_price` (ValueError); unknown kwargs raise TypeError (#259)

### Deprecated

- IB `place_bracket(ref, entry, take_profit, stop_loss)` per-leg form; pass a `LinkedOrderSpec`.

### Changed

- Bump `hb-data-type-primitives` to v0.11.0 (LinkedOrderSpec/LegSpec/LinkKind/LegRole for #239).
- Bump `hb-data-type-primitives` to v0.12.0 (CancelOutcome/LinkedCancelOutcome for #251).
- Bump `hb-data-type-primitives` to v0.13.0 (`residual_filled` is signed net exposure, for #251).

## [0.9.0] - 2026-11-15

### Added

- `UnsupportedOrderError(GatewayError)` (exported from `market_connector`) with `exchange`, `order_type`, `feature`, `reason` attributes, for well-formed orders a venue cannot honour (#236).
- `HBOrder.trigger: TriggerSpec | None` for conditional order types (STOP_LOSS, STOP_LOSS_LIMIT); IB builds `auxPrice` from an ABSOLUTE/LAST trigger and raises `UnsupportedOrderError` for other kinds/references (#237).
- `OrderCapabilities` (frozen descriptor), `LinkedMode` and the `HasCapabilities` protocol (exported from `market_connector`); Coinbase, Kraken and IB gateways expose `order_capabilities` (#238).
- `market_connector.testing.contract.check_order_capabilities` and `OrderCapabilitiesContractBase` to verify a descriptor against the adapter's `UnsupportedOrderError` behaviour (#238).

### Changed

- Kraken `place_order` raises `UnsupportedOrderError` (was `ValueError`) for valid canonical order types it does not map (e.g. `AMM_SWAP`); unknown strings still raise `ValueError` (#238).
- `place_order` on the hb_compat bridge `LiveMarketAccess` and `live_market_access.LiveMarketAccess` is now typed `OrderType | str` / `TradeType | str` on the `data_type_primitives.common` enums; passing `str` is deprecated (emits `DeprecationWarning`, removal planned). Fixes `AttributeError` for enum inputs in `live_market_access` (#243).
- Order validation moved from the IB transport to `HBOrder` construction: conditional types require a trigger, a trigger on MARKET/LIMIT/LIMIT_MAKER is rejected, STOP_LOSS_LIMIT requires `price`. `ValueError` now surfaces at construction, not at `_hb_to_ib_order` (#237).
- **BREAKING:** Coinbase `place_order` raises `UnsupportedOrderError` (was `ValueError`) for valid-but-unsupported order types; unknown strings still raise `ValueError`. IB `_hb_to_ib_order` (and `place_order`/`what_if`) raises `UnsupportedOrderError` (was `NotImplementedError`) for `LIMIT_MAKER` and unknown types. IB `place_bracket`/`place_oca` without a contract resolver raise `GatewayNotStartedError` (was `RuntimeError`). Update `except` clauses accordingly (#236).
- `OrderOutcomeUnknownError` now also subclasses `data_type_primitives.OrderOutcomeUnknownError` (dtp >=v0.10.0); pickle round-trip fixed (#234).

### Deprecated

- `HBOrder.stop_price`: use `trigger=TriggerSpec(kind=TriggerKind.ABSOLUTE, value=...)`. It still works, emits `DeprecationWarning`, and is mapped to an ABSOLUTE trigger; setting both raises `ValueError` (#237).

## [0.8.0] - 2026-11-14

### Added

- Coinbase: `place_order` accepts an optional keyword `client_order_id` (else generates `coinbase-<uuid4>`), fixed before the single POST. A lost response (5xx/Cloudflare/transport error) now raises the new `OrderOutcomeUnknownError(ExchangeUnavailableError)` carrying `.client_order_id` instead of a bare error; the POST is never re-sent. New `get_order_by_client_order_id` resolves such an order via `list_orders` (paginated), returning the `OpenOrder` or None; the UNKNOWN/grace policy is left to the order tracker (#221).
- Kraken: the gateway now converts hb pairs (`BTC-USD`) to the AssetPairs `altname` (`XBTUSD`) via a lazily fetched, cached pair map in `get_orderbook`/`get_ticker`/`get_mid_price`/`place_order`; unknown dashed pairs raise `ValueError` before any request, native pairs pass through. `build_pair_tables` moved to `kraken.pairs` (re-exported from `kraken_core_support`) (#213).
- Kraken: `KrakenConnectorCore.status_dict` (symbols_mapping_initialized, trading_rule_initialized, account_balance, status_polling_initialized) and derived read-only `ready` (#214).
- Kraken conditional orders (STOP_LOSS, TAKE_PROFIT and `*_LIMIT` variants) via `place_order`, with `limit_price` and `price_in_percent`; trailing types deferred (#209).
- Kraken `TRAILING_STOP` / `TRAILING_STOP_LIMIT` orders via `place_order`: `price` is the trail distance (`+<d>`, `%` with `price_in_percent`), `limit_price` the signed offset from the trigger (`price2`); validated before any request (#223).
- Kraken `KrakenConnectorCore` (hummingbot-free `ExchangePyBase`-style core: sync `buy`/`sell`/`cancel`, in-flight tracking, REST/WS fill handling, status polling, price/order-book/balance caches, trading rules) and `hb_compat.order_events` (7 `MarketEvent` payload dataclasses plus `MARKET_EVENT_IDS`); gateway gains `get_balances_ex` (BalanceEx), `AssetPairInfo.costmin` and `OrderInfo.trades` (#211).

### Changed

- Bump `hb-data-type-primitives` to v0.8.0; Kraken `KrakenConnectorCore` uses upstream `OrderState.UNKNOWN` (so `InFlightOrder.is_open` is True for UNKNOWN orders) instead of a local enum (Refs #214). v0.8.0 compares fills exactly (`executed >= amount`), no dust tolerance.
- Coinbase place_order now rejects an unknown side with ValueError before HTTP (#231)
- Kraken: an order whose AddOrder response is lost (timeout / transport error) is no longer failed; it is tagged with a unique int32 `userref`, kept as UNKNOWN, and adopted or failed by looking it up in OpenOrders then ClosedOrders. Gateway gains `place_order(userref=)`, `get_open_orders(userref=)` and `get_closed_orders` (#214).
- Kraken: `EService:Market in cancel_only mode` / `post_only mode` now map to the new `ExchangeCancelOnlyError` / `ExchangePostOnlyError` (both `ServiceUnavailableError` subclasses). `KrakenConnectorCore` fails such an order definitively and, after a cancel-only reply, fails new orders locally for an exponentially growing window (`cancel_only_backoff`, `cancel_only_backoff_max`, injectable `clock`) until an AddOrder succeeds; cancels are never blocked (#214).
- Kraken REST retry hardening (#214 item 6): `Endpoint.idempotent` (False for Kraken `add_order`/`add_order_batch`/`edit_order` and Coinbase `place_order`) makes the REST loop send such calls once (5xx/Cloudflare raises `ExchangeUnavailableError`, which `KrakenConnectorCore` treats as UNKNOWN). Idempotent calls now also retry Cloudflare/HTML bodies and httpx transport errors, re-signing each attempt with a fresh nonce, and raise `ExchangeUnavailableError` on exhaustion. `RateLimitError.retry_after`; `EGeneral:Temporary lockout` maps to it (>= 60 s); new `InvalidNonceError` (never retried) with nonce-window / API-key guidance; new `KrakenConnectorCore(unknown_order_grace=)`.

### Fixed

- Coinbase `place_order` and IB `HBOrder` accept canonical `data_type_primitives` `OrderType`/`TradeType` members (and case-insensitive strings), normalised by member name via `hb_compat.primitives.coerce_order_type`/`coerce_trade_type`; Kraken `side` accepts canonical `TradeType` (#231).

## [0.7.0] - 2026-11-13

### Added

- Interactive Brokers: `OrderHandle` exposes public read-only `perm_id` (`int | None`, None until IB assigns a permId) and `client_order_id` (`int`, the `orderId`) accessors, so consumers can match orders by either IB id (#203, #205).

### Changed

- QA: bandit security gate wired into `quality`, plus a pip-audit `safety-check` task (#202).

### Fixed

- Dev env: the `interactive-brokers` pixi env now includes `cryptography` and `pyjwt`, so whole-repo test runs collect the coinbase tests (#204).

## [0.6.0] - 2026-11-13

### Added

- Interactive Brokers: `OrderHandle` exposes public read-only `symbol`, `action` and `total_quantity` (`Decimal`) accessors, so open orders from other clients or manual TWS entry returned by `sync_open_orders()` can be identified without reading private state (#199, #200).

## [0.5.0] - 2026-11-12

### Added

- Interactive Brokers: `IbGatewayGateway.managed_accounts()` and `IbGatewayTransport.managed_accounts()` return the Gateway session's logged-in accounts and raise the new `ManagedAccountsUnavailableError` when IB reports none. `sync_open_orders(timeout)` is an on-demand all-clients open-order refresh that raises `OpenOrdersSyncTimeoutError` or `OpenOrdersSyncError` instead of logging (#188).
- QA: import-linter `lint-boundaries` gate added to enforce package import boundaries (#195).

### Fixed

- `hb_compat.common` sources `OrderType`/`TradeType` from `hb-data-type-primitives`; `market_connector` has no `hummingbot` imports (#194).

## [0.4.0] - 2026-11-12

### Added

- Interactive Brokers: `IB_READONLY=1` makes the live tests and `ib-gateway-compat` connect with `readonly=True` and skips `ib_orders` tests, so the suite runs against a `READ_ONLY_API=yes` Gateway; the `ib-gateway-latest` compose service is back to `READ_ONLY_API=yes` (#154).
- Interactive Brokers: read-only connect handling. `IbConnectionSpec(readonly=True)` skips the all-open-orders sync, and `place_order`, `place_bracket`, `place_oca`, `cancel_order` and `cancel_all` raise the new `IbReadOnlyModeError`. A Gateway with `READ_ONLY_API=yes` reached with `readonly=False` (ib_async's order-sync timeout) now fails the connect fast with `IbReadOnlyApiError` instead of retrying (#151). `what_if` is also refused with `IbReadOnlyModeError` in read-only mode, since IB treats whatIf as an order-API request.
- Interactive Brokers: `pixi run ib-gateway-compat --channel {stable,latest}` records the negotiated server version, ib_async ceiling and read-only live suite result in a README compatibility matrix; new `ib_orders` marker and `test-ib-gateway` task separate order-placing live tests from read-only ones (#144).
- Interactive Brokers: `ib-gateway-compat` auto-detects the Gateway build from its container (`IB_GATEWAY_CONTAINER` / `--container`), reading only `IB_GATEWAY_VERSION`; precedence is `--gateway-build` > `IB_GATEWAY_BUILD` > detection > `unknown` (#148).
- Interactive Brokers: `IbGatewayTransport.server_info` / `IbGatewayGateway.server_info` (`IbServerInfo`: `server_version`, `max_client_version`, `at_client_ceiling`), refreshed on every connect and reconnect and kept across disconnects, plus one INFO log line per connect recording the negotiated server version (#59).
- Interactive Brokers: `IbGatewayTransport.subscribe(..., on_error=)` and `SubscriptionHandle.error` / `SubscriptionHandle.closed`. Error 101 or a hard permission code on a trades (tick-by-tick) stream frees its line once, closes the handle, sets `error` and calls `on_error`. On a shared depth (reqMktDepth) stream the same failure fails every subscriber on that stream and releases its line once; a later `close()` is a no-op (#129, #136).
- Interactive Brokers: `IbVersionIncompatibleError`. A client/server version refusal (reported by ib_async only via `client.apiError`, followed by a timeout) now fails the connect fast without retrying, and stops the reconnect supervisor with a `disconnected` state. README documents a pinned Gateway version policy (#142, #59).
- `RestConnectorBase.request(..., pools=)`: hb-rate-limit's per-call pool override (0 skips a linked pool; other registered pools are charged ad hoc) (#130, #131).
- `FundingInfo`, `FundingInfoUpdate`, `CancellationResult` and `Position` primitives (frozen Pydantic, canonical `PositionSide`), with drop-in legacy hummingbot classes in `market_connector.hb_compat.{funding_info,cancellation_result,position}` for re-export shims (#27).

### Changed

- **Breaking (hb_compat):** `hb_compat.funding_info.FundingInfo`/`FundingInfoUpdate` now re-export `hb-data-type-primitives` (bumped to v0.4.0); `to_primitive`/`from_primitive` methods replaced by `funding_info_to_primitive`/`funding_info_from_primitive`. Added `hb_compat.primitives.to_canonical`/`from_canonical` name-based enum mapping (#192).
- Kraken: cancels of orders aged 300s or more reserve the declared per-pair endpoint limit with a zero matching-pool charge, instead of going unkeyed through a lazily created default limit (#131).
- Kraken: `cancel_orders_batch` charges every pair's matching pool through one ad-hoc multi-pool reserve; no limit is registered per pair combination (#130).
- Interactive Brokers: connect and reconnect retry warnings log the exception with `repr`, so an empty `TimeoutError()` is no longer a blank message (#142).
- Requires hb-rate-limit v0.5.0.
- hb-logger, hb-data-type-primitives and hb-event-bus are pinned to their signed `v0.1.0` tags instead of commit SHAs, per ADR 0001 (#135).
- The `hummingbot` extra now pins `hb-strategy-framework` to the v0.1.1 release tag instead of an unversioned `>=0.1.0` range (v0.1.1 itself pins hb-data-type-primitives, hb-event-bus and hb-logger @v0.1.0, matching ours).

### Removed

- **BREAKING:** `rate_limits.limiter.ensure_multi_keyed_limit` (added in 0.3.0). Use `RestConnectorBase.request(..., pools=)` instead (#130).

## [0.3.0] - 2026-10-26

### Added

- `RestConnectorBase.request(..., weights=)`: optional per-call override of the rate-limit weights reserved for that request, including linked pools (#116).
- `rate_limits.limiter.ensure_multi_keyed_limit`: one limit linked to several keyed pools, for requests that charge more than one pair (#117).
- Interactive Brokers: `IbConnectionSpec.market_data_lines` (default 100) caps concurrent market-data lines per connection; a new stream over the cap raises `MarketDataLinesExhaustedError` (a `SubscriptionLimitError`) before the request is sent, and IB error 101 maps to it. `IbGatewayTransport.market_data_lines_in_use` reports usage (#104).
- Kraken: cancel, amend and edit charge Kraken's order-age penalties on the per-pair matching counter (`exchanges.kraken.age_penalties`) (#116).
- Kraken: `amend_order`, `edit_order`, `place_orders_batch` and `cancel_orders_batch` on the orders mixin, with matching-counter charges (#117).
- Kraken: per-pair open-order cap by tier (`specs.KRAKEN_MAX_OPEN_ORDERS_PER_PAIR`: 60/80/225), enforced before `AddOrder`; `EOrder:Orders limit exceeded` maps to `errors.OpenOrdersLimitError` (an `OrderRejectedError`) (#118).

### Changed

- Interactive Brokers: the 80% market-data warning is now per connection and measured against `market_data_lines`; the process-global subscription counter is removed (#104).
- Coinbase: the `User-Agent` header reports the package version from `__about__`.

### Fixed

- Kraken: `place_order` raises the mapped Kraken error on an error reply instead of failing response validation (#118).
- Interactive Brokers: a failed `subscribe()` no longer leaks its event-bus subscription (#104).

## [0.2.0] - 2026-10-26

### Removed (breaking)

- `FlatRateLimit` and `TieredRateLimit` removed from `market_connector.rate_limits`, along with the `RateLimit` acquire protocol and the `rate_limits.flat` / `tiered` / `pool` modules — replaced by hb-rate-limit's `RateLimiter` via `limiter_from_flat_spec` / `limiter_from_tiered_spec` (#108).
- `TokenBucket` removed from `market_connector.transport`, along with `transport.token_bucket` — `RestConnectorBase` uses hb-rate-limit (#108).

### Changed (breaking)

- `testing.RateLimitConformance(make, *, limit, interval)` now delegates to `rate_limit.testing.assert_conforms_rest_limiter`; the acquire-based constructor is gone.
- Spec dataclasses (`PoolSpec`, `FlatRateLimitSpec`, `TierProfile`, `TieredRateLimitSpec`) live in `market_connector.rate_limits.specs`; still re-exported from `market_connector.rate_limits`.

### Added

- `ensure_keyed_limit` exported from `market_connector.rate_limits`.
