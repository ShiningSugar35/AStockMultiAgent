"""Qualitative judgments retain evidence, company vetoes and the full-capital contract."""
from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from astock.investor_orchestration.answer_projection import VerifiedAnswerProjector
from astock.investor_orchestration.capabilities import _BASE_NODES
from astock.investor_orchestration.domain_contracts import DomainContractAudit
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.full_research_assembly import FullResearchReceiptAssembler
from astock.investor_orchestration.models import CapabilityRunStatus
from astock.investor_orchestration.recommendation_fulfillment import (
    RecommendationFulfillmentService,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.schemas.full_research import (
    CompanyFundamentalSnapshot,
    FullResearchComponentType,
    RecommendationValuationSnapshot,
)
from astock.schemas.institutional_research import (
    CompanyArchetype,
    InstitutionalArtifactStatus,
    InstitutionalDecisionContext,
    InstitutionalDecisionContextDraft,
    MarketPriceAnchor,
    QualitativeResearchBasis,
    ValuationPack,
)
from astock.schemas.research_team import IndependentBearCase, IndependentBullCase
from tests.unit import test_full_research_recommendation as full
from tests.unit.test_full_research_source_binding import _registered_sources
from tests.unit.test_investment_request_closure import _coverage, _plan
from tests.unit.test_research_team import _typed_role_evidence

NOW = full.NOW


def _basis(evidence_id: str = "evidence-2") -> QualitativeResearchBasis:
    return QualitativeResearchBasis(
        method="Verified cash-flow and business-quality review",
        rationale="Observed operating cash generation supports further investment review.",
        quantitative_limitations=("Prior comparable quarters are absent; TTM is unavailable.",),
        risks=("Working capital may absorb cash.",),
        invalidation_conditions=(
            "Verified cash conversion weakens without an operating explanation.",
        ),
        evidence_ids=(evidence_id,), created_at=NOW,
    )


@pytest.fixture
def qualitative_components(monkeypatch):
    """Reuse the established full-receipt fixture, changing only its declared research method."""
    basis = _basis()
    changes = {
        "_fundamental": {
            "available_complete_years": 1, "analyzed_complete_years": 1,
            "available_quarters": 1, "analyzed_quarters": 1, "ttm_reconstructed": False,
            "metrics": {"revenue": Decimal("100"), "operating_cash_flow": Decimal("15")},
            "growth_decomposition": {}, "qualitative_basis": basis,
        },
        "_factor": {"value": None, "earnings_revision": None, "qualitative_basis": basis},
        "_valuation": {
            "methods": (basis.method,), "scenarios": (), "expected_return_mean": None,
            "expected_return_downside": None, "margin_of_safety": None,
            "historical_percentile": None, "peer_relative_percentile": None,
            "qualitative_basis": basis,
        },
        "_candidate": {
            "expected_return": None, "downside": None, "valuation": None,
            "qualitative_basis": basis,
        },
        "_challenger": {"maximum_reasonable_downside": None, "qualitative_basis": basis},
    }
    for name, updates in changes.items():
        original = getattr(full, name)

        def adapted(*args, original=original, updates=updates, **kwargs):
            model = original(*args, **kwargs)
            return type(model).model_validate({**model.model_dump(), **updates})

        monkeypatch.setattr(full, name, adapted)
    return basis


@pytest.mark.parametrize("count", (1, 2))
def test_qualitative_receipt_allocates_capital_without_numeric_return_or_kelly(
    qualitative_components, monkeypatch, count: int,
) -> None:
    service = FullResearchRecommendationService()
    request = full._request("本金10万元，请推荐股票")
    receipt = full._build_receipt(service, request, candidate_count=count)
    assert service.verify_receipt(receipt)["status"] == "PASS"
    assert len(receipt.portfolio.positions) == count
    assert receipt.publication.formal_recommendation_allowed
    assert receipt.portfolio.cash < Decimal("1003")
    for position in receipt.portfolio.positions:
        assert position.sizing is not None
        assert position.sizing.scenario_kelly_weight is None
        assert position.sizing.kelly_fraction is None
        assert position.sizing.allocation_basis == "EQUAL_BUDGET_QUALIFIED_CANDIDATES"
        if count == 1:
            assert position.sizing.budget_before_rounding == Decimal("100000")
    assert receipt.portfolio.factor_exposures["VALUE"] is None
    for execution in receipt.execution_plans:
        assert execution.scenario_profit_rmb is None
        assert execution.downside_loss_rmb is None
        assert execution.maximum_acceptable_price is None
    # A sealed qualitative allocation completes research without inventing an entry price.
    expected = tuple(sorted(position.instrument_id for position in receipt.portfolio.positions))
    fulfillment = RecommendationFulfillmentService(cast(Any, None), cast(Any, None))
    immediate, conditional = fulfillment._actionability(receipt)
    assert immediate == ()
    assert conditional == expected
    assert fulfillment._research_allocations(receipt) == expected
    coverage = _coverage(request, _plan(request))
    coverage = coverage.model_copy(update={"records": tuple(
        item.model_copy(update={
            "status": CapabilityRunStatus.COMPLETED,
            "artifact_ids": ("RecommendationResearchReceipt:qualitative",),
        }) if item.capability_id == "FULL_RESEARCH_GATE" else item
        for item in coverage.records
    )})
    monkeypatch.setattr(fulfillment, "_receipt", lambda *_: receipt)
    monkeypatch.setattr(fulfillment, "_seed_reports", lambda *_: (SimpleNamespace(
        report_id="formal-qualitative-seeds", formal_full_market_coverage_allowed=True,
        screening_denominator_complete=True, excluded_company_ids=(),
        remaining_market_candidate_count=0, seeds=(),
    ),))
    assessed = fulfillment.assess(request, coverage)
    assert assessed is not None and assessed.satisfied
    assert assessed.actionable_instruments == ()
    assert assessed.research_allocation_instruments == expected
    assert assessed.next_action == "PUBLISH_VERIFIED_RECOMMENDATION"
    projected = VerifiedAnswerProjector._full_research_decision(
        cast(Any, SimpleNamespace(outputs={"FULL_RESEARCH_GATE": (receipt,)}))
    )
    prose = " ".join(value for group in projected.values() for value in (
        group if isinstance(group, (list, tuple)) else [group]
    ))
    assert "定性研究" in prose and "尚未给出可信目标价" in prose
    assert "整笔本金全部投资" in prose and "情景凯利仓位" not in prose
    assert "最大合理下行0" not in prose


def test_qualitative_return_cannot_claim_a_high_goal_is_met(qualitative_components) -> None:
    service = FullResearchRecommendationService()
    receipt = full._build_receipt(service, full._request("本金10万元，目标年化30%，请推荐股票"))
    assert receipt.portfolio.objective_status == "RETURN_NOT_QUANTIFIED"
    assert receipt.portfolio.target_annual_return == Decimal("0.3")
    assert receipt.portfolio.annual_profit_target == Decimal("30000")
    assert receipt.portfolio.expected_research_return is None
    assert receipt.portfolio.expected_research_profit is None
    assert receipt.portfolio.return_objective_gap is None


@pytest.mark.parametrize("kind", ("financial_veto", "governance_veto"))
def test_qualitative_mode_cannot_bypass_company_quality_veto(
    qualitative_components, kind: str,
) -> None:
    receipt = full._build_receipt(
        FullResearchRecommendationService(), full._request("本金10万元，请推荐股票"),
        financial_veto=kind == "financial_veto",
        governance_veto=kind == "governance_veto",
    )
    assert not receipt.portfolio.positions
    assert not receipt.candidate_rankings[0].eligible
    assert receipt.rejected_candidates
    assert RecommendationFulfillmentService._research_allocations(receipt) == ()


def test_explicit_numeric_factor_limit_remains_binding_when_unquantified(
    qualitative_components,
) -> None:
    service = FullResearchRecommendationService()
    contract = service.request_contract(full._request("本金10万元，请推荐股票"))
    contract = contract.model_copy(update={"portfolio_assumptions":
        contract.portfolio_assumptions.model_copy(update={
            "user_constraints": {"max_factor_abs_exposure": 0.3},
        }),
    })
    code = "600001.XSHG"
    portfolio = service.build_portfolio(
        contract, (full._candidate(code, full._factor(code)),), (full._valuation(code),),
    )
    assert not portfolio.positions
    assert "ALLOCATION_SEARCH_REQUIRES_CONTINUATION" in portfolio.constraint_violations
    assert "FACTOR_DATA_UNAVAILABLE:VALUE" in portfolio.constraint_violations
    assert "FACTOR_DATA_UNAVAILABLE:EARNINGS_REVISION" in portfolio.constraint_violations
    assert portfolio.factor_exposures["VALUE"] is None
    assert portfolio.factor_exposures["EARNINGS_REVISION"] is None
    request = full._request("本金10万元，请推荐股票").model_copy(
        update={"metadata": {"portfolio_assumptions": {"max_factor_abs_exposure": 0.3}}},
    )
    receipt = full._build_receipt(service, request, candidate_count=1)
    assert not receipt.risk_audit.factor_constraint_pass
    assert receipt.publication.status == "BLOCKED"


def test_feasible_factor_allocation_does_not_inherit_an_unselected_names_gaps(
    qualitative_components, monkeypatch,
) -> None:
    service = FullResearchRecommendationService()
    # The default principal must complete under the production search budget.
    request = full._request("请推荐股票").model_copy(
        update={"metadata": {"portfolio_assumptions": {"max_factor_abs_exposure": 1}}},
    )
    unknown, known = "600001.XSHG", "600002.XSHG"
    source_factor = full._factor

    def factor(code: str, *, dominant: tuple[str, ...] = ()):
        snapshot = source_factor(code, dominant=dominant)
        if code == known:
            snapshot = snapshot.model_copy(update={
                "value": Decimal("0.3"), "earnings_revision": Decimal("0.3"),
            })
        return snapshot

    monkeypatch.setattr(full, "_factor", factor)
    receipt = full._build_receipt(service, request, candidate_count=2)
    assert service.verify_receipt(receipt)["status"] == "PASS"
    assert receipt.publication.formal_recommendation_allowed
    assert receipt.risk_audit.factor_constraint_pass
    portfolio = receipt.portfolio
    assert portfolio.allocation_audit["status"] == "BEST_VERIFIED_FEASIBLE_FOUND"
    assert portfolio.capital == Decimal("100000")
    assert portfolio.allocation_audit["quantity_vectors_checked"] <= 4096
    assert set(portfolio.allocation_exclusions) == {unknown}
    assert tuple(position.instrument_id for position in portfolio.positions) == (known,)
    assert portfolio.factor_exposures["VALUE"] is not None
    assert not any(reason.startswith("FACTOR_DATA_UNAVAILABLE:")
                   for reason in portfolio.constraint_violations)


def test_numeric_claims_cannot_hide_inside_a_qualitative_valuation() -> None:
    valuation = full._valuation("600001")
    body = {
        **valuation.model_dump(), "qualitative_basis": _basis(),
        "scenarios": (), "expected_return_mean": None,
        "expected_return_downside": None, "margin_of_safety": None,
    }
    RecommendationValuationSnapshot.model_validate(body)
    with pytest.raises(ValidationError, match="cannot publish invented"):
        RecommendationValuationSnapshot.model_validate({**body, "expected_return_mean": 0})
    with pytest.raises(ValidationError, match="quantitative valuation requires"):
        RecommendationValuationSnapshot.model_validate({**body, "qualitative_basis": None})
    with pytest.raises(ValidationError, match="must reconstruct TTM"):
        CompanyFundamentalSnapshot.model_validate({
            **full._fundamental("600001").model_dump(), "ttm_reconstructed": False,
        })


@pytest.mark.parametrize("model", (IndependentBullCase, IndependentBearCase))
def test_independent_case_can_state_evidenced_unquantified_value(model) -> None:
    body = dict(
        as_of=NOW, company_id="600001", independent_context_id=model.__name__,
        case="Independently reviewed cash-flow quality and downside risks.",
        valuation_per_share=None, qualitative_basis=_basis(), created_at=NOW,
    )
    assert model(**body).valuation_per_share is None
    with pytest.raises(ValidationError, match="requires qualitative evidence"):
        model(**{**body, "qualitative_basis": None})


def test_qualitative_registered_company_and_valuation_use_existing_source_verification(
    tmp_path: Path,
) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    assembler = FullResearchReceiptAssembler(store)
    assembler.state.migrate()
    hash_a, _ = _registered_sources(assembler)
    evidence_id = _typed_role_evidence(
        assembler.state, assembler.objects, suffix="qualitative", company_id="600001",
    )
    basis = _basis(evidence_id)
    fundamental = CompanyFundamentalSnapshot(
        instrument_id="600001", available_complete_years=1, analyzed_complete_years=1,
        available_quarters=1, analyzed_quarters=1, ttm_reconstructed=False,
        metrics={"revenue": Decimal("100")}, growth_decomposition={},
        qualitative_basis=basis, source_artifact_ids=("a-artifact",),
        source_object_hashes=(hash_a,), created_at=NOW,
    )
    registration = assembler.research.register_component(
        FullResearchComponentType.FUNDAMENTAL, fundamental.model_dump(),
    )
    pack = ValuationPack(
        valuation_id="qualitative-value", company_id="600001", as_of=NOW,
        archetype=CompanyArchetype.STABLE_OPERATING, status=InstitutionalArtifactStatus.READY,
        forecast_pack_artifact_id=None, forecast_pack_object_hash=None,
        results=[], value_range_low=None, value_range_high=None, qualitative_basis=basis,
        market_implied_expectations=[], sensitivity_table=[],
        market_price_anchor=MarketPriceAnchor(
            price=Decimal("10"), observed_at=NOW, available_to_system_at=NOW,
            source_artifact_id="a-artifact", source_object_hash=hash_a, created_at=NOW,
        ),
        assumption_claim_ids=[], assumption_evidence_ids=[evidence_id],
        invalidation_conditions=list(basis.invalidation_conditions), blocking_codes=[],
        source_artifact_ids=["a-artifact"], source_object_hashes=[hash_a], created_at=NOW,
    )
    snapshot = assembler._valuation(pack)
    assert snapshot.expected_return_mean is None and not snapshot.scenarios
    assert snapshot.source_artifact_ids == ("a-artifact",)
    domain = DomainContractAudit(assembler.verifier)
    domain.check(
        _BASE_NODES["FORECAST_VALUATION"], "qualitative-value", pack, full._request("研究"),
    )
    statement = {"statement": basis.rationale, "evidence_ids": [evidence_id]}
    context = InstitutionalDecisionContext(
        context_id="qualitative-company", company_id="600001", as_of=NOW,
        fundamental_model_bundle_artifact_id=None, fundamental_model_bundle_object_hash=None,
        qualitative_basis=basis,
        draft=InstitutionalDecisionContextDraft.model_validate({
            "decision_question": "是否可投入本笔规划本金",
            "decision_horizon_end": "2027-09-11",
            "investment_thesis": statement, "variant_perception": statement,
            "key_driver_ids": ["cash_conversion", "competition", "demand"],
            "competing_hypotheses": [statement],
        }),
        claim_ids=[], evidence_ids=[evidence_id],
        source_artifact_ids=[registration["artifact_id"]],
        source_object_hashes=[registration["object_hash"]], created_at=NOW,
    )
    domain.check(
        _BASE_NODES["COMPANY_RESEARCH"], "qualitative-company", context, full._request("研究"),
    )
    with pytest.raises(ValueError, match="company identities differ"):
        domain.check(
            _BASE_NODES["COMPANY_RESEARCH"], "qualitative-company",
            context.model_copy(update={"company_id": "600002"}), full._request("研究"),
        )
    with pytest.raises(ValueError, match="unknown Evidence"):
        assembler.research.register_component(FullResearchComponentType.FUNDAMENTAL, {
            **fundamental.model_dump(), "qualitative_basis": _basis("missing-evidence"),
        })
    assert not assembler.state.artifact_record("missing-evidence")


def test_legacy_quantitative_payload_does_not_gain_qualitative_keys() -> None:
    valuation = full._valuation("600001")
    assert "qualitative_basis" not in valuation.model_dump(mode="json")
    receipt = full._build_receipt(
        FullResearchRecommendationService(), full._request("本金10万元，请推荐股票"),
    )
    assert FullResearchRecommendationService().verify_receipt(receipt)["status"] == "PASS"


@pytest.mark.parametrize(
    ("constraints", "reason"),
    (
        ({"min_expected_return_lower": "0.36"}, "USER_MIN_EXPECTED_RETURN_NOT_MET"),
        ({"max_downside_absolute": "0.19"}, "USER_MAX_DOWNSIDE_EXCEEDED"),
        ({"min_expected_return_lower": "0.35", "max_downside_absolute": "0.20"}, None),
    ),
)
def test_explicit_return_limits_select_and_replay_with_inclusive_boundaries(
    constraints: dict[str, str], reason: str | None,
) -> None:
    service = FullResearchRecommendationService()
    request = full._request("本金10万元，请推荐股票")
    receipt = full._build_receipt(service, request)
    constrained = request.model_copy(update={"metadata": {"portfolio_assumptions": constraints}})
    contract = service.request_contract(constrained)
    portfolio = service.build_portfolio(contract, receipt.candidate_rankings, receipt.valuations)
    replay = receipt.model_copy(update={"request_contract": contract})
    if reason:
        assert not portfolio.positions
        assert set(portfolio.allocation_exclusions.values()) == {reason}
        with pytest.raises(ValueError, match=reason):
            service._verify_receipt_portfolio(replay)
    else:
        assert len(portfolio.positions) == 1
        service._verify_receipt_portfolio(replay)


@pytest.mark.parametrize(
    ("key", "reason"),
    (
        ("min_expected_return_lower", "USER_MIN_EXPECTED_RETURN_UNVERIFIED"),
        ("max_downside_absolute", "USER_MAX_DOWNSIDE_UNVERIFIED"),
    ),
)
def test_unquantified_position_cannot_satisfy_explicit_user_bound(
    qualitative_components, key: str, reason: str,
) -> None:
    service = FullResearchRecommendationService()
    request = full._request("本金10万元，请推荐股票")
    receipt = full._build_receipt(service, request)
    constrained = request.model_copy(update={
        "metadata": {"portfolio_assumptions": {key: "0.30"}},
    })
    contract = service.request_contract(constrained)
    portfolio = service.build_portfolio(contract, receipt.candidate_rankings, receipt.valuations)
    assert not portfolio.positions
    assert set(portfolio.allocation_exclusions.values()) == {reason}
    with pytest.raises(ValueError, match=reason):
        service._verify_receipt_portfolio(receipt.model_copy(update={"request_contract": contract}))
