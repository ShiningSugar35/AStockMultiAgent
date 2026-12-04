"""Metadata-only, two-scope workspace inventory for the owned quality runner.

This is a development check, not a sandbox, business gate, or deletion plan.
The same frozen policy classifies both snapshots; legacy findings never expand
the allowlist and are not evidence that a file is safe to delete.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path
from typing import Literal

import yaml

from astock.core.atomic import atomic_create_bytes
from astock.storage_retention import path_has_redirect

_KIND_GROUPS = {
    "directories": frozenset({"DIRECTORY"}),
    "files": frozenset({"FILE"}),
    "file_or_directory": frozenset({"FILE", "DIRECTORY"}),
}


@dataclass(frozen=True)
class LayoutPolicy:
    sha256: str
    limit: int
    allowed: dict[str, dict[str, frozenset[str]]]


@dataclass(frozen=True, order=True)
class LayoutFinding:
    scope: str
    path: str
    reason: str
    kind: str


@dataclass(frozen=True)
class ScopeInventory:
    status: Literal["SCANNED", "ABSENT", "BLOCKED", "INCOMPLETE"]
    visited: int
    findings: tuple[LayoutFinding, ...] = ()
    errors: tuple[str, ...] = ()
    observed: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class LayoutBaseline:
    sha256: str
    entries: frozenset[tuple[str, str, str]]


def _allowed_names(raw: object) -> dict[str, frozenset[str]]:
    if not isinstance(raw, dict) or set(raw) != set(_KIND_GROUPS):
        raise ValueError("workspace layout requires explicit entry-type groups")
    allowed: dict[str, frozenset[str]] = {}
    for group, kinds in _KIND_GROUPS.items():
        names = raw[group]
        if not isinstance(names, list):
            raise ValueError("workspace layout names must be a list")
        for name in names:
            if (
                not isinstance(name, str) or not name or name in {".", ".."}
                or any(char in name for char in "/\\:*?[]")
                or name in allowed
            ):
                raise ValueError("workspace layout requires unique exact entry names")
            allowed[name] = kinds
    return allowed


def load_layout_policy(root: Path) -> LayoutPolicy:
    path = root / "configs" / "workspace_layout_v1.yaml"
    if path_has_redirect(root, path):
        raise ValueError("workspace layout policy must not redirect")
    return parse_layout_policy(path.read_bytes())


def parse_layout_policy(payload: bytes) -> LayoutPolicy:
    raw = yaml.safe_load(payload)
    if (
        not isinstance(raw, dict)
        or set(raw) != {"schema_version", "max_entries_per_scope", "root", "runtime"}
        or raw["schema_version"] != "workspace-layout-v1"
    ):
        raise ValueError("invalid workspace layout policy")
    limit = raw["max_entries_per_scope"]
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise ValueError("invalid workspace layout scan bound")
    return LayoutPolicy(
        hashlib.sha256(payload).hexdigest(), limit,
        {".": _allowed_names(raw["root"]), "runtime": _allowed_names(raw["runtime"])},
    )


def _entry_kind(info: os.stat_result) -> str:
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return "REDIRECT"
    if stat.S_ISDIR(info.st_mode):
        return "DIRECTORY"
    if stat.S_ISREG(info.st_mode):
        return "FILE"
    return "SPECIAL"


def _classify(
    scope: str, name: str, kind: str, allowed: dict[str, frozenset[str]],
) -> LayoutFinding | None:
    if kind == "REDIRECT":
        reason = "PATH_REDIRECT"
    elif name not in allowed:
        reason = "UNDECLARED_ENTRY"
    elif kind not in allowed[name]:
        reason = "WRONG_ENTRY_TYPE"
    else:
        return None
    return LayoutFinding(scope, name if scope == "." else f"{scope}/{name}", reason, kind)


def root_layout_findings(
    entries: dict[str, str], policy: LayoutPolicy,
) -> set[LayoutFinding]:
    """Apply the same root contract to Git tree/index metadata."""
    return {
        finding
        for name, kind in entries.items()
        if (finding := _classify(".", name, kind, policy.allowed["."])) is not None
    }


def _scan_scope(root: Path, scope: str, policy: LayoutPolicy) -> ScopeInventory:
    directory = root if scope == "." else root / scope
    try:
        kind = _entry_kind(directory.lstat())
    except FileNotFoundError:
        return ScopeInventory("ABSENT" if scope != "." else "INCOMPLETE", 0)
    except OSError as exc:
        return ScopeInventory("INCOMPLETE", 0, errors=(type(exc).__name__,))
    if kind != "DIRECTORY":
        # The parent inventory reports this invalid entry; do not follow it.
        status = "BLOCKED" if scope != "." else "INCOMPLETE"
        return ScopeInventory(status, 0, errors=(kind,))

    findings: list[LayoutFinding] = []
    observed: list[tuple[str, str]] = []
    errors: list[str] = []
    visited = 0
    try:
        with os.scandir(directory) as entries:
            for entry in islice(entries, policy.limit + 1):
                if visited == policy.limit:
                    errors.append("ENTRY_LIMIT")
                    break
                visited += 1
                try:
                    kind = _entry_kind(entry.stat(follow_symlinks=False))
                except FileNotFoundError:
                    # Transient SQLite sidecars and similar vanished entries are absent.
                    continue
                except OSError as exc:
                    errors.append(f"{entry.name}:{type(exc).__name__}")
                    continue
                observed.append((entry.name, kind))
                finding = _classify(scope, entry.name, kind, policy.allowed[scope])
                if finding is not None:
                    findings.append(finding)
    except OSError as exc:
        errors.append(type(exc).__name__)
    return ScopeInventory(
        "INCOMPLETE" if errors else "SCANNED", visited,
        tuple(sorted(findings)), tuple(sorted(errors)), tuple(sorted(observed)),
    )


def inventory_layout(root: Path, policy: LayoutPolicy) -> dict[str, ScopeInventory]:
    root_scan = _scan_scope(root, ".", policy)
    if root_scan.status == "INCOMPLETE" and not root_scan.visited:
        # The project root itself may be inaccessible or redirected.
        return {".": root_scan, "runtime": ScopeInventory("BLOCKED", 0)}
    return {".": root_scan, "runtime": _scan_scope(root, "runtime", policy)}


def _parse_baseline(payload: bytes) -> LayoutBaseline:
    raw = json.loads(payload)
    if (
        not isinstance(raw, dict) or set(raw) != {"schema_version", "entries"}
        or raw["schema_version"] != "workspace-layout-baseline-v1"
        or not isinstance(raw["entries"], list) or len(raw["entries"]) > 20000
    ):
        raise ValueError("invalid workspace layout baseline")
    entries: set[tuple[str, str, str]] = set()
    for row in raw["entries"]:
        if (
            not isinstance(row, list) or len(row) != 3
            or not all(isinstance(value, str) for value in row)
            or row[0] not in {".", "runtime"}
            or not row[1] or row[1] in {".", ".."} or "/" in row[1] or "\0" in row[1]
            or row[2] not in {"DIRECTORY", "FILE", "REDIRECT", "SPECIAL"}
        ):
            raise ValueError("invalid workspace layout baseline entry")
        entries.add((row[0], row[1], row[2]))
    if len(entries) != len(raw["entries"]):
        raise ValueError("duplicate workspace layout baseline entry")
    return LayoutBaseline(hashlib.sha256(payload).hexdigest(), frozenset(entries))


def load_or_create_layout_baseline(
    root: Path, before: dict[str, ScopeInventory],
) -> LayoutBaseline | None:
    """Freeze metadata once in the existing local control area, never auto-expand it."""
    path = root / ".ai-bridge" / "workspace-layout-baseline-v1.json"
    if path_has_redirect(root, path):
        raise ValueError("workspace layout baseline must not redirect")
    if not path.exists():
        if any(scan.status not in {"SCANNED", "ABSENT"} for scan in before.values()):
            return None
        entries = sorted(
            (scope, name, kind)
            for scope, scan in before.items() for name, kind in scan.observed
        )
        payload = json.dumps({
            "schema_version": "workspace-layout-baseline-v1", "entries": entries,
        }, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        atomic_create_bytes(path, payload)
    with path.open("rb") as stream:
        payload = stream.read(4 * 1024 * 1024 + 1)
    if len(payload) > 4 * 1024 * 1024:
        raise ValueError("workspace layout baseline exceeds metadata limit")
    return _parse_baseline(payload)


def assess_layout(
    policy: LayoutPolicy, before: dict[str, ScopeInventory], after: dict[str, ScopeInventory],
    *, baseline: LayoutBaseline | None = None,
) -> dict[str, object]:
    old = {finding for scan in before.values() for finding in scan.findings}
    current = {finding for scan in after.values() for finding in scan.findings}
    added = current - old
    confirmed = {
        finding for finding in added if before[finding.scope].status in {"SCANNED", "ABSENT"}
    }
    if baseline is not None:
        confirmed.update(
            finding for finding in current
            if (finding.scope, finding.path.rsplit("/", 1)[-1], finding.kind)
            not in baseline.entries
        )
    uncertain = sorted(added - confirmed)
    incomplete = any(
        scan.status in {"INCOMPLETE", "BLOCKED"}
        for snapshot in (before, after) for scan in snapshot.values()
    )
    if confirmed:
        status = "FAIL"
    elif uncertain or incomplete:
        status = "UNVERIFIED"
    elif current:
        status = "WARN_LEGACY"
    else:
        status = "PASS"
    return {
        "schema_version": "workspace-layout-receipt-v1",
        "policy_sha256": policy.sha256,
        "status": status,
        "before": {key: asdict(scan) for key, scan in before.items()},
        "after": {key: asdict(scan) for key, scan in after.items()},
        "baseline_sha256": baseline.sha256 if baseline else None,
        "new_findings": [asdict(finding) for finding in sorted(confirmed)],
        "out_of_band_findings": [asdict(finding) for finding in sorted(confirmed & old)],
        "uncertain_findings": [asdict(finding) for finding in uncertain],
        "legacy_count": len(current - confirmed - set(uncertain)),
    }
