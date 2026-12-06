"""Offline tests for the INDEX.toml writers (tools/record_public.py and tools/record_private.py).

No network, no keys. Every test works on a tmp_path copy of an index. Items P1-P3 and M10 of the
Codex + Sourcery review of #388. The tests call ``update_index(entry, path)`` of each module and
expect the writer to call ``os.replace`` and ``fcntl.flock`` through the module objects (that is,
``import os``/``import fcntl`` then ``os.replace(...)``/``fcntl.flock(...)``).
"""

from __future__ import annotations

import fcntl
import importlib.util
import os
import tomllib
from pathlib import Path
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parent / "tools"


def _load(name: str) -> Any:  # noqa: ANN401
    spec = importlib.util.spec_from_file_location(f"{name}_index_under_test", TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=["record_public", "record_private"])
def writer(request: pytest.FixtureRequest) -> Any:  # noqa: ANN401
    return _load(request.param)


def _entry(name: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "name": name,
        "url": "https://example.invalid/x",
        "recorded_utc": "2026-12-03T00:00:00Z",
        "sha256": "0" * 64,
        "file": f"fixtures/{name}.json",
        **extra,
    }


def _read(path: Path) -> dict[str, dict[str, Any]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {e["name"]: e for e in data.get("fixture", [])}


def _leftovers(directory: Path) -> list[str]:
    """Anything in the directory that is neither the index nor a lock file."""
    return [p.name for p in directory.iterdir() if p.name != "INDEX.toml" and "lock" not in p.name]


OLD_PRIVATE_BLOCK = (
    "[[fixture]]\n"
    'name = "kraken-private-x"\n'
    'url = "private:old"\n'
    'recorded_utc = "2026-12-05"\n'
    f'sha256 = "{"1" * 64}"\n'
    'file = "fixtures/private/x.json"\n'
    'source = "kraken private REST"\n'
    'tool = "tools/record_private.py"\n'
    'tool_version = "4"\n'
    'tool_sha256 = "abc"\n'
)


def test_p1_name_collision_merges_incoming_fields_over_existing_and_keeps_extras(
    tmp_path: Path,
) -> None:
    pub = _load("record_public")
    index = tmp_path / "INDEX.toml"
    index.write_text(OLD_PRIVATE_BLOCK, encoding="utf-8")
    old = _read(index)["kraken-private-x"]
    incoming = {
        "name": "kraken-private-x",
        "url": "private:new",
        "recorded_utc": "2026-12-06",
        "sha256": "2" * 64,
        "file": "fixtures/private/y.json",
    }
    pub.update_index(incoming, index)
    assert _read(index)["kraken-private-x"] == {**old, **incoming}


def test_p1_other_entries_keep_their_extra_fields_on_a_public_rewrite(tmp_path: Path) -> None:
    pub = _load("record_public")
    index = tmp_path / "INDEX.toml"
    index.write_text(OLD_PRIVATE_BLOCK, encoding="utf-8")
    old = _read(index)["kraken-private-x"]
    pub.update_index(_entry("kraken-ticker-XBTUSD"), index)
    after = _read(index)
    assert after["kraken-private-x"] == old
    assert after["kraken-ticker-XBTUSD"] == _entry("kraken-ticker-XBTUSD")


def test_p2_serialization_quotes_escapes_and_round_trips_tricky_values(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
) -> None:
    index = tmp_path / "INDEX.toml"
    entry = {
        "name": 'tricky "name" \\ with\nnewline',
        "url": 'https://x/?a="b"&c=\\d',
        "recorded_utc": "2026-12-05",
        "sha256": "0" * 64,
        "file": "fixtures/a\tb.json",
        "ctl": "\x07bell \x01 unicode é it's",
        "a key with spaces": "quoted key",
        "dotted.key": "not a table",
        'quote"key': "q",
        "count": 3,
        "flag": True,
        "ratio": 1.5,
        "tags": ["a", 'b"c'],
    }
    writer.update_index(entry, index)
    assert _read(index)[entry["name"]] == entry


def test_m10_p3_index_is_written_to_a_temp_file_next_to_it_then_replaced(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tmp_path / "INDEX.toml"
    writer.update_index(_entry("first"), index)
    real_replace = os.replace
    calls: list[tuple[Path, Path]] = []

    def spy(src: Any, dst: Any) -> None:  # noqa: ANN401
        calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy)
    writer.update_index(_entry("second"), index)
    assert len(calls) == 1
    src, dst = calls[0]
    assert dst == index
    assert src != index and src.parent == index.parent
    assert not src.exists()
    assert set(_read(index)) == {"first", "second"}
    assert _leftovers(tmp_path) == []


def test_m10_p3_a_failed_replace_leaves_the_old_index_and_no_temp_file(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tmp_path / "INDEX.toml"
    writer.update_index(_entry("first"), index)
    before = index.read_bytes()

    def boom(src: Any, dst: Any) -> None:  # noqa: ANN401
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        writer.update_index(_entry("second"), index)
    assert index.read_bytes() == before
    assert _leftovers(tmp_path) == []


def test_m10_writer_locks_exclusively_and_merges_a_concurrent_writer(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tmp_path / "INDEX.toml"
    writer.update_index(_entry("base"), index)
    concurrent = (
        '\n[[fixture]]\nname = "concurrent"\nurl = "u"\nrecorded_utc = "2026-12-05"\n'
        f'sha256 = "{"0" * 64}"\nfile = "fixtures/concurrent.json"\n'
    )
    real_flock = fcntl.flock
    ops: list[int] = []

    def spy(fd: Any, op: int) -> None:  # noqa: ANN401
        first_exclusive = bool(op & fcntl.LOCK_EX) and not any(o & fcntl.LOCK_EX for o in ops)
        ops.append(op)
        if first_exclusive:  # another writer finishes after we started, before we hold the lock
            index.write_text(index.read_text(encoding="utf-8") + concurrent, encoding="utf-8")
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", spy)
    writer.update_index(_entry("mine"), index)
    assert any(op & fcntl.LOCK_EX for op in ops)
    assert set(_read(index)) == {"base", "concurrent", "mine"}
