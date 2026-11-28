"""Dataset-aware audits over existing captured facts; no independent state or values."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class DatasetStatus(StrEnum):
    FRESH = "FRESH"
    NO_EVENTS = "NO_EVENTS"
    MARKET_CLOSED = "MARKET_CLOSED"
    SUSPENDED = "SUSPENDED"
    WAITING_RELEASE = "WAITING_RELEASE"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"


class DatasetAssessment(BaseModel):
    """A reproducible receipt projection, never permission to manufacture prices."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: str = "dataset-assessment-v1"
    contract_id: str
    contract_version: str = "1"
    status: DatasetStatus
    checked_at: AwareDatetime
    observed_available_at: AwareDatetime | None = None
    expected_count: int | None = Field(default=None, ge=0)
    received_count: int = Field(ge=0)
    missing_periods: tuple[str, ...] = ()
    continuous_through: date | None = None
    expected_release_at: AwareDatetime | None = None
    observed_period: str | None = None
    expected_period: str | None = None
    reason: str
    source_revisions: dict[str, str] = Field(
        default_factory=dict, exclude_if=lambda value: not value,
    )

    @property
    def watermark_eligible(self) -> bool:
        return self.status in {
            DatasetStatus.FRESH, DatasetStatus.NO_EVENTS, DatasetStatus.MARKET_CLOSED,
        } and not self.missing_periods

    @property
    def completeness_ratio(self) -> float | None:
        if self.expected_count is None:
            return None
        if self.expected_count == 0:
            return 1.0 if self.watermark_eligible else 0.0
        return min(1.0, self.received_count / self.expected_count)


class PublicationExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    period: str = Field(min_length=1)
    scheduled_at: AwareDatetime


class PublicationCalendar(BaseModel):
    """Official planned dates are expectations, not evidence of actual publication."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str = Field(min_length=1)
    source_url: str = Field(pattern=r"^https://")
    valid_from: AwareDatetime
    valid_through: AwareDatetime
    releases: tuple[PublicationExpectation, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self) -> PublicationCalendar:
        if self.valid_through <= self.valid_from:
            raise ValueError("publication calendar interval is invalid")
        if len({item.period for item in self.releases}) != len(self.releases):
            raise ValueError("publication calendar repeats a period")
        dates = [item.scheduled_at for item in self.releases]
        if dates != sorted(set(dates)):
            raise ValueError("publication calendar dates must be strictly increasing")
        if any(not self.valid_from <= item <= self.valid_through for item in dates):
            raise ValueError("publication expectation lies outside the calendar")
        return self


def assess_daily_coverage(
    *,
    expected_sessions: Sequence[date] | None,
    observed_sessions: Sequence[date],
    requested_end: date,
    checked_at: datetime,
    available_at: datetime | None,
    transport_succeeded: bool,
    source_revisions: dict[str, str],
    suspended_sessions: Sequence[date] = (),
    conflicted: bool = False,
) -> DatasetAssessment:
    """Only explicit captured suspension rows qualify; an absent bar never does."""
    observed = tuple(observed_sessions)
    suspended = set(suspended_sessions)
    common: dict[str, Any] = dict(
        contract_id="market.daily_unadjusted",
        checked_at=checked_at,
        observed_available_at=available_at,
        received_count=len(observed),
        source_revisions=source_revisions,
    )
    expected = None if expected_sessions is None else tuple(expected_sessions)
    expected_set = None if expected is None else set(expected)
    observed_set = set(observed)
    if (
        len(observed_set) != len(observed)
        or observed_set.intersection(suspended)
        or conflicted
        or (expected_set is not None and (
            not observed_set.issubset(expected_set) or not suspended.issubset(expected_set)
        ))
    ):
        return DatasetAssessment(
            **common, expected_count=None if expected is None else len(expected),
            status=DatasetStatus.FAILED,
            reason="DUPLICATE_OUT_OF_SCOPE_OR_CONFLICTED_DAILY_ROWS",
        )
    if expected is None:
        return DatasetAssessment(
            **common, status=DatasetStatus.UNKNOWN, reason="OFFICIAL_CALENDAR_UNAVAILABLE",
        )
    if requested_end > checked_at.astimezone(ZoneInfo("Asia/Shanghai")).date():
        return DatasetAssessment(
            **common, expected_count=len(expected), status=DatasetStatus.WAITING_RELEASE,
            reason="REQUESTED_WINDOW_NOT_YET_COMPLETE",
        )
    if not expected:
        return DatasetAssessment(
            **common, expected_count=0, status=DatasetStatus.MARKET_CLOSED,
            continuous_through=requested_end, reason="OFFICIAL_CALENDAR_HAS_NO_OPEN_SESSION",
        )
    if not transport_succeeded:
        return DatasetAssessment(
            **common, expected_count=len(expected), status=DatasetStatus.FAILED,
            missing_periods=tuple(item.isoformat() for item in expected),
            reason="CAPTURE_FAILED",
        )
    missing = tuple(item for item in expected if item not in observed_set and item not in suspended)
    missing_set = set(missing)
    continuous = None
    for session in expected:
        if session in missing_set:
            break
        continuous = session
    if missing:
        status = DatasetStatus.PARTIAL if observed or suspended else DatasetStatus.FAILED
        reason = "OPEN_SESSION_GAPS_NEVER_FORWARD_FILLED"
    elif suspended:
        status = DatasetStatus.SUSPENDED
        reason = "EXPLICIT_SUSPENSION_NO_EXECUTABLE_PRICE_OR_WATERMARK_PROMOTION"
    else:
        status = DatasetStatus.FRESH
        reason = "ALL_EXPECTED_SESSIONS_CAPTURED"
        continuous = requested_end
    return DatasetAssessment(
        **common, expected_count=len(expected), status=status,
        missing_periods=tuple(item.isoformat() for item in missing),
        continuous_through=continuous, reason=reason,
    )


def assess_enumeration(
    *, checked_at: datetime, interval_end: datetime, expected_count: int,
    received_count: int, complete: bool, source_revisions: dict[str, str],
) -> DatasetAssessment:
    """Call only after raw identity, scope, contiguous pages and terminal checks."""
    if complete and expected_count != received_count:
        raise ValueError("complete enumeration cannot disagree with its explicit total")
    return DatasetAssessment(
        contract_id="disclosure.official_enumeration", checked_at=checked_at,
        expected_count=expected_count,
        received_count=received_count, source_revisions=source_revisions,
        status=(DatasetStatus.NO_EVENTS if received_count == 0 else DatasetStatus.FRESH)
        if complete else DatasetStatus.PARTIAL,
        continuous_through=interval_end.date() if complete else None,
        reason="EXPLICIT_TERMINAL_EMPTY" if complete and not received_count
        else "CONTIGUOUS_TERMINAL_ENUMERATION" if complete
        else "PAGINATION_INCOMPLETE_NO_WATERMARK",
    )


def assess_publication(
    *, contract_id: str, calendar: PublicationCalendar, as_of: datetime,
    observed_period: str | None, available_at: datetime | None,
    source_revisions: dict[str, str],
) -> DatasetAssessment:
    """A refetch or revision of an old period cannot reset its economic freshness."""
    common: dict[str, Any] = dict(
        contract_id=contract_id, contract_version=calendar.version, checked_at=as_of,
        observed_available_at=available_at, observed_period=observed_period,
        received_count=int(observed_period is not None), source_revisions=source_revisions,
    )
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("publication assessment requires an aware as_of")
    if available_at is not None and available_at > as_of:
        return DatasetAssessment(
            **common, status=DatasetStatus.FAILED, reason="OBSERVATION_NOT_YET_AVAILABLE",
        )
    if not calendar.valid_from <= as_of <= calendar.valid_through:
        return DatasetAssessment(
            **common, status=DatasetStatus.UNKNOWN,
            reason="PUBLICATION_CALENDAR_EXPIRED_OR_UNKNOWN",
        )
    due = [item for item in calendar.releases if item.scheduled_at <= as_of]
    upcoming = [item for item in calendar.releases if item.scheduled_at > as_of]
    expected = due[-1] if due else None
    expected_period = expected.period if expected else None
    next_release = upcoming[0].scheduled_at if upcoming else None
    if expected is None:
        return DatasetAssessment(
            **common, status=DatasetStatus.UNKNOWN,
            expected_release_at=next_release, reason="NO_ESTABLISHED_DUE_PERIOD",
        )
    observed_entry = next(
        (item for item in calendar.releases if item.period == observed_period), None,
    )
    if observed_entry is not None and observed_entry.scheduled_at > expected.scheduled_at:
        return DatasetAssessment(
            **common, expected_period=expected_period, expected_release_at=next_release,
            status=DatasetStatus.FRESH, expected_count=1,
            reason="ACTUAL_PUBLISHED_PERIOD_AHEAD_OF_PLANNED_CALENDAR",
        )
    if observed_period == expected_period:
        return DatasetAssessment(
            **common, expected_period=expected_period, expected_release_at=next_release,
            status=DatasetStatus.WAITING_RELEASE if next_release else DatasetStatus.FRESH,
            expected_count=1, reason="LATEST_DUE_PERIOD_PRESENT_NEXT_RELEASE_NOT_DUE",
        )
    return DatasetAssessment(
        **common, expected_period=expected_period, expected_release_at=expected.scheduled_at,
        expected_count=1, status=DatasetStatus.STALE,
        reason="LATEST_SCHEDULED_PERIOD_MISSING_RECAPTURE_DOES_NOT_REFRESH_VALUE",
    )
