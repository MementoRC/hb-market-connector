"""Fails the normal suite if anything under tests/acceptance/oracle/ was tampered with."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ORACLE_DIR = Path(__file__).resolve().parent
MANIFEST_TOOL = ORACLE_DIR / "tools" / "manifest.py"


def test_oracle_manifest_matches() -> None:
    result = subprocess.run(
        [sys.executable, "-I", str(MANIFEST_TOOL), "--verify"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"oracle store tampered:\n{result.stderr}"


def test_manifest_file_present() -> None:
    assert (ORACLE_DIR / "MANIFEST.sha256").is_file()
