"""Tamper-evidence manifest for the protected oracle store (stdlib only).

Entries are repo-relative posix paths of the files git tracks under the oracle
directory, hashed from their git INDEX blobs (not the working tree). Files must
be staged (`git add`) before --write; untracked files are ignored.

Usage:
    python -I tests/acceptance/oracle/tools/manifest.py --write
    python -I tests/acceptance/oracle/tools/manifest.py --verify
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

ORACLE_DIR = Path(__file__).resolve().parents[1]
MANIFEST_NAME = "MANIFEST.sha256"
GITLINK_MODE = "160000"


class GitError(RuntimeError):
    """git is unavailable, or the oracle directory is not inside a git repo."""


def _git(*args: str, stdin: bytes | None = None) -> bytes:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=ORACLE_DIR,
            input=stdin,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GitError(f"cannot run git: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise GitError(f"git {' '.join(args[:2])} failed: {detail}")
    return proc.stdout


def _prefix() -> str:
    root = Path(_git("rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
    return ORACLE_DIR.relative_to(root).as_posix() + "/"


def _index_entries(prefix: str) -> dict[str, str]:
    """Return {repo-relative path: index blob object id}, manifest excluded."""
    # cwd is ORACLE_DIR, so "." is the oracle dir and --full-name yields repo-relative paths.
    raw = _git("ls-files", "-s", "-z", "--full-name", "--", ".").decode("utf-8")
    entries: dict[str, str] = {}
    for record in filter(None, raw.split("\0")):
        meta, _, path = record.partition("\t")
        mode, oid, stage = meta.split(" ")
        if stage != "0":
            raise GitError(f"unmerged index entry: {path}")
        if mode == GITLINK_MODE or path == f"{prefix}{MANIFEST_NAME}":
            continue
        entries[path] = oid
    return entries


def _blob_digests(oids: list[str]) -> list[str]:
    """sha256 of each blob's bytes via one `git cat-file --batch` call."""
    out = _git("cat-file", "--batch", stdin="".join(f"{o}\n" for o in oids).encode())
    digests: list[str] = []
    pos = 0
    for oid in oids:
        newline = out.index(b"\n", pos)
        header = out[pos:newline].decode("ascii").split(" ")
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            raise GitError(f"unexpected cat-file output for {oid}: {' '.join(header)}")
        start = newline + 1
        end = start + int(header[2])
        digests.append(hashlib.sha256(out[start:end]).hexdigest())
        pos = end + 1
    return digests


def compute() -> dict[str, str]:
    """Return {repo-relative posix path: sha256 of the index blob}, sorted."""
    entries = _index_entries(_prefix())
    paths = sorted(entries)
    digests = _blob_digests([entries[p] for p in paths]) if paths else []
    return dict(zip(paths, digests, strict=True))


def read_manifest() -> dict[str, str]:
    manifest = ORACLE_DIR / MANIFEST_NAME
    if not manifest.is_file():
        return {}
    entries: dict[str, str] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        line = line.rstrip("\r")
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


def write() -> int:
    entries = compute()
    body = "".join(f"{digest}  {rel}\n" for rel, digest in entries.items())
    target = ORACLE_DIR / MANIFEST_NAME
    # Write a sibling temp file, then atomically replace, so an interrupted
    # write can never leave a truncated manifest behind.
    tmp = target.with_name(f"{MANIFEST_NAME}.tmp")
    try:
        tmp.write_text(body, encoding="utf-8", newline="\n")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    print(f"wrote {MANIFEST_NAME} ({len(entries)} files)")
    return 0


def verify() -> int:
    if not (ORACLE_DIR / MANIFEST_NAME).is_file():
        print(f"FAIL: {MANIFEST_NAME} is missing", file=sys.stderr)
        return 1
    problems = diff(read_manifest(), compute())
    if problems:
        print("FAIL: oracle store does not match MANIFEST.sha256", file=sys.stderr)
        print("\n".join(problems), file=sys.stderr)
        return 1
    print("oracle manifest OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--write",
        action="store_true",
        help="regenerate MANIFEST.sha256 from staged (git add) files",
    )
    mode.add_argument("--verify", action="store_true", help="fail on any mismatch")
    args = parser.parse_args(argv)
    try:
        return write() if args.write else verify()
    except GitError as exc:
        print(f"FAIL: {exc} (git and a git work tree are required)", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
