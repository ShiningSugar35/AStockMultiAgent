"""Staged/CI hygiene reads the selected Git blobs and ratchets Ruff C901."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from scripts import check_repository

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "configs" / "workspace_layout_v1.yaml"


@pytest.mark.parametrize(
    "path,reason",
    [
        (".env", "CREDENTIAL_FILE"),
        ("src/file.py.bak", "TEMPORARY_OR_BACKUP_FILE"),
        ("runtime/state.sqlite", "RUNTIME_OR_PRIVATE_PATH"),
        ("../outside.txt", "INVALID_PATH"),
    ],
)
def test_private_temporary_and_invalid_paths_fail(path: str, reason: str) -> None:
    assert reason in check_repository.inspect_blob(path, b"example")


def test_legitimate_migration_fixture_archive_and_env_example_are_allowed() -> None:
    for path in (
        "migrations/0199_forward.sql",
        "tests/fixtures/recorded.json",
        "docs/archive/release.md",
        ".env.example",
    ):
        assert check_repository.inspect_blob(path, b"public sample") == []


def test_private_key_and_oversized_source_are_detected() -> None:
    key_header = b"-----BEGIN " + b"PRIVATE KEY-----"
    assert "PRIVATE_KEY_MATERIAL" in check_repository.inspect_blob("data.txt", key_header)
    assert "OVERSIZED_BLOB" in check_repository.inspect_blob("src/huge.py", b"x" * 5242881)
    assert check_repository.inspect_blob("tests/fixtures/large.pdf", b"x" * 5242881) == []


def test_staged_inspection_uses_index_blob_without_worktree_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def git(*args):
        calls.append(args)
        if args[0] == "diff":
            return b"src/public.py\0"
        if args == ("show", ":src/public.py"):
            return b"VALUE = 1\n"
        if args == ("show", ":configs/workspace_layout_v1.yaml"):
            return POLICY.read_bytes()
        if args == ("ls-tree", "-z", "HEAD"):
            return b"040000 tree aaa\tsrc\0"
        if args == ("ls-files", "--stage", "-z"):
            return b"100644 aaa 0\tsrc/public.py\0"
        raise AssertionError(args)

    monkeypatch.setattr(check_repository, "_git", git)
    assert check_repository.check_changed(staged=True, base=None) == []
    assert calls == [
        ("diff", "--name-only", "--diff-filter=ACMRT", "-z", "--cached"),
        ("show", ":configs/workspace_layout_v1.yaml"),
        ("ls-tree", "-z", "HEAD"),
        ("ls-files", "--stage", "-z"),
        ("show", ":src/public.py"),
    ]


def test_merge_base_inspection_uses_exact_base_and_head_blobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    def git(*args):
        calls.append(args)
        if args[0] in {"rev-parse", "merge-base"}:
            return b"abc123\n"
        if args[0] == "diff":
            return b"src/new.py\0"
        if args == ("show", "HEAD:src/new.py"):
            return b"VALUE = 1\n"
        if args == ("show", "abc123:src/new.py"):
            raise subprocess.CalledProcessError(128, "git")
        if args == ("show", "HEAD:configs/workspace_layout_v1.yaml"):
            return POLICY.read_bytes()
        if args == ("ls-tree", "-z", "abc123"):
            return b""
        if args == ("ls-tree", "-z", "HEAD"):
            return b"040000 tree aaa\tsrc\0"
        raise AssertionError(args)

    monkeypatch.setattr(check_repository, "_git", git)
    assert check_repository.check_changed(staged=False, base="origin/main", complexity=True) == []
    assert ("diff", "--name-only", "--diff-filter=ACMRT", "-z", "abc123", "HEAD") in calls


def _branching(decisions: int) -> bytes:
    return (
        "def legacy(value):\n"
        + "".join(f"    if value == {index}: return {index}\n" for index in range(decisions))
        + "    return -1\n"
    ).encode()


def test_ruff_complexity_baseline_accepts_legacy_but_rejects_growth_and_new_over_limit() -> None:
    existing = _branching(22)
    assert check_repository.complexity_regressions("src/example.py", existing, existing) == []
    assert check_repository.complexity_regressions(
        "src/example.py",
        existing,
        _branching(23),
    )
    assert check_repository.complexity_regressions("src/example.py", b"", existing)
    assert check_repository.complexity_regressions("src/example.py", b"", _branching(10)) == []


@pytest.mark.parametrize("staged", [True, False])
def test_tracked_layout_ratchets_root_names_and_modes_without_blessing_dirty_files(
    monkeypatch: pytest.MonkeyPatch, staged: bool,
) -> None:
    old = b"100644 blob a\tlegacy.txt\0" + b"100644 blob b\t.gitignore\0"
    new_tree = old.replace(b"100644 blob b", b"120000 blob b") + (
        b"100644 blob c\tnew-report.json\0"
        b"040000 tree d\tsrc\0"
    )
    new_index = (
        b"100644 a 0\tlegacy.txt\0"
        b"120000 b 0\t.gitignore\0"
        b"100644 c 0\tnew-report.json\0"
        b"100644 d 0\tsrc/new.py\0"
    )

    def git(*args):
        if args == ("show", (":" if staged else "HEAD:") + "configs/workspace_layout_v1.yaml"):
            return POLICY.read_bytes()
        if args == ("ls-tree", "-z", "base"):
            return old
        if args == ("ls-tree", "-z", "HEAD") and not staged:
            return new_tree
        if args == ("ls-files", "--stage", "-z") and staged:
            return new_index
        raise AssertionError(args)

    monkeypatch.setattr(check_repository, "_git", git)
    assert check_repository._tracked_layout_regressions(staged=staged, baseline="base") == [
        ".gitignore: PATH_REDIRECT", "new-report.json: UNDECLARED_ENTRY",
    ]


def test_actual_git_index_and_merge_base_use_same_root_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def git(*arguments: str) -> bytes:
        return subprocess.run(
            [
                "git", "-c", "user.name=layout-fixture", "-c", "user.email=layout@example.invalid",
                "-c", "commit.gpgsign=false", "-c", "core.hooksPath=.git/no-hooks",
                "-c", "core.autocrlf=false", *arguments,
            ],
            cwd=tmp_path, check=True, capture_output=True, timeout=15,
        ).stdout

    git_dir = tmp_path / ".git"

    def remove_readonly_object(function, filename, error):
        target = Path(filename)
        info = target.lstat()
        if (
            os.name != "nt" or not isinstance(error, PermissionError)
            or not target.is_relative_to(git_dir)
            or target.resolve() != target.absolute()
            or not stat.S_ISREG(info.st_mode)
            or not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise error
        # Git's immutable objects are readonly on Windows. This is only the
        # disposable test repository, not a generic permission/ACL override.
        target.chmod(info.st_mode | stat.S_IWRITE)
        function(filename)

    try:
        git("init", "-q")
        policy = tmp_path / "configs" / POLICY.name
        policy.parent.mkdir()
        policy.write_bytes(POLICY.read_bytes())
        (tmp_path / "legacy.txt").touch()
        git("add", "--", "configs", "legacy.txt")
        git("commit", "-qm", "fixture baseline")
        baseline = git("rev-parse", "HEAD").decode().strip()
        (tmp_path / "new-report.json").write_text("{}", encoding="utf-8")
        git("add", "--", "new-report.json")
        monkeypatch.setattr(check_repository, "ROOT", tmp_path)
        assert check_repository.check_changed(staged=True, base=None) == [
            "new-report.json: UNDECLARED_ENTRY",
        ]
        git("commit", "-qm", "fixture new root entry")
        assert check_repository.check_changed(staged=False, base=baseline) == [
            "new-report.json: UNDECLARED_ENTRY",
        ]
    finally:
        if git_dir.is_dir():
            shutil.rmtree(git_dir, onexc=remove_readonly_object)
