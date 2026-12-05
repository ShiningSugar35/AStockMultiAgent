from __future__ import annotations

import json

import pytest

from astock.core.object_lifecycle import ObjectLifecycle
from astock.knowledge.absorption import KnowledgeMethodAbsorptionService
from astock.knowledge.completion_repository import KnowledgeCompletionRepository
from astock.knowledge.provider import RepositoryKnowledgeSkillProvider
from astock.schemas.knowledge_completion import KnowledgeSkillQuery


def _batch():
    return {
        "review_completed": True,
        "reviewer": "fixture semantic reviewer",
        "expected_item_ids": ["source-a"],
        "methods": [{
            "method_key": "policy",
            "title": "政策权责与资金传导",
            "method_text": "按政策当时有效的原件识别职责、预算、执行与企业现金流。",
            "applies_when": ["出现影响公司经营的政策"],
            "reasoning_steps": ["读取当期原件", "辨认决定、实施和支付角色", "追到公司订单或成本"],
            "limits": ["不能把发文机关名称永久等同财政出资人"],
            "falsifiers": ["政策资格或实施责任改变"],
            "verification_sources": [],
        }],
        "item_reviews": [{
            "item_id": "source-a", "source_sha256": "a" * 64,
            "method_keys": ["policy"], "transferable_reasoning": "权责与资金按当期证据解释",
        }],
    }


def _write(tmp_path, value):
    path = tmp_path / "absorption-review.json"
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _row_counts(result: dict[str, object]) -> dict[str, int]:
    counts = result["row_counts"]
    assert isinstance(counts, dict)
    checked: dict[str, int] = {}
    for table, count in counts.items():
        assert isinstance(table, str) and isinstance(count, int)
        checked[table] = count
    return checked


def test_active_method_survives_without_raw_lineage(state, object_store, tmp_path):
    service = KnowledgeMethodAbsorptionService(state, object_store)
    review = _write(tmp_path, _batch())
    release = service.publish(review, inherit_existing=False)
    assert release.self_contained
    assert release.active_skill_count == 1
    assert not object_store.verify("a" * 64)
    provider = RepositoryKnowledgeSkillProvider(KnowledgeCompletionRepository(state), object_store)
    assert provider.default_run_id() == release.source_run_id
    assert provider.status(release.source_run_id).status.value == "READY"
    selected = provider.select(release.source_run_id, KnowledgeSkillQuery(query="政策权责资金"))
    assert selected.selected_count == 1
    skill = selected.skills[0]
    assert skill.activation == "ACTIVE"
    assert skill.reasoning_steps == _batch()["methods"][0]["reasoning_steps"]
    assert skill.applicable_conditions
    assert skill.invalidation_conditions
    assert skill.method_limits
    # A query found only in a limitation must expose the limitation with its polarity.
    limited_method = provider.select(release.source_run_id, KnowledgeSkillQuery(query="财政出资人"))
    assert [item.final_skill_id for item in limited_method.skills] == [skill.final_skill_id]
    assert "不能把发文机关名称永久等同财政出资人" in limited_method.skills[0].method_limits
    assert service.publish(review).release_id == release.release_id


def test_condition_moves_relevant_method_into_same_release_top_eight(state, object_store, tmp_path):
    batch = _batch()
    target = batch["methods"][0]
    target["applies_when"] = ["exports backlog"]
    target["falsifiers"] = ["订单撤销后不得把意向订单计入积压"]
    for index in range(8):
        key = f"exports-{index}"
        batch["methods"].append({
            **target, "method_key": key, "title": f"exports tariff {index}",
            "applies_when": ["tariff amendment"], "falsifiers": ["tariff suspension"],
        })
        batch["item_reviews"][0]["method_keys"].append(key)
    release = KnowledgeMethodAbsorptionService(state, object_store).publish(
        _write(tmp_path, batch), inherit_existing=False,
    )
    provider = RepositoryKnowledgeSkillProvider(KnowledgeCompletionRepository(state), object_store)
    query = KnowledgeSkillQuery(query="exports backlog", top_k=8)
    # The prior name/question/principle fields contain only the eight tariff matches.
    assert "exports" not in (target["title"] + target["method_text"])
    result = provider.select(release.source_run_id, query)
    assert (result.candidate_count, result.selected_count) == (9, 8)
    assert result.skills[0].skill_name == target["title"]
    assert result.skills[0].invalidation_conditions == target["falsifiers"]


@pytest.mark.parametrize("mutation", [
    "unfinished", "missing_item", "unknown_method", "unsupported_rejection",
])
def test_absorption_rejects_unfinished_or_unaccounted_review(
    state, object_store, tmp_path, mutation,
):
    batch = _batch()
    if mutation == "unfinished":
        batch["review_completed"] = False
    elif mutation == "missing_item":
        batch["expected_item_ids"].append("source-b")
    elif mutation == "unknown_method":
        batch["item_reviews"][0]["method_keys"] = ["missing"]
    else:
        batch["item_reviews"][0]["method_keys"] = []
        batch["item_reviews"][0]["exclusion"] = {
            "kind": "LACK_OF_TWO_AUTHORITIES", "reason": "没有两份正面证明",
        }
    with pytest.raises(ValueError):
        KnowledgeMethodAbsorptionService(state, object_store).publish(
            _write(tmp_path, batch), inherit_existing=False,
        )


def test_fact_rejection_needs_actual_source_locator(state, object_store, tmp_path):
    batch = _batch()
    batch["expected_item_ids"].append("source-b")
    batch["item_reviews"].append({
        "item_id": "source-b", "method_keys": [],
        "exclusion": {"kind": "AUTHORITATIVE_FACTUAL_REFUTATION", "reason": "声称被公告否定"},
    })
    service = KnowledgeMethodAbsorptionService(state, object_store)
    with pytest.raises(ValueError, match="source locators"):
        service.publish(_write(tmp_path, batch), inherit_existing=False)


def test_missing_active_method_object_blocks_corrupt_release(state, object_store, tmp_path):
    service = KnowledgeMethodAbsorptionService(state, object_store)
    release = service.publish(_write(tmp_path, _batch()), inherit_existing=False)
    object_store.path_for(release.members[0].effective_skill_object_hash).unlink()
    provider = RepositoryKnowledgeSkillProvider(KnowledgeCompletionRepository(state), object_store)
    status = provider.status(release.source_run_id)
    assert status.reason_code == "AUDITED_REGISTRY_MEMBER_OBJECT_MISSING"


@pytest.mark.parametrize("target", ["membership", "selection"])
def test_active_registry_rejects_unsealed_member_changes(
    state, object_store, tmp_path, target,
):
    batch = _batch()
    second = dict(batch["methods"][0], method_key="valuation", title="估值条件")
    batch["methods"].append(second)
    release = KnowledgeMethodAbsorptionService(state, object_store).publish(
        _write(tmp_path, batch), inherit_existing=False,
    )
    first, second_member = release.members
    with state.transaction() as connection:
        if target == "membership":
            connection.execute(
                "UPDATE knowledge_skill_audited_registry_member SET effective_skill_id=? "
                "WHERE release_id=? AND member_ordinal=?",
                ("unsealed-method", release.release_id, first.member_ordinal),
            )
        else:
            row = connection.execute(
                "SELECT selection_row_json FROM knowledge_skill_audited_registry_member "
                "WHERE release_id=? AND member_ordinal=?",
                (release.release_id, second_member.member_ordinal),
            ).fetchone()
            replacement = json.loads(row[0])
            replacement["member_ordinal"] = first.member_ordinal
            connection.execute(
                "UPDATE knowledge_skill_audited_registry_member SET selection_row_json=? "
                "WHERE release_id=? AND member_ordinal=?",
                (json.dumps(replacement), release.release_id, first.member_ordinal),
            )
    provider = RepositoryKnowledgeSkillProvider(KnowledgeCompletionRepository(state), object_store)
    result = provider.select(release.source_run_id, KnowledgeSkillQuery(query="政策"))
    assert result.selected_count == 0
    assert result.reason_code == (
        "AUDITED_REGISTRY_MEMBERSHIP_DRIFT"
        if target == "membership" else "AUDITED_REGISTRY_SELECTION_DRIFT"
    )


def _retirement_service(tmp_path, state, objects):
    import shutil
    from pathlib import Path

    from astock.knowledge.source_retirement import KnowledgeSourceRetirementService
    from astock.settings import ProjectPaths

    configs = tmp_path / "configs"
    configs.mkdir(exist_ok=True)
    shutil.copyfile(
        Path(__file__).resolve().parents[2] / "configs" / "storage_lifecycle.yaml",
        configs / "storage_lifecycle.yaml",
    )
    runtime = tmp_path / "runtime"
    paths = ProjectPaths(
        root=tmp_path, runtime=runtime, objects=objects.root,
        parquet=runtime / "parquet", manifests=runtime / "manifests", state_db=state.path,
    )
    paths.ensure_directories()
    service = KnowledgeSourceRetirementService(paths, state, objects)
    service.methods.publish(_write(tmp_path, _batch()), inherit_existing=False)
    return service


def test_retirement_deletes_raw_objects_but_keeps_active_methods_and_research_parents(
    state, object_store, tmp_path, monkeypatch,
):
    service = _retirement_service(tmp_path, state, object_store)
    retired = object_store.put_bytes(b"retired source body")
    parent = object_store.put_bytes(b"live research parent")
    child = object_store.put_bytes(b"live research child")
    with state.transaction() as connection:
        connection.execute(
            "CREATE TABLE private_retirement_fixture("
            "input_id TEXT PRIMARY KEY, object_hash TEXT, "
            "parent_id TEXT REFERENCES private_retirement_fixture(input_id))"
        )
        connection.execute(
            "CREATE TABLE research_retirement_fixture("
            "source_id TEXT REFERENCES private_retirement_fixture(input_id))"
        )
        connection.executemany(
            "INSERT INTO private_retirement_fixture VALUES(?,?,?)",
            [("retired", retired.sha256, None), ("parent", parent.sha256, None),
             ("child", child.sha256, "parent")],
        )
        connection.execute("INSERT INTO research_retirement_fixture VALUES('child')")
    planned = service.retire()
    assert planned["status"] == "PLANNED"
    assert planned["candidate_object_count"] == 1
    assert object_store.verify(retired.sha256)
    audited_plans = []
    original_audit = service.lifecycle.audit

    def count_audit(plan):
        audited_plans.append(plan.plan_id)
        return original_audit(plan)

    monkeypatch.setattr(service.lifecycle, "audit", count_audit)
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["private_retirement_fixture"] == 1
    gc = result["gc"]
    assert isinstance(gc, dict)
    assert gc["deleted_file_count"] == 1
    assert audited_plans == [gc["plan_id"]]
    assert not object_store.verify(retired.sha256)
    assert object_store.verify(parent.sha256)
    assert object_store.verify(child.sha256)
    with state.connect() as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute(
            "SELECT COUNT(*) FROM private_retirement_fixture"
        ).fetchone()[0] == 2
    provider = service.methods.provider
    active_run_id = provider.default_run_id()
    assert active_run_id is not None
    selected = provider.select(
        active_run_id, KnowledgeSkillQuery(query="政策权责资金"),
    )
    assert selected.selected_count == 1
    assert selected.skills[0].reasoning_steps == _batch()["methods"][0]["reasoning_steps"]
    assert not (service.paths.runtime / "archive").exists()


def test_retired_legacy_inputs_need_no_second_semantic_review(state, object_store, tmp_path):
    service = _retirement_service(tmp_path, state, object_store)
    raw = object_store.put_bytes(b"obsolete collection intermediate")
    with state.transaction() as connection:
        connection.execute(
            "CREATE TABLE private_retired_pipeline_fixture(status TEXT, object_hash TEXT)"
        )
        connection.execute(
            "INSERT INTO private_retired_pipeline_fixture VALUES('NEEDS_REVIEW',?)",
            (raw.sha256,),
        )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["private_retired_pipeline_fixture"] == 1
    assert not object_store.verify(raw.sha256)
    active_run_id = service.methods.provider.default_run_id()
    assert active_run_id is not None
    assert service.methods.provider.status(active_run_id).status.value == "READY"


def test_retirement_requires_registered_intact_disposal_manifest(
    state, object_store, tmp_path,
):
    service = _retirement_service(tmp_path, state, object_store)
    forged = object_store.put_json({"objects": [], "receipt_hash": "f" * 64})
    with pytest.raises(ValueError, match="authorized knowledge retirement"):
        service.dispose_objects(forged.sha256)
    forged.path.write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="missing or corrupt"):
        service.dispose_objects(forged.sha256)


def test_explicit_disposal_rechecks_new_references(state, object_store, tmp_path):
    service = _retirement_service(tmp_path, state, object_store)
    raw = object_store.put_bytes(b"about to become research evidence")
    ObjectLifecycle(state, object_store.root).bind()
    plan = service.lifecycle.plan_object_disposal({raw.sha256}, reason="fixture retirement")
    assert plan.eligible_file_count == 1
    with state.transaction() as connection:
        connection.execute("CREATE TABLE research_new_reference(object_hash TEXT NOT NULL)")
        connection.execute("INSERT INTO research_new_reference VALUES(?)", (raw.sha256,))
    result = service.lifecycle.run(plan, confirm=True)
    assert result.deleted_file_count == 0
    assert any(reason.startswith("BECAME_REFERENCED:") for reason in result.skip_reasons)
    assert object_store.verify(raw.sha256)


@pytest.mark.parametrize("column", ["output_sha256", "payload_json"])
def test_disposal_preserves_live_digest_and_nested_json_references(
    state, object_store, tmp_path, column,
):
    service = _retirement_service(tmp_path, state, object_store)
    raw = object_store.put_bytes(b"shared with current report")
    value = raw.sha256 if column == "output_sha256" else json.dumps({
        "current": {"paragraph": raw.sha256},
    })
    with state.transaction() as connection:
        connection.execute(f"CREATE TABLE current_report_fixture({column} TEXT)")
        connection.execute("INSERT INTO current_report_fixture VALUES(?)", (value,))
    ObjectLifecycle(state, object_store.root).bind()
    plan = service.lifecycle.plan_object_disposal({raw.sha256}, reason="retired duplicate")
    assert plan.eligible_file_count == 0
    assert object_store.verify(raw.sha256)


def test_retirement_never_expands_ownership_by_equal_bytes(state, object_store, tmp_path):
    service = _retirement_service(tmp_path, state, object_store)
    shared = object_store.put_bytes(b"same public and private source body")
    with state.transaction() as connection:
        connection.execute("CREATE TABLE private_source_fixture(object_hash TEXT)")
        connection.execute("INSERT INTO private_source_fixture VALUES(?)", (shared.sha256,))
        connection.execute(
            "INSERT INTO source_snapshot_index("
            "snapshot_id,source_id,object_hash,fetched_at,availability_at,fetch_status) "
            "VALUES('official-kept','sse-official-web',?,'2026-01-01','2026-01-01','SUCCEEDED')",
            (shared.sha256,),
        )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["source_snapshot_index"] == 0
    with state.connect() as connection:
        assert connection.execute(
            "SELECT snapshot_id FROM source_snapshot_index WHERE snapshot_id='official-kept'"
        ).fetchone()
    assert object_store.verify(shared.sha256)


def test_private_family_selection_requires_identity_even_when_bytes_match(
    state, object_store, tmp_path,
):
    service = _retirement_service(tmp_path, state, object_store)
    shared = object_store.put_bytes(b"identical contents in two independent private sources")
    with state.transaction() as conn:
        conn.execute(
            "INSERT INTO knowledge_direct_run(run_id,input_hash,pipeline_version,stage,"
            "frozen_source_count,frozen_batch_count,manifest_object_hash,manifest_json,"
            "formal_committee_weight_allowed,created_at,updated_at) "
            "VALUES('test',?,'v1','INITIALIZED',1,1,?,'{}',0,'2026-01-01','2026-01-01')",
            (shared.sha256, shared.sha256),
        )
        conn.execute(
            "INSERT INTO knowledge_direct_source "
            "VALUES('test','direct-docx','DOCX',?,'2026-01-01')",
            (shared.sha256,),
        )
        for name, kind, rights in (
            ("chosen", "PRIVATE_DOCX", "LOCAL_PRIVATE_RESEARCH"),
            ("unrelated", "PRIVATE_DOCX", "LOCAL_PRIVATE_RESEARCH"),
            ("public", "PRIVATE_DOCX", "PUBLIC_REFERENCE_DATA"),
        ):
            conn.execute(
                "INSERT INTO source_snapshot_index(snapshot_id,source_id,object_hash,"
                "fetched_at,availability_at,fetch_status) "
                "VALUES(?,?,?,'2026-01-01','2026-01-01','SUCCEEDED')",
                (name, name, shared.sha256),
            )
            conn.execute(
                "INSERT INTO source_snapshot_detail(snapshot_id,mime,byte_size,rights_status) "
                "VALUES(?,'application/octet-stream',?,?)", (name, shared.byte_size, rights),
            )
            conn.execute(
                "INSERT INTO source_document(document_id,title,publisher,document_type,"
                "company_ids_json,published_at,effective_at,disclosure_id,source_url,"
                "rights_status,created_at) VALUES(?,?,'owner',?,'[]','2026-01-01',"
                "'2026-01-01',?,?,'PRIVATE_INTERNAL','2026-01-01')",
                (name, name, kind, name, f"private://{name}"),
            )
            conn.execute(
                "INSERT INTO document_snapshot VALUES(?,?,'2026-01-01')", (name, name),
            )
    assert _row_counts(service.retire())["source_snapshot_index"] == 0
    for unsupported in ("public", "nonexistent"):
        with pytest.raises(ValueError, match="unknown or non-private"):
            service.retire(source_ids=(unsupported,))
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True, source_ids=("chosen",))
    assert _row_counts(result)["source_document"] == 1
    assert _row_counts(result)["source_snapshot_index"] == 1
    with state.connect() as conn:
        assert {row[0] for row in conn.execute("SELECT snapshot_id FROM document_snapshot")} == {
            "unrelated", "public",
        }
    assert object_store.verify(shared.sha256)


def test_retirement_preserves_unrelated_private_document(state, object_store, tmp_path):
    service = _retirement_service(tmp_path, state, object_store)
    with state.transaction() as connection:
        connection.execute(
            "INSERT INTO source_document("
            "document_id,title,publisher,document_type,company_ids_json,published_at,"
            "effective_at,disclosure_id,source_url,rights_status,created_at) "
            "VALUES('unrelated','Unrelated user file','owner','PRIVATE_DOCX','[]',"
            "'2026-01-01','2026-01-01','unrelated','private://unrelated',"
            "'PRIVATE_INTERNAL','2026-01-01')"
        )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["source_document"] == 0
    with state.connect() as connection:
        assert connection.execute(
            "SELECT 1 FROM source_document WHERE document_id='unrelated'"
        ).fetchone()


def test_shared_headers_keep_only_explicitly_referenced_source_identity(
    state, object_store, tmp_path,
):
    from astock.knowledge.skill_audit import _register_artifact

    service = _retirement_service(tmp_path, state, object_store)
    headers = object_store.put_json({"content-type": "application/json"})
    kept = object_store.put_bytes(b"required source body")
    retired = object_store.put_bytes(b"unneeded source body")
    holder = object_store.put_json({"source_item_id": "kept"})
    research = object_store.put_json({"supporting_artifact_ids": ["typed-source-holder"]})
    with state.transaction() as connection:
        connection.execute(
            "CREATE TABLE private_identity_fixture("
            "source_item_id TEXT PRIMARY KEY, raw_object_hash TEXT, headers_hash TEXT)"
        )
        connection.executemany(
            "INSERT INTO private_identity_fixture VALUES(?,?,?)",
            [("kept", kept.sha256, headers.sha256),
             ("retired", retired.sha256, headers.sha256)],
        )
        _register_artifact(
            connection, artifact_id="typed-source-holder",
            artifact_type="KnowledgeTypedSourceHolder", schema_version="v1",
            object_hash=holder.sha256, input_hashes=[],
        )
        _register_artifact(
            connection, artifact_id="current-research",
            artifact_type="ResearchMemoArtifact", schema_version="v1",
            object_hash=research.sha256, input_hashes=[headers.sha256],
        )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["private_identity_fixture"] == 1
    with state.connect() as connection:
        assert [row[0] for row in connection.execute(
            "SELECT source_item_id FROM private_identity_fixture"
        )] == ["kept"]
        assert connection.execute(
            "SELECT 1 FROM artifact_registry WHERE artifact_id='typed-source-holder'"
        ).fetchone()
    assert object_store.verify(headers.sha256)
    assert object_store.verify(kept.sha256)
    assert object_store.verify(holder.sha256)
    assert not object_store.verify(retired.sha256)


@pytest.mark.parametrize("schema,locator", [
    ("semantic-admission-skill-v1", "argument_unit_ids"),
    ("visual-enhanced-knowledge-skill-v1", "argument_unit_id"),
    ("visual-enhanced-knowledge-skill-v1", "placement_ids"),
    ("visual-enhanced-knowledge-skill-v1", "visual_packet_artifact_ids"),
])
def test_legacy_method_source_locator_and_retired_cursor_do_not_pin_raw(
    state, object_store, tmp_path, schema, locator,
):
    from astock.knowledge.skill_audit import _register_artifact

    service = _retirement_service(tmp_path, state, object_store)
    envelope = object_store.put_json({
        "schema_version": schema, "core_principle": "embedded reasoning",
        "reasoning_steps": ["validate the operating thesis"],
        locator: ["source-au"] if locator.endswith("_ids") else "source-au",
        "evidence_ids": ["real-evidence"],
    })
    with state.transaction() as connection:
        connection.execute("CREATE TABLE private_test_locator(source_id TEXT PRIMARY KEY)")
        connection.executemany(
            "INSERT INTO private_test_locator VALUES(?)", [("source-au",), ("real-evidence",)],
        )
        _register_artifact(
            connection, artifact_id="historical-research-method",
            artifact_type="ResearchMemoArtifact", schema_version=schema,
            object_hash=envelope.sha256, input_hashes=[],
        )
        for scope in ("knowledge-distillation", "knowledge-drafts", "knowledge-zhihu-visual-run",
                      "research-run"):
            connection.execute(
                "INSERT INTO checkpoint(checkpoint_id,scope_type,scope_key,cursor_json,status,"
                "committed_at) VALUES(?,?,'namespace','{}','COMPLETE','2026-01-01')",
                (scope, scope),
            )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["checkpoint"] == 3
    with state.connect() as connection:
        assert [r[0] for r in connection.execute(
            "SELECT source_id FROM private_test_locator"
        )] == ["real-evidence"]
        assert connection.execute(
            "SELECT 1 FROM checkpoint WHERE scope_type='research-run'"
        ).fetchone()
    assert object_store.verify(envelope.sha256)


@pytest.mark.parametrize("schema,expected_deleted", [
    ("audited-knowledge-skill-registry-v2", 2),
    ("knowledge-method-absorption-run-v1", 2),
    ("other-research-envelope", 0),
])
def test_self_contained_method_provenance_is_not_a_raw_dependency(
    state, object_store, tmp_path, schema, expected_deleted,
):
    from astock.knowledge.skill_audit import _register_artifact

    service = _retirement_service(tmp_path, state, object_store)
    originals = {
        identity: object_store.put_bytes(identity.encode())
        for identity in ("old-namespace", "prior-release", "required-source")
    }
    envelope = object_store.put_json({
        "schema_version": schema,
        "self_contained": True,
        "source_run_id": "old-namespace",
        "source_registry_release_id": "prior-release",
        "supporting_source_ids": ["required-source"],
    })
    with state.transaction() as connection:
        connection.execute(
            "CREATE TABLE private_lineage_fixture("
            "source_item_id TEXT PRIMARY KEY, object_hash TEXT)"
        )
        connection.executemany(
            "INSERT INTO private_lineage_fixture VALUES(?,?)",
            [(identity, ref.sha256) for identity, ref in originals.items()],
        )
        _register_artifact(
            connection, artifact_id="current-method-envelope",
            artifact_type="ResearchMemoArtifact", schema_version=schema,
            object_hash=envelope.sha256, input_hashes=[],
        )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["private_lineage_fixture"] == expected_deleted
    assert object_store.verify(originals["required-source"].sha256)
    assert object_store.verify(originals["old-namespace"].sha256) == (expected_deleted == 0)
    assert object_store.verify(originals["prior-release"].sha256) == (expected_deleted == 0)


def test_finalized_sources_retire_after_migration_without_error_tombstones(tmp_path, object_store):
    import shutil
    import sqlite3
    from pathlib import Path

    from astock.core.state import StateStore
    from astock.knowledge.completion_service import KnowledgeCompletionService
    from tests.unit.test_knowledge_completion import _review_batch, _seed_minimal_direct_run

    originals = Path(__file__).resolve().parents[2] / "migrations"
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    for path in originals.glob("*.sql"):
        if path.name[:4] < "0080":
            shutil.copyfile(path, migrations / path.name)
    state = StateStore(tmp_path / "state.sqlite", migrations)
    state.migrate()
    run_id = _seed_minimal_direct_run(state, object_store)
    legacy = KnowledgeCompletionService(state, object_store)
    legacy.apply_review_batch(_review_batch(run_id))
    legacy.publish_registry(run_id)
    with pytest.raises(sqlite3.IntegrityError, match="finalized direct Skill source refs"):
        with state.transaction() as connection:
            connection.execute(
                "DELETE FROM knowledge_direct_final_source_ref WHERE run_id=?", (run_id,),
            )

    migration = originals / "0080_absorbed_knowledge_source_retirement.sql"
    shutil.copyfile(migration, migrations / migration.name)
    assert state.migrate() == ["0080"]
    assert state.migrate() == []
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        with state.transaction() as connection:
            connection.execute(
                "UPDATE knowledge_direct_final_source_ref SET paragraph_head='changed' "
                "WHERE run_id=?",
                (run_id,),
            )
    service = _retirement_service(tmp_path, state, object_store)
    plan = service.retire()
    assert plan["deleted_row_count"] == 0
    assert _row_counts(plan)["knowledge_direct_final_source_ref"] == 2
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result) == _row_counts(plan)
    for table in ("knowledge_direct_final_source_ref", "knowledge_direct_final_skill",
                  "knowledge_direct_review_decision", "knowledge_direct_shadow_bundle",
                  "knowledge_skill_registry_member", "knowledge_skill_registry_release"):
        assert _row_counts(result)[table] > 0
    with state.connect() as connection:
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        assert not connection.execute("SELECT 1 FROM knowledge_retired_skill_tombstone").fetchone()
        assert not connection.execute("SELECT 1 FROM knowledge_direct_final_source_ref").fetchone()
    provider = service.methods.provider
    active_run_id = provider.default_run_id()
    assert active_run_id is not None
    assert provider.status(active_run_id).status.value == "READY"


def test_visual_pack_retirement_requires_exact_ownership_and_preserves_live_inputs(
    state, object_store, tmp_path,
):
    from astock.knowledge.skill_audit import _register_artifact

    service = _retirement_service(tmp_path, state, object_store)
    prefix = "VisualEvidencePack:visual-evidence-pack:"
    version = "visual-evidence-pack-v1"
    packs = [
        (prefix + "retired", "VisualEvidencePack", version, "retired-au"),
        (prefix + "current", "VisualEvidencePack", version, "current-au"),
        (prefix + "other-type", "VisualAssessment", version, "other-type-au"),
        (prefix + "other-schema", "VisualEvidencePack", "other-schema", "other-schema-au"),
        ("external-pack", "VisualEvidencePack", version, "other-id-au"),
    ]
    with state.transaction() as connection:
        connection.execute("CREATE TABLE private_arguments(argument_unit_id TEXT PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE research_visual_evidence("
            "pack TEXT REFERENCES artifact_registry(artifact_id))"
        )
        for artifact_id, kind, schema, argument_id in packs:
            pack = object_store.put_json({"argument_unit_ids": [argument_id]})
            _register_artifact(
                connection, artifact_id=artifact_id, artifact_type=kind, schema_version=schema,
                object_hash=pack.sha256, input_hashes=[],
            )
            connection.execute("INSERT INTO private_arguments VALUES(?)", (argument_id,))
        connection.execute("INSERT INTO research_visual_evidence VALUES(?)", (prefix + "current",))
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["private_arguments"] == 1
    with state.connect() as connection:
        remaining = {row[0] for row in connection.execute(
            "SELECT artifact_id FROM artifact_registry"
        )}
        assert set(row[0] for row in packs) & remaining == {row[0] for row in packs[1:]}
        assert {row[0] for row in connection.execute("SELECT * FROM private_arguments")} == {
            row[3] for row in packs[1:]
        }
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("race_phase", ["receipt_preparation", "final_delete"])
def test_retirement_rejects_snapshot_changed_by_concurrent_research(
    state, object_store, tmp_path, monkeypatch, race_phase,
):
    import sqlite3

    service = _retirement_service(tmp_path, state, object_store)
    body = object_store.put_bytes(b"research claimed this source during retirement")
    with state.transaction() as c:
        c.execute("CREATE TABLE private_snapshot_race(input_id TEXT PRIMARY KEY, object_hash TEXT)")
        c.execute("INSERT INTO private_snapshot_race VALUES('input',?)", (body.sha256,))
        c.execute("CREATE TABLE research_snapshot_race("
                  "input_id REFERENCES private_snapshot_race(input_id))")
    ObjectLifecycle(state, object_store.root).bind()
    install = service.archive._install_protected_temp
    snapshot_count = 0

    def concurrent_consumer(connection, protected):
        nonlocal snapshot_count
        install(connection, protected)
        snapshot_count += 1
        race_at = 1 if race_phase == "receipt_preparation" else 2
        if snapshot_count != race_at:
            return
        with state.transaction() as writer:
            writer.execute("INSERT INTO research_snapshot_race VALUES('input')")

    monkeypatch.setattr(service.archive, "_install_protected_temp", concurrent_consumer)
    if race_phase == "receipt_preparation":
        with pytest.raises(ValueError, match="knowledge retirement changed while preparing"):
            service.retire(confirm=True)
    else:
        with pytest.raises(sqlite3.OperationalError) as busy:
            service.retire(confirm=True)
        assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
    assert snapshot_count == 2
    assert object_store.verify(body.sha256)
    with state.connect() as c:
        assert c.execute("SELECT input_id FROM private_snapshot_race").fetchone()[0] == "input"
        assert c.execute("SELECT input_id FROM research_snapshot_race").fetchone()[0] == "input"
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_old_research_reads_frozen_method_without_training_rows(state, object_store, tmp_path):
    from astock.knowledge.skill_audit import _register_artifact, historical_method_registries

    service = _retirement_service(tmp_path, state, object_store)
    with state.connect() as connection:
        active = service._active_release(connection)
    source = object_store.put_bytes(b"historical training source")
    direct = object_store.put_bytes(b"independent research original")
    skill_id = "semantic-admitted:fixture"
    skill_aid = "SemanticAdmissionSkill:" + skill_id
    skill = object_store.put_json({
        "schema_version": "semantic-admission-skill-v1", "final_skill_id": skill_id,
        "core_principle": "Compare working capital", "reasoning_steps": ["Evaluate changes"],
        "community_source_only": True, "formal_committee_weight_allowed": False,
        "argument_unit_ids": ["training", "direct"],
    })
    release_id = "knowledge-semantic-admission:fixture"
    release_aid = "knowledge-semantic-admission-release:fixture"
    release = object_store.put_json({
        "schema_version": "semantic-admission-registry-release-v1", "release_id": release_id,
        "base_run_id": active["source_run_id"], "release_artifact_id": release_aid,
        "formal_committee_weight_allowed": False,
        "members": [{"final_skill_id": skill_id, "skill_object_hash": skill.sha256,
                     "skill_artifact_id": skill_aid}],
    })
    research = object_store.put_json({
        "registry_release_id": release_id, "final_skill_id": skill_id, "argument_unit_id": "direct",
    })
    with state.transaction() as c:
        c.execute("CREATE TABLE private_training_fixture("
                  "argument_unit_id TEXT PRIMARY KEY, object_hash TEXT)")
        c.executemany("INSERT INTO private_training_fixture VALUES(?,?)",
                      [("training", source.sha256), ("direct", direct.sha256)])
        for identity, kind, schema, obj, inputs in (
            (skill_aid, "SemanticAdmissionSkill", "semantic-admission-skill-v1",
             skill, [source.sha256]),
            (release_aid, "SemanticAdmissionRelease", "semantic-admission-registry-release-v1",
             release, [skill.sha256]),
            ("historic:investigation", "ResearchRunInputManifest", "v1",
             research, [release.sha256]),
        ):
            _register_artifact(c, artifact_id=identity, artifact_type=kind, schema_version=schema,
                               object_hash=obj.sha256, input_hashes=inputs)
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True)
    assert _row_counts(result)["private_training_fixture"] == 1
    assert not object_store.verify(source.sha256)
    assert all(object_store.verify(x.sha256) for x in (direct, skill, release, research))
    with state.connect() as c:
        assert historical_method_registries(c, object_store, object_hash=release.sha256)[0][1][
            "release_id"
        ] == release_id
        assert not c.execute("PRAGMA foreign_key_check").fetchall()


def test_frozen_research_namespace_requires_registered_method_binding(
    state, object_store, tmp_path,
):
    from astock.knowledge.skill_audit import _register_artifact

    service = _retirement_service(tmp_path, state, object_store)
    registry = object_store.put_bytes(b"sealed registry")
    registered = {"method:release": registry.sha256}
    cases = {}
    with state.transaction() as connection:
        for key, binding, raw_id in (
            ("bound", "method:release", "independent"),
            ("unbound", "other:release", "external"),
        ):
            body = object_store.put_json({
                "schema_version": "research-run-input-manifest-v1",
                "knowledge_run_id": "source:run", "evidence_id": raw_id,
                "resolved_artifact_ids": {"knowledge_registry": binding},
            })
            cases[key] = body.sha256
            registered[key] = body.sha256
            _register_artifact(
                connection, artifact_id=key, artifact_type="ResearchRunInputManifest",
                schema_version="research-run-input-manifest-v1", object_hash=body.sha256,
                input_hashes=[registry.sha256],
            )
        fields = service._frozen_provider_namespaces(
            connection, "source:run", {"old-release": registry.sha256}, registered,
        )
    assert fields == {cases["bound"]: "knowledge_run_id"}
    assert service._retaining_identities(
        registered, {cases["bound"]}, set(), set(), fields,
    ) == {"independent"}
    assert service._retaining_identities(
        registered, {cases["unbound"]}, set(), set(), fields,
    ) == {"source:run", "external"}


def test_retry_retires_only_owner_authorized_private_ingestion_metadata(
    state, object_store, tmp_path,
):
    from astock.knowledge.skill_audit import _register_artifact

    service = _retirement_service(tmp_path, state, object_store)
    sources = ("book:fixture", "zhihu-export:fixture")
    pdf_a, pdf_b, docx, external = (
        object_store.put_bytes(name.encode()) for name in ("pdf-a", "pdf-b", "docx", "external")
    )
    captures = [
        (sources[0], "private-pdf:a:" + pdf_a.sha256, pdf_a),
        (sources[0], "private-pdf:b:" + pdf_b.sha256, pdf_b),
        (sources[1], "private-docx:c:" + docx.sha256, docx),
        ("financial:unrelated", "financial:capture", external),
    ]
    # The earlier confirmed version had already deleted all private document rows.
    receipt = object_store.put_json({
        "schema_version": "knowledge-source-purge-v1", "status": "RETIRED",
        "retirement_basis": "OWNER_AUTHORIZED_RETIRED_SOURCE_PIPELINES",
        "explicit_private_source_ids": list(sources),
    })
    manifest = object_store.put_json({
        "receipt_hash": receipt.sha256,
        "objects": [pdf_a.sha256, pdf_b.sha256, docx.sha256],
    })
    with state.transaction() as c:
        _register_artifact(
            c, artifact_id="knowledge-source-purge:" + receipt.sha256,
            artifact_type="KnowledgeSourcePurgeReceipt", schema_version="v1",
            object_hash=manifest.sha256, input_hashes=[receipt.sha256],
        )
        for owner, snapshot, body in captures:
            c.execute(
                "INSERT INTO source_snapshot_index VALUES(?,?,?,"
                "'2026-01-01','2026-01-01','SUCCEEDED')",
                (snapshot, owner, body.sha256),
            )
            c.execute(
                "INSERT INTO source_snapshot_detail(snapshot_id,mime,byte_size,rights_status) "
                "VALUES(?,'application/octet-stream',?,?)", (snapshot, body.byte_size,
                    "LOCAL_PRIVATE_RESEARCH" if owner in sources else "PUBLIC_REFERENCE_DATA"),
            )
            c.execute(
                "INSERT INTO point_in_time_metadata(pit_id,source_id,source_snapshot_id,"
                "ingested_at,available_to_system_at,point_in_time_status,availability_basis,"
                "pit_json,created_at) VALUES(?,?,?,'2026-01-01','2026-01-01',"
                "'NOT_PIT_SAFE','FETCH_OBSERVED','{}','2026-01-01')",
                ("pit:" + snapshot, "source:" + snapshot, snapshot),
            )
            pit = object_store.put_json({
                "schema_version": "1.0", "pit_id": "pit:" + snapshot,
                "source_snapshot_id": snapshot, "source_id": "source:" + snapshot,
                "created_at": "2026-01-01T00:00:00Z",
                "point_in_time_status": "NOT_PIT_SAFE", "availability_basis": "FETCH_OBSERVED",
            })
            c.execute("UPDATE point_in_time_metadata SET pit_json=? WHERE pit_id=?",
                      (object_store.get_bytes(pit.sha256).decode(), "pit:" + snapshot))
            _register_artifact(
                c, artifact_id="PointInTimeMetadata:pit:" + snapshot,
                artifact_type="PointInTimeMetadata", schema_version="1.0",
                object_hash=pit.sha256, input_hashes=[body.sha256],
            )
        c.execute(
            "INSERT INTO point_in_time_metadata(pit_id,source_id,ingested_at,"
            "available_to_system_at,"
            "point_in_time_status,availability_basis,pit_json,created_at) VALUES("
            "'standalone','financial:standalone','2026-01-01','2026-01-01',"
            "'NOT_PIT_SAFE','FETCH_OBSERVED','{}','2026-01-01')"
        )
    with pytest.raises(ValueError, match="unknown or non-private"):
        service.retire(source_ids=(sources[1],))
    with state.transaction() as c:
        c.execute("UPDATE source_snapshot_detail SET rights_status='PUBLIC_REFERENCE_DATA' "
                  "WHERE snapshot_id=?", (captures[1][1],))
    with pytest.raises(ValueError, match="unknown or non-private"):
        service.retire(source_ids=sources)
    with state.transaction() as c:
        c.execute("UPDATE source_snapshot_detail SET rights_status='LOCAL_PRIVATE_RESEARCH' "
                  "WHERE snapshot_id=?", (captures[1][1],))
        c.execute("CREATE TABLE research_pit_consumer("
                  "pit_id TEXT REFERENCES point_in_time_metadata(pit_id))")
        c.execute("INSERT INTO research_pit_consumer VALUES(?)", ("pit:" + captures[0][1],))
        report = object_store.put_json({
            "schema_version": "1.0", "phase": "PHASE_2", "report_id": "phase2-acceptance:test",
            "private_book_sample": {
                "source_id": sources[0], "file_sha256": pdf_b.sha256,
                "processing_status": "SAMPLE_ONLY",
            },
            "official_sample": {
                "document_id": "official", "snapshot_object_sha256": external.sha256,
            },
        })
        _register_artifact(
            c, artifact_id="Phase2AcceptanceReport:phase2-acceptance:test",
            artifact_type="Phase2AcceptanceReport", schema_version="1.0",
            object_hash=report.sha256, input_hashes=[pdf_b.sha256, external.sha256],
        )
    ObjectLifecycle(state, object_store.root).bind()
    result = service.retire(confirm=True, source_ids=sources)
    assert not object_store.verify(report.sha256)
    assert _row_counts(result)["point_in_time_metadata"] == 2
    assert _row_counts(result)["source_snapshot_index"] == 2
    assert object_store.verify(pdf_a.sha256)
    assert object_store.verify(external.sha256)
    assert not object_store.verify(pdf_b.sha256)
    assert not object_store.verify(docx.sha256)
    with state.transaction() as c:
        c.execute("DELETE FROM research_pit_consumer")
    final = service.retire(confirm=True, source_ids=sources)
    assert _row_counts(final)["point_in_time_metadata"] == 1
    assert not object_store.verify(pdf_a.sha256)
    repeated = service.retire(source_ids=sources)
    assert repeated["candidate_object_count"] == 0
    assert sum(_row_counts(repeated).values()) == 0
    with state.connect() as c:
        assert [x[0] for x in c.execute("SELECT snapshot_id FROM source_snapshot_index")] == [
            "financial:capture",
        ]
        assert [r[0] for r in c.execute(
            "SELECT artifact_id FROM artifact_registry WHERE type='PointInTimeMetadata'"
        )] == ["PointInTimeMetadata:pit:financial:capture"]
        assert {row[0] for row in c.execute("SELECT pit_id FROM point_in_time_metadata")} == {
            "pit:financial:capture", "standalone",
        }
        assert not c.execute("PRAGMA foreign_key_check").fetchall()

