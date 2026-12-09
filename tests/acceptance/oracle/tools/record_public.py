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
import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import tomllib
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlparse

try:
    import fcntl
except ImportError:  # Windows: a lock file replaces flock
    fcntl = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from collections.abc import Iterator

LOCK_WAIT_S = 10.0
PRIVATE_PREFIX = "kraken-private-"
JOURNAL_NAME = ".record.journal"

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


CORE_KEYS = ("name", "url", "recorded_utc", "sha256", "file")
BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")


def _toml_str(value: str) -> str:
    escapes = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\t": "\\t", "\r": "\\r", "\b": "\\b"}
    escapes["\f"] = "\\f"
    out = []
    for ch in value:
        if ch in escapes:
            out.append(escapes[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_value(value: Any) -> str:  # noqa: ANN401
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return _toml_str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in value) + "]"
    raise ValueError(f"cannot write {type(value).__name__} to INDEX.toml")


def _toml_key(key: str) -> str:
    return key if BARE_KEY_RE.fullmatch(key) else _toml_str(key)


def _index_block(entry: dict[str, Any]) -> str:
    """One INDEX.toml block: core keys first, then every other key of the entry."""
    keys = [*CORE_KEYS, *(k for k in entry if k not in CORE_KEYS)]
    return "\n[[fixture]]\n" + "".join(f"{_toml_key(k)} = {_toml_value(entry[k])}\n" for k in keys)


def _fsync_dir(directory: Path) -> None:
    """Make a rename durable. Windows cannot open a directory; everywhere else it is synced."""
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _replace_atomically(path: Path, data: bytes) -> None:
    """Temp file next to `path`, fsync, os.replace, then fsync the directory."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    _fsync_dir(path.parent)


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists. Windows cannot tell safely: always True there."""
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists but belongs to someone else
    return True


def _lock_holder_gone(lock_path: Path) -> int | None:
    """The pid in a fallback lock file when that process is dead; None when held or unreadable."""
    try:
        pid = int(lock_path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and not _pid_alive(pid) else None


def acquire_lock_file(lock_path: Path, wait_s: float) -> None:
    """Take the fcntl-free lock: a file holding our pid, created whole (never empty) by a link.

    A lock whose holder died (SIGKILL leaves no finally) is detected by its pid and broken, so a
    crashed process never strands it. FileExistsError when it stays held for `wait_s`.
    """
    deadline = time.monotonic() + wait_s
    while True:
        fd, tmp = tempfile.mkstemp(
            dir=lock_path.parent, prefix=f".{lock_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(str(os.getpid()))
            os.link(tmp, lock_path)
            return
        except FileExistsError:
            dead = _lock_holder_gone(lock_path)
            if dead is not None and _lock_holder_gone(lock_path) == dead:
                with contextlib.suppress(FileNotFoundError):
                    lock_path.unlink()
                continue
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
        finally:
            os.unlink(tmp)


@contextlib.contextmanager
def index_lock(path: Path) -> Iterator[None]:
    """Exclusive lock for the directory of `path` (flock; a lock file where fcntl is absent)."""
    if fcntl is not None:
        lock_fd = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(lock_fd)  # closing the descriptor releases the lock
        return
    lock_path = path.parent / f".{path.name}.lock"
    try:
        acquire_lock_file(lock_path, LOCK_WAIT_S)
    except FileExistsError:
        raise RuntimeError("the index is locked by another writer") from None
    try:
        yield
    finally:
        os.unlink(lock_path)


def _read_entries(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {e["name"]: e for e in data.get("fixture", [])}


def _is_private(entry: dict[str, Any]) -> bool:
    return str(entry.get("name", "")).startswith(PRIVATE_PREFIX) or str(
        entry.get("url", "")
    ).startswith("private:")


def _refuse_private_name(name: str, path: Path) -> None:
    existing = _read_entries(path).get(name)
    if existing is not None and _is_private(existing):
        raise ValueError(f"refusing {name!r}: it belongs to a private fixture entry")


def _write_entries(path: Path, entries: dict[str, dict[str, Any]]) -> None:
    text = HEADER + "".join(_index_block(entries[n]) for n in sorted(entries))
    _replace_atomically(path, text.encode("utf-8"))


def _merge_entry(entry: dict[str, Any], path: Path) -> None:
    """Merge `entry` into the index; the caller holds the lock."""
    entries = _read_entries(path)
    _refuse_private_name(entry["name"], path)
    entries[entry["name"]] = {**entries.get(entry["name"], {}), **entry}
    _write_entries(path, entries)


def _sha_of(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def repair_journal(index_path: Path) -> None:
    """Finish or undo an interrupted record(); the caller holds the lock.

    The journal names the entry being written and the one it replaces. The fixture file is the
    truth: when it already has the new bytes the index gets the new entry, otherwise the old one.
    """
    journal = index_path.parent / JOURNAL_NAME
    if not journal.is_file():
        return
    data = json.loads(journal.read_text(encoding="utf-8"))
    entry, old = data["entry"], data["old"]
    name = entry["name"]
    written = _sha_of(index_path.parent / f"{name}.json") == entry["sha256"]
    wanted = entry if written else old
    entries = _read_entries(index_path)
    if entries.get(name) != wanted:
        if wanted is None:
            del entries[name]
        else:
            entries[name] = wanted
        _write_entries(index_path, entries)
    journal.unlink()
    _fsync_dir(index_path.parent)


def update_index(entry: dict[str, Any], path: Path = INDEX_PATH) -> None:
    """Merge `entry` into the index: exclusive lock, re-read under it, temp file + os.replace.

    On a name collision the incoming fields win and the existing extra fields are kept. A
    name that belongs to a private entry is refused.
    """
    with index_lock(path):
        repair_journal(path)
        _merge_entry(entry, path)


def _commit(entry: dict[str, Any], raw: bytes) -> None:
    """Journal, then index, then fixture; a crash or failure in between is repaired or undone."""
    entries = _read_entries(INDEX_PATH)
    old = entries.get(entry["name"])
    entries[entry["name"]] = {**(old or {}), **entry}
    intent = {"entry": entries[entry["name"]], "old": old}
    try:
        _replace_atomically(INDEX_PATH.parent / JOURNAL_NAME, json.dumps(intent).encode("utf-8"))
        _write_entries(INDEX_PATH, entries)
        _replace_atomically(FIXTURES_DIR / f"{entry['name']}.json", raw)
    except Exception:
        with contextlib.suppress(Exception):
            repair_journal(INDEX_PATH)  # else the next writer does it
        raise
    repair_journal(INDEX_PATH)  # complete: drops the journal


def record(name: str, url: str) -> dict[str, str]:
    if not NAME_RE.match(name):
        raise ValueError(f"invalid fixture name: {name!r}")
    raw = fetch(url)
    check_response(raw, url)
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        "name": name,
        "url": url,
        "recorded_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "file": f"fixtures/{name}.json",
    }
    with index_lock(INDEX_PATH):
        repair_journal(INDEX_PATH)
        _refuse_private_name(name, INDEX_PATH)
        _commit(entry, raw)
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
