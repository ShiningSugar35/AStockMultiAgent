"""Exercise the real transition consumer with recorded canonical-reader responses."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import numpy as np
import pytest

from astock.investor_orchestration.models import LaneSnapshot, PortfolioLane, PositionView
from astock.portfolio.allocation import project_scores, revalidate_implementation
from astock.schemas.portfolio import (
    PortfolioAllocationConstraints,
    PortfolioAnalysisReport,
    PortfolioCandidateInput,
    PortfolioConstructionReport,
    PortfolioConstructionRequest,
)
from astock.schemas.portfolio_decision import PortfolioImplementationCostInput
from tests.unit.test_allocation_context import context as allocation_context
from tests.unit.test_portfolio_decision import (
    AS_OF,
    _register_model,
    _register_official_capture,
    _transition_fixture,
)


def inputs(
    tmp_path, monkeypatch, *, held=.02, target=.1, available=True,
    drift=False, cap=.25, nav_fen=10_000_000, available_by_symbol=None,
):
    service, request = _transition_fixture(tmp_path)
    nav = nav_fen
    quantity = round(held*nav/1000)
    quantities = {"600000": quantity, "600001": quantity}
    request = request.model_copy(update={
        "portfolio_nav_fen": nav, "current_quantities": quantities,
        "implementation_account_id": "recorded-account", "implementation_lane": "PAPER",
    })
    current, _ = service._load_model(
        request.current_analysis_artifact_id, "PortfolioAnalysisReport",
        PortfolioAnalysisReport,
    )
    current = current.model_copy(update={
        "assets": [item.model_copy(update={"weight": held}) for item in current.assets],
        "metrics": current.metrics.model_copy(update={
            "invested_weight": 2*held, "cash_weight": 1-2*held,
        }),
    })
    current_id = "PortfolioAnalysisReport:implementation"
    _register_model(service.state, service.objects, current_id, "PortfolioAnalysisReport", current)
    source = _register_official_capture(
        service, "OfficialWebDocumentCapture:implementation-fees",
        observed_at=AS_OF-timedelta(days=1),
    )
    costs = [PortfolioImplementationCostInput(
        instrument_id="XSHG:"+key, estimated_round_trip_cost_bps=20,
        source_artifact_ids=["OfficialWebDocumentCapture:implementation-fees"],
        source_object_hashes=[source], verified=True, created_at=AS_OF,
    ) for key in quantities]
    original = PortfolioConstructionRequest(
        portfolio_id=request.intent.portfolio_id, as_of=AS_OF, target_total_exposure=2*target,
        candidates=[PortfolioCandidateInput(
            company_id=key, classified_protocol_artifact_id="recorded-protocol:"+key,
            risk_group="shared", created_at=AS_OF,
        ) for key in quantities],
        allocation_constraints=PortfolioAllocationConstraints(group_caps={"shared": cap}),
        created_at=AS_OF,
    )
    original_id, original_hash = service._freeze(
        "PortfolioConstructionRequest", original.schema_version, original.model_dump(mode="json")
    )
    construction, _ = service._load_model(
        request.target_construction_artifact_id,
        "PortfolioConstructionReport", PortfolioConstructionReport,
    )
    construction = construction.model_copy(update={
        "source_artifact_ids": [original_id], "source_object_hashes": [original_hash],
        "proposals": [item.model_copy(update={
            "weights": {key: target for key in quantities}, "cash_weight": 1-2*target,
        }) for item in construction.proposals],
    })
    construction_id = "PortfolioConstructionReport:implementation"
    _register_model(
        service.state, service.objects, construction_id, "PortfolioConstructionReport",
        construction, input_hashes=[original_hash],
    )
    request = request.model_copy(update={
        "current_analysis_artifact_id": current_id,
        "target_construction_artifact_id": construction_id, "implementation_costs": costs,
    })

    class Reader:
        def __init__(self, *args):
            pass

        def bounded_health_check(self):
            return True, None

        def revision_vector(self):
            return {"paper": "recorded-revision"}

        def lane_snapshot(self, *args, **kwargs):
            return LaneSnapshot(
                lane=PortfolioLane.PAPER, account_ids=("recorded-account",),
                positions=tuple(PositionView(
                    account_id="recorded-account", lane=PortfolioLane.PAPER,
                    instrument_id="XSHG:"+key, quantity=Decimal(qty+int(drift)),
                    available_quantity=Decimal(
                        (available_by_symbol or {}).get(key, qty if available else 0)
                    ),
                    source_revision="recorded-revision",
                ) for key, qty in quantities.items()),
                cash_by_account={"recorded-account": Decimal(str((1-2*held)*nav/100))},
                known_cash=Decimal(str((1-2*held)*nav/100)), unknown_cash=False,
                source_revision="recorded-revision", audit_status="PASS",
            )

    monkeypatch.setattr("astock.portfolio.implementation.CanonicalStateProjectionReader", Reader)
    return service, request


def test_transition_calls_shared_exit_after_existing_lot_and_band_projection(tmp_path, monkeypatch):
    # A 100-share lot is 0.5% of NAV, allowing a distinct feasible band endpoint.
    service, request = inputs(tmp_path, monkeypatch, nav_fen=20_000_000)
    with patch(
        "astock.portfolio.implementation.revalidate_implementation",
        wraps=revalidate_implementation,
    ) as shared:
        report = service.transition(request)
    assessment = report.implementation_assessment
    assert assessment is not None and assessment.status == "RESEARCH_PROJECTED"
    assert shared.call_count >= 2
    assert assessment.total_l1_turnover is not None
    assert assessment.implementation_cost_fen is not None
    assert assessment.one_off_cost_fraction == pytest.approx(
        assessment.implementation_cost_fen / 20_000_000
    )
    assert assessment.post_trade_nav_fen == 20_000_000 - assessment.implementation_cost_fen
    assert assessment.no_trade_objective is not None and assessment.selected_objective is not None
    assert assessment.selected_objective < assessment.no_trade_objective
    context = shared.call_args.args[0]
    weights = np.array([
        assessment.projected_weights[symbol] for symbol in context.aligned.company_ids
    ])
    expected_vol = np.sqrt(weights @ context.aligned.covariance @ weights * context.annualization)
    assert assessment.annualized_volatility == pytest.approx(expected_vol)
    assert not assessment.optimality_claim and not assessment.execution_allowed
    assert not report.paper_ledger_write_allowed


def test_milp_compares_admitted_band_against_feasible_heuristic(tmp_path, monkeypatch):
    # A real projection initializes the same native scheduler used by MILP below.
    ctx = allocation_context(target_exposure=1, min_cash=.2, one_way_costs=(.01,) * 3)
    projection = project_scores(ctx, np.ones(3), method="equal")
    assert projection.status == "PROJECTED_HEURISTIC"
    assert sum(projection.weights) == pytest.approx(.8 / 1.01, abs=1e-8)
    service, request = inputs(tmp_path, monkeypatch, nav_fen=20_000_000)
    report = service.transition(request.model_copy(update={"compare_milp": True}))
    assessment = report.implementation_assessment
    assert assessment is not None and assessment.status == "RESEARCH_PROJECTED"
    comparison = assessment.solver_comparison
    assert comparison is not None and comparison.status == "LIMIT" and comparison.feasible
    assert comparison.relative_gap is None
    assert comparison.objective is not None and comparison.heuristic_objective is not None
    assert assessment.selected_objective == pytest.approx(
        min(comparison.objective, comparison.heuristic_objective)
    )
    assert assessment.projected_quantities == {"600000": 2000, "600001": 2000}
    assert not assessment.execution_allowed


def test_illegal_timeout_incumbent_falls_back_after_revalidation(tmp_path, monkeypatch):
    from astock.schemas.portfolio_decision import DiscreteSolverComparison

    service, request = inputs(tmp_path, monkeypatch, nav_fen=20_000_000)
    expected = service.transition(request).implementation_assessment
    audit = DiscreteSolverComparison(status="LIMIT", elapsed_seconds=0.1, relative_gap=.8)
    monkeypatch.setattr("astock.portfolio.implementation.solve_discrete", lambda *args, **kwargs: (
        audit, {"600000": 1801, "600001": 2000},
    ))
    report = service.transition(request.model_copy(update={"compare_milp": True}))
    assessment = report.implementation_assessment
    assert assessment is not None and expected is not None
    assert assessment.projected_quantities == expected.projected_quantities
    comparison = assessment.solver_comparison
    assert comparison is not None and comparison.reason == "ILLEGAL_DECLARATION"
    assert comparison.selected_method == "HEURISTIC"
    assert not comparison.feasible


def _partial_reduction(tmp_path, monkeypatch, held, **risk_limits):
    from astock.portfolio import implementation
    from astock.portfolio.regime_budget import ShadowRiskBudget

    nav = 10_000_000
    service, request = inputs(
        tmp_path, monkeypatch, held=held, target=.05, cap=.5, nav_fen=nav,
        available_by_symbol={"600000": 0, "600001": 300},
    )
    budget = ShadowRiskBudget(
        source_id="overlay:fixture", account_id="recorded-account", account_lane="PAPER",
        account_revision="recorded-revision", decision_at=AS_OF + timedelta(minutes=5),
        frozen_nav=Decimal("100000"), current_risk_notional=Decimal(str(held)) * 200000,
        target_weight=Decimal(".10"), hard_cap_weight=Decimal(".15"),
        available_cash=Decimal("100000") - Decimal(str(held)) * 200000,
        gross_buy_limit=Decimal(0), allow_new_positions=False, **risk_limits,
    )
    assess = implementation.assess_transition_implementation

    def assess_frozen(*args, **kwargs):
        return assess(*args, **{**kwargs, "shadow_budget": budget, "max_total": .15})

    monkeypatch.setattr(implementation, "assess_transition_implementation", assess_frozen)
    assessment = service.transition(request).implementation_assessment
    assert assessment is not None
    return assessment


@pytest.mark.parametrize(("held", "total", "unsellable", "sold"), [
    pytest.param(.2, "22000.9795", "10000.653", "7000.653", id="existing-single-excess"),
    pytest.param(.1, "2000.9795", "0.653", "0", id="fee-only-crossing"),
])
def test_partial_reduction_keeps_unsellable_leg_and_reports_remaining_excess(
    tmp_path, monkeypatch, held, total, unsellable, sold,
):
    assessment = _partial_reduction(tmp_path, monkeypatch, held)
    assert assessment.status == "PARTIAL_RISK_REDUCTION"
    assert assessment.delta_quantities == {"600000": 0, "600001": -300}
    assert assessment.implementation_cost_fen == 653
    assert assessment.residual_risk_cny["TOTAL_CNY"] == Decimal(total)
    assert assessment.residual_risk_cny["SINGLE_CNY:600000"] == Decimal(unsellable)
    assert assessment.residual_risk_cny.get("SINGLE_CNY:600001", 0) == Decimal(sold)
    assert not assessment.execution_allowed


def test_partial_reduction_cannot_sell_a_hedge_if_covariance_excess_increases(
    tmp_path, monkeypatch,
):
    # At equal notionals the 25%-volatility stock hedges the 30%-volatility stock.
    # Selling 300 shares increases risky-sleeve volatility in CNY from 1000 to 1750.
    assessment = _partial_reduction(
        tmp_path, monkeypatch, .2, annual_volatility_limit=Decimal(".005"),
        annual_covariance={
            "600000": {"600000": Decimal(".09"), "600001": Decimal("-.075")},
            "600001": {"600001": Decimal(".0625")},
        },
    )
    assert assessment.status == "INFEASIBLE"
    assert not assessment.delta_quantities and not assessment.execution_allowed


def test_registered_budget_replays_at_later_decision_clock(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from astock.investor_orchestration.regime import MarketRegimeService
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.portfolio.regime_budget import register_shadow_budget
    from tests.unit.test_regime_risk_binding import features

    # Keep the clock-replay case below the independently enforced regime single-name cap.
    service, request = inputs(tmp_path, monkeypatch, held=.01, target=.02)
    report, _ = service._load_model(
        request.current_analysis_artifact_id, "PortfolioAnalysisReport", PortfolioAnalysisReport,
    )
    assets = []
    hashes = list(report.source_object_hashes)
    for asset in report.assets:
        _, digest = service._freeze_exact(
            "market-reference:" + asset.daily_release_id, "MarketDataRelease", "fixture-v1",
            {"company_id": asset.company_id, "latest_close_fen": asset.latest_close_fen},
            input_hashes=[],
        )
        assets.append(asset.model_copy(update={"daily_release_object_hash": digest}))
        hashes.append(digest)
    report = PortfolioAnalysisReport.model_validate({
        **report.model_dump(), "assets": assets, "source_object_hashes": sorted(set(hashes)),
    })
    analysis_id = "PortfolioAnalysisReport:" + report.report_id
    _register_model(service.state, service.objects, analysis_id, "PortfolioAnalysisReport", report)
    request = request.model_copy(update={"current_analysis_artifact_id": analysis_id})
    original_id, _ = service._freeze(
        "PortfolioTransitionRequest", request.schema_version, request.model_dump(mode="json"),
    )
    store = InvestorOrchestrationStore(service.state.path)
    store.initialize()
    regime = MarketRegimeService(store, service.project_root / "configs/market_regime_v2.yaml")
    overlay = regime.overlay(regime.infer(features()), request.intent)
    decision_at = datetime.now(UTC)
    assert request.intent.as_of < decision_at
    key, digest = register_shadow_budget(
        service.state, service.objects, decision_input_id=original_id,
        overlay_id=overlay.overlay_id,
        decision_at=decision_at, project_root=service.project_root,
    )
    result = service.transition(request.model_copy(update={
        "shadow_budget_artifact_id": key, "shadow_budget_object_hash": digest,
    }))
    assert result.implementation_assessment is not None
    assert result.implementation_assessment.status == "RESEARCH_PROJECTED"


def test_minimum_commission_and_sell_tax_use_fen_schedule():
    from astock.paper_trading.replay import load_fee_schedule
    from astock.portfolio.discrete import TradeLeg
    from tests.unit.test_portfolio_decision import PROJECT_ROOT

    fees = load_fee_schedule(PROJECT_ROOT / "configs" / "fee_rules.yaml")
    leg = TradeLeg("600000", 101, 1000, -1, (range(1, 102),), 0, 0)
    assert leg.cost(0, fees) == 0
    assert leg.cost(1, fees) == 500
    assert leg.cost(-101, fees) == 500 + 51 + 1


def test_transition_cannot_apply_continuous_target_to_changed_account(tmp_path, monkeypatch):
    service, request = inputs(tmp_path, monkeypatch, drift=True)
    assessment = service.transition(request).implementation_assessment
    assert assessment is not None
    assert assessment.status == "STALE_CONTEXT"
    assert assessment.reason_codes == ["CURRENT_QUANTITY_DRIFT"]
    assert not assessment.projected_weights


def test_transition_rejects_same_day_unavailable_stock_sales(tmp_path, monkeypatch):
    service, request = inputs(tmp_path, monkeypatch, held=.2, available=False)
    assessment = service.transition(request).implementation_assessment
    assert assessment is not None
    assert assessment.status == "UNQUALIFIED"
    assert assessment.reason_codes[0].startswith("T1_AVAILABLE_QUANTITY_EXCEEDED:")
    assert not assessment.projected_weights


def test_hold_band_cannot_hide_post_projection_group_breach(tmp_path, monkeypatch):
    service, request = inputs(tmp_path, monkeypatch, held=.095, target=.09, cap=.18)
    assessment = service.transition(request).implementation_assessment
    assert assessment is not None
    assert assessment.status == "INFEASIBLE"
    assert "GROUP:shared" in assessment.reason_codes
    assert not assessment.projected_weights


def test_no_account_proof_preserves_research_but_declines_implementation(tmp_path):
    service, request = _transition_fixture(tmp_path)
    report = service.transition(request)
    assessment = report.implementation_assessment
    assert assessment is not None
    assert assessment.status == "UNQUALIFIED"
    assert assessment.reason_codes == ["CANONICAL_ACCOUNT_BINDING_REQUIRED"]
    assert report.target.weights
