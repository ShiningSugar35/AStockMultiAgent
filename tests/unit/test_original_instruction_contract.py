from __future__ import annotations

import re
import tomllib
from pathlib import Path

import yaml

from astock import __version__
from astock.schemas import (
    AuthorCollectionCoverageReport,
    AuthorSkillCoverage,
    CollectionCheckpoint,
    CommitteeAccessPolicy,
    ContextBudgetReport,
    DataQualityReport,
    HoldingReviewPack,
    PositionActionProposal,
    PositionMonitoringPlan,
    ReplayQuality,
    RunManifest,
    RunMode,
    SourceAccessDecision,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _fields(model: type) -> set[str]:
    return set(model.model_fields)


def test_runtime_version_matches_package_metadata() -> None:
    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project = tomllib.loads(pyproject)["project"]
    assert project["version"] == __version__


def test_root_documents_separate_current_plan_and_accepted_facts() -> None:
    retired_design = PROJECT_ROOT / "低成本A股多Agent投研系统方案.md"
    plan = (PROJECT_ROOT / "开发计划.md").read_text(encoding="utf-8")
    acceptance = (PROJECT_ROOT / "进度验收.md").read_text(encoding="utf-8")
    assert not retired_design.exists()
    for required in (
        "本文件只保存尚未完成的工作",
    ):
        assert required in plan
    manifest = yaml.safe_load(
        (PROJECT_ROOT / "planning/work_packages_v1.yaml").read_text(encoding="utf-8")
    )
    packages = manifest["work_packages"]
    headings = re.findall(r"^#{2,3} (WP-\d{2})：", plan, flags=re.MULTILINE)
    assert headings == [item["id"] for item in packages]
    assert all(item["status"] in manifest["rules"]["allowed_statuses"] for item in packages)
    if packages:
        assert "NO OPEN DEVELOPMENT WORK PACKAGES" not in plan
    else:
        assert "NO OPEN DEVELOPMENT WORK PACKAGES" in plan or "无未完成开发任务" in plan
    for completed_history in (
        "External Dependency Resilience v1",
        "Portfolio & Holding Decision Skills v1",
        "PHD-1",
        "PHD-7",
        "Phase 5：COMPLETE",
        "composite registry",
        "Priority 1：可恢复的单股票 Research Runtime",
    ):
        assert completed_history not in plan
    assert not (PROJECT_ROOT / "验收报告.md").exists()
    for required in (
        "LATEST VERIFIED SNAPSHOT",
        "任务：",
        "本次结论",
        "验证结果",
    ):
        assert required in acceptance
    for historical_detail in (
        "Phase 5 采集覆盖",
        "三位知乎作者真实视觉证据与视觉增强 Skill",
        "COMPOSITE_REGISTRY_READY",
        "《价值投资功法》视觉证据链",
        "OpenCode 边界",
    ):
        assert historical_detail not in acceptance


def test_release_closeout_workflow_is_machine_enforced() -> None:
    agents = (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    plan = (PROJECT_ROOT / "开发计划.md").read_text(encoding="utf-8")
    acceptance = (PROJECT_ROOT / "进度验收.md").read_text(encoding="utf-8")
    for required in (
        "产品release须发布后文档归档、计划零残留和终局核验，再docs-only closeout",
        "tag commit == release baseline commit",
        "origin/main == closeout commit",
        "不要求发布后HEAD==tag",
        "最终Review后才long_run_complete",
        "无 GitHub Release / 纯文档流程任务不得形成自引用提交循环",
        "一次 final closeout commit/push 即可",
        "维护修复默认 owned-change commit/push，不自动 tag/Release",
        "卫生/清理：唯一现行实现",
        "临时放.scratchpad/<任务>",
        "L0文档跑合同/diff",
        "不为L0/L1机械全跑",
    ):
        assert required in agents
    assert "本文件只保存尚未完成的工作" in plan
    assert "独立长期运行/数据义务" not in plan
    # Runtime enablement boundaries are owned by AGENTS, not duplicated as plan items.
    assert "外部资格是enablement" in agents
    assert "计划只留未完项" in agents
    assert "验收仅最近任务" in agents
    assert "验收报告.md" not in agents
    assert "v0.2.0 最终正式发布仍必须" not in acceptance
    assert "本次结论" in acceptance
    assert "验证结果" in acceptance


def test_original_instruction_public_schemas_keep_all_required_fields() -> None:
    expected = {
        SourceAccessDecision: {
            "source_id",
            "requested_capability",
            "selected_transport",
            "selection_reason",
            "fallback_chain",
            "request_started_at",
            "request_finished_at",
            "result_hash",
            "failure_class",
            "rate_limit_state",
        },
        ContextBudgetReport: {
            "selected_skills",
            "selected_artifacts",
            "artifact_byte_size",
            "estimated_text_tokens",
            "full_documents_to_open",
            "evidence_excerpts_to_open",
            "expected_browser_steps",
            "expected_mcp_calls",
            "expected_api_calls",
            "duplicate_inputs_avoided",
        },
        AuthorSkillCoverage: {
            "author_id",
            "source_snapshot_ids",
            "selection_skill_coverage",
            "entry_skill_coverage",
            "holding_skill_coverage",
            "add_skill_coverage",
            "trim_skill_coverage",
            "exit_skill_coverage",
            "risk_skill_coverage",
            "evidence_count_by_stage",
            "coverage_status",
            "missing_stages",
            "review_status",
        },
        PositionMonitoringPlan: {
            "position_id",
            "company_id",
            "decision_id",
            "thesis_summary",
            "entry_assumptions",
            "holding_horizon",
            "key_value_drivers",
            "validation_metrics",
            "monitoring_sources",
            "monitoring_cadence",
            "price_rules",
            "fundamental_rules",
            "event_rules",
            "add_conditions",
            "trim_conditions",
            "exit_conditions",
            "invalidation_conditions",
            "manual_information_needs",
            "last_review_at",
            "next_review_at",
            "skill_versions",
            "evidence_snapshot_id",
        },
        HoldingReviewPack: {
            "position_id",
            "as_of",
            "new_market_data",
            "new_disclosures",
            "new_regulatory_events",
            "new_industry_data",
            "new_news_leads",
            "manual_evidence_updates",
            "thesis_strength_change",
            "risk_change",
            "triggered_rules",
            "unresolved_conflicts",
            "recommended_action",
            "action_confidence",
            "evidence_ids",
            "next_review_conditions",
        },
        AuthorCollectionCoverageReport: {
            "discovered_count",
            "scheduled_count",
            "success_count",
            "failed_count",
            "restricted_count",
            "skipped_duplicate_count",
            "updated_count",
            "missing_count",
            "last_page_or_cursor",
            "terminal_condition",
        },
        CollectionCheckpoint: {
            "author",
            "content_type",
            "listing_page",
            "listing_cursor",
            "content_id",
            "comment_page",
            "comment_cursor",
            "nested_reply_cursor",
        },
    }
    for model, required in expected.items():
        assert required <= _fields(model)
    quality_fields = _fields(DataQualityReport)
    assert {
        "requested_start",
        "requested_end",
        "actual_start",
        "actual_end",
        "bar_count",
        "missing_sessions",
        "duplicate_bars",
        "ohlc_errors",
        "volume_unit",
        "adjustment_mode",
        "timestamp_semantics",
        "provider_latency_ms",
        "provider_status",
    } <= quality_fields


def test_codex_committee_replay_and_real_order_boundaries_are_executable_contracts() -> None:
    assert set(ReplayQuality) == {
        ReplayQuality.DUAL_SOURCE_5M_VERIFIED,
        ReplayQuality.SINGLE_SOURCE_5M,
        ReplayQuality.PROVIDER_1H_APPROX,
        ReplayQuality.DAILY_OPEN_MODEL,
        ReplayQuality.DAILY_CLOSE_MODEL,
        ReplayQuality.DAILY_CONSERVATIVE,
        ReplayQuality.UNREPLAYABLE,
    }
    assert RunMode.CODEX_INTERACTIVE in set(RunMode)
    assert RunMode.DETERMINISTIC in set(RunMode)
    assert "status" in _fields(RunManifest)
    committee = CommitteeAccessPolicy()
    assert not any(
        (
            committee.network_access,
            committee.api_access,
            committee.mcp_access,
            committee.browser_access,
            committee.full_document_access,
            committee.new_research_allowed,
        )
    )
    assert committee.missing_evidence_action == "NEEDS_INFO"
    assert PositionActionProposal.model_fields["requires_user_confirmation"].default is True


def test_python_runtime_dependency_and_private_material_boundaries() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["requires-python"] == ">=3.12,<3.13"
    dependencies = "\n".join(project["project"]["dependencies"]).lower()
    assert "finrobot" not in dependencies
    ignored = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("runtime/**", "*.pdf", "*.doc", "*.docx", "cookies/", "browser-profile/"):
        assert pattern in ignored
