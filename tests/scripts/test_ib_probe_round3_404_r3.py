"""Red tests, round 3: ib_probe_312.py keeps the newest execution revision (#157, PR #404).

* H2: an older execution revision appended after a newer one must not overwrite it, so unknown
  shares of a stale revision never mask the newest quantity and a stale quantity is never netted.

No IB Gateway needed; IB is faked.
"""

from __future__ import annotations

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ib_probe_312.py"
NEWER_ID = "0001f4e8.6700a1b2.01.02"
OLDER_ID = "0001f4e8.6700a1b2.01.01"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("ib_probe_312", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


@pytest.fixture
def mod() -> Any:
    return _load()


def _fill(exec_id: str, shares: Decimal | None) -> Any:
    execution = SimpleNamespace(execId=exec_id, orderId=7, clientId=958, side="BOT", shares=shares)
    return SimpleNamespace(execution=execution)


def _trade(*fills: Any) -> Any:
    return SimpleNamespace(order=SimpleNamespace(orderId=7, clientId=958), fills=list(fills))


# --------------------------------------------------------------------------- H2


def test_newer_revision_wins_when_older_revision_is_appended_after_it(mod: Any) -> None:
    trade = _trade(_fill(NEWER_ID, Decimal(10)), _fill(OLDER_ID, None))

    assert mod.has_unknown_shares([trade]) is False
    assert mod.net_filled_qty([trade]) == 10
