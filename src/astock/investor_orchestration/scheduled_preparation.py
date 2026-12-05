"""Deterministic source-plane preparation for pending scheduled research runs.

The clock owns only the wake/bucket identity. This service performs bounded, auditable
source capture after that wake and freezes the evidence cutoff only after acquisition
finishes. It never fabricates semantic results and never writes economic facts.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx
import yaml

from astock.core.errors import AStockError
from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents.cninfo import CninfoDisclosureProvider
from astock.investor_orchestration.canonical_state import (
    CanonicalStateProjectionReader,
    normalized_instrument,
)
from astock.investor_orchestration.macro import MacroReleaseSpec, OfficialMacroCaptureService
from astock.investor_orchestration.models import (
    PortfolioLane,
    ScheduledDomain,
    ScheduledRunRequest,
)
from astock.investor_orchestration.position_trade_history import position_trade_history
from astock.investor_orchestration.preflight import InvestorSessionPreflightService
from astock.investor_orchestration.scheduled import ScheduledResearchService
from astock.investor_orchestration.scheduled_input_coverage import (
    ScheduledInputAuditRequest,
    ScheduledInputCoverageService,
    ScheduledInputFamily,
    ScheduledSourceScope,
    load_input_audit_policy,
)
from astock.investor_orchestration.scheduled_market_views import ScheduledIntradayViews
from astock.investor_orchestration.scheduled_technicals import recent_source_reports
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.subjects import ResearchSubjectRegistryService
from astock.investor_orchestration.utils import utc_now
from astock.market_data.storage import CanonicalMarketStore, ParquetMarketStore
from astock.market_data.sync import MarketSyncService
from astock.monitoring.news import GdeltNewsLeadProvider, NewsSearchReceipt
from astock.monitoring.repository import ContinuousMonitorRepository
from astock.providers.eastmoney import EastMoney5mProvider
from astock.providers.sina import Sina5mProvider
from astock.schemas import (
    AdjustmentMode,
    BarRequest,
    DisclosureExchange,
    DisclosureSearchBatch,
    DisclosureSearchRequest,
    Frequency,
    InstrumentType,
    Market,
)
from astock.schemas.continuous_monitoring import MonitorTargetStatus
from astock.schemas.institutional_research import IndustryProfile
from astock.schemas.policy_transmission import policy_public_fact_search

_ROOT = Path(__file__).resolve().parents[3]
_MAX_LOOKBACK = timedelta(days=31)
_BOOTSTRAP_LOOKBACK = timedelta(days=1)
_DEFAULT_DISCLOSURE_MAX_PAGES = 2
_SOURCE_ERRORS = (AStockError, httpx.HTTPError, OSError, ValueError)


@dataclass(frozen=True, slots=True)
class ScheduledSourcePreparationResult:
    request: ScheduledRunRequest
    source_report_ids: tuple[str, ...]
    subject_bindings: tuple[tuple[ScheduledDomain, str], ...]
    interval_start: datetime
    interval_end: datetime
    evidence_cutoff: datetime
    logical_external_call_budget: int


class _NewsProvider(Protocol):
    def search_checked(
        self,
        *,
        names: list[str],
        symbol: str,
        start: datetime,
        end: datetime,
        max_records: int,
    ) -> NewsSearchReceipt: ...


class _DisclosureProvider(Protocol):
    def search_all(
        self,
        request: DisclosureSearchRequest,
        *,
        max_pages: int,
    ) -> list[DisclosureSearchBatch]: ...


class _MacroProvider(Protocol):
    def specs(self) -> tuple[Any, ...]: ...

    def capture_checked(self, spec: Any, *, live: bool) -> Any: ...


class ScheduledSourcePreparationService:
    """Capture and freeze the five required source families for one pending bucket."""

    def __init__(
        self,
        store: InvestorOrchestrationStore,
        *,
        now: Callable[[], datetime] = utc_now,
        market_capture: Callable[[str, Frequency, datetime], str] | None = None,
        news_provider: _NewsProvider | None = None,
        disclosure_provider: _DisclosureProvider | None = None,
        macro_capture: _MacroProvider | None = None,
        industry_name_resolver: Callable[[str, datetime], str] | None = None,
        company_names_resolver: Callable[[str, datetime], list[str]] | None = None,
        max_external_calls: int | None = None,
        disclosure_max_pages: int = _DEFAULT_DISCLOSURE_MAX_PAGES,
    ) -> None:
        self.store = store
        self.now = now
        self.state = StateStore(store.path)
        self.objects = ObjectStore(store.path.parent / "objects" / "sha256", state=self.state)
        self.audit = ScheduledInputCoverageService(store, load_input_audit_policy(), self.objects)
        self.scheduler = ScheduledResearchService(
            store,
            InvestorSessionPreflightService(store),
            source_audit_policy=self.audit.policy,
        )
        self.market_capture = market_capture or self._capture_market
        self.news = news_provider or GdeltNewsLeadProvider(self.objects, self.state)
        self.disclosures = disclosure_provider or CninfoDisclosureProvider(self.objects, self.state)
        self.macro = macro_capture or OfficialMacroCaptureService(store)
        self.industry_name_resolver = industry_name_resolver or self._industry_name
        self.company_names_resolver = company_names_resolver or self._company_names
        config = yaml.safe_load(
            (_ROOT / "configs" / "scheduled_investor_tracking_v1.yaml").read_text(encoding="utf-8")
        )
        configured_budget = int(config.get("max_external_calls_per_run", 40))
        self.max_external_calls = (
            configured_budget if max_external_calls is None else max_external_calls
        )
        if not 1 <= self.max_external_calls <= 1000:
            raise ValueError("scheduled source external-call budget must be bounded and positive")
        if not 1 <= disclosure_max_pages <= 20:
            raise ValueError("scheduled disclosure page budget must be within [1, 20]")
        self.disclosure_max_pages = disclosure_max_pages

    def prepare_pending(
        self,
        binding_id: str,
        schedule_bucket: str,
        *,
        live: bool,
        families: tuple[ScheduledInputFamily, ...] | None = None,
        industry_terms: tuple[str, ...] = (),
        hourly_context: bool = False,
        policy_captures: tuple[str, ...] = (),
    ) -> ScheduledSourcePreparationResult:
        """Capture the selected sources once per bucket and freeze independently verified evidence.

        Network acquisition requires explicit ``live=True`` at this local boundary. The
        binding itself has already passed user-consent and local-execution checks before
        the pending checkpoint can exist.
        """
        from astock.investor_orchestration.run_ownership import schedule_run_ownership

        if not live and not policy_captures:
            raise ValueError("automatic scheduled source acquisition requires explicit live opt-in")
        with schedule_run_ownership(self.store.path, binding_id, schedule_bucket):
            return self._prepare_owned(
                binding_id, schedule_bucket, families=families,
                industry_terms=industry_terms, hourly_context=hourly_context,
                policy_captures=policy_captures,
            )

    def _prepare_owned(
        self, binding_id: str, schedule_bucket: str, *,
        families: tuple[ScheduledInputFamily, ...] | None, industry_terms: tuple[str, ...],
        hourly_context: bool, policy_captures: tuple[str, ...],
    ) -> ScheduledSourcePreparationResult:
        selected = tuple(ScheduledInputFamily) if families is None else families
        if not selected or len(set(selected)) != len(selected):
            raise ValueError("select one or more distinct source families")
        if len(industry_terms) > 8 or any(not x.strip() or len(x) > 80 for x in industry_terms):
            raise ValueError("industry search terms must be bounded")
        checkpoint = self.store.get_scheduled_checkpoint(binding_id, schedule_bucket)
        if checkpoint is None:
            raise ValueError("scheduled source preparation requires an existing pending bucket")
        request = ScheduledRunRequest.model_validate(checkpoint["request"])
        if policy_captures:
            if not request.source_coverage_artifact_ids or checkpoint["status"] in {
                "SUCCEEDED", "BLOCKED",
            }:
                raise ValueError("policy recovery requires an existing pending source audit")
            subjects = self._bindings(self._subjects(request, self._aware_now()))
            if subjects != self._bindings(self._subjects(request, request.requested_at)):
                raise ValueError("scheduled subjects changed before policy recovery")
            request = self.scheduler._stage_owned(request, policy_captures=policy_captures)
        if request.source_coverage_artifact_ids:
            return self._existing_result(request)
        if checkpoint["status"] in {"SUCCEEDED", "BLOCKED"}:
            raise ValueError("scheduled bucket is already terminal")
        policy = self._consented_policy(binding_id, request)

        capture_started = self._aware_now()
        if capture_started < request.requested_at.astimezone(UTC):
            raise ValueError("scheduled source preparation cannot run before the bucket wake time")
        interval_end = capture_started
        initial_subjects = self._subjects(request, capture_started)
        bindings = self._bindings(initial_subjects)
        if not bindings:
            raise ValueError("scheduled source preparation has no canonical research subjects")
        unique_instruments = tuple(sorted({instrument for _, instrument in bindings}))
        specs = self.macro.specs() if ScheduledInputFamily.POLICIES in selected else ()
        weights = {
            ScheduledInputFamily.MARKET: 1,  # Daily decision data has priority.
            ScheduledInputFamily.COMPANY_NEWS: 1,
            ScheduledInputFamily.INDUSTRY_NEWS: 1,
            ScheduledInputFamily.DISCLOSURES: 1 + self.disclosure_max_pages,
        }
        logical_calls = len(specs) + len(unique_instruments) * sum(
            weights.get(family, 0) for family in selected
        )
        if logical_calls > self.max_external_calls:
            raise ValueError(
                "scheduled source acquisition exceeds the consented external-call budget: "
                f"required={logical_calls}, allowed={self.max_external_calls}"
            )

        frequencies = (Frequency.D1,)
        hourly_calls = 4 * len(unique_instruments)
        if (hourly_context and ScheduledInputFamily.MARKET in selected
                and logical_calls + hourly_calls <= self.max_external_calls):
            frequencies += (Frequency.H1,)
            logical_calls += hourly_calls

        policy_ids, policy_families = self._capture_policies(specs)
        queries = {
            instrument: self._news_queries(instrument, selected, industry_terms, capture_started)
            for instrument in unique_instruments
        }
        starts, ends = self._source_intervals(
            binding_id, unique_instruments, selected, capture_started,
            queries=queries, policy_families=policy_families,
        )
        interval_start = min(min(item.values()) for item in starts.values())
        captured = {
            instrument: self._capture_instrument(
                instrument, starts[instrument], ends[instrument], interval_end,
                policy.market_timezone, queries[instrument], frequencies,
            ) for instrument in unique_instruments
        }

        cutoff = self._aware_now()
        final_subjects = self._subjects(request, cutoff)
        if self._bindings(final_subjects) != bindings:
            raise ValueError(
                "scheduled subject set changed during source acquisition; retry the bucket"
            )

        source_revisions = self._register_reports(
            request, bindings, captured, interval_start, interval_end, cutoff, selected,
            starts, ends, policy_ids, policy_families,
        )
        prepared = request.model_copy(
            update={
                "requested_at": cutoff,
                "source_revision_set": dict(sorted(source_revisions.items())),
                "source_coverage_artifact_ids": tuple(sorted(source_revisions)),
                "source_interval_start": interval_start,
                "source_interval_end": interval_end,
            }
        )
        staged = self.scheduler._stage_owned(prepared)
        return ScheduledSourcePreparationResult(
            request=staged,
            source_report_ids=staged.source_coverage_artifact_ids,
            subject_bindings=bindings,
            interval_start=interval_start,
            interval_end=interval_end,
            evidence_cutoff=cutoff,
            logical_external_call_budget=logical_calls,
        )

    def _consented_policy(self, binding_id, request):
        binding = self.store.get_binding(binding_id)
        if (
            binding is None
            or not binding.active
            or binding.confirmed_at is None
            or not binding.consent_hash
        ):
            raise ValueError("scheduled source preparation requires one active consented binding")
        if binding.execution_surface not in {"LOCAL_DAEMON", "DESKTOP_LOCAL"}:
            raise ValueError("scheduled source preparation requires a local execution surface")
        policy = self.store.get_scheduled_policy(binding.policy_id)
        if policy is None or policy.policy_hash != request.policy_hash:
            raise ValueError("scheduled source preparation policy binding changed")
        return policy

    def _register_reports(
        self, request, bindings, captured, interval_start, interval_end, cutoff, selected,
        starts, ends, policy_ids, policy_families,
    ):
        source_revisions: dict[str, str] = {}
        for domain, instrument in bindings:
            item = captured[instrument]
            company = item["company"]
            industry = item["industry"]
            audit_request = ScheduledInputAuditRequest(
                run_id=request.run_id,
                domain=domain,
                window=request.window,
                scope=ScheduledSourceScope(
                    instrument_id=instrument,
                    company_query=company.query if company else "",
                    industry_query=industry.query if industry else "",
                    policy_families=policy_families,
                ),
                interval_start=interval_start,
                interval_end=interval_end,
                as_of=cutoff,
                selected_families=selected,
                family_since={
                    family: since for family, since in starts[instrument].items()
                    if since > interval_start
                },
                family_until={family: end for family, end in ends[instrument].items()
                              if end < interval_end},
                technical_review=ScheduledInputFamily.MARKET in selected,
                market_references=item["market"],
                company_news_snapshot_ids=(company.snapshot_id,) if company else (),
                industry_news_snapshot_ids=(industry.snapshot_id,) if industry else (),
                disclosure_batch_artifact_ids=tuple(item["disclosures"]),
                policy_capture_artifact_ids=policy_ids,
            )
            report_id = self.audit.register(audit_request)
            report = self.audit.verify_registered(report_id)
            source_revisions[report_id] = report.report_hash
        return source_revisions

    def _news_queries(self, instrument, selected, industry_terms, at):
        """Resolve the same bounded GDELT expressions used by acquisition and replay."""
        _, symbol = self._security(instrument)
        queries = {}
        if ScheduledInputFamily.COMPANY_NEWS in selected:
            with suppress(*_SOURCE_ERRORS):
                names = self.company_names_resolver(instrument, at)
                query = GdeltNewsLeadProvider.query_text(names=names, symbol=symbol)
                queries[ScheduledInputFamily.COMPANY_NEWS] = (names, query)
        if ScheduledInputFamily.INDUSTRY_NEWS in selected:
            names = list(dict.fromkeys(industry_terms))
            with suppress(*_SOURCE_ERRORS):
                sector = self.industry_name_resolver(instrument, at).strip()
                if sector and (sector in names or len(names) < 8):
                    names = list(dict.fromkeys((sector, *names)))
            with suppress(*_SOURCE_ERRORS):
                query = GdeltNewsLeadProvider.query_text(names=names, symbol="")
                queries[ScheduledInputFamily.INDUSTRY_NEWS] = (names, query)
        return queries

    def _history_origins(self, instruments, at):
        origins = {
            normalized_instrument(event.instrument_id): event.available_at
            for event in ResearchSubjectRegistryService(self.store).current_watchlist(as_of=at)
        }
        openings = {}
        for position_key, history in position_trade_history(self.store, as_of=at).items():
            episode = history.get("active")
            if episode and history.get("complete"):
                instrument = normalized_instrument(":".join(position_key.split(":")[-2:]))
                opened = datetime.fromisoformat(episode["opened_at"])
                openings[instrument] = min(openings.get(instrument, opened), opened)
        return {instrument: openings.get(
            instrument, origins.get(instrument, at - _BOOTSTRAP_LOOKBACK),
        ) for instrument in instruments}

    @staticmethod
    def _scope_matches(family, scope, queries, policies):
        if family is ScheduledInputFamily.POLICIES:
            return set(scope.policy_families) == set(policies)
        if family in {ScheduledInputFamily.COMPANY_NEWS, ScheduledInputFamily.INDUSTRY_NEWS}:
            expected = queries.get(family)
            actual = (scope.company_query if family is ScheduledInputFamily.COMPANY_NEWS
                      else scope.industry_query)
            return bool(expected and expected[1] == actual)
        return True

    @staticmethod
    def _merge_range(ranges, start, end):
        """Coalesce checked intervals. Dropping distant islands only causes a future recheck."""
        merged = []
        for left, right in sorted((*ranges, (start, end))):
            if merged and left <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(right, merged[-1][1]))
            else:
                merged.append((left, right))
        return merged[:32]

    def _source_intervals(
        self, binding_id, unique_instruments, selected, interval_end, *,
        queries=None, policy_families=(),
    ):
        origins = self._history_origins(unique_instruments, interval_end)
        # Public captures can be reused across lanes for the same security and exact query.
        targets = {(domain.value, instrument): start for instrument, start in origins.items()
                   for domain in ScheduledDomain}
        ranges = {(instrument, family): [] for instrument in origins for family in selected}
        for report in recent_source_reports(
            self.store, as_of=interval_end, binding_id=binding_id, holdings=targets,
        ):
            scope = report.request.scope
            instrument = normalized_instrument(scope.instrument_id)
            if instrument not in origins:
                continue
            for check in report.checks:
                key = (instrument, check.family)
                if (
                    key not in ranges or check.status not in {"CHECKED", "BOUNDED_LEADS"}
                    or getattr(check, "reason", None) == "INTRADAY_CONTEXT_ONLY"
                ):
                    continue
                if not self._scope_matches(
                    check.family, scope, (queries or {}).get(instrument, {}), policy_families,
                ):
                    continue
                end = report.request.family_until.get(check.family, report.request.interval_end)
                start = report.request.family_since.get(check.family, report.request.interval_start)
                start = max(origins[instrument], start)
                if start < end:
                    ranges[key] = self._merge_range(ranges[key], start, end)
        starts = {instrument: {} for instrument in origins}
        ends = {instrument: {} for instrument in origins}
        for (instrument, family), checked in ranges.items():
            cursor = origins[instrument]
            if checked and checked[0][0] == cursor:
                _, cursor = checked.pop(0)
            next_checked = checked[0][0] if checked else interval_end
            starts[instrument][family] = cursor
            ends[instrument][family] = min(next_checked, cursor + _MAX_LOOKBACK, interval_end)
        return starts, ends

    def _capture_policies(self, specs):
        policy_captures = []
        for spec in specs:
            with suppress(*_SOURCE_ERRORS):
                policy_captures.append(self.macro.capture_checked(spec, live=True))
        policy_ids = tuple(item.capture_artifact_id for item in policy_captures)
        policy_families = tuple(sorted(
            {(spec.authority, spec.release_family) for spec in specs if hasattr(spec, "authority")}
            | {(item.release.authority, item.release.release_family) for item in policy_captures}
        ))
        return policy_ids, policy_families

    def _capture_instrument(
        self, instrument, since, until, interval_end, market_timezone, queries,
        frequencies: tuple[Frequency, ...] = (Frequency.D1,),
    ):
        market, symbol = self._security(instrument)
        news = {}
        for family, (names, _query) in queries.items():
            with suppress(*_SOURCE_ERRORS):
                news[family] = self.news.search_checked(
                    names=names,
                    symbol=symbol if family is ScheduledInputFamily.COMPANY_NEWS else "",
                    start=since[family], end=until[family], max_records=50,
                )
        disclosure_ids: tuple[str, ...] = ()
        if ScheduledInputFamily.DISCLOSURES in since:
            with suppress(*_SOURCE_ERRORS):
                zone = ZoneInfo(market_timezone)
                batches = self.disclosures.search_all(
                    DisclosureSearchRequest(
                        symbol=symbol, exchange=self._disclosure_exchange(market),
                        start_date=since[ScheduledInputFamily.DISCLOSURES]
                        .astimezone(zone).date(),
                        end_date=until[ScheduledInputFamily.DISCLOSURES].astimezone(zone).date(),
                    ),
                    max_pages=self.disclosure_max_pages,
                )
                disclosure_ids = self._register_disclosure_batches(batches)
        refs = []
        if ScheduledInputFamily.MARKET in since:
            for frequency in frequencies:
                try:
                    refs.append(self.market_capture(instrument, frequency, interval_end))
                except _SOURCE_ERRORS:
                    # The other timeframe still has independent provenance.
                    continue
        return {
            "market": tuple(refs), "company": news.get(ScheduledInputFamily.COMPANY_NEWS),
            "industry": news.get(ScheduledInputFamily.INDUSTRY_NEWS),
            "disclosures": disclosure_ids,
        }

    def policy_recovery_actions(self, request: ScheduledRunRequest) -> dict[str, object]:
        gaps = {
            pair for key in request.source_coverage_artifact_ids
            for pair in self.scheduler.missing_policy_families(self.audit.verify_registered(key))
        }
        if not gaps:
            return {}
        specs = {
            (spec.authority, spec.release_family): spec for spec in self.macro.specs()
            if isinstance(spec, MacroReleaseSpec)
        }
        return {
            "policy_status": "PUBLIC_FACT_MISSING", "next_command": "web-tool-run",
            "web_requests": [
                OfficialMacroCaptureService.recovery_request(
                    specs[(authority, family)], request.run_id, fresh_after=request.requested_at,
                ) if (authority, family) in specs else policy_public_fact_search(
                    request.run_id, f"{authority}/{family}",
                    f"{authority} {family} 官方发布、执行文件及发布时间", request.requested_at,
                ).model_dump(mode="json", exclude_none=True) for authority, family in sorted(gaps)
            ],
            "capture_command": "investor macro-capture",
            "resume_command": "investor schedule-source-prepare --policy-capture",
        }

    def _existing_result(self, request: ScheduledRunRequest) -> ScheduledSourcePreparationResult:
        if request.source_interval_start is None or request.source_interval_end is None:
            raise ValueError("prepared scheduled source checkpoint is missing its interval")
        subjects = self._subjects(request, request.requested_at)
        bindings = self._bindings(subjects)
        for report_id in request.source_coverage_artifact_ids:
            self.audit.verify_registered(report_id)
        return ScheduledSourcePreparationResult(
            request=request,
            source_report_ids=request.source_coverage_artifact_ids,
            subject_bindings=bindings,
            interval_start=request.source_interval_start,
            interval_end=request.source_interval_end,
            evidence_cutoff=request.requested_at,
            logical_external_call_budget=0,
        )

    def _subjects(
        self,
        request: ScheduledRunRequest,
        as_of: datetime,
    ) -> dict[ScheduledDomain, tuple[str, ...]]:
        reader = CanonicalStateProjectionReader(self.store)
        revisions = reader.revision_vector()
        healthy, reason = reader.bounded_health_check()
        actual = reader.lane_snapshot(
            PortfolioLane.ACTUAL,
            revisions["actual"],
            health_ok=healthy,
            health_reason=reason,
            as_of=as_of,
        )
        paper = reader.lane_snapshot(
            PortfolioLane.PAPER,
            revisions["paper"],
            health_ok=healthy,
            health_reason=reason,
            as_of=as_of,
        )
        watchlist = tuple(
            sorted(
                normalized_instrument(item.instrument_id)
                for item in ResearchSubjectRegistryService(self.store).current_watchlist(
                    as_of=as_of
                )
            )
        )
        all_subjects = {
            ScheduledDomain.WATCHLIST: watchlist,
            ScheduledDomain.PAPER_HOLDING: tuple(
                sorted({normalized_instrument(item.instrument_id) for item in paper.positions})
            ),
            ScheduledDomain.ACTUAL_HOLDING: tuple(
                sorted({normalized_instrument(item.instrument_id) for item in actual.positions})
            ),
        }
        return {domain: all_subjects[domain] for domain in request.domains}

    @staticmethod
    def _bindings(
        subjects: Mapping[ScheduledDomain, tuple[str, ...]],
    ) -> tuple[tuple[ScheduledDomain, str], ...]:
        return tuple(
            sorted(
                {
                    (domain, normalized_instrument(instrument))
                    for domain, instruments in subjects.items()
                    for instrument in instruments
                },
                key=lambda item: (item[0].value, item[1]),
            )
        )

    def _company_names(self, instrument: str, as_of: datetime) -> list[str]:
        del as_of
        market, symbol = self._security(instrument)
        target = ContinuousMonitorRepository(self.state, self.objects).get_target(
            f"monitor-target:{market.value}:{symbol}"
        )
        if target is None or target.status is not MonitorTargetStatus.ACTIVE:
            return [symbol]
        names = [target.display_name, *target.aliases]
        return list(dict.fromkeys(value.strip() for value in names if value.strip())) or [symbol]

    def _industry_name(self, instrument: str, as_of: datetime) -> str:
        _, symbol = self._security(instrument)
        checkpoint = self.state.get_checkpoint("institutional-industry-profile", symbol)
        if checkpoint is None:
            raise ValueError(f"INDUSTRY_PROFILE_REQUIRED:{instrument}")
        artifact_id = checkpoint["cursor"].get("artifact_id")
        if not isinstance(artifact_id, str) or not artifact_id:
            raise ValueError(f"INDUSTRY_PROFILE_REQUIRED:{instrument}")
        record = self.state.artifact_record(artifact_id)
        if record is None or record["type"] != "IndustryProfile":
            raise ValueError(f"INDUSTRY_PROFILE_REQUIRED:{instrument}")
        profile = IndustryProfile.model_validate_json(
            self.objects.get_bytes(str(record["object_hash"]))
        )
        if profile.company_id != symbol or profile.as_of > as_of:
            raise ValueError(f"INDUSTRY_PROFILE_NOT_AVAILABLE_AS_OF:{instrument}")
        return profile.draft.industry_name

    def _capture_market(self, instrument: str, frequency: Frequency, as_of: datetime) -> str:
        market, symbol = self._security(instrument)
        runtime = self.store.path.parent
        canonical = CanonicalMarketStore(runtime / "data" / "parquet", runtime / "manifests")
        if frequency is Frequency.D1:
            from astock.market_data.official_calendar import latest_expected_daily_close
            from astock.market_data.reference import MarketReferenceService
            from astock.market_data.reference_storage import ReferenceParquetStore
            from astock.technical.registered import load_daily_release

            latest = latest_expected_daily_close(self.audit.calendar, market, as_of)
            if latest is None:
                raise ValueError("verified daily market session is unavailable")
            end = latest.date()

            def latest_locator(release_id: str) -> str | None:
                manifest, bars, _, _ = load_daily_release(
                    self.state, self.objects, release_id, limit=1, max_release_rows=2048,
                )
                if (manifest.scope_key == instrument and bars[-1].session_close_at == latest
                        and manifest.available_to_system_at <= self._aware_now()):
                    return f"reference-observation:{release_id}:{bars[-1].observation_id}"
                return None

            cached = self.state.get_market_reference_release(
                "DAILY_UNADJUSTED", instrument, as_of=as_of,
            )
            if cached:
                with suppress(*_SOURCE_ERRORS):
                    locator = latest_locator(str(cached["release_id"]))
                    if locator:
                        return locator
            reference = MarketReferenceService(
                self.state, self.objects, ReferenceParquetStore(runtime / "data/parquet"),
                _ROOT / "tests/fixtures/reference",
            )
            report = reference.sync_daily(symbol, market, end - timedelta(days=31), end, live=True)
            locator = latest_locator(report.release_id) if report.release_id else None
            if not locator:
                raise ValueError("verified daily market release is unavailable")
            return locator
        from astock.providers.mootdx_fallback import build_intraday_fallback_providers

        sync = MarketSyncService(
            build_intraday_fallback_providers(
                self.objects, self.state, primary_providers=[
                    EastMoney5mProvider(self.objects, self.state),
                    Sina5mProvider(self.objects, self.state),
                ],
            ),
            self.state,
            ParquetMarketStore(runtime / "data" / "parquet", "market_observation"),
            canonical,
        )
        sync.sync_intraday(
            BarRequest(
                symbol=symbol,
                market=market,
                instrument_type=InstrumentType.STOCK,
                frequency=frequency,
                requested_start=as_of - timedelta(days=14),
                requested_end=as_of,
                adjustment_mode=AdjustmentMode.NONE,
            )
        )
        return (
            ScheduledIntradayViews(self.state, self.objects, canonical)
            .latest(
                instrument,
                frequency,
                as_of=self._aware_now(), research_only=True,
            )
            .locator
        )

    def _register_disclosure_batches(
        self,
        batches: list[DisclosureSearchBatch],
    ) -> tuple[str, ...]:
        if not batches:
            raise ValueError("scheduled disclosure enumeration returned no page receipt")
        identifiers: list[str] = []
        for batch in batches:
            snapshot = self.state.get_snapshot(batch.raw_snapshot_id)
            if snapshot is None:
                raise ValueError("scheduled disclosure batch lost its raw snapshot")
            reference = self.objects.put_json(batch.model_dump(mode="json"))
            artifact_id = f"DisclosureSearchBatch:{batch.batch_id}:{snapshot.object_sha256}"
            self.state.register_artifact(
                artifact_id=artifact_id,
                artifact_type="DisclosureSearchBatch",
                schema_version=batch.schema_version,
                object_hash=reference.sha256,
                input_hashes=[
                    snapshot.object_sha256,
                    content_hash(batch.request.model_dump(mode="json")),
                ],
            )
            identifiers.append(artifact_id)
        return tuple(identifiers)

    def _aware_now(self) -> datetime:
        value = self.now()
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled source clock must be timezone-aware")
        return value.astimezone(UTC)

    @staticmethod
    def _security(instrument: str) -> tuple[Market, str]:
        identity = normalized_instrument(instrument)
        parts = identity.split(":")
        if len(parts) != 2 or parts[0] not in {"XSHG", "XSHE", "BJSE"}:
            raise ValueError("scheduled source acquisition requires an explicit A-share security")
        return Market(parts[0]), parts[1]

    @staticmethod
    def _disclosure_exchange(market: Market) -> DisclosureExchange:
        if market is Market.XSHG:
            return DisclosureExchange.SSE
        if market is Market.XSHE:
            return DisclosureExchange.SZSE
        raise ValueError("BJSE official disclosure enumeration is not configured for CNINFO")


__all__ = ["ScheduledSourcePreparationResult", "ScheduledSourcePreparationService"]
