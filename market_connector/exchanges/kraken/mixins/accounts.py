"""AccountsMixin: balance and WebSocket token retrieval via Kraken REST API."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import TYPE_CHECKING

from market_connector.exceptions import GatewayNotStartedError
from market_connector.exchanges.kraken.errors import raise_on_kraken_error
from market_connector.exchanges.kraken.pairs import internal_key_altnames
from market_connector.exchanges.kraken.schemas.rest import (
    BalanceExInfo,
    BalanceExResult,
    BalanceResult,
    KrakenResponse,
    TradeVolumeResult,
    WebSocketsTokenResult,
)

if TYPE_CHECKING:
    from market_connector.exchanges.kraken.mixins.protocols import HasReady, HasRest


logger = logging.getLogger(__name__)


class AccountsMixin:
    async def get_balance(self: HasRest & HasReady, currency: str) -> Decimal:  # type: ignore[valid-type]
        """Return the balance for *currency*, or Decimal("0") if not found.

        Args:
            currency: Raw Kraken asset code (e.g. ``"XXBT"``, ``"ZUSD"``).

        Returns:
            Decimal balance, or ``Decimal("0")`` if the asset is not present.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        response = await self._rest.request("balance")
        parsed: KrakenResponse[BalanceResult] = KrakenResponse[BalanceResult].model_validate(
            response.raw
        )
        raise_on_kraken_error(parsed.error, result=parsed.result)
        result = parsed.result or {}
        return Decimal(result[currency]) if currency in result else Decimal("0")

    async def get_balances(self: HasRest & HasReady) -> dict[str, Decimal]:  # type: ignore[valid-type]
        """Return the full balance snapshot as a dict of asset code → Decimal.

        Kraken asset codes are returned as-is (e.g. ``"XXBT"``, ``"ZUSD"``).
        Canonicalization to exchange-neutral symbols is handled in Stage 5 hb_compat.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        response = await self._rest.request("balance")
        parsed: KrakenResponse[BalanceResult] = KrakenResponse[BalanceResult].model_validate(
            response.raw
        )
        raise_on_kraken_error(parsed.error, result=parsed.result)
        result = parsed.result or {}
        return {asset: Decimal(amount) for asset, amount in result.items()}

    async def get_balances_ex(self: HasRest & HasReady) -> dict[str, BalanceExInfo]:  # type: ignore[valid-type]
        """Return extended balances (balance, credit, hold_trade) keyed by Kraken asset code.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        response = await self._rest.request("balance_ex")
        parsed: KrakenResponse[BalanceExResult] = KrakenResponse[BalanceExResult].model_validate(
            response.raw
        )
        raise_on_kraken_error(parsed.error, result=parsed.result)
        return parsed.result or {}

    async def get_trade_volume(
        self: HasRest & HasReady,  # type: ignore[valid-type]
        pairs: list[str],
    ) -> dict[str, tuple[Decimal, Decimal]]:
        """Return the account fee schedule per requested pair as ``(maker, taker)`` fractions.

        Kraken reports percent strings (``"0.2600"`` = 0.26%); they are converted to
        Decimal fractions.  Response keys may be altnames (``XBTUSD``) or internal keys
        (``XXBTZUSD``); results are keyed by the requested pair string.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
            ExchangePermissionError: If the API key lacks the required permission.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        response = await self._rest.request("trade_volume", data={"pair": ",".join(pairs)})
        parsed: KrakenResponse[TradeVolumeResult] = KrakenResponse[
            TradeVolumeResult
        ].model_validate(response.raw)
        raise_on_kraken_error(parsed.error)
        result = parsed.result
        if result is None:
            return {}
        requested_pairs = set(pairs)
        altnames: dict[str, str] | None = None
        fees: dict[str, tuple[Decimal, Decimal]] = {}
        for key, taker in result.fees.items():
            requested = key if key in requested_pairs else None
            if requested is None:
                if altnames is None:
                    try:
                        altnames = await internal_key_altnames(self)
                    except Exception:  # noqa: BLE001 - mapping must not discard direct fees
                        logger.warning(
                            "AssetPairs lookup failed; mapping only directly requested fee keys",
                            exc_info=True,
                        )
                        altnames = {}
                altname = altnames.get(key)
                if altname is None and key in altnames.values():
                    altname = key  # response key is already an altname
                if altname is None:
                    logger.warning("TradeVolume fee key %r not in AssetPairs; skipping", key)
                    continue
                # The caller may have requested the altname or the internal key.
                equivalent = [altname] + [k for k, a in altnames.items() if a == altname]
                requested = next((p for p in equivalent if p in requested_pairs), None)
            maker = result.fees_maker.get(key)
            if requested is None or maker is None:
                continue
            fees[requested] = (Decimal(maker.fee) / 100, Decimal(taker.fee) / 100)
        return fees

    async def get_websockets_token(self: HasRest & HasReady) -> tuple[str, int]:  # type: ignore[valid-type]
        """Fetch a short-lived WebSocket authentication token from Kraken.

        Returns:
            A ``(token, expires_in_seconds)`` tuple.  The token is injected
            into private WebSocket subscribe payloads by ``TokenFetchAuth``.

        Raises:
            GatewayNotStartedError: If the gateway has not been started.
        """
        if not self.ready:
            raise GatewayNotStartedError("Gateway not started")

        response = await self._rest.request("get_websockets_token")
        parsed: KrakenResponse[WebSocketsTokenResult] = KrakenResponse[
            WebSocketsTokenResult
        ].model_validate(response.raw)
        raise_on_kraken_error(parsed.error, result=parsed.result)
        assert parsed.result is not None  # guarded by raise_on_kraken_error above
        return parsed.result.token, parsed.result.expires
