"""Descriptive matched-scope comparison of Seed ranking and Candidate daily liquidity."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from statistics import median
from typing import Literal

from astock.candidates.config import CandidateScanConfig
from astock.core.hashing import content_hash
from astock.market_data.official_calendar import (
    OfficialTradingCalendarConfig,
    latest_expected_daily_close,
)
from astock.schemas.candidates import (
    CandidateCoverageStatus,
    CandidateDailyPoint,
    CandidateInputRelease,
    CandidateQualityStatus,
    CandidateTradability,
)
from astock.schemas.market import InstrumentType, Market
from astock.schemas.research_seeds import SeedLiquidityComparison, SeedLiquidityRank


def liquidity_score(amount_rank: float, cap_rank: float, turnover_rank: float) -> float:
    return .50*amount_rank + .35*cap_rank + .15*turnover_rank


def liquidity_statistics(points: Sequence[CandidateDailyPoint]) -> tuple[Decimal, Decimal]:
    amounts = [item.turnover_cny for item in points]
    return median(amounts), Decimal(sum(value > 0 for value in amounts))/len(amounts)


@dataclass(frozen=True, slots=True)
class RankInput:
    instrument_id: str
    market: Market
    original_score: float
    amount: float
    capitalization: float
    turnover: float
    industry: str | None
    value_member: bool
    blind_member: bool


def compare_membership_over_time(
    previous: SeedLiquidityComparison, current: SeedLiquidityComparison,
) -> SeedLiquidityComparison:
    """Measure seat turnover only for a comparable, strictly earlier frozen cohort."""
    if previous.as_of >= current.as_of:
        raise ValueError("comparison baseline must be strictly earlier")
    previous_ids = {item.instrument_id for item in previous.ranks}
    current_ids = {item.instrument_id for item in current.ranks}
    reasons, metrics = dict(current.reasons), dict(current.metrics)
    different_sessions = bool(previous.completed_sessions) and (
        previous.completed_sessions.keys() == current.completed_sessions.keys()
    ) and all(
        previous.completed_sessions[key] < end for key, end in current.completed_sessions.items()
    )
    if (not different_sessions or previous.scope_hash != current.scope_hash
            or previous_ids != current_ids or previous.calendar_definition_hash is None
            or previous.calendar_definition_hash != current.calendar_definition_hash
            or previous.comparison_config_hash != current.comparison_config_hash
            or previous.scope != current.scope or len(current_ids) <= current.requested_seats):
        reasons["TEMPORAL_COHORT_NOT_COMPARABLE"] = 1
    else:
        seats = current.requested_seats
        for rank in ("baseline_rank", "robust_rank"):
            earlier = {p.instrument_id for p in previous.ranks if getattr(p, rank) <= seats}
            later = {p.instrument_id for p in current.ranks if getattr(p, rank) <= seats}
            metrics[rank+"_seat_turnover"] = len(earlier-later)/seats
    return current.model_copy(update={
        "metrics": metrics, "reasons": reasons,
        "prior_input_hashes": tuple(item for item in (
            previous.baseline_input_hash, previous.release_hash,
        ) if item is not None),
    })


def _completed_windows(
    calendar: OfficialTradingCalendarConfig, markets: set[Market], as_of: datetime, window: int,
) -> dict[Market, tuple[date, ...]]:
    windows = {}
    for market in markets:
        close = latest_expected_daily_close(calendar, market, as_of)
        if close is None:
            continue
        sessions = calendar.open_dates(
            market, close.date() - timedelta(days=3*window), close.date(),
        )
        if sessions and len(sessions) >= window:
            windows[market] = sessions[-window:]
    return windows


def compare_liquidity(
    rows: list[RankInput], release: CandidateInputRelease | None, digest: str | None, *,
    as_of: datetime, release_id: str, scope: Literal["SNAPSHOT_ELIGIBLE", "FROZEN_SEEDS"],
    seats: int, policy: CandidateScanConfig, calendar: OfficialTradingCalendarConfig,
    percentiles: Callable[[list[float]], list[float]], input_error: str | None = None,
) -> SeedLiquidityComparison:
    calendar_hash = content_hash(asdict(calendar))
    settings = {
        "formula": "seed-liquidity-shadow-v2", "window": policy.minimum_trading_days,
        "calendar_definition_hash": calendar_hash,
        "weights": [.50, .35, .15], "seats": seats,
        "minimum_median": str(policy.minimum_median_turnover_cny),
        "minimum_nonzero": str(policy.minimum_nonzero_turnover_ratio),
        "variant": "replace latest amount by median amount, retain cap and turnover ranks",
        "rank_scope": "per-exchange percentiles on same complete pairs then combined top K",
    }
    identities = {row.instrument_id for row in rows}
    result = SeedLiquidityComparison(
        status="NOT_EVALUABLE", scope=scope, as_of=as_of, release_id=release_id,
        release_hash=digest, scope_hash=content_hash(sorted(identities)), scope_count=len(rows),
        matched_count=0, requested_seats=seats, reasons={},
        comparison_config_hash=content_hash(settings), method_version="seed-liquidity-shadow-v2",
        calendar_definition_hash=calendar_hash,
        baseline_amount_basis="SEED_SNAPSHOT_SESSION_UNVERIFIED",
        prospective_trial_status="NOT_APPLICABLE_DESCRIPTIVE_COMPARISON", registered_trial_count=0,
        economic_outcome_status="NOT_EVALUABLE",
    )
    if input_error or release is None or release.as_of > as_of:
        reason = input_error or (
            "DAILY_RELEASE_UNAVAILABLE" if release is None else "FUTURE_RELEASE"
        )
        return result.model_copy(update={"reasons": {reason: len(rows)}})
    if len(identities) != len(rows):
        raise ValueError("ambiguous snapshot identity")
    companies = {item.instrument_id: item for item in release.companies}
    artifacts = {item.artifact_id: item for item in release.artifacts}
    windows = _completed_windows(
        calendar, {row.market for row in rows}, as_of, policy.minimum_trading_days,
    )
    result = result.model_copy(update={
        "session_window_hash": content_hash({m.value: days for m, days in windows.items()}),
        "completed_sessions": {m.value: days[-1].isoformat() for m, days in windows.items()},
    })
    reasons: Counter[str] = Counter()
    by_market: dict[Market, list[RankInput]] = defaultdict(list)
    stats = {}
    for row in rows:
        company = companies.get(row.instrument_id)
        if company is None:
            reasons["HISTORY_OUTSIDE_RELEASE"] += 1
            continue
        if company.instrument_type is not InstrumentType.STOCK:
            reasons["OUTSIDE_STOCK_SCOPE"] += 1
            continue
        if company.tradability is not CandidateTradability.TRADABLE:
            reasons[company.tradability.value] += 1
            continue
        if company.quality_status is CandidateQualityStatus.FAIL:
            reasons["UNVERIFIED_DAILY_QUALITY"] += 1
            continue
        bindings = [artifacts[key] for key in (
            company.instrument_artifact_id, company.calendar_artifact_id,
            company.quality_artifact_id, company.daily_artifact_id,
        )]
        if any(a.available_to_system_at > release.as_of or a.coverage_status not in {
            CandidateCoverageStatus.COMPLETE, CandidateCoverageStatus.PARTIAL,
        } for a in bindings):
            reasons["INCOMPLETE_OR_FUTURE_LINEAGE"] += 1
            continue
        dates = windows.get(row.market)
        if not dates:
            reasons["OFFICIAL_CALENDAR_WINDOW_UNAVAILABLE"] += 1
            continue
        points = {
            p.session_date: p for p in company.daily_points
            if p.available_to_system_at <= release.as_of
            and p.source_artifact_id == company.daily_artifact_id
        }
        if any(day not in points for day in dates):
            reasons["MISSING_COMPLETED_SESSION"] += 1
            continue
        window = [points[day] for day in dates]
        typical, nonzero = liquidity_statistics(window)
        average = sum(p.turnover_cny for p in window)/len(window)
        stats[row.instrument_id] = (float(typical), float(nonzero), float(average),
                                    typical >= policy.minimum_median_turnover_cny
                                    and nonzero >= policy.minimum_nonzero_turnover_ratio,
                                    float(window[-1].turnover_cny))
        by_market[row.market].append(row)
    n = len(stats)
    if n < 2:
        reasons["INSUFFICIENT_MATCHED_MEMBERS"] += 1
        return result.model_copy(update={"matched_count": n, "reasons": dict(reasons)})

    original = sorted(rows, key=lambda row: (-row.original_score, row.instrument_id.split(":")[1]))
    original_rank = {row.instrument_id: i for i, row in enumerate(original, 1)}
    baseline, robust = {}, {}
    for peers in by_market.values():
        daily = percentiles([p.amount for p in peers])
        typical_rank = percentiles([stats[p.instrument_id][0] for p in peers])
        cap = percentiles([p.capitalization for p in peers])
        turnover = percentiles([min(20, p.turnover) for p in peers])
        for i, peer in enumerate(peers):
            baseline[peer.instrument_id] = liquidity_score(daily[i], cap[i], turnover[i])
            robust[peer.instrument_id] = liquidity_score(typical_rank[i], cap[i], turnover[i])
    def ranks(scores):
        ordered = sorted(scores, key=lambda key: (-scores[key], key.split(":")[1]))
        return {key: i for i, key in enumerate(ordered, 1)}

    first, second = ranks(baseline), ranks(robust)
    k = min(seats, n)
    before = {key for key, rank in first.items() if rank <= k}
    after = {key for key, rank in second.items() if rank <= k}
    records = []
    for row in original:
        key = row.instrument_id
        if key not in stats:
            continue
        typical, nonzero, mean, passed, completed_amount = stats[key]
        movement = ("RETAINED" if key in before else "ENTERED") if key in after else (
            "LEFT" if key in before else "OUTSIDE"
        )
        records.append(SeedLiquidityRank(
            instrument_id=key, original_rank=original_rank[key], baseline_rank=first[key],
            robust_rank=second[key], median_amount_cny=typical, mean_amount_cny=mean,
            nonzero_ratio=nonzero, latest_to_median=completed_amount/typical if typical else None,
            liquidity_pass=passed, movement=movement,
        ))
    metrics: dict[str, float | int | None] = {
        "paired_coverage": n/len(rows),
        "replacement_fraction": len(before-after)/k if n > seats else None,
        "baseline_rank_seat_turnover": None, "robust_rank_seat_turnover": None,
        "out_of_sample_returns": None,
    }
    if n <= seats:
        reasons["NO_COMPETITION_AT_SEAT_CUTOFF"] += 1
    for name, members in (("baseline", before), ("robust", after)):
        selected = [item for item in original if item.instrument_id in members]
        metrics.update({
            name+"_liquidity_failure_fraction": sum(not stats[key][3] for key in members)/k,
            name+"_identified_industries": len({p.industry for p in selected if p.industry}),
            name+"_median_float_cap_cny": median(p.capitalization for p in selected),
            name+"_value_members": sum(p.value_member for p in selected),
            name+"_blind_members": sum(p.blind_member for p in selected),
        })
    metrics["value_members_displaced"] = sum(
        row.value_member and row.instrument_id in before-after for row in original
    )
    return result.model_copy(update={
        "status": "PAIRED_DESCRIPTIVE", "matched_count": n, "reasons": dict(reasons),
        "ranks": records, "metrics": metrics,
    })
