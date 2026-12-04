"""Machine-verifiable breadth fulfillment for broad current recommendation requests."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING

from astock.core.artifact_reading import ArtifactReadError, decode_registered_artifact
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.models import (
    CapabilityCoverageReceipt,
    CapabilityRunStatus,
    InvestorRequestEnvelope,
    StrictModel,
    recommendation_quantity_targets,
)
from astock.schemas.full_research import RecommendationResearchReceipt
from astock.schemas.research_seeds import ResearchSeedReport

if TYPE_CHECKING:
    from astock.portfolio.selection import SelectionAsset


class RecommendationFulfillmentState(StrEnum):
    SATISFIED = "SATISFIED"
    WAITING_RESEARCH = "WAITING_RESEARCH"
    REFRESH_CURRENT_RESEARCH = "REFRESH_CURRENT_RESEARCH"
    RECOVER_FORMAL_UNIVERSE = "RECOVER_FORMAL_UNIVERSE"
    EXPAND_EXISTING_SEEDS = "EXPAND_EXISTING_SEEDS"
    GENERATE_NEXT_SEED_BATCH = "GENERATE_NEXT_SEED_BATCH"


class RecommendationFulfillmentAssessment(StrictModel):
    request_id: str
    minimum_actionable_count: int
    target_actionable_count: int
    actionable_instruments: tuple[str, ...] = ()
    immediate_actionable_instruments: tuple[str, ...] = ()
    near_term_conditional_instruments: tuple[str, ...] = ()
    research_allocation_instruments: tuple[str, ...] = ()
    researched_instruments: tuple[str, ...] = ()
    watch_instruments: tuple[str, ...] = ()
    direct_seed_report_ids: tuple[str, ...] = ()
    formal_full_market_coverage: bool | None = None
    next_candidate_ids: tuple[str, ...] = ()
    next_seed_exclusions: tuple[str, ...] = ()
    state: RecommendationFulfillmentState
    satisfied: bool
    next_action: str


_SUCCESS = {CapabilityRunStatus.COMPLETED, CapabilityRunStatus.REUSED}


def _company_id(value: str) -> str:
    """Return a six-digit company id from an explicit or bare equity identity."""
    if ":" in value:
        market, symbol = value.split(":", 1)
    elif "." in value:
        symbol, market = value.rsplit(".", 1)
    else:
        market, symbol = None, value
    if market is not None and market not in {"XSHG", "XSHE", "BJSE"}:
        raise ValueError("recommendation identity is not an A-share equity")
    if len(symbol) != 6 or not symbol.isdigit():
        raise ValueError("recommendation company id must be six digits")
    return symbol


def _seed_pages_exhausted(reports: tuple[ResearchSeedReport, ...]) -> bool:
    """An exhausted cursor must cover every earlier page of the same supply."""
    if len(reports) <= 1:
        return bool(reports and reports[0].remaining_market_candidate_count == 0)
    scopes: dict[str, list[ResearchSeedReport]] = {}
    for report in reports:
        scope = report.screening_scope_hash or report.report_id
        scopes.setdefault(scope, []).append(report)
    for pages in scopes.values():
        covered = [
            set(page.excluded_company_ids) | {s.company_id for s in page.seeds} for page in pages
        ]
        visited = set().union(*covered)
        if any(
            page.remaining_market_candidate_count is None
            or page.remaining_market_candidate_count > len(visited - members)
            for page, members in zip(pages, covered, strict=True)
        ):
            return False
        if not any(
            page.remaining_market_candidate_count == 0 and members == visited
            for page, members in zip(pages, covered, strict=True)
        ):
            return False
    return True


def _scope_matches(
    request: InvestorRequestEnvelope,
    receipt: RecommendationResearchReceipt,
    reports: tuple[ResearchSeedReport, ...],
) -> bool:
    """Use the same security identity contract as scoped domain verification."""
    from astock.investor_orchestration.domain_contracts import _seed_identity

    markets: dict[str, set[str]] = {}
    for report in reports:
        for seed in report.seeds:
            markets.setdefault(seed.company_id, set()).add(seed.market.value)
    try:
        expected = {_seed_identity(item, markets) for item in request.entity_ids}
        actual = {_seed_identity(item, markets) for item in receipt.candidate_universe}
        ranked = {
            _seed_identity(item.instrument_id, markets) for item in receipt.candidate_rankings
        }
        funded = {
            _seed_identity(item.instrument_id, markets) for item in receipt.portfolio.positions
        }
    except ValueError:
        return False
    return (
        len(expected) == len(request.entity_ids)
        and len(actual) == len(receipt.candidate_universe) and actual == expected
        and len(ranked) == len(receipt.candidate_rankings) and ranked == expected
        and funded <= expected
    )


class RecommendationFulfillmentService:
    """Inspect exact same-request sealed outputs; never create recommendation authority."""

    def __init__(self, state: StateStore, objects: ObjectStore) -> None:
        self.state = state
        self.objects = objects

    def assess(
        self,
        request: InvestorRequestEnvelope,
        coverage: CapabilityCoverageReceipt,
        *,
        next_batch_limit: int = 12,
        at: datetime | None = None,
    ) -> RecommendationFulfillmentAssessment | None:
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        coverage = CapabilityCoverageReceipt.model_validate(coverage.model_dump())
        targets = self._targets(request)
        if targets is None:
            return None
        if not 1 <= next_batch_limit <= 32:
            raise ValueError("next recommendation batch limit must be between 1 and 32")
        minimum, target = targets
        base = {
            "request_id": request.request_id,
            "minimum_actionable_count": minimum,
            "target_actionable_count": target,
        }
        gate = next(
            (
                record
                for record in coverage.records
                if record.capability_id == "FULL_RESEARCH_GATE" and record.status in _SUCCESS
            ),
            None,
        )
        if gate is None or len(gate.artifact_ids) != 1:
            return RecommendationFulfillmentAssessment(
                **base,
                state=RecommendationFulfillmentState.WAITING_RESEARCH,
                satisfied=False,
                next_action="COMPLETE_FULL_RESEARCH_GATE",
            )
        try:
            receipt = self._receipt(gate.artifact_ids[0], request.request_id)
        except ArtifactReadError:
            return RecommendationFulfillmentAssessment(
                **base,
                state=RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH,
                satisfied=False,
                next_action="REBUILD_CURRENT_RECOMMENDATION_RECEIPT",
            )
        from astock.investor_orchestration.full_research import (
            FullResearchRecommendationService,
            equity_allocation_limits,
        )
        from astock.investor_orchestration.store import InvestorOrchestrationStore

        mandate = FullResearchRecommendationService(
            InvestorOrchestrationStore(self.state.path) if self.state is not None else None,
            objects=self.objects,
        )
        try:
            contract_matches = mandate.matches_request_contract(request, receipt.request_contract)
            assets = (
                mandate._verify_full_investment_allocation(receipt, require_current=True)
                if contract_matches and receipt.portfolio.allocation_audit else None
            )
        except (ValueError, TypeError, KeyError, ArithmeticError):
            contract_matches = False
            assets = None
        if not contract_matches:
            return RecommendationFulfillmentAssessment(
                **base, state=RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH,
                satisfied=False, next_action="REBUILD_CURRENT_RECOMMENDATION_RECEIPT",
            )
        immediate, conditional = self._actionability(receipt, at=at or datetime.now(UTC))
        from astock.investor_orchestration.domain_contracts import is_current_allocation_research

        research_allocations = (
            self._research_allocations(receipt) if is_current_allocation_research(request) else ()
        )
        # A sealed current research allocation can finish after market close.
        # Execution permissions remain separately reported as immediate or conditional.
        actionable = research_allocations if is_current_allocation_research(request) else immediate
        _, _, total_cap = equity_allocation_limits(
            receipt.request_contract.portfolio_assumptions.user_constraints,
            Decimal("1"), Decimal("1"), Decimal("1"),
        )
        investable_cash = max(
            Decimal("0"),
            receipt.portfolio.cash - receipt.portfolio.capital * (Decimal("1") - total_cap),
        )
        unused_slots = not target or (minimum < target and len(actionable) < target)
        researched = tuple(sorted(receipt.candidate_universe))
        researched_company_ids = {_company_id(value) for value in researched}
        watch = tuple(
            sorted(
                item.instrument_id
                for item in receipt.candidate_rankings
                if not item.eligible and "COMMITTEE_WATCH" in item.rejection_reasons
            )
        )
        try:
            seed_reports = self._seed_reports(receipt)
        except ArtifactReadError:
            return RecommendationFulfillmentAssessment(
                **base,
                state=RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH,
                satisfied=False,
                next_action="REBUILD_CURRENT_RECOMMENDATION_RECEIPT",
            )
        report_ids = tuple(report.report_id for report in seed_reports)
        universe_formal = (
            all(report.formal_full_market_coverage_allowed for report in seed_reports)
            if seed_reports
            else None
        )
        scoped = bool(request.entity_ids and is_current_allocation_research(request))
        if scoped and not _scope_matches(request, receipt, seed_reports):
            return RecommendationFulfillmentAssessment(
                **base, state=RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH,
                satisfied=False, next_action="REBUILD_CURRENT_RECOMMENDATION_RECEIPT",
            )
        remaining = [
            seed for report in seed_reports for seed in report.seeds
            if not scoped and seed.company_id not in researched_company_ids
        ]
        affordability = mandate.priced_seed_affordability(
            receipt.request_contract, remaining,
            available_cash=investable_cash if actionable and unused_slots else None,
        )
        excluded = {key for key, affordable in affordability.items() if not affordable}
        remaining = [seed for seed in remaining if seed.seed_id not in excluded]
        ranked_seeds = sorted(
            remaining, key=lambda item: (-item.research_priority_score, item.company_id)
        )
        priced_out = {
            seed.company_id for report in seed_reports for seed in report.seeds
            if excluded and seed.seed_id in excluded
        }
        settled = researched_company_ids | priced_out
        prior_unresolved = sorted({
            code for report in seed_reports for code in report.excluded_company_ids
            if not scoped and code not in settled
        })
        next_candidates = tuple(dict.fromkeys([
            *(seed.company_id for seed in ranked_seeds), *prior_unresolved,
        ]))[:next_batch_limit]
        exclusions = tuple(
            sorted(
                {
                    *researched_company_ids,
                    *(code for report in seed_reports for code in report.excluded_company_ids),
                    *(
                        seed.company_id
                        for report in seed_reports
                        for seed in report.seeds
                    ),
                }
            )
        )
        missing_research = any(
            any(marker in reason for marker in ("INCOMPLETE", "UNAVAILABLE", "MISSING"))
            for candidate in receipt.candidate_rankings for reason in candidate.rejection_reasons
        )
        more_pages = not scoped and not _seed_pages_exhausted(seed_reports)
        screening_complete = bool(seed_reports) and all(
            report.screening_denominator_complete for report in seed_reports
        )
        independent_work = bool(next_candidates) or more_pages
        formal = receipt.publication.formal_recommendation_allowed
        if (scoped and missing_research) or (not formal and not (
            missing_research and independent_work
        )) or (
            missing_research and not independent_work and screening_complete
            and (not actionable or (unused_slots and investable_cash > 0))
        ):
            return RecommendationFulfillmentAssessment(
                **base, state=RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH,
                satisfied=False, next_action="REBUILD_CURRENT_RECOMMENDATION_RECEIPT",
            )
        supplied = bool(actionable) and len(actionable) >= minimum
        deployed = self._fully_deployed(receipt, actionable, investable_cash, assets) and not (
            assets is not None and any(affordability.values())
        )
        if supplied and unused_slots and investable_cash > 0 and not deployed:
            supplied = not next_candidates and not more_pages and screening_complete
        exhausted = not independent_work and screening_complete and (
            scoped or all(set(report.excluded_company_ids) <= settled for report in seed_reports)
        )
        if formal and universe_formal is True and screening_complete and (supplied or exhausted):
            return RecommendationFulfillmentAssessment(
                **base,
                actionable_instruments=immediate,
                immediate_actionable_instruments=immediate,
                near_term_conditional_instruments=conditional,
                research_allocation_instruments=research_allocations,
                researched_instruments=researched,
                watch_instruments=watch,
                direct_seed_report_ids=report_ids,
                formal_full_market_coverage=universe_formal,
                next_candidate_ids=next_candidates,
                next_seed_exclusions=exclusions,
                state=RecommendationFulfillmentState.SATISFIED,
                satisfied=True,
                next_action=(
                    "PUBLISH_AVAILABLE_SUPPLY_AND_CASH" if not supplied
                    else "PUBLISH_VERIFIED_RECOMMENDATION"
                ),
            )
        if universe_formal is not True or (
            not next_candidates and not screening_complete
        ):
            state = RecommendationFulfillmentState.RECOVER_FORMAL_UNIVERSE
            action = "RECOVER_OFFICIAL_UNIVERSE_AND_REGENERATE_SEEDS"
        elif next_candidates:
            state = RecommendationFulfillmentState.EXPAND_EXISTING_SEEDS
            action = "DEEP_RESEARCH_NEXT_CANDIDATE_BATCH"
        else:
            state = RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH
            action = "GENERATE_NEXT_SEED_BATCH_WITH_EXCLUSIONS"
        return RecommendationFulfillmentAssessment(
            **base,
            actionable_instruments=immediate,
            immediate_actionable_instruments=immediate,
            near_term_conditional_instruments=conditional,
            research_allocation_instruments=research_allocations,
            researched_instruments=researched,
            watch_instruments=watch,
            direct_seed_report_ids=report_ids,
            formal_full_market_coverage=universe_formal,
            next_candidate_ids=next_candidates,
            next_seed_exclusions=exclusions,
            state=state,
            satisfied=False,
            next_action=action,
        )

    @staticmethod
    def _fully_deployed(
        receipt: RecommendationResearchReceipt, actionable: tuple[str, ...],
        investable_cash: Decimal, assets: tuple[SelectionAsset, ...] | None,
    ) -> bool:
        funded = {position.instrument_id: position for position in receipt.portfolio.positions}
        if not funded or set(actionable) != set(funded):
            return False
        if assets is None:
            return all(
                p.sizing is not None and p.sizing.allocation_mode == "FULL_INVESTMENT"
                for p in funded.values()
            ) and any(
                p.sizing is not None
                and p.sizing.budget_before_rounding >= p.target_amount + investable_cash
                for p in funded.values()
            )
        # A constrained maximal basket can still leave room for a newly researched name.
        # Isolate cash affordability from exposure caps using the verified declaration/fee inputs.
        audit = receipt.portfolio.allocation_audit
        fee = Decimal(str(audit["cost_rate"]))
        slip = Decimal(str(audit["slippage_rate"]))
        for asset in assets:
            position = funded.get(asset.instrument_id)
            shares = position.target_shares if position else 0
            spent = position.target_amount if position else Decimal(0)
            increased = asset.next_quantity(shares)
            if sum(asset.cost(increased, fee, slip)) - spent <= investable_cash:
                return False
        return True

    @staticmethod
    def _targets(request: InvestorRequestEnvelope) -> tuple[int, int] | None:
        if (request.normalized_intent.value != "FULL_RESEARCH_RECOMMENDATION"
                or request.metadata.get("full_research_holding_context")):
            return None
        count = request.requested_stock_count()
        if count is not None:
            minimum = request.metadata.get("recommendation_minimum_actionable")
            target = request.metadata.get("recommendation_target_actionable")
            if type(minimum) is int and type(target) is int and 0 <= minimum <= target == count:
                return minimum, target
            return count, count
        parsed = recommendation_quantity_targets(request.raw_text)
        return parsed if parsed is not None or request.entity_ids else (0, 0)

    def _receipt(self, artifact_id: str, request_id: str) -> RecommendationResearchReceipt:
        record = self.state.artifact_record(artifact_id)
        if record is None or record["type"] != "RecommendationResearchReceipt":
            raise ArtifactReadError(
                "RECOMMENDATION_RECEIPT_UNAVAILABLE",
                artifact_type="RecommendationResearchReceipt",
            )
        receipt = decode_registered_artifact(
            self.objects.get_bytes(str(record["object_hash"])),
            RecommendationResearchReceipt,
            registry_schema_version=str(record["schema_version"]),
        )
        if receipt.request_id != request_id:
            raise ValueError("recommendation fulfillment cannot reuse another request")
        return receipt

    @staticmethod
    def _research_allocations(receipt: RecommendationResearchReceipt) -> tuple[str, ...]:
        if (not receipt.publication.formal_recommendation_allowed
                or not receipt.request_contract.current_recommendation
                or receipt.request_contract.decision_context != "NEW_ALLOCATION"):
            return ()
        eligible = {item.instrument_id for item in receipt.candidate_rankings if item.eligible}
        return tuple(sorted(
            position.instrument_id for position in receipt.portfolio.positions
            if position.instrument_id in eligible
            and position.target_weight > 0 and position.target_shares > 0
            and position.target_amount > 0
        ))

    @staticmethod
    def _actionability(
        receipt: RecommendationResearchReceipt, *, at: datetime | None = None,
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if not receipt.publication.formal_recommendation_allowed:
            return (), ()
        execution = {item.instrument_id: item for item in receipt.execution_plans}
        instant_allowed = receipt.instant_trade_parameters_allowed_at(
            at or receipt.source_snapshot.captured_at,
        )
        immediate: list[str] = []
        conditional: list[str] = []
        for position in receipt.portfolio.positions:
            plan = execution.get(position.instrument_id)
            if (
                position.target_weight <= 0
                or position.target_shares <= 0
                or plan is None
            ):
                continue
            buy_low = plan.buy_range_low
            buy_high = plan.buy_range_high
            maximum_price = plan.maximum_acceptable_price
            current_entry = (
                instant_allowed
                and (plan.initial_shares is not None and plan.initial_shares > 0)
                and buy_low is not None and buy_high is not None and maximum_price is not None
                and buy_low <= plan.reference_price <= buy_high
                and plan.reference_price <= maximum_price
            )
            if current_entry:
                immediate.append(position.instrument_id)
            else:
                conditional.append(position.instrument_id)
        return tuple(sorted(immediate)), tuple(sorted(conditional))

    @classmethod
    def _actionable(cls, receipt: RecommendationResearchReceipt) -> tuple[str, ...]:
        immediate, _conditional = cls._actionability(receipt)
        return immediate

    def _seed_reports(
        self, receipt: RecommendationResearchReceipt
    ) -> tuple[ResearchSeedReport, ...]:
        from astock.investor_orchestration.full_research import load_frozen_seed_reports

        return load_frozen_seed_reports(self.state, self.objects, receipt)


__all__ = [
    "RecommendationFulfillmentAssessment",
    "RecommendationFulfillmentService",
    "RecommendationFulfillmentState",
]
