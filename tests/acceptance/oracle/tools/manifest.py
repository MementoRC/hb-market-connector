"""Tamper-evidence manifest for the protected oracle store (stdlib only).

Usage:
    python -I tests/acceptance/oracle/tools/manifest.py --write
    python -I tests/acceptance/oracle/tools/manifest.py --verify
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

ORACLE_DIR = Path(__file__).resolve().parents[1]
MANIFEST_NAME = "MANIFEST.sha256"


def _is_tracked(path: Path) -> bool:
    rel = path.relative_to(ORACLE_DIR)
    if "__pycache__" in rel.parts or path.suffix == ".pyc":
        return False
    return path.is_file() and rel.as_posix() != MANIFEST_NAME


def compute(root: Path = ORACLE_DIR) -> dict[str, str]:
    """Return {posix relative path: sha256 hex} for every protected file."""
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if _is_tracked(path):
            result[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return result


def read_manifest(root: Path = ORACLE_DIR) -> dict[str, str]:
    manifest = root / MANIFEST_NAME
    if not manifest.is_file():
        return {}
    entries: dict[str, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, _, rel = line.partition("  ")
        entries[rel] = digest
    return entries


def diff(expected: dict[str, str], actual: dict[str, str]) -> list[str]:
    """Return human-readable problems; empty list means the store is intact."""
    problems = [f"MISSING   {rel}" for rel in sorted(expected.keys() - actual.keys())]
    problems += [f"EXTRA     {rel}" for rel in sorted(actual.keys() - expected.keys())]
    problems += [
        f"MODIFIED  {rel}\n    manifest: {expected[rel]}\n    actual:   {actual[rel]}"
        for rel in sorted(expected.keys() & actual.keys())
        if expected[rel] != actual[rel]
    ]
    return problems


def write(root: Path = ORACLE_DIR) -> int:
    entries = compute(root)
    body = "".join(f"{digest}  {rel}\n" for rel, digest in entries.items())
    (root / MANIFEST_NAME).write_text(body, encoding="utf-8")
    print(f"wrote {MANIFEST_NAME} ({len(entries)} files)")
    return 0


def verify(root: Path = ORACLE_DIR) -> int:
    if not (root / MANIFEST_NAME).is_file():
        print(f"FAIL: {MANIFEST_NAME} is missing", file=sys.stderr)
        return 1
    problems = diff(read_manifest(root), compute(root))
    if problems:
        print("FAIL: oracle store does not match MANIFEST.sha256", file=sys.stderr)
        print("\n".join(problems), file=sys.stderr)
        return 1
    print("oracle manifest OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="regenerate MANIFEST.sha256")
    mode.add_argument("--verify", action="store_true", help="fail on any mismatch")
    args = parser.parse_args(argv)
    return write() if args.write else verify()


if __name__ == "__main__":
    sys.exit(main())
