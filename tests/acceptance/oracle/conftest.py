"""Oracle test isolation: per-user state (the account run lock) never touches the real home."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_user_state(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """HOME and XDG_STATE_HOME point into a per-test temp dir (separate from ``tmp_path``).

    The pair is set once per test, so two recorder copies inside one test (cross-checkout
    contention) still share one state directory, while no test writes under the real
    ~/.local/state. It is NOT inside ``tmp_path``, so tests that list ``tmp_path`` are unaffected.
    """
    root = tmp_path_factory.mktemp("user-state")
    (root / "home").mkdir()
    monkeypatch.setenv("HOME", str(root / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(root / "xdg-state"))
    return root
