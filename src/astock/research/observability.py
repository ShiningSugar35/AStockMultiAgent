"""Agent routing, runtime, and cross-provider data observability."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from astock.core.hashing import content_hash
from astock.core.object_lifecycle import guard_object_references
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.schemas.agent_observability import (
    AgentDataAlignmentSummary,
    AgentObservabilityReport,
    AgentSkillRoutingSummary,
    AgentTaskObservation,
    AgentTaskObservationRequest,
    AgentTaskPerformanceSummary,
    AgentTaskStatus,
    ResearchRequestPerformanceSummary,
    ResearchRequestSourceGroup,
    ResearchRequestTrace,
    ResearchResourceUsage,
    ResearchTraceSpan,
)
from astock.schemas.research_runtime import ResearchRunReport, ResearchRunStatus


def _merge_agent_measurements(
    trace: ResearchRequestTrace, observations: list[AgentTaskObservation],
) -> ResearchRequestTrace:
    identifiers = {item.observation_id for item in observations}
    if identifiers.intersection(trace.measurement_evidence_ids):
        raise ValueError("agent usage was already included in this trace")
    spans = list(trace.spans)
    for obs in observations:
        prefix = obs.observation_id + "/"
        for span in obs.spans:
            spans.append(span.model_copy(update={
                "span_id": prefix + span.span_id,
                "parent_span_id": prefix + span.parent_span_id if span.parent_span_id else None,
            }))
    usage = _host_model_totals(trace.usage, observations)
    # Host subtotals certify only submitted work, never the whole request.
    affected = {"llm_calls", "input_tokens", "output_tokens"} if usage != trace.usage else set()
    if any(item.spans for item in observations):
        affected.update({"provider_calls", "retries"})
    return ResearchRequestTrace.model_validate({
        **trace.model_dump(), "usage": usage, "spans": spans,
        "measurement_evidence_ids": tuple(sorted(identifiers.union(
            trace.measurement_evidence_ids,
        ))),
        "complete_resource_dimensions": tuple(v for v in trace.complete_resource_dimensions
                                             if v not in affected),
    })


def _host_model_totals(
    local: ResearchResourceUsage | None, observations: list[AgentTaskObservation],
) -> ResearchResourceUsage | None:
    model = [item for item in observations if item.model_call_ids]
    if not model:
        return local
    calls = [identifier for item in model for identifier in item.model_call_ids]
    if len(calls) != len(set(calls)):
        raise ValueError("overlapping reported model invocation identities")
    if local and any((
        local.llm_calls, local.input_tokens, local.output_tokens, local.cache_read_tokens,
    )):
        raise ValueError("local and agent model usage cannot be deduplicated")
    measured = [item.usage for item in model if item.usage is not None]
    sources = {item.source for item in measured}
    if local is not None:
        sources.add(local.source)
    source = next(iter(sources)) if len(sources) == 1 else "MIXED_MEASURED"
    inputs = [u.input_tokens for u in measured if u.input_tokens is not None]
    outputs = [u.output_tokens for u in measured if u.output_tokens is not None]
    return ResearchResourceUsage.model_validate({
        **(local.model_dump() if local else {}), "source": source, "llm_calls": len(calls),
        "input_tokens": sum(inputs) if len(inputs) == len(measured) else None,
        "output_tokens": sum(outputs) if len(outputs) == len(measured) else None,
    })


class AgentObservabilityService:
    """Aggregate explicit Agent observations with deterministic runtime telemetry."""

    def __init__(
        self,
        state: StateStore,
        objects: ObjectStore,
        *,
        project_root: Path,
        manifest_root: Path,
    ) -> None:
        self.state = state
        if state.read_only:
            if objects.state is not None and objects.state.path != state.path:
                raise ValueError("ObjectStore is already bound to a different database")
            self.objects = ObjectStore(objects.root, state=state)
        else:
            self.objects = objects.bind_state(state)
        self.project_root = project_root.resolve()
        self.manifest_root = manifest_root.resolve()

    def register(self, request: AgentTaskObservationRequest) -> AgentTaskObservation:
        known_skills = set(self._repo_skill_ids())
        referenced = {
            *request.eligible_skill_ids,
            *request.selected_skill_ids,
            *request.completed_skill_ids,
            *request.expected_skill_ids,
        }
        unknown = sorted(referenced - known_skills)
        if unknown:
            raise ValueError(f"unknown canonical Agent Skills: {unknown}")
        semantic = request.model_dump(mode="json", exclude={"schema_version", "created_at"})
        observation_id = f"agent-task-observation:{content_hash(semantic)}"
        observation = AgentTaskObservation(
            **request.model_dump(exclude={"schema_version"}),
            observation_id=observation_id,
        )
        event_hash = content_hash(semantic)
        with closing(self.state.connect()) as connection:
            existing = connection.execute(
                "SELECT observation_id,event_hash,object_hash FROM agent_task_observation_index "
                "WHERE observation_id=? OR task_id=?",
                (observation.observation_id, observation.task_id),
            ).fetchone()
        if existing is not None:
            if (
                str(existing["observation_id"]) != observation.observation_id
                or str(existing["event_hash"]) != event_hash
            ):
                raise ValueError("Agent task already has a different durable observation")
            return AgentTaskObservation.model_validate_json(
                self.objects.get_bytes(str(existing["object_hash"]))
            )
        precision, recall = _routing_precision_recall(observation)
        object_ref = self.objects.put_json(observation.model_dump(mode="json"))
        with self.state.transaction() as connection:
            guard_object_references(
                connection, required_hashes=[object_ref.sha256], referenced_values=event_hash,
            )
            connection.execute(
                "INSERT INTO agent_task_observation_index("
                "observation_id,task_id,task_status,duration_ms,eligible_skill_count,"
                "selected_skill_count,completed_skill_count,expected_skill_count,"
                "routing_precision,routing_recall,object_hash,event_hash,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    observation.observation_id,
                    observation.task_id,
                    observation.task_status.value,
                    observation.duration_ms,
                    len(observation.eligible_skill_ids),
                    len(observation.selected_skill_ids),
                    len(observation.completed_skill_ids),
                    len(observation.expected_skill_ids),
                    precision,
                    recall,
                    object_ref.sha256,
                    event_hash,
                    observation.created_at.astimezone(UTC).isoformat(),
                ),
            )
        self.state.register_artifact(
            artifact_id=observation.observation_id,
            artifact_type="AgentTaskObservation",
            schema_version=observation.schema_version,
            object_hash=object_ref.sha256,
            input_hashes=[],
        )
        return observation

    def _agent_measurement(
        self, observation_id: str, request_id: str,
    ) -> tuple[AgentTaskObservation, str]:
        record = self.state.artifact_record(observation_id)
        if record is None or record["type"] != "AgentTaskObservation":
            raise ValueError("agent measurement is not a registered observation")
        digest = str(record["object_hash"])
        if not self.objects.verify(digest):
            raise ValueError("registered agent observation bytes changed")
        item = AgentTaskObservation.model_validate_json(self.objects.get_bytes(digest))
        semantic = item.model_dump(
            mode="json", exclude={"created_at", "schema_version", "observation_id"},
        )
        if (
            item.request_id != request_id or item.observation_id != observation_id
            or observation_id != f"agent-task-observation:{content_hash(semantic)}"
        ):
            raise ValueError("agent observation identity or originating request differs")
        return item, digest

    def register_request_trace(
        self, trace: ResearchRequestTrace, *, observation_ids: tuple[str, ...] = (),
    ) -> ResearchRequestTrace:
        inputs = [self._agent_measurement(identifier, trace.request_id)
                  for identifier in sorted(set(observation_ids))]
        claimed = {
            v for v in trace.measurement_evidence_ids if v.startswith("agent-task-observation:")
        }
        supplied_mixed = trace.usage is not None and trace.usage.source == "MIXED_MEASURED"
        sealed_replay = supplied_mixed or (trace.trace_id != "AUTO" and bool(claimed))
        if sealed_replay and observation_ids and set(observation_ids) != claimed:
            raise ValueError("sealed trace already has different measurement inputs")
        if inputs and not sealed_replay:
            trace = _merge_agent_measurements(trace, [item for item, _ in inputs])
        trace = self._bind_resource_budget(trace)
        event_hash = _trace_identity(trace)
        expected_id = f"research-request-trace:{event_hash}"
        submitted_id = trace.trace_id
        with closing(self.state.connect()) as connection:
            existing = connection.execute(
                "SELECT trace_id,request_id,status,event_hash,object_hash "
                "FROM research_request_trace_index WHERE trace_id=? OR request_id=?",
                (expected_id, trace.request_id),
            ).fetchone()
        if existing is not None:
            previous_id = str(existing["trace_id"])
            previous_hash = str(existing["event_hash"])
            if (submitted_id not in {"AUTO", previous_id}
                    or previous_id != f"research-request-trace:{previous_hash}"
                    or (previous_hash != event_hash
                        and previous_hash != _historical_counter_identity(trace))):
                raise ValueError("research request already has a different trace")
            return self._restore_trace_registration(
                dict(existing), trace.request_id, trace if sealed_replay else None,
            )
        claimed_observations = {
            item for item in trace.measurement_evidence_ids
            if item.startswith("agent-task-observation:")
        }
        if sealed_replay or claimed_observations != set(observation_ids):
            raise ValueError("agent measurement claims require explicitly registered observations")
        if submitted_id not in {"AUTO", expected_id}:
            raise ValueError("research request trace identity is not canonical")
        trace = trace.model_copy(update={"trace_id": expected_id})
        metrics = _trace_metrics(trace)
        object_ref = self.objects.put_json(trace.model_dump(mode="json"))
        with self.state.transaction() as connection:
            guard_object_references(
                connection, required_hashes=[object_ref.sha256], referenced_values=event_hash,
            )
            connection.execute(
                "INSERT INTO research_request_trace_index("
                "trace_id,request_id,status,source_group,cache_mode,started_at,answer_ready_at,"
                "wall_time_ms,useful_output,provider_call_count,retry_count,cache_hit_count,"
                "cache_miss_count,backend_busy_ms,llm_busy_ms,backend_llm_overlap_ms,"
                "ready_scheduler_ms,ready_scheduler_idle_ms,object_hash,event_hash,created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    trace.trace_id,
                    trace.request_id,
                    trace.status.value,
                    trace.source_group.value,
                    trace.cache_mode.value,
                    trace.started_at.astimezone(UTC).isoformat(),
                    trace.answer_ready_at.astimezone(UTC).isoformat(),
                    trace.wall_time_ms,
                    int(trace.useful_output),
                    metrics["provider_calls"],
                    metrics["retries"],
                    metrics["cache_hits"],
                    metrics["cache_misses"],
                    metrics["backend_busy_ms"],
                    metrics["llm_busy_ms"],
                    metrics["overlap_ms"],
                    metrics["ready_ms"],
                    metrics["ready_idle_ms"],
                    object_ref.sha256,
                    event_hash,
                    trace.created_at.astimezone(UTC).isoformat(),
                ),
            )
        self.state.register_artifact(
            artifact_id=trace.trace_id,
            artifact_type="ResearchRequestTrace",
            schema_version=trace.schema_version,
            object_hash=object_ref.sha256,
            input_hashes=sorted({digest for _, digest in inputs}),
        )
        return trace

    def _restore_trace_registration(
        self, row: dict[str, Any], request_id: str, sealed: ResearchRequestTrace | None,
        *, recover_missing: bool = True,
    ) -> ResearchRequestTrace:
        """Verify a trace, optionally recovering its missing registry link."""
        digest = str(row["object_hash"])
        if not self.objects.verify(digest):
            raise ValueError("indexed trace object bytes changed")
        frozen = ResearchRequestTrace.model_validate_json(self.objects.get_bytes(digest))
        if (
            (sealed is not None and frozen != sealed) or frozen.trace_id != row["trace_id"]
            or frozen.trace_id != f"research-request-trace:{row['event_hash']}"
            or frozen.request_id != request_id
            or frozen.request_id != row["request_id"] or frozen.status.value != row["status"]
            or row["event_hash"] not in {
                _trace_identity(frozen), _historical_counter_identity(frozen),
            }
        ):
            raise ValueError("indexed trace measurement identity or status differs")
        self._bind_resource_budget(frozen)
        observation_ids = sorted(identifier for identifier in frozen.measurement_evidence_ids
                                 if identifier.startswith("agent-task-observation:"))
        inputs = sorted({self._agent_measurement(item, request_id)[1] for item in observation_ids})
        record = self.state.artifact_record(frozen.trace_id)
        if record is None:
            if not recover_missing:
                raise ValueError("trace registration is incomplete")
            self.state.register_artifact(
                artifact_id=frozen.trace_id, artifact_type="ResearchRequestTrace",
                schema_version=frozen.schema_version, object_hash=digest, input_hashes=inputs,
            )
        elif (
            record["type"] != "ResearchRequestTrace" or record["object_hash"] != digest
            or record["schema_version"] != frozen.schema_version
            or record["input_hashes"] != inputs
        ):
            raise ValueError("existing trace registration differs from its immutable index")
        return frozen

    def _bind_resource_budget(self, trace: ResearchRequestTrace) -> ResearchRequestTrace:
        # The request contract is the existing immutable budget authority. A continuation
        # cannot reset either the origin clock or the cumulative accounting identity.
        from astock.schemas.full_research import FullResearchRequestContract

        record = self.state.artifact_record(
            f"FullResearchRequestContract:{content_hash(trace.request_id)}"
        )
        if record is None:
            if trace.resource_budget is not None:
                raise ValueError("budget trace requires a frozen request contract")
            return trace
        contract = FullResearchRequestContract.model_validate_json(
            self.objects.get_bytes(str(record["object_hash"]))
        )
        budget = contract.resource_budget
        if budget is None:
            if trace.resource_budget is not None:
                raise ValueError("historical request has no frozen resource budget")
            return trace
        if trace.request_id != contract.resource_request_id or trace.started_at != (
            contract.resource_started_at
        ):
            raise ValueError("resource trace must cover the original request and all continuations")
        if trace.resource_budget is not None and trace.resource_budget != budget:
            raise ValueError("trace cannot change the frozen resource budget")
        bound = trace.model_copy(update={"resource_budget": budget})
        result = assess_resource_budget(bound)
        codes = set(trace.finding_codes)
        for name, finding in result["dimensions"].items():
            if finding["status"] != "PASS":
                codes.add(f"RESOURCE_{finding['status']}:{name}")
        return bound.model_copy(update={"finding_codes": sorted(codes)})

    def request_diagnostics(self, request_id: str) -> dict[str, Any]:
        """Read exactly one authenticated terminal trace; never repair or write state."""
        with closing(self.state.connect()) as connection:
            row = connection.execute(
                "SELECT trace_id,request_id,status,event_hash,object_hash "
                "FROM research_request_trace_index WHERE request_id=?", (request_id,),
            ).fetchone()
        if row is None:
            return {"status": "UNAVAILABLE", "reason": "NO_REQUEST_TRACE"}
        trace = self._restore_trace_registration(
            dict(row), request_id, None, recover_missing=False,
        )
        return {"request_id": request_id, "trace_id": trace.trace_id,
                "object_hash": str(row["object_hash"]), **assess_resource_budget(trace)}

    def request_performance(self, *, lookback_days: int = 30) -> ResearchRequestPerformanceSummary:
        if lookback_days < 0:
            raise ValueError("lookback_days must be non-negative")
        since = datetime.now(UTC) - timedelta(days=lookback_days) if lookback_days else None
        query = "SELECT * FROM research_request_trace_index"
        params: tuple[str, ...] = ()
        if since is not None:
            query += " WHERE answer_ready_at>=?"
            params = (since.isoformat(),)
        query += " ORDER BY answer_ready_at,request_id"
        with closing(self.state.connect()) as connection:
            rows = connection.execute(query, params).fetchall()
        normal = [
            row
            for row in rows
            if str(row["source_group"]) == ResearchRequestSourceGroup.NORMAL.value
        ]
        durations = [int(row["wall_time_ms"]) for row in normal]
        p50 = _percentile_ms(durations, 0.50)
        p75 = _percentile_ms(durations, 0.75)
        p90 = _percentile_ms(durations, 0.90)
        useful_count = sum(int(row["useful_output"]) for row in rows)
        normal_ontime = sum(int(row["wall_time_ms"]) <= 2_700_000 for row in normal)
        ready_ms = sum(int(row["ready_scheduler_ms"]) for row in rows)
        ready_idle_ms = sum(int(row["ready_scheduler_idle_ms"]) for row in rows)
        findings: list[str] = []
        if not rows:
            findings.append("NO_RESEARCH_REQUEST_TRACES")
        if len(normal) < 30:
            findings.append("INSUFFICIENT_SAMPLE_FOR_RELEASE_PERCENTILES")
        threshold_pass = bool(
            p50 is not None
            and p75 is not None
            and p90 is not None
            and p50 <= 2_100_000
            and p75 <= 2_400_000
            and p90 <= 2_700_000
        )
        if durations and not threshold_pass:
            findings.append("RESEARCH_SLA_PERCENTILE_EXCEEDED")
        if ready_ms and ready_idle_ms / ready_ms > 0.05:
            findings.append("AVOIDABLE_SCHEDULER_IDLE_EXCEEDED")
        # Legacy NOT NULL counters in the SQLite index are only lower bounds.
        traces = (
            ResearchRequestTrace.model_validate_json(self.objects.get_bytes(str(row["object_hash"])))
            for row in rows
        )
        transport = _transport_totals(traces)
        return ResearchRequestPerformanceSummary(
            sample_count=len(rows),
            normal_sample_count=len(normal),
            failure_sample_count=len(rows) - len(normal),
            useful_output_count=useful_count,
            p50_wall_time_ms=p50,
            p75_wall_time_ms=p75,
            p90_wall_time_ms=p90,
            p95_wall_time_ms=_percentile_ms(durations, 0.95),
            useful_delivery_rate=useful_count / len(rows) if rows else 0.0,
            on_time_rate_45m=normal_ontime / len(normal) if normal else 0.0,
            provider_call_count=transport["provider_calls"][0],
            retry_count=transport["retries"][0],
            provider_count_complete_samples=transport["provider_calls"][1],
            retry_count_complete_samples=transport["retries"][1],
            cache_hit_count=sum(int(row["cache_hit_count"]) for row in rows),
            cache_miss_count=sum(int(row["cache_miss_count"]) for row in rows),
            backend_busy_ms=sum(int(row["backend_busy_ms"]) for row in rows),
            llm_busy_ms=sum(int(row["llm_busy_ms"]) for row in rows),
            backend_llm_overlap_ms=sum(int(row["backend_llm_overlap_ms"]) for row in rows),
            ready_scheduler_ms=ready_ms,
            ready_scheduler_idle_ms=ready_idle_ms,
            avoidable_scheduler_idle_rate=(ready_idle_ms / ready_ms if ready_ms else None),
            threshold_pass=threshold_pass,
            finding_codes=sorted(findings),
        )

    def evaluation_report(
        self, *, lookback_days: int = 30, limit: int = 500,
        baseline: str = "baseline", candidate: str = "candidate",
    ) -> dict[str, Any]:
        """Bounded read-only comparison over the canonical trace objects."""
        if lookback_days < 0 or not 1 <= limit <= 2000 or baseline == candidate:
            raise ValueError("invalid evaluation selection")
        since = datetime.now(UTC) - timedelta(days=lookback_days) if lookback_days else None
        query = "SELECT object_hash FROM research_request_trace_index"
        parameters: list[Any] = []
        if since is not None:
            query += " WHERE answer_ready_at>=?"
            parameters.append(since.isoformat())
        query += " ORDER BY answer_ready_at DESC,request_id LIMIT ?"
        parameters.append(limit + 1)
        with closing(self.state.connect()) as connection:
            rows = connection.execute(query, parameters).fetchall()
        traces = [
            ResearchRequestTrace.model_validate_json(
                self.objects.get_bytes(str(row["object_hash"]))
            )
            for row in rows[:limit]
        ]
        report = summarize_evaluation_traces(traces, baseline=baseline, candidate=candidate)
        report["selection_truncated"] = len(rows) > limit
        report["selection_limit"] = limit
        report["lookback_days"] = lookback_days
        return report

    def report(self, *, lookback_days: int = 30) -> AgentObservabilityReport:
        if lookback_days < 0:
            raise ValueError("lookback_days must be non-negative")
        now = datetime.now(UTC)
        since = now - timedelta(days=lookback_days) if lookback_days else None
        observations, observation_hashes = self._observations(since)
        skill_summaries = self._skill_summaries(observations)
        labeled = [item for item in observations if item.expected_skill_ids]
        true_positive = sum(
            len(set(item.selected_skill_ids) & set(item.expected_skill_ids)) for item in labeled
        )
        selected_labeled = sum(len(item.selected_skill_ids) for item in labeled)
        expected_labeled = sum(len(item.expected_skill_ids) for item in labeled)
        micro_precision = true_positive / selected_labeled if selected_labeled else None
        micro_recall = true_positive / expected_labeled if expected_labeled else None
        selected_slots = sum(len(item.selected_skill_ids) for item in observations)
        completed_slots = sum(len(item.completed_skill_ids) for item in observations)
        production_count, production_useful = self._production_usage(since)
        research_reports, research_hashes = self._research_reports(since)
        alignment, alignment_hashes, alignment_findings = self._alignment_summary()
        task_performance = self._task_performance(observations, research_reports)
        findings = list(alignment_findings)
        if not observations:
            findings.append("NO_AGENT_TASK_OBSERVATIONS")
        if not labeled:
            findings.append("NO_LABELED_SKILL_ROUTING_TASKS")
        if not research_reports:
            findings.append("NO_RESEARCH_RUNS_IN_WINDOW")
        if not alignment.dual_source_evaluable_count:
            findings.append("NO_DUAL_SOURCE_ALIGNMENT_SAMPLE")
        findings = sorted(set(findings))
        input_hashes = sorted({*observation_hashes, *research_hashes, *alignment_hashes})
        semantic = {
            "lookback_days": lookback_days,
            "window_start": since.isoformat() if since else None,
            "window_end": now.isoformat(),
            "observation_hashes": observation_hashes,
            "research_hashes": research_hashes,
            "alignment_hashes": alignment_hashes,
        }
        report = AgentObservabilityReport(
            report_id=f"agent-observability:{content_hash(semantic)}",
            lookback_days=lookback_days,
            task_window_start=since.isoformat() if since else None,
            task_window_end=now.isoformat(),
            routing_labeled_task_count=len(labeled),
            routing_micro_precision=micro_precision,
            routing_micro_recall=micro_recall,
            selected_skill_slot_count=selected_slots,
            completed_skill_slot_count=completed_slots,
            skill_execution_hit_rate=(completed_slots / selected_slots if selected_slots else 0.0),
            production_skill_usage_event_count=production_count,
            production_skill_useful_event_count=production_useful,
            production_skill_useful_hit_rate=(
                production_useful / production_count if production_count else 0.0
            ),
            skill_summaries=skill_summaries,
            task_performance=task_performance,
            data_alignment=alignment,
            finding_codes=findings,
            created_at=now,
        )
        object_ref = self.objects.put_json(report.model_dump(mode="json"))
        self.state.register_artifact(
            artifact_id=report.report_id,
            artifact_type="AgentObservabilityReport",
            schema_version=report.schema_version,
            object_hash=object_ref.sha256,
            input_hashes=input_hashes,
        )
        return report

    def audit(self, report_id: str) -> dict[str, object]:
        record = self.state.artifact_record(report_id)
        if record is None:
            return {"status": "NOT_FOUND", "report_id": report_id, "finding_codes": ["MISSING"]}
        findings: list[str] = []
        if str(record["type"]) != "AgentObservabilityReport":
            findings.append("WRONG_ARTIFACT_TYPE")
        object_hash = str(record["object_hash"])
        if not self.objects.verify(object_hash):
            findings.append("MISSING_OR_INVALID_OBJECT")
        else:
            report = AgentObservabilityReport.model_validate_json(
                self.objects.get_bytes(object_hash)
            )
            if report.report_id != report_id:
                findings.append("REPORT_ID_MISMATCH")
        return {
            "status": "PASS" if not findings else "FAIL",
            "report_id": report_id,
            "finding_codes": sorted(findings),
        }

    def _repo_skill_ids(self) -> list[str]:
        root = self.project_root / ".agents" / "skills"
        if not root.is_dir():
            return []
        return sorted(
            path.name for path in root.iterdir() if path.is_dir() and (path / "SKILL.md").is_file()
        )

    def _observations(self, since: datetime | None) -> tuple[list[AgentTaskObservation], list[str]]:
        query = "SELECT object_hash FROM agent_task_observation_index"
        params: tuple[str, ...] = ()
        if since is not None:
            query += " WHERE created_at>=?"
            params = (since.isoformat(),)
        query += " ORDER BY created_at,observation_id"
        with closing(self.state.connect()) as connection:
            rows = connection.execute(query, params).fetchall()
        observations = [
            AgentTaskObservation.model_validate_json(
                self.objects.get_bytes(str(row["object_hash"]))
            )
            for row in rows
        ]
        return observations, [str(row["object_hash"]) for row in rows]

    def _skill_summaries(
        self, observations: list[AgentTaskObservation]
    ) -> list[AgentSkillRoutingSummary]:
        skill_ids = self._repo_skill_ids()
        counters: dict[str, dict[str, int]] = {
            skill_id: {
                "eligible": 0,
                "selected": 0,
                "completed": 0,
                "expected": 0,
                "selected_labeled": 0,
                "true_positive": 0,
            }
            for skill_id in skill_ids
        }
        for item in observations:
            for key, values in (
                ("eligible", item.eligible_skill_ids),
                ("selected", item.selected_skill_ids),
                ("completed", item.completed_skill_ids),
            ):
                for skill_id in values:
                    counter = counters.get(skill_id)
                    if counter is not None:
                        counter[key] += 1
            if not item.expected_skill_ids:
                continue
            expected = set(item.expected_skill_ids)
            selected = set(item.selected_skill_ids)
            for skill_id in expected:
                counter = counters.get(skill_id)
                if counter is not None:
                    counter["expected"] += 1
            for skill_id in selected:
                counter = counters.get(skill_id)
                if counter is not None:
                    counter["selected_labeled"] += 1
            for skill_id in selected & expected:
                counter = counters.get(skill_id)
                if counter is not None:
                    counter["true_positive"] += 1

        summaries: list[AgentSkillRoutingSummary] = []
        for skill_id in skill_ids:
            counter = counters[skill_id]
            eligible = counter["eligible"]
            selected = counter["selected"]
            completed = counter["completed"]
            expected = counter["expected"]
            selected_labeled = counter["selected_labeled"]
            true_positive = counter["true_positive"]
            summaries.append(
                AgentSkillRoutingSummary(
                    skill_id=skill_id,
                    eligible_task_count=eligible,
                    selected_task_count=selected,
                    completed_task_count=completed,
                    expected_task_count=expected,
                    selection_rate=(selected / eligible if eligible else 0.0),
                    execution_hit_rate=(completed / selected if selected else 0.0),
                    labeled_precision=(
                        true_positive / selected_labeled if selected_labeled else None
                    ),
                    labeled_recall=(true_positive / expected if expected else None),
                )
            )
        return summaries

    def _production_usage(self, since: datetime | None) -> tuple[int, int]:
        query = (
            "SELECT COUNT(*) AS total,"
            "COALESCE(SUM(CASE WHEN corrected_claim OR found_gap OR changed_driver "
            "OR provided_falsifier OR changed_ic_state THEN 1 ELSE 0 END),0) AS useful "
            "FROM skill_usage_event_index"
        )
        params: tuple[str, ...] = ()
        if since is not None:
            query += " WHERE created_at>=?"
            params = (since.isoformat(),)
        with closing(self.state.connect()) as connection:
            row = connection.execute(query, params).fetchone()
        if row is None:
            return 0, 0
        return int(row["total"]), int(row["useful"])

    def _research_reports(
        self, since: datetime | None
    ) -> tuple[list[ResearchRunReport], list[str]]:
        query = "SELECT object_hash FROM artifact_registry WHERE type='ResearchRunReport'"
        params: tuple[str, ...] = ()
        if since is not None:
            query += " AND created_at>=?"
            params = (since.isoformat(),)
        query += " ORDER BY created_at,artifact_id"
        with closing(self.state.connect()) as connection:
            rows = connection.execute(query, params).fetchall()
        latest: dict[str, tuple[ResearchRunReport, str]] = {}
        for row in rows:
            object_hash = str(row["object_hash"])
            report = ResearchRunReport.model_validate_json(self.objects.get_bytes(object_hash))
            current = latest.get(report.run_id)
            if current is None or report.created_at > current[0].created_at:
                latest[report.run_id] = (report, object_hash)
        ordered = [latest[key] for key in sorted(latest)]
        return [item[0] for item in ordered], [item[1] for item in ordered]

    def _task_performance(
        self,
        observations: list[AgentTaskObservation],
        research_reports: list[ResearchRunReport],
    ) -> AgentTaskPerformanceSummary:
        durations = [item.duration_ms for item in observations]
        research_wall = [item.performance.wall_time_ms for item in research_reports]
        checkpoint_count = sum(len(item.checkpoints) for item in research_reports)
        cache_hits = sum(item.performance.cache_hit_count for item in research_reports)
        return AgentTaskPerformanceSummary(
            observed_task_count=len(observations),
            completed_task_count=sum(
                item.task_status is AgentTaskStatus.COMPLETED for item in observations
            ),
            needs_info_task_count=sum(
                item.task_status is AgentTaskStatus.NEEDS_INFO for item in observations
            ),
            failed_task_count=sum(
                item.task_status is AgentTaskStatus.FAILED for item in observations
            ),
            completion_rate=(
                sum(item.task_status is AgentTaskStatus.COMPLETED for item in observations)
                / len(observations)
                if observations
                else 0.0
            ),
            mean_duration_ms=_mean_int(durations),
            p50_duration_ms=_percentile_int(durations, 0.50),
            p95_duration_ms=_percentile_int(durations, 0.95),
            research_run_count=len(research_reports),
            research_run_complete_count=sum(
                item.status is ResearchRunStatus.COMPLETE for item in research_reports
            ),
            research_run_mean_wall_time_ms=_mean_int(research_wall),
            research_run_p95_wall_time_ms=_percentile_int(research_wall, 0.95),
            research_run_mean_provider_calls=(
                sum(item.performance.provider_call_count for item in research_reports)
                / len(research_reports)
                if research_reports
                else 0.0
            ),
            research_run_cache_hit_rate=(
                cache_hits / checkpoint_count if checkpoint_count else 0.0
            ),
        )

    def _alignment_summary(
        self,
    ) -> tuple[AgentDataAlignmentSummary, list[str], list[str]]:
        root = self.manifest_root / "canonical"
        manifests: list[dict[str, object]] = []
        hashes: list[str] = []
        findings: list[str] = []
        for path in sorted(root.rglob("*.json")) if root.exists() else []:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                findings.append("CANONICAL_MANIFEST_UNREADABLE")
                continue
            if not isinstance(value, dict):
                findings.append("CANONICAL_MANIFEST_INVALID")
                continue
            payload = dict(value)
            stored_hash = payload.pop("content_hash", None)
            computed = content_hash(payload)
            if stored_hash != computed:
                findings.append("CANONICAL_MANIFEST_HASH_MISMATCH")
                continue
            hashes.append(str(stored_hash))
            manifests.append(value)
        evaluable: list[dict[str, object]] = []
        passing = 0
        for item in manifests:
            raw_metrics = item.get("quality_metrics")
            if not isinstance(raw_metrics, dict):
                continue
            typed_metrics = {str(key): value for key, value in raw_metrics.items()}
            if (
                _safe_int(typed_metrics.get("common_window_union_count")) <= 0
                or typed_metrics.get("coverage_ratio") is None
            ):
                continue
            evaluable.append(typed_metrics)
            if item.get("quality_status") == "PASS":
                passing += 1
        coverage = [_safe_float(item.get("coverage_ratio")) for item in evaluable]
        close_p95 = [_safe_float(item.get("close_relative_p95")) for item in evaluable]
        ohlc_p95 = [_safe_float(item.get("ohlc_relative_p95")) for item in evaluable]
        volume_p95 = [_safe_float(item.get("volume_relative_p95")) for item in evaluable]
        return (
            AgentDataAlignmentSummary(
                canonical_manifest_count=len(manifests),
                dual_source_evaluable_count=len(evaluable),
                dual_source_pass_count=passing,
                data_alignment_pass_rate=(passing / len(evaluable) if evaluable else 0.0),
                mean_timestamp_coverage_ratio=_mean_float(coverage),
                mean_close_relative_p95=_mean_float(close_p95),
                mean_ohlc_relative_p95=_mean_float(ohlc_p95),
                mean_volume_relative_p95=_mean_float(volume_p95),
                worst_close_relative_p95=max(close_p95, default=0.0),
            ),
            hashes,
            findings,
        )


def _routing_precision_recall(
    observation: AgentTaskObservation,
) -> tuple[float | None, float | None]:
    if not observation.expected_skill_ids:
        return None, None
    selected = set(observation.selected_skill_ids)
    expected = set(observation.expected_skill_ids)
    true_positive = len(selected & expected)
    precision = true_positive / len(selected) if selected else 0.0
    recall = true_positive / len(expected) if expected else 0.0
    return precision, recall


def _mean_int(values: list[int]) -> int:
    return round(sum(values) / len(values)) if values else 0


def _mean_float(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _percentile_int(values: list[int], fraction: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    rank = max(1, min(len(ordered), int((len(ordered) * fraction) + 0.999999)))
    return ordered[rank - 1]


def _safe_int(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(float(value)))
        except ValueError:
            return 0
    return 0


def _safe_float(value: object) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    if isinstance(value, str):
        try:
            return max(0.0, float(value))
        except ValueError:
            return 0.0
    return 0.0


__all__ = ["AgentObservabilityService"]


def _merge_intervals(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda item: (item[0], item[1]))
    merged: list[tuple[datetime, datetime]] = [ordered[0]]
    for start, end in ordered[1:]:
        previous_start, previous_end = merged[-1]
        if start <= previous_end:
            merged[-1] = (previous_start, max(previous_end, end))
        else:
            merged.append((start, end))
    return merged


def _interval_ms(intervals: list[tuple[datetime, datetime]]) -> int:
    return sum(
        max(0, int((end - start).total_seconds() * 1000))
        for start, end in _merge_intervals(intervals)
    )


def _intersection_ms(
    left: list[tuple[datetime, datetime]], right: list[tuple[datetime, datetime]]
) -> int:
    a = _merge_intervals(left)
    b = _merge_intervals(right)
    i = j = total = 0
    while i < len(a) and j < len(b):
        start = max(a[i][0], b[j][0])
        end = min(a[i][1], b[j][1])
        if end > start:
            total += int((end - start).total_seconds() * 1000)
        if a[i][1] <= b[j][1]:
            i += 1
        else:
            j += 1
    return total


def _observed_counter(trace: ResearchRequestTrace, field: str) -> tuple[int | None, bool]:
    counts: list[int] = []
    for span in trace.spans:
        value = getattr(span, field)
        if value is not None:
            counts.append(value)
    if not counts:
        return None, False
    return sum(counts), len(counts) == len(trace.spans)


def _transport_totals(
    traces: Iterable[ResearchRequestTrace],
) -> dict[str, tuple[int | None, int]]:
    result: dict[str, tuple[int | None, int]] = {"provider_calls": (None, 0), "retries": (None, 0)}
    samples = 0
    for trace in traces:
        samples += 1
        for name, (prior, complete_samples) in result.items():
            measured, observed_on_all_spans = _observed_counter(trace, name)
            complete = observed_on_all_spans and name in trace.complete_resource_dimensions
            if measured is not None and (measured > 0 or complete):
                prior = (prior or 0) + measured
            result[name] = (prior, complete_samples + int(complete))
    return {
        name: (None if value == 0 and complete < samples else value, complete)
        for name, (value, complete) in result.items()
    }


def _exclusive_intervals(
    span: ResearchTraceSpan, children: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    cursor = span.started_at
    result = []
    for start, end in _merge_intervals(children):
        if cursor < start:
            result.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < span.finished_at:
        result.append((cursor, span.finished_at))
    return result


def request_wall_clock_breakdown(trace: ResearchRequestTrace) -> dict[str, int]:
    """Classify measured intervals only; missing coverage never proves host/user waiting.

    Parents contribute only their exclusive intervals, so a child wait is not counted
    as its parent's execution. Parallel work and waits may overlap. All times retain
    the original request wall clock; this diagnostic never reduces a resource limit.
    """
    spans = {span.span_id: span for span in trace.spans}
    children: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
    for span in trace.spans:
        parent = spans.get(span.parent_span_id) if span.parent_span_id else None
        if (parent is not None and parent.span_id != span.span_id
                and parent.started_at <= span.started_at <= span.finished_at <= parent.finished_at):
            children[parent.span_id].append((span.started_at, span.finished_at))
    kinds = ("execution", "host_wait", "user_wait", "scheduler_wait")
    events: dict[datetime, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for span in trace.spans:
        if span.category in {"BACKEND", "NETWORK", "CPU", "WRITE", "LLM"}:
            kind = 0
        elif span.category in {"HOST_WAIT", "USER_WAIT"} and (span.wait_reason or "").strip():
            kind = 1 if span.category == "HOST_WAIT" else 2
        elif span.category == "SCHEDULER_IDLE_READY":
            kind = 3
        else:
            continue
        for start, end in _exclusive_intervals(span, children[span.span_id]):
            events[start][kind] += 1
            events[end][kind] -= 1
    # Partition real elapsed intervals, not inclusive per-function totals.
    totals: dict[str, timedelta] = defaultdict(timedelta)
    active = [0, 0, 0, 0]
    cursor = trace.started_at
    events.setdefault(trace.answer_ready_at, [0, 0, 0, 0])
    for when, delta in sorted(events.items()):
        duration = when - cursor
        for index, name in enumerate(kinds):
            if active[index]:
                totals[name] += duration
        executing, waiting = bool(active[0]), any(active[1:])
        partition = (
            "execution_wait_overlap" if executing and waiting else
            "execution_only" if executing else "wait_only" if waiting else "unattributed"
        )
        totals[partition] += duration
        active = [value + change for value, change in zip(active, delta, strict=True)]
        cursor = when
    fields = (*kinds, "execution_wait_overlap", "execution_only", "wait_only", "unattributed")
    result = {f"{name}_ms": totals[name] // timedelta(milliseconds=1) for name in fields}
    partition_sum = sum(result[f"{name}_ms"] for name in (
        "execution_only", "wait_only", "execution_wait_overlap", "unattributed",
    ))
    result["rounding_residue_ms"] = trace.wall_time_ms - partition_sum
    result["wall_time_ms"] = trace.wall_time_ms
    return result


def assess_resource_budget(trace: ResearchRequestTrace) -> dict[str, Any]:
    """Compare the entire request with pre-frozen limits, preserving unknown telemetry."""
    budget = trace.resource_budget
    breakdown = request_wall_clock_breakdown(trace)
    if budget is None:
        return {"status": "UNVERIFIED", "dimensions": {}, "reason": "NO_FROZEN_BUDGET",
                "wall_clock_breakdown": breakdown}
    values: dict[str, int | float | None] = {
        "wall_time_ms": trace.wall_time_ms,
    }
    complete = {"wall_time_ms", *trace.complete_resource_dimensions}
    for name in ("provider_calls", "retries"):
        values[name], all_reported = _observed_counter(trace, name)
        if not all_reported:
            complete.discard(name)
    for name in ("llm_calls", "input_tokens", "output_tokens", "peak_memory_bytes",
                 "max_concurrency"):
        values[name] = getattr(trace.usage, name, None)
    limits = budget.model_dump(exclude={"stage_wall_time_ms"})
    for stage, limit in budget.stage_wall_time_ms.items():
        name = f"stage:{stage}"
        spans = [(s.started_at, s.finished_at) for s in trace.spans if s.stage == stage]
        values[name] = _interval_ms(spans) if spans else None
        limits[name] = limit
    dimensions: dict[str, dict[str, Any]] = {}
    for name, limit in limits.items():
        measured = values[name]
        status = (
            "FAIL" if measured is not None and measured > limit else
            "PASS" if measured is not None and name in complete else "UNVERIFIED"
        )
        dimensions[name] = {"status": status, "measured": measured, "limit": limit,
                            "complete": measured is not None and name in complete}
    statuses = {row["status"] for row in dimensions.values()}
    return {
        "status": "FAIL" if "FAIL" in statuses else (
            "UNVERIFIED" if "UNVERIFIED" in statuses else "PASS"
        ),
        "dimensions": dimensions,
        "research_status": trace.status.value,
        "wall_clock_breakdown": breakdown,
        "action": (
            "CHECKPOINT_REMAINING_SCOPE" if "FAIL" in statuses else "CONTINUE_EXISTING_REQUEST"
        ),
    }


def _trace_metrics(trace: ResearchRequestTrace) -> dict[str, int]:
    backend_categories = {"BACKEND", "NETWORK", "CPU", "WRITE"}
    backend = [
        (s.started_at, s.finished_at) for s in trace.spans if s.category in backend_categories
    ]
    llm = [(s.started_at, s.finished_at) for s in trace.spans if s.category == "LLM"]
    ready = [(s.started_at, s.finished_at) for s in trace.spans if s.category == "SCHEDULER_READY"]
    idle = [
        (s.started_at, s.finished_at) for s in trace.spans if s.category == "SCHEDULER_IDLE_READY"
    ]
    return {
        # Existing SQLite count columns retain the sum of observed operation events.
        "provider_calls": sum(
            s.provider_calls for s in trace.spans if s.provider_calls is not None
        ),
        "retries": sum(s.retries for s in trace.spans if s.retries is not None),
        "cache_hits": sum(s.cache_hits for s in trace.spans),
        "cache_misses": sum(s.cache_misses for s in trace.spans),
        "backend_busy_ms": _interval_ms(backend),
        "llm_busy_ms": _interval_ms(llm),
        "overlap_ms": _intersection_ms(backend, llm),
        "ready_ms": _interval_ms(ready),
        "ready_idle_ms": _interval_ms(idle),
    }


def _percentile_ms(values: list[int], quantile: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(quantile * len(ordered)) - 1)
    return ordered[index]

def _trace_identity(trace: ResearchRequestTrace) -> str:
    semantic = trace.model_dump(mode="json", exclude={"trace_id", "created_at"})
    # Keep v1 identities unchanged when optional metadata is absent.
    for optional in ("usage", "evaluation"):
        if semantic[optional] is None:
            semantic.pop(optional)
    return content_hash(semantic)


def _historical_counter_identity(trace: ResearchRequestTrace) -> str | None:
    """Accept replays of an already frozen v1 trace with the former implicit zero defaults."""
    if trace.resource_budget is not None:
        return None
    spans = [span.model_copy(update={
        "provider_calls": span.provider_calls or 0, "retries": span.retries or 0,
    }) for span in trace.spans]
    return _trace_identity(trace.model_copy(update={"spans": spans}))


def _evaluation_key(trace: ResearchRequestTrace) -> tuple[str, ...]:
    context = trace.evaluation
    if context is None:
        raise ValueError("comparison requires a frozen evaluation context")
    return (
        context.case_id, context.input_hash, context.evidence_hash, context.budget_hash,
        context.rubric_hash, context.host_id, context.model_id, context.evidence_mode,
        trace.cache_mode.value, trace.source_group.value,
    )


_EVALUATION_METRICS = (
    "wall_time_ms", "provider_calls", "retries", "input_tokens", "output_tokens",
    "cost_cny", "peak_memory_bytes", "cache_read_tokens",
)


def _measurements(trace: ResearchRequestTrace) -> dict[str, float | int | None]:
    usage = trace.usage
    counts = {}
    for name in ("provider_calls", "retries"):
        total, complete = _observed_counter(trace, name)
        if trace.resource_budget is not None:
            complete = complete and name in trace.complete_resource_dimensions
        counts[name] = total if complete else None
    return {
        "wall_time_ms": trace.wall_time_ms,
        **counts,
        **{
            metric: getattr(usage, metric, None)
            for metric in _EVALUATION_METRICS
            if metric in ResearchResourceUsage.model_fields
        },
    }


def _measurement_summary(
    rows: list[dict[str, float | int | None]],
) -> dict[str, dict[str, float | int | None]]:
    result: dict[str, dict[str, float | int | None]] = {}
    for metric in _EVALUATION_METRICS:
        known = [row[metric] for row in rows if row[metric] is not None]
        result[metric] = {
            "known_count": len(known),
            "unknown_count": len(rows) - len(known),
            "total": sum(value for value in known if value is not None)
            if len(known) == len(rows) else None,
        }
    return result


def _measurement_delta(
    left: dict[str, float | int | None], right: dict[str, float | int | None],
) -> dict[str, float | int | None]:
    result: dict[str, float | int | None] = {}
    for metric in _EVALUATION_METRICS:
        before, after = left[metric], right[metric]
        result[metric] = after - before if before is not None and after is not None else None
    return result


def summarize_evaluation_traces(
    traces: list[ResearchRequestTrace], *, baseline: str = "baseline",
    candidate: str = "candidate",
) -> dict[str, Any]:
    """Describe observations and matched deltas, without inferring causal quality."""
    if baseline == candidate:
        raise ValueError("baseline and candidate must differ")
    # A repeated request is one observation, regardless of callback count.
    unique: dict[str, ResearchRequestTrace] = {}
    conflicts: set[str] = set()
    for trace in traces:
        previous = unique.get(trace.request_id)
        if previous is not None and _trace_identity(previous) != _trace_identity(trace):
            conflicts.add(trace.request_id)
        unique[trace.request_id] = trace
    selected = [trace for key, trace in unique.items() if key not in conflicts]
    groups: dict[tuple[str, ...], list[ResearchRequestTrace]] = defaultdict(list)
    units: dict[tuple[str, ...], dict[str, list[ResearchRequestTrace]]] = defaultdict(
        lambda: defaultdict(list)
    )
    unbound = 0
    for trace in selected:
        context = trace.evaluation
        if context is None:
            unbound += 1
            continue
        groups[(
            context.variant, context.host_id, context.model_id, context.evidence_mode,
            trace.cache_mode.value, trace.source_group.value,
            context.code_revision, context.policy_version,
        )].append(trace)
        units[(*_evaluation_key(trace), context.replicate_id)][context.variant].append(trace)
    measurements = {trace.request_id: _measurements(trace) for trace in selected}
    summaries: list[dict[str, Any]] = []
    for key, rows in sorted(groups.items()):
        durations = [trace.wall_time_ms for trace in rows]
        summaries.append({
            "variant": key[0], "host_id": key[1], "model_id": key[2],
            "evidence_mode": key[3], "cache_mode": key[4], "source_group": key[5],
            "run_count": len(rows),
            "distinct_input_count": len({_evaluation_key(trace)[:3] for trace in rows}),
            "p50_wall_time_ms": _percentile_ms(durations, 0.50),
            "p95_wall_time_ms": _percentile_ms(durations, 0.95),
            "useful_output_count": sum(trace.useful_output for trace in rows),
            "code_revisions": sorted({trace.evaluation.code_revision for trace in rows
                                      if trace.evaluation is not None}),
            "policy_versions": sorted({trace.evaluation.policy_version for trace in rows
                                       if trace.evaluation is not None}),
            "measurements": _measurement_summary(
                [measurements[trace.request_id] for trace in rows]
            ),
        })
    pairs: list[dict[str, Any]] = []
    ambiguous = 0
    for key, variants in sorted(units.items()):
        left, right = variants.get(baseline, []), variants.get(candidate, [])
        if len(left) > 1 or len(right) > 1:
            ambiguous += 1
            continue
        if len(left) != 1 or len(right) != 1:
            continue
        pairs.append({
            "comparison_hash": content_hash(key[:-1]),
            "input_identity_hash": content_hash(key[:3]), "case_id": key[0],
            "replicate_id": key[-1], "baseline_request_id": left[0].request_id,
            "candidate_request_id": right[0].request_id,
            "deltas": _measurement_delta(
                measurements[left[0].request_id], measurements[right[0].request_id]
            ),
        })
    return {
        "schema_version": "research-evaluation-summary-v1",
        "authority": "DIAGNOSTIC_ONLY", "materialized": False,
        "trace_count": len(selected), "unbound_trace_count": unbound,
        "conflicting_request_count": len(conflicts),
        "duplicate_evaluation_unit_count": ambiguous,
        "paired_run_count": len(pairs),
        "distinct_paired_input_count": len({item["input_identity_hash"] for item in pairs}),
        "groups": summaries, "pairs": pairs,
        "quality_comparison": "REQUIRES_INDEPENDENT_REVIEW",
    }
