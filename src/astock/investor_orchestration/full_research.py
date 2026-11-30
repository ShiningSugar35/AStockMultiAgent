"""Fail-closed recommendation-level research, portfolio, publication and replay gates."""

from __future__ import annotations

import sqlite3
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from astock.core.artifact_reading import decode_registered_artifact
from astock.core.errors import PolicyError, StorageError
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
    size_scenario_purchase,
    staged_buy_fee,
)
from astock.schemas.adaptation import ResearchModule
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
from astock.schemas.portfolio import PortfolioAssetRisk
from astock.schemas.research_seeds import ResearchSeed, ResearchSeedReport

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
        if self.raw.get("policy_id") != "full-research-recommendation-v1":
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
            else ObjectStore(store.path.parent / "objects" / "sha256")
            if store is not None
            else None
        )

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
        risk_profile_raw = str(payload.get("risk_profile", defaults["risk_profile"])).upper()
        if risk_profile_raw not in {"LOW", "MEDIUM", "HIGH"}:
            raise ValueError("portfolio risk profile must be LOW, MEDIUM or HIGH")
        risk_profile = cast(Literal["LOW", "MEDIUM", "HIGH"], risk_profile_raw)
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
        contract = FullResearchRequestContract(
            request_id=request.request_id,
            as_of_timestamp=request.analysis_as_of,
            raw_text_hash=content_hash(request.raw_text),
            account_id=request.account_id,
            portfolio_assumptions=assumptions,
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
        if (
            request.parent_request_id is None
            or self.state is None
            or self.objects is None
            or not self.state.path.is_file()
        ):
            return None
        record = self.state.artifact_record(
            f"FullResearchRequestContract:{content_hash(request.parent_request_id)}"
        )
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
        if not seeds or contract.decision_context == "EXISTING_HOLDING":
            return set()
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
        excluded: set[str] = set()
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
            if minimum * price * (1 + slippage_rate) + fee > cap:
                excluded.add(seed.seed_id)
        return excluded

    def build_portfolio(
        self,
        contract: FullResearchRequestContract,
        candidates: Sequence[CandidateRankingEntry],
        valuations: Sequence[RecommendationValuationSnapshot],
        *,
        security_markets: Mapping[str, Market] | None = None,
        asset_risks: Mapping[str, PortfolioAssetRisk] | None = None,
        pairwise_correlations: Mapping[str, Decimal] | None = None,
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
        positions, industry_weights, remaining_capital, exclusions = self._build_positions(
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
        )
        factor_exposures = self._portfolio_factor_exposures(positions, eligible)
        violations = self._portfolio_constraint_violations(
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
        cash = capital * (1 - max_total) + remaining_capital
        objective = objective_projection(contract.portfolio_assumptions, positions, valuation_by_id)
        return PortfolioConstructionSnapshot(
            capital=capital,
            **objective,
            positions=positions,
            cash=cash,
            allocation_exclusions=exclusions,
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
    ) -> tuple[tuple[PortfolioPositionPlan, ...], dict[str, Decimal], Decimal, dict[str, str]]:
        if not 0 < kelly_fraction <= 1:
            raise ValueError("Kelly fraction must be in (0, 1]")
        exclusions: dict[str, str] = {}
        positions: dict[str, PortfolioPositionPlan] = {}
        industry_weights: defaultdict[str, Decimal] = defaultdict(lambda: Decimal("0"))
        remaining_capital = investable_capital
        planned_count = min(len(eligible), requested_count or len(eligible))
        for index, candidate in enumerate((*eligible, *eligible)):
            instrument = candidate.instrument_id
            previous = positions.get(instrument)
            refill = index >= len(eligible)
            if (previous is None and requested_count is not None
                    and len(positions) >= requested_count):
                continue
            if (refill and previous is None
                    and exclusions.get(instrument) != "NET_EDGE_BELOW_TICKET_COST"):
                continue
            previous_cost = previous.target_amount if previous else Decimal(0)
            available = remaining_capital + previous_cost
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
            industry_room = max(
                Decimal("0"),
                max_industry - industry_weights[candidate.industry_id] + previous_cost / capital,
            )
            timing_multiplier = entry_quality_multipliers.get(
                candidate.entry_quality_state.value
                if candidate.entry_quality_state is not None
                else "",
                Decimal("1"),
            )
            try:
                identity = normalized_instrument(instrument)
                if ":" not in identity and instrument in security_markets:
                    identity = f"{security_markets[instrument].value}:{instrument}"
                market, symbol = identity.split(":")
                unit = rules.stock_unit(Market(market), symbol, as_of)
            except (ValueError, PolicyError):
                exclusions[instrument] = "DECLARATION_RULE_UNAVAILABLE"
                continue
            minimum, step = research_buy_units(unit)
            fee_schedule = (
                fees if Market(market) in fees.applicable_markets
                and fees.effective_from <= as_of.date() else None
            )
            price = valuation.current_price
            minimum_cost = minimum * price * (1 + slippage_rate) + staged_buy_fee(
                minimum, price, minimum, step, transaction_cost_rate, fee_schedule
            )
            slots = 1 if refill else min(planned_count - len(positions), len(eligible) - index)
            diversified_amount = max(minimum_cost, available / slots)
            budget = min(
                available, max_single * capital, industry_room * capital, diversified_amount,
            )
            risk_weight = budget / capital
            risk = asset_risks.get(instrument)
            vol = rho = None
            risk_multiplier = Decimal(1)
            if risk is not None and risk.market.value == market and risk.company_id == symbol:
                vol = Decimal(str(risk.annualized_volatility))
                rho = Decimal(str(risk.max_abs_pair_correlation))
                # Retain the legacy risk measure as a diagnostic.
                risk_multiplier = 1 / (1 + vol * (1 + rho))
            purchase = size_scenario_purchase(
                scenarios=None if qualitative else valuation.scenarios,
                price=price, minimum=minimum, step=step,
                maximum=unit.maximum_order_quantity, cash=budget,
                fee_rate=transaction_cost_rate,
                slippage_rate=slippage_rate, schedule=fee_schedule,
            )
            if purchase is None:
                exclusions[instrument] = "RISK_BUDGET_BELOW_ONE_LOT"
                continue
            shares, transaction_cost, cost_rate, kelly, planned_amount = purchase
            notional = price * shares
            slippage = notional * slippage_rate
            if edge is not None and edge * notional <= transaction_cost + slippage:
                exclusions[instrument] = "NET_EDGE_BELOW_TICKET_COST"
                continue
            exclusions.pop(instrument, None)
            total_amount = notional + transaction_cost + slippage
            actual_weight = total_amount / capital
            positions[instrument] = PortfolioPositionPlan(
                instrument_id=candidate.instrument_id,
                industry_id=candidate.industry_id,
                target_weight=actual_weight,
                target_amount=total_amount,
                reference_price=valuation.current_price,
                target_shares=shares,
                lot_size=unit.buy_lot_size,
                declaration_rule=unit,
                estimated_cost=transaction_cost,
                estimated_slippage=slippage,
                sizing=ScenarioSizingAudit(
                    allocation_mode="FULL_INVESTMENT", scenario_kelly_weight=kelly,
                    kelly_fraction=None if qualitative else kelly_fraction,
                    allocation_basis="EQUAL_BUDGET_QUALIFIED_CANDIDATES" if qualitative else None,
                    modeled_entry_cost_rate=cost_rate,
                    risk_budget_weight=risk_weight, entry_multiplier=timing_multiplier,
                    risk_multiplier=risk_multiplier, annualized_volatility=vol,
                    max_abs_pair_correlation=rho,
                    budget_before_rounding=planned_amount, research_lot=step, created_at=as_of,
                ),
            )
            remaining_capital -= total_amount - previous_cost
            industry_weights[candidate.industry_id] += actual_weight - (
                previous.target_weight if previous else Decimal(0)
            )
        return tuple(positions.values()), dict(industry_weights), remaining_capital, exclusions

    @staticmethod
    def _portfolio_factor_exposures(
        positions: tuple[PortfolioPositionPlan, ...],
        eligible: tuple[CandidateRankingEntry, ...],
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
                exposure += position.target_weight * Decimal(str(value))
            exposures[name.upper()] = exposure
        return exposures

    @staticmethod
    def _portfolio_constraint_violations(
        *,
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
        if any(position.target_weight > max_single for position in positions):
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
                dominant[exposure] += position.target_weight
        violations.update(
            f"DOMINANT_FACTOR_CONCENTRATION:{exposure}"
            for exposure, weight in dominant.items()
            if weight > max_factor
        )
        violations.update(
            f"PAIRWISE_CORRELATION:{pair}"
            for pair, value in pairwise_correlations.items()
            if Decimal(str(value)) > max_corr
        )
        return violations

    def audit_portfolio_risk(
        self,
        portfolio: PortfolioConstructionSnapshot,
        *,
        portfolio_beta: Decimal,
        expected_volatility: Decimal,
        expected_shortfall: Decimal,
        max_drawdown_proxy: Decimal,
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
        if not provisional.portfolio.positions:
            self._verify_full_investment_allocation(provisional, require_current=True)
        canonical_body = provisional.model_dump(exclude={"receipt_id", "receipt_hash"})
        digest = content_hash(canonical_body)
        receipt = RecommendationResearchReceipt.model_validate(
            {
                **provisional.model_dump(),
                "receipt_id": f"RecommendationResearchReceipt:{digest}",
                "receipt_hash": digest,
            }
        )
        self.verify_receipt(receipt)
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

    def verify_receipt(self, receipt: RecommendationResearchReceipt) -> dict[str, Any]:
        receipt = RecommendationResearchReceipt.model_validate(receipt.model_dump())
        self._verify_receipt_identity(receipt)
        self._verify_receipt_dag_lineage(receipt)
        self._verify_receipt_valuations(receipt)
        self._verify_receipt_portfolio(receipt)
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

    def _verify_receipt_portfolio(self, receipt: RecommendationResearchReceipt) -> None:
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
        self._verify_full_investment_allocation(receipt)

    def _allocation_markets(self, receipt: RecommendationResearchReceipt) -> dict[str, Market]:
        markets: dict[str, Market] = {}
        unresolved: dict[str, str] = {}
        for candidate in receipt.candidate_rankings:
            if not candidate.eligible:
                continue
            identity = normalized_instrument(candidate.instrument_id)
            if ":" in identity:
                markets[candidate.instrument_id] = Market(identity.split(":", 1)[0])
            else:
                unresolved[candidate.instrument_id] = identity
        if unresolved:
            if self.state is None or self.objects is None:
                raise ValueError("bare allocation symbols require frozen seed market lineage")
            symbols = set(unresolved.values())
            by_symbol: dict[str, Market] = {}
            for report in load_frozen_seed_reports(self.state, self.objects, receipt):
                for seed in report.seeds:
                    if seed.company_id not in symbols:
                        continue
                    if seed.company_id in by_symbol and by_symbol[seed.company_id] != seed.market:
                        raise ValueError("frozen seed markets conflict for an allocation candidate")
                    by_symbol[seed.company_id] = seed.market
            if symbols - by_symbol.keys():
                raise ValueError("bare allocation symbols require frozen seed market lineage")
            markets.update({key: by_symbol[symbol] for key, symbol in unresolved.items()})
        for position in receipt.portfolio.positions:
            if position.declaration_rule is not None and markets.get(position.instrument_id) != (
                Market(position.declaration_rule.instrument_id.split(":", 1)[0])
            ):
                raise ValueError("portfolio declaration differs from its frozen candidate market")
        return markets

    def _verify_full_investment_allocation(
        self, receipt: RecommendationResearchReceipt, *, require_current: bool = False,
    ) -> None:
        positions = receipt.portfolio.positions
        audited = tuple(p for p in positions if p.sizing
                        and p.sizing.allocation_mode == "FULL_INVESTMENT")
        if not audited and not require_current:
            return
        if len(audited) != len(positions):
            raise ValueError("full-investment allocation cannot mix allocation modes")
        rebuilt = self.build_portfolio(
            receipt.request_contract, receipt.candidate_rankings, receipt.valuations,
            security_markets=self._allocation_markets(receipt),
        )
        fields = {"instrument_id", "target_shares", "target_amount", "estimated_cost",
                  "estimated_slippage", "reference_price"}
        expected = [(p.model_dump(include=fields), p.sizing.budget_before_rounding)
                    for p in rebuilt.positions if p.sizing is not None]
        actual = [(p.model_dump(include=fields), p.sizing.budget_before_rounding)
                  for p in positions if p.sizing is not None]
        if expected != actual or rebuilt.cash != receipt.portfolio.cash:
            raise ValueError("full-investment allocation differs from the frozen request inputs")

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
