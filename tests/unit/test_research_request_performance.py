from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.research.observability import AgentObservabilityService
from astock.research.resource_meter import (
    RequestResourceMeter,
    calibrate_boundaries,
    current_resource_meter,
    record_model_call,
    record_transport_attempt,
    research_span,
)
from astock.schemas.agent_observability import (
    ResearchRequestCacheMode,
    ResearchRequestSourceGroup,
    ResearchRequestTrace,
    ResearchRequestTraceStatus,
    ResearchTraceSpan,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _service(tmp_path: Path) -> AgentObservabilityService:
    state = StateStore(tmp_path / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    return AgentObservabilityService(
        state,
        ObjectStore(tmp_path / "objects"),
        project_root=PROJECT_ROOT,
        manifest_root=PROJECT_ROOT,
    )


def _trace(index: int, minutes: int, *, failure: bool = False) -> ResearchRequestTrace:
    started = datetime(2026, 9, 17, 0, 0, tzinfo=UTC) + timedelta(seconds=index)
    ready = started + timedelta(minutes=minutes)
    spans = [
        ResearchTraceSpan(
            span_id=f"backend:{index}",
            name="backend fetch and compute",
            category="BACKEND",
            started_at=started,
            finished_at=min(ready, started + timedelta(minutes=10)),
            provider_calls=2,
            cache_hits=1,
            cache_misses=1,
        ),
        ResearchTraceSpan(
            span_id=f"llm:{index}",
            name="LLM synthesis",
            category="LLM",
            started_at=min(ready, started + timedelta(minutes=5)),
            finished_at=min(ready, started + timedelta(minutes=15)),
        ),
        ResearchTraceSpan(
            span_id=f"ready:{index}",
            name="ready scheduler",
            category="SCHEDULER_READY",
            started_at=started,
            finished_at=min(ready, started + timedelta(minutes=1)),
        ),
    ]
    return ResearchRequestTrace(
        trace_id="AUTO",
        request_id=f"request:{index}",
        status=(
            ResearchRequestTraceStatus.FAILED
            if failure
            else ResearchRequestTraceStatus.COMPLETED
        ),
        source_group=(
            ResearchRequestSourceGroup.FAILURE
            if failure
            else ResearchRequestSourceGroup.NORMAL
        ),
        cache_mode=ResearchRequestCacheMode.MIXED,
        started_at=started,
        answer_ready_at=ready,
        useful_output=not failure,
        spans=spans,
        finding_codes=["CONTROLLED_FAILURE"] if failure else [],
        created_at=ready,
    )


def test_research_request_percentile_contract_is_35_40_45_minutes(tmp_path: Path) -> None:
    service = _service(tmp_path)
    # Nearest-rank percentiles over 30 normal samples:
    # P50 -> item 15 = 35m, P75 -> item 23 = 40m, P90 -> item 27 = 45m.
    durations = [35] * 15 + [40] * 8 + [45] * 4 + [46] * 3
    for index, minutes in enumerate(durations):
        service.register_request_trace(_trace(index, minutes))
    # Failure cases are disclosed but do not contaminate normal-request percentiles.
    service.register_request_trace(_trace(100, 90, failure=True))
    service.register_request_trace(_trace(101, 120, failure=True))

    summary = service.request_performance(lookback_days=0)

    assert summary.sample_count == 32
    assert summary.normal_sample_count == 30
    assert summary.failure_sample_count == 2
    assert summary.p50_wall_time_ms == 35 * 60_000
    assert summary.p75_wall_time_ms == 40 * 60_000
    assert summary.p90_wall_time_ms == 45 * 60_000
    assert summary.threshold_p50_ms == 35 * 60_000
    assert summary.threshold_p75_ms == 40 * 60_000
    assert summary.threshold_p90_ms == 45 * 60_000
    assert summary.threshold_pass
    assert summary.on_time_rate_45m == pytest.approx(27 / 30)
    assert summary.useful_delivery_rate == pytest.approx(30 / 32)
    assert summary.provider_call_count == 64
    assert summary.cache_hit_count == 32
    assert summary.cache_miss_count == 32
    assert summary.backend_llm_overlap_ms > 0
    assert summary.avoidable_scheduler_idle_rate == 0.0
    assert "INSUFFICIENT_SAMPLE_FOR_RELEASE_PERCENTILES" not in summary.finding_codes
    assert "RESEARCH_SLA_PERCENTILE_EXCEEDED" not in summary.finding_codes


def test_research_request_percentile_contract_fails_when_tail_exceeds_45_minutes(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    durations = [35] * 15 + [40] * 7 + [46] * 8
    for index, minutes in enumerate(durations):
        service.register_request_trace(_trace(index, minutes))

    summary = service.request_performance(lookback_days=0)

    assert summary.p50_wall_time_ms == 35 * 60_000
    assert summary.p75_wall_time_ms == 46 * 60_000
    assert summary.p90_wall_time_ms == 46 * 60_000
    assert not summary.threshold_pass
    assert "RESEARCH_SLA_PERCENTILE_EXCEEDED" in summary.finding_codes


def test_legacy_zero_index_stays_unknown_in_public_summary(tmp_path: Path) -> None:
    from contextlib import closing

    service = _service(tmp_path)
    meter = RequestResourceMeter()
    with meter.bind(), research_span("presentation", stage="PRESENTATION"):
        pass
    trace = meter.finish(
        request_id="unknown-counters", status=ResearchRequestTraceStatus.COMPLETED,
        useful_output=True,
    )
    service.register_request_trace(trace)
    with closing(service.state.connect()) as connection:
        row = connection.execute(
            "SELECT provider_call_count,retry_count FROM research_request_trace_index"
        ).fetchone()
    assert tuple(row) == (0, 0)
    summary = service.request_performance(lookback_days=0)
    assert summary.provider_call_count is None and summary.retry_count is None
    assert summary.provider_count_complete_samples == summary.retry_count_complete_samples == 0


def _control_boundaries() -> None:
    import httpx

    def send(request: httpx.Request) -> httpx.Response:
        record_transport_attempt(retry=request.headers["attempt"] == "2")
        return httpx.Response(200, json={"input_tokens": 8, "output_tokens": 2})

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        client.get("https://counter.invalid/control", headers={"attempt": "1"})
        usage = client.get("https://counter.invalid/control", headers={"attempt": "2"}).json()
    record_model_call(input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"])


@pytest.mark.parametrize("closed", [True, False])
def test_zero_requires_exercised_hooks_and_closed_request_scope(closed: bool) -> None:
    coverage = calibrate_boundaries(
        _control_boundaries, evidence_id="controlled-transport-and-host",
        closed_scope=lambda: closed,
    )
    meter = RequestResourceMeter(coverage=coverage)
    with meter.bind(), research_span("publication", stage="PRESENTATION"):
        assert current_resource_meter() is meter
        mark = meter.span_checkpoint()
        with research_span("render", stage="PRESENTATION"):
            pass
        timing, = meter.timings_since(mark)
        assert timing["name"] == "render" and timing["parent_span_id"] == "1"
    trace = meter.finish(
        request_id="calibrated", status=ResearchRequestTraceStatus.COMPLETED, useful_output=True,
    )
    assert trace.usage is not None
    expected = 0 if closed else None
    assert trace.usage.llm_calls == expected
    assert trace.usage.input_tokens == trace.usage.output_tokens == expected
    assert all(span.provider_calls == span.retries == expected for span in trace.spans)
    assert ("provider_calls" in trace.complete_resource_dimensions) is closed
    assert ("llm_calls" in trace.complete_resource_dimensions) is closed
    assert bool(trace.measurement_evidence_ids) is closed


def test_meter_assigns_each_attempt_to_one_leaf_and_preserves_missing_tokens() -> None:
    meter = RequestResourceMeter()
    with meter.bind(), meter.worker(), research_span("work", stage="BREADTH"):
        record_transport_attempt(retry=False)
        with research_span("retry", stage="BREADTH", category="NETWORK"):
            record_transport_attempt(retry=True)
            record_model_call(input_tokens=6, output_tokens=None)
    trace = meter.finish(
        request_id="observed", status=ResearchRequestTraceStatus.COMPLETED, useful_output=True,
        workers_complete=True, complete_stages=("BREADTH",),
    )
    assert [(s.provider_calls, s.retries) for s in trace.spans] == [(1, 0), (1, 1)]
    root, child = trace.spans
    assert child.parent_span_id == root.span_id
    assert root.exclusive_wall_ms is not None and root.exclusive_wall_ms <= root.duration_ms
    assert trace.usage is not None and trace.usage.max_concurrency == 1
    assert trace.usage.llm_calls == 1 and trace.usage.input_tokens == 6
    assert trace.usage.output_tokens is None
    assert set(trace.complete_resource_dimensions) == {"max_concurrency", "stage:BREADTH"}


def test_production_http_counts_dispatch_redirect_and_retry_after_budget() -> None:
    import httpx

    from astock.providers.http_resilience import ResilientHttpClient, configure_owned_http_client

    sent: list[str] = []

    def respond(req: httpx.Request) -> httpx.Response:
        sent.append(req.url.path)
        if len(sent) == 1:
            return httpx.Response(503)
        if req.url.path == "/entry":
            return httpx.Response(307, headers={"location": "/data"})
        return httpx.Response(200, json={"ok": True})

    meter = RequestResourceMeter()
    wrapper = ResilientHttpClient(
        timeout_seconds=1, elapsed_budget_seconds=5, follow_redirects=True, headers={},
        lane_trust_env=(False,), max_attempts=2, backoff_seconds=0, jitter_seconds=0,
        retry_status_codes=(503,),
    )
    wrapper.close()
    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
        configure_owned_http_client(client)
        wrapper._lanes = [("CONTROL", client)]
        with meter.bind(), research_span("source", stage="BREADTH"):
            with pytest.raises(httpx.TimeoutException):
                client.get("https://controlled.invalid/non-dispatch",
                           extensions={"astock_elapsed_deadline": 0})
            assert wrapper.get("https://controlled.invalid/entry").status_code == 200
    trace = meter.finish(request_id="real-http", status=ResearchRequestTraceStatus.COMPLETED,
                         useful_output=True)
    assert sent == ["/entry", "/entry", "/data"]
    assert len(trace.spans) == 1
    assert (trace.spans[0].provider_calls, trace.spans[0].retries) == (3, 1)
    assert "provider_calls" not in trace.complete_resource_dimensions


def test_registered_host_observations_are_request_bound(tmp_path: Path) -> None:
    from astock.schemas.agent_observability import (
        AgentTaskObservationRequest,
        AgentTaskStatus,
        ResearchResourceUsage,
    )

    service = _service(tmp_path)
    base = _trace(19, 10).model_copy(update={
        "usage": ResearchResourceUsage(source="LOCAL_MEASURED", cpu_seconds=1.25),
    })
    host = AgentTaskObservationRequest(
        request_id=base.request_id, task_id="host-task", task_status=AgentTaskStatus.COMPLETED,
        duration_ms=200, model_call_ids=("provider-response-118",),
        usage=ResearchResourceUsage(source="HOST_REPORTED", llm_calls=1,
                                    input_tokens=8, output_tokens=3),
        spans=(ResearchTraceSpan(span_id="s", name="host answer", category="LLM",
                                 started_at=base.started_at,
                                 finished_at=base.started_at + timedelta(milliseconds=200)),),
    )
    observed = service.register(host)
    other = service.register(host.model_copy(update={"task_id": "other-task"}))
    with pytest.raises(ValueError, match="overlapping.*invocation"):
        service.register_request_trace(
            base, observation_ids=(observed.observation_id, other.observation_id),
        )
    with pytest.raises(ValueError, match="originating request"):
        service.register_request_trace(_trace(20, 10), observation_ids=(observed.observation_id,))
    sealed = service.register_request_trace(
        base, observation_ids=(observed.observation_id, observed.observation_id),
    )
    assert sealed.usage is not None and sealed.usage.source == "MIXED_MEASURED"
    assert sealed.usage.llm_calls == 1
    assert (sealed.usage.input_tokens, sealed.usage.output_tokens) == (8, 3)
    assert sealed.usage.cpu_seconds == 1.25 and sealed.complete_resource_dimensions == ()
    assert sealed.measurement_evidence_ids == (observed.observation_id,)
    assert sealed.spans[-1].span_id == observed.observation_id + "/s"
    submitted = (observed.observation_id,)
    assert service.register_request_trace(base, observation_ids=submitted) == sealed
    assert service.register_request_trace(sealed) == sealed
    assert service.register_request_trace(sealed, observation_ids=submitted) == sealed


def test_incomplete_host_receipt_does_not_impute_tokens(tmp_path: Path) -> None:
    from astock.schemas.agent_observability import (
        AgentTaskObservationRequest,
        AgentTaskStatus,
        ResearchResourceUsage,
    )

    svc = _service(tmp_path)
    trace = _trace(81, 2)
    host = AgentTaskObservationRequest(
        request_id=trace.request_id, task_id="host-token-gap",
        task_status=AgentTaskStatus.COMPLETED,
        duration_ms=12, model_call_ids=("call-4",),
        usage=ResearchResourceUsage(source="PROVIDER_REPORTED", llm_calls=1, output_tokens=6),
    )
    obs = svc.register(host)
    record = svc.register_request_trace(trace, observation_ids=(obs.observation_id,))
    assert record.usage is not None and record.usage.input_tokens is None
    assert record.usage.llm_calls == 1 and record.usage.output_tokens == 6
    assert svc.register_request_trace(record, observation_ids=(obs.observation_id,)) == record


def test_registered_span_only_replay_preserves_both_observation_hashes(tmp_path: Path) -> None:
    from astock.schemas.agent_observability import AgentTaskObservationRequest, AgentTaskStatus

    svc = _service(tmp_path)
    trace = _trace(161, 8)
    task_ids = []
    object_hashes = []
    for name in ("second", "first"):
        item = svc.register(AgentTaskObservationRequest(
            request_id=trace.request_id, task_id=name, task_status=AgentTaskStatus.COMPLETED,
            duration_ms=40, spans=(ResearchTraceSpan(
                span_id="host", name=name, category="LLM", started_at=trace.started_at,
                finished_at=trace.started_at + timedelta(milliseconds=40),
            ),),
        ))
        task_ids.append(item.observation_id)
        row = svc.state.artifact_record(item.observation_id)
        assert row is not None
        object_hashes.append(row["object_hash"])
    frozen = svc.register_request_trace(trace, observation_ids=tuple(task_ids))
    assert frozen.usage is None
    trace_record = svc.state.artifact_record(frozen.trace_id)
    assert trace_record is not None and trace_record["input_hashes"] == sorted(object_hashes)
    assert svc.register_request_trace(frozen, observation_ids=tuple(reversed(task_ids))) == frozen
    with pytest.raises(ValueError, match="different measurement inputs"):
        svc.register_request_trace(frozen, observation_ids=(task_ids[0],))


def test_trace_recovers_only_a_missing_registration(tmp_path: Path) -> None:
    service = _service(tmp_path)
    original = _trace(218, 4)
    frozen = service.register_request_trace(original)
    row = service.state.artifact_record(frozen.trace_id)
    assert row is not None
    digest = row["object_hash"]
    with service.state.transaction() as connection:
        connection.execute("DELETE FROM artifact_registry WHERE artifact_id=?", (frozen.trace_id,))
    assert service.register_request_trace(original) == frozen
    repaired = service.state.artifact_record(frozen.trace_id)
    assert repaired is not None and repaired["object_hash"] == digest
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE artifact_registry SET schema_version='unexpected-v1' WHERE artifact_id=?",
            (frozen.trace_id,),
        )
    with pytest.raises(ValueError, match="existing trace registration"):
        service.register_request_trace(original)
