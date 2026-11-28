from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.schemas.prospective import (
    ProspectiveFunnelOutcome,
    ProspectiveFunnelStage,
    ProspectiveTrialRecordRequest,
    TrialClusterType,
)
from astock.shadow.config import load_shadow_evaluation_policy
from astock.shadow.formal_study import ensure_default_formal_study
from astock.shadow.governance import ProspectiveGovernanceService
from astock.shadow.service import ShadowEvaluationService
from astock.shadow.statistics import (
    deflated_sharpe_probability,
    deterministic_cluster_bootstrap,
    time_fold_probability_of_backtest_overfitting,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 8, 12, 10, 0, tzinfo=UTC)


def _services(tmp_path: Path) -> tuple[ShadowEvaluationService, ProspectiveGovernanceService]:
    state = StateStore(tmp_path / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "objects")
    policy = load_shadow_evaluation_policy(PROJECT_ROOT / "configs" / "shadow_evaluation.yaml")
    shadow = ShadowEvaluationService(state, objects, policy, clock=lambda: NOW)
    governance = ProspectiveGovernanceService(
        state,
        objects,
        policy,
        clock=lambda: NOW + timedelta(seconds=30),
    )
    return shadow, governance


def test_phase11_rejected_trial_is_registered_without_inflating_forward_count(
    tmp_path: Path,
) -> None:
    shadow, governance = _services(tmp_path)
    study, _ = ensure_default_formal_study(shadow, now=NOW)
    config = governance.register_default_config(study.study_id)
    assert config.created_at == NOW + timedelta(seconds=30)
    assert config.effective_from == study.effective_from
    assert config.effective_from >= config.created_at
    assert governance.register_default_config(study.study_id) == config
    config_artifact_id = governance.config_artifact_id(config.config_version)
    config_record = governance.state.artifact_record(config_artifact_id)
    assert config_record is not None
    decision_time = config.effective_from + timedelta(minutes=1)

    trial = governance.register_trial(
        ProspectiveTrialRecordRequest(
            study_id=study.study_id,
            governance_config_artifact_id=config_artifact_id,
            governance_config_object_hash=str(config_record["object_hash"]),
            research_trial_id="trial:600001:20260812",
            funnel_event_id="seed-reject:600001:20260812",
            company_id="600001",
            decision_time=decision_time,
            stage=ProspectiveFunnelStage.SEED,
            outcome=ProspectiveFunnelOutcome.SEED_REJECTED,
            independence_unit_id="independent:600001:20260812",
            cluster_ids={
                TrialClusterType.STOCK: ["stock:600001"],
                TrialClusterType.DECISION_DATE: ["decision-date:2026-08-12"],
                TrialClusterType.SHARED_CATALYST: ["catalyst:sector-policy"],
            },
            market_regime_id="regime:neutral-v1",
            market_regime_rule_version=config.market_regime_rule_version,
            reason_codes=["SEED_EVIDENCE_INSUFFICIENT"],
            created_at=decision_time,
        )
    )

    status = shadow.status(study.study_id)
    assert status.formal_forward_event_count == 0
    assert status.assignment_count == 0
    report = governance.all_trials_report(study.study_id)
    assert report.event_count == 1
    assert report.research_trial_count == 1
    assert report.independence_unit_count == 1
    assert report.formal_trade_event_count == 0
    assert not report.prospective_forward_count_mutated
    assert governance.audit(trial.trial_event_id)["status"] == "PASS"
    plan = governance.statistics_plan(study.study_id)
    assert not plan.independence_sample_floor_reached
    assert "INDEPENDENCE_SAMPLE_FLOOR_NOT_REACHED" in plan.finding_codes
    governance.clock = lambda: NOW + timedelta(days=1)
    assert governance.statistics_plan(study.study_id) == plan


def test_phase11_trial_schema_forbids_marking_research_event_as_trade() -> None:
    with pytest.raises(ValidationError):
        ProspectiveTrialRecordRequest.model_validate(
            {
                "study_id": "study",
                "governance_config_artifact_id": "config",
                "governance_config_object_hash": "a" * 64,
                "research_trial_id": "trial",
                "funnel_event_id": "event",
                "decision_time": NOW.isoformat(),
                "stage": "SEED",
                "outcome": "SEED_REJECTED",
                "independence_unit_id": "independent",
                "cluster_ids": {"DECISION_DATE": ["2026-08-12"]},
                "formal_trade_event": True,
                "created_at": NOW.isoformat(),
            }
        )


def test_phase11_cluster_statistics_respect_cluster_unit() -> None:
    interval, p_value = deterministic_cluster_bootstrap(
        [Decimal("0.10"), Decimal("0.12"), Decimal("-0.05"), Decimal("-0.03")],
        ["stock:a", "stock:a", "stock:b", "stock:b"],
        seed="phase11",
        replicates=300,
        confidence_level=Decimal("0.95"),
        metric="cluster-return",
        created_at=NOW,
    )

    assert interval.sample_count == 2
    assert interval.estimate == Decimal("0.035")
    assert p_value is not None
    assert Decimal("0") <= p_value <= Decimal("1")
    assert deflated_sharpe_probability([0.01] * 20, selection_candidate_count=1) is None
    pbo = time_fold_probability_of_backtest_overfitting(
        [
            [0.01, 0.02, 0.03, 0.04, 0.01, -0.01, -0.02, -0.03, 0.01, 0.02],
            [0.02, 0.01, 0.00, -0.01, 0.03, 0.04, 0.01, 0.00, -0.02, -0.01],
        ],
        fold_count=5,
    )
    assert pbo is not None
    assert 0 <= pbo <= 1


def test_prospective_walk_forward_respects_shanghai_date_and_past_only_training(tmp_path):
    from zoneinfo import ZoneInfo

    from astock.shadow.governance import default_prospective_governance_config

    shadow, governance = _services(tmp_path)
    study, _ = ensure_default_formal_study(shadow, now=NOW)
    config = default_prospective_governance_config(
        study_id=study.study_id, effective_from=study.effective_from,
        shadow_policy=governance.shadow_policy, created_at=NOW,
    ).model_copy(update={"purge_horizon_sessions": 1, "embargo_sessions": 1,
                          "walk_forward_folds": 3})
    exchange = ZoneInfo("Asia/Shanghai")
    from astock.market_data.official_calendar import load_official_trading_calendar

    calendar = load_official_trading_calendar(
        PROJECT_ROOT / "configs/official_trading_calendar.yaml"
    )
    dates = {}
    for day in range(12):
        # Both decisions are visible on the same Shanghai date, spanning midnight in UTC.
        first = datetime(2026, 8, 2, 20, tzinfo=UTC) + timedelta(days=day)
        dates[f"early-{day}"] = first
        dates[f"late-{day}"] = first + timedelta(hours=8)
    config = config.model_copy(update={"purge_horizon_sessions": 2, "walk_forward_folds": 12})
    latest = dict(dates)
    dates["multi-event"] = dates["early-0"]
    latest["multi-event"] = dates["late-8"]
    folds = governance._purged_folds(dates, latest, config, calendar)
    assert folds
    monday = next(f for f in folds if "early-7" in f.test_independence_unit_ids)
    assert set(monday.test_independence_unit_ids) == {
        f"{time}-{day}" for day in (5, 6, 7) for time in ("early", "late")
    }
    assert {"early-3", "late-4", "multi-event"} <= set(monday.purged_independence_unit_ids)
    assert "late-2" in monday.train_independence_unit_ids
    assert set(monday.embargoed_independence_unit_ids) == {"early-8", "late-8"}
    for fold in folds:
        for unit in fold.test_independence_unit_ids:
            assert not unit.startswith("early-") or (
                unit.replace("early-", "late-") in fold.test_independence_unit_ids
            )
        if fold.train_independence_unit_ids:
            train_end = max(latest[u] for u in fold.train_independence_unit_ids)
            test_start = min(dates[u] for u in fold.test_independence_unit_ids)
            assert train_end.astimezone(exchange) < test_start.astimezone(exchange)
    unknown = {"unit": datetime(2010, 1, 3, tzinfo=UTC)}
    assert governance._purged_folds(unknown, unknown, config, calendar) is None


def test_single_trial_identity_binds_frequency_and_return_series():
    from astock.shadow.governance import diagnose_selection_bias

    def diagnostic(frequency, value=0.0):
        return diagnose_selection_bias(
            {"created_at": [value]}, created_at=NOW, return_frequency=frequency,
        )

    daily = diagnostic("DAILY")
    assert daily.status.value == "NOT_APPLICABLE"
    assert daily == diagnostic("DAILY")
    assert daily.diagnostic_id != diagnostic("MONTHLY").diagnostic_id
    assert daily.diagnostic_id != diagnostic("DAILY", 0.01).diagnostic_id
