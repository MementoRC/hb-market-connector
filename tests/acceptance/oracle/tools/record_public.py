"""Record raw Kraken PUBLIC REST responses as oracle fixtures (stdlib only).

Network is used only here and in snapshot_docs.py. Only GET requests to
https://api.kraken.com/0/public/ are allowed. No auth headers are ever sent
or stored.

REST pair format: use the REST altname (e.g. XBTUSD, ETHUSD), NOT the WebSocket
wsname (XBT/USD). A wsname-style pair makes Kraken answer
{"error":["EQuery:Unknown asset pair"]}; the recorder then fails and stores
nothing. A non-empty "error" array in any response is always a hard failure.

Usage:
    python -I record_public.py assetpairs [--pair XBTUSD,ETHUSD] [--name NAME]
    python -I record_public.py ticker --pair XBTUSD [--name NAME]
    python -I record_public.py depth --pair XBTUSD --count 10 [--name NAME]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode, urlparse

ORACLE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = ORACLE_DIR / "fixtures"
INDEX_PATH = FIXTURES_DIR / "INDEX.toml"
BASE = "https://api.kraken.com/0/public/"
HEADER = (
    "# Recorded public fixtures (raw response bytes). Managed by tools/record_public.py.\n"
    "# Fields: name, url, recorded_utc, sha256, file.\n"
)
ENDPOINTS = {"assetpairs": "AssetPairs", "ticker": "Ticker", "depth": "Depth"}
NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def validate_url(url: str) -> None:
    """Refuse anything but a public Kraken REST path (private paths always refused)."""
    parsed = urlparse(url)
    path = parsed.path.lower()
    if "/private" in path:
        raise ValueError(f"refusing private endpoint: {url}")
    if parsed.scheme != "https" or parsed.netloc != "api.kraken.com":
        raise ValueError(f"refusing non-Kraken URL: {url}")
    if parsed.path not in {f"/0/public/{name}" for name in ENDPOINTS.values()}:
        raise ValueError(f"refusing path outside AssetPairs/Ticker/Depth: {url}")


def build_url(endpoint: str, pair: str | None, count: int | None) -> str:
    params: dict[str, str] = {}
    if pair:
        params["pair"] = pair
    if count is not None:
        params["count"] = str(count)
    query = f"?{urlencode(params)}" if params else ""
    url = f"{BASE}{ENDPOINTS[endpoint]}{query}"
    validate_url(url)
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: a public Kraken endpoint must answer directly."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN201
        raise RuntimeError(f"refusing redirect ({code}) from {req.full_url} to {newurl}")


def fetch(url: str) -> bytes:
    validate_url(url)
    request = urllib.request.Request(url, method="GET", headers={"User-Agent": "oracle-record/1"})  # noqa: S310
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(request, timeout=30) as response:
        data: bytes = response.read()
    return data


def check_response(raw: bytes, url: str) -> None:
    """Fail loudly (nothing stored) unless the body is a JSON object, error == [], with a result."""
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"non-JSON response from {url}: {raw[:200]!r}") from exc
    if not isinstance(body, dict):
        raise RuntimeError(f"response from {url} is not a JSON object; nothing stored")
    if body.get("error") != []:
        raise RuntimeError(f"Kraken returned error {body.get('error')!r} for {url}; nothing stored")
    if "result" not in body:
        raise RuntimeError(f"response from {url} has no 'result'; nothing stored")


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def update_index(entry: dict[str, str], path: Path = INDEX_PATH) -> None:
    entries: dict[str, dict[str, str]] = {}
    if path.is_file():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        entries = {e["name"]: e for e in data.get("fixture", [])}
    entries[entry["name"]] = entry
    parts = [HEADER]
    for name in sorted(entries):
        e = entries[name]
        parts.append(
            "\n[[fixture]]\n"
            f'name = "{_esc(e["name"])}"\n'
            f'url = "{_esc(e["url"])}"\n'
            f'recorded_utc = "{_esc(e["recorded_utc"])}"\n'
            f'sha256 = "{_esc(e["sha256"])}"\n'
            f'file = "{_esc(e["file"])}"\n'
        )
    path.write_text("".join(parts), encoding="utf-8")


def record(name: str, url: str) -> dict[str, str]:
    if not NAME_RE.match(name):
        raise ValueError(f"invalid fixture name: {name!r}")
    raw = fetch(url)
    check_response(raw, url)
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    (FIXTURES_DIR / f"{name}.json").write_bytes(raw)
    entry = {
        "name": name,
        "url": url,
        "recorded_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file": f"fixtures/{name}.json",
    }
    update_index(entry)
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("endpoint", choices=sorted(ENDPOINTS))
    parser.add_argument("--pair", help="REST altname, e.g. XBTUSD (not XBT/USD)")
    parser.add_argument("--count", type=int, help="depth count")
    parser.add_argument("--name", help="fixture name (default derived)")
    args = parser.parse_args(argv)
    if args.endpoint in ("ticker", "depth") and not args.pair:
        parser.error(f"{args.endpoint} requires --pair")
    if args.count is not None and args.endpoint != "depth":
        parser.error("--count applies to depth only")
    url = build_url(args.endpoint, args.pair, args.count)
    default = "-".join(
        p
        for p in (
            "kraken",
            args.endpoint,
            re.sub(r"[^A-Za-z0-9]+", "", args.pair or ""),
            str(args.count) if args.count is not None else "",
        )
        if p
    )
    entry = record(args.name or default, url)
    print(f"recorded {entry['file']} sha256={entry['sha256']}")
    print("now run: pixi run oracle-manifest")
    return 0


if __name__ == "__main__":
    sys.exit(main())
