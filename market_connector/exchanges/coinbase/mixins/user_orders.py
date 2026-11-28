"""UserOrdersMixin: authenticated ``user`` channel subscription (#310 PR 2)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from websockets.exceptions import ConnectionClosed

from market_connector.exceptions import GatewayNotStartedError
from market_connector.exchanges.coinbase.mixins.leg_fills import _hub
from market_connector.exchanges.coinbase.user_channel import (
    SUBSCRIPTIONS_CHANNEL,
    USER_CHANNEL,
    UserChannelSession,
)
from market_connector.exchanges.coinbase.ws_auth import CoinbaseJwtWsAuth
from market_connector.hb_compat.logging import get_logger
from market_connector.transport.ws_base import WsConnectorBase

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence

    from market_connector.exchanges.coinbase.mixins.leg_fills import _LegFillHub
    from market_connector.exchanges.coinbase.mixins.protocols import HasConfig, HasReady
    from market_connector.exchanges.coinbase.schemas.ws import UserEvent
    from market_connector.ws_models.decoder import WsShapeDecoder

logger = get_logger(__name__)


def _user_registry(owner: Any) -> set[WsConnectorBase]:
    """The gateway's set of live user-orders connectors (created lazily)."""
    registry: set[WsConnectorBase] | None = getattr(owner, "_user_ws", None)
    if registry is None:
        registry = set()
        owner._user_ws = registry
    return registry


def _fire_on_explicit_disconnect(ws: WsConnectorBase, on_disconnect: Callable[[], None]) -> None:
    """Make an explicit ``ws.disconnect()`` fire ``on_disconnect`` once (the base never does)."""
    original = ws.disconnect

    async def _disconnect() -> None:
        try:
            await original()
        finally:
            try:
                on_disconnect()
            except Exception:
                logger.exception("Coinbase user socket on_disconnect callback raised")

    ws.disconnect = _disconnect  # type: ignore[method-assign]


async def stop_user_orders(owner: Any) -> None:
    """Disconnect every user-orders socket still open (gateway shutdown)."""
    registry = _user_registry(owner)
    for ws in list(registry):
        registry.discard(ws)
        try:
            await ws.disconnect()
        except Exception:
            logger.exception("Failed to disconnect Coinbase user socket on shutdown")


class UserOrdersMixin:
    async def subscribe_user_orders(
        self: HasConfig & HasReady,  # type: ignore[valid-type]
        callback: Callable[[UserEvent], None],
        *,
        product_ids: Sequence[str] | None = None,
        on_snapshot_complete: Callable[[], None] | None = None,
        on_gap: Callable[[int, int], None] | None = None,
        on_open: Callable[[], None] | None = None,
        on_disconnect: Callable[[], None] | None = None,
    ) -> Any:
        """Return a context manager that streams the account's order events.

        Uses its own :class:`WsConnectorBase` on ``config.ws_user_url`` (the user socket is
        a different host from market data), so reconnect/backoff is the shared machinery.
        An initial connect failure propagates to the caller (same as ``start()``).
        ``on_open`` runs after every (re)connect's subscribe frames, ``on_disconnect`` at
        every detected drop (before the reconnect delay).
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        config = self._config
        decoder: WsShapeDecoder = self._ws_decoder
        session = UserChannelSession(
            CoinbaseJwtWsAuth(config.api_key, config.secret_key),
            decoder,
            callback,
            product_ids=product_ids,
            on_snapshot_complete=on_snapshot_complete,
            on_gap=on_gap,
            on_open=on_open,
        )
        ws = WsConnectorBase(
            url=config.ws_user_url,
            ws_auth=session,
            decoder=session,
            heartbeat_interval=30.0,
            reconnect_delay=1.0,
            max_reconnect_delay=60.0,
            on_disconnect=on_disconnect,
        )
        if on_disconnect is not None:
            _fire_on_explicit_disconnect(ws, on_disconnect)
        ws.subscribe(USER_CHANNEL, None, session.handle)
        ws.subscribe(SUBSCRIPTIONS_CHANNEL, None, session.handle_subscriptions)
        registry = _user_registry(self)

        @asynccontextmanager
        async def _ctx() -> AsyncGenerator[None, None]:
            registry.add(ws)
            try:
                await ws.connect()
            except BaseException:
                # Failed or cancelled after the dial started: never leak the socket.
                registry.discard(ws)
                await ws.disconnect()
                raise
            try:
                yield
            finally:
                try:
                    for frame in session.unsubscribe_frames():
                        try:
                            await ws.send(frame)
                        except (GatewayNotStartedError, ConnectionClosed):
                            # Socket is down (mid-reconnect or closed); best effort only.
                            logger.warning("Coinbase user unsubscribe not sent: socket down")
                finally:
                    registry.discard(ws)
                    await ws.disconnect()

        return _ctx()

    async def subscribe_user_leg_fills(
        self: HasConfig & HasReady,  # type: ignore[valid-type]
        *,
        product_ids: Sequence[str] | None = None,
    ) -> Any:
        """Like :meth:`subscribe_user_orders`, but feeding the LegFill hub (#310).

        While the socket is connected the REST poller runs every
        ``leg_fill_reconcile_interval`` (otherwise ``leg_fill_poll_interval``). A sequence
        gap, a disconnect and the snapshot of a reconnect each wake it for one immediate
        poll of every tracked leg. An order absent from a snapshot is never terminal.
        """
        hub = _hub(self)
        # A product-filtered socket covers only some legs, so it never slows the poller.
        link = _Link(hub, covers_all=not product_ids)
        ctx = await self.subscribe_user_orders(
            hub.on_user_event,
            product_ids=product_ids,
            on_snapshot_complete=link.snapshot_complete,
            on_gap=lambda _expected, _received: hub.reconcile_on_gap(),
            on_open=link.opened,
            on_disconnect=link.dropped,
        )

        @asynccontextmanager
        async def _linked() -> AsyncGenerator[None, None]:
            try:
                async with ctx:
                    yield
            finally:
                link.dropped()

        return _linked()


class _Link:
    """Connected state of one user socket as seen by the LegFill hub."""

    def __init__(self, hub: _LegFillHub, *, covers_all: bool = True) -> None:
        self._hub = hub
        self._covers_all = covers_all  # False: a product-filtered socket, not a healthy channel
        self._up = False
        self._opens = 0

    def opened(self) -> None:
        self._opens += 1
        if not self._up:
            self._up = True
            if self._covers_all:
                self._hub.user_links += 1
        if self._opens > 1:  # a reconnect may deliver no snapshot at all: reconcile now
            self._hub.reconcile_now()

    def dropped(self) -> None:
        if self._up:
            self._up = False
            if self._covers_all:
                self._hub.user_links -= 1
        self._hub.reconcile_now()

    def snapshot_complete(self) -> None:
        if self._opens > 1:  # a reconnect: poll what its (partial) snapshot may not show
            self._hub.reconcile_now()
