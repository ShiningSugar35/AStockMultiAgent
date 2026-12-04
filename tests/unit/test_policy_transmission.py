"""Frozen policy and financial counterexamples through the existing research contracts."""

from datetime import date, timedelta
from decimal import Decimal

import pymupdf
import pytest
from pydantic import ValidationError

from astock.candidates.discovery_features import build_discovery_features
from astock.documents import (
    DocumentPageRepository,
    DocumentRepository,
    OfficialWebDocumentCaptureService,
    PdfParseService,
)
from astock.evidence import ClaimEvidenceService, EvidenceRepository
from astock.research.web_tools import WebToolExecutionService
from astock.schemas import AgentSourceProposal, DocumentType, EvidenceGrade, FactStatus
from astock.schemas.evidence import (
    Claim,
    ClaimEvidenceBundle,
    ClaimEvidenceLink,
    ClaimStatus,
    ClaimType,
    EvidenceRelation,
    ReviewerStatus,
)
from astock.schemas.financial import FinancialFieldCode as Field
from astock.schemas.financial import FinancialFindingStatus as Status
from astock.schemas.financial import FinancialIndustryProfile as Industry
from astock.schemas.financial import FinancialUnit as Unit
from astock.schemas.financial_sources import FinancialStatementScope as Scope
from astock.schemas.full_research import IndustryResearchOutcome
from astock.schemas.policy_transmission import (
    AttributedExpectation,
    EvidenceQuote,
    ObservedLag,
    OperatingDependency,
    PolicyEvent,
    PolicyMeasure,
    PolicyResponsibility,
    TransmissionLink,
    contains_complete_statement,
)
from astock.schemas.research_team import (
    FullResearchInputReadinessRequest,
    PolicyRegimeProfile,
    ResearchRoleOutput,
    ResearchRoleResult,
    ResearchTeamTaskState,
)
from astock.schemas.web_tools import WebToolRequest
from tests.unit.test_discovery_features import fact, packet
from tests.unit.test_research_team import (
    NOW,
    _complete_task,
    _register_acquisition_report,
    _register_output,
    _register_typed_component,
    _service,
    _typed_role_evidence,
)
from tests.unit.test_web_tools import ROOT, host, receipt


@pytest.mark.parametrize("reload_frozen_plan", [False, True])
def test_empty_policy_labels_require_typed_members_and_allow_repair(tmp_path, reload_frozen_plan):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW)
    if reload_frozen_plan:
        # The stored pre-existing plan keeps its original empty policy label set.
        loaded = team.get_plan(plan.plan_id)
        assert loaded is not None
        plan = loaded
    task = next(item for item in plan.tasks if item.task_id == "policy-regime")
    assert task.readiness_checks == []
    _complete_task(team, state, objects, plan_id=plan.plan_id, task_id="cio-intent")
    independent = team._task_checkpoint(plan.plan_id, "cio-intent")
    evidence_id = _typed_role_evidence(state, objects, suffix="policy effect remains uncertain")
    _register_output(state, objects, "untyped-market-policy")
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id=task.task_id, output_contract=task.output_contract,
        member_artifact_ids=["untyped-market-policy"], evidence_ids=[evidence_id],
        readiness_check_results={}, summary="Policy effect remains uncertain.",
    )
    with pytest.raises(ValueError, match="typed PolicyRegimeProfile"):
        team.register_role_output(output)
    profile = PolicyRegimeProfile(
        as_of=NOW, summary="Effect is unknown; no company receipt has been observed.",
        evidence_ids=[evidence_id],
    )
    _register_typed_component(state, objects, artifact_id="typed-market-policy", component=profile)
    repaired = output.model_copy(update={"member_artifact_ids": ["typed-market-policy"]})
    missing = profile.model_copy(update={"missing_public_facts": ("预算由谁核定？",)})
    _register_typed_component(state, objects, artifact_id="open-policy-gap", component=missing)
    gap = team.register_role_output(output.model_copy(update={
        "member_artifact_ids": ["open-policy-gap"],
    }))
    assert gap["status"] == "PUBLIC_FACT_MISSING"
    assert gap["next_command"] == "web-tool-run"
    requests = gap["web_requests"]
    assert isinstance(requests, list) and requests
    request = WebToolRequest.model_validate(requests[0])
    assert request.operation == "SEARCH"
    assert request.expected_fact == "预算由谁核定？"
    assert "artifact_id" not in gap
    web = WebToolExecutionService(ROOT, state, objects, clock=lambda: NOW)
    capability = host(observed_at=NOW, expires_at=NOW + timedelta(minutes=10))
    handoff = web.run(request, capability)
    assert handoff["host_call"]["tool_name"] == "search_web"
    result = web.complete_host(receipt(handoff, observed_at=NOW, hits=[{
        "url": "https://www.sse.com.cn/disclosure/listedinfo/example.pdf",
        "title": "Budget decision",
    }]))
    assert result["billing"] == "INCLUDED" and not result["formal_use_allowed"]
    assert web.run(request, capability)["result_hash"] == result["result_hash"]
    # A search receipt has no formal authority. Model a separately admitted official original.
    words = "The budget office approves the allocation."
    recovered_id = _recover_policy_original(state, objects, result["results"][0]["url"], words)
    quote = EvidenceQuote(evidence_id=recovered_id, excerpt=words)
    measure = PolicyMeasure(
        measure="test appropriation", issuer="budget office", applies_to="eligible projects",
        instrument="FISCAL", tool="allocation", stage="ANNOUNCED",
        events=(PolicyEvent(event="PUBLISHED", occurred_on=NOW.date(), source=quote),),
        responsibilities=(PolicyResponsibility(
            jurisdiction="test jurisdiction", actor="budget office", responsibility=words,
            function="BUDGET_ALLOCATION", source_date=NOW.date(), source=quote,
        ),), invalidation_condition="allocation revoked",
    )
    recovered = PolicyRegimeProfile(
        as_of=NOW, summary="Authority identified; project awards remain uncertain.",
        evidence_ids=[recovered_id], measures=(measure,),
    )
    _register_typed_component(state, objects, artifact_id="funding-authority", component=recovered)
    restored = output.model_copy(update={
        "member_artifact_ids": ["funding-authority"], "evidence_ids": [recovered_id],
    })
    accepted = team.register_role_output(restored)
    assert accepted["status"] == "REGISTERED"
    assert team.register_role_output(repaired)["status"] == "REGISTERED"
    team.register_role_result(ResearchRoleResult(
        plan_id=plan.plan_id, task_id=task.task_id, state=ResearchTeamTaskState.COMPLETE,
        independent_context_id="policy-recovery",
        output_artifact_ids=[str(accepted["artifact_id"])],
        evidence_ids=[recovered_id],
    ))
    completed = team.status(plan.plan_id)["completed_tasks"]
    assert isinstance(completed, list)
    assert task.task_id in completed
    assert team._task_checkpoint(plan.plan_id, "cio-intent") == independent
    assert team.get_plan(plan.plan_id) == plan
    assert team.status(plan.plan_id)["full_research_input_ready"] is False


def _recover_policy_original(state, objects, url, words):
    # Simulated separately downloaded response bytes; the host search returns only its URL.
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), words)
        raw = pdf.tobytes()
    proposal = AgentSourceProposal.model_validate({
        "requested_capability": "disclosure.document", "candidate_url": url,
        "query": "issuer disclosure describing appropriation", "expected_fact": words,
        "preferred_source_class": "PRIMARY_OFFICIAL_WEB", "formal_use": True,
        "require_complete": False, "reason": "capture one exact official disclosure",
    })
    capture = OfficialWebDocumentCaptureService(state, objects).capture(
        proposal, raw, title="Policy allocation disclosure", company_ids=["600000"],
        published_at=NOW, observed_at=NOW, document_type=DocumentType.ANNOUNCEMENT,
    )
    documents, pages = DocumentRepository(state), DocumentPageRepository(state)
    document = documents.get_model(capture.document_id)
    snapshot = documents.snapshot(capture.snapshot_id)
    assert document and snapshot and str(capture.source_url) == url
    parsed = PdfParseService(objects, state, pages).parse(document, snapshot, ocr_enabled=False)
    evidence = ClaimEvidenceService(objects, state, pages, documents, EvidenceRepository(state))
    return evidence.create_page_evidence(
        page_id=parsed.page_ids[0], char_start=0, char_end=len(words),
        evidence_grade=EvidenceGrade.PRIMARY_OFFICIAL, fact_status=FactStatus.DIRECT,
        entity_ids=["company:600000"],
    ).evidence_id


def test_policy_authority_needs_a_named_actor_in_the_original():
    quote = EvidenceQuote(evidence_id="e1", excerpt="预算委员会在本财年负责拨款。")
    values = dict(
        jurisdiction="案例地区", responsibility="在本财年负责拨款", function="BUDGET_ALLOCATION",
        source_date=NOW.date(), source=quote,
    )
    assert PolicyResponsibility.model_validate({**values, "actor": "预算委员会"}).source == quote
    translated = PolicyResponsibility.model_validate({
        **values, "actor": "Budget Committee", "source_name": "预算委员会",
    })
    assert translated.source.excerpt == quote.excerpt
    with pytest.raises(ValidationError, match="naming the actor"):
        PolicyResponsibility.model_validate({**values, "actor": "未列名的执行机构"})


def test_old_untyped_market_result_must_be_repaired_before_completion_or_replay(
    tmp_path, monkeypatch,
):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW)
    _complete_task(team, state, objects, plan_id=plan.plan_id, task_id="cio-intent")
    _register_output(state, objects, "historical-notes")
    evidence = _typed_role_evidence(state, objects, suffix="old policy notes")
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id="policy-regime", output_contract="PolicyRegimeProfile",
        member_artifact_ids=["historical-notes"], evidence_ids=[evidence],
        readiness_check_results={}, summary="Frozen before typed policies were required.",
    )
    # Persist the historical contract through the normal CAS, registry and checkpoint writers.
    with monkeypatch.context() as old:
        old.setattr(team, "_policy_role_checks", lambda *_: {})
        previous_output = team.register_role_output(output)
    result = ResearchRoleResult(
        plan_id=plan.plan_id, task_id="policy-regime", state=ResearchTeamTaskState.COMPLETE,
        independent_context_id="legacy-policy",
        output_artifact_ids=[str(previous_output["artifact_id"])],
        evidence_ids=[evidence],
    )
    with pytest.raises(ValueError, match="typed PolicyRegimeProfile"):
        team.register_role_result(result)

    with monkeypatch.context() as old:
        old.setattr(team, "_policy_role_checks", lambda *_: {})
        previous_result = team.register_role_result(result)
        for task in plan.tasks:
            if task.task_id not in {"cio-intent", "policy-regime", "recommendation-gate"}:
                _complete_task(team, state, objects, plan_id=plan.plan_id, task_id=task.task_id)

    original_hashes = {}
    for original in (previous_output, previous_result):
        artifact_id = str(original["artifact_id"])
        record = state.artifact_record(artifact_id)
        assert record is not None and objects.verify(record["object_hash"])
        original_hashes[artifact_id] = record["object_hash"]

    read = FullResearchInputReadinessRequest(plan_id=plan.plan_id)
    ready = team.status(plan.plan_id)["ready_tasks"]
    assert isinstance(ready, list)
    assert "policy-regime" in ready
    assert "TEAM_DAG_COMPLETE" in team.evaluate_readiness(read).missing_or_failed_checks
    _complete_task(team, state, objects, plan_id=plan.plan_id, task_id="policy-regime")
    assert "TEAM_DAG_COMPLETE" in team.evaluate_readiness(read).passed_checks
    for artifact_id, original_hash in original_hashes.items():
        record = state.artifact_record(artifact_id)
        assert record is not None and record["object_hash"] == original_hash
        assert objects.verify(original_hash)


def test_company_policy_explicit_false_preserves_partial_work(tmp_path):
    team, state, objects = _service(tmp_path)
    report, _ = _register_acquisition_report(state, objects, ready=True)
    plan = team.create_company_plan(company_id="600000", acquisition_report_artifact_id=report)
    evidence_id = _typed_role_evidence(state, objects, suffix="partial policy investigation")
    _register_output(state, objects, "partial-policy-notes")
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id="policy-regime", output_contract="PolicyRegimeProfile",
        member_artifact_ids=["partial-policy-notes"], evidence_ids=[evidence_id],
        readiness_check_results={"POLICY_REGIME": False}, summary="Partial investigation.",
    )
    assert team.register_role_output(output)["status"] == "REGISTERED"
    assert team.status(plan.plan_id)["full_research_input_ready"] is False


def test_market_wide_policy_completes_without_a_fabricated_company(tmp_path):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW)
    _complete_task(team, state, objects, plan_id=plan.plan_id, task_id="cio-intent")
    for task_id in ("macro-regime", "liquidity-risk", "universe-acquisition",
                    "blind-candidate-scan"):
        _complete_task(team, state, objects, plan_id=plan.plan_id, task_id=task_id)
    before = team.status(plan.plan_id)["ready_tasks"]
    assert isinstance(before, list)
    assert "policy-regime" in before
    assert "sector-comparison" not in before
    policy_task = next(task for task in plan.tasks if task.task_id == "policy-regime")
    original = "The central bank published eligibility rules for the credit facility."
    evidence_id = _typed_role_evidence(state, objects, suffix=original)
    quote = EvidenceQuote(evidence_id=evidence_id, excerpt=original)
    measure = PolicyMeasure(
        measure="sector credit facility", issuer="central bank", executor="eligible lenders",
        applies_to="qualifying industry projects", instrument="CREDIT", tool="credit facility",
        stage="ANNOUNCED",
        events=(PolicyEvent(event="PUBLISHED", occurred_on=NOW.date(), source=quote),),
        responsibilities=(PolicyResponsibility(
            jurisdiction="test jurisdiction", actor="central bank", function="ELIGIBILITY",
            responsibility="published eligibility rules", source_date=NOW.date(), source=quote,
        ),),
        invalidation_condition="eligible projects or funded lending fail to materialize",
    )
    profile = PolicyRegimeProfile(
        as_of=NOW, summary="Published facility; company receipt remains unobserved.",
        measures=(measure,), evidence_ids=[evidence_id],
    )
    assert profile.company_id is None
    assert "company_id" not in profile.model_dump(mode="json")
    _register_typed_component(state, objects, artifact_id="market-policy", component=profile)
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id="policy-regime", output_contract="PolicyRegimeProfile",
        member_artifact_ids=["market-policy"], evidence_ids=[evidence_id],
        readiness_check_results={check: True for check in policy_task.readiness_checks},
        summary=profile.summary,
    )
    registered = team.register_role_output(output)
    team.register_role_result(ResearchRoleResult(
        plan_id=plan.plan_id, task_id="policy-regime", state=ResearchTeamTaskState.COMPLETE,
        independent_context_id="market-policy-context",
        output_artifact_ids=[str(registered["artifact_id"])], evidence_ids=[evidence_id],
    ))
    status = team.status(plan.plan_id)
    completed, ready = status["completed_tasks"], status["ready_tasks"]
    assert isinstance(completed, list) and isinstance(ready, list)
    assert {"policy-regime", "macro-regime"} <= set(completed)
    assert "sector-comparison" in ready
    assert status["full_research_input_ready"] is False

    report, _ = _register_acquisition_report(state, objects, ready=True)
    company = team.create_company_plan(company_id="600000", acquisition_report_artifact_id=report)
    company_task = next(task for task in company.tasks if task.task_id == "policy-regime")
    with pytest.raises(ValueError, match="company mismatch"):
        team.register_role_output(output.model_copy(update={
            "plan_id": company.plan_id,
            "readiness_check_results": {check: True for check in company_task.readiness_checks},
        }))

    cash = PolicyEvent(
        event="CASH_RECEIPT_OBSERVED", occurred_on=NOW.date(), source=quote,
        validated_claim_id="unbound-receipt",
    )
    with pytest.raises(ValidationError, match="explicit issuer"):
        PolicyRegimeProfile.model_validate({
            **profile.model_dump(),
            "measures": [measure.model_copy(update={
                "stage": "CASH_RECEIVED", "events": (cash,),
            }).model_dump()],
        })


def test_mixed_policy_retains_stage_dated_originals_and_issuer_identity(tmp_path):
    team, state, objects = _service(tmp_path)
    report, _ = _register_acquisition_report(state, objects, ready=True)
    plan = team.create_company_plan(company_id="600000", acquisition_report_artifact_id=report)
    sources = {}
    for excerpt in (
        "budget announced", "no receipt observed", "permit requirement enforced", "grant received",
    ):
        key = _typed_role_evidence(state, objects, suffix=excerpt)
        sources[excerpt] = EvidenceQuote(evidence_id=key, excerpt=excerpt)
    grant = PolicyMeasure(
        measure="grant", issuer="agency", applies_to="qualifying plants", instrument="FISCAL",
        tool="subsidy", stage="ANNOUNCED", executor="municipality",
        events=(PolicyEvent(event="PUBLISHED", occurred_on=NOW.date(),
                            source=sources["budget announced"]),),
        counterevidence=(sources["no receipt observed"],),
        invalidation_condition="expiry before approval",
    )
    permit = PolicyMeasure(
        measure="permit", issuer="regulator", applies_to="plant", instrument="REGULATORY",
        tool="permit", stage="ENFORCED",
        events=(PolicyEvent(
            event="ENFORCEMENT_OBSERVED", source=sources["permit requirement enforced"],
        ),),
        invalidation_condition="permit exemption",
    )
    profile = PolicyRegimeProfile(
        company_id="600000", as_of=NOW, measures=(grant, permit), summary="Mixed instruments.",
        evidence_ids=sorted(c.evidence_id for c in sources.values()),
    )

    def submit(key, value):
        _register_typed_component(state, objects, artifact_id=key, component=value)
        return team.register_role_output(ResearchRoleOutput(
            plan_id=plan.plan_id, task_id="policy-regime", output_contract="PolicyRegimeProfile",
            member_artifact_ids=[key], evidence_ids=profile.evidence_ids, summary="Mixed.",
            readiness_check_results={"POLICY_REGIME": True},
        ))

    assert submit("mixed-frozen", profile)["status"] == "REGISTERED"
    _register_output(state, objects, "untyped-policy")
    with pytest.raises(ValueError, match="POLICY_REGIME must be derived"):
        team.register_role_output(ResearchRoleOutput(
            plan_id=plan.plan_id, task_id="policy-regime", output_contract="PolicyRegimeProfile",
            member_artifact_ids=["untyped-policy"], evidence_ids=profile.evidence_ids,
            readiness_check_results={"POLICY_REGIME": True}, summary="arbitrary member",
        ))
    cash_event = PolicyEvent(
        event="CASH_RECEIPT_OBSERVED", occurred_on=NOW.date(), validated_claim_id="receipt",
        source=sources["grant received"],
    )
    cash = profile.model_copy(update={"measures": (
        grant.model_copy(update={"stage": "CASH_RECEIVED", "events": (cash_event,)}),
    )})
    with pytest.raises(ValueError, match="validated issuer/measure/date"):
        submit("missing-receipt", cash)
    EvidenceRepository(state).register_claim_bundle(ClaimEvidenceBundle(
        claim=Claim(
            claim_id="receipt", subject_id="company:600000", predicate="policy.cash_received",
            object_json={"measure": "grant", "received_on": NOW.date().isoformat()},
            as_of=NOW, claim_type=ClaimType.FACT, status=ClaimStatus.VALIDATED, confidence=1.0,
        ),
        links=[ClaimEvidenceLink(
            claim_id="receipt", evidence_id=sources["grant received"].evidence_id,
            relation=EvidenceRelation.SUPPORT, reviewer_status=ReviewerStatus.HUMAN_APPROVED,
        )],
    ))
    assert submit("verified-receipt", cash)["status"] == "REGISTERED"
    unrelated = cash_event.model_copy(update={"source": sources["budget announced"]})
    with pytest.raises(ValueError, match="validated issuer/measure/date"):
        submit("not-receipt", cash.model_copy(update={"measures": (
            cash.measures[0].model_copy(update={"events": (unrelated,)}),
        )}))
    assert permit.funding_source is None and permit.events[0].occurred_on is None
    with pytest.raises(ValidationError, match="corresponding observation"):
        PolicyMeasure.model_validate({**grant.model_dump(), "stage": "CASH_RECEIVED"})
    forged_quote = grant.events[0].source.model_copy(update={"excerpt": "cash received"})
    event = grant.events[0].model_copy(update={"source": forged_quote})
    forged_grant = grant.model_copy(update={"events": (event,)})
    forged = profile.model_copy(update={"measures": (forged_grant,)})
    with pytest.raises(ValueError, match="absent from the frozen excerpt"):
        submit("fabricated", forged)
    with pytest.raises(ValueError, match="company mismatch"):
        submit("foreign", profile.model_copy(update={"company_id": "000001"}))


@pytest.mark.parametrize(
    ("original", "statement", "expected"),
    [
        ("Target 10.50 CNY.", "Target 10.50 CNY.", True),
        ("Target 10.50 CNY.", "Target 10.", False),
        ("Target 10.50 CNY.", "50 CNY.", False),
        ("Target .50 CNY.", "Target .50 CNY.", True),
        ("Target .50 CNY.", "Target .", False),
        ("Target .50 CNY.", "50 CNY.", False),
        ("Target is 10. 2027 follows.", "Target is 10.", True),
        ("Target is 10. 2027 follows.", "2027 follows.", True),
        ("Approved.2027 follows.", "2027 follows.", False),
        ("目标为10。随后复核。", "目标为10。", True),
        ("We reject the claim that margins will recover.", "margins will recover.", False),
        ("Margins may temporarily recover.", "Margins recover.", False),
    ],
)
def test_complete_statement_preserves_numbers_and_sentence_edges(original, statement, expected):
    assert contains_complete_statement(original, statement) is expected


def test_business_mix_unknown_lag_and_attributed_forecast_remain_separate(tmp_path):
    team, state, objects = _service(tmp_path)
    report, _ = _register_acquisition_report(state, objects, ready=True)
    plan = team.create_company_plan(company_id="600000", acquisition_report_artifact_id=report)
    def source(text):
        key = _typed_role_evidence(state, objects, suffix=text)
        return EvidenceQuote(evidence_id=key, excerpt=text)
    quote = source("Orders have grown.")
    other = source("Returns also grew.")
    statement = "Our 2027 scenario targets 10.50 CNY at year-end 2027."
    signed = source("Author: Analyst A. " + statement)
    observed = TransmissionLink(
        driver="orders", business_scope="retail segment", outcome="CASH_FLOW",
        condition="on customer payment", observation="Returns offset some orders.",
        status="CONFLICTED", sources=(quote,), counterevidence=(other,),
    )
    unknown = TransmissionLink(
        driver="administered fuel price", business_scope="refinery",
        condition="depends on purchase and inventory cycle", outcome="COST",
        observation="segment mix and tax unknown", status="UNKNOWN",
    )
    assert unknown.lag is None and not unknown.sources
    dims = ("demand", "supply_capacity", "inventory", "pricing", "capital_expenditure",
            "competition", "policy", "technology", "cycle_position", "value_chain_bargaining_power",
            "valuation_percentile")
    outcome = IndustryResearchOutcome(
        industry_id="mixed", industry_score=Decimal("0"), cycle_phase="MIXED",
        competitive_intensity="UNKNOWN", dimensions=dict.fromkeys(dims, "UNKNOWN"),
        industry_catalysts=(), industry_risks=(),
        evidence_ids=(quote.evidence_id, other.evidence_id, signed.evidence_id),
        peer_set=(), peer_set_exception_reason="market boundary not verified",
        transmission=(observed, unknown),
        operating_dependencies=(OperatingDependency(
            kind="CHANNEL", dependency="wholesale distributor", alternative=None,
            substitution_constraint="unknown switching cost", source=quote,
        ),),
        attributed_expectations=(AttributedExpectation(
            institution="TEST_EXCHANGE", author="Analyst A", published_on=NOW.date(),
            forecast_period="2027", forecast_or_opinion=statement,
            source=signed,
        ),),
    )
    def submit(key, value):
        _register_typed_component(state, objects, artifact_id=key, component=value)
        return team.register_role_output(ResearchRoleOutput(
            plan_id=plan.plan_id, task_id="industry-value-chain",
            output_contract="IndustryResearchOutcome",
            member_artifact_ids=[key], evidence_ids=sorted(value.evidence_ids), summary="Mixed.",
            readiness_check_results={
                check: False for task in plan.tasks if task.task_id == "industry-value-chain"
                for check in task.readiness_checks
            },
        ))
    assert submit("attributed", outcome)["status"] == "REGISTERED"
    forecast = outcome.attributed_expectations[0]
    with pytest.raises(ValidationError, match="quoted verbatim"):
        AttributedExpectation.model_validate(
            {**forecast.model_dump(), "source": other.model_dump()}
        )
    with pytest.raises(ValidationError, match="byline"):
        AttributedExpectation.model_validate({**forecast.model_dump(), "author": "Analyst B"})
    for change in (
        {"institution": "Other Publisher"}, {"published_on": NOW.date() + timedelta(days=1)},
    ):
        with pytest.raises(ValueError, match="source document|postdates frozen source"):
            submit("forged-" + next(iter(change)), outcome.model_copy(update={
                "attributed_expectations": (forecast.model_copy(update=change),),
            }))
    clipped = source("We reject the claim that margins will recover in 2027.")
    claim_words = "margins will recover in 2027."
    cropped = forecast.model_copy(update={
        "author": None, "forecast_period": "2027", "forecast_or_opinion": claim_words,
        "source": clipped.model_copy(update={"excerpt": claim_words}),
    })
    with pytest.raises(ValueError, match="cuts a sentence"):
        submit("cut-negation", outcome.model_copy(update={
            "evidence_ids": (*outcome.evidence_ids, clipped.evidence_id),
            "attributed_expectations": (cropped,),
        }))
    for key, cut in (
        ("truncated-price", "Our 2027 scenario targets 10."),
        ("fraction-as-price", "50 CNY at year-end 2027."),
    ):
        partial = forecast.model_copy(update={
            "author": None, "forecast_or_opinion": cut,
            "source": signed.model_copy(update={"excerpt": cut}),
        })
        with pytest.raises(ValueError, match="cuts a sentence in the frozen source"):
            submit(key, outcome.model_copy(update={"attributed_expectations": (partial,)}))
    lag = ObservedLag(
        validated_claim_id="lag-fact", minimum_days=1, maximum_days=2, sample="observed orders",
        observation_start=NOW.date(), observation_end=NOW.date() + timedelta(days=1), source=quote,
    )
    with pytest.raises(ValueError, match="postdates frozen source"):
        submit("future-lag", outcome.model_copy(update={
            "transmission": (observed.model_copy(update={"lag": lag}),),
        }))
    past_lag = lag.model_copy(update={"observation_end": NOW.date()})
    def with_lag(value):
        return outcome.model_copy(update={
            "transmission": (observed.model_copy(update={"lag": value}),),
        })
    with pytest.raises(ValueError, match="verified sample, dates and day range"):
        submit("unmeasured", with_lag(past_lag))
    measured = source("Two contingent orders on 24 August had lags of one and two days.")
    past_lag = past_lag.model_copy(update={"source": measured})
    outcome = outcome.model_copy(update={
        "evidence_ids": (*outcome.evidence_ids, measured.evidence_id),
    })
    EvidenceRepository(state).register_claim_bundle(ClaimEvidenceBundle(
        claim=Claim(
            claim_id="lag-fact", subject_id="industry:mixed", predicate="industry.transmission_lag",
            as_of=NOW, claim_type=ClaimType.FACT, status=ClaimStatus.VALIDATED, confidence=1,
            object_json={
                "sample": "observed orders", "unit": "DAYS", "minimum_days": 1, "maximum_days": 2,
                "observation_start": NOW.date().isoformat(),
                "observation_end": NOW.date().isoformat(),
                "driver": observed.driver, "outcome": observed.outcome,
                "business_scope": observed.business_scope,
            },
        ),
        links=[ClaimEvidenceLink(
            claim_id="lag-fact", evidence_id=measured.evidence_id,
            relation=EvidenceRelation.SUPPORT, reviewer_status=ReviewerStatus.HUMAN_APPROVED,
        )],
    ))
    assert submit("measured", with_lag(past_lag))["status"] == "REGISTERED"
    with pytest.raises(ValueError, match="verified sample, dates and day range"):
        submit("changed-range", with_lag(past_lag.model_copy(update={"maximum_days": 8})))
    outcome = with_lag(past_lag)
    assert not outcome.recommendation_peer_coverage_complete()
    assert {item.evidence_id for item in outcome.citations()} == set(outcome.evidence_ids)
    with pytest.raises(ValidationError, match="outcome-bound Evidence"):
        IndustryResearchOutcome.model_validate(
            {**outcome.model_dump(), "evidence_ids": [quote.evidence_id]}
        )
    with pytest.raises(ValidationError):
        TransmissionLink.model_validate({**observed.model_dump(), "lag": {"maximum_days": 30}})
    with pytest.raises(ValidationError, match="counterevidence"):
        TransmissionLink.model_validate({**observed.model_dump(), "counterevidence": []})


def test_official_subsidy_vintages_preserve_qualification_and_known_dates():
    """Recorded MOF excerpts; schema replay is not a live company-receipt claim."""
    from datetime import UTC, datetime

    # MOF 财金〔2024〕54号, support-scope paragraph:
    # https://www.mof.gov.cn/jrttts/202406/t20240626_3937996.htm
    older = EvidenceQuote(
        evidence_id="recorded:mof-2024-54",
        excerpt="且银行向其发放的贷款获得中国人民银行设备更新相关再贷款支持的",
    )
    # MOF 财金〔2026〕2号, paragraph four; posted January 20, signed January 19.
    # https://jrs.mof.gov.cn/zhengcefabu/phjr/202601/t20260119_3982162.htm
    newer = EvidenceQuote(
        evidence_id="recorded:mof-2026-2",
        excerpt="财政贴息不再以贷款获得再贷款支持为前提。",
    )
    old = PolicyMeasure(
        measure="2024 equipment loan subsidy", issuer="MOF and co-issuing authorities",
        executor="eligible lenders and fiscal departments", applies_to=older.excerpt,
        instrument="FISCAL", tool="interest subsidy", funding_source="central budget",
        stage="ANNOUNCED", events=(PolicyEvent(
            event="PUBLISHED", occurred_on=date(2024, 6, 25), source=older,
        ),), invalidation_condition="loan or eligible project conditions fail",
    )
    new = old.model_copy(update={
        "measure": "2026 equipment loan subsidy",
        "applies_to": "eligible equipment fixed-asset loans; reloan support no longer prerequisite",
        "events": (
            PolicyEvent(event="SIGNED", occurred_on=date(2026, 1, 19), source=newer),
            PolicyEvent(event="PUBLISHED", occurred_on=date(2026, 1, 20), source=newer),
            PolicyEvent(event="EFFECTIVE", occurred_on=date(2026, 1, 1), source=newer),
        ),
    })
    profile = PolicyRegimeProfile(
        as_of=datetime(2026, 1, 20, tzinfo=UTC), measures=(old, new),
        evidence_ids=[older.evidence_id, newer.evidence_id],
        summary="Qualification changed; neither policy proves a company's cash receipt.",
    )
    assert profile.measures[0].applies_to != profile.measures[1].applies_to
    assert all(item.stage == "ANNOUNCED" for item in profile.measures)
    with pytest.raises(ValidationError, match="future event"):
        PolicyRegimeProfile.model_validate({
            **profile.model_dump(), "as_of": datetime(2026, 1, 10, tzinfo=UTC),
        })
    # Legal retroactivity does not make the later publication visible on January 10.


def test_operating_and_asset_pricing_channels_can_diverge_without_forced_lag():
    quote = EvidenceQuote(evidence_id="frozen:policy", excerpt="Recorded policy shock.")
    channels = (
        TransmissionLink(
            driver="restricted supply", outcome="PRICE", business_scope="domestic producers",
            condition="demand persists and imported substitutes remain scarce",
            observation="pricing may improve", status="INFERENCE", sources=(quote,),
        ),
        TransmissionLink(
            driver="higher risk premium", outcome="DISCOUNT_RATE", business_scope="same producers",
            condition="required equity returns increase",
            observation="valuation multiple may fall", status="INFERENCE", sources=(quote,),
        ),
        TransmissionLink(
            driver="loan subsidy", outcome="FINANCING_COST", business_scope="eligible borrowers",
            condition="eligible loan drawn and bank applies subsidy",
            observation="financing cost may fall; FCFF excludes financing interest",
            status="INFERENCE", sources=(quote,),
        ),
        TransmissionLink(
            driver="exchange rate", outcome="EXCHANGE_RATE", business_scope="imported equipment",
            condition="invoice currency and hedges are verified",
            observation="direction is unresolved", status="UNKNOWN",
        ),
    )
    assert all(item.lag is None for item in channels)
    assert {item.status for item in channels} == {"INFERENCE", "UNKNOWN"}
    with pytest.raises(ValidationError, match="quote the observation"):
        TransmissionLink.model_validate({**channels[1].model_dump(), "status": "OBSERVED"})


def test_dso_uses_opening_closing_balances_and_actual_leap_year_days():
    rows = [
        fact(Field.ACCOUNTS_RECEIVABLE, 100, 2023, 12),
        fact(Field.ACCOUNTS_RECEIVABLE, 300, 2024, 12),
        fact(Field.REVENUE, 1, 2024, 12, unit=Unit.THOUSAND_CNY),
    ]
    result = build_discovery_features(
        company_id="600001", industry_profile=Industry.GENERAL_INDUSTRIAL,
        business_group_id="equipment", period_end=date(2024, 12, 31),
        fact_state_version="frozen", facts=rows,
        scope_by_snapshot_id={str(row.source_snapshot_id): Scope.CONSOLIDATED for row in rows},
    ).feature("DSO_TTM_DAYS")
    assert result.value == Decimal("73.2") and result.unit is Unit.DAYS
    assert result.period_start == date(2024, 1, 1)
    assert set(result.source_fact_ids) == {row.fact_id for row in rows}
    parent = build_discovery_features(
        company_id="600001", industry_profile=Industry.GENERAL_INDUSTRIAL,
        business_group_id="equipment", period_end=date(2024, 12, 31), fact_state_version="frozen",
        facts=rows, statement_scope=Scope.PARENT_COMPANY,
        scope_by_snapshot_id={str(row.source_snapshot_id): Scope.PARENT_COMPANY for row in rows},
    ).feature("DSO_TTM_DAYS")
    assert parent.value is None and parent.status is Status.NOT_APPLICABLE


def test_interim_dso_and_unsustainable_cash_dividend_are_diagnostics():
    rows = [
        fact(Field.ACCOUNTS_RECEIVABLE, 100, 2025, 6),
        fact(Field.ACCOUNTS_RECEIVABLE, 300),
        fact(Field.REVENUE, 500, 2025, 12), fact(Field.REVENUE, 200, 2025, 6),
        fact(Field.REVENUE, 700),
    ]
    dso = packet(rows).feature("DSO_TTM_DAYS")
    assert dso.value == 73 and dso.period_start == date(2025, 7, 1)
    assert packet(rows[1:]).feature("DSO_TTM_DAYS").status is Status.INSUFFICIENT_DATA
    bank = packet(rows, industry=Industry.BANK).feature("DSO_TTM_DAYS")
    assert bank.status is Status.NOT_APPLICABLE
    for invalid in (-300, -301):
        modified = [*rows[:-1], fact(Field.REVENUE, invalid)]
        assert packet(modified).feature("DSO_TTM_DAYS").status is Status.NOT_APPLICABLE
    wrong_unit = [*rows[:-1], fact(Field.REVENUE, 700, unit=Unit.DAYS)]
    assert packet(wrong_unit).feature("DSO_TTM_DAYS").value is None
    for field, amount in ((Field.NET_CASH_OPERATING, 30), (Field.CASH_DIVIDENDS_PAID, 60)):
        rows.extend([fact(field, amount, 2025, 12), fact(field, 10, 2025, 6), fact(field, 10)])
    coverage = packet(rows).feature("DIVIDEND_CASH_COVERAGE")
    assert coverage.value == Decimal("0.5") and coverage.status is Status.CALCULATED


def test_policy_zero_evidence_gap_recovers_through_web_before_role_completion(tmp_path):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW)
    task = next(item for item in plan.tasks if item.task_id == "policy-regime")
    _complete_task(team, state, objects, plan_id=plan.plan_id, task_id="cio-intent")
    independent = team._task_checkpoint(plan.plan_id, "cio-intent")
    checkpoint = team._task_checkpoint(plan.plan_id, task.task_id)
    profile = PolicyRegimeProfile(
        as_of=NOW, evidence_ids=[], missing_public_facts=("Which office approves this budget?",),
        summary="No policy source returned usable evidence; recover the official decision.",
    )
    _register_typed_component(state, objects, artifact_id="no-policy-evidence", component=profile)
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id=task.task_id, output_contract=task.output_contract,
        member_artifact_ids=["no-policy-evidence"], evidence_ids=[],
        readiness_check_results={}, summary=profile.summary,
    )
    pending = team.register_role_output(output)
    assert pending["status"] == "PUBLIC_FACT_MISSING" and "artifact_id" not in pending
    assert team._task_checkpoint(plan.plan_id, task.task_id) == checkpoint
    completed = team.status(plan.plan_id)["completed_tasks"]
    assert isinstance(completed, list)
    assert task.task_id not in completed
    with pytest.raises(ValidationError, match="requires evidence"):
        PolicyRegimeProfile(as_of=NOW, evidence_ids=[], summary="No evidence but marked complete.")

    web = WebToolExecutionService(ROOT, state, objects, clock=lambda: NOW)
    requests = pending["web_requests"]
    assert isinstance(requests, list) and requests
    request = WebToolRequest.model_validate(requests[0])
    view = web.run(request, host(observed_at=NOW, expires_at=NOW + timedelta(minutes=5)))
    result = web.complete_host(receipt(view, observed_at=NOW, hits=[{
        "url": "https://www.sse.com.cn/disclosure/listedinfo/policy-gap.pdf",
        "title": "Official budget decision",
    }]))
    evidence_id = _recover_policy_original(
        state, objects, result["results"][0]["url"], "The budget office approves the allocation.",
    )
    resolved = PolicyRegimeProfile(
        as_of=NOW, evidence_ids=[evidence_id], summary="The budget office approves the allocation.",
    )
    _register_typed_component(
        state, objects, artifact_id="resolved-policy-evidence", component=resolved,
    )
    accepted = team.register_role_output(output.model_copy(update={
        "member_artifact_ids": ["resolved-policy-evidence"], "evidence_ids": [evidence_id],
        "summary": resolved.summary,
    }))
    assert accepted["status"] == "REGISTERED"
    team.register_role_result(ResearchRoleResult(
        plan_id=plan.plan_id, task_id=task.task_id, state=ResearchTeamTaskState.COMPLETE,
        independent_context_id="zero-policy-evidence-recovery",
        output_artifact_ids=[str(accepted["artifact_id"])], evidence_ids=[evidence_id],
    ))
    completed = team.status(plan.plan_id)["completed_tasks"]
    assert isinstance(completed, list)
    assert task.task_id in completed
    assert team._task_checkpoint(plan.plan_id, "cio-intent") == independent
