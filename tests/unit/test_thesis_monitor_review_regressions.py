"""Defect-first regressions for corrections, observation availability and durable registration."""
from datetime import UTC, date, datetime, timedelta

import pytest

from astock.research.catalyst_observations import evaluate_rule, merge_observations
from astock.schemas.research_production import (
    CatalystKPIRule,
    CatalystMonitorRequest,
    CatalystRecordRequest,
    KPIComparison,
    ResearchModule,
    ThesisKPIObservation,
)
from tests.unit.test_phase12_research_production import _service

NOW = datetime(2026, 11, 1, 8, tzinfo=UTC)
Q2 = (date(2026, 4, 1), date(2026, 6, 30))
Q3 = (date(2026, 7, 1), date(2026, 9, 30))


def _rule():
    return CatalystKPIRule(
        kpi_id="gross_margin", comparison=KPIComparison.GE, threshold=.40, rule_version="v1",
        unit="fraction", period_basis="SINGLE_QUARTER",
        threshold_basis="validated historical margin",
        observation_route="STRUCTURED", source_fact_path="value", created_at=NOW,
    )


def _record(**overrides):
    values = dict(company_id="600001", thesis_id="thesis:margin", catalyst_type="earnings",
                  expected_from=NOW-timedelta(days=30), expected_to=NOW+timedelta(days=90),
                  kpi_rules=[_rule()], affected_modules=[ResearchModule.FORECAST], created_at=NOW)
    return CatalystRecordRequest(**{**values, **overrides})


def _observation(state, objects, *, value: float | None = .48, period=Q2, available=NOW, **updates):
    payload = dict(kpi_id="gross_margin", company_id="600001", value=value, unit="fraction",
                   period_basis="SINGLE_QUARTER", period_start=period[0].isoformat(),
                   period_end=period[1].isoformat(), available_to_system_at=available.isoformat())
    ref = objects.put_json(payload)
    key = "kpi-source:" + ref.sha256
    state.register_artifact(artifact_id=key, artifact_type="KPIObservationSource",
                            schema_version="kpi-source-v1", object_hash=ref.sha256, input_hashes=[])
    return ThesisKPIObservation(
        kpi_id="gross_margin", value=value, observed_at=NOW, source_artifact_id=key,
        source_object_hash=ref.sha256, rule_version="v1", unit="fraction",
        period_basis="SINGLE_QUARTER", period_start=period[0], period_end=period[1], **updates,
    )


def test_newer_period_query_failure_cannot_reuse_old_pass(tmp_path):
    _, state, objects = _service(tmp_path)
    passing = _observation(state, objects)
    unknown = _observation(state, objects, period=Q3, value=None, availability="QUERY_FAILED")
    status, _ = evaluate_rule(_rule(), [passing, unknown])
    assert status == "QUERY_FAILED"


def test_failed_query_cannot_cancel_a_previously_observed_fact(tmp_path):
    _, state, objects = _service(tmp_path)
    passing = _observation(state, objects)
    failed = _observation(state, objects, value=None, availability="QUERY_FAILED")
    # Construction or merge may reject the purported correction; preserving the old fact is valid.
    try:
        invalid = ThesisKPIObservation.model_validate({
            **failed.model_dump(), "supersedes_object_hash": passing.source_object_hash,
        })
        merged = merge_observations([passing], [invalid])
    except ValueError:
        return
    assert passing in merged


def test_correction_can_withdraw_confirmation_before_window_closes(tmp_path):
    service, state, objects = _service(tmp_path)
    catalyst = service.register_catalyst(_record())
    first = _observation(state, objects)
    def monitor(observation, when):
        return service.monitor_catalyst(CatalystMonitorRequest(
            catalyst_id=catalyst.catalyst_id, as_of=when, observations=[observation],
        ))
    initial = monitor(first, NOW)
    assert initial.evaluated_status.value == "CONFIRMED"
    correction = _observation(
        state, objects, value=.20, supersedes_object_hash=first.source_object_hash,
    )
    corrected = monitor(correction, NOW+timedelta(days=1))
    assert corrected.observation_status["gross_margin"] == "NOT_TRIGGERED"
    assert corrected.evaluated_status.value != "CONFIRMED"
    assert corrected.economic_event_id != initial.economic_event_id


def test_future_registered_fact_cannot_backdate_its_capture(tmp_path):
    service, state, objects = _service(tmp_path)
    catalyst = service.register_catalyst(_record())
    future = _observation(state, objects, available=NOW+timedelta(days=2))
    with pytest.raises(ValueError):
        service.monitor_catalyst(CatalystMonitorRequest(
            catalyst_id=catalyst.catalyst_id, as_of=NOW, observations=[future],
        ))


def test_retired_parent_cannot_fork_two_active_versions(tmp_path):
    service, _, _ = _service(tmp_path)
    prior = service.register_catalyst(_record())
    revision = _record(supersedes_catalyst_id=prior.catalyst_id, catalyst_type="revised")
    first = service.register_catalyst(revision)
    assert service.register_catalyst(revision).catalyst_id == first.catalyst_id
    with pytest.raises(ValueError):
        service.register_catalyst(_record(
            supersedes_catalyst_id=prior.catalyst_id, catalyst_type="second branch",
        ))


def test_scope_migration_preserves_old_report_order_and_foreign_key():
    import sqlite3
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "migrations"
    with sqlite3.connect(":memory:") as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript((migrations / "0053_research_production_governance.sql").read_text())
        db.execute(
            "INSERT INTO catalyst_registry_index VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("c", "issuer", "thesis", "risk", "before", "after", "EXPECTED", "h", "c", "now"),
        )
        db.execute(
            "INSERT INTO catalyst_monitor_index VALUES(?,?,?,?,?,?,?,?,?)",
            ("m", "c", "now", "EXPECTED", "EXPECTED", 0, "object", "input", "now"),
        )
        db.executescript((migrations / "0081_catalyst_monitor_scope.sql").read_text())
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT scope_key,thesis_id FROM catalyst_registry_index").fetchone() == (
            "RESEARCH_WATCHLIST", "thesis",
        )
        row = db.execute("SELECT rowid,catalyst_id,monitor_id FROM catalyst_monitor_index")
        assert row.fetchone() == (
            1, "c", "m",
        )


def test_same_period_concurrent_revisions_have_one_winner_per_position(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from astock.schemas.market import Market
    from astock.schemas.research_production import CatalystPositionScope

    service, _, _ = _service(tmp_path)
    shared = service.register_catalyst(_record())
    scope = CatalystPositionScope(account_lane="ACTUAL", account_id="one",
                                 market=Market.XSHG, episode_id="a" * 64)
    scoped = service.register_catalyst(_record(position_scope=scope))
    second = service.register_catalyst(_record(position_scope=scope.model_copy(
        update={"account_id": "two"},
    )))
    barrier = Barrier(2)

    def revise(version):
        request = _record(
            position_scope=scope, supersedes_catalyst_id=scoped.catalyst_id,
            kpi_rules=[_rule().model_copy(update={"rule_version": version})],
        )
        barrier.wait(timeout=10)
        try:
            return service.register_catalyst(request)
        except ValueError as exc:
            assert "sole active thesis" in str(exc)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(revise, ["v2", "v3"]))
    assert sum(result is not None for result in results) == 1
    assert service.register_catalyst(_record()).catalyst_id == shared.catalyst_id
    assert len({shared.catalyst_id, scoped.catalyst_id, second.catalyst_id}) == 3


def test_catalyst_registration_retry_repairs_interrupted_artifact(tmp_path, monkeypatch):
    service, state, objects = _service(tmp_path)
    original_register = state.register_artifact
    def interrupt_once(**kwargs):
        if kwargs["artifact_type"] == "CatalystRecord":
            raise OSError("simulated interruption between registry and artifact")
        return original_register(**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(state, "register_artifact", interrupt_once)
        with pytest.raises(OSError):
            service.register_catalyst(_record())
    final = service.register_catalyst(_record())
    row = state.artifact_record(final.catalyst_id)
    assert row is not None and objects.verify(row["object_hash"])


@pytest.mark.parametrize("correction_values", [[.20], [.30, .20]])
def test_replayed_superseded_source_cannot_revive_an_obsolete_fact(tmp_path, correction_values):
    _, state, objects = _service(tmp_path)
    first = _observation(state, objects)
    latest = first
    history = [first]
    for corrected_value in correction_values:
        corrected = _observation(
            state, objects, value=corrected_value, supersedes_object_hash=latest.source_object_hash,
        )
        history = merge_observations(history, [corrected])
        latest = corrected
    history = merge_observations(history, [first])
    status, window = evaluate_rule(_rule(), history)
    assert status == "NOT_TRIGGERED"
    assert [item.source_object_hash for item in window] == [latest.source_object_hash]


def test_same_source_parse_failure_does_not_erase_the_verified_observation(tmp_path):
    _, state, objects = _service(tmp_path)
    observed = _observation(state, objects)
    failed = ThesisKPIObservation.model_validate({
        **observed.model_dump(), "value": None, "availability": "PARSE_FAILED",
    })
    merged = merge_observations([observed], [failed])
    status, window = evaluate_rule(_rule(), merged)
    assert status == "TRIGGERED" and window == [observed]
