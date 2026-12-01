from datetime import timedelta
from pathlib import Path

import pytest

from astock.core.hashing import content_hash
from astock.core.state import StateStore
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.research.observability import AgentObservabilityService, assess_resource_budget
from astock.schemas.agent_observability import (
    ResearchRequestTrace,
    ResearchRequestTraceStatus,
    ResearchResourceBudget,
    ResearchTraceSpan,
)
from tests.unit.test_full_research_recommendation import NOW, _request

ROOT = Path(__file__).resolve().parents[2]


def _budget() -> ResearchResourceBudget:
    return ResearchResourceBudget(
        wall_time_ms=100_000, provider_calls=10, retries=2, llm_calls=4,
        input_tokens=10000, output_tokens=2000, peak_memory_bytes=1000000,
        max_concurrency=4, stage_wall_time_ms={"deep_research": 15000},
    )


def _trace(**changes) -> ResearchRequestTrace:
    values = dict(
        trace_id="AUTO", request_id="resource-test", status=ResearchRequestTraceStatus.COMPLETED,
        started_at=NOW, answer_ready_at=NOW + timedelta(seconds=20), useful_output=True,
        resource_budget=_budget(), created_at=NOW,
    )
    values.update(changes)
    return ResearchRequestTrace.model_validate(values)


def test_missing_telemetry_is_unknown_even_when_other_work_succeeded():
    result = assess_resource_budget(_trace())
    assert result["status"] == "UNVERIFIED"
    assert result["dimensions"]["input_tokens"]["measured"] is None
    assert result["dimensions"]["provider_calls"]["status"] == "UNVERIFIED"
    assert result["dimensions"]["wall_time_ms"]["status"] == "PASS"
    assert result["research_status"] == "COMPLETED"


def test_parallel_stage_work_is_interval_union_and_lower_bound_can_fail():
    spans = [
        ResearchTraceSpan(
            span_id=str(index), name="deep branch", category="BACKEND", stage="deep_research",
            started_at=NOW + timedelta(seconds=index * 5),
            finished_at=NOW + timedelta(seconds=10 + index * 5),
            provider_calls=6,
        )
        for index in range(2)
    ]
    trace = _trace(spans=spans, complete_resource_dimensions=("stage:deep_research",))
    result = assess_resource_budget(trace)
    assert result["dimensions"]["stage:deep_research"]["measured"] == 15000
    assert result["dimensions"]["stage:deep_research"]["status"] == "PASS"
    assert result["dimensions"]["provider_calls"]["measured"] == 12
    assert result["dimensions"]["provider_calls"]["status"] == "FAIL"
    assert result["action"] == "CHECKPOINT_REMAINING_SCOPE"
    assert trace.status is ResearchRequestTraceStatus.COMPLETED


def test_continuation_inherits_budget_origin_and_no_default_risk_preference(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    StateStore(store.path, ROOT / "migrations").migrate()
    service = FullResearchRecommendationService(store, project_root=ROOT)
    request = _request("用8万元研究七只股票，最多4只", intent="FULL_RESEARCH_RECOMMENDATION")
    contract = service.request_contract(request)
    assert contract.portfolio_assumptions.risk_profile is None
    child = request.model_copy(update={
        "request_id": "continued-resource-test", "parent_request_id": request.request_id,
        "question_time": NOW + timedelta(minutes=5), "metadata": {"resource_profile": "HOT"},
        "idempotency_key": "continued-resource-test",
    })
    continued = service.request_contract(child)
    assert continued.resource_budget == contract.resource_budget
    assert continued.resource_started_at == contract.resource_started_at == NOW
    assert continued.resource_request_id == request.request_id
    assert continued.resource_profile == "COLD"
    assert service.state is not None and service.objects is not None
    observability = AgentObservabilityService(
        service.state, service.objects, project_root=ROOT, manifest_root=ROOT,
    )
    with pytest.raises(ValueError, match="original|origin|start|request"):
        observability.register_request_trace(_trace(
            request_id=child.request_id, resource_budget=continued.resource_budget,
            started_at=child.question_time,
            answer_ready_at=child.question_time + timedelta(seconds=10),
        ))
    stored = observability.register_request_trace(_trace(
        request_id=request.request_id, resource_budget=contract.resource_budget,
        started_at=NOW, answer_ready_at=NOW + timedelta(minutes=6),
    ))
    assert any(code.startswith("RESOURCE_UNVERIFIED:") for code in stored.finding_codes)


def test_declared_completeness_requires_actual_counter_observations():
    dimensions = ("provider_calls", "retries")
    empty = assess_resource_budget(_trace(complete_resource_dimensions=dimensions))
    assert all(empty["dimensions"][key]["measured"] is None for key in dimensions)
    assert all(empty["dimensions"][key]["status"] == "UNVERIFIED" for key in dimensions)
    missing = ResearchTraceSpan(
        span_id="absent", name="unmeasured", category="NETWORK",
        started_at=NOW, finished_at=NOW + timedelta(seconds=1),
    )
    assert missing.provider_calls is None and "provider_calls" not in missing.model_dump()
    counted = missing.model_copy(update={"span_id": "counted", "provider_calls": 0, "retries": 0})
    assert ResearchTraceSpan.model_validate(counted.model_dump()).provider_calls == 0
    exact = assess_resource_budget(_trace(spans=[counted], complete_resource_dimensions=dimensions))
    assert all(exact["dimensions"][name]["status"] == "PASS" for name in dimensions)
    incomplete = assess_resource_budget(_trace(
        spans=[counted, missing], complete_resource_dimensions=dimensions,
    ))
    assert all(not incomplete["dimensions"][name]["complete"] for name in dimensions)
    assert all(incomplete["dimensions"][name]["status"] == "UNVERIFIED" for name in dimensions)


def test_child_can_recover_original_parent_before_contract_was_frozen(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    StateStore(store.path, ROOT / "migrations").migrate()
    service = FullResearchRecommendationService(store, project_root=ROOT)
    parent = _request("研究七只股票，最多4只", intent="FULL_RESEARCH_RECOMMENDATION")
    assert service.state is not None and service.objects is not None
    raw = service.objects.put_json(parent.model_dump(mode="json"))
    service.state.register_artifact(
        artifact_id=f"InvestorRequestEnvelope:{content_hash(parent.request_id)}",
        artifact_type="InvestorRequestEnvelope", schema_version="investor-request-envelope-v1",
        object_hash=raw.sha256, input_hashes=[],
    )
    child = parent.model_copy(update={
        "request_id": "unfrozen-origin-child", "parent_request_id": parent.request_id,
        "question_time": parent.question_time + timedelta(minutes=5),
        "metadata": {"resource_profile": "HOT"}, "idempotency_key": "unfrozen-origin-child",
    })
    missing = child.model_copy(update={
        "request_id": "unknown-origin-child", "parent_request_id": "no-original-request",
        "idempotency_key": "unknown-origin-child",
    })
    with pytest.raises(ValueError, match="parent|origin"):
        service.request_contract(missing)
    continued = service.request_contract(child)
    assert continued.resource_profile == "COLD"
    assert continued.resource_request_id == parent.request_id
    assert continued.resource_started_at == parent.question_time
    assert service.request_contract(parent).resource_budget == continued.resource_budget


def test_unbudgeted_v1_counter_replay_preserves_registered_trace_identity(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    StateStore(store.path, ROOT / "migrations").migrate()
    service = FullResearchRecommendationService(store, project_root=ROOT)
    assert service.state is not None and service.objects is not None
    observability = AgentObservabilityService(
        service.state, service.objects, project_root=ROOT, manifest_root=ROOT,
    )
    bare = ResearchTraceSpan(
        span_id="existing", name="old trace", category="BACKEND",
        started_at=NOW, finished_at=NOW + timedelta(seconds=1),
    )
    old = bare.model_copy(update={"provider_calls": 0, "retries": 0})
    recorded = observability.register_request_trace(_trace(spans=[old], resource_budget=None))
    replay = observability.register_request_trace(_trace(spans=[bare], resource_budget=None))
    assert replay.trace_id == recorded.trace_id
    assert replay.spans[0].provider_calls == replay.spans[0].retries == 0
