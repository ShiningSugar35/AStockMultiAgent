"""Explicit diagnostics must survive safe fallbacks without leaking raw exceptions."""
from __future__ import annotations

import json

from astock.core.artifact_reading import ArtifactReadError
from astock.investor_orchestration.answer_projection import VerifiedAnswerProjector
from astock.investor_orchestration.recommendation_fulfillment import (
    RecommendationFulfillmentAssessment,
    RecommendationFulfillmentService,
    RecommendationFulfillmentState,
)
from astock.investor_orchestration.service import InvestorOrchestrationService
from astock.research.resource_meter import RequestResourceMeter, current_resource_meter
from astock.schemas.agent_observability import ResearchTraceSpan
from tests.unit.test_investor_answer_projection import environment as environment
from tests.unit.test_investor_orchestration_guards import good_run


def _publication_spans(
    diagnostic: dict[str, object],
    expected_names: tuple[str, ...],
) -> list[ResearchTraceSpan]:
    raw_spans = diagnostic["publication_spans"]
    assert isinstance(raw_spans, list)
    required_fields = {
        "span_id", "parent_span_id", "name", "stage", "category",
        "wait_reason", "started_at", "finished_at",
        "duration_ms", "exclusive_wall_ms",
    }
    spans: list[ResearchTraceSpan] = []
    for raw in raw_spans:
        assert isinstance(raw, dict)
        assert set(raw) == required_fields
        duration = raw["duration_ms"]
        exclusive = raw["exclusive_wall_ms"]
        assert type(duration) is int and duration >= 0
        assert type(exclusive) is int and 0 <= exclusive <= duration
        fields = {key: value for key, value in raw.items() if key != "duration_ms"}
        span = ResearchTraceSpan.model_validate_json(json.dumps(fields), strict=True)
        assert span.duration_ms == duration
        assert span.stage == "PRESENTATION"
        assert span.category == "BACKEND"
        assert span.wait_reason is None
        spans.append(span)
    assert tuple(span.name for span in spans) == expected_names
    assert len({span.span_id for span in spans}) == len(spans)
    root = spans[0]
    assert root.parent_span_id is None
    for child in spans[1:]:
        assert child.parent_span_id == root.span_id
        assert (
            root.started_at <= child.started_at
            <= child.finished_at <= root.finished_at
        )
    return spans


def fail_projection(*args, **kwargs):
    raise ArtifactReadError("HISTORICAL_RECEIPT_REQUIRES_REFRESH",
                            artifact_type="RecommendationResearchReceipt")


def test_projection_schema_failure_is_not_reported_as_missing_market_facts(
    environment, monkeypatch,
):
    _, _, _, coverage, _, _ = good_run(environment)
    monkeypatch.setattr(VerifiedAnswerProjector, "freeze", fail_projection)
    diagnostic = {"obsolete": "do-not-retain-this"}
    result = InvestorOrchestrationService(environment.store).publish_verified(
        coverage_receipt_id=coverage.receipt_id, diagnostics=diagnostic,
    )
    assert result.degraded
    assert "处理故障" in result.model_dump_json()
    assert "关键资料尚未核实完整" not in result.model_dump_json()
    assert "HISTORICAL_RECEIPT" not in result.model_dump_json()
    assert diagnostic["code"] == "HISTORICAL_RECEIPT_REQUIRES_REFRESH"
    assert diagnostic["next_action"] == "RESUME_CURRENT_RESEARCH"
    assert "obsolete" not in diagnostic


def test_cli_diagnostics_explicitly_show_the_swallowed_projection_failure(environment, monkeypatch):
    from typer.testing import CliRunner

    from astock.investor_orchestration.cli import app

    _, _, _, coverage, _, _ = good_run(environment)
    monkeypatch.setattr(VerifiedAnswerProjector, "freeze", fail_projection)
    args = ["publish", coverage.receipt_id, "--database", str(environment.store.path)]
    plain = CliRunner().invoke(app, args)
    assert plain.exit_code == 2
    assert json.loads(plain.stdout)["degraded"]
    assert "HISTORICAL_RECEIPT_REQUIRES_REFRESH" not in plain.stdout
    developer = CliRunner().invoke(app, [*args, "--diagnostics"])
    assert developer.exit_code == 2
    payload = json.loads(developer.stdout)
    assert payload["answer"]["degraded"]
    assert payload["diagnostic"]["code"] == "HISTORICAL_RECEIPT_REQUIRES_REFRESH"


def test_direct_publication_cannot_bypass_unsatisfied_recommendation_target(
    environment, monkeypatch,
):
    _, _, _, coverage, _, _ = good_run(environment)

    def unsatisfied(_self, request, _coverage):
        return RecommendationFulfillmentAssessment(
            request_id=request.request_id,
            minimum_actionable_count=3,
            target_actionable_count=5,
            state=RecommendationFulfillmentState.GENERATE_NEXT_SEED_BATCH,
            satisfied=False,
            next_action="GENERATE_NEXT_SEED_BATCH_WITH_EXCLUSIONS",
        )

    monkeypatch.setattr(RecommendationFulfillmentService, "assess", unsatisfied)
    service = InvestorOrchestrationService(environment.store)

    def forbidden_publication_step(*_args, **_kwargs):
        raise AssertionError("unsatisfied target reached freeze or render")

    monkeypatch.setattr(VerifiedAnswerProjector, "freeze", forbidden_publication_step)
    monkeypatch.setattr(service.gateway, "render", forbidden_publication_step)
    diagnostic: dict[str, object] = {}
    answer = service.publish_verified(
        coverage_receipt_id=coverage.receipt_id, diagnostics=diagnostic,
    )
    assert answer.degraded
    assert "不作为最终荐股结果" in answer.conclusion
    assert "观察对象" in answer.reasons[0]
    _publication_spans(diagnostic, ("publication", "publication.fulfillment"))
    assert {
        key: value for key, value in diagnostic.items() if key != "publication_spans"
    } == {
        "code": "RECOMMENDATION_TARGET_NOT_SATISFIED",
        "state": "GENERATE_NEXT_SEED_BATCH",
        "next_action": "GENERATE_NEXT_SEED_BATCH_WITH_EXCLUSIONS",
    }


def test_success_clears_prior_diagnostics(environment, monkeypatch):
    _, _, _, coverage, _, _ = good_run(environment)
    service = InvestorOrchestrationService(environment.store)
    diagnostic: dict[str, object] = {}
    prior_meter = current_resource_meter()
    meter = RequestResourceMeter()

    with meter.bind():
        with monkeypatch.context() as failure:
            failure.setattr(VerifiedAnswerProjector, "freeze", fail_projection)
            rejected = service.publish_verified(
                coverage_receipt_id=coverage.receipt_id, diagnostics=diagnostic,
            )
        assert rejected.degraded
        failed_spans = _publication_spans(
            diagnostic,
            ("publication", "publication.fulfillment", "publication.freeze"),
        )
        assert {
            key: value for key, value in diagnostic.items() if key != "publication_spans"
        } == {
            "code": "HISTORICAL_RECEIPT_REQUIRES_REFRESH",
            "artifact_type": "RecommendationResearchReceipt",
            "issues": [],
            "next_action": "RESUME_CURRENT_RESEARCH",
        }
        assert meter.started_at <= failed_spans[0].started_at

        answer = service.publish_verified(
            coverage_receipt_id=coverage.receipt_id, diagnostics=diagnostic,
        )
        assert not answer.degraded
        assert set(diagnostic) == {"publication_spans"}
        successful_spans = _publication_spans(
            diagnostic,
            (
                "publication", "publication.fulfillment",
                "publication.freeze", "publication.render",
            ),
        )
        assert {span.span_id for span in failed_spans}.isdisjoint(
            span.span_id for span in successful_spans
        )
        assert successful_spans[0].started_at >= failed_spans[0].finished_at
        assert current_resource_meter() is meter

    assert current_resource_meter() is prior_meter
