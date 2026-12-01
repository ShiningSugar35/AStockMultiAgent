"""Domain contracts must bind real artifacts, not names or success booleans.

These are isolated contract tests, not the 68 business E2E acceptance suite.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import BaseModel

from astock.investor_orchestration.capabilities import _BASE_NODES
from astock.investor_orchestration.output_validation import RegisteredOutputVerifier, output_model
from astock.investor_orchestration.store import InvestorOrchestrationStore


@pytest.mark.parametrize(
    "capability,expected",
    [
        ("INDUSTRY", "IndustryProfile"),
        ("COMPANY_RESEARCH", "InstitutionalDecisionContext"),
        ("FINANCIAL_INTEGRITY", "FinancialIntegrityEvidencePack"),
        ("GOVERNANCE", "ResearchRoleOutput"),
        ("EVENT_RESEARCH", "ResearchRoleOutput"),
        ("FORECAST_VALUATION", "ValuationPack"),
        ("RED_TEAM", "ResearchRoleOutput"),
        ("COMMITTEE", "ClassifiedTradeProtocol"),
        ("PORTFOLIO", "PortfolioAnalysisReport"),
        ("HOLDING_REVIEW", "HoldingReviewPack"),
        ("FULL_MARKET", "FullResearchInputReadinessReport"),
        ("EXTERNAL_ACCOUNT", "ExternalAccountEvent"),
        ("ETF", "ETFResearchMetrics"),
    ],
)
def test_domain_node_output_is_a_real_canonical_model(capability: str, expected: str) -> None:
    node = _BASE_NODES[capability]
    assert node.output_schema == expected
    model = output_model(node.output_schema)
    assert issubclass(model, BaseModel)
    assert model.__module__.startswith("astock.schemas.")


@pytest.mark.parametrize(
    "contract",
    (
        "ResearchIntent",
        "CompanyResearchIntent",
        "PolicyRegimeProfile",
        "MarketRiskProfile",
        "BlindCandidateShortlist",
        "MarketContextPack",
        "IndependentBullCase",
        "IndependentBearCase",
        "ModelRiskValidationReport",
    ),
)
def test_research_team_members_have_canonical_output_contracts(contract: str) -> None:
    model = output_model(contract)
    assert issubclass(model, BaseModel)
    assert model.__module__ == "astock.schemas.research_team"


def test_current_research_accepts_data_acquired_before_decision_freeze() -> None:
    question_time = datetime.now(UTC)
    acquired_at = question_time + timedelta(days=1)
    decision_time = acquired_at + timedelta(seconds=1)
    payload = {
        "as_of": acquired_at.isoformat(),
        "market_price_anchor": {
            "observed_at": acquired_at.isoformat(),
            "available_to_system_at": acquired_at.isoformat(),
        },
    }
    RegisteredOutputVerifier._check_time(payload, decision_time)



def test_forecast_dates_are_not_confused_with_future_input_availability() -> None:
    cutoff = datetime.now(UTC)
    RegisteredOutputVerifier._check_time(
        {
            "as_of": cutoff.isoformat(),
            "scenarios": [{"forecast_year": cutoff.year + 3, "expected_year_end": "2030-12-31"}],
        },
        cutoff,
    )


def test_parallel_source_id_hash_arrays_are_verified(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    verifier = RegisteredOutputVerifier(store)
    with pytest.raises(ValueError, match="lineage|source"):
        verifier._verify_linked_hashes(
            {
                "source_artifact_ids": ["not-registered"],
                "source_object_hashes": ["0" * 64],
            }
        )


def test_partial_source_id_hash_binding_is_rejected(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    verifier = RegisteredOutputVerifier(store)
    with pytest.raises(ValueError, match="lineage|source"):
        verifier._verify_linked_hashes({"source_artifact_ids": ["missing-hash"]})


@pytest.fixture(scope="module")
def computed_pipeline(tmp_path_factory: pytest.TempPathFactory):
    """Real deterministic domain services; upstream research input is recorded test data.

    This is not live acquisition, an owner approval, or a complete business E2E.
    """
    from astock.core.object_store import ObjectStore
    from astock.research.institutional import InstitutionalResearchService
    from tests.unit.test_institutional_research import (
        _finalize_request,
        _register_claim_with_evidence,
        _register_frozen_pack,
    )

    directory = tmp_path_factory.mktemp("canonical-domain-pipeline")
    store = InvestorOrchestrationStore(directory / "state.sqlite")
    store.initialize()
    from astock.core.state import StateStore

    state = StateStore(store.path)
    objects = ObjectStore(directory / "objects" / "sha256")
    claim = "claim:domain-contract-source"
    evidence, _ = _register_claim_with_evidence(
        state,
        objects,
        claim_id=claim,
        evidence_id="evidence:domain-contract-source",
        source_id="recorded-domain-contract-input",
    )
    frozen = _register_frozen_pack(state, objects, claim_ids=[claim], evidence_ids=[evidence])
    service = InstitutionalResearchService(state, objects)
    bundle = service.finalize(_finalize_request(frozen, claim, evidence))
    assert bundle.status.value == "READY"
    assert service.audit(f"FundamentalModelBundle:{bundle.bundle_id}")["status"] == "PASS"
    return store, state, objects, bundle, evidence


def _request_context(store: InvestorOrchestrationStore):
    import uuid

    from astock.investor_orchestration.models import (
        InvestorRequestEnvelope,
        RequestIntent,
        SideEffectClass,
    )
    from astock.investor_orchestration.preflight import InvestorSessionPreflightService

    identity = f"domain-request:{uuid.uuid4()}"
    request = InvestorRequestEnvelope(
        request_id=identity,
        idempotency_key=identity,
        question_time=datetime.now(UTC),
        user_timezone="Asia/Shanghai",
        raw_text="核验已冻结的测试研究结果",
        normalized_intent=RequestIntent.RESEARCH,
        side_effect=SideEffectClass.READ,
        entity_ids=("XSHG:600001",),
    )
    return request, InvestorSessionPreflightService(store).build(request)


def test_real_industry_and_recomputed_valuation_outputs_are_accepted(computed_pipeline) -> None:
    from decimal import Decimal

    from astock.schemas.institutional_research import ForecastPack

    store, state, objects, bundle, _ = computed_pipeline
    request, preflight = _request_context(store)
    verifier = RegisteredOutputVerifier(store, objects)
    for capability, artifact in (
        ("INDUSTRY", bundle.industry_profile_artifact_id),
        ("FORECAST_VALUATION", bundle.valuation_pack_artifact_id),
    ):
        verifier.verify(_BASE_NODES[capability], (artifact,), request, preflight)
    forecast = verifier.load(bundle.forecast_pack_artifact_id, ForecastPack)
    assert isinstance(forecast, ForecastPack)
    base = next(item for item in forecast.scenarios if item.scenario.value == "BASE")
    assert base.periods[0].fcff == Decimal("15")
    assert state.integrity_check() == "ok"


def test_valid_source_bindings_do_not_depend_on_parallel_array_order(computed_pipeline) -> None:
    store, state, objects, bundle, _ = computed_pipeline
    ids = [bundle.industry_profile_artifact_id, bundle.company_economics_artifact_id]
    hashes = []
    for artifact in ids:
        record = state.artifact_record(artifact)
        assert record is not None
        hashes.append(record["object_hash"])
    assert len(set(hashes)) == 2
    RegisteredOutputVerifier(store, objects)._verify_linked_hashes(
        {
            "source_artifact_ids": ids,
            "source_object_hashes": list(reversed(hashes)),
        }
    )


def test_partial_financial_coverage_cannot_hide_behind_succeeded_status(computed_pipeline) -> None:
    from astock.schemas.financial import FinancialIntegrityEvidencePack
    from astock.schemas.runs import RunStatus
    from tests.unit.test_research_team import _register_financial_pack

    store, state, objects, _, _ = computed_pipeline
    identifier = "FinancialIntegrityEvidencePack:partial-domain-test"
    _register_financial_pack(
        state, objects, artifact_id=identifier, complete=False, company_id="600001",
    )
    verifier = RegisteredOutputVerifier(store, objects)
    partial = verifier.load(identifier, FinancialIntegrityEvidencePack)
    assert isinstance(partial, FinancialIntegrityEvidencePack)
    invalid = partial.model_copy(update={"status": RunStatus.SUCCEEDED})
    ref = objects.put_json(invalid.model_dump(mode="json"))
    invalid_id = "FinancialIntegrityEvidencePack:misleading-success-domain-test"
    state.register_artifact(
        artifact_id=invalid_id,
        artifact_type="FinancialIntegrityEvidencePack",
        schema_version=invalid.schema_version,
        object_hash=ref.sha256,
        input_hashes=[],
    )
    from astock.core.artifact_reading import ArtifactReadError

    request, preflight = _request_context(store)
    with pytest.raises(ArtifactReadError) as captured:
        verifier.verify(_BASE_NODES["FINANCIAL_INTEGRITY"], (invalid_id,), request, preflight)
    assert captured.value.code == "SCHEMA_VALIDATION_FAILED"


def test_real_role_registration_is_accepted_only_for_its_planned_domain(computed_pipeline) -> None:
    from astock.research.team import ResearchTeamService
    from astock.schemas.research_team import (
        ResearchRoleOutput,
        ResearchRoleResult,
        ResearchTeamTaskState,
    )
    from tests.unit.test_research_team import _register_acquisition_report, _typed_role_member_ids

    store, state, objects, bundle, evidence = computed_pipeline
    team = ResearchTeamService(
        project_root=Path(__file__).resolve().parents[2], state=state, objects=objects
    )
    report_id, _ = _register_acquisition_report(state, objects, company_id="600001")
    plan = team.create_company_plan(company_id="600001", acquisition_report_artifact_id=report_id)
    governance_id = None
    for task_id in ("company-intent", "governance-management-quality"):
        task = next(item for item in plan.tasks if item.task_id == task_id)
        typed_members = _typed_role_member_ids(
            team,
            state,
            objects,
            plan_id=plan.plan_id,
            task_id=task_id,
            formal=True,
        )
        member_artifact_ids = typed_members or [bundle.company_economics_artifact_id]
        output = ResearchRoleOutput(
            plan_id=plan.plan_id,
            task_id=task_id,
            output_contract=task.output_contract,
            member_artifact_ids=member_artifact_ids,
            evidence_ids=[evidence],
            readiness_check_results={key: True for key in task.readiness_checks},
            summary="记录式研究输入：依据已冻结公司经济模型复核治理字段。",
        )
        registered = team.register_role_output(output)
        output_id = str(registered["artifact_id"])
        team.register_role_result(
            ResearchRoleResult(
                plan_id=plan.plan_id,
                task_id=task_id,
                state=ResearchTeamTaskState.COMPLETE,
                independent_context_id=f"recorded-context:{task_id}",
                output_artifact_ids=[output_id],
                evidence_ids=[evidence],
            )
        )
        governance_id = output_id
    assert governance_id is not None
    request, preflight = _request_context(store)
    verifier = RegisteredOutputVerifier(store, objects)
    verifier.verify(_BASE_NODES["GOVERNANCE"], (governance_id,), request, preflight)
    with pytest.raises(ValueError, match="role/contract"):
        verifier.verify(_BASE_NODES["EVENT_RESEARCH"], (governance_id,), request, preflight)
    alien = request.model_copy(update={"entity_ids": ("XSHE:000001",)})
    with pytest.raises(ValueError, match="another security"):
        verifier.verify(_BASE_NODES["GOVERNANCE"], (governance_id,), alien, preflight)


def test_empty_ready_boolean_is_not_a_full_market_admission(computed_pipeline) -> None:
    from astock.schemas.research_team import (
        FullResearchInputReadinessReport,
        FullResearchInputReadinessStatus,
    )

    store, state, objects, _, _ = computed_pipeline
    output = FullResearchInputReadinessReport(
        report_id="unearned-readiness",
        plan_id="not-a-real-full-market-plan",
        status=FullResearchInputReadinessStatus.READY,
        required_checks=[],
        passed_checks=[],
        missing_or_failed_checks=[],
        full_research_input_ready=True,
    )
    ref = objects.put_json(output.model_dump(mode="json"))
    artifact = "FullResearchInputReadinessReport:unearned-readiness"
    state.register_artifact(
        artifact_id=artifact,
        artifact_type=type(output).__name__,
        schema_version=output.schema_version,
        object_hash=ref.sha256,
        input_hashes=[],
    )
    request, preflight = _request_context(store)
    with pytest.raises(ValueError, match="FULL_MARKET"):
        RegisteredOutputVerifier(store, objects).verify(
            _BASE_NODES["FULL_MARKET"],
            (artifact,),
            request,
            preflight,
        )


def test_nested_artifact_graph_is_bounded() -> None:
    payload = {"as_of": datetime.now(UTC).isoformat()}
    for _ in range(70):
        payload = {"nested": payload}
    with pytest.raises(ValueError, match="bounded"):
        RegisteredOutputVerifier._check_time(payload, datetime.now(UTC))

def _domain_member(state, objects, model, *, identifier=None, inputs=()):
    body = model.model_dump(mode="json")
    digest = objects.put_json(body).sha256
    name = type(model).__name__
    artifact_id = identifier or f"{name}:{digest}"
    state.register_artifact(
        artifact_id=artifact_id, artifact_type=name, object_hash=digest,
        schema_version=body.get("schema_version", "investor-request-envelope-v1"),
        input_hashes=sorted(inputs),
    )
    return artifact_id


def _complete_scoped_role(team, plan, task_id, members, evidence):
    from astock.schemas.research_team import ResearchRoleOutput, ResearchRoleResult

    task = next(t for t in plan.tasks if t.task_id == task_id)
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id=task_id, output_contract=task.output_contract,
        member_artifact_ids=sorted(members), evidence_ids=[evidence],
        readiness_check_results={key: True for key in task.readiness_checks},
        summary="Registered scoped role used to exercise the consumer contract.",
    )
    records = [team.state.artifact_record(member) for member in members]
    assert all(record is not None for record in records)
    output_id = _domain_member(
        team.state, team.objects, output, inputs=[record["object_hash"] for record in records],
    )
    result = ResearchRoleResult.model_validate({
        "plan_id": plan.plan_id, "task_id": task_id, "state": "COMPLETE",
        "independent_context_id": task_id, "output_artifact_ids": [output_id],
        "evidence_ids": [evidence],
    })
    team.register_role_result(result)
    return output_id


def _scoped_seed_report(as_of):
    from astock.schemas.research_seeds import ResearchSeedReport

    identities = (("600001", "XSHG"), ("000001", "XSHE"), ("920599", "BJSE"))
    return ResearchSeedReport.model_validate({
        "report_id": "domain-scope-seeds", "as_of": as_of, "data_cutoff_at": as_of,
        "status": "READY", "profiles": [], "seeds": [
            {"seed_id": code, "company_id": code, "market": market, "name": code,
             "origins": ["MARKET"], "research_priority_score": 0.5,
             "reason_codes": ["RECORDED_FIXTURE"]}
            for code, market in identities
        ],
        "source_snapshot_ids": [], "source_object_hashes": [], "warning_codes": [],
        "market_seed_count": len(identities), "expert_seed_count": 0,
        "existing_candidate_seed_count": 0,
    })


@pytest.fixture(scope="module")
def market_role_graph(computed_pipeline):
    from astock.research.team import ResearchTeamService
    from astock.schemas.full_research import GovernanceAssessment
    from tests.unit.test_research_team import _typed_role_member_ids

    store, state, objects, _, evidence = computed_pipeline
    team = ResearchTeamService(
        project_root=Path(__file__).resolve().parents[2], state=state, objects=objects,
    )
    original = team.create_full_market_plan()
    tasks = [task.model_copy(update={
        "dependencies": [] if task.task_id == "universe-acquisition" else ["universe-acquisition"],
    }) for task in original.tasks if task.task_id in {
        "universe-acquisition", "company-governance", "company-catalyst", "independent-review",
    }]
    plan = original.model_copy(update={
        "plan_id": f"{original.plan_id}:scope-fixture", "tasks": tasks,
    })
    team._persist_plan(plan)
    seeds = _scoped_seed_report(original.as_of)
    seed_id = _domain_member(state, objects, seeds)
    _complete_scoped_role(team, plan, "universe-acquisition", [seed_id], evidence)
    typed = _typed_role_member_ids(
        team, state, objects, plan_id=plan.plan_id, task_id="company-governance", formal=True,
    )
    assert typed
    verifier = RegisteredOutputVerifier(store, objects)
    gov = verifier.load(typed[0], GovernanceAssessment)
    return team, plan, gov, verifier, evidence


def _scoped_request(verifier, pin):
    from astock.investor_orchestration.models import InvestorRequestEnvelope, RequestIntent
    from astock.investor_orchestration.utils import content_hash

    base, _ = _request_context(verifier.store)
    request = InvestorRequestEnvelope.model_validate({
        **base.model_dump(),
        "normalized_intent": RequestIntent.FULL_RESEARCH_RECOMMENDATION,
        "entity_ids": ("XSHG:600001", "XSHE:000001"),
        "metadata": {} if pin is None else {"reused_research_plan_id": pin},
    })
    _domain_member(verifier.state, verifier.objects, request,
                   identifier=f"InvestorRequestEnvelope:{content_hash(request.request_id)}")
    return request


def _freeze_committee_plan_binding(verifier, request, plan):
    from astock.committee import CommitteeRepository, load_committee_rules
    from astock.investor_orchestration.utils import content_hash
    from astock.schemas.committee import (
        CommitteeArtifactReference,
        CommitteeAssessmentSnapshot,
        CommitteeInputBundle,
    )
    from tests.unit.test_committee_schemas import _assessment

    state, objects = verifier.state, verifier.objects
    repository = CommitteeRepository(state, objects)
    config = Path(__file__).resolve().parents[2] / "configs/committee_rules.yaml"
    rules = load_committee_rules(config)
    rule_hash = objects.put_json(rules.model_dump(mode="json")).sha256
    repository.register_rules(rules, object_hash=rule_hash, config_hash=rule_hash)
    envelope_id = f"InvestorRequestEnvelope:{content_hash(request.request_id)}"
    refs = []
    for identifier in (envelope_id, f"ResearchTeamPlan:{plan.plan_id}"):
        record = state.artifact_record(identifier)
        assert record is not None
        refs.append(CommitteeArtifactReference.model_validate({
            "artifact_id": identifier, "artifact_type": record["type"], "role": "STATE",
            "object_sha256": record["object_hash"],
        }))
    assessment = CommitteeAssessmentSnapshot.model_validate({
        **_assessment().model_dump(), "company_id": "600001", "request_id": request.request_id,
        "assessment_id": "assessment:" + request.request_id,
        "request_sha256": content_hash(request),
    })
    assessment_hash = objects.put_json(assessment.model_dump(mode="json")).sha256
    repository.register_assessment(assessment, object_hash=assessment_hash)
    bundle = CommitteeInputBundle.model_validate({
        "bundle_id": "bundle:" + request.request_id, "scope": "NEW_CANDIDATE",
        "company_id": assessment.company_id, "as_of": assessment.as_of, "artifact_references": refs,
        "rules_version": rules.rules_version, "engine_version": rules.engine_version,
        "skill_versions": {}, "bundle_sha256": content_hash(refs),
        "access_policy": {"frozen_artifact_hashes": sorted(ref.object_sha256 for ref in refs)},
    })
    repository.register_bundle(
        bundle, assessment_id=assessment.assessment_id, counter_case_id=None,
        object_hash=objects.put_json(bundle.model_dump(mode="json")).sha256,
    )


@pytest.mark.parametrize("pin", [True, False], ids=["pinned-reuse", "registered-unpinned-bundle"])
def test_full_market_role_binds_typed_members_and_registered_request(market_role_graph, pin):
    team, plan, gov, verifier, evidence = market_role_graph
    request = _scoped_request(verifier, plan.plan_id if pin else None)
    if not pin:
        _freeze_committee_plan_binding(verifier, request, plan)
    ids = [_domain_member(team.state, team.objects, gov.model_copy(update={"instrument_id": code}))
           for code in ("600001", "000001")]
    output_id = _complete_scoped_role(team, plan, "company-governance", ids, evidence)
    verifier._verify_registered_artifact(
        node=_BASE_NODES["GOVERNANCE"], artifact_id=output_id,
        model=output_model("ResearchRoleOutput"), request=request,
    )


@pytest.mark.parametrize(("codes", "defect", "error"), [
    (("600001",), "", "exact requested securities"),
    (("600001", "000001", "920599"), "", "exact requested securities"),
    (("XSHG:600001", "XSHG:000001"), "", "market differs"),
    (("600001", "XSHG:600001"), "", "exact requested securities"),
    (("600001", "000001"), "wrong-type", "required artifact type"),
    (("600001", "000001"), "another-plan", "another research plan"),
    (("600001", "000001"), "another-request", "no frozen committee input"),
])
def test_full_market_role_rejects_registered_scope_substitutions(
    market_role_graph, codes, defect, error,
):
    team, plan, gov, verifier, evidence = market_role_graph
    pin = {"another-plan": "foreign-plan", "another-request": None}.get(defect, plan.plan_id)
    request = _scoped_request(verifier, pin)
    members = [
        _domain_member(team.state, team.objects, gov.model_copy(update={"instrument_id": code}))
        for code in codes
    ]
    if defect == "wrong-type":
        members[0] = _domain_member(team.state, team.objects, _scoped_seed_report(plan.as_of))
    output_id = _complete_scoped_role(team, plan, "company-governance", members, evidence)
    with pytest.raises(ValueError, match=error):
        verifier._verify_registered_artifact(
            node=_BASE_NODES["GOVERNANCE"], artifact_id=output_id,
            model=output_model("ResearchRoleOutput"), request=request,
        )


@pytest.mark.parametrize(("capability", "task_id", "contract"), [
    ("EVENT_RESEARCH", "company-catalyst", "NewsEventResearchPack"),
    ("RED_TEAM", "independent-review", "ChallengerAssessment"),
])
def test_scoped_domain_members_preserve_the_independent_review_chain(
    market_role_graph, capability, task_id, contract,
):
    from astock.schemas.full_research import ChallengerAssessment, NewsEventResearchPack
    from astock.schemas.research_team import ResearchRoleOutput
    from tests.unit.test_research_team import _typed_role_member_ids

    team, plan, _, verifier, evidence = market_role_graph
    request = _scoped_request(verifier, plan.plan_id)
    typed = _typed_role_member_ids(
        team, team.state, team.objects, plan_id=plan.plan_id, task_id=task_id, formal=True,
    )
    assert typed
    member = next(verifier.load(identifier, output_model(contract)) for identifier in typed
                  if identifier.startswith(contract + ":"))
    assert isinstance(member, (ChallengerAssessment, NewsEventResearchPack))
    members = [
        _domain_member(team.state, team.objects, member.model_copy(update={"instrument_id": key}))
        for key in request.entity_ids
    ]
    output_id = _complete_scoped_role(team, plan, task_id, members, evidence)

    def verify():
        verifier._verify_registered_artifact(
            node=_BASE_NODES[capability], artifact_id=output_id,
            model=ResearchRoleOutput, request=request,
        )

    if capability == "RED_TEAM":
        with pytest.raises(ValueError, match="unknown task"):
            verify()
    else:
        verify()


def test_superseded_role_output_cannot_reuse_its_prior_success(market_role_graph):
    from astock.investor_orchestration.preflight import InvestorSessionPreflightService

    team, plan, gov, verifier, evidence = market_role_graph
    request = _scoped_request(verifier, plan.plan_id)
    preflight = verifier.store.get_preflight_for_request(request.request_id)
    if preflight is None:
        preflight = InvestorSessionPreflightService(verifier.store).build(request)

    def complete(stability):
        members = [
            _domain_member(team.state, team.objects, gov.model_copy(update={
                "instrument_id": identity, "management_stability": stability,
            }))
            for identity in request.entity_ids
        ]
        return _complete_scoped_role(team, plan, "company-governance", members, evidence)

    node = _BASE_NODES["GOVERNANCE"]
    first = complete("Initial registered assessment")
    verifier.verify(node, (first,), request, preflight)
    second = complete("Revised registered assessment")
    assert second != first
    verifier.verify(node, (second,), request, preflight)
    with pytest.raises(ValueError, match="not the canonical completed task output"):
        verifier.verify(node, (first,), request, preflight)
