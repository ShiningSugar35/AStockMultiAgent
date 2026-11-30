"""Register bounded spans of an approved local export against its immutable original."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from io import StringIO
from itertools import islice
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from astock.core.hashing import content_hash, sha256_bytes
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.knowledge.repository import KnowledgeRepository
from astock.schemas.evidence import SourceSnapshot
from astock.schemas.knowledge import ZhihuContentCompleteness, ZhihuContentRecord, ZhihuContentType

_MEDIA_MARKER = re.compile(
    r"!\[|<\s*(?:img|video|audio|iframe|svg|picture)\b|^[ \t]*\[视频\]\(", re.I
)
_STANDALONE_IMAGE = re.compile(r"!\[[^\]\r\n]*\]\((?:<[^<>\r\n]+>|[^\s()]+)\)")


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    content_id: str = Field(pattern=r"^[\w.:-]{1,128}$")
    content_type: ZhihuContentType
    start_line: int = Field(strict=True, ge=1)
    end_line: int = Field(strict=True, ge=1)
    format: Literal["markdown", "json_item"] = "markdown"
    completeness: Literal["COMPLETE", "NEEDS_REVIEW"]
    required_external_material: bool = Field(default=False, strict=True)
    illustrative_media_lines: list[Annotated[int, Field(strict=True, gt=0)]] = Field(
        default_factory=list
    )


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    source_id: str = Field(min_length=1, max_length=128)
    expected_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    items: list[_Item] = Field(min_length=1)


class _Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["local-markdown-v1"]
    sources: dict[str, str]
    max_export_bytes: int = Field(gt=0)
    max_manifest_bytes: int = Field(gt=0)
    max_items: int = Field(gt=0)
    max_export_lines: int = Field(gt=0)
    max_derived_paragraphs: int = Field(gt=0)


def _local_path(root: Path, value: Path, suffix: str) -> Path:
    path = (root / value).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != suffix:
        raise ValueError(f"expected a project-local {suffix} file")
    return path


def _read(path: Path, limit: int) -> bytes:
    if not path.is_file():
        raise ValueError("approved local input file is missing")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("local input exceeds the configured size limit")
    return data


def _body(span: str, item: _Item, source_id: str) -> tuple[str, str | None]:
    span = span.strip()
    wrapped = span.startswith("<item>")
    if item.format == "markdown":
        if wrapped:
            raise ValueError("wrapped items require the json_item format")
        body, title = span, None
    else:
        if wrapped:
            if not span.endswith("</item>"):
                raise ValueError("incomplete local item wrapper")
            span = span.removeprefix("<item>").removesuffix("</item>")
        try:
            obj = json.loads(span)
        except json.JSONDecodeError:
            raise ValueError("invalid local JSON item") from None
        if not isinstance(obj, dict) or not isinstance(obj.get("body"), str):
            raise ValueError("local JSON item has no text body")
        for field, expected in (
            ("content_id", item.content_id), ("author_source_id", source_id),
            ("content_type", item.content_type.value),
        ):
            if field in obj and str(obj[field]) != expected:
                raise ValueError("local JSON item identity differs from its manifest")
        body, title = obj["body"], obj.get("title")
        if title is not None and not isinstance(title, str):
            raise ValueError("local JSON item has an invalid title")
    if not body.strip():
        raise ValueError("local item has no text body")
    return body, title or None


def ingest_local_markdown(
    *, project_root: Path, state: StateStore, objects: ObjectStore,
    export_path: Path, manifest_path: Path,
) -> dict[str, object]:
    root = project_root.resolve()
    policy = _Policy.model_validate(yaml.safe_load(
        (root / "configs" / "knowledge_local_exports.yaml").read_text(encoding="utf-8")
    ))
    manifest_file = _local_path(root, manifest_path, ".json")
    manifest = _Manifest.model_validate_json(_read(manifest_file, policy.max_manifest_bytes))
    if len(manifest.items) > policy.max_items:
        raise ValueError("manifest exceeds the configured item limit")
    approved = policy.sources.get(manifest.source_id)
    export = _local_path(root, export_path, ".md")
    if approved is None or export != _local_path(root, Path(approved), ".md"):
        raise ValueError("source identity does not authorize this local export")
    raw = _read(export, policy.max_export_bytes)
    if sha256_bytes(raw) != manifest.expected_sha256:
        raise ValueError("original export SHA-256 mismatch")
    original = objects.put_bytes(raw)
    snapshot_id = "local-markdown:" + content_hash([manifest.source_id, original.sha256])
    now = datetime.now(UTC)
    state.register_snapshot(SourceSnapshot(
        snapshot_id=snapshot_id, source_id=manifest.source_id, object_sha256=original.sha256,
        fetched_at=now, available_to_system_at=now, mime="text/markdown",
        byte_size=original.byte_size, rights_status="LOCAL_RESEARCH",
    ))
    with StringIO(raw.decode("utf-8-sig"), newline=None) as source:
        lines = list(islice(source, policy.max_export_lines + 1))
    if len(lines) > policy.max_export_lines:
        raise ValueError("original export exceeds physical line budget")
    seen: set[tuple[ZhihuContentType, str]] = set()
    records: list[ZhihuContentRecord] = []
    previous_end = 0
    paragraph_count = 0
    for item in manifest.items:
        identity = (item.content_type, item.content_id)
        if identity in seen or not previous_end < item.start_line <= item.end_line <= len(lines):
            raise ValueError("duplicate identity or unordered, overlapping or invalid line span")
        seen.add(identity)
        previous_end = item.end_line
        span = "".join(lines[item.start_line - 1:item.end_line])
        body, title = _body(span, item, manifest.source_id)
        illustrative = set(item.illustrative_media_lines)
        has_media = False
        unresolved_media = False
        paragraph_count += int(bool(title))
        paragraphs = []
        with StringIO(body, newline=None) as body_lines:
            for body_line, line in enumerate(body_lines, start=1):
                if _MEDIA_MARKER.search(line):
                    has_media = True
                    if body_line in illustrative and _STANDALONE_IMAGE.fullmatch(line.strip()):
                        illustrative.remove(body_line)
                        continue
                    unresolved_media = True
                if not line.strip():
                    continue
                paragraph_count += 1
                if paragraph_count > policy.max_derived_paragraphs:
                    raise ValueError("local import exceeds derived paragraph budget")
                escaped = html.escape(line.removesuffix("\n"))
                paragraphs.append(f"<p>{escaped}</p>")
        if illustrative:
            raise ValueError("illustrative media must identify standalone image lines in the body")
        complete = (
            item.completeness == "COMPLETE" and not item.required_external_material
            and not unresolved_media and bool(paragraphs)
        )
        derived = objects.put_bytes("\n".join(paragraphs).encode("utf-8"))
        metadata = objects.put_json({
            "source_id": manifest.source_id, "raw_snapshot_id": snapshot_id,
            "raw_sha256": original.sha256, "span": [item.start_line, item.end_line],
            "format": item.format, "content_id": item.content_id, "content_type": item.content_type,
            "representation": "DERIVED_ESCAPED_HTML", "body_sha256": derived.sha256,
            "completeness": item.completeness, "missing_media": has_media,
            **({"illustrative_media_lines": sorted(set(item.illustrative_media_lines))}
               if item.illustrative_media_lines else {}),
            "required_external_material": item.required_external_material,
        })
        locator = f"local-export:{manifest.source_id}/{item.content_type}/{item.content_id}"
        records.append(ZhihuContentRecord(
            version_id="local-content:" + metadata.sha256, author_source_id=manifest.source_id,
            content_id=item.content_id, content_type=item.content_type, title=title,
            canonical_url=locator,
            collected_at=now, body_object_sha256=derived.sha256, metadata_sha256=metadata.sha256,
            raw_source_snapshot_id=snapshot_id,
            content_completeness=(
                ZhihuContentCompleteness.DETAIL_VERIFIED if complete
                else ZhihuContentCompleteness.LISTING_UNVERIFIED
            ),
        ))
    # All spans must parse before publishing the first row. CAS writes are immutable and retryable.
    repository = KnowledgeRepository(state)
    duplicates = sum(repository.register_content(row).status == "DUPLICATE" for row in records)
    verified = tuple(row.version_id for row in records if (
        row.content_completeness is ZhihuContentCompleteness.DETAIL_VERIFIED
    ))
    return {
        "source_id": manifest.source_id, "raw_snapshot_id": snapshot_id,
        "raw_sha256": original.sha256, "item_count": len(records),
        "detail_verified_count": len(verified), "verified_version_ids": verified,
        "needs_review_count": len(records) - len(verified),
        "registered_count": len(records) - duplicates,
        "duplicate_count": duplicates,
    }
