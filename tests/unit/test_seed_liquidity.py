"""Controlled market histories for the shadow's arithmetic and PIT boundaries."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from astock.candidates.config import load_candidate_scan_config
from astock.candidates.seed_liquidity import (
    RankInput,
    compare_liquidity,
    compare_membership_over_time,
)
from astock.candidates.seeds import ResearchSeedService
from astock.market_data.official_calendar import load_official_trading_calendar
from astock.schemas.candidates import (
    CandidateCompanyInput,
    CandidateCoverageStatus,
    CandidateDailyPoint,
    CandidateInputArtifact,
    CandidateInputRelease,
    CandidateQualityStatus,
    CandidateTradability,
)
from astock.schemas.market import InstrumentType, Market

ROOT = Path(__file__).resolve().parents[2]
AS_OF = datetime(2026, 9, 16, 8, tzinfo=UTC)


def paired(*, future=False, calendar_version=None):
    calendar = load_official_trading_calendar(ROOT / "configs/official_trading_calendar.yaml")
    if calendar_version is not None:
        from dataclasses import replace

        calendar = replace(calendar, schema_version=calendar_version)
    policy = load_candidate_scan_config(ROOT / "configs/candidate_scan.yaml")
    dates = calendar.open_dates(Market.XSHG, AS_OF.date()-timedelta(days=60), AS_OF.date())
    assert dates
    dates = dates[-policy.minimum_trading_days:]
    rows, companies = [], []
    for index, amount in enumerate([1_000_000_000, 60_000_000, 50_000_000, 40_000_000]):
        key = f"XSHG:60000{index}"
        snapshot_amount = amount / 2 if index == 1 else amount
        rows.append(RankInput(
            key, Market.XSHG, 1-index/10, snapshot_amount, 1e9, 1, "IND", index==0, True,
        ))
        active_dates = dates[:-1] if index == 2 else dates
        points = [
            CandidateDailyPoint(
                session_date=day, close=Decimal(10), volume=Decimal(100),
                turnover_cny=Decimal(0 if index == 0 and day != dates[-1] else amount),
                source_artifact_id="daily", observed_at=AS_OF, available_to_system_at=AS_OF,
            ) for day in active_dates
        ]
        companies.append(CandidateCompanyInput.model_construct(
            instrument_id=key, market=Market.XSHG, instrument_type=InstrumentType.STOCK,
            tradability=(CandidateTradability.DELISTED if index == 3
                         else CandidateTradability.TRADABLE),
            quality_status=CandidateQualityStatus.PASS, daily_points=points,
            daily_artifact_id="daily", calendar_artifact_id="calendar",
            quality_artifact_id="quality", instrument_artifact_id="instrument",
        ))
    artifacts = [CandidateInputArtifact.model_construct(
        artifact_id=key, available_to_system_at=AS_OF,
        coverage_status=CandidateCoverageStatus.COMPLETE,
    ) for key in ["daily", "calendar", "quality", "instrument"]]
    release = CandidateInputRelease.model_construct(
        as_of=AS_OF+timedelta(days=1) if future else AS_OF,
        companies=companies, artifacts=artifacts,
    )
    return compare_liquidity(
        rows, release, None, as_of=AS_OF, release_id="fixture", scope="SNAPSHOT_ELIGIBLE",
        seats=1, policy=policy, calendar=calendar,
        percentiles=ResearchSeedService._percentile_ranks,
    )


def test_one_day_spike_moves_down_only_in_shadow_and_retains_value_miss():
    receipt = paired()
    assert receipt.status == "PAIRED_DESCRIPTIVE"
    assert receipt.matched_count == 2 and receipt.scope_count == 4
    assert receipt.ranks[0].movement == "LEFT" and receipt.ranks[0].median_amount_cny == 0
    assert receipt.ranks[1].movement == "ENTERED"
    assert receipt.ranks[1].latest_to_median == 1  # confirmed close, not the half-size snapshot
    assert receipt.baseline_amount_basis == "SEED_SNAPSHOT_SESSION_UNVERIFIED"
    assert receipt.prospective_trial_status == "NOT_APPLICABLE_DESCRIPTIVE_COMPARISON"
    assert receipt.observed_rule_count == 2 and receipt.registered_trial_count == 0
    assert receipt.economic_outcome_status == "NOT_EVALUABLE"
    assert receipt.historical_trial_count is None
    assert receipt.metrics["baseline_liquidity_failure_fraction"] == 1
    assert receipt.metrics["robust_liquidity_failure_fraction"] == 0
    assert receipt.metrics["value_members_displaced"] == 1
    assert receipt.reasons == {"MISSING_COMPLETED_SESSION": 1, "DELISTED": 1}
    assert receipt.metrics["out_of_sample_returns"] is None and not receipt.recommendation_allowed


def test_temporal_turnover_requires_an_earlier_comparable_completed_session():
    current = paired()
    previous = current.model_copy(update={"as_of": AS_OF-timedelta(days=1)})
    insufficient = compare_membership_over_time(previous, current)
    assert insufficient.reasons["TEMPORAL_COHORT_NOT_COMPARABLE"] == 1
    previous = previous.model_copy(update={"completed_sessions": {"XSHG": "2026-09-15"}})
    measured = compare_membership_over_time(previous, current)
    assert measured.metrics["robust_rank_seat_turnover"] == 0
    revised = paired(calendar_version="changed-official-calendar-definition")
    assert revised.session_window_hash == current.session_window_hash
    assert revised.calendar_definition_hash != current.calendar_definition_hash
    incompatible = compare_membership_over_time(previous, revised)
    assert incompatible.reasons["TEMPORAL_COHORT_NOT_COMPARABLE"] == 1


def test_future_release_has_no_rank_or_quality_claim():
    receipt = paired(future=True)
    assert receipt.status == "NOT_EVALUABLE" and receipt.reasons == {"FUTURE_RELEASE": 4}
    assert not receipt.ranks
