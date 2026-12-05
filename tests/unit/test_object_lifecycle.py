"""Real SQLite/process regressions for CAS publication and owned-worker handoff."""
from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Lock
from typing import Any
from unittest.mock import patch

import pytest

from astock.core.object_lifecycle import (
    CLAIM_SCOPE,
    SESSION_SCOPE,
    ObjectClaim,
    ObjectLifecycle,
    current_publication_owner,
    guard_object_references,
    object_reference_hashes,
    publication_scope,
    use_publication_owner,
)
from astock.core.object_store import ObjectRef, ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.research.process_worker import KillableResearchWorker
from astock.research.sla_runtime import CurrentResearchSlaService
from astock.schemas import SourceSnapshot
from astock.schemas.research_sla import (
    LlmTakeoverResult,
    LlmTakeoverResultStatus,
    ResearchSchedulerRunStatus,
    ResearchSchedulerTask,
    ResearchSchedulerTaskStatus,
    ResearchTaskCategory,
)
from astock.storage_retention import ProcessIdentity, process_identity


def _activate(state: StateStore, objects: ObjectStore) -> ObjectStore:
    objects.bind_state(state)
    ObjectLifecycle(state, objects.root).bind()
    return objects


def _register(state: StateStore, digest: str, identity: str = "test-artifact") -> None:
    state.register_artifact(
        artifact_id=identity, artifact_type="TestObject", schema_version="test-v1",
        object_hash=digest, input_hashes=[],
    )


def _waiting_publisher(
    database: str, root: str, owner: dict[str, Any] | None, fail_read: bool,
    pipe: Any, proceed: Any,
) -> None:
    state = StateStore(Path(database))
    objects = ObjectStore(Path(root), state=state)
    context = use_publication_owner(owner) if owner else _ordinary_owner()
    with context:
        if fail_read:
            try:
                with patch.object(
                    Path, "open", side_effect=OSError("injected CAS read failure"),
                ):
                    objects.put_bytes(b"shared-pending-object")
            except OSError:
                pipe.send(("FAILED_READ", os.getpid()))
            else:
                raise AssertionError("fault injection did not reach the actual put")
        else:
            reference = objects.put_bytes(b"shared-pending-object")
            pipe.send((reference.sha256, os.getpid()))
        if not proceed.wait(20):
            raise TimeoutError("publisher test handshake was not released")
    pipe.close()


@contextmanager
def _ordinary_owner() -> Iterator[None]:
    yield


@contextmanager
def _publisher(
    state: StateStore, objects: ObjectStore, *, owner: dict[str, Any] | None = None,
    fail_read: bool = False,
) -> Iterator[tuple[Any, Any, Any]]:
    context = multiprocessing.get_context("spawn")
    receive, send = context.Pipe(duplex=False)
    proceed = context.Event()
    process = context.Process(
        target=_waiting_publisher,
        args=(str(state.path), str(objects.root), owner, fail_read, send, proceed),
    )
    process.start()
    send.close()
    try:
        assert receive.poll(12), "publisher did not reach its real publication barrier"
        yield process, receive, proceed
    finally:
        proceed.set()
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(3)
        if process.is_alive():
            process.kill()
            process.join(3)
        assert not process.is_alive(), "owned test process was not reaped"
        process.close()
        receive.close()


def _terminal_result(
    database: str, root: str, owner: dict[str, Any], crash: bool,
) -> str:
    state = StateStore(Path(database))
    with use_publication_owner(owner):
        reference = ObjectStore(Path(root), state=state).put_bytes(b"owned-terminal-result")
    if crash:
        os._exit(23)
    return reference.sha256


def _owned_worker(
    state: StateStore, objects: ObjectStore, owner: dict[str, Any], *, crash: bool = False,
) -> KillableResearchWorker:
    root = state.path.parent
    return KillableResearchWorker(
        _terminal_result, (str(state.path), str(objects.root), owner, crash),
        deadline_at=datetime.now(UTC) + timedelta(seconds=20),
        project_root=root, scratch_root=root / "owned-object-worker",
    )


def _gc_crash(database: str, root: str, digest: str, delete: bool) -> None:
    state = StateStore(Path(database))
    lifecycle = ObjectLifecycle(state, Path(root))
    claim = lifecycle.claim_gc(digest)
    if claim is None:
        os._exit(31)
    if delete:
        ObjectStore(Path(root)).path_for(digest).unlink()
    os._exit(23)


def test_binding_is_lazy_and_read_only_binding_cannot_be_upgraded(tmp_path: Path) -> None:
    database = tmp_path / "not-created.sqlite"
    root = tmp_path / "not-created-objects"
    readonly = StateStore(database, read_only=True)
    objects = ObjectStore(root, state=readonly)
    assert objects.bind_state(StateStore(database)) is objects
    assert objects.state is readonly
    assert not database.exists() and not root.exists()
    with pytest.raises(PermissionError, match="READ_ONLY"):
        objects.put_bytes(b"forbidden")
    assert not database.exists() and not root.exists()


def test_standalone_objects_cannot_authorize_gc_without_explicit_binding(
    state: StateStore, object_store: ObjectStore,
) -> None:
    reference = object_store.put_bytes(b"standalone")
    assert reference.publication_claim is None
    lifecycle = ObjectLifecycle(state, object_store.root)
    with pytest.raises(ValueError, match="not bound"):
        lifecycle.claim_gc(reference.sha256)
    lifecycle.bind()
    claim = lifecycle.claim_gc(reference.sha256)
    assert claim is not None
    lifecycle.release_gc(claim)


def test_binding_rejects_another_database_and_another_root(
    state: StateStore, object_store: ObjectStore, tmp_path: Path,
) -> None:
    objects = _activate(state, object_store)
    objects.put_bytes(b"bound")
    with pytest.raises(ValueError, match="different database"):
        objects.bind_state(StateStore(tmp_path / "other.sqlite"))
    with pytest.raises(ValueError, match="different object-store"):
        ObjectLifecycle(state, tmp_path / "other-root").bind()


def test_old_orphan_reuse_is_pinned_before_return_and_reference_commit(
    state: StateStore, object_store: ObjectStore,
) -> None:
    orphan = object_store.put_bytes(b"old-orphan")
    os.utime(orphan.path, (1, 1))
    objects = _activate(state, object_store)
    reused = objects.put_bytes(b"old-orphan")
    assert reused.sha256 == orphan.sha256 and reused.path.stat().st_mtime == 1
    lifecycle = ObjectLifecycle(state, objects.root)
    assert lifecycle.claim_gc(reused.sha256) is None
    _register(state, reused.sha256)
    cursor = state.get_checkpoint(CLAIM_SCOPE, reused.sha256)
    assert cursor is not None and cursor["cursor"]["publishers"] == {}
    artifact = state.artifact_record("test-artifact")
    assert artifact is not None and artifact["object_hash"] == reused.sha256


def test_reference_rollback_restores_the_exact_publication_pin(
    state: StateStore, object_store: ObjectStore,
) -> None:
    reference = _activate(state, object_store).put_bytes(b"rollback")
    lifecycle = ObjectLifecycle(state, object_store.root)
    claim = reference.publication_claim
    assert claim is not None
    with pytest.raises(RuntimeError, match="rollback"):
        with state.transaction() as connection:
            guard_object_references(connection, required_hashes=[reference.sha256])
            raise RuntimeError("rollback")
    cursor = state.get_checkpoint(CLAIM_SCOPE, reference.sha256)
    assert cursor is not None
    assert cursor["cursor"]["publishers"][claim.token]["generation"] == claim.generation
    assert lifecycle.claim_gc(reference.sha256) is None


def test_stale_generation_cannot_release_a_publication(
    state: StateStore, object_store: ObjectStore,
) -> None:
    reference = _activate(state, object_store).put_bytes(b"fenced")
    claim = reference.publication_claim
    assert claim is not None
    lifecycle = ObjectLifecycle(state, object_store.root)
    with pytest.raises(ValueError, match="generation"):
        lifecycle.release_publication(replace(claim, generation=claim.generation + 1))
    assert lifecycle.claim_gc(reference.sha256) is None


def test_actual_live_and_unknown_foreign_owners_prevent_gc(
    state: StateStore, object_store: ObjectStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _activate(state, object_store)
    lifecycle = ObjectLifecycle(state, object_store.root)
    with _publisher(state, object_store) as (_process, pipe, _proceed):
        digest, child_pid = pipe.recv()
        assert lifecycle.claim_gc(digest) is None
        cursor = state.get_checkpoint(CLAIM_SCOPE, digest)
        assert cursor is not None
        pin = next(iter(cursor["cursor"]["publishers"].values()))
        foreign_claim = ObjectClaim(
            digest, pin["generation"], pin["token"], "PUBLISH", state.path, object_store.root,
            pin["owner"]["pid"], pin["owner"]["created"],
        )
        with pytest.raises(ValueError, match="actual producer"):
            lifecycle.release_publication(foreign_claim)
        assert lifecycle.claim_gc(digest) is None
        real_identity = process_identity
        monkeypatch.setattr(
            "astock.core.object_lifecycle.process_identity",
            lambda pid: ProcessIdentity("UNKNOWN") if pid == child_pid else real_identity(pid),
        )
        assert lifecycle.claim_gc(digest) is None
    monkeypatch.undo()
    claim = lifecycle.claim_gc(digest)
    assert claim is not None
    lifecycle.release_gc(claim)


def test_failed_second_put_does_not_release_first_live_producer(
    state: StateStore, object_store: ObjectStore,
) -> None:
    _activate(state, object_store)
    owner = current_publication_owner().to_wire()
    lifecycle = ObjectLifecycle(state, object_store.root)
    with _publisher(state, object_store, owner=owner) as (_first, first_pipe, _first_gate):
        digest, first_pid = first_pipe.recv()
        with _publisher(state, object_store, owner=owner, fail_read=True) as (
            _second, second_pipe, _second_gate,
        ):
            outcome, second_pid = second_pipe.recv()
            assert outcome == "FAILED_READ" and first_pid != second_pid
            assert lifecycle.claim_gc(digest) is None
            cursor = state.get_checkpoint(CLAIM_SCOPE, digest)
            assert cursor is not None and len(cursor["cursor"]["publishers"]) == 1
            _register(state, digest)
            assert object_store.get_bytes(digest) == b"shared-pending-object"


def test_ignored_domain_insert_keeps_unpublished_input_pinned(
    state: StateStore, object_store: ObjectStore,
) -> None:
    _activate(state, object_store)
    old = object_store.put_bytes(b"existing-domain-object")
    incoming = object_store.put_bytes(b"ignored-domain-object")
    store = InvestorOrchestrationStore(state.path)
    columns = (
        "checkpoint_id", "scope_type", "scope_key", "cursor_json", "status", "committed_at",
    )

    def values(digest: str) -> tuple[str, ...]:
        return (
            "domain-identity", "domain-example", "same",
            json.dumps({"object_hash": digest}), "READY", datetime.now(UTC).isoformat(),
        )

    assert store._insert_model("checkpoint", columns, values(old.sha256), ignore_conflict=True)
    assert not store._insert_model(
        "checkpoint", columns, values(incoming.sha256), ignore_conflict=True,
    )
    assert ObjectLifecycle(state, object_store.root).claim_gc(incoming.sha256) is None
    row = state.get_checkpoint("domain-example", "same")
    assert row is not None and row["cursor"]["object_hash"] == old.sha256


def test_snapshot_identity_collision_cannot_consume_another_object(
    state: StateStore, object_store: ObjectStore,
) -> None:
    _activate(state, object_store)
    first = object_store.put_bytes(b"first-snapshot")
    second = object_store.put_bytes(b"collision-snapshot")
    now = datetime.now(UTC)
    snapshot = SourceSnapshot(
        snapshot_id="immutable-snapshot", source_id="test-source", object_sha256=first.sha256,
        fetched_at=now, available_to_system_at=now, mime="text/plain", byte_size=first.byte_size,
    )
    state.register_snapshot(snapshot)
    with pytest.raises(ValueError, match="different immutable object"):
        state.register_snapshot(snapshot.model_copy(update={"object_sha256": second.sha256}))
    assert ObjectLifecycle(state, object_store.root).claim_gc(second.sha256) is None
    stored = state.get_snapshot(snapshot.snapshot_id)
    assert stored is not None and stored.object_sha256 == first.sha256


def test_owned_worker_handoff_survives_reap_and_is_consumed_by_real_reference(
    state: StateStore, object_store: ObjectStore,
) -> None:
    _activate(state, object_store)
    lifecycle = ObjectLifecycle(state, object_store.root)
    owner = lifecycle.new_publication_session()
    assert owner is not None
    worker = _owned_worker(state, object_store, owner.to_wire())
    digest = worker()
    assert worker.cleanup_confirmed and not worker.alive
    assert lifecycle.claim_gc(digest) is None
    assert lifecycle.adopt_handoff(owner, digest)
    _register(state, digest)
    session = state.get_checkpoint(SESSION_SCOPE, owner.token)
    assert session is not None and session["cursor"]["status"] == "PUBLISHED"
    record = state.get_checkpoint(CLAIM_SCOPE, digest)
    assert record is not None and record["cursor"]["publishers"] == {}


def test_unknown_worker_result_abandons_only_its_own_reaped_session(
    state: StateStore, object_store: ObjectStore,
) -> None:
    _activate(state, object_store)
    lifecycle = ObjectLifecycle(state, object_store.root)
    successful = lifecycle.new_publication_session()
    assert successful is not None
    first_worker = _owned_worker(state, object_store, successful.to_wire())
    digest = first_worker()
    lost = lifecycle.new_publication_session()
    assert lost is not None
    failed_worker = _owned_worker(state, object_store, lost.to_wire(), crash=True)
    with pytest.raises(RuntimeError, match="worker"):
        failed_worker()
    assert failed_worker.cleanup_confirmed
    assert lifecycle.abandon_publication_session(lost)
    assert lifecycle.claim_gc(digest) is None
    assert lifecycle.adopt_handoff(successful, digest)
    _register(state, digest)
    cursor = state.get_checkpoint(CLAIM_SCOPE, digest)
    assert cursor is not None and cursor["cursor"]["publishers"] == {}


@pytest.mark.parametrize("delete", [False, True])
def test_gc_crash_claim_is_durable_and_later_put_republishes_before_reference(
    state: StateStore, object_store: ObjectStore, delete: bool,
) -> None:
    reference = object_store.put_bytes(b"crash-orphan")
    lifecycle = ObjectLifecycle(state, object_store.root)
    lifecycle.bind()
    context = multiprocessing.get_context("spawn")
    process = context.Process(
        target=_gc_crash,
        args=(str(state.path), str(object_store.root), reference.sha256, delete),
    )
    process.start()
    try:
        process.join(12)
        assert not process.is_alive() and process.exitcode == 23
    finally:
        if process.is_alive():
            process.kill()
            process.join(3)
        process.close()
    cursor = state.get_checkpoint(CLAIM_SCOPE, reference.sha256)
    assert cursor is not None and cursor["cursor"]["gc"] is not None
    republished = _activate(state, object_store).put_bytes(b"crash-orphan")
    assert republished.publication_claim is not None
    assert republished.publication_claim.generation > cursor["cursor"]["gc"]["generation"]
    _register(state, republished.sha256)
    assert object_store.get_bytes(republished.sha256) == b"crash-orphan"


def test_logical_hash_and_typed_worker_reference_boundaries(
    state: StateStore, object_store: ObjectStore,
) -> None:
    _activate(state, object_store).put_bytes(b"bind")
    logical = "a" * 64
    with state.transaction() as connection:
        guard_object_references(connection, referenced_values={"capability_hash": logical})
    assert object_reference_hashes({
        "nested": ["CurrentResearchAutomaticResolution:" + logical, "WebToolDispatch:" + logical],
        "url": "https://example.test/" + "b" * 64,
        "other": "ArbitraryPrefix:" + "c" * 64,
        "invalid": "WebToolDispatch:" + "d" * 65,
    }) == {logical}


def _require_unlocked_publication(
    state: StateStore, objects: ObjectStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual_put = objects.put_bytes

    def checked_put(data: bytes) -> ObjectRef:
        # This is a real independent SQLite writer acquisition. It fails at once
        # if the caller still holds a writer lock while preparing immutable bytes.
        with closing(sqlite3.connect(state.path, timeout=0, isolation_level=None)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.rollback()
        return actual_put(data)

    monkeypatch.setattr(objects, "put_bytes", checked_put)


def test_bound_scheduler_prepares_takeover_objects_before_atomic_reference_commit(
    state: StateStore, object_store: ObjectStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 12, 4, tzinfo=UTC)
    scheduler = CurrentResearchSlaService(state, object_store, clock=lambda: now)
    _require_unlocked_publication(state, object_store, monkeypatch)
    repair = object_store.put_bytes(b"registered scheduler repair")
    _register(state, repair.sha256, "repair-result")
    run = scheduler.create_run(
        request_id="publication-before-scheduler-transaction",
        task_specs=[
            ("fetch", None, ResearchTaskCategory.NETWORK, [], "input-v1"),
            ("analyze", None, ResearchTaskCategory.CPU, ["fetch"], "analysis-v1"),
        ],
        budget_seconds=1200,
    )

    def failed(_task: ResearchSchedulerTask) -> str:
        raise RuntimeError("isolated failed producer")

    scheduler.execute(run.run_id, {"fetch": failed})
    failed_task = next(task for task in scheduler.tasks(run.run_id) if task.node_id == "fetch")
    assert failed_task.status is ResearchSchedulerTaskStatus.FAILED
    packet = scheduler.takeover_packet(
        request_id=run.request_id, task_id=failed_task.task_id,
        trusted_artifact_ids=["repair-result"], attempted_actions=["recorded isolated failure"],
        missing_requirement="repair this exact scheduler node", allowed_write_paths=[],
        expected_output_schema="TestObject",
        dependency_fingerprint=failed_task.input_fingerprint,
    )
    result = LlmTakeoverResult(
        packet_id=packet.packet_id, request_id=packet.request_id, run_id=packet.run_id,
        task_id=packet.task_id, generation=packet.generation,
        dependency_fingerprint=packet.dependency_fingerprint,
        status=LlmTakeoverResultStatus.RESOLVED, result_artifact_id="repair-result",
    )
    resumed = scheduler.apply_takeover_result(result, validate_result=lambda _artifact: None)
    assert resumed.status is ResearchSchedulerRunStatus.RUNNING
    tasks = {task.node_id: task for task in scheduler.tasks(run.run_id)}
    assert tasks["fetch"].status is ResearchSchedulerTaskStatus.COMPLETED
    assert tasks["analyze"].status is ResearchSchedulerTaskStatus.READY
    completed = scheduler.execute(run.run_id, {"analyze": lambda _task: "repair-result"})
    assert completed.status is ResearchSchedulerRunStatus.COMPLETED
    with closing(state.connect()) as connection:
        rows = connection.execute(
            "SELECT packet_object_hash,result_object_hash FROM research_llm_takeover "
            "WHERE packet_id=?", (packet.packet_id,),
        ).fetchall()
    assert len(rows) == 1
    assert all(object_store.verify(str(value)) for value in tuple(rows[0]))


def test_bound_scheduler_recovery_prepares_objects_before_its_writer_transaction(
    state: StateStore, object_store: ObjectStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = [datetime(2026, 12, 4, tzinfo=UTC)]
    scheduler = CurrentResearchSlaService(state, object_store, clock=lambda: current[0])
    _require_unlocked_publication(state, object_store, monkeypatch)
    run = scheduler.create_run(
        request_id="publication-before-expired-task-recovery",
        task_specs=[("recover", None, ResearchTaskCategory.CPU, [], "input-v1")],
        budget_seconds=3600,
    )
    scheduler._transition_tasks_running(scheduler.tasks(run.run_id), run=run, at=current[0])
    current[0] += timedelta(minutes=11)
    assert scheduler.recover_expired_tasks(run.run_id) == 1
    recovered = scheduler.tasks(run.run_id)[0]
    assert recovered.status is ResearchSchedulerTaskStatus.READY
    assert recovered.lease_owner is None
    assert recovered.lease_expires_at is None


def test_concurrent_takeover_creation_reuses_one_pending_round(
    state: StateStore, object_store: ObjectStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = datetime(2026, 12, 4, tzinfo=UTC)
    ticks = 0
    clock_lock = Lock()

    def clock() -> datetime:
        nonlocal ticks
        with clock_lock:
            ticks += 1
            return baseline + timedelta(microseconds=ticks)

    _activate(state, object_store)
    scheduler = CurrentResearchSlaService(state, object_store, clock=clock)
    run = scheduler.create_run(
        request_id="concurrent-takeover-publication",
        task_specs=[("failed", None, ResearchTaskCategory.CPU, [], "input-v1")],
        budget_seconds=3600,
    )
    scheduler.execute(run.run_id, {})
    task = scheduler.tasks(run.run_id)[0]
    assert task.status is ResearchSchedulerTaskStatus.FAILED
    barrier = Barrier(2)
    references: list[ObjectRef] = []
    actual_put = object_store.put_json

    def synchronized_put(value: object) -> ObjectRef:
        reference = actual_put(value)
        if isinstance(value, dict) and "packet_id" in value:
            with clock_lock:
                references.append(reference)
            barrier.wait(timeout=10)
        return reference

    monkeypatch.setattr(object_store, "put_json", synchronized_put)

    def create_packet():
        return scheduler.takeover_packet(
            request_id=run.request_id, task_id=task.task_id,
            trusted_artifact_ids=[], attempted_actions=["failed fixture"],
            missing_requirement="repair exactly one node", allowed_write_paths=[],
            expected_output_schema="TestObject", dependency_fingerprint=task.input_fingerprint,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(create_packet), pool.submit(create_packet)
        first_packet, second_packet = first.result(timeout=15), second.result(timeout=15)
    assert first_packet == second_packet
    assert len({reference.sha256 for reference in references}) == 2
    with closing(state.connect()) as connection:
        rounds = connection.execute(
            "SELECT packet_id,status,packet_object_hash FROM research_llm_takeover WHERE task_id=?",
            (task.task_id,),
        ).fetchall()
    assert len(rounds) == 1
    assert str(rounds[0]["packet_id"]) == first_packet.packet_id
    assert str(rounds[0]["status"]) == "PENDING"
    assert object_store.verify(str(rounds[0]["packet_object_hash"]))
    for reference in references:
        cursor = state.get_checkpoint(CLAIM_SCOPE, reference.sha256)
        assert cursor is not None and cursor["cursor"]["publishers"] == {}

@pytest.mark.parametrize("fail", [False, True])
def test_request_completion_releases_only_its_unused_publications(
    state: StateStore, object_store: ObjectStore, fail: bool,
) -> None:
    objects = _activate(state, object_store)
    lifecycle = ObjectLifecycle(state, objects.root)
    earlier = objects.put_bytes(b"shared-across-independent-requests")
    assert earlier.publication_claim is not None
    incoming = persisted = None
    try:
        with publication_scope():
            same = objects.put_bytes(b"shared-across-independent-requests")
            incoming = objects.put_bytes(b"unused-only-in-this-request")
            persisted = objects.put_bytes(b"registered-before-request-exit")
            _register(state, persisted.sha256, "scope-persisted")
            assert same.publication_claim is not None
            if fail:
                raise RuntimeError("request body failed")
    except RuntimeError as exc:
        assert fail and str(exc) == "request body failed"
    assert incoming is not None and persisted is not None
    assert lifecycle.claim_gc(earlier.sha256) is None
    checkpoint = state.get_checkpoint(CLAIM_SCOPE, earlier.sha256)
    assert checkpoint is not None
    assert set(checkpoint["cursor"]["publishers"]) == {earlier.publication_claim.token}
    claim = lifecycle.claim_gc(incoming.sha256)
    assert claim is not None
    lifecycle.release_gc(claim)
    assert state.artifact_record("scope-persisted") is not None
    assert objects.get_bytes(persisted.sha256) == b"registered-before-request-exit"
    lifecycle.release_publication(earlier.publication_claim)


def test_request_scope_handles_a_fully_rolled_back_publication(
    state: StateStore, object_store: ObjectStore,
) -> None:
    objects = _activate(state, object_store)
    reference = None
    with pytest.raises(RuntimeError, match="rollback entire publication"):
        with publication_scope():
            with state.transaction():
                reference = objects.put_bytes(b"uncommitted-object")
                raise RuntimeError("rollback entire publication")
    assert reference is not None
    assert state.get_checkpoint(CLAIM_SCOPE, reference.sha256) is None
    # The bytes may outlive a failed SQLite transaction, but have no leaked pin.
    lifecycle = ObjectLifecycle(state, objects.root)
    claim = lifecycle.claim_gc(reference.sha256)
    assert claim is not None
    lifecycle.release_gc(claim)


def test_gc_claim_cannot_be_borrowed_from_a_business_transaction(
    state: StateStore, object_store: ObjectStore,
) -> None:
    objects = _activate(state, object_store)
    lifecycle = ObjectLifecycle(state, objects.root)
    orphan = objects.put_bytes(b"durable-gc-only")
    assert orphan.publication_claim is not None
    lifecycle.release_publication(orphan.publication_claim)
    with state.transaction():
        with pytest.raises(ValueError, match="outside a business transaction"):
            lifecycle.claim_gc(orphan.sha256)
    claim = lifecycle.claim_gc(orphan.sha256)
    assert claim is not None
    lifecycle.release_gc(claim)


def test_put_cannot_certify_a_replaced_file_identity(
    state: StateStore, object_store: ObjectStore, monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    objects = _activate(state, object_store)
    attacker = tmp_path / "different-object"
    attacker.write_bytes(b"substituted-content")
    real_mark = ObjectLifecycle.mark_verified
    replaced = False

    def replace_before_mark(
        lifecycle: ObjectLifecycle, claim: ObjectClaim,
        fingerprint: tuple[int, int, int, int],
    ) -> None:
        nonlocal replaced
        try:
            os.replace(attacker, objects.path_for(claim.object_hash))
            replaced = True
        except PermissionError:
            # Windows may deny replacement while the original read handle is held.
            pass
        real_mark(lifecycle, claim, fingerprint)

    monkeypatch.setattr(ObjectLifecycle, "mark_verified", replace_before_mark)
    with publication_scope():
        try:
            reference = objects.put_bytes(b"original-verified-content")
        except ValueError as exc:
            assert replaced
            assert "between verification and publication" in str(exc)
        else:
            assert not replaced
            _register(state, reference.sha256, "held-identity")
            assert objects.get_bytes(reference.sha256) == b"original-verified-content"
