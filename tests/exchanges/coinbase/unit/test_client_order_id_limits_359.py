"""Acceptance tests for issue #359: Coinbase ``client_order_id`` length and charset limits.

Coinbase Advanced Trade caps ``client_order_id`` at 128 characters. Real group ids come
from the slot layout (``compose_group_id``: ``slot * 10**9 + seq``, slot in [0, 64)).
The shared codec keeps rejecting leading-zero forms on decode (Coinbase and IB).
"""

from __future__ import annotations

import re

import pytest

from market_connector.exchanges.coinbase.linked_order_codec import CoinbaseClientOrderIdLinkCodec
from market_connector.exchanges.interactive_brokers.linked_order_codec import IbOrderRefLinkCodec
from market_connector.exchanges.kraken.linked_order_codec import (
    SEQ_RADIX,
    SLOT_CAP,
    KrakenClOrdIdLinkCodec,
)

# https://docs.cdp.coinbase.com/coinbase-app/introduction/changelog.md
COINBASE_CLIENT_ORDER_ID_MAX_LENGTH = 128

_CHARSET_RE = re.compile(r"[a-z0-9-]+")
_SLOTS = [0, 1, 63, SLOT_CAP - 1]
_SEQS = [0, SEQ_RADIX - 1]
_KRAKEN_MAX_GID = 99_999_999_999
_LEG_MAX = CoinbaseClientOrderIdLinkCodec.LEG_INDEX_MAX
_LEGS = [0, _LEG_MAX]

_LEADING_ZERO_TAGS = ["mcl-007-1", "mcl-7-01", "mcl-00000000007-00", "mcl-00-0", "mcl-0-00"]


def _slot_gids() -> list[int]:
    composer = KrakenClOrdIdLinkCodec()
    return [composer.compose_group_id(slot, seq) for slot in _SLOTS for seq in _SEQS]


def _assert_valid_tag(codec: CoinbaseClientOrderIdLinkCodec, gid: int, leg: int) -> None:
    tag = codec.encode(gid, leg)
    assert len(tag) <= COINBASE_CLIENT_ORDER_ID_MAX_LENGTH
    assert _CHARSET_RE.fullmatch(tag)
    assert codec.decode(tag) == (gid, leg)


@pytest.mark.parametrize("leg", _LEGS)
@pytest.mark.parametrize("gid", _slot_gids())
def test_slot_layout_group_ids_encode_within_limits_and_round_trip(gid: int, leg: int) -> None:
    _assert_valid_tag(CoinbaseClientOrderIdLinkCodec(), gid, leg)


@pytest.mark.parametrize("leg", _LEGS)
def test_kraken_max_group_id_encodes_within_limits_and_round_trips(leg: int) -> None:
    _assert_valid_tag(CoinbaseClientOrderIdLinkCodec(), _KRAKEN_MAX_GID, leg)


@pytest.mark.parametrize("tag", _LEADING_ZERO_TAGS)
def test_coinbase_decode_rejects_leading_zero_forms(tag: str) -> None:
    assert CoinbaseClientOrderIdLinkCodec().decode(tag) is None


@pytest.mark.parametrize("tag", _LEADING_ZERO_TAGS)
def test_ib_decode_rejects_leading_zero_forms(tag: str) -> None:
    assert IbOrderRefLinkCodec().decode(tag) is None
