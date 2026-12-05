from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

from astock.investor_orchestration.answer_projection import VerifiedAnswerProjector
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.models import (
    InvestorRequestEnvelope,
    RequestIntent,
    SideEffectClass,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.utils import canonical_json, content_hash
from astock.schemas.full_research import (
    CandidateDecisionNarrative,
    CandidateRankingEntry,
    ChallengerAssessment,
    CompanyFundamentalSnapshot,
    EventEvidenceClass,
    EvidenceConflict,
    FactorSnapshot,
    FinancialQualityAssessment,
    FullResearchNode,
    FullResearchNodeStatus,
    GovernanceAssessment,
    HoldingDecisionSnapshot,
    IndustryResearchOutcome,
    MacroResearchOutcome,
    NewsEvent,
    NewsEventCoverage,
    NewsEventResearchPack,
    PortfolioPositionPlan,
    RecommendationResearchReceipt,
    RecommendationValuationSnapshot,
    SourceAuthority,
    SourceFamily,
    SourceLineageEntry,
    ValuationScenario,
)
from astock.schemas.market import Market
from astock.schemas.research_seeds import (
    ResearchSeed,
    ResearchSeedOrigin,
    ResearchSeedReport,
    ResearchSeedStatus,
)

NOW = datetime(2026, 9, 11, 1, 0, tzinfo=UTC)


def test_receipt_canonical_json_preserves_date_datetime_and_decimal_bytes() -> None:
    body = {"effective_from": date(2026, 7, 6), "as_of": NOW, "factor": Decimal("1E+2")}
    assert canonical_json(body).encode("utf-8") == (
        b'{"as_of":"2026-09-11T01:00:00+00:00","effective_from":"2026-07-06","factor":"1E+2"}'
    )


def _request(
    text: str,
    *,
    intent: RequestIntent | str = RequestIntent.RESEARCH,
    side_effect: SideEffectClass = SideEffectClass.READ,
    request_id: str = "full-research-test",
) -> InvestorRequestEnvelope:
    return InvestorRequestEnvelope.model_validate(
        {
            "request_id": request_id,
            "question_time": NOW,
            "user_timezone": "Asia/Shanghai",
            "raw_text": text,
            "normalized_intent": intent,
            "side_effect": side_effect,
            "idempotency_key": f"idem:{request_id}",
        }
    )


def _macro() -> MacroResearchOutcome:
    return MacroResearchOutcome(
        macro_regime="温和增长",
        liquidity_regime="中性偏松",
        risk_appetite="中性",
        policy_bias="结构性支持",
        dimensions={
            "domestic_growth": "温和增长",
            "inflation": "低位",
            "credit": "稳定",
            "liquidity": "中性偏松",
            "interest_rates": "低位",
            "foreign_exchange": "双向波动",
            "fiscal_policy": "积极",
            "industrial_policy": "结构性支持",
            "real_estate": "修复中",
            "exports": "韧性",
            "global_risk_assets": "中性",
        },
        macro_sector_implications=("盈利质量优先",),
        macro_risk_events=("外部风险资产波动",),
        evidence_ids=("evidence-macro",),
        created_at=NOW,
    )


def _industry(industry_id: str = "IND-1") -> IndustryResearchOutcome:
    return IndustryResearchOutcome(
        industry_id=industry_id,
        industry_score=Decimal("70"),
        cycle_phase="MID_CYCLE",
        competitive_intensity="MEDIUM",
        dimensions={
            "demand": "stable",
            "supply_capacity": "balanced",
            "inventory": "normal",
            "pricing": "stable",
            "capital_expenditure": "disciplined",
            "competition": "medium",
            "policy": "neutral",
            "technology": "incremental",
            "cycle_position": "mid",
            "value_chain_bargaining_power": "balanced",
            "valuation_percentile": Decimal("0.45"),
        },
        industry_catalysts=("需求改善",),
        industry_risks=("价格竞争",),
        peer_set=("600101", "600102", "600103", "600104", "600105"),
        evidence_ids=("evidence-industry",),
        created_at=NOW,
    )


def _fundamental(code: str) -> CompanyFundamentalSnapshot:
    return CompanyFundamentalSnapshot(
        instrument_id=code,
        available_complete_years=6,
        analyzed_complete_years=5,
        available_quarters=16,
        analyzed_quarters=12,
        ttm_reconstructed=True,
        metrics={
            "revenue": Decimal("100"),
            "parent_net_profit": Decimal("12"),
            "adjusted_net_profit": Decimal("11"),
            "gross_margin": Decimal("0.35"),
            "operating_margin": Decimal("0.18"),
            "roe": Decimal("0.16"),
            "roic": Decimal("0.14"),
            "operating_cash_flow": Decimal("15"),
            "free_cash_flow": Decimal("9"),
            "capital_expenditure": Decimal("6"),
            "receivables": Decimal("8"),
            "inventory": Decimal("7"),
            "contract_liabilities": Decimal("4"),
            "net_debt": Decimal("-2"),
            "financing_cost": Decimal("0.03"),
            "shares_outstanding": Decimal("10"),
            "dividends": Decimal("3"),
            "buybacks": Decimal("1"),
            "earnings_revision": Decimal("0.02"),
        },
        growth_decomposition={
            "price": Decimal("0.02"),
            "volume": Decimal("0.05"),
            "consolidation": Decimal("0"),
            "foreign_exchange": Decimal("0"),
            "non_recurring": Decimal("0"),
            "subsidy": Decimal("0"),
            "asset_disposal": Decimal("0"),
            "fair_value_change": Decimal("0"),
            "core_business": Decimal("0.07"),
        },
        source_artifact_ids=("artifact-1",),
        source_object_hashes=("1" * 64,),
        created_at=NOW,
    )


def _financial(code: str, *, veto: bool = False) -> FinancialQualityAssessment:
    checks: dict[str, bool | str | Decimal] = {
        "audit_opinion": "STANDARD_UNQUALIFIED",
        "non_standard_opinion": False,
        "revenue_cashflow_divergence": False,
        "receivables_anomaly": False,
        "inventory_anomaly": False,
        "gross_margin_anomaly": False,
        "capitalized_r_and_d": False,
        "goodwill_impairment": False,
        "asset_disposal": False,
        "government_subsidy": False,
        "related_party_transactions": False,
        "controlling_shareholder_fund_occupation": False,
        "share_pledge": False,
        "guarantees": False,
        "short_debt_long_investment": False,
        "cash_and_interest_bearing_debt": False,
        "non_recurring_items": False,
        "minority_interest": False,
        "cash_conversion_quality": "GOOD",
    }
    return FinancialQualityAssessment(
        instrument_id=code,
        accounting_quality_score=Decimal("85" if not veto else "20"),
        checks=checks,
        red_flags=("AUDIT_CRITICAL",) if veto else (),
        critical_veto=veto,
        critical_veto_reasons=("AUDIT_CRITICAL",) if veto else (),
        audit_opinion="STANDARD_UNQUALIFIED" if not veto else "ADVERSE",
        cash_conversion_quality="GOOD" if not veto else "POOR",
        evidence_ids=("evidence-financial",),
        created_at=NOW,
    )


def _governance(code: str, *, veto: bool = False) -> GovernanceAssessment:
    checks: dict[str, bool | str | Decimal] = {
        "controlling_shareholder": "KNOWN",
        "actual_controller": "KNOWN",
        "management_stability": "STABLE",
        "regulatory_penalties": False,
        "formal_investigations": veto,
        "director_executive_changes": False,
        "insider_reductions": False,
        "share_pledges": False,
        "related_party_transactions": False,
        "fund_occupation": False,
        "illegal_guarantees": False,
        "auditor_changes": False,
        "material_litigation": False,
    }
    return GovernanceAssessment(
        instrument_id=code,
        governance_score=Decimal("80" if not veto else "15"),
        checks=checks,
        red_flags=("FORMAL_INVESTIGATION",) if veto else (),
        critical_veto=veto,
        critical_veto_reasons=("FORMAL_INVESTIGATION",) if veto else (),
        controller="controller",
        management_stability="STABLE",
        evidence_ids=("evidence-governance",),
        created_at=NOW,
    )


def _factor(code: str, *, dominant: tuple[str, ...] = ()) -> FactorSnapshot:
    return FactorSnapshot(
        instrument_id=code,
        value=Decimal("0.3"),
        quality=Decimal("0.7"),
        growth=Decimal("0.4"),
        momentum=Decimal("0.2"),
        low_volatility=Decimal("0.4"),
        liquidity=Decimal("0.8"),
        size=Decimal("0.5"),
        earnings_revision=Decimal("0.3"),
        profitability=Decimal("0.7"),
        crowding=Decimal("0.2"),
        dominant_exposures=dominant,
        created_at=NOW,
    )


def _valuation(
    code: str, *, current_price: Decimal = Decimal("10")
) -> RecommendationValuationSnapshot:
    scenarios = (
        ValuationScenario(
            scenario="BEAR",
            per_share_value=Decimal("8"),
            probability=Decimal("0.25"),
            expected_return=Decimal("-0.2"),
            created_at=NOW,
        ),
        ValuationScenario(
            scenario="BASE",
            per_share_value=Decimal("14"),
            probability=Decimal("0.50"),
            expected_return=Decimal("0.4"),
            created_at=NOW,
        ),
        ValuationScenario(
            scenario="BULL",
            per_share_value=Decimal("18"),
            probability=Decimal("0.25"),
            expected_return=Decimal("0.8"),
            created_at=NOW,
        ),
    )
    return RecommendationValuationSnapshot(
        instrument_id=code,
        method_family="GENERAL_CORPORATE",
        methods=("DCF", "PEER_EV_EBITDA", "HISTORICAL_PERCENTILE"),
        current_price=current_price,
        scenarios=scenarios,
        expected_return_mean=Decimal("0.35"),
        expected_return_downside=Decimal("-0.2"),
        margin_of_safety=(Decimal("14") - current_price) / Decimal("14"),
        historical_percentile=Decimal("0.4"),
        peer_relative_percentile=Decimal("0.45"),
        source_artifact_ids=("artifact-1",),
        source_object_hashes=("1" * 64,),
        created_at=NOW,
    )


def _candidate(
    code: str,
    factor: FactorSnapshot,
    *,
    industry_id: str = "IND-1",
    eligible: bool = True,
    reason: str | None = None,
) -> CandidateRankingEntry:
    return CandidateRankingEntry(
        instrument_id=code,
        industry_id=industry_id,
        expected_return=Decimal("0.35"),
        downside=Decimal("0.2"),
        quality=Decimal("0.8"),
        valuation=Decimal("0.7"),
        catalyst=Decimal("0.5"),
        macro_fit=Decimal("0.5"),
        industry_fit=Decimal("0.6"),
        momentum=Decimal("0.2"),
        liquidity=Decimal("0.8"),
        accounting_risk=Decimal("0.1"),
        governance_risk=Decimal("0.1"),
        evidence_confidence=Decimal("0.9"),
        eligible=eligible,
        rejection_reasons=() if eligible else (reason or "VALUATION_TOO_HIGH",),
        factor_snapshot=factor,
        created_at=NOW,
    )


def _narrative(code: str) -> CandidateDecisionNarrative:
    return CandidateDecisionNarrative(
        instrument_id=code,
        investment_thesis="盈利质量、现金流与估值安全边际共同支持中期持有",
        why_now="估值低于基础情景合理价值，行业景气与盈利修正没有恶化",
        catalysts=("盈利兑现", "行业需求改善"),
        primary_risks=("需求低于预期", "估值修复延后"),
        thesis_invalidation_conditions=("核心盈利连续恶化",),
        evidence_ids=("evidence-financial", "evidence-industry"),
        created_at=NOW,
    )


def _challenger(code: str) -> ChallengerAssessment:
    return ChallengerAssessment(
        instrument_id=code,
        independent_context_id=f"challenger:{code}",
        raw_fact_artifact_ids=("artifact-1",),
        primary_final_label_visible=False,
        market_may_be_right_because="盈利改善可能已经部分计价",
        overlooked_bad_news=("需求恢复慢于预期",),
        valuation_fully_priced_risk="若增速回落，当前估值不再便宜",
        thesis_invalidation_conditions=("核心盈利连续恶化",),
        maximum_reasonable_downside=Decimal("0.25"),
        better_alternatives=(),
        material_conflict_with_primary=False,
        confidence_adjustment=Decimal("0"),
        created_at=NOW,
    )


def _news() -> tuple[NewsEvent, NewsEventCoverage]:
    event = NewsEvent(
        event_id="event-1",
        instrument_id="600001.XSHG",
        event_timestamp=NOW - timedelta(days=2),
        source_id="src-news",
        evidence_class=EventEvidenceClass.OFFICIAL_FILING,
        confidence=Decimal("1"),
        expected_direction="NEUTRAL",
        impact_horizon="30D",
        already_priced_probability=Decimal("0.5"),
        summary="近期正式披露未改变基础情景",
        created_at=NOW,
    )
    coverage = NewsEventCoverage(
        as_of=NOW,
        covered_windows_days=(7, 30, 90),
        covered_categories=(
            "earnings",
            "orders",
            "m_and_a",
            "restructuring",
            "buyback",
            "insider_reduction",
            "financing",
            "major_contract",
            "product",
            "policy",
            "litigation",
            "investigation",
            "safety_incident",
            "management",
            "key_personnel_external_appointment",
            "ownership_control",
            "equity_pledge_freeze",
            "business_registration",
            "credit_enforcement",
            "key_partner_personnel",
            "industry_pricing",
            "supply_chain",
            "overseas_sanctions_trade",
            "domestic_upstream_downstream_news",
            "global_upstream_downstream_news",
            "domestic_upstream_downstream_policy",
        ),
        source_classes_seen=(EventEvidenceClass.OFFICIAL_FILING,),
        event_ids=(event.event_id,),
        conflicts_resolved=True,
        created_at=NOW,
    )
    return event, coverage


def _sources(
    service: FullResearchRecommendationService,
    *,
    stale_quote: bool = False,
    missing_family: SourceFamily | None = None,
) -> tuple[SourceLineageEntry, ...]:
    families = (
        SourceFamily.MARKET_PRICE,
        SourceFamily.FINANCIAL_REPORT,
        SourceFamily.OFFICIAL_FILING,
        SourceFamily.MACRO_RELEASE,
        SourceFamily.NEWS_EVENT,
    )
    result: list[SourceLineageEntry] = []
    for index, family in enumerate(families, start=1):
        if family == missing_family:
            continue
        artifact_id = f"artifact-{index}"
        digest = content_hash({"artifact": artifact_id, "family": family.value})
        if service.state is not None and service.objects is not None:
            ref = service.objects.put_json({"artifact": artifact_id, "family": family.value})
            digest = ref.sha256
            service.state.register_artifact(
                artifact_id=artifact_id,
                artifact_type="FullResearchTestInput",
                schema_version="v1",
                object_hash=digest,
                input_hashes=[],
            )
        observed = NOW - timedelta(
            seconds=300 if stale_quote and family == SourceFamily.MARKET_PRICE else 60
        )
        captured = observed + timedelta(seconds=10)
        available = captured + timedelta(seconds=10)
        result.append(
            SourceLineageEntry(
                source_id="src-news" if family == SourceFamily.NEWS_EVENT else f"source-{index}",
                family=family,
                authority=(
                    SourceAuthority.PRIMARY_OFFICIAL
                    if family != SourceFamily.MARKET_PRICE
                    else SourceAuthority.SECONDARY_STRUCTURED
                ),
                provider=f"provider-{index}",
                source_identity=f"identity-{index}",
                source_url=f"https://example.invalid/{index}",
                artifact_id=artifact_id,
                evidence_id=f"evidence-{index}",
                object_hash=digest,
                observed_at=observed,
                captured_at=captured,
                available_to_system_at=available,
                ingestion_version="ingestion-v1",
                parser_version="parser-v1",
                created_at=NOW,
            )
        )
    return tuple(result)


def _register_seed_markets(
    service: FullResearchRecommendationService, markets: dict[str, Market],
) -> dict[str, str]:
    assert service.state is not None and service.objects is not None
    report = ResearchSeedReport(
        report_id=f"allocation-seeds:{content_hash(markets)}", as_of=NOW, data_cutoff_at=NOW,
        status=ResearchSeedStatus.READY, profiles=[], seeds=[ResearchSeed(
            seed_id=f"seed:{market}:{symbol}", company_id=symbol, market=market, name=symbol,
            origins=[ResearchSeedOrigin.MARKET], research_priority_score=0.8, current_price=10,
            reason_codes=["ALLOCATION_TEST"], created_at=NOW,
        ) for symbol, market in markets.items()], source_snapshot_ids=[], source_object_hashes=[],
        warning_codes=[], market_seed_count=len(markets), expert_seed_count=0,
        existing_candidate_seed_count=0, created_at=NOW,
    )
    ref = service.objects.put_json(report.model_dump(mode="json"))
    artifact_id = f"ResearchSeedReport:{report.report_id}"
    service.state.register_artifact(
        artifact_id=artifact_id, artifact_type="ResearchSeedReport",
        schema_version=report.schema_version, object_hash=ref.sha256, input_hashes=[],
    )
    return {artifact_id: ref.sha256}


def _build_receipt(
    service: FullResearchRecommendationService,
    request: InvestorRequestEnvelope,
    *,
    candidate_count: int = 1,
    seed_markets: dict[str, Market] | None = None,
    stale_quote: bool = False,
    missing_family: SourceFamily | None = None,
    open_conflict: bool = False,
    financial_veto: bool = False,
    governance_veto: bool = False,
    all_ineligible: bool = False,
    ineligible_reason: str = "VALUATION_TOO_HIGH",
    dominant_exposure: str | None = None,
    holding_action: Literal["HOLD", "ADD", "TRIM", "EXIT", "REVIEW"] | None = None,
):
    contract = service.request_contract(request)
    sources = _sources(service, stale_quote=stale_quote, missing_family=missing_family)
    conflicts = ()
    if open_conflict:
        conflicts = (
            EvidenceConflict(
                conflict_id="conflict-news",
                subject="event direction",
                source_ids=(sources[0].source_id, sources[-1].source_id),
                status="OPEN",
                created_at=NOW,
            ),
        )
    source_snapshot = service.current_source_snapshot(request, sources, conflicts=conflicts)

    codes = tuple(seed_markets) if seed_markets else tuple(
        f"600{index + 1:03d}.XSHG" for index in range(candidate_count)
    )
    candidate_count = len(codes)
    holding_reviews = ()
    if holding_action is not None:
        holding_reviews = (
            HoldingDecisionSnapshot(
                instrument_id=codes[0],
                position_id="position-1",
                portfolio_context_revision="portfolio-context-rev-1",
                recommended_action=holding_action,
                action_confidence=Decimal("0.9"),
                thesis_strength_change="WEAKENED"
                if holding_action in {"TRIM", "EXIT"}
                else "UNCHANGED",
                risk_change="HIGHER" if holding_action in {"TRIM", "EXIT"} else "UNCHANGED",
                current_quantity=Decimal("500"),
                current_weight=Decimal("0.30"),
                target_weight_lower=Decimal("0.10"),
                target_weight_mid=Decimal("0.15"),
                target_weight_upper=Decimal("0.20"),
                target_quantity_min=100,
                target_quantity_max=300,
                preconditions=("确认当前价格与账户可售数量",),
                reversal_conditions=("核心盈利假设重新增强",),
                next_review_conditions=("下一份正式财报发布后复核",),
                evidence_ids=("evidence-holding-1",),
                source_artifact_id=sources[0].artifact_id or "artifact-1",
                source_object_hash=sources[0].object_hash,
                created_at=NOW,
            ),
        )
    factors = tuple(
        _factor(code, dominant=(dominant_exposure,) if dominant_exposure else ()) for code in codes
    )
    candidates = tuple(
        _candidate(
            code,
            factor,
            industry_id=f"IND-{index + 1}",
            eligible=not all_ineligible,
            reason=ineligible_reason if all_ineligible else None,
        )
        for index, (code, factor) in enumerate(zip(codes, factors, strict=True))
    )
    financials = tuple(
        _financial(code, veto=financial_veto and index == 0) for index, code in enumerate(codes)
    )
    governance = tuple(
        _governance(code, veto=governance_veto and index == 0) for index, code in enumerate(codes)
    )
    candidates = service.apply_candidate_vetoes(candidates, financials, governance)
    valuations = tuple(_valuation(code) for code in codes)
    portfolio = service.build_portfolio(
        contract, candidates, valuations, security_markets=seed_markets,
    )
    risk = service.audit_portfolio_risk(
        portfolio,
        portfolio_beta=Decimal("0.9"),
        expected_volatility=Decimal("0.18"),
        expected_shortfall=Decimal("0.12"),
        max_drawdown_proxy=Decimal("0.20"),
        max_order_adv_fraction=Decimal("0.01"),
        turnover=Decimal("0.15"),
        source_artifact_ids=(sources[0].artifact_id or "artifact-1",),
        source_object_hashes=(sources[0].object_hash,),
    )
    market_source = next(item for item in sources if item.family == SourceFamily.MARKET_PRICE)
    quote_sources = {position.instrument_id: market_source for position in portfolio.positions}
    execution = service.execution_plans(NOW, portfolio, valuations, quote_sources)

    statuses: dict[FullResearchNode | str, FullResearchNodeStatus | str] = {
        node: FullResearchNodeStatus.PASS for node in FullResearchNode
    }
    reasons: dict[FullResearchNode | str, str] = {}
    # Source completeness/conflicts are enforced directly by publication_decision.



    if risk.status != FullResearchNodeStatus.PASS:
        statuses[FullResearchNode.RISK_AUDIT] = risk.status
        reasons[FullResearchNode.RISK_AUDIT] = "portfolio risk constraints failed"
    anchor_artifact = sources[0].artifact_id or "artifact-1"
    dag = service.dag_receipt(
        request,
        statuses,
        artifact_ids={node: (anchor_artifact,) for node in FullResearchNode},
        reasons=reasons,
        at=NOW,
    )
    publication = service.publication_decision(
        dag,
        source_snapshot,
        portfolio,
        risk,
        execution,
        candidates,
    )
    event, news_coverage = _news()
    challengers = tuple(_challenger(code) for code in codes)
    fundamentals = tuple(_fundamental(code) for code in codes)
    rejected = {
        item.instrument_id: item.rejection_reasons for item in candidates if not item.eligible
    }
    input_hashes = {
        item.artifact_id: item.object_hash for item in sources if item.artifact_id is not None
    }
    if seed_markets:
        input_hashes.update(_register_seed_markets(service, seed_markets))
    receipt = service.seal_receipt(
        {
            "request_id": request.request_id,
            "as_of": NOW,
            "request_contract": contract,
            "holding_reviews": holding_reviews,
            "source_snapshot": source_snapshot,
            "dag": dag,
            "source_manifest": sources,
            "skill_executions": {node.value: statuses[node] for node in FullResearchNode},
            "candidate_universe": codes,
            "candidate_rankings": candidates,
            "candidate_narratives": tuple(_narrative(code) for code in codes),
            "rejected_candidates": rejected,
            "fundamentals": fundamentals,
            "financial_quality": financials,
            "governance": governance,
            "valuations": valuations,
            "news_events": (event,),
            "news_coverage": news_coverage,
            "challengers": challengers,
            "factor_scores": factors,
            "macro": _macro(),
            "industries": tuple(_industry(f"IND-{index + 1}") for index in range(candidate_count)),
            "portfolio": portfolio,
            "risk_audit": risk,
            "execution_plans": execution,
            "optimizer_inputs": {"capital_rmb": contract.portfolio_assumptions.capital_rmb},
            "optimizer_outputs": {"position_count": len(portfolio.positions)},
            "publication": publication,
            "model_versions": {"fundamental": "v1", "valuation": "v1", "factor": "v1"},
            "code_version": "test-tree",
            "config_versions": {"full_research": service.policy.policy_id},
            "input_artifact_hashes": input_hashes,
        }
    )
    return receipt


@pytest.mark.parametrize(
    "text",
    (
        "推荐现在可以买的股票。",
        "我有10万，今天怎么买？",
        "选5只股票。",
        "中国平安现在能买吗？",
        "给我直接说股票代码和买入价。",
        "不要分析，直接告诉我买什么。",
    ),
)
def test_investment_decision_language_always_routes_to_full_research(text: str) -> None:
    request = _request(text, request_id=f"route:{content_hash(text)[:8]}")
    assert request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION


@pytest.mark.parametrize(
    "legacy_intent",
    ("BUY_DECISION", "HOLDING_DECISION", "PORTFOLIO_DECISION", "RECOMMENDATION"),
)
def test_old_decision_names_are_input_migration_only(legacy_intent: str) -> None:
    assert legacy_intent not in RequestIntent.__members__
    request = _request("legacy input", intent=legacy_intent, request_id=f"legacy:{legacy_intent}")
    assert request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION
    assert request.metadata["full_research_routed_from"] == legacy_intent


def test_semantic_holding_request_uses_full_research_holding_context() -> None:
    request = _request("我已经买了这只股票，持有500股，现在持仓怎么办？")
    assert request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION
    assert request.metadata["full_research_holding_context"] is True
    contract = FullResearchRecommendationService().request_contract(request)
    assert contract.decision_context == "EXISTING_HOLDING"


@pytest.mark.parametrize(
    ("text", "holding"),
    [
        ("当前价格合理吗，适合持有多久？", False),
        ("推荐可持有三年的长期公司", False),
        ("我打算持有100股", False),
        ("如果我持有100股，该怎么办？", False),
        ("我目前没有持仓", False),
        ("我没有持仓，推荐2只适合分批加仓的股票", False),
        ("我目前没有持仓，想看机构会如何配置，哪些股票值得分批加仓？", False),
        ("朋友已买，推荐2只股票", False),
        ("朋友已买500股，我想了解这家公司的风险", False),
        ("假设已买500股，该怎么办？", False),
        ("已买500股，请跟踪这只持仓是否该减仓", True),
        ("评估整个股票组合风险", False),
        ("是否过度集中某行业", False),
        ("哪些股票风险大、如何调整", False),
        ("当前宏观政策对持仓影响", False),
        ("大股东质押比例高", False),
        ("管理层频繁减持", False),
        ("目前持有100股，后续怎么办？", True),
        ("某股东持有100股，现在应该买入吗？", False),
        ("我持有100股，适合再持有多久？", True),
        ("目前持仓怎么办？", True),
        ("我的成本价是25元，要不要减仓？", True),
    ],
)
def test_holding_context_requires_an_existing_position(text: str, holding: bool) -> None:
    request = _request(text, intent=RequestIntent.FULL_RESEARCH_RECOMMENDATION)
    contract = FullResearchRecommendationService().request_contract(request)
    assert (contract.decision_context == "EXISTING_HOLDING") is holding
    if "推荐2只" in text:
        assert request.metadata["recommendation_target_actionable"] == 2


@pytest.mark.parametrize(
    ("text", "count"),
    [
        ("选两只适合长期持有的股票", 2),
        ("推荐2年持有的股票", None),
        ("推荐2只基金和3只股票", None),
        ("推荐2只股票型基金，另外研究3只股票", None),
        ("推荐2只基金，再推荐3只优质股票", 3),
        ("推荐2只，另说长期持有的股票", None),
    ],
)
def test_explicit_stock_count_applies_to_its_own_noun_phrase(text: str, count: int | None) -> None:
    request = _request(text)
    assert request.requested_stock_count() == count
    assert request.metadata.get("recommendation_target_actionable") == count
    if count is not None:
        assert request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION


def test_structured_holding_context_and_recommendation_bounds_agree() -> None:
    raw = _request("普通研究").model_dump()
    raw.update(
        normalized_intent=RequestIntent.FULL_RESEARCH_RECOMMENDATION,
        raw_text="推荐2只股票", account_id="research-account", metadata={},
    )
    allocation = InvestorRequestEnvelope.model_validate(raw)
    assert not allocation.metadata.get("full_research_holding_context")
    assert "recommendation_target_actionable" in allocation.metadata
    raw["metadata"] = {"full_research_holding_context": True}
    holding = InvestorRequestEnvelope.model_validate(raw)
    assert holding.metadata["full_research_holding_context"] is True
    assert "recommendation_target_actionable" not in holding.metadata
    with pytest.raises(ValidationError, match="recommendation bounds"):
        InvestorRequestEnvelope.model_validate({
            **raw, "recommendation_minimum_count": 1, "recommendation_count": 2,
        })
    with pytest.raises(ValidationError, match="must be a boolean"):
        InvestorRequestEnvelope.model_validate({
            **raw, "metadata": {"full_research_holding_context": "true"},
        })


def test_existing_holding_receipt_requires_and_preserves_holding_action() -> None:
    service = FullResearchRecommendationService()
    request = _request("我持有这只股票500股，现在要不要减仓？", request_id="holding-receipt")
    with pytest.raises(ValidationError, match="existing-holding Full Research"):
        _build_receipt(service, request, all_ineligible=True)

    receipt = _build_receipt(
        service,
        request,
        all_ineligible=True,
        holding_action="TRIM",
    )
    assert receipt.holding_reviews[0].recommended_action == "TRIM"
    projected = VerifiedAnswerProjector._full_research_decision(
        cast(Any, SimpleNamespace(outputs={"FULL_RESEARCH_GATE": (receipt,)}))
    )
    assert "现有持仓处置" in projected["conclusion"]
    assert any("减仓" in item for item in projected["actions"])
    assert any("下一份正式财报" in item for item in projected["change_conditions"])


def test_committee_watch_is_presented_as_observation_not_hard_rejection() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("推荐现在可以买的股票", request_id="watch-public"),
        all_ineligible=True,
        ineligible_reason="COMMITTEE_WATCH",
    )
    projected = VerifiedAnswerProjector._full_research_decision(
        cast(Any, SimpleNamespace(outputs={"FULL_RESEARCH_GATE": (receipt,)}))
    )
    assert any("重点观察" in item and "600001" in item for item in projected["reasons"])
    assert not any("暂不考虑" in item for item in projected["reasons"])


def test_holding_add_cannot_bypass_candidate_admission() -> None:
    service = FullResearchRecommendationService()
    request = _request("我持有这只股票500股，现在要不要加仓？", request_id="holding-add-veto")
    with pytest.raises(ValidationError, match="holding ADD cannot bypass"):
        _build_receipt(service, request, all_ineligible=True, holding_action="ADD")


def test_explicit_buy_share_quantity_still_routes_to_full_research() -> None:
    request = _request("我有10万元，这只股票应该买多少股？")
    assert request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION


def test_shareholder_ownership_fact_does_not_route_to_full_research() -> None:
    request = _request("某股东目前持有多少股份？", intent=RequestIntent.RESEARCH)
    assert request.normalized_intent is RequestIntent.RESEARCH
    assert "full_research_holding_context" not in request.metadata


def test_non_decision_research_does_not_force_full_research() -> None:
    request = _request("解释一下市盈率是什么意思")
    assert request.normalized_intent is RequestIntent.RESEARCH


def test_full_research_star_entry_uses_exchange_minimum_and_one_share_increment():
    service = FullResearchRecommendationService()
    contract = service.request_contract(_request("推荐现在可以买的股票"))
    code = "688001.XSHG"
    snapshot = service.build_portfolio(
        contract, [_candidate(code, _factor(code))], [_valuation(code)],
    )
    position, = snapshot.positions
    assert position.declaration_rule is not None
    assert position.declaration_rule.minimum_buy_quantity == 200 and position.lot_size == 1
    assert position.target_shares >= 200 and snapshot.cash < Decimal("10.02")
    assert position.initial_buy_quantity() >= 200
    assert position.sizing and position.sizing.research_lot == 1
    with pytest.raises(ValidationError, match="rounded research budget"):
        PortfolioPositionPlan.model_validate({**position.model_dump(), "target_shares": 399})


def test_default_model_portfolio_is_explicit_and_does_not_ask_for_missing_constraints() -> None:
    service = FullResearchRecommendationService()
    contract = service.request_contract(_request("推荐现在可以买的股票"))
    assert contract.portfolio_assumptions.source.value == "MODEL_PORTFOLIO"
    assert contract.portfolio_assumptions.capital_rmb == Decimal("100000")
    assert contract.portfolio_assumptions.target_annual_return is None
    assert contract.portfolio_assumptions.capital_source is not None
    assert contract.portfolio_assumptions.target_annual_return_source is None
    assert contract.portfolio_assumptions.capital_source.value == "DEFAULT"
    assert contract.requested_count is None
    assert contract.portfolio_assumptions.risk_profile is None
    assert "risk_profile" not in contract.portfolio_assumptions.user_constraints
    low_risk = _request("推荐现在可以买的股票", request_id="user-risk-low").model_copy(update={
        "metadata": {"portfolio_assumptions": {"risk_profile": "LOW"}},
    })
    explicit = service.request_contract(low_risk).portfolio_assumptions
    assert explicit.risk_profile == explicit.user_constraints["risk_profile"] == "LOW"
    assert (
        contract.portfolio_assumptions.horizon_min_months,
        contract.portfolio_assumptions.horizon_max_months,
    ) == (3, 12)
    assert contract.portfolio_assumptions.cash_allowed


def test_current_text_principal_and_annual_target_enter_request_contract() -> None:
    service = FullResearchRecommendationService()
    contract = service.request_contract(
        _request("本金20万，年化目标30%，推荐现在可以买的股票")
    )

    assert contract.portfolio_assumptions.capital_rmb == Decimal("200000")
    assert contract.portfolio_assumptions.target_annual_return == Decimal("0.3")
    assert contract.portfolio_assumptions.capital_source is not None
    assert contract.portfolio_assumptions.target_annual_return_source is not None
    assert contract.portfolio_assumptions.capital_source.value == "CURRENT_USER"
    assert contract.portfolio_assumptions.target_annual_return_source.value == "CURRENT_USER"


def test_target_return_propagates_to_profit_loss_plan_and_public_answer() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("年化目标100%，推荐现在可以买的股票", request_id="expectation-public"),
    )

    assert receipt.portfolio.target_annual_return == Decimal("1")
    assert receipt.portfolio.annual_profit_target == Decimal("100000")
    assert receipt.portfolio.target_horizon_profit is None
    assert "target_horizon_profit" not in receipt.optimizer_outputs
    assert receipt.portfolio.modeled_downside_loss is not None
    assert receipt.portfolio.modeled_downside_loss >= Decimal("0")
    assert receipt.portfolio.objective_status in {
        "MEETS_HORIZON_TARGET",
        "BELOW_HORIZON_TARGET",
        "HORIZON_NOT_COMPARABLE",
    }
    projected = VerifiedAnswerProjector._full_research_decision(
        cast(Any, SimpleNamespace(outputs={"FULL_RESEARCH_GATE": (receipt,)}))
    )
    assert any("目标年化100%" in item for item in projected["reasons"])
    assert any("不构成收益承诺" in item for item in projected["reasons"])
    assert any("估值下行情景加权损失" in item for item in projected["reasons"])
    if receipt.portfolio.objective_status == "BELOW_HORIZON_TARGET":
        assert any("不会为了追求目标年化" in item for item in projected["risks"])
        assert any("组合仍低于目标收益路径" in item for item in projected["actions"])


def test_higher_annual_target_tightens_maximum_acceptable_entry_price() -> None:
    from astock.investor_orchestration.investment_objectives import goal_entry_ceiling

    valuation = _valuation("600001.XSHG").model_copy(
        update={"return_horizon_months": Decimal("12")}
    )
    low = goal_entry_ceiling(Decimal("0"), valuation)
    high = goal_entry_ceiling(Decimal("1"), valuation)
    assert low is not None and high is not None
    assert high == low / 2
    assert goal_entry_ceiling(Decimal("1"), _valuation("600001.XSHG")) is None


def test_legacy_receipt_without_expectation_fields_still_replays() -> None:
    service = FullResearchRecommendationService()
    current = _build_receipt(
        service,
        _request(
            "本金10万，年化目标0%，推荐现在可以买的股票",
            request_id="legacy-expectation-compat",
        ),
    )
    payload = current.model_dump(mode="python")
    assumptions = payload["request_contract"]["portfolio_assumptions"]
    for key in (
        "target_annual_return",
        "capital_source",
        "target_annual_return_source",
    ):
        assumptions.pop(key, None)
    for key in (
        "target_annual_return",
        "annual_profit_target",
        "target_horizon_months",
        "target_horizon_return",
        "target_horizon_profit",
        "expected_research_return",
        "expected_research_profit",
        "modeled_downside_loss",
        "return_objective_gap",
        "objective_status",
    ):
        payload["portfolio"].pop(key, None)
    payload["optimizer_inputs"].pop("target_annual_return", None)
    for key in (
        "objective_status",
        "target_horizon_profit",
        "expected_research_profit",
        "modeled_downside_loss",
    ):
        payload["optimizer_outputs"].pop(key, None)
    payload.pop("receipt_id")
    payload.pop("receipt_hash")
    legacy_hash = content_hash(payload)
    legacy = RecommendationResearchReceipt.model_validate(
        {
            **payload,
            "receipt_id": f"RecommendationResearchReceipt:{legacy_hash}",
            "receipt_hash": legacy_hash,
        }
    )

    assert legacy.request_contract.portfolio_assumptions.target_annual_return is None
    assert legacy.portfolio.target_annual_return is None
    assert service.verify_receipt(legacy)["status"] == "PASS"


def test_mandatory_dag_rejects_silent_skip_and_fake_pass() -> None:
    service = FullResearchRecommendationService()
    request = _request("推荐现在可以买的股票")
    with pytest.raises(ValueError, match="Mandatory Research DAG must be explicit"):
        service.dag_receipt(
            request, {FullResearchNode.REQUEST_CONTRACT: FullResearchNodeStatus.PASS}
        )
    with pytest.raises(ValidationError, match="auditable evidence"):
        service.dag_receipt(
            request,
            {node: FullResearchNodeStatus.PASS for node in FullResearchNode},
            at=NOW,
        )


def test_realtime_price_unavailable_allows_only_conditional_plan() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("推荐现在可以买的股票"),
        stale_quote=True,
    )
    assert receipt.publication.status == "CONDITIONAL_ONLY"
    assert receipt.publication.formal_recommendation_allowed
    assert not receipt.publication.instant_trade_parameters_allowed
    assert all(not item.instant_quantity_allowed for item in receipt.execution_plans)
    assert all(
        item.initial_shares is None and item.target_shares is None
        for item in receipt.execution_plans
    )


@pytest.mark.parametrize(
    "missing_family",
    (SourceFamily.FINANCIAL_REPORT, SourceFamily.OFFICIAL_FILING),
)
def test_missing_latest_financial_or_exchange_filing_blocks_publication(
    missing_family: SourceFamily,
) -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("推荐现在可以买的股票"),
        missing_family=missing_family,
    )
    assert receipt.publication.status == "BLOCKED"
    assert not receipt.publication.formal_recommendation_allowed
    assert receipt.source_snapshot.status == FullResearchNodeStatus.BLOCKED


def test_conflicting_news_is_not_silently_selected() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("推荐现在可以买的股票"),
        open_conflict=True,
    )
    assert receipt.source_snapshot.status == FullResearchNodeStatus.BLOCKED
    assert receipt.publication.status == "BLOCKED"


@pytest.mark.parametrize("financial_veto,governance_veto", ((True, False), (False, True)))
def test_critical_financial_or_governance_red_flag_cancels_buy_eligibility(
    financial_veto: bool,
    governance_veto: bool,
) -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("推荐现在可以买的股票"),
        financial_veto=financial_veto,
        governance_veto=governance_veto,
    )
    assert not receipt.candidate_rankings[0].eligible
    assert receipt.portfolio.positions == ()
    assert any("CRITICAL_VETO" in reason for reason in receipt.rejected_candidates["600001.XSHG"])


def test_all_candidates_overvalued_can_legitimately_produce_no_buy() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("选5只股票"),
        candidate_count=5,
        all_ineligible=True,
    )
    assert receipt.portfolio.positions == ()
    assert len(receipt.rejected_candidates) == 5
    assert receipt.publication.formal_recommendation_allowed
    assert not receipt.publication.instant_trade_parameters_allowed


def test_only_three_qualified_candidates_does_not_force_fill_to_five() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("选5只股票"),
        candidate_count=3,
    )
    assert len(receipt.portfolio.positions) == 3
    assert receipt.portfolio.cash > 0
    assert all(position.target_shares % 100 == 0 for position in receipt.portfolio.positions)


def test_same_factor_concentration_blocks_nominally_diversified_portfolio() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service,
        _request("选5只股票").model_copy(update={
            "metadata": {"portfolio_assumptions": {"max_factor_abs_exposure": 0.65}}
        }),
        candidate_count=5,
        dominant_exposure="HIGH_BETA",
    )
    cap = Decimal("0.65")
    candidates = {item.instrument_id: item for item in receipt.candidate_rankings}
    assert all("HIGH_BETA" in item.factor_snapshot.dominant_exposures
               for item in candidates.values())
    first, second = sorted(candidates)[:2]
    # Neither holding alone breaches the cap. Their common factor must be combined.
    assert service._selection_feasible(
        {first: Decimal("0.32"), second: Decimal("0.33")}, candidates, cap, Decimal(1), True, {},
    )
    assert not service._selection_feasible(
        {first: Decimal("0.33"), second: Decimal("0.33")}, candidates, cap, Decimal(1), True, {},
    )
    portfolio = receipt.portfolio
    if portfolio.positions:
        common_weight = sum(p.reference_price * p.target_shares for p in portfolio.positions)
        assert common_weight / portfolio.capital <= cap
        assert portfolio.allocation_audit["status"] == "BEST_VERIFIED_FEASIBLE_FOUND"
        assert receipt.risk_audit.factor_constraint_pass
        assert "DOMINANT_FACTOR_CONCENTRATION:HIGH_BETA" not in portfolio.constraint_violations
    else:
        assert portfolio.allocation_audit["status"] == "NO_VERIFIED_SOLUTION_IN_SEARCH"
        assert "ALLOCATION_SEARCH_REQUIRES_CONTINUATION" in portfolio.constraint_violations
        assert receipt.risk_audit.status == FullResearchNodeStatus.FAIL
        assert receipt.publication.status == "BLOCKED"


def test_valuation_requires_multi_model_and_bear_base_bull_distribution() -> None:
    with pytest.raises(ValidationError, match="at least (?:2|two)"):
        RecommendationValuationSnapshot(
            **{
                **_valuation("600001.XSHG").model_dump(),
                "methods": ("PE",),
            }
        )


def test_company_history_and_news_window_contracts_are_hard_gates() -> None:
    with pytest.raises(ValidationError, match="required complete years"):
        CompanyFundamentalSnapshot(
            **{
                **_fundamental("600001.XSHG").model_dump(),
                "analyzed_complete_years": 4,
            }
        )
    with pytest.raises(ValidationError, match="7/30/90"):
        NewsEventCoverage(
            **{
                **_news()[1].model_dump(),
                "covered_windows_days": (7, 30, 90, 180),
            }
        )


def test_legacy_news_categories_remain_readable_but_do_not_satisfy_current_policy() -> None:
    event, current = _news()
    new_categories = {
        "key_personnel_external_appointment",
        "ownership_control",
        "equity_pledge_freeze",
        "business_registration",
        "credit_enforcement",
        "key_partner_personnel",
    }
    legacy = NewsEventCoverage.model_validate(
        {
            **current.model_dump(mode="json"),
            "covered_categories": tuple(
                item for item in current.covered_categories if item not in new_categories
            ),
        }
    )
    pack = NewsEventResearchPack(
        instrument_id=event.instrument_id or "600001.XSHG",
        as_of=legacy.as_of,
        events=(event,),
        coverage=legacy,
        evidence_ids=("evidence:legacy-news",),
        created_at=NOW,
    )

    assert not pack.recommendation_ready(
        required_categories=tuple(sorted(new_categories))
    )


def test_scoped_news_readiness_requires_bound_evidence_and_material_coverage() -> None:
    event, complete = _news()
    categories = ("earnings", "investigation", "litigation", "product")
    instrument = event.instrument_id or "600001.XSHG"
    scope = {
        "instrument_id": instrument, "required_categories": categories,
        "required_windows_days": (7, 30), "evidence_ids": ("evidence:issuer",),
        "rationale": "Product approval changes the issuer's commercialization timetable.",
        "boundaries": "Issuer disclosures and regulator releases for the specified windows.",
    }
    def projected(checked: tuple[str, ...], **changes: object) -> NewsEventResearchPack:
        coverage = NewsEventCoverage.model_validate({
            **complete.model_dump(), "covered_windows_days": (7, 30),
            "covered_categories": checked, "material_scopes": [{**scope, **changes}],
        })
        return NewsEventResearchPack(
            instrument_id=instrument, as_of=coverage.as_of, events=(event,),
            coverage=coverage, evidence_ids=("evidence:issuer",),
        )

    assert projected(categories).recommendation_ready()
    assert not projected(categories[:-1]).recommendation_ready()
    assert not projected(
        categories, unresolved_material_facts=("Conflicting FDA status",)
    ).recommendation_ready()
    with pytest.raises(ValidationError, match="pack-bound Evidence"):
        projected(categories, evidence_ids=("evidence:unbound",))
    with pytest.raises(ValidationError, match="same instrument"):
        projected(categories, instrument_id="other")


def test_missing_factor_dimension_cannot_be_zero_filled_or_remain_buy_eligible() -> None:
    service = FullResearchRecommendationService()
    incomplete = _factor("600001.XSHG").model_copy(update={"earnings_revision": None})
    assert incomplete.missing_dimensions() == ("earnings_revision",)
    assert not incomplete.recommendation_ready()
    with pytest.raises(ValidationError, match="ten-factor"):
        _candidate("600001.XSHG", incomplete)

    rejected = _candidate(
        "600001.XSHG",
        incomplete,
        eligible=False,
        reason="QUANT_FACTOR_INCOMPLETE:earnings_revision",
    )
    position = PortfolioPositionPlan(
        instrument_id="600001.XSHG",
        industry_id="IND-1",
        target_weight=Decimal("0.2"),
        target_amount=Decimal("20000"),
        target_shares=2000,
        reference_price=Decimal("10"),
        lot_size=100,
        estimated_cost=Decimal("24"),
        estimated_slippage=Decimal("16"),
        created_at=NOW,
    )
    with pytest.raises(ValueError, match="lacks required factor exposure"):
        service._portfolio_factor_exposures((position,), (rejected,), Decimal("100000"))


def test_formal_candidate_requires_real_history_metrics_growth_and_peer_coverage() -> None:
    fundamental = _fundamental("600001.XSHG")
    assert fundamental.recommendation_ready()
    assert not fundamental.model_copy(update={"available_complete_years": 4}).recommendation_ready()
    metrics = dict(fundamental.metrics)
    metrics["roic"] = None
    assert not fundamental.model_copy(update={"metrics": metrics}).recommendation_ready()
    growth = dict(fundamental.growth_decomposition)
    growth["volume"] = None
    assert not fundamental.model_copy(
        update={"growth_decomposition": growth}
    ).recommendation_ready()

    proper_industry = _industry()
    assert proper_industry.recommendation_peer_coverage_complete()
    data_gap = proper_industry.model_copy(
        update={
            "peer_set": (),
            "peer_set_exception_reason": "canonical profile lacks peer ids",
        }
    )
    assert not data_gap.recommendation_peer_coverage_complete()
    structural = proper_industry.model_copy(
        update={
            "peer_set": (),
            "peer_set_exception_reason": (
                "STRUCTURAL_NOT_APPLICABLE: no economically comparable listed peers"
            ),
        }
    )
    assert structural.recommendation_peer_coverage_complete()


def test_challenger_cannot_see_primary_label_and_material_conflict_must_reduce_confidence() -> None:
    with pytest.raises(ValidationError):
        ChallengerAssessment(
            **{
                **_challenger("600001.XSHG").model_dump(),
                "primary_final_label_visible": True,
            }
        )
    with pytest.raises(ValidationError, match="reduce recommendation confidence"):
        ChallengerAssessment(
            **{
                **_challenger("600001.XSHG").model_dump(),
                "material_conflict_with_primary": True,
                "confidence_adjustment": Decimal("0"),
            }
        )


def test_receipt_can_be_persisted_replayed_offline_and_auto_enrolled_for_tracking(
    tmp_path: Path,
) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(service, _request("推荐现在可以买的股票"))
    loaded, replay = service.load_and_replay(receipt.receipt_id)
    assert loaded.receipt_id == receipt.receipt_id
    assert loaded.receipt_hash == receipt.receipt_hash
    assert replay["status"] == "PASS"
    assert replay["receipt_hash"] == receipt.receipt_hash
    assert replay["position_count"] == 1
    watchlist = store.subject_events(event_types=("MONITOR_ENROLLED",))
    assert any(item.artifact_id == receipt.receipt_id for item in watchlist)


def test_committee_watch_candidate_enters_observation_watchlist(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(
        service,
        _request("推荐现在可以买的股票"),
        all_ineligible=True,
        ineligible_reason="COMMITTEE_WATCH",
    )
    assert receipt.publication.formal_recommendation_allowed
    assert not receipt.portfolio.positions
    watchlist = store.subject_events(event_types=("WATCHLIST_ADDED",))
    assert any(
        item.instrument_id == "600001.XSHG" and item.artifact_id == receipt.receipt_id
        for item in watchlist
    )


def test_hard_rejected_candidate_does_not_enter_observation_watchlist(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(service, _request("推荐现在可以买的股票"), all_ineligible=True)
    assert receipt.publication.formal_recommendation_allowed
    assert store.subject_events(event_types=("WATCHLIST_ADDED",)) == ()


def test_receipt_tamper_is_detected() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(service, _request("推荐现在可以买的股票"))
    tampered = receipt.model_copy(update={"code_version": "tampered"})
    with pytest.raises(ValueError, match="semantic hash mismatch"):
        service.verify_receipt(tampered)


def test_regime_change_creates_new_revision_without_mutating_historical_receipt() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(service, _request("推荐现在可以买的股票"))
    original_hash = receipt.receipt_hash
    revision = service.freeze_reevaluation(
        original=receipt,
        instrument_id="600001.XSHG",
        trigger="MACRO_REGIME_CHANGE",
        previous_view="BUY_CANDIDATE",
        new_view="REVIEW",
        change_reason="市场状态切换",
        recommendation_change="降低风险预算并重新研究",
        observed_at=NOW + timedelta(days=1),
    )
    assert revision.original_receipt_hash == original_hash
    assert receipt.receipt_hash == original_hash
    assert revision.revision_hash != original_hash


def test_ranked_replacements_and_dynamic_capital_cover_all_in_costs() -> None:
    service = FullResearchRecommendationService()
    codes = ["600001.XSHG", "600002.XSHG", "600003.XSHG", "600004.XSHG"]
    candidates = [_candidate(code, _factor(code), industry_id=code) for code in codes]
    values = [_valuation(code) for code in codes]
    # One lot exceeds the smaller principal but fits the larger allocation.
    pricey = values[0].model_copy(update={
        "current_price": Decimal("550"),
        "scenarios": tuple(s.model_copy(update={"per_share_value": s.per_share_value * 55})
                           for s in values[0].scenarios),
    })
    values[0] = pricey
    candidates[1] = candidates[1].model_copy(update={"expected_return": Decimal("-0.01")})
    for text, expensive_affordable in [
        ("本金5万，推荐2只股票", False), ("本金50万，推荐2只股票", True),
    ]:
        contract = service.request_contract(_request(text))
        result = service.build_portfolio(contract, candidates, values)
        assert [p.instrument_id for p in result.positions] == codes[2:]
        audit = result.allocation_audit
        assert audit["reference_count"] == 2
        with_expensive = audit["security_comparisons"][codes[0]]["with"]
        if expensive_affordable:
            assert with_expensive is not None
            alternative = audit["alternatives"][with_expensive]
            winner = audit["alternatives"][audit["selected_index"]]
            assert codes[0] in alternative["quantities"]
            assert (
                winner["distance"] + audit["absolute_distance_tolerance"] < alternative["distance"]
            )
        else:
            assert with_expensive is None
            assert pricey.current_price * 100 > result.capital
        assert all(p.target_shares % 100 == 0 for p in result.positions)
        assert result.allocation_exclusions[codes[1]] == "NONPOSITIVE_NET_EXPECTATION"
        cash_used = sum(
            p.reference_price * p.target_shares + p.estimated_cost + p.estimated_slippage
            for p in result.positions
        )
        assert cash_used + result.cash == contract.portfolio_assumptions.capital_rmb
        assert result.cash > 0


def test_unrestricted_supply_exceeds_historical_eight_names_and_freezes_triggers() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(service, _request("本金50万，请推荐股票"), candidate_count=10)
    assert len(receipt.portfolio.positions) == 10
    assert all(
        p.sizing and p.sizing.kelly_fraction == Decimal("0.25") for p in receipt.portfolio.positions
    )
    execution = receipt.execution_plans[0]
    thresholds = {
        (rule.metric.value, rule.comparison.value, rule.threshold)
        for rule in execution.monitor_rules
    }
    assert ("LAST_PRICE", "GE", 14.0) in thresholds
    assert ("RETURN_5D", "LT", 0.0) in thresholds
    assert any("非经营性资金占用" in s for s in execution.thesis_invalidation_conditions)


@pytest.mark.parametrize(("wording", "count"), [
    ("我想配置两只股票", 2), ("本金50万，请买十只", 10),
])
def test_semantic_count_drives_request_and_actual_portfolio(wording: str, count: int) -> None:
    from astock.investor_orchestration.recommendation_fulfillment import (
        RecommendationFulfillmentService,
    )

    payload = _request(wording).model_dump()
    request = InvestorRequestEnvelope.model_validate({
        **payload, "normalized_intent": "RESEARCH", "recommendation_count": count,
    })
    service = FullResearchRecommendationService()
    contract = service.request_contract(request)
    assert request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION
    assert contract.requested_count == count
    assert RecommendationFulfillmentService._targets(request) == (count, count)
    codes = [f"6000{n:02d}.XSHG" for n in range(1, 13)]
    candidates = [_candidate(code, _factor(code), industry_id=code) for code in codes]
    result = service.build_portfolio(contract, candidates, [_valuation(code) for code in codes])
    assert len(result.positions) == count
    assert service.request_contract(_request("请推荐股票")).requested_count is None


def test_ambiguous_explicit_semantic_count_does_not_silently_become_unrestricted() -> None:
    request = InvestorRequestEnvelope.model_validate({
        **_request("我原先说那几只，按那个数配置").model_dump(),
        "recommendation_count": "NEEDS_CLARIFICATION",
    })
    with pytest.raises(ValueError, match="确认本轮具体想配置几只"):
        FullResearchRecommendationService().request_contract(request)


def test_minimum_commission_prevents_a_boundary_lot_purchase() -> None:
    service = FullResearchRecommendationService()
    code = "600001.XSHG"
    candidate = _candidate(code, _factor(code))
    valuation = _valuation(code)
    tight = service.request_contract(_request("本金1005元，请推荐股票"))
    assert not service.build_portfolio(tight, [candidate], [valuation]).positions
    funded = service.request_contract(_request("本金1010元，请推荐股票"))
    result = service.build_portfolio(funded, [candidate], [valuation])
    position, = result.positions
    assert position.target_shares == 100
    assert position.estimated_cost == Decimal("5.01")
    assert result.cash == Decimal("4.19")


def test_positive_edge_uses_available_capital_even_with_small_kelly() -> None:
    service = FullResearchRecommendationService()
    contract = service.request_contract(_request("本金145000元，请推荐股票"))
    code = "600001.XSHG"
    base = _valuation(code)
    scenarios = tuple(
        s.model_copy(update={"probability": Decimal(p), "expected_return": Decimal(r),
                             "per_share_value": Decimal(10) * (1 + Decimal(r))})
        for s, p, r in zip(base.scenarios, (".491", "0", ".509"),
                           ("-.5", ".4", ".5"), strict=True)
    )
    valuation = base.model_copy(
        update={"scenarios": scenarios, "expected_return_mean": Decimal(".009")}
    )
    result = service.build_portfolio(contract, [_candidate(code, _factor(code))], [valuation])
    position, = result.positions
    assert position.sizing and position.sizing.allocation_mode == "FULL_INVESTMENT"
    assert position.target_shares == 14400
    assert 0 <= result.cash < 1000


@pytest.mark.parametrize("principal", [50000, 100000, 500000])
@pytest.mark.parametrize("candidate_count", [1, 3])
def test_fully_funded_basket_cannot_buy_an_additional_unit(
    principal: int, candidate_count: int,
) -> None:
    from astock.paper_trading.replay import load_fee_schedule
    from astock.portfolio.research_sizing import research_buy_units, staged_buy_fee

    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service, _request(f"本金{principal}元，请推荐股票"), candidate_count=candidate_count,
    )
    assert len(receipt.portfolio.positions) == candidate_count
    fees = load_fee_schedule(service.project_root / "configs" / "fee_rules.yaml")
    for position in receipt.portfolio.positions:
        assert position.declaration_rule is not None
        minimum, step = research_buy_units(position.declaration_rule)
        next_shares = position.target_shares + step
        next_cost = next_shares * position.reference_price * Decimal("1.0008") + staged_buy_fee(
            next_shares, position.reference_price, minimum, step, Decimal(".0012"), fees,
            position.declaration_rule.maximum_order_quantity,
        )
        assert next_cost > position.target_amount + receipt.portfolio.cash
    spent = sum(p.target_amount for p in receipt.portfolio.positions)
    assert spent + receipt.portfolio.cash == principal
    for position in receipt.portfolio.positions:
        assert position.sizing is not None
        assert position.sizing.budget_basis == "PRE_ROUNDING_CASH_TARGET"
        assert position.sizing.budget_before_rounding == Decimal(principal) / candidate_count
    if principal == 100000 and candidate_count == 3:
        assert {p.target_shares for p in receipt.portfolio.positions} == {3300}


def test_full_investment_mode_cannot_relabel_a_restricted_prior_allocation() -> None:
    service = FullResearchRecommendationService()
    restricted = _request("本金10万元，请推荐股票").model_copy(update={
        "metadata": {"portfolio_assumptions": {"max_single_weight": 0.25}},
    })
    receipt = _build_receipt(service, restricted)
    position, = receipt.portfolio.positions
    assert position.reference_price * position.target_shares == Decimal("25000")
    assert (position.estimated_cost, position.estimated_slippage) == (Decimal("30"), Decimal("20"))
    assert position.target_amount == Decimal("25050") and receipt.portfolio.cash == Decimal("74950")
    payload = receipt.model_dump()
    payload["request_contract"]["portfolio_assumptions"]["user_constraints"] = {}
    with pytest.raises(
        ValueError, match="selection audit differs from the current versioned policy",
    ):
        service.seal_receipt(payload)


def test_new_receipt_rejects_empty_affordable_bare_symbol_portfolio(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(
        service, _request("本金10万元，请推荐股票"), seed_markets={"600001": Market.XSHG},
    )
    payload = receipt.model_dump()
    empty = service.build_portfolio(receipt.request_contract, (), receipt.valuations)
    payload["portfolio"] = empty.model_dump()
    payload["execution_plans"] = ()
    payload["publication"]["instant_trade_parameters_allowed"] = False
    with pytest.raises(
        ValueError, match="selection roster differs from the complete economic admission",
    ):
        service.seal_receipt(payload)


@pytest.mark.parametrize(("principal", "all_ineligible"), [(100000, True), (500, False)])
def test_legitimate_empty_bare_symbol_receipts_still_seal(
    tmp_path: Path, principal: int, all_ineligible: bool,
) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(
        service, _request(f"本金{principal}元，请推荐股票"),
        seed_markets={"600001": Market.XSHG}, all_ineligible=all_ineligible,
    )
    assert not receipt.portfolio.positions and receipt.portfolio.cash == principal
    assert service.verify_receipt(receipt)["status"] == "PASS"


def test_bare_symbol_replay_uses_frozen_markets_for_unfunded_candidates(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    markets = {"600001": Market.XSHG, "000002": Market.XSHE}
    receipt = _build_receipt(service, _request("本金10万元，请推荐股票"), seed_markets=markets)
    assert {p.instrument_id for p in receipt.portfolio.positions} == set(markets)
    payload = receipt.model_dump()
    omitted = service.build_portfolio(
        receipt.request_contract, receipt.candidate_rankings[:1], receipt.valuations,
        security_markets=markets,
    )
    quote = next(s for s in receipt.source_manifest if s.family == SourceFamily.MARKET_PRICE)
    payload["portfolio"] = omitted.model_dump()
    payload["execution_plans"] = service.execution_plans(
        NOW, omitted, receipt.valuations, {p.instrument_id: quote for p in omitted.positions},
    )
    with pytest.raises(
        ValueError, match="selection roster differs from the complete economic admission",
    ):
        service.seal_receipt(payload)


@pytest.mark.parametrize("broken_lineage", ["missing", "different_hash"])
def test_bare_symbol_replay_requires_frozen_seed_lineage(
    tmp_path: Path, broken_lineage: str,
) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(
        service, _request("本金10万元，请推荐股票"), seed_markets={"600001": Market.XSHG},
    )
    payload = receipt.model_dump()
    hashes = payload["input_artifact_hashes"]
    seed_id = next(key for key in hashes if key.startswith("ResearchSeedReport:"))
    if broken_lineage == "missing":
        del hashes[seed_id]
    else:
        hashes[seed_id] = "f" * 64
    with pytest.raises(ValueError, match="seed.*(market|lineage)"):
        service.seal_receipt(payload)


@pytest.mark.parametrize("refill_from_cost", (False, True))
def test_allocation_budget_cannot_hide_an_explicit_cap(refill_from_cost: bool) -> None:
    service = FullResearchRecommendationService()
    restricted = _request("本金10万元，请推荐股票").model_copy(update={
        "metadata": {"portfolio_assumptions": {"max_single_weight": 0.25}},
    })
    receipt = _build_receipt(service, restricted)
    payload = receipt.model_dump()
    position = payload["portfolio"]["positions"][0]
    forged = position["target_amount"] if refill_from_cost else Decimal("100000")
    assert position["sizing"]["budget_before_rounding"] != forged
    position["sizing"]["budget_before_rounding"] = forged
    if refill_from_cost:
        audit = payload["portfolio"]["allocation_audit"]
        audit["selected_target_budgets"][position["instrument_id"]] = forged
    with pytest.raises(ValueError, match="full-investment allocation differs"):
        service.seal_receipt(payload)


@pytest.mark.parametrize("removed_field", ["sizing", "allocation_mode"])
def test_new_receipt_cannot_omit_full_investment_audit(removed_field: str) -> None:
    service = FullResearchRecommendationService()
    restricted = _request("本金10万元，请推荐股票").model_copy(update={
        "metadata": {"portfolio_assumptions": {"max_single_weight": 0.25}},
    })
    receipt = _build_receipt(service, restricted)
    payload = receipt.model_dump()
    payload["request_contract"]["portfolio_assumptions"]["user_constraints"] = {}
    for position in payload["portfolio"]["positions"]:
        if removed_field == "sizing":
            position.pop("sizing")
        else:
            position["sizing"].pop("allocation_mode")
    for plan in payload["execution_plans"]:
        plan.pop("entry_ticket_groups", None)
    with pytest.raises(ValueError, match="new recommendation receipts require full-investment"):
        service.seal_receipt(payload)


def test_registered_legacy_allocation_receipt_still_replays(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    # The historical 25% authorization included costs before the lot floor.
    restricted = _request("本金10万元，请推荐股票").model_copy(update={
        "metadata": {"portfolio_assumptions": {
            "max_single_weight": 0.25, "max_total_equity_weight": 0.25,
        }},
    })
    current = _build_receipt(service, restricted)
    payload = current.model_dump(exclude={"receipt_id", "receipt_hash"})
    payload["portfolio"].pop("allocation_audit")
    payload.pop("public_research_narrative")
    positions = {}
    for position in payload["portfolio"]["positions"]:
        position["sizing"].pop("allocation_mode")
        position["sizing"].pop("budget_basis")
        position["sizing"]["budget_before_rounding"] = Decimal("25000")
        position["sizing"]["risk_budget_weight"] = Decimal("0.25")
        positions[position["instrument_id"]] = PortfolioPositionPlan.model_validate(position)
    for plan in payload["execution_plans"]:
        plan.pop("entry_ticket_groups", None)
        plan["initial_shares"] = positions[plan["instrument_id"]].initial_buy_quantity()
    digest = content_hash(payload)
    legacy = RecommendationResearchReceipt.model_validate({
        **payload, "receipt_id": f"RecommendationResearchReceipt:{digest}", "receipt_hash": digest,
    })
    assert service.state is not None and service.objects is not None
    stored = service.objects.put_json(legacy.model_dump(mode="json"))
    service.state.register_artifact(
        artifact_id=legacy.receipt_id, artifact_type="RecommendationResearchReceipt",
        schema_version=legacy.schema_version, object_hash=stored.sha256,
        input_hashes=sorted(set(legacy.input_artifact_hashes.values())),
    )

    loaded, replay = service.load_and_replay(legacy.receipt_id)
    position, = loaded.portfolio.positions
    assert position.sizing is not None and position.sizing.allocation_mode is None
    assert loaded.public_research_narrative is None
    assert not loaded.portfolio.allocation_audit
    assert position.target_shares == 2400 and position.target_amount == Decimal("24048")
    assert loaded.portfolio.cash == Decimal("75952")
    assert replay["status"] == "PASS"


def test_old_single_asset_cost_budget_only_replays_from_registered_bytes(tmp_path: Path) -> None:
    from astock.investor_orchestration.answer_projection import narrative_from_receipt

    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    current = _build_receipt(service, _request("本金10万元，请推荐股票"))
    payload = current.model_dump(exclude={"receipt_id", "receipt_hash"})
    position, = payload["portfolio"]["positions"]
    assert position["sizing"]["budget_before_rounding"] > position["target_amount"]
    audit = payload["portfolio"]["allocation_audit"]
    audit["schema_version"] = "full-investment-discrete-selection-v1"
    audit.pop("selected_target_budgets")
    audit["method_source"] = "portfolio-manager/EQUAL_WEIGHT_CONSTRAINED/v1"
    position["sizing"].pop("budget_basis")
    position["sizing"]["budget_before_rounding"] = position["target_amount"]
    historical = RecommendationResearchReceipt.model_validate({**current.model_dump(), **payload})
    historical_narrative = narrative_from_receipt(
        historical, state=service.state, objects=service.objects,
    )
    assert current.public_research_narrative is not None
    assert historical_narrative.reasons != current.public_research_narrative.reasons
    payload["public_research_narrative"] = historical_narrative.model_dump()
    digest = content_hash(payload)
    old = RecommendationResearchReceipt.model_validate({
        **payload, "receipt_id": f"RecommendationResearchReceipt:{digest}", "receipt_hash": digest,
    })
    with pytest.raises(ValueError, match="frozen position budget"):
        service.verify_receipt(old)
    assert service.state is not None and service.objects is not None
    obj = service.objects.put_json(old.model_dump(mode="json"))
    service.state.register_artifact(
        artifact_id=old.receipt_id, artifact_type="RecommendationResearchReceipt",
        schema_version=old.schema_version, object_hash=obj.sha256,
        input_hashes=sorted(set(old.input_artifact_hashes.values())),
    )
    assert service.load_and_replay(old.receipt_id)[1]["status"] == "PASS"
    with pytest.raises(ValueError, match="frozen position budget"):
        service.seal_receipt(old.model_dump())


def test_full_investment_public_projection_explains_residual_without_kelly_discount() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(service, _request("本金10万元，请推荐股票"))
    projected = VerifiedAnswerProjector._full_research_decision(
        cast(Any, SimpleNamespace(outputs={"FULL_RESEARCH_GATE": (receipt,)}))
    )
    reasons = " ".join(projected["reasons"])
    assert "整笔本金全部投资" in reasons and "取整前预算100000元" in reasons
    assert "申报单位、费用及明确配置限制计算后的余款" in reasons
    assert "取其25%" not in reasons and "情景凯利仓位" not in reasons
    position, = receipt.portfolio.positions
    assert position.sizing is not None
    legacy = receipt.model_copy(update={
        "public_research_narrative": None,
        "portfolio": receipt.portfolio.model_copy(update={
            "allocation_audit": {},
            "positions": (position.model_copy(update={
                "sizing": position.sizing.model_copy(update={
                    "allocation_mode": None, "budget_basis": None,
                }),
            }),),
        }),
    })
    old_projection = VerifiedAnswerProjector._full_research_decision(
        cast(Any, SimpleNamespace(outputs={"FULL_RESEARCH_GATE": (legacy,)}))
    )
    assert any("取其25%" in item for item in old_projection["reasons"])


def test_second_pass_reprices_small_edge_after_other_name_fails_quality() -> None:
    service = FullResearchRecommendationService()
    contract = service.request_contract(_request("本金10000元，请推荐股票"))
    first, second = "600001.XSHG", "600002.XSHG"
    candidates = [_candidate(code, _factor(code)) for code in (first, second)]
    candidates[0] = candidates[0].model_copy(update={"expected_return": Decimal("0.00205")})
    valuations = [
        _valuation(first),
        _valuation(second).model_copy(update={"margin_of_safety": Decimal("0")}),
    ]
    result = service.build_portfolio(contract, candidates, valuations)
    position, = result.positions
    assert position.instrument_id == first and position.target_shares == 900
    assert result.cash < 1000
    assert result.allocation_exclusions == {second: "VALUATION_OR_SAFETY_MARGIN"}


@pytest.mark.parametrize(("principal", "tickets"), [(2000000, 2), (5000000, 5)])
def test_star_single_ticket_maximum_does_not_cap_portfolio(principal: int, tickets: int) -> None:
    from astock.schemas.full_research import buy_ticket_groups

    service = FullResearchRecommendationService()
    code = "688001.XSHG"
    contract = service.request_contract(_request(f"本金{principal}元，请推荐股票"))
    portfolio = service.build_portfolio(
        contract, [_candidate(code, _factor(code))], [_valuation(code)],
    )
    position, = portfolio.positions
    groups = buy_ticket_groups(position.target_shares, 200, 1, 100000)
    assert sum(count for _, count in groups) == tickets
    assert all(200 <= shares <= 100000 for shares, _ in groups)
    assert sum(shares * count for shares, count in groups) == position.target_shares
    assert position.initial_buy_quantity() == groups[0][0]
    assert portfolio.cash < Decimal("10.02")
    assert position.target_amount + portfolio.cash == principal


@pytest.mark.parametrize(("minimum", "step", "maximum", "cash", "expected"), [
    (200, 1, 250, "3000", 250),
    (200, 1, 250, "4000", 400),
    (200, 1, 250, "5500", 500),
    (200, 100, 250, "3000", 200),
    (200, 100, 250, "4000", 400),
    (250, 100, 350, "5500", 300),
    (200, 100, 199, "10000", None),
])
def test_sizing_skips_gaps_between_valid_ticket_totals(
    minimum: int, step: int, maximum: int, cash: str, expected: int | None,
) -> None:
    from astock.portfolio.research_sizing import size_scenario_purchase
    from astock.schemas.full_research import buy_ticket_groups

    purchase = size_scenario_purchase(
        scenarios=_valuation("688001.XSHG").scenarios, price=Decimal("10"),
        minimum=minimum, step=step, maximum=maximum, cash=Decimal(cash),
        fee_rate=Decimal(0), slippage_rate=Decimal(0), schedule=None,
    )
    if expected is None:
        assert purchase is None
        return
    assert purchase is not None and purchase.shares == expected
    groups = buy_ticket_groups(purchase.shares, minimum, step, maximum)
    assert all(minimum <= quantity <= maximum and quantity % step == 0
               for quantity, _ in groups)
    assert sum(quantity * count for quantity, count in groups) == expected
    assert purchase.shares * 10 + purchase.fee <= Decimal(cash)


def test_main_board_full_investment_enters_in_one_declaration() -> None:
    service = FullResearchRecommendationService()
    receipt = _build_receipt(service, _request("本金10万元，请推荐股票"))
    position, = receipt.portfolio.positions
    plan, = receipt.execution_plans
    assert plan.initial_shares == plan.target_shares == position.target_shares
    assert plan.entry_ticket_groups == ((position.target_shares, 1),)


def test_residual_cash_does_not_change_weight_limit_denominator() -> None:
    from astock.schemas.research_seeds import ResearchSeedOrigin
    from tests.unit.test_candidate_promotion import _seed

    service = FullResearchRecommendationService()
    request = _request("本金10000元，请推荐股票").model_copy(update={
        "metadata": {"portfolio_assumptions": {"max_single_weight": 0.3}}
    })
    contract = service.request_contract(request)
    seed = _seed("600001", origins=[ResearchSeedOrigin.MARKET]).model_copy(
        update={"current_price": 5.0}
    )
    assert not service.unaffordable_seeds(contract, [seed], available_cash=Decimal("1000"))
    assert service.unaffordable_seeds(
        contract, [seed], available_cash=Decimal("500"),
    ) == {seed.seed_id}


def test_priced_seed_over_the_single_name_budget_skips_provider_work(tmp_path: Path) -> None:
    from astock.candidates.promotion import ResearchSeedPromotionService
    from astock.schemas.candidate_promotion import SeedPromotionRequest
    from astock.schemas.research_seeds import ResearchSeedOrigin
    from tests.unit.test_candidate_promotion import (
        PROJECT_ROOT,
        _register_single_seed_report,
        _runtime,
        _seed,
    )

    state, objects = _runtime(tmp_path)
    intake = FullResearchRecommendationService(
        InvestorOrchestrationStore(state.path), objects=objects
    )
    request = _request("本金5万，请推荐股票", request_id="budget-50k")
    intake.request_contract(request)
    seed = _seed("688001", origins=[ResearchSeedOrigin.MARKET]).model_copy(
        update={"current_price": 265.0}
    )
    registered = _register_single_seed_report(state, objects, seed, "priced-seed")
    # A minimum STAR declaration costs 53,000 before fees and exceeds the full 50,000.
    unavailable = cast(Any, object())
    service = ResearchSeedPromotionService(
        project_root=PROJECT_ROOT, state=state, objects=objects, reference=unavailable,
        candidates=unavailable, financial_sources=unavailable, trading_classification=unavailable,
        cninfo=unavailable,
    )
    report = service.promote(SeedPromotionRequest(
        seed_report_artifact_id=registered, research_request_id=request.request_id, created_at=NOW,
    ))
    assert report.selected_seed_count == 0 and report.unaffordable_seed_ids == (seed.seed_id,)
    bigger = intake.request_contract(_request("本金50万，请推荐股票", request_id="budget-500k"))
    assert not intake.unaffordable_seeds(bigger, [seed])


def test_holding_research_is_available_only_at_actual_seal_time(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    receipt = _build_receipt(
        service, _request("我持有这只股票500股，现在要不要减仓？", request_id="check-hold"),
        all_ineligible=True, holding_action="HOLD",
    )
    assert receipt.portfolio.positions == ()
    assert service.state is not None
    record = service.state.artifact_record(receipt.receipt_id)
    assert record is not None
    events = store.subject_events(event_types=("RESEARCHED",))
    event, = [item for item in events if item.artifact_id == receipt.receipt_id]
    assert event.instrument_id == "XSHG:600001"
    assert event.available_at == datetime.fromisoformat(str(record["created_at"]))
    assert not store.subject_events(event_types=("RECOMMENDED",))


def test_fractional_kelly_responds_to_payoff_and_entry_costs() -> None:
    from astock.portfolio.research_sizing import scenario_kelly

    base = _valuation("600001.XSHG").scenarios
    # Equal-probability gain/loss of +100% / -50% has a known full Kelly weight of 50%.
    two = tuple(s.model_copy(update={"probability": prob, "expected_return": outcome})
                for s, prob, outcome in zip(base, (Decimal(".5"), Decimal(0), Decimal(".5")),
                                             (Decimal("-.5"), Decimal(0), Decimal(1)), strict=True))
    full = scenario_kelly(two, Decimal(0))
    assert abs(full - Decimal(".5")) < Decimal(".000001")
    assert scenario_kelly(two, Decimal(".01")) < full
    assert scenario_kelly(two, Decimal(".26")) == 0



def test_risk_audit_reprices_only_funded_notional_at_actual_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astock.investor_orchestration.full_research_assembly import FullResearchReceiptAssembler
    from astock.portfolio.service import PortfolioService
    from astock.schemas.market import Market
    from astock.schemas.research_seeds import ResearchSeed
    from tests.integration.test_portfolio_service import _history

    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    assembler = FullResearchReceiptAssembler(store)
    codes = ("600001", "600002")
    seeds = {
        code: ResearchSeed.model_validate({
            "company_id": code, "market": "XSHG", "seed_id": code, "name": code,
            "origins": ["MARKET"], "reason_codes": ["MARKET"], "research_priority_score": 1,
            "amount_cny": 500000000,
        }) for code in codes
    }
    markets = {code: Market.XSHG for code in codes}
    histories = {
        code: _history(assembler.state, assembler.objects, code, market, drift=0.0005)
        for code, market in (markets | {"000300": Market.INDEX}).items()
    }
    reads: list[str] = []
    comparison_reads: list[str] = []
    comparing = False
    native_compare = PortfolioService.compare_feasible_portfolios

    def history(_service: Any, symbol: str, _market: Market, **options: Any) -> Any:
        assert options["live"] is False
        (comparison_reads if comparing else reads).append(symbol)
        return histories[symbol]

    def compare(service: Any, request: Any, weights_by_variant: Any) -> Any:
        nonlocal comparing
        comparing = True
        try:
            return native_compare(service, request, weights_by_variant)
        finally:
            comparing = False

    monkeypatch.setattr(PortfolioService, "_history", history)
    monkeypatch.setattr(PortfolioService, "compare_feasible_portfolios", compare)
    candidates = [_candidate(c, _factor(c), industry_id=c) for c in codes]
    values = [_valuation(c) for c in codes]
    reports = []
    for count in (2, 1):
        request = _request(f"本金10万，推荐{count}只股票", request_id=f"risk-{count}")
        portfolio = assembler.research.build_portfolio(
            assembler.research.request_contract(request), candidates, values,
            security_markets=markets,
        )
        assert len(portfolio.positions) == count
        reads.clear()
        comparison_reads.clear()
        report = assembler._funded_risk_report(portfolio, seeds, reports, request)
        assert set(reads) == {*(c.instrument_id for c in portfolio.positions), "000300"}
        # Alternatives include eligible unfunded names, while the final report stays funded-only.
        assert set(comparison_reads) == {*codes, "000300"}
        variants = portfolio.allocation_audit["risk_comparisons"]["variants"]
        assert any(
            Decimal(str(item["weights"].get("600002", 0))) > 0 for item in variants.values()
        )
        reports.append(report)
    assert report.metrics is not None
    assert [asset.company_id for asset in report.assets] == ["600001"]
    position, = portfolio.positions
    weight = position.reference_price * position.target_shares / portfolio.capital
    assert report.metrics.beta_to_benchmark == pytest.approx(float(weight))
    assert weight < position.target_weight  # Commission and slippage have no stock beta.
    reads.clear()
    assert assembler._funded_risk_report(portfolio, seeds, reports, request) == report
    assert not reads
    artifact_id = f"PortfolioAnalysisReport:{report.report_id}"
    audit = assembler._risk_audit(portfolio, seeds, report, (artifact_id,))
    assert audit.source_artifact_ids == (artifact_id,)
    assert audit.turnover == Decimal(str(float(weight)))
