"""Public CLI paths over verified read-only execution and reproducible answers.

The input file references existing canonical artifacts. It is not permission to
fetch arbitrary URLs, run model code, change an account, or execute a trade.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from pydantic import Field

from astock.core.errors import StorageError
from astock.investor_orchestration.models import (
    CapabilityCoverageReceipt,
    InvestorAnswer,
    InvestorRequestEnvelope,
    RequestIntent,
    StrictModel,
)
from astock.investor_orchestration.service import InvestorOrchestrationService
from astock.investor_orchestration.store import InvestorOrchestrationStore, default_state_path

if TYPE_CHECKING:
    from astock.research.resource_meter import RequestResourceMeter
    from astock.schemas.agent_observability import ResearchRequestTraceStatus


class RegisteredExecutionInput(StrictModel):
    request: InvestorRequestEnvelope
    artifacts: dict[str, tuple[str, ...]] = Field(max_length=64)
    observation_ids: tuple[str, ...] = Field(default=(), max_length=128)


def _existing_service(database: Path | None) -> InvestorOrchestrationService:
    path = database or default_state_path()
    if not path.is_file():
        raise ValueError("initialized canonical state is required")
    return InvestorOrchestrationService(InvestorOrchestrationStore(path))


def _unavailable(exc: Exception, *, diagnostics: bool) -> None:
    result = {
        "status": "UNAVAILABLE",
        "message": "该请求的核验结果暂不可用，不能据此发布投资判断。",
    }
    if diagnostics:
        result["error_class"] = type(exc).__name__
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


def _read_registered(path: Path) -> RegisteredExecutionInput:
    if path.stat().st_size > 2_000_000:
        raise ValueError("registered execution input exceeds its bounded payload size")
    payload = RegisteredExecutionInput.model_validate_json(path.read_bytes())
    if sum(len(ids) for ids in payload.artifacts.values()) > 1000:
        raise ValueError("registered execution input exceeds its artifact budget")
    if payload.observation_ids and payload.request.normalized_intent is not (
        RequestIntent.FULL_RESEARCH_RECOMMENDATION
    ):
        raise ValueError("research observations require a full research request")
    return payload


def _emit_registered(
    answer: InvestorAnswer, coverage: CapabilityCoverageReceipt, diagnostics: bool,
) -> None:
    visible = answer.model_dump_json(indent=2)
    if diagnostics:
        visible = json.dumps(
            {
                "request_id": answer.request_id,
                "coverage_receipt_id": coverage.receipt_id,
                "coverage_complete": coverage.coverage_complete,
                "required_capability_coverage": coverage.required_capability_coverage,
                "answer": answer.model_dump(mode="json"),
            },
            ensure_ascii=False, indent=2,
        )
    decoded = json.loads(visible)
    if InvestorAnswer.model_validate(decoded["answer"] if diagnostics else decoded) != answer:
        raise ValueError("serialized registered answer differs from the verified answer")
    typer.echo(visible)


def _run_registered(
    service: InvestorOrchestrationService, payload: RegisteredExecutionInput,
    current: bool, diagnostics: bool,
) -> bool:
    from astock.research.resource_meter import research_span

    with research_span("verify registered capabilities", stage="REGISTERED_CAPABILITIES"):
        if current:
            coverage = service.execute_current_registered(
                payload.request, artifacts=payload.artifacts,
            ).coverage
        else:
            _, _, coverage = service.execute_registered(
                payload.request, artifacts=payload.artifacts,
            )
    with research_span("verified public answer and CLI output", stage="PRESENTATION"):
        answer = service.publish_verified(coverage_receipt_id=coverage.receipt_id)
        _emit_registered(answer, coverage, diagnostics)
    return answer.degraded


def _record_terminal(
    service: InvestorOrchestrationService, payload: RegisteredExecutionInput,
    meter: RequestResourceMeter, status: ResearchRequestTraceStatus,
) -> None:
    from astock.core.object_store import ObjectStore
    from astock.core.state import StateStore
    from astock.investor_orchestration.utils import content_hash
    from astock.research.observability import AgentObservabilityService
    from astock.research.resource_meter import process_peak_rss_bytes
    from astock.schemas.agent_observability import ResearchRequestTrace, ResearchRequestTraceStatus
    from astock.schemas.full_research import FullResearchRequestContract
    from astock.settings import ProjectPaths

    state = StateStore(service.store.path)
    runtime = state.path.parent
    objects = ObjectStore(runtime / "objects" / "sha256", state=state)
    identity = content_hash(payload.request.request_id)
    envelope = state.artifact_record(f"InvestorRequestEnvelope:{identity}")
    if envelope is None or envelope["type"] != "InvestorRequestEnvelope" or (
        InvestorRequestEnvelope.model_validate_json(objects.get_bytes(envelope["object_hash"]))
        != payload.request
    ):
        raise ValueError("terminal measurement requires the matching registered mandate")
    record = state.artifact_record(f"FullResearchRequestContract:{identity}")
    if record is None or record["type"] != "FullResearchRequestContract":
        raise ValueError("registered request has no frozen full research contract")
    contract = FullResearchRequestContract.model_validate_json(
        objects.get_bytes(record["object_hash"])
    )
    if contract.request_id != payload.request.request_id:
        raise ValueError("resource contract belongs to another research request")
    request_id = contract.resource_request_id or contract.request_id
    observer = AgentObservabilityService(
        state, objects, project_root=ProjectPaths.discover().root,
        manifest_root=runtime / "manifests",
    )
    with service.store.connect() as con:
        previous = con.execute(
            "SELECT trace_id,object_hash FROM research_request_trace_index WHERE request_id=?",
            (request_id,),
        ).fetchone()
    if previous is not None:
        registered = state.artifact_record(previous["trace_id"])
        # Older writers could commit the trace index before the artifact registration.
        # The observer can recover an absent row from the original authenticated object.
        if registered is not None and (
            registered["type"] != "ResearchRequestTrace"
            or registered["object_hash"] != previous["object_hash"]
        ):
            raise ValueError("existing terminal trace differs from the canonical registry")
        trace = ResearchRequestTrace.model_validate_json(objects.get_bytes(previous["object_hash"]))
        if trace.trace_id != previous["trace_id"] or trace.request_id != request_id:
            raise ValueError("existing terminal trace belongs to another request")
    else:
        # Resource enrollment starts at this CLI, after the original investor request.
        # Earlier research, external deliveries and unmetered host usage remain unverified.
        trace = meter.finish(
            request_id=request_id, status=status,
            useful_output=status is ResearchRequestTraceStatus.COMPLETED,
            started_at=contract.resource_started_at or payload.request.question_time,
            resource_budget=contract.resource_budget, peak_memory_bytes=process_peak_rss_bytes(),
        )
    observer.register_request_trace(trace, observation_ids=payload.observation_ids)


def _trace_error(exc: Exception, diagnostics: bool) -> None:
    error = {"status": "TRACE_REGISTRATION_FAILED", "message": "请求的终局资源观测登记失败。"}
    if diagnostics:
        error["error_class"] = type(exc).__name__
    typer.echo(json.dumps(error, ensure_ascii=False), err=True)


def _execute_to_output(
    path: Path, database: Path | None, current: bool, diagnostics: bool,
) -> bool:
    from astock.research.resource_meter import RequestResourceMeter, research_span
    from astock.schemas.agent_observability import ResearchRequestTraceStatus

    meter = RequestResourceMeter()
    with meter.bind(), research_span("read registered execution input", stage="REGISTERED_INPUTS"):
        payload = _read_registered(path)
        service = _existing_service(database)
    research = payload.request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION
    try:
        with meter.bind(), meter.worker():
            degraded = _run_registered(service, payload, current, diagnostics)
    except Exception as business_error:
        if research:
            try:
                _record_terminal(service, payload, meter, ResearchRequestTraceStatus.FAILED)
            except Exception as trace_error:
                _trace_error(trace_error, diagnostics)
                raise business_error from trace_error
        raise
    if research:
        status = (
            ResearchRequestTraceStatus.PARTIAL if degraded else ResearchRequestTraceStatus.COMPLETED
        )
        try:
            _record_terminal(service, payload, meter, status)
        except Exception as trace_error:
            # The verified answer has already been emitted. Keep its public JSON intact.
            _trace_error(trace_error, diagnostics)
            raise typer.Exit(code=2) from trace_error
    return degraded


def register_public_commands(app: typer.Typer) -> None:
    @app.command("publish")
    def publish(
        coverage_receipt_id: Annotated[str, typer.Argument()],
        database: Annotated[Path | None, typer.Option()] = None,
        diagnostics: Annotated[
            bool, typer.Option(help="Only reveal allowlisted error diagnostics.")
        ] = False,
    ) -> None:
        """Reproduce an investor answer from its verified receipt, without re-execution."""
        diagnostic: dict[str, Any] = {}
        try:
            answer = _existing_service(database).publish_verified(
                coverage_receipt_id=coverage_receipt_id, diagnostics=diagnostic
            )
        except (ValueError, OSError, sqlite3.DatabaseError, StorageError) as exc:
            _unavailable(exc, diagnostics=diagnostics)
            raise typer.Exit(code=2) from None
        if diagnostics:
            typer.echo(json.dumps(
                {"answer": answer.model_dump(mode="json"), "diagnostic": diagnostic},
                ensure_ascii=False, indent=2,
            ))
        else:
            typer.echo(answer.model_dump_json(indent=2))
        if answer.degraded:
            raise typer.Exit(code=2)

    @app.command("execute-registered")
    def execute_registered(
        input_file: Annotated[Path, typer.Argument(exists=True, file_okay=True, dir_okay=False)],
        database: Annotated[Path | None, typer.Option()] = None,
        current: Annotated[
            bool, typer.Option(help="Freeze CURRENT evidence after acquisition completed.")
        ] = False,
        diagnostics: Annotated[
            bool, typer.Option(help="Include allowlisted request and coverage identities.")
        ] = False,
    ) -> None:
        """Validate registered read-only inputs and publish only a reproducible answer."""
        try:
            degraded = _execute_to_output(input_file, database, current, diagnostics)
        except (ValueError, OSError, sqlite3.DatabaseError, StorageError) as exc:
            _unavailable(exc, diagnostics=diagnostics)
            raise typer.Exit(code=2) from exc
        if degraded:
            raise typer.Exit(code=2)
