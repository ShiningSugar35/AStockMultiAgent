"""Frozen, paired transport checks on the actual chat team, reviewer and continuation."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import typer
from pydantic import ValidationError

from astock.evidence.repository import EvidenceRepository
from astock.research.debate_evaluation import load_quality_policy
from astock.research.role_context import evidence_window, parse_role_submission
from astock.research.sla_runtime import CurrentResearchSlaService
from astock.research.team_cli import _submit
from astock.schemas.agent_observability import ResearchResourceUsage
from astock.schemas.research_sla import ResearchSchedulerTaskStatus
from astock.schemas.research_team import (
    MarketContextPack,
    ResearchRoleOutput,
    ResearchRoleResult,
    ResearchTeamTaskState,
)
from tests.unit.test_current_research_continuation import _request
from tests.unit.test_current_research_continuation import _service as continuation_service
from tests.unit.test_debate_evaluation import _registered_case_team
from tests.unit.test_research_team import (
    NOW,
    _register_acquisition_report,
    _register_output,
    _register_typed_component,
    _service,
    _typed_role_evidence,
)


def test_frozen_role_material_and_measured_host_retrieval(tmp_path: Path) -> None:
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW, cpu_count=2, memory_gib=8)
    ids = sorted(
        _typed_role_evidence(state, objects, suffix=s)
        for s in ("support-margin-rises", "refute-cash-flow-falls")
    )
    _register_output(state, objects, "frozen-intent")
    role_output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id="cio-intent", output_contract="ResearchIntent",
        member_artifact_ids=["frozen-intent"], evidence_ids=ids,
        summary="Margin improves while cash conversion falls.", created_at=NOW,
    )
    receipt = team.register_role_output(role_output)
    team.register_role_result(ResearchRoleResult(
        plan_id=plan.plan_id, task_id="cio-intent", state=ResearchTeamTaskState.COMPLETE,
        independent_context_id="cio-session", output_artifact_ids=[str(receipt["artifact_id"])],
        evidence_ids=ids, created_at=NOW,
    ))

    # Count successful host-facing reads on the same immutable material in each path.
    calls: list[str] = []

    def read(call, *args):
        calls.append(call.__name__)
        return call(*args)

    baseline = ResearchRoleOutput.model_validate_json(
        read(objects.get_bytes, str(receipt["object_hash"]))
    )
    originals = {}
    for key in baseline.evidence_ids:
        evidence = read(EvidenceRepository(state).get_evidence, key)
        assert evidence is not None
        originals[key] = read(objects.get_bytes, evidence.excerpt_object_sha256).decode()
    baseline_calls = len(calls)
    calls.clear()
    context = read(team.task_context, plan.plan_id, "macro-regime")
    assert (baseline_calls, len(calls)) == (5, 1)
    assert context["task"]["predecessors"][0]["outputs"][0]["summary"]["segments"][0][
        "excerpt"
    ] == baseline.summary
    assert {
        item["evidence_id"]: item["segments"][0]["excerpt"]
        for item in context["evidence"]["items"]
    } == originals
    assert context["evidence"]["total_evidence"] == 2
    assert all(item["locator"]["page_number"] == 1 for item in context["evidence"]["items"])
    assert context["stable_method"]["member_model"] == "MacroResearchOutcome"
    expanded = team.task_context(plan.plan_id, "macro-regime", include_method=True)
    assert expanded["stable_method"]["member_schema"]["title"] == "MacroResearchOutcome"
    member_view = team.task_context(
        plan.plan_id, "macro-regime", member_artifact_id="frozen-intent",
    )
    assert json.loads(member_view["segments"][0]["excerpt"])["artifact_id"] == "frozen-intent"
    evidence_view = team.task_context(plan.plan_id, "macro-regime", evidence_id=ids[0])
    assert "stable_method" not in evidence_view
    original = originals[ids[0]]
    needle = original[len(original) // 2:][:5]
    located = team.task_context(
        plan.plan_id, "macro-regime", evidence_id=ids[0], literal_query=needle,
    )["evidence"]["items"][0]
    start = original.index(needle)
    assert located["match_start"] == start
    assert located["match_end"] == start + len(needle)
    assert located["object_hash"] == evidence_view["evidence"]["items"][0]["object_hash"]
    with pytest.raises(ValueError, match="bound evidence"):
        team.task_context(plan.plan_id, "macro-regime", literal_query=needle)
    with pytest.raises(ValueError, match="outside this task"):
        team.task_context(plan.plan_id, "bear-case", evidence_id=ids[0], literal_query=needle)
    repeated = team.task_context(plan.plan_id, "macro-regime")
    assert context["stable_method"] == repeated["stable_method"]
    status = team.status(plan.plan_id)
    actions = status["role_contexts"]
    assert isinstance(actions, list)
    assert {"command": "research-team-task-context", "plan_id": plan.plan_id,
            "task_id": "macro-regime"} in actions
    with pytest.raises(ValueError, match="outside this task"):
        team.task_context(plan.plan_id, "bear-case", evidence_id=ids[0])

    # The original validator requires one host correction for a fenced submission.
    # The repaired path uses the identical bytes inside the fence and no external retry.
    text = role_output.model_dump_json()
    fenced = "```json\n" + text + "\n```"
    with pytest.raises(ValidationError):
        ResearchRoleOutput.model_validate_json(fenced)
    old = team.register_role_output(ResearchRoleOutput.model_validate_json(text))
    path = tmp_path / "submission.json"
    path.write_text(fenced, encoding="utf-8")
    recorded = []
    _submit(path, ResearchRoleOutput, team.register_role_output, recorded.append)
    assert recorded == [{**old, "format_repairs": ["OUTER_JSON_FENCE"]}]
    assert old["object_hash"] == receipt["object_hash"]

    # Loss of one registered excerpt cannot hide the other side of the case.
    vanished = EvidenceRepository(state).get_evidence(ids[0])
    assert vanished is not None
    objects.path_for(vanished.excerpt_object_sha256).unlink()
    damaged = team.task_context(plan.plan_id, "macro-regime")["evidence"]
    assert damaged["available_on_page"] == 1
    assert [item["status"] for item in damaged["items"]] == ["EXCERPT_UNAVAILABLE", "AVAILABLE"]


def test_many_summaries_and_members_are_bounded_and_seekable(tmp_path, monkeypatch):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW, cpu_count=2, memory_gib=8)
    policy = load_quality_policy(team.project_root / "configs/research_quality.yaml")
    size = policy.context_page_size
    member_ids = [f"member-{i:03d}" for i in range(size + 3)]
    for key in member_ids:
        _register_output(state, objects, key)
    records = {}
    for i in range(size + 1):
        result = team.register_role_output(ResearchRoleOutput(
            plan_id=plan.plan_id, task_id="cio-intent", output_contract="ResearchIntent",
            member_artifact_ids=member_ids, summary=f"summary {i}", created_at=NOW,
        ))
        records[result["artifact_id"]] = result["object_hash"]
    team.register_role_result(ResearchRoleResult(
        plan_id=plan.plan_id, task_id="cio-intent", state=ResearchTeamTaskState.COMPLETE,
        independent_context_id="frozen", output_artifact_ids=sorted(records), created_at=NOW,
    ))
    seen = []
    get_bytes = objects.get_bytes
    def read(key):
        seen.append(key)
        return get_bytes(key)
    monkeypatch.setattr(objects, "get_bytes", read)
    view = team.task_context(plan.plan_id, "macro-regime")["task"]
    shown = view["predecessors"][0]["outputs"]
    assert view["output_count"] == size + 1 and view["next_output_page"] == 1
    assert len(shown) == size
    assert len(set(seen) & set(records.values())) == len(shown)
    assert all(row["member_count"] == size + 3 and row["next_member_page"] == 1 for row in shown)
    last = team.task_context(plan.plan_id, "macro-regime", output_page=1)["task"]
    assert last["next_output_page"] is None
    last_ids = [out["artifact_id"] for out in last["predecessors"][0]["outputs"]]
    assert last_ids == [sorted(records)[-1]]
    target = sorted(records)[-1]
    seen.clear()
    page = team.task_context(plan.plan_id, "macro-regime", output_artifact_id=target, member_page=1)
    selected = page["task"]["predecessors"][0]["outputs"][0]
    assert selected["artifact_id"] == target
    assert member_ids[0] not in selected["member_artifact_ids"]
    assert set(seen) & set(records.values()) == {records[target]}
    assert team.task_context(
        plan.plan_id, "macro-regime", output_artifact_id=target, member_artifact_id=member_ids[-1],
    )["artifact_id"] == member_ids[-1]


def test_literal_lookup_replays_overlapping_matches_and_falls_back_to_offset() -> None:
    raw = "附注：金额（万元）" + "无" * 100 + "未达标 abaaba" + "无" * 100
    window = evidence_window(raw, 12, literal_query="aa")
    assert window["match_start"] == raw.index("aa")
    span, = window["segments"]
    assert span["excerpt"] == raw[span["start"]:span["end"]]
    assert len(span["excerpt"]) <= 12
    first = evidence_window("aaaa", 3, literal_query="aa")
    second = evidence_window("aaaa", 3, first["next_match_offset"], literal_query="aa")
    assert (first["match_start"], second["match_start"]) == (0, 1)
    missing = evidence_window(raw, 12, 5, literal_query=".*")
    assert missing["match_start"] is None
    assert missing["segments"] == evidence_window(raw, 12, 5)["segments"]


def test_long_source_exposes_polarity_and_replays_every_character() -> None:
    raw = "SUPPORT " + "长表行\n" * 8000 + " TAIL COUNTEREVIDENCE"
    view = evidence_window(raw, 80)
    assert view["truncated"] and view["segments"][0]["excerpt"].startswith("SUPPORT ")
    assert view["segments"][1]["excerpt"].endswith("TAIL COUNTEREVIDENCE")
    expanded = [evidence_window(raw, 80, position) for position in range(0, len(raw), 80)]
    assert "".join(page["segments"][0]["excerpt"] for page in expanded) == raw
    with pytest.raises(ValueError, match="outside"):
        evidence_window(raw, 80, len(raw) + 1)


def test_domain_identity_missing_evidence_and_invalid_number_stay_failed(tmp_path: Path) -> None:
    team, state, objects = _service(tmp_path)
    report, _ = _register_acquisition_report(state, objects, ready=True)
    plan = team.create_company_plan(company_id="600000", acquisition_report_artifact_id=report)
    member = MarketContextPack(
        company_id="000001", as_of=NOW, current_close=Decimal("12.5"),
        daily_release_artifact_id="daily", daily_release_object_hash="b" * 64,
        market_anchor_artifact_id="anchor", market_anchor_object_hash="c" * 64,
    )
    _register_typed_component(state, objects, artifact_id="foreign", component=member)
    output = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id="company-market-context", output_contract="MarketContextPack",
        member_artifact_ids=["foreign"], summary="Recorded close.",
        readiness_check_results={"MARKET_PRICE_ANCHOR": False},
    )
    path = tmp_path / "framed.json"
    path.write_text("```json\n" + output.model_dump_json() + "\n```", encoding="utf-8")
    failures: list[dict[str, Any]] = []
    with pytest.raises(typer.Exit):
        _submit(path, ResearchRoleOutput, team.register_role_output, failures.append)
    assert failures[0]["issues"][0]["location"] == ["member_artifact_ids.company_id"]
    raw = member.model_dump(mode="json")
    raw["current_close"] = "-12.5"
    with pytest.raises(ValidationError) as failure:
        parse_role_submission("```json\n" + json.dumps(raw) + "\n```", MarketContextPack)
    assert failure.value.errors()[0]["loc"] == ("current_close",)
    _register_output(state, objects, "intent")
    missing = ResearchRoleOutput(
        plan_id=plan.plan_id, task_id="company-intent", output_contract="CompanyResearchIntent",
        member_artifact_ids=["intent"], evidence_ids=["missing"], summary="Original.",
    )
    with pytest.raises(ValueError, match="unknown Evidence"):
        team.register_role_output(missing)
    assert not state.recent_artifact_records("ResearchRoleOutput")


def test_rubric_conflict_unknown_na_and_late_callback(tmp_path: Path) -> None:
    team = _registered_case_team(tmp_path)
    preview = team.status("plan")["reviewer_input"]
    assert isinstance(preview, dict)
    preview_id = preview["artifact_id"]
    assert isinstance(preview_id, str) and team.state.artifact_record(preview_id) is None
    job = team.run_dispute_reviewer("plan")
    frozen = job["input"]
    assert team.state.artifact_record(preview_id) is not None
    hashes = frozen["input_hashes"]
    assert len(hashes) >= 2
    args = {"operation_id": job["operation_id"], "input_hash": job["input_hash"]}
    findings = [
        {"kind": "FACT", "outcome": "CONFLICTED", "reason": "sources diverge",
         "source_hashes": hashes[:2]},
        {"kind": "CALCULATION", "outcome": "YES", "reason": "recomputed", "source_hashes": hashes},
        {"kind": "INFERENCE", "outcome": "UNKNOWN", "reason": "premise missing"},
        {"kind": "OPINION", "outcome": "NOT_APPLICABLE", "reason": "no opinion here"},
    ]
    response = {"schema_version": "role-review-v1", "findings": findings}
    for invalid in ('{"schema_version":"role-review-v1",', json.dumps({"findings": findings}),
                    '```json\n{"findings": []}\n```'):
        with pytest.raises(ValueError):
            team.complete_dispute_reviewer(frozen["artifact_id"], **args, response=invalid)
    foreign = {**response, "findings": [{**findings[0], "source_hashes": ["x", "y"]}]}
    with pytest.raises(ValueError, match="OUTSIDE_FROZEN_INPUT"):
        team.complete_dispute_reviewer(frozen["artifact_id"], **args, response=json.dumps(foreign))
    result = team.complete_dispute_reviewer(
        frozen["artifact_id"], **args, response=json.dumps(response),
    )
    assert result["status"] == "COMPLETE" and not result["publication_authority"]
    assert result == team.complete_dispute_reviewer(
        frozen["artifact_id"], **args, response=json.dumps(response),
    )


@pytest.mark.parametrize("response", [
    '[复核意见] "schema_version" 是格式字段，现有证据仍不足。',
    "[1](https://example.org) 该来源与冻结的反证冲突。",
    "[1] The frozen sources disagree.",
    "[1, 2] 两处来源相互矛盾。",
    "```text\nCash flow deteriorated.\n```",
    '```python\n{"metric": cash_flow}\n```',
])
def test_reviewer_accepts_prose_on_same_reservation_after_invalid_typed_callback(
    tmp_path: Path, response: str,
) -> None:
    team = _registered_case_team(tmp_path)
    job = team.run_dispute_reviewer("plan")
    artifact_id = job["input"]["artifact_id"]
    args = {"operation_id": job["operation_id"], "input_hash": job["input_hash"]}
    for invalid in (
        '[{"findings": []}]', '[{"findings": []}] trailing text', '[{"findings":', '[1, 2]',
        '```json\nnot JSON\n```', '```json {"findings": []}```',
    ):
        with pytest.raises(ValidationError):
            team.complete_dispute_reviewer(artifact_id, **args, response=invalid)
    receipt = team.complete_dispute_reviewer(artifact_id, **args, response=response)
    assert receipt["status"] == "COMPLETE" and not receipt["publication_authority"]
    assert team.complete_dispute_reviewer(artifact_id, **args, response=response) == receipt


def test_read_only_handoff_projects_existing_generation_lease_and_attempt_budget(tmp_path):
    service, _, state, objects = continuation_service(tmp_path, gap_rounds=[True])
    record = service.start(_request())
    record = service.prepare_external_wave(record.continuation_id)
    task = record.external_tasks[0]
    scheduler = CurrentResearchSlaService(state, objects, clock=service.clock)
    assert task.scheduler_run_id
    dispatched = next(
        t for t in scheduler.tasks(task.scheduler_run_id) if t.node_id == task.task_id
    )
    scheduler._transition_task(
        dispatched, ResearchSchedulerTaskStatus.RUNNING, lease_owner="same-owner",
        lease_expires_at=service.clock() + timedelta(seconds=60), at=service.clock(),
    )
    budget = service._budget(record)
    budget.reserve_attempt()
    previous = budget.checkpoint(state, record.request_id)
    first = service.status(record.continuation_id)["handoff"]
    assert isinstance(first, dict) and first == service.status(record.continuation_id)["handoff"]
    assert first["request_id"] == record.request_id and previous is not None
    assert first["budget"] == previous["cursor"]
    assert budget.checkpoint(state, record.request_id) == previous
    assert first["dispatches"][0]["generation"] == dispatched.generation
    assert first["dispatches"][0]["lease_owner"] == "same-owner"
    assert first["dispatches"][0]["dispatch_id"] == task.dispatch_id
    checkpoint = state.get_checkpoint("current-research-continuation", record.continuation_id)
    assert checkpoint is not None and first["checkpoint_hash"] == checkpoint["object_hash"]


def test_cache_read_usage_preserves_unknown_zero_and_host_reported_values():
    assert ResearchResourceUsage(source="HOST_REPORTED").cache_read_tokens is None
    for observed in (0, 12):
        usage = ResearchResourceUsage(source="PROVIDER_REPORTED", cache_read_tokens=observed)
        assert usage.cache_read_tokens == observed
    with pytest.raises(ValidationError):
        ResearchResourceUsage(source="LOCAL_MEASURED", cache_read_tokens=12)
