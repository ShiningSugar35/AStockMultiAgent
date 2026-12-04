"""Defect-first checks for the one metadata-only workspace layout contract."""
from __future__ import annotations

import shutil
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import yaml

from scripts.workspace_layout import (
    LayoutFinding,
    ScopeInventory,
    _entry_kind,
    assess_layout,
    inventory_layout,
    load_layout_policy,
    load_or_create_layout_baseline,
)

ROOT = Path(__file__).resolve().parents[2]


def _policy(root: Path):
    path = root / "configs" / "workspace_layout_v1.yaml"
    path.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / "configs" / "workspace_layout_v1.yaml", path)
    return load_layout_policy(root)


def test_optional_runtime_and_git_worktree_pointer_are_valid(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / ".git").write_text("gitdir: fixture", encoding="utf-8")
    before = inventory_layout(tmp_path, policy)
    assert before["runtime"].status == "ABSENT"
    (tmp_path / "runtime" / "runs").mkdir(parents=True)
    (tmp_path / "runtime" / "state.sqlite-shm").touch()
    after = inventory_layout(tmp_path, policy)
    assert assess_layout(policy, before, after)["status"] == "PASS"


def test_preexisting_violation_is_not_an_allowlist_extension(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / ".old-cache").mkdir()
    before = inventory_layout(tmp_path, policy)
    assert assess_layout(policy, before, before)["status"] == "WARN_LEGACY"
    (tmp_path / ".old-cache").rmdir()
    (tmp_path / ".old-cache").touch()
    after = inventory_layout(tmp_path, policy)
    result = assess_layout(policy, before, after)
    assert result["status"] == "FAIL"
    assert result["new_findings"] == [{
        "scope": ".", "path": ".old-cache", "reason": "UNDECLARED_ENTRY", "kind": "FILE",
    }]


def test_recognized_name_requires_correct_entry_type(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    before = inventory_layout(tmp_path, policy)
    (tmp_path / "runtime" / "state.sqlite").mkdir(parents=True)
    after = inventory_layout(tmp_path, policy)
    result = assess_layout(policy, before, after)
    assert result["new_findings"] == [{
        "scope": "runtime", "path": "runtime/state.sqlite",
        "reason": "WRONG_ENTRY_TYPE", "kind": "DIRECTORY",
    }]


def test_runtime_redirect_is_reported_without_enumerating_target(tmp_path: Path) -> None:
    root = tmp_path / "project"
    policy = _policy(root)
    target = tmp_path / "outside"
    target.mkdir()
    (target / "unrelated.txt").touch()
    before = inventory_layout(root, policy)
    try:
        (root / "runtime").symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    after = inventory_layout(root, policy)
    assert after["runtime"].status == "BLOCKED"
    assert not after["runtime"].findings
    result = assess_layout(policy, before, after)
    assert result["status"] == "FAIL"
    assert result["new_findings"] == [{
        "scope": ".", "path": "runtime", "reason": "PATH_REDIRECT", "kind": "REDIRECT",
    }]


@pytest.mark.parametrize("kind", ["file", "redirect"])
def test_preexisting_blocked_runtime_cannot_pass_without_baseline(
    tmp_path: Path, kind: str,
) -> None:
    root = tmp_path / "project"
    policy = _policy(root)
    runtime = root / "runtime"
    if kind == "file":
        runtime.touch()
    else:
        target = tmp_path / "outside"
        target.mkdir()
        try:
            runtime.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation unavailable")
    snapshot = inventory_layout(root, policy)
    assert snapshot["runtime"].status == "BLOCKED"
    assert load_or_create_layout_baseline(root, snapshot) is None
    assert assess_layout(policy, snapshot, snapshot)["status"] == "UNVERIFIED"


def test_reparse_attribute_is_detected_even_if_mode_is_directory() -> None:
    from os import stat_result

    info = cast(stat_result, SimpleNamespace(
        st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
    ))
    assert _entry_kind(info) == "REDIRECT"


def test_scope_limit_counts_directories_and_marks_incomplete(tmp_path: Path) -> None:
    policy = replace(_policy(tmp_path), limit=2)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    for name in ("runs", "cache", "state"):
        (runtime / name).mkdir()
    snapshot = inventory_layout(tmp_path, policy)
    assert snapshot["runtime"].status == "INCOMPLETE"
    assert snapshot["runtime"].visited == 2
    assert snapshot["runtime"].errors == ("ENTRY_LIMIT",)
    assert assess_layout(policy, snapshot, snapshot)["status"] == "UNVERIFIED"


def test_incomplete_baseline_cannot_prove_a_new_finding(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    before = {
        ".": ScopeInventory("INCOMPLETE", 0, errors=("PermissionError",)),
        "runtime": ScopeInventory("ABSENT", 0),
    }
    after = {
        ".": ScopeInventory("SCANNED", 1, (LayoutFinding(
            ".", "maybe-old.tmp", "UNDECLARED_ENTRY", "FILE",
        ),)),
        "runtime": ScopeInventory("ABSENT", 0),
    }
    result = assess_layout(policy, before, after)
    assert result["status"] == "UNVERIFIED"
    assert not result["new_findings"]
    assert len(cast(list, result["uncertain_findings"])) == 1


@pytest.mark.parametrize("name", ["*.tmp", "../other", "configs"])
def test_layout_policy_rejects_patterns_paths_and_duplicate_names(
    tmp_path: Path, name: str,
) -> None:
    _policy(tmp_path)
    path = tmp_path / "configs" / "workspace_layout_v1.yaml"
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    value["root"]["files"].append(name)
    path.write_text(yaml.safe_dump(value, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError, match="unique exact entry names"):
        load_layout_policy(tmp_path)


def test_frozen_baseline_detects_new_entry_created_between_invocations(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "existing.tmp").touch()
    first = inventory_layout(tmp_path, policy)
    baseline = load_or_create_layout_baseline(tmp_path, first)
    assert baseline is not None
    (tmp_path / "new-external.tmp").touch()
    second = inventory_layout(tmp_path, policy)
    restored = load_or_create_layout_baseline(tmp_path, second)
    assert restored == baseline
    result = assess_layout(policy, second, second, baseline=restored)
    assert result["status"] == "FAIL" and result["legacy_count"] == 1
    assert result["new_findings"] == result["out_of_band_findings"] == [{
        "scope": ".", "path": "new-external.tmp", "reason": "UNDECLARED_ENTRY", "kind": "FILE",
    }]
    (tmp_path / "new-external.tmp").unlink()
    assert assess_layout(
        policy, second, inventory_layout(tmp_path, policy), baseline=baseline,
    )["status"] == "WARN_LEGACY"


def test_policy_revision_classifies_frozen_existing_names_without_rebaselining(
    tmp_path: Path,
) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "runtime" / "cache").mkdir(parents=True)
    first = inventory_layout(tmp_path, policy)
    baseline = load_or_create_layout_baseline(tmp_path, first)
    assert baseline is not None
    allowed = {scope: dict(names) for scope, names in policy.allowed.items()}
    allowed["runtime"].pop("cache")
    changed = replace(policy, allowed=allowed)
    second = inventory_layout(tmp_path, changed)
    assert assess_layout(changed, second, second, baseline=baseline)["status"] == "WARN_LEGACY"


def test_incomplete_inventory_does_not_create_baseline(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    (tmp_path / "runtime" / "runs").mkdir(parents=True)
    (tmp_path / "runtime" / "cache").mkdir()
    snapshot = inventory_layout(tmp_path, replace(policy, limit=1))
    assert load_or_create_layout_baseline(tmp_path, snapshot) is None
    assert not (tmp_path / ".ai-bridge" / "workspace-layout-baseline-v1.json").exists()
