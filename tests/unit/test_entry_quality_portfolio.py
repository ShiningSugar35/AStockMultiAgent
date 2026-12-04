from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.models import InvestorRequestEnvelope
from astock.schemas.entry_quality import EntryQualityState
from astock.schemas.full_research import (
    CandidateRankingEntry,
    FactorSnapshot,
    RecommendationValuationSnapshot,
    ValuationScenario,
)

INSTRUMENT_ID = "600001.XSHG"


def _factor() -> FactorSnapshot:
    return FactorSnapshot(
        instrument_id=INSTRUMENT_ID,
        value=Decimal("0.5"),
        quality=Decimal("0.5"),
        growth=Decimal("0.5"),
        momentum=Decimal("0.5"),
        low_volatility=Decimal("0.5"),
        liquidity=Decimal("0.5"),
        size=Decimal("0.5"),
        earnings_revision=Decimal("0.5"),
        profitability=Decimal("0.5"),
        crowding=Decimal("0.5"),
    )


def _candidate(entry_state: EntryQualityState | None) -> CandidateRankingEntry:
    return CandidateRankingEntry(
        instrument_id=INSTRUMENT_ID,
        industry_id="INDUSTRY-A",
        expected_return=Decimal("0.20"),
        downside=Decimal("0.15"),
        quality=Decimal("0.80"),
        valuation=Decimal("0.25"),
        catalyst=Decimal("0.50"),
        macro_fit=Decimal("0.60"),
        industry_fit=Decimal("1"),
        entry_quality_state=entry_state,
        entry_quality_score=Decimal("0.40") if entry_state else None,
        entry_timing_risk=entry_state is EntryQualityState.EXTENDED,
        momentum=Decimal("0.50"),
        liquidity=Decimal("0.80"),
        accounting_risk=Decimal("0.10"),
        governance_risk=Decimal("0.10"),
        evidence_confidence=Decimal("0.90"),
        eligible=True,
        factor_snapshot=_factor(),
    )


def _valuation() -> RecommendationValuationSnapshot:
    return RecommendationValuationSnapshot(
        instrument_id=INSTRUMENT_ID,
        method_family="MULTI_LENS",
        methods=("DCF", "PE"),
        current_price=Decimal("10"),
        scenarios=(
            ValuationScenario(
                scenario="BEAR",
                per_share_value=Decimal("8"),
                probability=Decimal("0.2"),
                expected_return=Decimal("-0.2"),
            ),
            ValuationScenario(
                scenario="BASE",
                per_share_value=Decimal("12"),
                probability=Decimal("0.5"),
                expected_return=Decimal("0.2"),
            ),
            ValuationScenario(
                scenario="BULL",
                per_share_value=Decimal("15"),
                probability=Decimal("0.3"),
                expected_return=Decimal("0.5"),
            ),
        ),
        expected_return_mean=Decimal("0.21"),
        expected_return_downside=Decimal("-0.2"),
        margin_of_safety=Decimal("0.1666666667"),
        source_artifact_ids=("valuation:test",),
        source_object_hashes=("a" * 64,),
    )


def test_entry_quality_keeps_eligible_single_position_fully_invested() -> None:
    service = FullResearchRecommendationService()
    request = InvestorRequestEnvelope.model_validate(
        {
            "request_id": "entry-quality-sizing",
            "idempotency_key": "entry-quality-sizing",
            "question_time": datetime(2026, 9, 11, 1, tzinfo=UTC),
            "user_timezone": "Asia/Shanghai",
            "raw_text": "本金100万元，推荐股票",
            "normalized_intent": "FULL_RESEARCH_RECOMMENDATION",
            "side_effect": "READ",
        }
    )
    contract = service.request_contract(request)
    valuation = _valuation()
    portfolios = [
        service.build_portfolio(contract, [_candidate(state)], [valuation])
        for state in (None, EntryQualityState.EXTENDED)
    ]
    base, extended = (portfolio.positions[0] for portfolio in portfolios)

    assert base.sizing is not None and extended.sizing is not None
    assert base.sizing.entry_multiplier == 1
    assert extended.sizing.entry_multiplier == Decimal("0.5")
    for portfolio in portfolios:
        position, = portfolio.positions
        assert position.sizing is not None
        assert position.sizing.allocation_mode == "FULL_INVESTMENT"
        assert position.sizing.budget_before_rounding == portfolio.capital == 1000000
        assert position.target_shares == 99800
        assert position.target_amount == 999996
        assert position.target_weight == Decimal("0.999996")
        assert portfolio.cash == 4
        assert position.target_amount + portfolio.cash == portfolio.capital

    watch = _candidate(EntryQualityState.ATTRACTIVE_DISLOCATION).model_copy(
        update={"eligible": False, "rejection_reasons": ("COMMITTEE_WATCH",)}
    )
    excluded = service.build_portfolio(contract, [watch], [valuation])
    assert not excluded.positions and excluded.cash == 1000000


@pytest.mark.parametrize(
    ("max_single", "budget", "shares", "amount", "cash"),
    [("1", 600000, 59800, 599196, 400804), ("0.3", 300000, 30000, 300600, 699400)],
)
def test_single_position_budget_respects_investable_capital_and_position_cap(
    max_single: str, budget: int, shares: int, amount: int, cash: int,
) -> None:
    service = FullResearchRecommendationService()
    request = InvestorRequestEnvelope.model_validate({
        "request_id": f"entry-budget-{max_single}",
        "idempotency_key": f"entry-budget-{max_single}",
        "question_time": datetime(2026, 9, 11, 1, tzinfo=UTC),
        "user_timezone": "Asia/Shanghai",
        "raw_text": "本金100万元，推荐股票",
        "normalized_intent": "FULL_RESEARCH_RECOMMENDATION",
        "side_effect": "READ",
        "metadata": {"portfolio_assumptions": {
            "max_total_equity_weight": "0.6", "max_single_weight": max_single,
        }},
    })
    portfolio = service.build_portfolio(
        service.request_contract(request), [_candidate(None)], [_valuation()],
    )
    position, = portfolio.positions
    assert position.sizing is not None
    assert position.sizing.budget_before_rounding == budget
    assert position.target_shares == shares
    assert position.target_amount == amount
    assert portfolio.cash == cash
    assert position.target_amount + portfolio.cash == portfolio.capital == 1000000
