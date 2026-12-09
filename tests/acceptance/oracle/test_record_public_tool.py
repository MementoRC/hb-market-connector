"""Offline tests for the INDEX.toml writers (tools/record_public.py and tools/record_private.py).

No network, no keys. Every test works on a tmp_path copy of an index. Items P1-P3 and M10 of the
Codex + Sourcery review of #388, plus round 2 (R9, N11, N12, N13). The tests call
``update_index(entry, path)`` of each module and expect the writer to call ``os.replace``,
``os.fsync`` and ``fcntl.flock`` through the module objects (that is, ``import os`` then
``os.replace(...)``). ``fcntl`` is imported conditionally (it is absent on Windows).
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import os
import re
import stat
import subprocess
import sys
import tomllib
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import pytest

try:
    import fcntl
except ImportError:  # Windows: the recorders fall back to another lock
    fcntl = None  # type: ignore[assignment]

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
PUBLIC_BLOCK = (
    "[[fixture]]\n"
    'name = "kraken-ticker-XBTUSD"\n'
    'url = "https://example.invalid/old"\n'
    'recorded_utc = "2026-12-01T00:00:00Z"\n'
    f'sha256 = "{"1" * 64}"\n'
    'file = "fixtures/kraken-ticker-XBTUSD.json"\n'
    'note = "hand-added metadata"\n'
)


def test_n12_public_writer_refuses_a_name_that_belongs_to_a_private_entry(
    tmp_path: Path,
) -> None:
    # Round 2 (N12): this test used to EXPECT the merge `{**old, **incoming}`, which let a public
    # recording replace a private row's file and hash while keeping its private provenance.
    pub = _load("record_public")
    index = tmp_path / "INDEX.toml"
    index.write_text(OLD_PRIVATE_BLOCK, encoding="utf-8")
    before = index.read_bytes()
    incoming = {
        "name": "kraken-private-x",
        "url": "private:new",
        "recorded_utc": "2026-12-06",
        "sha256": "2" * 64,
        "file": "fixtures/private/y.json",
    }
    with pytest.raises(ValueError):
        pub.update_index(incoming, index)
    assert index.read_bytes() == before
    assert _leftovers(tmp_path) == []


def test_p1_same_name_public_update_merges_incoming_fields_and_keeps_extras(
    tmp_path: Path,
) -> None:
    pub = _load("record_public")
    index = tmp_path / "INDEX.toml"
    index.write_text(PUBLIC_BLOCK, encoding="utf-8")
    old = _read(index)["kraken-ticker-XBTUSD"]
    incoming = _entry("kraken-ticker-XBTUSD", sha256="2" * 64)
    pub.update_index(incoming, index)
    assert _read(index)["kraken-ticker-XBTUSD"] == {**old, **incoming}
    assert _read(index)["kraken-ticker-XBTUSD"]["note"] == "hand-added metadata"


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


@pytest.mark.parametrize(
    "value",
    [
        date(2026, 12, 5),
        datetime(2026, 12, 5, 1, 2, 3, tzinfo=UTC),
        time(1, 2, 3),
        {"nested": "table"},
        ["fine", date(2026, 12, 5)],
    ],
    ids=["date", "datetime", "time", "table", "list-with-date"],
)
def test_r9_dates_times_and_tables_are_rejected_with_value_error(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
    value: Any,  # noqa: ANN401
) -> None:
    # Chosen policy: reject (not round-trip). The index is left untouched and no temp file stays.
    index = tmp_path / "INDEX.toml"
    writer.update_index(_entry("first"), index)
    before = index.read_bytes()
    with pytest.raises(ValueError):
        writer.update_index(_entry("second", extra=value), index)
    assert index.read_bytes() == before
    assert _leftovers(tmp_path) == []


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


def test_n11_temp_file_is_fsynced_before_replace_and_the_directory_after(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = tmp_path / "INDEX.toml"
    writer.update_index(_entry("first"), index)
    real_fsync, real_replace = os.fsync, os.replace
    events: list[str] = []

    def fsync_spy(fd: int) -> None:
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    def replace_spy(src: Any, dst: Any) -> None:  # noqa: ANN401
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync_spy)
    monkeypatch.setattr(os, "replace", replace_spy)
    writer.update_index(_entry("second"), index)
    assert "fsync-file" in events and "replace" in events and "fsync-dir" in events
    assert events.index("fsync-file") < events.index("replace") < events.index("fsync-dir")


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


@pytest.mark.skipif(
    fcntl is None,
    reason="OD-034: flock is POSIX only; the fallback lock is covered by test_n13/test_r4_14b",
)
def test_m10_writer_locks_exclusively_and_merges_a_concurrent_writer(
    writer: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert fcntl is not None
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


# ------------------------------------------------ N12: the fixture write shares the index lock


def _record_env(pub: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:  # noqa: ANN401
    """Sandbox record_public.record(): tmp fixtures dir and index, no network."""
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    index = fixtures / "INDEX.toml"
    monkeypatch.setattr(pub, "FIXTURES_DIR", fixtures)
    monkeypatch.setattr(pub, "INDEX_PATH", index)
    monkeypatch.setattr(pub.update_index, "__defaults__", (index,))  # a default bound at def time
    monkeypatch.setattr(pub, "fetch", lambda _url: b'{"error": [], "result": {}}')
    monkeypatch.setattr(pub, "check_response", lambda _raw, _url: None)
    return fixtures, index


def test_n12_fixture_file_is_written_under_the_index_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = _load("record_public")
    fixtures, index = _record_env(pub, tmp_path, monkeypatch)
    target = fixtures / "kraken-x.json"
    events: list[tuple[Any, ...]] = []
    real_lock = pub.index_lock

    @contextlib.contextmanager
    def spy(path: Path) -> Any:  # noqa: ANN401
        events.append(("enter", target.exists()))
        with real_lock(path):
            yield
        events.append(("exit", target.exists(), "kraken-x" in _read(index)))

    monkeypatch.setattr(pub, "index_lock", spy)
    pub.record("kraken-x", "https://example.invalid/x")
    assert events[0] == ("enter", False)  # nothing was written before the lock was taken
    assert events[-1] == ("exit", True, True)  # file and index entry both landed inside it


def test_n12_record_refuses_a_name_that_belongs_to_a_private_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pub = _load("record_public")
    fixtures, index = _record_env(pub, tmp_path, monkeypatch)
    index.write_text(OLD_PRIVATE_BLOCK, encoding="utf-8")
    before = index.read_bytes()
    with pytest.raises(ValueError):
        pub.record("kraken-private-x", "https://example.invalid/x")
    assert not (fixtures / "kraken-private-x.json").exists()  # no file replaced or created
    assert index.read_bytes() == before


# ------------------------------------------------ N13: fcntl is optional


@pytest.mark.parametrize("name", ["record_public", "record_private"])
def test_n13_the_recorder_imports_without_fcntl(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", None)  # `import fcntl` raises ImportError
    assert _load(name).fcntl is None


@pytest.mark.parametrize("name", ["record_public", "record_private"])
def test_n13_update_index_works_with_the_fallback_lock(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", None)
    module = _load(name)
    index = tmp_path / "INDEX.toml"
    module.update_index(_entry("a"), index)
    module.update_index(_entry("b"), index)
    assert set(_read(index)) == {"a", "b"}
    assert _leftovers(tmp_path) == []  # no stale lock or temp file blocks the next writer


@pytest.mark.parametrize("source", ["record_public.py", "record_private.py", None])
def test_n13_no_unconditional_fcntl_import_at_module_top(source: str | None) -> None:
    path = Path(__file__) if source is None else TOOLS / source
    text = path.read_text(encoding="utf-8")
    assert not re.search(r"^import fcntl", text, re.MULTILINE)
    assert not re.search(r"^from fcntl import", text, re.MULTILINE)


# ------------------------------------------------ round 3 (Codex re-review of #388), finding 13


def test_r3_13_failed_index_update_never_leaves_fixture_and_index_disagreeing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixture is replaced and the INDEX replace then fails: bytes and hash must still agree.

    Either order (index first) or a rollback of the fixture satisfies this.
    """
    pub = _load("record_public")
    fixtures, index = _record_env(pub, tmp_path, monkeypatch)
    monkeypatch.setattr(pub, "fetch", lambda _url: b'{"error": [], "result": {"v": 1}}')
    pub.record("kraken-x", "https://example.invalid/x")
    target = fixtures / "kraken-x.json"
    assert _read(index)["kraken-x"]["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()

    monkeypatch.setattr(pub, "fetch", lambda _url: b'{"error": [], "result": {"v": 2}}')
    real_replace = os.replace

    def replace_failing_on_the_index(src: Any, dst: Any) -> None:  # noqa: ANN401
        if Path(dst) == index:
            raise OSError("disk full")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_failing_on_the_index)
    with pytest.raises(OSError, match="disk full"):
        pub.record("kraken-x", "https://example.invalid/x")
    recorded = _read(index)["kraken-x"]["sha256"]
    assert hashlib.sha256(target.read_bytes()).hexdigest() == recorded
    assert _leftovers(fixtures) == ["kraken-x.json"]  # no temp file left behind


# ------------------------------------------------ round 4 (Codex re-review), finding 13 (OD-015)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _two_versions(pub: Any, fixtures: Path, monkeypatch: pytest.MonkeyPatch) -> str:  # noqa: ANN401
    """Record kraken-x once (v1) and make the next fetch return v2; returns the url."""
    url = "https://example.invalid/x"
    monkeypatch.setattr(pub, "fetch", lambda _url: b'{"error": [], "result": {"v": 1}}')
    pub.record("kraken-x", url)
    assert (fixtures / "kraken-x.json").is_file()
    monkeypatch.setattr(pub, "fetch", lambda _url: b'{"error": [], "result": {"v": 2}}')
    return url


@pytest.mark.parametrize("fail_at", [1, 2], ids=["first-dir-sync", "second-dir-sync"])
def test_r4_13a_a_directory_sync_failure_never_leaves_fixture_and_index_disagreeing(
    fail_at: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The k-th directory fsync fails AFTER a rename. Whatever was renamed, bytes and hash agree.

    k=1 is the index sync after the index rename; k=2 is the sync after the fixture rename, which
    makes the rollback of the index disagree with the already replaced fixture.
    """
    pub = _load("record_public")
    fixtures, index = _record_env(pub, tmp_path, monkeypatch)
    url = _two_versions(pub, fixtures, monkeypatch)
    real_fsync = os.fsync
    dir_syncs = {"n": 0}

    def fsync_spy(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            dir_syncs["n"] += 1
            if dir_syncs["n"] == fail_at:
                raise OSError("EIO on the directory sync")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync_spy)
    with contextlib.suppress(OSError):
        pub.record("kraken-x", url)
    assert dir_syncs["n"] >= fail_at  # the failure really happened
    assert _sha(fixtures / "kraken-x.json") == _read(index)["kraken-x"]["sha256"]


class _Crash(BaseException):
    """The process dies here: no handler, no cleanup, nothing after this point runs."""


@pytest.mark.parametrize("dies_after", [1, 2], ids=["after-first-rename", "after-second-rename"])
def test_r4_13b_a_crash_between_the_renames_is_repaired_by_the_next_writer(
    dies_after: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design: a crash can leave the pair disagreeing, but the next writer repairs it (journal).

    Whatever order the writer uses, after a crash following its k-th rename the NEXT call of any
    writer (here: record of another fixture) must leave kraken-x consistent again. The
    after-second-rename case is a GUARD (green on the current code).
    """
    pub = _load("record_public")
    fixtures, index = _record_env(pub, tmp_path, monkeypatch)
    url = _two_versions(pub, fixtures, monkeypatch)
    names = ("replace", "rename", "link", "unlink", "remove", "chmod")
    real = {name: getattr(os, name) for name in names}
    state = {"renames": 0, "dead": False}

    def guarded(name: str) -> Any:  # noqa: ANN401
        def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if state["dead"]:
                raise _Crash  # a dead process runs nothing more
            result = real[name](*args, **kwargs)
            if name in ("replace", "rename", "link"):
                state["renames"] += 1
                if state["renames"] == dies_after:
                    state["dead"] = True
                    raise _Crash
            return result

        return call

    for name in names:
        monkeypatch.setattr(os, name, guarded(name))
    with contextlib.suppress(_Crash):
        pub.record("kraken-x", url)
    for name, function in real.items():  # a new process starts: the real calls are back
        monkeypatch.setattr(os, name, function)
    pub.record("kraken-y", url)
    for name in ("kraken-x", "kraken-y"):
        assert _sha(fixtures / f"{name}.json") == _read(index)[name]["sha256"], name


# ------------------------------------------------ round 4, finding 14 (index half)


@pytest.mark.parametrize("name", ["record_public", "record_private"])
def test_r4_14b_the_fcntl_free_index_writer_still_syncs_the_directory_after_the_rename(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "fcntl", None)
    module = _load(name)
    assert module.fcntl is None
    index = tmp_path / "INDEX.toml"
    module.update_index(_entry("first"), index)
    real_fsync, real_replace = os.fsync, os.replace
    events: list[str] = []

    def fsync_spy(fd: int) -> None:
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    def replace_spy(src: Any, dst: Any) -> None:  # noqa: ANN401
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", fsync_spy)
    monkeypatch.setattr(os, "replace", replace_spy)
    module.update_index(_entry("second"), index)
    last_dir_sync = max((i for i, e in enumerate(events) if e == "fsync-dir"), default=-1)
    assert last_dir_sync > events.index("replace")


# ------------------------------------------------ round 5 (Codex re-review), item 16 (OD-031)


@pytest.mark.parametrize(
    "dies_after", [1, 2, 3], ids=["after-journal", "after-index", "after-fixture"]
)
def test_r5_16a_the_private_writer_repairs_a_crashed_public_record(
    dies_after: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-16a | owner-decision | OD-031 (OD-015).

    record_public crashes after its k-th rename (journal, index, fixture). The NEXT writer is
    record_private.update_index on the same index: it must finish or undo the interrupted record
    (fixture and index agree again) and drop the journal, as the public writer does.
    """
    pub = _load("record_public")
    priv = _load("record_private")
    fixtures, index = _record_env(pub, tmp_path, monkeypatch)
    url = _two_versions(pub, fixtures, monkeypatch)
    names = ("replace", "rename", "link", "unlink", "remove", "chmod")
    real = {name: getattr(os, name) for name in names}
    state = {"renames": 0, "dead": False}

    def guarded(name: str) -> Any:  # noqa: ANN401
        def call(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if state["dead"]:
                raise _Crash  # a dead process runs nothing more
            result = real[name](*args, **kwargs)
            if name in ("replace", "rename", "link"):
                state["renames"] += 1
                if state["renames"] == dies_after:
                    state["dead"] = True
                    raise _Crash
            return result

        return call

    for name in names:
        monkeypatch.setattr(os, name, guarded(name))
    with contextlib.suppress(_Crash):
        pub.record("kraken-x", url)
    for name, function in real.items():  # a new process starts: the real calls are back
        monkeypatch.setattr(os, name, function)
    assert (fixtures / pub.JOURNAL_NAME).is_file()  # the crash really left a journal
    priv.update_index(_entry("kraken-private-z"), index)
    assert _sha(fixtures / "kraken-x.json") == _read(index)["kraken-x"]["sha256"]
    assert not (fixtures / pub.JOURNAL_NAME).exists()


_LOCK_HOLDER = """
import importlib.util, sys, time
from pathlib import Path
sys.modules["fcntl"] = None  # no flock: the fallback lock file
spec = importlib.util.spec_from_file_location("holder", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
with module.index_lock(Path(sys.argv[2])):
    print("locked", flush=True)
    time.sleep(120)
"""


@pytest.mark.skipif(os.name == "nt", reason="OD-031: the crash is a POSIX SIGKILL")
@pytest.mark.parametrize("name", ["record_public", "record_private"])
def test_r5_16b_a_killed_writer_does_not_strand_the_fcntl_free_lock(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5-16b | owner-decision | OD-031: SIGKILL while the fallback lock is held.

    The next writer (also without fcntl) must take the lock within its wait time instead of
    failing with "locked by another writer" for ever.
    """
    index = tmp_path / "INDEX.toml"
    holder = subprocess.Popen(  # noqa: S603
        [sys.executable, "-I", "-c", _LOCK_HOLDER, str(TOOLS / f"{name}.py"), str(index)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"
        holder.kill()  # SIGKILL: no finally, no unlink
        holder.wait(timeout=10)
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=10)
    monkeypatch.setitem(sys.modules, "fcntl", None)
    module = _load(name)
    assert module.fcntl is None
    monkeypatch.setattr(module, "LOCK_WAIT_S", 1.0)
    module.update_index(_entry("after-the-crash"), index)
    assert set(_read(index)) == {"after-the-crash"}
