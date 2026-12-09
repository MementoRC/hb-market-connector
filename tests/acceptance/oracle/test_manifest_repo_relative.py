"""Issue #390: MANIFEST.sha256 is repo-relative and hashes git index blobs.

The manifest tool is exercised through its CLI only (black box).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ORACLE_DIR = Path(__file__).resolve().parent
REPO_ROOT = ORACLE_DIR.parents[2]
MANIFEST_TOOL = ORACLE_DIR / "tools" / "manifest.py"
PREFIX = "tests/acceptance/oracle/"
MANIFEST_REL = f"{PREFIX}MANIFEST.sha256"
LINE_RE = re.compile(r"^[0-9a-f]{64}  (tests/acceptance/oracle/.+)$")

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, check=check, env=_clean_env()
    )


def _manifest_lines(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n"), "manifest must end with a trailing newline"
    return text.splitlines()


def _tracked_oracle_files(repo: Path) -> list[str]:
    out = _git(repo, "ls-files", "-z", PREFIX).stdout.decode()
    return [p for p in out.split("\0") if p and p != MANIFEST_REL]


def _blob_sha256(repo: Path, rel: str) -> str:
    return hashlib.sha256(_git(repo, "cat-file", "blob", f":{rel}").stdout).hexdigest()


# --- A. real repo -----------------------------------------------------------


def test_manifest_lines_have_oracle_prefix_and_format() -> None:
    lines = _manifest_lines(ORACLE_DIR / "MANIFEST.sha256")
    assert lines, "manifest is empty"
    bad = [line for line in lines if not LINE_RE.match(line)]
    assert not bad, f"lines not '<sha256>  {PREFIX}<path>': {bad[:5]}"


@needs_git
def test_manifest_matches_git_ls_files() -> None:
    lines = _manifest_lines(ORACLE_DIR / "MANIFEST.sha256")
    paths = [line.partition("  ")[2] for line in lines]
    assert len(paths) == len(set(paths)), "duplicate paths in manifest"
    assert MANIFEST_REL not in paths, "manifest lists itself"
    assert set(paths) == set(_tracked_oracle_files(REPO_ROOT))


@needs_git
def test_manifest_hashes_are_index_blobs() -> None:
    lines = _manifest_lines(ORACLE_DIR / "MANIFEST.sha256")
    wrong = []
    for line in lines:
        digest, _, rel = line.partition("  ")
        if _git(REPO_ROOT, "cat-file", "-e", f":{rel}", check=False).returncode != 0:
            wrong.append(f"{rel}: not in index")
        elif _blob_sha256(REPO_ROOT, rel) != digest:
            wrong.append(f"{rel}: digest differs from index blob")
    assert not wrong, wrong[:5]


# --- B. hermetic tmp repo ---------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    tool = root / PREFIX / "tools" / "manifest.py"
    tool.parent.mkdir(parents=True)
    shutil.copy2(MANIFEST_TOOL, tool)
    (root / PREFIX / "a.json").write_text('{"a": 1}\n', encoding="utf-8")
    (root / PREFIX / "sub").mkdir()
    (root / PREFIX / "sub" / "b.txt").write_text("bee\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _run(repo: Path, flag: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    tool = repo / PREFIX / "tools" / "manifest.py"
    return subprocess.run(
        [sys.executable, "-I", str(tool), flag],
        cwd=cwd or repo,
        capture_output=True,
        text=True,
        check=False,
        env=_clean_env(),
    )


def _write(repo: Path) -> list[str]:
    result = _run(repo, "--write")
    assert result.returncode == 0, result.stderr
    return _manifest_lines(repo / MANIFEST_REL)


def test_write_then_verify_passes_and_write_is_idempotent(repo: Path) -> None:
    first = _write(repo)
    assert first
    assert all(LINE_RE.match(line) for line in first), first
    verify = _run(repo, "--verify")
    assert verify.returncode == 0, verify.stderr
    assert _write(repo) == first


def test_verify_independent_of_cwd(repo: Path, tmp_path: Path) -> None:
    _write(repo)
    for cwd in (tmp_path, repo / PREFIX / "sub", repo / PREFIX / "tools"):
        verify = _run(repo, "--verify", cwd=cwd)
        assert verify.returncode == 0, f"cwd={cwd}: {verify.stderr}"


def test_untracked_file_not_listed_and_verify_passes(repo: Path) -> None:
    (repo / PREFIX / "untracked.txt").write_text("nope\n", encoding="utf-8")
    lines = _write(repo)
    assert not any("untracked.txt" in line for line in lines)
    verify = _run(repo, "--verify")
    assert verify.returncode == 0, verify.stderr


def test_hash_is_index_blob_not_worktree(repo: Path) -> None:
    target = repo / PREFIX / "a.json"
    target.write_text("content A\n", encoding="utf-8")
    _git(repo, "add", f"{PREFIX}a.json")
    target.write_text("content B\n", encoding="utf-8")
    lines = _write(repo)
    entry = next(line for line in lines if line.endswith(f"  {PREFIX}a.json"))
    assert entry.startswith(hashlib.sha256(b"content A\n").hexdigest())
    assert hashlib.sha256(b"content B\n").hexdigest() not in entry


def test_verify_reports_modified_missing_extra(repo: Path) -> None:
    _write(repo)
    (repo / PREFIX / "a.json").write_text("changed\n", encoding="utf-8")
    _git(repo, "add", f"{PREFIX}a.json")
    _git(repo, "rm", "-q", f"{PREFIX}sub/b.txt")
    (repo / PREFIX / "new.txt").write_text("new\n", encoding="utf-8")
    _git(repo, "add", f"{PREFIX}new.txt")
    verify = _run(repo, "--verify")
    out = verify.stdout + verify.stderr
    assert verify.returncode != 0
    assert f"MODIFIED  {PREFIX}a.json" in out
    assert f"MISSING   {PREFIX}sub/b.txt" in out
    assert f"EXTRA     {PREFIX}new.txt" in out


def test_manifest_equals_reference_generator(repo: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not on PATH")
    script = (
        f"git ls-files -z {PREFIX} | grep -zv '^{MANIFEST_REL}$' | "
        "while IFS= read -r -d '' f; do "
        "printf '%s  %s\\n' \"$(git cat-file blob \":$f\" | sha256sum | cut -d' ' -f1)\" \"$f\"; "
        "done"
    )
    ref = subprocess.run(
        [bash, "-c", script], cwd=repo, capture_output=True, text=True, check=True, env=_clean_env()
    )
    assert ref.stdout.strip(), "reference generator produced nothing"
    assert sorted(_write(repo)) == sorted(ref.stdout.splitlines())
