"""Immutable SHA-256 content-addressed object storage."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from astock.core.atomic import atomic_create_bytes
from astock.core.errors import FailureClass, StorageError
from astock.core.hashing import canonical_json_bytes, sha256_bytes
from astock.core.object_lifecycle import ObjectClaim, ObjectLifecycle

if TYPE_CHECKING:
    from astock.core.state import StateStore


@dataclass(frozen=True, slots=True)
class ObjectRef:
    sha256: str
    byte_size: int
    path: Path
    publication_claim: ObjectClaim | None = None


class ObjectStore:
    def __init__(self, root: Path, *, state: StateStore | None = None) -> None:
        self.root = root.resolve()
        self.state: StateStore | None = None
        if state is not None:
            self.bind_state(state)

    def bind_state(self, state: StateStore) -> ObjectStore:
        """Bind an explicit database without creating or migrating anything."""
        if self.state is not None and self.state.path != state.path:
            raise ValueError("ObjectStore is already bound to a different database")
        if self.state is None or not self.state.read_only:
            self.state = state
        return self

    def path_for(self, sha256: str) -> Path:
        if len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        return self.root / sha256[:2] / sha256[2:4] / sha256

    def put_bytes(self, data: bytes) -> ObjectRef:
        if self.state is not None and self.state.read_only:
            raise PermissionError("READ_ONLY_STATE")
        digest = sha256_bytes(data)
        path = self.path_for(digest)
        lifecycle = None if self.state is None else ObjectLifecycle(self.state, self.root)
        claim = (
            lifecycle.claim_publication(digest)
            if lifecycle is not None and lifecycle.enabled() else None
        )
        try:
            if not path.exists():
                atomic_create_bytes(path, data)
            with path.open("rb") as handle:
                before = os.fstat(handle.fileno())
                stored = handle.read()
                after = os.fstat(handle.fileno())
                fingerprint = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                if (
                    not stat.S_ISREG(after.st_mode)
                    or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                    != fingerprint
                    or len(stored) != after.st_size
                    or sha256_bytes(stored) != digest
                ):
                    raise StorageError(
                        f"Object hash or identity mismatch at {path}",
                        failure_class=FailureClass.STORAGE,
                        details={"expected": digest, "path": str(path)},
                    )
                if lifecycle is not None and claim is not None:
                    lifecycle.mark_verified(claim, fingerprint)
            return ObjectRef(digest, len(stored), path, claim)
        except BaseException:
            if lifecycle is not None and claim is not None:
                lifecycle.release_publication(claim)
            raise

    def put_json(self, value: object) -> ObjectRef:
        return self.put_bytes(canonical_json_bytes(value))

    def get_bytes(self, sha256: str) -> bytes:
        path = self.path_for(sha256)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise StorageError(
                f"Object not found: {sha256}",
                failure_class=FailureClass.STORAGE,
                details={"path": str(path)},
            ) from exc
        if sha256_bytes(data) != sha256:
            raise StorageError(
                f"Object verification failed: {sha256}",
                failure_class=FailureClass.STORAGE,
                details={"path": str(path)},
            )
        return data

    def verify(self, sha256: str) -> bool:
        try:
            self.get_bytes(sha256)
        except StorageError:
            return False
        return True
