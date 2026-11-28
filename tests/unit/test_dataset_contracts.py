"""Dataset semantics regressions over recorded inputs; no live strategy claims."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from astock.core.dataset_contracts import (
    DatasetStatus,
    PublicationCalendar,
    PublicationExpectation,
    assess_daily_coverage,
    assess_enumeration,
    assess_publication,
)
from astock.core.state import StateStore
from astock.investor_orchestration.macro import (
    ImmutableRawObjectStore,
    MacroReleaseSpec,
    OfficialMacroCaptureService,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.market_data.official_calendar import (
    latest_expected_daily_close,
    load_official_trading_calendar,
)
from astock.schemas import Market, SourceSnapshot

ROOT = Path(__file__).resolve().parents[2]
AT = datetime(2026, 7, 22, 8, tzinfo=UTC)
DAYS = (date(2026, 7, 20), date(2026, 7, 21), date(2026, 7, 22))


def daily(*, expected=DAYS, observed=DAYS, succeeded=True, suspended=()):
    return assess_daily_coverage(
        expected_sessions=expected, observed_sessions=observed,
        requested_end=DAYS[-1], checked_at=AT, available_at=AT,
        transport_succeeded=succeeded, source_revisions={"snapshot": "a" * 64},
        suspended_sessions=suspended,
    )


def calendar() -> PublicationCalendar:
    return PublicationCalendar(
        version="recorded-quarterly-v1", source_url="https://www.stats.gov.cn/recorded",
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
        valid_through=datetime(2026, 12, 31, tzinfo=UTC),
        releases=(
            PublicationExpectation(
                period="2026-Q1", scheduled_at=datetime(2026, 4, 16, tzinfo=UTC),
            ),
            PublicationExpectation(
                period="2026-Q2", scheduled_at=datetime(2026, 7, 15, tzinfo=UTC),
            ),
        ),
    )


def test_gap_cannot_advance_past_missing_session_and_recovery_is_explicit():
    partial = daily(observed=(DAYS[0], DAYS[2]))
    assert partial.status is DatasetStatus.PARTIAL
    assert partial.continuous_through == DAYS[0]
    assert partial.missing_periods == ("2026-07-21",)
    assert not partial.watermark_eligible
    assert partial.completeness_ratio == pytest.approx(2 / 3)
    recovered = daily()
    assert recovered.watermark_eligible
    assert recovered.continuous_through == DAYS[-1]


def test_empty_closed_suspended_failed_and_unknown_are_not_interchangeable():
    assert daily(expected=(), observed=()).status is DatasetStatus.MARKET_CLOSED
    assert daily(observed=(), succeeded=False).status is DatasetStatus.FAILED
    suspended = daily(observed=(), suspended=DAYS)
    assert suspended.status is DatasetStatus.SUSPENDED
    assert not suspended.watermark_eligible
    assert daily(expected=None).status is DatasetStatus.UNKNOWN
    assert daily(observed=(DAYS[0], DAYS[0])).status is DatasetStatus.FAILED


@pytest.mark.parametrize("expected", [None, DAYS])
@pytest.mark.parametrize("future_end", [False, True])
def test_existing_daily_conflicts_override_unavailable_or_future_calendar(expected, future_end):
    result = assess_daily_coverage(
        expected_sessions=expected, observed_sessions=(DAYS[0],),
        suspended_sessions=(DAYS[0],),
        requested_end=DAYS[-1] + timedelta(days=int(future_end)),
        checked_at=AT, available_at=AT, transport_succeeded=True, source_revisions={},
    )
    assert result.status is DatasetStatus.FAILED
    assert not result.watermark_eligible


def test_empty_events_require_a_contiguous_terminal_enumeration():
    empty = assess_enumeration(
        checked_at=AT, interval_end=AT, expected_count=0, received_count=0,
        complete=True, source_revisions={"raw": "b" * 64},
    )
    assert empty.status is DatasetStatus.NO_EVENTS and empty.watermark_eligible
    partial = assess_enumeration(
        checked_at=AT, interval_end=AT, expected_count=5, received_count=2,
        complete=False, source_revisions={"raw": "c" * 64},
    )
    assert partial.status is DatasetStatus.PARTIAL and not partial.watermark_eligible
    assert partial.continuous_through is None
    with pytest.raises(ValueError, match="total"):
        assess_enumeration(
            checked_at=AT, interval_end=AT, expected_count=5, received_count=2,
            complete=True, source_revisions={},
        )


def test_quarterly_wait_is_not_stale_and_recent_download_of_old_period_is_stale():
    kwargs: dict[str, Any] = dict(
        contract_id="macro.recorded", calendar=calendar(), observed_period="2026-Q1",
        source_revisions={"release-v1": "c" * 64},
    )
    waiting = assess_publication(
        **kwargs, as_of=datetime(2026, 6, 1, tzinfo=UTC),
        available_at=datetime(2026, 4, 17, tzinfo=UTC),
    )
    assert waiting.status is DatasetStatus.WAITING_RELEASE
    stale = assess_publication(
        **kwargs, as_of=AT, available_at=AT - timedelta(seconds=1),
    )
    assert stale.status is DatasetStatus.STALE
    assert stale.expected_period == "2026-Q2"
    unavailable = assess_publication(**kwargs, as_of=AT, available_at=AT + timedelta(seconds=1))
    assert unavailable.status is DatasetStatus.FAILED


def test_calendar_does_not_invent_next_year_or_override_actual_early_publication():
    missing_calendar = assess_publication(
        contract_id="macro.recorded", calendar=calendar(),
        as_of=datetime(2027, 1, 1, tzinfo=UTC), observed_period="2026-Q2",
        available_at=AT, source_revisions={},
    )
    assert missing_calendar.status is DatasetStatus.UNKNOWN
    early = assess_publication(
        contract_id="macro.recorded", calendar=calendar(),
        as_of=datetime(2026, 7, 14, tzinfo=UTC), observed_period="2026-Q2",
        available_at=datetime(2026, 7, 14, tzinfo=UTC), source_revisions={},
    )
    assert early.status is DatasetStatus.FRESH


def test_nbs_february_exception_uses_explicit_publication_calendar(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "macro.sqlite")
    store.initialize()
    service = OfficialMacroCaptureService(store)
    spec = service.spec("NBS", "manufacturing-pmi-current")
    assert spec.publication_calendar is not None
    feb = next(item for item in spec.publication_calendar.releases if item.period == "2026-02")
    assert feb.scheduled_at.date() == date(2026, 3, 4)


def test_actual_macro_consumer_keeps_quarterly_value_until_next_due_period(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "macro.sqlite")
    store.initialize()
    service = OfficialMacroCaptureService(
        store, object_store=ImmutableRawObjectStore(tmp_path / "objects"),
    )
    spec = MacroReleaseSpec(
        authority="NBS", release_family="recorded-quarterly", url="https://www.stats.gov.cn/test",
        parser="regex-v1", max_age_days=1, publication_calendar=calendar(),
        regex_observations=({
            "series_key": "gdp", "unit": "percent",
            "pattern": r"period=(?P<period>[0-9Q-]+); value=(?P<value>[0-9.]+)",
        },),
    )
    service.config["release_specs"].append(spec.model_dump(mode="json"))
    release = service.capture(
        spec, recorded_content=b"period=2026-Q1; value=5.1",
        recorded_headers={
            "content-type": "text/plain; charset=utf-8",
            "last-modified": "Thu, 16 Apr 2026 01:00:00 GMT",
        },
        captured_at=datetime(2026, 4, 17, tzinfo=UTC),
    )
    assert release.observations[0].value == Decimal("5.1")
    assert service.latest_valid_snapshot(
        authority="NBS", release_family=spec.release_family,
        as_of=datetime(2026, 6, 1, tzinfo=UTC),
    ) == release
    assert service.latest_valid_snapshot(
        authority="NBS", release_family=spec.release_family, as_of=AT,
    ) is None
    assessment = service.freshness_assessment(release, as_of=AT)
    assert assessment is not None and assessment.status is DatasetStatus.STALE


def test_suspend_quote_overlap_is_a_conflict_not_a_complete_price():
    result = daily(suspended=(DAYS[-1],))
    assert result.status is DatasetStatus.FAILED
    assert not result.watermark_eligible


def test_no_due_period_and_expired_calendar_cannot_certify_an_old_value():
    result = assess_publication(
        contract_id="macro.recorded", calendar=calendar(),
        as_of=datetime(2026, 1, 10, tzinfo=UTC), observed_period="2024-Q1",
        available_at=datetime(2026, 1, 9, tzinfo=UTC), source_revisions={},
    )
    assert result.status is DatasetStatus.UNKNOWN
    assert not result.watermark_eligible


def test_january_known_sessions_do_not_require_an_unneeded_previous_year_calendar():
    policy = load_official_trading_calendar(ROOT / "configs/official_trading_calendar.yaml")
    close = latest_expected_daily_close(
        policy, Market.XSHG, datetime(2026, 1, 12, 8, tzinfo=UTC),
    )
    assert close is not None and close.date() == date(2026, 1, 12)


def test_release_rejects_suspension_price_conflict_and_ignores_failed_raw_shape(tmp_path):
    from astock.market_data.reference import _parse_baostock_daily
    from astock.providers.baostock import BaoStockReferenceProvider
    from astock.schemas import ReferenceDatasetKind
    from tests.integration.test_market_reference import FIXTURES, _service

    service = _service(tmp_path)
    provider = BaoStockReferenceProvider(service.objects, service.state, FIXTURES / "baostock")
    envelope, source = provider.fetch("market.daily_unadjusted", {
        "symbol": "600519", "market": "XSHG", "start": "2026-07-20",
        "end": "2026-07-22", "adjustflag": "3",
    })
    records = _parse_baostock_daily(
        envelope, source.snapshot_id, "600519", Market.XSHG, DAYS[0], DAYS[-1],
    )
    # The failed source remains raw evidence, but is never reparsed by the release writer.
    bad = service.objects.put_json({"complete": True, "fields": ["code"], "rows": [[None]]})
    broken = source.model_copy(update={
        "snapshot_id": "broken-sdk:" + bad.sha256, "object_sha256": bad.sha256,
        "byte_size": bad.byte_size,
    })
    service.state.register_snapshot(broken)
    kwargs: dict[str, Any] = dict(
        command="sync-daily", dataset_kind=ReferenceDatasetKind.DAILY_UNADJUSTED,
        scope_key="XSHG:600519", provider_id=source.source_id,
        raw_snapshot_ids=[source.snapshot_id, broken.snapshot_id], records=records,
        requested_start=DAYS[0], requested_end=DAYS[-1],
        available_at=source.available_to_system_at, complete=True, reasons=[],
    )
    conflict = service._release(**kwargs, suspended_sessions={DAYS[-1]})
    assert conflict.status.value == "CONFLICTED" and conflict.release_id is None
    recovered = service._release(**kwargs)
    assert recovered.status.value == "COMPLETE" and recovered.release_id is not None


def test_source_capture_representation_survives_existing_state_roundtrip(tmp_path, object_store):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    originals = ROOT / "migrations"
    for path in sorted(originals.glob("000[1-3]_*.sql")):
        (migrations / path.name).write_bytes(path.read_bytes())
    state = StateStore(tmp_path / "state.sqlite", migrations)
    state.migrate()

    def capture(payload: bytes) -> SourceSnapshot:
        ref = object_store.put_bytes(payload)
        return SourceSnapshot(
            snapshot_id="recorded-sdk:" + ref.sha256, source_id="recorded-sdk",
            object_sha256=ref.sha256, fetched_at=AT, available_to_system_at=AT,
            mime="application/json", byte_size=ref.byte_size,
            capture_representation="SDK_NORMALIZED_OUTPUT",
        )

    writer = StateStore(state.path, migrations)
    reader = StateStore(state.path, read_only=True)
    old = capture(b"pre-0079 SDK output")
    writer.register_snapshot(old)
    legacy = writer.get_snapshot(old.snapshot_id)
    assert legacy is not None and legacy.capture_representation == "UNKNOWN"
    assert state.get_snapshot(old.snapshot_id) == reader.get_snapshot(old.snapshot_id) == legacy

    migration = originals / "0079_source_capture_representation.sql"
    (migrations / migration.name).write_bytes(migration.read_bytes())
    assert state.migrate() == ["0079"]
    current = capture(b"new SDK normalized output")
    writer.register_snapshot(current)
    replay = reader.get_snapshot(current.snapshot_id)
    assert replay is not None and replay.capture_representation == "SDK_NORMALIZED_OUTPUT"
    assert state.get_snapshot(current.snapshot_id) == replay
    assert writer.get_snapshot(current.snapshot_id) == replay
    writer.register_snapshot(old)
    assert reader.get_snapshot(old.snapshot_id) == legacy


def test_holiday_calendar_keeps_last_real_close_without_synthetic_prices():
    policy = load_official_trading_calendar(ROOT / "configs/official_trading_calendar.yaml")
    close = latest_expected_daily_close(
        policy, Market.XSHG, datetime(2026, 10, 5, 8, tzinfo=UTC),
    )
    assert close is not None and close.date() == date(2026, 9, 30)


def test_actual_daily_sync_recognizes_closed_window_without_vendor_calls(tmp_path, monkeypatch):
    from tests.integration.test_market_reference import _service

    service = _service(tmp_path)
    monkeypatch.setattr(service, "_capability_route", lambda *_a, **_kw: pytest.fail("vendor call"))
    report = service.sync_daily(
        "600519", Market.XSHG, date(2026, 10, 1), date(2026, 10, 7),
    )
    assert report.status.value == "EMPTY" and report.release_id is None
    assessment = report.coverage.dataset_assessment
    assert assessment is not None and assessment.status is DatasetStatus.MARKET_CLOSED
    assert assessment.watermark_eligible


def test_suspended_sdk_row_never_becomes_an_executable_daily_bar():
    from types import SimpleNamespace

    from astock.market_data.reference import _parse_baostock_daily

    envelope = SimpleNamespace(
        request_finished_at=AT,
        fields=["date", "code", "adjustflag", "tradestatus"],
        rows=[["2026-07-22", "sh.600519", "3", "0"]],
    )
    assert _parse_baostock_daily(
        envelope, "sdk-suspension", "600519", Market.XSHG, DAYS[0], DAYS[-1],
    ) == []
