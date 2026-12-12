"""Shared IB execution-id and fill-time helpers (transport and the ib_probe script)."""

from __future__ import annotations

from datetime import UTC, datetime

# ib_async's default Execution.time when the broker supplies none (Unix epoch, UTC).
_IB_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def parse_exec_id(exec_id: str) -> tuple[str, int]:
    """Split an execId into ``(base, revision)``.

    IB re-sends a corrected execution with the same prefix and a new final numeric
    ``.NN`` segment. Only an all-digit ASCII final segment is a revision; anything
    else is its own group with revision -1.
    """
    segments = exec_id.split(".")
    tail = segments[-1]
    if len(segments) >= 2 and tail and tail.isascii() and tail.isdigit():
        return ".".join(segments[:-1]), int(tail)
    return exec_id, -1


def effective_fill_time(
    execution_time: datetime | None, fill_time: datetime | None
) -> datetime | None:
    """The first of the two times that is set and after the IB epoch; None when neither is.

    Naive datetimes are read as UTC. The epoch means "not provided" and is never a fill time.
    """
    for candidate in (execution_time, fill_time):
        if candidate is None:
            continue
        aware = candidate if candidate.tzinfo is not None else candidate.replace(tzinfo=UTC)
        if aware > _IB_EPOCH:
            return aware
    return None
