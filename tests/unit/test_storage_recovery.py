"""Recovery regressions for the existing lifecycle's durable deletion intent."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from astock.core.hashing import canonical_json_bytes, content_hash
from astock.core.native_files import NativeTree
from astock.core.object_lifecycle import CLAIM_SCOPE, ObjectLifecycle
from astock.core.object_store import ObjectStore
from astock.operations import StorageLifecycleService
from astock.storage_recovery import (
    PreparedTreeRemoval,
    TreeRecoveryError,
    TreeRemovalJournal,
)
from astock.storage_retention import ProcessIdentity, TreeSnapshot, process_identity, snapshot_tree
from tests.unit.test_storage_lifecycle import _make_paths, _make_policy, _make_state

PROOFS = {".cleanup-ready", "owner.json", "result.json"}


@pytest.fixture
def journal(tmp_path: Path) -> TreeRemovalJournal:
    return TreeRemovalJournal(
        _make_state(tmp_path), tmp_path, max_bytes=32 * 1024**2,
    )


def _tree(root: Path, name: str = "owned") -> Path:
    target = root / ".scratchpad" / name
    target.mkdir(parents=True)
    (target / ".cleanup-ready").write_bytes(b"owned task finished")
    (target / "payload.bin").write_bytes(b"payload")
    return target


def _ancestors(path: Path) -> tuple[tuple[str, int, int, int, int], ...]:
    result = []
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        result.append((
            str(item), info.st_dev, info.st_ino, info.st_mode,
            getattr(info, "st_file_attributes", 0),
        ))
    return tuple(result)


def _prepare(
    journal: TreeRemovalJournal, path: Path, snapshot: TreeSnapshot | None = None,
) -> PreparedTreeRemoval:
    current = snapshot or snapshot_tree(path, capture_entries=True)
    candidate: dict[str, Any] = {
        "relative_path": path.relative_to(journal.root).as_posix(),
        "entry_type": "TREE", "eligible": True,
        "file_count": current.file_count, "byte_size": current.byte_size,
        "tree_fingerprint": current.fingerprint,
    }
    return journal.prepare(
        path, plan_id=content_hash(candidate), candidate=candidate,
        snapshot=current, ancestors=_ancestors(path),
        proofs={
            name: (path / name).read_bytes() for name, _ in current.entries
            if Path(name).name.casefold() in PROOFS
        },
    )


def test_missing_proof_is_retained_in_authorization_without_recreating_file(
    journal: TreeRemovalJournal,
) -> None:
    path = _tree(journal.root)
    prepared = _prepare(journal, path)
    original = (path / ".cleanup-ready").read_bytes()
    prepared.mutate((path / ".cleanup-ready").unlink)
    prepared.finish(removed=False)
    current = snapshot_tree(path, capture_entries=True)
    record = journal.recoverable(path, current)
    assert record is not None
    assert journal.proof_bytes(record, ".cleanup-ready") == original
    resumed = _prepare(journal, path, current)
    assert resumed.generation == prepared.generation + 1
    assert not (path / ".cleanup-ready").exists()
    assert (path / "payload.bin").read_bytes() == b"payload"
    resumed.finish(removed=False)


def test_pause_metadata_does_not_consume_authorization_byte_budget(
    journal: TreeRemovalJournal,
) -> None:
    path = _tree(journal.root)
    prepared = _prepare(journal, path)
    record = journal.record(path)
    assert record is not None
    budget = len(canonical_json_bytes(record["authorization"]))
    prepared.finish(removed=False)
    exact = TreeRemovalJournal(journal.state, journal.root, max_bytes=budget)
    assert exact.recoverable(path, snapshot_tree(path, capture_entries=True)) is not None
    resumed = _prepare(exact, path)
    resumed.finish(removed=False)
    assert exact.record(path)["status"] == "PAUSED"  # type: ignore[index]
    too_small = TreeRemovalJournal(journal.state, journal.root, max_bytes=budget - 1)
    with pytest.raises(TreeRecoveryError, match="TOO_LARGE"):
        too_small.record(path)


@pytest.mark.parametrize("change", ["new", "replaced", "changed"])
def test_recovery_does_not_absorb_new_or_changed_entries(
    journal: TreeRemovalJournal, change: str,
) -> None:
    path = _tree(journal.root)
    prepared = _prepare(journal, path)
    prepared.finish(removed=False)
    payload = path / "payload.bin"
    if change == "new":
        (path / "new-owner-data.bin").write_bytes(b"must survive")
    elif change == "replaced":
        replacement = path / "replacement.tmp"
        replacement.write_bytes(b"payload")
        replacement.replace(payload)
    else:
        payload.write_bytes(b"changed payload")
    with pytest.raises(TreeRecoveryError, match="NEW_OR_CHANGED"):
        journal.recoverable(path, snapshot_tree(path, capture_entries=True))
    assert payload.exists()


def test_changed_proof_bytes_cannot_hide_behind_restored_mtime(
    journal: TreeRemovalJournal,
) -> None:
    path = _tree(journal.root)
    prepared = _prepare(journal, path)
    prepared.finish(removed=False)
    marker = path / ".cleanup-ready"
    previous = marker.stat()
    marker.write_bytes(b"X" * previous.st_size)
    os.utime(marker, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    with pytest.raises(TreeRecoveryError, match="PROOF_CHANGED"):
        _prepare(journal, path)


def test_stale_mutation_and_finalizer_cannot_modify_new_generation(
    journal: TreeRemovalJournal,
) -> None:
    path = _tree(journal.root)
    stale = _prepare(journal, path)
    stale.finish(removed=False)
    current = _prepare(journal, path)
    with pytest.raises(TreeRecoveryError, match="FENCE_LOST"):
        stale.mutate((path / "payload.bin").unlink)
    with pytest.raises(TreeRecoveryError, match="FENCE_LOST"):
        stale.finish(removed=True)
    assert (path / "payload.bin").is_file()
    assert journal.record(path)["token"] == current.token  # type: ignore[index]
    current.finish(removed=False)


def test_parent_child_claims_exclude_each_other_but_siblings_can_progress(
    journal: TreeRemovalJournal,
) -> None:
    parent = _tree(journal.root)
    child = parent / "child"
    child.mkdir()
    (child / "child.bin").write_bytes(b"child")
    first = _prepare(journal, parent)
    with pytest.raises(TreeRecoveryError, match="OVERLAPPING"):
        _prepare(journal, child)
    sibling = _tree(journal.root, "sibling")
    second = _prepare(journal, sibling)
    second.finish(removed=False)
    first.finish(removed=False)


def test_alias_identity_cannot_claim_the_same_tree_under_a_second_name(
    journal: TreeRemovalJournal,
) -> None:
    first_path = _tree(journal.root)
    first_snapshot = snapshot_tree(first_path, capture_entries=True)
    first = _prepare(journal, first_path, first_snapshot)
    second_path = _tree(journal.root, "alias")
    second_snapshot = snapshot_tree(second_path, capture_entries=True)
    aliased = replace(second_snapshot, root_identity=first_snapshot.root_identity)
    with pytest.raises(TreeRecoveryError, match="OVERLAPPING"):
        _prepare(journal, second_path, aliased)
    first.finish(removed=False)


_CHILD = r"""
import os, sys
from pathlib import Path
from astock.core.hashing import content_hash
from astock.core.state import StateStore
from astock.storage_recovery import TreeRemovalJournal
from astock.storage_retention import snapshot_tree
root, target, ready = (Path(value) for value in sys.argv[2:5])
journal = TreeRemovalJournal(StateStore(Path(sys.argv[1])), root, max_bytes=33554432)
snapshot = snapshot_tree(target, capture_entries=True)
ancestors = []
for path in (*reversed(target.parents), target):
    info = path.lstat()
    ancestors.append((str(path), info.st_dev, info.st_ino, info.st_mode,
                      getattr(info, "st_file_attributes", 0)))
candidate = {"relative_path": target.relative_to(root).as_posix(),
             "entry_type": "TREE", "eligible": True}
if sys.argv[5] == "root-crash":
    import json
    from astock.core.native_files import NativeTree
    from astock.storage_retention import remove_tree
    from pathlib import PurePosixPath
    with NativeTree(
        root, target, expected_root=snapshot.root_identity,
        expected_entries={PurePosixPath(name).parts: info for name, info in snapshot.entries},
    ) as native:
        proof_info = dict(snapshot.entries)[".cleanup-ready"]
        proof = native.read_bytes((".cleanup-ready",), expected=proof_info, max_bytes=65536)
        prepared = journal.prepare(
            target, plan_id=sys.argv[6], candidate=json.loads(sys.argv[7]),
            snapshot=snapshot, ancestors=native.ancestor_identities,
            proofs={".cleanup-ready": proof})
        remove_tree(target, snapshot, native_tree=native, mutation_guard=prepared.mutate)
    os._exit(24)
prepared = journal.prepare(
    target, plan_id=content_hash(candidate), candidate=candidate, snapshot=snapshot,
    ancestors=tuple(ancestors),
    proofs={".cleanup-ready": (target / ".cleanup-ready").read_bytes()})
ready.write_text("ready", encoding="ascii")
if sys.argv[5] == "crash":
    prepared.mutate((target / ".cleanup-ready").unlink)
    os._exit(23)
sys.stdin.readline()
prepared.finish(removed=False)
"""


def test_real_dead_process_can_resume_after_proof_was_removed(
    journal: TreeRemovalJournal,
) -> None:
    path = _tree(journal.root)
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _CHILD, str(journal.state.path),
         str(journal.root), str(path), str(journal.root / "ready"), "crash"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 23, completed.stderr
    record = journal.recoverable(path, snapshot_tree(path, capture_entries=True))
    assert record is not None and record["status"] == "PREPARED"
    assert not (path / ".cleanup-ready").exists()
    resumed = _prepare(journal, path)
    assert resumed.generation == record["generation"] + 1
    resumed.finish(removed=False)


def test_live_and_unknown_cross_process_owners_are_not_stolen(
    journal: TreeRemovalJournal, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import astock.storage_recovery as recovery

    path = _tree(journal.root)
    ready = journal.root / "ready"
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", _CHILD, str(journal.state.path),
         str(journal.root), str(path), str(ready), "wait"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists() and child.poll() is None
        with pytest.raises(TreeRecoveryError, match="OWNER_ACTIVE_OR_UNKNOWN"):
            _prepare(journal, path)
        actual = recovery.process_identity
        monkeypatch.setattr(
            recovery, "process_identity",
            lambda pid: ProcessIdentity("UNKNOWN") if pid == child.pid else actual(pid),
        )
        with pytest.raises(TreeRecoveryError, match="OWNER_ACTIVE_OR_UNKNOWN"):
            journal.recoverable(path, snapshot_tree(path, capture_entries=True))
        stdout, stderr = child.communicate("release\n", timeout=30)
        assert child.returncode == 0, stdout + stderr
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=30)
    resumed = _prepare(journal, path)
    resumed.finish(removed=False)


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
def test_native_final_directory_failure_recovers_without_double_counting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from astock.core.object_store import ObjectStore

    state = _make_state(tmp_path)
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    path = _tree(tmp_path)
    future = datetime.now(UTC) + timedelta(days=3)
    first_plan = service.automatic_plan(now=future)
    original = NativeTree.remove

    def fail_root(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        if not parts:
            raise OSError("injected final directory failure")
        original(self, parts, expected, **kwargs)

    monkeypatch.setattr(NativeTree, "remove", fail_root)
    first = service.run(first_plan, confirm=True)
    assert first.deleted_file_count == 2
    assert first.deleted_directory_count == 0
    assert path.is_dir() and not list(path.iterdir())
    assert service.tree_recovery.record(path)["status"] == "PAUSED"  # type: ignore[index]
    monkeypatch.setattr(NativeTree, "remove", original)
    second_plan = service.automatic_plan(now=future)
    assert any(
        item.eligible and item.relative_path.endswith("/owned") for item in second_plan.candidates
    )
    second = service.run(second_plan, confirm=True)
    assert second.deleted_file_count == 0
    assert second.deleted_bytes == 0
    assert second.deleted_directory_count == 1
    assert not path.exists()
    assert service.tree_recovery.record(path) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
def test_sql_failure_after_native_delete_keeps_prepared_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from astock.core.object_store import ObjectStore

    state = _make_state(tmp_path)
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    path = _tree(tmp_path)
    plan = service.automatic_plan(now=datetime.now(UTC) + timedelta(days=3))
    transaction = state.transaction
    native_remove = NativeTree.remove
    armed = False

    @contextmanager
    def fail_commit() -> Iterator[sqlite3.Connection]:
        nonlocal armed
        with transaction() as connection:
            yield connection
            if armed:
                armed = False
                raise sqlite3.OperationalError("injected commit failure after file mutation")

    def arm_remove(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        nonlocal armed
        if parts == ("payload.bin",):
            armed = True
        native_remove(self, parts, expected, **kwargs)

    monkeypatch.setattr(state, "transaction", fail_commit)
    monkeypatch.setattr(NativeTree, "remove", arm_remove)
    result = service.run(plan, confirm=True)
    assert result.skip_reasons
    assert not (path / "payload.bin").exists()
    assert (path / ".cleanup-ready").exists()
    record = service.tree_recovery.record(path)
    assert record is not None and record["status"] == "PREPARED"
    with pytest.raises(TreeRecoveryError, match="OWNER_ACTIVE_OR_UNKNOWN"):
        service.tree_recovery.recoverable(path, snapshot_tree(path, capture_entries=True))


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
def test_real_crash_after_root_removal_reconciles_absence_without_recounting(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    from astock.core.object_store import ObjectStore

    state = _make_state(tmp_path)
    paths = _make_paths(tmp_path)
    service = StorageLifecycleService(paths, state, ObjectStore(paths.objects), _make_policy())
    path = _tree(tmp_path)
    plan = service.automatic_plan(now=datetime.now(UTC) + timedelta(days=3))
    candidate = next(
        item for item in plan.candidates if item.eligible and item.relative_path.endswith("/owned")
    )
    completed = subprocess.run(
        [sys.executable, "-B", "-c", _CHILD, str(state.path), str(tmp_path),
         str(path), str(tmp_path / "ready"), "root-crash", plan.plan_id,
         candidate.model_dump_json()],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 24, completed.stderr
    assert not path.exists()
    assert service.tree_recovery.record(path)["status"] == "PREPARED"  # type: ignore[index]
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert result.deleted_directory_count == 0
    assert result.deleted_bytes == 0
    assert any("ALREADY_REMOVED_RECONCILED" in reason for reason in result.skip_reasons)
    assert service.tree_recovery.record(path) is None
    assert not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
def test_reference_commit_after_read_snapshot_protects_the_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from astock.core.object_store import ObjectStore

    state = _make_state(tmp_path)
    paths = _make_paths(tmp_path)
    objects = ObjectStore(paths.objects)
    # A pre-protocol orphan deliberately has no publication pin.
    object_ref = objects.put_bytes(b"legacy orphan that becomes referenced")
    ObjectLifecycle(state, objects.root).bind()
    service = StorageLifecycleService(paths, state, objects, _make_policy())
    plan = service.plan_object_disposal({object_ref.sha256}, reason="TEST_RETIRED_OBJECT")
    original = NativeTree.hash_file

    def commit_reference(
        self: NativeTree, parts: tuple[str, ...], *, expected: os.stat_result,
    ) -> str:
        digest = original(self, parts, expected=expected)
        # Exercise an actual concurrent SQLite commit from a legacy writer which
        # bypasses the publication helper. The data_version fence must still see it.
        with state.transaction() as connection:
            connection.execute(
                "INSERT INTO checkpoint(checkpoint_id,scope_type,scope_key,cursor_json,"
                "status,object_hash,committed_at) VALUES(?,?,?,?,?,?,?)",
                ("late-reference", "business-checkpoint", "late",
                 json.dumps({"required_object": digest}), "COMMITTED", digest, "test"),
            )
        return digest

    monkeypatch.setattr(NativeTree, "hash_file", commit_reference)
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert any("OBJECT_REFERENCE_SNAPSHOT_CHANGED" in reason for reason in result.skip_reasons)
    assert objects.path_for(object_ref.sha256).is_file()
    assert state.get_checkpoint("business-checkpoint", "late")["object_hash"] == object_ref.sha256  # type: ignore[index]


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
def test_unreferenced_legacy_object_is_removed_despite_coordination_rows(
    tmp_path: Path,
) -> None:
    from astock.core.object_store import ObjectStore

    state = _make_state(tmp_path)
    paths = _make_paths(tmp_path)
    objects = ObjectStore(paths.objects)
    object_ref = objects.put_bytes(b"verified legacy orphan")
    ObjectLifecycle(state, objects.root).bind()
    service = StorageLifecycleService(paths, state, objects, _make_policy())
    plan = service.plan_object_disposal({object_ref.sha256}, reason="TEST_RETIRED_OBJECT")
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 1
    assert result.deleted_bytes == len(b"verified legacy orphan")
    assert not objects.path_for(object_ref.sha256).exists()
    assert result.skip_reasons == []


def _quality_owner(path: Path, root: Path, *, status: str) -> dict[str, object]:
    identity = process_identity(os.getpid())
    assert identity.status == "ALIVE" and identity.creation_time is not None
    return {
        "schema_version": "astock-owned-run-v1", "run_id": path.name,
        "owner_pid": os.getpid(), "owner_create_time": identity.creation_time - 3600,
        "owned_worker_reaped": True, "project_root": str(root),
        "scratch_dir": str(path / "tmp"), "status": status,
    }


def _quality_service(tmp_path: Path) -> StorageLifecycleService:
    paths = _make_paths(tmp_path)
    policy = _make_policy()
    policy = policy.model_copy(update={
        "quality_run_evidence": policy.quality_run_evidence.model_copy(
            update={"keep_latest": 0, "retention_hours": 1},
        ),
    })
    return StorageLifecycleService(
        paths, _make_state(tmp_path), ObjectStore(paths.objects), policy,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
@pytest.mark.parametrize("proof_kind", ["owner", "reviewed_marker"])
def test_first_attempt_rechecks_pinned_proof_when_metadata_does_not_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof_kind: str,
) -> None:
    service = _quality_service(tmp_path)
    if proof_kind == "owner":
        path = tmp_path / ".ai-bridge" / "quality-runs" / "retired"
        path.mkdir(parents=True)
        proof = path / "owner.json"
        before = _quality_owner(path, tmp_path, status="COMPLETED")
        after = dict(before)
        after["owner_create_time"] = process_identity(os.getpid()).creation_time
    else:
        path = _tree(tmp_path)
        proof = path / ".cleanup-ready"
        before = {
            "schema_version": "astock-disposable-scratch-v1",
            "project_root": str(tmp_path), "relative_path": path.relative_to(tmp_path).as_posix(),
            "run_id": "reviewed", "reason": "retired",
            "reviewed_at": datetime.now(UTC).isoformat(), "allow_immediate": True,
        }
        after = {**before, "allow_immediate": False}
    (path / "payload.bin").write_bytes(b"must survive")
    proof.write_bytes(canonical_json_bytes(before).ljust(2048, b" "))
    expected = proof.stat()
    replacement = canonical_json_bytes(after).ljust(2048, b" ")
    assert len(replacement) == expected.st_size
    plan = service.automatic_plan(now=datetime.now(UTC) + timedelta(days=3))
    relative = path.relative_to(tmp_path).as_posix()
    assert any(item.eligible and item.relative_path == relative for item in plan.candidates)
    original = NativeTree.__enter__
    changed = False

    def replace_before_pin(self: NativeTree) -> NativeTree:
        nonlocal changed
        if self.path == path and not changed:
            changed = True
            proof.write_bytes(replacement)
            os.utime(proof, ns=(expected.st_atime_ns, expected.st_mtime_ns))
            actual = proof.stat()
            assert (actual.st_dev, actual.st_ino, actual.st_size, actual.st_mtime_ns) == (
                expected.st_dev, expected.st_ino, expected.st_size, expected.st_mtime_ns,
            )
        return original(self)

    monkeypatch.setattr(NativeTree, "__enter__", replace_before_pin)
    result = service.run(plan, confirm=True)
    assert changed
    assert result.deleted_file_count == 0 and result.deleted_directory_count == 0
    expected_reason = "ACTIVE_OWNER_PROTECTED" if proof_kind == "owner" else "CHANGED_REVIEW_MARKER"
    assert any(expected_reason in reason for reason in result.skip_reasons)
    assert (path / "payload.bin").read_bytes() == b"must survive"
    assert service.tree_recovery.record(path) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
@pytest.mark.parametrize("status", ["COMPLETED", "RUNNING"])
def test_owner_only_quality_evidence_recovers_virtual_authority_after_root_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    service = _quality_service(tmp_path)
    path = tmp_path / ".ai-bridge" / "quality-runs" / "retired"
    path.mkdir(parents=True)
    (path / "owner.json").write_bytes(
        canonical_json_bytes(_quality_owner(path, tmp_path, status=status)),
    )
    (path / "payload.bin").write_bytes(b"retired")
    future = datetime.now(UTC) + timedelta(days=3)
    plan = service.automatic_plan(now=future)
    relative = path.relative_to(tmp_path).as_posix()
    assert any(item.eligible and item.relative_path == relative for item in plan.candidates)
    original = NativeTree.remove

    def fail_final_root(
        self: NativeTree, parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any,
    ) -> None:
        if self.path == path and not parts:
            raise OSError("injected final directory failure")
        original(self, parts, expected, **kwargs)

    monkeypatch.setattr(NativeTree, "remove", fail_final_root)
    first = service.run(plan, confirm=True)
    assert first.deleted_file_count == 2 and first.deleted_directory_count == 0
    assert path.is_dir() and not list(path.iterdir())
    assert service.tree_recovery.record(path) is not None
    monkeypatch.setattr(NativeTree, "remove", original)
    resumed = service.automatic_plan(now=future)
    assert any(item.eligible and item.relative_path == relative for item in resumed.candidates)
    second = service.run(resumed, confirm=True)
    assert second.deleted_file_count == 0 and second.deleted_bytes == 0
    assert second.deleted_directory_count == 1 and not path.exists()
    assert service.tree_recovery.record(path) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows retained-HANDLE production contract")
def test_object_gc_parent_close_failure_keeps_claim_after_confirmed_leaf_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    state = _make_state(tmp_path)
    objects = ObjectStore(paths.objects)
    ref = objects.put_bytes(b"retired object with uncertain ancestor closure")
    lifecycle = ObjectLifecycle(state, objects.root)
    lifecycle.bind()
    service = StorageLifecycleService(paths, state, objects, _make_policy())
    plan = service.plan_object_disposal({ref.sha256}, reason="TEST_RETIRED_OBJECT")
    parent = ref.path.parent.stat()
    close = os.close
    injected = False

    def uncertain_parent_close(fd: int) -> None:
        nonlocal injected
        info = os.fstat(fd)
        after_delete = not ref.path.exists()
        close(fd)
        if not injected and after_delete and (
            info.st_dev, info.st_ino
        ) == (parent.st_dev, parent.st_ino):
            injected = True
            raise OSError("injected parent handle close uncertainty")

    monkeypatch.setattr(os, "close", uncertain_parent_close)
    result = service.run(plan, confirm=True)
    assert injected and not ref.path.exists()
    assert result.deleted_file_count == 0 and result.skip_reasons
    record = state.get_checkpoint(CLAIM_SCOPE, ref.sha256)
    assert record is not None
    claim = record["cursor"]
    assert isinstance(claim, dict)
    assert claim["status"] == "GC_CLAIMED" and claim["gc"] is not None
    assert lifecycle.claim_gc(ref.sha256) is None


def test_formal_gc_does_not_invent_a_missing_database_root_binding(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    state = _make_state(tmp_path)
    objects = ObjectStore(paths.objects)
    ref = objects.put_bytes(b"unbound legacy object must be protected")
    service = StorageLifecycleService(paths, state, objects, _make_policy())
    plan = service.plan_object_disposal({ref.sha256}, reason="TEST_RETIRED_OBJECT")
    result = service.run(plan, confirm=True)
    assert result.deleted_file_count == 0 and ref.path.exists()
    assert any(
        "OBJECT_GC_BINDING_OR_CLAIM_INVALID" in reason for reason in result.skip_reasons
    )
    assert state.get_checkpoint(CLAIM_SCOPE, ref.sha256) is None
