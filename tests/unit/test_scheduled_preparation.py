from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from astock.investor_orchestration.models import (
    ScheduledDomain,
    ScheduledRunRequest,
    ScheduledTaskBinding,
    ScheduledWindow,
)
from astock.investor_orchestration.preflight import InvestorSessionPreflightService
from astock.investor_orchestration.scheduled import ScheduledResearchService, policy_from_config
from astock.investor_orchestration.scheduled_input_coverage import ScheduledInputFamily
from astock.investor_orchestration.scheduled_preparation import ScheduledSourcePreparationService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.monitoring.news import GdeltNewsLeadProvider, NewsSearchReceipt
from astock.schemas import Frequency

ROOT = Path(__file__).resolve().parents[2]


class Clock:
    def __init__(self, start: datetime) -> None:
        self.value = start

    def __call__(self) -> datetime:
        current = self.value
        self.value += timedelta(seconds=1)
        return current


class FakeNews:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def search_checked(
        self,
        *,
        names: list[str],
        symbol: str,
        start: datetime,
        end: datetime,
        max_records: int,
    ) -> NewsSearchReceipt:
        self.calls.append(
            {
                "names": names,
                "symbol": symbol,
                "start": start,
                "end": end,
                "max_records": max_records,
            }
        )
        query = GdeltNewsLeadProvider.query_text(names=names, symbol=symbol)
        return NewsSearchReceipt(
            snapshot_id=f"news:{len(self.calls)}",
            query=query,
            start=start,
            end=end,
            checked_at=end + timedelta(milliseconds=100),
            max_records=max_records,
            raw_count=0,
            rejected_count=0,
            duplicate_count=0,
            leads=(),
        )


class FakeDisclosures:
    def __init__(self) -> None:
        self.calls = 0

    def search_all(self, request: Any, *, max_pages: int) -> list[Any]:
        self.calls += 1
        return [SimpleNamespace(request=request, max_pages=max_pages)]


class FakeMacro:
    def __init__(self) -> None:
        self.calls = 0

    def specs(self) -> tuple[str, ...]:
        return ("policy-a", "policy-b")

    def capture_checked(self, spec: str, *, live: bool) -> Any:
        assert live
        self.calls += 1
        return SimpleNamespace(
            capture_artifact_id=f"policy:{spec}",
            release=SimpleNamespace(authority="NBS", release_family=spec),
        )


def _pending(
    tmp_path: Path,
    *,
    window: ScheduledWindow = ScheduledWindow.INTRADAY,
    wake: datetime | None = None,
) -> tuple[InvestorOrchestrationStore, ScheduledRunRequest]:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    config = yaml.safe_load(
        (ROOT / "configs/scheduled_investor_tracking_v1.yaml").read_text(encoding="utf-8")
    )
    policy = policy_from_config(config)
    scheduler = ScheduledResearchService(store, InvestorSessionPreflightService(store))
    scheduler.register_policy(policy)
    wake = wake or datetime.now(UTC) - timedelta(minutes=1)
    binding = ScheduledTaskBinding(
        binding_id="auto-source-binding",
        creation_mode="LOCAL_ONLY",
        execution_surface="LOCAL_DAEMON",
        schedule_expression="RECORDED_AUTO_SOURCE_TEST",
        timezone=policy.market_timezone,
        policy_id=policy.policy_id,
        policy_hash=policy.policy_hash,
        confirmed_at=wake - timedelta(minutes=1),
        consent_hash="auto-source-consent",
    )
    scheduler.register_binding(binding)
    request = ScheduledRunRequest(
        run_id="auto-source-run",
        binding_id=binding.binding_id,
        schedule_bucket=f"{wake.date()}:{window.value}:recorded",
        window=window,
        domains=tuple(ScheduledDomain),
        requested_at=wake,
        source_revision_set={},
        policy_hash=policy.policy_hash,
        idempotency_key="auto-source-run",
    )
    pending = scheduler.run(request)
    assert pending.outcome.value == "DEGRADED"
    assert pending.preflight_receipt_id is None
    return store, request


def _service(
    store: InvestorOrchestrationStore,
    monkeypatch: pytest.MonkeyPatch,
    *,
    start: datetime,
    max_external_calls: int = 40,
) -> tuple[ScheduledSourcePreparationService, FakeNews, FakeDisclosures, FakeMacro, list[Any]]:
    news = FakeNews()
    disclosures = FakeDisclosures()
    macro = FakeMacro()
    market_calls: list[Any] = []
    service = ScheduledSourcePreparationService(
        store,
        now=Clock(start),
        market_capture=lambda instrument, frequency, as_of: (
            market_calls.append((instrument, frequency, as_of))
            or f"market:{instrument}:{frequency.value}"
        ),
        news_provider=news,
        disclosure_provider=disclosures,
        macro_capture=macro,
        industry_name_resolver=lambda _instrument, _at: "recorded liquor industry",
        company_names_resolver=lambda _instrument, _at: ["recorded issuer"],
        max_external_calls=max_external_calls,
        disclosure_max_pages=2,
    )
    subjects = {domain: ("XSHG:600519",) for domain in ScheduledDomain}
    monkeypatch.setattr(service, "_subjects", lambda _request, _as_of: subjects)
    monkeypatch.setattr(
        service,
        "_register_disclosure_batches",
        lambda _batches: ("disclosure:recorded",),
    )
    counter = {"value": 0}

    def register(request: Any) -> str:
        counter["value"] += 1
        return f"source-report:{request.domain.value}:{counter['value']}"

    monkeypatch.setattr(service.audit, "register", register)
    monkeypatch.setattr(
        service.audit,
        "verify_registered",
        lambda artifact_id: SimpleNamespace(
            reviewable=True,
            report_hash=f"hash:{artifact_id}",
            checks=(),
        ),
    )
    return service, news, disclosures, macro, market_calls


@pytest.mark.parametrize("window", list(ScheduledWindow))
def test_pending_bucket_automatically_stages_three_domain_five_family_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    window: ScheduledWindow,
) -> None:
    store, wake_request = _pending(tmp_path, window=window)
    start = wake_request.requested_at + timedelta(seconds=10)
    service, news, disclosures, macro, market_calls = _service(
        store,
        monkeypatch,
        start=start,
    )

    result = service.prepare_pending(
        wake_request.binding_id,
        wake_request.schedule_bucket,
        live=True,
    )

    assert result.request.requested_at > wake_request.requested_at
    assert result.request.source_interval_end == start
    assert result.request.source_interval_start == start - timedelta(days=1)
    assert len(result.source_report_ids) == 3
    assert result.subject_bindings == tuple(
        sorted(
            ((domain, "XSHG:600519") for domain in ScheduledDomain),
            key=lambda item: item[0].value,
        )
    )
    assert result.logical_external_call_budget == 8
    assert len(news.calls) == 2
    assert news.calls[0]["symbol"] == "600519"
    assert news.calls[1]["symbol"] == ""
    assert news.calls[0]["names"] != news.calls[1]["names"]
    assert disclosures.calls == 1
    assert macro.calls == 2
    assert len(market_calls) == 1
    assert result.request.window is window
    assert [call[1] for call in market_calls] == [Frequency.D1]
    checkpoint = store.get_scheduled_checkpoint(
        wake_request.binding_id,
        wake_request.schedule_bucket,
    )
    assert checkpoint is not None and checkpoint["status"] == "READY"
    staged = ScheduledRunRequest.model_validate(checkpoint["request"])
    assert staged == result.request
    assert staged.semantic_capability_receipt_id is None
    assert store.completed_schedule_buckets(wake_request.binding_id) == set()

    repeated = service.prepare_pending(
        wake_request.binding_id,
        wake_request.schedule_bucket,
        live=True,
    )
    assert repeated.request == result.request
    assert macro.calls == 2 and len(news.calls) == 2 and disclosures.calls == 1


def test_source_preparation_requires_explicit_live_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, request = _pending(tmp_path)
    service, news, disclosures, macro, market_calls = _service(
        store,
        monkeypatch,
        start=request.requested_at + timedelta(seconds=10),
    )
    with pytest.raises(ValueError, match="live opt-in"):
        service.prepare_pending(request.binding_id, request.schedule_bucket, live=False)
    assert news.calls == [] and disclosures.calls == 0 and macro.calls == 0 and market_calls == []


def test_source_preparation_fails_before_network_when_budget_cannot_cover_subjects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, request = _pending(tmp_path)
    service, news, disclosures, macro, market_calls = _service(
        store,
        monkeypatch,
        start=request.requested_at + timedelta(seconds=10),
        max_external_calls=7,
    )
    with pytest.raises(ValueError, match="external-call budget"):
        service.prepare_pending(request.binding_id, request.schedule_bucket, live=True)
    assert news.calls == [] and disclosures.calls == 0 and macro.calls == 0 and market_calls == []
    checkpoint = store.get_scheduled_checkpoint(request.binding_id, request.schedule_bucket)
    assert checkpoint is not None and checkpoint["status"] == "PENDING_INPUTS"


def test_subject_drift_during_capture_does_not_stage_partial_source_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, request = _pending(tmp_path)
    service, news, disclosures, macro, market_calls = _service(
        store,
        monkeypatch,
        start=request.requested_at + timedelta(seconds=10),
    )
    calls = 0

    def drifting(_request: ScheduledRunRequest, _as_of: datetime):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {domain: ("XSHG:600519",) for domain in ScheduledDomain}
        return {
            **{domain: ("XSHG:600519",) for domain in ScheduledDomain},
            ScheduledDomain.WATCHLIST: ("XSHG:600519", "XSHE:000001"),
        }

    monkeypatch.setattr(service, "_subjects", drifting)
    with pytest.raises(ValueError, match="subject set changed"):
        service.prepare_pending(request.binding_id, request.schedule_bucket, live=True)
    checkpoint = store.get_scheduled_checkpoint(request.binding_id, request.schedule_bucket)
    assert checkpoint is not None and checkpoint["status"] == "PENDING_INPUTS"
    staged = ScheduledRunRequest.model_validate(checkpoint["request"])
    assert staged.source_coverage_artifact_ids == ()
    assert macro.calls == 2 and len(news.calls) == 2 and disclosures.calls == 1
    assert len(market_calls) == 1


def test_host_nonprice_review_has_zero_market_calls_and_reuses_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astock.investor_orchestration.schedule_clock import StateTradingCalendar

    weekend = datetime(2026, 9, 13, 1, tzinfo=UTC)
    store, request = _pending(tmp_path, wake=weekend)
    assert not StateTradingCalendar(store).is_trading_day(weekend.date())
    service, news, disclosures, macro, market = _service(
        store, monkeypatch, start=request.requested_at + timedelta(seconds=10),
    )
    families = tuple(f for f in ScheduledInputFamily if f is not ScheduledInputFamily.MARKET)
    result = None
    for _ in range(2):
        result = service.prepare_pending(
            request.binding_id, request.schedule_bucket, live=True, families=families,
            industry_terms=("同业公司", "上游供应商"),
        )
    assert result is not None
    assert market == [] and result.logical_external_call_budget == 0
    assert len(news.calls) == 2 and disclosures.calls == 1 and macro.calls == 2
    assert "上游供应商" in news.calls[1]["names"]


def test_long_unchecked_holding_backfills_in_order_without_advancing_failed_family(
    tmp_path, monkeypatch,
):
    from astock.investor_orchestration import scheduled_preparation as preparation

    store, wake = _pending(tmp_path)
    at = wake.requested_at + timedelta(seconds=10)
    opened = at - timedelta(days=92)
    service, news, *_ = _service(store, monkeypatch, start=at)
    monkeypatch.setattr(preparation, "position_trade_history", lambda *_args, **_kwargs: {
        "actual:XSHG:600519": {"complete": True, "active": {"opened_at": opened.isoformat()}},
    })
    market = ScheduledInputFamily
    families = (market.COMPANY_NEWS, market.INDUSTRY_NEWS)
    successful_end = opened + timedelta(days=31)
    report = SimpleNamespace(
        request=SimpleNamespace(
            scope=SimpleNamespace(
                instrument_id="600519.XSHG", company_query=GdeltNewsLeadProvider.query_text(
                    names=["recorded issuer"], symbol="600519",
                ), industry_query="archived industry scope",
            ), interval_end=at, interval_start=opened, family_since={},
            family_until={market.COMPANY_NEWS: successful_end},
        ),
        checks=(
            SimpleNamespace(family=market.COMPANY_NEWS, status="BOUNDED_LEADS"),
            SimpleNamespace(family=market.INDUSTRY_NEWS, status="INCOMPLETE"),
        ),
    )
    monkeypatch.setattr(preparation, "recent_source_reports", lambda *_args, **_kwargs: [report])
    result = service.prepare_pending(wake.binding_id, wake.schedule_bucket, live=True,
                                     families=families)
    assert result.interval_start == opened
    assert [(call["start"], call["end"]) for call in news.calls] == [
        (successful_end, successful_end + timedelta(days=31)), (opened, successful_end),
    ]


def test_backdated_holding_replays_first_gap_and_changed_source_scope(tmp_path, monkeypatch):
    from astock.investor_orchestration import scheduled_preparation as preparation

    store, wake = _pending(tmp_path)
    at = wake.requested_at + timedelta(seconds=10)
    opened, yesterday = at - timedelta(weeks=3), at - timedelta(days=1)
    service, news, _, _, _ = _service(store, monkeypatch, start=at)
    monkeypatch.setattr(preparation, "position_trade_history", lambda *_args, **_kwargs: {
        "actual:XSHG:600519": {"complete": True, "active": {"opened_at": opened.isoformat()}},
    })
    family = ScheduledInputFamily
    company = GdeltNewsLeadProvider.query_text(names=["recorded issuer"], symbol="600519")
    old_scope = SimpleNamespace(instrument_id="600519.XSHG", company_query=company,
                                industry_query="former competitor", policy_families=(("NBS", "A"),))
    old = SimpleNamespace(
        request=SimpleNamespace(
            scope=old_scope, interval_start=opened, interval_end=at - timedelta(minutes=1),
            family_since={family.COMPANY_NEWS: yesterday}, family_until={},
        ),
        checks=[SimpleNamespace(family=f, status="CHECKED") for f in (
            family.COMPANY_NEWS, family.INDUSTRY_NEWS, family.POLICIES,
        )],
    )
    monkeypatch.setattr(preparation, "recent_source_reports", lambda *_args, **kwargs: [old])
    result = service.prepare_pending(
        wake.binding_id, wake.schedule_bucket, live=True,
        families=(family.COMPANY_NEWS, family.INDUSTRY_NEWS, family.POLICIES),
        industry_terms=("new supplier",),
    )
    assert result.interval_start == opened
    assert [(x["start"], x["end"]) for x in news.calls] == [(opened, yesterday), (opened, at)]
    starts, _ = service._source_intervals(
        wake.binding_id, ("XSHG:600519",), (family.POLICIES,), at,
        policy_families=(("NBS", "A"), ("NBS", "B")),
    )
    assert starts["XSHG:600519"][family.POLICIES] == opened

@pytest.mark.parametrize("optional_budget", [False, True])
def test_daily_preparation_survives_missing_or_unbudgeted_hourly_context(
    tmp_path, monkeypatch, optional_budget,
):
    store, request = _pending(tmp_path)
    service, _, _, _, calls = _service(
        store, monkeypatch, start=request.requested_at + timedelta(seconds=10),
        max_external_calls=12 if optional_budget else 8,
    )
    captured = []

    def market(instrument, frequency, as_of):
        calls.append(frequency)
        if frequency is Frequency.H1:
            raise OSError("optional hourly endpoint unavailable")
        return f"daily:{instrument}"

    monkeypatch.setattr(service, "market_capture", market)
    monkeypatch.setattr(
        service.audit, "register",
        lambda audit_request: (
            captured.append(audit_request) or f"daily-report:{audit_request.domain.value}"
        ),
    )
    result = service.prepare_pending(
        request.binding_id, request.schedule_bucket, live=True, hourly_context=True,
    )
    assert calls == ([Frequency.D1, Frequency.H1] if optional_budget else [Frequency.D1])
    assert all(item.market_references == ("daily:XSHG:600519",) for item in captured)
    assert result.request.source_coverage_artifact_ids
    checkpoint = store.get_scheduled_checkpoint(request.binding_id, request.schedule_bucket)
    assert checkpoint is not None and checkpoint["status"] == "READY"
