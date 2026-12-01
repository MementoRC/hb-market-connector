"""Coinbase market-data socket: envelope decoder with per-connection sequence tracking (#368).

The shared ``events``-only payload of :data:`COINBASE_WS_SHAPE_DECODER_SPEC` (used by the
``user`` channel) drops the envelope's ``sequence_num`` and ``timestamp``. The market socket
uses this decoder instead: it sees every frame (heartbeats and other products included, as
``user_channel.py`` does), counts sequence gaps, and hands DATA handlers the whole envelope.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from market_connector.exchanges.coinbase.specs import COINBASE_WS_SHAPE_DECODER_SPEC
from market_connector.ws_models.auth_models import PassThroughAuth
from market_connector.ws_models.decoder import JsonEnvelopeDecoder, WsMessageKind

if TYPE_CHECKING:
    from market_connector.ws_models.auth_models import SendCallable
    from market_connector.ws_models.decoder import NormalizedWsMessage

BOOK_CHANNEL = "l2_data"
TRADES_CHANNEL = "market_trades"


class CoinbaseMarketDecoder:
    """Decode market frames; DATA payloads are ``{sequence_num, timestamp, events, ...}``.

    ``gap_count`` is the running number of sequence gaps seen (a frame whose
    ``sequence_num`` is not ``last + 1``; the first frame seeds the count). ``frame_gap``
    says whether the payload's own frame was one.
    """

    def __init__(self) -> None:
        self._inner = JsonEnvelopeDecoder(**COINBASE_WS_SHAPE_DECODER_SPEC)
        self.gap_count = 0
        self._expected: int | None = None

    def reset(self) -> None:
        """New connection: forget the sequence (the first frame seeds it again).

        ``gap_count`` keeps counting across connections so a subscription's baseline from an
        earlier connection never masks a later gap.
        """
        self._expected = None

    def decode(self, raw: dict | list | str) -> NormalizedWsMessage:
        msg = self._inner.decode(raw)
        frame_gap = self._track(raw.get("sequence_num") if isinstance(raw, dict) else None)
        if msg.kind != WsMessageKind.DATA or not isinstance(raw, dict):
            return msg
        payload: dict[str, Any] = {
            "sequence_num": raw.get("sequence_num"),
            "timestamp": raw.get("timestamp"),
            "events": msg.payload,
            "gap_count": self.gap_count,
            "frame_gap": frame_gap,
        }
        return dataclasses.replace(msg, payload=payload)

    def _track(self, received: object) -> bool:
        if not isinstance(received, int):
            return False
        expected, self._expected = self._expected, received + 1
        gap = expected is not None and received != expected
        if gap:
            self.gap_count += 1
        return gap


class CoinbaseMarketAuth(PassThroughAuth):
    """Public market socket: no auth, but each (re)connect restarts sequence tracking."""

    def __init__(self, decoder: CoinbaseMarketDecoder) -> None:
        self._decoder = decoder

    async def on_connected(self, ws_send: SendCallable) -> None:
        self._decoder.reset()
