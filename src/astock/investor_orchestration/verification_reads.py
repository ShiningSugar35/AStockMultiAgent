"""Bounded read connections for one synchronous output verification.

Each SELECT still observes committed state: there is no read transaction or result cache.
Only connection setup is shared, and the owner closes it on success or failure.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import get_ident
from typing import Any

from astock.core.state import StateStore


class _BorrowedReadConnection(sqlite3.Connection):
    borrowed = False

    def close(self) -> None:
        # StateStore and its repositories close their individual leases. The session
        # owner remains responsible for closing the underlying connection exactly once.
        if not self.borrowed:
            super().close()


class VerificationReadState(StateStore):
    """Reuse a read-only autocommit connection within a bounded verification call."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, read_only=True)
        self._scope: ContextVar[tuple[int, _BorrowedReadConnection] | None] = ContextVar(
            "verification_read_connection", default=None,
        )

    def _owned_connection(self) -> _BorrowedReadConnection | None:
        active = self._scope.get()
        return active[1] if active is not None and active[0] == get_ident() else None

    def connect(self) -> sqlite3.Connection:
        active = self._owned_connection()
        return active if active is not None else super().connect()

    def artifact_records(self, artifact_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Read distinct registry rows in bounded batches; no cross-call cache."""
        ids = sorted(set(artifact_ids))
        records: dict[str, dict[str, Any]] = {}
        if not ids:
            return records
        with closing(self.connect()) as connection:
            for start in range(0, len(ids), 512):
                batch = ids[start:start + 512]
                marks = ",".join("?" for _ in batch)
                rows = connection.execute(
                    "SELECT artifact_id,type,schema_version,object_hash,"
                    "input_hashes_json,created_at "
                    f"FROM artifact_registry WHERE artifact_id IN ({marks})", batch,
                ).fetchall()
                for row in rows:
                    record = dict(row)
                    record["input_hashes"] = json.loads(record.pop("input_hashes_json"))
                    records[record["artifact_id"]] = record
        return records

    @contextmanager
    def session(self) -> Iterator[None]:
        if self._owned_connection() is not None:
            yield
            return
        if not self.path.is_file():
            raise FileNotFoundError("READ_ONLY_DATABASE_NOT_FOUND")
        connection = sqlite3.connect(
            self.path.as_uri() + "?mode=ro", uri=True, timeout=5,
            isolation_level=None, factory=_BorrowedReadConnection,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            connection.borrowed = True
            token = self._scope.set((get_ident(), connection))
            try:
                yield
            finally:
                self._scope.reset(token)
        finally:
            connection.borrowed = False
            connection.close()
