"""Exercise bound ObjectStore publications through the paper ledger's writer."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from pathlib import Path

import pytest

from astock.core.hashing import canonical_json_bytes
from astock.core.object_lifecycle import ObjectLifecycle
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from tests.unit.test_paper_operations import _confirmation, _request, _service


def test_bound_paper_order_commits_once_with_readable_report(
    state: StateStore, object_store: ObjectStore,
) -> None:
    ObjectLifecycle(state, object_store.root).bind()
    objects = object_store.bind_state(state)
    service, ledger = _service(state, objects)
    request = _request()
    confirmation = _confirmation(request)
    report = service.execute(request, confirmation)
    assert service.execute(request, confirmation) == report
    assert len(ledger.open_orders("paper")) == 1
    with closing(state.connect()) as reader:
        row = reader.execute(
            "SELECT status,report_object_hash FROM paper_operation_execution WHERE operation_id=?",
            (request.operation_id,),
        ).fetchone()
    assert row["status"] == "COMPLETE"
    assert objects.get_bytes(row["report_object_hash"]) == canonical_json_bytes(
        report.model_dump(mode="json")
    )


def test_bound_paper_failure_after_report_write_rolls_back_order_and_reference(
    state: StateStore, object_store: ObjectStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ObjectLifecycle(state, object_store.root).bind()
    service, ledger = _service(state, object_store.bind_state(state))
    request = _request()
    complete = service._complete

    def interrupt_after_publication(report):
        complete(report)
        raise RuntimeError("injected before ledger commit")

    monkeypatch.setattr(service, "_complete", interrupt_after_publication)
    with pytest.raises(RuntimeError, match="injected before ledger commit"):
        service.execute(request, _confirmation(request))

    assert ledger.open_orders("paper") == []
    with closing(state.connect()) as reader:
        row = reader.execute(
            "SELECT status,report_object_hash FROM paper_operation_execution WHERE operation_id=?",
            (request.operation_id,),
        ).fetchone()
        completed = reader.execute(
            "SELECT COUNT(*) FROM paper_operation_transition WHERE operation_id=? AND status=?",
            (request.operation_id, "COMPLETE"),
        ).fetchone()[0]
    assert row["status"] == "INTERRUPTED"
    assert row["report_object_hash"] is None
    assert completed == 0


def test_writer_ownership_isolated_across_database_and_copied_thread_context(
    state: StateStore, tmp_path: Path,
) -> None:
    other = StateStore(tmp_path / "separate.sqlite", state.migrations_dir)
    readonly = StateStore(state.path, read_only=True)
    with state.transaction() as writer:
        saved = copy_context()
        assert readonly.current_transaction() is None
        assert state.current_transaction() is writer
        assert other.current_transaction() is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            observed = pool.submit(copy_context().run, state.current_transaction).result(timeout=5)
        assert observed is None
    assert state.current_transaction() is None
    assert saved.run(state.current_transaction) is None


def test_child_async_task_cannot_borrow_its_parent_writer(state: StateStore) -> None:
    async def check_child():
        assert state.current_transaction() is None

    async def check_parent():
        with state.transaction() as writer:
            await asyncio.create_task(check_child())
            assert state.current_transaction() is writer

    asyncio.run(check_parent())
