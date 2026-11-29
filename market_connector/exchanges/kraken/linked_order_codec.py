"""Kraken ``cl_ord_id`` codec for linked-order (group, leg) identifiers.

Format: ``mcl-{group_id:011d}-{leg_index:02d}`` (see ``PrefixedLinkIdCodec``); legacy
unpadded ``mcl-<group_id>-<leg_index>`` tags are accepted on parse.

Carrier: Kraken AddOrder ``cl_ord_id``, free-format ASCII up to 18 characters,
unique among OPEN orders per client. It is used instead of ``userref`` because
negative userrefs are undocumented and the positive half is the connector's
per-order userref counter (``hb_compat/kraken_connector_core.py``
``_assign_userref``).

``cl_ord_id`` is MUTUALLY EXCLUSIVE with ``userref`` on AddOrder, so linked legs
carry no userref. Placement wiring and lost-create recovery keyed on
``cl_ord_id`` are tracked in hb-market-connector#255. Non-linked orders keep the
userref path.

Capacity: the 18-character cap allows ``4 + 11 + 1 + 2`` characters, so
``GROUP_ID_MAX`` is 99_999_999_999. ``encode`` raises ``ValueError`` above it
before any request goes out (strategy-framework's pre-place round-trip turns it
into ``LinkIdCodecError``). SF's group counter is monotonic, so this is a hard
ceiling (about 10^11) unless SF adds id reuse.

Uniqueness: Kraken requires uniqueness only among open orders. If group ids are
ever reused, a decoded tag is authoritative only for OPEN orders and for closed
orders newer than the group's creation.

Foreign ``cl_ord_id`` values fail the prefix filter and decode to ``None``,
which strategy-framework orphan-cancel safety relies on.
"""

from __future__ import annotations

import re

from market_connector.exchanges._prefixed_link_codec import PrefixedLinkIdCodec

__all__ = ["KrakenClOrdIdLinkCodec", "KrakenUserrefLinkCodec"]


SLOT_CAP = 64
SEQ_RADIX = 10**9
_GID_DIGITS = 11
_LEG_DIGITS = 2
_TAG_RE = re.compile(r"mcl-(?:([0-9]{11})-([0-9]{2})|(0|[1-9][0-9]*)-(0|[1-9][0-9]*))")


def _require_int(name: str, value: object) -> None:
    """Raise ``ValueError`` unless ``value`` is a plain ``int`` (no ``bool``/``float``)."""
    if type(value) is not int:
        raise ValueError(f"{name} must be an int, got {type(value).__name__}")


class KrakenClOrdIdLinkCodec(PrefixedLinkIdCodec):
    """Encode/decode (group_id, leg_index) as a Kraken ``cl_ord_id`` (<= 18 chars).

    Canonical layout: ``mcl-{gid:011d}-{leg:02d}`` where ``gid = slot * 10**9 + seq``
    (slot in [0, 64), seq in [0, 10**9)). Legacy unpadded ``mcl-<int>-<int>`` tags are
    still accepted on parse and decode to the same (gid, leg).
    """

    GROUP_ID_MAX: int = 99_999_999_999

    @property
    def max_group_id(self) -> int:
        """Largest encodable group id (``GROUP_ID_MAX``)."""
        return self.GROUP_ID_MAX

    def encode(self, group_id: int, leg_index: int) -> str:
        """Return the padded tag ``mcl-{gid:011d}-{leg:02d}`` (validated by the base)."""
        super().encode(group_id, leg_index)
        return f"{self.PREFIX}{group_id:0{_GID_DIGITS}d}-{leg_index:0{_LEG_DIGITS}d}"

    def decode(self, tag: str | int) -> tuple[int, int] | None:
        """Parse a canonical padded or legacy unpadded tag; foreign or malformed -> ``None``."""
        if not isinstance(tag, str):
            return None
        match = _TAG_RE.fullmatch(tag)
        if match is None:
            return None
        padded_gid, padded_leg, legacy_gid, legacy_leg = match.groups()
        group_id, leg = int(padded_gid or legacy_gid), int(padded_leg or legacy_leg)
        if leg > self.LEG_INDEX_MAX or group_id > self.GROUP_ID_MAX:
            return None
        return group_id, leg

    def compose_group_id(self, slot: int, seq: int) -> int:
        """Return ``slot * 10**9 + seq``; ValueError unless slot in [0, 64), seq in [0, 10**9)."""
        _require_int("slot", slot)
        _require_int("seq", seq)
        if not 0 <= slot < SLOT_CAP:
            raise ValueError(f"slot {slot} out of range [0, {SLOT_CAP})")
        if not 0 <= seq < SEQ_RADIX:
            raise ValueError(f"seq {seq} out of range [0, {SEQ_RADIX})")
        return slot * SEQ_RADIX + seq

    def split_group_id(self, group_id: int) -> tuple[int, int]:
        """Return ``(slot, seq)``; ValueError unless group_id in [0, 64 * 10**9)."""
        _require_int("group_id", group_id)
        if not 0 <= group_id < SLOT_CAP * SEQ_RADIX:
            raise ValueError(f"group_id {group_id} out of range [0, {SLOT_CAP * SEQ_RADIX})")
        return divmod(group_id, SEQ_RADIX)


class KrakenUserrefLinkCodec:
    """Encode/decode (group_id, leg_index) as a Kraken int32 ``userref``.

    Layout: ``-(1 + ((group_id << 4) | leg_index))``, a negative int32 (-2**31..-1). The
    group id (27 bits) is high, the leg index (4 bits) low. The codec uses negative space
    because the connector core's per-order counter only ever produces non-negative
    userrefs, so the two never collide, and Kraken accepts and echoes negative userrefs
    (live-verified 2026-11-18). ``userref`` and ``cl_ord_id`` are mutually exclusive on
    AddOrder, so a bracket entry carries a userref tag and lost-reply recovery runs
    through the existing userref resolver (``get_open_orders(userref=...)``).

    Every value >= 0 and anything out of int32 range is foreign and decodes to ``None``.

    Capacity: ``GROUP_ID_MAX`` is 2**27 - 1 (about 1.3e8 groups); ``encode`` raises
    ``ValueError`` above it. Satisfies strategy-framework's ``LinkedOrderIdCodec`` and
    ``BoundedLinkIdCodec`` (``max_group_id``).
    """

    LEG_BITS = 4
    LEG_INDEX_MAX = (1 << LEG_BITS) - 1
    GROUP_ID_MAX = (1 << 27) - 1
    _INT32_MIN = -(2**31)

    @property
    def max_group_id(self) -> int:
        """The largest group id ``encode`` accepts."""
        return self.GROUP_ID_MAX

    def encode(self, group_id: int, leg_index: int) -> int:
        """Return the int32 userref for ``(group_id, leg_index)``.

        Raises:
            ValueError: If either argument is not a plain ``int`` (``bool`` included) or is
                outside its range (never wrapped or clamped).
        """
        for name, value in (("group_id", group_id), ("leg_index", leg_index)):
            if type(value) is not int:
                raise ValueError(f"{name} must be an int, got {type(value).__name__}")
        if not 0 <= group_id <= self.GROUP_ID_MAX:
            raise ValueError(f"group_id {group_id} outside 0..{self.GROUP_ID_MAX}")
        if not 0 <= leg_index <= self.LEG_INDEX_MAX:
            raise ValueError(f"leg_index {leg_index} outside 0..{self.LEG_INDEX_MAX}")
        return -(1 + ((group_id << self.LEG_BITS) | leg_index))

    def decode(self, tag: str | int) -> tuple[int, int] | None:
        """Return ``(group_id, leg_index)``, or ``None`` for a foreign tag."""
        if type(tag) is not int or not self._INT32_MIN <= tag < 0:
            return None
        body = -tag - 1
        return body >> self.LEG_BITS, body & self.LEG_INDEX_MAX
