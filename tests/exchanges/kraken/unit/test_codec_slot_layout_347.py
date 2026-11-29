"""Kraken cl_ord_id decimal slot layout and ``max_gid_for_slot`` read-back (#347), RED tests.

Target: ``mcl-{gid:011d}-{leg:02d}`` with ``gid = slot * 10**9 + seq`` (slot in [0, 64),
seq in [0, 10**9)); parse accepts the canonical padded form and legacy unpadded tags.
``LegLookupMixin.max_gid_for_slot(slot)`` scans open + closed orders for the slot's max gid.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from market_connector.exchanges.kraken.linked_order_codec import KrakenClOrdIdLinkCodec
from market_connector.exchanges.kraken.mixins.leg_lookup import LegLookupMixin
from market_connector.exchanges.kraken.schemas.rest import OrderInfo
from tests.exchanges.kraken.unit.test_orders_mixin import _order_info_raw

_SEQ = 10**9
_SLOTS = 64
_CODEC = KrakenClOrdIdLinkCodec()
_LEG_MAX = KrakenClOrdIdLinkCodec.LEG_INDEX_MAX
_GIDS = [0, 1, _SEQ - 1, _SEQ, 5 * _SEQ + 123, 63 * _SEQ, _CODEC.max_group_id]


def _gid(slot: int, seq: int) -> int:
    return slot * _SEQ + seq


class TestEncodeLayout:
    @pytest.mark.parametrize(
        ("gid", "leg", "expected"),
        [
            (0, 0, "mcl-00000000000-00"),
            (1, 3, "mcl-00000000001-03"),
            (_SEQ, 15, "mcl-01000000000-15"),
            (5 * _SEQ + 42, 0, "mcl-05000000042-00"),
        ],
    )
    def test_padded_gid_and_two_digit_leg(self, gid: int, leg: int, expected: str) -> None:
        assert _CODEC.encode(gid, leg) == expected

    def test_leg_is_two_digits(self) -> None:
        assert _CODEC.encode(7, 3).endswith("-03")

    def test_max_tag_fits_18_chars(self) -> None:
        tag = _CODEC.encode(_CODEC.max_group_id, _LEG_MAX)
        assert len(tag) <= 18

    @pytest.mark.parametrize("gid", _GIDS)
    def test_every_tag_is_fixed_18_or_less(self, gid: int) -> None:
        assert len(_CODEC.encode(gid, 0)) == len(_CODEC.encode(gid, _LEG_MAX)) <= 18

    @pytest.mark.parametrize("leg", [_LEG_MAX + 1, -1, 100])
    def test_leg_out_of_range_raises(self, leg: int) -> None:
        with pytest.raises(ValueError):
            _CODEC.encode(1, leg)

    def test_negative_gid_raises(self) -> None:
        with pytest.raises(ValueError):
            _CODEC.encode(-1, 0)

    def test_gid_above_max_raises(self) -> None:
        with pytest.raises(ValueError):
            _CODEC.encode(_CODEC.max_group_id + 1, 0)

    def test_max_group_id_kept_at_11_digits(self) -> None:
        assert _CODEC.max_group_id == 99_999_999_999
        assert _CODEC.max_group_id >= _SLOTS * _SEQ - 1

    def test_gid_beyond_slot_cap_still_round_trips_but_does_not_split(self) -> None:
        gid = 99_999_999_999
        assert _CODEC.decode(_CODEC.encode(gid, 0)) == (gid, 0)
        with pytest.raises(ValueError):
            _CODEC.split_group_id(gid)


class TestParse:
    @pytest.mark.parametrize("gid", _GIDS)
    @pytest.mark.parametrize("leg", [0, 1, _LEG_MAX])
    def test_decode_encode_round_trip(self, gid: int, leg: int) -> None:
        assert _CODEC.decode(_CODEC.encode(gid, leg)) == (gid, leg)

    @pytest.mark.parametrize(
        "tag", ["mcl-00000000001-03", "mcl-05000000042-00", "mcl-00100000000-15"]
    )
    def test_canonical_string_round_trip(self, tag: str) -> None:
        decoded = _CODEC.decode(tag)
        assert decoded is not None
        assert _CODEC.encode(*decoded) == tag

    @pytest.mark.parametrize(
        ("legacy", "padded"),
        [
            ("mcl-1-0", "mcl-00000000001-00"),
            ("mcl-5000000042-3", "mcl-05000000042-03"),
            ("mcl-63999999999-15", "mcl-63999999999-15"),
        ],
    )
    def test_legacy_unpadded_accepted_and_reemitted_padded(self, legacy: str, padded: str) -> None:
        decoded = _CODEC.decode(legacy)
        assert decoded is not None
        assert _CODEC.encode(*decoded) == padded

    def test_canonical_padded_decodes(self) -> None:
        assert _CODEC.decode("mcl-05000000042-03") == (5 * _SEQ + 42, 3)

    @pytest.mark.parametrize(
        "tag", ["", "foo", "mcl-", "mcl--1", "mcl-x-1", "xcl-1-0", "mcl-1", "mcl-1-0-0"]
    )
    def test_foreign_or_malformed_is_none(self, tag: str) -> None:
        assert _CODEC.decode(tag) is None


class TestSlotHelpers:
    @pytest.mark.parametrize(
        ("slot", "seq"),
        [(0, 0), (0, _SEQ - 1), (1, 0), (5, 42), (_SLOTS - 1, _SEQ - 1)],
    )
    def test_compose_split_round_trip(self, slot: int, seq: int) -> None:
        compose = _CODEC.compose_group_id
        gid = compose(slot, seq)
        assert gid == _gid(slot, seq)
        assert _CODEC.split_group_id(gid) == (slot, seq)

    @pytest.mark.parametrize("slot", [-1, _SLOTS, 1000])
    def test_compose_slot_out_of_range(self, slot: int) -> None:
        with pytest.raises(ValueError):
            _CODEC.compose_group_id(slot, 0)

    @pytest.mark.parametrize("seq", [-1, _SEQ, 10 * _SEQ])
    def test_compose_seq_out_of_range(self, seq: int) -> None:
        with pytest.raises(ValueError):
            _CODEC.compose_group_id(0, seq)

    @pytest.mark.parametrize("gid", [-1, _SLOTS * _SEQ])
    def test_split_gid_out_of_range(self, gid: int) -> None:
        with pytest.raises(ValueError):
            _CODEC.split_group_id(gid)


# ---------------------------------------------------------------------------
# max_gid_for_slot read-back
# ---------------------------------------------------------------------------


def _info(txid: str, cl_ord_id: str | None, status: str = "open") -> OrderInfo:
    raw: dict[str, Any] = _order_info_raw(txid=txid, status=status)
    if cl_ord_id is not None:
        raw["cl_ord_id"] = cl_ord_id
    return OrderInfo.model_validate(raw)


class _Venue(LegLookupMixin):
    """Fake venue: canned open/closed orders, optionally raising."""

    def __init__(
        self,
        open_tags: list[str | None] | None = None,
        closed_tags: list[str | None] | None = None,
        *,
        open_error: Exception | None = None,
        closed_error: Exception | None = None,
    ) -> None:
        self._open = {f"O{i}": _info(f"O{i}", t) for i, t in enumerate(open_tags or [])}
        self._closed = {
            f"C{i}": _info(f"C{i}", t, "closed") for i, t in enumerate(closed_tags or [])
        }
        self._open_error = open_error
        self._closed_error = closed_error

    async def get_open_orders(self, *args: Any, **kwargs: Any) -> dict[str, OrderInfo]:
        if self._open_error is not None:
            raise self._open_error
        return self._open

    async def get_closed_orders(self, *args: Any, **kwargs: Any) -> dict[str, OrderInfo]:
        if self._closed_error is not None:
            raise self._closed_error
        return self._closed


def _tag(slot: int, seq: int, leg: int = 0) -> str:
    return _CODEC.encode(_gid(slot, seq), leg)


class TestMaxGidForSlot:
    async def test_max_across_open_and_closed(self) -> None:
        venue = _Venue([_tag(3, 10), _tag(3, 50)], [_tag(3, 70), _tag(3, 5)])
        assert await venue.max_gid_for_slot(3) == _gid(3, 70)

    async def test_open_only_and_closed_only(self) -> None:
        assert await _Venue([_tag(2, 9)]).max_gid_for_slot(2) == _gid(2, 9)
        assert await _Venue([], [_tag(2, 8)]).max_gid_for_slot(2) == _gid(2, 8)

    async def test_ignores_other_slots(self) -> None:
        venue = _Venue([_tag(4, 999), _tag(2, 1)], [_tag(5, 7)])
        assert await venue.max_gid_for_slot(2) == _gid(2, 1)

    async def test_none_when_no_match(self) -> None:
        assert await _Venue([_tag(4, 1)], [_tag(5, 1)]).max_gid_for_slot(2) is None

    async def test_none_when_empty(self) -> None:
        assert await _Venue().max_gid_for_slot(0) is None

    async def test_none_when_only_foreign_ids(self) -> None:
        venue = _Venue(["abc", None, "uuid-1234"], ["not-mcl", "mcl-x-y"])
        assert await venue.max_gid_for_slot(0) is None

    async def test_legacy_unpadded_tags_count(self) -> None:
        venue = _Venue([f"mcl-{_gid(1, 33)}-0"], [f"mcl-{_gid(1, 12)}-1"])
        assert await venue.max_gid_for_slot(1) == _gid(1, 33)

    async def test_slot_zero_includes_small_legacy_gids(self) -> None:
        assert await _Venue(["mcl-7-0"]).max_gid_for_slot(0) == 7

    async def test_open_error_propagates(self) -> None:
        venue = _Venue([_tag(1, 1)], open_error=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            await venue.max_gid_for_slot(1)

    async def test_closed_error_propagates(self) -> None:
        venue = _Venue([_tag(1, 1)], closed_error=RuntimeError("history down"))
        with pytest.raises(RuntimeError, match="history down"):
            await venue.max_gid_for_slot(1)

    @pytest.mark.parametrize("slot", [-1, _SLOTS])
    async def test_slot_out_of_range_raises(self, slot: int) -> None:
        with pytest.raises(ValueError):
            await _Venue().max_gid_for_slot(slot)


# ---------------------------------------------------------------------------
# Full slot/seq round-trip and encode/decode error semantics (#362)
# ---------------------------------------------------------------------------


class TestSlotSeqEdgeRoundTrip:
    @pytest.mark.parametrize("seq", [0, _SEQ - 1])
    @pytest.mark.parametrize("slot", range(_SLOTS))
    def test_every_slot_round_trips_at_seq_edges(self, slot: int, seq: int) -> None:
        gid = _CODEC.compose_group_id(slot, seq)
        assert _CODEC.split_group_id(gid) == (slot, seq)
        for leg in (0, _LEG_MAX):
            tag = _CODEC.encode(gid, leg)
            assert len(tag) <= 18
            assert re.fullmatch(r"mcl-\d{11}-\d{2}", tag)
            assert _CODEC.decode(tag) == (gid, leg)
            assert _CODEC.decode(f"mcl-{gid}-{leg}") == (gid, leg)


class TestEncodeErrorSemantics:
    @pytest.mark.parametrize("bad_gid", ["5", True])
    def test_non_int_gid_raises_type_error(self, bad_gid: Any) -> None:
        with pytest.raises(TypeError):
            _CODEC.encode(bad_gid, 0)

    @pytest.mark.parametrize("bad_leg", ["0", True, 1.0, None])
    def test_non_int_leg_index_raises_type_error(self, bad_leg: Any) -> None:
        with pytest.raises(TypeError):
            _CODEC.encode(5, bad_leg)

    def test_gid_above_max_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            _CODEC.encode(_CODEC.max_group_id + 1, 0)

    def test_decode_garbage_returns_none(self) -> None:
        assert _CODEC.decode("garbage") is None
