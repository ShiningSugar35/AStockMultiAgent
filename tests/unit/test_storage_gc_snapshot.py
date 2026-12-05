"""GC reuses one unchanged reference snapshot and invalidates it on foreign commits."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from astock.core.object_lifecycle import ObjectLifecycle
from astock.core.object_store import ObjectStore
from astock.operations import StorageLifecycleService
from tests.unit.test_storage_lifecycle import _make_paths, _make_policy, _make_state


def _legacy_objects(tmp_path: Path, count: int):
    paths = _make_paths(tmp_path)
    state = _make_state(tmp_path)
    objects = ObjectStore(paths.objects)
    refs = [objects.put_bytes(f"old garbage {index}".encode()) for index in range(count)]
    service = StorageLifecycleService(paths, state, objects, _make_policy())
    # All legacy producers are finished before this canonical store is activated.
    ObjectLifecycle(state, objects.root).bind()
    return service, refs


def test_gc_scans_references_once_for_its_own_commits(tmp_path, monkeypatch):
    service, refs = _legacy_objects(tmp_path, 8)
    plan = service.plan_object_disposal({ref.sha256 for ref in refs}, reason="RETIRED_FIXTURE")
    original = service.reference_hashes
    scans = 0

    def counted(connection, **kwargs):
        nonlocal scans
        scans += 1
        return original(connection, **kwargs)

    monkeypatch.setattr(service, "reference_hashes", counted)
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 8, result.skip_reasons
    assert scans == 1
    assert all(not ref.path.exists() for ref in refs)


def test_gc_rescans_after_another_connection_adds_a_real_reference(tmp_path, monkeypatch):
    service, refs = _legacy_objects(tmp_path, 2)
    plan = service.plan_object_disposal({ref.sha256 for ref in refs}, reason="RETIRED_FIXTURE")
    target = sorted(refs, key=lambda ref: ref.sha256)[0]
    original_scan = service.reference_hashes
    real_claim = ObjectLifecycle.claim_gc
    scans = 0
    injected = False

    def counted(connection, **kwargs):
        nonlocal scans
        scans += 1
        return original_scan(connection, **kwargs)

    def claim_after_other_writer(lifecycle, digest, *, connection=None):
        nonlocal injected
        if not injected:
            injected = True
            service.state.register_artifact(
                artifact_id="concurrent-live-reference", artifact_type="Fixture",
                schema_version="v1", object_hash=target.sha256, input_hashes=[],
            )
        return real_claim(lifecycle, digest, connection=connection)

    monkeypatch.setattr(service, "reference_hashes", counted)
    monkeypatch.setattr(ObjectLifecycle, "claim_gc", claim_after_other_writer)
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 1, result.skip_reasons
    assert scans == 2
    assert target.path.is_file()
    assert any("BECAME_REFERENCED" in reason for reason in result.skip_reasons)
    assert service.state.artifact_record("concurrent-live-reference") is not None

def _ordinary_file_service(tmp_path: Path):
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    return StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), _make_policy(),
    )


def test_gc_preserves_a_replacement_with_identical_size_and_timestamp(tmp_path):
    service = _ordinary_file_service(tmp_path)
    target = service.paths.runtime / "tmp" / "expired.tmp"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"old!")
    age = time.time() - 3 * 86400
    os.utime(target, (age, age))
    original = target.stat()
    plan = service.plan()
    candidate = next(item for item in plan.candidates if item.eligible)
    assert candidate.file_identity == (original.st_dev, original.st_ino)
    replacement = target.with_suffix(".replacement")
    replacement.write_bytes(b"new!")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    os.replace(replacement, target)
    assert target.stat().st_ino != original.st_ino
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert target.read_bytes() == b"new!"
    assert any("CHANGED_SINCE_PLAN" in reason for reason in result.skip_reasons)
    # A newly planned, still-expired independent file remains eligible for disposal.
    result = service.run(service.plan(), confirm=True)
    assert result.deleted_file_count == 1, result.skip_reasons
    assert not target.exists()


def test_gc_rechecks_staging_reference_after_its_bulk_inventory(tmp_path, monkeypatch):
    service = _ordinary_file_service(tmp_path)
    target = service.paths.report_staging / "new-stage" / "report.docx"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"staged report")
    age = time.time() - 3 * 86400
    os.utime(target, (age, age))
    plan = service.plan()
    assert any(item.eligible for item in plan.candidates)
    original_remove = service._remove_file_candidate

    def reference_then_remove(path, item, planned):
        service.state.set_checkpoint(
            scope_type="report", scope_key="new-stage",
            cursor={"phase": "render"}, status="STAGED",
        )
        return original_remove(path, item, planned)

    monkeypatch.setattr(service, "_remove_file_candidate", reference_then_remove)
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert target.read_bytes() == b"staged report"
    assert any("BECAME_ACTIVE_STAGING" in reason for reason in result.skip_reasons)


def test_gc_old_file_plan_requires_only_that_candidates_identity_refresh(tmp_path):
    service = _ordinary_file_service(tmp_path)
    target = service.paths.runtime / "tmp" / "expired.tmp"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"old")
    age = time.time() - 3 * 86400
    os.utime(target, (age, age))
    plan = service.plan()
    old_candidates = [item.model_copy(update={"file_identity": None}) for item in plan.candidates]
    legacy = plan.model_copy(update={"candidates": old_candidates})
    result = service.run(legacy, confirm=True)
    assert result.deleted_file_count == 0
    assert target.read_bytes() == b"old"
    assert any("FILE_IDENTITY_REPLAN_REQUIRED" in reason for reason in result.skip_reasons)
    result = service.run(service.plan(), confirm=True)
    assert result.deleted_file_count == 1, result.skip_reasons

@pytest.mark.skipif(os.name != "nt", reason="Windows uses ordinal case-insensitive filenames")
@pytest.mark.parametrize(("registered", "candidate"), [("Stage", "stage"), ("Ätlas", "ätlas")])
def test_gc_case_renamed_report_staging_remains_registered(tmp_path, registered, candidate):
    service = _ordinary_file_service(tmp_path)
    original_directory = service.paths.report_staging / registered
    original_directory.mkdir(parents=True, exist_ok=True)
    target = original_directory / "report.docx"
    target.write_bytes(b"registered report")
    age = time.time() - 3 * 86400
    os.utime(target, (age, age))
    original_identity = target.stat().st_ino
    service.state.set_checkpoint(
        scope_type="report", scope_key=registered, cursor={"phase": "render"}, status="STAGED",
    )
    renamed_directory = original_directory.with_name(candidate)
    original_directory.rename(renamed_directory)
    renamed = renamed_directory / "report.docx"
    assert renamed.stat().st_ino == original_identity
    plan = service.plan()
    selected = next(item for item in plan.candidates if item.category == "REPORT_STAGING")
    assert selected.referenced and not selected.eligible
    assert service._active_report_staging_keys({candidate}) == {candidate}
    assert service._active_report_staging_keys({"unrelated"}) == set()
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert renamed.read_bytes() == b"registered report"


@pytest.mark.skipif(os.name != "nt", reason="Windows Unicode filename comparison")
def test_gc_final_reference_fence_matches_unicode_case(tmp_path, monkeypatch):
    service = _ordinary_file_service(tmp_path)
    target = service.paths.report_staging / "ätlas" / "report.docx"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"live report")
    age = time.time() - 3 * 86400
    os.utime(target, (age, age))
    plan = service.plan()
    original_remove = service._remove_file_candidate

    def register_then_remove(path, item, planned):
        service.state.set_checkpoint(
            scope_type="report", scope_key="Ätlas", cursor={"phase": "render"}, status="STAGED",
        )
        return original_remove(path, item, planned)

    monkeypatch.setattr(service, "_remove_file_candidate", register_then_remove)
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert target.read_bytes() == b"live report"
    assert any("BECAME_ACTIVE_STAGING" in reason for reason in result.skip_reasons)

@pytest.mark.skipif(os.name != "nt", reason="Windows enumeration and handle directory metadata")
def test_gc_removes_a_finished_tree_with_nonempty_directory_allocation(tmp_path):
    from astock.storage_retention import snapshot_tree
    from tests.unit.test_storage_lifecycle import _age_tree

    service = _ordinary_file_service(tmp_path)
    scratch = service.paths.root / ".scratchpad" / "completed-dense-tree"
    nested = scratch / "payload"
    nested.mkdir(parents=True)
    # Long names force a directory index beyond the tiny empty-directory case.
    for index in range(64):
        (nested / (f"entry-{index:03d}-" + "x" * 120 + ".tmp")).write_bytes(b"payload")
    (scratch / ".cleanup-ready").write_text("task-finished", encoding="utf-8")
    _age_tree(scratch, time.time() - 3 * 86400)

    measured = snapshot_tree(scratch)
    verified = snapshot_tree(scratch, capture_entries=True)
    assert measured.complete and verified.complete
    assert measured.file_count == verified.file_count == 65
    assert measured.byte_size == verified.byte_size == 64 * len(b"payload") + len(b"task-finished")
    assert measured.fingerprint == verified.fingerprint
    assert all(info.st_ino for _, info in verified.entries)

    plan = service.automatic_plan()
    item = next(item for item in plan.candidates if item.relative_path.endswith(scratch.name))
    assert item.eligible and item.scan_complete
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 65, result.skip_reasons
    assert result.deleted_bytes == verified.byte_size
    assert not scratch.exists()

