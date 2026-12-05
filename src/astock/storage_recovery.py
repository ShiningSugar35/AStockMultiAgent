"""Recover interrupted, confirmed tree removal in the existing checkpoint store."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from astock.core.hashing import canonical_json_bytes, content_hash, sha256_bytes
from astock.core.state import StateStore, utc_now_text
from astock.storage_retention import TreeSnapshot, process_identity

TREE_REMOVAL_SCOPE = "storage-tree-removal-v1"
TREE_AUTHORIZATION_SCOPE = "storage-tree-authorization-v1"
_PROOFS = frozenset({".cleanup-ready", "owner.json", "result.json"})
_HEX = re.compile(r"^[0-9a-f]+$")
Signature = tuple[int, int, int, int, int, int]
Ancestors = tuple[tuple[str, int, int, int, int], ...]


class TreeRecoveryError(OSError):
    """An uncertain or superseded removal may not mutate its filesystem tree."""


def entry_signature(info: os.stat_result) -> Signature:
    return (
        info.st_dev, info.st_ino, info.st_mode,
        getattr(info, "st_file_attributes", 0), info.st_size, info.st_mtime_ns,
    )


def _same_signature(expected: list[int] | tuple[int, ...], actual: Signature) -> bool:
    # Removing a child legitimately updates directory size and timestamps.
    return tuple(expected[:4]) == actual[:4] and (
        stat.S_ISDIR(actual[2]) or tuple(expected[4:]) == actual[4:]
    )


def _safe_name(name: object) -> bool:
    if not isinstance(name, str) or not name or "\\" in name:
        return False
    parsed = PurePosixPath(name)
    return (
        not parsed.is_absolute() and parsed.as_posix() == name
        and all(part not in {"", ".", ".."} and ":" not in part for part in parsed.parts)
    )


def _owner_dead(record: Mapping[str, Any]) -> bool:
    pid, created = record.get("owner_pid"), record.get("owner_create_time")
    if (
        type(pid) is not int or not 0 < pid <= 0xFFFFFFFF
        or not isinstance(created, (int, float)) or isinstance(created, bool)
        or not math.isfinite(created)
    ):
        return False
    identity = process_identity(pid)
    return identity.status == "DEAD" or (
        identity.status == "ALIVE" and identity.creation_time is not None
        and abs(identity.creation_time - created) > 0.001
    )


@dataclass(frozen=True, slots=True)
class PreparedTreeRemoval:
    journal: TreeRemovalJournal
    scope_key: str
    token: str
    generation: int

    def mutate(self, action: Callable[[], None]) -> None:
        """Fence the *whole* retained-handle mutation, including close and absence."""
        with self.journal.state.transaction() as connection:
            self.journal._assert_current(connection, self)
            action()

    def finish(self, *, removed: bool) -> None:
        """Call only after all native handles have closed successfully."""
        with self.journal.state.transaction() as connection:
            record = self.journal._assert_current(connection, self)
            record["status"] = "REMOVED" if removed else "PAUSED"
            record["released_at"] = utc_now_text()
            self.journal._save(connection, self.scope_key, record)
            if removed:
                # Successful final close leaves only a small generation receipt.
                connection.execute(
                    "DELETE FROM checkpoint WHERE scope_type=? AND scope_key=?",
                    (TREE_AUTHORIZATION_SCOPE, record["authorization_sha256"]),
                )


class TreeRemovalJournal:
    """A small protocol over checkpoint; no separate database or deletion engine."""

    def __init__(
        self, state: StateStore, project_root: Path, *,
        max_bytes: int, max_entries: int = 100_000,
    ) -> None:
        self.state = state
        self.root = project_root.resolve()
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        if max_bytes <= 0 or not 0 < max_entries <= 100_000:
            raise ValueError("invalid tree recovery bounds")
        if not state.path.is_relative_to(self.root):
            raise ValueError("tree recovery state must belong to the same project")

    def _relative(self, path: Path) -> str:
        try:
            relative = path.absolute().relative_to(self.root).as_posix()
        except ValueError as exc:
            raise TreeRecoveryError("TREE_RECOVERY_OUTSIDE_ROOT") from exc
        if not _safe_name(relative):
            raise TreeRecoveryError("TREE_RECOVERY_INVALID_PATH")
        return relative

    def _key(self, relative: str) -> str:
        return sha256_bytes(
            (os.path.normcase(str(self.root)) + "\0" + os.path.normcase(relative)).encode("utf-8")
        )

    def _validate(self, raw: str, status: str) -> dict[str, Any]:
        try:
            record = json.loads(raw)
            auth = record["authorization"]
            if len(canonical_json_bytes(auth)) > self.max_bytes:
                raise TreeRecoveryError("TREE_RECOVERY_RECORD_TOO_LARGE")
            entries, proofs = auth["entries"], auth["proofs"]
            if (
                record["version"] != TREE_REMOVAL_SCOPE
                or record["status"] != status or status not in {"PREPARED", "PAUSED", "REMOVED"}
                or type(record["generation"]) is not int or record["generation"] < 1
                or not isinstance(record["token"], str) or len(record["token"]) != 32
                or _HEX.fullmatch(record["token"]) is None
                or auth["project_root"] != str(self.root)
                or auth["state_path"] != str(self.state.path)
                or not _safe_name(auth["relative_path"])
                or content_hash(auth) != record["authorization_sha256"]
                or auth["relative_path"] != record["relative_path"]
                or auth["root_identity"] != record["root_identity"]
                or auth["ancestors"] != record["ancestors"]
                or not isinstance(entries, dict) or len(entries) > self.max_entries
                or not isinstance(proofs, dict) or not set(proofs) <= set(entries)
                or not isinstance(auth["candidate"], dict)
                or auth["candidate"]["relative_path"] != auth["relative_path"]
                or len(auth["root_identity"]) != 2
                or not all(type(value) is int and value > 0 for value in auth["root_identity"])
            ):
                raise ValueError
            names: set[str] = set()
            for name, signature in entries.items():
                normalized = os.path.normcase(name)
                if (
                    not _safe_name(name) or normalized in names
                    or not isinstance(signature, list) or len(signature) != 6
                    or any(type(value) is not int for value in signature)
                    or signature[0] < 0 or signature[1] <= 0
                ):
                    raise ValueError
                names.add(normalized)
            ancestors = auth["ancestors"]
            if not isinstance(ancestors, list) or not ancestors:
                raise ValueError
            for ancestor in ancestors:
                if (
                    not isinstance(ancestor, list) or len(ancestor) != 5
                    or not isinstance(ancestor[0], str)
                    or any(type(value) is not int for value in ancestor[1:])
                    or not stat.S_ISDIR(ancestor[3]) or ancestor[4] & 0x400
                ):
                    raise ValueError
            for name, proof in proofs.items():
                raw_proof = base64.b64decode(proof["bytes_b64"], validate=True)
                if (
                    PurePosixPath(name).name.casefold() not in _PROOFS
                    or len(raw_proof) > 65_536
                    or len(raw_proof) != entries[name][4]
                    or sha256_bytes(raw_proof) != proof["sha256"]
                ):
                    raise ValueError
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise TreeRecoveryError("TREE_RECOVERY_RECORD_INVALID") from exc
        return record

    def _read_claim(self, connection: sqlite3.Connection, key: str) -> dict[str, Any] | None:
        row = connection.execute(
            "SELECT cursor_json,status FROM checkpoint WHERE scope_type=? AND scope_key=?",
            (TREE_REMOVAL_SCOPE, key),
        ).fetchone()
        if row is None:
            return None
        try:
            if len(str(row[0]).encode("utf-8")) > 65_536:
                raise ValueError
            record = json.loads(row[0])
            created = record["owner_create_time"]
            if (
                record["version"] != TREE_REMOVAL_SCOPE or record["status"] != row[1]
                or record["status"] not in {"PREPARED", "PAUSED", "REMOVED"}
                or record["project_root"] != str(self.root)
                or record["state_path"] != str(self.state.path)
                or not _safe_name(record["relative_path"])
                or self._key(record["relative_path"]) != key
                or type(record["generation"]) is not int or record["generation"] <= 0
                or not isinstance(record["token"], str) or len(record["token"]) != 32
                or _HEX.fullmatch(record["token"]) is None
                or type(record["owner_pid"]) is not int or not 0 < record["owner_pid"] <= 0xFFFFFFFF
                or not isinstance(created, (int, float)) or isinstance(created, bool)
        or not math.isfinite(created)
                or not isinstance(record["authorization_sha256"], str)
                or len(record["authorization_sha256"]) != 64
                or _HEX.fullmatch(record["authorization_sha256"]) is None
                or not isinstance(record["root_identity"], list)
                or len(record["root_identity"]) != 2
                or any(type(value) is not int or value <= 0 for value in record["root_identity"])
                or not isinstance(record["ancestors"], list) or not record["ancestors"]
            ):
                raise ValueError
            for ancestor in record["ancestors"]:
                if (
                    not isinstance(ancestor, list) or len(ancestor) != 5
                    or not isinstance(ancestor[0], str)
                    or any(type(value) is not int for value in ancestor[1:])
                    or not stat.S_ISDIR(ancestor[3]) or ancestor[4] & 0x400
                ):
                    raise ValueError
        except (KeyError, ValueError, TypeError) as exc:
            raise TreeRecoveryError("TREE_RECOVERY_CLAIM_INVALID") from exc
        return record

    def _read(self, connection: sqlite3.Connection, key: str) -> dict[str, Any] | None:
        record = self._read_claim(connection, key)
        if record is None or record["status"] == "REMOVED":
            return record
        row = connection.execute(
            "SELECT cursor_json FROM checkpoint WHERE scope_type=? AND scope_key=?",
            (TREE_AUTHORIZATION_SCOPE, record["authorization_sha256"]),
        ).fetchone()
        if row is None or len(str(row[0]).encode("utf-8")) > self.max_bytes:
            raise TreeRecoveryError("TREE_RECOVERY_AUTHORIZATION_MISSING_OR_TOO_LARGE")
        try:
            record["authorization"] = json.loads(row[0])
        except (ValueError, TypeError) as exc:
            raise TreeRecoveryError("TREE_RECOVERY_AUTHORIZATION_INVALID") from exc
        return self._validate(canonical_json_bytes(record).decode("utf-8"), record["status"])

    @staticmethod
    def _write_row(
        connection: sqlite3.Connection, scope: str, key: str, raw: bytes, status: str,
    ) -> None:
        connection.execute(
            "INSERT INTO checkpoint(checkpoint_id,scope_type,scope_key,cursor_json,status,"
            "object_hash,committed_at) VALUES(?,?,?,?,?,NULL,?) "
            "ON CONFLICT(scope_type,scope_key) DO UPDATE SET cursor_json=excluded.cursor_json,"
            "status=excluded.status,object_hash=NULL,committed_at=excluded.committed_at",
            (
                sha256_bytes(f"{scope}:{key}".encode()), scope, key,
                raw.decode("utf-8"), status, utc_now_text(),
            ),
        )

    def _save(
        self, connection: sqlite3.Connection, key: str, record: Mapping[str, Any], *,
        serialized_authorization: bytes | None = None, serialized_claim: bytes | None = None,
    ) -> None:
        claim = dict(record)
        auth = claim.pop("authorization", None)
        if auth is not None:
            raw_auth = (
                serialized_authorization if serialized_authorization is not None
                else canonical_json_bytes(auth)
            )
            if len(raw_auth) > self.max_bytes:
                raise TreeRecoveryError("TREE_RECOVERY_RECORD_TOO_LARGE")
            # This content-addressed authorization is immutable. Its hash includes
            # the original root, exact plan and proof bytes, not just a path.
            connection.execute(
                "INSERT INTO checkpoint(checkpoint_id,scope_type,scope_key,cursor_json,status,"
                "object_hash,committed_at) VALUES(?,?,?,?,?,NULL,?) "
                "ON CONFLICT(scope_type,scope_key) DO NOTHING",
                (
                    sha256_bytes(
                        f"{TREE_AUTHORIZATION_SCOPE}:{claim['authorization_sha256']}".encode()
                    ),
                    TREE_AUTHORIZATION_SCOPE, claim["authorization_sha256"],
                    raw_auth.decode("utf-8"), "PREPARED", utc_now_text(),
                ),
            )
        raw_claim = (
            serialized_claim if serialized_claim is not None else canonical_json_bytes(claim)
        )
        if len(raw_claim) > 65_536:
            raise TreeRecoveryError("TREE_RECOVERY_CLAIM_TOO_LARGE")
        self._write_row(connection, TREE_REMOVAL_SCOPE, key, raw_claim, str(claim["status"]))

    def record(self, path: Path) -> dict[str, Any] | None:
        key = self._key(self._relative(path))
        with closing(self.state.connect()) as connection:
            record = self._read(connection, key)
        return record if record is not None and record["status"] != "REMOVED" else None

    @staticmethod
    def check_remaining(
        record: Mapping[str, Any], snapshot: TreeSnapshot,
        ancestors: Ancestors | None = None,
    ) -> None:
        auth = record["authorization"]
        if (
            not snapshot.complete or snapshot.root_identity is None
            or tuple(auth["root_identity"]) != snapshot.root_identity
            or len(snapshot.entries) != (
                snapshot.file_count + snapshot.dir_count + snapshot.link_count
            )
        ):
            raise TreeRecoveryError("TREE_RECOVERY_ROOT_OR_INVENTORY_CHANGED")
        original = auth["entries"]
        for name, info in snapshot.entries:
            if name not in original or not _same_signature(original[name], entry_signature(info)):
                raise TreeRecoveryError("TREE_RECOVERY_NEW_OR_CHANGED_ENTRY")
        if ancestors is not None and [list(item) for item in ancestors] != auth["ancestors"]:
            raise TreeRecoveryError("TREE_RECOVERY_ANCESTOR_CHANGED")

    def recoverable(
        self, path: Path, snapshot: TreeSnapshot, *, ancestors: Ancestors | None = None,
    ) -> dict[str, Any] | None:
        record = self.record(path)
        if record is None:
            return None
        if record["status"] == "PREPARED" and not _owner_dead(record):
            raise TreeRecoveryError("TREE_RECOVERY_OWNER_ACTIVE_OR_UNKNOWN")
        self.check_remaining(record, snapshot, ancestors)
        return record

    @staticmethod
    def proof_bytes(record: Mapping[str, Any], name: str) -> bytes | None:
        proof = record["authorization"]["proofs"].get(name)
        return None if proof is None else base64.b64decode(proof["bytes_b64"], validate=True)

    def _check_overlap(
        self, connection: sqlite3.Connection, relative: str, key: str,
        root_identity: tuple[int, int], ancestors: Ancestors,
    ) -> None:
        rows = connection.execute(
            "SELECT scope_key FROM checkpoint WHERE scope_type=? AND status<>'REMOVED' LIMIT ?",
            (TREE_REMOVAL_SCOPE, self.max_entries + 1),
        ).fetchall()
        if len(rows) > self.max_entries:
            raise TreeRecoveryError("TREE_RECOVERY_CLAIM_SCAN_INCOMPLETE")
        current = Path(relative)
        ancestor_ids = {(item[1], item[2]) for item in ancestors}
        for row in rows:
            if row[0] == key:
                continue
            other = self._read_claim(connection, str(row[0]))
            if other is None:
                raise TreeRecoveryError("TREE_RECOVERY_CLAIM_CHANGED")
            other_path = Path(other["relative_path"])
            other_root = tuple(other["root_identity"])
            other_ancestors = {(item[1], item[2]) for item in other["ancestors"]}
            if (
                current.is_relative_to(other_path) or other_path.is_relative_to(current)
                or root_identity == other_root or root_identity in other_ancestors
                or other_root in ancestor_ids
            ):
                raise TreeRecoveryError("TREE_RECOVERY_OVERLAPPING_CLAIM")

    def prepare(
        self, path: Path, *, plan_id: str, candidate: Mapping[str, Any],
        snapshot: TreeSnapshot, ancestors: Ancestors, proofs: Mapping[str, bytes],
    ) -> PreparedTreeRemoval:
        relative = self._relative(path)
        if (
            not snapshot.complete or snapshot.root_identity is None
            or len(snapshot.entries) > self.max_entries
            or len(snapshot.entries) != (
                snapshot.file_count + snapshot.dir_count + snapshot.link_count
            )
            or candidate.get("relative_path") != relative
            or candidate.get("eligible") is not True
            or candidate.get("entry_type") != "TREE"
        ):
            raise TreeRecoveryError("TREE_RECOVERY_UNVERIFIED_PLAN")
        identity = process_identity(os.getpid())
        if identity.status != "ALIVE" or identity.creation_time is None:
            raise TreeRecoveryError("TREE_RECOVERY_OWNER_IDENTITY_UNKNOWN")
        entries = {name: list(entry_signature(info)) for name, info in snapshot.entries}
        if len(entries) != len(snapshot.entries):
            raise TreeRecoveryError("TREE_RECOVERY_DUPLICATE_ENTRY")
        expected_proofs = {
            name for name, info in snapshot.entries
            if PurePosixPath(name).name.casefold() in _PROOFS and stat.S_ISREG(info.st_mode)
        }
        if sum(len(raw) for raw in proofs.values()) > self.max_bytes // 2:
            raise TreeRecoveryError("TREE_RECOVERY_PROOF_BYTES_EXCEEDED")
        if set(proofs) != expected_proofs or any(
            len(raw) > 65_536 or len(raw) != entries[name][4] for name, raw in proofs.items()
        ):
            raise TreeRecoveryError("TREE_RECOVERY_PROOF_INCOMPLETE")
        key = self._key(relative)
        token = uuid4().hex
        # Load and validate the bounded immutable manifest outside the write lock.
        with closing(self.state.connect()) as connection:
            previous = self._read(connection, key)
        generation = previous["generation"] + 1 if previous else 1
        if previous and previous["status"] != "REMOVED":
            if previous["status"] == "PREPARED" and not _owner_dead(previous):
                raise TreeRecoveryError("TREE_RECOVERY_OWNER_ACTIVE_OR_UNKNOWN")
            self.check_remaining(previous, snapshot, ancestors)
            for name, raw in proofs.items():
                if self.proof_bytes(previous, name) != raw:
                    raise TreeRecoveryError("TREE_RECOVERY_PROOF_CHANGED")
            auth = previous["authorization"]
        else:
            auth = {
                "project_root": str(self.root), "state_path": str(self.state.path),
                "relative_path": relative, "plan_id": plan_id, "candidate": dict(candidate),
                "root_identity": list(snapshot.root_identity),
                "ancestors": [list(item) for item in ancestors], "entries": entries,
                "proofs": {
                    name: {
                        "bytes_b64": base64.b64encode(raw).decode("ascii"),
                        "sha256": sha256_bytes(raw),
                    }
                    for name, raw in proofs.items()
                },
            }
        record = {
            "version": TREE_REMOVAL_SCOPE, "status": "PREPARED", "token": token,
            "generation": generation, "owner_pid": os.getpid(),
            "owner_create_time": identity.creation_time,
            "project_root": str(self.root), "state_path": str(self.state.path),
            "relative_path": relative, "root_identity": list(snapshot.root_identity),
            "ancestors": [list(item) for item in ancestors],
            "attempt_plan_id": plan_id,
            "authorization": auth, "authorization_sha256": content_hash(auth),
            "prepared_at": utc_now_text(),
        }
        # Full inventory/proof validation, hashing and serialization do not hold
        # the database write lock. The final CAS below detects any supersession.
        self._validate(canonical_json_bytes(record).decode("utf-8"), "PREPARED")
        raw_auth = canonical_json_bytes(auth)
        raw_claim = canonical_json_bytes({
            key: value for key, value in record.items() if key != "authorization"
        })
        with self.state.transaction() as connection:
            self._check_overlap(connection, relative, key, snapshot.root_identity, ancestors)
            actual = self._read_claim(connection, key)
            previous_fence = None if previous is None else (
                previous["generation"], previous["token"], previous["status"]
            )
            actual_fence = None if actual is None else (
                actual["generation"], actual["token"], actual["status"]
            )
            if actual_fence != previous_fence:
                raise TreeRecoveryError("TREE_RECOVERY_CLAIM_CHANGED")
            if actual and actual["status"] == "PREPARED" and not _owner_dead(actual):
                raise TreeRecoveryError("TREE_RECOVERY_OWNER_ACTIVE_OR_UNKNOWN")
            self._save(
                connection, key, record,
                serialized_authorization=raw_auth, serialized_claim=raw_claim,
            )
        return PreparedTreeRemoval(self, key, token, generation)

    def resolve_absent(
        self, path: Path, *, plan_id: str,
        confirm_absent: Callable[[Ancestors], bool],
    ) -> bool:
        """Reconcile an already absent root; never count previous removals again.

        The callback must reopen the original parent/ancestor identities, confirm
        exact relative NAME_NOT_FOUND, and close all native handles before returning.
        """
        key = self._key(self._relative(path))
        with closing(self.state.connect()) as connection:
            previous = self._read(connection, key)
        if previous is None or previous["status"] == "REMOVED":
            return False
        if plan_id not in {
            previous["attempt_plan_id"], previous["authorization"]["plan_id"],
        }:
            raise TreeRecoveryError("TREE_RECOVERY_PLAN_MISMATCH")
        if previous["status"] == "PREPARED" and not _owner_dead(previous):
            raise TreeRecoveryError("TREE_RECOVERY_OWNER_ACTIVE_OR_UNKNOWN")
        identity = process_identity(os.getpid())
        if identity.status != "ALIVE" or identity.creation_time is None:
            raise TreeRecoveryError("TREE_RECOVERY_OWNER_IDENTITY_UNKNOWN")
        ancestors = tuple(tuple(item) for item in previous["authorization"]["ancestors"])
        with self.state.transaction() as connection:
            current = self._read_claim(connection, key)
            if current is None or (
                current["generation"], current["token"], current["status"]
            ) != (previous["generation"], previous["token"], previous["status"]):
                raise TreeRecoveryError("TREE_RECOVERY_CLAIM_CHANGED")
            if current["status"] == "PREPARED" and not _owner_dead(current):
                raise TreeRecoveryError("TREE_RECOVERY_OWNER_ACTIVE_OR_UNKNOWN")
            if not confirm_absent(ancestors):
                return False
            current.update({
                "status": "REMOVED", "generation": current["generation"] + 1,
                "token": uuid4().hex, "owner_pid": os.getpid(),
                "owner_create_time": identity.creation_time,
                "released_at": utc_now_text(), "resolved_plan_id": plan_id,
                "resolution": "ROOT_ABSENT_NO_NEW_DELETIONS",
            })
            self._save(connection, key, current)
            connection.execute(
                "DELETE FROM checkpoint WHERE scope_type=? AND scope_key=?",
                (TREE_AUTHORIZATION_SCOPE, current["authorization_sha256"]),
            )
        return True

    def _assert_current(
        self, connection: sqlite3.Connection, prepared: PreparedTreeRemoval,
    ) -> dict[str, Any]:
        record = self._read_claim(connection, prepared.scope_key)
        identity = process_identity(os.getpid())
        if (
            record is None or record["status"] != "PREPARED"
            or record["token"] != prepared.token or record["generation"] != prepared.generation
            or record["owner_pid"] != os.getpid()
            or identity.status != "ALIVE" or identity.creation_time is None
            or abs(record["owner_create_time"] - identity.creation_time) > 0.001
        ):
            raise TreeRecoveryError("TREE_RECOVERY_FENCE_LOST")
        return record
