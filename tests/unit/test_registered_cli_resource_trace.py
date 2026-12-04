"""The registered CLI meters its observed output segment on the frozen research clock."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.models import InvestorAnswer, RequestIntent
from astock.investor_orchestration.public_cli import (
    RegisteredExecutionInput,
    register_public_commands,
)
from astock.investor_orchestration.service import InvestorOrchestrationService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.research.observability import AgentObservabilityService
from astock.research.resource_meter import current_resource_meter
from astock.schemas.agent_observability import ResearchRequestTrace
from tests.unit.test_investor_orchestration_guards import request_for


def _case(tmp_path: Path):
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    request = request_for(
        question_time=datetime.now(UTC) - timedelta(minutes=4), account_id=None,
        raw_text="研究8万元的股票配置",
        normalized_intent=RequestIntent.FULL_RESEARCH_RECOMMENDATION,
    )
    service = InvestorOrchestrationService(store)
    service._freeze_investment_expectation(request)
    service._bind_original_request(request)
    source = tmp_path / "input.json"
    payload = RegisteredExecutionInput(request=request, artifacts={})
    source.write_text(payload.model_dump_json(), encoding="utf-8")
    app = typer.Typer()
    register_public_commands(app)
    args = ["execute-registered", str(source), "--database", str(store.path), "--current"]
    return store, request, source, app, args


def _stored(store, request_id):
    with store.connect() as connection:
        row, = connection.execute(
            "SELECT trace_id, object_hash FROM research_request_trace_index WHERE request_id=?",
            (request_id,),
        ).fetchall()
    record = StateStore(store.path).artifact_record(row["trace_id"])
    assert record and record["object_hash"] == row["object_hash"]
    objects = ObjectStore(store.path.parent / "objects" / "sha256")
    data = objects.get_bytes(row["object_hash"])
    return data, ResearchRequestTrace.model_validate_json(data)


def test_registered_output_keeps_frozen_origin_and_replay_keeps_original_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, request, _, app, args = _case(tmp_path)
    coverage = SimpleNamespace(receipt_id="test-verified", coverage_complete=True)
    answer = InvestorAnswer(
        request_id=request.request_id, conclusion="已完成核验。", reasons=(), risks=(),
        actions=(), change_conditions=(), evidence_as_of=request.question_time,
    )

    def execute(*args, **kwargs):
        assert current_resource_meter() is not None
        return SimpleNamespace(coverage=coverage)

    def publish(*args, **kwargs):
        assert current_resource_meter() is not None
        return answer

    monkeypatch.setattr(InvestorOrchestrationService, "execute_current_registered", execute)
    monkeypatch.setattr(InvestorOrchestrationService, "publish_verified", publish)
    runner = CliRunner()
    first = runner.invoke(app, args)
    assert first.exit_code == 0, first.output
    assert InvestorAnswer.model_validate_json(first.stdout) == answer
    archived, trace = _stored(store, request.request_id)
    assert trace.status.value == "COMPLETED" and trace.useful_output
    assert trace.started_at == request.question_time
    assert trace.resource_budget is not None and trace.usage is not None
    assert trace.usage.llm_calls is None and trace.usage.input_tokens is None
    assert "provider_calls" not in trace.complete_resource_dimensions
    assert min(s.started_at for s in trace.spans) > trace.started_at
    stages = {s.stage for s in trace.spans}
    assert {"REGISTERED_INPUTS", "REGISTERED_CAPABILITIES", "PRESENTATION"} <= stages
    second = runner.invoke(app, args)
    assert second.exit_code == 0 and second.stdout == first.stdout
    # Replay-only publishing does not re-register an execution or enroll a new meter.
    monkeypatch.setattr(InvestorOrchestrationService, "publish_verified", lambda *a, **k: answer)
    published = runner.invoke(app, ["publish", coverage.receipt_id, "--database", str(store.path)])
    assert published.exit_code == 0 and published.stdout == first.stdout
    assert _stored(store, request.request_id)[0] == archived

    # Recreate the prior two-transaction crash state in this isolated registry.
    with StateStore(store.path).transaction() as connection:
        removed = connection.execute(
            "DELETE FROM artifact_registry WHERE artifact_id=?", (trace.trace_id,),
        )
        assert removed.rowcount == 1
    recovered = runner.invoke(app, args)
    assert recovered.exit_code == 0 and recovered.stdout == first.stdout
    assert _stored(store, request.request_id)[0] == archived

    # A contradictory existing hash is an integrity failure, not a missing row.
    objects = ObjectStore(store.path.parent / "objects" / "sha256")
    wrong = objects.put_bytes(b"unexpected registered bytes").sha256
    with StateStore(store.path).transaction() as connection:
        connection.execute(
            "UPDATE artifact_registry SET object_hash=? WHERE artifact_id=?",
            (wrong, trace.trace_id),
        )
    rejected = runner.invoke(app, args)
    assert rejected.exit_code == 2 and rejected.stdout == first.stdout
    assert json.loads(rejected.stderr)["status"] == "TRACE_REGISTRATION_FAILED"
    row = StateStore(store.path).artifact_record(trace.trace_id)
    assert row and row["object_hash"] == wrong


def test_native_registered_input_failure_records_failed_segment(tmp_path: Path) -> None:
    store, request, path, app, args = _case(tmp_path)
    path.write_text(RegisteredExecutionInput(
        request=request, artifacts={"UNKNOWN_CAPABILITY": ("source:x",)},
    ).model_dump_json(), encoding="utf-8")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2 and json.loads(result.stdout)["status"] == "UNAVAILABLE"
    _, trace = _stored(store, request.request_id)
    assert trace.status.value == "FAILED" and not trace.useful_output
    assert trace.started_at == request.question_time
    assert "REGISTERED_CAPABILITIES" in {s.stage for s in trace.spans}
    assert "PRESENTATION" not in {s.stage for s in trace.spans}


def test_registry_error_preserves_native_failure_on_stdout_and_reports_trace_error_on_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, request, path, app, args = _case(tmp_path)
    path.write_text(RegisteredExecutionInput(
        request=request, artifacts={"UNKNOWN_CAPABILITY": ("source:x",)},
    ).model_dump_json(), encoding="utf-8")

    def unavailable(*args, **kwargs):
        raise OSError("private diagnostic must stay internal")

    monkeypatch.setattr(AgentObservabilityService, "register_request_trace", unavailable)
    result = CliRunner().invoke(app, [*args, "--diagnostics"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error_class"] == "ValueError"
    assert json.loads(result.stderr)["error_class"] == "OSError"
    assert "private diagnostic" not in result.output
