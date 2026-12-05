"""Defect-first tests for storage lifecycle planning, audit, run, and operations SLO."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from astock.core.native_files import NativeTree
from astock.core.object_lifecycle import ObjectLifecycle
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.operations import (
    OperationsSLOPolicy,
    StorageAutomationPolicy,
    StorageCandidate,
    StorageClassPolicy,
    StorageLifecyclePolicy,
    StorageLifecycleService,
    StorageTreePolicy,
    StorageWatermarks,
    load_storage_lifecycle_policy,
)
from astock.settings import ProjectPaths
from astock.storage_retention import ProcessIdentity, scan_file_batch

PROJECT_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_policy(
    *,
    object_retention_days: int = 14,
    tmp_retention_hours: int = 24,
    staging_retention_hours: int = 24,
    report_retention_days: int = 90,
    log_retention_hours: int = 336,
    scan_limit: int = 500,
    object_scan_limit: int = 500,
    runtime_warning: int = 5 * 1024**3,
    runtime_critical: int = 10 * 1024**3,
    object_warning: int = 4 * 1024**3,
    report_warning: int = 1 * 1024**3,
    temp_warning: int = 1 * 1024**3,
    evidence_freshness: int = 86400,
    backlog_warning: int = 100,
    provider_warning: int = 1,
    report_target: float = 0.95,
) -> StorageLifecyclePolicy:
    return StorageLifecyclePolicy(
        schema_version="storage-lifecycle-policy-v1",
        object_store=StorageClassPolicy(
            orphan_retention_days=object_retention_days,
            scan_limit=object_scan_limit,
        ),
        runtime_tmp=StorageClassPolicy(retention_hours=tmp_retention_hours, scan_limit=scan_limit),
        report_staging=StorageClassPolicy(
            retention_hours=staging_retention_hours, scan_limit=scan_limit
        ),
        report_output=StorageClassPolicy(
            orphan_retention_days=report_retention_days, scan_limit=scan_limit
        ),
        logs=StorageClassPolicy(retention_hours=log_retention_hours, scan_limit=scan_limit),
        quality_run_tmp=StorageTreePolicy(
            retention_hours=2,
            orphan_retention_hours=24,
            patterns=["tmp"],
            max_depth=2,
        ),
        longrun_scratch=StorageTreePolicy(
            retention_hours=24,
            patterns=["pytest*", "cache-*", "process-tmp", "tmp*"],
            max_depth=5,
        ),
        stale_worktrees=StorageTreePolicy(retention_hours=48, patterns=["*"], max_depth=1),
        runtime_test_scratch=StorageTreePolicy(
            retention_hours=24,
            patterns=["pytest-*", "uv-cache-*"],
            max_depth=1,
        ),
        ai_bridge_tmp=StorageTreePolicy(retention_hours=24, patterns=["tmp*"], max_depth=1),
        automation=StorageAutomationPolicy(
            enabled=True,
            interval_hours=6,
            max_delete_bytes_per_run=20 * 1024**3,
        ),
        watermarks=StorageWatermarks(
            runtime_warning_bytes=runtime_warning,
            runtime_critical_bytes=runtime_critical,
            object_store_warning_bytes=object_warning,
            report_warning_bytes=report_warning,
            temp_warning_bytes=temp_warning,
            ephemeral_warning_bytes=4 * 1024**3,
            ephemeral_critical_bytes=8 * 1024**3,
            volume_free_warning_bytes=40 * 1024**3,
            volume_free_critical_bytes=20 * 1024**3,
        ),
        operations_slo=OperationsSLOPolicy(
            evidence_freshness_target_seconds=evidence_freshness,
            monitor_backlog_warning=backlog_warning,
            provider_degraded_warning=provider_warning,
            report_success_rate_target=report_target,
        ),
    )


def _make_paths(tmp_path: Path) -> ProjectPaths:
    return ProjectPaths(
        root=tmp_path,
        runtime=tmp_path / "runtime",
        objects=tmp_path / "runtime" / "objects" / "sha256",
        parquet=tmp_path / "runtime" / "data" / "parquet",
        manifests=tmp_path / "runtime" / "manifests",
        state_db=tmp_path / "runtime" / "state.sqlite",
    )


def _make_state(tmp_path: Path) -> StateStore:
    state = StateStore(tmp_path / "runtime" / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    return state


def _write_file(path: Path, content: bytes = b"test", mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _age_tree(root: Path, mtime: float) -> None:
    for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
        os.utime(path, (mtime, mtime))
    os.utime(root, (mtime, mtime))


def _make_object(objects_root: Path, sha256: str, data: bytes = b"obj") -> Path:
    path = objects_root / sha256[:2] / sha256[2:4] / sha256
    _write_file(path, data)
    return path


def _dummy_sha256(seed: str = "a") -> str:
    """Generate a deterministic valid sha256 for arbitrary test seeds."""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Policy validation
# ---------------------------------------------------------------------------


def test_registered_worktree_expired_quality_tmp_is_cleaned_not_source(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(
        paths,
        _make_state(tmp_path),
        ObjectStore(paths.objects),
        _make_policy(),
    )
    linked = paths.runtime / "worktrees" / "live"
    target = linked / ".ai-bridge" / "quality-runs" / "run-1" / "tmp"
    _write_file(target / "test.sqlite", b"reproducible-test-data")
    _write_file(target.parent / "result.json", b'{"child_exit_code":0}')
    _write_file(linked / "source.py", b"preserve")
    _write_file(
        tmp_path / ".git" / "worktrees" / "live" / "gitdir",
        str(linked / ".git").encode(),
    )
    _age_tree(target, (datetime.now(UTC) - timedelta(hours=3)).timestamp())
    plan = service.automatic_plan()
    candidate = next(item for item in plan.candidates if item.category == "QUALITY_RUN_TMP")
    assert candidate.eligible
    assert service.audit(plan).status == "PASS"
    parent = next(item for item in plan.candidates if item.category == "STALE_WORKTREE")
    assert parent.referenced and not parent.eligible
    assert plan.ephemeral_bytes == parent.byte_size  # no nested double count
    run = service.run(plan, confirm=True)
    assert run.deleted_bytes == len(b"reproducible-test-data")
    assert not target.exists()
    assert (linked / "source.py").read_bytes() == b"preserve"
    assert (target.parent / "result.json").is_file()


def test_registered_worktree_active_and_changed_tmp_remain_protected(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(
        paths,
        _make_state(tmp_path),
        ObjectStore(paths.objects),
        _make_policy(),
    )
    linked = paths.runtime / "worktrees" / "live"
    target = linked / ".ai-bridge" / "quality-runs" / "run-1" / "tmp"
    _write_file(target / "data", b"first")
    _write_file(
        tmp_path / ".git" / "worktrees" / "live" / "gitdir",
        str(linked / ".git").encode(),
    )
    candidate = next(
        item
        for item in service.automatic_plan().candidates
        if item.category == "QUALITY_RUN_TMP"
    )
    assert not candidate.eligible
    _write_file(target.parent / "result.json", b'{"child_exit_code":0}')
    _age_tree(target, (datetime.now(UTC) - timedelta(hours=3)).timestamp())
    plan = service.automatic_plan()
    _write_file(target / "changed", b"new")
    run = service.run(plan, confirm=True)
    assert run.deleted_bytes == 0
    assert any("CHANGED_SINCE_PLAN" in item for item in run.skip_reasons)
    assert target.is_dir()


def test_worktree_source_cannot_be_forged_as_quality_tmp(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(
        paths,
        _make_state(tmp_path),
        ObjectStore(paths.objects),
        _make_policy(),
    )
    linked = paths.runtime / "worktrees" / "live"
    _write_file(linked / "src" / "tmp" / "source.py", b"keep")
    _write_file(
        tmp_path / ".git" / "worktrees" / "live" / "gitdir",
        str(linked / ".git").encode(),
    )
    assert not service._allowed_candidate_path(linked / "src" / "tmp", "QUALITY_RUN_TMP")



def test_quality_run_redirect_is_rejected_before_candidate_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(
        paths,
        _make_state(tmp_path),
        ObjectStore(paths.objects),
        _make_policy(),
    )
    run_root = tmp_path / ".ai-bridge" / "quality-runs" / "run-junction"
    target = run_root / "tmp"
    _write_file(target / "data", b"keep")
    _write_file(run_root / "result.json", b'{"child_exit_code":0}')
    _age_tree(target, (datetime.now(UTC) - timedelta(hours=3)).timestamp())

    original_is_junction = Path.is_junction

    def fake_is_junction(path: Path) -> bool:
        return path.name == "run-junction" or original_is_junction(path)

    monkeypatch.setattr(Path, "is_junction", fake_is_junction)
    plan = service.automatic_plan()

    assert not any(
        "run-junction" in item.relative_path and item.category == "QUALITY_RUN_TMP"
        for item in plan.candidates
    )
    assert (target / "data").read_bytes() == b"keep"


class TestStorageLifecyclePolicy:
    def test_valid_policy_from_config(self, tmp_path: Path) -> None:
        config_path = tmp_path / "storage_lifecycle.yaml"
        config_path.write_text(
            """
schema_version: storage-lifecycle-policy-v1
object_store:
  orphan_retention_days: 14
  scan_limit: 100
runtime_tmp:
  retention_hours: 24
  scan_limit: 100
report_staging:
  retention_hours: 24
  scan_limit: 100
report_output:
  orphan_retention_days: 90
  scan_limit: 100
logs:
  retention_hours: 336
  scan_limit: 100
watermarks:
  runtime_warning_bytes: 5368709120
  runtime_critical_bytes: 10737418240
  object_store_warning_bytes: 4294967296
  report_warning_bytes: 1073741824
  temp_warning_bytes: 1073741824
operations_slo:
  evidence_freshness_target_seconds: 86400
  monitor_backlog_warning: 100
  provider_degraded_warning: 1
  report_success_rate_target: 0.95
""",
            encoding="utf-8",
        )
        policy = load_storage_lifecycle_policy(config_path)
        assert policy.schema_version == "storage-lifecycle-policy-v1"
        assert policy.object_store.orphan_retention_days == 14
        assert policy.automation.enabled is True
        assert policy.quality_run_tmp.orphan_retention_hours == 24
        assert policy.operations_slo.evidence_freshness_target_seconds == 86400

    def test_policy_rejects_both_retentions(self) -> None:
        with pytest.raises(ValidationError):
            StorageClassPolicy(orphan_retention_days=14, retention_hours=24, scan_limit=100)

    def test_policy_rejects_no_retention(self) -> None:
        with pytest.raises(ValidationError):
            StorageClassPolicy(scan_limit=100)

    def test_watermarks_reject_inverted(self) -> None:
        with pytest.raises(ValidationError):
            StorageWatermarks(
                runtime_warning_bytes=2000,
                runtime_critical_bytes=1000,
                object_store_warning_bytes=1000,
                report_warning_bytes=1000,
                temp_warning_bytes=1000,
            )


# ---------------------------------------------------------------------------
# StorageLifecycleService.plan
# ---------------------------------------------------------------------------


class TestStorageLifecyclePlan:
    def test_plan_empty_directories(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        assert plan.scanned_file_count == 0
        assert plan.eligible_file_count == 0
        assert plan.watermark_status == "OK"
        assert plan.deletion_requires_confirmation is True
        assert isinstance(plan.plan_id, str) and len(plan.plan_id) == 64

    def test_plan_categorizes_object_store_referenced(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("a")
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO artifact_registry(artifact_id,type,schema_version,"
                "object_hash,input_hashes_json,created_at) VALUES(?,?,?,?,?,?)",
                ("test-artifact:1", "TestType", "v1", sha, "[]", "2026-01-01T00:00:00Z"),
            )
        _make_object(paths.objects, sha)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        referenced = [c for c in plan.candidates if c.referenced]
        assert len(referenced) == 1
        assert referenced[0].category == "OBJECT_STORE"
        assert referenced[0].eligible is False
        assert referenced[0].reason == "REFERENCED_OBJECT_PROTECTED"

    def test_plan_detects_expired_unreferenced_objects(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("b")
        obj_path = _make_object(paths.objects, sha)
        old_time = time.time() - 30 * 86400
        os.utime(obj_path, (old_time, old_time))
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        unreferenced_expired = [
            c
            for c in plan.candidates
            if c.category == "OBJECT_STORE" and c.eligible and not c.referenced
        ]
        assert len(unreferenced_expired) == 1
        assert unreferenced_expired[0].reason == "UNREFERENCED_OBJECT_EXPIRED"

    def test_plan_marks_not_expired_objects(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("c")
        _make_object(paths.objects, sha)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        not_expired = [
            c
            for c in plan.candidates
            if c.category == "OBJECT_STORE" and c.reason == "OBJECT_NOT_EXPIRED"
        ]
        assert len(not_expired) == 1

    def test_plan_covers_report_staging(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        staging_file = paths.report_staging / "report1" / "output.docx"
        old_time = time.time() - 48 * 3600
        _write_file(staging_file, b"report", mtime=old_time)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        staging = [c for c in plan.candidates if c.category == "REPORT_STAGING"]
        assert len(staging) == 1
        assert staging[0].eligible is True
        assert staging[0].reason == "REPORT_STAGING_EXPIRED"

    def test_plan_protects_active_report_staging(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        report_key = "active-report"
        state.set_checkpoint(
            scope_type="report",
            scope_key=report_key,
            cursor={"phase": "render"},
            status="STAGED",
        )
        staged = paths.report_staging / report_key / "report.docx"
        _write_file(staged, b"staged", mtime=time.time() - 48 * 3600)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        candidate = next(c for c in plan.candidates if c.relative_path.endswith("report.docx"))
        assert candidate.category == "REPORT_STAGING"
        assert candidate.referenced is True
        assert candidate.eligible is False
        assert candidate.reason == "ACTIVE_REPORT_STAGING_PROTECTED"

    def test_plan_marks_old_unreferenced_report_output_eligible(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        output = paths.reports / "output" / "orphan.docx"
        _write_file(output, b"orphan", mtime=time.time() - 120 * 86400)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        candidate = next(c for c in plan.candidates if c.relative_path.endswith("orphan.docx"))
        assert candidate.category == "REPORT_OUTPUT"
        assert candidate.referenced is False
        assert candidate.eligible is True
        assert candidate.reason == "UNREFERENCED_REPORT_EXPIRED"

    def test_plan_protects_registered_report_output(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        output = paths.reports / "output" / "kept.docx"
        _write_file(output, b"kept", mtime=time.time() - 120 * 86400)
        with state.connect() as connection:
            connection.execute(
                "INSERT INTO report_manifest(report_key,request_hash,input_hashes_json,"
                "template_version,renderer,renderer_version,output_format,privacy_level,"
                "citation_level,citations_json,assets_json,output_file_name,publish_status,"
                "publish_attempts,destination_policy,recovered_existing,created_at,"
                "manifest_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "kept-report", "rh", "[]", "v1", "DOCX", "1.0", "DOCX",
                    "INTERNAL_PRIVATE", "SUMMARY", "{}", "{}", "kept.docx",
                    "PUBLISHED", 1, "RUNTIME", 0, "2026-01-01T00:00:00Z", "{}",
                    "2026-01-01T00:00:00Z",
                ),
            )
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        candidate = next(c for c in plan.candidates if c.relative_path.endswith("kept.docx"))
        assert candidate.category == "REPORT_OUTPUT"
        assert candidate.referenced is True
        assert candidate.eligible is False
        assert candidate.reason == "REFERENCED_REPORT_PROTECTED"

    def test_plan_covers_log_backups(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        log_file = paths.logs / "astock-operational.jsonl.1"
        old_time = time.time() - 400 * 3600
        _write_file(log_file, b"log", mtime=old_time)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        logs = [c for c in plan.candidates if c.category == "LOG_BACKUP"]
        assert len(logs) == 1
        assert logs[0].eligible is True
        assert logs[0].reason == "LOG_BACKUP_EXPIRED"

    def test_plan_active_log_protected(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        log_file = paths.logs / "astock-operational.jsonl"
        _write_file(log_file, b"active log")
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        active = [
            c
            for c in plan.candidates
            if c.category == "LOG_BACKUP" and c.reason == "ACTIVE_LOG_PROTECTED"
        ]
        assert len(active) == 1
        assert active[0].eligible is False

    def test_plan_covers_runtime_tmp(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        tmp_file = paths.runtime / "tmp" / "smoke.log"
        old_time = time.time() - 48 * 3600
        _write_file(tmp_file, b"tmp", mtime=old_time)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        tmp = [c for c in plan.candidates if c.category == "RUNTIME_TMP"]
        assert len(tmp) == 1
        assert tmp[0].eligible is True
        assert tmp[0].reason == "RUNTIME_TMP_EXPIRED"

    def test_plan_sorted_by_category_and_path(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("d")
        _make_object(paths.objects, sha)
        _write_file(paths.report_staging / "b" / "x.docx", b"x")
        _write_file(paths.report_staging / "a" / "y.docx", b"y")
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        cats = [c.category for c in plan.candidates]
        assert cats == sorted(cats)

    def test_plan_scan_truncation(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        for i in range(5):
            _write_file(paths.runtime / "tmp" / f"file{i}.txt", f"data{i}".encode())
        objects = ObjectStore(paths.objects)
        policy = _make_policy(scan_limit=2, object_scan_limit=2)
        service = StorageLifecycleService(paths, state, objects, policy)
        plan = service.plan()
        assert plan.scan_truncated is True
        assert plan.scanned_file_count == 2

    def test_plan_watermark_warning(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        _write_file(paths.runtime / "tmp" / "big.bin", b"x" * 2048)
        policy = _make_policy(temp_warning=1024)
        service = StorageLifecycleService(paths, state, objects, policy)
        plan = service.plan()
        assert plan.watermark_status == "WARNING"

    def test_plan_report_watermark_warning(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        _write_file(paths.reports / "output" / "large.docx", b"x" * 2048)
        policy = _make_policy(report_warning=1024)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), policy)
        plan = service.plan()
        assert plan.report_bytes >= 2048
        assert plan.watermark_status == "WARNING"

    def test_plan_invalid_object_store_entry_protected(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        bad_file = paths.objects / "not-a-hash"
        old_time = time.time() - 30 * 86400
        _write_file(bad_file, b"junk", mtime=old_time)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        bad = [c for c in plan.candidates if "INVALID_OBJECT_STORE_ENTRY" in c.reason]
        assert len(bad) == 1
        assert bad[0].eligible is False


# ---------------------------------------------------------------------------
# StorageLifecycleService.audit
# ---------------------------------------------------------------------------


class TestStorageLifecycleAudit:
    def test_audit_pass_clean_plan(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        audit = service.audit(plan)
        assert audit.status == "PASS"
        assert audit.finding_codes == []

    def test_audit_fail_referenced_marked_for_delete(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        fake_candidate = StorageCandidate(
            category="OBJECT_STORE",
            relative_path="runtime/objects/sha256/aa/bb/aaaabbbb",
            byte_size=0,
            mtime_ns=0,
            referenced=True,
            eligible=True,
            reason="TEST",
        )
        plan_with_bad = plan.model_copy(
            update={"candidates": list(plan.candidates) + [fake_candidate]}
        )
        audit = service.audit(plan_with_bad)
        assert audit.status == "FAIL"
        assert "REFERENCED_CANDIDATE_MARKED_FOR_DELETE" in audit.finding_codes

    def test_audit_scan_truncated_is_nonblocking_batch_warning(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan().model_copy(update={"scan_truncated": True})
        audit = service.audit(plan)
        assert audit.status == "PASS"
        assert "SCAN_TRUNCATED" in audit.finding_codes


# ---------------------------------------------------------------------------
# StorageLifecycleService.run
# ---------------------------------------------------------------------------


class TestStorageLifecycleRun:
    def test_run_rejects_without_confirm(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        with pytest.raises(ValueError, match="requires explicit confirmation"):
            service.run(plan, confirm=False)

    def test_run_rejects_if_audit_fails(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        bad = StorageCandidate(
            category="OBJECT_STORE",
            relative_path="../escape.bin",
            byte_size=0,
            mtime_ns=0,
            referenced=False,
            eligible=True,
            reason="TEST",
        )
        plan = plan.model_copy(update={"candidates": [*plan.candidates, bad]})
        with pytest.raises(ValueError, match="failed audit"):
            service.run(plan, confirm=True)

    def test_run_deletes_expired_files(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        obj_path = ObjectStore(paths.objects).put_bytes(b"f").path
        old_time = time.time() - 30 * 86400
        os.utime(obj_path, (old_time, old_time))
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        ObjectLifecycle(service.state, paths.objects).bind()
        plan = service.plan()
        eligible_count = plan.eligible_file_count
        assert eligible_count >= 1
        run = service.run(plan, confirm=True)
        assert run.confirmed is True
        assert run.deleted_file_count >= 1
        assert run.deleted_bytes > 0
        assert not obj_path.exists()

    def test_run_skips_already_missing(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("b")  # valid hex
        obj_path = _make_object(paths.objects, sha)
        old_time = time.time() - 30 * 86400
        os.utime(obj_path, (old_time, old_time))
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        ObjectLifecycle(service.state, paths.objects).bind()
        plan = service.plan()
        # Delete the file before run
        obj_path.unlink()
        run = service.run(plan, confirm=True)
        assert run.deleted_file_count == 0
        assert any("ALREADY_MISSING" in r for r in run.skip_reasons)

    def test_run_skips_changed_since_plan(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("c")  # valid hex (different from others)
        obj_path = _make_object(paths.objects, sha)
        old_time = time.time() - 30 * 86400
        os.utime(obj_path, (old_time, old_time))
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        ObjectLifecycle(service.state, paths.objects).bind()
        plan = service.plan()
        # Modify the file after plan (different size and mtime)
        time.sleep(0.05)
        _write_file(obj_path, b"modified content here", mtime=time.time())
        run = service.run(plan, confirm=True)
        assert run.deleted_file_count == 0
        assert any("CHANGED_SINCE_PLAN" in r for r in run.skip_reasons)

    @pytest.mark.parametrize(
        ("winerror", "expected_reason"),
        [(32, "LOCKED_SKIPPED"), (33, "LOCKED_SKIPPED"), (5, "PERMISSION_DENIED"),
         (None, "DELETE_FAILED")],
    )
    def test_run_skips_windows_locked_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        winerror: int | None, expected_reason: str,
    ) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        obj_path = objects.put_bytes(b"i").path
        other = objects.put_bytes(b"j").path
        old_time = time.time() - 30 * 86400
        for path in (obj_path, other):
            os.utime(path, (old_time, old_time))
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        ObjectLifecycle(state, paths.objects).bind()
        plan = service.plan()
        original_unlink = Path.unlink

        class SimulatedWindowsError(PermissionError):
            def __init__(self, code: int) -> None:
                super().__init__("access denied")
                self.winerror = code

        def locked_unlink(self: Path, *args: Any, **kwargs: Any) -> None:
            if self == obj_path:
                if winerror is not None:
                    raise SimulatedWindowsError(winerror)
                raise OSError("I/O")
            return original_unlink(self, *args, **kwargs)

        original_remove = NativeTree.remove

        def locked_remove(
            self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
        ) -> None:
            if self.path.joinpath(*parts) == obj_path:
                if winerror is not None:
                    raise SimulatedWindowsError(winerror)
                raise OSError("I/O")
            original_remove(self, parts, expected, **kwargs)

        with monkeypatch.context() as patch:
            if os.name == "nt":
                patch.setattr(NativeTree, "remove", locked_remove)
            else:
                patch.setattr(Path, "unlink", locked_unlink)
            run = service.run(plan, confirm=True)
        assert run.deleted_file_count == 1
        assert not other.exists()
        assert obj_path.exists()
        relative = obj_path.relative_to(paths.root).as_posix()
        assert run.skip_reasons == [f"{expected_reason}:{relative}"]
        # Re-plan rather than retrying a stale deletion decision.
        retried = service.run(service.plan(), confirm=True)
        assert retried.deleted_file_count == 1
        assert not obj_path.exists()

    def test_scan_permission_failure_is_incomplete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        root = tmp_path / "scan"
        denied = root / "denied"
        denied.mkdir(parents=True)
        (denied / "protected.txt").write_text("protected", encoding="utf-8")
        visible = root / "visible.txt"
        visible.write_text("visible", encoding="utf-8")
        original_scandir = os.scandir

        def denied_scandir(path: Any = ".") -> Any:
            if path == denied:
                raise PermissionError("denied")
            return original_scandir(path)

        monkeypatch.setattr(os, "scandir", denied_scandir)
        rows, incomplete = StorageLifecycleService._scan_files(root, 20)  # noqa: SLF001
        assert incomplete
        assert [path for path, _ in rows] == [visible]

    def test_run_skips_outside_allowed_root(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        bad_candidate = StorageCandidate(
            category="OBJECT_STORE",
            relative_path="../escape/path.bin",
            byte_size=0,
            mtime_ns=0,
            referenced=False,
            eligible=True,
            reason="TEST",
        )
        plan_bad = plan.model_copy(update={"candidates": list(plan.candidates) + [bad_candidate]})
        # Audit will fail due to CANDIDATE_OUTSIDE_ALLOWED_ROOT, so run raises
        with pytest.raises(ValueError, match="failed audit"):
            service.run(plan_bad, confirm=True)

    def test_run_skips_newly_referenced_objects(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("j")
        obj_path = _make_object(paths.objects, sha)
        old_time = time.time() - 30 * 86400
        os.utime(obj_path, (old_time, old_time))
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        ObjectLifecycle(service.state, paths.objects).bind()
        plan = service.plan()
        # Register the hash in artifact_registry after plan (simulating concurrent use)
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO artifact_registry(artifact_id,type,schema_version,"
                "object_hash,input_hashes_json,created_at) VALUES(?,?,?,?,?,?)",
                ("late-artifact:1", "TestType", "v1", sha, "[]", "2026-01-01T00:00:00Z"),
            )
        run = service.run(plan, confirm=True)
        assert run.deleted_file_count == 0
        assert any("BECAME_REFERENCED" in r for r in run.skip_reasons)

    def test_run_idempotent_on_empty_plan(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        run1 = service.run(plan, confirm=True)
        run2 = service.run(plan, confirm=True)
        assert run1.deleted_file_count == 0
        assert run2.deleted_file_count == 0


    def test_truncated_scan_can_make_bounded_cleanup_progress(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        old_time = time.time() - 48 * 3600
        for index in range(9):
            _write_file(paths.runtime / "tmp" / f"old-{index}.tmp", b"x", mtime=old_time)
        policy = _make_policy(scan_limit=3, object_scan_limit=3)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), policy)
        deleted = 0
        for _ in range(4):
            plan = service.plan()
            audit = service.audit(plan)
            assert audit.status == "PASS"
            if plan.scan_truncated:
                assert "SCAN_TRUNCATED" in audit.finding_codes
            run = service.run(plan, confirm=True)
            deleted += run.deleted_file_count
            if not any(paths.runtime.joinpath("tmp").glob("*.tmp")):
                break
        assert deleted == 9
        assert not any(paths.runtime.joinpath("tmp").glob("*.tmp"))


# ---------------------------------------------------------------------------
# OperationsSLOReport
# ---------------------------------------------------------------------------


class TestOperationsSLOReport:
    def test_slo_report_clean_state(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        report = service.operations_slo_report()
        assert report.status == "PASS"
        assert report.finding_codes == []
        assert report.evidence_freshness_status == "UNKNOWN"
        assert report.provider_degraded_count == 0
        assert report.monitor_pending_task_count == 0
        assert report.runtime_bytes >= 0
        assert report.object_store_bytes >= 0

    def test_slo_report_detects_degraded_providers(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO provider_health(provider_id,capability_hash,status,"
                "last_probe_at,failure_count,last_error_class) "
                "VALUES(?,?,?,?,?,?)",
                ("test-provider", "test-cap-hash", "DEGRADED", "2026-01-01T00:00:00Z",
                 0, None),
            )
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        report = service.operations_slo_report()
        assert report.provider_degraded_count >= 1
        assert "PROVIDER_DEGRADATION_PRESENT" in report.finding_codes

    def test_slo_report_detects_high_backlog(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        now_iso = datetime.now(UTC).isoformat()
        with state.connect() as conn:
            # Insert required parent rows for FK constraints
            for i in range(10):
                conn.execute(
                    "INSERT INTO continuous_monitor_target(target_id,market,symbol,"
                    "company_id,display_name,reasons_json,aliases_json,status,"
                    "object_hash,enrolled_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (f"tgt-{i}", "XSHG", f"60000{i}", f"co-{i}", f"Company {i}",
                     "[]", "[]", "ACTIVE", "aa" * 32, now_iso, now_iso),
                )
                conn.execute(
                    "INSERT INTO continuous_monitor_event(event_id,target_id,"
                    "event_type,severity,observed_at,available_at,source,"
                    "payload_hash,dedupe_key,affected_modules_json,"
                    "requires_research,object_hash,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"evt-{i}", f"tgt-{i}", "SCHEDULED_REVIEW_DUE", "INFO",
                     now_iso, now_iso, "test", "aa" * 32, f"dedupe-{i}",
                     "[]", 0, "aa" * 32, now_iso),
                )
            for i in range(10):
                conn.execute(
                    "INSERT INTO continuous_monitor_task(task_id,event_id,target_id,"
                    "company_id,requested_modules_json,priority,status,object_hash,"
                    "attempts,available_at,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"task-{i}", f"evt-{i}", f"tgt-{i}", f"co-{i}",
                     "[]", "NORMAL", "PENDING", "aa" * 32, 0,
                     now_iso, now_iso, now_iso),
                )
        objects = ObjectStore(paths.objects)
        policy = _make_policy(backlog_warning=5)
        service = StorageLifecycleService(paths, state, objects, policy)
        report = service.operations_slo_report()
        assert report.monitor_pending_task_count >= 10
        assert "MONITOR_BACKLOG_HIGH" in report.finding_codes

    def test_slo_report_evidence_freshness_pass(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        now_iso = datetime.now(UTC).isoformat()
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO source_snapshot_index(snapshot_id,source_id,object_hash,"
                "fetched_at,availability_at,fetch_status) "
                "VALUES(?,?,?,?,?,?)",
                ("snap:1", "src:1", _dummy_sha256("k"),
                 now_iso, now_iso, "SUCCEEDED"),
            )
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        report = service.operations_slo_report()
        assert report.evidence_freshness_status == "PASS"
        assert report.latest_evidence_age_seconds is not None
        assert report.latest_evidence_age_seconds <= 10

    def test_slo_report_evidence_freshness_warn(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        old_time = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO source_snapshot_index(snapshot_id,source_id,object_hash,"
                "fetched_at,availability_at,fetch_status) "
                "VALUES(?,?,?,?,?,?)",
                ("snap:2", "src:2", _dummy_sha256("n"),
                 old_time, old_time, "SUCCEEDED"),
            )
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        report = service.operations_slo_report()
        assert report.evidence_freshness_status == "WARN"
        assert "EVIDENCE_FRESHNESS_SLO_MISSED" in report.finding_codes

    def test_slo_report_includes_disk_usage(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        _make_object(paths.objects, _dummy_sha256("q"), b"data" * 100)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        report = service.operations_slo_report()
        assert report.object_store_bytes > 0

    def test_slo_report_report_success_rate(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        with state.connect() as conn:
            for i in range(4):
                conn.execute(
                    "INSERT INTO report_manifest(report_key,request_hash,"
                    "input_hashes_json,template_version,renderer,renderer_version,"
                    "output_format,privacy_level,citation_level,citations_json,"
                    "assets_json,publish_status,publish_attempts,destination_policy,"
                    "recovered_existing,created_at,manifest_json,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"rpt-{i}", f"rh-{i}", "[]", "v1", "DOCX", "1.0",
                     "DOCX", "INTERNAL_PRIVATE", "SUMMARY", "{}", "{}",
                     "PUBLISHED", 1, "LOCAL", 0, "2026-01-01T00:00:00Z",
                     "{}", "2026-01-01T00:00:00Z"),
                )
            conn.execute(
                "INSERT INTO report_manifest(report_key,request_hash,"
                "input_hashes_json,template_version,renderer,renderer_version,"
                "output_format,privacy_level,citation_level,citations_json,"
                "assets_json,publish_status,publish_attempts,destination_policy,"
                "recovered_existing,created_at,manifest_json,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("rpt-fail", "rh-fail", "[]", "v1", "DOCX", "1.0",
                 "DOCX", "INTERNAL_PRIVATE", "SUMMARY", "{}", "{}",
                 "FAILED", 1, "LOCAL", 0, "2026-01-01T00:00:00Z",
                 "{}", "2026-01-01T00:00:00Z"),
            )
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        report = service.operations_slo_report()
        assert report.report_total_count == 5
        assert report.report_published_count == 4
        assert report.report_success_rate is not None
        assert abs(report.report_success_rate - 0.8) < 0.01

    def test_slo_report_watermark_warning(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        _write_file(paths.runtime / "tmp" / "big.bin", b"x" * 2048)
        objects = ObjectStore(paths.objects)
        policy = _make_policy(temp_warning=1024)
        service = StorageLifecycleService(paths, state, objects, policy)
        report = service.operations_slo_report()
        assert "STORAGE_WATERMARK_EXCEEDED" in report.finding_codes


# ---------------------------------------------------------------------------
# Reference hash collection
# ---------------------------------------------------------------------------


class TestReferenceHashCollection:
    def test_collects_hashes_from_artifact_registry(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("r")
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO artifact_registry(artifact_id,type,schema_version,"
                "object_hash,input_hashes_json,created_at) VALUES(?,?,?,?,?,?)",
                ("test:1", "T", "v1", sha, json.dumps([_dummy_sha256("s")]),
                 "2026-01-01T00:00:00Z"),
            )
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        referenced = service._referenced_hashes()
        assert sha in referenced
        assert _dummy_sha256("s") in referenced

    def test_collects_hashes_from_json_arrays(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        sha = _dummy_sha256("t")
        with state.connect() as conn:
            conn.execute(
                "INSERT INTO artifact_registry(artifact_id,type,schema_version,"
                "object_hash,input_hashes_json,created_at) VALUES(?,?,?,?,?,?)",
                ("test:2", "T", "v1", _dummy_sha256("u"),
                 json.dumps({"hashes": [sha]}), "2026-01-01T00:00:00Z"),
            )
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        referenced = service._referenced_hashes()
        assert sha in referenced


# ---------------------------------------------------------------------------
# Integration: plan → audit → run flow
# ---------------------------------------------------------------------------


class TestEndToEndFlow:
    def test_full_plan_audit_run_cycle(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        obj_path = ObjectStore(paths.objects).put_bytes(b"v").path
        old_time = time.time() - 30 * 86400
        os.utime(obj_path, (old_time, old_time))
        staging_file = paths.report_staging / "old" / "report.docx"
        _write_file(staging_file, b"old report", mtime=old_time)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        ObjectLifecycle(service.state, paths.objects).bind()
        plan = service.plan()
        assert plan.eligible_file_count == 2
        assert plan.deletion_requires_confirmation is True
        audit = service.audit(plan)
        assert audit.status == "PASS"
        assert audit.finding_codes == []
        run = service.run(plan, confirm=True)
        assert run.confirmed is True
        assert run.deleted_file_count == 2
        assert run.deleted_bytes > 0
        assert not obj_path.exists() and not staging_file.exists()

    def test_plan_audit_fail_blocks_run(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan = service.plan()
        bad = StorageCandidate(
            category="OBJECT_STORE",
            relative_path="../escape.bin",
            byte_size=0,
            mtime_ns=0,
            referenced=False,
            eligible=True,
            reason="TEST",
        )
        plan = plan.model_copy(update={"candidates": [*plan.candidates, bad]})
        audit = service.audit(plan)
        assert audit.status == "FAIL"
        with pytest.raises(ValueError, match="failed audit"):
            service.run(plan, confirm=True)

    def test_plan_idempotent_for_same_state(self, tmp_path: Path) -> None:
        """Two plans on the same empty state should produce the same structure."""
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        objects = ObjectStore(paths.objects)
        service = StorageLifecycleService(paths, state, objects, _make_policy())
        plan1 = service.plan()
        plan2 = service.plan()
        assert plan1.plan_id == plan2.plan_id
        assert plan1.scanned_file_count == plan2.scanned_file_count
        assert plan1.eligible_file_count == plan2.eligible_file_count
        assert len(plan1.candidates) == len(plan2.candidates)



# ---------------------------------------------------------------------------
# Ephemeral tree retention
# ---------------------------------------------------------------------------


def test_task_scratchpad_only_reaps_explicitly_finished_unchanged_tree(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    service = StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), _make_policy(),
    )
    now = datetime(2026, 10, 9, tzinfo=UTC)
    old = (now - timedelta(hours=3)).timestamp()
    scratch = paths.root / ".scratchpad" / "wp57-demo"
    _write_file(scratch / "debug.sqlite", b"ephemeral")
    _age_tree(scratch, old)

    pending = service.automatic_plan(now=now)
    candidate = next(item for item in pending.candidates if item.category == "TASK_SCRATCHPAD")
    assert candidate.referenced and not candidate.eligible
    assert candidate.reason == "TASK_SCRATCHPAD_OWNERSHIP_UNVERIFIED"
    service.run(pending, confirm=True)
    assert (scratch / "debug.sqlite").is_file()

    _write_file(scratch / ".cleanup-ready", b"task-finished")
    _age_tree(scratch, old)
    finished = service.automatic_plan(now=now)
    candidate = next(item for item in finished.candidates if item.category == "TASK_SCRATCHPAD")
    assert candidate.eligible
    _write_file(scratch / "late-activity", b"still-running")
    changed = service.run(finished, confirm=True)
    assert any(reason.startswith("CHANGED_SINCE_PLAN") for reason in changed.skip_reasons)
    assert scratch.is_dir()

    _age_tree(scratch, old)
    final = service.automatic_plan(now=now)
    assert service.audit(final).status == "PASS"
    run = service.run(final, confirm=True)
    assert run.deleted_file_count == 3
    assert not scratch.exists()


class TestEphemeralTreeRetention:
    def _service(self, tmp_path: Path, policy: StorageLifecyclePolicy | None = None):
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        service = StorageLifecycleService(
            paths,
            state,
            ObjectStore(paths.objects),
            policy or _make_policy(),
        )
        return paths, state, service

    def test_terminal_quality_run_tmp_is_tree_candidate_and_nonterminal_is_protected(
        self, tmp_path: Path
    ) -> None:
        paths, _, service = self._service(tmp_path)
        now = datetime(2026, 9, 24, tzinfo=UTC)
        old = (now - timedelta(hours=3)).timestamp()

        terminal = paths.root / ".ai-bridge" / "quality-runs" / "terminal"
        _write_file(terminal / "tmp" / "pytest" / "payload.bin", b"x" * 64)
        _write_file(terminal / "result.json", b'{"child_exit_code":0}')
        _age_tree(terminal / "tmp", old)

        running = paths.root / ".ai-bridge" / "quality-runs" / "running"
        _write_file(running / "tmp" / "pytest" / "payload.bin", b"y" * 64)
        _age_tree(running / "tmp", old)

        plan = service.automatic_plan(now=now)
        by_path = {item.relative_path: item for item in plan.candidates}
        terminal_item = by_path[".ai-bridge/quality-runs/terminal/tmp"]
        running_item = by_path[".ai-bridge/quality-runs/running/tmp"]

        assert terminal_item.entry_type == "TREE"
        assert terminal_item.eligible is True
        assert terminal_item.file_count == 1
        assert running_item.referenced is True
        assert running_item.eligible is False
        assert running_item.reason == "QUALITY_RUN_NOT_TERMINAL_PROTECTED"


    def test_abandoned_quality_run_tmp_expires_after_orphan_grace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        paths, _, service = self._service(tmp_path)
        now = datetime(2026, 9, 24, tzinfo=UTC)
        old = (now - timedelta(hours=30)).timestamp()

        abandoned = paths.root / ".ai-bridge" / "quality-runs" / "abandoned"
        scratch = abandoned / "tmp"
        _write_file(scratch / "pytest" / "payload.bin", b"orphan")
        _write_file(abandoned / "owner.json", json.dumps({
            "schema_version": "astock-owned-run-v1",
            "run_id": "abandoned", "owner_pid": 12345, "owner_create_time": 1000.0,
            "project_root": str(paths.root), "scratch_dir": str(scratch),
            "status": "RUNNING", "started_at": "2026-09-22T00:00:00+00:00",
        }).encode())
        monkeypatch.setattr(
            "astock.operations.process_identity", lambda pid: ProcessIdentity("DEAD"),
        )
        _age_tree(scratch, old)

        plan = service.automatic_plan(now=now)
        item = next(
            candidate
            for candidate in plan.candidates
            if candidate.relative_path == ".ai-bridge/quality-runs/abandoned/tmp"
        )
        assert item.eligible is True
        assert item.referenced is False
        assert item.reason == "QUALITY_RUN_ORPHAN_EXPIRED"

        run = service.run(plan, confirm=True)
        assert run.skip_reasons == []
        assert not scratch.exists()

    @pytest.mark.parametrize("reviewed", [False, True])
    def test_longrun_database_fixture_requires_review_and_keeps_authority_receipt(
        self, tmp_path: Path, reviewed: bool,
    ) -> None:
        paths, _, service = self._service(tmp_path)
        now = datetime(2026, 9, 24, tzinfo=UTC)
        old = (now - timedelta(hours=30)).timestamp()

        run_root = paths.runtime / "longrun" / "wp-test" / "full-validation"
        scratch = run_root / "pytest-tmp-0"
        _write_file(scratch / "case" / "state.sqlite", b"scratch")
        if reviewed:
            _write_file(scratch / ".cleanup-ready", json.dumps({
                "schema_version": "astock-disposable-scratch-v1",
                "run_id": "wp-test", "project_root": str(paths.root),
                "relative_path": scratch.relative_to(paths.root).as_posix(),
                "reviewed_at": now.isoformat(),
                "reason": "Verified completed test database fixture; authority is outside.",
            }).encode())
        _age_tree(scratch, old)
        authority = run_root / "authority-repro" / "state.sqlite"
        _write_file(authority, b"receipt")

        plan = service.automatic_plan(now=now)
        target = next(
            item for item in plan.candidates if item.relative_path.endswith("pytest-tmp-0")
        )
        assert target.category == "LONGRUN_SCRATCH"
        assert target.eligible is reviewed
        if not reviewed:
            assert target.reason == "NESTED_CONTROL_STATE"

        run = service.run(plan, confirm=True)
        assert (run.deleted_file_count >= 1) is reviewed
        assert scratch.exists() is not reviewed
        assert authority.read_bytes() == b"receipt"

    def test_registered_git_worktree_is_protected_while_stale_peer_is_eligible(
        self, tmp_path: Path
    ) -> None:
        paths, _, service = self._service(tmp_path)
        now = datetime(2026, 9, 24, tzinfo=UTC)
        old = (now - timedelta(hours=72)).timestamp()

        live = paths.runtime / "worktrees" / "live"
        stale = paths.runtime / "worktrees" / "stale"
        _write_file(live / "runtime" / "payload.bin", b"live")
        _write_file(stale / "runtime" / "payload.bin", b"stale")
        _write_file(stale / ".cleanup-ready", b"owner-reviewed-disposable-copy")
        _age_tree(live, old)
        _age_tree(stale, old)

        metadata = paths.root / ".git" / "worktrees" / "live"
        metadata.mkdir(parents=True)
        (metadata / "gitdir").write_text(str(live / ".git"), encoding="utf-8")

        plan = service.automatic_plan(now=now)
        by_name = {
            Path(item.relative_path).name: item
            for item in plan.candidates
            if item.category == "STALE_WORKTREE"
        }
        assert by_name["live"].referenced is True
        assert by_name["live"].eligible is False
        assert by_name["live"].reason == "ACTIVE_GIT_WORKTREE_PROTECTED"
        assert by_name["stale"].eligible is True


    def test_longrun_allowed_root_enforces_configured_scan_depth(self, tmp_path: Path) -> None:
        paths, _, service = self._service(tmp_path)
        deep = paths.runtime / "longrun" / "a" / "b" / "c" / "d" / "e" / "tmp-deep"
        deep.mkdir(parents=True)
        assert service._allowed_candidate_path(deep.resolve(), "LONGRUN_SCRATCH") is False

    def test_tree_changed_after_plan_is_not_deleted(self, tmp_path: Path) -> None:
        paths, _, service = self._service(tmp_path)
        now = datetime(2026, 9, 24, tzinfo=UTC)
        old = (now - timedelta(hours=30)).timestamp()

        scratch = paths.runtime / "longrun" / "run" / "pytest-old"
        _write_file(scratch / "a.txt", b"a")
        _age_tree(scratch, old)
        plan = service.automatic_plan(now=now)

        _write_file(scratch / "new.txt", b"changed")
        run = service.run(plan, confirm=True)

        assert scratch.exists()
        assert any(reason.startswith("CHANGED_SINCE_PLAN:") for reason in run.skip_reasons)

    def test_automatic_plan_never_selects_canonical_object_or_report_outputs(
        self, tmp_path: Path
    ) -> None:
        paths, _, service = self._service(tmp_path)
        now = datetime(2026, 9, 24, tzinfo=UTC)
        old = (now - timedelta(days=100)).timestamp()

        digest = _dummy_sha256("canonical")
        object_path = _make_object(paths.objects, digest)
        os.utime(object_path, (old, old))
        report = paths.reports / "output" / "old-report.md"
        _write_file(report, b"report", mtime=old)

        plan = service.automatic_plan(now=now)

        assert all(item.category in {
            "QUALITY_RUN_TMP",
            "LONGRUN_SCRATCH",
            "STALE_WORKTREE",
            "RUNTIME_TEST_SCRATCH",
            "AI_BRIDGE_TMP",
        } for item in plan.candidates)
        assert object_path.exists()
        assert report.exists()


# ---------------------------------------------------------------------------
# Operational receipts
# ---------------------------------------------------------------------------


class TestOperationalReceipts:
    def test_records_audit_execution_and_slo_receipts(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        service.persist_plan(plan)
        audit = service.audit(plan)
        service.record_audit(audit)
        service.record_audit(audit)
        run = service.run(plan, confirm=True)
        service.record_run(run)
        service.record_run(run)
        slo = service.operations_slo_report()
        service.record_slo_snapshot(slo)
        with state.connect() as connection:
            receipt_counts = {
                str(row["run_kind"]): int(row["count"])
                for row in connection.execute(
                    "SELECT run_kind,COUNT(*) AS count FROM storage_lifecycle_audit_run "
                    "GROUP BY run_kind"
                ).fetchall()
            }
            slo_count = connection.execute(
                "SELECT COUNT(*) FROM operations_slo_snapshot"
            ).fetchone()[0]
        assert receipt_counts == {"AUDIT": 1, "EXECUTION": 1}
        assert slo_count == 1

    def test_duplicate_audit_receipt_fails_closed_if_existing_semantics_drift(
        self, tmp_path: Path
    ) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        service.persist_plan(plan)
        audit = service.audit(plan)
        service.record_audit(audit)
        with state.connect() as connection:
            connection.execute(
                "UPDATE storage_lifecycle_audit_run SET eligible_bytes=eligible_bytes+1 "
                "WHERE run_kind='AUDIT'"
            )

        with pytest.raises(ValueError, match="receipt identity collision"):
            service.record_audit(audit)


# ---------------------------------------------------------------------------
# Persisted plan recovery
# ---------------------------------------------------------------------------


class TestPersistedPlanRecovery:
    def test_persisted_plan_round_trip_across_service_instances(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        service.persist_plan(plan)
        recovered = StorageLifecycleService(
            paths, state, ObjectStore(paths.objects), _make_policy()
        ).load_plan(plan.plan_id)
        assert recovered is not None
        assert recovered.plan_id == plan.plan_id
        assert recovered.candidates == plan.candidates

    def test_tampered_persisted_plan_fails_closed(self, tmp_path: Path) -> None:
        paths = _make_paths(tmp_path)
        paths.ensure_directories()
        state = _make_state(tmp_path)
        service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
        plan = service.plan()
        service.persist_plan(plan)
        with state.connect() as connection:
            connection.execute(
                "UPDATE storage_lifecycle_plan SET plan_json=? WHERE plan_id=?",
                ('{"plan_id":"broken"}', plan.plan_id),
            )
        assert service.load_plan(plan.plan_id) is None

# ---------------------------------------------------------------------------
# CLI smoke (imports and command registration)
# ---------------------------------------------------------------------------


class TestOperationsCLI:
    def test_import_operations_cli(self) -> None:
        from astock.operations_cli import register_operations_commands
        assert callable(register_operations_commands)

    def test_cli_commands_registered(self) -> None:
        import typer

        from astock.operations_cli import register_operations_commands

        test_app = typer.Typer()
        def dummy_services() -> tuple[None, None, None]:
            return None, None, None

        def dummy_emit(_: object) -> None:
            return None

        register_operations_commands(test_app, dummy_services, dummy_emit)
        commands = {cmd.name for cmd in test_app.registered_commands}
        expected = {
            "storage-lifecycle-plan",
            "storage-lifecycle-audit",
            "storage-lifecycle-run",
            "storage-lifecycle-auto",
            "operations-slo-report",
        }
        assert expected.issubset(commands)


def test_report_reference_queries_preserve_exact_names_beyond_old_limits(tmp_path: Path) -> None:
    # Keep the scale regression cheap: exercise the actual SQL lookup against
    # isolated minimal tables, without creating 100,000 report files.
    paths = _make_paths(tmp_path)
    state = StateStore(paths.state_db)
    with state.transaction() as connection:
        connection.execute(
            "CREATE TABLE checkpoint (scope_type TEXT, scope_key TEXT, status TEXT)"
        )
        connection.execute(
            "CREATE TABLE report_manifest (output_file_name TEXT, publish_status TEXT)"
        )
        connection.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<10000) "
            "INSERT INTO checkpoint SELECT 'report',printf('old-%06d',i),'STAGED' FROM n"
        )
        connection.execute(
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<100000) "
            "INSERT INTO report_manifest SELECT printf('old-%06d.docx',i),'PUBLISHED' FROM n"
        )
        connection.execute(
            "INSERT INTO checkpoint VALUES ('report','retained-stage','STAGED'),"
            "('report','failed-stage','FAILED'),('other','foreign-stage','STAGED')"
        )
        connection.execute(
            "INSERT INTO report_manifest VALUES ('retained.docx','PUBLISHED'),"
            "('failed.docx','FAILED')"
        )
        old_staging = connection.execute(
            "SELECT scope_key FROM checkpoint WHERE scope_type='report' "
            "AND status IN ('PENDING','STAGED') LIMIT 10000"
        ).fetchall()
        old_reports = connection.execute(
            "SELECT output_file_name FROM report_manifest WHERE output_file_name IS NOT NULL "
            "AND publish_status IN ('STAGED','PUBLISHED','DEGRADED') LIMIT 100000"
        ).fetchall()
        assert "retained-stage" not in {row[0] for row in old_staging}
        assert "retained.docx" not in {row[0] for row in old_reports}
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    assert service._active_report_staging_keys({  # noqa: SLF001
        "retained-stage", "failed-stage", "foreign-stage", "missing-stage",
    }) == {"retained-stage"}
    assert service._referenced_report_output_names({  # noqa: SLF001
        "retained.docx", "failed.docx", "missing.docx",
    }) == {"retained.docx"}


def test_cleanup_rechecks_new_report_references_and_preserves_independent_work(
    tmp_path: Path,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    age = time.time() - 120 * 86400
    staged = paths.report_staging / "new-stage" / "report.docx"
    output = paths.reports / "output" / "new-report.docx"
    orphan = paths.runtime / "tmp" / "old.tmp"
    for path in (staged, output, orphan):
        _write_file(path, mtime=age)
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    plan = service.plan()
    assert all(item.eligible for item in plan.candidates)
    state.set_checkpoint(
        scope_type="report", scope_key="new-stage", cursor={"phase": "render"}, status="STAGED",
    )
    with state.transaction() as connection:
        connection.execute(
            "INSERT INTO report_manifest(report_key,request_hash,input_hashes_json,"
            "template_version,renderer,renderer_version,output_format,privacy_level,"
            "citation_level,citations_json,assets_json,output_file_name,publish_status,"
            "publish_attempts,destination_policy,recovered_existing,created_at,"
            "manifest_json,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "new-report", "rh", "[]", "v1", "DOCX", "1.0", "DOCX",
                "INTERNAL_PRIVATE", "SUMMARY", "{}", "{}", "new-report.docx",
                "PUBLISHED", 1, "RUNTIME", 0, "2026-01-01T00:00:00Z", "{}",
                "2026-01-01T00:00:00Z",
            ),
        )
    run = service.run(plan, confirm=True)
    assert staged.exists() and output.exists() and not orphan.exists()
    assert run.deleted_file_count == 1
    assert any(reason.startswith("BECAME_ACTIVE_STAGING:") for reason in run.skip_reasons)
    assert any(reason.startswith("BECAME_REFERENCED_REPORT:") for reason in run.skip_reasons)


def test_misplaced_hash_named_object_is_not_disposable(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    objects = ObjectStore(paths.objects)
    service = StorageLifecycleService(paths, _make_state(tmp_path), objects, _make_policy())
    good = objects.put_bytes(b"valid object").path
    misplaced = paths.objects / "unknown" / good.name
    old = time.time() - 30 * 86400
    os.utime(good, (old, old))
    _write_file(misplaced, good.read_bytes(), mtime=old)
    ObjectLifecycle(service.state, paths.objects).bind()
    plan = service.plan()
    bad = next(c for c in plan.candidates if c.relative_path.endswith("unknown/" + good.name))
    assert not bad.eligible and bad.reason == "INVALID_OBJECT_STORE_ENTRY_PROTECTED"
    assert service.audit(plan).status == "PASS"
    forged = plan.model_copy(update={
        "candidates": [
            c.model_copy(update={"eligible": True}) if c == bad else c
            for c in plan.candidates
        ],
    })
    assert service.audit(forged).status == "PASS"
    run = service.run(forged, confirm=True)
    assert run.skip_reasons == [
        f"INVALID_OBJECT_STORE_ENTRY_PROTECTED:{bad.relative_path}",
    ]
    assert run.deleted_file_count == 1
    assert not good.exists() and misplaced.exists()


@pytest.mark.parametrize("explicit_disposal", [False, True])
def test_corrupt_object_same_size_and_mtime_is_protected(
    tmp_path: Path, explicit_disposal: bool,
) -> None:
    paths = _make_paths(tmp_path)
    objects = ObjectStore(paths.objects)
    service = StorageLifecycleService(paths, _make_state(tmp_path), objects, _make_policy())
    corrupt = objects.put_bytes(b"abcd")
    good = objects.put_bytes(b"safe")
    old = time.time() - 30 * 86400
    for item in (corrupt, good):
        os.utime(item.path, (old, old))
    ObjectLifecycle(service.state, paths.objects).bind()
    if explicit_disposal:
        plan = service.plan_object_disposal({corrupt.sha256, good.sha256}, reason="fixture")
    else:
        plan = service.plan()
    original = corrupt.path.stat()
    corrupt.path.write_bytes(b"wxyz")
    os.utime(corrupt.path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert corrupt.path.stat().st_size == original.st_size
    assert corrupt.path.stat().st_mtime_ns == original.st_mtime_ns
    run = service.run(plan, confirm=True)
    relative = corrupt.path.relative_to(paths.root).as_posix()
    assert run.skip_reasons == [f"OBJECT_HASH_MISMATCH_PROTECTED:{relative}"]
    assert run.deleted_file_count == 1 and run.deleted_bytes == 4
    assert corrupt.path.read_bytes() == b"wxyz" and not good.path.exists()


def test_object_hash_read_failure_keeps_unrelated_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    objects = ObjectStore(paths.objects)
    service = StorageLifecycleService(paths, _make_state(tmp_path), objects, _make_policy())
    obj = objects.put_bytes(b"object").path
    old = time.time() - 30 * 86400
    os.utime(obj, (old, old))
    temporary = paths.runtime / "tmp" / "old.txt"
    _write_file(temporary, mtime=old)
    ObjectLifecycle(service.state, paths.objects).bind()
    plan = service.plan()

    def fail_digest(*args: Any, **kwargs: Any) -> Any:
        raise OSError("read failed")

    if os.name == "nt":
        original_digest = NativeTree._hash_handle

        def fail_object_digest(tree: NativeTree, handle: Any, expected: os.stat_result) -> str:
            if tree.path == obj.parent:
                raise OSError("read failed")
            return original_digest(tree, handle, expected)

        monkeypatch.setattr(NativeTree, "_hash_handle", fail_object_digest)
    else:
        monkeypatch.setattr("astock.operations.hashlib.file_digest", fail_digest)
    run = service.run(plan, confirm=True)
    assert run.deleted_file_count == 1
    assert obj.exists() and not temporary.exists()
    assert run.skip_reasons == [
        f"OBJECT_HASH_READ_FAILED:{obj.relative_to(paths.root).as_posix()}",
    ]


@pytest.mark.parametrize("limit_during_plan", [True, False])
def test_object_reference_limit_does_not_stop_safe_unrelated_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit_during_plan: bool,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    obj = _make_object(paths.objects, _dummy_sha256("a"))
    old_time = time.time() - 120 * 86400
    os.utime(obj, (old_time, old_time))
    temporary = paths.runtime / "tmp" / "owned-old.tmp"
    _write_file(temporary, mtime=old_time)
    with state.transaction() as connection:
        connection.execute("CREATE TABLE gc_reference_probe (object_hash TEXT)")
        connection.executemany(
            "INSERT INTO gc_reference_probe VALUES(?)",
            [(_dummy_sha256("b"),), (_dummy_sha256("c"),)],
        )
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    if limit_during_plan:
        monkeypatch.setattr("astock.operations._REFERENCE_SCAN_LIMIT", 1)
    plan = service.plan()
    candidate = next(item for item in plan.candidates if item.category == "OBJECT_STORE")
    if limit_during_plan:
        assert plan.scan_truncated and not candidate.eligible
        assert candidate.reason == "OBJECT_REFERENCE_INVENTORY_INCOMPLETE"
        assert service.audit(plan).status == "PASS"
    else:
        assert candidate.eligible
        monkeypatch.setattr("astock.operations._REFERENCE_SCAN_LIMIT", 1)
    run = service.run(plan, confirm=True)
    assert obj.exists() and not temporary.exists() and run.deleted_file_count == 1
    if not limit_during_plan:
        assert any(
            reason.startswith("OBJECT_REFERENCE_INVENTORY_INCOMPLETE:")
            for reason in run.skip_reasons
        )
    # An explicit object retirement still requires complete reference inventory.
    with pytest.raises(ValueError, match="bounded scan"):
        service.plan_object_disposal({_dummy_sha256("a")}, reason="explicit retirement")


def test_reference_inventory_error_is_not_treated_as_a_scan_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    _make_object(paths.objects, _dummy_sha256("a"))
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())

    def failed():
        raise ValueError("object reference inventory is incomplete")

    monkeypatch.setattr(service, "_referenced_hashes", failed)
    with pytest.raises(ValueError, match="inventory is incomplete"):
        service.plan()


def test_partial_tree_cleanup_keeps_authority_and_counts_observed_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    service = StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), _make_policy(),
    )
    now = datetime(2026, 12, 2, tzinfo=UTC)
    old = (now - timedelta(hours=48)).timestamp()
    scratch = paths.root / ".scratchpad" / "partial-tree"
    marker = scratch / ".cleanup-ready"
    _write_file(marker, b"task-finished")
    locked = scratch / "nested" / "locked.bin"
    free_nested = scratch / "nested" / "free.bin"
    free_root = scratch / "free.bin"
    other = scratch / "removable-dir" / "payload.bin"
    for path, data in (
        (locked, b"locked"), (free_nested, b"free"), (free_root, b"root"),
        (other, b"other"),
    ):
        _write_file(path, data)
    _age_tree(scratch, old)
    plan = service.automatic_plan(now=now)
    candidate = next(c for c in plan.candidates if c.relative_path.endswith("partial-tree"))
    assert candidate.eligible

    original_unlink = os.unlink

    class LockedFile(PermissionError):
        winerror = 32

    def unlink(path, *args, **kwargs):
        if Path(path).name == "locked.bin":
            raise LockedFile("sharing violation")
        return original_unlink(path, *args, **kwargs)

    original_remove = NativeTree.remove

    def locked_remove(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        if self.path.joinpath(*parts).name == "locked.bin":
            raise LockedFile("sharing violation")
        original_remove(self, parts, expected, **kwargs)

    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(NativeTree, "remove", locked_remove)
        else:
            patch.setattr(os, "unlink", unlink)
        run = service.run(plan, confirm=True)
    assert run.deleted_file_count == 3
    assert run.deleted_bytes == 13
    assert run.deleted_directory_count == 1
    assert run.skip_reasons == [
        "PARTIAL_TREE_REMOVAL:LOCKED_SKIPPED:.scratchpad/partial-tree",
    ]
    assert locked.read_bytes() == b"locked"
    assert marker.read_bytes() == b"task-finished"
    assert not free_nested.exists() and not free_root.exists() and not other.exists()
    # A fresh plan (after the ordinary retention interval) can finish the remainder.
    _age_tree(scratch, old)
    retried = service.run(service.automatic_plan(now=now), confirm=True)
    assert retried.deleted_file_count == 2
    assert retried.deleted_bytes == len(b"locked") + len(b"task-finished")
    assert not scratch.exists()


def test_partial_tree_cleanup_never_counts_unverified_concurrent_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    service = StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), _make_policy(),
    )
    now = datetime(2026, 12, 2, tzinfo=UTC)
    old = (now - timedelta(hours=48)).timestamp()
    scratch = paths.root / ".scratchpad" / "changed-during-remove"
    _write_file(scratch / ".cleanup-ready", b"task-finished")
    _write_file(scratch / "payload.bin", b"payload")
    _age_tree(scratch, old)
    plan = service.automatic_plan(now=now)

    original_unlink = Path.unlink

    def unlink_and_add(self, *args, **kwargs):
        result = original_unlink(self, *args, **kwargs)
        if self == scratch / "payload.bin":
            _write_file(scratch / "unexpected.bin", b"new content")
        return result

    original_remove = NativeTree.remove

    def remove_and_add(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        original_remove(self, parts, expected, **kwargs)
        if self.path.joinpath(*parts) == scratch / "payload.bin":
            _write_file(scratch / "unexpected.bin", b"new content")

    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(NativeTree, "remove", remove_and_add)
        else:
            patch.setattr(Path, "unlink", unlink_and_add)
        run = service.run(plan, confirm=True)
    assert run.deleted_file_count == run.deleted_bytes == 0
    assert any(reason.startswith("PARTIAL_TREE_REMOVAL_UNVERIFIED:") for reason in run.skip_reasons)
    assert (scratch / "unexpected.bin").read_bytes() == b"new content"
    assert (scratch / ".cleanup-ready").exists()


def test_file_scan_continues_past_protected_prefix_and_deleted_cursor(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    root = paths.runtime / "tmp"
    # The first two entries are too new to delete. The old implementation
    # repeatedly inspected them and never reached later expired files.
    for name in ("a.new", "b.new"):
        _write_file(root / name)
    for name in ("c.old", "d.old", "e.old"):
        _write_file(root / name, mtime=time.time() - 48 * 3600)
    _write_file(paths.logs / "single.log")
    service = StorageLifecycleService(
        paths, state, ObjectStore(paths.objects), _make_policy(scan_limit=2),
    )
    first = service.plan()
    assert first.file_scan_progress is not None
    assert first.file_scan_progress.next_after == {"RUNTIME_TMP": "b.new"}
    assert not any(c.eligible for c in first.candidates)
    service.persist_plan(first)
    saved = service.load_plan(first.plan_id)
    assert saved == first

    second = service.plan(continue_from=saved)
    assert second.file_scan_progress is not None
    assert second.file_scan_progress.after == {"RUNTIME_TMP": "b.new"}
    assert second.file_scan_progress.next_after == {"RUNTIME_TMP": "d.old"}
    assert {Path(c.relative_path).name for c in second.candidates} == {"c.old", "d.old"}
    assert service.run(second, confirm=True).deleted_file_count == 2
    # The cursor file itself has now disappeared. No dependence on an inode,
    # enumeration offset or retained parent directory.
    third = service.plan(continue_from=second)
    assert third.file_scan_progress is not None
    assert not third.file_scan_progress.next_after
    assert {Path(c.relative_path).name for c in third.candidates} == {"e.old"}
    assert third.scan_truncated
    assert service.run(third, confirm=True).deleted_file_count == 1
    assert sorted(p.name for p in root.iterdir()) == ["a.new", "b.new"]
    with pytest.raises(ValueError, match="no pending file scan"):
        service.plan(continue_from=third)


def test_nested_file_scan_is_bounded_and_does_not_revisit_earlier_subtrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "scan"
    for name in ("a/aa", "a/ab", "a0", "b/ba", "b/bb", "z"):
        _write_file(root / name)
    original_scandir = os.scandir
    visited_dirs: list[Path] = []

    def tracked(directory: Any):
        visited_dirs.append(Path(directory))
        return original_scandir(directory)

    monkeypatch.setattr(os, "scandir", tracked)
    after = None
    files: list[str] = []
    cursors: list[str] = []
    for _ in range(12):
        batch = scan_file_batch(root, 1, after=after)
        assert not batch.incomplete
        assert len(batch.rows) <= 1
        files.extend(path.relative_to(root).as_posix() for path, _ in batch.rows)
        if batch.next_after is None:
            break
        assert batch.next_after not in cursors
        cursors.append(batch.next_after)
        after = batch.next_after
        if after == "b":
            visited_dirs.clear()
    else:
        pytest.fail("file scan did not terminate")
    assert files == ["a/aa", "a/ab", "a0", "b/ba", "b/bb", "z"]
    assert root / "a" not in visited_dirs
    assert "a" in cursors and "b" in cursors


def test_file_scan_errors_remain_visible_while_other_categories_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    denied = paths.runtime / "tmp" / "a-denied"
    _write_file(denied / "hidden")
    for name in ("b.old", "c.old", "d.old"):
        _write_file(paths.runtime / "tmp" / name, mtime=time.time() - 48 * 3600)
    original_scandir = os.scandir

    def controlled(directory: Any):
        if Path(directory) == denied:
            raise PermissionError("controlled inaccessible directory")
        return original_scandir(directory)

    monkeypatch.setattr(os, "scandir", controlled)
    service = StorageLifecycleService(
        paths, state, ObjectStore(paths.objects), _make_policy(scan_limit=2),
    )
    first = service.plan()
    assert first.file_scan_progress is not None
    assert first.file_scan_progress.incomplete_categories == ["RUNTIME_TMP"]
    assert first.file_scan_progress.next_after == {"RUNTIME_TMP": "b.old"}
    assert service.audit(first).status == "PASS"
    last = service.plan(continue_from=first)
    assert last.file_scan_progress is not None
    assert last.file_scan_progress.incomplete_categories == ["RUNTIME_TMP"]
    assert not last.file_scan_progress.next_after
    assert last.scan_truncated
    assert service.run(last, confirm=True).deleted_file_count == 2
    assert (denied / "hidden").exists()


@pytest.mark.parametrize("cursor", ["", "../x", "/abs", "a/../b", "a//b", "C:/x", "a\\b"])
def test_scan_cursor_cannot_escape_or_be_ambiguous(tmp_path: Path, cursor: str) -> None:
    with pytest.raises(ValueError, match="canonical relative"):
        scan_file_batch(tmp_path, 1, after=cursor)


def test_file_scan_progress_is_bound_to_persisted_plan_identity(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    for name in ("a.txt", "b.txt"):
        _write_file(paths.runtime / "tmp" / name)
    service = StorageLifecycleService(
        paths, state, ObjectStore(paths.objects), _make_policy(scan_limit=1),
    )
    plan = service.plan()
    assert plan.file_scan_progress is not None
    service.persist_plan(plan)
    progress = plan.file_scan_progress.model_copy(update={"next_after": {"RUNTIME_TMP": "z.txt"}})
    tampered = plan.model_copy(update={"file_scan_progress": progress})
    with pytest.raises(ValueError, match="identity mismatch"):
        service.persist_plan(tampered)
    with state.transaction() as connection:
        connection.execute(
            "UPDATE storage_lifecycle_plan SET plan_json=? WHERE plan_id=?",
            (tampered.model_dump_json(), plan.plan_id),
        )
    assert service.load_plan(plan.plan_id) is None


def test_cli_resumes_saved_plan_without_deleting_or_revisiting_files(tmp_path: Path) -> None:
    import typer
    from typer.testing import CliRunner

    from astock.operations_cli import register_operations_commands

    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    policy = _make_policy(scan_limit=1)
    _write_file(
        tmp_path / "configs" / "storage_lifecycle.yaml",
        policy.model_dump_json().encode("utf-8"),
    )
    for name in ("a.txt", "b.txt"):
        _write_file(paths.runtime / "tmp" / name)
    views: list[dict[str, Any]] = []
    app = typer.Typer()
    register_operations_commands(
        app, lambda: (paths, state, ObjectStore(paths.objects)), views.append,
    )
    runner = CliRunner()
    first = runner.invoke(app, ["storage-lifecycle-plan"])
    assert first.exit_code == 0, first.output
    initial_id = views[-1]["plan_id"]
    assert views[-1]["file_scan_progress"]["next_after"] == {"RUNTIME_TMP": "a.txt"}
    second = runner.invoke(app, ["storage-lifecycle-plan", "--continue-from", initial_id])
    assert second.exit_code == 0, second.output
    assert views[-1]["file_scan_progress"]["after"] == {"RUNTIME_TMP": "a.txt"}
    assert not views[-1]["file_scan_progress"]["next_after"]
    assert [Path(row["relative_path"]).name for row in views[-1]["candidates"]] == ["b.txt"]
    final_id = views[-1]["plan_id"]
    terminal = runner.invoke(app, ["storage-lifecycle-plan", "--continue-from", final_id])
    assert terminal.exit_code == 3
    assert views[-1]["status"] == "REJECTED"
    assert sorted(p.name for p in (paths.runtime / "tmp").iterdir()) == ["a.txt", "b.txt"]


def test_legacy_plan_without_file_progress_keeps_content_identity(tmp_path: Path) -> None:
    from astock.core.hashing import content_hash

    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    plan = service.plan()
    assert plan.file_scan_progress is None
    assert "file_scan_progress" not in plan.model_dump(mode="json")
    previous_identity = content_hash({
        "schema_version": "storage-lifecycle-plan-v1",
        "policy": service.policy.model_dump(mode="json"),
        "candidates": [candidate.model_dump(mode="json") for candidate in plan.candidates],
        "scan_truncated": plan.scan_truncated,
    })
    assert previous_identity == plan.plan_id
    service.persist_plan(plan)
    assert service.load_plan(previous_identity) == plan


@pytest.mark.parametrize("change_kind", ["new_nested_entry", "replace_known_entry"])
def test_verified_tree_cleanup_never_absorbs_changed_descendants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_kind: str,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    service = StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), _make_policy(),
    )
    now = datetime(2026, 12, 2, tzinfo=UTC)
    root = paths.root / ".scratchpad" / "nested-race"
    branch = root / "branch"
    marker = root / ".cleanup-ready"
    nested_receipt = branch / "result.json"
    trigger = branch / "a-first.bin"
    known = branch / "z-second.bin"
    sibling = root / "other" / "unrelated.bin"
    for path, payload in (
        (marker, b"task-finished"), (nested_receipt, b"prior receipt"),
        (trigger, b"first"), (known, b"second"), (sibling, b"other"),
    ):
        _write_file(path, payload)
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    candidate = next(c for c in plan.candidates if c.relative_path.endswith("nested-race"))
    assert candidate.eligible

    created = branch / "new.bin" if change_kind == "new_nested_entry" else known
    original_unlink = Path.unlink

    def unlink_and_change(self, *args, **kwargs):
        result = original_unlink(self, *args, **kwargs)
        if self == trigger:
            _write_file(created, b"arrived after inventory")
        return result

    original_remove = NativeTree.remove

    def remove_and_change(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        original_remove(self, parts, expected, **kwargs)
        if self.path.joinpath(*parts) == trigger:
            _write_file(created, b"arrived after inventory")

    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(NativeTree, "remove", remove_and_change)
        else:
            patch.setattr(Path, "unlink", unlink_and_change)
        run = service.run(plan, confirm=True)

    assert created.read_bytes() == b"arrived after inventory"
    assert marker.read_bytes() == b"task-finished"
    assert nested_receipt.read_bytes() == b"prior receipt"
    assert not trigger.exists() and not sibling.exists()
    if change_kind == "new_nested_entry":
        assert not known.exists()
    # Concurrent additions or replacements invalidate the whole observed-size
    # difference. Do not claim it as bytes freed even if some deletes succeeded.
    assert run.deleted_file_count == run.deleted_bytes == 0
    assert any(reason.startswith("PARTIAL_TREE_REMOVAL_UNVERIFIED:") for reason in run.skip_reasons)


def test_changed_nested_directory_preserves_its_own_payload_and_allows_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    service = StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), _make_policy(),
    )
    now = datetime(2026, 12, 2, tzinfo=UTC)
    root = paths.root / ".scratchpad" / "changed-branch-before-entry"
    trigger = root / "a-trigger.bin"
    changed = root / "b-branch" / "old.bin"
    added = changed.parent / "new.bin"
    sibling = root / "z-sibling" / "old.bin"
    marker = root / ".cleanup-ready"
    for path in (trigger, changed, sibling, marker):
        _write_file(path, b"original")
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    original_unlink = Path.unlink

    def unlink_and_add(self, *args, **kwargs):
        result = original_unlink(self, *args, **kwargs)
        if self == trigger:
            _write_file(added, b"new")
        return result

    original_remove = NativeTree.remove

    def remove_and_add(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        original_remove(self, parts, expected, **kwargs)
        if self.path.joinpath(*parts) == trigger:
            _write_file(added, b"new")

    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(NativeTree, "remove", remove_and_add)
        else:
            patch.setattr(Path, "unlink", unlink_and_add)
        run = service.run(plan, confirm=True)
    assert changed.read_bytes() == b"original" and added.read_bytes() == b"new"
    assert not sibling.exists() and marker.exists()
    assert run.deleted_file_count == run.deleted_bytes == 0
    assert any(reason.startswith("PARTIAL_TREE_REMOVAL_UNVERIFIED:") for reason in run.skip_reasons)


def test_object_reference_inventory_remains_consistent_across_committed_reference_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    state = StateStore(paths.state_db)
    moving = _dummy_sha256("moving-reference")
    anchor = _dummy_sha256("scan-anchor")
    with state.transaction() as connection:
        connection.execute("CREATE TABLE first_reference (object_hash TEXT)")
        connection.execute("CREATE TABLE later_reference (object_hash TEXT)")
        connection.execute("INSERT INTO first_reference VALUES (?)", (anchor,))
        connection.execute("INSERT INTO later_reference VALUES (?)", (moving,))
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    original_collect = service._collect_hashes
    committed = False

    def collect_and_move(value: object, target: set[str]) -> None:
        nonlocal committed
        if value == anchor and not committed:
            # Commit the move after the first table has been read but before the
            # later table is scanned. Autocommit reads lose the moving reference.
            with state.transaction() as writer:
                writer.execute("INSERT INTO first_reference VALUES (?)", (moving,))
                writer.execute("DELETE FROM later_reference WHERE object_hash=?", (moving,))
            committed = True
        original_collect(value, target)

    with monkeypatch.context() as patch:
        patch.setattr(service, "_collect_hashes", collect_and_move)
        references = service._referenced_hashes()
    assert committed and references == {anchor, moving}
    # The read transaction has ended: a subsequent scan sees the committed move.
    with state.transaction() as writer:
        writer.execute("DELETE FROM first_reference WHERE object_hash=?", (moving,))
    assert service._referenced_hashes() == {anchor}


def _small_budget_service(
    tmp_path: Path, budget: int,
) -> tuple[ProjectPaths, StorageLifecycleService]:
    paths = _make_paths(tmp_path)
    paths.ensure_directories()
    state = _make_state(tmp_path)
    policy = _make_policy()
    policy.automation.max_delete_bytes_per_run = budget
    return paths, StorageLifecycleService(paths, state, ObjectStore(paths.objects), policy)


def test_oversize_terminal_scratch_makes_bounded_progress_and_finishes(
    tmp_path: Path,
) -> None:
    paths, service = _small_budget_service(tmp_path, 12)
    root = paths.root / ".scratchpad" / "bounded"
    marker = root / ".cleanup-ready"
    for path, payload in (
        (marker, b"done"), (root / "a.bin", b"a" * 8),
        (root / "nested" / "b.bin", b"b" * 8),
        (root / "z.bin", b"z" * 4),
    ):
        _write_file(path, payload)
    now = datetime.now(UTC)
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    candidate = next(item for item in plan.candidates if item.relative_path.endswith("bounded"))
    assert candidate.eligible and candidate.reason == "AUTO_DELETE_BOUNDED_PAYLOAD"
    assert candidate.byte_size == 24 and candidate.file_count == 4
    assert candidate.tree_file_batch is not None
    assert plan.eligible_file_count == 2 and plan.eligible_bytes == 12
    assert service.audit(plan).status == "PASS"
    service.persist_plan(plan)
    recovered = service.load_plan(plan.plan_id)
    assert recovered == plan
    assert recovered is not None
    first = service.run(recovered, confirm=True)
    assert first.deleted_file_count == 2 and first.deleted_bytes == 12
    assert first.deleted_directory_count == 0 and first.skip_reasons == []
    assert marker.read_bytes() == b"done"
    assert (root / "nested" / "b.bin").read_bytes() == b"b" * 8
    assert not (root / "a.bin").exists() and not (root / "z.bin").exists()
    replay = service.run(recovered, confirm=True)
    assert replay.deleted_bytes == 0
    assert any(reason.startswith("CHANGED_SINCE_PLAN:") for reason in replay.skip_reasons)
    later = datetime.now(UTC) + timedelta(hours=48)
    final_plan = service.automatic_plan(now=later)
    assert final_plan.eligible_bytes == 12
    assert all(item.tree_file_batch is None for item in final_plan.candidates)
    final = service.run(final_plan, confirm=True)
    assert final.deleted_bytes == 12 and final.deleted_file_count == 2
    assert not root.exists()


def test_large_single_file_does_not_block_independent_smaller_payload(
    tmp_path: Path,
) -> None:
    paths, service = _small_budget_service(tmp_path, 10)
    root = paths.root / ".scratchpad" / "large-single-file"
    _write_file(root / ".cleanup-ready", b"done")
    _write_file(root / "a-large.bin", b"x" * 25)
    _write_file(root / "b-small.bin", b"small")
    now = datetime.now(UTC)
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    assert plan.eligible_bytes == 5
    run = service.run(plan, confirm=True)
    assert run.deleted_bytes == 5
    assert not (root / "b-small.bin").exists()
    assert (root / "a-large.bin").stat().st_size == 25
    later = datetime.now(UTC) + timedelta(hours=48)
    deferred = service.automatic_plan(now=later)
    assert deferred.eligible_bytes == 0
    assert deferred.candidates[0].reason == "AUTO_DELETE_BUDGET_DEFERRED"
    assert (root / ".cleanup-ready").exists()


def test_oversize_database_family_is_not_split_and_unrelated_cleanup_continues(
    tmp_path: Path,
) -> None:
    paths, service = _small_budget_service(tmp_path, 10)
    root = paths.root / ".scratchpad" / "database-fixture"
    _write_file(root / ".cleanup-ready", b"done")
    _write_file(root / "example.db", b"x" * 12)
    _write_file(root / "example.db-wal", b"wal")
    _write_file(root / "ordinary.bin", b"free")
    other = paths.root / ".scratchpad" / "small-safe"
    _write_file(other / ".cleanup-ready", b"done")
    _write_file(other / "payload.bin", b"ok")
    now = datetime.now(UTC)
    for directory in (root, other):
        _age_tree(directory, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    candidate = next(item for item in plan.candidates if item.relative_path.endswith(root.name))
    assert not candidate.eligible and candidate.tree_file_batch is None
    assert plan.eligible_bytes == 6
    run = service.run(plan, confirm=True)
    assert run.deleted_bytes == 6 and not other.exists()
    assert (root / "example.db").exists() and (root / "example.db-wal").exists()
    assert (root / "ordinary.bin").exists()


def test_bounded_batch_identity_is_persisted_and_revalidated(tmp_path: Path) -> None:
    paths, service = _small_budget_service(tmp_path, 8)
    root = paths.root / ".scratchpad" / "batch-identity"
    _write_file(root / ".cleanup-ready", b"done")
    _write_file(root / "a.bin", b"a" * 8)
    _write_file(root / "b.bin", b"b" * 8)
    now = datetime.now(UTC)
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    candidate = plan.candidates[0]
    assert candidate.tree_file_batch is not None
    changed = candidate.model_copy(update={
        "tree_file_batch": candidate.tree_file_batch.model_copy(update={"fingerprint": "0" * 64})
    })
    tampered = plan.model_copy(update={"candidates": [changed]})
    with pytest.raises(ValueError, match="plan identity mismatch"):
        service.persist_plan(tampered)
    run = service.run(tampered, confirm=True)
    assert run.deleted_bytes == 0
    assert any(reason.startswith("CHANGED_SINCE_PLAN:") for reason in run.skip_reasons)
    # A new active owner or newly created file invalidates the old root snapshot.
    _write_file(root / "new.bin", b"arrived later")
    run = service.run(plan, confirm=True)
    assert run.deleted_bytes == 0
    assert (root / "a.bin").exists() and (root / "new.bin").exists()


def test_bounded_batch_preserves_authority_and_progress_when_selected_file_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, service = _small_budget_service(tmp_path, 10)
    root = paths.root / ".scratchpad" / "batch-locked"
    marker = root / ".cleanup-ready"
    locked = root / "a.bin"
    free = root / "b.bin"
    deferred = root / "c.bin"
    for path, payload in (
        (marker, b"done"), (locked, b"a" * 5), (free, b"b" * 5), (deferred, b"c" * 6),
    ):
        _write_file(path, payload)
    now = datetime.now(UTC)
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    assert plan.eligible_bytes == 10
    original_unlink = Path.unlink

    class LockedFile(PermissionError):
        winerror = 32

    def unlink(self, *args, **kwargs):
        if self == locked:
            raise LockedFile("sharing violation")
        return original_unlink(self, *args, **kwargs)

    original_remove = NativeTree.remove

    def locked_remove(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        if self.path.joinpath(*parts) == locked:
            raise LockedFile("sharing violation")
        original_remove(self, parts, expected, **kwargs)

    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(NativeTree, "remove", locked_remove)
        else:
            patch.setattr(Path, "unlink", unlink)
        run = service.run(plan, confirm=True)
    assert run.deleted_file_count == 1 and run.deleted_bytes == 5
    assert run.deleted_directory_count == 0
    assert run.skip_reasons == ["PARTIAL_TREE_REMOVAL:LOCKED_SKIPPED:.scratchpad/batch-locked"]
    assert not free.exists() and deferred.exists() and locked.exists() and marker.exists()


def test_bounded_batch_does_not_absorb_new_entries_or_count_unselected_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, service = _small_budget_service(tmp_path, 8)
    root = paths.root / ".scratchpad" / "batch-race"
    marker = root / ".cleanup-ready"
    selected = root / "a.bin"
    unselected = root / "b.bin"
    for path, payload in ((marker, b"done"), (selected, b"a" * 8), (unselected, b"b" * 8)):
        _write_file(path, payload)
    now = datetime.now(UTC)
    _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    assert plan.eligible_bytes == 8
    original_unlink = Path.unlink

    def unlink(self, *args, **kwargs):
        result = original_unlink(self, *args, **kwargs)
        if self == selected:
            original_unlink(unselected)
            _write_file(root / "new.bin", b"not part of plan")
        return result

    original_remove = NativeTree.remove

    def remove_and_add(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        original_remove(self, parts, expected, **kwargs)
        if self.path.joinpath(*parts) == selected:
            original_unlink(unselected)
            _write_file(root / "new.bin", b"not part of plan")

    with monkeypatch.context() as patch:
        if os.name == "nt":
            patch.setattr(NativeTree, "remove", remove_and_add)
        else:
            patch.setattr(Path, "unlink", unlink)
        run = service.run(plan, confirm=True)
    assert run.deleted_file_count == run.deleted_bytes == 0
    assert any(reason.startswith("PARTIAL_TREE_REMOVAL_UNVERIFIED:") for reason in run.skip_reasons)
    assert (root / "new.bin").read_bytes() == b"not part of plan" and marker.exists()


def test_multiple_bounded_scratch_roots_share_the_original_cycle_budget(tmp_path: Path) -> None:
    paths, service = _small_budget_service(tmp_path, 10)
    first = paths.root / ".scratchpad" / "a-old"
    second = paths.root / ".scratchpad" / "b-old"
    for root, small in ((first, 6), (second, 4)):
        _write_file(root / ".cleanup-ready", b"done")
        _write_file(root / "a-small.bin", b"a" * small)
        _write_file(root / "z-too-big.bin", b"z" * 12)
    now = datetime.now(UTC)
    for root in (first, second):
        _age_tree(root, (now - timedelta(hours=48)).timestamp())
    plan = service.automatic_plan(now=now)
    assert plan.eligible_file_count == 2 and plan.eligible_bytes == 10
    assert all(item.tree_file_batch is not None for item in plan.candidates)
    run = service.run(plan, confirm=True)
    assert run.deleted_bytes == 10 and run.deleted_file_count == 2
    assert all(
        (root / ".cleanup-ready").exists() and (root / "z-too-big.bin").exists()
        for root in (first, second)
    )


def test_incomplete_or_unowned_scratch_cannot_receive_a_bounded_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astock.storage_retention import snapshot_tree

    paths, service = _small_budget_service(tmp_path, 8)
    incomplete = paths.root / ".scratchpad" / "incomplete"
    unknown = paths.root / ".scratchpad" / "unknown"
    _write_file(incomplete / ".cleanup-ready", b"done")
    for root in (incomplete, unknown):
        for index in range(4):
            _write_file(root / f"{index}.bin", b"x" * 8)
    now = datetime.now(UTC)
    for root in (incomplete, unknown):
        _age_tree(root, (now - timedelta(hours=48)).timestamp())

    def limited(path, **kwargs):
        if path == incomplete:
            return snapshot_tree(path, max_entries=2, **kwargs)
        return snapshot_tree(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr("astock.operations.snapshot_tree", limited)
        plan = service.automatic_plan(now=now)
    assert all(not item.eligible and item.tree_file_batch is None for item in plan.candidates)
    assert plan.scan_truncated and plan.eligible_bytes == 0
    assert service.audit(plan).status == "PASS"
    assert (incomplete / "3.bin").exists() and (unknown / "3.bin").exists()
