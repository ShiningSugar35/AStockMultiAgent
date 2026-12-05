"""Windows identity-bound filesystem deletion for the existing retention service.

The caller supplies the project boundary, original inventory and mutation fence.
This module owns handles only; it does not discover candidates, grant disposal
authority, write checkpoints, retry an unknown operation, or recurse into new
entries. Other platforms must not infer this Windows guarantee.
"""
from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import MappingProxyType

MutationGuard = Callable[[Callable[[], None]], None]
AncestorIdentity = tuple[str, int, int, int, int]
_READ = 0x0001 | 0x0080 | 0x00100000
_DELETE = 0x00010000
_SHARE_ALL = 7
_REPARSE = 0x400


@cache
def windows_filename_comparator() -> Callable[[str, str], int]:
    """Use Windows ordinal Unicode casing, independent of locale and SQLite ASCII NOCASE."""
    if os.name != "nt":
        raise OSError(errno.ENOTSUP, "Windows filename comparison is unavailable")
    compare = ctypes.WinDLL("kernel32", use_last_error=True).CompareStringOrdinal
    compare.restype = ctypes.c_int
    compare.argtypes = [
        ctypes.c_wchar_p, ctypes.c_int, ctypes.c_wchar_p, ctypes.c_int, ctypes.c_int,
    ]

    def compare_names(left: str, right: str) -> int:
        if "\0" in left or "\0" in right:
            raise ValueError("A filename component cannot contain NUL")
        result = int(compare(left, -1, right, -1, 1))
        if result == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        return result - 2

    return compare_names


class MutationAbortedError(OSError):
    """Authority, callback or close uncertainty aborts the entire removal attempt."""


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint16), ("MaximumLength", ctypes.c_uint16),
        ("Buffer", ctypes.c_void_p),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_uint32), ("RootDirectory", ctypes.c_void_p),
        ("ObjectName", ctypes.POINTER(_UnicodeString)), ("Attributes", ctypes.c_uint32),
        ("SecurityDescriptor", ctypes.c_void_p), ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _StatusOrPointer(ctypes.Union):
    _fields_ = [("Status", ctypes.c_int32), ("Pointer", ctypes.c_void_p)]


class _IoStatusBlock(ctypes.Structure):
    _anonymous_ = ("value",)
    _fields_ = [("value", _StatusOrPointer), ("Information", ctypes.c_size_t)]


class _AttributeTagInfo(ctypes.Structure):
    _fields_ = [("FileAttributes", ctypes.c_uint32), ("ReparseTag", ctypes.c_uint32)]


class _DispositionInfo(ctypes.Structure):
    _fields_ = [("DeleteFile", ctypes.c_ubyte)]


def _basename(name: str) -> None:
    if (
        not name or name in {".", ".."} or any(char in name for char in "\\/:\0")
        or name.endswith((" ", "."))
    ):
        raise OSError(errno.EINVAL, "Native operation requires a single ordinary basename")


def _attributes(info: os.stat_result) -> int:
    return int(getattr(info, "st_file_attributes", 0))


def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), _attributes(info)


def _same_entry(expected: os.stat_result, actual: os.stat_result) -> bool:
    # Windows lstat adds execute bits to .exe/.bat/.cmd/.com names; fstat does not.
    return _identity(expected) == _identity(actual) and (
        stat.S_ISDIR(expected.st_mode)
        or (expected.st_size, expected.st_mtime_ns) == (actual.st_size, actual.st_mtime_ns)
    )


def _run_guarded_mutation(action: Callable[[], None], guard: MutationGuard) -> None:
    invoked = complete = False
    active = True
    thread_id = threading.get_ident()
    operation_error: BaseException | None = None

    def invoke() -> None:
        nonlocal invoked, complete, operation_error
        if not active or invoked or threading.get_ident() != thread_id:
            raise MutationAbortedError(errno.EIO, "Mutation fence must invoke once, synchronously")
        invoked = True
        try:
            action()
        except BaseException as exc:
            operation_error = exc
            raise
        complete = True

    try:
        guard(invoke)
    except BaseException as exc:
        if exc is operation_error:
            raise
        raise MutationAbortedError(errno.EIO, "Mutation fence did not commit") from exc
    finally:
        active = False
    if not complete:
        raise MutationAbortedError(errno.EIO, "Mutation fence did not complete its action")


class _Handle:
    def __init__(self, owner: _Windows, fd: int, value: int) -> None:
        self.owner = owner
        self.fd: int | None = fd
        self.original = value

    def fileno(self) -> int:
        if self.fd is None:
            raise MutationAbortedError(errno.EBADF, "Native handle is already closed")
        return self.fd

    @property
    def value(self) -> int:
        value = self.owner.msvcrt.get_osfhandle(self.fileno())
        if value != self.original:
            raise MutationAbortedError(errno.EBADF, "Owned fd changed its native handle")
        return value

    def close(self) -> None:
        if self.fd is None:
            return
        fd, self.fd = self.fd, None
        self.owner.live.pop(fd, None)
        try:
            os.close(fd)
        except OSError as exc:
            self.owner.close_errors.append(exc)
            # A failed fd close has uncertain ownership. Never retry CloseHandle.
            raise MutationAbortedError(errno.EIO, "Native fd close is unverified") from exc


class _Windows:
    def __init__(self, deadline: float | None) -> None:
        if os.name != "nt":
            raise OSError(errno.ENOTSUP, "Windows native deletion is unavailable")
        import msvcrt

        self.msvcrt = msvcrt
        self.deadline = deadline
        self.live: dict[int, _Handle] = {}
        self.close_errors: list[OSError] = []
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
        width = ctypes.sizeof(ctypes.c_void_p)
        sizes = (
            ctypes.sizeof(_UnicodeString), ctypes.sizeof(_ObjectAttributes),
            ctypes.sizeof(_IoStatusBlock), ctypes.sizeof(_DispositionInfo),
        )
        if width not in {4, 8} or sizes != ((16, 48, 16, 1) if width == 8 else (8, 24, 8, 1)):
            raise OSError(errno.ENOTSUP, "Unsupported native structure layout")
        self.create = ntdll.NtCreateFile
        self.create.restype = ctypes.c_int32
        self.create.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32, ctypes.POINTER(_ObjectAttributes),
            ctypes.POINTER(_IoStatusBlock), ctypes.POINTER(ctypes.c_int64), ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ]
        self.status_to_error = ntdll.RtlNtStatusToDosError
        self.status_to_error.restype = ctypes.c_uint32
        self.status_to_error.argtypes = [ctypes.c_int32]
        self.close_raw = kernel.CloseHandle
        self.close_raw.restype = ctypes.c_int32
        self.close_raw.argtypes = [ctypes.c_void_p]
        self.get_info = kernel.GetFileInformationByHandleEx
        self.get_info.restype = ctypes.c_int32
        self.get_info.argtypes = [
            ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32,
        ]
        self.set_info = kernel.SetFileInformationByHandle
        self.set_info.restype = ctypes.c_int32
        self.set_info.argtypes = [
            ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32,
        ]

    def tick(self) -> None:
        if self.close_errors:
            raise MutationAbortedError(errno.EIO, "A previous native close is unverified")
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise OSError(errno.ETIMEDOUT, "Native deletion deadline exhausted")

    def _discard_raw(self, value: int) -> None:
        if not self.close_raw(value):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close_errors.append(error)
            raise MutationAbortedError(errno.EIO, "Raw native close is unverified") from error

    def open(
        self, parent: _Handle | None, name: str, *, access: int = _READ,
        share: int = 3, absolute_root: bool = False,
    ) -> _Handle:
        self.tick()
        if absolute_root:
            if (
                parent is not None or len(name) != 7 or not name.startswith("\\??\\")
                or not name[4].isalpha() or name[5:] != ":\\"
            ):
                raise OSError(errno.EINVAL, "Only a local volume anchor may be absolute")
        else:
            _basename(name)
            if parent is None:
                raise OSError(errno.EINVAL, "A relative open requires a held parent")
        encoded = name.encode("utf-16-le")
        if len(encoded) > 65532:
            raise OSError(errno.ENAMETOOLONG, "Native basename is too long")
        storage = (ctypes.c_uint16 * (len(encoded) // 2 + 1))()
        ctypes.memmove(storage, encoded, len(encoded))
        string = _UnicodeString(
            len(encoded), len(encoded) + 2, ctypes.cast(storage, ctypes.c_void_p),
        )
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes), None if parent is None else parent.value,
            ctypes.pointer(string), 0x40, None, None,
        )
        iosb = _IoStatusBlock()
        iosb.Status = 0x103
        output = ctypes.c_void_p()
        status = self.create(
            ctypes.byref(output), access, ctypes.byref(attributes), ctypes.byref(iosb),
            None, 0, share, 1, 0x00200000 | 0x20, None, 0,
        )
        raw = output.value
        valid = raw is not None and raw != ctypes.c_void_p(-1).value
        if status != 0:
            if raw is not None and valid:
                self._discard_raw(raw)
            error = ctypes.WinError(self.status_to_error(status))
            error.__dict__["ntstatus"] = status & 0xFFFFFFFF
            raise error
        if raw is None or not valid:
            raise OSError(errno.EIO, "Native open succeeded without a handle")
        if iosb.Status != 0 or iosb.Information != 1:
            self._discard_raw(raw)
            raise OSError(errno.EIO, "Native open completion is unverified")
        try:
            fd = self.msvcrt.open_osfhandle(raw, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            self._discard_raw(raw)
            raise
        result = _Handle(self, fd, raw)
        self.live[fd] = result
        if os.get_inheritable(fd):
            result.close()
            raise OSError(errno.EIO, "Native fd is inheritable")
        return result

    def info(
        self, handle: _Handle, *, inventoried_leaf: os.stat_result | None = None,
    ) -> os.stat_result:
        self.tick()
        result = os.fstat(handle.fileno())
        tag = _AttributeTagInfo()
        if not self.get_info(handle.value, 9, ctypes.byref(tag), ctypes.sizeof(tag)):
            raise ctypes.WinError(ctypes.get_last_error())
        if _attributes(result) != tag.FileAttributes or result.st_ino == 0:
            raise OSError(errno.EIO, "Native file identity or attributes are unverified")
        if tag.FileAttributes & _REPARSE or tag.ReparseTag:
            if (
                inventoried_leaf is None or not stat.S_ISLNK(inventoried_leaf.st_mode)
                or not tag.FileAttributes & _REPARSE
                or tag.ReparseTag != stat.IO_REPARSE_TAG_SYMLINK
                or getattr(inventoried_leaf, "st_reparse_tag", 0) != tag.ReparseTag
            ):
                raise OSError(errno.ELOOP, "Native reparse object is protected")
            # Windows fstat reports the no-follow handle's underlying directory/file
            # mode. Only the independently queried tag identifies it as a symlink.
            directory = bool(tag.FileAttributes & stat.FILE_ATTRIBUTE_DIRECTORY)
            mode = stat.S_IFDIR if directory else stat.S_IFREG
            if (
                stat.S_IFMT(result.st_mode) != mode
                or (result.st_dev, result.st_ino, result.st_size, result.st_mtime_ns) != (
                    inventoried_leaf.st_dev, inventoried_leaf.st_ino,
                    inventoried_leaf.st_size, inventoried_leaf.st_mtime_ns,
                )
                or tag.FileAttributes != _attributes(inventoried_leaf)
            ):
                raise OSError(errno.ESTALE, "Native symlink identity or metadata changed")
            return inventoried_leaf
        if not (stat.S_ISREG(result.st_mode) or stat.S_ISDIR(result.st_mode)):
            raise OSError(errno.ENOTSUP, "Native object type is protected")
        return result

    def mark_delete(self, handle: _Handle) -> None:
        self.tick()
        disposition = _DispositionInfo(1)
        if not self.set_info(
            handle.value, 4, ctypes.byref(disposition), ctypes.sizeof(disposition),
        ):
            raise ctypes.WinError(ctypes.get_last_error())


class NativeTree:
    """Hold ordinary project/target ancestors and remove only inventoried entries.

    Internal parent components are opened relative to their held parent, checked
    against expected_entries, and retained until the operation finishes. Windows
    FILE_OPEN_REPARSE_POINT is applied to each single basename. No path unlink or
    path-based deletion fallback is provided.
    """

    def __init__(
        self, project_root: Path, path: Path, *, expected_root: tuple[int, int],
        expected_entries: Mapping[tuple[str, ...], os.stat_result],
        deadline: float | None = None,
    ) -> None:
        if (
            not project_root.is_absolute() or not path.is_absolute()
            or ".." in project_root.parts or ".." in path.parts
            or not path.is_relative_to(project_root)
        ):
            raise OSError(errno.EINVAL, "Native tree must be within its lexical project boundary")
        self.project_root = project_root
        self.path = path
        self.root_identity = expected_root
        self.expected_entries = MappingProxyType(dict(expected_entries))
        self.deadline = deadline
        self.ancestor_identities: tuple[AncestorIdentity, ...] = ()
        self._windows: _Windows | None = None
        self._ancestors: list[tuple[Path, _Handle, os.stat_result]] = []
        self._root: _Handle | None = None
        self._root_removed = False
        self._retained: dict[tuple[str, ...], _Handle] = {}
        self._consumed: set[tuple[str, ...]] = set()

    @property
    def _api(self) -> _Windows:
        if self._windows is None:
            raise MutationAbortedError(errno.EBADF, "Native tree is not open")
        return self._windows

    def __enter__(self) -> NativeTree:
        try:
            self._windows = _Windows(self.deadline)
            drive = self.path.drive
            if (
                len(drive) != 2 or drive[1] != ":"
                or not drive[0].isascii() or not drive[0].isalpha()
            ):
                raise OSError(errno.ENOTSUP, "Native deletion requires a local drive")
            current_path = Path(drive + "\\")
            current = self._api.open(None, "\\??\\" + drive + "\\", absolute_root=True)
            self._append_ancestor(current_path, current)
            for part in self.path.parts[1:]:
                current_path /= part
                access = _READ | (
                    _DELETE if current_path == self.path and self.path != self.project_root else 0
                )
                current = self._api.open(current, part, access=access)
                self._append_ancestor(current_path, current)
            self._root = current
            root_info = self._api.info(current)
            if (root_info.st_dev, root_info.st_ino) != self.root_identity:
                raise OSError(errno.ESTALE, "Native tree root identity changed")
            self.ancestor_identities = tuple(
                (str(path), info.st_dev, info.st_ino, info.st_mode, _attributes(info))
                for path, _handle, info in self._ancestors
            )
            return self
        except BaseException:
            self._close_all()
            raise

    def _append_ancestor(self, path: Path, handle: _Handle) -> None:
        info = self._api.info(handle)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTDIR, "Native ancestor is not a directory")
        self._ancestors.append((path, handle, info))

    def _close_all(self) -> OSError | None:
        first_error: OSError | None = None
        if self._windows is not None:
            for handle in reversed(list(self._windows.live.values())):
                try:
                    handle.close()
                except OSError as exc:
                    first_error = first_error or exc
            if self._windows.close_errors:
                first_error = first_error or MutationAbortedError(
                    errno.EIO, "Native handle closure is unverified",
                )
        return first_error

    def __exit__(self, _kind: object, error: BaseException | None, _trace: object) -> None:
        close_error = self._close_all()
        if close_error is not None:
            if error is not None:
                error.add_note(str(close_error))
            else:
                raise close_error

    def _check_guards(self) -> None:
        for _path, handle, expected in self._ancestors:
            if self._root_removed and handle is self._root:
                continue
            actual = self._api.info(handle)
            if _identity(actual) != _identity(expected) or not stat.S_ISDIR(actual.st_mode):
                raise OSError(errno.ESTALE, "Native ancestor identity or attributes changed")

    def _key(self, parts: tuple[str, ...]) -> tuple[str, ...]:
        if parts in self._consumed:
            raise OSError(errno.ENOENT, "Native entry was already consumed")
        for part in parts:
            _basename(part)
        if parts and parts not in self.expected_entries:
            raise OSError(errno.EINVAL, "Native entry was not in the original inventory")
        return parts

    def _expected(self, parts: tuple[str, ...], expected: os.stat_result) -> None:
        original = self.expected_entries.get(parts)
        if parts and (original is None or not _same_entry(original, expected)):
            raise OSError(errno.ESTALE, "Native expected entry differs from the original inventory")
        if not parts and (expected.st_dev, expected.st_ino) != self.root_identity:
            raise OSError(errno.ESTALE, "Native expected root identity differs")

    @contextmanager
    def _parent(self, parts: tuple[str, ...]) -> Iterator[tuple[_Handle, list[_Handle]]]:
        self._check_guards()
        if self._root is None or self._root_removed:
            raise OSError(errno.ENOENT, "Native tree root was removed")
        parent = self._root
        opened: list[_Handle] = []
        try:
            for index, name in enumerate(parts[:-1], 1):
                expected = self.expected_entries.get(parts[:index])
                if (
                    expected is None or not stat.S_ISDIR(expected.st_mode)
                    or _attributes(expected) & _REPARSE
                ):
                    raise OSError(
                        errno.ELOOP, "Native parent is not an original ordinary directory",
                    )
                child = self._api.open(parent, name)
                opened.append(child)
                actual = self._api.info(child)
                if not _same_entry(expected, actual):
                    raise OSError(errno.ESTALE, "Native internal parent identity changed")
                parent = child
            yield parent, opened
        finally:
            first_error = None
            for handle in reversed(opened):
                try:
                    handle.close()
                except OSError as exc:
                    first_error = first_error or exc
            if first_error is not None:
                raise first_error

    @contextmanager
    def _target(
        self, parts: tuple[str, ...], expected: os.stat_result, *, delete: bool,
        retain: bool = False,
    ) -> Iterator[tuple[_Handle, _Handle, list[_Handle]]]:
        self._key(parts)
        self._expected(parts, expected)
        if not parts:
            self._check_guards()
            if self._root is None or len(self._ancestors) < 2 or self._root_removed:
                raise OSError(errno.ENOENT, "Native tree root is unavailable")
            yield self._root, self._ancestors[-2][1], []
            return
        with self._parent(parts) as (parent, parents):
            target = self._retained.get(parts)
            if target is None:
                target = self._api.open(
                    parent, parts[-1], access=_READ | (_DELETE if delete or retain else 0),
                    share=3 if stat.S_ISDIR(expected.st_mode) else (
                        1 if delete or retain else _SHARE_ALL
                    ),
                )
            try:
                if not _same_entry(expected, self._api.info(
                    target, inventoried_leaf=self.expected_entries.get(parts),
                )):
                    raise OSError(errno.ESTALE, "Native target identity or metadata changed")
                if retain:
                    self._retained[parts] = target
                yield target, parent, parents
            finally:
                if parts not in self._retained:
                    target.close()

    def stat(self, parts: tuple[str, ...]) -> os.stat_result:
        expected = self.expected_entries.get(parts)
        if not parts:
            self._check_guards()
            if self._root is None:
                raise OSError(errno.ENOENT, "Native tree root is unavailable")
            return self._api.info(self._root)
        if expected is None:
            raise OSError(errno.EINVAL, "Native entry was not in the original inventory")
        with self._target(parts, expected, delete=False) as (target, _parent, _parents):
            return self._api.info(target, inventoried_leaf=expected)

    def read_bytes(
        self, parts: tuple[str, ...], expected: os.stat_result, *, max_bytes: int,
    ) -> bytes:
        if (
            not parts or not stat.S_ISREG(expected.st_mode)
            or not 0 <= expected.st_size <= max_bytes
        ):
            raise OSError(errno.EFBIG, "Native proof read exceeds its ordinary-file bound")
        with self._target(parts, expected, delete=True, retain=True) as (target, _parent, _parents):
            before = self._api.info(target)
            os.lseek(target.fileno(), 0, os.SEEK_SET)
            chunks: list[bytes] = []
            total = 0
            while total <= expected.st_size:
                self._api.tick()
                chunk = os.read(target.fileno(), min(65536, expected.st_size - total + 1))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            after = self._api.info(target)
            if total != expected.st_size or not _same_entry(before, after):
                raise OSError(errno.ESTALE, "Native proof changed during its bounded read")
            return b"".join(chunks)

    def _check_parents(self, parts: tuple[str, ...], parents: list[_Handle]) -> None:
        self._check_guards()
        for index, handle in enumerate(parents, 1):
            if not _same_entry(self.expected_entries[parts[:index]], self._api.info(handle)):
                raise OSError(errno.ESTALE, "Native internal parent changed before deletion")

    def _name_absent(self, parent: _Handle, name: str) -> bool:
        try:
            handle = self._api.open(
                parent, name, access=0x0080 | 0x00100000, share=_SHARE_ALL,
            )
        except OSError as exc:
            if getattr(exc, "ntstatus", None) == 0xC0000034 and getattr(exc, "winerror", None) == 2:
                return True
            raise
        try:
            self._api.info(handle)
        finally:
            handle.close()
        return False

    def confirm_absent(self, parts: tuple[str, ...]) -> bool:
        """Observe exact absence through retained ancestry, without a new root/proof."""
        if not parts:
            raise OSError(errno.EINVAL, "Absence requires a relative final basename")
        for part in parts:
            _basename(part)
        with self._parent(parts) as (parent, parents):
            self._check_parents(parts, parents)
            result = self._name_absent(parent, parts[-1])
            self._check_parents(parts, parents)
            return result

    def _hash_handle(self, target: _Handle, expected: os.stat_result) -> str:
        before = self._api.info(target)
        if not stat.S_ISREG(before.st_mode) or not _same_entry(expected, before):
            raise OSError(errno.ESTALE, "Native hash target differs from its inventory")
        os.lseek(target.fileno(), 0, os.SEEK_SET)
        digest = hashlib.sha256()
        remaining = expected.st_size
        while remaining >= 0:
            self._api.tick()
            chunk = os.read(target.fileno(), min(65536, remaining + 1))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
        if remaining != 0 or not _same_entry(before, self._api.info(target)):
            raise OSError(errno.ESTALE, "Native hash target changed during its read")
        return digest.hexdigest()

    def hash_file(self, parts: tuple[str, ...], expected: os.stat_result) -> str:
        """Hash outside the write transaction; retain this DELETE fd until remove/exit."""
        if not parts or not stat.S_ISREG(expected.st_mode):
            raise OSError(errno.EINVAL, "Only ordinary file entries can be hashed")
        with self._target(parts, expected, delete=True, retain=True) as (target, _parent, _parents):
            return self._hash_handle(target, expected)

    def remove(
        self, parts: tuple[str, ...], expected: os.stat_result, *,
        mutation_guard: MutationGuard, expected_sha256: str | None = None,
    ) -> None:
        if not parts and self.path == self.project_root:
            raise OSError(errno.EPERM, "The project anchor itself is never removable")
        with self._target(parts, expected, delete=True) as (target, parent, parents):
            if (
                expected_sha256 is not None
                and self._hash_handle(target, expected) != expected_sha256
            ):
                raise OSError(errno.ESTALE, "Native removal SHA differs")

            def action() -> None:
                self._check_parents(parts, parents)
                if not _same_entry(expected, self._api.info(
                    target, inventoried_leaf=self.expected_entries.get(parts),
                )):
                    raise OSError(errno.ESTALE, "Native target changed before deletion")
                self._api.mark_delete(target)
                target.close()
                self._retained.pop(parts, None)
                self._consumed.add(parts)
                if not parts:
                    self._root_removed = True
                self._check_parents(parts, parents)
                if not self._name_absent(parent, parts[-1] if parts else self.path.name):
                    raise OSError(
                        errno.EEXIST, "Native basename remains after disposition and close",
                    )
                self._check_parents(parts, parents)

            _run_guarded_mutation(action, mutation_guard)


__all__ = ["AncestorIdentity", "MutationAbortedError", "MutationGuard", "NativeTree"]
