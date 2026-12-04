from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from pathlib import Path

import pytest

from astock.investor_orchestration.verification_reads import VerificationReadState


@pytest.fixture
def reader(tmp_path: Path) -> VerificationReadState:
    path = tmp_path / "verification.sqlite"
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute(
            "CREATE TABLE checkpoint(scope_type TEXT, scope_key TEXT, cursor_json TEXT, "
            "PRIMARY KEY(scope_type,scope_key))"
        )
        writer.execute("INSERT INTO checkpoint VALUES ('ROLE','A','1')")
    return VerificationReadState(path)


def test_scoped_checkpoint_reads_observe_commits_only(reader: VerificationReadState) -> None:
    with reader.session(), closing(sqlite3.connect(reader.path)) as writer:
        connection = reader.connect()
        initial = reader.get_checkpoint("ROLE", "A")
        assert initial is not None and initial["cursor"] == 1
        assert reader.get_checkpoint("ROLE", "B") is None
        writer.execute("UPDATE checkpoint SET cursor_json='2' WHERE scope_key='A'")
        writer.execute("INSERT INTO checkpoint VALUES ('ROLE','B','3')")
        assert writer.in_transaction
        assert reader.get_checkpoint("ROLE", "A") == initial
        assert reader.get_checkpoint("ROLE", "B") is None
        writer.commit()
        updated = reader.get_checkpoint("ROLE", "A")
        inserted = reader.get_checkpoint("ROLE", "B")
        assert updated is not None and updated["cursor"] == 2
        assert inserted is not None and inserted["cursor"] == 3
        assert reader.connect() is connection


def test_batch_registry_reads_deduplicate_and_do_not_cache(reader: VerificationReadState) -> None:
    with closing(sqlite3.connect(reader.path, isolation_level=None)) as writer:
        writer.execute(
            "CREATE TABLE artifact_registry(artifact_id TEXT PRIMARY KEY, type TEXT, "
            "schema_version TEXT, object_hash TEXT, input_hashes_json TEXT, created_at TEXT)"
        )
        writer.executemany(
            "INSERT INTO artifact_registry VALUES (?, 'T', 'v1', 'hash', '[]', 'date')",
            [(str(i),) for i in range(1025)],
        )
        with reader.session():
            connection = reader.connect()
            statements: list[str] = []
            connection.set_trace_callback(statements.append)
            ids = [str(i) for i in range(1025)]
            records = reader.artifact_records([*ids, "0", "missing"])
            assert len(records) == 1025
            assert records["0"]["input_hashes"] == []
            assert sum("SELECT" in statement for statement in statements) == 3
            writer.execute(
                "UPDATE artifact_registry SET object_hash='changed' WHERE artifact_id='0'"
            )
            assert reader.artifact_records(["0"])["0"]["object_hash"] == "changed"


def test_session_enforces_query_only_and_read_only_open(reader: VerificationReadState) -> None:
    with reader.session(), closing(reader.connect()) as connection:
        assert connection.isolation_level is None
        assert connection.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM checkpoint")
        connection.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM checkpoint")


def test_nested_leases_close_with_outer_session_on_failure(reader: VerificationReadState) -> None:
    outer: sqlite3.Connection | None = None
    with pytest.raises(ValueError, match="stop verification"), reader.session():
        outer = reader.connect()
        with reader.session(), closing(reader.connect()) as inner:
            assert inner is outer
        with reader.connect() as borrowed:
            assert borrowed is outer
            assert borrowed.execute("SELECT 1").fetchone()[0] == 1
        raise ValueError("stop verification")
    assert outer is not None
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        outer.execute("SELECT 1")
    with closing(reader.connect()) as standalone:
        assert standalone is not outer
        assert standalone.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        standalone.execute("SELECT 1")


def test_worker_owns_separate_session_with_copied_context(reader: VerificationReadState) -> None:
    with reader.session():
        outer = reader.connect()

        def read_in_worker() -> None:
            with closing(reader.connect()) as inherited:
                assert inherited is not outer
                assert inherited.execute("SELECT 1").fetchone()[0] == 1
            with reader.session():
                worker = reader.connect()
                assert worker is not outer
                assert reader.connect() is worker
                assert reader.get_checkpoint("ROLE", "A") is not None
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                worker.execute("SELECT 1")

        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(copy_context().run, read_in_worker).result()
        assert reader.connect() is outer
        assert outer.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        outer.execute("SELECT 1")
