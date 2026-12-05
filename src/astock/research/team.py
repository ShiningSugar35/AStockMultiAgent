"""Deterministic orchestration for full-market, team-style investment research."""

from __future__ import annotations

import ctypes
import os
import platform
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import yaml

from astock.candidates.financial_policy import financial_pack_is_candidate_eligible
from astock.core.artifact_reading import decode_registered_artifact
from astock.core.errors import StorageError
from astock.core.hashing import content_hash
from astock.core.object_lifecycle import guard_object_references
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents.repository import DocumentRepository
from astock.evidence.repository import EvidenceRepository
from astock.research.debate_evaluation import QualityPolicy
from astock.research.policy import load_default_current_research_policy
from astock.research.role_context import (
    REVIEW_ANCHORS,
    RoleFieldError,
    StructuredReview,
    evidence_window,
    project_evidence,
    role_method,
    validate_review,
)
from astock.schemas.evidence import ClaimEvidenceBundle, Evidence, EvidenceGrade
from astock.schemas.financial import (
    FinancialCoverageStatus,
    FinancialGapType,
    FinancialIntegrityEvidencePack,
)
from astock.schemas.full_research import (
    ChallengerAssessment,
    CompanyFundamentalSnapshot,
    FinancialQualityAssessment,
    GovernanceAssessment,
    IndustryResearchOutcome,
    MacroResearchOutcome,
    NewsEventResearchPack,
    QuantFactorResearchPack,
)
from astock.schemas.institutional_research import ValuationPack
from astock.schemas.policy_transmission import (
    contains_complete_statement,
    policy_public_fact_search,
)
from astock.schemas.research_acquisition import (
    CurrentResearchAcquisitionReport,
    CurrentResearchAcquisitionStatus,
)
from astock.schemas.research_seeds import ResearchSeedReport
from astock.schemas.research_team import (
    FullResearchInputReadinessReport,
    FullResearchInputReadinessRequest,
    FullResearchInputReadinessStatus,
    HardwareBudget,
    MarketContextPack,
    PolicyRegimeProfile,
    ResearchCoverageReport,
    ResearchCoverageRequest,
    ResearchCoverageScore,
    ResearchExecutionBackend,
    ResearchResourceClass,
    ResearchRoleOutput,
    ResearchRoleResult,
    ResearchTaskRole,
    ResearchTeamDepth,
    ResearchTeamPlan,
    ResearchTeamScope,
    ResearchTeamTask,
    ResearchTeamTaskState,
)
from astock.schemas.runs import RunStatus
from astock.schemas.technical import TechnicalIndicatorSnapshot


@dataclass(frozen=True, slots=True)
class ResearchTeamPolicy:
    policy_version: str
    default_backend: ResearchExecutionBackend
    automatic_resolution_budget_seconds: int
    background_service_required: bool
    on_demand_only: bool
    required_checks: tuple[str, ...]
    company_required_checks: tuple[str, ...]
    hardware: dict[ResearchResourceClass, dict[str, int]]
    manual_candidate_fallback_allowed: bool
    skill_share_gate_enabled: bool
    reserve_blind_market_tranche: bool
    max_breadth_challenger_seeds: int
    max_long_horizon_value_seeds: int
    breadth_min_market_score_ratio: float
    breadth_max_boards_per_domain: int
    expert_overlay_max_priority_bonus: float
    universal_coverage_minimum: float
    industry_coverage_minimum: float
    evidence_coverage_minimum: float


def load_research_team_policy(path: Path) -> ResearchTeamPolicy:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != "research-team-policy-v1":
        raise ValueError("Unsupported research-team policy")
    execution = raw.get("execution")
    acquisition = raw.get("acquisition")
    discovery = raw.get("discovery")
    coverage = raw.get("coverage")
    gate = raw.get("recommendation_gate")
    safety = raw.get("safety")
    if not all(
        isinstance(item, dict)
        for item in (execution, acquisition, discovery, coverage, gate, safety)
    ):
        raise ValueError("research-team policy sections are invalid")
    assert isinstance(execution, dict)
    assert isinstance(acquisition, dict)
    assert isinstance(discovery, dict)
    assert isinstance(coverage, dict)
    assert isinstance(gate, dict)
    assert isinstance(safety, dict)

    def validated_checks(key: str) -> tuple[str, ...]:
        checks = tuple(str(item) for item in gate.get(key, []))
        if not checks or len(checks) != len(set(checks)):
            raise ValueError(f"recommendation gate {key} must be non-empty and unique")
        if "TEAM_DAG_COMPLETE" not in checks:
            checks = (*checks, "TEAM_DAG_COMPLETE")
        return checks

    required_checks = validated_checks("required_checks")
    company_required_checks = validated_checks("company_required_checks")

    resource_fields = {
        "provider_workers": "market_fetch_workers_by_resource",
        "agent_workers": "agent_workers_by_resource",
        "duckdb_threads": "duckdb_threads_by_resource",
        "max_parallel_companies": "max_parallel_companies_by_resource",
        "max_deep_candidates": "max_deep_candidates_by_resource",
    }
    hardware: dict[ResearchResourceClass, dict[str, int]] = {
        item: {} for item in ResearchResourceClass
    }
    for output_name, source_name in resource_fields.items():
        mapping = acquisition.get(source_name)
        if not isinstance(mapping, dict):
            raise ValueError(f"missing acquisition resource mapping: {source_name}")
        for resource_class in ResearchResourceClass:
            value = int(mapping.get(resource_class.value, 0))
            if value <= 0:
                raise ValueError(f"invalid {source_name} for {resource_class.value}")
            hardware[resource_class][output_name] = value

    if "automatic_resolution_budget_seconds" in execution:
        raise ValueError(
            "research-team policy must not duplicate "
            "the current-research automatic resolution budget"
        )
    current_research_policy = load_default_current_research_policy(path.parent.parent)
    canonical_budget = current_research_policy.automatic_resolution_budget_seconds
    policy = ResearchTeamPolicy(
        policy_version=str(raw.get("policy_version") or ""),
        default_backend=ResearchExecutionBackend(str(execution.get("default_backend"))),
        automatic_resolution_budget_seconds=canonical_budget,
        background_service_required=bool(execution.get("background_service_required")),
        on_demand_only=bool(execution.get("on_demand_only")),
        required_checks=required_checks,
        company_required_checks=company_required_checks,
        hardware=hardware,
        manual_candidate_fallback_allowed=bool(safety.get("manual_candidate_fallback_allowed")),
        skill_share_gate_enabled=bool(discovery.get("skill_share_gate_enabled")),
        reserve_blind_market_tranche=bool(discovery.get("reserve_blind_market_tranche")),
        max_breadth_challenger_seeds=int(discovery.get("max_breadth_challenger_seeds", 0)),
        max_long_horizon_value_seeds=int(discovery.get("max_long_horizon_value_seeds", 0)),
        breadth_min_market_score_ratio=float(discovery.get("breadth_min_market_score_ratio", 0.0)),
        breadth_max_boards_per_domain=int(discovery.get("breadth_max_boards_per_domain", 1)),
        expert_overlay_max_priority_bonus=float(
            discovery.get("expert_overlay_max_priority_bonus", 0.0)
        ),
        universal_coverage_minimum=float(coverage.get("universal_minimum", 0.0)),
        industry_coverage_minimum=float(coverage.get("industry_minimum", 0.0)),
        evidence_coverage_minimum=float(coverage.get("evidence_minimum", 0.0)),
    )
    if not policy.policy_version:
        raise ValueError("research-team policy_version is required")
    if policy.automatic_resolution_budget_seconds <= 0:
        raise ValueError("automatic resolution budget must be positive")
    if policy.background_service_required:
        raise ValueError("current research-team policy must not require a background service")
    if not policy.on_demand_only:
        raise ValueError("current research-team policy must be on-demand")
    if policy.manual_candidate_fallback_allowed:
        raise ValueError("manual candidate fallback must be disabled")
    if policy.skill_share_gate_enabled:
        raise ValueError("author-relative Skill share gate has been retired")
    if not policy.reserve_blind_market_tranche:
        raise ValueError("blind market tranche reservation must remain enabled")
    if not 0 <= policy.max_breadth_challenger_seeds <= 20:
        raise ValueError("breadth challenger seed budget is outside governance bounds")
    if not 0 <= policy.max_long_horizon_value_seeds <= 30:
        raise ValueError("long-horizon value seed budget is outside governance bounds")
    if not 0 <= policy.breadth_min_market_score_ratio <= 1:
        raise ValueError("breadth challenger market-score ratio is outside 0..1")
    if not 1 <= policy.breadth_max_boards_per_domain <= 8:
        raise ValueError("breadth challenger board bound is outside governance bounds")
    if not 0 <= policy.expert_overlay_max_priority_bonus <= 0.25:
        raise ValueError("expert overlay bonus is outside the governance bound")
    if coverage.get("private_skill_gates_recommendation") is not False:
        raise ValueError("private Skill coverage must remain edge-only")
    for value in (
        policy.universal_coverage_minimum,
        policy.industry_coverage_minimum,
        policy.evidence_coverage_minimum,
    ):
        if not 0 <= value <= 100:
            raise ValueError("research coverage minimum is outside 0..100")
    return policy


def _physical_memory_gib() -> float | None:
    if platform.system() == "Windows":

        class MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MemoryStatusEx()
        status.dwLength = ctypes.sizeof(MemoryStatusEx)
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            return status.ullTotalPhys / (1024**3)
        except (AttributeError, OSError):
            return None
    try:
        sysconf_object = getattr(os, "sysconf", None)
        if not callable(sysconf_object):
            return None
        sysconf = cast(Any, sysconf_object)
        pages = int(sysconf("SC_PHYS_PAGES"))
        page_size = int(sysconf("SC_PAGE_SIZE"))
        if pages <= 0 or page_size <= 0:
            return None
        return pages * page_size / (1024**3)
    except (AttributeError, OSError, ValueError):
        return None


def detect_hardware_budget(
    policy: ResearchTeamPolicy,
    *,
    cpu_count: int | None = None,
    memory_gib: float | None = None,
    created_at: datetime | None = None,
) -> HardwareBudget:
    cpu = max(1, int(cpu_count or os.cpu_count() or 1))
    memory = memory_gib if memory_gib is not None else _physical_memory_gib()
    if cpu <= 4 or (memory is not None and memory < 16):
        resource_class = ResearchResourceClass.LOW_RESOURCE
    elif cpu >= 16 and memory is not None and memory >= 32:
        resource_class = ResearchResourceClass.HIGH_RESOURCE
    else:
        resource_class = ResearchResourceClass.STANDARD
    selected = policy.hardware[resource_class]
    return HardwareBudget(
        resource_class=resource_class,
        created_at=created_at or datetime.now(UTC),
        cpu_count=cpu,
        memory_gib=round(memory, 2) if memory is not None else None,
        provider_workers=selected["provider_workers"],
        agent_workers=selected["agent_workers"],
        duckdb_threads=selected["duckdb_threads"],
        max_parallel_companies=selected["max_parallel_companies"],
        max_deep_candidates=selected["max_deep_candidates"],
    )


def role_artifact_id(model: ResearchRoleOutput | ResearchRoleResult, object_hash: str) -> str:
    fields = {"plan_id": model.plan_id, "task_id": model.task_id, "object_hash": object_hash}
    if isinstance(model, ResearchRoleOutput):
        fields["output_contract"] = model.output_contract
    else:
        fields.update(state=model.state.value, independent_context_id=model.independent_context_id)
    return f"{type(model).__name__}:{content_hash(fields)}"


def verify_role_completion(
    state: StateStore, objects: ObjectStore, plan_hash: str, task: ResearchTeamTask,
    result: ResearchRoleResult, artifact_id: str, object_hash: str,
) -> None:
    """Verify the frozen producer receipt without consulting a mutable task checkpoint."""
    record = state.artifact_record(artifact_id)
    if (
        record is None or artifact_id != role_artifact_id(result, object_hash)
        or record["object_hash"] != object_hash
        or result.state is not ResearchTeamTaskState.COMPLETE
    ):
        raise ValueError("committee requires a registered team completion receipt")
    inputs = set(record["input_hashes"])
    expected = {plan_hash}
    for output_id in result.output_artifact_ids:
        output_record = state.artifact_record(output_id)
        if output_record is None or output_record["type"] != "ResearchRoleOutput":
            raise ValueError("team completion output is not registered")
        expected.add(str(output_record["object_hash"]))
    if not expected <= inputs:
        raise ValueError("team completion receipt lacks its frozen plan or outputs")
    dependencies = set()
    for digest in inputs - expected:
        parent = ResearchRoleResult.model_validate_json(objects.get_bytes(digest))
        parent_record = state.artifact_record(role_artifact_id(parent, digest))
        if (parent.plan_id != result.plan_id or parent.state is not ResearchTeamTaskState.COMPLETE
                or parent_record is None or parent_record["object_hash"] != digest):
            raise ValueError("team completion lacks its registered predecessor result")
        dependencies.add(parent.task_id)
    if dependencies != set(task.dependencies):
        raise ValueError("team completion receipt differs from planned dependencies")


class ResearchTeamService:
    """Create durable research DAGs and enforce fail-closed recommendation authority."""

    def __init__(
        self,
        *,
        project_root: Path,
        state: StateStore,
        objects: ObjectStore,
        policy: ResearchTeamPolicy | None = None,
    ) -> None:
        self.project_root = project_root
        self.state = state
        self.objects = objects
        self.policy = policy or load_research_team_policy(
            project_root / "configs" / "research_team.yaml"
        )
        full_research_policy = yaml.safe_load(
            (project_root / "configs" / "full_research_recommendation.yaml").read_text(
                encoding="utf-8"
            )
        )
        if not isinstance(full_research_policy, dict):
            raise ValueError("full research recommendation policy must be a mapping")
        self.full_research_news_windows = tuple(
            int(value) for value in full_research_policy["news_windows_days"]
        )
        self.full_research_news_categories = tuple(
            str(value) for value in full_research_policy["news_categories"]
        )

    def runtime_profile(self) -> dict[str, object]:
        budget = detect_hardware_budget(self.policy)
        return {
            "schema_version": "research-runtime-profile-v1",
            "policy_version": self.policy.policy_version,
            "default_backend": self.policy.default_backend.value,
            "on_demand_only": self.policy.on_demand_only,
            "background_service_required": self.policy.background_service_required,
            "automatic_resolution_budget_seconds": (
                self.policy.automatic_resolution_budget_seconds
            ),
            "hardware_budget": budget.model_dump(mode="json"),
            "manual_candidate_fallback_allowed": False,
            "skill_share_gate_enabled": False,
        }

    def create_full_market_plan(
        self,
        *,
        as_of: datetime | None = None,
        backend: ResearchExecutionBackend | None = None,
        depth: ResearchTeamDepth = ResearchTeamDepth.INSTITUTIONAL,
        cpu_count: int | None = None,
        memory_gib: float | None = None,
    ) -> ResearchTeamPlan:
        timestamp = as_of or datetime.now(UTC)
        selected_backend = backend or self.policy.default_backend
        budget = detect_hardware_budget(
            self.policy,
            cpu_count=cpu_count,
            memory_gib=memory_gib,
            created_at=timestamp,
        )
        tasks = self._full_market_tasks(timestamp)
        self._validate_readiness_ownership(tasks, self.policy.required_checks)
        identity = {
            "scope": ResearchTeamScope.FULL_MARKET.value,
            "depth": depth.value,
            "backend": selected_backend.value,
            "as_of": timestamp.isoformat(),
            "policy_version": self.policy.policy_version,
            "hardware_budget": budget.model_dump(mode="json"),
            "tasks": [item.model_dump(mode="json") for item in tasks],
        }
        plan = ResearchTeamPlan(
            plan_id="research-team:" + content_hash(identity),
            scope=ResearchTeamScope.FULL_MARKET,
            depth=depth,
            backend=selected_backend,
            as_of=timestamp,
            policy_version=self.policy.policy_version,
            hardware_budget=budget,
            tasks=tasks,
            automatic_resolution_budget_seconds=self.policy.automatic_resolution_budget_seconds,
            created_at=timestamp,
        )
        self._persist_plan(plan)
        return plan

    def create_company_plan(
        self,
        *,
        company_id: str,
        acquisition_report_artifact_id: str,
        as_of: datetime | None = None,
        backend: ResearchExecutionBackend | None = None,
        depth: ResearchTeamDepth = ResearchTeamDepth.INSTITUTIONAL,
        cpu_count: int | None = None,
        memory_gib: float | None = None,
    ) -> ResearchTeamPlan:
        report_record = self.state.artifact_record(acquisition_report_artifact_id)
        if (
            report_record is None
            or str(report_record["type"]) != "CurrentResearchAcquisitionReport"
            or not self.objects.verify(str(report_record["object_hash"]))
        ):
            raise ValueError("company research requires an available acquisition report artifact")
        report = CurrentResearchAcquisitionReport.model_validate_json(
            self.objects.get_bytes(str(report_record["object_hash"]))
        )
        if report.company_id != company_id:
            raise ValueError("company research acquisition report belongs to a different company")
        if report.external_research_needs or report.manual_actions:
            raise ValueError("company research cannot start before acquisition gaps are resolved")
        if report.status not in {
            CurrentResearchAcquisitionStatus.READY,
            CurrentResearchAcquisitionStatus.DEGRADED,
        }:
            raise ValueError("company research acquisition report is not ready for team research")

        timestamp = as_of or datetime.now(UTC)
        selected_backend = backend or self.policy.default_backend
        budget = detect_hardware_budget(
            self.policy,
            cpu_count=cpu_count,
            memory_gib=memory_gib,
            created_at=timestamp,
        )
        tasks = self._company_tasks(timestamp)
        self._validate_readiness_ownership(tasks, self.policy.company_required_checks)
        identity = {
            "scope": ResearchTeamScope.COMPANY.value,
            "company_id": company_id,
            "acquisition_report_artifact_id": acquisition_report_artifact_id,
            "acquisition_report_object_hash": str(report_record["object_hash"]),
            "depth": depth.value,
            "backend": selected_backend.value,
            "as_of": timestamp.isoformat(),
            "policy_version": self.policy.policy_version,
            "hardware_budget": budget.model_dump(mode="json"),
            "tasks": [item.model_dump(mode="json") for item in tasks],
        }
        plan = ResearchTeamPlan(
            plan_id="research-team:" + content_hash(identity),
            scope=ResearchTeamScope.COMPANY,
            company_id=company_id,
            acquisition_report_artifact_id=acquisition_report_artifact_id,
            depth=depth,
            backend=selected_backend,
            as_of=timestamp,
            policy_version=self.policy.policy_version,
            hardware_budget=budget,
            tasks=tasks,
            automatic_resolution_budget_seconds=self.policy.automatic_resolution_budget_seconds,
            created_at=timestamp,
        )
        self._persist_plan(plan)
        return plan

    def get_plan(self, plan_id: str) -> ResearchTeamPlan | None:
        artifact_id = f"ResearchTeamPlan:{plan_id}"
        record = self.state.artifact_record(artifact_id)
        if record is None or str(record["type"]) != "ResearchTeamPlan":
            return None
        object_hash = str(record["object_hash"])
        try:
            raw = self.objects.get_bytes(object_hash)
        except StorageError:
            return None
        return ResearchTeamPlan.model_validate_json(raw)

    def register_role_output(self, output: ResearchRoleOutput) -> dict[str, object]:
        plan = self.get_plan(output.plan_id)
        if plan is None:
            raise ValueError("unknown research-team plan")
        task = next((item for item in plan.tasks if item.task_id == output.task_id), None)
        if task is None:
            raise ValueError("role output references unknown task")
        if task.role is ResearchTaskRole.RECOMMENDATION_GATE:
            raise ValueError("deterministic recommendation gate owns its output")
        if output.output_contract != task.output_contract:
            raise RoleFieldError(
                "output_contract",
                "role output contract does not match the planned task",
            )
        if set(output.readiness_check_results) != set(task.readiness_checks):
            raise RoleFieldError(
                "readiness_check_results",
                "role output readiness checks do not match the planned task",
            )
        if task.required_for_recommendation and not output.member_artifact_ids:
            raise ValueError(
                "recommendation-required role output requires at least one "
                "registered member artifact"
            )

        citation_quotes: dict[str, set[str]] = {}
        source_models: list[PolicyRegimeProfile | IndustryResearchOutcome] = []
        output, member_hashes, technical_observations = self._resolve_role_output_members(
            output, task, plan, citation_quotes, source_models,
        )
        if task.role is ResearchTaskRole.UNIVERSE:
            universe_is_full = self._universe_output_has_full_coverage(output)
            if output.readiness_check_results.get("UNIVERSE_COVERAGE") is not universe_is_full:
                raise ValueError(
                    "UNIVERSE_COVERAGE must be derived from one frozen ResearchSeedReport"
                )
        if task.role is ResearchTaskRole.FINANCIAL_INTEGRITY:
            financial_is_formal = bool(self._financial_company_coverage(output, plan.company_id))
            if output.readiness_check_results.get("FINANCIAL_INTEGRITY") is not financial_is_formal:
                raise ValueError(
                    "FINANCIAL_INTEGRITY requires matching audit and accounting-quality evidence"
                )
        if task.role is ResearchTaskRole.POLICY:
            missing = dict.fromkeys(
                fact for model in source_models if isinstance(model, PolicyRegimeProfile)
                for fact in model.missing_public_facts
            )
            if missing:
                self._role_evidence_hashes(output, citation_quotes, source_models)
                return {
                    "status": "PUBLIC_FACT_MISSING", "plan_id": plan.plan_id,
                    "task_id": task.task_id, "next_command": "web-tool-run",
                    "web_requests": [
                        policy_public_fact_search(
                            plan.plan_id, plan.company_id or "A股市场政策", fact, plan.as_of,
                        ).model_dump(mode="json", exclude_none=True) for fact in missing
                    ],
                }
        typed_checks = self._typed_full_research_role_checks(task, output, plan, source_models)
        if typed_checks is not None:
            for check, expected in typed_checks.items():
                if output.readiness_check_results.get(check) is not expected:
                    raise ValueError(
                        f"{check} must be derived from typed Full Research member artifacts"
                    )
        if (
            task.role is ResearchTaskRole.VALUATION
            and output.readiness_check_results.get("VALUATION") is True
            and not self._derived_readiness_checks(plan, valuation_output=output).get("VALUATION")
        ):
            raise RoleFieldError(
                "readiness_check_results.VALUATION",
                "precise VALUATION requires COMPLETE SUCCEEDED financial packs",
            )

        evidence_hashes = self._role_evidence_hashes(output, citation_quotes, source_models)
        ref = self.objects.put_json(output.model_dump(mode="json"))
        artifact_id = role_artifact_id(output, ref.sha256)
        plan_record = self.state.artifact_record(f"ResearchTeamPlan:{plan.plan_id}")
        input_hashes = sorted(
            {
                *member_hashes,
                *evidence_hashes,
                str(plan_record["object_hash"]) if plan_record is not None else "",
            }
            - {""}
        )
        self.state.register_artifact(
            artifact_id=artifact_id,
            artifact_type="ResearchRoleOutput",
            schema_version=output.schema_version,
            object_hash=ref.sha256,
            input_hashes=input_hashes,
        )
        return {
            "status": "REGISTERED",
            "plan_id": plan.plan_id,
            "task_id": task.task_id,
            "role": task.role.value,
            "output_contract": task.output_contract,
            "technical_observations": technical_observations,
            "artifact_id": artifact_id,
            "object_hash": ref.sha256,
        }

    def _role_evidence_hashes(
        self, output: ResearchRoleOutput, citation_quotes: dict[str, set[str]],
        source_models: list[PolicyRegimeProfile | IndustryResearchOutcome],
    ) -> list[str]:
        """Verify each bound Evidence original and use those same bytes for quoted claims."""
        if not citation_quotes.keys() <= set(output.evidence_ids):
            raise RoleFieldError(
                "evidence_ids", "role must bind the cited policy/industry Evidence",
            )
        evidence_hashes: list[str] = []
        cited_evidence: dict[str, Evidence] = {}
        statements: dict[str, set[str]] = {}
        for source_model in source_models:
            if isinstance(source_model, IndustryResearchOutcome):
                for estimate in source_model.attributed_expectations:
                    statements.setdefault(estimate.source.evidence_id, set()).add(
                        estimate.forecast_or_opinion
                    )
        evidence_repository = EvidenceRepository(self.state)
        for evidence_id in output.evidence_ids:
            evidence = evidence_repository.get_evidence(evidence_id)
            if evidence is None:
                raise RoleFieldError(
                    "evidence_ids",
                    "role output references unknown Evidence",
                )
            try:
                original = self.objects.get_bytes(evidence.excerpt_object_sha256)
            except StorageError as exc:
                raise RoleFieldError(
                    "evidence_ids", "role output Evidence object is unavailable",
                ) from exc
            if evidence_id in citation_quotes:
                cited_evidence[evidence_id] = evidence
            quotes = citation_quotes.get(evidence_id)
            original_text = original.decode("utf-8") if quotes else ""
            if quotes and (
                evidence.excerpt_object_sha256 != evidence.excerpt_sha256
                or not all(quote in original_text for quote in quotes)
            ):
                raise RoleFieldError(
                    "evidence_ids",
                    "policy or industry quote is absent from the frozen excerpt",
                )
            if not all(
                contains_complete_statement(original_text, words)
                for words in statements.get(evidence_id, ())
            ):
                raise RoleFieldError("attribution", "forecast cuts a sentence in the frozen source")
            evidence_hashes.append(evidence.excerpt_object_sha256)

        for source_model in source_models:
            self._verify_transmission_sources(source_model, cited_evidence)
        return evidence_hashes

    def _verify_transmission_sources(
        self, item: PolicyRegimeProfile | IndustryResearchOutcome, evidence: dict[str, Evidence],
    ) -> None:
        """Check asserted observations against frozen sources and existing validated claims."""
        repository = EvidenceRepository(self.state)
        if isinstance(item, IndustryResearchOutcome):
            documents = DocumentRepository(self.state)
            by_document = {}
            dated_sources = [
                (lag.source, lag.observation_end, None) for link in item.transmission
                if (lag := link.lag) is not None
            ] + [
                (estimate.source, estimate.published_on, estimate.institution)
                for estimate in item.attributed_expectations
            ]
            for source, observed_on, institution in dated_sources:
                frozen = evidence[source.evidence_id]
                if frozen.document_id not in by_document:
                    by_document[frozen.document_id] = documents.get_model(frozen.document_id)
                document = by_document[frozen.document_id]
                if (
                    document is None
                    or document.published_at > frozen.available_to_system_at
                    or observed_on > document.published_at.date()
                    or frozen.available_to_system_at > datetime.now(UTC)
                ):
                    raise RoleFieldError("observation_date", "observation postdates frozen source")
                if institution is not None and (
                    document.publisher != institution or document.published_at.date() != observed_on
                ):
                    raise RoleFieldError(
                        "attribution", "institution/date differs from source document",
                    )
            for link in item.transmission:
                lag = link.lag
                if lag is None:
                    continue
                fields = {
                    "sample": lag.sample, "observation_start": lag.observation_start.isoformat(),
                    "observation_end": lag.observation_end.isoformat(), "unit": "DAYS",
                    "minimum_days": lag.minimum_days, "maximum_days": lag.maximum_days,
                    "driver": link.driver, "outcome": link.outcome,
                    "business_scope": link.business_scope,
                }
                bundle = repository.get_claim_bundle(lag.validated_claim_id)
                if (
                    bundle is None or bundle.claim.predicate != "industry.transmission_lag"
                    or bundle.claim.subject_id != f"industry:{item.industry_id}"
                    or not all(
                        type(bundle.claim.object_json.get(key)) is type(value)
                        and bundle.claim.object_json[key] == value for key, value in fields.items()
                    )
                    or bundle.claim.as_of.date() < lag.observation_end
                    or not self._reviewed_fact_support(bundle, evidence[lag.source.evidence_id])
                ):
                    raise RoleFieldError(
                        "lag", "observed lag lacks verified sample, dates and day range",
                    )
            return
        documents = DocumentRepository(self.state)
        for measure in item.measures:
            for role in measure.responsibilities:
                frozen = evidence[role.source.evidence_id]
                document = documents.get_model(frozen.document_id)
                if (
                    document is None or document.published_at.date() != role.source_date
                    or document.published_at > frozen.available_to_system_at
                    or frozen.fact_status.value != "DIRECT"
                    or frozen.evidence_grade.value != "PRIMARY_OFFICIAL"
                ):
                    raise RoleFieldError(
                        "responsibilities", "actor responsibility needs dated direct Evidence",
                    )
            for event in measure.events:
                if event.event != "CASH_RECEIPT_OBSERVED":
                    continue
                frozen = evidence[event.source.evidence_id]
                bundle = repository.get_claim_bundle(str(event.validated_claim_id))
                subject = f"company:{item.company_id}"
                if (
                    bundle is None or event.occurred_on is None
                    or bundle.claim.subject_id != subject
                    or bundle.claim.predicate != "policy.cash_received"
                    or bundle.claim.object_json.get("measure") != measure.measure
                    or bundle.claim.object_json.get("received_on") != event.occurred_on.isoformat()
                    or bundle.claim.as_of > item.as_of
                    or event.occurred_on > bundle.claim.as_of.date()
                    or subject not in frozen.entity_ids
                    or not self._reviewed_fact_support(bundle, frozen)
                ):
                    raise RoleFieldError(
                        "cash_receipt", "receipt lacks a validated issuer/measure/date fact",
                    )

    @staticmethod
    def _reviewed_fact_support(bundle: ClaimEvidenceBundle, frozen: Evidence) -> bool:
        return (
            bundle.claim.status.value == "VALIDATED" and bundle.claim.claim_type.value == "FACT"
            and frozen.fact_status.value == "DIRECT"
            and frozen.available_to_system_at <= bundle.claim.as_of <= datetime.now(UTC)
            and (bundle.conflict is None or bundle.conflict.resolution_status.value == "RESOLVED")
            and any(
                link.evidence_id == frozen.evidence_id and link.relation.value == "SUPPORT"
                and link.reviewer_status.value in {"AUTO_VALIDATED", "HUMAN_APPROVED"}
                for link in bundle.links
            )
        )

    def _resolve_role_output_members(
        self, output: ResearchRoleOutput, task: ResearchTeamTask, plan: ResearchTeamPlan,
        citation_quotes: dict[str, set[str]],
        source_models: list[PolicyRegimeProfile | IndustryResearchOutcome],
    ) -> tuple[ResearchRoleOutput, list[str], list[dict[str, str]]]:
        """Resolve immutable member lineage and optional canonical technical enrichment."""
        member_hashes: list[str] = []
        member_ids: list[str] = []
        technical_observations: list[dict[str, str]] = []
        for member_artifact_id in output.member_artifact_ids:
            record = self.state.artifact_record(member_artifact_id)
            if record is None:
                raise RoleFieldError(
                    "member_artifact_ids", "role output references an unavailable member artifact",
                )
            member_hash = str(record["object_hash"])
            try:
                original = self.objects.get_bytes(member_hash)
            except StorageError as exc:
                raise RoleFieldError(
                    "member_artifact_ids", "role output references an unavailable member artifact",
                ) from exc
            if task.role is ResearchTaskRole.VALUATION and record["type"] == "ValuationPack":
                from astock.research.price_pressure import freeze_role_price_pressure

                valuation = ValuationPack.model_validate_json(original)
                member_artifact_id, member_hash = freeze_role_price_pressure(
                    self.state, self.objects, valuation, member_artifact_id, member_hash,
                )
            if record["type"] in {"PolicyRegimeProfile", "IndustryResearchOutcome"}:
                model = (
                    PolicyRegimeProfile if record["type"] == "PolicyRegimeProfile"
                    else IndustryResearchOutcome
                )
                item = model.model_validate_json(original)
                if (
                    isinstance(item, PolicyRegimeProfile) and plan.company_id
                    and item.company_id != plan.company_id
                ):
                    raise RoleFieldError(
                        "member_artifact_ids.company_id", "policy company mismatch",
                    )
                source_models.append(item)
                for cite in item.citations():
                    citation_quotes.setdefault(cite.evidence_id, set()).add(cite.excerpt)
            if (
                task.role is ResearchTaskRole.MARKET_CONTEXT
                and record["type"] == "MarketContextPack"
            ):
                context = MarketContextPack.model_validate_json(original)
                if plan.company_id is not None and context.company_id != plan.company_id:
                    raise RoleFieldError(
                        "member_artifact_ids.company_id",
                        "market-context company mismatch",
                    )
                if context.technical_snapshot_artifact_id is not None:
                    if not self._market_context_technical_valid(context):
                        raise RoleFieldError(
                            "member_artifact_ids.technical_snapshot_object_hash",
                            "technical market-context provenance mismatch",
                        )
                else:
                    from astock.technical.policy import load_technical_analysis_policy
                    from astock.technical.registered import attach_market_context

                    try:
                        enriched, _ = attach_market_context(
                            self.state, self.objects, context,
                            policy=load_technical_analysis_policy(
                                self.project_root / "configs" / "technical_analysis.yaml"
                            ),
                            calendar_path=(
                                self.project_root / "configs" / "official_trading_calendar.yaml"
                            ),
                        )
                    except (ValueError, OSError, StorageError) as exc:
                        # Optional research enrichment never changes price authority
                        # or blocks an otherwise complete canonical market context.
                        technical_observations.append({
                            "artifact_id": member_artifact_id,
                            "status": "TECHNICAL_INPUT_UNAVAILABLE",
                            "reason_type": type(exc).__name__,
                        })
                    else:
                        ref = self.objects.put_json(enriched.model_dump(mode="json"))
                        derived_id = "MarketContextPack:" + ref.sha256
                        self.state.register_artifact(
                            artifact_id=derived_id, artifact_type="MarketContextPack",
                            schema_version=enriched.schema_version, object_hash=ref.sha256,
                            input_hashes=[
                                member_hash, str(enriched.technical_snapshot_object_hash),
                                enriched.daily_release_object_hash,
                            ],
                        )
                        member_artifact_id, member_hash = derived_id, ref.sha256
            member_ids.append(member_artifact_id)
            member_hashes.append(member_hash)
        if member_ids != output.member_artifact_ids:
            output = output.model_copy(update={"member_artifact_ids": sorted(set(member_ids))})
        return output, member_hashes, technical_observations

    def evaluate_coverage(self, request: ResearchCoverageRequest) -> ResearchCoverageReport:
        def score(completed: list[str], required: list[str], *, empty: float = 0.0) -> float:
            if not required:
                return empty
            return round(100.0 * len(completed) / len(required), 2)

        universal = score(request.universal_completed_ids, request.universal_required_ids)
        industry = score(request.industry_completed_ids, request.industry_required_ids)
        private_skill = score(
            request.private_skill_matched_ids,
            request.private_skill_available_ids,
        )
        evidence = score(request.evidence_satisfied_ids, request.evidence_required_ids)
        coverage_score = ResearchCoverageScore(
            universal_research_coverage=universal,
            industry_specialist_coverage=industry,
            private_skill_coverage=private_skill,
            evidence_coverage=evidence,
            created_at=request.created_at,
        )
        core_pass = (
            universal >= self.policy.universal_coverage_minimum
            and industry >= self.policy.industry_coverage_minimum
            and evidence >= self.policy.evidence_coverage_minimum
        )
        identity = {
            "request": request.model_dump(mode="json", exclude={"created_at"}),
            "score": coverage_score.model_dump(mode="json", exclude={"created_at"}),
            "policy_version": self.policy.policy_version,
        }
        report = ResearchCoverageReport(
            report_id="research-coverage:" + content_hash(identity),
            company_id=request.company_id,
            score=coverage_score,
            universal_minimum=self.policy.universal_coverage_minimum,
            industry_minimum=self.policy.industry_coverage_minimum,
            evidence_minimum=self.policy.evidence_coverage_minimum,
            core_coverage_pass=core_pass,
            missing_universal_ids=sorted(
                set(request.universal_required_ids) - set(request.universal_completed_ids)
            ),
            missing_industry_ids=sorted(
                set(request.industry_required_ids) - set(request.industry_completed_ids)
            ),
            missing_evidence_ids=sorted(
                set(request.evidence_required_ids) - set(request.evidence_satisfied_ids)
            ),
            created_at=request.created_at,
        )
        ref = self.objects.put_json(report.model_dump(mode="json"))
        self.state.register_artifact(
            artifact_id=f"ResearchCoverageReport:{report.report_id}",
            artifact_type="ResearchCoverageReport",
            schema_version=report.schema_version,
            object_hash=ref.sha256,
            input_hashes=[],
        )
        return report

    def _completion_output(
        self, plan: ResearchTeamPlan, task: ResearchTeamTask, output_artifact_id: str,
    ) -> tuple[ResearchRoleOutput, str]:
        record = self.state.artifact_record(output_artifact_id)
        if (
            record is None
            or str(record["type"]) != "ResearchRoleOutput"
            or not self.objects.verify(str(record["object_hash"]))
        ):
            raise ValueError(
                "COMPLETE role result requires registered ResearchRoleOutput artifacts"
            )
        output = ResearchRoleOutput.model_validate_json(
            self.objects.get_bytes(str(record["object_hash"]))
        )
        if (
            output.plan_id != plan.plan_id
            or output.task_id != task.task_id
            or output.output_contract != task.output_contract
        ):
            raise ValueError("ResearchRoleOutput lineage does not match the planned task")
        if task.role is ResearchTaskRole.POLICY:
            expected = self._policy_role_checks(task, output, plan, None)
            if expected != output.readiness_check_results:
                raise RoleFieldError("readiness_check_results", "policy readiness differs")
        return output, str(record["object_hash"])

    def register_role_result(self, result: ResearchRoleResult) -> dict[str, object]:
        plan = self.get_plan(result.plan_id)
        if plan is None:
            raise ValueError("unknown research-team plan")
        task = next((item for item in plan.tasks if item.task_id == result.task_id), None)
        if task is None:
            raise ValueError("role result references unknown task")
        if task.role is ResearchTaskRole.RECOMMENDATION_GATE:
            raise ValueError("deterministic recommendation gate cannot be manually completed")
        dependency_hashes: list[str] = []
        output_hashes: list[str] = []
        output_evidence_ids: set[str] = set()
        if result.state is ResearchTeamTaskState.COMPLETE:
            for output_artifact_id in result.output_artifact_ids:
                output, output_hash = self._completion_output(plan, task, output_artifact_id)
                output_hashes.append(output_hash)
                output_evidence_ids.update(output.evidence_ids)
            if set(result.evidence_ids) != output_evidence_ids:
                raise ValueError(
                    "role result Evidence ids must equal the union of its role outputs"
                )
            for dependency in task.dependencies:
                checkpoint = self._task_checkpoint(plan.plan_id, dependency)
                if (
                    checkpoint is None
                    or checkpoint["status"] != ResearchTeamTaskState.COMPLETE.value
                ):
                    raise ValueError("cannot complete task before all dependencies are complete")
                object_hash = checkpoint.get("object_hash")
                if object_hash:
                    dependency_hashes.append(str(object_hash))
            self._validate_independence(plan, task, result)

        ref = self.objects.put_json(result.model_dump(mode="json"))
        artifact_id = role_artifact_id(result, ref.sha256)
        plan_record = self.state.artifact_record(f"ResearchTeamPlan:{plan.plan_id}")
        input_hashes = sorted(
            {
                *dependency_hashes,
                *output_hashes,
                str(plan_record["object_hash"]) if plan_record is not None else "",
            }
            - {""}
        )
        self.state.register_artifact(
            artifact_id=artifact_id,
            artifact_type="ResearchRoleResult",
            schema_version=result.schema_version,
            object_hash=ref.sha256,
            input_hashes=input_hashes,
        )
        self.state.set_checkpoint(
            scope_type="research-team-task",
            scope_key=f"{plan.plan_id}:{task.task_id}",
            cursor={
                "artifact_id": artifact_id,
                "role": task.role.value,
                "independent_context_id": result.independent_context_id,
            },
            status=result.state.value,
            object_hash=ref.sha256,
        )
        return {
            "status": result.state.value,
            "plan_id": plan.plan_id,
            "task_id": task.task_id,
            "role": task.role.value,
            "artifact_id": artifact_id,
            "next_ready_tasks": self.status(plan.plan_id)["ready_tasks"],
        }

    def task_context(
        self, plan_id: str, task_id: str, *, page: int = 0,
        evidence_id: str | None = None, offset: int | None = None, include_method: bool = False,
        member_artifact_id: str | None = None, output_artifact_id: str | None = None,
        output_page: int = 0, member_page: int = 0, literal_query: str | None = None,
    ) -> dict[str, Any]:
        """Project only this role's declared predecessors. No dispatch or state write."""
        from astock.research.debate_evaluation import load_quality_policy

        plan = self.get_plan(plan_id)
        if plan is None:
            raise ValueError("unknown research-team plan")
        task = next((t for t in plan.tasks if t.task_id == task_id), None)
        if task is None:
            raise ValueError("unknown research-team task")
        quality = load_quality_policy(self.project_root / "configs/research_quality.yaml")
        bindings: dict[str, list[frozenset[str]]] = {}
        if literal_query is not None and evidence_id is None:
            raise ValueError("literal query requires a bound evidence ID")
        if member_artifact_id and (evidence_id or page):
            raise ValueError("select one bound member or one evidence page")
        expanding = page != 0 or evidence_id is not None or member_artifact_id is not None
        size = quality.context_page_size
        if output_page < 0 or member_page < 0 or (member_page and not output_artifact_id):
            raise ValueError("invalid output/member page selector")
        if output_page and (output_artifact_id or evidence_id or member_artifact_id):
            raise ValueError("select a page or a specific frozen output")
        total_outputs = 0
        matched_output = False
        dependencies = []
        for predecessor in task.dependencies:
            checkpoint = self._task_checkpoint(plan_id, predecessor)
            if not checkpoint or checkpoint["status"] != ResearchTeamTaskState.COMPLETE.value:
                dependencies.append({
                    "task_id": predecessor,
                    "state": checkpoint["status"] if checkpoint else "PENDING",
                })
                continue
            result_hash = str(checkpoint["object_hash"])
            artifact = self.state.artifact_record(checkpoint["cursor"].get("artifact_id", ""))
            if (
                not artifact or artifact["object_hash"] != result_hash
                or artifact["type"] != "ResearchRoleResult"
            ):
                raise RoleFieldError("dependencies", "result checkpoint lineage mismatch")
            result = ResearchRoleResult.model_validate_json(self.objects.get_bytes(result_hash))
            if (result.plan_id, result.task_id, result.state.value) != (
                plan_id, predecessor, "COMPLETE",
            ):
                raise RoleFieldError("dependencies", "result identity mismatch")
            outputs = []
            first = total_outputs
            total_outputs += len(result.output_artifact_ids)
            result_inputs = set(artifact["input_hashes"])
            for index, output_id in enumerate(result.output_artifact_ids, start=first):
                if output_artifact_id and output_id != output_artifact_id:
                    continue
                if not (output_artifact_id or evidence_id or member_artifact_id) and (
                    index // size != output_page
                ):
                    continue
                matched_output = True
                view = self._project_context_output(
                    output_id, result_inputs, plan_id, predecessor, bindings, quality,
                    evidence_id=evidence_id, member_artifact_id=member_artifact_id,
                    page=page, member_page=member_page, offset=offset, literal_query=literal_query,
                )
                if view is not None:
                    if evidence_id is not None or member_artifact_id is not None:
                        return {"plan_id": plan_id, "task_id": task_id, **view}
                    outputs.append(view)
            dependencies.append({
                "task_id": predecessor, "state": "COMPLETE", "result_hash": result_hash,
                "output_count": len(result.output_artifact_ids), "outputs": outputs,
            })
        if (output_artifact_id or output_page) and not matched_output:
            raise ValueError("output outside this task's frozen dependencies")
        if member_artifact_id is not None:
            raise ValueError("member outside this task's frozen dependencies")
        evidence = project_evidence(
            self.state, self.objects, bindings, quality, page=page,
            evidence_id=evidence_id, offset=offset, literal_query=literal_query,
        )
        if expanding:
            return {"plan_id": plan_id, "task_id": task_id, "evidence": evidence}
        return {
            "stable_method": role_method(self.project_root, plan, task, include_method),
            "task": {
                "plan_id": plan_id, "company_id": plan.company_id, "as_of": plan.as_of.isoformat(),
                **task.model_dump(mode="json"), "predecessors": dependencies,
                "output_count": total_outputs, "output_page": output_page,
                "next_output_page": (
                    output_page + 1
                    if not output_artifact_id and (output_page + 1) * size < total_outputs else None
                ),
                "acquisition_report_artifact_id": plan.acquisition_report_artifact_id,
            },
            "evidence": evidence,
        }

    def _project_context_output(
        self, output_id: str, result_inputs: set[str], plan_id: str, predecessor: str,
        bindings: dict[str, list[frozenset[str]]], quality: QualityPolicy, *,
        evidence_id: str | None, member_artifact_id: str | None, page: int,
        member_page: int, offset: int | None, literal_query: str | None,
    ) -> dict[str, Any] | None:
        """Read the selected output once and project only its requested information."""
        record = self.state.artifact_record(output_id)
        if (
            not record or record["type"] != "ResearchRoleOutput"
            or record["object_hash"] not in result_inputs
        ):
            raise RoleFieldError("output_artifact_ids", "output not bound to result")
        output = ResearchRoleOutput.model_validate_json(
            self.objects.get_bytes(record["object_hash"])
        )
        if (output.plan_id, output.task_id) != (plan_id, predecessor):
            raise RoleFieldError("output_artifact_ids", "role-output identity mismatch")
        source_hashes = frozenset(record["input_hashes"])
        if member_artifact_id is not None:
            if member_artifact_id not in output.member_artifact_ids:
                return None
            member = self.state.artifact_record(member_artifact_id)
            if not member or member["object_hash"] not in source_hashes:
                raise RoleFieldError("member_artifact_ids", "member lineage mismatch")
            raw = self.objects.get_bytes(member["object_hash"]).decode("utf-8")
            return {
                "artifact_id": member_artifact_id,
                "schema_version": member["schema_version"],
                "object_hash": member["object_hash"],
                "member_type": member["type"],
                **evidence_window(raw, quality.context_excerpt_chars, offset),
            }
        if evidence_id is not None:
            if evidence_id in output.evidence_ids:
                selected = project_evidence(
                    self.state, self.objects, {evidence_id: [source_hashes]}, quality,
                    page=0, evidence_id=evidence_id, offset=offset, literal_query=literal_query,
                )
                return {"evidence": selected}
            return None
        for key in output.evidence_ids:
            bindings.setdefault(key, []).append(source_hashes)
        if page:
            return None
        size = quality.context_page_size
        begin = member_page * size
        if member_page and begin >= len(output.member_artifact_ids):
            raise ValueError("member page outside this output")
        return {
            "artifact_id": output_id, "object_hash": record["object_hash"],
            "schema_version": output.schema_version,
            "evidence_count": len(output.evidence_ids),
            "member_count": len(output.member_artifact_ids),
            "member_artifact_ids": output.member_artifact_ids[begin:begin + size],
            "next_member_page": (
                member_page + 1 if begin + size < len(output.member_artifact_ids) else None
            ),
            "summary": evidence_window(output.summary, quality.context_excerpt_chars),
        }

    def status(self, plan_id: str) -> dict[str, object]:
        plan = self.get_plan(plan_id)
        if plan is None:
            return {"status": "NOT_FOUND", "plan_id": plan_id}
        completed: list[str] = []
        blocked: list[str] = []
        pending: list[str] = []
        ready: list[str] = []
        for task in plan.tasks:
            checkpoint = self._task_checkpoint(plan_id, task.task_id)
            state = checkpoint["status"] if checkpoint else ResearchTeamTaskState.PENDING.value
            if state == ResearchTeamTaskState.COMPLETE.value:
                completed.append(task.task_id)
            elif state == ResearchTeamTaskState.BLOCKED.value:
                blocked.append(task.task_id)
            else:
                pending.append(task.task_id)
        completed_set = set(completed)
        for task in plan.tasks:
            if task.task_id in pending and set(task.dependencies).issubset(completed_set):
                ready.append(task.task_id)
        return {
            "status": "COMPLETE" if len(completed) == len(plan.tasks) else "IN_PROGRESS",
            "plan_id": plan_id,
            "completed_tasks": sorted(completed),
            "blocked_tasks": sorted(blocked),
            "pending_tasks": sorted(pending),
            "ready_tasks": sorted(ready),
            "role_contexts": [
                {"command": "research-team-task-context", "plan_id": plan_id, "task_id": task_id}
                for task_id in sorted(ready)
            ] if plan.backend == ResearchExecutionBackend.CHAT_ORCHESTRATED else [],
            "reviewer_input": self.reviewer_input(plan_id, persist=False)
            if "investment-red-team" in ready
            else None,
            "full_research_input_ready": False,
        }

    def reviewer_input(self, plan_id: str, *, persist: bool = True) -> dict[str, Any]:
        """Reuse the existing Reviewer task; freeze one bounded dispute input.

        No model is called to discover disputes. Different registered valuations
        are an explicit disagreement; prose differences alone prove nothing.
        The normal Reviewer and publication requirements remain mandatory.
        """
        from astock.research.debate_evaluation import digest, load_quality_policy, sealed
        from astock.schemas.research_team import IndependentBearCase, IndependentBullCase

        plan = self.get_plan(plan_id)
        if plan is None:
            raise ValueError("unknown research-team plan")
        cases: dict[str, Any] = {}
        case_source_hashes: dict[str, set[str]] = {}
        hashes = []
        for task_id, model in (
            ("bull-case", IndependentBullCase),
            ("bear-case", IndependentBearCase),
        ):
            checkpoint = self._task_checkpoint(plan_id, task_id)
            if checkpoint is None or checkpoint["status"] != "COMPLETE":
                return {"status": "INDEPENDENT_CASES_PENDING", "publication_authority": False}
            result = ResearchRoleResult.model_validate_json(
                self.objects.get_bytes(str(checkpoint["object_hash"]))
            )
            if result.plan_id != plan_id or result.task_id != task_id:
                raise ValueError("REVIEWER_INPUT_LINEAGE_MISMATCH")
            for output_id in result.output_artifact_ids:
                record = self.state.artifact_record(output_id)
                if record is None:
                    raise ValueError("REVIEWER_INPUT_UNAVAILABLE")
                output = ResearchRoleOutput.model_validate_json(
                    self.objects.get_bytes(str(record["object_hash"]))
                )
                if output.plan_id != plan_id or output.task_id != task_id:
                    raise ValueError("REVIEWER_INPUT_LINEAGE_MISMATCH")
                for member_id in output.member_artifact_ids:
                    member = self.state.artifact_record(member_id)
                    if member is None or member["type"] != model.__name__:
                        continue
                    case = model.model_validate_json(
                        self.objects.get_bytes(str(member["object_hash"]))
                    )
                    if plan.company_id is not None and case.company_id != plan.company_id:
                        raise ValueError("SECURITY_MISMATCH")
                    if task_id in cases:
                        raise ValueError("AMBIGUOUS_REVIEWER_CASE")
                    cases[task_id] = case
                    case_source_hashes[task_id] = set(member.get("input_hashes") or ())
                    hashes.append(str(member["object_hash"]))
        if len(cases) != 2:
            return {"status": "TYPED_CASES_UNAVAILABLE", "publication_authority": False}
        bull, bear = cases["bull-case"], cases["bear-case"]
        if bull.company_id != bear.company_id or bull.as_of != bear.as_of:
            raise ValueError("REVIEWER_INPUT_LINEAGE_MISMATCH")
        if bull.independent_context_id == bear.independent_context_id:
            raise ValueError("INDEPENDENCE_MISMATCH")
        quality = load_quality_policy(self.project_root / "configs/research_quality.yaml")
        if any(len(case.case) > quality.max_text_chars for case in (bull, bear)):
            raise ValueError("INPUT_LIMIT")
        questions = []
        if bull.valuation_per_share != bear.valuation_per_share:
            questions.append({
                "topic_id": "valuation",
                "kind": "ASSUMPTION",
                "bull_quote": bull.case,
                "bear_quote": bear.case,
                "question": "核对冻结证据与估值假设；未核实的分歧继续保留。",
            })
        position_questions, source_hashes = self._reviewer_position_questions(
            bull, bear, case_source_hashes,
        )
        questions.extend(position_questions)
        hashes.extend(source_hashes)
        deferred = max(0, len(questions) - quality.max_questions)
        questions = questions[:quality.max_questions]
        disputed = bool(questions)
        body = sealed(
            "reviewer-dispute-input",
            {
                "plan_id": plan_id,
                "company_id": bull.company_id,
                "input_hashes": sorted(set(hashes)),
                "status": "DISPUTED" if disputed else "NO_DISAGREEMENT",
                "reviewer_questions": questions,
                "deferred_question_count": deferred,
                "reviewer_task_id": "investment-red-team",
                "maximum_rounds": quality.cross_response_rounds if disputed else 0,
                "generation_limit": quality.cross_response_limit if disputed else 0,
                "additional_llm_calls": 0,
                "publication_authority": False,
            },
        )
        identity = "ReviewerDisputeInput:" + digest({"plan": plan_id, "frozen_input": body})
        existing = self.state.artifact_record(identity)
        if existing is None and persist:
            ref = self.objects.put_json(body)
            self.state.register_artifact(
                artifact_id=identity,
                artifact_type="ReviewerDisputeInput",
                schema_version=body["schema_version"],
                object_hash=ref.sha256,
                input_hashes=sorted(set(hashes)),
            )
        review = self.state.get_checkpoint("dispute-reviewer", identity)
        return {
            **body,
            "artifact_id": identity,
            "cross_review": dict(review["cursor"]) if review else None,
            "rubric": (
                {"anchors": REVIEW_ANCHORS, "schema": StructuredReview.model_json_schema()}
                if persist else {"schema_version": "role-review-v1"}
            ),
        }

    def _reviewer_position_questions(
        self, bull: Any, bear: Any, case_source_hashes: dict[str, set[str]],
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Bind typed material disagreements to the two cases' own frozen sources."""
        hashes: list[str] = []
        questions: list[dict[str, Any]] = []
        from astock.schemas.institutional_research import DriverTree, ForecastPack, ValuationPack
        from astock.schemas.research import FrozenEvidencePack

        source_models = {
            "FrozenEvidencePack": FrozenEvidencePack,
            "CompanyFundamentalSnapshot": CompanyFundamentalSnapshot,
            "DriverTree": DriverTree, "ForecastPack": ForecastPack, "ValuationPack": ValuationPack,
        }
        positions = {}
        sources: dict[tuple[str, str, str], Any] = {}
        for side, case in (("BULL", bull), ("BEAR", bear)):
            indexed = {}
            for position in case.positions:
                if position.topic_id in indexed or position.statement not in case.case:
                    raise ValueError("REVIEWER_POSITION_NOT_BOUND")
                bindings = []
                for artifact_id in position.evidence_artifact_ids:
                    record = self.state.artifact_record(artifact_id)
                    if record is None:
                        raise ValueError("REVIEWER_POSITION_SOURCE_UNAVAILABLE")
                    source_hash = str(record["object_hash"])
                    if source_hash not in case_source_hashes[side.lower() + "-case"]:
                        raise ValueError("REVIEWER_POSITION_SOURCE_NOT_IN_CASE")
                    model = source_models.get(str(record["type"]))
                    if model is None:
                        raise ValueError("REVIEWER_POSITION_SOURCE_SCOPE_MISMATCH")
                    key = (source_hash, record["type"], record["schema_version"])
                    if key not in sources:
                        sources[key] = decode_registered_artifact(
                            self.objects.get_bytes(source_hash), model,
                            registry_schema_version=record["schema_version"],
                        )
                    source = sources[key]
                    source_as_of = getattr(source, "as_of", None)
                    if (
                        getattr(source, "company_id", None) != case.company_id
                        or source_as_of is None or source_as_of > case.as_of
                    ):
                        raise ValueError("REVIEWER_POSITION_SOURCE_SCOPE_MISMATCH")
                    bindings.append(source_hash)
                    hashes.append(source_hash)
                indexed[position.topic_id] = (position, sorted(set(bindings)))
            positions[side] = indexed
        for topic in sorted(positions["BULL"].keys() & positions["BEAR"].keys()):
            left, left_sources = positions["BULL"][topic]
            right, right_sources = positions["BEAR"][topic]
            if (
                not (left.material or right.material)
                or "STYLE" in {left.kind, right.kind}
                or (left.position == right.position and left.kind == right.kind)
            ):
                continue
            questions.append({
                "topic_id": topic,
                "kind": left.kind if left.kind == right.kind else "EPISTEMIC_CLASSIFICATION",
                "bull_quote": left.statement,
                "bear_quote": right.statement,
                "source_hashes": sorted(set(left_sources) | set(right_sources)),
                "question": "区分事实、假设和计算分歧，说明对结论的影响，不为达成共识改写证据。",
            })
        return questions, hashes

    def run_dispute_reviewer(self, plan_id: str, reviewer=None) -> dict[str, Any]:
        """One opt-in host call on a disputed frozen input, never a second vote.

        An interrupted call stays reserved: automatic retries could duplicate a
        paid generation. Its result has no publication or readiness authority.
        """
        payload = self.reviewer_input(plan_id)
        if payload["status"] != "DISPUTED" or not payload.get("maximum_rounds"):
            return {"status": "SKIPPED", "additional_llm_calls": 0}
        key = str(payload["artifact_id"])
        from astock.core.hashing import canonical_json_bytes, sha256_bytes
        from astock.core.state import utc_now_text
        from astock.research.debate_evaluation import digest

        # The presentation rubric is versioned independently of the frozen call identity.
        input_hash = digest({
            k: v for k, v in payload.items() if k not in {"cross_review", "rubric"}
        })
        operation_id = "dispute-review:" + digest({"input": key, "hash": input_hash})
        reserved = {
            "status": "RESERVED", "reason": "REVIEWER_CALL_ALREADY_RESERVED",
            "operation_id": operation_id, "input_hash": input_hash,
            "generation_limit": payload["generation_limit"],
            "publication_authority": False,
        }
        # Claim in the existing checkpoint lane atomically; set_checkpoint is an
        # upsert and cannot express insert-only ownership across worker sessions.
        with self.state.transaction() as connection:
            guard_object_references(connection, referenced_values=reserved)
            inserted = connection.execute(
                "INSERT INTO checkpoint(checkpoint_id,scope_type,scope_key,cursor_json,"
                "status,committed_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(scope_type,scope_key) DO NOTHING",
                (
                    sha256_bytes(f"dispute-reviewer:{key}".encode()),
                    "dispute-reviewer",
                    key,
                    canonical_json_bytes(reserved).decode(),
                    "RESERVED",
                    utc_now_text(),
                ),
            ).rowcount
        if not inserted:
            checkpoint = self.state.get_checkpoint("dispute-reviewer", key)
            return dict(checkpoint["cursor"]) if checkpoint else reserved
        if reviewer is None:
            return {**reserved, "dispatch_granted": True, "input": payload}
        response = reviewer(payload)
        return self.complete_dispute_reviewer(
            key, operation_id=operation_id, input_hash=input_hash, response=response
        )

    def complete_dispute_reviewer(
        self, input_artifact_id: str, *, operation_id: str, input_hash: str, response: str
    ) -> dict[str, Any]:
        """Reconcile an already reserved host result; never dispatch another generation."""
        from astock.core.hashing import canonical_json_bytes
        from astock.core.state import utc_now_text
        from astock.research.debate_evaluation import digest

        checkpoint = self.state.get_checkpoint("dispute-reviewer", input_artifact_id)
        if checkpoint is None:
            raise ValueError("REVIEWER_OPERATION_NOT_RESERVED")
        reservation = dict(checkpoint["cursor"])
        if (reservation.get("operation_id"), reservation.get("input_hash")) != (
            operation_id, input_hash
        ):
            raise ValueError("REVIEWER_CALLBACK_IDENTITY_MISMATCH")
        if (
            not isinstance(response, str)
            or not response
            or len(response) > reservation["generation_limit"]
        ):
            raise ValueError("REVIEWER_RESPONSE_OUT_OF_BOUNDS")
        response_hash = digest({"response": response})
        if reservation.get("status") == "COMPLETE":
            if reservation.get("response_hash") != response_hash:
                raise ValueError("REVIEWER_CALLBACK_CONFLICT")
            return reservation
        if reservation.get("status") != "RESERVED":
            raise ValueError("REVIEWER_OPERATION_NOT_RESERVED")
        frozen = self.state.artifact_record(input_artifact_id)
        if not frozen or frozen["type"] != "ReviewerDisputeInput":
            raise ValueError("REVIEWER_INPUT_UNAVAILABLE")
        validate_review(response, set(frozen["input_hashes"]))
        ref = self.objects.put_json({
            "input_artifact_id": input_artifact_id, "input_hash": input_hash,
            "operation_id": operation_id, "response": response, "publication_authority": False,
        })
        result = {
            **reservation, "status": "COMPLETE", "object_hash": ref.sha256,
            "response_hash": response_hash, "publication_authority": False,
        }
        with self.state.transaction() as connection:
            row = connection.execute(
                "SELECT cursor_json,status FROM checkpoint WHERE scope_type=? AND scope_key=?",
                ("dispute-reviewer", input_artifact_id),
            ).fetchone()
            if row is None:
                raise ValueError("REVIEWER_OPERATION_NOT_RESERVED")
            import json

            current = json.loads(row["cursor_json"])
            if current.get("status") == "COMPLETE":
                if current.get("response_hash") != response_hash:
                    raise ValueError("REVIEWER_CALLBACK_CONFLICT")
                if current.get("object_hash") != ref.sha256:
                    raise ValueError("REVIEWER_CALLBACK_OBJECT_CONFLICT")
                guard_object_references(
                    connection, required_hashes=[ref.sha256], referenced_values=current,
                )
                return current
            if current != reservation:
                raise ValueError("REVIEWER_RESERVATION_CHANGED")
            connection.execute(
                "UPDATE checkpoint SET cursor_json=?,status=?,object_hash=?,committed_at=? "
                "WHERE scope_type=? AND scope_key=? AND status='RESERVED'",
                (
                    canonical_json_bytes(result).decode(), "COMPLETE", ref.sha256,
                    utc_now_text(), "dispute-reviewer", input_artifact_id,
                ),
            )
            guard_object_references(
                connection, required_hashes=[ref.sha256], referenced_values=result,
            )
        return result

    def evaluate_readiness(
        self, request: FullResearchInputReadinessRequest
    ) -> FullResearchInputReadinessReport:
        plan = self.get_plan(request.plan_id)
        required = sorted(self._required_checks(plan))
        unknown_checks = set(request.checks) - set(required)
        if unknown_checks:
            raise ValueError("readiness request contains unknown checks")
        inputs = self._readiness_input_hashes(plan)
        derived = self._derived_readiness_checks(plan)
        passed = {
            check
            for check in required
            if check != "TEAM_DAG_COMPLETE"
            and derived.get(check) is True
            and request.checks.get(check, True) is True
        }
        if plan is not None and self._team_dag_complete(plan):
            passed.add("TEAM_DAG_COMPLETE")
        missing = sorted(set(required) - passed)
        ready = not missing
        if inputs != self._readiness_input_hashes(plan):
            raise ValueError("research role inputs changed during readiness evaluation; retry")
        timestamp = request.created_at
        identity = {
            "plan_id": request.plan_id,
            "required": required,
            "passed": sorted(passed),
            "missing": missing,
        }
        legacy_id = "full-research-input-readiness:" + content_hash(identity)
        legacy = self.state.artifact_record(f"FullResearchInputReadinessReport:{legacy_id}")
        report_id = legacy_id if legacy and legacy["input_hashes"] == inputs else (
            "full-research-input-readiness:" + content_hash({**identity, "inputs": inputs})
        )
        report = FullResearchInputReadinessReport(
            report_id=report_id,
            plan_id=request.plan_id,
            status=(
                FullResearchInputReadinessStatus.READY
                if ready
                else FullResearchInputReadinessStatus.OBSERVATION_ONLY
            ),
            required_checks=required,
            passed_checks=sorted(passed),
            missing_or_failed_checks=missing,
            full_research_input_ready=ready,
            created_at=timestamp,
        )
        report, object_hash = self._persist_readiness_version(report, inputs)
        self.state.set_checkpoint(
            scope_type="full-research-input-readiness",
            scope_key=request.plan_id,
            cursor={
                "report_id": report.report_id,
                "full_research_input_ready": ready,
            },
            status=report.status.value,
            object_hash=object_hash,
        )
        if plan is not None:
            self.state.set_checkpoint(
                scope_type="research-team-task",
                scope_key=f"{plan.plan_id}:recommendation-gate",
                cursor={
                    "artifact_id": f"FullResearchInputReadinessReport:{report.report_id}",
                    "role": ResearchTaskRole.RECOMMENDATION_GATE.value,
                    "independent_context_id": "deterministic-recommendation-gate",
                },
                status=(
                    ResearchTeamTaskState.COMPLETE.value
                    if ready
                    else ResearchTeamTaskState.BLOCKED.value
                ),
                object_hash=object_hash,
            )
        return report

    def _persist_readiness_version(
        self, report: FullResearchInputReadinessReport, inputs: list[str],
    ) -> tuple[FullResearchInputReadinessReport, str]:
        """Repeated evaluations of one dependency graph return the first registered bytes."""
        artifact_id = f"FullResearchInputReadinessReport:{report.report_id}"
        record = self.state.artifact_record(artifact_id)
        if record is None:
            digest = self.objects.put_json(report.model_dump(mode="json")).sha256
            try:
                self.state.register_artifact(
                    artifact_id=artifact_id, artifact_type="FullResearchInputReadinessReport",
                    schema_version=report.schema_version, object_hash=digest, input_hashes=inputs,
                )
            except ValueError:
                record = self.state.artifact_record(artifact_id)
                if record is None:
                    raise
            else:
                return report, digest
        if record["type"] != "FullResearchInputReadinessReport" or record["input_hashes"] != inputs:
            raise ValueError("readiness registry does not bind these research role results")
        digest = str(record["object_hash"])
        frozen = FullResearchInputReadinessReport.model_validate_json(
            self.objects.get_bytes(digest)
        )
        if frozen.model_dump(exclude={"created_at"}) != report.model_dump(exclude={"created_at"}):
            raise ValueError("registered readiness differs from its evaluated facts")
        return frozen, digest

    def _required_checks(self, plan: ResearchTeamPlan | None) -> tuple[str, ...]:
        if plan is not None and plan.scope is ResearchTeamScope.COMPANY:
            return self.policy.company_required_checks
        return self.policy.required_checks

    @staticmethod
    def _validate_readiness_ownership(
        tasks: list[ResearchTeamTask],
        required_checks: tuple[str, ...],
    ) -> None:
        mapped_checks = {check for task in tasks for check in task.readiness_checks}
        expected_checks = set(required_checks) - {"TEAM_DAG_COMPLETE"}
        if mapped_checks != expected_checks:
            raise ValueError("research-team readiness check ownership does not match policy")

    def _persist_plan(self, plan: ResearchTeamPlan) -> None:
        ref = self.objects.put_json(plan.model_dump(mode="json"))
        artifact_id = f"ResearchTeamPlan:{plan.plan_id}"
        input_hashes: list[str] = []
        if plan.acquisition_report_artifact_id is not None:
            report_record = self.state.artifact_record(plan.acquisition_report_artifact_id)
            if report_record is None or not self.objects.verify(str(report_record["object_hash"])):
                raise ValueError("research-team plan acquisition lineage is unavailable")
            input_hashes.append(str(report_record["object_hash"]))
        self.state.register_artifact(
            artifact_id=artifact_id,
            artifact_type="ResearchTeamPlan",
            schema_version=plan.schema_version,
            object_hash=ref.sha256,
            input_hashes=sorted(input_hashes),
        )
        self.state.set_checkpoint(
            scope_type="research-team-plan",
            scope_key=plan.plan_id,
            cursor={"artifact_id": artifact_id, "backend": plan.backend.value},
            status="PLANNED",
            object_hash=ref.sha256,
        )

    def _task_checkpoint(self, plan_id: str, task_id: str) -> dict[str, Any] | None:
        checkpoint = self.state.get_checkpoint("research-team-task", f"{plan_id}:{task_id}")
        if not checkpoint or checkpoint["status"] != ResearchTeamTaskState.COMPLETE.value:
            return checkpoint
        if task_id != "policy-regime" and (
            checkpoint["cursor"].get("role") != ResearchTaskRole.POLICY.value
        ):
            return checkpoint
        # Old market plans could record COMPLETE against untyped notes. Project that task
        # as pending until a valid output supersedes it. Keep the original CAS immutable.
        try:
            plan = self.get_plan(plan_id)
            if plan is None:
                raise ValueError("policy checkpoint plan missing")
            task = next(item for item in plan.tasks if item.task_id == task_id)
            result = ResearchRoleResult.model_validate_json(
                self.objects.get_bytes(str(checkpoint["object_hash"]))
            )
            if (result.plan_id, result.task_id, result.state.value) != (
                plan_id, task_id, ResearchTeamTaskState.COMPLETE.value,
            ):
                raise ValueError("policy checkpoint does not match its frozen result")
            for output_id in result.output_artifact_ids:
                self._completion_output(plan, task, output_id)
        except (ValueError, StorageError, StopIteration):
            return {**checkpoint, "status": ResearchTeamTaskState.PENDING.value}
        return checkpoint

    def _team_dag_complete(self, plan: ResearchTeamPlan) -> bool:
        for item in plan.tasks:
            if not item.required_for_recommendation:
                continue
            checkpoint = self._task_checkpoint(plan.plan_id, item.task_id)
            if checkpoint is None or checkpoint["status"] != ResearchTeamTaskState.COMPLETE.value:
                return False
        bull = self._task_checkpoint(plan.plan_id, "bull-case")
        bear = self._task_checkpoint(plan.plan_id, "bear-case")
        if bull is None or bear is None:
            return False
        return bull["cursor"].get("independent_context_id") != bear["cursor"].get(
            "independent_context_id"
        )

    def _completed_task_outputs(
        self, plan_id: str, task_id: str,
    ) -> list[ResearchRoleOutput]:
        checkpoint = self._task_checkpoint(plan_id, task_id)
        if (
            checkpoint is None
            or checkpoint["status"] != ResearchTeamTaskState.COMPLETE.value
            or not checkpoint.get("object_hash")
            or not self.objects.verify(str(checkpoint["object_hash"]))
        ):
            return []
        result = ResearchRoleResult.model_validate_json(
            self.objects.get_bytes(str(checkpoint["object_hash"]))
        )
        outputs: list[ResearchRoleOutput] = []
        for artifact_id in result.output_artifact_ids:
            record = self.state.artifact_record(artifact_id)
            if (
                record is None
                or str(record["type"]) != "ResearchRoleOutput"
                or not self.objects.verify(str(record["object_hash"]))
            ):
                return []
            output = ResearchRoleOutput.model_validate_json(
                self.objects.get_bytes(str(record["object_hash"]))
            )
            if output.plan_id != plan_id or output.task_id != task_id:
                return []
            outputs.append(output)
        return outputs

    def _derived_readiness_checks(
        self, plan: ResearchTeamPlan | None, *, valuation_output: ResearchRoleOutput | None = None,
    ) -> dict[str, bool]:
        derived = {
            check: False for check in self._required_checks(plan) if check != "TEAM_DAG_COMPLETE"
        }
        if plan is None:
            return derived
        financial_coverage: dict[str, bool] = {}
        valuations: list[ResearchRoleOutput] = []
        for task in plan.tasks:
            if (
                valuation_output is not None
                and task.role is not ResearchTaskRole.FINANCIAL_INTEGRITY
            ):
                continue
            if not task.readiness_checks:
                continue
            outputs = self._completed_task_outputs(plan.plan_id, task.task_id)
            if not outputs:
                continue
            if task.role is ResearchTaskRole.UNIVERSE:
                derived["UNIVERSE_COVERAGE"] = all(
                    self._universe_output_has_full_coverage(output) for output in outputs
                )
                continue
            if task.role is ResearchTaskRole.FINANCIAL_INTEGRITY:
                groups = [
                    self._financial_company_coverage(output, plan.company_id) for output in outputs
                ]
                derived["FINANCIAL_INTEGRITY"] = all(groups)
                for group in groups:
                    for company_id, complete in group.items():
                        financial_coverage[company_id] = (
                            financial_coverage.get(company_id, True) and complete
                        )
                continue
            if task.role is ResearchTaskRole.VALUATION:
                valuations = outputs
            typed = [
                self._typed_full_research_role_checks(task, output, plan) for output in outputs
            ]
            if typed and all(item is not None for item in typed):
                for check in task.readiness_checks:
                    derived[check] = all(bool(item and item.get(check)) for item in typed)
                continue
            for check in task.readiness_checks:
                derived[check] = all(
                    output.readiness_check_results.get(check) is True for output in outputs
                )
        if valuation_output is not None:
            valuations = [valuation_output]
            derived["VALUATION"] = valuation_output.readiness_check_results.get("VALUATION") is True
        if not derived.get("FINANCIAL_INTEGRITY"):
            derived["VALUATION"] = False
        elif derived.get("VALUATION") and not all(financial_coverage.values()):
            derived["VALUATION"] = all(
                self._valuation_matches_financial_coverage(output, financial_coverage)
                for output in valuations
            )
        return derived

    def _valuation_matches_financial_coverage(
        self, output: ResearchRoleOutput, financial_coverage: dict[str, bool],
    ) -> bool:
        values = self._load_typed_member_artifacts(output, ValuationPack)
        return bool(values) and all(
            isinstance(item, ValuationPack) and item.company_id in financial_coverage
            and (financial_coverage[item.company_id] or item.qualitative_basis is not None)
            for item in values or ()
        )

    def _universe_output_has_full_coverage(self, output: ResearchRoleOutput) -> bool:
        reports: list[ResearchSeedReport] = []
        for artifact_id in output.member_artifact_ids:
            record = self.state.artifact_record(artifact_id)
            if record is None or str(record["type"]) != "ResearchSeedReport":
                continue
            object_hash = str(record["object_hash"])
            if not self.objects.verify(object_hash):
                return False
            try:
                reports.append(
                    ResearchSeedReport.model_validate_json(self.objects.get_bytes(object_hash))
                )
            except ValueError:
                return False
        return len(reports) == 1 and self._universe_report_has_verified_formal_coverage(reports[0])

    def _universe_report_has_verified_formal_coverage(
        self,
        report: ResearchSeedReport,
    ) -> bool:
        proof = report.universe_coverage_proof
        if (
            proof is None
            or not proof.formal_full_market_coverage_allowed
            or not report.formal_full_market_coverage_allowed
        ):
            return False
        report_snapshot_ids = set(report.source_snapshot_ids)
        report_object_hashes = set(report.source_object_hashes)
        for reconciliation in proof.market_reconciliations:
            reconciliation_snapshot_ids = set(reconciliation.source_snapshot_ids)
            if (
                not reconciliation_snapshot_ids
                or not reconciliation_snapshot_ids.issubset(report_snapshot_ids)
                or reconciliation.denominator_object_hash is None
                or reconciliation.numerator_object_hash is None
                or reconciliation.source_version not in reconciliation_snapshot_ids
            ):
                return False
            snapshots = {}
            for snapshot_id in reconciliation_snapshot_ids:
                snapshot = self.state.get_snapshot(snapshot_id)
                if (
                    snapshot is None
                    or snapshot.available_to_system_at > proof.as_of
                    or snapshot.object_sha256 not in report_object_hashes
                    or not self.objects.verify(snapshot.object_sha256)
                ):
                    return False
                snapshots[snapshot_id] = snapshot
            snapshot_hashes = {item.object_sha256 for item in snapshots.values()}
            if not {
                reconciliation.denominator_object_hash,
                reconciliation.numerator_object_hash,
            }.issubset(snapshot_hashes):
                return False
            denominator_snapshot = snapshots.get(reconciliation.source_version)
            if (
                denominator_snapshot is None
                or denominator_snapshot.source_id != reconciliation.denominator_source_id
                or denominator_snapshot.object_sha256 != reconciliation.denominator_object_hash
            ):
                return False
        return True

    def _financial_company_coverage(
        self, output: ResearchRoleOutput, company_id: str | None,
    ) -> dict[str, bool]:
        """Return native completeness by reviewed issuer, or an empty mapping for invalid input."""
        packs: list[FinancialIntegrityEvidencePack] = []
        quality: list[FinancialQualityAssessment] = []
        for artifact_id in output.member_artifact_ids:
            record = self.state.artifact_record(artifact_id)
            if record is None:
                return {}
            object_hash = str(record["object_hash"])
            if not self.objects.verify(object_hash):
                return {}
            try:
                if str(record["type"]) == "FinancialIntegrityEvidencePack":
                    packs.append(
                        decode_registered_artifact(
                            self.objects.get_bytes(object_hash),
                            FinancialIntegrityEvidencePack,
                            registry_schema_version=str(record["schema_version"]),
                        )
                    )
                elif str(record["type"]) == "FinancialQualityAssessment":
                    quality.append(
                        FinancialQualityAssessment.model_validate_json(
                            self.objects.get_bytes(object_hash)
                        )
                    )
                else:
                    return {}
            except ValueError:
                return {}
        assessments = {item.instrument_id.rsplit(":", 1)[-1]: item for item in quality}
        if (
            len(packs) != len(quality) or len(assessments) != len(quality)
            or {pack.company_id for pack in packs} != set(assessments)
            or (company_id is not None and set(assessments) != {company_id})
        ):
            return {}
        coverage = {}
        bound_evidence = set(output.evidence_ids)
        for pack in packs:
            assessment = assessments[pack.company_id]
            if not self.reviewed_financial_member(pack, assessment, bound_evidence):
                return {}
            coverage[pack.company_id] = pack.coverage_status is FinancialCoverageStatus.COMPLETE
        return coverage

    def reviewed_financial_member(
        self, pack: FinancialIntegrityEvidencePack, assessment: FinancialQualityAssessment,
        evidence_ids: set[str],
    ) -> bool:
        """Validate one issuer's accounting review without changing its audit or veto."""
        if (
            assessment.instrument_id.rsplit(":", 1)[-1] != pack.company_id
            or not self._financial_quality_is_formal(assessment)
        ):
            return False
        if (
            pack.status is RunStatus.SUCCEEDED
            and pack.coverage_status is FinancialCoverageStatus.COMPLETE
        ):
            return True
        basis = assessment.qualitative_basis
        if (
            not financial_pack_is_candidate_eligible(pack) or assessment.critical_veto
            or basis is None or not set(basis.evidence_ids) <= evidence_ids
            or set(assessment.reviewed_gap_ids) != {gap.gap_id for gap in pack.evidence_gaps}
            or any(gap.gap_type not in {
                FinancialGapType.MISSING_FACT, FinancialGapType.INSUFFICIENT_PERIODS,
                FinancialGapType.NON_CONTIGUOUS_PERIODS, FinancialGapType.INSUFFICIENT_PEER_SAMPLE,
                FinancialGapType.MODEL_SAMPLE_INSUFFICIENT,
            } for gap in pack.evidence_gaps)
        ):
            return False
        evidence_repository = EvidenceRepository(self.state)
        documents = DocumentRepository(self.state)
        originals = set()
        for evidence_id in basis.evidence_ids:
            evidence = evidence_repository.get_evidence(evidence_id)
            if evidence is None or evidence.evidence_grade is not EvidenceGrade.PRIMARY_OFFICIAL:
                return False
            document = documents.get_model(evidence.document_id)
            if document is None or pack.company_id not in document.company_ids:
                return False
            originals.add(evidence.snapshot_id)
        for snapshot_id in originals | set(pack.source_snapshot_ids):
            snapshot = self.state.get_snapshot(snapshot_id)
            if snapshot is None or not self.objects.verify(snapshot.object_sha256):
                return False
        return bool(originals.intersection(pack.source_snapshot_ids))

    def _component_lineage_is_registered(self, item: object) -> bool:
        evidence_repository = EvidenceRepository(self.state)
        qualitative_ids = {
            evidence_id
            for component in (item, *getattr(item, "factors", ()))
            if (basis := getattr(component, "qualitative_basis", None)) is not None
            for evidence_id in basis.evidence_ids
        }
        for evidence_id in set(getattr(item, "evidence_ids", ())) | qualitative_ids:
            evidence = evidence_repository.get_evidence(evidence_id)
            if evidence is None or not self.objects.verify(evidence.excerpt_object_sha256):
                return False
            if evidence_id in qualitative_ids and evidence.fact_status.value in {
                "CONFLICTED", "UNVERIFIED",
            }:
                return False
        source_ids = tuple(getattr(item, "source_artifact_ids", ()))
        source_hashes = tuple(getattr(item, "source_object_hashes", ()))
        if len(source_ids) != len(source_hashes):
            return False
        for artifact_id, expected_hash in zip(source_ids, source_hashes, strict=True):
            record = self.state.artifact_record(artifact_id)
            if (
                record is None
                or str(record["object_hash"]) != expected_hash
                or not self.objects.verify(expected_hash)
            ):
                return False
        for artifact_id in tuple(getattr(item, "raw_fact_artifact_ids", ())):
            record = self.state.artifact_record(artifact_id)
            if record is None or not self.objects.verify(str(record["object_hash"])):
                return False
        return True

    def _financial_quality_is_formal(self, item: FinancialQualityAssessment) -> bool:
        placeholders = {"NOT_SEPARATELY_EXPOSED", "COVERED_BY_CANONICAL_FINANCIAL_INTEGRITY"}
        return (
            self._component_lineage_is_registered(item)
            and bool(item.evidence_ids)
            and item.audit_opinion not in placeholders
            and all(value not in placeholders for value in item.checks.values())
        )

    def _governance_is_formal(self, item: GovernanceAssessment) -> bool:
        placeholders = {"NOT_SEPARATELY_EXPOSED", "COVERED_BY_CANONICAL_GOVERNANCE_RESEARCH"}
        return (
            self._component_lineage_is_registered(item)
            and bool(item.evidence_ids)
            and item.controller is not None
            and all(value not in placeholders for value in item.checks.values())
        )

    def _macro_is_formal(self, item: MacroResearchOutcome) -> bool:
        return (
            self._component_lineage_is_registered(item)
            and bool(item.evidence_ids)
            and all(
                not (isinstance(value, str) and value.startswith("NOT_SEPARATELY_EXPOSED"))
                for value in item.dimensions.values()
            )
        )

    def _industry_is_formal(self, item: IndustryResearchOutcome) -> bool:
        return (
            self._component_lineage_is_registered(item)
            and bool(item.evidence_ids)
            and item.recommendation_peer_coverage_complete()
            and all(
                not (isinstance(value, str) and value.startswith("NOT_SEPARATELY_EXPOSED"))
                for value in item.dimensions.values()
            )
        )

    def _load_typed_member_artifacts(
        self,
        output: ResearchRoleOutput,
        model: type[object],
    ) -> list[object] | None:
        values: list[object] = []
        for artifact_id in output.member_artifact_ids:
            record = self.state.artifact_record(artifact_id)
            if record is None or str(record["type"]) != model.__name__:
                return None
            object_hash = str(record["object_hash"])
            if not self.objects.verify(object_hash):
                return None
            try:
                value = model.model_validate_json(self.objects.get_bytes(object_hash))  # type: ignore[attr-defined]
            except ValueError:
                return None
            if not self._component_lineage_is_registered(value):
                return None
            for component in (value, *getattr(value, "factors", ())):
                basis = getattr(component, "qualitative_basis", None)
                if basis is not None and not set(basis.evidence_ids) <= set(output.evidence_ids):
                    return None
            values.append(value)
        return values or None

    def _technical_snapshot(
        self, artifact_id: str, expected_hash: str
    ) -> TechnicalIndicatorSnapshot | None:
        """Inspect only registered technical provenance, without replaying bars."""
        record = self.state.artifact_record(artifact_id)
        if (
            record is None
            or str(record["type"]) != "TechnicalIndicatorSnapshot"
            or str(record["object_hash"]) != expected_hash
            or not self.objects.verify(expected_hash)
        ):
            return None
        try:
            snapshot = decode_registered_artifact(
                self.objects.get_bytes(expected_hash),
                TechnicalIndicatorSnapshot,
                registry_schema_version=str(record["schema_version"]),
            )
        except ValueError:
            return None
        parent = self.state.artifact_record(snapshot.source_artifact_id)
        if (
            parent is None
            or str(parent["type"]) != "DatasetReleaseManifest"
            or str(parent["object_hash"]) != snapshot.source_object_hash
        ):
            return None
        return snapshot

    def _market_context_technical_valid(self, context: MarketContextPack) -> bool:
        if context.technical_snapshot_artifact_id is None:
            return True
        if context.technical_snapshot_object_hash is None:
            return False
        snapshot = self._technical_snapshot(
            context.technical_snapshot_artifact_id, context.technical_snapshot_object_hash
        )
        return bool(
            snapshot
            and snapshot.instrument_id.split(":")[-1] == context.company_id
            and snapshot.source_artifact_id == context.daily_release_artifact_id
            and snapshot.source_object_hash == context.daily_release_object_hash
            and snapshot.as_of <= context.as_of
        )

    def _quant_technical_sources_valid(self, pack: QuantFactorResearchPack) -> bool:
        """Optional indicator cannot refer to another ticker or a later research instant."""
        identities = {factor.instrument_id for factor in pack.factors}
        for artifact_id, object_hash in zip(
            pack.source_artifact_ids, pack.source_object_hashes, strict=True
        ):
            record = self.state.artifact_record(artifact_id)
            if record is None or str(record["type"]) != "TechnicalIndicatorSnapshot":
                continue
            snapshot = self._technical_snapshot(artifact_id, object_hash)
            if (
                snapshot is None
                or snapshot.instrument_id not in identities
                or snapshot.as_of > pack.as_of
            ):
                return False
        return True

    def _policy_role_checks(
        self,
        task: ResearchTeamTask,
        output: ResearchRoleOutput,
        plan: ResearchTeamPlan,
        resolved: list[PolicyRegimeProfile | IndustryResearchOutcome] | None,
    ) -> dict[str, bool]:
        values = (
            resolved if resolved is not None
            else self._load_typed_member_artifacts(output, PolicyRegimeProfile)
        )
        bound = set(output.evidence_ids)
        formal = bool(values) and len(values) == len(output.member_artifact_ids) and all(
            isinstance(item, PolicyRegimeProfile)
            and (plan.company_id is None or item.company_id == plan.company_id)
            and set(item.evidence_ids) <= bound
            and not item.missing_public_facts
            for item in values
        )
        # Frozen market plans own no recommendation label for this role. Validate
        # the submitted artifact itself without adding a new global readiness key.
        if not task.readiness_checks and not formal:
            raise RoleFieldError(
                "member_artifact_ids",
                "policy output requires typed PolicyRegimeProfile members with bound evidence",
            )
        return {
            check: bool(formal and output.readiness_check_results.get(check))
            for check in task.readiness_checks
        }

    def _typed_full_research_role_checks(
        self,
        task: ResearchTeamTask,
        output: ResearchRoleOutput,
        plan: ResearchTeamPlan,
        resolved: list[PolicyRegimeProfile | IndustryResearchOutcome] | None = None,
    ) -> dict[str, bool] | None:
        if task.role is ResearchTaskRole.POLICY:
            return self._policy_role_checks(task, output, plan, resolved)
        if task.role is ResearchTaskRole.MACRO:
            values = self._load_typed_member_artifacts(output, MacroResearchOutcome)
            formal = bool(values) and all(
                self._macro_is_formal(item)
                for item in values
                if isinstance(item, MacroResearchOutcome)
            )
            return {check: formal for check in task.readiness_checks}
        if task.role is ResearchTaskRole.INDUSTRY:
            values = self._load_typed_member_artifacts(output, IndustryResearchOutcome)
            formal = bool(values) and all(
                self._industry_is_formal(item)
                for item in values
                if isinstance(item, IndustryResearchOutcome)
            )
            return {check: formal for check in task.readiness_checks}
        if task.role is ResearchTaskRole.FUNDAMENTAL:
            values = self._load_typed_member_artifacts(output, CompanyFundamentalSnapshot)
            formal = bool(values) and all(
                item.recommendation_ready()
                for item in values
                if isinstance(item, CompanyFundamentalSnapshot)
            )
            return {check: formal for check in task.readiness_checks}
        if task.role is ResearchTaskRole.GOVERNANCE:
            values = self._load_typed_member_artifacts(output, GovernanceAssessment)
            formal = bool(values) and all(
                self._governance_is_formal(item)
                for item in values
                if isinstance(item, GovernanceAssessment)
            )
            return {check: formal for check in task.readiness_checks}
        if task.role is ResearchTaskRole.CATALYST:
            values = self._load_typed_member_artifacts(output, NewsEventResearchPack)
            formal = bool(values) and all(
                item.recommendation_ready(
                    required_windows=self.full_research_news_windows,
                    required_categories=self.full_research_news_categories,
                )
                for item in values
                if isinstance(item, NewsEventResearchPack)
            )
            return {check: formal for check in task.readiness_checks}
        if task.role is ResearchTaskRole.QUANT_FACTOR:
            values = self._load_typed_member_artifacts(output, QuantFactorResearchPack)
            formal = bool(values) and all(
                item.recommendation_ready() and self._quant_technical_sources_valid(item)
                for item in values
                if isinstance(item, QuantFactorResearchPack)
            )
            return {check: formal for check in task.readiness_checks}
        if task.role is ResearchTaskRole.REVIEWER:
            values = self._load_typed_member_artifacts(output, ChallengerAssessment)
            formal = bool(values) and all(
                not item.primary_final_label_visible and not item.material_conflict_with_primary
                for item in values
                if isinstance(item, ChallengerAssessment)
            )
            return {check: formal for check in task.readiness_checks}
        return None

    def _validate_independence(
        self,
        plan: ResearchTeamPlan,
        task: ResearchTeamTask,
        result: ResearchRoleResult,
    ) -> None:
        counterpart = {
            ResearchTaskRole.BULL: "bear-case",
            ResearchTaskRole.BEAR: "bull-case",
        }.get(task.role)
        if counterpart is None:
            return
        checkpoint = self._task_checkpoint(plan.plan_id, counterpart)
        if checkpoint is None:
            return
        other = checkpoint["cursor"].get("independent_context_id")
        if other == result.independent_context_id:
            raise ValueError("Bull and Bear must use different independent_context_id values")

    def _readiness_input_hashes(self, plan: ResearchTeamPlan | None) -> list[str]:
        if plan is None:
            return []
        hashes: set[str] = set()
        plan_record = self.state.artifact_record(f"ResearchTeamPlan:{plan.plan_id}")
        if plan_record is not None:
            hashes.add(str(plan_record["object_hash"]))
        for task in plan.tasks:
            if task.role is ResearchTaskRole.RECOMMENDATION_GATE:
                continue
            checkpoint = self.state.get_checkpoint(
                "research-team-task", f"{plan.plan_id}:{task.task_id}",
            )
            if checkpoint is not None and checkpoint.get("object_hash"):
                hashes.add(str(checkpoint["object_hash"]))
        return sorted(hashes)

    @staticmethod
    def _company_tasks(created_at: datetime) -> list[ResearchTeamTask]:
        raw = [
            ("company-intent", ResearchTaskRole.CIO, 0, [], None, "CompanyResearchIntent"),
            (
                "macro-regime",
                ResearchTaskRole.MACRO,
                1,
                ["company-intent"],
                None,
                "MacroResearchOutcome",
            ),
            (
                "policy-regime",
                ResearchTaskRole.POLICY,
                1,
                ["company-intent"],
                None,
                "PolicyRegimeProfile",
            ),
            (
                "industry-value-chain",
                ResearchTaskRole.INDUSTRY,
                1,
                ["company-intent"],
                None,
                "IndustryResearchOutcome",
            ),
            (
                "governance-management-quality",
                ResearchTaskRole.GOVERNANCE,
                1,
                ["company-intent"],
                None,
                "GovernanceAssessment",
            ),
            (
                "company-financial-integrity",
                ResearchTaskRole.FINANCIAL_INTEGRITY,
                2,
                ["company-intent"],
                None,
                "FinancialIntegrityEvidencePack",
            ),
            (
                "company-fundamental",
                ResearchTaskRole.FUNDAMENTAL,
                3,
                ["company-financial-integrity", "industry-value-chain"],
                None,
                "CompanyFundamentalSnapshot",
            ),
            (
                "company-catalyst",
                ResearchTaskRole.CATALYST,
                3,
                [
                    "governance-management-quality",
                    "industry-value-chain",
                    "macro-regime",
                    "policy-regime",
                ],
                None,
                "NewsEventResearchPack",
            ),
            (
                "company-market-context",
                ResearchTaskRole.MARKET_CONTEXT,
                2,
                ["company-intent"],
                None,
                "MarketContextPack",
            ),
            (
                "valuation",
                ResearchTaskRole.VALUATION,
                4,
                ["company-financial-integrity", "company-fundamental", "company-market-context"],
                None,
                "ValuationPack",
            ),
            (
                "quant-factor",
                ResearchTaskRole.QUANT_FACTOR,
                5,
                ["company-fundamental", "company-market-context", "valuation"],
                None,
                "QuantFactorResearchPack",
            ),
            (
                "bull-case",
                ResearchTaskRole.BULL,
                5,
                ["company-catalyst", "governance-management-quality", "valuation"],
                None,
                "IndependentBullCase",
            ),
            (
                "bear-case",
                ResearchTaskRole.BEAR,
                5,
                ["company-catalyst", "governance-management-quality", "valuation"],
                None,
                "IndependentBearCase",
            ),
            (
                "investment-red-team",
                ResearchTaskRole.REVIEWER,
                6,
                ["bear-case", "bull-case"],
                None,
                "ChallengerAssessment",
            ),
            (
                "model-risk-validation",
                ResearchTaskRole.MODEL_RISK,
                6,
                ["bear-case", "bull-case", "company-financial-integrity", "valuation"],
                None,
                "ModelRiskValidationReport",
            ),
            (
                "committee",
                ResearchTaskRole.COMMITTEE,
                7,
                ["investment-red-team", "model-risk-validation", "quant-factor"],
                None,
                "DecisionPack",
            ),
            (
                "recommendation-gate",
                ResearchTaskRole.RECOMMENDATION_GATE,
                8,
                ["committee"],
                None,
                "FullResearchInputReadinessReport",
            ),
        ]
        readiness_by_task: dict[str, list[str]] = {
            "macro-regime": ["MACRO_REGIME"],
            "policy-regime": ["POLICY_REGIME"],
            "industry-value-chain": ["INDUSTRY_PROFILE"],
            "governance-management-quality": ["GOVERNANCE_QUALITY"],
            "company-financial-integrity": ["FINANCIAL_INTEGRITY"],
            "company-fundamental": [
                "COMPANY_ECONOMICS",
                "DRIVER_TREE",
                "FORECAST_BULL_BASE_BEAR",
            ],
            "company-catalyst": ["CATALYST_RISK"],
            "company-market-context": ["MARKET_PRICE_ANCHOR"],
            "valuation": ["VALUATION"],
            "quant-factor": ["QUANT_FACTOR"],
            "bull-case": ["BULL_CASE"],
            "bear-case": ["BEAR_CASE"],
            "investment-red-team": ["INDEPENDENT_REVIEW"],
            "model-risk-validation": ["MODEL_RISK_VALIDATION"],
            "committee": ["COMMITTEE"],
        }
        return [
            ResearchTeamTask(
                task_id=task_id,
                role=role,
                stage=stage,
                dependencies=sorted(dependencies),
                fanout_key=fanout_key,
                required_for_recommendation=(role is not ResearchTaskRole.RECOMMENDATION_GATE),
                output_contract=output_contract,
                readiness_checks=sorted(readiness_by_task.get(task_id, [])),
                created_at=created_at,
            )
            for task_id, role, stage, dependencies, fanout_key, output_contract in raw
        ]

    @staticmethod
    def _full_market_tasks(created_at: datetime) -> list[ResearchTeamTask]:
        raw = [
            ("cio-intent", ResearchTaskRole.CIO, 0, [], None, "ResearchIntent"),
            (
                "macro-regime",
                ResearchTaskRole.MACRO,
                1,
                ["cio-intent"],
                None,
                "MacroResearchOutcome",
            ),
            (
                "policy-regime",
                ResearchTaskRole.POLICY,
                1,
                ["cio-intent"],
                None,
                "PolicyRegimeProfile",
            ),
            (
                "liquidity-risk",
                ResearchTaskRole.LIQUIDITY_RISK,
                1,
                ["cio-intent"],
                None,
                "MarketRiskProfile",
            ),
            (
                "universe-acquisition",
                ResearchTaskRole.UNIVERSE,
                1,
                ["cio-intent"],
                None,
                "CandidateUniverseProof",
            ),
            (
                "blind-candidate-scan",
                ResearchTaskRole.BLIND_CANDIDATE,
                2,
                ["universe-acquisition"],
                None,
                "BlindCandidateShortlist",
            ),
            (
                "sector-comparison",
                ResearchTaskRole.INDUSTRY,
                3,
                ["blind-candidate-scan", "liquidity-risk", "macro-regime", "policy-regime"],
                None,
                "IndustryResearchOutcomeSet",
            ),
            (
                "company-fundamental",
                ResearchTaskRole.FUNDAMENTAL,
                4,
                ["sector-comparison"],
                "candidate_shortlist",
                "CompanyFundamentalSnapshotSet",
            ),
            (
                "company-financial-integrity",
                ResearchTaskRole.FINANCIAL_INTEGRITY,
                4,
                ["sector-comparison"],
                "candidate_shortlist",
                "FinancialIntegrityEvidencePackSet",
            ),
            (
                "company-governance",
                ResearchTaskRole.GOVERNANCE,
                4,
                ["sector-comparison"],
                "candidate_shortlist",
                "GovernanceAssessmentSet",
            ),
            (
                "company-catalyst",
                ResearchTaskRole.CATALYST,
                4,
                ["sector-comparison"],
                "candidate_shortlist",
                "NewsEventResearchPackSet",
            ),
            (
                "company-market-context",
                ResearchTaskRole.MARKET_CONTEXT,
                4,
                ["sector-comparison"],
                "candidate_shortlist",
                "MarketContextPackSet",
            ),
            (
                "valuation",
                ResearchTaskRole.VALUATION,
                5,
                ["company-financial-integrity", "company-fundamental", "company-market-context"],
                "candidate_shortlist",
                "ValuationPackSet",
            ),
            (
                "quant-factor",
                ResearchTaskRole.QUANT_FACTOR,
                6,
                ["company-fundamental", "company-market-context", "valuation"],
                "candidate_shortlist",
                "QuantFactorResearchPack",
            ),
            (
                "bull-case",
                ResearchTaskRole.BULL,
                6,
                ["company-catalyst", "company-governance", "valuation"],
                "candidate_shortlist",
                "IndependentBullCaseSet",
            ),
            (
                "bear-case",
                ResearchTaskRole.BEAR,
                6,
                ["company-catalyst", "company-governance", "valuation"],
                "candidate_shortlist",
                "IndependentBearCaseSet",
            ),
            (
                "independent-review",
                ResearchTaskRole.REVIEWER,
                7,
                ["bear-case", "bull-case"],
                "candidate_shortlist",
                "ChallengerAssessmentSet",
            ),
            (
                "committee",
                ResearchTaskRole.COMMITTEE,
                8,
                ["independent-review", "quant-factor"],
                "candidate_shortlist",
                "DecisionPackSet",
            ),
            (
                "portfolio-construction",
                ResearchTaskRole.PORTFOLIO,
                9,
                ["committee"],
                None,
                "ApprovedPortfolioProposal",
            ),
            (
                "recommendation-gate",
                ResearchTaskRole.RECOMMENDATION_GATE,
                10,
                ["portfolio-construction"],
                None,
                "FullResearchInputReadinessReport",
            ),
        ]
        readiness_by_task: dict[str, list[str]] = {
            "macro-regime": ["MACRO_REGIME"],
            "universe-acquisition": ["UNIVERSE_COVERAGE"],
            "blind-candidate-scan": ["BLIND_CANDIDATE_SCAN"],
            "sector-comparison": ["SECTOR_COMPARISON"],
            "company-fundamental": [
                "COMPANY_ECONOMICS",
                "DRIVER_TREE",
                "FORECAST_BULL_BASE_BEAR",
                "INDUSTRY_PROFILE",
            ],
            "company-financial-integrity": ["FINANCIAL_INTEGRITY"],
            "company-governance": ["GOVERNANCE_QUALITY"],
            "company-catalyst": ["CATALYST_RISK"],
            "company-market-context": ["MARKET_PRICE_ANCHOR"],
            "valuation": ["VALUATION"],
            "quant-factor": ["QUANT_FACTOR"],
            "bull-case": ["BULL_CASE"],
            "bear-case": ["BEAR_CASE"],
            "independent-review": ["INDEPENDENT_REVIEW"],
            "committee": ["COMMITTEE"],
            "portfolio-construction": ["PORTFOLIO_CONSTRUCTION"],
        }
        return [
            ResearchTeamTask(
                task_id=task_id,
                role=role,
                stage=stage,
                dependencies=sorted(dependencies),
                fanout_key=fanout_key,
                required_for_recommendation=(role is not ResearchTaskRole.RECOMMENDATION_GATE),
                output_contract=output_contract,
                readiness_checks=sorted(readiness_by_task.get(task_id, [])),
                created_at=created_at,
            )
            for task_id, role, stage, dependencies, fanout_key, output_contract in raw
        ]


__all__ = [
    "ResearchTeamPolicy",
    "ResearchTeamService",
    "detect_hardware_budget",
    "load_research_team_policy",
]
