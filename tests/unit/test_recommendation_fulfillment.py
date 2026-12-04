from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from astock.investor_orchestration.closure import (
    InvestmentClosureState,
    InvestmentRequestClosurePolicy,
)
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.models import (
    CapabilityRunStatus,
    recommendation_quantity_targets,
    requested_recommendation_count,
)
from astock.investor_orchestration.recommendation_fulfillment import (
    RecommendationFulfillmentAssessment,
    RecommendationFulfillmentService,
    RecommendationFulfillmentState,
)
from tests.unit.test_full_research_recommendation import NOW, _build_receipt, _request
from tests.unit.test_investment_request_closure import _coverage, _plan


def test_broad_recommendation_without_quantity_has_no_quota() -> None:
    request = _request("请向我推荐现在可买的股票", request_id="breadth-default")
    assert recommendation_quantity_targets(request.raw_text) == (0, 0)
    assert "recommendation_minimum_actionable" not in request.metadata
    assert "recommendation_target_actionable" not in request.metadata
    contract = FullResearchRecommendationService().request_contract(request)
    assert contract.requested_count is None


def test_explicit_counts_override_defaults_and_single_stock_has_no_quota() -> None:
    explicit = _request("请推荐三只股票", request_id="breadth-explicit")
    assert requested_recommendation_count(explicit.raw_text) == 3
    assert explicit.metadata["recommendation_minimum_actionable"] == 3
    assert explicit.metadata["recommendation_target_actionable"] == 3
    chinese = _request("请推荐五只股票", request_id="breadth-five")
    assert chinese.metadata["recommendation_target_actionable"] == 5

    single = _request("湖南黄金现在能买吗？", request_id="single-stock")
    assert recommendation_quantity_targets(single.raw_text) is None
    assert "recommendation_minimum_actionable" not in single.metadata
    assert FullResearchRecommendationService().request_contract(single).requested_count is None


def test_only_current_immediate_formal_positions_count_as_actionable() -> None:
    service = FullResearchRecommendationService()
    broad = _request("请推荐现在可买的股票", request_id="actionable-five")
    receipt = _build_receipt(service, broad, candidate_count=3)
    assert RecommendationFulfillmentService._actionable(receipt) == tuple(
        sorted(receipt.portfolio.positions[index].instrument_id for index in range(3))
    )
    immediate, conditional = RecommendationFulfillmentService._actionability(receipt)
    assert len(immediate) == 3
    assert conditional == ()

    watch = _build_receipt(
        service,
        _request("请推荐现在可买的股票", request_id="watch-only"),
        candidate_count=5,
        all_ineligible=True,
        ineligible_reason="COMMITTEE_WATCH",
    )
    assert RecommendationFulfillmentService._actionable(watch) == ()

    stale = _build_receipt(
        service,
        _request("请推荐现在可买的股票", request_id="stale-quote"),
        candidate_count=3,
        stale_quote=True,
    )
    immediate, conditional = RecommendationFulfillmentService._actionability(stale)
    assert immediate == ()
    assert len(conditional) == 3
    assert RecommendationFulfillmentService._actionable(stale) == ()
    assert len(RecommendationFulfillmentService._research_allocations(stale)) == 3
    for contract in (
        stale.request_contract.model_copy(update={"current_recommendation": False}),
        stale.request_contract.model_copy(update={"decision_context": "EXISTING_HOLDING"}),
    ):
        outside_scope = stale.model_copy(update={"request_contract": contract})
        assert RecommendationFulfillmentService._research_allocations(outside_scope) == ()
    unpublishable = stale.model_copy(update={
        "publication": stale.publication.model_copy(update={
            "formal_recommendation_allowed": False,
        }),
    })
    assert RecommendationFulfillmentService._research_allocations(unpublishable) == ()

    fresh_but_outside_range = _build_receipt(
        service,
        _request("请推荐现在可买的股票", request_id="fresh-outside-entry-range"),
        candidate_count=3,
    )
    first = fresh_but_outside_range.execution_plans[0]
    assert first.buy_range_high is not None
    shifted = first.model_copy(
        update={"reference_price": first.buy_range_high + Decimal("1")}
    )
    fresh_but_outside_range = fresh_but_outside_range.model_copy(
        update={
            "execution_plans": (shifted, *fresh_but_outside_range.execution_plans[1:])
        }
    )
    immediate, conditional = RecommendationFulfillmentService._actionability(
        fresh_but_outside_range
    )
    assert fresh_but_outside_range.execution_plans[0].instrument_id not in immediate
    assert fresh_but_outside_range.execution_plans[0].instrument_id in conditional


def test_mixed_quote_publication_permission_reaches_fulfillment(monkeypatch) -> None:
    request = _request("请推荐现在可买的股票", request_id="mixed-current-quotes")
    producer = FullResearchRecommendationService()
    fresh = _build_receipt(producer, request, candidate_count=2)
    stale = _build_receipt(producer, request, candidate_count=2, stale_quote=True)
    execution = (fresh.execution_plans[0], stale.execution_plans[1])
    assert execution[0].quote_is_fresh_at(NOW)
    assert not execution[1].quote_is_fresh_at(NOW)
    publication = producer.publication_decision(
        fresh.dag, fresh.source_snapshot, fresh.portfolio, fresh.risk_audit,
        execution, fresh.candidate_rankings,
    )
    assert publication.formal_recommendation_allowed
    assert not publication.instant_trade_parameters_allowed
    receipt = fresh.model_copy(update={
        "execution_plans": execution, "publication": publication,
    })
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        item.model_copy(update={
            "status": CapabilityRunStatus.COMPLETED,
            "artifact_ids": ("RecommendationResearchReceipt:mixed-current-quotes",),
        }) if item.capability_id == "FULL_RESEARCH_GATE" else item
        for item in coverage.records
    )})
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: receipt)
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (SimpleNamespace(
        report_id="exhausted", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=0, seeds=(),
    ),))
    result = service.assess(request, coverage, at=NOW)
    assert result is not None and result.satisfied
    assert len(result.research_allocation_instruments) == 2
    assert result.immediate_actionable_instruments == ()
    assert result.actionable_instruments == ()
    assert result.near_term_conditional_instruments == result.research_allocation_instruments


def _fulfillment(
    request_id: str, *, satisfied: bool, actionable: tuple[str, ...] = ()
) -> RecommendationFulfillmentAssessment:
    return RecommendationFulfillmentAssessment(
        request_id=request_id,
        minimum_actionable_count=3,
        target_actionable_count=5,
        actionable_instruments=actionable,
        state=(
            RecommendationFulfillmentState.SATISFIED
            if satisfied
            else RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH
        ),
        satisfied=satisfied,
        next_action=(
            "PUBLISH_VERIFIED_RECOMMENDATION"
            if satisfied
            else "GENERATE_NEXT_SEED_BATCH_WITH_EXCLUSIONS"
        ),
    )


def test_terminal_capabilities_cannot_publish_broad_result_below_minimum() -> None:
    request = _request("请向我推荐现在可买的股票", request_id="closure-breadth")
    plan = _plan(request)
    coverage = _coverage(request, plan)
    decision = InvestmentRequestClosurePolicy.evaluate(
        request,
        plan,
        coverage,
        recommendation_fulfillment=_fulfillment(request.request_id, satisfied=False),
    )
    assert decision.state is InvestmentClosureState.CONTINUE_AUTOMATICALLY
    assert decision.same_request_continuation_required
    assert decision.investment_conclusion_blocked
    assert not decision.investor_view_allowed

    satisfied = InvestmentRequestClosurePolicy.evaluate(
        request,
        plan,
        coverage,
        recommendation_fulfillment=_fulfillment(
            request.request_id,
            satisfied=True,
            actionable=("600001.XSHG", "600002.XSHG", "600003.XSHG"),
        ),
    )
    assert satisfied.state is InvestmentClosureState.READY_FOR_INVESTOR_VIEW
    assert satisfied.investor_view_allowed
    assert satisfied.recommendation_fulfillment is not None


def test_three_actionable_names_still_require_a_formal_full_market_universe(
    monkeypatch,
) -> None:
    request = _request("请向我推荐现在可买的股票", request_id="formal-universe-required")
    plan = _plan(request)
    coverage = _coverage(request, plan)
    records = []
    for record in coverage.records:
        if record.capability_id == "FULL_RESEARCH_GATE":
            record = record.model_copy(
                update={
                    "status": CapabilityRunStatus.COMPLETED,
                    "artifact_ids": ("RecommendationResearchReceipt:test",),
                }
            )
        records.append(record)
    coverage = coverage.model_copy(update={"records": tuple(records)})
    receipt = _build_receipt(
        FullResearchRecommendationService(),
        request,
        candidate_count=3,
    )
    fulfillment = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: receipt)

    partial = SimpleNamespace(
        report_id="partial-seeds",
        formal_full_market_coverage_allowed=False,
        excluded_company_ids=(), screening_denominator_complete=True,
        remaining_market_candidate_count=None, seeds=(),
    )
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (partial,))
    blocked = fulfillment.assess(request, coverage, at=NOW)
    assert blocked is not None
    assert blocked.state is RecommendationFulfillmentState.RECOVER_FORMAL_UNIVERSE
    assert not blocked.satisfied
    assert len(blocked.actionable_instruments) == 3

    formal = SimpleNamespace(
        report_id="formal-seeds",
        formal_full_market_coverage_allowed=True,
        excluded_company_ids=(), screening_denominator_complete=True,
        remaining_market_candidate_count=0, seeds=(),
    )
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (formal,))
    ready = fulfillment.assess(request, coverage, at=NOW)
    assert ready is not None
    assert ready.state is RecommendationFulfillmentState.SATISFIED
    assert ready.satisfied
    assert len(ready.actionable_instruments) == 3
    formal.screening_denominator_complete = False
    unscreened = fulfillment.assess(request, coverage, at=NOW)
    assert unscreened and unscreened.state is RecommendationFulfillmentState.RECOVER_FORMAL_UNIVERSE
    formal.screening_denominator_complete = True
    unpriced = SimpleNamespace(
        company_id="600099", seed_id="new-seed", current_price=None, research_priority_score=0.9
    )
    formal.seeds = (unpriced,)
    formal.remaining_market_candidate_count = 5000
    residual = fulfillment.assess(request, coverage, at=NOW)
    assert residual and residual.satisfied
    assert residual.next_action == "PUBLISH_VERIFIED_RECOMMENDATION"
    capped_request = request.model_copy(update={
        "metadata": {"portfolio_assumptions": {"max_single_weight": 0.25}},
    })
    capped = _build_receipt(FullResearchRecommendationService(), capped_request)
    (position,) = capped.portfolio.positions
    nominal = position.reference_price * position.target_shares
    fees_and_slippage = position.estimated_cost + position.estimated_slippage
    assert nominal == capped.portfolio.capital * Decimal("0.25")
    assert fees_and_slippage > 0
    assert position.target_amount == nominal + fees_and_slippage
    assert capped.portfolio.cash == capped.portfolio.capital - nominal - fees_and_slippage
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: capped)
    capped_result = fulfillment.assess(capped_request, coverage, at=NOW)
    assert capped_result and not capped_result.satisfied
    assert capped_result.state is RecommendationFulfillmentState.EXPAND_EXISTING_SEEDS
    assert capped_result.next_candidate_ids == ("600099",)
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: receipt)
    # The full-investment receipt already priced every additional unit of its basket.
    # A remainder must not force deep research of an otherwise screened market.
    legacy = receipt.model_copy(update={
        "portfolio": receipt.portfolio.model_copy(update={"allocation_audit": {}}),
    })
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: legacy)
    legacy_residual = fulfillment.assess(request, coverage, at=NOW)
    assert legacy_residual and not legacy_residual.satisfied
    assert legacy_residual.next_candidate_ids == ("600099",)
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: receipt)
    formal.screening_denominator_complete = False
    unscanned = fulfillment.assess(request, coverage, at=NOW)
    assert unscanned and not unscanned.satisfied
    formal.screening_denominator_complete = True
    monkeypatch.setattr(fulfillment, "_actionability", lambda *_, **__: ((), ("600001.XSHG",)))
    conditional = fulfillment.assess(request, coverage, at=NOW)
    assert conditional and conditional.satisfied and not conditional.actionable_instruments
    assert len(conditional.research_allocation_instruments) == 3
    assert conditional.near_term_conditional_instruments == ("600001.XSHG",)


@pytest.mark.parametrize("scope_kind", ["exact", "missing", "wrong_market"])
def test_explicit_scope_does_not_expand_to_affordable_outside_seeds(
    monkeypatch, scope_kind: str,
) -> None:
    from astock.schemas import Market

    request = _request("只在指定证券内选择至多4个标的", request_id="scoped-fulfillment")
    entities = {
        "exact": ("600001", "600002"),
        "missing": ("600001", "600002", "600003"),
        "wrong_market": ("600001.XSHE", "600002"),
    }[scope_kind]
    request = type(request).model_validate({
        **request.model_dump(), "entity_ids": entities,
        "recommendation_count": 4, "recommendation_minimum_count": 0,
    })
    receipt = _build_receipt(FullResearchRecommendationService(), request, candidate_count=2)
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        item.model_copy(update={
            "status": CapabilityRunStatus.COMPLETED,
            "artifact_ids": ("RecommendationResearchReceipt:scoped-test",),
        }) if item.capability_id == "FULL_RESEARCH_GATE" else item
        for item in coverage.records
    )})
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: receipt)
    seeds = tuple(SimpleNamespace(
        company_id=code, market=Market.XSHG, seed_id=code, current_price=Decimal("0.01"),
        research_priority_score=0.9,
    ) for code in ("600001", "600002", "600003", "600099"))
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (SimpleNamespace(
        report_id="broad-origin", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=("600099",),
        remaining_market_candidate_count=100, seeds=seeds,
    ),))
    result = service.assess(request, coverage, at=NOW)
    assert result is not None
    if scope_kind == "exact":
        assert result.satisfied and result.next_candidate_ids == ()
        assert result.state is RecommendationFulfillmentState.SATISFIED
        assert len(result.research_allocation_instruments) == 2
    else:
        assert not result.satisfied
        assert result.state is RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH


def test_semantic_quantity_bounds_preserve_legacy_range_and_reject_conflicts() -> None:
    request = _request("最后挑出不超过4个标的，合计8万本金的投资组合")
    assert "recommendation_minimum_count" not in request.model_dump()
    legacy = type(request).model_validate({
        **request.model_dump(),
        "metadata": {
            **request.metadata,
            "recommendation_minimum_actionable": 0,
            "recommendation_target_actionable": 4,
        },
    })
    assert legacy.requested_stock_count() == 4
    assert FullResearchRecommendationService().request_contract(legacy).requested_count == 4
    assert RecommendationFulfillmentService._targets(legacy) == (0, 4)
    for invalid in (
        {"recommendation_count": 4, "recommendation_minimum_count": 5},
        {"recommendation_minimum_count": 0},
        {
            "recommendation_count": 4, "recommendation_minimum_count": 0,
            "metadata": {"recommendation_minimum_actionable": 4},
        },
    ):
        with pytest.raises(ValueError, match="recommendation bounds"):
            type(request).model_validate({**request.model_dump(), **invalid})


@pytest.mark.parametrize("minimum, expected_satisfied", [(0, True), (4, False)])
@pytest.mark.parametrize("total_cap", ["1", "0.5"])
def test_at_most_four_preserves_full_budget_without_requiring_four_names(
    monkeypatch, minimum: int, expected_satisfied: bool, total_cap: str,
) -> None:
    text = ("最后挑出不超过4个标的，合计8万本金的投资组合"
            if minimum == 0 else "请挑出4个标的，合计8万本金的投资组合")
    request = _request(text, request_id=f"upper-four-{minimum}")
    request = type(request).model_validate({
        **request.model_dump(), "recommendation_count": 4,
        "recommendation_minimum_count": minimum,
        "metadata": {
            **request.metadata,
            "portfolio_assumptions": {
                "capital_rmb": "80000",
                "max_total_equity_weight": total_cap,
            },
        },
    })
    plan = _plan(request)
    coverage = _coverage(request, plan)
    coverage = coverage.model_copy(update={"records": tuple(
        item.model_copy(update={
            "status": CapabilityRunStatus.COMPLETED,
            "artifact_ids": ("RecommendationResearchReceipt:test",),
        }) if item.capability_id == "FULL_RESEARCH_GATE" else item
        for item in coverage.records
    )})
    receipt = _build_receipt(FullResearchRecommendationService(), request, candidate_count=2)
    assert receipt.portfolio.capital == Decimal("80000")
    assert len(receipt.portfolio.positions) == 2
    assert receipt.portfolio.allocation_audit["selected_index"] is not None
    target_budget = receipt.portfolio.capital * Decimal(total_cap) / 2
    assert all(p.sizing and p.sizing.budget_before_rounding == target_budget
               for p in receipt.portfolio.positions)
    assert receipt.portfolio.cash > 0
    if total_cap == "0.5":
        assert receipt.portfolio.cash >= Decimal("40000")
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: receipt)
    more_supply = SimpleNamespace(
        report_id="formal-more-supply", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=20,
        seeds=(SimpleNamespace(
            company_id="600099", seed_id="more-seed", current_price=None,
            research_priority_score=0.9,
        ),),
    )
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (more_supply,))
    result = service.assess(request, coverage, at=NOW)
    assert result is not None
    assert result.satisfied is expected_satisfied
    if expected_satisfied:
        assert result.next_action == "PUBLISH_VERIFIED_RECOMMENDATION"
    else:
        assert result.state is RecommendationFulfillmentState.EXPAND_EXISTING_SEEDS


@pytest.mark.parametrize("mismatch", ["historical", "holding", "principal"])
def test_exhausted_supply_cannot_hide_a_different_frozen_mandate(monkeypatch, mismatch) -> None:
    request = _request("请推荐现在可买的股票", request_id="mandate-mismatch")
    receipt = _build_receipt(FullResearchRecommendationService(), request)
    contract = receipt.request_contract
    if mismatch == "historical":
        contract = contract.model_copy(update={"current_recommendation": False})
    elif mismatch == "holding":
        contract = contract.model_copy(update={"decision_context": "EXISTING_HOLDING"})
    else:
        contract = contract.model_copy(update={
            "portfolio_assumptions": contract.portfolio_assumptions.model_copy(update={
                "capital_rmb": Decimal("80000"),
            }),
        })
    mismatched = receipt.model_copy(update={"request_contract": contract})
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        item.model_copy(update={
            "status": CapabilityRunStatus.COMPLETED,
            "artifact_ids": ("RecommendationResearchReceipt:other-mandate",),
        }) if item.capability_id == "FULL_RESEARCH_GATE" else item
        for item in coverage.records
    )})
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: mismatched)
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (SimpleNamespace(
        report_id="exhausted", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=0, seeds=(),
    ),))
    result = service.assess(request, coverage, at=NOW)
    assert result is not None and not result.satisfied
    assert result.state is RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH
    assert result.actionable_instruments == ()


@pytest.mark.parametrize("mixed_expiry", [False, True])
def test_reused_receipt_loses_only_immediate_permission_after_quote_expiry(
    monkeypatch, mixed_expiry: bool,
) -> None:
    request = _request("请推荐现在可买的股票", request_id="delayed-read")
    producer = FullResearchRecommendationService()
    receipt = _build_receipt(producer, request, candidate_count=2)
    if mixed_expiry:
        earlier = receipt.execution_plans[0]
        earlier = type(earlier).model_validate({
            **earlier.model_dump(),
            "quote_observed_at": earlier.quote_observed_at - timedelta(seconds=1),
            "quote_available_to_system_at": (
                earlier.quote_available_to_system_at - timedelta(seconds=1)
            ),
        })
        receipt = producer.seal_receipt({
            **receipt.model_dump(),
            "execution_plans": (earlier, receipt.execution_plans[1]),
        })
    execution = receipt.execution_plans[0]
    assert execution.quote_fresh and execution.instant_quantity_allowed
    expires_at = execution.quote_observed_at + timedelta(
        seconds=execution.quote_freshness_sla_seconds,
    )
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        item.model_copy(update={
            "status": CapabilityRunStatus.REUSED,
            "artifact_ids": ("RecommendationResearchReceipt:delayed",),
        }) if item.capability_id == "FULL_RESEARCH_GATE" else item
        for item in coverage.records
    )})
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: receipt)
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (SimpleNamespace(
        report_id="exhausted", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=0, seeds=(),
    ),))
    fresh = service.assess(request, coverage, at=expires_at)
    stale = service.assess(request, coverage, at=expires_at + timedelta(microseconds=1))
    assert fresh is not None and fresh.satisfied and fresh.actionable_instruments
    assert stale is not None and stale.satisfied and not stale.actionable_instruments
    assert stale.research_allocation_instruments == fresh.research_allocation_instruments
    assert stale.near_term_conditional_instruments == fresh.actionable_instruments
    if mixed_expiry:
        assert receipt.execution_plans[1].quote_is_fresh_at(
            expires_at + timedelta(microseconds=1),
        )
    assert receipt.publication.instant_trade_parameters_allowed
    assert receipt.execution_plans[0].quote_fresh  # The original sealed fact stays immutable.


def test_fulfillment_distinguishes_universe_recovery_from_more_candidates(monkeypatch) -> None:
    request = _request("请推荐三只股票", request_id="funnel-state")
    plan = _plan(request)
    coverage = _coverage(request, plan)
    records = []
    for record in coverage.records:
        if record.capability_id == "FULL_RESEARCH_GATE":
            record = record.model_copy(
                update={
                    "status": CapabilityRunStatus.COMPLETED,
                    "artifact_ids": ("RecommendationResearchReceipt:test",),
                }
            )
        records.append(record)
    coverage = coverage.model_copy(update={"records": tuple(records)})
    receipt = _build_receipt(
        FullResearchRecommendationService(),
        request,
        candidate_count=2,
        all_ineligible=True,
        ineligible_reason="COMMITTEE_WATCH",
    )
    fulfillment = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: receipt)

    partial_report = SimpleNamespace(
        report_id="partial-seeds",
        formal_full_market_coverage_allowed=False,
        excluded_company_ids=(), screening_denominator_complete=True,
        remaining_market_candidate_count=None, seeds=(),
    )
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (partial_report,))
    partial = fulfillment.assess(request, coverage, at=NOW)
    assert partial is not None
    assert partial.state is RecommendationFulfillmentState.RECOVER_FORMAL_UNIVERSE
    assert partial.actionable_instruments == ()
    assert set(partial.watch_instruments) == set(receipt.candidate_universe)

    duplicate_seed = SimpleNamespace(company_id="600001", research_priority_score=0.99)
    next_seed = SimpleNamespace(
        company_id="600099", seed_id="seed-next", current_price=None, research_priority_score=0.91
    )
    formal_report = SimpleNamespace(
        report_id="formal-seeds",
        formal_full_market_coverage_allowed=True,
        excluded_company_ids=(), screening_denominator_complete=True,
        remaining_market_candidate_count=4,
        seeds=(duplicate_seed, next_seed),
    )
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (formal_report,))
    more = fulfillment.assess(request, coverage, at=NOW)
    assert more is not None
    assert more.state is RecommendationFulfillmentState.EXPAND_EXISTING_SEEDS
    assert more.next_candidate_ids == ("600099",)
    assert "600001" in more.next_seed_exclusions
    assert "600002" in more.next_seed_exclusions
    assert all(len(value) == 6 and value.isdigit() for value in more.next_seed_exclusions)

    empty = SimpleNamespace(
        report_id="formal-seeds", formal_full_market_coverage_allowed=True,
        excluded_company_ids=(), screening_denominator_complete=True,
        remaining_market_candidate_count=None, seeds=()
    )
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (empty,))
    unproved = fulfillment.assess(request, coverage, at=NOW)
    assert unproved and unproved.state is RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH
    gap = receipt.candidate_rankings[0].model_copy(update={
        "rejection_reasons": ("FUNDAMENTAL_HISTORY_INCOMPLETE",)
    })
    incomplete = receipt.model_copy(update={
        "candidate_rankings": (gap, *receipt.candidate_rankings[1:]),
    })
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: incomplete)
    empty.remaining_market_candidate_count = 200
    next_page = fulfillment.assess(request, coverage, at=NOW)
    assert next_page and next_page.state is RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH
    empty.remaining_market_candidate_count = 0
    refresh = fulfillment.assess(request, coverage, at=NOW)
    assert refresh and refresh.state is RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: receipt)
    exhausted = fulfillment.assess(request, coverage, at=NOW)
    assert exhausted is not None and exhausted.satisfied
    assert exhausted.actionable_instruments == ()
    assert exhausted.next_action == "PUBLISH_AVAILABLE_SUPPLY_AND_CASH"
    first_page = SimpleNamespace(
        report_id="page-one", screening_scope_hash="1" * 64,
        formal_full_market_coverage_allowed=True, screening_denominator_complete=True,
        excluded_company_ids=(), remaining_market_candidate_count=1,
        seeds=(SimpleNamespace(company_id="600001"),),
    )
    last_page = SimpleNamespace(
        report_id="page-two", screening_scope_hash=first_page.screening_scope_hash,
        formal_full_market_coverage_allowed=True, screening_denominator_complete=True,
        excluded_company_ids=("600001",), remaining_market_candidate_count=0,
        seeds=(SimpleNamespace(company_id="600002"),),
    )
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (last_page, first_page))
    complete = fulfillment.assess(request, coverage, at=NOW)
    assert complete and complete.satisfied
    last_page.screening_scope_hash = "2" * 64
    different = fulfillment.assess(request, coverage, at=NOW)
    assert different and different.state is RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH
    last_page.screening_scope_hash = first_page.screening_scope_hash
    first_page.remaining_market_candidate_count = 2
    gap_page = fulfillment.assess(request, coverage, at=NOW)
    assert gap_page and gap_page.state is RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH


@pytest.mark.parametrize("damage", ["fabricated-index", "legal-increase", "different-principal"])
def test_audit_cannot_publish_an_unverified_allocation_even_after_seed_exhaustion(
    monkeypatch, damage: str,
) -> None:
    from copy import deepcopy

    from astock.portfolio.selection import evaluate_frozen_selection

    request = _request(
        "请推荐至多4个标的，本金8万元", request_id="invalid-deployment",
        intent="FULL_RESEARCH_RECOMMENDATION",
    )
    producer = FullResearchRecommendationService()
    receipt = _build_receipt(producer, request, candidate_count=2)
    portfolio = receipt.portfolio
    audit = deepcopy(portfolio.allocation_audit)
    if damage == "different-principal":
        smaller_request = _request(
            "请推荐至多4个标的，本金4万元", request_id="smaller-valid-portfolio",
            intent="FULL_RESEARCH_RECOMMENDATION",
        )
        smaller = _build_receipt(producer, smaller_request, candidate_count=2)
        assert receipt.request_contract.portfolio_assumptions.capital_rmb == Decimal("80000")
        assert smaller.request_contract.portfolio_assumptions.capital_rmb == Decimal("40000")
        assert producer._verify_full_investment_allocation(smaller, require_current=True)
        portfolio = smaller.portfolio
        audit = deepcopy(portfolio.allocation_audit)
        assert Decimal(str(audit["capital"])) == portfolio.capital == Decimal("40000")
    elif damage == "fabricated-index":
        audit["selected_index"] = len(audit["alternatives"])
    else:
        assets = producer._verify_full_investment_allocation(receipt, require_current=True)
        first, *rest = portfolio.positions
        assert first.sizing is not None
        quantities = {position.instrument_id: position.target_shares for position in (first, *rest)}
        quantities[first.instrument_id] -= first.sizing.research_lot
        less = evaluate_frozen_selection(
            assets, quantities, capital=portfolio.capital, max_count=int(audit["max_count"]),
            min_count=int(audit["min_count"]), max_total=Decimal(str(audit["max_total"])),
            max_single=Decimal(str(audit["max_single"])),
            max_industry=Decimal(str(audit["max_industry"])),
            fee_rate=Decimal(str(audit["cost_rate"])),
            slippage_rate=Decimal(str(audit["slippage_rate"])),
        )
        key = first.instrument_id
        cost = less.notional[key] + less.fees[key] + less.slippage[key]
        revised = first.model_copy(update={
            "target_shares": quantities[key], "target_amount": cost,
            "target_weight": cost / portfolio.capital, "estimated_cost": less.fees[key],
            "estimated_slippage": less.slippage[key],
            "sizing": first.sizing.model_copy(update={"budget_before_rounding": cost}),
        })
        audit["alternatives"][audit["selected_index"]] = less.summary()
        portfolio = type(portfolio).model_validate({
            **portfolio.model_dump(), "positions": (revised, *rest),
            "cash": less.cash, "cash_weight": less.cash / portfolio.capital,
        })
        assert less.cash > receipt.portfolio.cash
    forged = receipt.model_copy(update={
        "portfolio": portfolio.model_copy(update={"allocation_audit": audit}),
    })
    assert forged.request_contract == receipt.request_contract
    with pytest.raises(ValueError, match="legal increase|index|capital"):
        producer._verify_full_investment_allocation(forged, require_current=True)
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        part.model_copy(update={"status": CapabilityRunStatus.REUSED,
                                "artifact_ids": (receipt.receipt_id,)})
        if part.capability_id == "FULL_RESEARCH_GATE" else part for part in coverage.records
    )})
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: forged)
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (SimpleNamespace(
        report_id="exhausted", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=0, seeds=(),
    ),))
    result = service.assess(request, coverage, at=NOW)
    assert result is not None and not result.satisfied
    assert result.state is RecommendationFulfillmentState.REFRESH_CURRENT_RESEARCH


def test_known_affordable_seed_keeps_unfilled_slots_open_after_cash_rounding(monkeypatch) -> None:
    from astock.schemas.market import Market
    from astock.schemas.research_seeds import ResearchSeedOrigin
    from tests.unit import test_full_research_recommendation as research_fixture
    from tests.unit.test_candidate_promotion import _seed

    producer = FullResearchRecommendationService()
    request = _request(
        "本金8万元，最后挑出不超过4个标的", request_id="priced-residual-seed",
        intent="FULL_RESEARCH_RECOMMENDATION",
    )
    request = type(request).model_validate({
        **request.model_dump(), "recommendation_count": 4, "recommendation_minimum_count": 0,
    })
    original_valuation = research_fixture._valuation

    def high_priced_valuation(code):
        original = original_valuation(code)
        return type(original).model_validate({
            **original.model_dump(), "current_price": original.current_price * 45,
            "scenarios": tuple(scenario.model_copy(update={
                "per_share_value": scenario.per_share_value * 45,
            }) for scenario in original.scenarios),
        })

    monkeypatch.setattr(research_fixture, "_valuation", high_priced_valuation)
    receipt = _build_receipt(producer, request, candidate_count=1)
    (position,) = receipt.portfolio.positions
    assert (position.reference_price, position.target_shares) == (Decimal("450"), 100)
    assert position.target_amount == Decimal("45090") and receipt.portfolio.cash == Decimal("34910")
    assert receipt.portfolio.allocation_audit["selected_index"] is not None
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        part.model_copy(update={"status": CapabilityRunStatus.REUSED,
                                "artifact_ids": (receipt.receipt_id,)})
        if part.capability_id == "FULL_RESEARCH_GATE" else part for part in coverage.records
    )})
    service = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    monkeypatch.setattr(service, "_receipt", lambda *_: receipt)
    seed = _seed("600099", origins=[ResearchSeedOrigin.MARKET])
    page = SimpleNamespace(
        report_id="formal-next-candidate", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=20, seeds=(),
    )
    monkeypatch.setattr(service, "_seed_reports", lambda *_: (page,))
    for price, market, can_afford in (
        (10.0, Market.XSHG, True), (450.0, Market.XSHG, False),
        (None, Market.XSHG, None), (10.0, Market.INDEX, None),
    ):
        candidate = seed.model_copy(update={"market": market, "current_price": price})
        page.seeds = (candidate,)
        priced = producer.priced_seed_affordability(
            receipt.request_contract, [candidate], available_cash=receipt.portfolio.cash,
        )
        assert priced.get(candidate.seed_id) is can_afford
        result = service.assess(request, coverage, at=NOW)
        assert result is not None
        if can_afford:
            assert not result.satisfied
            assert result.state is RecommendationFulfillmentState.EXPAND_EXISTING_SEEDS
            assert result.next_candidate_ids == (candidate.company_id,)
        else:
            assert result.satisfied
            assert result.next_action == "PUBLISH_VERIFIED_RECOMMENDATION"
