"""Recorded-by-default market-reference synchronization and release service."""

from __future__ import annotations

import base64
import json
import re
import time as _time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

import httpx
import pyarrow.parquet as pq
from pydantic import ValidationError

from astock.core.credentials import credential_is_configured
from astock.core.dataset_contracts import DatasetStatus, assess_daily_coverage
from astock.core.errors import AStockError, LocalSourceDeferred, StorageError
from astock.core.hashing import canonical_json_bytes, content_hash
from astock.core.object_store import ObjectStore
from astock.core.project_root import resolve_project_root
from astock.core.request_budget import RequestBudgetExhausted, is_request_budget_exhausted
from astock.core.source_resilience import (
    SourceCircuitBreaker,
    SourceFailureClass,
    classify_source_error,
    observed_failure_stage,
    scoped_source_capability,
)
from astock.core.state import StateStore
from astock.documents import DisclosureEnumerationProvider
from astock.documents.repository import DocumentRepository
from astock.market_data.official_actions import OfficialActionReview, verify_official_action_review
from astock.market_data.official_calendar import (
    OfficialTradingCalendarResolver,
    load_official_trading_calendar,
)
from astock.market_data.reference_config import (
    MarketReferenceConfig,
    ReferenceRouteStep,
    load_market_reference_config,
)
from astock.market_data.reference_storage import ReferenceParquetStore
from astock.providers.baostock import BaoStockCaptureError, BaoStockReferenceProvider
from astock.providers.bse_official_reference import BseOfficialReferenceProvider
from astock.providers.config import load_provider_registry
from astock.providers.eastmoney_reference import EastMoneyReferenceProvider
from astock.providers.exchange_official_reference import (
    SseOfficialReferenceProvider,
    SzseOfficialReferenceProvider,
)
from astock.providers.http_resilience import retrying_transport
from astock.providers.runtime import ProviderFactory, load_transport_profiles
from astock.providers.sina_reference import SinaReferenceProvider
from astock.providers.symbols import market_from_baostock_code
from astock.providers.tushare_reference import TushareReferenceProvider
from astock.schemas import (
    AdjustmentMode,
    AmountUnit,
    CompletenessSemantics,
    CorporateActionObservation,
    CorporateActionStatus,
    DailyBarObservation,
    DatasetReleaseManifest,
    DisclosureCategory,
    DisclosureExchange,
    DisclosureSearchRequest,
    FetchStatus,
    InstrumentRecord,
    InstrumentType,
    Market,
    MarketCoverageReconciliation,
    OfficialWebDocumentCapture,
    ReferenceBatch,
    ReferenceCoverage,
    ReferenceCoverageStatus,
    ReferenceDatasetKind,
    ReferenceSyncReport,
    SourceClass,
    SourceSnapshot,
    TradingSession,
    UniverseCoverageLevel,
    UniverseDenominatorAuthority,
    VolumeUnit,
)
from astock.schemas.provider import ProviderHealthStatus, ProviderOfficiality

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_EARLIEST_UTC = datetime.min.replace(tzinfo=UTC)
_FULL_MARKET_COVERAGE_RATIO = 0.995
_ROUTE_FAILURE_CODES = {
    "sse-official-master": "SSE_OFFICIAL_MASTER_FAILED",
    "szse-official-master": "SZSE_OFFICIAL_MASTER_FAILED",
    "bse-official-exact": "BSE_OFFICIAL_EXACT_IDENTITY_FAILED",
    "bse-official-master": "BSE_OFFICIAL_MASTER_FAILED",
    "eastmoney-exact": "EASTMONEY_EXACT_IDENTITY_FAILED",
    "sina-exact": "SINA_EXACT_IDENTITY_FAILED",
    "eastmoney-paginated-master": "EASTMONEY_FALLBACK_FAILED",
    "eastmoney-master": "EASTMONEY_MASTER_FAILED",
    "sina-master": "SINA_MASTER_FAILED",
    "eastmoney-daily": "EASTMONEY_FALLBACK_FAILED",
    "sina-daily": "SINA_FALLBACK_FAILED",
}
_ROUTE_FALLBACK_CODES = {
    "bse-official-exact": "BSE_OFFICIAL_USED",
    "bse-official-master": "BSE_OFFICIAL_USED",
    "eastmoney-exact": "EASTMONEY_FALLBACK_USED",
    "sina-exact": "SINA_FALLBACK_USED",
    "eastmoney-paginated-master": "EASTMONEY_FALLBACK_USED",
    "eastmoney-master": "EASTMONEY_FALLBACK_USED",
    "sina-master": "SINA_FALLBACK_USED",
    "eastmoney-daily": "EASTMONEY_FALLBACK_USED",
    "sina-daily": "SINA_FALLBACK_USED",
}


@dataclass(frozen=True)
class _OfficialActionCandidate:
    announcement_id: str
    published_date: date
    report_period: str
    action_type: str
    document_snapshot_id: str
    source_url: str
    available_to_system_at: datetime
    source_id: str = "cninfo-disclosures"


_T = TypeVar("_T")


class MarketReferenceService:
    def __init__(
        self,
        state: StateStore,
        objects: ObjectStore,
        parquet: ReferenceParquetStore,
        fixture_root: Path,
    ) -> None:
        self.state = state
        self.objects = objects.bind_state(state)
        self.parquet = parquet
        self.fixture_root = fixture_root.resolve()
        self.project_root = resolve_project_root(module_file=Path(__file__))
        self.provider_registry = load_provider_registry(
            self.project_root / "configs" / "provider_registry.yaml"
        )
        self.transport_profiles = load_transport_profiles(
            self.project_root / "configs" / "transport_profiles.yaml"
        )
        self.provider_factory = ProviderFactory(
            self.provider_registry,
            self.transport_profiles,
            objects,
            state,
            self.project_root / "tests" / "fixtures",
            fixture_scope=self.fixture_root,
        )
        self.config: MarketReferenceConfig = load_market_reference_config(
            self.project_root / "configs" / "market_reference.yaml",
            self.provider_registry,
        )
        self.official_calendar = OfficialTradingCalendarResolver(
            load_official_trading_calendar(
                self.project_root / "configs" / "official_trading_calendar.yaml"
            ),
            objects,
            state,
        )
        self.source_breaker = SourceCircuitBreaker(state)

    def _capability_route(
        self,
        capability: str,
        *,
        live: bool,
        formal_use: bool = False,
        require_complete: bool = False,
        market: Market | None = None,
    ) -> list[ReferenceRouteStep]:
        """Keep recorded replay deterministic; route live acquisition by capability policy."""

        configured = tuple(
            step for step in self.config.route(capability)
            if step.supports(market) and (
                step.provider_id != "tushare-reference" or (
                    live and credential_is_configured(
                        "TUSHARE_TOKEN", project_root=self.project_root
                    )
                )
            )
        )
        if not configured:
            scope = market.value if market is not None else "GLOBAL"
            raise ValueError(f"No market-reference route for {capability}:{scope}")
        if not live or len(configured) <= 1:
            return list(configured)
        ranked = self.provider_factory.definitions_for_capability(
            capability,
            formal_use=formal_use,
            require_complete=require_complete,
            source_hint=configured[0].provider_id,
        )
        rank_by_provider = {
            definition.provider_id: index for index, definition in enumerate(ranked)
        }
        configured_position = {id(step): index for index, step in enumerate(configured)}
        provider_occurrences: dict[str, int] = {}
        route_stage: dict[int, int] = {}
        for step in configured:
            occurrence = provider_occurrences.get(step.provider_id, 0)
            route_stage[id(step)] = occurrence
            provider_occurrences[step.provider_id] = occurrence + 1
        return sorted(
            configured,
            key=lambda step: (
                route_stage[id(step)],
                0 if step.provider_id == "tushare-reference" and capability in {
                    "instrument.identity", "market.daily_unadjusted", "market.calendar",
                    "corporate_actions.structured_hint",
                } else 1,
                rank_by_provider.get(step.provider_id, len(rank_by_provider)),
                configured_position[id(step)],
            ),
        )

    def _source_attempt_block_reason(
        self,
        provider_id: str,
        capability: str,
        *,
        live: bool,
        breaker_scope: str | None = None,
    ) -> str | None:
        if not live:
            return None
        health = self.provider_factory.capability_health_status(provider_id, capability)
        if health in {
            ProviderHealthStatus.UNAVAILABLE,
            ProviderHealthStatus.CORRUPT,
        }:
            token = provider_id.upper().replace("-", "_")
            return f"{token}_HEALTH_{health.value}"
        breaker_capability = scoped_source_capability(capability, breaker_scope)
        if not self.source_breaker.claim_attempt(provider_id, breaker_capability):
            return f"{provider_id.upper().replace('-', '_')}_CIRCUIT_OPEN"
        return None

    def _source_success(
        self,
        provider_id: str,
        capability: str,
        *,
        live: bool,
        breaker_scope: str | None = None,
    ) -> None:
        if live:
            self.source_breaker.record_success(
                provider_id,
                scoped_source_capability(capability, breaker_scope),
            )

    def _source_failure(
        self,
        provider_id: str,
        capability: str,
        error: BaseException | SourceFailureClass,
        *,
        live: bool,
        breaker_scope: str | None = None,
    ) -> None:
        if not live or isinstance(error, StorageError):
            return
        if isinstance(error, LocalSourceDeferred) or (
            isinstance(error, BaseException) and is_request_budget_exhausted(error)
        ):
            self.source_breaker.defer_attempt(
                provider_id, scoped_source_capability(capability, breaker_scope),
            )
            return
        failure_class = (
            error if isinstance(error, SourceFailureClass) else classify_source_error(error)
        )
        retry_after_seconds: int | None = None
        if isinstance(error, AStockError):
            raw_retry_after = error.details.get("retry_after_seconds")
            if isinstance(raw_retry_after, (int, float)) and not isinstance(raw_retry_after, bool):
                retry_after_seconds = max(0, int(raw_retry_after))
        self.source_breaker.record_failure(
            provider_id,
            scoped_source_capability(capability, breaker_scope),
            failure_class,
            retry_after_seconds=retry_after_seconds,
        )

    def _retry_reference_call(
        self,
        action: Callable[[], _T],
        *,
        live: bool,
        max_attempts: int | None = None,
    ) -> _T:
        attempts = max_attempts or self.config.retry_max_attempts
        last_error: AStockError | None = None
        for attempt in range(attempts):
            try:
                with retrying_transport(attempt > 0):
                    return action()
            except AStockError as exc:
                last_error = exc
                if not live or not exc.retryable or attempt + 1 >= attempts:
                    raise
                _time.sleep(self.config.retry_backoff_seconds * (2**attempt))
        assert last_error is not None
        raise last_error

    def _route_provider(
        self, step: ReferenceRouteStep, capability: str, *, live: bool = False
    ) -> object:
        if self._route_provider_blocked(step, capability, live=live):
            raise ValueError(f"provider blocked by health status: {step.provider_id}")
        return self.provider_factory.create(step.provider_id)

    def _route_provider_blocked(
        self, step: ReferenceRouteStep, capability: str, *, live: bool
    ) -> bool:
        if not live:
            return False
        status = self.provider_factory.capability_health_status(step.provider_id, capability)
        return status in {ProviderHealthStatus.UNAVAILABLE, ProviderHealthStatus.CORRUPT}

    @staticmethod
    def _fetch_tushare_instruments(
        provider: object, market: Market | None, *, symbol: str | None = None, live: bool,
    ) -> tuple[list[InstrumentRecord], SourceSnapshot]:
        if not isinstance(provider, TushareReferenceProvider) or market is None:
            raise ValueError("Tushare instruments require the reference adapter and an exchange")
        return provider.fetch_instruments(market, symbol=symbol, live=live)

    def _run_identity_route_step(
        self,
        step: ReferenceRouteStep,
        symbol: str,
        market: Market,
        *,
        live: bool,
    ) -> tuple[list[InstrumentRecord], list[str], datetime, list[str]]:
        provider = self._route_provider(step, "instrument.identity", live=live)
        if step.operation == "tushare-identity":
            records, snapshot = self._fetch_tushare_instruments(
                provider, market, symbol=symbol, live=live,
            )
            if len(records) != 1:
                return [], [snapshot.snapshot_id], snapshot.available_to_system_at, [
                    "TUSHARE_TARGET_IDENTITY_NOT_FOUND"
                ]
            return records, [snapshot.snapshot_id], snapshot.available_to_system_at, []
        if step.operation == "bse-official-exact":
            if not isinstance(provider, BseOfficialReferenceProvider):
                raise ValueError("bse-official-exact requires a BSE official adapter")
            if market is not Market.BJSE:
                raise ValueError("bse-official-exact is scoped to BJSE")
            payload, snapshot = self._retry_reference_call(
                lambda: provider.fetch_identity(symbol, market, live=live),
                live=live,
            )
            record = _parse_bse_official_identity(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                symbol,
            )
            return [record], [snapshot.snapshot_id], snapshot.available_to_system_at, []
        if step.operation == "baostock-identity":
            if not isinstance(provider, BaoStockReferenceProvider):
                raise ValueError("baostock-identity requires a BaoStock adapter")
            envelope, snapshot = provider.fetch(
                "instrument.master",
                {"symbol": symbol, "market": market.value},
                live=live,
            )
            if not envelope.complete:
                return (
                    [],
                    [snapshot.snapshot_id],
                    snapshot.available_to_system_at,
                    ["BAOSTOCK_INCOMPLETE"],
                )
            parsed = _parse_baostock_instruments(envelope, snapshot.snapshot_id, market)
            records = [
                item
                for item in parsed
                if item.symbol == symbol
                and item.market is market
                and item.instrument_type is InstrumentType.STOCK
            ]
            return (
                records if len(records) == 1 else [],
                [snapshot.snapshot_id],
                snapshot.available_to_system_at,
                [] if len(records) == 1 else ["BAOSTOCK_TARGET_IDENTITY_NOT_FOUND"],
            )
        if step.operation == "eastmoney-exact":
            if not isinstance(provider, EastMoneyReferenceProvider):
                raise ValueError("eastmoney-exact requires an EastMoney reference adapter")
            payload, snapshot = self._retry_reference_call(
                lambda: provider.fetch_identity(symbol, market, live=live),
                live=live,
            )
            record = _parse_eastmoney_identity(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                symbol,
                market,
            )
            return [record], [snapshot.snapshot_id], snapshot.available_to_system_at, []
        if step.operation == "sina-exact":
            if not isinstance(provider, SinaReferenceProvider):
                raise ValueError("sina-exact requires a Sina reference adapter")
            payload, snapshot = self._retry_reference_call(
                lambda: provider.fetch_identity(symbol, market, live=live),
                live=live,
            )
            record = _parse_sina_identity(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                symbol,
                market,
            )
            return [record], [snapshot.snapshot_id], snapshot.available_to_system_at, []
        if step.operation == "eastmoney-paginated-master":
            if not isinstance(provider, EastMoneyReferenceProvider):
                raise ValueError("paginated master requires an EastMoney reference adapter")
            snapshot_ids: list[str] = []
            available_at = _EARLIEST_UTC
            total: int | None = None
            for page in range(1, self.config.identity_search_max_pages + 1):
                payload, snapshot = self._retry_reference_call(
                    lambda current_page=page: provider.fetch_master_page(
                        market, current_page, live=live
                    ),
                    live=live,
                )
                snapshot_ids.append(snapshot.snapshot_id)
                available_at = max(available_at, snapshot.available_to_system_at)
                parsed = _parse_eastmoney_instruments(
                    payload,
                    snapshot.snapshot_id,
                    snapshot.available_to_system_at,
                    market,
                )
                matched = [
                    item
                    for item in parsed
                    if item.symbol == symbol
                    and item.market is market
                    and item.instrument_type is InstrumentType.STOCK
                ]
                if len(matched) == 1:
                    return matched, snapshot_ids, available_at, []
                data = payload.get("data")
                if not isinstance(data, dict):
                    break
                raw_total = data.get("total")
                if isinstance(raw_total, int):
                    total = raw_total
                raw_diff = data.get("diff")
                row_count = len(raw_diff) if isinstance(raw_diff, (list, dict)) else 0
                if row_count == 0 or (total is not None and page * row_count >= total):
                    break
            return [], snapshot_ids, available_at, []
        raise ValueError(f"Unsupported identity route operation: {step.operation}")

    def _run_daily_route_step(
        self,
        step: ReferenceRouteStep,
        symbol: str,
        market: Market,
        start: date,
        end: date,
        *,
        live: bool,
        suspended_sessions: set[date] | None = None,
    ) -> tuple[list[DailyBarObservation], list[str], datetime, list[str], bool]:
        provider = self._route_provider(step, "market.daily_unadjusted", live=live)
        if step.operation == "tushare-daily":
            if not isinstance(provider, TushareReferenceProvider):
                raise ValueError("Tushare daily requires the reference adapter")
            records, snapshot = provider.fetch_daily_records(
                symbol, market, start, end, live=live
            )
            complete = self._daily_window_complete(records, market, start, end)
            return (
                records, [snapshot.snapshot_id], snapshot.available_to_system_at,
                [] if complete else ["TUSHARE_DAILY_WINDOW_INCOMPLETE"], complete,
            )
        if step.operation == "baostock-daily":
            if not isinstance(provider, BaoStockReferenceProvider):
                raise ValueError("baostock-daily requires a BaoStock adapter")
            envelope, snapshot = provider.fetch(
                "market.daily_unadjusted",
                {
                    "symbol": symbol,
                    "market": market.value,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "adjustflag": "3",
                },
                live=live,
            )
            if not envelope.complete:
                return (
                    [],
                    [snapshot.snapshot_id],
                    snapshot.available_to_system_at,
                    ["BAOSTOCK_INCOMPLETE", *_bao_daily_evidence(envelope, snapshot)],
                    False,
                )
            step_suspended: set[date] = set()
            records = _parse_baostock_daily(
                envelope, snapshot.snapshot_id, symbol, market, start, end,
                suspended_sessions=step_suspended,
            )
            if suspended_sessions is not None:
                suspended_sessions.update(step_suspended)
            complete = self._daily_window_complete(records, market, start, end)
            reasons = [] if complete else ["BAOSTOCK_DAILY_WINDOW_INCOMPLETE"]
            return (
                records,
                [snapshot.snapshot_id],
                snapshot.available_to_system_at,
                reasons,
                complete,
            )
        if step.operation == "eastmoney-daily":
            if not isinstance(provider, EastMoneyReferenceProvider):
                raise ValueError("eastmoney-daily requires an EastMoney reference adapter")
            payload, snapshot = self._retry_reference_call(
                lambda: provider.fetch_daily(
                    symbol, market, start.isoformat(), end.isoformat(), live=live
                ),
                live=live,
            )
            records = _parse_eastmoney_daily(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                symbol,
                market,
                start,
                end,
            )
            complete = self._daily_window_complete(records, market, start, end)
            reasons = [] if complete else ["EASTMONEY_DAILY_WINDOW_INCOMPLETE"]
            return (
                records,
                [snapshot.snapshot_id],
                snapshot.available_to_system_at,
                reasons,
                complete,
            )
        if step.operation == "sina-daily":
            if not isinstance(provider, SinaReferenceProvider):
                raise ValueError("sina-daily requires a Sina reference adapter")
            payload, snapshot = self._retry_reference_call(
                lambda: provider.fetch_daily(
                    symbol, market, start.isoformat(), end.isoformat(), live=live
                ),
                live=live,
            )
            records = _parse_sina_daily(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                symbol,
                market,
                start,
                end,
            )
            complete = self._daily_window_complete(records, market, start, end)
            reasons = (
                []
                if complete
                else ["SINA_NO_REQUESTED_DAILY_ROWS"]
                if not records
                else ["SINA_DAILY_WINDOW_INCOMPLETE"]
            )
            return (
                records,
                [snapshot.snapshot_id],
                snapshot.available_to_system_at,
                reasons,
                complete,
            )
        raise ValueError(f"Unsupported daily route operation: {step.operation}")

    def _prelisting_daily(
        self, symbol: str, market: Market, start: date, end: date,
    ) -> ReferenceSyncReport | None:
        scope = f"{market.value}:{symbol}"
        row = self.state.get_market_reference_release(ReferenceDatasetKind.INSTRUMENT_MASTER, scope)
        if row is None or _is_legacy_release_row(row):
            return None
        manifest = self._verified_manifest(row)
        if manifest.coverage.record_count != 1 or len(manifest.canonical_files) != 1:
            return None
        path = self.parquet.root / manifest.canonical_files[0].path
        raw = pq.ParquetFile(path).read(columns=["record_json"]).column(0)[0].as_py()
        identity = InstrumentRecord.model_validate_json(raw)
        if (identity.instrument_id != scope or not identity.listing_date
                or end >= identity.listing_date):
            return None
        reason = "BEFORE_VERIFIED_LISTING_DATE"
        return ReferenceSyncReport(
            schema_version="reference-sync-report-v2", created_at=manifest.available_to_system_at,
            command="sync-daily",
            status=ReferenceCoverageStatus.EMPTY,
            dataset_kind=ReferenceDatasetKind.DAILY_UNADJUSTED,
            scope_key=scope, provider_id=manifest.provider_id,
            raw_snapshot_ids=manifest.raw_snapshot_ids,
            coverage=ReferenceCoverage(
                created_at=manifest.available_to_system_at,
                requested_start=start, requested_end=end,
                record_count=0, status=ReferenceCoverageStatus.EMPTY, reason_codes=[reason],
            ), reason_codes=[reason],
        )

    def _daily_snapshot_reasons(self, snapshot_ids: list[str], complete: bool) -> list[str]:
        if complete:
            return []
        return [
            "D1_RAW:" + snapshot.fetch_status.value
            for key in snapshot_ids if (snapshot := self.state.get_snapshot(key)) is not None
        ]

    def _record_daily_outcome(
        self, provider_id: str, reasons: list[str], observed: set[date],
        expected: tuple[date, ...] | None, suspended: set[date], *, live: bool,
    ) -> None:
        if not live or "D1_STAGE:LOCAL" in reasons:
            return
        failure = _daily_failure_class(reasons)
        if failure is not None:
            self._source_failure(provider_id, "market.daily_unadjusted", failure, live=True)
        elif expected is not None and set(expected) <= observed | suspended:
            self._source_success(provider_id, "market.daily_unadjusted", live=True)
        elif any(datetime.combine(day, time(15), tzinfo=_SHANGHAI) <= datetime.now(UTC)
                 for day in set(expected or ()) - observed - suspended):
            self._source_failure(provider_id, "market.daily_unadjusted",
                                 SourceFailureClass.COVERAGE_INCOMPLETE, live=True)

    def _daily_window_complete(
        self,
        records: list[DailyBarObservation],
        market: Market,
        start: date,
        end: date,
    ) -> bool:
        if not records:
            return False
        exchange = self.official_calendar.config.quote_exchange(market, records[0].symbol)
        expected = self.official_calendar.config.open_dates(exchange, start, end)
        if not expected:
            return False
        observed = tuple(item.session_date for item in records)
        return observed == expected

    def _previous_amount_disputes(
        self, symbol: str, market: Market, start: date, end: date,
    ) -> set[date]:
        # These registered reason codes only locate sessions. The exact raw
        # secondary is verified and compared again before changing a current row.
        prefix = "DAILY_AMOUNT_CONFLICT_UNAVAILABLE:eastmoney-reference:"
        with self.state.connect() as connection:
            rows = connection.execute(
                "SELECT DISTINCT reason.value FROM market_reference_release r "
                "JOIN json_each(r.coverage_json, '$.reason_codes') reason "
                "WHERE r.dataset_kind=? AND r.scope_key=? AND reason.value GLOB ?",
                (ReferenceDatasetKind.DAILY_UNADJUSTED.value,
                 f"{market.value}:{symbol}", prefix + "*"),
            ).fetchall()
        days = {date.fromisoformat(str(row[0]).removeprefix(prefix)) for row in rows}
        return {day for day in days if start <= day <= end}

    def _frozen_daily_window(
        self, provider_id: str, symbol: str, market: Market, start: date, end: date,
    ) -> list[DailyBarObservation]:
        first, last = start.isoformat(), end.isoformat()
        request: dict[str, object] = {
            "symbol": symbol, "market": market.value, "start": first, "end": last,
        }
        if provider_id == "eastmoney-reference":
            query = EastMoneyReferenceProvider.daily_query(symbol, market, first, last)
            url = str(httpx.URL(EastMoneyReferenceProvider.daily_endpoint, params=query))
            request.update(fqt=0, volume_unit="LOT_100_SHARES")
            parse = _parse_eastmoney_daily
        elif provider_id == "sina-reference":
            query = SinaReferenceProvider.daily_query(symbol, market)
            url = str(httpx.URL(SinaReferenceProvider.daily_endpoint, params=query))
            request.update(scale=240, adjustment="NONE", volume_unit="SHARE")
            parse = _parse_sina_daily
        else:
            return []
        with self.state.connect() as connection:
            rows = connection.execute(
                "SELECT i.snapshot_id FROM source_snapshot_index i "
                "JOIN source_snapshot_detail d ON d.snapshot_id=i.snapshot_id "
                "WHERE i.source_id=? AND d.source_url=? AND i.fetch_status=? "
                "ORDER BY i.availability_at DESC,i.snapshot_id DESC LIMIT 3",
                (provider_id, url, FetchStatus.SUCCEEDED.value),
            ).fetchall()
        for row in rows:
            snapshot = self.state.get_snapshot(str(row["snapshot_id"]))
            if snapshot is None or snapshot.available_to_system_at > datetime.now(UTC):
                continue
            if (
                snapshot.snapshot_id != f"{provider_id}:{snapshot.object_sha256}"
                or not self.objects.verify(snapshot.object_sha256)
            ):
                raise ValueError("frozen daily shadow snapshot integrity failure")
            try:
                payload = json.loads(self.objects.get_bytes(snapshot.object_sha256))
                if not isinstance(payload, dict):
                    continue
                payload["_astock_request"] = request
                bars = parse(
                    payload, snapshot.snapshot_id, snapshot.available_to_system_at,
                    symbol, market, start, end,
                )
            except (ValueError, KeyError, TypeError):
                continue
            if bars:
                return bars
        return []

    def _prior_daily_windows(
        self, route: list[ReferenceRouteStep], observed: dict[str, list[DailyBarObservation]],
        symbol: str, market: Market, start: date, end: date,
    ) -> dict[str, list[DailyBarObservation]]:
        verified = {}
        for step in route:
            if step.provider_id in observed:
                continue
            bars = self._frozen_daily_window(step.provider_id, symbol, market, start, end)
            if self._daily_window_complete(bars, market, start, end):
                verified[step.provider_id] = bars
        return verified

    def _frozen_eastmoney_daily(
        self, symbol: str, market: Market, session: date,
    ) -> DailyBarObservation | None:
        bars = self._frozen_daily_window("eastmoney-reference", symbol, market, session, session)
        return bars[0] if len(bars) == 1 and bars[0].session_date == session else None

    def _validate_latest_daily_shadow(
        self,
        *,
        route: list[ReferenceRouteStep],
        selected_step_index: int,
        primary_provider_id: str,
        primary_records: list[DailyBarObservation],
        observed_by_provider: dict[str, list[DailyBarObservation]],
        attempted_provider_ids: set[str],
        symbol: str,
        market: Market,
        suspended_sessions: set[date] | None = None,
    ) -> tuple[bool, list[str], datetime, list[str]]:
        latest = max(primary_records, key=lambda item: item.session_date)
        daily_volume_quantums = {
            step.provider_id: step.daily_volume_quantum_shares for step in route
        }
        for provider_id, observed in observed_by_provider.items():
            if provider_id == primary_provider_id:
                continue
            shadow = next(
                (item for item in observed if item.session_date == latest.session_date),
                None,
            )
            if shadow is None:
                continue
            if _daily_bars_conflict(
                latest,
                shadow,
                primary_volume_quantum_shares=daily_volume_quantums.get(primary_provider_id, 1),
                secondary_volume_quantum_shares=daily_volume_quantums.get(provider_id, 1),
            ):
                return (
                    True,
                    [],
                    _EARLIEST_UTC,
                    [f"OHLCV_CONFLICTED:{primary_provider_id}:{provider_id}"],
                )
            reasons = _reconcile_daily_auxiliary(primary_records, latest, shadow, provider_id)
            return False, [], _EARLIEST_UTC, reasons

        validation_snapshots: list[str] = []
        validation_reasons: list[str] = []
        validation_available = _EARLIEST_UTC
        for step in route[selected_step_index + 1 :]:
            if (
                step.provider_id == primary_provider_id
                or step.provider_id in attempted_provider_ids
            ):
                continue
            block_reason = self._source_attempt_block_reason(
                step.provider_id,
                "market.daily_unadjusted",
                live=True,
            )
            if block_reason is not None:
                validation_reasons.append(block_reason)
                continue
            try:
                (
                    shadow_records,
                    shadow_snapshots,
                    shadow_available,
                    shadow_reasons,
                    _shadow_complete,
                ) = self._run_daily_route_step(
                    step,
                    symbol,
                    market,
                    latest.session_date,
                    latest.session_date,
                    live=True,
                    suspended_sessions=suspended_sessions,
                )
            except (
                AStockError,
                BaoStockCaptureError,
                KeyError,
                OSError,
                ValueError,
                ValidationError,
            ) as exc:
                snapshot = getattr(exc, "snapshot", None)
                if snapshot is not None:
                    validation_snapshots.append(snapshot.snapshot_id)
                    validation_available = max(
                        validation_available,
                        snapshot.available_to_system_at,
                    )
                validation_reasons.append("D1_STAGE:" + observed_failure_stage(exc))
                validation_reasons.append(
                    _ROUTE_FAILURE_CODES.get(
                        step.operation,
                        f"{step.operation.upper().replace('-', '_')}_FAILED",
                    )
                )
                self._source_failure(
                    step.provider_id,
                    "market.daily_unadjusted",
                    exc,
                    live=True,
                )
                continue
            validation_snapshots.extend(shadow_snapshots)
            validation_available = max(validation_available, shadow_available)
            shadow_reasons.extend(self._daily_snapshot_reasons(shadow_snapshots, _shadow_complete))
            validation_reasons.extend(shadow_reasons)
            self._record_daily_outcome(
                step.provider_id, shadow_reasons, {bar.session_date for bar in shadow_records},
                (latest.session_date,), suspended_sessions or set(), live=True,
            )
            if suspended_sessions is not None and latest.session_date in suspended_sessions:
                validation_reasons.append("OHLCV_SUSPENSION_CONFLICTED")
                return True, validation_snapshots, validation_available, validation_reasons
            shadow = next(
                (item for item in shadow_records if item.session_date == latest.session_date),
                None,
            )
            if shadow is None:
                continue
            if _daily_bars_conflict(
                latest,
                shadow,
                primary_volume_quantum_shares=daily_volume_quantums.get(primary_provider_id, 1),
                secondary_volume_quantum_shares=daily_volume_quantums.get(step.provider_id, 1),
            ):
                validation_reasons.append(
                    f"OHLCV_CONFLICTED:{primary_provider_id}:{step.provider_id}"
                )
                return True, validation_snapshots, validation_available, validation_reasons
            validation_reasons.extend(
                _reconcile_daily_auxiliary(primary_records, latest, shadow, step.provider_id)
            )
            return False, validation_snapshots, validation_available, validation_reasons

        validation_reasons.append("OHLCV_SECONDARY_VALIDATION_UNAVAILABLE")
        return False, validation_snapshots, validation_available, validation_reasons

    def _run_master_route_step(
        self,
        step: ReferenceRouteStep,
        market: Market | None,
        *,
        live: bool,
    ) -> tuple[list[InstrumentRecord], list[str], datetime, list[str], bool]:
        provider = self._route_provider(step, "instrument.master", live=live)
        if step.operation == "tushare-master":
            records, snapshot = self._fetch_tushare_instruments(provider, market, live=live)
            # An API row count alone is not an official market denominator.
            return (
                records, [snapshot.snapshot_id], snapshot.available_to_system_at,
                ["TUSHARE_MASTER_COVERAGE_UNPROVEN"], False,
            )
        if step.operation in {"sse-official-master", "szse-official-master"}:
            expected_market = (
                Market.XSHG if step.operation == "sse-official-master" else Market.XSHE
            )
            expected_type = (
                SseOfficialReferenceProvider
                if step.operation == "sse-official-master"
                else SzseOfficialReferenceProvider
            )
            if not isinstance(provider, expected_type) or market is not expected_market:
                raise ValueError(
                    f"{step.operation} requires its matching official exchange adapter"
                )
            payload, snapshot = provider.fetch_master(expected_market, live=live)
            records = _parse_exchange_official_master(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                provider.provider_id,
                expected_market,
            )
            snapshots = [snapshot.snapshot_id]
            available_at = snapshot.available_to_system_at
            if live:
                raw_snapshot_ids = payload.get("raw_snapshot_ids")
                if not isinstance(raw_snapshot_ids, list) or not raw_snapshot_ids:
                    raise ValueError("Official exchange master raw lineage is incomplete")
                verified: list[str] = []
                for raw_snapshot_id in raw_snapshot_ids:
                    if not isinstance(raw_snapshot_id, str):
                        raise ValueError("Official exchange master raw lineage is malformed")
                    raw_snapshot = self.state.get_snapshot(raw_snapshot_id)
                    if (
                        raw_snapshot is None
                        or raw_snapshot.source_id != provider.provider_id
                        or not self.objects.verify(raw_snapshot.object_sha256)
                    ):
                        raise ValueError(
                            "Official exchange master raw snapshot failed verification"
                        )
                    verified.append(raw_snapshot_id)
                    available_at = max(
                        available_at, raw_snapshot.available_to_system_at
                    )
                snapshots = [*verified, snapshot.snapshot_id]
            complete = (
                payload.get("complete") is True
                and int(str(payload.get("coverage_denominator", -1))) == len(records)
                and int(str(payload.get("total", -1))) == len(records)
            )
            reason_prefix = "SSE" if expected_market is Market.XSHG else "SZSE"
            return (
                records,
                snapshots,
                available_at,
                [f"{reason_prefix}_OFFICIAL_UNIVERSE_PROOF_USED"],
                complete,
            )
        if step.operation == "bse-official-master":
            if not isinstance(provider, BseOfficialReferenceProvider):
                raise ValueError("bse-official-master requires a BSE official adapter")
            if market is not Market.BJSE:
                raise ValueError("bse-official-master is scoped to BJSE")
            payload, snapshot = provider.fetch_master(market, live=live)
            records = _parse_bse_official_master(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
            )
            page_snapshot_ids = payload.get("page_snapshot_ids")
            snapshots = [snapshot.snapshot_id]
            available_at = snapshot.available_to_system_at
            if live:
                if not isinstance(page_snapshot_ids, list) or len(page_snapshot_ids) != int(
                    str(payload.get("page_count", -1))
                ):
                    raise ValueError("BSE official master page lineage is incomplete")
                verified: list[str] = []
                for raw_snapshot_id in page_snapshot_ids:
                    if not isinstance(raw_snapshot_id, str):
                        raise ValueError("BSE official master page lineage is malformed")
                    page_snapshot = self.state.get_snapshot(raw_snapshot_id)
                    if (
                        page_snapshot is None
                        or page_snapshot.source_id != provider.provider_id
                        or not self.objects.verify(page_snapshot.object_sha256)
                    ):
                        raise ValueError("BSE official master page snapshot failed verification")
                    verified.append(raw_snapshot_id)
                    available_at = max(available_at, page_snapshot.available_to_system_at)
                snapshots = [*verified, snapshot.snapshot_id]
            complete = (
                payload.get("complete") is True
                and int(str(payload.get("coverage_denominator", -1))) == len(records)
                and int(str(payload.get("total", -1))) == len(records)
            )
            return (
                records,
                snapshots,
                available_at,
                ["BSE_OFFICIAL_UNIVERSE_PROOF_USED"],
                complete,
            )
        if step.operation == "baostock-master":
            if not isinstance(provider, BaoStockReferenceProvider):
                raise ValueError("baostock-master requires a BaoStock adapter")
            request = {"market": market.value} if market else {}
            envelope, snapshot = provider.fetch("instrument.master", request, live=live)
            if not envelope.complete:
                return (
                    [],
                    [snapshot.snapshot_id],
                    snapshot.available_to_system_at,
                    ["BAOSTOCK_INCOMPLETE"],
                    False,
                )
            records = _parse_baostock_instruments(envelope, snapshot.snapshot_id, market)
            return records, [snapshot.snapshot_id], snapshot.available_to_system_at, [], True
        if step.operation == "eastmoney-master":
            if not isinstance(provider, EastMoneyReferenceProvider):
                raise ValueError("eastmoney-master requires an EastMoney reference adapter")
            payload, snapshot = self._retry_reference_call(
                lambda: provider.fetch_master(market, live=live),
                live=live,
            )
            records = _parse_eastmoney_instruments(
                payload,
                snapshot.snapshot_id,
                snapshot.available_to_system_at,
                market,
            )
            coverage_ratio = _eastmoney_master_coverage_ratio(payload, len(records))
            complete = coverage_ratio is not None and coverage_ratio >= _FULL_MARKET_COVERAGE_RATIO
            reasons = [] if complete else ["EASTMONEY_MASTER_COVERAGE_UNPROVEN"]
            return (
                records,
                [snapshot.snapshot_id],
                snapshot.available_to_system_at,
                reasons,
                complete,
            )
        if step.operation == "sina-master":
            return self._run_sina_master_route(provider, market, live=live)
        raise ValueError(f"Unsupported master route operation: {step.operation}")

    @staticmethod
    def _run_sina_master_route(
        provider: object, market: Market | None, *, live: bool,
    ) -> tuple[list[InstrumentRecord], list[str], datetime, list[str], bool]:
        if not isinstance(provider, SinaReferenceProvider):
            raise ValueError("sina-master requires a Sina reference adapter")
        if market is None:
            raise ValueError("sina-master requires an explicit market")
        payload, snapshot = provider.fetch_master(market, live=live)
        records = _parse_sina_master(
            payload,
            snapshot.snapshot_id,
            snapshot.available_to_system_at,
            market,
        )
        coverage_ratio = _sina_master_coverage_ratio(payload, len(records))
        complete = coverage_ratio is not None and coverage_ratio >= _FULL_MARKET_COVERAGE_RATIO
        reasons = [] if complete else ["SINA_MASTER_COVERAGE_UNPROVEN"]
        return records, [snapshot.snapshot_id], snapshot.available_to_system_at, reasons, complete

    def _run_calendar_route_step(
        self,
        step: ReferenceRouteStep,
        exchange: Market,
        start: date,
        end: date,
        *,
        live: bool,
    ) -> tuple[list[TradingSession], list[str], datetime, list[str], bool]:
        provider = self._route_provider(step, "market.calendar", live=live)
        if step.operation == "tushare-calendar" and isinstance(provider, TushareReferenceProvider):
            records, snapshot = provider.fetch_calendar(exchange, start, end, live=live)
            complete = len(records) == (end - start).days + 1
            reasons = [] if complete else ["CALENDAR_RANGE_INCOMPLETE"]
            return (
                records, [snapshot.snapshot_id], snapshot.available_to_system_at, reasons, complete,
            )
        if step.operation != "baostock-calendar" or not isinstance(
            provider, BaoStockReferenceProvider
        ):
            raise ValueError(f"Unsupported calendar route operation: {step.operation}")
        envelope, snapshot = provider.fetch(
            "market.calendar",
            {
                "exchange": exchange.value,
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
            live=live,
        )
        records = _parse_baostock_calendar(
            envelope,
            snapshot.snapshot_id,
            exchange,
            snapshot.available_to_system_at,
            start,
            end,
        )
        expected_dates = (end - start).days + 1
        complete = envelope.complete and len(records) == expected_dates
        reasons = [] if complete else ["CALENDAR_RANGE_INCOMPLETE"]
        return records, [snapshot.snapshot_id], snapshot.available_to_system_at, reasons, complete

    def sync_instruments(
        self, market: Market | None = None, *, live: bool = False
    ) -> ReferenceSyncReport:
        route = self._capability_route(
            "instrument.master",
            live=live,
            formal_use=True,
            require_complete=True,
            market=market,
        )
        records: list[InstrumentRecord] = []
        reasons: list[str] = []
        snapshot_ids: list[str] = []
        available_at = _EARLIEST_UTC
        provider_id = route[0].provider_id
        selected_provider_id = provider_id
        selected_step_index = 0
        complete = False
        breaker_scope = market.value if market is not None else "ALL"
        for step_index, step in enumerate(route):
            provider_id = step.provider_id
            block_reason = self._source_attempt_block_reason(
                provider_id,
                "instrument.master",
                live=live,
                breaker_scope=breaker_scope,
            )
            if block_reason is not None:
                reasons.append(block_reason)
                continue
            try:
                step_records, step_snapshots, step_available, step_reasons, step_complete = (
                    self._run_master_route_step(step, market, live=live)
                )
            except (
                AStockError,
                BaoStockCaptureError,
                httpx.HTTPError,
                KeyError,
                OSError,
                ValueError,
                ValidationError,
            ) as exc:
                snapshot = getattr(exc, "snapshot", None)
                if snapshot is not None:
                    snapshot_ids.append(snapshot.snapshot_id)
                    available_at = max(available_at, snapshot.available_to_system_at)
                failure_code = getattr(exc, "failure_code", None)
                reasons.append(
                    str(failure_code)
                    if failure_code
                    else _ROUTE_FAILURE_CODES.get(
                        step.operation,
                        f"{step.operation.upper().replace('-', '_')}_FAILED",
                    )
                )
                self._source_failure(
                    provider_id,
                    "instrument.master",
                    exc,
                    live=live,
                    breaker_scope=breaker_scope,
                )
                continue
            snapshot_ids.extend(step_snapshots)
            available_at = max(available_at, step_available)
            reasons.extend(step_reasons)
            if step_records and live and market is not None:
                minimum_records = self.config.minimum_instrument_records[market]
                if len(step_records) < minimum_records:
                    provider_code = step.provider_id.upper().replace("-", "_")
                    reasons.append(f"{provider_code}_MASTER_BELOW_MINIMUM_COVERAGE")
                    self._source_failure(
                        provider_id,
                        "instrument.master",
                        SourceFailureClass.COVERAGE_INCOMPLETE,
                        live=live,
                        breaker_scope=breaker_scope,
                    )
                    continue
            if step_records:
                if not step_complete:
                    self._source_failure(
                        provider_id,
                        "instrument.master",
                        SourceFailureClass.COVERAGE_INCOMPLETE,
                        live=live,
                        breaker_scope=breaker_scope,
                    )
                    if len(step_records) > len(records):
                        records = step_records
                        selected_provider_id = provider_id
                        selected_step_index = step_index
                    continue
                self._source_success(
                    provider_id,
                    "instrument.master",
                    live=live,
                    breaker_scope=breaker_scope,
                )
                records = step_records
                selected_provider_id = provider_id
                selected_step_index = step_index
                complete = True
                break
        if records and selected_step_index > 0:
            selected_step = route[selected_step_index]
            reasons.append(
                _ROUTE_FALLBACK_CODES.get(
                    selected_step.operation,
                    f"{selected_step.provider_id.upper().replace('-', '_')}_FALLBACK_USED",
                )
            )
        provider_id = selected_provider_id
        scope = market.value if market else "ALL"
        return self._release(
            command="sync-instruments",
            dataset_kind=ReferenceDatasetKind.INSTRUMENT_MASTER,
            scope_key=scope,
            provider_id=provider_id,
            raw_snapshot_ids=list(dict.fromkeys(snapshot_ids)),
            records=records,
            requested_start=None,
            requested_end=None,
            available_at=available_at,
            complete=complete,
            reasons=list(dict.fromkeys(reasons)),
            failed=not records,
        )

    def sync_instrument_identity(
        self,
        symbol: str,
        market: Market,
        *,
        live: bool = False,
    ) -> ReferenceSyncReport:
        if market is Market.INDEX:
            raise ValueError("instrument identity requires an equity market")
        route = self._capability_route(
            "instrument.identity",
            live=live,
            formal_use=True,
            require_complete=True,
            market=market,
        )
        records: list[InstrumentRecord] = []
        reasons: list[str] = []
        snapshot_ids: list[str] = []
        available_at = _EARLIEST_UTC
        provider_id = route[0].provider_id
        for step_index, step in enumerate(route):
            provider_id = step.provider_id
            block_reason = self._source_attempt_block_reason(
                provider_id,
                "instrument.identity",
                live=live,
                breaker_scope=step.operation,
            )
            if block_reason is not None:
                reasons.append(block_reason)
                continue
            try:
                step_records, step_snapshots, step_available, step_reasons = (
                    self._run_identity_route_step(step, symbol, market, live=live)
                )
            except (
                AStockError,
                BaoStockCaptureError,
                KeyError,
                OSError,
                ValueError,
                ValidationError,
            ) as exc:
                snapshot = getattr(exc, "snapshot", None)
                if snapshot is not None:
                    snapshot_ids.append(snapshot.snapshot_id)
                    available_at = max(available_at, snapshot.available_to_system_at)
                failure_code = getattr(exc, "failure_code", None)
                reasons.append(
                    str(failure_code)
                    if failure_code
                    else _ROUTE_FAILURE_CODES.get(
                        step.operation,
                        f"{step.operation.upper().replace('-', '_')}_FAILED",
                    )
                )
                self._source_failure(
                    provider_id,
                    "instrument.identity",
                    exc,
                    live=live,
                    breaker_scope=step.operation,
                )
                continue
            snapshot_ids.extend(step_snapshots)
            available_at = max(available_at, step_available)
            reasons.extend(step_reasons)
            if step_records:
                self._source_success(
                    provider_id,
                    "instrument.identity",
                    live=live,
                    breaker_scope=step.operation,
                )
                records = step_records
                if step_index > 0:
                    reasons.append(
                        _ROUTE_FALLBACK_CODES.get(
                            step.operation,
                            f"{step.provider_id.upper().replace('-', '_')}_FALLBACK_USED",
                        )
                    )
                break
        if not records:
            reasons.append("TARGET_INSTRUMENT_IDENTITY_NOT_FOUND")
        return self._release(
            command="sync-instrument-identity",
            dataset_kind=ReferenceDatasetKind.INSTRUMENT_MASTER,
            scope_key=f"{market.value}:{symbol}",
            provider_id=provider_id,
            raw_snapshot_ids=list(dict.fromkeys(snapshot_ids)),
            records=records,
            requested_start=None,
            requested_end=None,
            available_at=available_at,
            complete=len(records) == 1,
            reasons=list(dict.fromkeys(reasons)),
            failed=not records,
        )

    def sync_calendar(
        self,
        exchange: Market,
        start: date,
        end: date,
        *,
        live: bool = False,
        official_search_completed: bool = False,
    ) -> ReferenceSyncReport:
        if exchange is Market.INDEX:
            raise ValueError("INDEX is not an exchange calendar")
        calendar_policy = self.official_calendar.config.policy
        if live and calendar_policy.runtime_priority == "LOCAL_OFFICIAL_FIRST":
            official = self.official_calendar.materialize(exchange, start, end)
            if official is not None:
                records, snapshot = official
                return self._release(
                    command="sync-calendar",
                    dataset_kind=ReferenceDatasetKind.TRADING_CALENDAR,
                    scope_key=exchange.value,
                    provider_id=self.official_calendar.source_id,
                    raw_snapshot_ids=[snapshot.snapshot_id],
                    records=records,
                    requested_start=start,
                    requested_end=end,
                    available_at=snapshot.available_to_system_at,
                    complete=len(records) == (end - start).days + 1,
                    reasons=["OFFICIAL_NOTICE_CALENDAR_USED"],
                    failed=False,
                )
            if (
                calendar_policy.configured_year_missing_action
                == "SEARCH_OFFICIAL_THEN_API_FALLBACK"
                and calendar_policy.search_refresh_allowed
                and not official_search_completed
            ):
                recovery_reasons = [
                    "OFFICIAL_CALENDAR_YEAR_NOT_CONFIGURED",
                    "AUTHORITATIVE_SEARCH_REQUIRED",
                ]
                if calendar_policy.search_must_use_authoritative_domains:
                    recovery_reasons.append("AUTHORITATIVE_DOMAIN_ONLY")
                return self._release(
                    command="sync-calendar",
                    dataset_kind=ReferenceDatasetKind.TRADING_CALENDAR,
                    scope_key=exchange.value,
                    provider_id=self.official_calendar.source_id,
                    raw_snapshot_ids=[],
                    records=[],
                    requested_start=start,
                    requested_end=end,
                    available_at=datetime.now(UTC),
                    complete=False,
                    reasons=recovery_reasons,
                    failed=True,
                )
            if not calendar_policy.api_fallback_allowed:
                return self._release(
                    command="sync-calendar",
                    dataset_kind=ReferenceDatasetKind.TRADING_CALENDAR,
                    scope_key=exchange.value,
                    provider_id=self.official_calendar.source_id,
                    raw_snapshot_ids=[],
                    records=[],
                    requested_start=start,
                    requested_end=end,
                    available_at=datetime.now(UTC),
                    complete=False,
                    reasons=["OFFICIAL_CALENDAR_YEAR_NOT_CONFIGURED", "API_FALLBACK_DISABLED"],
                    failed=True,
                )
        route = self._capability_route(
            "market.calendar",
            live=live,
            formal_use=True,
            require_complete=True,
            market=exchange,
        )
        reasons: list[str] = []
        snapshot_ids: list[str] = []
        records: list[TradingSession] = []
        available_at = _EARLIEST_UTC
        provider_id = route[0].provider_id
        complete = False
        for step in route:
            provider_id = step.provider_id
            block_reason = self._source_attempt_block_reason(
                provider_id,
                "market.calendar",
                live=live,
            )
            if block_reason is not None:
                reasons.append(block_reason)
                continue
            try:
                (
                    step_records,
                    step_snapshots,
                    step_available,
                    step_reasons,
                    step_complete,
                ) = self._run_calendar_route_step(step, exchange, start, end, live=live)
            except (
                AStockError,
                BaoStockCaptureError,
                KeyError,
                ValueError,
                ValidationError,
            ) as exc:
                snapshot = getattr(exc, "snapshot", None)
                if snapshot is not None:
                    snapshot_ids.append(snapshot.snapshot_id)
                    available_at = max(available_at, snapshot.available_to_system_at)
                failure_code = getattr(exc, "failure_code", None)
                reasons.append(
                    str(failure_code)
                    if failure_code
                    else _ROUTE_FAILURE_CODES.get(
                        step.operation,
                        f"{step.operation.upper().replace('-', '_')}_FAILED",
                    )
                )
                self._source_failure(provider_id, "market.calendar", exc, live=live)
                continue
            snapshot_ids.extend(step_snapshots)
            available_at = max(available_at, step_available)
            reasons.extend(step_reasons)
            if not step_records:
                continue
            records = step_records
            complete = step_complete
            if complete:
                self._source_success(provider_id, "market.calendar", live=live)
            else:
                self._source_failure(
                    provider_id,
                    "market.calendar",
                    SourceFailureClass.COVERAGE_INCOMPLETE,
                    live=live,
                )
            break
        return self._release(
            command="sync-calendar",
            dataset_kind=ReferenceDatasetKind.TRADING_CALENDAR,
            scope_key=exchange.value,
            provider_id=provider_id,
            raw_snapshot_ids=list(dict.fromkeys(snapshot_ids)),
            records=records,
            requested_start=start,
            requested_end=end,
            available_at=available_at,
            complete=complete,
            reasons=list(dict.fromkeys(reasons)),
            failed=not records,
        )

    def _reconcile_frozen_daily_sessions(
        self,
        symbol: str,
        market: Market,
        start: date,
        end: date,
        route: list[ReferenceRouteStep],
        provider_id: str,
        records: list[DailyBarObservation],
        snapshot_ids: list[str],
        reasons: list[str],
    ) -> tuple[bool, datetime]:
        available_at = _EARLIEST_UTC
        latest_day = max(record.session_date for record in records)
        disputed = self._previous_amount_disputes(symbol, market, start, end)
        quantums = {step.provider_id: step.daily_volume_quantum_shares for step in route}
        for record in records:
            if record.session_date != latest_day and record.session_date not in disputed:
                continue
            frozen = self._frozen_eastmoney_daily(symbol, market, record.session_date)
            if frozen is None:
                if record.session_date in disputed:
                    raise ValueError("previously disputed daily source cannot be verified")
                continue
            if (
                frozen.source_snapshot_id in snapshot_ids
                and record.session_date == latest_day
            ):
                continue
            snapshot_ids.append(frozen.source_snapshot_id)
            available_at = max(available_at, frozen.available_to_system_at)
            reasons.append("DAILY_SECONDARY_FROZEN_SESSION_REUSED")
            if _daily_bars_conflict(
                record, frozen, primary_volume_quantum_shares=quantums[provider_id],
                secondary_volume_quantum_shares=quantums["eastmoney-reference"],
            ):
                reasons.append(f"OHLCV_CONFLICTED:{provider_id}:eastmoney-reference")
                return True, available_at
            reasons.extend(_reconcile_daily_auxiliary(
                records, record, frozen, "eastmoney-reference",
            ))
        return False, available_at

    def sync_daily(
        self,
        symbol: str,
        market: Market,
        start: date,
        end: date,
        *,
        live: bool = False,
    ) -> ReferenceSyncReport:
        if end < start:
            raise ValueError("daily reference end precedes start")
        exchange = self.official_calendar.config.quote_exchange(market, symbol)
        expected = self.official_calendar.config.open_dates(exchange, start, end)
        if expected == () and end <= datetime.now(UTC).astimezone(_SHANGHAI).date():
            calendar = self.official_calendar.materialize(exchange, start, end)
            if calendar is None:
                raise ValueError("official calendar unexpectedly unavailable")
            _, snapshot = calendar
            return self._release(
                command="sync-daily", dataset_kind=ReferenceDatasetKind.DAILY_UNADJUSTED,
                scope_key=f"{market.value}:{symbol}", provider_id=snapshot.source_id,
                raw_snapshot_ids=[snapshot.snapshot_id], records=[],
                requested_start=start, requested_end=end,
                available_at=snapshot.available_to_system_at, complete=True,
                reasons=["OFFICIAL_MARKET_CLOSED_NO_PRICE_FILL"],
            )
        prelisting = self._prelisting_daily(symbol, market, start, end)
        if prelisting is not None:
            return prelisting
        route = self._capability_route(
            "market.daily_unadjusted",
            live=live,
            formal_use=True,
            require_complete=True,
            market=market,
        )
        records: list[DailyBarObservation] = []
        reasons: list[str] = []
        snapshot_ids: list[str] = []
        available_at = _EARLIEST_UTC
        provider_id = route[0].provider_id
        complete = False
        selected_step_index: int | None = None
        best_partial: tuple[int, ReferenceRouteStep, list[DailyBarObservation]] | None = None
        observed_by_provider: dict[str, list[DailyBarObservation]] = {}
        attempted_provider_ids: set[str] = set()
        suspended_sessions: set[date] = set()
        outcomes: list[tuple[str, list[str], set[date]]] = []
        for step_index, step in enumerate(route):
            provider_id = step.provider_id
            attempted_provider_ids.add(provider_id)
            block_reason = self._source_attempt_block_reason(
                provider_id,
                "market.daily_unadjusted",
                live=live,
            )
            if block_reason is not None:
                reasons.append(block_reason)
                continue
            try:
                (
                    step_records,
                    step_snapshots,
                    step_available,
                    step_reasons,
                    step_complete,
                ) = self._run_daily_route_step(
                    step, symbol, market, start, end, live=live,
                    suspended_sessions=suspended_sessions,
                )
            except (
                AStockError,
                BaoStockCaptureError,
                KeyError,
                OSError,
                ValueError,
                ValidationError,
            ) as exc:
                snapshot = getattr(exc, "snapshot", None)
                if snapshot is not None:
                    snapshot_ids.append(snapshot.snapshot_id)
                    available_at = max(available_at, snapshot.available_to_system_at)
                failure_code = getattr(exc, "failure_code", None)
                reasons.append(
                    str(failure_code)
                    if failure_code
                    else _ROUTE_FAILURE_CODES.get(
                        step.operation,
                        f"{step.operation.upper().replace('-', '_')}_FAILED",
                    )
                )
                reasons.append("D1_STAGE:" + observed_failure_stage(exc))
                self._source_failure(provider_id, "market.daily_unadjusted", exc, live=live)
                continue
            snapshot_ids.extend(step_snapshots)
            available_at = max(available_at, step_available)
            step_reasons.extend(self._daily_snapshot_reasons(step_snapshots, step_complete))
            reasons.extend(step_reasons)
            outcomes.append((provider_id, step_reasons, {bar.session_date for bar in step_records}))
            if not step_records:
                continue
            observed_by_provider[provider_id] = step_records
            if step_complete:
                records = step_records
                complete = True
                selected_step_index = step_index
                break
            if best_partial is None:
                best_partial = (step_index, step, step_records)

        for source, outcome_reasons, observed in outcomes:
            self._record_daily_outcome(source, outcome_reasons, observed, expected,
                                       suspended_sessions, live=live)
        if not complete and best_partial is not None:
            selected_step_index, selected_step, records = best_partial
            provider_id = selected_step.provider_id

        if selected_step_index is not None and selected_step_index > 0:
            selected_step = route[selected_step_index]
            reasons.append(
                _ROUTE_FALLBACK_CODES.get(
                    selected_step.operation,
                    f"{selected_step.provider_id.upper().replace('-', '_')}_FALLBACK_USED",
                )
            )

        # Closed sessions already captured by both real providers can be re-evaluated
        # after a transient outage. Keep the original bytes, identity and availability.
        if live and not records and expected and not suspended_sessions:
            recovered = {
                step.provider_id: self._frozen_daily_window(
                    step.provider_id, symbol, market, start, end,
                )
                for step in route if step.operation in {"eastmoney-daily", "sina-daily"}
            }
            if len(recovered) == 2 and all(
                self._daily_window_complete(bars, market, start, end) for bars in recovered.values()
            ):
                provider_id, records = next(iter(recovered.items()))
                observed_by_provider = recovered
                selected_step_index = next(
                    i for i, step in enumerate(route) if step.provider_id == provider_id
                )
                snapshot_ids.extend(bars[-1].source_snapshot_id for bars in recovered.values())
                available_at = max(
                    available_at, *(bars[-1].available_to_system_at for bars in recovered.values())
                )
                complete = True
                reasons.append("DAILY_VERIFIED_SOURCE_WINDOW_REUSED")

        conflicted = False
        if live and complete and records and selected_step_index is not None:
            for provider, frozen in self._prior_daily_windows(
                route[:selected_step_index], observed_by_provider, symbol, market, start, end,
            ).items():
                observed_by_provider[provider] = frozen
                snapshot_ids.append(frozen[-1].source_snapshot_id)
                available_at = max(available_at, frozen[-1].available_to_system_at)
                reasons.append("DAILY_SECONDARY_FROZEN_WINDOW_REUSED")
            (
                conflicted,
                validation_snapshots,
                validation_available,
                validation_reasons,
            ) = self._validate_latest_daily_shadow(
                route=route,
                selected_step_index=selected_step_index,
                primary_provider_id=provider_id,
                primary_records=records,
                observed_by_provider=observed_by_provider,
                attempted_provider_ids=attempted_provider_ids,
                symbol=symbol,
                market=market,
                suspended_sessions=suspended_sessions,
            )
            snapshot_ids.extend(validation_snapshots)
            available_at = max(available_at, validation_available)
            reasons.extend(validation_reasons)
            if not conflicted and provider_id != "eastmoney-reference" and any(
                step.provider_id == "eastmoney-reference" for step in route
            ):
                conflicted, frozen_available = self._reconcile_frozen_daily_sessions(
                    symbol, market, start, end, route, provider_id, records, snapshot_ids, reasons,
                )
                available_at = max(available_at, frozen_available)

        return self._release(
            command="sync-daily",
            dataset_kind=ReferenceDatasetKind.DAILY_UNADJUSTED,
            scope_key=f"{market.value}:{symbol}",
            provider_id=provider_id,
            raw_snapshot_ids=list(dict.fromkeys(snapshot_ids)),
            records=records,
            requested_start=start,
            requested_end=end,
            available_at=available_at,
            complete=complete,
            reasons=list(dict.fromkeys(reasons)),
            failed=not records,
            conflicted=conflicted,
            suspended_sessions=suspended_sessions,
        )

    def _preferred_action_hints(
        self, symbol: str, market: Market, start: date, end: date, *, live: bool,
    ) -> tuple[list[CorporateActionObservation], list[SourceSnapshot], list[str], bool, str]:
        capability = "corporate_actions.structured_hint"
        route = self._capability_route(capability, live=live, market=market)
        snapshots: list[SourceSnapshot] = []
        reasons: list[str] = []
        any_success = False
        provider_id = route[0].provider_id
        for index, step in enumerate(route):
            provider_id = step.provider_id
            if step.operation == "tushare-corporate-hint":
                records, snapshot, gaps, failed = self._tushare_action_hints(
                    step, symbol, market, start, end, live=live,
                )
            else:
                records, snapshot, gaps, failed = self._structured_action_hints(
                    step, symbol, market, start, end, live=live,
                )
            if snapshot is not None:
                snapshots.append(snapshot)
            reasons.extend(gaps)
            any_success |= not failed
            if records:
                if index:
                    reasons.append(f"{provider_id.upper().replace('-', '_')}_FALLBACK_USED")
                return records, snapshots, reasons, failed, provider_id
        return [], snapshots, reasons, not any_success, provider_id

    def _tushare_action_hints(
        self, step: ReferenceRouteStep, symbol: str, market: Market,
        start: date, end: date, *, live: bool,
    ) -> tuple[list[CorporateActionObservation], SourceSnapshot | None, list[str], bool]:
        capability = "corporate_actions.structured_hint"
        blocked = self._source_attempt_block_reason(step.provider_id, capability, live=live)
        if blocked:
            return [], None, [blocked], True
        try:
            provider = self._route_provider(step, capability, live=live)
            if not isinstance(provider, TushareReferenceProvider):
                raise ValueError("Unsupported Tushare dividend route")
            records, snapshot = provider.fetch_corporate_action_hints(
                symbol, market, start, end, live=live,
            )
        except (AStockError, ValueError, KeyError) as exc:
            if isinstance(exc, (RequestBudgetExhausted, StorageError)):
                raise
            self._source_failure(step.provider_id, capability, exc, live=live)
            return [], None, ["TUSHARE_CORPORATE_HINT_FAILED"], True
        self._source_success(step.provider_id, capability, live=live)
        return records, snapshot, [] if records else ["TUSHARE_NO_IN_WINDOW_HINTS"], False

    def _structured_action_hints(
        self,
        hint_step: ReferenceRouteStep,
        symbol: str,
        market: Market,
        start: date,
        end: date,
        *,
        live: bool,
    ) -> tuple[list[CorporateActionObservation], SourceSnapshot | None, list[str], bool]:
        request = {
            "symbol": symbol,
            "market": market.value,
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        hint_provider_id = hint_step.provider_id
        envelope = None
        hint_snapshot = None
        records: list[CorporateActionObservation] = []
        reasons: list[str] = []
        bao_failed = False
        block_reason = self._source_attempt_block_reason(
            hint_provider_id,
            "corporate_actions.structured_hint",
            live=live,
        )
        if block_reason is not None:
            bao_failed = True
            reasons.append(block_reason)
        else:
            try:
                hint_provider = self._route_provider(
                    hint_step,
                    "corporate_actions.structured_hint",
                    live=live,
                )
                if not isinstance(hint_provider, BaoStockReferenceProvider):
                    raise ValueError(
                        "structured corporate-action route requires a BaoStock adapter"
                    )
                envelope, hint_snapshot = hint_provider.fetch(
                    "corporate_actions.structured_hint", request, live=live
                )
            except BaoStockCaptureError as exc:
                hint_snapshot = exc.snapshot
                bao_failed = True
                reasons.append(exc.failure_code)
                self._source_failure(
                    hint_provider_id,
                    "corporate_actions.structured_hint",
                    exc,
                    live=live,
                )
        if envelope is not None:
            assert hint_snapshot is not None
            parse_failed = False
            try:
                records = _parse_baostock_actions(
                    envelope, hint_snapshot.snapshot_id, symbol, market
                )
                records = [
                    item
                    for item in records
                    if (item.announcement_date is None or start <= item.announcement_date <= end)
                    and (item.ex_date is None or start <= item.ex_date <= end)
                ]
            except (KeyError, ValueError, ValidationError):
                records = []
                bao_failed = True
                parse_failed = True
                reasons.append("BAOSTOCK_MALFORMED_CORPORATE_ACTION_HINT")
                self._source_failure(
                    hint_provider_id,
                    "corporate_actions.structured_hint",
                    SourceFailureClass.INVALID_PAYLOAD,
                    live=live,
                )
            if not parse_failed and not envelope.complete:
                bao_failed = True
                reasons.append("BAOSTOCK_INCOMPLETE")
                self._source_failure(
                    hint_provider_id,
                    "corporate_actions.structured_hint",
                    SourceFailureClass.COVERAGE_INCOMPLETE,
                    live=live,
                )
            elif not parse_failed:
                self._source_success(
                    hint_provider_id,
                    "corporate_actions.structured_hint",
                    live=live,
                )
        elif not bao_failed:
            bao_failed = True
            reasons.append("BAOSTOCK_INCOMPLETE")
            self._source_failure(
                hint_provider_id,
                "corporate_actions.structured_hint",
                SourceFailureClass.COVERAGE_INCOMPLETE,
                live=live,
            )
        return records, hint_snapshot, reasons, bao_failed

    def sync_corporate_actions(
        self,
        symbol: str,
        market: Market,
        start: date,
        end: date,
        *,
        live: bool = False,
        official_review: OfficialActionReview | None = None,
    ) -> ReferenceSyncReport:
        if official_review is None and not live:
            current = self.state.get_market_reference_release(
                ReferenceDatasetKind.CORPORATE_ACTION.value, f"{market.value}:{symbol}",
            )
            if current and not _is_legacy_release_row(current):
                manifest = self._verified_manifest(current)
                coverage = manifest.coverage
                if (coverage.official_action_review_snapshot_id
                        and coverage.requested_start == start and coverage.requested_end == end):
                    snapshot = self.state.get_snapshot(coverage.official_action_review_snapshot_id)
                    assert snapshot is not None  # verified manifest includes the review
                    payload = json.loads(self.objects.get_bytes(snapshot.object_sha256))
                    official_review = OfficialActionReview.model_validate(payload["review"])
        if official_review is not None:
            records, snapshots, receipt = verify_official_action_review(
                self.state, self.objects, official_review, symbol, market, start, end,
            )
            return self._release(
                command="sync-corporate-actions",
                dataset_kind=ReferenceDatasetKind.CORPORATE_ACTION,
                scope_key=f"{market.value}:{symbol}", provider_id="cninfo-disclosures",
                raw_snapshot_ids=snapshots, records=records,
                requested_start=start, requested_end=end,
                available_at=receipt.available_to_system_at, complete=True,
                official_action_review_snapshot_id=receipt.snapshot_id,
                reasons=["OFFICIAL_ENUMERATION_AND_IMPLEMENTATION_TERMS_REVIEWED"],
            )
        records, hint_snapshots, reasons, hints_failed, hint_provider_id = (
            self._preferred_action_hints(symbol, market, start, end, live=live)
        )
        snapshot_ids = [snapshot.snapshot_id for snapshot in hint_snapshots]
        available_at = max(
            (snapshot.available_to_system_at for snapshot in hint_snapshots),
            default=datetime.now(UTC),
        )
        official_lookup_succeeded = False
        official_candidates: list[_OfficialActionCandidate] = []
        official_step = self.config.route("corporate_actions.official_evidence")[0]
        if market is Market.INDEX:
            reasons.append("CORPORATE_ACTION_NOT_APPLICABLE_TO_INDEX")
        elif market is Market.BJSE:
            try:
                official_candidates, official_snapshot_ids, official_available = (
                    self._official_actions_captured(symbol, market, start, end)
                )
                if official_candidates:
                    official_lookup_succeeded = True
                    snapshot_ids.extend(official_snapshot_ids)
                    available_at = max(available_at, official_available)
                    reasons.append("BSE_OFFICIAL_EXACT_ITEM_EVIDENCE_USED")
                    if records:
                        records, linked_count, match_reasons = _link_official_actions(
                            records, official_candidates
                        )
                        reasons.extend(match_reasons)
                        if linked_count:
                            reasons.append("TERMS_NOT_VERIFIED")
                    else:
                        reasons.extend(
                            [
                                "OFFICIAL_EVIDENCE_FALLBACK_USED",
                                "STRUCTURED_TERMS_UNAVAILABLE",
                            ]
                        )
                else:
                    reasons.append("BSE_OFFICIAL_EXACT_ITEM_NOT_CAPTURED")
            except (AStockError, OSError, ValueError):
                reasons.append("OFFICIAL_EVIDENCE_LOOKUP_FAILED")
        elif (
            self.config.official_coverage("corporate_actions.official_evidence", market)
            != "AVAILABLE"
        ):
            reasons.append("OFFICIAL_EVIDENCE_UNAVAILABLE")
        else:
            try:
                official_candidates, official_snapshot_ids, official_available = (
                    self._official_actions_live(official_step, symbol, market, start, end)
                    if live
                    else self._official_actions_recorded(symbol, market)
                )
                official_lookup_succeeded = True
                snapshot_ids.extend(official_snapshot_ids)
                available_at = max(available_at, official_available)
                if records:
                    records, linked_count, match_reasons = _link_official_actions(
                        records, official_candidates
                    )
                    reasons.extend(match_reasons)
                    if linked_count:
                        reasons.append("TERMS_NOT_VERIFIED")
                    if linked_count == 0 and not official_candidates:
                        reasons.append("OFFICIAL_DOCUMENT_NOT_FOUND")
                elif official_candidates:
                    reasons.extend(
                        [
                            "OFFICIAL_EVIDENCE_FALLBACK_USED",
                            "STRUCTURED_TERMS_UNAVAILABLE",
                        ]
                    )
                else:
                    reasons.append("OFFICIAL_INDEX_CAPTURED_NO_MATCH")
            except (AStockError, OSError, ValueError):
                reasons.append("OFFICIAL_EVIDENCE_LOOKUP_FAILED")

        if official_lookup_succeeded and not records:
            provider_id = (
                official_candidates[0].source_id
                if official_candidates
                else official_step.provider_id
            )
        else:
            provider_id = hint_provider_id
        return self._release(
            command="sync-corporate-actions",
            dataset_kind=ReferenceDatasetKind.CORPORATE_ACTION,
            scope_key=f"{market.value}:{symbol}",
            provider_id=provider_id,
            raw_snapshot_ids=list(dict.fromkeys(snapshot_ids)),
            records=records,
            requested_start=start,
            requested_end=end,
            available_at=available_at,
            complete=False,
            reasons=list(dict.fromkeys(reasons)),
            failed=not records and hints_failed and not official_lookup_succeeded,
        )

    def _official_actions_captured(
        self,
        symbol: str,
        market: Market,
        start: date,
        end: date,
    ) -> tuple[list[_OfficialActionCandidate], list[str], datetime]:
        if market is not Market.BJSE:
            raise ValueError("exact-item official capture path is currently scoped to BJSE")
        documents = DocumentRepository(self.state)
        with self.state.connect() as connection:
            rows = connection.execute(
                "SELECT artifact_id,schema_version,object_hash,input_hashes_json "
                "FROM artifact_registry WHERE type='OfficialWebDocumentCapture' "
                "ORDER BY created_at,artifact_id"
            ).fetchall()
        candidates: list[_OfficialActionCandidate] = []
        snapshot_ids: list[str] = []
        available_at = _EARLIEST_UTC
        for row in rows:
            object_hash = str(row["object_hash"])
            if not self.objects.verify(object_hash):
                raise ValueError("Official Web corporate-action capture artifact is corrupt")
            try:
                capture = OfficialWebDocumentCapture.model_validate_json(
                    self.objects.get_bytes(object_hash)
                )
                input_hashes = json.loads(str(row["input_hashes_json"]))
            except (AStockError, json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ValueError("Official Web corporate-action capture is invalid") from exc
            if (
                str(row["artifact_id"])
                != f"OfficialWebDocumentCapture:{capture.capture_id}"
                or str(row["schema_version"]) != capture.schema_version
                or capture.requested_capability != "corporate_actions.official_evidence"
                or capture.source_id != "bse-official-web"
                or capture.source_class is not SourceClass.PRIMARY_OFFICIAL_WEB
                or not capture.formal_eligible
                or capture.exhaustive_proof_allowed
            ):
                continue
            document = documents.get_model(capture.document_id)
            snapshot = documents.snapshot(capture.snapshot_id)
            admission_snapshot = self.state.get_snapshot(capture.admission_snapshot_id)
            if (
                document is None
                or snapshot is None
                or admission_snapshot is None
                or snapshot.object_sha256 != capture.object_sha256
                or not self.objects.verify(snapshot.object_sha256)
                or not self.objects.verify(admission_snapshot.object_sha256)
                or input_hashes
                != [snapshot.object_sha256, admission_snapshot.object_sha256]
            ):
                raise ValueError("Official Web corporate-action lineage is incomplete")
            try:
                admission = json.loads(
                    self.objects.get_bytes(admission_snapshot.object_sha256)
                )
            except (AStockError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise ValueError("Official Web corporate-action admission is invalid") from exc
            proposal = admission.get("proposal") if isinstance(admission, dict) else None
            decision = admission.get("decision") if isinstance(admission, dict) else None
            if (
                not isinstance(admission, dict)
                or not isinstance(proposal, dict)
                or not isinstance(decision, dict)
                or admission.get("schema_version") != "official-web-admission-v1"
                or admission.get("document_id") != document.document_id
                or admission.get("document_snapshot_id") != snapshot.snapshot_id
                or admission.get("document_object_sha256") != snapshot.object_sha256
                or admission.get("exhaustive_proof_allowed") is not False
                or proposal.get("requested_capability")
                != "corporate_actions.official_evidence"
                or proposal.get("candidate_url") != document.source_url
                or proposal.get("formal_use") is not True
                or proposal.get("require_complete") is not False
                or decision.get("requested_capability")
                != "corporate_actions.official_evidence"
                or decision.get("allowed") is not True
                or decision.get("source_id") != "bse-official-web"
                or decision.get("formal_eligible") is not True
                or decision.get("exhaustive_proof_allowed") is not False
                or decision.get("admission_status") != "ADMIT_AFTER_SNAPSHOT"
                or document.publisher != capture.source_id
                or snapshot.source_id != capture.source_id
                or admission_snapshot.source_id != f"{capture.source_id}:admission"
                or symbol not in document.company_ids
                or document.source_url != str(capture.source_url)
                or snapshot.source_url != document.source_url
                or admission_snapshot.source_url != document.source_url
                or snapshot.fetch_status is not FetchStatus.SUCCEEDED
                or admission_snapshot.fetch_status is not FetchStatus.SUCCEEDED
            ):
                continue
            published_date = document.published_at.astimezone(_SHANGHAI).date()
            if not start <= published_date <= end:
                continue
            report_period = _extract_report_period(document.title)
            action_type = _official_action_type(document.title)
            if report_period is None or action_type is None:
                continue
            candidates.append(
                _OfficialActionCandidate(
                    announcement_id=document.disclosure_id,
                    published_date=published_date,
                    report_period=report_period,
                    action_type=action_type,
                    document_snapshot_id=snapshot.snapshot_id,
                    source_url=document.source_url,
                    available_to_system_at=snapshot.available_to_system_at,
                    source_id=capture.source_id,
                )
            )
            snapshot_ids.extend(
                [snapshot.snapshot_id, admission_snapshot.snapshot_id]
            )
            available_at = max(available_at, snapshot.available_to_system_at)
        candidates.sort(
            key=lambda item: (item.published_date, item.announcement_id, item.source_url)
        )
        return candidates, list(dict.fromkeys(snapshot_ids)), available_at

    def _official_actions_recorded(
        self, symbol: str, market: Market
    ) -> tuple[list[_OfficialActionCandidate], list[str], datetime]:
        fixture = self.fixture_root / "cninfo" / "corporate_action_official.json"
        raw = fixture.read_bytes()
        payload = json.loads(raw)
        available_text = str(payload["available_to_system_at"]).replace("Z", "+00:00")
        available = datetime.fromisoformat(available_text)
        index_ref = self.objects.put_bytes(raw)
        index_snapshot = SourceSnapshot(
            created_at=available,
            snapshot_id=f"cninfo-disclosures:index:{index_ref.sha256}",
            source_id="cninfo-disclosures:index",
            object_sha256=index_ref.sha256,
            fetched_at=available,
            available_to_system_at=available,
            source_url="https://www.cninfo.com.cn/new/hisAnnouncement/query",
            mime="application/json",
            byte_size=index_ref.byte_size,
            fetch_status=FetchStatus.SUCCEEDED,
            rights_status="PUBLIC_DISCLOSURE",
        )
        self.state.register_snapshot(index_snapshot)
        matches = [
            item
            for item in payload.get("announcements", [])
            if item.get("symbol") == symbol and item.get("market") == market.value
        ]
        candidates: list[_OfficialActionCandidate] = []
        snapshot_ids = [index_snapshot.snapshot_id]
        for selected in matches:
            pdf = base64.b64decode(str(selected["pdf_base64"]), validate=True)
            if not pdf.startswith(b"%PDF-"):
                raise ValueError("recorded official corporate-action document is not a PDF")
            pdf_ref = self.objects.put_bytes(pdf)
            document_snapshot = SourceSnapshot(
                created_at=available,
                snapshot_id=f"cninfo-disclosures:document:{pdf_ref.sha256}",
                source_id="cninfo-disclosures:document",
                object_sha256=pdf_ref.sha256,
                fetched_at=available,
                available_to_system_at=available,
                source_url=str(selected["source_url"]),
                mime="application/pdf",
                byte_size=pdf_ref.byte_size,
                fetch_status=FetchStatus.SUCCEEDED,
                rights_status="PUBLIC_DISCLOSURE",
            )
            self.state.register_snapshot(document_snapshot)
            snapshot_ids.append(document_snapshot.snapshot_id)
            candidates.append(
                _OfficialActionCandidate(
                    announcement_id=str(selected["announcement_id"]),
                    published_date=date.fromisoformat(str(selected["published_date"])),
                    report_period=str(selected["report_period"]),
                    action_type=str(selected["action_type"]),
                    document_snapshot_id=document_snapshot.snapshot_id,
                    source_url=str(selected["source_url"]),
                    available_to_system_at=available,
                )
            )
        return candidates, list(dict.fromkeys(snapshot_ids)), available

    def _official_actions_live(
        self,
        step: ReferenceRouteStep,
        symbol: str,
        market: Market,
        start: date,
        end: date,
    ) -> tuple[list[_OfficialActionCandidate], list[str], datetime]:
        exchange = DisclosureExchange.SSE if market is Market.XSHG else DisclosureExchange.SZSE
        provider = self._route_provider(step, "disclosure.enumerate", live=True)
        if not isinstance(provider, DisclosureEnumerationProvider):
            raise ValueError(
                "official corporate-action route requires disclosure enumeration capability"
            )
        batches = provider.search_all(
            DisclosureSearchRequest(
                symbol=symbol,
                exchange=exchange,
                start_date=start,
                end_date=end,
                category=DisclosureCategory.ALL,
                keyword="利润分配",
                page_size=100,
            )
        )
        snapshot_ids = [batch.raw_snapshot_id for batch in batches]
        index_snapshots = [self.state.get_snapshot(snapshot_id) for snapshot_id in snapshot_ids]
        if any(snapshot is None for snapshot in index_snapshots):
            raise ValueError("official corporate-action enumeration snapshot is unavailable")
        available = max(
            snapshot.available_to_system_at for snapshot in index_snapshots if snapshot is not None
        )
        candidates = [
            item
            for batch in batches
            for item in batch.announcements
            if any(key in item.title for key in ("分红", "权益分派", "利润分配"))
        ]
        if not candidates:
            return [], snapshot_ids, available
        official: list[_OfficialActionCandidate] = []
        for announcement in candidates:
            report_period = _extract_report_period(announcement.title)
            action_type = _official_action_type(announcement.title)
            if report_period is None or action_type is None:
                continue
            downloaded = provider.download(announcement)
            snapshot_ids.append(downloaded.snapshot.snapshot_id)
            available = max(available, downloaded.snapshot.available_to_system_at)
            official.append(
                _OfficialActionCandidate(
                    announcement_id=announcement.announcement_id,
                    published_date=announcement.published_at.astimezone(_SHANGHAI).date(),
                    report_period=report_period,
                    action_type=action_type,
                    document_snapshot_id=downloaded.snapshot.snapshot_id,
                    source_url=announcement.source_url,
                    available_to_system_at=downloaded.snapshot.available_to_system_at,
                )
            )
        return official, list(dict.fromkeys(snapshot_ids)), available

    def status(
        self,
        dataset_kind: ReferenceDatasetKind,
        scope_key: str,
        *,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        row = self.state.get_market_reference_release(dataset_kind.value, scope_key, as_of=as_of)
        if row is None:
            return {
                "schema_version": "reference-status-v1",
                "dataset_kind": dataset_kind.value,
                "scope_key": scope_key,
                "status": "NOT_AVAILABLE",
            }
        try:
            if _is_legacy_release_row(row):
                self._verify_legacy_release(row)
                return {
                    "schema_version": "reference-status-v1",
                    "dataset_kind": dataset_kind.value,
                    "scope_key": scope_key,
                    "status": "UNVERIFIED_LEGACY",
                    "release_id": row["release_id"],
                }
            manifest = self._verified_manifest(row)
        except (OSError, StorageError, ValueError, ValidationError):
            return {
                "schema_version": "reference-status-v1",
                "dataset_kind": dataset_kind.value,
                "scope_key": scope_key,
                "status": "CORRUPT",
                "release_id": row["release_id"],
            }
        return {
            "schema_version": "reference-status-v1",
            "dataset_kind": dataset_kind.value,
            "scope_key": scope_key,
            "status": "AVAILABLE",
            "release": manifest.model_dump(mode="json"),
        }

    def audit(self) -> dict[str, Any]:
        rows = self.state.list_market_reference_releases()
        corrupt: list[str] = []
        manifests: dict[str, DatasetReleaseManifest] = {}
        legacy_release_ids: set[str] = set()
        for row in rows:
            try:
                if _is_legacy_release_row(row):
                    self._verify_legacy_release(row)
                    legacy_release_ids.add(str(row["release_id"]))
                else:
                    manifest = self._verified_manifest(row)
                    manifests[manifest.release_id] = manifest
            except (OSError, StorageError, ValueError, ValidationError):
                corrupt.append(str(row["release_id"]))
        graph_corrupt, reason_codes = self._audit_release_graph(rows, manifests, legacy_release_ids)
        corrupt.extend(graph_corrupt)
        corrupt = list(dict.fromkeys(corrupt))
        return {
            "schema_version": "reference-audit-v1",
            "release_count": len(rows),
            "corrupt_release_ids": corrupt,
            "reason_codes": reason_codes,
            "status": "PASS" if not corrupt else "FAIL",
            "ledger_writes": 0,
        }

    def _audit_release_graph(
        self,
        rows: list[dict[str, Any]],
        manifests: dict[str, DatasetReleaseManifest],
        legacy_release_ids: set[str],
    ) -> tuple[list[str], list[str]]:
        corrupt: list[str] = []
        reasons: list[str] = []
        by_scope: dict[tuple[str, str], set[str]] = {}
        rows_by_id = {str(row["release_id"]): row for row in rows}
        for row in rows:
            key = (str(row["dataset_kind"]), str(row["scope_key"]))
            by_scope.setdefault(key, set()).add(str(row["release_id"]))
        with self.state.connect() as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or str(integrity[0]) != "ok":
                reasons.append("SQLITE_INTEGRITY_FAILED")
                corrupt.extend(str(row["release_id"]) for row in rows)
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                reasons.append("SQLITE_FOREIGN_KEY_FAILED")
                corrupt.extend(str(row["release_id"]) for row in rows)
            heads = connection.execute(
                "SELECT dataset_kind,scope_key,release_id FROM market_reference_head"
            ).fetchall()
            checkpoints = {
                str(row["scope_key"]): row
                for row in connection.execute(
                    "SELECT scope_key,cursor_json,object_hash,status FROM checkpoint "
                    "WHERE scope_type='market-reference'"
                ).fetchall()
            }
        head_map = {
            (str(row["dataset_kind"]), str(row["scope_key"])): str(row["release_id"])
            for row in heads
        }
        if set(head_map) != set(by_scope):
            reasons.append("HEAD_SCOPE_MISMATCH")
            corrupt.extend(str(row["release_id"]) for row in rows)
        for scope, release_ids in by_scope.items():
            head_id = head_map.get(scope)
            if head_id not in release_ids:
                reasons.append("HEAD_POINTER_INVALID")
                corrupt.extend(release_ids)
                continue
            visited: list[str] = []
            cursor = head_id
            last_available: datetime | None = None
            while cursor is not None:
                if cursor in visited or cursor not in release_ids:
                    reasons.append("RELEASE_CHAIN_INVALID")
                    corrupt.extend(release_ids)
                    break
                visited.append(cursor)
                manifest = manifests.get(cursor)
                row = rows_by_id[cursor]
                if manifest is not None:
                    available = manifest.available_to_system_at
                    previous = manifest.previous_release_id
                elif cursor in legacy_release_ids:
                    available = datetime.fromisoformat(str(row["available_to_system_at"]))
                    previous = (
                        str(row["previous_release_id"])
                        if row["previous_release_id"] is not None
                        else None
                    )
                    reasons.append("LEGACY_UNVERIFIED_RELEASE")
                else:
                    break
                if last_available is not None and available > last_available:
                    reasons.append("RELEASE_AVAILABILITY_ORDER_INVALID")
                    corrupt.extend(release_ids)
                    break
                last_available = available
                cursor = previous
            if set(visited) != release_ids:
                reasons.append("RELEASE_CHAIN_INCOMPLETE")
                corrupt.extend(release_ids)
            manifest = manifests.get(head_id)
            checkpoint_key = f"{scope[0]}:{scope[1]}"
            checkpoint = checkpoints.get(checkpoint_key)
            if checkpoint is None:
                reasons.append("CHECKPOINT_MISSING")
                corrupt.extend(release_ids)
                continue
            head_row = rows_by_id[head_id]
            expected_cursor = canonical_json_bytes(
                {
                    "release_id": head_id,
                    "content_hash": str(head_row["content_hash"]),
                }
            ).decode("utf-8")
            expected_object = next(
                str(row["manifest_object_hash"])
                for row in rows
                if str(row["release_id"]) == head_id
            )
            if (
                checkpoint["cursor_json"] != expected_cursor
                or checkpoint["object_hash"] != expected_object
                or checkpoint["status"] != "SUCCEEDED"
            ):
                reasons.append("CHECKPOINT_INVALID")
                corrupt.extend(release_ids)
        return list(dict.fromkeys(corrupt)), list(dict.fromkeys(reasons))

    def _verify_legacy_release(self, row: dict[str, Any]) -> None:
        """Validate a migrated v1 release without making its facts consumable."""

        if not _is_legacy_release_row(row):
            raise ValueError("market-reference release is not a migrated legacy row")
        raw = self.objects.get_bytes(str(row["manifest_object_hash"]))
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("legacy market-reference manifest root is invalid")
        raw_snapshot_ids = payload.get("raw_snapshot_ids")
        if not isinstance(raw_snapshot_ids, list) or not all(
            isinstance(item, str) and item for item in raw_snapshot_ids
        ):
            raise ValueError("legacy market-reference snapshot chain is invalid")
        expected_raw_json = canonical_json_bytes(raw_snapshot_ids).decode("utf-8")
        try:
            payload_available = datetime.fromisoformat(
                str(payload.get("available_to_system_at")).replace("Z", "+00:00")
            )
            row_available = datetime.fromisoformat(str(row["available_to_system_at"]))
        except ValueError as exc:
            raise ValueError("legacy market-reference availability is invalid") from exc
        release_identity = {
            "dataset_kind": row["dataset_kind"],
            "scope_key": row["scope_key"],
            "provider_id": row["provider_id"],
            "batch_id": row["batch_id"],
            "content_hash": row["content_hash"],
            "previous_release_id": row["previous_release_id"],
            "available_to_system_at": row["available_to_system_at"],
        }
        legacy_marker = json.loads(str(row["coverage_json"]))
        if (
            legacy_marker.get("legacy_0038") is not True
            or row["artifact_type"] != "DatasetReleaseManifest"
            or row["manifest_object_hash"] != row["artifact_object_hash"]
            or row["manifest_schema_version"] != row["artifact_schema_version"]
            or payload.get("schema_version") != row["manifest_schema_version"]
            or payload.get("release_id") != row["release_id"]
            or payload.get("content_hash") != row["content_hash"]
            or payload.get("dataset_kind") != row["dataset_kind"]
            or payload.get("scope_key") != row["scope_key"]
            or payload.get("provider_id") != row["provider_id"]
            or payload.get("batch_id") != row["batch_id"]
            or payload.get("previous_release_id") != row["previous_release_id"]
            or payload_available != row_available
            or row["raw_snapshot_ids_json"] != expected_raw_json
            or row["input_hashes_json"]
            != json.dumps([*raw_snapshot_ids, str(row["content_hash"])], separators=(",", ":"))
            or str(row["release_id"]) != content_hash(release_identity)
        ):
            raise ValueError("legacy market-reference release chain mismatch")
        release_available = row_available
        for snapshot_id in raw_snapshot_ids:
            snapshot = self.state.get_snapshot(snapshot_id)
            if (
                snapshot is None
                or snapshot.available_to_system_at > release_available
                or not self.objects.verify(snapshot.object_sha256)
            ):
                raise ValueError("legacy market-reference raw snapshot chain is invalid")

    def _instrument_master_reconciliations(
        self,
        *,
        scope_key: str,
        provider_id: str,
        raw_snapshot_ids: list[str],
        records: list[Any],
        available_at: datetime,
        canonical_object_hash: str,
    ) -> list[MarketCoverageReconciliation]:
        equity_records = [
            item
            for item in records
            if isinstance(item, InstrumentRecord)
            and item.market in {Market.XSHG, Market.XSHE, Market.BJSE}
        ]
        counts = {
            market: sum(1 for item in equity_records if item.market is market)
            for market in (Market.XSHG, Market.XSHE, Market.BJSE)
        }
        markets = [market for market, count in counts.items() if count]
        if not markets:
            return []

        selected_snapshots: list[SourceSnapshot] = []
        payloads: list[tuple[SourceSnapshot, dict[str, object]]] = []
        for snapshot_id in raw_snapshot_ids:
            snapshot = self.state.get_snapshot(snapshot_id)
            if (
                snapshot is None
                or snapshot.source_id != provider_id
                or not self.objects.verify(snapshot.object_sha256)
            ):
                continue
            selected_snapshots.append(snapshot)
            try:
                payload = json.loads(self.objects.get_bytes(snapshot.object_sha256))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(payload, dict):
                payloads.append((snapshot, payload))

        denominator_count: int | None = None
        denominator_snapshot: SourceSnapshot | None = None
        for snapshot, payload in reversed(payloads):
            candidates: list[object] = [
                payload.get("coverage_denominator"),
                payload.get("total"),
            ]
            data = payload.get("data")
            if isinstance(data, dict):
                candidates.append(data.get("total"))
            for raw_count in candidates:
                try:
                    if isinstance(raw_count, bool):
                        continue
                    parsed = int(str(raw_count))
                except (TypeError, ValueError):
                    continue
                if parsed > 0:
                    denominator_count = parsed
                    denominator_snapshot = snapshot
                    break
            if denominator_count is not None:
                break

        definition = next(
            (item for item in self.provider_registry.providers if item.provider_id == provider_id),
            None,
        )
        formally_authoritative = bool(
            definition is not None
            and definition.officiality is ProviderOfficiality.PRIMARY_OFFICIAL
            and "instrument.master" in definition.capabilities
            and "instrument.master" in definition.formal_capabilities
            and definition.completeness_semantics.get("instrument.master")
            is CompletenessSemantics.FULL_UNIVERSE
        )
        authority = (
            UniverseDenominatorAuthority.PRIMARY_OFFICIAL
            if formally_authoritative
            else UniverseDenominatorAuthority.SECONDARY_SELF_REPORTED
        )
        observed_at = max(
            (snapshot.fetched_at for snapshot in selected_snapshots),
            default=available_at,
        )
        lineage_available = max(
            (snapshot.available_to_system_at for snapshot in selected_snapshots),
            default=available_at,
        )
        source_ids = sorted(snapshot.snapshot_id for snapshot in selected_snapshots)

        result: list[MarketCoverageReconciliation] = []
        for market in sorted(markets, key=lambda item: item.value):
            numerator = counts[market]
            market_denominator: int | None = None
            market_denominator_snapshot = denominator_snapshot
            if scope_key == market.value and denominator_count is not None:
                market_denominator = denominator_count

            # A transport/parser `complete` flag proves only that the response
            # was consumed as intended. It cannot manufacture an authoritative
            # denominator by setting denominator=numerator, even when registry
            # metadata labels the provider official. Formal coverage requires a
            # positive denominator carried by a verified raw input.
            reason_codes: set[str] = set()
            if market_denominator is None:
                level = UniverseCoverageLevel.PARTIAL
                ratio = None
                missing_count = None
                extra_count = None
                reason_codes.add("DENOMINATOR_UNAVAILABLE")
            else:
                ratio = min(1.0, numerator / market_denominator)
                missing_count = max(market_denominator - numerator, 0)
                extra_count = max(numerator - market_denominator, 0)
                if extra_count:
                    level = UniverseCoverageLevel.PARTIAL
                    reason_codes.add("MARKET_UNIVERSE_EXTRA_ROWS")
                elif ratio >= _FULL_MARKET_COVERAGE_RATIO:
                    level = (
                        UniverseCoverageLevel.OFFICIAL_DENOMINATOR_RECONCILED
                        if formally_authoritative
                        else UniverseCoverageLevel.ENGINEERING_HIGH_COVERAGE
                    )
                    reason_codes.add(
                        "PRIMARY_OFFICIAL_DENOMINATOR_RECONCILED"
                        if formally_authoritative
                        else "SECONDARY_DENOMINATOR_SELF_REPORTED"
                    )
                else:
                    level = UniverseCoverageLevel.PARTIAL
                    reason_codes.add("MARKET_UNIVERSE_PARTIAL")
            result.append(
                MarketCoverageReconciliation(
                    created_at=available_at,
                    market=market,
                    coverage_level=level,
                    denominator_source_id=provider_id,
                    denominator_capability=(
                        "instrument.master" if market_denominator is not None else None
                    ),
                    denominator_authority=(
                        authority
                        if market_denominator is not None
                        else UniverseDenominatorAuthority.UNKNOWN
                    ),
                    denominator_count=market_denominator,
                    numerator_count=numerator,
                    missing_count=missing_count,
                    extra_count=extra_count,
                    coverage_ratio=ratio,
                    source_version=self.provider_registry.registry_version,
                    observed_at=observed_at,
                    available_to_system_at=lineage_available,
                    denominator_object_hash=(
                        market_denominator_snapshot.object_sha256
                        if market_denominator_snapshot is not None
                        else None
                    ),
                    numerator_object_hash=canonical_object_hash,
                    source_snapshot_ids=source_ids,
                    reason_codes=sorted(reason_codes),
                )
            )
        return result

    def _verified_manifest(self, row: dict[str, Any]) -> DatasetReleaseManifest:
        raw = self.objects.get_bytes(str(row["manifest_object_hash"]))
        manifest = DatasetReleaseManifest.model_validate_json(raw)
        _verify_release_row(row, manifest)
        expected_inputs = json.dumps(
            [*manifest.raw_snapshot_ids, manifest.content_hash], separators=(",", ":")
        )
        if row["input_hashes_json"] != expected_inputs:
            raise ValueError("market-reference artifact inputs do not match manifest")
        raw_hashes: set[str] = set()
        for snapshot_id in manifest.raw_snapshot_ids:
            snapshot = self.state.get_snapshot(snapshot_id)
            if (
                snapshot is None
                or snapshot.available_to_system_at > manifest.available_to_system_at
                or not self.objects.verify(snapshot.object_sha256)
            ):
                raise ValueError("market-reference raw snapshot chain is invalid")
            raw_hashes.add(snapshot.object_sha256)
        review_id = manifest.coverage.official_action_review_snapshot_id
        if review_id:
            review_snapshot = self.state.get_snapshot(review_id)
            if (review_snapshot is None
                    or review_snapshot.source_id != "corporate-action:official-window-review"):
                raise ValueError("corporate-action release review snapshot is invalid")
            record = json.loads(self.objects.get_bytes(review_snapshot.object_sha256))
            review = OfficialActionReview.model_validate(record["review"])
            sources = set(manifest.raw_snapshot_ids) - {review_id}
            if (f"{review.market.value}:{review.symbol}" != manifest.scope_key
                    or review.start != manifest.coverage.requested_start
                    or review.end != manifest.coverage.requested_end
                    or set(record["source_snapshot_ids"]) != sources
                    or sum(review.start <= item.ex_date <= review.end for item in review.actions)
                    != manifest.coverage.record_count):
                raise ValueError("corporate-action review does not match release window/inputs")
        for reconciliation in manifest.market_coverage_reconciliations:
            if (
                reconciliation.denominator_object_hash is not None
                and reconciliation.denominator_object_hash not in raw_hashes
            ):
                raise ValueError("Universe denominator hash is not a raw release input")
        for descriptor in [*manifest.observation_files, *manifest.canonical_files]:
            if not self.parquet.verify_descriptor(
                descriptor,
                dataset_kind=manifest.dataset_kind.value,
                scope_key=manifest.scope_key,
                provider_id=manifest.provider_id,
                batch_id=manifest.batch_id,
                available_to_system_at=manifest.available_to_system_at,
                expected_row_count=manifest.coverage.record_count,
            ):
                raise ValueError("manifest references invalid Parquet")
        return manifest

    def _release(
        self,
        *,
        command: str,
        dataset_kind: ReferenceDatasetKind,
        scope_key: str,
        provider_id: str,
        raw_snapshot_ids: list[str],
        records: list[Any],
        requested_start: date | None,
        requested_end: date | None,
        available_at: datetime,
        complete: bool,
        reasons: list[str],
        failed: bool = False,
        conflicted: bool = False,
        suspended_sessions: set[date] | None = None,
        official_action_review_snapshot_id: str | None = None,
    ) -> ReferenceSyncReport:
        actual_dates = [_record_date(item) for item in records]
        assessment = None
        if (
            dataset_kind is ReferenceDatasetKind.DAILY_UNADJUSTED
            and requested_start is not None and requested_end is not None
        ):
            market_code, symbol = scope_key.split(":", 1)
            exchange = self.official_calendar.config.quote_exchange(Market(market_code), symbol)
            snapshots = [self.state.get_snapshot(item) for item in raw_snapshot_ids]
            valid = [item for item in snapshots if item is not None]
            suspended = suspended_sessions or set()
            expected_sessions = self.official_calendar.config.open_dates(
                exchange, requested_start, requested_end,
            )
            assessment = assess_daily_coverage(
                expected_sessions=expected_sessions,
                observed_sessions=actual_dates, suspended_sessions=sorted(suspended),
                requested_end=requested_end,
                checked_at=(
                    available_at if valid and expected_sessions != () else datetime.now(UTC)
                ),
                available_at=available_at if valid else None,
                transport_succeeded=any(
                    item.fetch_status is FetchStatus.SUCCEEDED for item in valid
                ),
                source_revisions={item.snapshot_id: item.object_sha256 for item in valid},
                conflicted=conflicted,
            )
            if assessment.status in {DatasetStatus.SUSPENDED, DatasetStatus.MARKET_CLOSED}:
                failed = False
            if assessment.status is DatasetStatus.FAILED and records:
                conflicted = True
                complete = False
            reasons = list(dict.fromkeys([*reasons, assessment.reason]))
        status = (
            ReferenceCoverageStatus.CONFLICTED
            if records and conflicted
            else (
                ReferenceCoverageStatus.COMPLETE
                if complete and (records or official_action_review_snapshot_id)
                else (
                    ReferenceCoverageStatus.PARTIAL
                    if records
                    else (
                        ReferenceCoverageStatus.FAILED if failed else ReferenceCoverageStatus.EMPTY
                    )
                )
            )
        )
        coverage = ReferenceCoverage(
            created_at=available_at,
            requested_start=requested_start,
            requested_end=requested_end,
            actual_start=min(actual_dates) if actual_dates else None,
            actual_end=max(actual_dates) if actual_dates else None,
            record_count=len(records),
            status=status,
            reason_codes=list(dict.fromkeys(reasons)),
            dataset_assessment=assessment,
            official_action_review_snapshot_id=official_action_review_snapshot_id,
        )
        if (not records and not official_action_review_snapshot_id) or conflicted:
            return ReferenceSyncReport(
                schema_version="reference-sync-report-v2",
                created_at=available_at,
                command=command,
                status=status,
                dataset_kind=dataset_kind,
                scope_key=scope_key,
                provider_id=provider_id,
                raw_snapshot_ids=raw_snapshot_ids,
                coverage=coverage,
                reason_codes=coverage.reason_codes,
            )
        record_payloads = [item.model_dump(mode="json", exclude={"created_at"}) for item in records]
        batch_id = content_hash(
            {
                "dataset_kind": dataset_kind.value,
                "scope_key": scope_key,
                "provider_id": provider_id,
                "raw_snapshot_ids": raw_snapshot_ids,
                "records": record_payloads,
            }
        )
        batch = ReferenceBatch(
            created_at=available_at,
            batch_id=batch_id,
            dataset_kind=dataset_kind,
            scope_key=scope_key,
            provider_id=provider_id,
            raw_snapshot_ids=raw_snapshot_ids,
            records=records,
            coverage=coverage,
            available_to_system_at=available_at,
        )
        observation_path = self.parquet.write_observation(batch)
        canonical_path, records_hash = self.parquet.write_canonical(batch)
        observation_descriptor = self.parquet.describe(
            observation_path,
            logical_content_hash=records_hash,
            created_at=available_at,
        )
        canonical_descriptor = self.parquet.describe(
            canonical_path,
            logical_content_hash=records_hash,
            created_at=available_at,
        )
        for descriptor in (observation_descriptor, canonical_descriptor):
            if not self.parquet.verify_descriptor(
                descriptor,
                dataset_kind=dataset_kind.value,
                scope_key=scope_key,
                provider_id=provider_id,
                batch_id=batch_id,
                available_to_system_at=available_at,
                expected_row_count=len(records),
            ):
                raise ValueError("Reference Parquet failed pre-publish verification")
        market_reconciliations = (
            self._instrument_master_reconciliations(
                scope_key=scope_key,
                provider_id=provider_id,
                raw_snapshot_ids=raw_snapshot_ids,
                records=records,
                available_at=available_at,
                canonical_object_hash=canonical_descriptor.sha256,
            )
            if dataset_kind is ReferenceDatasetKind.INSTRUMENT_MASTER
            else []
        )
        current = self.state.get_market_reference_release(dataset_kind.value, scope_key)
        if current is not None:
            if _is_legacy_release_row(current):
                self._verify_legacy_release(current)
            else:
                current_manifest = self._verified_manifest(current)
                if (
                    current_manifest.provider_id == provider_id
                    and current_manifest.batch_id == batch_id
                    and current_manifest.content_hash == records_hash
                    and current_manifest.raw_snapshot_ids == raw_snapshot_ids
                    and current_manifest.available_to_system_at == available_at
                    and current_manifest.coverage == coverage
                    and current_manifest.market_coverage_reconciliations == market_reconciliations
                    and current_manifest.observation_files == [observation_descriptor]
                    and current_manifest.canonical_files == [canonical_descriptor]
                ):
                    return ReferenceSyncReport(
                        schema_version="reference-sync-report-v2",
                        created_at=current_manifest.available_to_system_at,
                        command=command,
                        status=current_manifest.coverage.status,
                        dataset_kind=current_manifest.dataset_kind,
                        scope_key=current_manifest.scope_key,
                        provider_id=current_manifest.provider_id,
                        release_id=current_manifest.release_id,
                        manifest_object_hash=str(current["manifest_object_hash"]),
                        raw_snapshot_ids=current_manifest.raw_snapshot_ids,
                        coverage=current_manifest.coverage,
                        market_coverage_reconciliations=(
                            current_manifest.market_coverage_reconciliations
                        ),
                        reason_codes=[
                            *current_manifest.coverage.reason_codes,
                            "IDEMPOTENT_EXISTING_RELEASE",
                        ],
                    )
        previous = str(current["release_id"]) if current is not None else None
        identity = {
            "dataset_kind": dataset_kind.value,
            "scope_key": scope_key,
            "provider_id": provider_id,
            "batch_id": batch_id,
            "content_hash": records_hash,
            "previous_release_id": previous,
            "available_to_system_at": available_at.isoformat(),
        }
        release_id = content_hash(identity)
        manifest = DatasetReleaseManifest(
            schema_version="market-reference-release-v3",
            created_at=available_at,
            release_id=release_id,
            content_hash=records_hash,
            dataset_kind=dataset_kind,
            scope_key=scope_key,
            provider_id=provider_id,
            batch_id=batch_id,
            previous_release_id=previous,
            raw_snapshot_ids=raw_snapshot_ids,
            observation_files=[observation_descriptor],
            canonical_files=[canonical_descriptor],
            coverage=coverage,
            market_coverage_reconciliations=market_reconciliations,
            available_to_system_at=available_at,
        )
        object_ref = self.objects.put_bytes(canonical_json_bytes(manifest))
        if not self.objects.verify(object_ref.sha256):
            raise RuntimeError("market-reference manifest object verification failed")
        self.state.publish_market_reference_release(manifest, object_ref.sha256)
        return ReferenceSyncReport(
            schema_version="reference-sync-report-v2",
            created_at=available_at,
            command=command,
            status=status,
            dataset_kind=dataset_kind,
            scope_key=scope_key,
            provider_id=provider_id,
            release_id=release_id,
            manifest_object_hash=object_ref.sha256,
            raw_snapshot_ids=raw_snapshot_ids,
            coverage=coverage,
            market_coverage_reconciliations=market_reconciliations,
            reason_codes=coverage.reason_codes,
        )


def _parse_baostock_instruments(
    envelope: Any, snapshot_id: str, requested_market: Market | None
) -> list[InstrumentRecord]:
    fields = {name: index for index, name in enumerate(envelope.fields)}
    available = envelope.request_finished_at
    result: list[InstrumentRecord] = []
    for raw in envelope.rows:
        code = raw[fields["code"]]
        kind = raw[fields["type"]]
        market = market_from_baostock_code(code, instrument_type=kind)
        if requested_market is not None and market is not requested_market:
            continue
        symbol = code.split(".", maxsplit=1)[1]
        name = raw[fields["code_name"]]
        instrument_type = InstrumentType.INDEX if kind == "2" else InstrumentType.STOCK
        status = raw[fields["status"]]
        result.append(
            InstrumentRecord(
                created_at=available,
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                name=name,
                instrument_type=instrument_type,
                tradable=instrument_type is InstrumentType.STOCK and status == "1",
                status_date=available.astimezone(_SHANGHAI).date(),
                is_st=_is_st_name(name),
                listing_date=_optional_date(raw[fields["ipoDate"]]),
                delisting_date=_optional_date(raw[fields["outDate"]]),
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    return result


def _parse_exchange_official_master(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    expected_provider_id: str,
    market: Market,
) -> list[InstrumentRecord]:
    if payload.get("_astock_source") != expected_provider_id:
        raise ValueError("Official exchange master source provenance mismatch")
    request = payload.get("_astock_request")
    if (
        not isinstance(request, dict)
        or request.get("purpose") != "INSTRUMENT_MASTER"
        or request.get("market") != market.value
    ):
        raise ValueError("Official exchange master request provenance mismatch")
    rows = payload.get("rows")
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        raise ValueError("Official exchange master rows are malformed")
    try:
        total = int(str(payload["total"]))
        denominator = int(str(payload["coverage_denominator"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Official exchange master total is malformed") from exc
    if payload.get("complete") is not True or total != denominator or total != len(rows):
        raise ValueError("Official exchange master completeness proof failed")
    result: list[InstrumentRecord] = []
    for item in rows:
        assert isinstance(item, dict)
        symbol = str(item.get("code") or "")
        name = str(item.get("name") or "").strip()
        if len(symbol) != 6 or not symbol.isdigit() or not name:
            raise ValueError("Official exchange master row identity is malformed")
        raw_listing = item.get("listing_date")
        listing_date = date.fromisoformat(str(raw_listing)) if raw_listing else None
        result.append(
            InstrumentRecord(
                created_at=available,
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                name=name,
                instrument_type=InstrumentType.STOCK,
                tradable=bool(item.get("tradable")),
                status_date=available.astimezone(_SHANGHAI).date(),
                is_st=_is_st_name(name),
                listing_date=listing_date,
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    if len({item.instrument_id for item in result}) != len(result):
        raise ValueError("Official exchange master contains duplicate instruments")
    if [item.symbol for item in result] != sorted(item.symbol for item in result):
        raise ValueError("Official exchange master is not sorted by symbol")
    return result


def _parse_bse_official_master(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
) -> list[InstrumentRecord]:
    if payload.get("_astock_source") != "BSE_OFFICIAL_LIST":
        raise ValueError("BSE official master source provenance mismatch")
    request = payload.get("_astock_request")
    if (
        not isinstance(request, dict)
        or request.get("purpose") != "INSTRUMENT_MASTER"
        or request.get("market") != Market.BJSE.value
    ):
        raise ValueError("BSE official master request provenance mismatch")
    rows = payload.get("rows")
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        raise ValueError("BSE official master rows are malformed")
    try:
        total = int(str(payload["total"]))
        denominator = int(str(payload["coverage_denominator"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("BSE official master total is malformed") from exc
    if payload.get("complete") is not True or total != denominator or total != len(rows):
        raise ValueError("BSE official master completeness proof failed")
    result: list[InstrumentRecord] = []
    for item in rows:
        assert isinstance(item, dict)
        symbol = str(item.get("code") or "")
        name = str(item.get("name") or "").strip()
        if len(symbol) != 6 or not symbol.isdigit() or not name:
            raise ValueError("BSE official master row identity is malformed")
        raw_listing = item.get("listing_date")
        listing_date = date.fromisoformat(str(raw_listing)) if raw_listing else None
        result.append(
            InstrumentRecord(
                created_at=available,
                instrument_id=f"{Market.BJSE.value}:{symbol}",
                market=Market.BJSE,
                symbol=symbol,
                name=name,
                instrument_type=InstrumentType.STOCK,
                tradable=bool(item.get("tradable")),
                status_date=available.astimezone(_SHANGHAI).date(),
                is_st=_is_st_name(name),
                listing_date=listing_date,
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    if len({item.instrument_id for item in result}) != len(result):
        raise ValueError("BSE official master contains duplicate instruments")
    if [item.symbol for item in result] != sorted(item.symbol for item in result):
        raise ValueError("BSE official master is not sorted by symbol")
    return result


def _parse_bse_official_identity(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    requested_symbol: str,
) -> InstrumentRecord:
    if payload.get("_astock_source") != "BSE_OFFICIAL_LIST":
        raise ValueError("BSE official identity source provenance mismatch")
    request = payload.get("_astock_request")
    if (
        not isinstance(request, dict)
        or request.get("purpose") != "INSTRUMENT_IDENTITY_EXACT"
        or request.get("market") != Market.BJSE.value
        or request.get("symbol") != requested_symbol
    ):
        raise ValueError("BSE official identity request boundary mismatch")
    if payload.get("provider_symbol") != f"bj{requested_symbol}":
        raise ValueError("BSE official identity provider symbol mismatch")
    symbol = str(payload.get("code") or "")
    name = str(payload.get("name") or "").strip()
    if symbol != requested_symbol or not name:
        raise ValueError("BSE official identity does not match the requested stock")
    raw_listing = payload.get("listing_date")
    listing_date = date.fromisoformat(str(raw_listing)) if raw_listing else None
    return InstrumentRecord(
        created_at=available,
        instrument_id=f"{Market.BJSE.value}:{symbol}",
        market=Market.BJSE,
        symbol=symbol,
        name=name,
        instrument_type=InstrumentType.STOCK,
        tradable=bool(payload.get("tradable")),
        status_date=available.astimezone(_SHANGHAI).date(),
        is_st=_is_st_name(name),
        listing_date=listing_date,
        source_snapshot_id=snapshot_id,
        available_to_system_at=available,
    )


def _parse_sina_master(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    requested_market: Market | None,
) -> list[InstrumentRecord]:
    if requested_market is None or requested_market is Market.INDEX:
        raise ValueError("Sina master requires an explicit equity market")
    if payload.get("_astock_source") != "SINA_MARKET_CENTER":
        raise ValueError("Sina master source provenance mismatch")
    request = payload.get("_astock_request")
    if (
        not isinstance(request, dict)
        or request.get("purpose") != "INSTRUMENT_MASTER"
        or request.get("market") != requested_market.value
    ):
        raise ValueError("Sina master request provenance mismatch")
    rows = payload.get("rows")
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        raise ValueError("Sina master rows are malformed")
    prefix = {Market.XSHG: "sh", Market.XSHE: "sz", Market.BJSE: "bj"}[requested_market]
    result: list[InstrumentRecord] = []
    for item in rows:
        assert isinstance(item, dict)
        provider_symbol = str(item.get("symbol") or "")
        symbol = str(item.get("code") or "")
        name = str(item.get("name") or "").strip()
        if (
            provider_symbol != f"{prefix}{symbol}"
            or len(symbol) != 6
            or not symbol.isdigit()
            or not name
        ):
            raise ValueError("Sina master row crossed market or identity boundary")
        result.append(
            InstrumentRecord(
                created_at=available,
                instrument_id=f"{requested_market.value}:{symbol}",
                market=requested_market,
                symbol=symbol,
                name=name,
                instrument_type=InstrumentType.STOCK,
                tradable=True,
                status_date=available.astimezone(_SHANGHAI).date(),
                is_st=_is_st_name(name),
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    if len({item.instrument_id for item in result}) != len(result):
        raise ValueError("Sina master contains duplicate instruments")
    return result


def _parse_sina_identity(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    requested_symbol: str,
    requested_market: Market,
) -> InstrumentRecord:
    request = payload.get("_astock_request")
    if not isinstance(request, dict) or request.get("purpose") != "INSTRUMENT_IDENTITY_EXACT":
        raise ValueError("Sina identity request provenance mismatch")
    if request.get("market") != requested_market.value or request.get("symbol") != requested_symbol:
        raise ValueError("Sina identity request boundary mismatch")
    expected_provider_symbol = (
        ("sh" if requested_market is Market.XSHG else "sz") + requested_symbol
        if requested_market in {Market.XSHG, Market.XSHE}
        else ("bj" + requested_symbol)
    )
    if payload.get("provider_symbol") != expected_provider_symbol:
        raise ValueError("Sina identity payload crossed the explicit market boundary")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("Sina identity payload has no security name")
    return InstrumentRecord(
        created_at=available,
        instrument_id=f"{requested_market.value}:{requested_symbol}",
        market=requested_market,
        symbol=requested_symbol,
        name=name,
        instrument_type=InstrumentType.STOCK,
        tradable=True,
        status_date=available.astimezone(_SHANGHAI).date(),
        is_st=_is_st_name(name),
        source_snapshot_id=snapshot_id,
        available_to_system_at=available,
    )


def _parse_eastmoney_identity(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    requested_symbol: str,
    requested_market: Market,
) -> InstrumentRecord:
    if payload.get("rc") != 0:
        raise ValueError("EastMoney identity request failed")
    request = payload.get("_astock_request")
    if not isinstance(request, dict) or request.get("purpose") != "INSTRUMENT_IDENTITY_EXACT":
        raise ValueError("EastMoney identity request provenance mismatch")
    if request.get("market") != requested_market.value or request.get("symbol") != requested_symbol:
        raise ValueError("EastMoney identity request boundary mismatch")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("EastMoney identity payload is malformed")
    symbol = str(data.get("f57") or "")
    name = str(data.get("f58") or "").strip()
    if symbol != requested_symbol or not name:
        raise ValueError("EastMoney identity payload does not match requested security")
    raw_listing = str(data.get("f189") or "").split(".", maxsplit=1)[0]
    listing_date = None
    if len(raw_listing) == 8 and raw_listing.isdigit():
        listing_date = date(
            int(raw_listing[:4]),
            int(raw_listing[4:6]),
            int(raw_listing[6:8]),
        )
    return InstrumentRecord(
        created_at=available,
        instrument_id=f"{requested_market.value}:{symbol}",
        market=requested_market,
        symbol=symbol,
        name=name,
        instrument_type=InstrumentType.STOCK,
        tradable=True,
        status_date=available.astimezone(_SHANGHAI).date(),
        is_st=_is_st_name(name),
        listing_date=listing_date,
        source_snapshot_id=snapshot_id,
        available_to_system_at=available,
    )


def _parse_eastmoney_instruments(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    requested_market: Market | None,
) -> list[InstrumentRecord]:
    if payload.get("rc") != 0:
        raise ValueError("EastMoney instrument request failed")
    request = payload.get("_astock_request")
    if not isinstance(request, dict) or request.get("market") != (
        requested_market.value if requested_market else "ALL"
    ):
        raise ValueError("EastMoney instrument request provenance mismatch")
    data = payload["data"]
    if not isinstance(data, dict):
        raise ValueError("invalid EastMoney instrument payload")
    raw_diff = data.get("diff")
    if isinstance(raw_diff, list):
        rows = raw_diff
    elif isinstance(raw_diff, dict):
        try:
            keys = sorted(raw_diff, key=lambda value: int(str(value)))
        except ValueError as exc:
            raise ValueError("invalid EastMoney instrument payload") from exc
        rows = [raw_diff[key] for key in keys]
    else:
        raise ValueError("invalid EastMoney instrument payload")
    result: list[InstrumentRecord] = []
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("invalid EastMoney instrument row")
        # The endpoint/query board is the explicit market boundary; never infer BJSE by code.
        market_value = item.get("market") or (requested_market.value if requested_market else "")
        market = Market(str(market_value))
        if requested_market is not None and market is not requested_market:
            continue
        symbol = str(item["f12"])
        default_kind = "INDEX" if requested_market is Market.INDEX else "STOCK"
        kind = InstrumentType(str(item.get("instrument_type", default_kind)))
        name = str(item["f14"])
        result.append(
            InstrumentRecord(
                created_at=available,
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                name=name,
                instrument_type=kind,
                tradable=kind is InstrumentType.STOCK,
                status_date=available.astimezone(_SHANGHAI).date(),
                is_st=_is_st_name(name),
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    return result


def _eastmoney_master_coverage_ratio(
    payload: dict[str, object], observed_record_count: int
) -> float | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    raw_total = data.get("total")
    try:
        if isinstance(raw_total, bool):
            return None
        total = int(raw_total)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if total <= 0 or observed_record_count < 0 or observed_record_count > total:
        return None
    return observed_record_count / total


def _sina_master_coverage_ratio(
    payload: dict[str, object], observed_record_count: int
) -> float | None:
    if payload.get("complete") is not True:
        return None
    raw_total = payload.get("coverage_denominator")
    try:
        if isinstance(raw_total, bool):
            return None
        total = int(raw_total)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if total <= 0 or observed_record_count < 0 or observed_record_count > total:
        return None
    return observed_record_count / total


def _parse_baostock_calendar(
    envelope: Any,
    snapshot_id: str,
    exchange: Market,
    available: datetime,
    start: date,
    end: date,
) -> list[TradingSession]:
    fields = {name: index for index, name in enumerate(envelope.fields)}
    return [
        TradingSession(
            created_at=available,
            exchange=exchange,
            session_date=date.fromisoformat(row[fields["calendar_date"]]),
            is_open=row[fields["is_trading_day"]] == "1",
            source_snapshot_id=snapshot_id,
            available_to_system_at=available,
        )
        for row in envelope.rows
        if start <= date.fromisoformat(row[fields["calendar_date"]]) <= end
    ]


def _bao_daily_evidence(envelope: Any, snapshot: SourceSnapshot) -> list[str]:
    login, result = envelope.login_error_code, envelope.result_error_code
    if {login, result} & {"LEASE_LOST", "LEASE_BUSY", "IMPORT_FAILED", "SDK_CLEANUP_UNCONFIRMED",
                          "SDK_WORKER_FAILED", "CANCELLED"}:
        stage = "LOCAL"
    elif result in {"FIELD_DRIFT", "ROW_WIDTH_MISMATCH"}:
        stage = "SCHEMA"
    elif login not in {"0", "UNKNOWN", "NOT_RUN"}:
        stage = "SDK_LOGIN"
    elif result in {"SDK_TIMEOUT", "QUERY_EXCEPTION"}:
        stage = "UNKNOWN"
    elif result not in {"0", "NOT_RUN"}:
        stage = "BUSINESS"
    else:
        stage = "COVERAGE"
    return ["D1_STAGE:" + stage, "D1_RAW:" + snapshot.fetch_status.value,
            "D1_SDK_VERSION:" + envelope.sdk_version,
            "D1_SDK_TIMEOUT" if result == "SDK_TIMEOUT" else "D1_INCOMPLETE_CAPTURE"]


def _daily_failure_class(reasons: list[str]) -> SourceFailureClass | None:
    if "D1_STAGE:SCHEMA" in reasons:
        return SourceFailureClass.SCHEMA_DRIFT
    if "D1_RAW:ACCESS_RESTRICTED" in reasons:
        return SourceFailureClass.AUTH_CONFIG
    if {"BAOSTOCK_INCOMPLETE", "D1_RAW:FETCH_FAILED", "D1_RAW:PARTIAL"}.intersection(reasons):
        return SourceFailureClass.COVERAGE_INCOMPLETE
    return None


def _parse_baostock_daily(
    envelope: Any,
    snapshot_id: str,
    requested_symbol: str,
    requested_market: Market,
    start: date,
    end: date,
    *,
    suspended_sessions: set[date] | None = None,
) -> list[DailyBarObservation]:
    fields = {name: index for index, name in enumerate(envelope.fields)}
    available = envelope.request_finished_at
    result: list[DailyBarObservation] = []
    for row in envelope.rows:
        if row[fields["adjustflag"]] != "3":
            raise ValueError("adjusted BaoStock daily row rejected")
        code = row[fields["code"]]
        market = market_from_baostock_code(
            code, instrument_type="2" if requested_market is Market.INDEX else "1"
        )
        symbol = code.split(".", maxsplit=1)[1]
        if market is not requested_market or symbol != requested_symbol:
            raise ValueError("BaoStock daily row crossed the explicit market boundary")
        session = date.fromisoformat(row[fields["date"]])
        if session < start or session > end:
            continue
        if "tradestatus" in fields:
            status = row[fields["tradestatus"]]
            if status not in {"0", "1"}:
                raise ValueError("BaoStock daily trade status is invalid")
            if status == "0":
                # SDK suspension rows can carry an unchanged close; never expose it as a trade.
                if suspended_sessions is not None:
                    suspended_sessions.add(session)
                continue
        payload = {
            "market": market.value,
            "symbol": symbol,
            "date": session.isoformat(),
            "open": row[fields["open"]],
            "high": row[fields["high"]],
            "low": row[fields["low"]],
            "close": row[fields["close"]],
            "volume": row[fields["volume"]],
            "amount": row[fields["amount"]],
        }
        result.append(
            DailyBarObservation(
                created_at=available,
                observation_id=content_hash(payload),
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                session_date=session,
                session_close_at=datetime.combine(session, time(15, 0), tzinfo=_SHANGHAI),
                open=Decimal(row[fields["open"]]),
                high=Decimal(row[fields["high"]]),
                low=Decimal(row[fields["low"]]),
                close=Decimal(row[fields["close"]]),
                previous_close=_optional_decimal(row[fields["preclose"]]),
                volume=Decimal(row[fields["volume"]]),
                volume_unit=VolumeUnit.SHARE,
                amount=_optional_decimal(row[fields["amount"]]),
                amount_unit=AmountUnit.CNY,
                adjustment_mode=AdjustmentMode.NONE,
                is_st=row[fields["isST"]] == "1",
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    return result


def _parse_baostock_actions(
    envelope: Any, snapshot_id: str, requested_symbol: str, requested_market: Market
) -> list[CorporateActionObservation]:
    fields = {name: index for index, name in enumerate(envelope.fields)}
    available = envelope.request_finished_at
    result: list[CorporateActionObservation] = []
    for row_index, row in enumerate(envelope.rows):
        code = row[fields["code"]]
        market = market_from_baostock_code(code)
        symbol = code.split(".", maxsplit=1)[1]
        if market is not requested_market or symbol != requested_symbol:
            continue
        terms = {
            key: row[index] for key, index in fields.items() if key != "code" and row[index] != ""
        }
        cash = Decimal(terms.get("dividCashPsBeforeTax", "0") or "0")
        stock = Decimal(terms.get("dividStocksPs", "0") or "0")
        reserve = Decimal(terms.get("dividReserveToStockPs", "0") or "0")
        if cash > 0 and stock == 0 and reserve == 0:
            action_type = "CASH_DIVIDEND_HINT"
        elif stock > 0 or reserve > 0:
            action_type = "STOCK_DISTRIBUTION_HINT"
        else:
            action_type = "DISTRIBUTION_HINT"
        announcement = _optional_date(terms.get("dividPlanAnnounceDate", ""))
        ex_date = _optional_date(terms.get("dividOperateDate", ""))
        context = envelope.row_contexts[row_index] if envelope.row_contexts else {}
        report_period = context.get("report_period")
        identity = {
            "instrument_id": f"{market.value}:{symbol}",
            "action_type": action_type,
            "report_period": report_period,
            "announcement_date": announcement,
            "ex_date": ex_date,
            "structured_terms": terms,
        }
        result.append(
            CorporateActionObservation(
                created_at=available,
                observation_id=content_hash(identity),
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                action_type=action_type,
                report_period=report_period,
                announcement_date=announcement,
                ex_date=ex_date,
                status=CorporateActionStatus.DISCOVERED_STRUCTURED,
                structured_terms=terms,
                ledger_eligible=False,
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
    return result


def _link_official_actions(
    records: list[CorporateActionObservation],
    candidates: list[_OfficialActionCandidate],
) -> tuple[list[CorporateActionObservation], int, list[str]]:
    """Link only unique exact candidates; every announcement may satisfy one hint."""

    linked: list[CorporateActionObservation] = []
    linked_count = 0
    reasons: list[str] = []

    def matches(item: CorporateActionObservation, candidate: _OfficialActionCandidate) -> bool:
        return (
            item.announcement_date == candidate.published_date
            and item.report_period == candidate.report_period
            and item.action_type == candidate.action_type
        )

    candidate_match_counts = {
        candidate.announcement_id: sum(matches(item, candidate) for item in records)
        for candidate in candidates
    }
    for item in records:
        item_matches = [candidate for candidate in candidates if matches(item, candidate)]
        if (
            len(item_matches) != 1
            or candidate_match_counts.get(item_matches[0].announcement_id) != 1
        ):
            linked.append(item)
            reasons.append(
                "OFFICIAL_MATCH_NOT_UNIQUE" if item_matches else "OFFICIAL_DOCUMENT_NOT_FOUND"
            )
            continue
        candidate = item_matches[0]
        linked.append(
            CorporateActionObservation.model_validate(
                {
                    **item.model_dump(mode="python"),
                    "created_at": candidate.available_to_system_at,
                    "status": CorporateActionStatus.OFFICIAL_DOCUMENT_LINKED,
                    "official_document_snapshot_id": candidate.document_snapshot_id,
                    "official_document_url": candidate.source_url,
                    "official_announcement_id": candidate.announcement_id,
                    "ledger_eligible": False,
                    "available_to_system_at": candidate.available_to_system_at,
                }
            )
        )
        linked_count += 1
    return linked, linked_count, list(dict.fromkeys(reasons))


def _extract_report_period(title: str) -> str | None:
    years = re.findall(r"(?<!\d)(20\d{2})(?!\d)", title)
    return years[0] if len(set(years)) == 1 else None


def _official_action_type(title: str) -> str | None:
    if any(key in title for key in ("送股", "转增")):
        return "STOCK_DISTRIBUTION_HINT"
    if any(key in title for key in ("现金", "派息", "现金红利")):
        return "CASH_DIVIDEND_HINT"
    return None


def _parse_sina_daily(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    symbol: str,
    market: Market,
    start: date,
    end: date,
) -> list[DailyBarObservation]:
    request = payload.get("_astock_request")
    if (
        not isinstance(request, dict)
        or request.get("symbol") != symbol
        or request.get("market") != market.value
        or request.get("start") != start.isoformat()
        or request.get("end") != end.isoformat()
        or request.get("scale") != 240
        or request.get("adjustment") != "NONE"
        or request.get("volume_unit") != "SHARE"
    ):
        raise ValueError("Sina daily request provenance mismatch")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ValueError("Sina daily result is malformed")
    status = result.get("status")
    if isinstance(status, dict) and status.get("code") not in {0, "0", None}:
        raise ValueError("Sina daily request failed")
    rows = result.get("data")
    if not isinstance(rows, list):
        raise ValueError("Sina daily rows are malformed")
    parsed_rows: list[tuple[date, dict[str, object]]] = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise ValueError("Sina daily row is malformed")
        session = date.fromisoformat(str(raw.get("day")))
        parsed_rows.append((session, raw))
    parsed_rows.sort(key=lambda item: item[0])
    if len({session for session, _ in parsed_rows}) != len(parsed_rows):
        raise ValueError("Sina daily rows contain duplicate dates")

    observations: list[DailyBarObservation] = []
    previous: Decimal | None = None
    for session, raw in parsed_rows:
        close = Decimal(str(raw["close"]))
        if session < start:
            previous = close
            continue
        if session > end:
            break
        session_close = datetime.combine(session, time(15, 0), tzinfo=_SHANGHAI)
        if available < session_close:
            continue
        open_ = Decimal(str(raw["open"]))
        high = Decimal(str(raw["high"]))
        low = Decimal(str(raw["low"]))
        volume = Decimal(str(raw["volume"]))
        identity = {
            "provider": "sina-reference",
            "market": market.value,
            "symbol": symbol,
            "date": session.isoformat(),
            "open": str(open_),
            "high": str(high),
            "low": str(low),
            "close": str(close),
            "volume": str(volume),
        }
        observations.append(
            DailyBarObservation(
                created_at=available,
                observation_id=content_hash(identity),
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                session_date=session,
                session_close_at=session_close,
                open=open_,
                high=high,
                low=low,
                close=close,
                previous_close=previous,
                volume=volume,
                volume_unit=VolumeUnit.SHARE,
                amount=None,
                amount_unit=AmountUnit.UNKNOWN,
                adjustment_mode=AdjustmentMode.NONE,
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
        previous = close
    return observations


def _parse_eastmoney_daily(
    payload: dict[str, object],
    snapshot_id: str,
    available: datetime,
    symbol: str,
    market: Market,
    start: date,
    end: date,
) -> list[DailyBarObservation]:
    if payload.get("rc") != 0:
        raise ValueError("EastMoney daily request failed")
    request = payload.get("_astock_request")
    if (
        not isinstance(request, dict)
        or request.get("symbol") != symbol
        or request.get("market") != market.value
        or request.get("start") != start.isoformat()
        or request.get("end") != end.isoformat()
        or request.get("fqt") != 0
        or request.get("volume_unit") != "LOT_100_SHARES"
    ):
        raise ValueError("EastMoney daily request provenance mismatch")
    data = payload["data"]
    if not isinstance(data, dict) or not isinstance(data.get("klines"), list):
        raise ValueError("invalid EastMoney daily payload")
    raw_market = str(data.get("market"))
    expected_market_values = {
        Market.XSHG: {"1", "XSHG"},
        Market.XSHE: {"0", "XSHE"},
        Market.BJSE: {"0", "BJSE"},
        Market.INDEX: ({"0", "INDEX"} if symbol.startswith("399") else {"1", "INDEX"}),
    }[market]
    if str(data.get("code")) != symbol or raw_market not in expected_market_values:
        raise ValueError("EastMoney daily payload crossed the explicit instrument boundary")
    result: list[DailyBarObservation] = []
    previous: Decimal | None = None
    seen_dates: set[date] = set()
    for raw in data["klines"]:
        values = str(raw).split(",")
        if len(values) < 7:
            raise ValueError("malformed EastMoney daily row")
        session = date.fromisoformat(values[0])
        if session < start or session > end or session in seen_dates:
            raise ValueError("EastMoney daily date coverage is invalid")
        if seen_dates and session <= max(seen_dates):
            raise ValueError("EastMoney daily rows are not strictly ordered")
        seen_dates.add(session)
        open_, close, high, low = map(Decimal, values[1:5])
        identity = {
            "market": market.value,
            "symbol": symbol,
            "date": values[0],
            "row": values,
        }
        result.append(
            DailyBarObservation(
                created_at=available,
                observation_id=content_hash(identity),
                instrument_id=f"{market.value}:{symbol}",
                market=market,
                symbol=symbol,
                session_date=session,
                session_close_at=datetime.combine(session, time(15, 0), tzinfo=_SHANGHAI),
                open=open_,
                high=high,
                low=low,
                close=close,
                previous_close=previous,
                reported_price_decimals=data.get("decimal") if market is Market.INDEX else None,
                volume=Decimal(values[5]) * Decimal("100"),
                volume_unit=VolumeUnit.SHARE,
                amount=Decimal(values[6]),
                amount_unit=AmountUnit.CNY,
                adjustment_mode=AdjustmentMode.NONE,
                source_snapshot_id=snapshot_id,
                available_to_system_at=available,
            )
        )
        previous = close
    return result


def _verify_release_row(row: dict[str, Any], manifest: DatasetReleaseManifest) -> None:
    if (
        row["release_id"] != manifest.release_id
        or row["content_hash"] != manifest.content_hash
        or row["dataset_kind"] != manifest.dataset_kind.value
        or row["scope_key"] != manifest.scope_key
        or row["provider_id"] != manifest.provider_id
        or row["batch_id"] != manifest.batch_id
        or row["previous_release_id"] != manifest.previous_release_id
        or row["manifest_object_hash"] != row["artifact_object_hash"]
        or row["artifact_type"] != "DatasetReleaseManifest"
        or row["artifact_schema_version"] != manifest.schema_version
        or row["manifest_schema_version"] != manifest.schema_version
        or row["raw_snapshot_ids_json"]
        != canonical_json_bytes(manifest.raw_snapshot_ids).decode("utf-8")
        or row["observation_files_json"]
        != canonical_json_bytes(manifest.observation_files).decode("utf-8")
        or row["canonical_files_json"]
        != canonical_json_bytes(manifest.canonical_files).decode("utf-8")
        or row["coverage_json"] != canonical_json_bytes(manifest.coverage).decode("utf-8")
        or row["available_to_system_at"] != manifest.available_to_system_at.isoformat()
        or row["coverage_status"] != manifest.coverage.status.value
    ):
        raise ValueError("market-reference release chain mismatch")


def _is_legacy_release_row(row: dict[str, Any]) -> bool:
    try:
        marker = json.loads(str(row.get("coverage_json", "")))
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return (
        isinstance(marker, dict)
        and marker.get("legacy_0038") is True
        and row.get("manifest_schema_version")
        != DatasetReleaseManifest.model_fields["schema_version"].default
    )


def _daily_bars_conflict(
    primary: DailyBarObservation,
    secondary: DailyBarObservation,
    *,
    primary_volume_quantum_shares: int = 1,
    secondary_volume_quantum_shares: int = 1,
) -> bool:
    if (
        primary.instrument_id != secondary.instrument_id
        or primary.session_date != secondary.session_date
        or primary.adjustment_mode is not secondary.adjustment_mode
        or primary.volume_unit is not secondary.volume_unit
    ):
        return True
    coarse_bar, fine_bar = primary, secondary
    if secondary.reported_price_decimals is not None and (
        primary.reported_price_decimals is None
        or secondary.reported_price_decimals < primary.reported_price_decimals
    ):
        coarse_bar, fine_bar = secondary, primary
    for name in ("open", "high", "low", "close"):
        observed, other = getattr(coarse_bar, name), getattr(fine_bar, name)
        if observed == other:
            continue
        digits = coarse_bar.reported_price_decimals
        if (
            coarse_bar.market is not Market.INDEX or digits is None
            or fine_bar.reported_price_decimals == digits or digits > 12
            or observed != other.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
        ):
            return True
    if primary.volume != secondary.volume:
        if primary_volume_quantum_shares == secondary_volume_quantum_shares:
            return True
        if primary_volume_quantum_shares > secondary_volume_quantum_shares:
            coarse, coarse_q, fine, fine_q = (
                primary.volume,
                primary_volume_quantum_shares,
                secondary.volume,
                secondary_volume_quantum_shares,
            )
        else:
            coarse, coarse_q, fine, fine_q = (
                secondary.volume,
                secondary_volume_quantum_shares,
                primary.volume,
                primary_volume_quantum_shares,
            )
        # A whole-lot source may differ by rounding, including a half-unit tie.
        # Reject a larger difference, a non-multiple, or incomparable precision.
        if (
            coarse_q % fine_q != 0
            or coarse % coarse_q != 0
            or fine % fine_q != 0
            or abs(coarse - fine) > Decimal(coarse_q) / 2
        ):
            return True
    return False


def _reconcile_daily_auxiliary(
    records: list[DailyBarObservation],
    primary: DailyBarObservation,
    shadow: DailyBarObservation,
    shadow_provider: str,
) -> list[str]:
    detail = "VOLUME_QUANTIZED" if primary.volume != shadow.volume else "VALIDATED"
    reasons = [f"OHLCV_SECONDARY_{detail}:{shadow_provider}"]
    if any(
        getattr(primary, key) != getattr(shadow, key) for key in ("open", "high", "low", "close")
    ):
        reasons.append(f"INDEX_PRICE_VALIDATED_AT_REPORTED_PRECISION:{shadow_provider}")
    if primary.amount is None or shadow.amount is None:
        return reasons
    if primary.amount == shadow.amount and primary.amount_unit is shadow.amount_unit:
        return reasons
    # Keep both raw snapshots. Only the disputed session loses the optional amount.
    identity = content_hash({
        "primary": primary.observation_id, "shadow": shadow.observation_id,
        "unavailable_field": "amount",
    })
    records[records.index(primary)] = primary.model_copy(
        update={"amount": None, "observation_id": identity}
    )
    reasons.append(f"DAILY_AMOUNT_CONFLICT_UNAVAILABLE:{shadow_provider}:{primary.session_date}")
    return reasons


def _record_date(record: Any) -> date:
    return (
        getattr(record, "session_date", None)
        or getattr(record, "status_date", None)
        or getattr(record, "announcement_date", None)
        or getattr(record, "ex_date", None)
        or date.min
    )


def _is_st_name(name: str) -> bool:
    normalized = name.upper().lstrip("*")
    return normalized.startswith("ST")


def _optional_date(value: str) -> date | None:
    return date.fromisoformat(value) if value else None


def _optional_decimal(value: str) -> Decimal | None:
    return Decimal(value) if value else None


__all__ = ["MarketReferenceService"]
