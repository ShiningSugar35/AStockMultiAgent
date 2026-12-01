"""Current DAG members reach the same auditable committee without legacy wrappers.

All company figures and judgments here are synthetic software fixtures, never live research.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest
from pydantic import BaseModel

from astock.committee import CommitteeService
from astock.investor_orchestration.full_research_assembly import FullResearchReceiptAssembler
from astock.investor_orchestration.models import (
    CapabilityNode,
    CapabilityRequirement,
    InvestorRequestEnvelope,
)
from astock.investor_orchestration.output_validation import RegisteredOutputVerifier
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.market_data.official_calendar import load_official_trading_calendar
from astock.providers.tushare_reference import TushareReferenceProvider
from astock.providers.tushare_structured import DEFAULT_FIELDS, SHANGHAI
from astock.research.price_pressure import calculate_price_pressure
from astock.research.team import ResearchTeamService
from astock.schemas import CommitteeAssessment, CommitteeRuleConfig, CommitteeVerdict, DecisionPack
from astock.schemas.full_research import CompanyFundamentalSnapshot
from astock.schemas.institutional_research import (
    CompanyArchetype,
    InstitutionalArtifactStatus,
    InstitutionalDecisionContext,
    InstitutionalDecisionContextDraft,
    MarketPriceAnchor,
    PriceAdmissionReasoning,
    PricePressureAttack,
    PricePressureInputs,
    ValuationPack,
)
from astock.schemas.market import Market
from astock.schemas.research_team import (
    IndependentBearCase,
    IndependentBullCase,
    ResearchRoleOutput,
    ResearchRoleResult,
    ResearchTeamScope,
    ResearchTeamTaskState,
)
from tests.integration.test_committee import (
    PROJECT_ROOT,
    _ledger_counts,
    _qualitative_request,
    _service_and_request,
)
from tests.unit import test_full_research_recommendation as full
from tests.unit.test_research_team import _complete_task


def _registered_price_case(state, objects, code, evidence_ids, as_of):
    local = as_of.astimezone(SHANGHAI)
    end = local.date() if local.time() >= time(15) else local.date() - timedelta(days=1)
    calendar = load_official_trading_calendar(
        PROJECT_ROOT / "configs/official_trading_calendar.yaml"
    )
    sessions = calendar.open_dates(Market.XSHG, end - timedelta(days=20), end)
    assert sessions is not None and len(sessions) >= 2
    previous, latest = sessions[-2:]

    def respond(request):
        session = json.loads(request.content)["params"]["trade_date"]
        row = dict.fromkeys(DEFAULT_FIELDS["daily_basic"])
        row.update(ts_code=code + ".SH", trade_date=session, close="10", total_share="2",
                   total_mv="20", pe_ttm="20" if session == latest.strftime("%Y%m%d") else "16")
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": list(row), "items": [list(row.values())],
        }})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = TushareReferenceProvider(objects, state, project_root=PROJECT_ROOT,
                                            client=client, clock=lambda: as_of)
        with patch.object(provider, "credential", return_value="fixture"):
            current = provider.valuation_metrics(code, Market.XSHG, latest)
            history = provider.valuation_metrics(code, Market.XSHG, previous)
    quote = MarketPriceAnchor(
        price=Decimal("10"), observed_at=datetime.combine(latest, time(15), SHANGHAI),
        available_to_system_at=as_of, source_artifact_id=current.artifact_id,
        source_object_hash=state.artifact_record(current.artifact_id)["object_hash"],
        created_at=as_of,
    )
    inputs = PricePressureInputs(
        instrument_id=f"XSHG:{code}", method="constant EPS historical multiple stress",
        assumption="Cash conversion supports unchanged EPS; a lower multiple is possible.",
        comparison_scope="HISTORY", multiple_field="pe_ttm", evidence_ids=evidence_ids,
        source_artifact_id=current.artifact_id, comparison_artifact_ids=(history.artifact_id,),
    )
    pressure = calculate_price_pressure(state, objects, inputs, quote, as_of)
    attack = PricePressureAttack(
        anchor_id=pressure.anchor_id, challenged_assumption=pressure.assumption,
        challenged_price_change_ratio=pressure.price_change_ratio, evidence_ids=evidence_ids,
        argument="A lower cash margin could reduce earnings as well as the multiple.",
    )
    return quote, pressure, attack


def _current_request(tmp_path, state, *, defect=None, assumptions=None, historical=False):
    committee, legacy, artifacts = _service_and_request(tmp_path, state)
    request = _qualitative_request(legacy)
    as_of = request.assessment.as_of
    code = request.assessment.company_id.removeprefix("company:")
    basis = request.assessment.qualitative_basis
    assert basis is not None
    evidence_ids = list(basis.evidence_ids)
    references = []

    def register(model: BaseModel):
        body = model.model_dump(mode="json")
        ref = committee.object_store.put_json(body)
        name = type(model).__name__
        aid = name + ":" + ref.sha256
        state.register_artifact(
            artifact_id=aid, artifact_type=name, schema_version=body.get("schema_version", "1.0"),
            object_hash=ref.sha256, input_hashes=[],
        )
        reference = committee.resolve_reference(aid)
        references.append(reference)
        return reference

    financial = artifacts["FinancialIntegrityEvidencePack"].model_copy(update={"company_id": code})
    financial_ref = register(financial)
    fundamental = CompanyFundamentalSnapshot(
        instrument_id=code, available_complete_years=1, analyzed_complete_years=1,
        available_quarters=1, analyzed_quarters=1, ttm_reconstructed=False,
        metrics={"revenue": Decimal("100"), "operating_cash_flow": Decimal("15")},
        growth_decomposition={}, qualitative_basis=basis,
        source_artifact_ids=(financial_ref.artifact_id,),
        source_object_hashes=(financial_ref.object_sha256,), created_at=as_of,
    )
    fundamental_ref = register(fundamental)
    statement = {"statement": basis.rationale, "evidence_ids": evidence_ids, "created_at": as_of}
    context = InstitutionalDecisionContext(
        context_id="test-current-context", company_id=code, as_of=as_of,
        fundamental_model_bundle_artifact_id=None, fundamental_model_bundle_object_hash=None,
        qualitative_basis=basis, draft=InstitutionalDecisionContextDraft.model_validate({
            "decision_question": "Synthetic current research allocation",
            "decision_horizon_end": as_of.date() + timedelta(days=365),
            "investment_thesis": statement, "variant_perception": statement,
            "key_driver_ids": ["cash", "competition", "demand"],
            "competing_hypotheses": [statement], "created_at": as_of,
        }),
        claim_ids=[], evidence_ids=evidence_ids,
        source_artifact_ids=[fundamental_ref.artifact_id],
        source_object_hashes=[fundamental_ref.object_sha256], created_at=as_of,
    )
    register(context)
    valuation_time = as_of + timedelta(days=1) if defect == "new_evidence" else as_of
    quote, pressure, attack = _registered_price_case(
        state, committee.object_store, code, tuple(evidence_ids), valuation_time,
    )
    bindings = {
        fundamental_ref.artifact_id: fundamental_ref.object_sha256, **pressure.source_bindings,
    }
    valuation = ValuationPack(
        valuation_id="test-current-valuation", company_id=code,
        as_of=valuation_time,
        archetype=CompanyArchetype.STABLE_OPERATING, status=InstitutionalArtifactStatus.READY,
        forecast_pack_artifact_id=None, forecast_pack_object_hash=None,
        results=[], value_range_low=None, value_range_high=None, qualitative_basis=basis,
        market_implied_expectations=[], sensitivity_table=[],
        market_price_anchor=quote, pressure_anchors=(pressure,),
        assumption_claim_ids=[], assumption_evidence_ids=evidence_ids,
        invalidation_conditions=list(basis.invalidation_conditions), blocking_codes=[],
        source_artifact_ids=sorted(bindings),
        source_object_hashes=[bindings[aid] for aid in sorted(bindings)], created_at=as_of,
    )
    financial_quality = full._financial(code, veto=defect == "financial_veto")
    governance = full._governance(code, veto=defect == "governance_veto")
    financial_quality = type(financial_quality).model_validate({
        **financial_quality.model_dump(), "evidence_ids": tuple(evidence_ids), "created_at": as_of,
    })
    governance = type(governance).model_validate({
        **governance.model_dump(), "evidence_ids": tuple(evidence_ids), "created_at": as_of,
        "instrument_id": "600999" if defect == "company" else code,
    })
    bull = IndependentBullCase(
        company_id=code, as_of=as_of, independent_context_id="test-independent-bull",
        case="Synthetic cash generation supports investment, subject to demand risk.",
        valuation_per_share=None, qualitative_basis=basis, created_at=as_of,
    )
    bear = IndependentBearCase(
        company_id=code, as_of=as_of, independent_context_id=(
            bull.independent_context_id if defect == "independence" else "test-independent-bear"
        ),
        case=attack.argument, pressure_attack=attack,
        valuation_per_share=None, qualitative_basis=basis, created_at=as_of,
    )
    challenger = full._challenger(code)
    challenger = type(challenger).model_validate({
        **challenger.model_dump(), "raw_fact_artifact_ids": (financial_ref.artifact_id,),
        "maximum_reasonable_downside": None, "qualitative_basis": basis, "created_at": as_of,
    })
    members = {
        "FUNDAMENTAL": [fundamental_ref],
        "FINANCIAL_INTEGRITY": [financial_ref, register(financial_quality)],
        "GOVERNANCE": [register(governance)],
        "VALUATION": [register(valuation)],
        "BULL": [register(bull)],
        "BEAR": [register(bear)],
        "REVIEWER": [register(challenger)],
    }
    team = ResearchTeamService(
        project_root=PROJECT_ROOT, state=state, objects=committee.object_store,
    )
    plan = team.create_full_market_plan(as_of=as_of - timedelta(minutes=30))
    if defect == "plan_company":
        register(plan.model_copy(update={
            "scope": ResearchTeamScope.COMPANY, "company_id": "600999",
            "acquisition_report_artifact_id": "other",
        }))
    else:
        references.append(committee.resolve_reference(f"ResearchTeamPlan:{plan.plan_id}"))
    for task in plan.tasks:
        if task.task_id == "committee":
            break
        role = task.role.value
        if role not in members:
            _complete_task(team, state, committee.object_store, plan_id=plan.plan_id,
                           task_id=task.task_id)
            continue
        output = ResearchRoleOutput(
            plan_id=plan.plan_id, task_id=task.task_id, output_contract=task.output_contract,
            member_artifact_ids=sorted(member.artifact_id for member in members[role]),
            evidence_ids=evidence_ids,
            readiness_check_results={key: True for key in task.readiness_checks},
            summary="Synthetic registered team output.", created_at=as_of,
        )
        output_id = str(team.register_role_output(output)["artifact_id"])
        references.append(committee.resolve_reference(output_id))
        result = ResearchRoleResult(
            plan_id=plan.plan_id, task_id=task.task_id, state=ResearchTeamTaskState.COMPLETE,
            independent_context_id="test-role-" + role,
            output_artifact_ids=[output_id], evidence_ids=evidence_ids,
            summary="Synthetic completed role.", created_at=as_of,
        )
        result_id = str(team.register_role_result(result)["artifact_id"])
        if defect == "forged_result" and role == "BEAR":
            register(result.model_copy(update={"summary": "Manually marked complete"}))
        else:
            references.append(committee.resolve_reference(result_id))
    if defect == "membership":
        references.remove(members["GOVERNANCE"][0])
        register(governance.model_copy(update={"management_stability": "New review"}))
    envelope = InvestorRequestEnvelope.model_validate({
        **full._request(
            "本金10万元，全部用于投资", intent="FULL_RESEARCH_RECOMMENDATION",
        ).model_dump(),
        "question_time": as_of - timedelta(minutes=5),
        "decision_time": as_of if historical else None,
        "research_mode": "HISTORICAL" if historical else "CURRENT",
        "metadata": {
            "portfolio_assumptions": assumptions or {},
            "reused_research_plan_id": "foreign-plan" if defect == "plan" else plan.plan_id,
        },
    })
    register(envelope)
    risk = request.assessment.portfolio_risk.model_copy(update={
        "post_decision_total_exposure": Decimal("1"),
        "post_decision_industry_exposure": Decimal("1"),
    })
    assessment = CommitteeAssessment.model_validate({
        **request.assessment.model_dump(), "company_id": code, "request_id": (
            "different-request" if defect == "request" else envelope.request_id
        ),
        "requested_position": Decimal("1"), "portfolio_risk": risk,
        "price_reasoning": None if defect == "no_price_reason" else PriceAdmissionReasoning(
            attack=attack, price_requirement="Current price requires cash conversion to hold.",
            attack_disposition="ACCEPT", decision_reason="Limit exposure and revisit margins.",
            reconsider_if="Operating cash flow turns negative.",
        ),
        "protocol": request.assessment.protocol.model_copy(update={
            "skill_versions": {}, "evidence_snapshot_id": context.context_id,
        }),
    })
    references.sort(key=lambda item: item.artifact_id)
    request = type(request).model_validate({
        **request.model_dump(), "artifact_references": references, "assessment": assessment,
        "access_policy": request.access_policy.model_copy(update={
            "frozen_artifact_hashes": sorted(item.object_sha256 for item in references),
        }),
    })
    return committee, request


def test_current_capital_requires_a_concrete_price_response(tmp_path, state):
    committee, request = _current_request(tmp_path, state, defect="no_price_reason")
    decision = committee.decide(request).decision
    assert decision.verdict is CommitteeVerdict.WATCH
    assert "QUALITATIVE_PRICE_BASIS_INSUFFICIENT" in decision.rationale_codes


def test_current_committee_rejects_an_attack_on_a_different_scenario(tmp_path, state):
    committee, request = _current_request(tmp_path, state)
    reasoning = request.assessment.price_reasoning
    assert reasoning is not None
    changed = reasoning.attack.model_copy(update={"challenged_price_change_ratio": Decimal("0.2")})
    assessment = request.assessment.model_copy(update={
        "price_reasoning": reasoning.model_copy(update={"attack": changed}),
    })
    with pytest.raises(ValueError, match="independent price attack"):
        committee.decide(request.model_copy(update={"assessment": assessment}))


def test_current_team_members_reach_audited_committee_with_full_capital(tmp_path, state):
    committee, request = _current_request(tmp_path, state)
    observed = request.assessment.coverage.model_copy(update={"liquidity_score": Decimal("0.2")})
    request = request.model_copy(update={
        "assessment": request.assessment.model_copy(update={"coverage": observed}),
    })
    before = _ledger_counts(state)
    result = committee.decide(request)
    assert result.decision.verdict is CommitteeVerdict.PAPER_ELIGIBLE
    assert result.decision.max_position == Decimal("1")
    assert "LIQUIDITY_RANK_BELOW_THRESHOLD" in result.decision.rationale_codes
    assert result.decision.expected_return_range is None
    assert result.decision.downside_range is None
    assert result.counter_case is None
    assert "FROZEN_INDEPENDENT_BEAR_AND_CHALLENGER_REUSED" in result.decision.rationale_codes
    assert "RISK_RETURN_THRESHOLD_PASSED" not in result.decision.rationale_codes
    assert not {"BaseCasePack", "SpecialistRoutePlan", "ResearchMemoArtifact"} & {
        reference.artifact_type for reference in result.bundle.artifact_references
    }
    assert committee.audit(result.decision.decision_id)["status"] == "PASS"
    assert committee.decide(request) == result
    assert _ledger_counts(state) == before


@pytest.mark.parametrize("defect, expected", [
    ("request", "same investor request"),
    ("plan", "different research plan"),
    ("plan_company", "research plan company identity mismatch"),
    ("forged_result", "registered team completion receipt"),
    ("company", "company identity mismatch"),
    ("membership", "outside its completed plan role"),
    ("independence", "distinct independent"),
])
def test_current_team_rejects_mixed_or_nonindependent_inputs(tmp_path, state, defect, expected):
    committee, request = _current_request(tmp_path, state, defect=defect)
    with pytest.raises(ValueError, match=expected):
        committee.decide(request)


@pytest.mark.parametrize("defect, code", [
    ("financial_veto", "FINANCIAL_CRITICAL_VETO"),
    ("governance_veto", "GOVERNANCE_CRITICAL_VETO"),
])
def test_current_team_derives_veto_from_the_frozen_member(tmp_path, state, defect, code):
    committee, request = _current_request(tmp_path, state, defect=defect)
    result = committee.decide(request)
    assert result.decision.verdict is CommitteeVerdict.REJECT
    assert code in result.decision.hard_blocks
    assert result.decision.max_position == 0


@pytest.mark.parametrize("key, code", [
    ("max_single_position", "POSITION_CAP_EXCEEDED"),
    ("max_total_exposure", "TOTAL_EXPOSURE_LIMIT_EXCEEDED"),
    ("max_industry_exposure", "INDUSTRY_EXPOSURE_LIMIT_EXCEEDED"),
])
def test_full_capital_default_keeps_explicit_committee_limits(tmp_path, state, key, code):
    committee, request = _current_request(tmp_path, state)
    rules = CommitteeRuleConfig.model_validate({
        **committee.configured_rules.model_dump(), key: Decimal("0.25"),
        "rules_version": "explicit-" + key,
        **({"max_industry_exposure": Decimal("0.25")} if key == "max_total_exposure" else {}),
    })
    limited = CommitteeService(state, committee.object_store, rules).decide(request)
    assert limited.decision.verdict is CommitteeVerdict.REJECT
    assert code in limited.decision.hard_blocks
    # Audit consumes the frozen original limit, not the current default configuration.
    assert committee.audit(limited.decision.decision_id)["status"] == "PASS"


@pytest.mark.parametrize("key, code", [
    ("max_single_weight", "POSITION_CAP_EXCEEDED"),
    ("max_industry_weight", "INDUSTRY_EXPOSURE_LIMIT_EXCEEDED"),
    ("max_total_equity_weight", "TOTAL_EXPOSURE_LIMIT_EXCEEDED"),
])
def test_frozen_investor_limit_tightens_committee_and_audit(tmp_path, state, key, code):
    committee, request = _current_request(tmp_path, state, assumptions={key: "0.25"})
    result = committee.decide(request)
    assert result.decision.verdict is CommitteeVerdict.REJECT
    assert code in result.decision.hard_blocks
    assert committee.audit(result.decision.decision_id)["status"] == "PASS"


def test_latest_verified_valuation_can_join_current_research(tmp_path, state):
    committee, request = _current_request(tmp_path, state, defect="new_evidence")
    assert committee.decide(request).decision.verdict is CommitteeVerdict.PAPER_ELIGIBLE


@pytest.mark.parametrize("defect", [None, "financial_veto"])
def test_audited_research_decision_publishes_only_for_its_current_mandate(tmp_path, state, defect):
    committee, request = _current_request(tmp_path, state, defect=defect)
    decision = committee.decide(request).decision
    verifier = RegisteredOutputVerifier(
        InvestorOrchestrationStore(state.path), committee.object_store
    )
    envelope_ref = next(ref for ref in request.artifact_references
                        if ref.artifact_type == "InvestorRequestEnvelope")
    envelope = verifier.load(envelope_ref.artifact_id, InvestorRequestEnvelope)
    assert decision.as_of > envelope.analysis_as_of
    arguments = {
        "node": CapabilityNode(
            capability_id="COMMITTEE", requirement=CapabilityRequirement.REQUIRED,
            output_schema="DecisionPack",
        ),
        "artifact_id": f"DecisionPack:{decision.decision_id}",
        "model": DecisionPack,
    }
    verifier._verify_registered_artifact(**arguments, request=envelope)
    reasons = FullResearchReceiptAssembler._candidate_research_rejection_reasons(
        committee=decision, fundamental=None, industry_outcome=None,
        factor=full._factor(decision.company_id),
    )
    assert [reason for reason in reasons if reason.startswith("COMMITTEE_")] == (
        ["COMMITTEE_REJECT"] if defect else []
    )
    other = envelope.model_copy(update={"metadata": {**envelope.metadata, "mandate": "changed"}})
    with pytest.raises(ValueError, match="same investor mandate"):
        verifier._verify_registered_artifact(**arguments, request=other)
    historical = envelope.model_copy(update={
        "research_mode": "HISTORICAL", "decision_time": decision.as_of,
    })
    with pytest.raises(ValueError, match="research scope|frozen analysis time"):
        verifier._verify_registered_artifact(**arguments, request=historical)


def test_historical_request_keeps_its_point_in_time_workflow(tmp_path, state):
    committee, request = _current_request(tmp_path, state, defect="new_evidence", historical=True)
    with pytest.raises(ValueError, match="historical point-in-time workflow"):
        committee.decide(request)


def test_portfolio_honors_total_limit_across_two_positions_including_charges():
    from astock.investor_orchestration.full_research import FullResearchRecommendationService

    service = FullResearchRecommendationService()
    request = full._request("本金8万元，请推荐股票")
    request = request.model_copy(update={"metadata": {
        "portfolio_assumptions": {"max_total_equity_weight": "0.5"},
    }})
    contract = service.request_contract(request)
    codes = ("600001.XSHG", "600002.XSHG")
    portfolio = service.build_portfolio(
        contract, tuple(full._candidate(code, full._factor(code)) for code in codes),
        tuple(full._valuation(code) for code in codes),
    )
    invested = sum(position.target_amount for position in portfolio.positions)
    assert len(portfolio.positions) == 2
    assert Decimal("38000") < invested <= Decimal("40000")
    assert portfolio.cash == Decimal("80000") - invested
    collected_at = contract.as_of_timestamp + timedelta(hours=3)
    snapshot = FullResearchReceiptAssembler._freeze_projection_created_at(portfolio, collected_at)
    projected = type(portfolio).model_validate(snapshot)
    assert [p.declaration_rule for p in projected.positions] == [
        p.declaration_rule for p in portfolio.positions
    ]


@pytest.mark.parametrize(
    ("intent", "holding"),
    [("RESEARCH", False), ("MONITOR", False), ("FULL_RESEARCH_RECOMMENDATION", True)],
)
def test_current_public_facts_and_cached_quote_respect_their_own_clock(
    state, monkeypatch, intent, holding,
):
    from datetime import UTC, datetime

    from astock.investor_orchestration.domain_contracts import (
        is_current_allocation_research,
        uses_current_research_evidence,
    )
    from astock.investor_orchestration.service import InvestorOrchestrationService

    service = InvestorOrchestrationService(InvestorOrchestrationStore(state.path))
    verifier = RegisteredOutputVerifier(service.store)
    observed = datetime.now(UTC)
    asked = observed - timedelta(hours=2)
    clock = observed
    monkeypatch.setattr("astock.investor_orchestration.output_validation.utc_now", lambda: clock)
    request = full._request("请核对这家公司的公开经营资料", intent=intent)
    request = InvestorRequestEnvelope.model_validate({
        **request.model_dump(), "question_time": asked,
        "metadata": {"full_research_holding_context": holding},
    })
    assert request.normalized_intent.value == intent
    assert uses_current_research_evidence(request) and not is_current_allocation_research(request)
    assert not uses_current_research_evidence(request, "EXTERNAL_ACCOUNT")
    assert not uses_current_research_evidence(request, "PAPER")
    preflight = service.preflight_service.build(request)
    assert preflight.as_of == asked
    source = verifier.objects.put_json({"observed_at": observed.isoformat(), "price": "20"})
    source_id = f"recorded-market-price:{source.sha256}"
    state.register_artifact(
        artifact_id=source_id, artifact_type="RecordedMarketPrice", schema_version="1",
        object_hash=source.sha256, input_hashes=[],
    )
    quote = MarketPriceAnchor(
        price=Decimal("20"), observed_at=observed, available_to_system_at=observed,
        source_artifact_id=source_id, source_object_hash=source.sha256, created_at=observed,
    )
    ref = verifier.objects.put_json(quote.model_dump(mode="json"))
    aid = f"MarketPriceAnchor:{ref.sha256}"
    state.register_artifact(
        artifact_id=aid, artifact_type="MarketPriceAnchor", schema_version=quote.schema_version,
        object_hash=ref.sha256, input_hashes=[source.sha256],
    )
    node = CapabilityNode(
        capability_id="CURRENT_MARKET", output_schema="MarketPriceAnchor",
        requirement=CapabilityRequirement.REQUIRED, freshness_seconds=60,
    )
    verifier.verify(node, (aid,), request, preflight)
    for change in ({"research_mode": "HISTORICAL"}, {"decision_time": asked}):
        frozen = request.model_copy(update=change)
        assert not uses_current_research_evidence(frozen)
        with pytest.raises(ValueError, match="frozen analysis time"):
            verifier.verify(node, (aid,), frozen, preflight)
    clock = observed + timedelta(seconds=61)
    with pytest.raises(ValueError, match="stale"):
        verifier.verify(node, (aid,), request, preflight)


def test_current_clock_accepts_announced_future_event_but_rejects_future_observation():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    future = now + timedelta(days=7)
    check = RegisteredOutputVerifier._check_time
    check({"observed_at": now.isoformat(), "event_timestamp": future.isoformat()})
    with pytest.raises(ValueError, match="verification clock"):
        check({"observed_at": future.isoformat()})
    with pytest.raises(ValueError, match="frozen analysis time"):
        check({"observed_at": now.isoformat()}, now - timedelta(hours=1))


def test_frozen_receipt_registration_clocks_do_not_authorize_late_facts(monkeypatch):
    from datetime import UTC, datetime

    from astock.investor_orchestration.full_research import FullResearchRecommendationService

    receipt = full._build_receipt(
        FullResearchRecommendationService(), full._request("8万元，请推荐股票"),
        all_ineligible=True,
    )
    cutoff = datetime.now(UTC)
    assembled = cutoff + timedelta(minutes=1)
    now = assembled + timedelta(minutes=1)
    monkeypatch.setattr("astock.investor_orchestration.output_validation.utc_now", lambda: now)
    payload = receipt.model_dump(mode="json")
    contract = payload["request_contract"]
    contract["created_at"] = contract["portfolio_assumptions"]["created_at"] = assembled.isoformat()
    entry = payload["source_snapshot"]["sources"][0]
    entry["created_at"] = assembled.isoformat()
    payload["source_manifest"][0]["created_at"] = assembled.isoformat()

    def check():
        model = type(receipt).model_validate(payload)
        RegisteredOutputVerifier._check_output_time(
            model, model.model_dump(mode="json"), cutoff, None,
        )

    check()
    entry["captured_at"] = entry["available_to_system_at"] = assembled.isoformat()
    with pytest.raises(ValueError, match="frozen analysis time"):
        check()
    entry.update(receipt.source_snapshot.sources[0].model_dump(mode="json"))
    contract["created_at"] = (now + timedelta(minutes=1)).isoformat()
    with pytest.raises(ValueError, match="verification clock"):
        check()


def test_multi_company_lineage_checks_all_maps_with_bounded_structure():
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    members = [
        {"company_id": str(i), "evidence_ids": [str(j) for j in range(1500)]}
        for i in range(69)
    ]
    payload = {"observed_at": now.isoformat(), "members": members}
    RegisteredOutputVerifier._check_time(payload, now)
    members[-1]["observed_at"] = (now + timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="frozen analysis time"):
        RegisteredOutputVerifier._check_time(payload, now)

    walk = RegisteredOutputVerifier._payload_mappings
    with pytest.raises(ValueError, match="bounded inspection"):
        walk({"too_wide": [0] * 100_001})
    with pytest.raises(ValueError, match="bounded inspection"):
        walk({"too_many_maps": [{}, {}] * 50_000})
    nested = {}
    for _ in range(66):
        nested = {"nested": nested}
    with pytest.raises(ValueError, match="bounded inspection"):
        walk(nested)


def test_public_allocation_entry_retains_registered_mandate(monkeypatch, state):
    from astock.investor_orchestration.service import InvestorOrchestrationService

    service = InvestorOrchestrationService(InvestorOrchestrationStore(state.path))
    original = full._request("本金8万，推荐不超过4只", intent="FULL_RESEARCH_RECOMMENDATION")
    called = []
    def consume(request, artifacts, *, resume_research_receipt_id=None):
        assert resume_research_receipt_id is None
        called.append((request, artifacts))
        return object(), object(), object()
    monkeypatch.setattr(service, "execute_registered_inputs", consume)
    result = service.execute_current_registered(original, artifacts={})
    assert result.original_request == result.decision_request == original
    assert called == [(original, {})]
