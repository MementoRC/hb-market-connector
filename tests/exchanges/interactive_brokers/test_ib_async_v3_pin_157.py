"""Acceptance tests for issue #157 step 4 / #59: pin ib_async to >=3,<4 and retire the canary."""

from __future__ import annotations

import tomllib
from importlib.metadata import version
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
PYPROJECT = REPO_ROOT / "pyproject.toml"
CANARY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ib-async-next.yml"
POLICY_MARKER = "pip-policy: allow (#157"


def _pyproject() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def test_installed_ib_async_is_major_3() -> None:
    """#157 step 4: the installed ib_async is major version 3 or newer."""
    pytest.importorskip("ib_async")
    assert int(version("ib_async").split(".")[0]) >= 3


def test_client_max_version_supports_v3_protocol() -> None:
    """#157 step 4: ib_async's client MaxClientVersion is at least 226."""
    client = pytest.importorskip("ib_async.client")

    cls = getattr(client, "Client", None)
    max_version = getattr(cls, "MaxClientVersion", None)
    assert isinstance(max_version, int)
    assert max_version >= 226


def test_pixi_ib_async_spec_is_pinned_to_v3() -> None:
    """#157 step 4: the interactive-brokers pixi feature pins ib_async to >=3,<4."""
    deps = _pyproject()["tool"]["pixi"]["feature"]["interactive-brokers"]["dependencies"]
    assert deps["ib_async"] == ">=3,<4"


def test_canary_workflow_is_removed() -> None:
    """#157 step 4: the advisory ib-async-next workflow no longer exists."""
    assert not CANARY_WORKFLOW.exists()


def test_canary_pixi_feature_and_environment_are_removed() -> None:
    """#157 step 4: pyproject has no ib-async-next pixi feature or environment."""
    pixi = _pyproject()["tool"]["pixi"]
    assert "ib-async-next" not in pixi.get("feature", {})
    assert "ib-async-next" not in pixi.get("environments", {})


def test_no_ib_async_pip_policy_marker_in_github_dir() -> None:
    """#157 step 4: no file under .github/ carries the ib_async pip-policy marker."""
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / ".github").rglob("*")
        if path.is_file() and POLICY_MARKER in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []
