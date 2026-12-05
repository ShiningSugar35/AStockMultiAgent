"""Current-investor acquisition orchestration with bounded automatic fallback."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from datetime import UTC, date, datetime, time, timedelta
from threading import Lock
from time import perf_counter
from zoneinfo import ZoneInfo

from astock.core.hashing import content_hash
from astock.core.logging import emit_operational_event
from astock.core.object_store import ObjectStore
from astock.core.request_budget import is_request_budget_exhausted
from astock.core.state import StateStore
from astock.documents.official_web import load_official_web_capture
from astock.financial_sources import FinancialSourceParquetStore, FinancialSourceService
from astock.financial_sources.instrument import FinancialInstrumentResolver
from astock.market_data import MarketReferenceService, ReferenceParquetStore
from astock.research.policy import (
    CapabilityGraph,
    load_default_current_research_policy,
    load_default_provider_registry,
)
from astock.schemas import (
    FinancialPeriodType,
    FinancialSourceReleaseStatus,
    OfficialWebDocumentCapture,
    OperationalSeverity,
    ReferenceCoverageStatus,
    ReferenceDatasetKind,
    SourceSnapshot,
)
from astock.schemas.adaptation import ValidatedResearchPlan
from astock.schemas.documents import DisclosureExchange
from astock.schemas.reference_data import Market, ReferenceSyncReport
from astock.schemas.research_acquisition import (
    AcquisitionAttempt,
    AcquisitionAttemptStatus,
    AcquisitionCapability,
    CapabilityScheduleStep,
    CurrentResearchAcquisitionReport,
    CurrentResearchAcquisitionStatus,
    CurrentResearchSchedule,
    ExternalResearchNeed,
)
from astock.settings import ProjectPaths

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _capability_network_allowed(
    capability: AcquisitionCapability, allow_network: bool,
    blocked: frozenset[AcquisitionCapability],
) -> bool:
    return allow_network and capability not in blocked


def _financial_discovery_network_allowed(
    steps: list[CapabilityScheduleStep], allow_network: bool,
    blocked: frozenset[AcquisitionCapability],
) -> bool:
    financial = {
        AcquisitionCapability.FINANCIAL_ANNUAL, AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
    }
    return allow_network and any(
        step.capability in financial and step.capability not in blocked for step in steps
    )


class CurrentResearchAcquisitionService:
    """Acquire current research inputs first, then freeze one decision timestamp."""

    def __init__(
        self,
        paths: ProjectPaths,
        state: StateStore,
        objects: ObjectStore,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.paths = paths
        self.state = state
        self.objects = objects.bind_state(state)
        self.clock = clock or (lambda: datetime.now(UTC))
        self.policy = load_default_current_research_policy(paths.root)
        self.provider_registry = load_default_provider_registry(paths.root)
        self.capability_graph = CapabilityGraph(self.policy, self.provider_registry, state)
        self._service_lock = Lock()
        self._market_service_instance: MarketReferenceService | None = None
        self._financial_service_instance: FinancialSourceService | None = None

    def acquire(
        self,
        company_id: str,
        market: Market,
        *,
        lookback_days: int | None = None,
        planner_plan_artifact_id: str | None = None,
        reuse_report_artifact_id: str | None = None,
        trusted_identity_capture_ids: tuple[str, ...] = (),
        allow_network: bool = True,
        network_blocked_capabilities: frozenset[AcquisitionCapability] = frozenset(),
    ) -> CurrentResearchAcquisitionReport:
        if market not in {Market.XSHG, Market.XSHE, Market.BJSE}:
            raise ValueError("current company research requires a stock exchange")
        started_at = self.clock()
        planner_plan: ValidatedResearchPlan | None = None
        planner_plan_hash: str | None = None
        if planner_plan_artifact_id is not None:
            planner_plan, planner_plan_hash = self._load_planner_plan(
                planner_plan_artifact_id, company_id, market
            )
        resolved_lookback = lookback_days or self.policy.default_lookback_days
        if not (
            self.policy.minimum_lookback_days
            <= resolved_lookback
            <= self.policy.maximum_lookback_days
        ):
            raise ValueError("current research lookback is outside active policy bounds")
        schedule = self.capability_graph.build(
            company_id,
            market,
            lookback_days=resolved_lookback,
            planned_at=started_at,
            capability_filter=(
                set(planner_plan.acquisition_capabilities) if planner_plan is not None else None
            ),
            planner_plan_artifact_id=planner_plan_artifact_id,
        )
        schedule_ref = self.objects.put_json(schedule.model_dump(mode="json"))
        self.state.register_artifact(
            artifact_id=schedule.schedule_id,
            artifact_type="CurrentResearchSchedule",
            schema_version=schedule.schema_version,
            object_hash=schedule_ref.sha256,
            input_hashes=[
                schedule.policy_hash,
                *([planner_plan_hash] if planner_plan_hash is not None else []),
            ],
        )
        current_date, daily_market_end = _shanghai_acquisition_dates(started_at)
        start = current_date - timedelta(days=resolved_lookback)
        reuse_candidates, candidate_report_hash = self._reusable_attempts(
            reuse_report_artifact_id,
            company_id=company_id,
            market=market,
            resolved_lookback=resolved_lookback,
            planner_plan_artifact_id=planner_plan_artifact_id,
            current_schedule=schedule,
            started_at=started_at,
        )

        financial_capabilities = {
            AcquisitionCapability.FINANCIAL_ANNUAL,
            AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
        }
        financial_by_capability: dict[
            AcquisitionCapability, tuple[date, FinancialPeriodType]
        ] = {}
        period_discovery_reasons: list[str] = []
        period_discovery_snapshots: list[SourceSnapshot] = []
        financial_discovery_done = False
        attempts: list[AcquisitionAttempt] = []
        attempt_by_capability: dict[AcquisitionCapability, AcquisitionAttempt] = {}
        reused_attempts: dict[AcquisitionCapability, AcquisitionAttempt] = {}
        for stage in sorted({step.stage for step in schedule.steps}):
            stage_steps = [
                step
                for step in schedule.steps
                if step.stage == stage and step.capability not in attempt_by_capability
            ]
            for step in stage_steps:
                candidate = reuse_candidates.get(step.capability)
                if candidate is None:
                    continue
                if any(
                    (
                        dependency_attempt := attempt_by_capability.get(dependency)
                    )
                    is None
                    or dependency_attempt.status is not AcquisitionAttemptStatus.SUCCEEDED
                    for dependency in step.dependencies
                ):
                    continue
                attempts.append(candidate)
                attempt_by_capability[step.capability] = candidate
                reused_attempts[step.capability] = candidate

            live_stage_steps = [
                step
                for step in schedule.steps
                if step.stage == stage and step.capability not in attempt_by_capability
            ]
            if (
                not financial_discovery_done
                and any(
                    step.capability in financial_capabilities for step in live_stage_steps
                )
            ):
                financial_specs, period_discovery_reasons, period_discovery_snapshots = (
                    self._discover_financial_periods(
                        company_id, market, current_date,
                        allow_network=_financial_discovery_network_allowed(
                            live_stage_steps, allow_network, network_blocked_capabilities,
                        ),
                    )
                )
                financial_by_capability = {
                    capability: (period_end, period_type)
                    for capability, period_end, period_type in financial_specs
                }
                financial_discovery_done = True

            tasks: dict[AcquisitionCapability, Callable[[], AcquisitionAttempt]] = {}
            for step in live_stage_steps:
                identity_attempt = attempt_by_capability.get(
                    AcquisitionCapability.INSTRUMENT_IDENTITY
                )
                identity_verified = (
                    identity_attempt is not None
                    and identity_attempt.status is AcquisitionAttemptStatus.SUCCEEDED
                )
                tasks[step.capability] = self._task_for_capability(
                    step.capability,
                    company_id,
                    market,
                    start,
                    current_date,
                    daily_market_end,
                    financial_by_capability,
                    identity_verified=identity_verified,
                    trusted_identity_capture_ids=trusted_identity_capture_ids,
                    allow_network=_capability_network_allowed(
                        step.capability, allow_network, network_blocked_capabilities,
                    ),
                )
            stage_results = self._run_parallel(
                tasks, max_workers=schedule.max_workers, company_id=company_id,
            )
            if period_discovery_reasons:
                stage_results = [
                    item.model_copy(
                        update={
                            "internal_reason_codes": sorted(
                                set(item.internal_reason_codes) | set(period_discovery_reasons)
                            )
                        }
                    )
                    if item.capability in financial_by_capability
                    else item
                    for item in stage_results
                ]
            attempts.extend(stage_results)
            attempt_by_capability.update({item.capability: item for item in stage_results})

        reused_report_id = reuse_report_artifact_id if reused_attempts else None
        reused_report_hash = candidate_report_hash if reused_attempts else None

        attempts = sorted(attempts, key=lambda item: item.capability.value)
        external_needs = self._external_needs(company_id, market, attempts)
        core_attempts = [
            item for item in attempts if item.capability in self.policy.core_capabilities
        ]
        if external_needs:
            status = CurrentResearchAcquisitionStatus.NEEDS_EXTERNAL_RESEARCH
        elif all(item.status is AcquisitionAttemptStatus.SUCCEEDED for item in core_attempts):
            if any(
                item.status is not AcquisitionAttemptStatus.SUCCEEDED
                or "OFFICIAL_REVISION_CHECK_INCOMPLETE" in item.internal_reason_codes
                for item in attempts
            ):
                status = CurrentResearchAcquisitionStatus.DEGRADED
            else:
                status = CurrentResearchAcquisitionStatus.READY
        else:
            status = CurrentResearchAcquisitionStatus.DEGRADED

        decision_as_of = self.clock()
        period_snapshot_ids = list(dict.fromkeys(
            item.snapshot_id for item in period_discovery_snapshots
        ))
        identity_payload = {
            "company_id": company_id,
            "market": market.value,
            "started_at": started_at.isoformat(),
            "decision_as_of": decision_as_of.isoformat(),
            "policy_version": schedule.policy_version,
            "policy_hash": schedule.policy_hash,
            "schedule_artifact_id": schedule.schedule_id,
            "planner_plan_artifact_id": planner_plan_artifact_id,
            "reused_report_artifact_id": reused_report_id,
            "allow_network": allow_network,
            **(
                {"period_discovery_snapshot_ids": period_snapshot_ids}
                if period_snapshot_ids else {}
            ),
            "attempts": [item.model_dump(mode="json", exclude={"created_at"}) for item in attempts],
            "external_needs": [
                item.model_dump(mode="json", exclude={"created_at"}) for item in external_needs
            ],
        }
        report_id = f"current-research-acquisition:{content_hash(identity_payload)}"
        report = CurrentResearchAcquisitionReport(
            report_id=report_id,
            company_id=company_id,
            market=market,
            exchange=_disclosure_exchange(market),
            started_at=started_at,
            decision_as_of=decision_as_of,
            status=status,
            policy_version=schedule.policy_version,
            policy_hash=schedule.policy_hash,
            schedule_artifact_id=schedule.schedule_id,
            planner_plan_artifact_id=planner_plan_artifact_id,
            reused_report_artifact_id=reused_report_id,
            automatic_resolution_budget_seconds=schedule.automatic_resolution_budget_seconds,
            attempts=attempts,
            period_discovery_snapshot_ids=period_snapshot_ids,
            external_research_needs=external_needs,
            manual_actions=[],
            created_at=decision_as_of,
        )
        ref = self.objects.put_json(report.model_dump(mode="json"))
        input_hashes = [
            schedule_ref.sha256,
            *([reused_report_hash] if reused_report_hash is not None else []),
            *self._snapshot_object_hashes(attempts),
            *(item.object_sha256 for item in period_discovery_snapshots),
        ]
        input_hashes = list(dict.fromkeys(input_hashes))
        self.state.register_artifact(
            artifact_id=report_id,
            artifact_type="CurrentResearchAcquisitionReport",
            schema_version=report.schema_version,
            object_hash=ref.sha256,
            input_hashes=input_hashes,
        )
        self.state.set_checkpoint(
            scope_type="current-research-acquisition",
            scope_key=f"{market.value}:{company_id}",
            cursor={
                "report_id": report_id,
                "decision_as_of": decision_as_of.isoformat(),
                "status": status.value,
                "external_research_need_count": len(external_needs),
                "reused_report_artifact_id": reused_report_id,
                "reused_capability_count": len(reused_attempts),
            },
            status="SUCCEEDED" if not external_needs else "NEEDS_EXTERNAL_RESEARCH",
            object_hash=ref.sha256,
        )
        emit_operational_event(
            component="current_research_acquisition",
            event="current_research_acquisition_completed",
            severity=(
                OperationalSeverity.INFO
                if status is CurrentResearchAcquisitionStatus.READY
                else OperationalSeverity.WARNING
            ),
            run_id=report_id,
            context={
                "company_id": company_id,
                "market": market.value,
                "status": status.value,
                "automatic_resolution_budget_seconds": (
                    schedule.automatic_resolution_budget_seconds
                ),
                "attempt_count": len(attempts),
                "failed_capabilities": [
                    item.capability.value
                    for item in attempts
                    if item.status is not AcquisitionAttemptStatus.SUCCEEDED
                ],
                "external_research_need_count": len(external_needs),
                "reused_capability_count": len(reused_attempts),
                "allow_network": allow_network,
            },
        )
        return report

    def get(self, report_id: str) -> CurrentResearchAcquisitionReport | None:
        record = self.state.artifact_record(report_id)
        if record is None or str(record["type"]) != "CurrentResearchAcquisitionReport":
            return None
        object_hash = str(record["object_hash"])
        if not self.objects.verify(object_hash):
            return None
        return CurrentResearchAcquisitionReport.model_validate_json(
            self.objects.get_bytes(object_hash)
        )

    def _reusable_attempts(
        self,
        report_artifact_id: str | None,
        *,
        company_id: str,
        market: Market,
        resolved_lookback: int,
        planner_plan_artifact_id: str | None,
        current_schedule: CurrentResearchSchedule,
        started_at: datetime,
    ) -> tuple[dict[AcquisitionCapability, AcquisitionAttempt], str | None]:
        """Reuse only fresh, verified successful capabilities from this request chain."""

        if report_artifact_id is None:
            return {}, None
        record = self.state.artifact_record(report_artifact_id)
        if record is None or str(record["type"]) != "CurrentResearchAcquisitionReport":
            return {}, None
        report_hash = str(record["object_hash"])
        if not self.objects.verify(report_hash):
            return {}, None
        try:
            previous = CurrentResearchAcquisitionReport.model_validate_json(
                self.objects.get_bytes(report_hash)
            )
        except ValueError:
            return {}, None
        if (
            previous.report_id != report_artifact_id
            or previous.company_id != company_id
            or previous.market is not market
            or previous.policy_hash != current_schedule.policy_hash
            or previous.planner_plan_artifact_id != planner_plan_artifact_id
            or previous.decision_as_of > started_at
        ):
            return {}, None
        age_seconds = (started_at - previous.decision_as_of).total_seconds()
        if age_seconds < 0 or age_seconds > current_schedule.automatic_resolution_budget_seconds:
            return {}, None
        if _shanghai_acquisition_dates(previous.started_at) != _shanghai_acquisition_dates(
            started_at
        ):
            return {}, None

        previous_schedule = self._load_schedule(previous.schedule_artifact_id)
        if previous_schedule is None:
            return {}, None
        if (
            previous_schedule.company_id != company_id
            or previous_schedule.market is not market
            or previous_schedule.lookback_days != resolved_lookback
            or previous_schedule.policy_hash != current_schedule.policy_hash
            or previous_schedule.planner_plan_artifact_id != planner_plan_artifact_id
            or self._schedule_contract(previous_schedule)
            != self._schedule_contract(current_schedule)
        ):
            return {}, None

        previous_attempts = {item.capability: item for item in previous.attempts}
        reusable: dict[AcquisitionCapability, AcquisitionAttempt] = {}
        for step in sorted(
            current_schedule.steps,
            key=lambda item: (item.stage, item.capability.value),
        ):
            attempt = previous_attempts.get(step.capability)
            if (
                attempt is None
                or attempt.status is not AcquisitionAttemptStatus.SUCCEEDED
                or not self._attempt_snapshots_reusable(attempt, started_at)
            ):
                continue
            reusable[step.capability] = attempt.model_copy(
                update={
                    "latency_ms": 0,
                    "internal_reason_codes": sorted(
                        set(attempt.internal_reason_codes) | {"SAME_REQUEST_VERIFIED_REUSE"}
                    ),
                    "created_at": started_at,
                }
            )
        if not reusable:
            return {}, None
        return reusable, report_hash

    def _load_schedule(self, artifact_id: str | None) -> CurrentResearchSchedule | None:
        if artifact_id is None:
            return None
        record = self.state.artifact_record(artifact_id)
        if record is None or str(record["type"]) != "CurrentResearchSchedule":
            return None
        object_hash = str(record["object_hash"])
        if not self.objects.verify(object_hash):
            return None
        try:
            schedule = CurrentResearchSchedule.model_validate_json(
                self.objects.get_bytes(object_hash)
            )
        except ValueError:
            return None
        return schedule if schedule.schedule_id == artifact_id else None

    @staticmethod
    def _schedule_contract(
        schedule: CurrentResearchSchedule,
    ) -> tuple[tuple[object, ...], ...]:
        return tuple(
            (
                step.capability,
                step.stage,
                step.core,
                tuple(step.dependencies),
            )
            for step in schedule.steps
        )

    def _attempt_snapshots_reusable(
        self,
        attempt: AcquisitionAttempt,
        started_at: datetime,
    ) -> bool:
        if not attempt.source_snapshot_ids:
            return False
        for snapshot_id in attempt.source_snapshot_ids:
            snapshot = self.state.get_snapshot(snapshot_id)
            if (
                snapshot is None
                or snapshot.available_to_system_at > started_at
                or not self.objects.verify(snapshot.object_sha256)
            ):
                return False
        return True

    def _load_planner_plan(
        self,
        artifact_id: str,
        company_id: str,
        market: Market,
    ) -> tuple[ValidatedResearchPlan, str]:
        record = self.state.artifact_record(artifact_id)
        if record is None or str(record["type"]) != "ValidatedResearchPlan":
            raise ValueError("current acquisition requires a frozen validated research plan")
        object_hash = str(record["object_hash"])
        if not self.objects.verify(object_hash):
            raise ValueError("validated research plan object is unavailable or corrupt")
        plan = ValidatedResearchPlan.model_validate_json(self.objects.get_bytes(object_hash))
        if plan.company_id != company_id or plan.market is not market:
            raise ValueError("validated research plan targets another instrument")
        return plan, object_hash

    def _market_service(self) -> MarketReferenceService:
        service = self._market_service_instance
        if service is not None:
            return service
        with self._service_lock:
            service = self._market_service_instance
            if service is None:
                service = MarketReferenceService(
                    self.state,
                    self.objects,
                    ReferenceParquetStore(self.paths.parquet),
                    self.paths.root / "tests" / "fixtures" / "reference",
                )
                self._market_service_instance = service
        return service

    def _financial_service(self) -> FinancialSourceService:
        service = self._financial_service_instance
        if service is not None:
            return service
        with self._service_lock:
            service = self._financial_service_instance
            if service is None:
                service = FinancialSourceService(
                    self.state,
                    self.objects,
                    FinancialSourceParquetStore(self.paths.parquet / "financial_sources"),
                    self.paths.root,
                )
                self._financial_service_instance = service
        return service

    def _discover_financial_periods(
        self,
        company_id: str,
        market: Market,
        current: date,
        *,
        allow_network: bool = True,
    ) -> tuple[
        list[tuple[AcquisitionCapability, date, FinancialPeriodType]],
        list[str],
        list[SourceSnapshot],
    ]:
        if not allow_network:
            return _current_financial_periods(current), ["LOCAL_ONLY_REPORT_CALENDAR"], []
        financial = self._financial_service()
        factory = financial.provider_factory
        capability = "financial.report_period_index"
        definitions = factory.definitions_for_capability(capability)
        preferred = financial.config.provider_order[0]
        definitions.sort(key=lambda item: item.provider_id != preferred)
        reasons: list[str] = []
        snapshots: list[SourceSnapshot] = []
        eligible: set[date] = set()
        for definition in definitions:
            provider_id = definition.provider_id
            if not factory.claim_capability_attempt(provider_id, capability, live=True):
                reasons.append(f"REPORT_PERIOD_INDEX_CIRCUIT_OPEN:{provider_id}")
                continue
            try:
                provider = financial.providers.get(provider_id) or factory.create(provider_id)
                discover = getattr(provider, "discover_report_periods", None)
                if not callable(discover):
                    raise ValueError("report-period provider unavailable")
                result = discover(company_id, market, live=True)
                if not isinstance(result, tuple) or len(result) != 2:
                    raise ValueError("report-period provider returned invalid result")
                dates, snapshot = result
                if not isinstance(snapshot, SourceSnapshot):
                    raise ValueError("report-period provider returned invalid provenance")
                registered = self.state.get_snapshot(snapshot.snapshot_id)
                if (
                    registered is None or registered.object_sha256 != snapshot.object_sha256
                    or not self.objects.verify(snapshot.object_sha256)
                ):
                    raise ValueError("report-period source is not registered and intact")
                if not isinstance(dates, list) or any(
                    type(item) is not date or (item.month, item.day) not in {
                        (3, 31), (6, 30), (9, 30), (12, 31),
                    } for item in dates
                ):
                    raise ValueError("report-period provider returned invalid dates")
            except Exception as exc:
                if is_request_budget_exhausted(exc):
                    factory.defer_capability_attempt(provider_id, capability, live=True)
                    reasons.append("REPORT_PERIOD_INDEX_BUDGET_EXHAUSTED")
                    break
                factory.record_capability_failure(provider_id, capability, exc, live=True)
                reasons.extend([
                    f"REPORT_PERIOD_INDEX_FAILED:{provider_id}", f"EXCEPTION:{type(exc).__name__}",
                ])
                continue
            factory.record_capability_success(provider_id, capability, live=True)
            snapshots.append(snapshot)
            eligible.update(item for item in dates if item <= current)
            reasons.append(f"REPORT_PERIOD_INDEX_USED:{provider_id}")
            specs, gaps = _select_financial_period_hints(current, eligible)
            if not gaps:
                return specs, reasons, snapshots
            reasons.append(f"REPORT_PERIOD_INDEX_INCOMPLETE:{provider_id}")
        specs, gaps = _select_financial_period_hints(current, eligible)
        return specs, [*reasons, *gaps], snapshots

    def _task_for_capability(
        self,
        capability: AcquisitionCapability,
        company_id: str,
        market: Market,
        start: date,
        current_date: date,
        daily_market_end: date,
        financial_by_capability: dict[AcquisitionCapability, tuple[date, FinancialPeriodType]],
        *,
        identity_verified: bool,
        trusted_identity_capture_ids: tuple[str, ...],
        allow_network: bool = True,
    ) -> Callable[[], AcquisitionAttempt]:
        if capability is AcquisitionCapability.INSTRUMENT_IDENTITY:
            return lambda: self._identity_attempt(
                company_id,
                market,
                trusted_identity_capture_ids=trusted_identity_capture_ids,
                allow_network=allow_network,
            )
        if not allow_network and capability in {
            AcquisitionCapability.DAILY_MARKET, AcquisitionCapability.CORPORATE_ACTIONS,
        }:
            return lambda: self._network_disabled_attempt(capability)
        if capability is AcquisitionCapability.DAILY_MARKET:
            return lambda: self._reference_attempt(
                capability,
                lambda: self._market_service().sync_daily(
                    company_id, market, start, daily_market_end, live=True
                ),
            )
        if capability is AcquisitionCapability.CORPORATE_ACTIONS:
            return lambda: self._reference_attempt(
                capability,
                lambda: self._market_service().sync_corporate_actions(
                    company_id, market, start, current_date, live=True
                ),
            )
        if capability in {
            AcquisitionCapability.FINANCIAL_ANNUAL,
            AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
        }:
            try:
                period_end, period_type = financial_by_capability[capability]
            except KeyError as exc:
                raise ValueError(
                    f"financial capability has no period specification: {capability}"
                ) from exc
            return lambda: self._financial_attempt(
                capability,
                company_id,
                market,
                period_end,
                period_type,
                identity_verified=identity_verified,
                allow_network=allow_network,
            )
        raise ValueError(f"unsupported acquisition capability executor: {capability}")

    @staticmethod
    def _network_disabled_attempt(capability: AcquisitionCapability) -> AcquisitionAttempt:
        return AcquisitionAttempt(
            capability=capability,
            status=AcquisitionAttemptStatus.FAILED,
            provider_path=[],
            fallback_used=False,
            record_count=0,
            latency_ms=0,
            internal_reason_codes=["LOCAL_ONLY_NETWORK_DISABLED"],
            source_snapshot_ids=[],
        )

    def _run_parallel(
        self,
        tasks: dict[AcquisitionCapability, Callable[[], AcquisitionAttempt]],
        *,
        max_workers: int,
        company_id: str,
    ) -> list[AcquisitionAttempt]:
        from astock.research.resource_meter import (
            record_span_counts,
            research_span,
            research_worker,
        )

        def measured(capability: AcquisitionCapability, task: Callable[[], AcquisitionAttempt]):
            with research_worker(), research_span(
                f"acquisition.{capability.value}", stage="DEEP_RESEARCH",
                candidate_id=company_id,
            ):
                record_span_counts(input_count=1)
                result = task()
                record_span_counts(output_count=result.record_count)
                return result

        if not tasks:
            return []
        results: dict[AcquisitionCapability, AcquisitionAttempt] = {}
        with ThreadPoolExecutor(max_workers=min(max_workers, len(tasks))) as executor:
            futures = {
                executor.submit(copy_context().run, measured, capability, task): capability
                for capability, task in tasks.items()
            }
            for future in as_completed(futures):
                capability = futures[future]
                try:
                    results[capability] = future.result()
                except Exception as exc:
                    results[capability] = AcquisitionAttempt(
                        capability=capability,
                        status=AcquisitionAttemptStatus.FAILED,
                        provider_path=[],
                        fallback_used=False,
                        record_count=0,
                        latency_ms=0,
                        internal_reason_codes=[f"UNHANDLED:{type(exc).__name__}"],
                        source_snapshot_ids=[],
                    )
        return [results[key] for key in sorted(results, key=lambda item: item.value)]

    def _identity_attempt(
        self,
        company_id: str,
        market: Market,
        *,
        trusted_identity_capture_ids: tuple[str, ...],
        allow_network: bool = True,
    ) -> AcquisitionAttempt:
        canonical = self._canonical_instrument_identity_attempt(company_id, market)
        if canonical is not None:
            return canonical
        structured = (
            self._reference_attempt(
                AcquisitionCapability.INSTRUMENT_IDENTITY,
                lambda: self._market_service().sync_instrument_identity(
                    company_id, market, live=True,
                ),
            )
            if allow_network
            else self._network_disabled_attempt(AcquisitionCapability.INSTRUMENT_IDENTITY)
        )
        if structured.status is AcquisitionAttemptStatus.SUCCEEDED:
            return structured

        trusted = self._trusted_exchange_identity_capture(
            company_id,
            market,
            trusted_identity_capture_ids,
        )
        if trusted is None:
            return structured
        capture, source_snapshot_ids = trusted
        return AcquisitionAttempt(
            capability=AcquisitionCapability.INSTRUMENT_IDENTITY,
            status=AcquisitionAttemptStatus.SUCCEEDED,
            provider_path=list(dict.fromkeys([*structured.provider_path, capture.source_id])),
            fallback_used=True,
            record_count=1,
            latency_ms=structured.latency_ms,
            internal_reason_codes=sorted(
                {
                    *structured.internal_reason_codes,
                    "OFFICIAL_EXCHANGE_DOCUMENT_IDENTITY_FALLBACK",
                }
            ),
            source_snapshot_ids=list(
                dict.fromkeys([*structured.source_snapshot_ids, *source_snapshot_ids])
            ),
        )


    def _canonical_instrument_identity_attempt(
        self,
        company_id: str,
        market: Market,
    ) -> AcquisitionAttempt | None:
        """Reuse one verified canonical Instrument Master before any live identity fetch."""

        started = perf_counter()
        try:
            binding = FinancialInstrumentResolver(
                self.state,
                self.objects,
                self.paths.parquet,
            ).resolve(
                company_id,
                market,
                as_of=datetime.now(UTC),
            )
        except (OSError, ValueError):
            return None

        service = self._market_service()
        scopes = (f"{market.value}:{company_id}", market.value)
        for scope_key in scopes:
            status = service.status(ReferenceDatasetKind.INSTRUMENT_MASTER, scope_key)
            release = status.get("release")
            if (
                status.get("status") != "AVAILABLE"
                or not isinstance(release, dict)
                or release.get("release_id") != binding.release_id
            ):
                continue
            raw_snapshot_ids = [
                str(item)
                for item in release.get("raw_snapshot_ids", [])
                if isinstance(item, str) and item
            ]
            if not raw_snapshot_ids:
                return None
            provider_id = str(release.get("provider_id") or "")
            provider_path = self._source_path(raw_snapshot_ids)
            if not provider_path and provider_id:
                provider_path = [provider_id]
            return AcquisitionAttempt(
                capability=AcquisitionCapability.INSTRUMENT_IDENTITY,
                status=AcquisitionAttemptStatus.SUCCEEDED,
                provider_path=provider_path,
                fallback_used=False,
                record_count=1,
                latency_ms=_latency_ms(started),
                internal_reason_codes=["CANONICAL_INSTRUMENT_MASTER_REUSED"],
                source_snapshot_ids=raw_snapshot_ids,
            )
        return None

    def _trusted_exchange_identity_capture(
        self,
        company_id: str,
        market: Market,
        capture_ids: tuple[str, ...],
    ) -> tuple[OfficialWebDocumentCapture, tuple[str, ...]] | None:
        expected_source = {
            Market.XSHG: "sse-official-web",
            Market.XSHE: "szse-official-web",
            Market.BJSE: "bse-official-web",
        }[market]
        now = self.clock()
        freshness_floor = now - timedelta(days=180)
        for capture_id in capture_ids:
            try:
                capture, document, _snapshot = load_official_web_capture(
                    self.state, self.objects, capture_id, company_id=company_id, as_of=now,
                )
            except (TypeError, ValueError):
                continue
            if capture.source_id != expected_source or document.published_at < freshness_floor:
                continue
            return capture, (capture.snapshot_id, capture.admission_snapshot_id)
        return None

    def _reference_attempt(
        self,
        capability: AcquisitionCapability,
        action: Callable[[], ReferenceSyncReport],
    ) -> AcquisitionAttempt:
        started = perf_counter()
        try:
            report = action()
        except Exception as exc:
            return AcquisitionAttempt(
                capability=capability,
                status=AcquisitionAttemptStatus.FAILED,
                provider_path=[],
                fallback_used=False,
                record_count=0,
                latency_ms=_latency_ms(started),
                internal_reason_codes=[f"EXCEPTION:{type(exc).__name__}"],
                source_snapshot_ids=[],
            )
        provider_path = self._source_path(report.raw_snapshot_ids)
        if report.status is ReferenceCoverageStatus.COMPLETE:
            status = AcquisitionAttemptStatus.SUCCEEDED
        elif report.status in {ReferenceCoverageStatus.PARTIAL, ReferenceCoverageStatus.EMPTY}:
            status = AcquisitionAttemptStatus.PARTIAL
        else:
            status = AcquisitionAttemptStatus.FAILED
        return AcquisitionAttempt(
            capability=capability,
            status=status,
            provider_path=provider_path or ([report.provider_id] if report.provider_id else []),
            fallback_used=len(provider_path) > 1
            or any("FALLBACK" in code for code in report.reason_codes),
            record_count=report.coverage.record_count,
            latency_ms=_latency_ms(started),
            internal_reason_codes=sorted(set(report.reason_codes)),
            source_snapshot_ids=list(dict.fromkeys(report.raw_snapshot_ids)),
        )

    def _financial_attempt(
        self,
        capability: AcquisitionCapability,
        company_id: str,
        market: Market,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        identity_verified: bool = True,
        allow_network: bool = True,
    ) -> AcquisitionAttempt:
        if not identity_verified and not allow_network:
            return self._network_disabled_attempt(capability)
        if not identity_verified:
            return self._financial_secondary_hint_attempt(
                capability, company_id, market, period_end
            )
        started = perf_counter()
        try:
            report = self._financial_service().sync(
                company_id,
                market,
                period_end,
                period_type,
                as_of=None,
                live=True,
                cross_check=False,
                allow_network=allow_network,
            )
        except Exception as exc:
            return AcquisitionAttempt(
                capability=capability,
                status=AcquisitionAttemptStatus.FAILED,
                provider_path=[],
                fallback_used=False,
                record_count=0,
                latency_ms=_latency_ms(started),
                internal_reason_codes=[f"EXCEPTION:{type(exc).__name__}"],
                source_snapshot_ids=[],
            )
        provider_path = list(report.provider_ids)
        if report.official_snapshot_id:
            snapshot = self.state.get_snapshot(report.official_snapshot_id)
            if snapshot is not None:
                provider_path.append(snapshot.source_id.split(":", maxsplit=1)[0])
        provider_path = list(dict.fromkeys(provider_path))
        if report.status is FinancialSourceReleaseStatus.CERTIFIED:
            status = AcquisitionAttemptStatus.SUCCEEDED
        elif report.status is FinancialSourceReleaseStatus.NEEDS_INFO:
            status = AcquisitionAttemptStatus.PARTIAL
        else:
            status = AcquisitionAttemptStatus.FAILED
        return AcquisitionAttempt(
            capability=capability,
            status=status,
            provider_path=provider_path,
            fallback_used=(
                len(report.provider_ids) > 1
                or any(code.endswith("_FALLBACK_USED") for code in report.reason_codes)
                or "EXISTING_CERTIFIED_RELEASE_REUSED" in report.reason_codes
                or "OFFICIAL_DOCUMENT_RECOVERY_USED" in report.reason_codes
            ),
            record_count=(report.coverage.source_observation_count
                          if status is AcquisitionAttemptStatus.PARTIAL
                          else report.coverage.certified_fact_count),
            latency_ms=_latency_ms(started),
            internal_reason_codes=sorted(set(report.reason_codes)),
            source_snapshot_ids=list(dict.fromkeys([
                *report.raw_snapshot_ids,
                *([report.official_snapshot_id] if report.official_snapshot_id else []),
            ])),
        )

    def _financial_secondary_hint_attempt(
        self,
        capability: AcquisitionCapability,
        company_id: str,
        market: Market,
        period_end: date,
    ) -> AcquisitionAttempt:
        started = perf_counter()
        financial = self._financial_service()
        providers = [
            financial.providers[provider_id] for provider_id in financial.config.provider_order
        ]
        provider_path: list[str] = []
        snapshot_ids: list[str] = []
        reason_codes = {"INSTRUMENT_IDENTITY_UNVERIFIED"}
        record_count = 0
        succeeded_provider_index: int | None = None
        for index, provider in enumerate(providers):
            provider_path.append(provider.provider_id)
            try:
                batch = provider.fetch(company_id, market, period_end, live=True)
            except Exception as exc:
                reason_codes.add(f"{provider.provider_id.upper().replace('-', '_')}_FAILED")
                reason_codes.add(f"EXCEPTION:{type(exc).__name__}")
                continue
            snapshot_ids.extend(snapshot.snapshot_id for snapshot in batch.snapshots)
            current_count = sum(len(rows) for rows in batch.tables.values())
            if current_count:
                record_count = current_count
                succeeded_provider_index = index
                break
        return AcquisitionAttempt(
            capability=capability,
            status=(
                AcquisitionAttemptStatus.PARTIAL
                if record_count
                else AcquisitionAttemptStatus.FAILED
            ),
            provider_path=provider_path,
            fallback_used=bool(succeeded_provider_index and succeeded_provider_index > 0),
            record_count=record_count,
            latency_ms=_latency_ms(started),
            internal_reason_codes=sorted(reason_codes),
            source_snapshot_ids=list(dict.fromkeys(snapshot_ids)),
        )

    def _source_path(self, snapshot_ids: list[str]) -> list[str]:
        result: list[str] = []
        for snapshot_id in snapshot_ids:
            snapshot = self.state.get_snapshot(snapshot_id)
            if snapshot is None:
                continue
            source = snapshot.source_id
            if source.startswith("cninfo-disclosures"):
                source = "cninfo-disclosures"
            if source not in result:
                result.append(source)
        return result

    def _snapshot_object_hashes(self, attempts: list[AcquisitionAttempt]) -> list[str]:
        hashes: list[str] = []
        for attempt in attempts:
            for snapshot_id in attempt.source_snapshot_ids:
                snapshot = self.state.get_snapshot(snapshot_id)
                if snapshot is not None and snapshot.object_sha256 not in hashes:
                    hashes.append(snapshot.object_sha256)
        return hashes

    def _external_needs(
        self,
        company_id: str,
        market: Market,
        attempts: list[AcquisitionAttempt],
    ) -> list[ExternalResearchNeed]:
        by_capability = {item.capability: item for item in attempts}
        needs: list[ExternalResearchNeed] = []
        for capability_policy in sorted(
            self.policy.capabilities.values(), key=lambda item: item.capability.value
        ):
            attempt = by_capability.get(capability_policy.capability)
            status = attempt.status if attempt is not None else AcquisitionAttemptStatus.FAILED
            if status not in capability_policy.external_on:
                continue
            needs.append(
                ExternalResearchNeed(
                    capability=capability_policy.capability,
                    research_question=capability_policy.research_question.format(
                        company_id=company_id,
                        market=market.value,
                    ),
                    preferred_authorities=list(capability_policy.preferred_authorities),
                )
            )
        return needs


def _shanghai_acquisition_dates(started_at: datetime) -> tuple[date, date]:
    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValueError("current research clock must return a timezone-aware datetime")
    local_started_at = started_at.astimezone(_SHANGHAI)
    current_date = local_started_at.date()
    daily_market_end = (
        current_date if local_started_at.time() >= time(15, 0) else current_date - timedelta(days=1)
    )
    return current_date, daily_market_end


def _select_financial_period_hints(
    current: date, eligible: set[date],
) -> tuple[list[tuple[AcquisitionCapability, date, FinancialPeriodType]], list[str]]:
    """An incomplete index guides acquisition, never proves a newer report absent."""
    fallback = _current_financial_periods(current)
    if not eligible:
        return fallback, ["CONSERVATIVE_REPORT_CALENDAR_FALLBACK"]
    annual_date = max((item for item in eligible if item.month == 12), default=None)
    interim_date = max((item for item in eligible if item.month in {3, 6, 9}), default=None)
    annual_floor = date(current.year - (1 if current.month >= 5 else 2), 12, 31)
    gaps: list[str] = []
    if annual_date is None or annual_date < annual_floor:
        annual_date = fallback[0][1]
        gaps.append("CONSERVATIVE_ANNUAL_CALENDAR_FALLBACK")
    if interim_date is None or interim_date < fallback[1][1]:
        interim_date = fallback[1][1]
        gaps.append("CONSERVATIVE_INTERIM_CALENDAR_FALLBACK")
    return [
        (AcquisitionCapability.FINANCIAL_ANNUAL, annual_date, FinancialPeriodType.ANNUAL),
        (AcquisitionCapability.FINANCIAL_LATEST_INTERIM, interim_date,
         FinancialPeriodType.SEMIANNUAL if interim_date.month == 6
         else FinancialPeriodType.QUARTERLY),
    ], gaps


def _current_financial_periods(
    current: date,
) -> list[tuple[AcquisitionCapability, date, FinancialPeriodType]]:
    annual = (
        AcquisitionCapability.FINANCIAL_ANNUAL,
        date(current.year - 1, 12, 31),
        FinancialPeriodType.ANNUAL,
    )
    if current.month >= 11:
        interim = (
            AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
            date(current.year, 9, 30),
            FinancialPeriodType.QUARTERLY,
        )
    elif current.month >= 9:
        interim = (
            AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
            date(current.year, 6, 30),
            FinancialPeriodType.SEMIANNUAL,
        )
    elif current.month >= 5:
        interim = (
            AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
            date(current.year, 3, 31),
            FinancialPeriodType.QUARTERLY,
        )
    else:
        interim = (
            AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
            date(current.year - 1, 9, 30),
            FinancialPeriodType.QUARTERLY,
        )
    return [annual, interim]


def _disclosure_exchange(market: Market) -> DisclosureExchange | None:
    if market is Market.XSHG:
        return DisclosureExchange.SSE
    if market is Market.XSHE:
        return DisclosureExchange.SZSE
    return None


def _latency_ms(started: float) -> int:
    return max(0, round((perf_counter() - started) * 1000))


__all__ = ["CurrentResearchAcquisitionService"]
