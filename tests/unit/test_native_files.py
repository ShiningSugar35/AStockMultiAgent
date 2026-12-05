"""Identity and fencing regressions for the production native deletion primitive."""
from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
import struct
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from astock.core import native_files
from astock.core.native_files import MutationAbortedError, NativeTree
from astock.storage_retention import (
    TreeSnapshot,
    remove_tree,
    select_tree_file_batch,
    snapshot_tree,
)

_WINDOWS = pytest.mark.skipif(os.name != "nt", reason="Requires the Windows native backend")


def _inventory(
    project: Path, files: dict[str, bytes],
) -> tuple[Path, TreeSnapshot, dict[tuple[str, ...], os.stat_result]]:
    root = project / "owned"
    root.mkdir()
    for name, data in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    before = snapshot_tree(root, capture_entries=True)
    assert before.complete and before.root_identity is not None
    entries = {PurePosixPath(name).parts: info for name, info in before.entries}
    return root, before, entries


def _native(
    project: Path, root: Path, before: TreeSnapshot,
    entries: dict[tuple[str, ...], os.stat_result],
) -> NativeTree:
    assert before.root_identity is not None
    return NativeTree(
        project, root, expected_root=before.root_identity, expected_entries=entries,
    )


@contextmanager
def _junction(
    io: NativeTree, parent: Any, name: str, target: Path,
) -> Iterator[None]:
    """Mutate only the owned empty directory, restoring it on the same handle."""
    native_files._basename(name)
    assert target.is_absolute() and target.is_relative_to(io.project_root)
    setter = io._api.open(parent, name, access=0x0080 | 0x0100 | 0x00100000, share=7)
    before = os.fstat(setter.fileno())
    control = ctypes.WinDLL("kernel32", use_last_error=True).DeviceIoControl
    control.restype = ctypes.c_int32
    control.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]

    def send(code: int, data: bytes) -> None:
        buffer = ctypes.create_string_buffer(data)
        returned = ctypes.c_uint32()
        if not control(
            setter.value, code, buffer, len(data), None, 0, ctypes.byref(returned), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())

    def tag() -> Any:
        value = native_files._AttributeTagInfo()
        if not io._api.get_info(setter.value, 9, ctypes.byref(value), ctypes.sizeof(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        return value

    mount_tag = 0xA0000003
    try:
        assert stat.S_ISDIR(before.st_mode) and not before.st_file_attributes & 0x400
        substitute = ("\\??\\" + str(target)).encode("utf-16-le")
        printable = str(target).encode("utf-16-le")
        paths = substitute + b"\0\0" + printable + b"\0\0"
        body = struct.pack("<HHHH", 0, len(substitute), len(substitute) + 2, len(printable))
        body += paths
        assert len(body) + 8 <= 16384
        send(0x000900A4, struct.pack("<IHH", mount_tag, len(body), 0) + body)
        after = os.fstat(setter.fileno())
        assert (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino)
        assert after.st_file_attributes & 0x400 and tag().ReparseTag == mount_tag
        yield
    finally:
        try:
            current = tag()
            if current.FileAttributes & 0x400:
                assert current.ReparseTag == mount_tag
                send(0x000900AC, struct.pack("<IHH", mount_tag, 0, 0))
                restored = os.fstat(setter.fileno())
                assert (before.st_dev, before.st_ino) == (restored.st_dev, restored.st_ino)
                assert not restored.st_file_attributes & 0x400
        finally:
            setter.close()


def test_fence_must_invoke_once_synchronously() -> None:
    calls: list[str] = []
    delayed: list[Any] = []
    with pytest.raises(MutationAbortedError):
        native_files._run_guarded_mutation(
            lambda: calls.append("mutated"), lambda action: delayed.append(action),
        )
    assert calls == []
    with pytest.raises(MutationAbortedError):
        delayed[0]()
    assert calls == []

    def twice(action: Any) -> None:
        action()
        action()

    with pytest.raises(MutationAbortedError):
        native_files._run_guarded_mutation(lambda: calls.append("once"), twice)
    assert calls == ["once"]


def test_fence_cannot_hide_failed_action_or_commit() -> None:
    def fail() -> None:
        raise OSError(errno.EIO, "mutation failed")

    def swallow(action: Any) -> None:
        try:
            action()
        except OSError:
            pass

    with pytest.raises(MutationAbortedError):
        native_files._run_guarded_mutation(fail, swallow)

    calls: list[str] = []

    def commit_fails(action: Any) -> None:
        action()
        raise OSError(errno.EIO, "commit failed")

    with pytest.raises(MutationAbortedError, match="did not commit"):
        native_files._run_guarded_mutation(lambda: calls.append("already happened"), commit_fails)
    assert calls == ["already happened"]


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "a:b", "a\0b", "tail.", "tail "])
def test_native_basename_rejects_ambiguous_components(name: str) -> None:
    with pytest.raises(OSError):
        native_files._basename(name)


@_WINDOWS
def test_retained_proof_bytes_use_same_fd_and_block_write_until_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"proof\r\n\x1a\x00\xff"
    name = "财务-🚀.exe"
    root, before, entries = _inventory(tmp_path, {name: data})
    key = (name,)
    with _native(tmp_path, root, before, entries) as io:
        assert io.read_bytes(key, entries[key], max_bytes=65536) == data
        retained = io._retained[key]
        fd = retained.fileno()
        assert not os.get_inheritable(fd)
        opens: list[str] = []
        original_open = io._api.open

        def record_open(parent: Any, component: str, **kwargs: Any) -> Any:
            opens.append(component)
            return original_open(parent, component, **kwargs)

        monkeypatch.setattr(io._api, "open", record_open)
        assert io.read_bytes(key, entries[key], max_bytes=65536) == data
        assert io.hash_file(key, entries[key]) == hashlib.sha256(data).hexdigest()
        assert io._retained[key] is retained and retained.fileno() == fd
        assert opens == []
        with pytest.raises(PermissionError):
            (root / name).write_bytes(b"changed")
        assert io.read_bytes(key, entries[key], max_bytes=65536) == data
    (root / name).write_bytes(b"changed")
    assert (root / name).read_bytes() == b"changed"


@_WINDOWS
def test_hash_then_remove_consumes_same_handle_inside_complete_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"content" * 20000
    root, before, entries = _inventory(tmp_path, {"payload.bin": data})
    key = ("payload.bin",)
    with _native(tmp_path, root, before, entries) as io:
        assert io.hash_file(key, entries[key]) == hashlib.sha256(data).hexdigest()
        retained = io._retained[key]
        original_value = retained.value
        marked: list[int] = []
        original_mark = io._api.mark_delete

        def record_mark(handle: Any) -> None:
            marked.append(handle.value)
            original_mark(handle)

        monkeypatch.setattr(io._api, "mark_delete", record_mark)
        events: list[str] = []

        def fence(action: Any) -> None:
            events.append("begin")
            action()
            assert retained.fd is None
            assert io.confirm_absent(key)
            events.append("commit")

        io.remove(key, entries[key], mutation_guard=fence)
        assert events == ["begin", "commit"] and marked == [original_value]
        assert retained.fd is None and key not in io._retained
        with pytest.raises(OSError):
            io.remove(key, entries[key], mutation_guard=lambda action: action())
    assert not (root / "payload.bin").exists()


@_WINDOWS
def test_hash_rejects_writes_during_read_and_after_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"x" * 70000
    root, before, entries = _inventory(tmp_path, {"data.bin": data})
    original_read = os.read
    attempts: list[str] = []

    def attempt_write(fd: int, size: int) -> bytes:
        if not attempts:
            attempts.append("during")
            with pytest.raises(PermissionError):
                (root / "data.bin").write_bytes(b"wrong")
        return original_read(fd, size)

    with _native(tmp_path, root, before, entries) as io:
        monkeypatch.setattr(os, "read", attempt_write)
        assert io.hash_file(("data.bin",), entries[("data.bin",)]) == (
            hashlib.sha256(data).hexdigest()
        )
        assert attempts == ["during"]
        with pytest.raises(PermissionError):
            (root / "data.bin").write_bytes(b"wrong")
    (root / "data.bin").write_bytes(b"allowed-after-close")
    assert (root / "data.bin").read_bytes() == b"allowed-after-close"


@_WINDOWS
def test_fence_revocation_before_mutation_preserves_file(tmp_path: Path) -> None:
    root, before, entries = _inventory(tmp_path, {"payload": b"keep"})
    with _native(tmp_path, root, before, entries) as io:
        def revoked(_action: Any) -> None:
            raise PermissionError("generation revoked")

        with pytest.raises(MutationAbortedError):
            io.remove(("payload",), entries[("payload",)], mutation_guard=revoked)
        assert not io.confirm_absent(("payload",))
    assert (root / "payload").read_bytes() == b"keep"


@_WINDOWS
def test_sql_failure_after_delete_is_not_reported_as_success(tmp_path: Path) -> None:
    root, before, entries = _inventory(tmp_path, {"payload": b"content"})
    with _native(tmp_path, root, before, entries) as io:
        def failed_commit(action: Any) -> None:
            action()
            raise OSError(errno.EIO, "SQLite commit failed")

        with pytest.raises(MutationAbortedError, match="did not commit"):
            io.remove(("payload",), entries[("payload",)], mutation_guard=failed_commit)
        assert io.confirm_absent(("payload",))


@_WINDOWS
def test_close_error_never_becomes_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, before, entries = _inventory(tmp_path, {"payload": b"content"})
    original_close = os.close
    failed = False

    with pytest.raises(MutationAbortedError, match="close"):
        with _native(tmp_path, root, before, entries) as io:
            digest = io.hash_file(("payload",), entries[("payload",)])
            assert digest == hashlib.sha256(b"content").hexdigest()
            fd = io._retained[("payload",)].fileno()

            def uncertain_close(value: int) -> None:
                nonlocal failed
                original_close(value)
                if value == fd and not failed:
                    failed = True
                    raise OSError(errno.EIO, "close outcome unknown")

            monkeypatch.setattr(os, "close", uncertain_close)
            io.remove(("payload",), entries[("payload",)], mutation_guard=lambda action: action())
    assert failed


@_WINDOWS
def test_recreated_basename_is_preserved_and_not_confirmed_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, before, entries = _inventory(tmp_path, {"payload": b"original"})
    original_close = os.close
    recreated = False
    with _native(tmp_path, root, before, entries) as io:
        io.hash_file(("payload",), entries[("payload",)])
        fd = io._retained[("payload",)].fileno()

        def recreate_after_close(value: int) -> None:
            nonlocal recreated
            original_close(value)
            if value == fd and not recreated:
                recreated = True
                (root / "payload").write_bytes(b"new owner")

        monkeypatch.setattr(os, "close", recreate_after_close)
        with pytest.raises(OSError, match="basename remains"):
            io.remove(("payload",), entries[("payload",)], mutation_guard=lambda action: action())
        assert not io.confirm_absent(("payload",))
    assert (root / "payload").read_bytes() == b"new owner"


@_WINDOWS
def test_replaced_parent_with_same_inode_hardlink_cannot_redirect_delete(tmp_path: Path) -> None:
    root, before, entries = _inventory(tmp_path, {"parent/payload": b"keep"})
    original = root / "parent" / "payload"
    original_identity = (original.stat().st_dev, original.stat().st_ino)
    parent, saved = root / "parent", root / "old-parent"
    with ExitStack() as handles:
        io = handles.enter_context(_native(tmp_path, root, before, entries))
        try:
            parent.rename(saved)
        except PermissionError as exc:
            # Some Windows filesystems deny this rename while the root handle is held.
            assert exc.winerror == 32 and not saved.exists()
            assert io.stat(("parent",)).st_ino == entries[("parent",)].st_ino
            assert original.read_bytes() == b"keep"
            handles.close()
            parent.rename(saved)
            io = handles.enter_context(_native(tmp_path, root, before, entries))
        parent.mkdir()
        os.link(saved / "payload", original)
        assert (original.stat().st_dev, original.stat().st_ino) == original_identity
        with pytest.raises(OSError, match="parent identity changed"):
            io.remove(
                ("parent", "payload"), entries[("parent", "payload")],
                mutation_guard=lambda action: action(),
            )
    assert original.read_bytes() == b"keep"
    assert (root / "old-parent" / "payload").read_bytes() == b"keep"


@_WINDOWS
def test_tree_removes_inventoried_symlinks_without_following_targets(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_bytes(b"external")
    (root / "current").symlink_to(outside, target_is_directory=True)
    (root / "broken-current").symlink_to(tmp_path / "missing", target_is_directory=True)
    (root / "file-link").symlink_to(sentinel)
    before = snapshot_tree(root, capture_entries=True)
    assert before.complete and before.link_count == 3 and len(before.entries) == 3
    remove_tree(root, before)
    assert not root.exists()
    assert sentinel.read_bytes() == b"external"


@_WINDOWS
def test_inventoried_symlink_replacement_is_preserved(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    root.mkdir()
    link = root / "current"
    link.symlink_to(tmp_path / "missing", target_is_directory=True)
    original = link.lstat()
    root_info = root.lstat()
    key = (link.name,)
    with NativeTree(
        tmp_path, root, expected_root=(root_info.st_dev, root_info.st_ino),
        expected_entries={key: original},
    ) as io:
        assert stat.S_ISLNK(io.stat(key).st_mode)
        link.rename(tmp_path / "original-link")
        link.symlink_to(tmp_path / "missing", target_is_directory=True)
        assert link.lstat().st_ino != original.st_ino
        with pytest.raises(OSError, match="symlink identity or metadata changed"):
            io.remove(
                key, original, mutation_guard=lambda _: pytest.fail("replacement reached fence"),
            )
    assert link.is_symlink()


@_WINDOWS
def test_symlink_stat_does_not_grant_proof_root_or_recovery_authority(tmp_path: Path) -> None:
    root = tmp_path / "owned"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = root / "current"
    link.symlink_to(outside, target_is_directory=True)
    original = link.lstat()
    root_info = root.lstat()
    key = (link.name,)
    with NativeTree(
        tmp_path, root, expected_root=(root_info.st_dev, root_info.st_ino),
        expected_entries={key: original},
    ) as io:
        actual = io.stat(key)
        assert actual.st_reparse_tag == stat.IO_REPARSE_TAG_SYMLINK
        with pytest.raises(OSError):
            io.read_bytes(key, actual, max_bytes=65536)
        with pytest.raises(OSError):
            io.hash_file(key, actual)
        with pytest.raises(OSError, match="reparse"):
            io.confirm_absent(key)
        with pytest.raises(MutationAbortedError):
            io.remove(key, actual, mutation_guard=lambda _action: None)
        assert not io._retained and link.is_symlink()
    with pytest.raises(OSError, match="reparse"):
        with NativeTree(
            tmp_path, link, expected_root=(original.st_dev, original.st_ino), expected_entries={},
        ):
            pytest.fail("symlink root admitted")
    assert outside.is_dir()


@_WINDOWS
def test_leaf_junction_is_protected_without_touching_its_target(tmp_path: Path) -> None:
    root, _before, _entries = _inventory(tmp_path, {})
    (root / "jump").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"outside")
    before = snapshot_tree(root, capture_entries=True)
    entries = {PurePosixPath(name).parts: info for name, info in before.entries}
    with _native(tmp_path, root, before, entries) as io:
        with _junction(io, io._root, "jump", outside):
            with pytest.raises(OSError, match="reparse"):
                io.remove(("jump",), entries[("jump",)], mutation_guard=lambda action: action())
    assert (outside / "keep").read_bytes() == b"outside"
    assert (root / "jump").is_dir() and not (root / "jump").is_junction()


@_WINDOWS
def test_held_parent_in_place_junction_cannot_follow_same_inode_hardlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, before, entries = _inventory(tmp_path, {"parent/payload": b"keep"})
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    (root / "parent" / "payload").rename(sibling / "source")
    os.link(sibling / "source", sibling / "payload")
    alias = (sibling / "payload").stat()
    original = entries[("parent", "payload")]
    assert (alias.st_dev, alias.st_ino) == (original.st_dev, original.st_ino)
    installed = False
    with _native(tmp_path, root, before, entries) as io, ExitStack() as fixtures:
        original_open = io._api.open

        def mutate_before_child(parent: Any, name: str, **kwargs: Any) -> Any:
            nonlocal installed
            if name == "payload" and not installed:
                installed = True
                fixtures.enter_context(_junction(io, io._root, "parent", sibling))
            return original_open(parent, name, **kwargs)

        monkeypatch.setattr(io._api, "open", mutate_before_child)
        with pytest.raises(OSError) as caught:
            io.remove(
                ("parent", "payload"), original, mutation_guard=lambda action: action(),
            )
        assert installed
        assert getattr(caught.value, "ntstatus", None) == 0xC0000280
        assert getattr(caught.value, "winerror", None) == 1921
        assert (sibling / "payload").read_bytes() == b"keep"
    assert (sibling / "source").read_bytes() == b"keep"
    assert (sibling / "payload").read_bytes() == b"keep"
    assert not (root / "parent").is_junction()


@_WINDOWS
def test_nonempty_root_is_protected_and_project_anchor_cannot_be_deleted(tmp_path: Path) -> None:
    root, before, entries = _inventory(tmp_path, {})
    with _native(tmp_path, root, before, entries) as io:
        root_info = io.stat(())
        (root / "new-entry").write_bytes(b"keep")
        with pytest.raises(OSError) as caught:
            io.remove((), root_info, mutation_guard=lambda action: action())
        assert getattr(caught.value, "winerror", None) == 145
    assert (root / "new-entry").read_bytes() == b"keep"
    parent_info = tmp_path.lstat()
    with NativeTree(
        tmp_path, tmp_path, expected_root=(parent_info.st_dev, parent_info.st_ino),
        expected_entries={},
    ) as anchor:
        assert not anchor.confirm_absent(("owned",))
        assert anchor.confirm_absent(("missing-owned-root",))
        assert all(
            len(row) == 5 and Path(row[0]).is_absolute() and stat.S_ISDIR(row[3])
            for row in anchor.ancestor_identities
        )
        with pytest.raises(OSError, match="anchor itself"):
            anchor.remove((), anchor.stat(()), mutation_guard=lambda action: action())


@_WINDOWS
def test_locked_branch_keeps_proof_and_allows_independent_sibling(tmp_path: Path) -> None:
    root, before, entries = _inventory(
        tmp_path, {".cleanup-ready": b"done", "a-locked": b"keep", "b-free": b"remove"},
    )
    with (root / "a-locked").open("r+b"):
        with _native(tmp_path, root, before, entries) as io:
            with pytest.raises(OSError):
                remove_tree(root, before, native_tree=io, mutation_guard=lambda action: action())
    assert (root / "a-locked").read_bytes() == b"keep"
    assert (root / ".cleanup-ready").read_bytes() == b"done"
    assert not (root / "b-free").exists()


@_WINDOWS
def test_batch_keeps_directories_and_retained_proof(tmp_path: Path) -> None:
    root, before, entries = _inventory(
        tmp_path, {".cleanup-ready": b"done", "a.bin": b"a" * 10, "b.bin": b"b" * 10},
    )
    batch = select_tree_file_batch(before, 10)
    assert batch is not None and len(batch.names) == 1
    with _native(tmp_path, root, before, entries) as io:
        assert io.read_bytes(
            (".cleanup-ready",), entries[(".cleanup-ready",)], max_bytes=65536,
        ) == b"done"
        remove_tree(
            root, before, file_batch=batch, native_tree=io,
            mutation_guard=lambda action: action(),
        )
    assert root.is_dir() and (root / ".cleanup-ready").read_bytes() == b"done"
    assert not (root / batch.names[0]).exists()
    assert sum((root / name).exists() for name in ("a.bin", "b.bin")) == 1


@_WINDOWS
def test_full_tree_removal_keeps_proof_until_payload_and_confirms_missing_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, before, entries = _inventory(
        tmp_path, {".cleanup-ready": b"done", "payload": b"content"},
    )
    order: list[tuple[str, ...]] = []
    with _native(tmp_path, root, before, entries) as io:
        assert io.read_bytes(
            (".cleanup-ready",), entries[(".cleanup-ready",)], max_bytes=65536,
        ) == b"done"
        original_remove = io.remove

        def record_remove(parts: tuple[str, ...], expected: os.stat_result, **kwargs: Any) -> None:
            original_remove(parts, expected, **kwargs)
            order.append(parts)

        monkeypatch.setattr(io, "remove", record_remove)
        remove_tree(root, before, native_tree=io, mutation_guard=lambda action: action())
    assert order == [("payload",), (".cleanup-ready",), ()]
    assert not root.exists()
    assert io._windows is not None and not io._windows.live and not io._windows.close_errors
    parent_info = tmp_path.lstat()
    with NativeTree(
        tmp_path, tmp_path, expected_root=(parent_info.st_dev, parent_info.st_ino),
        expected_entries={},
    ) as parent:
        assert parent.confirm_absent(("owned",))


@_WINDOWS
def test_windows_retention_never_falls_back_to_path_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, before, _entries = _inventory(tmp_path, {"payload": b"keep"})

    def unavailable(_deadline: Any) -> Any:
        raise OSError(errno.ENOTSUP, "native API unavailable")

    monkeypatch.setattr(native_files, "_Windows", unavailable)
    with pytest.raises(OSError, match="native API unavailable"):
        remove_tree(root, before)
    assert (root / "payload").read_bytes() == b"keep"


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows refusal contract")
def test_native_context_is_unavailable_off_windows(tmp_path: Path) -> None:
    root, before, entries = _inventory(tmp_path, {"payload": b"keep"})
    with pytest.raises(OSError, match="unavailable"):
        with _native(tmp_path, root, before, entries):
            pass
    assert (root / "payload").read_bytes() == b"keep"
