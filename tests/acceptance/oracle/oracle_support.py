"""Shared helpers for the T7 oracle rows.

Expected values come only from the stored sources and fixtures loaded here. Nothing in
this module reads a value from the connector under test. The fakes only replay stored
fixtures or record what the connector sent.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from market_connector.exchanges.kraken.kraken_gateway import KrakenGateway
from market_connector.transport.response import Response

if TYPE_CHECKING:
    from collections.abc import Callable

ORACLE_DIR = Path(__file__).resolve().parent
SPEC_SOURCE_ID = "kraken-openapi-spot-rest"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm(text: str) -> str:
    return " ".join(text.split())


def source_text(source_id: str) -> str:
    """Stored doc copy as text; asserts it still matches its INDEX.toml sha256."""
    index = tomllib.loads((ORACLE_DIR / "sources" / "INDEX.toml").read_text(encoding="utf-8"))
    entry = next(e for e in index["source"] if e["id"] == source_id)
    path = ORACLE_DIR / "sources" / entry["file"]
    assert _sha256(path) == entry["sha256"], f"stored copy {source_id} does not match INDEX sha256"
    return path.read_text(encoding="utf-8")


def quote(quote_id: str) -> str:
    """Return the quote text after asserting it is still present in its stored source."""
    data = tomllib.loads((ORACLE_DIR / "quotes.toml").read_text(encoding="utf-8"))
    entry = next(q for q in data["quote"] if q["id"] == quote_id)
    assert _norm(entry["text"]) in _norm(source_text(entry["source"])), (
        f"quote {quote_id} is no longer present in source {entry['source']}"
    )
    return str(entry["text"])


def fixture(name: str, sha256: str) -> dict[str, Any]:
    """Recorded fixture as parsed JSON; asserts the file matches INDEX.toml and ``sha256``."""
    index = tomllib.loads((ORACLE_DIR / "fixtures" / "INDEX.toml").read_text(encoding="utf-8"))
    entry = next(e for e in index["fixture"] if e["name"] == name)
    path = ORACLE_DIR / entry["file"]
    assert _sha256(path) == sha256 == entry["sha256"], f"fixture {name} hash mismatch"
    parsed: dict[str, Any] = json.loads(path.read_bytes())
    assert parsed["error"] == []
    return parsed


def private_fixture(name: str, sha256: str) -> dict[str, Any]:
    """Owner-recorded private fixture, resolved by ``name`` through fixtures/INDEX.toml.

    The file must match the INDEX sha256 and the pinned ``sha256`` (also covered by
    MANIFEST.sha256). Only a complete recording by tools/record_private.py is accepted.
    """
    index = tomllib.loads((ORACLE_DIR / "fixtures" / "INDEX.toml").read_text(encoding="utf-8"))
    entry = next(e for e in index["fixture"] if e["name"] == name)
    path = ORACLE_DIR / entry["file"]
    assert _sha256(path) == sha256 == entry["sha256"], f"private fixture {name} hash mismatch"
    parsed: dict[str, Any] = json.loads(path.read_bytes())
    provenance = parsed["provenance"]
    assert provenance["complete"] is True
    # The emitting tool must be the one the INDEX entry pins (same version and hash).
    assert str(provenance["tool"]).endswith(entry["tool"]), "fixture tool != INDEX tool"
    assert str(provenance["tool"]).endswith("tools/record_private.py")
    assert provenance["tool_version"] == entry["tool_version"], "tool_version != INDEX"
    assert provenance["tool_sha256"] == entry["tool_sha256"], "tool_sha256 != INDEX"
    assert isinstance(parsed["steps"], list)
    assert parsed["steps"], "private fixture has no steps"
    for step in parsed["steps"]:
        assert isinstance(step, dict)
        assert {"step", "endpoint", "request", "response"} <= set(step)
    assert isinstance(parsed["findings"], dict)
    return parsed


def fixture_steps(parsed: dict[str, Any], step: str) -> list[dict[str, Any]]:
    """ALL recorded steps named ``step`` or ``step_<n>`` (the recorder suffixes repeats)."""
    pattern = re.compile(rf"^{re.escape(step)}(_\d+)?$")
    found = [s for s in parsed["steps"] if pattern.match(s["step"])]
    assert found, f"no step {step!r} in private fixture"
    return found


def fixture_step(parsed: dict[str, Any], step: str) -> dict[str, Any]:
    """The single recorded step named exactly ``step`` of a private fixture."""
    (found,) = [s for s in parsed["steps"] if s["step"] == step]
    return found


def spec_block(start_regex: str, end_regex: str) -> str:
    """The stored OpenAPI text from ``start_regex`` to the next ``end_regex`` match."""
    text = source_text(SPEC_SOURCE_ID)
    start = re.search(start_regex, text)
    assert start is not None, f"spec anchor not found: {start_regex}"
    end = re.search(end_regex, text[start.end() :])
    assert end is not None, f"spec end anchor not found: {end_regex}"
    return text[start.start() : start.end() + end.start()]


def enum_values(block: str) -> list[str]:
    """Values of the first ``enum:`` list inside ``block``."""
    match = re.search(r"enum:\n((?:\s+- .+\n)+)", block)
    assert match is not None, "no enum in block"
    return [line.strip()[2:] for line in match.group(1).splitlines()]


def backticked(text: str) -> set[str]:
    """Names in backticks inside ``text``."""
    return set(re.findall(r"`([a-z-]+)`", text))


class FakeRest:
    """REST double: ``responder(endpoint, body)`` returns the raw reply; calls are recorded."""

    def __init__(self, responder: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._responder = responder
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def request(
        self,
        endpoint_name: str,
        data: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        **_: Any,
    ) -> Response:
        body = dict(data or params or {})
        self.calls.append((endpoint_name, body))
        return Response(
            raw=self._responder(endpoint_name, body),
            status_code=200,
            headers=httpx.Headers(),
            _endpoint=endpoint_name,
        )

    def bodies(self, endpoint: str) -> list[dict[str, Any]]:
        return [b for name, b in self.calls if name == endpoint]


def make_gateway(rest: FakeRest) -> KrakenGateway:
    """A started gateway wired to ``rest`` (no network)."""
    gateway = KrakenGateway(api_key="k", secret_key="c2VjcmV0")
    gateway._rest = rest  # type: ignore[assignment]
    gateway._started = True
    return gateway


def replay(replies: dict[str, dict[str, Any]]) -> FakeRest:
    """A FakeRest answering each endpoint with a fixed raw reply.

    Every call gets its own deep copy, so the connector can never mutate the originals the
    rows compute their expectations from.
    """

    def _respond(endpoint: str, _body: dict[str, Any]) -> dict[str, Any]:
        return copy.deepcopy(replies[endpoint])

    return FakeRest(_respond)
