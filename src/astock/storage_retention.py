"""Filesystem helpers for bounded storage-retention tree cleanup."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import stat
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from heapq import nsmallest
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Literal

from astock.core.native_files import (
    MutationAbortedError,
    MutationGuard,
    NativeTree,
    _run_guarded_mutation,
)


@dataclass(frozen=True, slots=True)
class TreeSnapshot:
    byte_size: int
    file_count: int
    dir_count: int
    latest_mtime_ns: int
    fingerprint: str = ""
    complete: bool = True
    link_count: int = 0
    owner_files: tuple[Path, ...] = ()
    contains_control_state: bool = False
    contains_workspace_control: bool = False
    root_identity: tuple[int, int] | None = None
    contains_runtime_storage: bool = False
    entries: tuple[tuple[str, os.stat_result], ...] = ()
    root_mtime_ns: int | None = None


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    """A PID alone is not proof that the original owner is still alive."""

    status: Literal["ALIVE", "DEAD", "UNKNOWN"]
    creation_time: float | None = None


def process_identity(pid: int) -> ProcessIdentity:
    """Read process creation time without dependencies; access failures stay unknown."""

    if not isinstance(pid, int) or isinstance(pid, bool) or not 0 < pid <= 0xFFFFFFFF:
        return ProcessIdentity("UNKNOWN")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.GetProcessTimes.argtypes = [
            wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4,
        ]
        kernel.GetProcessTimes.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ProcessIdentity("DEAD" if ctypes.get_last_error() == 87 else "UNKNOWN")
        try:
            exit_code = wintypes.DWORD()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return ProcessIdentity("UNKNOWN")
            if exit_code.value != 259:
                return ProcessIdentity("DEAD")
            created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(
                handle, ctypes.byref(created), ctypes.byref(exited),
                ctypes.byref(system), ctypes.byref(user),
            ):
                return ProcessIdentity("UNKNOWN")
            ticks = (created.dwHighDateTime << 32) | created.dwLowDateTime
            return ProcessIdentity("ALIVE", ticks / 10_000_000 - 11_644_473_600)
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return ProcessIdentity("DEAD")
    except (PermissionError, OSError, OverflowError):
        return ProcessIdentity("UNKNOWN")
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        start_ticks = int(raw.rsplit(")", 1)[1].split()[19])
        boot = next(
            int(line.split()[1])
            for line in Path("/proc/stat").read_text(encoding="ascii").splitlines()
            if line.startswith("btime ")
        )
        return ProcessIdentity("ALIVE", boot + start_ticks / os.sysconf("SC_CLK_TCK"))
    except (OSError, ValueError, IndexError, StopIteration):
        return ProcessIdentity("UNKNOWN")


def path_has_redirect(root: Path, path: Path) -> bool:
    """Reject redirects at every lexical component before resolving the candidate."""

    try:
        relative = path.absolute().relative_to(root.absolute())
        if ".." in relative.parts:
            return True
        current = root
        for part in ("", *relative.parts):
            current = current / part
            if current.is_symlink() or current.is_junction():
                return True
        return False
    except (OSError, ValueError):
        return True


def _inventory_entry_stat(path: str, cached: os.stat_result) -> os.stat_result:
    """Use real Windows file IDs only when verifying a deletion."""
    if os.name != "nt":
        return cached
    actual = Path(path).lstat()
    plain_directory = (
        stat.S_ISDIR(actual.st_mode) and stat.S_ISDIR(cached.st_mode)
        and not (
            (actual.st_file_attributes | cached.st_file_attributes)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
    )
    # Windows enumeration does not define a directory's byte size. Its handle
    # query may report directory allocation even while enumeration reports zero.
    # Path-based Windows stat synthesizes execute bits from these filename
    # extensions. Directory enumeration reports the same file without those bits.
    actual_mode, cached_mode = actual.st_mode, cached.st_mode
    if stat.S_ISREG(actual_mode) and path.lower().endswith((".exe", ".bat", ".cmd", ".com")):
        actual_mode &= ~0o111
        cached_mode &= ~0o111
    if (
        (actual_mode, actual.st_mtime_ns, actual.st_file_attributes)
        != (cached_mode, cached.st_mtime_ns, cached.st_file_attributes)
        or (not plain_directory and actual.st_size != cached.st_size)
    ):
        raise OSError("filesystem entry changed during inventory")
    return actual


def snapshot_tree(
    root: Path, *, max_entries: int = 100_000, capture_entries: bool = False,
) -> TreeSnapshot:
    """Measure an owned tree without following redirects; incomplete scans cannot delete."""

    if root.is_symlink() or root.is_junction():
        return TreeSnapshot(0, 0, 0, 0, complete=False, link_count=1)
    if not root.exists():
        return TreeSnapshot(0, 0, 0, 0)
    byte_size = file_count = dir_count = latest_mtime_ns = visited = links = 0
    complete = True
    owner_files: list[Path] = []
    inventory: list[tuple[str, os.stat_result]] = []
    contains_control_state = False
    contains_workspace_control = False
    contains_runtime_storage = False
    root_identity = None
    root_mtime_ns = None
    digest = hashlib.sha256()
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            current_stat = current.lstat()
            if current == root and current_stat.st_ino:
                root_identity = (current_stat.st_dev, current_stat.st_ino)
                root_mtime_ns = current_stat.st_mtime_ns
            latest_mtime_ns = max(latest_mtime_ns, current_stat.st_mtime_ns)
        except OSError:
            complete = False
            continue
        if current.is_symlink() or current.is_junction():
            complete = False
            continue
        try:
            with os.scandir(current) as entries:
                remaining = max(0, max_entries - visited)
                children = list(islice(entries, remaining + 1))
                truncated = len(children) > remaining
                if truncated:
                    children.pop()
                    complete = False
                else:
                    children.sort(key=lambda entry: entry.name)
                visited += len(children)
                for entry in children:
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                        identity_stat = (
                            _inventory_entry_stat(entry.path, entry_stat)
                            if capture_entries else None
                        )
                    except OSError:
                        complete = False
                        continue
                    latest_mtime_ns = max(latest_mtime_ns, entry_stat.st_mtime_ns)
                    relative = Path(entry.path).relative_to(root).as_posix()
                    if identity_stat is not None:
                        inventory.append((relative, identity_stat))
                    digest.update(json.dumps((
                        relative,
                        entry_stat.st_size, entry_stat.st_mtime_ns,
                        entry_stat.st_mode, entry_stat.st_ino,
                    ), ensure_ascii=True, separators=(",", ":")).encode("ascii"))
                    name = entry.name.casefold()
                    if name == "owner.json":
                        owner_files.append(Path(entry.path))
                    if name in {".git", ".venv", ".agents", ".codex", ".ai-bridge", "user_state"}:
                        contains_workspace_control = True
                    runtime_storage = (
                        name in {"objects", "manifests"} and current.name.casefold() == "runtime"
                    ) or (
                        name == "parquet" and current.name.casefold() == "data"
                        and current.parent.name.casefold() == "runtime"
                    )
                    contains_runtime_storage |= runtime_storage
                    if runtime_storage or name in {
                        "state.sqlite", "state.sqlite-wal", "state.sqlite-shm",
                    }:
                        contains_control_state = True
                    if stat.S_ISLNK(entry_stat.st_mode) or (
                        getattr(entry_stat, "st_file_attributes", 0) & 0x400
                    ):
                        links += 1
                    elif entry.is_dir(follow_symlinks=False):
                        dir_count += 1
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        file_count += 1
                        byte_size += entry_stat.st_size
                if truncated:
                    stack.clear()
        except OSError:
            complete = False
    return TreeSnapshot(
        byte_size, file_count, dir_count, latest_mtime_ns,
        digest.hexdigest(), complete, links, tuple(owner_files), contains_control_state,
        contains_workspace_control, root_identity, contains_runtime_storage, tuple(inventory),
        root_mtime_ns,
    )


@dataclass(frozen=True, slots=True)
class FileScanBatch:
    rows: list[tuple[Path, os.stat_result]]
    next_after: str | None = None
    incomplete: bool = False


def _cursor_parts(after: str | None) -> tuple[str, ...]:
    if after is None:
        return ()
    path = PurePosixPath(after)
    if (
        not path.parts or path.is_absolute() or ".." in path.parts
        or path.as_posix() != after or "\\" in after or ":" in after
    ):
        raise ValueError("file scan cursor must be a canonical relative path")
    return path.parts


def _scan_directory_entries(
    root: Path, after: tuple[str, ...], limit: int,
) -> Iterator[tuple[tuple[str, ...], Path, os.stat_result | None]]:
    """Ordered depth-first scan, pruning already visited siblings and subtrees."""
    def children(directory: Path, prefix: tuple[str, ...]) -> list[os.DirEntry[str]]:
        # Retain only one bounded page of names in each directory. Enumeration
        # itself may still inspect the names in a wide directory.
        threshold = after[len(prefix)] if after[:len(prefix)] == prefix and (
            len(after) > len(prefix)
        ) else ""
        with os.scandir(directory) as entries:
            return nsmallest(
                limit + 2, (entry for entry in entries if entry.name >= threshold),
                key=lambda entry: entry.name,
            )

    pending: list[tuple[tuple[str, ...], Iterator[os.DirEntry[str]]]] = []
    try:
        pending.append(((), iter(children(root, ()))))
    except OSError:
        yield (), root, None
    while pending:
        prefix, entries = pending[-1]
        entry = next(entries, None)
        if entry is None:
            pending.pop()
            continue
        key = (*prefix, entry.name)
        path = Path(entry.path)
        ancestor = after[:len(key)] == key
        if key <= after and not ancestor:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            yield key, path, None
            continue
        redirected = stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )
        if redirected:
            yield key, path, None
            continue
        if key > after:
            yield key, path, info
        if stat.S_ISDIR(info.st_mode):
            try:
                if path.is_symlink() or path.is_junction():
                    raise OSError("directory redirected during scan")
                pending.append((key, iter(children(path, key))))
            except OSError:
                yield key, path, None


def scan_file_batch(root: Path, limit: int, *, after: str | None = None) -> FileScanBatch:
    """Bound new entry visits, not only regular files; resume even after deletions.

    A cursor describes an ordered namespace, not a consistent filesystem snapshot.
    New entries behind it are discovered on a later fresh scan.
    """
    if limit < 1:
        raise ValueError("file scan limit must be positive")
    cursor = _cursor_parts(after)
    try:
        info = root.lstat()
    except FileNotFoundError:
        return FileScanBatch([])
    except OSError:
        return FileScanBatch([], incomplete=True)
    if not stat.S_ISDIR(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return FileScanBatch([], incomplete=True)
    rows: list[tuple[Path, os.stat_result]] = []
    visited = 0
    last = cursor
    incomplete = False
    for key, path, info in _scan_directory_entries(root, cursor, limit):
        if key <= last:
            incomplete |= info is None
            continue
        if visited >= limit:
            return FileScanBatch(rows, "/".join(last), incomplete)
        visited += 1
        last = key
        if info is None:
            incomplete = True
        elif stat.S_ISREG(info.st_mode):
            try:
                rows.append((path, _inventory_entry_stat(str(path), info)))
            except OSError:
                incomplete = True
    return FileScanBatch(rows, incomplete=incomplete)


def iter_matching_tree_roots(root: Path, patterns: list[str], *, max_depth: int) -> list[Path]:
    """Return non-overlapping matching directory roots, stopping descent at a match."""

    if not root.exists() or root.is_symlink() or root.is_junction():
        return []
    normalized = [pattern.casefold() for pattern in patterns]
    matches: list[Path] = []
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        if depth >= max_depth:
            continue
        try:
            children = [
                item
                for item in current.iterdir()
                if item.is_dir() and not item.is_symlink() and not item.is_junction()
            ]
        except OSError:
            continue
        for child in children:
            name = child.name.casefold()
            if any(fnmatch.fnmatchcase(name, pattern) for pattern in normalized):
                matches.append(child)
                continue
            stack.append((child, depth + 1))
    return sorted(matches, key=lambda item: item.as_posix().casefold())


def active_linked_worktree_roots(project_root: Path) -> set[Path]:
    """Read Git's registry completely; an unreadable registry is never an empty one."""

    metadata_root = project_root / ".git" / "worktrees"
    if path_has_redirect(project_root, metadata_root):
        raise ValueError("Git worktree inventory is incomplete")
    try:
        mode = metadata_root.stat().st_mode
    except FileNotFoundError:
        return set()
    except OSError as exc:
        raise ValueError("Git worktree inventory is incomplete") from exc
    if not stat.S_ISDIR(mode):
        raise ValueError("Git worktree inventory is incomplete")
    roots: set[Path] = set()
    try:
        metadata_dirs = list(metadata_root.iterdir())
        for metadata in metadata_dirs:
            gitdir_file = metadata / "gitdir"
            if path_has_redirect(project_root, gitdir_file):
                raise ValueError("Git worktree inventory is incomplete")
            raw = gitdir_file.read_text(encoding="utf-8").strip()
            if not raw:
                raise ValueError("Git worktree inventory is incomplete")
            gitdir = Path(raw)
            if not gitdir.is_absolute():
                gitdir = metadata / gitdir
            roots.add(gitdir.resolve().parent)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("Git worktree inventory is incomplete") from exc
    return roots


def _same_entry(original: os.stat_result, current: os.stat_result) -> bool:
    if (original.st_dev, original.st_ino, original.st_mode) != (
        current.st_dev, current.st_ino, current.st_mode,
    ):
        return False
    if getattr(original, "st_file_attributes", 0) != getattr(current, "st_file_attributes", 0):
        return False
    if stat.S_ISDIR(original.st_mode):
        # Removing children legitimately changes directory metadata.
        return True
    return (original.st_size, original.st_mtime_ns) == (
        current.st_size, current.st_mtime_ns,
    )


def observed_tree_removal(
    root: Path, before: TreeSnapshot, *, allowed_names: frozenset[str] | None = None,
) -> tuple[int, int, int] | None:
    """Measure absent original entries after a partial removal of the same owned tree."""
    after = snapshot_tree(root, capture_entries=True)
    if not after.complete or after.root_identity != before.root_identity:
        return None
    old = dict(before.entries)
    for name, info in after.entries:
        if name not in old or not _same_entry(old[name], info):
            return None
    removed = set(old) - {name for name, _ in after.entries}
    if allowed_names is not None and not removed <= allowed_names:
        return None
    files = dirs = byte_size = 0
    for name in removed:
        info = old[name]
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            continue
        if stat.S_ISREG(info.st_mode):
            files += 1
            byte_size += info.st_size
        elif stat.S_ISDIR(info.st_mode):
            dirs += 1
    return files, dirs, byte_size


_DISPOSAL_RECEIPTS = frozenset({".cleanup-ready", "owner.json", "result.json"})


@dataclass(frozen=True, slots=True)
class TreeFileBatch:
    """A bounded selection from an already verified disposable scratch tree."""

    names: tuple[str, ...]
    byte_size: int
    fingerprint: str


def _database_family_name(name: str) -> bool:
    return name.casefold().endswith(
        (".db", ".sqlite", ".sqlite3", "-wal", "-shm", "-journal")
    )


def select_tree_file_batch(before: TreeSnapshot, max_bytes: int) -> TreeFileBatch | None:
    """Choose ordinary independent payload files; never split database families or receipts."""
    if max_bytes <= 0 or not before.complete or before.root_identity is None:
        return None
    if before.contains_control_state or before.contains_workspace_control or any(
        _database_family_name(PurePosixPath(name).name) for name, _ in before.entries
    ):
        return None
    selected: list[str] = []
    used = 0
    digest = hashlib.sha256()
    for name, info in sorted(before.entries, key=lambda entry: entry[0]):
        if (
            PurePosixPath(name).name.casefold() in _DISPOSAL_RECEIPTS
            or not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not 0 < info.st_size <= max_bytes - used
        ):
            continue
        selected.append(name)
        used += info.st_size
        digest.update(json.dumps((
            name, info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns,
        ), ensure_ascii=True, separators=(",", ":")).encode("ascii"))
        if used == max_bytes:
            break
    if not selected:
        return None
    return TreeFileBatch(tuple(selected), used, digest.hexdigest())


def _ordinary_directory(info: os.stat_result) -> bool:
    return stat.S_ISDIR(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _verified_tree_entry(
    root: Path, before: TreeSnapshot, entries: dict[tuple[str, ...], os.stat_result],
    key: tuple[str, ...], *, native_tree: NativeTree | None = None,
) -> tuple[Path, os.stat_result]:
    """Check only the target and its recorded ancestors, never follow a new redirect."""
    if native_tree is not None:
        if root.absolute() != native_tree.path or before.root_identity != native_tree.root_identity:
            raise OSError("native tree differs from the verified snapshot")
        return root.joinpath(*key), native_tree.stat(key)
    current = root
    info = current.lstat()
    if (info.st_dev, info.st_ino) != before.root_identity or not _ordinary_directory(info):
        raise OSError("verified tree root changed")
    for depth, name in enumerate(key, 1):
        current /= name
        info = current.lstat()
        if not _same_entry(entries[key[:depth]], info):
            raise OSError("verified tree entry changed")
        if depth < len(key) and not _ordinary_directory(info):
            raise OSError("verified tree ancestor changed")
    return current, info


def _remove_verified_leaf(path: Path, info: os.stat_result) -> None:
    if stat.S_ISLNK(info.st_mode):
        path.unlink()
    elif getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        if not path.is_junction():
            raise PermissionError("unrecognized filesystem redirect")
        path.rmdir()
    elif stat.S_ISREG(info.st_mode):
        path.unlink()
    else:
        raise PermissionError("unrecognized filesystem entry")


def _delete_verified_tree_leaf(
    path: Path, info: os.stat_result, key: tuple[str, ...], *,
    native_tree: NativeTree | None, mutation_guard: MutationGuard,
) -> None:
    if native_tree is not None:
        native_tree.remove(key, info, mutation_guard=mutation_guard)
    else:
        _run_guarded_mutation(lambda: _remove_verified_leaf(path, info), mutation_guard)


def _remove_tree_directory(
    root: Path, before: TreeSnapshot, entries: dict[tuple[str, ...], os.stat_result],
    key: tuple[str, ...], proofs: list[tuple[str, ...]], *,
    native_tree: NativeTree | None, mutation_guard: MutationGuard,
) -> None:
    path, _ = _verified_tree_entry(root, before, entries, key, native_tree=native_tree)
    if proofs:
        # Keep the authority for a later retry if any payload or new entry remains.
        with os.scandir(path) as scanned:
            remaining = {entry.name for entry in islice(scanned, len(proofs) + 1)}
        if remaining != {proof[-1] for proof in proofs}:
            raise OSError("verified tree has unexpected remaining entries")
        for proof in sorted(proofs, key=lambda item: item[-1].casefold() == ".cleanup-ready"):
            child, info = _verified_tree_entry(
                root, before, entries, proof, native_tree=native_tree,
            )
            _delete_verified_tree_leaf(
                child, info, proof, native_tree=native_tree, mutation_guard=mutation_guard,
            )
    path, info = _verified_tree_entry(root, before, entries, key, native_tree=native_tree)
    # An ordinary directory disposition/rmdir cannot absorb an unobserved child.
    if native_tree is not None:
        native_tree.remove(key, info, mutation_guard=mutation_guard)
    else:
        _run_guarded_mutation(path.rmdir, mutation_guard)


def _batch_path_components(batch: TreeFileBatch) -> set[tuple[str, ...]]:
    selected: set[tuple[str, ...]] = set()
    for name in batch.names:
        parts = PurePosixPath(name).parts
        selected.update(parts[:depth] for depth in range(1, len(parts) + 1))
    return selected


def remove_tree(
    path: Path, before: TreeSnapshot, *, file_batch: TreeFileBatch | None = None,
    native_tree: NativeTree | None = None, mutation_guard: MutationGuard | None = None,
) -> None:
    """Delete original entries in postorder; a payload batch keeps proofs/directories.

    Windows always uses identity-bound native deletion, with no path-unlink fallback.
    Other platforms retain their existing checked-path semantics, not the Windows
    same-handle guarantee. A locked/changed branch preserves its proofs and does not
    stop unrelated branches; authority or close uncertainty aborts the entire attempt.
    Final proof loss/rmdir recovery belongs to the caller's durable checkpoint.
    """
    if not before.complete or before.root_identity is None or before.root_mtime_ns is None:
        raise OSError("verified tree inventory is incomplete")
    entries = {PurePosixPath(name).parts: info for name, info in before.entries}
    guard: MutationGuard = mutation_guard or (lambda action: action())
    if native_tree is None and os.name == "nt":
        absolute = path.absolute()
        with NativeTree(
            absolute.parent, absolute, expected_root=before.root_identity,
            expected_entries=entries,
        ) as opened_tree:
            remove_tree(
                path, before, file_batch=file_batch, native_tree=opened_tree,
                mutation_guard=guard,
            )
        return
    selected_paths = (
        _batch_path_components(file_batch) if file_batch is not None else None
    )
    children: dict[tuple[str, ...], list[tuple[str, ...]]] = defaultdict(list)
    proofs: dict[tuple[str, ...], list[tuple[str, ...]]] = defaultdict(list)
    for key, info in entries.items():
        if key[-1].casefold() in _DISPOSAL_RECEIPTS and not _ordinary_directory(info):
            proofs[key[:-1]].append(key)
        elif selected_paths is None or key in selected_paths:
            children[key[:-1]].append(key)

    first_failure: OSError | None = None
    failed: set[tuple[str, ...]] = set()
    stack: list[tuple[tuple[str, ...], bool]] = [((), False)]
    while stack:
        key, closing = stack.pop()
        try:
            if closing:
                if key not in failed:
                    if file_batch is None:
                        _remove_tree_directory(
                            path, before, entries, key, proofs[key],
                            native_tree=native_tree, mutation_guard=guard,
                        )
                else:
                    failed.add(key[:-1])
                continue
            child, info = _verified_tree_entry(
                path, before, entries, key, native_tree=native_tree,
            )
            if not _ordinary_directory(info):
                _delete_verified_tree_leaf(
                    child, info, key, native_tree=native_tree, mutation_guard=guard,
                )
                continue
            expected_mtime = entries[key].st_mtime_ns if key else before.root_mtime_ns
            if info.st_mtime_ns != expected_mtime:
                raise OSError("verified directory changed before removal")
            for proof in proofs[key]:
                _verified_tree_entry(path, before, entries, proof, native_tree=native_tree)
            stack.append((key, True))
            stack.extend((item, False) for item in reversed(children[key]))
        except MutationAbortedError:
            raise
        except OSError as exc:
            if first_failure is None:
                first_failure = exc
            failed.add(key[:-1])
    if first_failure is not None:
        raise first_failure


__all__ = [
    "ProcessIdentity",
    "TreeSnapshot",
    "active_linked_worktree_roots",
    "iter_matching_tree_roots",
    "path_has_redirect",
    "observed_tree_removal",
    "process_identity",
    "select_tree_file_batch",
    "remove_tree",
    "snapshot_tree",
]
