"""Publication pins and GC fencing in the existing canonical checkpoint table.

Filesystem work is deliberately outside these short SQLite transactions. A GC
caller keeps its final write transaction through the checked delete and handle
close. These coordination rows are not business references.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import get_ident
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from astock.core.errors import FailureClass, StorageError
from astock.core.hashing import canonical_json_bytes, sha256_bytes
from astock.storage_retention import path_has_redirect, process_identity

if TYPE_CHECKING:
    from astock.core.state import StateStore

BINDING_SCOPE = "object-lifecycle-binding-v1"
CLAIM_SCOPE = "object-lifecycle-claim-v1"
SESSION_SCOPE = "object-lifecycle-session-v1"
COORDINATION_SCOPES = frozenset({BINDING_SCOPE, CLAIM_SCOPE, SESSION_SCOPE})
_BINDING_KEY = "canonical"
_OWNER: ContextVar[PublicationOwner | None] = ContextVar("object_publication_owner", default=None)
_PUBLICATION_SCOPE: ContextVar[_PublicationScope | None] = ContextVar(
    "object_publication_scope", default=None,
)


class ObjectClaimBusy(StorageError):
    def __init__(self) -> None:
        super().__init__(
            "Object publication is temporarily owned by garbage collection",
            failure_class=FailureClass.STORAGE,
            details={"reason_code": "OBJECT_GC_IN_PROGRESS"},
        )


@dataclass(frozen=True, slots=True)
class PublicationOwner:
    owner_pid: int
    owner_create_time: float
    token: str
    handoff: bool = False

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ObjectClaim:
    object_hash: str
    generation: int
    token: str
    purpose: Literal["PUBLISH", "GC"]
    database: Path
    object_root: Path
    owner_pid: int
    owner_create_time: float


def _execution_identity() -> tuple[int, int, object | None]:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return os.getpid(), get_ident(), task


@dataclass(slots=True)
class _PublicationScope:
    owner: PublicationOwner
    execution: tuple[int, int, object | None]
    closed: bool = False
    claims: dict[tuple[Path, Path], tuple[ObjectLifecycle, list[ObjectClaim]]] = field(
        default_factory=dict,
    )

    def track(self, lifecycle: ObjectLifecycle, claim: ObjectClaim) -> None:
        if self.execution != _execution_identity():
            return
        key = (claim.database, claim.object_root)
        entry = self.claims.setdefault(key, (lifecycle, []))
        entry[1].append(claim)

    def close(self) -> None:
        """Release exact ordinary pins; never scan objects or discard foreign producers."""
        try:
            for lifecycle, claims in self.claims.values():
                lifecycle.release_request_publications(self.owner, claims)
        finally:
            self.closed = True
            self.claims.clear()


@contextmanager
def publication_scope() -> Iterator[None]:
    """Keep unregistered objects only for this bounded public request.

    Nested synchronous services share ownership. Worker handoffs have their own
    durable protocol and are never released by this ordinary-request scope.
    """
    active = _PUBLICATION_SCOPE.get()
    if active is not None and not active.closed and active.execution == _execution_identity():
        yield
        return
    identity = _identity(os.getpid())
    owner = PublicationOwner(os.getpid(), float(identity["created"]), uuid4().hex)
    scope = _PublicationScope(owner, _execution_identity())
    scope_marker = _PUBLICATION_SCOPE.set(scope)
    owner_marker = _OWNER.set(owner)
    error: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        error = exc
        raise
    finally:
        try:
            scope.close()
        except (OSError, sqlite3.Error, ValueError, StorageError) as exc:
            # Cleanup failure must not replace a business exception or a committed
            # result. The unconsumed pins remain protected and observable in SQLite.
            logging.getLogger("astock").warning(
                "Object publication cleanup deferred: %s", type(exc).__name__,
            )
            if error is not None:
                error.add_note("Object publication cleanup was deferred; pins remain protected.")
        finally:
            _OWNER.reset(owner_marker)
            _PUBLICATION_SCOPE.reset(scope_marker)


def _identity(pid: int) -> dict[str, int | float]:
    identity = process_identity(pid)
    if identity.status != "ALIVE" or identity.creation_time is None:
        raise RuntimeError("Object ownership requires an observable process identity")
    return {"pid": pid, "created": identity.creation_time}


def _gone(owner: Mapping[str, Any]) -> bool:
    identity = process_identity(owner["pid"])
    return identity.status == "DEAD" or (
        identity.status == "ALIVE" and identity.creation_time is not None
        and abs(identity.creation_time - owner["created"]) > 0.001
    )


def current_publication_owner() -> PublicationOwner:
    scope = _PUBLICATION_SCOPE.get()
    if scope is not None and (scope.closed or scope.execution != _execution_identity()):
        # A copied context is not ownership of a sibling/finished request.
        _PUBLICATION_SCOPE.set(None)
        _OWNER.set(None)
    owner = _OWNER.get()
    if owner is None:
        identity = _identity(os.getpid())
        owner = PublicationOwner(
            os.getpid(), float(identity["created"]), uuid4().hex,
        )
        _OWNER.set(owner)
    return owner


@contextmanager
def use_publication_owner(value: Mapping[str, Any] | None) -> Iterator[None]:
    """Bind an explicitly handed-off parent owner in its direct owned worker."""
    if value is None:
        yield
        return
    owner = PublicationOwner(**dict(value))
    if (
        owner.owner_pid not in {os.getpid(), os.getppid()}
        or len(owner.token) != 32
        or any(char not in "0123456789abcdef" for char in owner.token)
    ):
        raise ValueError("Object publication handoff owner is invalid")
    observed = _identity(owner.owner_pid)
    if abs(observed["created"] - owner.owner_create_time) > 0.001:
        raise ValueError("Object publication handoff owner has changed")
    marker = _OWNER.set(owner)
    scope_marker = _PUBLICATION_SCOPE.set(None)
    try:
        yield
    finally:
        _PUBLICATION_SCOPE.reset(scope_marker)
        _OWNER.reset(marker)


def _database(connection: sqlite3.Connection) -> Path:
    rows = connection.execute("PRAGMA database_list").fetchall()
    names = [str(row[2]) for row in rows if row[1] == "main"]
    if len(names) != 1 or not names[0]:
        raise ValueError("Object lifecycle requires a canonical file database")
    return Path(names[0]).resolve()


def _read(connection: sqlite3.Connection, scope: str, key: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT cursor_json FROM checkpoint WHERE scope_type=? AND scope_key=?",
        (scope, key),
    ).fetchone()
    return None if row is None else json.loads(row[0])


def _write(
    connection: sqlite3.Connection, scope: str, key: str, cursor: dict[str, Any],
) -> None:
    connection.execute(
        "INSERT INTO checkpoint(checkpoint_id,scope_type,scope_key,cursor_json,status,"
        "object_hash,committed_at) VALUES(?,?,?,?,?,NULL,?) "
        "ON CONFLICT(scope_type,scope_key) DO UPDATE SET cursor_json=excluded.cursor_json,"
        "status=excluded.status,object_hash=NULL,committed_at=excluded.committed_at",
        (
            sha256_bytes(f"{scope}:{key}".encode()), scope, key,
            canonical_json_bytes(cursor).decode(), str(cursor.get("status", "BOUND")),
            datetime.now(UTC).isoformat(),
        ),
    )


def _file_identity(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_dev, info.st_ino]


def _directory_identity(path: Path) -> list[int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("Object root must be an ordinary directory")
    return [info.st_dev, info.st_ino]


def _binding(
    connection: sqlite3.Connection, *, required: bool = False,
) -> dict[str, Any] | None:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='checkpoint'"
    ).fetchone()
    row = None if exists is None else _read(connection, BINDING_SCOPE, _BINDING_KEY)
    if row is None:
        if required:
            raise ValueError("Object lifecycle is not bound to this database")
        return None
    root = Path(row["object_root"])
    if (
        _database(connection) != Path(row["database"])
        or _file_identity(Path(row["database"])) != row["database_identity"]
        or root.resolve() != root
        or _directory_identity(root) != row["root_identity"]
    ):
        raise ValueError("Object lifecycle database/root binding changed")
    return row


def bound_object_root(connection: sqlite3.Connection) -> Path | None:
    binding = _binding(connection)
    return None if binding is None else Path(binding["object_root"])


def _valid_hash(value: str) -> None:
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("Object hash must be 64 lowercase hexadecimal characters")


def _path(root: Path, digest: str) -> Path:
    _valid_hash(digest)
    return root / digest[:2] / digest[2:4] / digest


def _physical(root: Path, digest: str) -> tuple[int, int, int, int]:
    path = _path(root, digest)
    if path_has_redirect(root, path):
        raise ValueError("Object reference traverses a redirected path")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Object reference is not a regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _fresh_record() -> dict[str, Any]:
    return {"status": "IDLE", "sequence": 0, "publishers": {}, "gc": None}


def _reclaim_publishers(record: dict[str, Any]) -> None:
    record["publishers"] = {
        token: pin for token, pin in record["publishers"].items()
        if not (
            (_gone(pin["owner"]) or pin.get("abandon_requested", False))
            and all(_gone(item) for item in pin["producers"])
        )
    }


def _owned_claim(record: dict[str, Any], claim: ObjectClaim) -> dict[str, Any]:
    entry = (
        record["gc"] if claim.purpose == "GC"
        else record["publishers"].get(claim.token)
    )
    if entry is None or (
        entry["token"] != claim.token or entry["generation"] != claim.generation
        or entry["owner"]["pid"] != claim.owner_pid
        or abs(entry["owner"]["created"] - claim.owner_create_time) > 0.001
    ):
        raise ValueError("Object lifecycle claim owner or generation changed")
    return entry


def _owned_publication(record: dict[str, Any], claim: ObjectClaim) -> dict[str, Any]:
    if claim.purpose != "PUBLISH":
        raise ValueError("Expected a publication claim")
    pin = _owned_claim(record, claim)
    if _identity(os.getpid()) not in pin["producers"]:
        raise ValueError("Only the actual producer may release or verify this publication")
    return pin


class ObjectLifecycle:
    def __init__(self, state: StateStore, object_root: Path) -> None:
        self.state = state
        self.object_root = object_root.resolve()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Join the caller's exact writer without committing its business transaction."""
        if self.state.read_only:
            raise PermissionError("READ_ONLY_STATE")
        active = self.state.current_transaction()
        if active is not None:
            yield active
        else:
            with self.state.transaction() as connection:
                yield connection

    def enabled(self) -> bool:
        """Read the explicit DB/root activation without creating a file or checkpoint."""
        from astock.core.state import StateStore

        if not self.state.path.is_file():
            return False
        active = self.state.current_transaction()
        if active is not None:
            if _binding(active) is None:
                return False
            self._check_connection(active)
            return True
        readonly = StateStore(self.state.path, self.state.migrations_dir, read_only=True)
        with closing(readonly.connect()) as connection:
            if _binding(connection) is None:
                return False
            self._check_connection(connection)
            return True

    def bind(self) -> None:
        """Persist one explicit association; never migrate or infer a database."""
        if self.state.read_only:
            raise PermissionError("READ_ONLY_STATE")
        if not self.state.path.is_file():
            raise ValueError("Object lifecycle requires an existing migrated database")
        self.object_root.mkdir(parents=True, exist_ok=True)
        with self._transaction() as connection:
            existing = _binding(connection)
            expected = {
                "database": str(self.state.path),
                "database_identity": _file_identity(self.state.path),
                "object_root": str(self.object_root),
                "root_identity": _directory_identity(self.object_root),
            }
            if existing is not None:
                if any(existing[key] != value for key, value in expected.items()):
                    raise ValueError("Database already has a different object-store binding")
                return
            if _database(connection) != self.state.path:
                raise ValueError("Object lifecycle is connected to another database")
            _write(connection, BINDING_SCOPE, _BINDING_KEY, expected)

    def _check_connection(self, connection: sqlite3.Connection) -> None:
        binding = _binding(connection, required=True)
        if binding is None or (
            Path(binding["object_root"]) != self.object_root
            or _database(connection) != self.state.path
        ):
            raise ValueError("Object lifecycle connection binding differs")

    def _claim(
        self, digest: str, generation: int, token: str,
        purpose: Literal["PUBLISH", "GC"], owner: Mapping[str, Any],
    ) -> ObjectClaim:
        return ObjectClaim(
            digest, generation, token, purpose, self.state.path, self.object_root,
            int(owner["pid"]), float(owner["created"]),
        )

    def claim_publication(self, digest: str) -> ObjectClaim:
        _valid_hash(digest)
        if self.state.read_only:
            raise PermissionError("READ_ONLY_STATE")
        owner = current_publication_owner()
        owner_identity = {"pid": owner.owner_pid, "created": owner.owner_create_time}
        observed_owner = _identity(owner.owner_pid)
        if abs(observed_owner["created"] - owner.owner_create_time) > 0.001:
            raise ValueError("Object publication owner no longer exists")
        producer = _identity(os.getpid())
        with self._transaction() as connection:
            self._check_connection(connection)
            record = _read(connection, CLAIM_SCOPE, digest) or _fresh_record()
            active_gc = record["gc"]
            if active_gc is not None:
                if not _gone(active_gc["owner"]):
                    raise ObjectClaimBusy()
                record["gc"] = None
            _reclaim_publishers(record)
            record["sequence"] += 1
            token = uuid4().hex
            pin = {
                "token": token, "generation": record["sequence"],
                "session_token": owner.token, "handoff": owner.handoff,
                "owner": owner_identity, "producers": [producer], "verified": None,
                "handoff_ready": False, "abandon_requested": False,
            }
            claim = self._claim(digest, pin["generation"], token, "PUBLISH", owner_identity)
            if owner.handoff:
                self._attach_handoff(connection, owner, claim)
            record["publishers"][token] = pin
            record["status"] = "PUBLISHING"
            _write(connection, CLAIM_SCOPE, digest, record)
            scope = _PUBLICATION_SCOPE.get()
            if scope is not None and scope.owner == owner and not owner.handoff:
                scope.track(self, claim)
            return claim

    def mark_verified(
        self, claim: ObjectClaim, fingerprint: tuple[int, int, int, int],
    ) -> None:
        """Bind the digest to the identity observed on its still-open read handle."""
        with self._transaction() as connection:
            self._check_connection(connection)
            if _physical(self.object_root, claim.object_hash) != fingerprint:
                raise ValueError("Object changed between verification and publication")
            record = self._record_for_claim(connection, claim)
            pin = _owned_publication(record, claim)
            pin["verified"] = list(fingerprint)
            record["status"] = "AVAILABLE"
            _write(connection, CLAIM_SCOPE, claim.object_hash, record)

    def _record_for_claim(
        self, connection: sqlite3.Connection, claim: ObjectClaim,
    ) -> dict[str, Any]:
        if claim.database != self.state.path or claim.object_root != self.object_root:
            raise ValueError("Object claim belongs to another storage binding")
        record = _read(connection, CLAIM_SCOPE, claim.object_hash)
        if record is None:
            raise ValueError("Object lifecycle claim is absent")
        return record

    def release_publication(self, claim: ObjectClaim) -> None:
        if claim.purpose != "PUBLISH":
            raise ValueError("Expected a publication claim")
        with self._transaction() as connection:
            self._check_connection(connection)
            record = self._record_for_claim(connection, claim)
            _owned_publication(record, claim)
            del record["publishers"][claim.token]
            _write(connection, CLAIM_SCOPE, claim.object_hash, record)

    def release_request_publications(
        self, owner: PublicationOwner, claims: Sequence[ObjectClaim],
    ) -> None:
        """Finish only pins issued by this request, including rolled-back registrations."""
        if owner.handoff:
            raise ValueError("Worker handoffs require their own completion protocol")
        current = _identity(os.getpid())
        if current != {"pid": owner.owner_pid, "created": owner.owner_create_time}:
            raise ValueError("Only the original request may release its publication scope")
        with self._transaction() as connection:
            self._check_connection(connection)
            for claim in claims:
                record = _read(connection, CLAIM_SCOPE, claim.object_hash)
                if record is None or claim.token not in record["publishers"]:
                    continue
                pin = _owned_publication(record, claim)
                if pin["session_token"] != owner.token or pin["handoff"]:
                    raise ValueError("Publication does not belong to the completed request")
                if any(item != current and not _gone(item) for item in pin["producers"]):
                    continue
                del record["publishers"][claim.token]
                _write(connection, CLAIM_SCOPE, claim.object_hash, record)

    def new_publication_session(self) -> PublicationOwner | None:
        """Reserve one terminal result only after explicit protocol activation."""
        if self.state.read_only:
            raise PermissionError("READ_ONLY_STATE")
        if not self.enabled():
            return None
        identity = _identity(os.getpid())
        owner = PublicationOwner(os.getpid(), float(identity["created"]), uuid4().hex, True)
        with self._transaction() as connection:
            self._check_connection(connection)
            _write(connection, SESSION_SCOPE, owner.token, {
                "owner": {"pid": owner.owner_pid, "created": owner.owner_create_time},
                "status": "OPEN", "claim": None,
            })
        return owner

    def _attach_handoff(
        self, connection: sqlite3.Connection, owner: PublicationOwner, claim: ObjectClaim,
    ) -> None:
        session = _read(connection, SESSION_SCOPE, owner.token)
        expected = {"pid": owner.owner_pid, "created": owner.owner_create_time}
        if session is None or session["owner"] != expected or (
            session["status"] != "OPEN" or session["claim"] is not None
        ):
            raise ValueError("Worker publication session is absent or already used")
        session["claim"] = {
            "object_hash": claim.object_hash, "token": claim.token,
            "generation": claim.generation,
        }
        session["status"] = "PRODUCING"
        _write(connection, SESSION_SCOPE, owner.token, session)

    def _handoff_pin(
        self, connection: sqlite3.Connection, owner: PublicationOwner,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
        observed = _identity(os.getpid())
        if not owner.handoff or owner.owner_pid != os.getpid() or (
            abs(owner.owner_create_time - observed["created"]) > 0.001
        ):
            raise ValueError("Only the original parent may consume a worker handoff")
        session = _read(connection, SESSION_SCOPE, owner.token)
        if session is None or session["owner"] != observed:
            raise ValueError("Worker publication session belongs to another owner")
        handle = session["claim"]
        if handle is None:
            return session, None, None
        record = _read(connection, CLAIM_SCOPE, handle["object_hash"])
        pin = None if record is None else record["publishers"].get(handle["token"])
        if pin is not None and (
            pin["generation"] != handle["generation"] or pin["session_token"] != owner.token
        ):
            raise ValueError("Worker handoff claim generation changed")
        return session, record, pin

    def _legacy_handoff(self, owner: PublicationOwner | None) -> bool:
        if owner is not None:
            return False
        if self.enabled():
            raise ValueError("A legacy worker cannot cross object-lifecycle activation")
        return True

    def adopt_handoff(self, owner: PublicationOwner | None, digest: str) -> bool:
        """A reaped worker's exact result becomes consumable by its parent process."""
        if self._legacy_handoff(owner):
            return True
        assert owner is not None
        with self._transaction() as connection:
            self._check_connection(connection)
            session, record, pin = self._handoff_pin(connection, owner)
            handle = session["claim"]
            if handle is None or handle["object_hash"] != digest:
                raise ValueError("Worker returned an object outside its publication session")
            if record is None or pin is None or pin["abandon_requested"]:
                raise ValueError("Worker handoff has already been released")
            if any(not _gone(item) for item in pin["producers"]):
                return False
            if pin["verified"] != list(_physical(self.object_root, digest)):
                raise ValueError("Worker handoff changed before adoption")
            pin["handoff_ready"] = True
            session["status"] = "ADOPTED"
            _write(connection, CLAIM_SCOPE, digest, record)
            _write(connection, SESSION_SCOPE, owner.token, session)
            return True

    def abandon_publication_session(self, owner: PublicationOwner | None) -> bool:
        """Explicitly abandon only this worker; live/unknown producers stay pinned."""
        if self._legacy_handoff(owner):
            return True
        assert owner is not None
        with self._transaction() as connection:
            self._check_connection(connection)
            session, record, pin = self._handoff_pin(connection, owner)
            if pin is None or record is None:
                session["status"] = "ABANDONED"
                _write(connection, SESSION_SCOPE, owner.token, session)
                return True
            pin["abandon_requested"] = True
            gone = all(_gone(item) for item in pin["producers"])
            if gone:
                del record["publishers"][pin["token"]]
            session["status"] = "ABANDONED" if gone else "ABANDON_PENDING_PRODUCER"
            _write(connection, CLAIM_SCOPE, session["claim"]["object_hash"], record)
            _write(connection, SESSION_SCOPE, owner.token, session)
            return gone

    def release_handoff(self, owner: PublicationOwner | None, digest: str) -> bool:
        """Release a decoded transient result, with exact session/claim ownership."""
        if self._legacy_handoff(owner):
            return True
        assert owner is not None
        with self._transaction() as connection:
            self._check_connection(connection)
            session, record, pin = self._handoff_pin(connection, owner)
            if session["claim"] is None or session["claim"]["object_hash"] != digest:
                raise ValueError("Transient result belongs to another publication session")
            if pin is None or record is None:
                return False
            if any(not _gone(item) for item in pin["producers"]):
                return False
            if pin["verified"] != list(_physical(self.object_root, digest)):
                raise ValueError("Object handoff changed before consumption")
            del record["publishers"][pin["token"]]
            session["status"] = "CONSUMED"
            _write(connection, CLAIM_SCOPE, digest, record)
            _write(connection, SESSION_SCOPE, owner.token, session)
            return True

    @contextmanager
    def _gc_transaction(
        self, connection: sqlite3.Connection | None,
    ) -> Iterator[sqlite3.Connection]:
        """Own and commit GC intent; an idle shared GC connection is not a borrowed writer."""
        if self.state.read_only:
            raise PermissionError("READ_ONLY_STATE")
        if self.state.current_transaction() is not None:
            raise ValueError("GC intent must be committed outside a business transaction")
        if connection is None:
            with self.state.transaction() as owned:
                yield owned
            return
        if connection.in_transaction:
            raise ValueError("GC requires an idle connection to commit its durable intent")
        self._check_connection(connection)
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    def claim_gc(
        self, digest: str, *, connection: sqlite3.Connection | None = None,
    ) -> ObjectClaim | None:
        _valid_hash(digest)
        owner = _identity(os.getpid())
        with self._gc_transaction(connection) as connection:
            self._check_connection(connection)
            record = _read(connection, CLAIM_SCOPE, digest) or _fresh_record()
            _reclaim_publishers(record)
            old = record["gc"]
            if record["publishers"] or (old is not None and not _gone(old["owner"])):
                return None
            record["sequence"] += 1
            token = uuid4().hex
            record["gc"] = {
                "token": token, "generation": record["sequence"], "owner": owner,
            }
            record["status"] = "GC_CLAIMED"
            _write(connection, CLAIM_SCOPE, digest, record)
            return self._claim(digest, record["sequence"], token, "GC", owner)

    def assert_gc_claim(self, connection: sqlite3.Connection, claim: ObjectClaim) -> None:
        if claim.purpose != "GC" or not connection.in_transaction:
            raise ValueError("GC requires its final write transaction")
        self._check_connection(connection)
        # A deferred read transaction alone is not a deletion barrier. This
        # bounded no-op must acquire SQLite writer ownership before filesystem IO.
        connection.execute(
            "UPDATE checkpoint SET committed_at=committed_at WHERE scope_type=? AND scope_key=?",
            (CLAIM_SCOPE, claim.object_hash),
        )
        record = self._record_for_claim(connection, claim)
        _owned_claim(record, claim)
        observed = _identity(os.getpid())
        if observed["pid"] != claim.owner_pid or (
            abs(observed["created"] - claim.owner_create_time) > 0.001
        ) or record["publishers"]:
            raise ValueError("GC claim is not exclusively owned by this process")

    def finish_gc(
        self, connection: sqlite3.Connection, claim: ObjectClaim, *, deleted: bool,
    ) -> None:
        self.assert_gc_claim(connection, claim)
        if deleted:
            try:
                _path(self.object_root, claim.object_hash).lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Deleted object still has a directory entry")
        record = self._record_for_claim(connection, claim)
        record["gc"] = None
        record["status"] = "DELETED" if deleted else "IDLE"
        _write(connection, CLAIM_SCOPE, claim.object_hash, record)

    def release_gc(
        self, claim: ObjectClaim, *, connection: sqlite3.Connection | None = None,
    ) -> None:
        with self._gc_transaction(connection) as connection:
            self.finish_gc(connection, claim, deleted=False)


def _reference_hash_text(value: str) -> str | None:
    for prefix in ("CurrentResearchAutomaticResolution:", "WebToolDispatch:", ""):
        if value.startswith(prefix):
            digest = value.removeprefix(prefix)
            if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
                return digest
    return None


def object_reference_hashes(value: object) -> set[str]:
    """Collect reference candidates, including the two typed owned-worker IDs.

    A collected content digest still needs a known CAS object or an explicit
    required-object field before publication treats it as a physical dependency.
    """
    result: set[str] = set()
    pending: list[object] = [value]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if isinstance(item, bytes):
            try:
                item = item.decode("utf-8")
            except UnicodeDecodeError:
                continue
        if isinstance(item, str):
            digest = _reference_hash_text(item)
            if digest is not None:
                result.add(digest)
            elif item[:1] in {"[", "{"}:
                try:
                    pending.append(json.loads(item))
                except json.JSONDecodeError:
                    pass
        elif isinstance(item, (Mapping, list, tuple, set)) and id(item) not in seen:
            seen.add(id(item))
            pending.extend(item.values() if isinstance(item, Mapping) else item)
    return result


def _check_reference(
    connection: sqlite3.Connection, root: Path, digest: str, *, required: bool, consume: bool,
) -> None:
    record = _read(connection, CLAIM_SCOPE, digest)
    if not required and record is None and not _path(root, digest).is_file():
        return
    if record is not None and (record["gc"] is not None or record["status"] == "DELETED"):
        raise ObjectClaimBusy()
    fingerprint = list(_physical(root, digest))
    if record is None or not consume:
        return
    owner = _OWNER.get()
    current = _identity(os.getpid())
    consumed = False
    for token, pin in tuple(record["publishers"].items()):
        same_session = owner is not None and pin["session_token"] == owner.token
        adopted = pin["handoff_ready"] and pin["owner"] == current
        if not (same_session or adopted) or pin["verified"] is None:
            continue
        if pin["verified"] != fingerprint or pin["abandon_requested"]:
            raise ValueError("Object publication changed before reference commit")
        if same_session and owner is not None and pin["owner"] != {
            "pid": owner.owner_pid, "created": owner.owner_create_time,
        }:
            raise ValueError("Object publication belongs to another owner")
        if pin["handoff"]:
            _consume_handoff(connection, digest, pin)
        del record["publishers"][token]
        consumed = True
    if consumed:
        _write(connection, CLAIM_SCOPE, digest, record)


def _consume_handoff(
    connection: sqlite3.Connection, digest: str, pin: Mapping[str, Any],
) -> None:
    session = _read(connection, SESSION_SCOPE, pin["session_token"])
    expected = {"object_hash": digest, "token": pin["token"], "generation": pin["generation"]}
    if session is None or session["claim"] != expected:
        raise ValueError("Object reference has a stale worker handoff")
    session["status"] = "PUBLISHED"
    _write(connection, SESSION_SCOPE, pin["session_token"], session)


def guard_object_references(
    connection: sqlite3.Connection, *, required_hashes: Sequence[str] = (),
    referenced_values: object = (), consume: bool = True,
) -> None:
    """Validate explicit CAS objects and consume this owner's pins in the same txn.

    Standalone legacy stores without a binding retain their existing behavior.
    They cannot acquire a GC claim. Logical content/capability digests are not
    required files merely because their strings happen to be hexadecimal.
    """
    root = bound_object_root(connection)
    if root is None:
        return
    if not connection.in_transaction:
        raise ValueError("Object references require an existing write transaction")
    required = set(required_hashes)
    candidates = required | object_reference_hashes(referenced_values)
    for digest in sorted(candidates):
        _valid_hash(digest)
        _check_reference(connection, root, digest, required=digest in required, consume=consume)
