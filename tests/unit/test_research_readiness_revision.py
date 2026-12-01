"""Completing or correcting one research role must version its deterministic readiness gate."""
from datetime import timedelta

from astock.core.hashing import content_hash
from astock.schemas.research_team import FullResearchInputReadinessRequest
from tests.unit.test_research_team import NOW, _complete_task, _service


def test_readiness_tracks_upstream_versions_and_reuses_first_bytes(tmp_path):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW)
    request = FullResearchInputReadinessRequest(plan_id=plan.plan_id, created_at=NOW)
    first = team.evaluate_readiness(request)
    first_id = f"FullResearchInputReadinessReport:{first.report_id}"
    original_record = state.artifact_record(first_id)
    assert original_record is not None
    later = request.model_copy(update={"created_at": NOW + timedelta(hours=1)})
    assert team.evaluate_readiness(later) == first
    assert original_record["object_hash"] not in team._readiness_input_hashes(plan)

    _complete_task(team, state, objects, plan_id=plan.plan_id, task_id="cio-intent")
    revised = team.evaluate_readiness(later)
    assert revised.passed_checks == first.passed_checks
    assert revised.report_id != first.report_id
    assert state.artifact_record(first_id) == original_record
    assert team.evaluate_readiness(request.model_copy(update={
        "created_at": NOW + timedelta(hours=2),
    })) == revised


def test_unchanged_legacy_readiness_reuses_registered_object(tmp_path):
    team, state, objects = _service(tmp_path)
    plan = team.create_full_market_plan(as_of=NOW)
    request = FullResearchInputReadinessRequest(plan_id=plan.plan_id, created_at=NOW)
    first = team.evaluate_readiness(request)
    old_id = "full-research-input-readiness:" + content_hash({
        "plan_id": plan.plan_id, "required": first.required_checks, "passed": first.passed_checks,
        "missing": first.missing_or_failed_checks, "created_at": NOW.isoformat(),
    })
    old = first.model_copy(update={"report_id": old_id})
    ref = objects.put_json(old.model_dump(mode="json"))
    state.register_artifact(
        artifact_id=f"FullResearchInputReadinessReport:{old_id}",
        artifact_type="FullResearchInputReadinessReport", schema_version=old.schema_version,
        object_hash=ref.sha256, input_hashes=team._readiness_input_hashes(plan),
    )
    assert team.evaluate_readiness(request.model_copy(update={
        "created_at": NOW + timedelta(hours=1),
    })) == old
