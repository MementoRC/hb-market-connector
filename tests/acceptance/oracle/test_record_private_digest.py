"""Red tests for the account digest, the replay refusal and the lock namespace
(PR #399, #398 items 17-18).

Row header: ``<row id> | <type> | <evidence>``. Expected values come from the stdlib
(``hashlib.pbkdf2_hmac``), the owner brief (OD ids pending) and the legacy formulas recorded in
git history (commits before and at 5e7e5bf1), never from the digest code under test.

Interfaces the tests rely on (the implementation must provide them):
  * ``rp.ACCOUNT_DIGEST_SALT`` (bytes), ``rp.ACCOUNT_DIGEST_ITERATIONS`` (int >= 100_000) and
    ``rp.ACCOUNT_DIGEST_VERSION`` (str, file-name safe, e.g. ``"p1"``).
  * ``rp._account_digest(a) == f"{ACCOUNT_DIGEST_VERSION}-" + pbkdf2_hmac("sha256", a.encode(),
    SALT, ITERATIONS).hex()[:24]``. The lock file is ``record-private-<that digest>.lock``.
  * ``reconcile_unresolved`` refuses (``main`` exit != 0, no live AddOrder) when ANY
    ``unresolved-*.json`` record has an ``account`` that is not a current-format digest (an older
    format of this or another account, an unknown format, missing, empty, not a string). A
    current-format digest of ANOTHER account is still skipped.
  * ``run_lock(account)`` also takes the legacy lock names of the same account (the plain SHA-256
    and the HMAC-SHA256 names of v9/v10/v10.2): a legacy-named lock held elsewhere blocks it with
    ``LockError``, and while it runs the legacy names are held.
No network, no real XDG dir (the oracle conftest isolates HOME and XDG_STATE_HOME).
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

import pytest

R5_PATH = Path(__file__).resolve().parent / "test_record_private_round5.py"
_spec = importlib.util.spec_from_file_location("record_private_round5_tests_for_digest", R5_PATH)
assert _spec is not None and _spec.loader is not None
r5 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r5)
base, rp, Fake5 = r5.base, r5.rp, r5.Fake5

ACCOUNT = base.ACCOUNT_IBAN
OTHER = "ZZ99 OTHER 0000 0002"
LEGACY_HMAC_KEY = b"hb-oracle-account-v1"  # the v10.2 HMAC key (commit 5e7e5bf1)


def _legacy_sha256(account: str) -> str:  # v9/v10 digest (parent of 5e7e5bf1)
    return hashlib.sha256(account.encode()).hexdigest()[:24]


def _legacy_hmac(account: str) -> str:  # v10.2 digest (5e7e5bf1)
    return hmac.new(LEGACY_HMAC_KEY, account.encode(), hashlib.sha256).hexdigest()[:24]


def _legacy_digests(account: str) -> list[str]:
    return [_legacy_sha256(account), _legacy_hmac(account)]


def _lock_file(digest: str) -> Path:
    return rp.state_dir() / f"{rp.ACCOUNT_LOCK_PREFIX}{digest}.lock"


# ---------------------------------------------------------------------------- A: the digest


def test_d_01a_the_digest_constants_are_exported() -> None:
    """D-01a | property | the digest parameters are named module constants."""
    assert isinstance(rp.ACCOUNT_DIGEST_SALT, bytes)
    assert len(rp.ACCOUNT_DIGEST_SALT) >= 16
    assert isinstance(rp.ACCOUNT_DIGEST_ITERATIONS, int)
    assert rp.ACCOUNT_DIGEST_ITERATIONS >= 100_000
    assert re.fullmatch(r"[A-Za-z0-9._]{1,16}", rp.ACCOUNT_DIGEST_VERSION)


@pytest.mark.parametrize("account", [ACCOUNT, OTHER, base.KEY])
def test_d_01b_the_digest_is_a_versioned_pbkdf2_hmac_sha256(account: str) -> None:
    """D-01b | property | relation: digest == version tag + pbkdf2_hmac(sha256, salt,
    iterations)."""
    assert rp.ACCOUNT_DIGEST_VERSION == "p1"  # pinned independently of the module constants
    assert rp.ACCOUNT_DIGEST_ITERATIONS >= 200_000
    digest = rp._account_digest(account)
    assert re.fullmatch(r"p1-[0-9a-f]{24}", digest)
    stretched = hashlib.pbkdf2_hmac(
        "sha256", account.encode(), rp.ACCOUNT_DIGEST_SALT, rp.ACCOUNT_DIGEST_ITERATIONS
    )
    assert digest == f"{rp.ACCOUNT_DIGEST_VERSION}-{stretched.hex()[:24]}"


def test_d_01b_recorded_vector_with_literal_salt_and_iterations() -> None:
    """D-01b | derived | recorded vector: stdlib hashlib.pbkdf2_hmac('sha256', account, salt,
    200000) computed 2026-12-08 with the literal salt and iteration count below."""
    assert rp.ACCOUNT_DIGEST_SALT == b"hb-oracle-account-digest-salt-p1"
    assert rp.ACCOUNT_DIGEST_ITERATIONS == 200_000
    assert rp._account_digest("ZZ99 OTHER 0000 0002") == "p1-a98adacbe59f5a00d26beb92"


def test_d_01c_the_digest_is_deterministic_and_differs_across_accounts() -> None:
    """D-01c | property | same account, same digest; another account, another digest."""
    assert rp._account_digest(ACCOUNT) == rp._account_digest(ACCOUNT)
    assert rp._account_digest(ACCOUNT) != rp._account_digest(OTHER)
    assert rp._account_digest(ACCOUNT) not in _legacy_digests(ACCOUNT)


def test_d_01e_the_digest_keeps_no_process_lifetime_cache_of_account_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-01e | property | #398 item 17 (Codex MINOR): not wrapped by functools.cache/lru_cache,
    which would retain every raw account string for the life of the process."""
    real = rp.hashlib.pbkdf2_hmac
    calls: list[bytes] = []

    def counting(*args: Any, **kwargs: Any) -> bytes:  # noqa: ANN401
        calls.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(rp.hashlib, "pbkdf2_hmac", counting)
    acct = "ZZ99 CACHE 0000 0003"
    assert rp._account_digest(acct) == rp._account_digest(acct)
    assert calls == [acct.encode()] * 2  # no cache: the key stretch ran on every call
    assert not hasattr(rp._account_digest, "cache_info")
    assert not hasattr(rp._account_digest, "cache_clear")


def test_d_01d_the_account_lock_name_uses_the_versioned_digest() -> None:
    """D-01d | property | the lock namespace is versioned and is not any legacy name."""
    path = rp.account_lock_path(ACCOUNT)
    assert path == _lock_file(rp._account_digest(ACCOUNT))
    assert rp.ACCOUNT_DIGEST_VERSION in path.name
    assert path not in [_lock_file(d) for d in _legacy_digests(ACCOUNT)]


# ---------------------------------------------------------------------------- B: replay refusal


def _template_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A REAL replayable record (safe_after, cycles, orders, dust): the unresolved record that a
    first run with a lost entry reply leaves behind. The sandbox is ready; the file is removed."""
    _, partial = r5._first_run_with_an_unresolved_entry(tmp_path, monkeypatch)
    (path,) = r5._unresolved_files()
    record: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    assert record["account"] == rp._account_digest(ACCOUNT)
    assert "safe_after" in record
    path.unlink()
    partial.unlink()  # the owner removed the partial fixture of the first run
    return record


def _write_copy(record: dict[str, Any], name: str, account: Any) -> Path:  # noqa: ANN401
    path = rp.state_dir() / f"{rp.UNRESOLVED_PREFIX}{name}.json"
    copy = dict(record)
    if account is ...:
        copy.pop("account", None)
    else:
        copy["account"] = account
    path.write_text(json.dumps(copy), encoding="utf-8")
    path.chmod(0o600)
    return path


def _replay_with_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: Any,  # noqa: ANN401
) -> tuple[int, Fake5, Path]:
    template = _template_record(tmp_path, monkeypatch)
    record = _write_copy(template, uuid.uuid4().hex, account)
    fake = Fake5()
    return base._live_main(fake), fake, record


def _unrecognised() -> list[Any]:
    return [
        pytest.param(_legacy_sha256(ACCOUNT), id="legacy-sha256-same-account"),
        pytest.param(_legacy_hmac(ACCOUNT), id="legacy-hmac-same-account"),
        pytest.param(_legacy_sha256(OTHER), id="legacy-sha256-other-account"),
        pytest.param(_legacy_hmac(OTHER), id="legacy-hmac-other-account"),
        pytest.param("pbkdf2-v99-" + "0" * 24, id="unknown-format"),
        pytest.param("", id="empty"),
        pytest.param(12345, id="not-a-string"),
        pytest.param(None, id="null"),
        pytest.param(..., id="missing"),
    ]


@pytest.mark.parametrize("account", _unrecognised())
def test_d_02a_replay_refuses_a_record_whose_digest_it_does_not_recognise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: Any,  # noqa: ANN401
) -> None:
    """D-02a | owner-decision | #398 item 17 (OD pending): refuse, never skip, an unknown digest."""
    code, fake, record = _replay_with_record(tmp_path, monkeypatch, account)
    assert code != 0
    assert fake.private_calls == []  # refused before any Kraken private call
    assert r5._live_adds(fake) == []
    assert record.exists()  # kept for the owner; the recorder never deletes what it cannot read


def _malformed_current_prefix() -> list[Any]:
    version = getattr(rp, "ACCOUNT_DIGEST_VERSION", "p1")
    good = f"{version}-" + "a" * 24
    return [
        pytest.param(f"{version}-" + "A" * 24, id="uppercase-hex"),
        pytest.param(f"{version}-" + "a" * 23, id="too-short"),
        pytest.param(f"{version}-" + "a" * 25, id="too-long"),
        pytest.param(f"{version}-" + "g" * 24, id="non-hex"),
        pytest.param(good + " ", id="trailing-space"),
        pytest.param(good + "\n", id="trailing-newline"),
    ]


@pytest.mark.parametrize("account", _malformed_current_prefix())
def test_d_02d_replay_refuses_a_p1_prefixed_digest_that_is_not_fully_well_formed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: str,
) -> None:
    """D-02d | owner-decision | #398 item 17 (Codex BLOCKER): only ^p1-[0-9a-f]{24}$ is a
    digest; a prefix match alone must not let a record pass as another account's."""
    code, fake, record = _replay_with_record(tmp_path, monkeypatch, account)
    assert code != 0
    assert fake.private_calls == []
    assert r5._live_adds(fake) == []
    assert record.exists()


@pytest.mark.parametrize("bad_sorts", ["after", "before"])
@pytest.mark.parametrize("bad_kind", ["legacy-hmac-same-account", "malformed-p1"])
def test_d_02e_replay_validates_every_record_before_it_acts_on_any(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_sorts: str, bad_kind: str
) -> None:
    """D-02e | owner-decision | #398 item 17 (Codex MAJOR): one valid same-account record and
    one unrecognised record: refuse with zero private calls, delete nothing, send no order."""
    template = _template_record(tmp_path, monkeypatch)
    bad_account = (
        _legacy_hmac(ACCOUNT)
        if bad_kind == "legacy-hmac-same-account"
        else f"{rp.ACCOUNT_DIGEST_VERSION}-" + "A" * 24
    )
    good_name, bad_name = ("m-good", "z-bad") if bad_sorts == "after" else ("z-good", "a-bad")
    good = _write_copy(template, good_name, rp._account_digest(ACCOUNT))
    bad = _write_copy(template, bad_name, bad_account)
    assert (good.name < bad.name) == (bad_sorts == "after")
    fake = Fake5()
    assert base._live_main(fake) != 0
    assert fake.private_calls == []  # no query, no CancelOrder, no AddOrder
    assert good.exists()
    assert bad.exists()


def test_d_02b_guard_a_current_format_record_of_another_account_is_still_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-02b | owner-decision | #398 item 17. GUARD: another account's record is not ours."""
    other_digest = f"{getattr(rp, 'ACCOUNT_DIGEST_VERSION', 'p1')}-" + "a" * 24
    code, fake, record = _replay_with_record(tmp_path, monkeypatch, other_digest)
    assert code == 0
    assert r5._live_adds(fake)
    assert record.exists()


def test_d_02c_guard_a_recognised_record_of_a_new_digest_of_another_account_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-02c | owner-decision | #398 item 17: the real current digest of OTHER is skipped."""
    code, fake, record = _replay_with_record(tmp_path, monkeypatch, rp._account_digest(OTHER))
    assert code == 0
    assert r5._live_adds(fake)
    assert record.exists()


# ---------------------------------------------------------------------------- C: lock namespace


@pytest.fixture
def flock() -> Any:  # noqa: ANN401
    return pytest.importorskip("fcntl")


@pytest.mark.parametrize("kind", ["sha256", "hmac"])
def test_d_03a_a_legacy_named_lock_held_by_an_old_checkout_blocks_the_recorder(
    kind: str,
    flock: Any,  # noqa: ANN401
) -> None:
    """D-03a | owner-decision | #398 item 18 (OD pending): the transition keeps old
    checkouts out."""
    legacy = _legacy_sha256(ACCOUNT) if kind == "sha256" else _legacy_hmac(ACCOUNT)
    rp._private_state_dir(rp.state_dir())
    fd = os.open(_lock_file(legacy), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        flock.flock(fd, flock.LOCK_EX | flock.LOCK_NB)  # the old checkout holds it
        with (
            pytest.raises(rp.LockError, match=re.escape(rp.LOCK_BUSY)),
            rp.run_lock(ACCOUNT),
        ):
            pass
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["sha256", "hmac"])
def test_d_03b_while_it_runs_the_recorder_holds_the_legacy_lock_names(
    kind: str,
    flock: Any,  # noqa: ANN401
) -> None:
    """D-03b | owner-decision | #398 item 18: an old checkout cannot start during a new run."""
    legacy = _legacy_sha256(ACCOUNT) if kind == "sha256" else _legacy_hmac(ACCOUNT)
    with rp.run_lock(ACCOUNT):
        fd = os.open(_lock_file(legacy), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            with pytest.raises(BlockingIOError):
                flock.flock(fd, flock.LOCK_EX | flock.LOCK_NB)
        finally:
            os.close(fd)


def test_d_03c_guard_the_legacy_names_are_released_with_the_run(flock: Any) -> None:  # noqa: ANN401
    """D-03c | owner-decision | #398 item 18. GUARD: nothing stays locked after the run."""
    with rp.run_lock(ACCOUNT):
        pass
    for legacy in _legacy_digests(ACCOUNT):
        fd = os.open(_lock_file(legacy), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            flock.flock(fd, flock.LOCK_EX | flock.LOCK_NB)  # must not raise
        finally:
            os.close(fd)


def test_d_03d_guard_a_legacy_lock_of_another_account_does_not_block(flock: Any) -> None:  # noqa: ANN401
    """D-03d | owner-decision | #398 item 18. GUARD: the transition must not over-block."""
    rp._private_state_dir(rp.state_dir())
    fd = os.open(_lock_file(_legacy_sha256(OTHER)), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        flock.flock(fd, flock.LOCK_EX | flock.LOCK_NB)
        with rp.run_lock(ACCOUNT):
            pass
    finally:
        os.close(fd)
