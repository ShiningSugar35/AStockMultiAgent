"""Local Markdown through the production CLI, CAS, content repository and argument builder."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from astock import cli
from astock.core.hashing import sha256_bytes
from astock.knowledge import KnowledgeRepository, SemanticFunnelRepository
from astock.knowledge.local_markdown import ingest_local_markdown
from astock.schemas.knowledge import ZhihuContentCompleteness, ZhihuContentType

PROJECT = Path(__file__).resolve().parents[2]


def _setup(root: Path) -> tuple[Path, Path, dict[str, Any]]:
    directory = root / "configs"
    directory.mkdir()
    for name in (
        "knowledge_local_exports.yaml", "knowledge_semantic_funnel.yaml",
        "knowledge_distillation_rules.yaml",
    ):
        shutil.copyfile(PROJECT / "configs" / name, directory / name)
    export = root / "不熬夜睡觉冠军.md"
    item = json.dumps({
        "title": "估值与现金流的关系",
        "body": "为什么低估值不一定有安全边际？\n因为现金流质量决定保守价值。[引用](https://example.test)",
    }, ensure_ascii=False)
    raw = ("记录导出\r\n<item>" + item + "</item>\r\n![未取得图表](private.png)\r\n").encode()
    export.write_bytes(raw)
    complete = {
        "content_id": "recorded-answer", "content_type": "answers", "start_line": 2, "end_line": 2,
        "format": "json_item", "completeness": "COMPLETE",
    }
    media = {
        "content_id": "recorded-chart", "content_type": "articles", "start_line": 3, "end_line": 3,
        "completeness": "COMPLETE",
    }
    manifest = {"source_id": "local:champion", "expected_sha256": sha256_bytes(raw),
                "items": [complete, media]}
    return export, root / "spans.json", manifest


def test_local_export_builds_only_verified_arguments_with_original_lineage(
    tmp_path, state, object_store, monkeypatch,
):
    export, manifest_path, manifest = _setup(tmp_path)
    services = (SimpleNamespace(root=tmp_path), state, object_store)
    monkeypatch.setattr(cli, "_services", lambda: services)

    def invoke():
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        result = CliRunner().invoke(cli.app, [
            "knowledge-import-local-markdown", str(export), "--manifest-path", str(manifest_path),
            "--build-arguments",
        ], catch_exceptions=False)
        assert result.exit_code == 0 and "现金流质量" not in result.output
        return json.loads(result.output)

    first = invoke()
    assert first["registered_count"] == 2 and first["needs_review_count"] == 1
    execution = first["semantic_run"]
    assert execution["content_item_count"] == 1 and execution["argument_unit_count"] >= 1
    snapshot = state.get_snapshot(first["raw_snapshot_id"])
    assert snapshot and snapshot.mime == "text/markdown"
    assert object_store.get_bytes(snapshot.object_sha256) == export.read_bytes()
    repo = KnowledgeRepository(state)
    record, = repo.latest_content_records("local:champion", ZhihuContentType.ANSWERS)
    assert record.platform_author_id is None
    assert record.content_completeness is ZhihuContentCompleteness.DETAIL_VERIFIED
    meta = json.loads(object_store.get_bytes(record.metadata_sha256))
    assert meta["raw_sha256"] == snapshot.object_sha256 and meta["span"] == [2, 2]
    assert meta["representation"] == "DERIVED_ESCAPED_HTML"
    assert meta["body_sha256"] == record.body_object_sha256
    assert "因为现金流质量" in object_store.get_bytes(record.body_object_sha256).decode()
    repeated = invoke()
    assert repeated["duplicate_count"] == 2 and repeated["semantic_run"] == execution
    assert state.get_snapshot(repeated["raw_snapshot_id"]) == snapshot
    first_items = manifest["items"].copy()
    manifest["items"] = [first_items[1]]
    pending = invoke()
    assert pending["detail_verified_count"] == 0 and "semantic_run" not in pending
    chart, = repo.latest_content_records("local:champion", ZhihuContentType.ARTICLES)
    assert chart.content_completeness is ZhihuContentCompleteness.LISTING_UNVERIFIED
    for source, versions in (
        ("local:guli", (record.version_id,)), ("local:champion", (chart.version_id,)),
        ("local:champion", ("missing",)),
    ):
        with pytest.raises(ValueError, match="foreign content version"):
            repo.verified_content_versions(source, versions)

    # A newly incomplete answer cannot reappear from an older full version when B qualifies.
    export.write_bytes(export.read_bytes().replace(
        "![未取得图表](private.png)".encode(), "因为现金流波动必须核查估值假设。".encode(),
    ))
    manifest["expected_sha256"] = sha256_bytes(export.read_bytes())
    first_items[0]["completeness"] = "NEEDS_REVIEW"
    manifest["items"] = first_items
    current = invoke()
    assert current["semantic_run"]["content_item_count"] == 1
    run = SemanticFunnelRepository(state).get_run(current["semantic_run"]["run_id"])
    assert run
    frozen = json.loads(object_store.get_bytes(run.input_manifest_sha256))["records"]
    assert [row["content_id"] for row in frozen] == ["recorded-chart"]


@pytest.mark.parametrize("error", [
    "wrong_source", "outside", "missing", "changed_bytes", "overlap", "out_of_range",
    "duplicate_id", "malformed_json", "invented_body", "content_id", "author_source_id",
    "content_type", "export_lines", "derived_paragraphs", "invalid_media_locator",
])
def test_malformed_export_cannot_partially_publish_items(
    tmp_path, state, object_store, error,
):
    export, manifest_path, manifest = _setup(tmp_path)
    if error == "wrong_source":
        manifest["source_id"] = "local:guli"
    elif error == "outside":
        export = tmp_path.parent / "external.md"
    elif error == "missing":
        export.unlink()
    elif error == "changed_bytes":
        export.write_bytes(export.read_bytes() + b" ")
    elif error in {"content_id", "author_source_id", "content_type"}:
        original = export.read_text(encoding="utf-8")
        inserted = '<item>{' + json.dumps(error) + ':"wrong-identity",'
        export.write_text(original.replace("<item>{", inserted), encoding="utf-8")
        manifest["expected_sha256"] = sha256_bytes(export.read_bytes())
    elif error in {"export_lines", "derived_paragraphs"}:
        config_path = tmp_path / "configs" / "knowledge_local_exports.yaml"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["max_" + error] = 2
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    else:
        later = manifest["items"][1]
        if error == "overlap":
            later["start_line"] = 2
        elif error == "out_of_range":
            later["end_line"] = 10
        elif error == "duplicate_id":
            later.update(content_type="answers", content_id="recorded-answer")
        elif error == "invalid_media_locator":
            later["illustrative_media_lines"] = [2]
        elif error == "malformed_json":
            later["format"] = "json_item"
        else:
            later["body"] = "invented"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError):
        ingest_local_markdown(
            project_root=tmp_path, state=state, objects=object_store,
            export_path=export, manifest_path=manifest_path,
        )
    assert not KnowledgeRepository(state).latest_content_records(
        "local:champion", ZhihuContentType.ANSWERS
    )


@pytest.mark.parametrize(
    ("body", "illustrative", "verified"),
    [
        ("完整文字论证。\n![图示](cover.jpg)", [2], True),
        ("![只有图片](cover.jpg)", [1], False),
        ("完整文字论证。\n![示意](a.jpg)\n![关键数据](b.jpg)", [2], False),
    ],
)
def test_reviewed_illustrations_preserve_original_and_exclude_image_text(
    tmp_path, state, object_store, body, illustrative, verified,
):
    export, manifest_path, manifest = _setup(tmp_path)
    raw = json.dumps({"body": body}, ensure_ascii=False).encode()
    export.write_bytes(raw)
    manifest["expected_sha256"] = sha256_bytes(raw)
    item = manifest["items"][0]
    item.update(start_line=1, end_line=1, illustrative_media_lines=illustrative)
    manifest["items"] = [item]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = ingest_local_markdown(
        project_root=tmp_path, state=state, objects=object_store,
        export_path=export, manifest_path=manifest_path,
    )
    assert result["detail_verified_count"] == int(verified)
    record, = KnowledgeRepository(state).latest_content_records(
        "local:champion", ZhihuContentType.ANSWERS
    )
    meta = json.loads(object_store.get_bytes(record.metadata_sha256))
    assert meta["illustrative_media_lines"] == illustrative and meta["missing_media"]
    assert object_store.get_bytes(result["raw_sha256"]) == raw
    derived = object_store.get_bytes(record.body_object_sha256).decode()
    assert body.splitlines()[illustrative[0] - 1] not in derived
    assert "cover.jpg" not in derived and "a.jpg" not in derived


def test_video_thumbnail_is_not_a_verified_text_argument(tmp_path, state, object_store):
    export, manifest_path, manifest = _setup(tmp_path)
    raw = export.read_bytes().replace(
        "![未取得图表](private.png)".encode(),
        "[视频](<https://example.test/thumbnail.jpg>)".encode(),
    )
    export.write_bytes(raw)
    manifest["expected_sha256"] = sha256_bytes(raw)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = ingest_local_markdown(
        project_root=tmp_path, state=state, objects=object_store,
        export_path=export, manifest_path=manifest_path,
    )
    # The source's ordinary textual reference remains usable alongside the missing video.
    assert result["detail_verified_count"] == result["needs_review_count"] == 1
    video, = KnowledgeRepository(state).latest_content_records(
        "local:champion", ZhihuContentType.ARTICLES
    )
    assert video.content_completeness is ZhihuContentCompleteness.LISTING_UNVERIFIED


def test_authorized_new_bytes_keep_previous_version_and_missing_required_link_pending(
    tmp_path, state, object_store,
):
    export, manifest_file, manifest = _setup(tmp_path)
    manifest["items"] = [manifest["items"][0]]

    def register():
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
        return ingest_local_markdown(
            project_root=tmp_path, state=state, objects=object_store, export_path=export,
            manifest_path=manifest_file,
        )

    a = register()
    original_line = "缺少作为前提的原始报告，请见[外部原件](https://example.test/missing)。"
    export.write_text(original_line, encoding="utf-8")
    manifest["expected_sha256"] = sha256_bytes(export.read_bytes())
    manifest["items"][0].update(
        format="markdown", start_line=1, end_line=1, required_external_material=True,
    )
    b = register()
    assert a["raw_sha256"] != b["raw_sha256"] and b["needs_review_count"] == 1
    record, = KnowledgeRepository(state).latest_content_records(
        "local:champion", ZhihuContentType.ANSWERS
    )
    assert record.previous_version_id and record.raw_source_snapshot_id == b["raw_snapshot_id"]
    assert record.content_completeness is ZhihuContentCompleteness.LISTING_UNVERIFIED
