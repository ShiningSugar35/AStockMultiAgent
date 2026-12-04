"""Per-request measurements at actual execution boundaries; all hooks are optional."""
from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from time import perf_counter_ns, process_time_ns

from astock.providers.http_resilience import observe_transport_attempts
from astock.schemas.agent_observability import (
    ResearchEvaluationContext,
    ResearchRequestCacheMode,
    ResearchRequestSourceGroup,
    ResearchRequestTrace,
    ResearchRequestTraceStatus,
    ResearchResourceBudget,
    ResearchResourceUsage,
    ResearchTraceSpan,
)

_current: ContextVar[RequestResourceMeter | None] = ContextVar("research_meter", default=None)
_leaf: ContextVar[int | None] = ContextVar("research_span_number", default=None)


@dataclass(frozen=True)
class BoundaryCoverage:
    """Positive controls and the experiment's runtime test for uncovered execution paths."""

    evidence_id: str
    transport: bool
    model: bool
    closed_scope: Callable[[], bool]


def calibrate_boundaries(
    control: Callable[[], None], *, evidence_id: str, closed_scope: Callable[[], bool],
) -> BoundaryCoverage:
    """Exercise real instrumented adapters against controlled responses outside the request."""
    if not evidence_id.strip():
        raise ValueError("boundary controls require a durable evidence reference")
    probe = RequestResourceMeter()
    with probe.bind(), research_span("boundary control", stage="CONTROL"):
        control()
    return BoundaryCoverage(
        evidence_id, probe._attempts > 0 and probe._retry_attempts > 0,
        probe._model_calls > 0 and not probe._missing_input and not probe._missing_output,
        closed_scope,
    )


class RequestResourceMeter:
    def __init__(self, *, coverage: BoundaryCoverage | None = None) -> None:
        self.started_at = datetime.now(UTC)
        self._clock = perf_counter_ns()
        self._cpu = process_time_ns()
        self._lock = Lock()
        self._coverage = coverage
        self._spans: list[ResearchTraceSpan] = []
        self._counts: dict[int, list[int]] = {}
        self._span_counts: dict[int, dict[str, int]] = {}
        self._active_spans = self._active_workers = self._peak_workers = 0
        self._attempts = self._retry_attempts = self._model_calls = 0
        self._missing_retry = self._missing_input = self._missing_output = False
        self._input_tokens = self._output_tokens = 0
        self._orphan_transport = False

    def _now(self) -> datetime:
        return self.started_at + timedelta(microseconds=(perf_counter_ns() - self._clock) // 1000)

    @contextmanager
    def bind(self) -> Iterator[RequestResourceMeter]:
        active = _current.set(self)
        leaf = _leaf.set(None)
        try:
            with observe_transport_attempts(self._transport):
                yield self
        finally:
            _leaf.reset(leaf)
            _current.reset(active)

    @contextmanager
    def worker(self) -> Iterator[None]:
        """Use once per dispatched business work item, including work in copied contexts."""
        with self._lock:
            self._active_workers += 1
            self._peak_workers = max(self._peak_workers, self._active_workers)
        try:
            yield
        finally:
            with self._lock:
                self._active_workers -= 1

    @contextmanager
    def _span(
        self, name: str, stage: str, category: str,
        candidate_id: str | None, wait_reason: str | None,
    ) -> Iterator[None]:
        with self._lock:
            number = len(self._counts) + 1
            self._counts[number] = [0, 0, 0]
            self._active_spans += 1
        parent = _leaf.get()
        token = _leaf.set(number)
        start = self._now()
        try:
            yield
        finally:
            finish = self._now()
            _leaf.reset(token)
            with self._lock:
                counts = self._span_counts.pop(number, {})
                self._spans.append(ResearchTraceSpan(
                    span_id=str(number), parent_span_id=str(parent) if parent else None,
                    name=name, stage=stage, category=category,
                    candidate_id=candidate_id, wait_reason=wait_reason, started_at=start,
                    finished_at=finish, created_at=start,
                    input_count=counts.get("input_count"),
                    output_count=counts.get("output_count"),
                    parsed_objects=counts.get("parsed_objects"),
                    parsed_pages=counts.get("parsed_pages"),
                ))
                self._active_spans -= 1

    def _record_span_counts(self, counts: dict[str, int]) -> None:
        if any(type(n) is not int or n < 0 for n in counts.values()):
            raise ValueError("span counts require non-negative observed integers")
        number = _leaf.get()
        if number is None:
            raise ValueError("span counts require an active measurement span")
        with self._lock:
            self._span_counts.setdefault(number, {}).update(counts)

    def _transport(self, retry: bool | None) -> None:
        with self._lock:
            self._attempts += 1
            self._retry_attempts += int(retry is True)
            self._missing_retry |= retry is None
            number = _leaf.get()
            if number is None:
                self._orphan_transport = True
                now = self._now()
                number = len(self._counts) + 1
                self._counts[number] = [0, 0, 0]
                self._spans.append(ResearchTraceSpan(
                    span_id=str(number), name="unattributed transport", category="NETWORK",
                    started_at=now, finished_at=now, created_at=now,
                ))
            row = self._counts[number]
            row[0] += 1
            row[1] += int(retry is True)
            row[2] += int(retry is not None)

    def _model(self, input_tokens: int | None, output_tokens: int | None) -> None:
        if any(n is not None and (type(n) is not int or n < 0)
               for n in (input_tokens, output_tokens)):
            raise ValueError("model usage requires non-negative provider token counts")
        with self._lock:
            self._model_calls += 1
            self._missing_input |= input_tokens is None
            self._missing_output |= output_tokens is None
            self._input_tokens += input_tokens or 0
            self._output_tokens += output_tokens or 0

    def finish(
        self, *, request_id: str, status: ResearchRequestTraceStatus, useful_output: bool,
        resource_budget: ResearchResourceBudget | None = None,
        started_at: datetime | None = None,
        cache_mode: ResearchRequestCacheMode = ResearchRequestCacheMode.MIXED,
        source_group: ResearchRequestSourceGroup = ResearchRequestSourceGroup.NORMAL,
        evaluation: ResearchEvaluationContext | None = None,
        complete_stages: tuple[str, ...] = (), workers_complete: bool = False,
        peak_memory_bytes: int | None = None, memory_complete: bool = False,
    ) -> ResearchRequestTrace:
        """Call after joined work ends. Earlier request origins keep pre-enrollment gaps visible."""
        end = self._now()
        origin = started_at or self.started_at
        if origin > self.started_at:
            raise ValueError("request origin cannot follow meter enrollment")
        covered = origin == self.started_at
        proof = self._coverage
        closed = bool(covered and proof and proof.closed_scope())
        transport_complete = bool(
            closed and proof and proof.transport and not self._orphan_transport
        )
        model_complete = bool(closed and proof and proof.model)
        with self._lock:
            if self._active_spans or self._active_workers:
                raise ValueError("cannot freeze resource measurements while request work is active")
            spans = self._transport_spans(transport_complete)
            complete = {f"stage:{s}" for s in complete_stages
                        if covered and any(item.stage == s for item in spans)}
            if transport_complete and spans:
                complete.add("provider_calls")
                if not self._missing_retry:
                    complete.add("retries")
            if model_complete:
                complete.add("llm_calls")
                if not self._missing_input:
                    complete.add("input_tokens")
                if not self._missing_output:
                    complete.add("output_tokens")
            if covered and workers_complete and self._peak_workers:
                complete.add("max_concurrency")
            if covered and memory_complete and peak_memory_bytes is not None:
                complete.add("peak_memory_bytes")
            model_observed = self._model_calls > 0 or model_complete
            usage = ResearchResourceUsage(
                source="LOCAL_MEASURED", cpu_seconds=(process_time_ns() - self._cpu) / 1e9,
                peak_memory_bytes=peak_memory_bytes, max_concurrency=self._peak_workers or None,
                llm_calls=self._model_calls if model_observed else None,
                input_tokens=(self._input_tokens
                              if model_observed and not self._missing_input else None),
                output_tokens=(self._output_tokens
                               if model_observed and not self._missing_output else None),
            )
        return ResearchRequestTrace(
            trace_id="AUTO", request_id=request_id, started_at=origin, answer_ready_at=end,
            status=status, cache_mode=cache_mode, source_group=source_group,
            useful_output=useful_output,
            spans=spans, usage=usage, resource_budget=resource_budget, evaluation=evaluation,
            complete_resource_dimensions=tuple(sorted(complete)), created_at=end,
            measurement_evidence_ids=(proof.evidence_id,) if proof and closed else (),
        )

    def span_checkpoint(self) -> int:
        with self._lock:
            return len(self._counts)

    def timings_since(self, checkpoint: int) -> list[dict[str, object]]:
        """Completed sections started since the checkpoint, including exclusive wall time."""
        with self._lock:
            spans = self._transport_spans(False)
        return [
            {"span_id": s.span_id, "parent_span_id": s.parent_span_id, "name": s.name,
             "stage": s.stage, "category": s.category, "wait_reason": s.wait_reason,
             "started_at": s.started_at.isoformat(), "finished_at": s.finished_at.isoformat(),
             "duration_ms": s.duration_ms, "exclusive_wall_ms": s.exclusive_wall_ms}
            for s in spans if int(s.span_id) > checkpoint
        ]

    def _transport_spans(self, complete: bool) -> list[ResearchTraceSpan]:
        children: dict[str, list[tuple[datetime, datetime]]] = defaultdict(list)
        for item in self._spans:
            if item.parent_span_id:
                children[item.parent_span_id].append((item.started_at, item.finished_at))
        result = []
        for item in sorted(self._spans, key=lambda s: int(s.span_id)):
            attempts, retries, classified = self._counts[int(item.span_id)]
            result.append(item.model_copy(update={
                "exclusive_wall_ms": _exclusive_ms(item, children[item.span_id]),
                "provider_calls": attempts if attempts or complete else None,
                "retries": retries if classified or (complete and not attempts) else None,
            }))
        return result


def _exclusive_ms(span: ResearchTraceSpan, intervals: list[tuple[datetime, datetime]]) -> int:
    covered = timedelta(0)
    cursor = span.started_at
    for start, end in sorted(intervals):
        left, right = max(cursor, start), min(end, span.finished_at)
        if left < right:
            covered += right - left
            cursor = right
    return int((span.finished_at - span.started_at - covered).total_seconds() * 1000)


def process_peak_rss_bytes() -> int | None:
    """OS lifetime high-water mark for this process. Child and host memory are outside its scope."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class ProcessMemoryCounters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        get_process = ctypes.windll.kernel32.GetCurrentProcess
        get_process.restype = wintypes.HANDLE
        get_memory = ctypes.windll.psapi.GetProcessMemoryInfo
        get_memory.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD,
        )
        counters = ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(counters)
        if get_memory(get_process(), ctypes.byref(counters), counters.cb):
            return int(counters.PeakWorkingSetSize)
        return None
    if sys.platform in {"linux", "darwin"}:
        import resource

        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(value) if sys.platform == "darwin" else int(value) * 1024
    return None


def current_resource_meter() -> RequestResourceMeter | None:
    return _current.get()


@contextmanager
def research_span(
    name: str, *, stage: str, category: str = "BACKEND",
    candidate_id: str | None = None, wait_reason: str | None = None,
) -> Iterator[None]:
    meter = _current.get()
    if meter is None:
        yield
        return
    with meter._span(name, stage, category, candidate_id, wait_reason):
        yield


@contextmanager
def research_worker() -> Iterator[None]:
    """Count one running business work item, not its coordinating thread."""
    meter = _current.get()
    if meter is None:
        yield
    else:
        with meter.worker():
            yield


def record_span_counts(
    *, input_count: int | None = None, output_count: int | None = None,
    parsed_objects: int | None = None, parsed_pages: int | None = None,
) -> None:
    """Attach only directly observed counts to the active span; unknown stays absent."""
    meter = _current.get()
    if meter is not None:
        counts = {
            key: value for key, value in {
                "input_count": input_count, "output_count": output_count,
                "parsed_objects": parsed_objects, "parsed_pages": parsed_pages,
            }.items() if value is not None
        }
        meter._record_span_counts(counts)


def record_transport_attempt(*, retry: bool | None) -> None:
    """One actual dispatch, tagged True only when retrying a previous failed attempt."""
    meter = _current.get()
    if meter is not None:
        meter._transport(retry)


def record_model_call(*, input_tokens: int | None, output_tokens: int | None) -> None:
    """One actual business model dispatch; missing billed usage stays unknown."""
    meter = _current.get()
    if meter is not None:
        meter._model(input_tokens, output_tokens)
