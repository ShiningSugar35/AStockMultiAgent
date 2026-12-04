"""Durable Agent routing, execution, and data-alignment observability schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from astock.schemas.base import AStockModel


class AgentTaskStatus(StrEnum):
    COMPLETED = "COMPLETED"
    NEEDS_INFO = "NEEDS_INFO"
    FAILED = "FAILED"


class ResearchRequestTraceStatus(StrEnum):
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ResearchRequestSourceGroup(StrEnum):
    NORMAL = "NORMAL"
    FAILURE = "FAILURE"


class ResearchRequestCacheMode(StrEnum):
    COLD = "COLD"
    HOT = "HOT"
    MIXED = "MIXED"


class ResearchTraceSpan(AStockModel):
    span_id: str = Field(min_length=1)
    parent_span_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    exclusive_wall_ms: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    name: str = Field(min_length=1)
    category: str = Field(min_length=1)
    started_at: AwareDatetime
    finished_at: AwareDatetime
    candidate_id: str | None = None
    wait_reason: str | None = None
    provider_calls: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    retries: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None)
    cache_hits: int = Field(default=0, ge=0)
    cache_misses: int = Field(default=0, ge=0)
    input_count: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    output_count: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    parsed_objects: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    parsed_pages: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    stage: str | None = Field(default=None, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def validate_span(self) -> ResearchTraceSpan:
        if self.finished_at < self.started_at:
            raise ValueError("research trace span cannot finish before it starts")
        return self

    @property
    def duration_ms(self) -> int:
        return max(0, int((self.finished_at - self.started_at).total_seconds() * 1000))


class ResearchResourceUsage(BaseModel):
    """Measurements supplied by the host/provider; absent values stay unknown."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["HOST_REPORTED", "PROVIDER_REPORTED", "LOCAL_MEASURED", "MIXED_MEASURED"]
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cache_read_tokens: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    cost_cny: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    peak_memory_bytes: int | None = Field(default=None, ge=0)
    llm_calls: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)
    cpu_seconds: float | None = Field(
        default=None, ge=0, allow_inf_nan=False, exclude_if=lambda v: v is None,
    )
    max_concurrency: int | None = Field(default=None, ge=0, exclude_if=lambda v: v is None)

    @model_validator(mode="after")
    def cache_usage_origin(self) -> ResearchResourceUsage:
        if self.cache_read_tokens is not None and self.source not in {
            "HOST_REPORTED", "PROVIDER_REPORTED",
        }:
            raise ValueError("cache usage requires host or provider telemetry")
        return self


class ResearchResourceBudget(BaseModel):
    """Frozen finite limits; exhaustion is a performance finding, never an economic verdict."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    wall_time_ms: int = Field(gt=0)
    provider_calls: int = Field(gt=0)
    retries: int = Field(ge=0)
    llm_calls: int = Field(gt=0)
    input_tokens: int = Field(gt=0)
    output_tokens: int = Field(gt=0)
    peak_memory_bytes: int = Field(gt=0)
    max_concurrency: int = Field(gt=0)
    stage_wall_time_ms: dict[str, int] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_stages(self) -> ResearchResourceBudget:
        if any(not name or value <= 0 for name, value in self.stage_wall_time_ms.items()):
            raise ValueError("resource stage limits require a name and positive milliseconds")
        return self


class ResearchEvaluationContext(BaseModel):
    """Frozen comparison context carried by the existing request trace."""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    budget_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    rubric_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    code_revision: str = Field(min_length=1)
    policy_version: str = Field(min_length=1)
    host_id: str = Field(min_length=1)
    model_id: str = Field(min_length=1)
    variant: str = Field(min_length=1)
    replicate_id: str = Field(default="1", min_length=1)
    evidence_mode: Literal["RECORDED", "LIVE", "FAULT_INJECTION"]


class ResearchRequestTrace(AStockModel):
    schema_version: str = "research-request-trace-v1"
    trace_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    status: ResearchRequestTraceStatus
    source_group: ResearchRequestSourceGroup = ResearchRequestSourceGroup.NORMAL
    cache_mode: ResearchRequestCacheMode = ResearchRequestCacheMode.MIXED
    started_at: AwareDatetime
    answer_ready_at: AwareDatetime
    useful_output: bool
    spans: list[ResearchTraceSpan] = Field(default_factory=list)
    usage: ResearchResourceUsage | None = None
    evaluation: ResearchEvaluationContext | None = None
    resource_budget: ResearchResourceBudget | None = Field(
        default=None, exclude_if=lambda v: v is None,
    )
    measurement_evidence_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    complete_resource_dimensions: tuple[str, ...] = Field(
        default=(), exclude_if=lambda v: not v,
    )
    finding_codes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_trace(self) -> ResearchRequestTrace:
        if self.answer_ready_at < self.started_at:
            raise ValueError("research request cannot be ready before it starts")
        if self.finding_codes != sorted(set(self.finding_codes)):
            raise ValueError("research trace finding codes must be sorted and unique")
        span_ids = [item.span_id for item in self.spans]
        if len(span_ids) != len(set(span_ids)):
            raise ValueError("research trace span ids must be unique")
        for span in self.spans:
            if span.started_at < self.started_at or span.finished_at > self.answer_ready_at:
                raise ValueError("research span must remain inside request wall-clock bounds")
        return self

    @property
    def wall_time_ms(self) -> int:
        return max(0, int((self.answer_ready_at - self.started_at).total_seconds() * 1000))


class ResearchRequestPerformanceSummary(AStockModel):
    schema_version: str = "research-request-performance-summary-v1"
    sample_count: int = Field(ge=0)
    normal_sample_count: int = Field(ge=0)
    failure_sample_count: int = Field(ge=0)
    useful_output_count: int = Field(ge=0)
    p50_wall_time_ms: int | None = Field(default=None, ge=0)
    p75_wall_time_ms: int | None = Field(default=None, ge=0)
    p90_wall_time_ms: int | None = Field(default=None, ge=0)
    p95_wall_time_ms: int | None = Field(default=None, ge=0)
    useful_delivery_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    on_time_rate_45m: float = Field(ge=0, le=1, allow_inf_nan=False)
    # Counts are observed lower bounds when fewer than sample_count requests are complete.
    provider_call_count: int | None = Field(ge=0)
    retry_count: int | None = Field(ge=0)
    provider_count_complete_samples: int = Field(default=0, ge=0)
    retry_count_complete_samples: int = Field(default=0, ge=0)
    cache_hit_count: int = Field(ge=0)
    cache_miss_count: int = Field(ge=0)
    backend_busy_ms: int = Field(ge=0)
    llm_busy_ms: int = Field(ge=0)
    backend_llm_overlap_ms: int = Field(ge=0)
    ready_scheduler_ms: int = Field(ge=0)
    ready_scheduler_idle_ms: int = Field(ge=0)
    avoidable_scheduler_idle_rate: float | None = Field(default=None, ge=0, le=1)
    threshold_p50_ms: int = 2_100_000
    threshold_p75_ms: int = 2_400_000
    threshold_p90_ms: int = 2_700_000
    threshold_pass: bool
    finding_codes: list[str] = Field(default_factory=list)


class AgentTaskObservationRequest(AStockModel):
    schema_version: str = "agent-task-observation-request-v1"
    task_id: str = Field(min_length=1)
    task_status: AgentTaskStatus
    request_id: str | None = Field(default=None, min_length=1, exclude_if=lambda v: v is None)
    model_call_ids: tuple[str, ...] = Field(default=(), exclude_if=lambda v: not v)
    spans: tuple[ResearchTraceSpan, ...] = Field(default=(), exclude_if=lambda v: not v)
    usage: ResearchResourceUsage | None = Field(default=None, exclude_if=lambda v: v is None)
    eligible_skill_ids: list[str] = Field(default_factory=list)
    selected_skill_ids: list[str] = Field(default_factory=list)
    completed_skill_ids: list[str] = Field(default_factory=list)
    expected_skill_ids: list[str] = Field(default_factory=list)
    duration_ms: int = Field(ge=0)
    finding_codes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_observation(self) -> AgentTaskObservationRequest:
        if (self.usage is not None or self.spans) and self.request_id is None:
            raise ValueError("agent resource measurements require their originating request")
        if any(not ref.strip() for ref in self.model_call_ids) or len(
            set(self.model_call_ids)
        ) != len(self.model_call_ids):
            raise ValueError("agent model invocation identities must be distinct and nonempty")
        usage = self.usage
        if usage and usage.source == "MIXED_MEASURED":
            raise ValueError("agent measurement requires its original reporting source")
        if self.model_call_ids and (usage is None or usage.llm_calls != len(self.model_call_ids)):
            raise ValueError("agent invocation identities differ from the reported call count")
        if usage and not self.model_call_ids and (
            usage.llm_calls or usage.input_tokens or usage.output_tokens
        ):
            raise ValueError("model usage requires actual invocation identities")
        if len({s.span_id for s in self.spans}) != len(self.spans):
            raise ValueError("agent observation contains duplicate span identities")
        _validate_skill_lists(self)
        return self


class AgentTaskObservation(AgentTaskObservationRequest):
    schema_version: str = "agent-task-observation-v1"
    observation_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_observation_record(self) -> AgentTaskObservation:
        _validate_skill_lists(self)
        return self


def _validate_skill_lists(observation: AgentTaskObservationRequest) -> None:
    for values in (
        observation.eligible_skill_ids,
        observation.selected_skill_ids,
        observation.completed_skill_ids,
        observation.expected_skill_ids,
        observation.finding_codes,
    ):
        if values != sorted(set(values)):
            raise ValueError("Agent observation lists must be sorted and unique")
    eligible = set(observation.eligible_skill_ids)
    selected = set(observation.selected_skill_ids)
    completed = set(observation.completed_skill_ids)
    if not selected <= eligible:
        raise ValueError("selected Agent Skills must be eligible for the task")
    if not completed <= selected:
        raise ValueError("completed Agent Skills must be selected for the task")


class AgentSkillRoutingSummary(AStockModel):
    skill_id: str = Field(min_length=1)
    eligible_task_count: int = Field(ge=0)
    selected_task_count: int = Field(ge=0)
    completed_task_count: int = Field(ge=0)
    expected_task_count: int = Field(ge=0)
    selection_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    execution_hit_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    labeled_precision: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    labeled_recall: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)


class AgentTaskPerformanceSummary(AStockModel):
    observed_task_count: int = Field(ge=0)
    completed_task_count: int = Field(ge=0)
    needs_info_task_count: int = Field(ge=0)
    failed_task_count: int = Field(ge=0)
    completion_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    mean_duration_ms: int = Field(ge=0)
    p50_duration_ms: int = Field(ge=0)
    p95_duration_ms: int = Field(ge=0)
    research_run_count: int = Field(ge=0)
    research_run_complete_count: int = Field(ge=0)
    research_run_mean_wall_time_ms: int = Field(ge=0)
    research_run_p95_wall_time_ms: int = Field(ge=0)
    research_run_mean_provider_calls: float = Field(ge=0, allow_inf_nan=False)
    research_run_cache_hit_rate: float = Field(ge=0, le=1, allow_inf_nan=False)


class AgentDataAlignmentSummary(AStockModel):
    canonical_manifest_count: int = Field(ge=0)
    dual_source_evaluable_count: int = Field(ge=0)
    dual_source_pass_count: int = Field(ge=0)
    data_alignment_pass_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    mean_timestamp_coverage_ratio: float = Field(ge=0, le=1, allow_inf_nan=False)
    mean_close_relative_p95: float = Field(ge=0, allow_inf_nan=False)
    mean_ohlc_relative_p95: float = Field(ge=0, allow_inf_nan=False)
    mean_volume_relative_p95: float = Field(ge=0, allow_inf_nan=False)
    worst_close_relative_p95: float = Field(ge=0, allow_inf_nan=False)
    current_snapshot_only: bool = True


class AgentObservabilityReport(AStockModel):
    schema_version: str = "agent-observability-report-v1"
    report_id: str = Field(min_length=1)
    lookback_days: int = Field(ge=0)
    task_window_start: str | None = None
    task_window_end: str
    routing_labeled_task_count: int = Field(ge=0)
    routing_micro_precision: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    routing_micro_recall: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    selected_skill_slot_count: int = Field(ge=0)
    completed_skill_slot_count: int = Field(ge=0)
    skill_execution_hit_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    production_skill_usage_event_count: int = Field(ge=0)
    production_skill_useful_event_count: int = Field(ge=0)
    production_skill_useful_hit_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    skill_summaries: list[AgentSkillRoutingSummary]
    task_performance: AgentTaskPerformanceSummary
    data_alignment: AgentDataAlignmentSummary
    finding_codes: list[str] = Field(default_factory=list)
    automatic_skill_modification_allowed: Literal[False] = False


__all__ = [
    "AgentDataAlignmentSummary",
    "AgentObservabilityReport",
    "AgentSkillRoutingSummary",
    "AgentTaskObservation",
    "AgentTaskObservationRequest",
    "AgentTaskPerformanceSummary",
    "ResearchRequestCacheMode",
    "ResearchRequestPerformanceSummary",
    "ResearchRequestSourceGroup",
    "ResearchRequestTrace",
    "ResearchResourceUsage",
    "ResearchResourceBudget",
    "ResearchEvaluationContext",
    "ResearchRequestTraceStatus",
    "ResearchTraceSpan",
    "AgentTaskStatus",
]
