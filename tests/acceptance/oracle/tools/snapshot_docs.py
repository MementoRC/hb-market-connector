"""Snapshot exchange documentation pages into sources/files/ (stdlib only).

This is one of two places in the oracle store that uses the network.

Usage:
    python -I snapshot_docs.py kraken-rest-ticker=https://docs.kraken.com/...
    python -I snapshot_docs.py --toml pairs.toml

pairs.toml format:
    [[source]]
    id = "kraken-rest-ticker"
    url = "https://docs.kraken.com/..."
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import tomllib
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

ORACLE_DIR = Path(__file__).resolve().parents[1]
SOURCES_DIR = ORACLE_DIR / "sources"
FILES_DIR = SOURCES_DIR / "files"
INDEX_PATH = SOURCES_DIR / "INDEX.toml"
HEADER = (
    "# Stored documentation copies. Schema and example: see the README.\n"
    "# Managed by tools/snapshot_docs.py; do not hand-edit entries.\n"
)
KNOWN_EXTS = {".html", ".htm", ".json", ".md", ".txt", ".yaml", ".yml", ".pdf"}


def _ext_for(url: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in KNOWN_EXTS else ".html"


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def load_index(path: Path = INDEX_PATH) -> dict[str, dict[str, str]]:
    if not path.is_file():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {entry["id"]: entry for entry in data.get("source", [])}


def write_index(entries: dict[str, dict[str, str]], path: Path = INDEX_PATH) -> None:
    parts = [HEADER]
    for sid in sorted(entries):
        e = entries[sid]
        parts.append(
            "\n[[source]]\n"
            f'id = "{_esc(e["id"])}"\n'
            f'url = "{_esc(e["url"])}"\n'
            f'retrieved_utc = "{_esc(e["retrieved_utc"])}"\n'
            f'sha256 = "{_esc(e["sha256"])}"\n'
            f'file = "{_esc(e["file"])}"\n'
        )
    path.write_text("".join(parts), encoding="utf-8")


ALLOWED_HOSTS = frozenset({"docs.kraken.com"})
SID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


def validate_url(url: str) -> None:
    """https on an allowlisted docs host; no userinfo, port, query or fragment."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"only https URLs are allowed: {url}")
    if parsed.netloc not in ALLOWED_HOSTS:
        raise ValueError(f"host not allowlisted (userinfo and ports are refused): {url}")
    if parsed.query or parsed.fragment or parsed.params:
        raise ValueError(f"query strings, params and fragments are refused: {url}")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects only to URLs that pass the same rules as the original."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN201
        validate_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> bytes:
    validate_url(url)
    request = urllib.request.Request(url, headers={"User-Agent": "oracle-snapshot/1"})  # noqa: S310
    opener = urllib.request.build_opener(_CheckedRedirect)
    with opener.open(request, timeout=60) as response:
        validate_url(response.geturl())
        data: bytes = response.read()
    return data


def snapshot(sid: str, url: str) -> dict[str, str]:
    if not SID_RE.match(sid):
        raise ValueError(f"invalid source id (need ^[a-z0-9][a-z0-9._-]*$): {sid!r}")
    validate_url(url)
    name = f"{sid}{_ext_for(url)}"
    destination = (FILES_DIR / name).resolve()
    if destination.parent != FILES_DIR.resolve():
        raise ValueError(f"destination escapes sources/files: {destination}")
    raw = fetch(url)
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(raw)
    return {
        "id": sid,
        "url": url,
        "retrieved_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file": f"files/{name}",
    }


def collect_pairs(args: argparse.Namespace) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in args.pairs:
        sid, sep, url = item.partition("=")
        if not sep:
            raise SystemExit(f"expected id=url, got: {item}")
        pairs.append((sid, url))
    if args.toml:
        data = tomllib.loads(Path(args.toml).read_text(encoding="utf-8"))
        pairs += [(s["id"], s["url"]) for s in data.get("source", [])]
    return pairs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pairs", nargs="*", help="id=url pairs")
    parser.add_argument("--toml", help="TOML file with [[source]] id/url entries")
    args = parser.parse_args(argv)
    pairs = collect_pairs(args)
    if not pairs:
        parser.error("no (id, url) pairs given")
    entries = load_index()
    for sid, url in pairs:
        entries[sid] = snapshot(sid, url)
        print(f"stored {entries[sid]['file']} sha256={entries[sid]['sha256']}")
    write_index(entries)
    print("now run: pixi run oracle-manifest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
