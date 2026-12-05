"""Fail-closed recommendation-level research, portfolio, publication and replay gates."""

from __future__ import annotations

import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import yaml

from astock.core.artifact_reading import decode_registered_artifact
from astock.core.errors import PolicyError, StorageError
from astock.core.hashing import canonical_json_bytes
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.canonical_state import normalized_instrument
from astock.investor_orchestration.investment_expectations import (
    current_expectation_values,
    resolve_investment_expectation,
)
from astock.investor_orchestration.investment_objectives import (
    goal_entry_ceiling,
    objective_projection,
)
from astock.investor_orchestration.models import InvestorRequestEnvelope
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.utils import content_hash, utc_now
from astock.paper_trading.operation import PaperTradingRuleBook, load_paper_trading_rules
from astock.paper_trading.replay import load_fee_schedule
from astock.portfolio.research_sizing import (
    research_buy_units,
    scenario_kelly,
    staged_buy_fee,
)
from astock.schemas.adaptation import ResearchModule
from astock.schemas.agent_observability import ResearchResourceBudget
from astock.schemas.continuous_monitoring import (
    MonitorComparison,
    MonitorMetric,
    MonitorRuleAction,
    MonitorRuleRequest,
)
from astock.schemas.entry_quality import EntryQualityState
from astock.schemas.full_research import (
    CandidateRankingEntry,
    ChallengerAssessment,
    CompanyFundamentalSnapshot,
    CurrentSourceSnapshot,
    EvidenceConflict,
    ExecutionInstruction,
    FinancialQualityAssessment,
    FullResearchComponentType,
    FullResearchDAGReceipt,
    FullResearchNode,
    FullResearchNodeExecution,
    FullResearchNodeStatus,
    FullResearchRequestContract,
    GovernanceAssessment,
    IndustryResearchOutcome,
    MacroResearchOutcome,
    ModelPortfolioAssumptions,
    NewsEventResearchPack,
    PortfolioAssumptionSource,
    PortfolioConstructionSnapshot,
    PortfolioPositionPlan,
    PortfolioRiskAudit,
    PublicationDecision,
    QuantFactorResearchPack,
    RecommendationReevaluationRecord,
    RecommendationResearchReceipt,
    RecommendationValuationSnapshot,
    ScenarioSizingAudit,
    SourceFamily,
    SourceLineageEntry,
)
from astock.schemas.market import Market
from astock.schemas.paper import ReplayFeeSchedule
from astock.schemas.portfolio import (
    PortfolioAnalysisReport,
    PortfolioAnalysisRequest,
    PortfolioAssetRisk,
    PortfolioRiskMetrics,
)
from astock.schemas.research_production import CatalystRecordRequest
from astock.schemas.research_seeds import ResearchSeed, ResearchSeedReport

if TYPE_CHECKING:
    from astock.portfolio.regime_budget import ShadowRiskBudget
    from astock.portfolio.selection import SelectionAsset, SelectionCandidate, SelectionResult

_POLICY_PATH = Path("configs/full_research_recommendation.yaml")


def load_frozen_seed_reports(
    state: StateStore, objects: ObjectStore, receipt: RecommendationResearchReceipt,
) -> tuple[ResearchSeedReport, ...]:
    """Read only the immutable seed reports bound to this recommendation."""
    reports: list[ResearchSeedReport] = []
    for artifact_id, expected_hash in sorted(receipt.input_artifact_hashes.items()):
        record = state.artifact_record(artifact_id)
        if record is None or record["type"] != "ResearchSeedReport":
            continue
        if str(record["object_hash"]) != expected_hash:
            raise ValueError("recommendation seed lineage hash differs from sealed receipt")
        reports.append(decode_registered_artifact(
            objects.get_bytes(expected_hash), ResearchSeedReport,
            registry_schema_version=str(record["schema_version"]),
        ))
    return tuple(reports)


_COMPONENT_MODELS: dict[FullResearchComponentType, type[Any]] = {
    FullResearchComponentType.MACRO: MacroResearchOutcome,
    FullResearchComponentType.INDUSTRY: IndustryResearchOutcome,
    FullResearchComponentType.FUNDAMENTAL: CompanyFundamentalSnapshot,
    FullResearchComponentType.FINANCIAL_QUALITY: FinancialQualityAssessment,
    FullResearchComponentType.GOVERNANCE: GovernanceAssessment,
    FullResearchComponentType.EVENT_RESEARCH: NewsEventResearchPack,
    FullResearchComponentType.QUANT_FACTOR: QuantFactorResearchPack,
    FullResearchComponentType.CHALLENGER: ChallengerAssessment,
}


class FullResearchPolicy:
    """Validated access to the checked-in recommendation policy."""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        self.raw = dict(raw)
        if self.raw.get("schema_version") != "full-research-recommendation-policy-v1":
            raise ValueError("unsupported full research policy schema")
        if self.raw.get("policy_id") not in {
            "full-research-recommendation-v1", "full-research-recommendation-v2",
        }:
            raise ValueError("unexpected full research policy identity")
        if self.raw.get("status") != "ENABLED":
            raise ValueError("full research recommendation policy must be ENABLED")
        configured_nodes = tuple(
            FullResearchNode(value) for value in self.raw["mandatory_dag"]["nodes"]
        )
        if configured_nodes != tuple(FullResearchNode):
            raise ValueError(
                "configured Mandatory Research DAG differs from the canonical node order"
            )
        allowed = set(self.raw["mandatory_dag"]["allowed_statuses"])
        if allowed != {item.value for item in FullResearchNodeStatus}:
            raise ValueError("configured research node statuses differ from the canonical contract")
        multipliers = self.raw.get("portfolio", {}).get("entry_quality_weight_multipliers", {})
        if not isinstance(multipliers, dict):
            raise ValueError("entry-quality portfolio multipliers must be a mapping")
        if multipliers and set(multipliers) != {state.value for state in EntryQualityState}:
            raise ValueError("entry-quality portfolio multipliers must cover every canonical state")
        for state, value in multipliers.items():
            multiplier = Decimal(str(value))
            if not str(state) or not Decimal("0") <= multiplier <= Decimal("1"):
                raise ValueError("entry-quality portfolio multiplier is outside 0..1")

    @classmethod
    def load(cls, project_root: Path | None = None) -> FullResearchPolicy:
        root = project_root or Path(__file__).resolve().parents[3]
        payload = yaml.safe_load((root / _POLICY_PATH).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("full research policy must be a mapping")
        return cls(payload)

    @property
    def policy_id(self) -> str:
        return str(self.raw["policy_id"])

    @property
    def mandatory_nodes(self) -> tuple[FullResearchNode, ...]:
        return tuple(FullResearchNode(value) for value in self.raw["mandatory_dag"]["nodes"])

    @property
    def degraded_allowed(self) -> tuple[FullResearchNode, ...]:
        return tuple(
            FullResearchNode(value) for value in self.raw["mandatory_dag"]["degraded_allowed"]
        )

    @property
    def critical_source_families(self) -> tuple[SourceFamily, ...]:
        return tuple(SourceFamily(value) for value in self.raw["critical_source_families"])

    @property
    def quote_freshness_sla_seconds(self) -> int:
        return int(self.raw["execution"]["current_quote_freshness_sla_seconds"])

    @property
    def portfolio(self) -> Mapping[str, Any]:
        return self.raw["portfolio"]


def _weight_limit(
    contract: FullResearchRequestContract, config: Mapping[str, Any], key: str,
) -> Decimal:
    value = Decimal(str(contract.portfolio_assumptions.user_constraints.get(key, config[key])))
    if not value.is_finite() or not 0 <= value <= 1:
        raise ValueError(f"{key} must be a fraction between zero and one")
    return value


def equity_allocation_limits(
    assumptions: Mapping[str, Any], single: Decimal, industry: Decimal, total: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Tighten policy caps using the exact fractions in the frozen investor mandate."""
    limits = []
    for default, keys in (
        (single, ("max_single_weight", "max_single_position", "max_single_name_weight")),
        (industry, ("max_industry_weight", "max_industry_exposure")),
        (total, ("max_total_equity_weight", "max_total_exposure")),
    ):
        limit = default
        for key in keys:
            if key in assumptions:
                try:
                    value = Decimal(str(assumptions[key]))
                except InvalidOperation as exc:
                    raise ValueError(f"{key} must be a fraction between zero and one") from exc
                if not value.is_finite() or not 0 <= value <= 1:
                    raise ValueError(f"{key} must be a fraction between zero and one")
                limit = min(limit, value)
        limits.append(limit)
    return limits[0], limits[1], limits[2]


def _full_investment_position_budget(audit: Mapping[str, Any], all_in_amount: Decimal) -> Decimal:
    """Return the sole unrestricted cash budget or the discrete position's verified cost."""
    total = Decimal(str(audit["max_total"]))
    if (
        int(audit["eligible_count"]) == 1 and not audit["require_factor_data"]
        and Decimal(str(audit["max_factor"])) == Decimal(str(audit["max_corr"])) == 1
        and min(Decimal(str(audit["max_single"])), Decimal(str(audit["max_industry"]))) >= total
    ):
        return Decimal(str(audit["capital"])) * total
    return all_in_amount


def explicit_risk_violations(
    constraints: Mapping[str, Any], metrics: PortfolioRiskMetrics | None,
) -> set[str]:
    """Use one interpretation of the user's statistical limits in assembly and replay."""
    violations: set[str] = set()
    for name, value in (
        ("max_market_beta", metrics.beta_to_benchmark if metrics else None),
        ("max_drawdown", metrics.max_drawdown if metrics else None),
        ("target_annualized_volatility", metrics.annualized_volatility if metrics else None),
    ):
        if name not in constraints:
            continue
        limit = Decimal(str(constraints[name]))
        if not limit.is_finite():
            raise ValueError("explicit risk limit must be finite")
        if value is None:
            violations.add(f"EXPLICIT_RISK_LIMIT_UNVERIFIED:{name}")
        elif Decimal(str(value)) > limit:
            violations.add(f"EXPLICIT_RISK_LIMIT:{name}")
    return violations


def _explicit_return_limits(
    contract: FullResearchRequestContract,
) -> tuple[Decimal | None, Decimal | None]:
    constraints = contract.portfolio_assumptions.user_constraints
    limits: list[Decimal | None] = []
    for key, minimum in (("min_expected_return_lower", -1), ("max_downside_absolute", 0)):
        if key not in constraints:
            limits.append(None)
            continue
        try:
            limit = Decimal(str(constraints[key]))
        except InvalidOperation as exc:
            raise ValueError(f"{key} requires an explicit decimal fraction") from exc
        if not limit.is_finite() or limit < minimum or (minimum == 0 and limit > 1):
            raise ValueError(f"{key} is outside its fractional return or loss range")
        limits.append(limit)
    return limits[0], limits[1]


def _return_limit_exclusion(
    limits: tuple[Decimal | None, Decimal | None],
    candidate: CandidateRankingEntry,
    valuation: RecommendationValuationSnapshot,
) -> str | None:
    # These limits apply to the research horizon. An annual objective is projected separately.
    floor, cap = limits
    if floor is not None:
        if candidate.expected_return is None or valuation.expected_return_mean is None:
            return "USER_MIN_EXPECTED_RETURN_UNVERIFIED"
        if min(candidate.expected_return, valuation.expected_return_mean) < floor:
            return "USER_MIN_EXPECTED_RETURN_NOT_MET"
    if cap is not None:
        if candidate.downside is None or valuation.expected_return_downside is None:
            return "USER_MAX_DOWNSIDE_UNVERIFIED"
        if max(candidate.downside, -valuation.expected_return_downside) > cap:
            return "USER_MAX_DOWNSIDE_EXCEEDED"
    return None


class FullResearchRecommendationService:
    """Build and certify recommendation-level projections over canonical artifacts."""

    def __init__(
        self,
        store: InvestorOrchestrationStore | None = None,
        *,
        project_root: Path | None = None,
        policy: FullResearchPolicy | None = None,
        objects: ObjectStore | None = None,
    ) -> None:
        self.project_root = project_root or Path(__file__).resolve().parents[3]
        self.policy = policy or FullResearchPolicy.load(self.project_root)
        self.store = store
        self.state = StateStore(store.path) if store is not None else None
        self.objects = (
            objects
            if objects is not None
            else ObjectStore(store.path.parent / "objects" / "sha256", state=self.state)
            if store is not None
            else None
        )
        if self.objects is not None and self.state is not None:
            self.objects.bind_state(self.state)

    def register_component(
        self,
        component_type: FullResearchComponentType,
        payload: Mapping[str, Any],
    ) -> dict[str, str]:
        """Register one typed Full Research component in the canonical stores."""

        if self.state is None or self.objects is None:
            raise ValueError("component registration requires canonical local stores")
        model_type = _COMPONENT_MODELS[component_type]
        component = model_type.model_validate(payload)
        input_hashes: set[str] = set()

        source_ids = tuple(getattr(component, "source_artifact_ids", ()))
        source_hashes = tuple(getattr(component, "source_object_hashes", ()))
        if len(source_ids) != len(source_hashes):
            raise ValueError("component source artifact/hash lineage must be one-to-one")
        for artifact_id, expected_hash in zip(source_ids, source_hashes, strict=True):
            record = self.state.artifact_record(artifact_id)
            if record is None or str(record["object_hash"]) != expected_hash:
                raise ValueError("component source artifact/hash binding is not canonical")
            self.objects.get_bytes(expected_hash)
            input_hashes.add(expected_hash)

        raw_fact_ids = tuple(getattr(component, "raw_fact_artifact_ids", ()))
        for artifact_id in raw_fact_ids:
            record = self.state.artifact_record(artifact_id)
            if record is None:
                raise ValueError("component raw-fact artifact is unavailable")
            digest = str(record["object_hash"])
            self.objects.get_bytes(digest)
            input_hashes.add(digest)

        from astock.evidence.repository import EvidenceRepository

        evidence_repository = EvidenceRepository(self.state)
        qualitative_ids = {
            evidence_id
            for item in (component, *getattr(component, "factors", ()))
            if (basis := getattr(item, "qualitative_basis", None)) is not None
            for evidence_id in basis.evidence_ids
        }
        for evidence_id in set(getattr(component, "evidence_ids", ())) | qualitative_ids:
            evidence = evidence_repository.get_evidence(evidence_id)
            if evidence is None:
                raise ValueError("component references unknown Evidence")
            if evidence_id in qualitative_ids and evidence.fact_status.value in {
                "CONFLICTED", "UNVERIFIED",
            }:
                raise ValueError("qualitative research requires verified, nonconflicting Evidence")
            self.objects.get_bytes(evidence.excerpt_object_sha256)
            input_hashes.add(evidence.excerpt_object_sha256)

        reference = self.objects.put_json(component.model_dump(mode="json"))
        artifact_id = f"{model_type.__name__}:{content_hash(component.model_dump(mode='json'))}"
        self.state.register_artifact(
            artifact_id=artifact_id,
            artifact_type=model_type.__name__,
            schema_version=str(component.schema_version),
            object_hash=reference.sha256,
            input_hashes=sorted(input_hashes),
        )
        return {
            "artifact_id": artifact_id,
            "artifact_type": model_type.__name__,
            "object_hash": reference.sha256,
        }

    def request_contract(self, request: InvestorRequestEnvelope) -> FullResearchRequestContract:
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        if request.normalized_intent.value != "FULL_RESEARCH_RECOMMENDATION":
            raise ValueError("recommendation request did not enter FULL_RESEARCH_RECOMMENDATION")
        requested_count = request.requested_stock_count()
        cached = self._cached_expectation_contract(request)
        if cached is not None:
            if requested_count is not None and requested_count != cached.requested_count:
                raise ValueError("request identity changes the frozen stock count")
            return cached
        parent = self._parent_expectation_contract(request)
        if parent is not None:
            if requested_count is not None and requested_count != parent.requested_count:
                raise ValueError("child request changes the frozen stock count")
            contract = FullResearchRequestContract(
                request_id=request.request_id,
                as_of_timestamp=request.analysis_as_of,
                raw_text_hash=content_hash(request.raw_text),
                account_id=request.account_id,
                portfolio_assumptions=parent.portfolio_assumptions,
                resource_budget=parent.resource_budget,
                resource_profile=parent.resource_profile,
                resource_request_id=parent.resource_request_id,
                resource_started_at=parent.resource_started_at,
                requested_instruments=tuple(request.entity_ids),
                requested_count=parent.requested_count,
                current_recommendation=request.research_mode == "CURRENT",
                decision_context=(
                    "EXISTING_HOLDING"
                    if request.metadata.get("full_research_holding_context")
                    else "NEW_ALLOCATION"
                ),
            )
            self._persist_expectation_contract(contract)
            return self._cached_expectation_contract(request) or contract
        defaults = self.policy.raw["model_portfolio_defaults"]
        supplied_raw = request.metadata.get("portfolio_assumptions")
        supplied = supplied_raw if isinstance(supplied_raw, Mapping) else None
        payload = dict(defaults)
        user_constraints: dict[str, str | int | float | bool] = {}
        if supplied is not None:
            payload.update(supplied)
            user_constraints = {
                str(key): value
                for key, value in supplied.items()
                if isinstance(value, (str, int, float, bool))
            }
        expectation = resolve_investment_expectation(
            raw_text=request.raw_text,
            supplied_assumptions=supplied,
            defaults=defaults,
            state=self.state,
            objects=self.objects,
            request_id=request.request_id,
            account_id=request.account_id,
            as_of=request.question_time,
            **self.policy.raw.get("investment_expectation", {}),
        )
        source = (
            PortfolioAssumptionSource.USER
            if supplied is not None
            or expectation.capital_source.value == "CURRENT_USER"
            or expectation.target_annual_return is not None
            else PortfolioAssumptionSource.MODEL_PORTFOLIO
        )
        risk_profile_value = payload.get("risk_profile")
        risk_profile_raw = (
            str(risk_profile_value).upper() if risk_profile_value is not None else None
        )
        if risk_profile_raw is not None and risk_profile_raw not in {"LOW", "MEDIUM", "HIGH"}:
            raise ValueError("portfolio risk profile must be LOW, MEDIUM or HIGH when supplied")
        risk_profile = cast(Literal["LOW", "MEDIUM", "HIGH"] | None, risk_profile_raw)
        assumptions = ModelPortfolioAssumptions(
            source=source,
            capital_rmb=expectation.capital_rmb,
            target_annual_return=expectation.target_annual_return,
            capital_source=expectation.capital_source,
            target_annual_return_source=expectation.target_annual_return_source,
            expectation_history_references=expectation.history_references,
            expectation_notes=expectation.notes,
            risk_profile=risk_profile,
            horizon_min_months=int(
                payload.get("horizon_min_months", defaults["horizon_min_months"])
            ),
            horizon_max_months=int(
                payload.get("horizon_max_months", defaults["horizon_max_months"])
            ),
            long_only=bool(payload.get("long_only", defaults["long_only"])),
            margin_allowed=bool(payload.get("margin_allowed", defaults["margin_allowed"])),
            short_allowed=bool(payload.get("short_allowed", defaults["short_allowed"])),
            cash_allowed=bool(payload.get("cash_allowed", defaults["cash_allowed"])),
            user_constraints=user_constraints,
        )
        resource_profile = str(request.metadata.get("resource_profile", "COLD")).upper()
        if resource_profile not in {"COLD", "HOT", "SINGLE_SOURCE_FAILURE"}:
            raise ValueError("unknown full-request resource profile")
        budget = ResearchResourceBudget.model_validate(
            self.policy.raw["resource_profiles"][resource_profile]
        )
        contract = FullResearchRequestContract(
            request_id=request.request_id,
            as_of_timestamp=request.analysis_as_of,
            raw_text_hash=content_hash(request.raw_text),
            account_id=request.account_id,
            portfolio_assumptions=assumptions,
            resource_budget=budget,
            resource_profile=cast(Any, resource_profile),
            resource_request_id=request.request_id,
            resource_started_at=request.question_time,
            requested_instruments=tuple(request.entity_ids),
            requested_count=requested_count,
            current_recommendation=request.research_mode == "CURRENT",
            decision_context=(
                "EXISTING_HOLDING"
                if request.metadata.get("full_research_holding_context")
                else "NEW_ALLOCATION"
            ),
        )

        self._persist_expectation_contract(contract)
        return self._cached_expectation_contract(request) or contract

    def matches_request_contract(
        self, request: InvestorRequestEnvelope, contract: FullResearchRequestContract,
    ) -> bool:
        """Match the persisted mandate, retaining historical defaults already frozen there."""
        expected = self.request_contract(request)
        excluded = {"created_at": True, "portfolio_assumptions": {"created_at"}}
        return expected.model_dump(exclude=excluded) == contract.model_dump(exclude=excluded)

    def _parent_expectation_contract(
        self, request: InvestorRequestEnvelope
    ) -> FullResearchRequestContract | None:
        if request.parent_request_id is None:
            return None
        if self.state is None or self.objects is None or not self.state.path.is_file():
            raise ValueError("continuation requires its canonical parent request")
        record = self.state.artifact_record(
            f"FullResearchRequestContract:{content_hash(request.parent_request_id)}"
        )
        if record is None:
            record = self._recover_parent_expectation(request)
        if record is None:
            return None
        if record["type"] != "FullResearchRequestContract":
            raise ValueError("parent request identity collides with another artifact type")
        try:
            contract = FullResearchRequestContract.model_validate_json(
                self.objects.get_bytes(str(record["object_hash"]))
            )
        except (StorageError, OSError, ValueError) as exc:
            raise ValueError("parent investment expectation contract is unavailable") from exc
        if contract.account_id != request.account_id:
            raise ValueError("child request cannot reuse another account's investment expectation")
        supplied_raw = request.metadata.get("portfolio_assumptions")
        supplied = supplied_raw if isinstance(supplied_raw, Mapping) else None
        current_capital, current_target = current_expectation_values(request.raw_text, supplied)
        if (
            current_capital is not None
            and current_capital != contract.portfolio_assumptions.capital_rmb
        ):
            raise ValueError("child request changes the frozen parent principal")
        if (
            current_target is not None
            and current_target != contract.portfolio_assumptions.target_annual_return
        ):
            raise ValueError("child request changes the frozen parent annual target")
        return contract

    def _recover_parent_expectation(
        self, request: InvestorRequestEnvelope,
    ) -> Mapping[str, Any] | None:
        """Recover a known continuation from its original envelopes, never a new budget clock."""
        assert self.state is not None and self.objects is not None
        pending = []
        seen = {request.request_id}
        parent_id = request.parent_request_id
        while parent_id is not None:
            if parent_id in seen or len(seen) > 32:
                raise ValueError("invalid or unbounded research continuation chain")
            seen.add(parent_id)
            if self.state.artifact_record(f"FullResearchRequestContract:{content_hash(parent_id)}"):
                break
            record = self.state.artifact_record(
                f"InvestorRequestEnvelope:{content_hash(parent_id)}",
            )
            if record is None or record["type"] != "InvestorRequestEnvelope":
                raise ValueError("continuation parent is unavailable; resource origin cannot reset")
            parent = InvestorRequestEnvelope.model_validate_json(
                self.objects.get_bytes(str(record["object_hash"])),
            )
            if parent.request_id != parent_id or parent.account_id != request.account_id:
                raise ValueError("continuation parent identity or account differs")
            if parent.question_time > request.question_time:
                raise ValueError("continuation cannot precede its parent request")
            if parent.normalized_intent.value != "FULL_RESEARCH_RECOMMENDATION":
                if not pending:
                    return None
                break
            pending.append(parent)
            parent_id = parent.parent_request_id
        for parent in reversed(pending):
            self.request_contract(parent)
        return self.state.artifact_record(
            f"FullResearchRequestContract:{content_hash(request.parent_request_id)}",
        )

    def _cached_expectation_contract(
        self, request: InvestorRequestEnvelope
    ) -> FullResearchRequestContract | None:
        if self.state is None or self.objects is None or not self.state.path.is_file():
            return None
        try:
            record = self.state.artifact_record(
                f"FullResearchRequestContract:{content_hash(request.request_id)}"
            )
        except (OSError, sqlite3.Error):
            return None
        if record is None:
            return None
        if record["type"] != "FullResearchRequestContract":
            raise ValueError("request identity collides with another artifact type")
        try:
            contract = FullResearchRequestContract.model_validate_json(
                self.objects.get_bytes(str(record["object_hash"]))
            )
        except (StorageError, OSError, ValueError) as exc:
            raise ValueError("frozen investment expectation contract is unavailable") from exc
        if (
            contract.raw_text_hash != content_hash(request.raw_text)
            or contract.account_id != request.account_id
            or contract.as_of_timestamp != request.analysis_as_of
            or contract.current_recommendation != (request.research_mode == "CURRENT")
            or contract.decision_context != (
                "EXISTING_HOLDING" if request.metadata.get("full_research_holding_context")
                else "NEW_ALLOCATION"
            )
            or contract.requested_instruments != tuple(request.entity_ids)
        ):
            raise ValueError("request identity already has different investment expectations")
        supplied_raw = request.metadata.get("portfolio_assumptions")
        supplied = supplied_raw if isinstance(supplied_raw, Mapping) else None
        current_capital, current_target = current_expectation_values(request.raw_text, supplied)
        if (
            current_capital is not None
            and current_capital != contract.portfolio_assumptions.capital_rmb
        ):
            raise ValueError("request identity changes the frozen principal")
        if (
            current_target is not None
            and current_target != contract.portfolio_assumptions.target_annual_return
        ):
            raise ValueError("request identity changes the frozen annual target")
        if supplied is not None:
            supplied_constraints = {
                str(key): value
                for key, value in supplied.items()
                if isinstance(value, (str, int, float, bool))
            }
            if supplied_constraints != contract.portfolio_assumptions.user_constraints:
                raise ValueError("request identity changes frozen portfolio assumptions")
        return contract

    def _persist_expectation_contract(self, contract: FullResearchRequestContract) -> None:
        if self.state is None or self.objects is None or not self.state.path.is_file():
            return
        ref = self.objects.put_json(contract.model_dump(mode="json"))
        input_hashes: list[str] = []
        for artifact_id in contract.portfolio_assumptions.expectation_history_references:
            record = self.state.artifact_record(artifact_id)
            if record is not None:
                input_hashes.append(str(record["object_hash"]))
        self.state.register_artifact(
            artifact_id=f"FullResearchRequestContract:{content_hash(contract.request_id)}",
            artifact_type="FullResearchRequestContract",
            schema_version=contract.schema_version,
            object_hash=ref.sha256,
            input_hashes=sorted(set(input_hashes)),
        )

    def current_source_snapshot(
        self,
        request: InvestorRequestEnvelope,
        sources: Sequence[SourceLineageEntry],
        *,
        conflicts: Sequence[EvidenceConflict] = (),
    ) -> CurrentSourceSnapshot:
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        normalized_sources = [
            SourceLineageEntry.model_validate(source.model_dump()) for source in sources
        ]
        families = {item.family for item in normalized_sources}
        required = set(self.policy.critical_source_families)
        coverage = (
            Decimal(len(required & families)) / Decimal(len(required))
            if required
            else Decimal("1")
        )
        open_conflicts = [item for item in conflicts if item.status == "OPEN"]
        status = (
            FullResearchNodeStatus.PASS
            if not open_conflicts and coverage == Decimal("1")
            else FullResearchNodeStatus.BLOCKED
        )
        captured_at = max(
            (item.available_to_system_at for item in normalized_sources),
            default=request.analysis_as_of,
        )
        body = {
            "request_id": request.request_id,
            "captured_at": captured_at,
            "source_ids": sorted(item.source_id for item in normalized_sources),
            "conflicts": sorted(item.conflict_id for item in conflicts),
        }
        return CurrentSourceSnapshot(
            snapshot_id=f"source-{uuid.uuid5(uuid.NAMESPACE_URL, content_hash(body))}",
            request_id=request.request_id,
            captured_at=captured_at,
            sources=tuple(sorted(normalized_sources, key=lambda item: item.source_id)),
            conflicts=tuple(sorted(conflicts, key=lambda item: item.conflict_id)),
            critical_source_families=self.policy.critical_source_families,
            lineage_coverage=coverage,
            status=status,
        )

    @staticmethod
    def apply_candidate_vetoes(
        candidates: Sequence[CandidateRankingEntry],
        financial_quality: Sequence[FinancialQualityAssessment],
        governance: Sequence[GovernanceAssessment],
    ) -> tuple[CandidateRankingEntry, ...]:
        financial = {item.instrument_id: item for item in financial_quality}
        governance_by_id = {item.instrument_id: item for item in governance}
        result: list[CandidateRankingEntry] = []
        for candidate in candidates:
            reasons = list(candidate.rejection_reasons)
            financial_veto = bool(
                candidate.accounting_critical_veto
                or (
                    financial.get(candidate.instrument_id)
                    and financial[candidate.instrument_id].critical_veto
                )
            )
            governance_veto = bool(
                candidate.governance_critical_veto
                or (
                    governance_by_id.get(candidate.instrument_id)
                    and governance_by_id[candidate.instrument_id].critical_veto
                )
            )
            if financial_veto:
                reasons.append("FINANCIAL_CRITICAL_VETO")
            if governance_veto:
                reasons.append("GOVERNANCE_CRITICAL_VETO")
            eligible = candidate.eligible and not financial_veto and not governance_veto
            if not eligible and not reasons:
                reasons.append("CANDIDATE_NOT_ADMITTED")
            result.append(
                candidate.model_copy(
                    update={
                        "eligible": eligible,
                        "rejection_reasons": tuple(dict.fromkeys(reasons)),
                        "accounting_critical_veto": financial_veto,
                        "governance_critical_veto": governance_veto,
                    }
                )
            )
        return tuple(
            sorted(
                result,
                key=lambda item: (
                    not item.eligible,
                    item.expected_return is None,
                    -(item.expected_return if item.expected_return is not None else Decimal(0)),
                    -item.quality,
                    item.valuation is None,
                    -(item.valuation if item.valuation is not None else Decimal(0)),
                    item.entry_timing_risk,
                    -(item.entry_quality_score or Decimal("0")),
                    -item.evidence_confidence,
                    item.instrument_id,
                ),
            )
        )

    def unaffordable_seeds(
        self, contract: FullResearchRequestContract, seeds: Sequence[ResearchSeed],
        *, available_cash: Decimal | None = None,
    ) -> set[str]:
        """Skip only provably unaffordable purchases; unknown prices still need research."""
        known = self.priced_seed_affordability(contract, seeds, available_cash=available_cash)
        return {seed_id for seed_id, affordable in known.items() if not affordable}

    def priced_seed_affordability(
        self, contract: FullResearchRequestContract, seeds: Sequence[ResearchSeed],
        *, available_cash: Decimal | None = None,
    ) -> dict[str, bool]:
        """Price one legal buy including fees. Omit seeds without a price or usable rule."""
        if not seeds or contract.decision_context == "EXISTING_HOLDING":
            return {}
        config = self.policy.portfolio
        cap = contract.portfolio_assumptions.capital_rmb * min(equity_allocation_limits(
            contract.portfolio_assumptions.user_constraints,
            Decimal(str(config["max_single_weight"])), Decimal(str(config["max_industry_weight"])),
            Decimal("1"),
        ))
        if available_cash is not None:
            cap = min(cap, available_cash)
        transaction_rate = Decimal(str(config["transaction_cost_bps"])) / 10000
        slippage_rate = Decimal(str(config["default_slippage_bps"])) / 10000
        fees = load_fee_schedule(self.project_root / "configs" / "fee_rules.yaml")
        rules = load_paper_trading_rules(self.project_root / "configs" / "paper_trading_rules.yaml")
        known: dict[str, bool] = {}
        for seed in seeds:
            if seed.current_price is None:
                continue
            try:
                rule = rules.stock_unit(seed.market, seed.company_id, contract.as_of_timestamp)
            except (PolicyError, ValueError):
                continue
            minimum, step = research_buy_units(rule)
            price = Decimal(str(seed.current_price))
            schedule = (
                fees if seed.market in fees.applicable_markets
                and fees.effective_from <= contract.as_of_timestamp.date() else None
            )
            fee = staged_buy_fee(minimum, price, minimum, step, transaction_rate, schedule)
            affordable = minimum * price * (1 + slippage_rate) + fee <= cap
            known[seed.seed_id] = known.get(seed.seed_id, True) and affordable
        return known

    def build_shadow_portfolio(
        self, receipt: RecommendationResearchReceipt, budget: ShadowRiskBudget,
    ) -> SelectionResult:
        """Reprice the registered research basket without publishing or changing a holding."""
        from astock.portfolio.selection import select_full_investment

        if (budget.current_risk_notional or budget.account_id is not None
                or budget.available_cash != budget.frozen_nav
                or budget.decision_input_id not in {None, receipt.receipt_id}):
            raise ValueError("shadow selection requires a fully funded flat start")
        self._verify_receipt_identity(receipt)
        audit = receipt.portfolio.allocation_audit
        if not audit or budget.frozen_nav != receipt.portfolio.capital:
            raise ValueError("shadow selection requires a frozen same-NAV research allocation")
        assets = self._verify_full_investment_allocation(receipt)
        candidates = {item.instrument_id: item for item in receipt.candidate_rankings}
        factor = Decimal(str(audit["max_factor"]))
        correlation = Decimal(str(audit["max_corr"]))
        require_data = bool(audit["require_factor_data"])
        pairs = {key: Decimal(str(value)) for key, value in audit["pairwise_correlations"].items()}

        def feasible(weights: Mapping[str, Decimal]) -> bool:
            return self._selection_feasible(weights, candidates, factor, correlation,
                                            require_data, pairs)

        result = select_full_investment(
            assets, capital=receipt.portfolio.capital, shadow_budget=budget,
            max_count=int(audit["max_count"]), min_count=int(audit["min_count"]),
            max_total=Decimal(str(audit["max_total"])),
            max_single=Decimal(str(audit["max_single"])),
            max_industry=Decimal(str(audit["max_industry"])),
            fee_rate=Decimal(str(audit["cost_rate"])),
            slippage_rate=Decimal(str(audit["slippage_rate"])),
            epsilon_d=Decimal(str(audit["absolute_distance_tolerance"])),
            feasible=feasible if factor < 1 or correlation < 1 or require_data else None,
            subset_budget=int(audit["subset_budget"]),
            quantity_budget=int(audit["quantity_budget"]),
            time_limit=float(audit["time_limit_seconds"]),
        )
        result.audit["research_receipt_id"] = receipt.receipt_id
        return result

    def build_portfolio(
        self,
        contract: FullResearchRequestContract,
        candidates: Sequence[CandidateRankingEntry],
        valuations: Sequence[RecommendationValuationSnapshot],
        *,
        security_markets: Mapping[str, Market] | None = None,
        asset_risks: Mapping[str, PortfolioAssetRisk] | None = None,
        pairwise_correlations: Mapping[str, Decimal] | None = None,
        pairwise_source: Mapping[str, Any] | None = None,
    ) -> PortfolioConstructionSnapshot:
        config = self.policy.portfolio
        capital = contract.portfolio_assumptions.capital_rmb
        max_single, max_industry, max_total = equity_allocation_limits(
            contract.portfolio_assumptions.user_constraints,
            Decimal(str(config["max_single_weight"])), Decimal(str(config["max_industry_weight"])),
            Decimal("1"),
        )
        max_factor = _weight_limit(contract, config, "max_factor_abs_exposure")
        max_corr = _weight_limit(contract, config, "max_pairwise_correlation")
        rules = load_paper_trading_rules(self.project_root / "configs" / "paper_trading_rules.yaml")
        transaction_cost_rate = Decimal(str(config["transaction_cost_bps"])) / Decimal("10000")
        slippage_rate = Decimal(str(config["default_slippage_bps"])) / Decimal("10000")
        entry_quality_multipliers = {
            str(state): Decimal(str(value))
            for state, value in config.get("entry_quality_weight_multipliers", {}).items()
        }
        eligible = tuple(item for item in candidates if item.eligible)
        valuation_by_id = {item.instrument_id: item for item in valuations}
        positions, industry_weights, cash, exclusions, allocation_audit = self._build_positions(
            capital=capital, investable_capital=capital * max_total,
            return_limits=_explicit_return_limits(contract),
            eligible=eligible,
            valuations=valuation_by_id,
            max_single=max_single,
            max_industry=max_industry,
            rules=rules,
            fees=load_fee_schedule(self.project_root / "configs" / "fee_rules.yaml"),
            as_of=contract.as_of_timestamp,
            transaction_cost_rate=transaction_cost_rate,
            slippage_rate=slippage_rate,
            entry_quality_multipliers=entry_quality_multipliers,
            requested_count=contract.requested_count,
            security_markets=security_markets or {},
            asset_risks=asset_risks or {},
            kelly_fraction=Decimal(str(config["kelly_fraction"])),
            minimum_margin=Decimal(
                str(self.policy.raw["execution"]["minimum_base_case_margin_of_safety"])
            ),
            selection_policy=config["selection"], max_factor=max_factor, max_corr=max_corr,
            pairwise_correlations=pairwise_correlations or {},
            require_factor_data="max_factor_abs_exposure" in (
                contract.portfolio_assumptions.user_constraints
            ),
        )
        allocation_audit["pairwise_source"] = dict(pairwise_source or {})
        factor_exposures = self._portfolio_factor_exposures(positions, eligible, capital)
        for dimension in self._unfunded_factor_gaps(allocation_audit, eligible):
            factor_exposures[dimension] = None
        violations = self._portfolio_constraint_violations(
            capital=capital,
            positions=positions,
            eligible=eligible,
            industry_weights=industry_weights,
            factor_exposures=factor_exposures,
            pairwise_correlations=pairwise_correlations or {},
            max_single=max_single,
            max_industry=max_industry,
            max_factor=max_factor,
            max_corr=max_corr,
            require_factor_data="max_factor_abs_exposure" in (
                contract.portfolio_assumptions.user_constraints
            ),
        )
        if allocation_audit["status"] == "NO_VERIFIED_SOLUTION_IN_SEARCH":
            violations.add("ALLOCATION_SEARCH_REQUIRES_CONTINUATION")
        objective = objective_projection(contract.portfolio_assumptions, positions, valuation_by_id)
        return PortfolioConstructionSnapshot(
            capital=capital,
            **objective,
            positions=positions,
            cash=cash,
            allocation_exclusions=exclusions,
            allocation_audit=allocation_audit,
            cash_weight=cash / capital,
            industry_weights=dict(sorted(industry_weights.items())),
            factor_exposures=dict(sorted(factor_exposures.items())),
            estimated_transaction_cost=sum(
                (item.estimated_cost for item in positions), Decimal("0")
            ),
            estimated_slippage=sum((item.estimated_slippage for item in positions), Decimal("0")),
            constraint_violations=tuple(sorted(violations)),
        )

    @staticmethod
    def _build_positions(
        *,
        capital: Decimal,
        investable_capital: Decimal,
        eligible: tuple[CandidateRankingEntry, ...],
        return_limits: tuple[Decimal | None, Decimal | None],
        valuations: Mapping[str, RecommendationValuationSnapshot],
        max_single: Decimal,
        max_industry: Decimal,
        rules: PaperTradingRuleBook,
        fees: ReplayFeeSchedule,
        as_of: datetime,
        transaction_cost_rate: Decimal,
        slippage_rate: Decimal,
        entry_quality_multipliers: Mapping[str, Decimal],
        requested_count: int | None,
        security_markets: Mapping[str, Market],
        asset_risks: Mapping[str, PortfolioAssetRisk],
        kelly_fraction: Decimal,
        minimum_margin: Decimal,
        selection_policy: Mapping[str, Any],
        max_factor: Decimal,
        max_corr: Decimal,
        pairwise_correlations: Mapping[str, Decimal],
        require_factor_data: bool,
    ) -> tuple[
        tuple[PortfolioPositionPlan, ...], dict[str, Decimal], Decimal,
        dict[str, str], dict[str, Any],
    ]:
        from astock.portfolio.selection import select_full_investment

        if not 0 < kelly_fraction <= 1:
            raise ValueError("Kelly fraction must be in (0, 1]")
        assets, exclusions = FullResearchRecommendationService._selection_assets(
            eligible=eligible, return_limits=return_limits, valuations=valuations,
            rules=rules, fees=fees, as_of=as_of,
            transaction_cost_rate=transaction_cost_rate, slippage_rate=slippage_rate,
            security_markets=security_markets, minimum_margin=minimum_margin,
        )
        by_candidate = {item.instrument_id: item for item in eligible}
        def feasible(weights: Mapping[str, Decimal]) -> bool:
            return FullResearchRecommendationService._selection_feasible(
                weights, by_candidate, max_factor, max_corr, require_factor_data,
                pairwise_correlations,
            )

        result = select_full_investment(
            assets, capital=capital, max_count=requested_count or max(1, len(assets)),
            max_total=investable_capital / capital, max_single=max_single,
            max_industry=max_industry, fee_rate=transaction_cost_rate,
            slippage_rate=slippage_rate,
            epsilon_d=Decimal(str(selection_policy["absolute_distance_tolerance"])),
            min_count=int(selection_policy.get("min_count", 1)),
            feasible=feasible if max_factor < 1 or require_factor_data or max_corr < 1 else None,
            subset_budget=int(selection_policy["subset_budget"]),
            quantity_budget=int(selection_policy["quantity_budget"]),
            time_limit=float(selection_policy["time_limit_seconds"]),
        )
        audit = {
            **result.audit, "method_source": str(selection_policy["method_source"]),
            "max_factor": max_factor, "max_corr": max_corr,
            "require_factor_data": require_factor_data,
            "pairwise_correlations": dict(pairwise_correlations),
            "roster_inputs": [{
                "instrument_id": item.instrument_id, "industry_id": item.industry_id,
                "price": item.price, "declaration_rule": item.rule.model_dump(mode="json"),
                "fee_schedule": item.schedule.model_dump(mode="json") if item.schedule else None,
                "net_edge": item.net_edge,
            } for item in assets],
        }
        chosen = result.selected
        if chosen is None:
            for item in assets:
                exclusions[item.instrument_id] = "ALLOCATION_SEARCH_REQUIRES_CONTINUATION"
            return (), {}, capital, exclusions, audit
        positions = []
        industries: defaultdict[str, Decimal] = defaultdict(lambda: Decimal(0))
        by_asset = {item.instrument_id: item for item in assets}
        for instrument, shares in sorted(chosen.quantities.items()):
            asset = by_asset[instrument]
            candidate, valuation = by_candidate[instrument], valuations[instrument]
            qualitative = valuation.qualitative_basis is not None
            fee, slip = chosen.fees[instrument], chosen.slippage[instrument]
            notional = chosen.notional[instrument]
            total_amount = notional + fee + slip
            cost_rate = (fee + slip) / notional
            _, step = research_buy_units(asset.rule)
            risk = asset_risks.get(instrument)
            vol = Decimal(str(risk.annualized_volatility)) if risk is not None else None
            rho = Decimal(str(risk.max_abs_pair_correlation)) if risk is not None else None
            positions.append(PortfolioPositionPlan(
                instrument_id=instrument, industry_id=candidate.industry_id,
                target_weight=total_amount / capital, target_amount=total_amount,
                reference_price=asset.price, target_shares=shares,
                lot_size=asset.rule.buy_lot_size, declaration_rule=asset.rule,
                estimated_cost=fee, estimated_slippage=slip,
                sizing=ScenarioSizingAudit(
                    allocation_mode="FULL_INVESTMENT",
                    allocation_basis="EQUAL_BUDGET_QUALIFIED_CANDIDATES" if qualitative else None,
                    scenario_kelly_weight=(
                        None if qualitative else scenario_kelly(valuation.scenarios, cost_rate)
                    ),
                    kelly_fraction=None if qualitative else kelly_fraction,
                    modeled_entry_cost_rate=cost_rate, risk_budget_weight=notional / capital,
                    risk_multiplier=Decimal(1),
                    entry_multiplier=entry_quality_multipliers.get(
                        (candidate.entry_quality_state.value
                         if candidate.entry_quality_state else ""),
                        Decimal(1),
                    ),
                    annualized_volatility=vol, max_abs_pair_correlation=rho,
                    budget_basis="PRE_ROUNDING_CASH_TARGET",
                    budget_before_rounding=audit["selected_target_budgets"][instrument],
                    research_lot=step, created_at=as_of,
                ),
            ))
            industries[candidate.industry_id] += notional / capital
        for item in assets:
            if item.instrument_id not in chosen.quantities:
                exclusions[item.instrument_id] = "ELIGIBLE_NOT_SELECTED_BY_FULL_INVESTMENT_DISTANCE"
        return tuple(positions), dict(industries), chosen.cash, exclusions, audit

    @staticmethod
    def _selection_assets(
        *,
        eligible: tuple[CandidateRankingEntry, ...],
        return_limits: tuple[Decimal | None, Decimal | None],
        valuations: Mapping[str, RecommendationValuationSnapshot],
        rules: PaperTradingRuleBook,
        fees: ReplayFeeSchedule,
        as_of: datetime,
        transaction_cost_rate: Decimal,
        slippage_rate: Decimal,
        security_markets: Mapping[str, Market],
        minimum_margin: Decimal,
    ) -> tuple[list[SelectionAsset], dict[str, str]]:
        from astock.portfolio.selection import SelectionAsset

        exclusions: dict[str, str] = {}
        assets = []
        for candidate in sorted(eligible, key=lambda item: item.instrument_id):
            instrument = candidate.instrument_id
            valuation = valuations.get(instrument)
            if valuation is None:
                exclusions[instrument] = "VALUATION_OR_SAFETY_MARGIN"
                continue
            restriction = _return_limit_exclusion(return_limits, candidate, valuation)
            if restriction:
                exclusions[instrument] = restriction
                continue
            qualitative = valuation.qualitative_basis is not None
            if qualitative != (candidate.qualitative_basis is not None):
                raise ValueError("candidate and valuation research methods differ")
            edge = None
            if not qualitative:
                assert valuation.margin_of_safety is not None
                assert candidate.expected_return is not None
                assert valuation.expected_return_mean is not None
                if valuation.margin_of_safety < minimum_margin:
                    exclusions[instrument] = "VALUATION_OR_SAFETY_MARGIN"
                    continue
                edge = min(candidate.expected_return, valuation.expected_return_mean)
                if edge <= transaction_cost_rate + slippage_rate:
                    exclusions[instrument] = "NONPOSITIVE_NET_EXPECTATION"
                    continue
            try:
                identity = normalized_instrument(instrument)
                if ":" not in identity and instrument in security_markets:
                    identity = f"{security_markets[instrument].value}:{instrument}"
                market, symbol = identity.split(":")
                unit = rules.stock_unit(Market(market), symbol, as_of)
            except (ValueError, PolicyError):
                exclusions[instrument] = "DECLARATION_RULE_UNAVAILABLE"
                continue
            fee_schedule = (
                fees if Market(market) in fees.applicable_markets
                and fees.effective_from <= as_of.date() else None
            )
            if fee_schedule is not None and "created_at" not in fee_schedule.model_fields_set:
                fee_schedule = fee_schedule.model_copy(update={"created_at": as_of})
            assets.append(SelectionAsset(
                instrument_id=instrument, industry_id=candidate.industry_id,
                price=valuation.current_price, rule=unit, schedule=fee_schedule, net_edge=edge,
            ))

        return assets, exclusions

    @staticmethod
    def _selection_feasible(
        weights: Mapping[str, Decimal], candidates: Mapping[str, CandidateRankingEntry],
        max_factor: Decimal, max_corr: Decimal, require_factor_data: bool,
        pairwise_correlations: Mapping[str, Decimal],
    ) -> bool:
        by_candidate = candidates
        if max_factor < 1 or require_factor_data:
            dominant: defaultdict[str, Decimal] = defaultdict(lambda: Decimal(0))
            for name in (
                "value", "quality", "growth", "momentum", "low_volatility", "liquidity",
                "size", "earnings_revision", "profitability", "crowding",
            ):
                values = [(getattr(by_candidate[key].factor_snapshot, name), weight)
                          for key, weight in weights.items()]
                if any(value is None for value, _ in values):
                    return False
                total = sum(Decimal(str(value)) * weight for value, weight in values)
                if abs(total) > max_factor:
                    return False
            for key, weight in weights.items():
                for name in by_candidate[key].factor_snapshot.dominant_exposures:
                    dominant[name] += weight
            if any(weight > max_factor for weight in dominant.values()):
                return False
        if max_corr < 1:
            keys = sorted(weights)
            for index, left in enumerate(keys):
                for right in keys[index + 1:]:
                    pair = "|".join(sorted((left, right)))
                    value = pairwise_correlations.get(pair)
                    if value is None or abs(value) > max_corr:
                        return False
        return True


    @staticmethod
    def _unfunded_factor_gaps(
        audit: Mapping[str, Any], eligible: Sequence[CandidateRankingEntry],
    ) -> set[str]:
        """Explain missing numeric data only when every admissible name is blocked by it."""
        if audit["status"] != "NO_VERIFIED_SOLUTION_IN_SEARCH" or not (
            audit["require_factor_data"] or audit["max_factor"] < 1
        ):
            return set()
        roster = {asset["instrument_id"] for asset in audit["roster_inputs"]}
        gaps = [
            candidate.factor_snapshot.missing_dimensions()
            for candidate in eligible if candidate.instrument_id in roster
        ]
        if not gaps or not all(gaps):
            return set()
        return {dimension.upper() for missing in gaps for dimension in missing}

    @staticmethod
    def _portfolio_factor_exposures(
        positions: tuple[PortfolioPositionPlan, ...],
        eligible: tuple[CandidateRankingEntry, ...],
        capital: Decimal,
    ) -> dict[str, Decimal | None]:
        by_candidate = {item.instrument_id: item for item in eligible}
        factor_names = (
            "value",
            "quality",
            "growth",
            "momentum",
            "low_volatility",
            "liquidity",
            "size",
            "earnings_revision",
            "profitability",
            "crowding",
        )
        exposures: dict[str, Decimal | None] = {}
        for name in factor_names:
            exposure: Decimal | None = Decimal(0)
            for position in positions:
                snapshot = by_candidate[position.instrument_id].factor_snapshot
                value = getattr(snapshot, name)
                if value is None:
                    if snapshot.qualitative_basis is None:
                        raise ValueError(
                            f"selected portfolio position lacks required factor exposure: {name}"
                        )
                    exposure = None
                    break
                exposure += (
                    position.reference_price * position.target_shares / capital
                    * Decimal(str(value))
                )
            exposures[name.upper()] = exposure
        return exposures

    @staticmethod
    def _portfolio_constraint_violations(
        *,
        capital: Decimal,
        positions: tuple[PortfolioPositionPlan, ...],
        eligible: tuple[CandidateRankingEntry, ...],
        industry_weights: Mapping[str, Decimal],
        factor_exposures: Mapping[str, Decimal | None],
        pairwise_correlations: Mapping[str, Decimal],
        max_single: Decimal,
        max_industry: Decimal,
        max_factor: Decimal,
        max_corr: Decimal,
        require_factor_data: bool = False,
    ) -> set[str]:
        violations: set[str] = set()
        if any(position.reference_price * position.target_shares / capital > max_single
               for position in positions):
            violations.add("MAX_SINGLE_WEIGHT")
        if any(value > max_industry for value in industry_weights.values()):
            violations.add("MAX_INDUSTRY_WEIGHT")
        violations.update(
            f"FACTOR_CONCENTRATION:{factor}"
            for factor, value in factor_exposures.items()
            if value is not None and abs(value) > max_factor
        )
        if require_factor_data or max_factor < 1:
            violations.update(
                f"FACTOR_DATA_UNAVAILABLE:{factor}"
                for factor, value in factor_exposures.items() if value is None
            )
        by_candidate = {item.instrument_id: item for item in eligible}
        dominant: defaultdict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        for position in positions:
            for exposure in by_candidate[position.instrument_id].factor_snapshot.dominant_exposures:
                dominant[exposure] += position.reference_price * position.target_shares / capital
        violations.update(
            f"DOMINANT_FACTOR_CONCENTRATION:{exposure}"
            for exposure, weight in dominant.items()
            if weight > max_factor
        )
        violations.update(
            f"PAIRWISE_CORRELATION:{pair}"
            for pair, value in pairwise_correlations.items()
            if abs(Decimal(str(value))) > max_corr
            and set(pair.split("|")) <= {position.instrument_id for position in positions}
        )
        return violations

    def audit_portfolio_risk(
        self,
        portfolio: PortfolioConstructionSnapshot,
        *,
        portfolio_beta: Decimal | None,
        expected_volatility: Decimal | None,
        expected_shortfall: Decimal | None,
        max_drawdown_proxy: Decimal | None,
        max_order_adv_fraction: Decimal,
        turnover: Decimal,
        source_artifact_ids: Sequence[str],
        source_object_hashes: Sequence[str],
    ) -> PortfolioRiskAudit:
        """Audit canonical portfolio metrics without recomputing a parallel risk model."""

        config = self.policy.portfolio
        violations = list(portfolio.constraint_violations)
        adv_limit = Decimal(str(config["max_order_adv_fraction"]))
        liquidity_pass = max_order_adv_fraction <= adv_limit
        if not liquidity_pass:
            violations.append("LIQUIDITY_CAPACITY")
        correlation_pass = not any(
            value.startswith("PAIRWISE_CORRELATION:") for value in violations
        )
        industry_pass = "MAX_INDUSTRY_WEIGHT" not in violations
        single_name_pass = "MAX_SINGLE_WEIGHT" not in violations
        factor_pass = not any(
            value.startswith((
                "FACTOR_CONCENTRATION:", "DOMINANT_FACTOR_CONCENTRATION:",
                "FACTOR_DATA_UNAVAILABLE:",
            ))
            for value in violations
        )
        status = FullResearchNodeStatus.PASS if not violations else FullResearchNodeStatus.FAIL
        return PortfolioRiskAudit(
            status=status,
            portfolio_beta=portfolio_beta,
            expected_volatility=expected_volatility,
            expected_shortfall=expected_shortfall,
            max_drawdown_proxy=max_drawdown_proxy,
            liquidity_capacity_pass=liquidity_pass,
            max_order_adv_fraction=max_order_adv_fraction,
            turnover=turnover,
            transaction_cost=portfolio.estimated_transaction_cost,
            slippage=portfolio.estimated_slippage,
            correlation_constraint_pass=correlation_pass,
            industry_constraint_pass=industry_pass,
            factor_constraint_pass=factor_pass,
            single_name_constraint_pass=single_name_pass,
            violations=tuple(sorted(set(violations))),
            source_artifact_ids=tuple(source_artifact_ids),
            source_object_hashes=tuple(source_object_hashes),
        )

    def execution_plans(
        self,
        as_of: datetime,
        portfolio: PortfolioConstructionSnapshot,
        valuations: Sequence[RecommendationValuationSnapshot],
        quote_sources: Mapping[str, SourceLineageEntry],
        *,
        technical_support: Mapping[str, Decimal] | None = None,
        atr: Mapping[str, Decimal] | None = None,
        thesis_invalidations: Mapping[str, Sequence[str]] | None = None,
        add_conditions: Mapping[str, Sequence[str]] | None = None,
        exit_conditions: Mapping[str, Sequence[str]] | None = None,
        event_exit_conditions: Mapping[str, Sequence[str]] | None = None,
    ) -> tuple[ExecutionInstruction, ...]:
        valuation_by_id = {item.instrument_id: item for item in valuations}
        support = technical_support or {}
        atr_values = atr or {}
        invalidations = thesis_invalidations or {}
        add_by_id = add_conditions or {}
        exit_by_id = exit_conditions or {}
        event_by_id = event_exit_conditions or {}
        objective_add_condition = (
            "组合仍低于目标收益路径时，仅在该标的估值赔率改善且原有风险约束继续满足时加仓"
            if portfolio.objective_status == "BELOW_HORIZON_TARGET"
            else None
        )
        objective_reduce_condition = (
            "组合仍低于目标收益路径且该标的赔率或风险贡献继续落后时，优先复核减仓"
            if portfolio.objective_status == "BELOW_HORIZON_TARGET"
            else None
        )
        sla = self.policy.quote_freshness_sla_seconds
        minimum_mos = Decimal(
            str(self.policy.raw["execution"].get("minimum_base_case_margin_of_safety", 0.15))
        )
        result: list[ExecutionInstruction] = []
        for position in portfolio.positions:
            valuation = valuation_by_id[position.instrument_id]
            quote = quote_sources[position.instrument_id]
            age = (
                max(0, int((as_of - quote.observed_at).total_seconds()))
                if quote.observed_at
                else sla + 1
            )
            fresh = bool(
                quote.observed_at is not None
                and quote.available_to_system_at <= as_of
                and age <= sla
            )
            if valuation.qualitative_basis is not None:
                basis = valuation.qualitative_basis
                result.append(ExecutionInstruction(
                    instrument_id=position.instrument_id,
                    quote_observed_at=quote.observed_at or quote.available_to_system_at,
                    quote_available_to_system_at=quote.available_to_system_at,
                    reference_price=valuation.current_price,
                    quote_age_seconds=age, quote_freshness_sla_seconds=sla, quote_fresh=fresh,
                    initial_shares=position.initial_buy_quantity() if fresh else None,
                    target_shares=position.target_shares if fresh else None,
                    entry_ticket_groups=position.entry_ticket_groups() if fresh else (),
                    add_conditions=tuple(add_by_id.get(position.instrument_id, (
                        "新增已核事实支持原投资逻辑，且公司质量、流动性及明确组合约束仍满足时复核",
                    ))),
                    reduce_exit_conditions=tuple(exit_by_id.get(position.instrument_id, (
                        "核心事实被证伪、财务或治理出现关键否决事项时复核退出",
                    ))),
                    thesis_invalidation_conditions=tuple(dict.fromkeys((
                        *invalidations.get(position.instrument_id, ()),
                        *basis.invalidation_conditions,
                    ))),
                    time_stop_condition="计划投资期限内核心经营假设未兑现时重新评估持有依据",
                    valuation_exit_condition="尚无可信数值估值，补齐事实后重估；不设虚构目标价",
                    event_exit_conditions=tuple(event_by_id.get(position.instrument_id, (
                        "重大负面公告、监管或治理事件使原投资逻辑失效",
                    ))),
                    instant_quantity_allowed=fresh, created_at=as_of,
                ))
                continue
            assert valuation.expected_return_mean is not None
            assert valuation.expected_return_downside is not None
            scenarios = {item.scenario: item for item in valuation.scenarios}
            bear = scenarios["BEAR"].per_share_value
            base = scenarios["BASE"].per_share_value
            safety_price_cap = base * (Decimal("1") - minimum_mos)
            notional = position.reference_price * position.target_shares
            entry_cost = position.estimated_cost + position.estimated_slippage
            entry_cost_rate = entry_cost / notional if notional else Decimal("0")
            target_return_price_cap = (
                goal_entry_ceiling(portfolio.target_annual_return, valuation, entry_cost_rate)
                if portfolio.objective_status
                in {"MEETS_HORIZON_TARGET", "BELOW_HORIZON_TARGET"}
                else None
            )
            # Return-objective pricing is a research condition only. Keep the
            # canonical valuation/execution ceiling and order authority unchanged.
            maximum_price = safety_price_cap
            technical_line = support.get(position.instrument_id, valuation.moving_average_20)
            center = technical_line or min(valuation.current_price, maximum_price)
            volatility = atr_values.get(position.instrument_id)
            buy_low = max(Decimal("0.01"), bear, center - volatility if volatility else bear)
            buy_high = min(maximum_price, center + volatility if volatility else maximum_price)
            if buy_high < buy_low:
                buy_low = buy_high = max(Decimal("0.01"), min(maximum_price, center))
            technical_condition = (
                f"价格跌破建仓时技术参考线{technical_line.normalize():f}元时复核风险"
                if technical_line else "最近5个交易日收益率跌破0时复核趋势；行情不足5日时等待补齐"
            )
            veto_condition = (
                "正式财报被出具否定意见，或正式披露确认控股股东非经营性资金占用，"
                "触发清仓复核"
            )
            thesis = (*invalidations.get(position.instrument_id, ()), veto_condition)
            canonical = (position.declaration_rule.instrument_id if position.declaration_rule
                         else normalized_instrument(position.instrument_id))
            target_id = f"monitor-target:{canonical}"
            price_rules = (
                (MonitorMetric.LAST_PRICE, MonitorComparison.GE, base,
                 MonitorRuleAction.TRIM_REVIEW),
                (MonitorMetric.LAST_PRICE, MonitorComparison.LE, safety_price_cap,
                 MonitorRuleAction.ADD_REVIEW),
                (MonitorMetric.LAST_PRICE if technical_line else MonitorMetric.RETURN_5D,
                 MonitorComparison.LT, technical_line or Decimal(0), MonitorRuleAction.REVIEW),
            )
            instant = fresh
            result.append(
                ExecutionInstruction(
                    instrument_id=position.instrument_id,
                    quote_observed_at=quote.observed_at or quote.available_to_system_at,
                    quote_available_to_system_at=quote.available_to_system_at,
                    reference_price=valuation.current_price,
                    quote_age_seconds=age,
                    quote_freshness_sla_seconds=sla,
                    quote_fresh=fresh,
                    initial_shares=position.initial_buy_quantity()
                    if instant and position.target_shares else None,
                    target_shares=position.target_shares if instant else None,
                    entry_ticket_groups=position.entry_ticket_groups() if instant else (),
                    buy_range_low=buy_low,
                    buy_range_high=buy_high,
                    maximum_acceptable_price=maximum_price,
                    goal_entry_price_ceiling=target_return_price_cap,
                    scenario_profit_rmb=notional * valuation.expected_return_mean - entry_cost,
                    downside_loss_rmb=notional * max(
                        Decimal("0"), -valuation.expected_return_downside
                    ) + entry_cost,
                    monitor_rules=tuple(
                        MonitorRuleRequest(
                            target_id=target_id, metric=metric, comparison=comparison,
                            threshold=float(threshold), action=action,
                            affected_modules=[ResearchModule.BASE_CASE], created_at=as_of,
                        ) for metric, comparison, threshold, action in price_rules
                    ),
                    add_conditions=tuple(
                        add_by_id.get(
                            position.instrument_id,
                            (f"价格不高于{maximum_price.normalize():f}元且估值和风控复核通过",),
                        )
                    )
                    + ((objective_add_condition,) if objective_add_condition else ()),
                    reduce_exit_conditions=tuple(
                        exit_by_id.get(
                            position.instrument_id, ("风险预算被突破或相对赔率显著恶化",)
                        )
                    )
                    + (technical_condition,)
                    + ((objective_reduce_condition,) if objective_reduce_condition else ()),
                    thesis_invalidation_conditions=thesis,
                    time_stop_condition="在计划投资期限内催化剂未兑现且预期收益不再覆盖风险预算时复核退出",
                    valuation_exit_condition=(
                        f"价格进入基础至乐观估值区间{base.normalize():f}至"
                        f"{scenarios['BULL'].per_share_value.normalize():f}元时复核止盈"
                    ),
                    event_exit_conditions=tuple(
                        event_by_id.get(
                            position.instrument_id,
                            ("重大负面公告、监管或治理事件使原投资逻辑失效",),
                        )
                    ),
                    instant_quantity_allowed=instant,
                )
            )
        return tuple(result)

    def dag_receipt(
        self,
        request: InvestorRequestEnvelope,
        statuses: Mapping[FullResearchNode | str, FullResearchNodeStatus | str],
        *,
        artifact_ids: Mapping[FullResearchNode | str, Sequence[str]] | None = None,
        evidence_ids: Mapping[FullResearchNode | str, Sequence[str]] | None = None,
        reasons: Mapping[FullResearchNode | str, str] | None = None,
        at: datetime | None = None,
    ) -> FullResearchDAGReceipt:
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        normalized = {
            FullResearchNode(key): FullResearchNodeStatus(value) for key, value in statuses.items()
        }
        missing = set(self.policy.mandatory_nodes) - set(normalized)
        extra = set(normalized) - set(self.policy.mandatory_nodes)
        if missing or extra:
            missing_names = sorted(item.value for item in missing)
            extra_names = sorted(item.value for item in extra)
            message = (
                f"Mandatory Research DAG must be explicit; missing={missing_names}, "
                f"extra={extra_names}"
            )
            raise ValueError(message)
        artifacts = {
            FullResearchNode(key): tuple(value) for key, value in (artifact_ids or {}).items()
        }
        evidence = {
            FullResearchNode(key): tuple(value) for key, value in (evidence_ids or {}).items()
        }
        reason_map = {FullResearchNode(key): value for key, value in (reasons or {}).items()}
        timestamp = at or utc_now()
        executions: list[FullResearchNodeExecution] = []
        accepted = 0
        for node in self.policy.mandatory_nodes:
            status = normalized[node]
            if status == FullResearchNodeStatus.PASS or (
                status == FullResearchNodeStatus.DEGRADED and node in self.policy.degraded_allowed
            ):
                accepted += 1
            executions.append(
                FullResearchNodeExecution(
                    node=node,
                    status=status,
                    artifact_ids=artifacts.get(node, ()),
                    evidence_ids=evidence.get(node, ()),
                    reason=reason_map.get(node) if status != FullResearchNodeStatus.PASS else None,
                    started_at=timestamp,
                    completed_at=timestamp,
                )
            )
        coverage = Decimal(accepted) / Decimal(len(self.policy.mandatory_nodes))
        body = {
            "request_id": request.request_id,
            "as_of": request.analysis_as_of,
            "policy": self.policy.policy_id,
            "executions": [item.model_dump(mode="json") for item in executions],
        }
        return FullResearchDAGReceipt(
            dag_id=f"full-research-dag-{uuid.uuid5(uuid.NAMESPACE_URL, content_hash(body))}",
            policy_id=self.policy.policy_id,
            request_id=request.request_id,
            as_of_timestamp=request.analysis_as_of,
            executions=tuple(executions),
            degraded_allowed=self.policy.degraded_allowed,
            mandatory_coverage=coverage,
            publication_ready=accepted == len(self.policy.mandatory_nodes),
        )

    def publication_decision(
        self,
        dag: FullResearchDAGReceipt,
        source_snapshot: CurrentSourceSnapshot,
        portfolio: PortfolioConstructionSnapshot,
        risk_audit: PortfolioRiskAudit,
        execution_plans: Sequence[ExecutionInstruction],
        candidates: Sequence[CandidateRankingEntry],
    ) -> PublicationDecision:
        reasons: list[str] = []
        formal = (
            dag.publication_ready
            and source_snapshot.status == FullResearchNodeStatus.PASS
            and risk_audit.status == FullResearchNodeStatus.PASS
        )
        if portfolio.constraint_violations:
            formal = False
            reasons.extend(portfolio.constraint_violations)
        if any(
            item.eligible and (item.accounting_critical_veto or item.governance_critical_veto)
            for item in candidates
        ):
            formal = False
            reasons.append("CRITICAL_VETO_LEAK")
        has_positions = bool(portfolio.positions)
        instant = (
            formal
            and has_positions
            and len(execution_plans) == len(portfolio.positions)
            and all(item.quote_fresh and item.instant_quantity_allowed for item in execution_plans)
        )
        if formal and has_positions and not instant:
            reasons.append("CURRENT_QUOTE_FRESHNESS_SLA_NOT_MET")
            status = "CONDITIONAL_ONLY"
        elif formal:
            status = "PUBLISH"
        else:
            status = "BLOCKED"
            if not dag.publication_ready:
                reasons.append("MANDATORY_RESEARCH_DAG_NOT_READY")
            if source_snapshot.status != FullResearchNodeStatus.PASS:
                reasons.append("CURRENT_SOURCE_EVIDENCE_NOT_READY")
            if risk_audit.status != FullResearchNodeStatus.PASS:
                reasons.append("RISK_AUDIT_NOT_READY")
        return PublicationDecision(
            status=status,
            formal_recommendation_allowed=formal,
            instant_trade_parameters_allowed=instant,
            reasons=tuple(dict.fromkeys(reasons)),
        )

    def seal_receipt(self, payload: Mapping[str, Any]) -> RecommendationResearchReceipt:
        """Seal and optionally persist an immutable, self-contained research receipt."""

        body = dict(payload)
        body.pop("receipt_id", None)
        body.pop("receipt_hash", None)
        body.setdefault("schema_version", "recommendation-research-receipt-v1")
        body.setdefault("created_at", body.get("as_of", utc_now()))
        provisional = RecommendationResearchReceipt(
            **body,
            receipt_id="RecommendationResearchReceipt:PENDING",
            receipt_hash="0" * 64,
        )
        # New receipts use the current allocation contract; stored legacy receipts
        # remain readable through verify_receipt/load_and_replay.
        if any(
            position.sizing is None or position.sizing.allocation_mode != "FULL_INVESTMENT"
            for position in provisional.portfolio.positions
        ):
            raise ValueError("new recommendation receipts require full-investment allocation")
        from astock.investor_orchestration.answer_projection import narrative_from_receipt

        provisional = provisional.model_copy(update={
            "public_research_narrative": narrative_from_receipt(
                provisional, state=self.state, objects=self.objects,
            ),
        })
        canonical_body = provisional.model_dump(exclude={"receipt_id", "receipt_hash"})
        digest = content_hash(canonical_body)
        receipt = RecommendationResearchReceipt.model_validate(
            {
                **provisional.model_dump(),
                "receipt_id": f"RecommendationResearchReceipt:{digest}",
                "receipt_hash": digest,
            }
        )
        self.verify_receipt(receipt, require_current_allocation=True)
        if self.state is not None and self.objects is not None:
            input_hashes = sorted(set(receipt.input_artifact_hashes.values()))
            for artifact_id, expected_hash in receipt.input_artifact_hashes.items():
                record = self.state.artifact_record(artifact_id)
                if record is None or record["object_hash"] != expected_hash:
                    raise ValueError("recommendation input artifact/hash binding is not canonical")
                self.objects.get_bytes(expected_hash)
            for source in receipt.source_manifest:
                if source.artifact_id is not None:
                    record = self.state.artifact_record(source.artifact_id)
                    if record is None or record["object_hash"] != source.object_hash:
                        raise ValueError("source lineage artifact/hash binding is not canonical")
                    self.objects.get_bytes(source.object_hash)
            reference = self.objects.put_json(receipt.model_dump(mode="json"))
            self.state.register_artifact(
                artifact_id=receipt.receipt_id,
                artifact_type="RecommendationResearchReceipt",
                schema_version=receipt.schema_version,
                object_hash=reference.sha256,
                input_hashes=input_hashes,
            )
            self._register_thesis_monitors(receipt)
            if self.store is not None:
                import logging
                import sqlite3

                from astock.investor_orchestration.entry_watch import enroll_waiting_entries
                from astock.investor_orchestration.subjects import ResearchSubjectRegistryService

                try:
                    registry = ResearchSubjectRegistryService(self.store)
                    enroll_waiting_entries(
                        receipt,
                        registry,
                        self.state,
                        self.objects,
                    )
                    if receipt.publication.formal_recommendation_allowed:
                        for candidate in receipt.candidate_rankings:
                            if (
                                candidate.eligible
                                or candidate.accounting_critical_veto
                                or candidate.governance_critical_veto
                                or set(candidate.rejection_reasons) != {"COMMITTEE_WATCH"}
                            ):
                                continue
                            registry.add_watchlist(
                                candidate.instrument_id,
                                reason="formal research observation candidate",
                                request_id=receipt.request_id,
                                artifact_id=receipt.receipt_id,
                                available_at=receipt.as_of,
                                idempotency_key=content_hash(
                                    {
                                        "receipt_id": receipt.receipt_id,
                                        "instrument_id": candidate.instrument_id,
                                        "event": "FORMAL_OBSERVATION_CANDIDATE",
                                    }
                                ),
                            )
                except (ValueError, OSError, sqlite3.Error) as exc:
                    # Optional monitoring cannot turn a valid sealed analysis into NEEDS_INFO.
                    logging.getLogger(__name__).warning(
                        "Optional entry-watch enrollment deferred: %s", type(exc).__name__
                    )
            if receipt.publication.formal_recommendation_allowed and (
                receipt.portfolio.positions or receipt.holding_reviews
            ):
                from astock.investor_orchestration.models import PortfolioLane, SubjectEventKind
                from astock.investor_orchestration.subjects import ResearchSubjectRegistryService

                assert self.store is not None
                registry = ResearchSubjectRegistryService(self.store)
                if receipt.holding_reviews:
                    registered = self.state.artifact_record(receipt.receipt_id)
                    assert registered is not None
                    available_at = datetime.fromisoformat(str(registered["created_at"]))
                    for holding in receipt.holding_reviews:
                        identity = holding.account_instrument_id or normalized_instrument(
                            holding.instrument_id
                        )
                        if ":" in identity:
                            registry.append(
                                instrument_id=identity, event_type=SubjectEventKind.RESEARCHED,
                                request_id=receipt.request_id, artifact_id=receipt.receipt_id,
                                reason="sealed holding review", available_at=available_at,
                                idempotency_key=content_hash(
                                    (receipt.receipt_id, identity, "RESEARCHED")
                                ),
                            )
                for position in receipt.portfolio.positions:
                    registry.append(
                        instrument_id=(position.declaration_rule.instrument_id
                                       if position.declaration_rule else position.instrument_id),
                        event_type=SubjectEventKind.RECOMMENDED,
                        lane=PortfolioLane.RESEARCH,
                        request_id=receipt.request_id,
                        artifact_id=receipt.receipt_id,
                        reason="sealed full-research recommendation",
                        available_at=receipt.as_of,
                        idempotency_key=content_hash(
                            {
                                "receipt_id": receipt.receipt_id,
                                "instrument_id": position.instrument_id,
                                "event": SubjectEventKind.RECOMMENDED.value,
                            }
                        ),
                    )
                    registry.append(
                        instrument_id=(position.declaration_rule.instrument_id
                                       if position.declaration_rule else position.instrument_id),
                        event_type=SubjectEventKind.MONITOR_ENROLLED,
                        lane=PortfolioLane.WATCHLIST,
                        request_id=receipt.request_id,
                        artifact_id=receipt.receipt_id,
                        reason="full-research recommendation tracking",
                        available_at=receipt.as_of,
                        idempotency_key=content_hash(
                            {
                                "receipt_id": receipt.receipt_id,
                                "instrument_id": position.instrument_id,
                                "event": SubjectEventKind.MONITOR_ENROLLED.value,
                            }
                        ),
                    )
        return receipt

    def verify_receipt(
        self, receipt: RecommendationResearchReceipt, *, require_current_allocation: bool = False,
    ) -> dict[str, Any]:
        receipt = RecommendationResearchReceipt.model_validate(receipt.model_dump())
        self._verify_receipt_identity(receipt)
        self._verify_receipt_dag_lineage(receipt)
        self._verify_receipt_news_lineage(receipt)
        self._verify_receipt_valuations(receipt)
        self._verify_receipt_portfolio(receipt, require_current=require_current_allocation)
        self._verify_funded_risk_audit(receipt)
        self._verify_receipt_holding_lineage(receipt)
        self._verify_receipt_publication(receipt)
        return {
            "status": "PASS",
            "request_id": receipt.request_id,
            "receipt_id": receipt.receipt_id,
            "receipt_hash": receipt.receipt_hash,
            "candidate_count": len(receipt.candidate_rankings),
            "position_count": len(receipt.portfolio.positions),
            "publication_status": receipt.publication.status,
        }

    def _verify_receipt_identity(self, receipt: RecommendationResearchReceipt) -> None:
        semantic_hash = content_hash(receipt.model_dump(exclude={"receipt_id", "receipt_hash"}))
        if semantic_hash != receipt.receipt_hash:
            raise ValueError("recommendation receipt semantic hash mismatch")
        if receipt.receipt_id != f"RecommendationResearchReceipt:{receipt.receipt_hash}":
            raise ValueError("recommendation receipt identity/hash mismatch")
        if tuple(item.node for item in receipt.dag.executions) != self.policy.mandatory_nodes:
            raise ValueError("recommendation receipt DAG order differs from policy")

    @staticmethod
    def _verify_receipt_dag_lineage(receipt: RecommendationResearchReceipt) -> None:
        declared_artifacts = set(receipt.input_artifact_hashes)
        declared_artifacts.update(
            source.artifact_id
            for source in receipt.source_manifest
            if source.artifact_id is not None
        )
        declared_evidence = {
            source.evidence_id
            for source in receipt.source_manifest
            if source.evidence_id is not None
        }
        components = (
            *receipt.fundamentals, *receipt.valuations, *receipt.candidate_rankings,
            *receipt.factor_scores, *receipt.challengers,
        )
        if any(
            not set(item.qualitative_basis.evidence_ids) <= declared_evidence
            for item in components if item.qualitative_basis is not None
        ):
            raise ValueError("qualitative research references undeclared Evidence")
        for execution in receipt.dag.executions:
            if not set(execution.artifact_ids) <= declared_artifacts:
                raise ValueError("Mandatory Research DAG references an undeclared artifact")
            if not set(execution.evidence_ids) <= declared_evidence:
                raise ValueError("Mandatory Research DAG references undeclared Evidence")

    def _frozen_news_packs(
        self, receipt: RecommendationResearchReceipt, cutoff: datetime,
    ) -> list[NewsEventResearchPack]:
        if self.state is None or self.objects is None:
            if any(aid.startswith("NewsEventResearchPack:")
                   for aid in receipt.input_artifact_hashes):
                raise ValueError("canonical news packs require registered storage")
            return []
        packs = []
        for artifact_id, expected_hash in receipt.input_artifact_hashes.items():
            row = self.state.artifact_record(artifact_id)
            if row is None or (
                artifact_id.startswith("NewsEventResearchPack:")
                and row["type"] != "NewsEventResearchPack"
            ):
                raise ValueError("declared news input is not registered with its canonical type")
            if row["type"] != "NewsEventResearchPack":
                continue
            if row["object_hash"] != expected_hash:
                raise ValueError("news pack hash differs from frozen recommendation inputs")
            pack = NewsEventResearchPack.model_validate_json(self.objects.get_bytes(expected_hash))
            if pack.as_of > cutoff:
                raise ValueError("news pack source cutoff is later than the frozen decision")
            packs.append(pack)
        return packs

    def _verify_receipt_news_lineage(self, receipt: RecommendationResearchReceipt) -> None:
        if not receipt.portfolio.allocation_audit:
            return
        cutoff = self._frozen_risk_time(receipt)
        packs = self._frozen_news_packs(receipt, cutoff)
        if packs:
            frozen = {}
            for pack in packs:
                for event in pack.events:
                    data = event.model_dump(mode="json")
                    if event.event_id in frozen and frozen[event.event_id] != data:
                        raise ValueError("news packs conflict on the same frozen event")
                    frozen[event.event_id] = data
            actual = {
                event.event_id: event.model_dump(mode="json") for event in receipt.news_events
            }
            if len(actual) != len(receipt.news_events) or actual != frozen:
                raise ValueError("news event content differs from its canonical frozen pack")
            return
        sources = {source.source_id: source for source in receipt.source_manifest}
        if any(event.source_id not in sources
               or sources[event.source_id].available_to_system_at > cutoff
               for event in receipt.news_events):
            raise ValueError("news event has no available frozen source or canonical pack")

    @staticmethod
    def _verify_receipt_valuations(receipt: RecommendationResearchReceipt) -> None:
        for valuation in receipt.valuations:
            if valuation.qualitative_basis is not None:
                continue
            assert valuation.expected_return_mean is not None
            assert valuation.margin_of_safety is not None
            weighted = sum(
                (item.probability * item.expected_return for item in valuation.scenarios),
                Decimal("0"),
            )
            if abs(weighted - valuation.expected_return_mean) > Decimal("0.000001"):
                raise ValueError("valuation expected-return distribution cannot be replayed")
            base = next(item for item in valuation.scenarios if item.scenario == "BASE")
            expected_mos = (base.per_share_value - valuation.current_price) / base.per_share_value
            if abs(expected_mos - valuation.margin_of_safety) > Decimal("0.000001"):
                raise ValueError("valuation margin of safety cannot be replayed")

    @staticmethod
    def _verify_receipt_objective(
        receipt: RecommendationResearchReceipt,
        valuations: dict[str, RecommendationValuationSnapshot],
    ) -> None:
        """Replay only the investor's explicitly requested return projection."""
        assumptions = receipt.request_contract.portfolio_assumptions
        if assumptions.target_annual_return is not None:
            expected = objective_projection(assumptions, receipt.portfolio.positions, valuations)
            for key, value in expected.items():
                actual = getattr(receipt.portfolio, key)
                if isinstance(value, Decimal) and isinstance(actual, Decimal):
                    if abs(value - actual) > Decimal("0.000001"):
                        raise ValueError("investment objective projection cannot be replayed")
                elif actual != value:
                    raise ValueError("investment objective projection cannot be replayed")

    def _verify_receipt_portfolio(
        self, receipt: RecommendationResearchReceipt, *, require_current: bool = False,
    ) -> None:
        rankings = {item.instrument_id: item for item in receipt.candidate_rankings}
        valuations = {item.instrument_id: item for item in receipt.valuations}
        assumptions = receipt.request_contract.portfolio_assumptions
        return_limits = _explicit_return_limits(receipt.request_contract)
        if receipt.portfolio.capital != assumptions.capital_rmb:
            raise ValueError("portfolio capital differs from the request investment expectation")
        self._verify_receipt_objective(receipt, valuations)
        rulebook = load_paper_trading_rules(
            self.project_root / "configs" / "paper_trading_rules.yaml"
        )
        for position in receipt.portfolio.positions:
            if position.declaration_rule is not None:
                identity = normalized_instrument(position.instrument_id)
                bound = position.declaration_rule.instrument_id
                if identity not in {bound, bound.rsplit(":", 1)[-1]}:
                    raise ValueError("portfolio identity differs from its frozen declaration")
                market, symbol = bound.split(":")
                effective = rulebook.stock_unit(
                    Market(market), symbol, receipt.request_contract.as_of_timestamp,
                )
                if position.declaration_rule != effective:
                    raise ValueError("portfolio replay stock declaration rule mismatch")
            ranking = rankings.get(position.instrument_id)
            if ranking is None or not ranking.eligible:
                raise ValueError("portfolio replay found an ineligible position")
            valuation = valuations.get(position.instrument_id)
            if valuation is None or valuation.current_price != position.reference_price:
                raise ValueError("portfolio price differs from frozen valuation price")
            restriction = _return_limit_exclusion(return_limits, ranking, valuation)
            if restriction:
                raise ValueError(
                    f"portfolio position violates explicit user constraint: {restriction}"
                )
            sizing = position.sizing
            if sizing is not None:
                notional = position.reference_price * position.target_shares
                if notional <= 0:
                    raise ValueError("positive research sizing requires a funded position")
                actual_rate = (
                    position.estimated_cost / notional + position.estimated_slippage / notional
                )
                if actual_rate != sizing.modeled_entry_cost_rate:
                    raise ValueError("frozen entry rate differs from all-in order costs")
                kelly = (None if valuation.qualitative_basis is not None
                         else scenario_kelly(valuation.scenarios, actual_rate))
                if kelly != sizing.scenario_kelly_weight:
                    raise ValueError("Kelly sizing differs from frozen valuation scenarios")
                if sizing.allocation_mode == "FULL_INVESTMENT":
                    authorized = receipt.portfolio.capital
                else:
                    assert sizing.scenario_kelly_weight is not None
                    assert sizing.kelly_fraction is not None
                    weight_cap = min(sizing.scenario_kelly_weight * sizing.kelly_fraction,
                                     sizing.risk_budget_weight)
                    authorized = (receipt.portfolio.capital * sizing.entry_multiplier
                                  * sizing.risk_multiplier * weight_cap)
                if sizing.budget_before_rounding > authorized:
                    raise ValueError("research budget exceeds the frozen risk-adjusted allocation")
            if position.target_shares % position.lot_size:
                raise ValueError("portfolio replay violates lot rounding")
        self._verify_full_investment_allocation(receipt, require_current=require_current)

    @staticmethod
    def _thesis_issues(receipt: RecommendationResearchReceipt) -> dict[str, list[str]]:
        issues_by_instrument = {
            narrative.instrument_id: list(
                (*narrative.primary_risks, *narrative.thesis_invalidation_conditions)
            )
            for narrative in receipt.candidate_narratives
        }
        for review in (*receipt.financial_quality, *receipt.governance):
            if review.instrument_id in issues_by_instrument:
                issues_by_instrument[review.instrument_id].extend(review.red_flags)
                issues_by_instrument[review.instrument_id].extend(review.critical_veto_reasons)
        for challenge in receipt.challengers:
            if challenge.instrument_id in issues_by_instrument:
                issues_by_instrument[challenge.instrument_id].extend((
                    *challenge.overlooked_bad_news, *challenge.thesis_invalidation_conditions,
                    challenge.valuation_fully_priced_risk,
                ))
        for narrative in receipt.candidate_narratives:
            known = set(issues_by_instrument[narrative.instrument_id])
            refs = {ref for rule in narrative.thesis_catalysts for ref in rule.issue_refs}
            reasons = narrative.monitor_not_applicable_reasons
            if refs - known or set(reasons) - known or any(not v.strip() for v in reasons.values()):
                raise ValueError("monitor disposition needs an original issue and nonblank reason")
            if refs & reasons.keys():
                raise ValueError("mapped monitor issue cannot also be marked not applicable")
        return issues_by_instrument

    @staticmethod
    def _issue_coverage(
        receipt: RecommendationResearchReceipt, issues_by_instrument: dict[str, list[str]],
        records: dict[tuple[str, str], list[str]],
    ) -> list[dict[str, Any]]:
        coverage = []
        for narrative in receipt.candidate_narratives:
            issues = dict.fromkeys(issues_by_instrument[narrative.instrument_id])
            reasons = narrative.monitor_not_applicable_reasons
            for issue in issues:
                ids = sorted(records.get((narrative.instrument_id, issue), []))
                coverage.append({
                    "instrument_id": narrative.instrument_id, "issue": issue, "catalyst_ids": ids,
                    "status": ("MONITORED" if ids else
                               "NOT_APPLICABLE" if issue in reasons else "NEEDS_REVIEW"),
                    "reason": reasons.get(issue),
                })
        return coverage

    def monitor_coverage(self, receipt_id: str) -> dict[str, Any]:
        """Replay original risk dispositions against active registrations."""
        from contextlib import closing

        from astock.research.catalyst_observations import catalyst_request_hash

        receipt, _ = self.load_and_replay(receipt_id)
        assert self.state is not None
        records: dict[tuple[str, str], list[str]] = {}
        with closing(self.state.connect()) as connection:
            for narrative in receipt.candidate_narratives:
                for condition in narrative.thesis_catalysts:
                    digest = catalyst_request_hash(condition)
                    catalyst_id = f"catalyst:{digest}"
                    active = connection.execute(
                        "SELECT 1 FROM catalyst_registry_index WHERE catalyst_id=? "
                        "AND status NOT IN ('CLOSED','INVALIDATED')", (catalyst_id,),
                    ).fetchone()
                    if active:
                        for issue in condition.issue_refs:
                            key = (narrative.instrument_id, issue)
                            records.setdefault(key, []).append(catalyst_id)
        issues = self._issue_coverage(receipt, self._thesis_issues(receipt), records)
        return {"receipt_id": receipt_id, "issues": issues}

    def _register_thesis_monitors(self, receipt: RecommendationResearchReceipt) -> None:
        if self.state is None or self.objects is None or not receipt.candidate_narratives:
            return
        from astock.monitoring.repository import ContinuousMonitorRepository
        from astock.research.config import load_research_skill_registry
        from astock.research.production import ResearchProductionService
        from astock.schemas.continuous_monitoring import (
            MonitorTargetEnrollRequest,
            MonitorTargetReason,
        )

        lineage: set[str] = set()
        records: dict[tuple[str, str], list[str]] = {}
        issues_by_instrument = self._thesis_issues(receipt)
        requests = [
            (narrative.instrument_id, condition)
            for narrative in receipt.candidate_narratives
            for condition in narrative.thesis_catalysts
        ]
        if requests:
            production = ResearchProductionService(
                self.state, self.objects,
                load_research_skill_registry(self.project_root / "configs/research_skills.yaml"),
            )
            repository = ContinuousMonitorRepository(self.state, self.objects)
            markets = self._receipt_markets(receipt, [instrument for instrument, _ in requests])
            enrollments = []
            for instrument, condition in requests:
                company_id = normalized_instrument(instrument).split(":")[-1]
                self._verify_thesis_condition_sources(receipt, company_id, condition)
                if condition.position_scope and (
                    condition.position_scope.market != markets[instrument]
                ):
                    raise ValueError("position-scoped monitor market differs from its instrument")
                enrollments.append((instrument, condition, MonitorTargetEnrollRequest(
                    symbol=company_id, company_id=company_id, market=markets[instrument],
                    display_name=company_id, reason=MonitorTargetReason.CATALYST,
                    created_at=receipt.as_of,
                )))
            for instrument, condition, enrollment in enrollments:
                record = production.register_catalyst(condition)
                repository.enroll(enrollment)
                stored = self.state.artifact_record(record.catalyst_id)
                assert stored is not None
                lineage.add(str(stored["object_hash"]))
                for issue in condition.issue_refs:
                    records.setdefault((instrument, issue), []).append(record.catalyst_id)
        coverage = self._issue_coverage(receipt, issues_by_instrument, records)
        parent = self.state.artifact_record(receipt.receipt_id)
        assert parent is not None
        coverage_ref = self.objects.put_json({"receipt_id": receipt.receipt_id, "issues": coverage})
        self.state.register_artifact(
            artifact_id="ThesisMonitorCoverage:" + receipt.receipt_hash,
            artifact_type="ThesisMonitorCoverage", schema_version="thesis-monitor-coverage-v1",
            object_hash=coverage_ref.sha256,
            input_hashes=sorted(lineage | {str(parent["object_hash"])}),
        )

    def _verify_thesis_condition_sources(
        self, receipt: RecommendationResearchReceipt, company_id: str,
        condition: CatalystRecordRequest,
    ) -> None:
        import json

        if condition.company_id != company_id:
            raise ValueError("thesis monitor issuer differs from the frozen recommendation")
        if not condition.kpi_rules or any(not rule.rule_version for rule in condition.kpi_rules):
            raise ValueError("new recommendation thesis monitors require versioned conditions")
        if not condition.source_artifact_ids or len(condition.source_artifact_ids) != len(
            condition.source_object_hashes
        ):
            raise ValueError("thesis monitor requires registered economic basis")
        bound = dict(receipt.input_artifact_hashes)
        bound.update({
            source.artifact_id: source.object_hash
            for source in receipt.source_manifest if source.artifact_id
        })
        issuer_bound = False
        assert self.objects is not None
        expected_hashes = {bound.get(artifact_id) for artifact_id in condition.source_artifact_ids}
        if None in expected_hashes or expected_hashes != set(condition.source_object_hashes):
            raise ValueError("thesis basis is absent from the frozen recommendation inputs")
        for artifact_id in condition.source_artifact_ids:
            payload = json.loads(self.objects.get_bytes(bound[artifact_id]))
            if isinstance(payload, dict):
                issuers = set(str(value) for value in payload.get("company_ids", []))
                issuers.add(str(payload.get("company_id") or payload.get("subject_id") or ""))
                issuer_bound = issuer_bound or company_id in issuers
        if not issuer_bound:
            raise ValueError("thesis monitor lacks a company-bound economic source")

    def _receipt_markets(
        self, receipt: RecommendationResearchReceipt, instruments: Sequence[str],
    ) -> dict[str, Market]:
        identities = {key: normalized_instrument(key) for key in instruments}
        symbols = {value.split(":")[-1] for value in identities.values()}
        by_symbol: dict[str, Market] = {}
        if self.state is not None and self.objects is not None:
            for report in load_frozen_seed_reports(self.state, self.objects, receipt):
                for seed in report.seeds:
                    if seed.company_id not in symbols:
                        continue
                    prior = by_symbol.get(seed.company_id)
                    if prior is not None and prior != seed.market:
                        raise ValueError("frozen seed markets conflict for a research subject")
                    by_symbol[seed.company_id] = seed.market
        markets = {}
        for instrument, identity in identities.items():
            company_id = identity.split(":")[-1]
            seed_market = by_symbol.get(company_id)
            declared = Market(identity.split(":", 1)[0]) if ":" in identity else None
            if declared is not None and seed_market is not None and declared != seed_market:
                raise ValueError("declared security market differs from its frozen seed")
            market = seed_market or declared
            if market is None:
                raise ValueError("bare allocation symbols require frozen seed market lineage")
            markets[instrument] = market
        return markets

    def _allocation_markets(self, receipt: RecommendationResearchReceipt) -> dict[str, Market]:
        markets = self._receipt_markets(receipt, [
            item.instrument_id for item in receipt.candidate_rankings if item.eligible
        ])
        for position in receipt.portfolio.positions:
            if position.declaration_rule is not None and markets.get(position.instrument_id) != (
                Market(position.declaration_rule.instrument_id.split(":", 1)[0])
            ):
                raise ValueError("portfolio declaration differs from its frozen candidate market")
        return markets

    def _verify_allocation_policy(
        self, receipt: RecommendationResearchReceipt, assets: Sequence[SelectionAsset], *,
        require_current: bool,
    ) -> None:
        audit = receipt.portfolio.allocation_audit
        contract = receipt.request_contract
        constraints = contract.portfolio_assumptions.user_constraints
        if not (
            Decimal(str(audit["capital"])) == receipt.portfolio.capital
            == contract.portfolio_assumptions.capital_rmb
        ):
            raise ValueError("selection audit capital differs from the request")
        count = contract.requested_count or max(1, len(assets))
        if int(audit["max_count"]) != count or int(audit["eligible_count"]) != len(assets):
            raise ValueError("selection count differs from the frozen mandate and eligible roster")
        if int(audit["reference_count"]) != min(len(assets), count):
            raise ValueError("selection reference count differs from its complete eligible roster")
        explicit_caps = equity_allocation_limits(constraints, Decimal(1), Decimal(1), Decimal(1))
        for key, limit in zip(
            ("max_single", "max_industry", "max_total"), explicit_caps, strict=True,
        ):
            value = Decimal(str(audit[key]))
            if not value.is_finite() or not 0 <= value <= limit:
                raise ValueError("selection audit relaxes an explicit investor constraint")
        for key, field in (
            ("max_factor", "max_factor_abs_exposure"),
            ("max_corr", "max_pairwise_correlation"),
        ):
            if Decimal(str(audit[key])) > Decimal(str(constraints.get(field, 1))):
                raise ValueError("selection audit relaxes an explicit exposure constraint")
        if bool(audit["require_factor_data"]) != ("max_factor_abs_exposure" in constraints):
            raise ValueError("selection factor-data mandate differs from the investor request")
        if require_current:
            self._verify_current_selection_inputs(receipt, assets)

    def _verify_current_selection_inputs(
        self, receipt: RecommendationResearchReceipt, assets: Sequence[SelectionAsset],
    ) -> None:
        config = self.policy.portfolio
        audit = receipt.portfolio.allocation_audit
        contract = receipt.request_contract
        caps = equity_allocation_limits(
            contract.portfolio_assumptions.user_constraints,
            Decimal(str(config["max_single_weight"])),
            Decimal(str(config["max_industry_weight"])), Decimal(1),
        )
        expected: dict[str, Any] = dict(zip(
            ("max_single", "max_industry", "max_total"), caps, strict=True,
        ))
        expected.update({
            "max_factor": _weight_limit(contract, config, "max_factor_abs_exposure"),
            "max_corr": _weight_limit(contract, config, "max_pairwise_correlation"),
            "cost_rate": Decimal(str(config["transaction_cost_bps"])) / 10000,
            "slippage_rate": Decimal(str(config["default_slippage_bps"])) / 10000,
            **config["selection"],
        })
        expected["absolute_distance_tolerance"] = Decimal(str(
            config["selection"]["absolute_distance_tolerance"],
        ))
        for key, value in expected.items():
            actual = audit[key]
            if isinstance(value, (Decimal, int, float)):
                same = Decimal(str(actual)) == Decimal(str(value))
            else:
                same = actual == value
            if not same:
                raise ValueError("new selection audit differs from the current versioned policy")
        eligible = tuple(item for item in receipt.candidate_rankings if item.eligible)
        projected, _ = self._selection_assets(
            eligible=eligible, return_limits=_explicit_return_limits(contract),
            valuations={item.instrument_id: item for item in receipt.valuations},
            rules=load_paper_trading_rules(self.project_root / "configs/paper_trading_rules.yaml"),
            fees=load_fee_schedule(self.project_root / "configs/fee_rules.yaml"),
            as_of=contract.as_of_timestamp,
            transaction_cost_rate=expected["cost_rate"], slippage_rate=expected["slippage_rate"],
            security_markets=self._allocation_markets(receipt),
            minimum_margin=Decimal(str(
                self.policy.raw["execution"]["minimum_base_case_margin_of_safety"],
            )),
        )
        if list(assets) != projected:
            raise ValueError("selection roster differs from the complete economic admission inputs")

    @staticmethod
    def _frozen_risk_time(receipt: RecommendationResearchReceipt) -> datetime:
        if receipt.request_contract.current_recommendation:
            return max(receipt.as_of, receipt.source_snapshot.captured_at)
        return receipt.as_of

    def _funded_risk_source(
        self, receipt: RecommendationResearchReceipt,
    ) -> PortfolioAnalysisReport | None:
        audit = receipt.risk_audit
        constraints = receipt.request_contract.portfolio_assumptions.user_constraints
        required = bool(
            {"max_market_beta", "max_drawdown", "target_annualized_volatility"} & constraints.keys()
            or audit.risk_windows or audit.return_basis
            or any(aid.startswith("PortfolioAnalysisReport:") for aid in audit.source_artifact_ids)
        )
        records = {
            aid: self.state.artifact_record(aid) if self.state is not None else None
            for aid in audit.source_artifact_ids
        }
        reports = [aid for aid, row in records.items()
                   if row is not None and row["type"] == "PortfolioAnalysisReport"]
        if not reports and not required:
            return None
        if len(reports) != 1 or self.objects is None:
            raise ValueError("funded risk audit requires one canonical risk report")
        for artifact_id, expected_hash in zip(
            audit.source_artifact_ids, audit.source_object_hashes, strict=True,
        ):
            row = records[artifact_id]
            if row is None or receipt.input_artifact_hashes.get(artifact_id) != row["object_hash"]:
                raise ValueError("funded risk source is absent from frozen recommendation inputs")
            if row["object_hash"] != expected_hash:
                raise ValueError("funded risk audit source hashes differ")
        row = records[reports[0]]
        assert row is not None
        report = PortfolioAnalysisReport.model_validate_json(
            self.objects.get_bytes(str(row["object_hash"])),
        )
        if f"PortfolioAnalysisReport:{report.report_id}" != reports[0]:
            raise ValueError("funded risk report identity differs")
        return report

    def _verify_funded_risk_holdings(
        self, receipt: RecommendationResearchReceipt, report: PortfolioAnalysisReport,
    ) -> None:
        if (report.as_of != self._frozen_risk_time(receipt)
                or report.data_cutoff_at > report.as_of):
            raise ValueError("funded risk report estimation time differs from the frozen decision")
        markets = self._receipt_markets(
            receipt, [item.instrument_id for item in receipt.portfolio.positions],
        )
        expected: dict[tuple[str, Market, str | None], Decimal] = {
            (normalized_instrument(item.instrument_id).split(":")[-1],
             markets[item.instrument_id], item.industry_id):
            item.reference_price * item.target_shares / receipt.portfolio.capital
            for item in receipt.portfolio.positions
        }
        actual = {(item.company_id, item.market, item.industry_tag): Decimal(str(item.weight))
                  for item in report.assets}
        if len(actual) != len(report.assets) or not actual.keys() <= expected.keys():
            raise ValueError("funded risk report security set differs")
        if report.metrics is not None and actual.keys() != expected.keys():
            raise ValueError("funded risk statistics omit a funded security")
        if any(abs(value - expected[key]) > Decimal("1e-10") for key, value in actual.items()):
            raise ValueError("funded risk report nominal weights differ")

    def _risk_analysis_request(self, report: PortfolioAnalysisReport) -> PortfolioAnalysisRequest:
        if self.state is None or self.objects is None:
            raise ValueError("funded primary risk window requires canonical request lineage")
        records = [self.state.artifact_record(aid) for aid in report.source_artifact_ids]
        inputs = [row for row in records
                  if row is not None and row["type"] == "PortfolioAnalysisRequest"]
        if len(inputs) != 1 or inputs[0]["object_hash"] not in report.source_object_hashes:
            raise ValueError("funded primary risk window requires one frozen analysis request")
        return PortfolioAnalysisRequest.model_validate_json(
            self.objects.get_bytes(str(inputs[0]["object_hash"])),
        )

    def verify_primary_risk_window(self, report: PortfolioAnalysisReport) -> None:
        """Bind the primary estimator to its canonical request, not a comparison window."""
        analysis = self._risk_analysis_request(report)
        if (analysis.lookback_sessions != 250 or analysis.as_of != report.as_of
                or analysis.portfolio_id != report.portfolio_id):
            raise ValueError("funded primary risk window must use the frozen 250-session request")
        self._verify_risk_decision_basis(analysis, report)
        if report.metrics is None:
            return
        windows = [item for item in report.risk_windows if item.target_sessions == 250]
        if len(windows) != 1 or windows[0].valid_return_count != report.common_session_count:
            raise ValueError("funded primary risk window sample differs from the main estimator")
        metrics, window = report.metrics, windows[0]
        fields = (
            ("annualized_volatility", "annualized_volatility"),
            ("historical_cvar_95", "historical_cvar_95"),
            ("beta_to_benchmark", "beta_to_benchmark"),
            ("annualized_tracking_error", "annualized_tracking_error"),
            ("constant_weight_historical_annualized_return", "annualized_return"),
            ("max_drawdown", "max_drawdown"),
            ("historical_cdar_95", "historical_cdar_95"),
        )
        if any(getattr(metrics, left) != getattr(window, right) for left, right in fields):
            raise ValueError("funded primary risk window statistics differ from the main estimator")

    def _verify_risk_decision_basis(
        self, analysis: PortfolioAnalysisRequest, report: PortfolioAnalysisReport,
    ) -> None:
        """Keep historical stress windows and other indices out of the decision estimator."""
        if (analysis.benchmark_market is not Market.INDEX
                or analysis.benchmark_symbol not in {"H00300", "000300"}):
            raise ValueError("funded risk benchmark differs from the decision benchmark")
        allowed_benchmarks = {analysis.benchmark_symbol, None}
        if analysis.benchmark_symbol == "H00300":
            allowed_benchmarks.add("000300")
        requested_matches = report.requested_benchmark_symbol in {None, analysis.benchmark_symbol}
        if not requested_matches:
            requested_matches = self._bound_price_benchmark_fallback(analysis, report)
        if (not requested_matches or report.benchmark_symbol not in allowed_benchmarks
                or (report.benchmark_symbol is None and report.metrics is not None
                    and report.metrics.beta_to_benchmark is not None)):
            raise ValueError("funded risk benchmark lineage differs from its frozen request")
        if analysis.return_end_session is None:
            return
        from astock.market_data.official_calendar import (
            latest_expected_daily_close,
            load_official_trading_calendar,
        )

        calendar = load_official_trading_calendar(
            self.project_root / "configs/official_trading_calendar.yaml",
        )
        exchanges = {calendar.quote_exchange(item.market, item.company_id)
                     for item in analysis.holdings} or {Market.XSHG}
        closes = [latest_expected_daily_close(calendar, market, analysis.as_of)
                  for market in exchanges]
        if any(close is None or analysis.return_end_session != close.date() for close in closes):
            raise ValueError("funded risk window end differs from the latest completed session")

    def _bound_price_benchmark_fallback(
        self, analysis: PortfolioAnalysisRequest, report: PortfolioAnalysisReport,
    ) -> bool:
        if (self.state is None or self.objects is None
                or analysis.benchmark_symbol != "000300" or analysis.return_basis != "PRICE_ONLY"
                or report.requested_benchmark_symbol != "H00300"
                or report.return_basis != "PRICE_ONLY"
                or "PRICE_ONLY_FALLBACK" not in report.warning_codes):
            return False
        parents = [self.state.artifact_record(aid) for aid in report.source_artifact_ids]
        parents = [row for row in parents
                   if row is not None and row["type"] == "PortfolioAnalysisReport"]
        if len(parents) != 1 or parents[0]["object_hash"] not in report.source_object_hashes:
            return False
        parent = PortfolioAnalysisReport.model_validate_json(
            self.objects.get_bytes(str(parents[0]["object_hash"])),
        )
        if (parent.as_of != report.as_of or parent.portfolio_id != report.portfolio_id
                or parent.return_basis not in {None, "VERIFIED_GROSS_TOTAL_RETURN"}
                or "PORTFOLIO_CORPORATE_ACTION_REVIEW_REQUIRED" not in parent.warning_codes):
            return False
        original = self._risk_analysis_request(parent)
        omitted = {"return_basis", "benchmark_symbol", "benchmark_capture_id"}
        return (
            original.benchmark_symbol == "H00300"
            and original.return_basis == "VERIFIED_GROSS_TOTAL_RETURN"
            and original.model_dump(mode="json", exclude=omitted)
            == analysis.model_dump(mode="json", exclude=omitted)
        )

    def _verify_funded_risk_audit(self, receipt: RecommendationResearchReceipt) -> None:
        if not receipt.portfolio.allocation_audit or not receipt.portfolio.positions:
            return
        report = self._funded_risk_source(receipt)
        if report is None:
            return
        self._verify_funded_risk_holdings(receipt, report)
        self.verify_primary_risk_window(report)
        audit, metrics = receipt.risk_audit, report.metrics
        for name, value in (
            ("portfolio_beta", metrics.beta_to_benchmark if metrics else None),
            ("expected_volatility", metrics.annualized_volatility if metrics else None),
            ("expected_shortfall", metrics.historical_cvar_95 if metrics else None),
            ("max_drawdown_proxy", metrics.max_drawdown if metrics else None),
        ):
            expected = Decimal(str(value)) if value is not None else None
            if getattr(audit, name) != expected:
                raise ValueError("funded risk audit statistics differ from the canonical report")
        if (audit.risk_windows != tuple(report.risk_windows)
                or audit.benchmark_symbol != report.benchmark_symbol
                or audit.return_basis != report.return_basis):
            raise ValueError("funded risk audit window or return basis differs")
        constraints = receipt.request_contract.portfolio_assumptions.user_constraints
        required = explicit_risk_violations(constraints, metrics)
        reported = {code for code in audit.violations if code.startswith("EXPLICIT_RISK_LIMIT")}
        if required != reported:
            raise ValueError("funded risk audit changes an explicit risk limit result")
        if required and (audit.status != FullResearchNodeStatus.FAIL
                         or receipt.publication.formal_recommendation_allowed):
            raise ValueError(
                "explicit risk limits cannot publish an unverified or excess risk basket"
            )

    def _verify_frozen_correlations(self, receipt: RecommendationResearchReceipt) -> None:
        from astock.schemas.portfolio import PortfolioAnalysisReport

        audit = receipt.portfolio.allocation_audit
        pairs = {key: Decimal(str(value)) for key, value in audit["pairwise_correlations"].items()}
        source = audit.get("pairwise_source") or {}
        required = (
            Decimal(str(audit["max_corr"])) < 1
            and min(len(audit["roster_inputs"]), int(audit["max_count"])) > 1
        )
        if not source:
            if pairs or required:
                raise ValueError("pairwise constraints require a frozen risk source")
            return
        if self.state is None or self.objects is None:
            raise ValueError("frozen correlations require canonical risk artifacts")
        artifact_id, expected_hash = str(source["artifact_id"]), str(source["object_hash"])
        record = self.state.artifact_record(artifact_id)
        if (
            record is None or record["type"] != "PortfolioAnalysisReport"
            or record["object_hash"] != expected_hash
            or receipt.input_artifact_hashes.get(artifact_id) != expected_hash
        ):
            raise ValueError("correlation source is not bound to the frozen recommendation")
        report = PortfolioAnalysisReport.model_validate_json(self.objects.get_bytes(expected_hash))
        self.verify_primary_risk_window(report)
        if (
            report.as_of != self._frozen_risk_time(receipt)
            or report.as_of.isoformat() != source["as_of"]
            or report.return_basis != source["return_basis"]
            or report.data_cutoff_at > max(receipt.as_of, receipt.source_snapshot.captured_at)
        ):
            raise ValueError("correlation source period or return basis differs")
        if int(source["target_sessions"]) != 250:
            raise ValueError("correlation source differs from the declared estimation window")
        windows = [window for window in report.risk_windows
                   if window.target_sessions == 250
                   and window.window_input_hash == source["window_input_hash"]]
        names = {
            normalized_instrument(item.instrument_id).split(":")[-1]: item.instrument_id
            for item in receipt.candidate_rankings if item.eligible
        }
        if len(windows) != 1 or not names.keys() <= {item.company_id for item in report.assets}:
            raise ValueError("correlation source lacks the frozen roster or window")
        markets = self._receipt_markets(receipt, list(names.values()))
        if any(asset.market != markets[names[asset.company_id]] for asset in report.assets
               if asset.company_id in names):
            raise ValueError("correlation source security market differs from its frozen identity")
        expected = {}
        for pair, value in windows[0].pair_correlations.items():
            left, right = pair.split("|", 1)
            if left in names and right in names and value is not None:
                expected["|".join(sorted((names[left], names[right])))] = Decimal(str(value))
        if pairs != expected:
            raise ValueError("pairwise correlations differ from their frozen risk observations")

    def _verify_full_investment_allocation(
        self, receipt: RecommendationResearchReceipt, *, require_current: bool = False,
    ) -> tuple[SelectionAsset, ...]:
        from astock.portfolio.selection import (
            SELECTION_VERSION,
            SelectionAsset,
            validate_frozen_comparisons,
            validate_frozen_selection,
        )
        from astock.schemas.portfolio_decision import InstrumentTradingUnitRule

        audit = receipt.portfolio.allocation_audit
        positions = receipt.portfolio.positions
        # Historical receipts retain their frozen allocator semantics. Arithmetic,
        # fees, declarations, provenance and receipt hashes are checked by the caller.
        if not audit:
            if require_current or any(p.sizing and p.sizing.budget_basis for p in positions):
                raise ValueError("new recommendation requires a frozen selection audit")
            return ()
        version = audit.get("schema_version")
        if version not in {"full-investment-discrete-selection-v1", SELECTION_VERSION}:
            raise ValueError("unknown frozen allocation method")
        if require_current and version != SELECTION_VERSION:
            raise ValueError("new selections require the current frozen position budget basis")
        if any(not p.sizing or p.sizing.allocation_mode != "FULL_INVESTMENT" for p in positions):
            raise ValueError("full-investment allocation cannot mix allocation modes")
        valuations = {item.instrument_id: item for item in receipt.valuations}
        candidates = {item.instrument_id: item for item in receipt.candidate_rankings}
        assets = []
        for item in audit["roster_inputs"]:
            key = str(item["instrument_id"])
            if key not in candidates or not candidates[key].eligible:
                raise ValueError("selection roster contains an economically ineligible company")
            if (version == SELECTION_VERSION
                    and str(item["industry_id"]) != candidates[key].industry_id):
                raise ValueError("selection industry differs from the frozen candidate")
            if key not in valuations or (
                Decimal(str(item["price"])) != valuations[key].current_price
            ):
                raise ValueError("selection price differs from frozen valuation quote")
            assets.append(SelectionAsset(
                instrument_id=key, industry_id=str(item["industry_id"]),
                price=Decimal(str(item["price"])),
                rule=InstrumentTradingUnitRule.model_validate(item["declaration_rule"]),
                schedule=ReplayFeeSchedule.model_validate(item["fee_schedule"])
                if item["fee_schedule"] else None,
                net_edge=Decimal(str(item["net_edge"])) if item["net_edge"] is not None else None,
            ))
        self._verify_allocation_policy(receipt, assets, require_current=require_current)
        self._verify_frozen_correlations(receipt)
        if not positions:
            if version == SELECTION_VERSION and audit.get("selected_target_budgets") != {}:
                raise ValueError("empty portfolio conflicts with frozen position budgets")
            validate_frozen_comparisons(assets, audit, [])
            if audit["selected_index"] is not None:
                raise ValueError("empty portfolio conflicts with selected allocation")
            if assets and receipt.publication.formal_recommendation_allowed:
                raise ValueError("unresolved allocation search cannot publish a completed basket")
            return tuple(assets)
        capital = receipt.portfolio.capital
        if Decimal(str(audit["capital"])) != capital:
            raise ValueError("selection audit capital differs from the request")
        max_factor, max_corr = Decimal(str(audit["max_factor"])), Decimal(str(audit["max_corr"]))
        require_data = bool(audit["require_factor_data"])
        pairs = {key: Decimal(str(value)) for key, value in audit["pairwise_correlations"].items()}

        def feasible(weights: Mapping[str, Decimal]) -> bool:
            return self._selection_feasible(
                weights, candidates, max_factor, max_corr, require_data, pairs,
            )

        frozen = validate_frozen_selection(
            assets, {item.instrument_id: item.target_shares for item in positions},
            capital=capital, max_count=int(audit["max_count"]), min_count=int(audit["min_count"]),
            max_total=Decimal(str(audit["max_total"])),
            max_single=Decimal(str(audit["max_single"])),
            max_industry=Decimal(str(audit["max_industry"])),
            fee_rate=Decimal(str(audit["cost_rate"])),
            slippage_rate=Decimal(str(audit["slippage_rate"])),
            feasible=feasible if max_factor < 1 or max_corr < 1 or require_data else None,
            quantity_budget=int(audit["quantity_budget"]),
            time_limit=float(audit["time_limit_seconds"]),
        )
        if frozen.cash != receipt.portfolio.cash:
            raise ValueError("selection cash differs from frozen quantities and costs")
        for position in positions:
            key = position.instrument_id
            if version == SELECTION_VERSION and position.industry_id != candidates[key].industry_id:
                raise ValueError("position industry differs from the frozen candidate")
            if (
                position.estimated_cost != frozen.fees[key]
                or position.estimated_slippage != frozen.slippage[key]
                or position.target_amount != (
                    frozen.notional[key] + frozen.fees[key] + frozen.slippage[key]
                )
            ):
                raise ValueError("selection cost differs from its frozen fee model")
        self._verify_full_investment_budgets(receipt, require_current=require_current)
        self._verify_selection_alternatives(
            assets, frozen, audit, capital,
            feasible if max_factor < 1 or max_corr < 1 or require_data else None,
        )
        return tuple(assets)

    def _verify_full_investment_budgets(
        self, receipt: RecommendationResearchReceipt, *, require_current: bool,
    ) -> None:
        from astock.portfolio.selection import SELECTION_VERSION, continuous_cash_targets

        audit = receipt.portfolio.allocation_audit
        if audit["schema_version"] == SELECTION_VERSION:
            industries = {pos.instrument_id: pos.industry_id for pos in receipt.portfolio.positions}
            expected_targets = continuous_cash_targets(
                industries, capital=receipt.portfolio.capital,
                max_total=Decimal(str(audit["max_total"])),
                max_single=Decimal(str(audit["max_single"])),
                max_industry=Decimal(str(audit["max_industry"])),
            )
            recorded = audit.get("selected_target_budgets")
            if not isinstance(recorded, Mapping) or set(recorded) != set(expected_targets):
                raise ValueError("missing or extra frozen position budget targets")
            for position in receipt.portfolio.positions:
                expected = expected_targets[position.instrument_id]
                try:
                    recorded_budget = Decimal(str(recorded[position.instrument_id]))
                except InvalidOperation as exc:
                    raise ValueError("invalid frozen position budget") from exc
                if (
                    position.sizing is None
                    or position.sizing.budget_basis != "PRE_ROUNDING_CASH_TARGET"
                    or position.sizing.budget_before_rounding != expected
                    or recorded_budget != expected
                ):
                    raise ValueError(
                        "full-investment allocation differs from its frozen position budget"
                    )
            return
        for position in receipt.portfolio.positions:
            assert position.sizing is not None
            if position.sizing.budget_basis is not None:
                raise ValueError("historical allocation cannot certify a new target budget basis")
            budget = position.sizing.budget_before_rounding
            expected = _full_investment_position_budget(
                receipt.portfolio.allocation_audit, position.target_amount,
            )
            if budget == expected:
                continue
            # Older registered single-name receipts recorded their rounded all-in cost.
            if (not require_current and budget == position.target_amount
                    and self.state is not None and self.objects is not None):
                row = self.state.artifact_record(receipt.receipt_id)
                if (row is not None and row["type"] == "RecommendationResearchReceipt"
                        and self.objects.get_bytes(str(row["object_hash"])) ==
                        canonical_json_bytes(receipt.model_dump(mode="json"))):
                    continue
            raise ValueError("full-investment allocation differs from its frozen position budget")

    @staticmethod
    def _verify_selection_alternatives(
        assets: Sequence[SelectionAsset], frozen: SelectionCandidate,
        audit: Mapping[str, Any], capital: Decimal,
        feasible: Callable[[Mapping[str, Decimal]], bool] | None,
    ) -> None:
        from astock.portfolio.selection import (
            evaluate_frozen_selection,
            validate_frozen_comparisons,
        )

        alternatives = audit["alternatives"]
        selected_index = audit["selected_index"]
        if type(selected_index) is not int or not 0 <= selected_index < len(alternatives):
            raise ValueError("selection index is outside its frozen alternatives")
        selected = alternatives[selected_index]
        if selected["quantities"] != frozen.quantities:
            raise ValueError("selection index differs from the actual portfolio")
        verified_alternatives = []
        for alternative in alternatives:
            checked = evaluate_frozen_selection(
                assets, alternative["quantities"],
                capital=capital, max_count=int(audit["max_count"]),
                min_count=int(audit["min_count"]),
                max_total=Decimal(str(audit["max_total"])),
                max_single=Decimal(str(audit["max_single"])),
                max_industry=Decimal(str(audit["max_industry"])),
                fee_rate=Decimal(str(audit["cost_rate"])),
                slippage_rate=Decimal(str(audit["slippage_rate"])),
                feasible=feasible,
            )
            verified_alternatives.append(checked)
            for key, value in checked.summary().items():
                actual = alternative[key]
                if isinstance(value, Decimal):
                    same = abs(value - Decimal(str(actual))) <= Decimal("1e-20")
                else:
                    same = value == actual
                if not same:
                    raise ValueError("frozen alternative quantities, costs or objective differ")
        validate_frozen_comparisons(assets, audit, verified_alternatives)

    @staticmethod
    def _verify_receipt_holding_lineage(receipt: RecommendationResearchReceipt) -> None:
        for review in receipt.holding_reviews:
            if (
                receipt.input_artifact_hashes.get(review.source_artifact_id)
                != review.source_object_hash
            ):
                raise ValueError("holding review artifact/hash binding is not canonical")

    @staticmethod
    def _verify_receipt_publication(receipt: RecommendationResearchReceipt) -> None:
        if receipt.publication.formal_recommendation_allowed:
            if receipt.dag.mandatory_coverage != Decimal("1") or not receipt.dag.publication_ready:
                raise ValueError("publication gate bypassed incomplete Mandatory Research")
            if receipt.source_snapshot.lineage_coverage != Decimal("1"):
                raise ValueError("publication gate bypassed incomplete source lineage")
        if receipt.publication.instant_trade_parameters_allowed and any(
            not item.quote_fresh for item in receipt.execution_plans
        ):
            raise ValueError("instant trade parameters bypassed quote freshness SLA")

    def load_and_replay(
        self, receipt_id: str
    ) -> tuple[RecommendationResearchReceipt, dict[str, Any]]:
        if self.state is None or self.objects is None:
            raise ValueError("offline receipt replay requires canonical local stores")
        record = self.state.artifact_record(receipt_id)
        if record is None or record["type"] != "RecommendationResearchReceipt":
            raise ValueError("recommendation receipt is unavailable")
        receipt = RecommendationResearchReceipt.model_validate_json(
            self.objects.get_bytes(str(record["object_hash"]))
        )
        return receipt, self.verify_receipt(receipt)

    def freeze_reevaluation(
        self,
        *,
        original: RecommendationResearchReceipt,
        instrument_id: str,
        trigger: str,
        previous_view: str,
        new_view: str,
        change_reason: str,
        recommendation_change: str,
        observed_at: datetime,
        source_artifact_ids: Sequence[str] = (),
        realized_return: Decimal | None = None,
        maximum_favorable_excursion: Decimal | None = None,
        maximum_adverse_excursion: Decimal | None = None,
        attribution: Sequence[str] = (),
    ) -> RecommendationReevaluationRecord:
        self.verify_receipt(original)
        body = {
            "original_receipt_id": original.receipt_id,
            "original_receipt_hash": original.receipt_hash,
            "instrument_id": instrument_id,
            "trigger": trigger,
            "observed_at": observed_at,
            "previous_view": previous_view,
            "new_view": new_view,
            "change_reason": change_reason,
            "recommendation_change": recommendation_change,
            "realized_return": realized_return,
            "maximum_favorable_excursion": maximum_favorable_excursion,
            "maximum_adverse_excursion": maximum_adverse_excursion,
            "attribution": tuple(attribution),
            "source_artifact_ids": tuple(source_artifact_ids),
        }
        digest = content_hash(body)
        revision = RecommendationReevaluationRecord(
            **body,
            revision_id=f"RecommendationReevaluationRecord:{digest}",
            revision_hash=digest,
        )
        if self.state is not None and self.objects is not None:
            original_record = self.state.artifact_record(original.receipt_id)
            if (
                original_record is None
                or original_record["type"] != "RecommendationResearchReceipt"
            ):
                raise ValueError("historical recommendation receipt is not canonically registered")
            input_hashes = [str(original_record["object_hash"])]
            for artifact_id in source_artifact_ids:
                record = self.state.artifact_record(artifact_id)
                if record is None:
                    raise ValueError("reevaluation source artifact is unavailable")
                input_hashes.append(str(record["object_hash"]))
            reference = self.objects.put_json(revision.model_dump(mode="json"))
            self.state.register_artifact(
                artifact_id=revision.revision_id,
                artifact_type="RecommendationReevaluationRecord",
                schema_version=revision.schema_version,
                object_hash=reference.sha256,
                input_hashes=sorted(set(input_hashes)),
            )
            assert self.store is not None
            from astock.investor_orchestration.models import PortfolioLane, SubjectEventKind
            from astock.investor_orchestration.subjects import ResearchSubjectRegistryService

            ResearchSubjectRegistryService(self.store).append(
                instrument_id=instrument_id,
                event_type=SubjectEventKind.WATCHLIST_UPDATED,
                lane=PortfolioLane.WATCHLIST,
                artifact_id=revision.revision_id,
                reason=f"recommendation reevaluation: {trigger}",
                available_at=observed_at,
                metadata={
                    "original_receipt_id": original.receipt_id,
                    "recommendation_change": recommendation_change,
                },
                idempotency_key=content_hash(
                    {
                        "revision_id": revision.revision_id,
                        "instrument_id": instrument_id,
                        "trigger": trigger,
                    }
                ),
            )
        if original.receipt_hash != self.verify_receipt(original)["receipt_hash"]:
            raise ValueError("historical recommendation receipt changed during reevaluation")
        return revision
