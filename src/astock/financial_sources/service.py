"""Recorded-by-default financial source to official evidence to audit pipeline."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock
from typing import Any

from pydantic import Field, ValidationError

from astock.core.errors import AStockError, ProviderError, StorageError
from astock.core.hashing import canonical_json_bytes, content_hash, sha256_bytes
from astock.core.object_store import ObjectStore
from astock.core.request_budget import RequestBudgetExhausted, is_request_budget_exhausted
from astock.core.state import StateStore
from astock.evidence import EvidenceRepository
from astock.financial_integrity import FinancialIntegrityService
from astock.financial_sources.certification import FinancialPdfCertifier, values_equivalent
from astock.financial_sources.config import (
    FinancialFieldMapping,
    FinancialSourceConfig,
    load_financial_field_mappings,
    load_financial_source_config,
)
from astock.financial_sources.instrument import (
    FinancialInstrumentBinding,
    FinancialInstrumentResolver,
)
from astock.financial_sources.official import (
    OfficialFinancialReport,
    OfficialFinancialReportService,
    official_source_unavailable,
)
from astock.financial_sources.repository import (
    FinancialSourceReleaseRepository,
    _official_lineage_snapshot_ids,
    _release_identity,
)
from astock.financial_sources.storage import FinancialSourceParquetStore
from astock.providers import ProviderFactory, load_provider_registry, load_transport_profiles
from astock.providers.dialects import load_provider_dialects
from astock.providers.financial_base import (
    FinancialProviderBase,
    FinancialProviderPayload,
    FinancialRawCaptureError,
)
from astock.schemas import (
    FinancialAuditRequest,
    FinancialDurationSemantics,
    FinancialFact,
    FinancialFieldCode,
    FinancialIndustryProfile,
    FinancialPeriodType,
    FinancialSourceCoverage,
    FinancialSourceObservation,
    FinancialSourceReleaseManifest,
    FinancialSourceReleaseStatus,
    FinancialSourceSyncReport,
    FinancialStatementScope,
    FinancialStatementType,
    FinancialUnit,
    InstrumentType,
    Market,
    OfficialFinancialLineageKind,
)
from astock.schemas.financial_sources import FinancialProviderReportVersion


class _HistoricalPitManifest(FinancialSourceReleaseManifest):
    """The original v2 format included this identifier in the release identity."""

    official_pit_id: str = Field(pattern=r"^pit:[0-9a-f]{64}$")


def _pit_id(manifest: FinancialSourceReleaseManifest) -> str | None:
    return manifest.official_pit_id if isinstance(manifest, _HistoricalPitManifest) else None


def _parse_verified_release_identity(raw: bytes) -> FinancialSourceReleaseManifest:
    payload = json.loads(raw)
    if (
        isinstance(payload, dict)
        and payload.get("schema_version") == "financial-source-release-v2"
        and "official_pit_id" in payload
    ):
        historical = _HistoricalPitManifest.model_validate_json(raw)
        identity = {**_release_identity(historical), "official_pit_id": historical.official_pit_id}
        manifest: FinancialSourceReleaseManifest = historical
    else:
        manifest = FinancialSourceReleaseManifest.model_validate_json(raw)
        identity = _release_identity(manifest)
    if content_hash(identity) != manifest.release_id:
        raise ValueError("Financial release identity mismatch")
    return manifest


@dataclass(frozen=True)
class VerifiedFinancialRelease:
    manifest: FinancialSourceReleaseManifest
    facts: tuple[FinancialFact, ...]
    observations: tuple[FinancialSourceObservation, ...]


class FinancialSourceService:
    def __init__(
        self,
        state: StateStore,
        objects: ObjectStore,
        parquet: FinancialSourceParquetStore,
        project_root: Path,
    ) -> None:
        self.state = state
        self.objects = objects.bind_state(state)
        self.parquet = parquet
        self.root = project_root.resolve()
        self.config: FinancialSourceConfig = load_financial_source_config(
            self.root / "configs" / "financial_sources.yaml"
        )
        self.mappings = load_financial_field_mappings(
            self.root / "configs" / "financial_field_mappings.yaml"
        )
        self.provider_registry = load_provider_registry(
            self.root / "configs" / "provider_registry.yaml"
        )
        self.provider_factory = ProviderFactory(
            self.provider_registry,
            load_transport_profiles(self.root / "configs" / "transport_profiles.yaml"),
            objects,
            state,
            self.root / "tests" / "fixtures",
            dialects=load_provider_dialects(self.root / "configs" / "provider_dialects.yaml"),
        )
        self.providers: dict[str, FinancialProviderBase] = {}
        for provider_id in self.config.provider_order:
            provider = self.provider_factory.create(provider_id)
            if not isinstance(provider, FinancialProviderBase):
                raise ValueError(f"Financial provider adapter type mismatch: {provider_id}")
            self.providers[provider_id] = provider

        self.official = OfficialFinancialReportService(
            state,
            objects,
            self.config.official_reports_fixture,
            self.provider_factory,
        )
        self.repository = FinancialSourceReleaseRepository(state)
        self.instruments = FinancialInstrumentResolver(state, objects, parquet.root.parent)
        self._sync_lock = Lock()

    def sync(
        self,
        company_id: str,
        market: Market,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime | None = None,
        live: bool = False,
        cross_check: bool = False,
        allow_network: bool = True,
    ) -> FinancialSourceSyncReport:
        with self._sync_lock:
            return self._sync_serialized(
                company_id,
                market,
                period_end,
                period_type,
                as_of=as_of,
                live=live,
                cross_check=cross_check,
                allow_network=allow_network,
            )

    def _sync_serialized(
        self,
        company_id: str,
        market: Market,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime | None = None,
        live: bool = False,
        cross_check: bool = False,
        allow_network: bool = True,
    ) -> FinancialSourceSyncReport:
        explicit_as_of = as_of is not None
        effective_as_of = as_of or datetime.now(UTC)
        if effective_as_of.tzinfo is None or effective_as_of.utcoffset() is None:
            raise ValueError("financial source as_of must include a timezone")
        job_id = self.state.create_job(
            "financial-source-sync",
            content_hash(
                {
                    "company_id": company_id,
                    "market": market,
                    "period_end": period_end,
                    "period_type": period_type,
                    "as_of": effective_as_of,
                    "live": live,
                    "cross_check": cross_check,
                    "allow_network": allow_network,
                }
            ),
        )
        attempt = self.state.start_attempt(job_id)
        try:
            report = self._sync(
                company_id,
                market,
                period_end,
                period_type,
                as_of=effective_as_of,
                live=live,
                cross_check=cross_check,
                explicit_as_of=explicit_as_of,
                allow_network=allow_network,
            )
            self.state.finish_attempt(attempt)
            self.state.finish_job(
                job_id,
                "SUCCEEDED"
                if report.status is FinancialSourceReleaseStatus.CERTIFIED
                else "PERMANENT_FAILED",
            )
            return report
        except Exception as exc:
            retryable = isinstance(exc, AStockError) and exc.retryable
            self.state.finish_attempt(
                attempt,
                error_class=type(exc).__name__,
                retryable=retryable,
            )
            self.state.finish_job(job_id, "RETRYABLE_FAILED" if retryable else "PERMANENT_FAILED")
            raise

    def _reuse_certified_report(
        self,
        company_id: str,
        market: Market,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime,
        refresh_gaps: list[str],
        attempt_snapshot_ids: list[str],
    ) -> FinancialSourceSyncReport | None:
        existing = self.repository.get(
            company_id, period_end.isoformat(), period_type.value, as_of=as_of,
        )
        if existing is None:
            return None
        manifest = self._verified_manifest(existing)
        if manifest.market is not market:
            raise ValueError("Cached financial release exchange mismatch")
        if not _is_formal_release_visible(manifest, as_of):
            return None
        reasons = [*manifest.coverage.reason_codes, "EXISTING_CERTIFIED_RELEASE_REUSED"]
        if refresh_gaps:
            reasons.extend([
                "OFFICIAL_REVISION_CHECK_INCOMPLETE",
                *(
                    "OFFICIAL_DISCOVERY_NO_MATCH"
                    if code == "OFFICIAL_REPORT_NOT_AVAILABLE_AT_AS_OF" else code
                    for code in refresh_gaps
                    if code != "OFFICIAL_EXCHANGE_FALLBACK_BLOCKED"
                ),
            ])
        report = _report_from_manifest(manifest, str(existing["manifest_object_hash"]), reasons)
        # The report is an acquisition receipt; the release's immutable provenance
        # and counts remain unchanged. Retain new raw hints for further recovery.
        return report.model_copy(update={
            "raw_snapshot_ids": list(dict.fromkeys([
                *manifest.raw_snapshot_ids, *attempt_snapshot_ids,
            ])),
        })

    def _lookup_official_report(
        self,
        company_id: str,
        market: Market,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime,
        live: bool,
        allow_network: bool,
        official_coverage: str,
    ) -> tuple[OfficialFinancialReport | None, list[str]]:
        """Keep expected source gaps distinct from verified absence and integrity failure."""
        try:
            official = self.official.get(
                company_id,
                market,
                period_end,
                period_type,
                as_of=as_of,
                live=live,
                **({"allow_network": False} if not allow_network or (
                    live and official_coverage == "UNAVAILABLE"
                ) else {}),
            )
        except RequestBudgetExhausted:
            return None, ["OFFICIAL_REPORT_BUDGET_EXHAUSTED", "OFFICIAL_REVISION_CHECK_INCOMPLETE"]
        except ProviderError as exc:
            # An unavailable official source must not erase registered structured
            # captures. Integrity, policy, storage and unexpected failures raise.
            if not live or not allow_network or not official_source_unavailable(exc):
                raise
            return None, [
                f"OFFICIAL_REPORT_ACQUISITION_FAILED:{exc.failure_class.value}",
                "OFFICIAL_EXCHANGE_FALLBACK_REQUIRED",
            ]
        if official is not None:
            return official, list(official.refresh_gaps)
        if live and official_coverage != "AVAILABLE":
            return None, ["OFFICIAL_FINANCIAL_REPORT_COVERAGE_INSUFFICIENT"]
        reasons = ["OFFICIAL_REPORT_NOT_AVAILABLE_AT_AS_OF"]
        if live:
            reasons.append("OFFICIAL_EXCHANGE_FALLBACK_BLOCKED")
        return None, reasons

    def _sync(
        self,
        company_id: str,
        market: Market,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime,
        live: bool,
        cross_check: bool,
        explicit_as_of: bool,
        allow_network: bool = True,
    ) -> FinancialSourceSyncReport:
        _ = explicit_as_of
        binding = self.instruments.resolve(company_id, market, as_of=as_of)
        official_coverage = self.config.official_market_coverage.get(market, "UNAVAILABLE")
        reasons: list[str] = []
        observations: list[FinancialSourceObservation] = []
        partial_observations: list[FinancialSourceObservation] = []
        successful_providers = 0
        captured_snapshots = []
        first_success_index: int | None = None
        budget_exhausted = False
        provider_order = [
            provider_id for provider_id in self.config.provider_order
            if allow_network and (live or getattr(
                self.providers[provider_id], "recorded_supported", True,
            ))
        ]
        if live and allow_network:
            preferred_provider = (
                self.config.provider_order[0] if self.config.provider_order else None
            )
            ranked_definitions = self.provider_factory.definitions_for_capability(
                "financial.statement_values",
                source_hint=preferred_provider,
            )
            provider_order = [
                definition.provider_id
                for definition in ranked_definitions
                if definition.provider_id in self.providers
            ]
            provider_order.sort(key=lambda provider_id: provider_id != preferred_provider)
            excluded = [
                provider_id
                for provider_id in self.config.provider_order
                if provider_id not in provider_order
            ]
            reasons.extend(
                f"{_provider_reason_token(provider_id)}_HEALTH_OR_BREAKER_SKIPPED"
                for provider_id in excluded
            )
        for index, provider_id in enumerate(provider_order):
            provider = self.providers[provider_id]
            if not self.provider_factory.claim_capability_attempt(
                provider_id,
                "financial.statement_values",
                live=live,
            ):
                reasons.append(f"{_provider_reason_token(provider_id)}_FINANCIAL_CIRCUIT_OPEN")
                continue
            try:
                payload = provider.fetch(company_id, market, period_end, live=live)
                captured_snapshots.extend(payload.snapshots)
                parsed, parsed_reasons = _parse_provider(
                    payload,
                    self.mappings,
                    company_id,
                    period_end,
                    period_type,
                    binding,
                    as_of=None,
                )
                reasons.extend(parsed_reasons)
                if _critical_missing(parsed):
                    partial_observations.extend(parsed)
                    reasons.append(
                        f"{_provider_reason_token(provider_id)}_CRITICAL_PERIOD_OR_TABLE_MISSING"
                    )
                    # A parsed issuer/period coverage gap is not evidence that the
                    # provider is unavailable for other requests. Keep the gap and
                    # raw captures, try another source, and release any half-open claim.
                    self.provider_factory.defer_capability_attempt(
                        provider_id,
                        "financial.statement_values",
                        live=live,
                    )
                    continue
                self.provider_factory.record_capability_success(
                    provider_id,
                    "financial.statement_values",
                    live=live,
                )
                observations.extend(parsed)
                successful_providers += 1
                if first_success_index is None:
                    first_success_index = index
                    if index > 0:
                        reasons.append(f"{_provider_reason_token(provider_id)}_FALLBACK_USED")
                else:
                    reasons.append(f"{_provider_reason_token(provider_id)}_CROSS_CHECK_USED")
                if not cross_check:
                    break
            except (
                FinancialRawCaptureError,
                RequestBudgetExhausted,
                ProviderError,
                KeyError,
                TypeError,
                ValueError,
                ValidationError,
            ) as exc:
                if isinstance(exc, FinancialRawCaptureError):
                    captured_snapshots.extend(exc.snapshots)
                elif isinstance(exc, ProviderError):
                    snapshot_ids = list(exc.details.get("financial_snapshot_ids", []))
                    if exc.details.get("snapshot_id"):
                        snapshot_ids.append(str(exc.details["snapshot_id"]))
                    captured_snapshots.extend(
                        snapshot for snapshot_id in snapshot_ids
                        if (snapshot := self.state.get_snapshot(snapshot_id)) is not None
                    )
                    reasons.append(
                        f"{_provider_reason_token(provider_id)}_{exc.failure_class.value}"
                    )
                if is_request_budget_exhausted(exc):
                    self.provider_factory.defer_capability_attempt(
                        provider_id, "financial.statement_values", live=live,
                    )
                    reasons.append("FINANCIAL_REQUEST_BUDGET_EXHAUSTED")
                    budget_exhausted = True
                    break
                self.provider_factory.record_capability_failure(
                    provider_id,
                    "financial.statement_values",
                    exc,
                    live=live,
                )
                reasons.append(f"{_provider_reason_token(provider_id)}_FINANCIAL_FAILED")

        if cross_check and successful_providers > 1:
            reasons.extend(_cross_provider_conflicts(observations))
        if live:
            as_of = max(
                as_of,
                datetime.now(UTC),
                *(snapshot.available_to_system_at for snapshot in captured_snapshots),
            )
        captured_snapshot_ids = list(
            dict.fromkeys(snapshot.snapshot_id for snapshot in captured_snapshots)
        )
        raw_snapshot_ids = list(dict.fromkeys(item.source_snapshot_id for item in observations))
        provider_ids = list(dict.fromkeys(item.provider_id for item in observations))
        observed_statements = list(dict.fromkeys(item.statement_type for item in observations))
        official, official_gaps = self._lookup_official_report(
            company_id, market, period_end, period_type,
            as_of=as_of, live=live, allow_network=allow_network and not budget_exhausted,
            official_coverage=official_coverage,
        )
        if budget_exhausted:
            official_gaps = [
                *official_gaps, "FINANCIAL_REQUEST_BUDGET_EXHAUSTED",
                "OFFICIAL_REVISION_CHECK_INCOMPLETE",
            ]
        if official is None:
            # A source outage is not a revocation of an already verified exact-period
            # release. Reuse its facts, not a fabricated fresh revision or certification.
            if live or not allow_network:
                reused = self._reuse_certified_report(
                    company_id, market, period_end, period_type, as_of=as_of,
                    refresh_gaps=official_gaps if live and allow_network else [],
                    attempt_snapshot_ids=captured_snapshot_ids,
                )
                if reused is not None:
                    return reused
            # Preserve validated structured observations as hints, without writing
            # a certified release or combining incomplete vendors into one statement.
            hints = observations or partial_observations
            if hints:
                reasons.append("STRUCTURED_FINANCIAL_VALUES_AVAILABLE_UNCERTIFIED")
            else:
                reasons.append("STRUCTURED_FINANCIAL_SOURCES_UNAVAILABLE")
            reasons.extend(official_gaps)
            return self._empty_report(
                company_id,
                period_end,
                period_type,
                list(dict.fromkeys(item.provider_id for item in hints))
                or list(self.config.provider_order),
                list(dict.fromkeys([*raw_snapshot_ids, *captured_snapshot_ids])),
                FinancialSourceReleaseStatus.NEEDS_INFO,
                reasons,
                list(dict.fromkeys(item.statement_type for item in hints)),
                source_count=len(hints),
            )
        if official.document.publisher not in self.config.allowed_official_publishers:
            reasons.append("OFFICIAL_PUBLISHER_NOT_ALLOWED")
            return self._empty_report(
                company_id,
                period_end,
                period_type,
                provider_ids or list(self.config.provider_order),
                raw_snapshot_ids or captured_snapshot_ids,
                FinancialSourceReleaseStatus.NEEDS_INFO,
                reasons,
                observed_statements,
                source_count=len(observations),
                official_snapshot_id=official.snapshot.snapshot_id,
            )
        certifier = FinancialPdfCertifier(self.state, self.objects)
        if not observations:
            extracted, extraction_reasons = certifier.extract_values(
                official,
                period_end,
                period_type,
                self.mappings,
            )
            reasons.extend(extraction_reasons)
            observations = _official_recovery_observations(
                company_id,
                period_end,
                period_type,
                binding,
                official,
                extracted,
            )
            if not observations:
                reasons.extend(
                    [
                        "STRUCTURED_FINANCIAL_SOURCES_UNAVAILABLE",
                        "NO_EXACT_OFFICIAL_FINANCIAL_FACT",
                    ]
                )
                return self._empty_report(
                    company_id,
                    period_end,
                    period_type,
                    list(self.config.provider_order),
                    list(
                        dict.fromkeys(
                            [
                                *captured_snapshot_ids,
                                official.index_snapshot.snapshot_id,
                                official.snapshot.snapshot_id,
                            ]
                        )
                    ),
                    FinancialSourceReleaseStatus.NEEDS_INFO,
                    reasons,
                    [],
                    source_count=0,
                    official_snapshot_id=official.snapshot.snapshot_id,
                )
            reasons.extend(
                [
                    "STRUCTURED_FINANCIAL_SOURCES_UNAVAILABLE",
                    "OFFICIAL_DOCUMENT_RECOVERY_USED",
                ]
            )
            provider_ids = ["official-financial-document"]
            raw_snapshot_ids = list(
                dict.fromkeys(
                    [
                        *captured_snapshot_ids,
                        official.index_snapshot.snapshot_id,
                        official.snapshot.snapshot_id,
                    ]
                )
            )
            observed_statements = list(dict.fromkeys(item.statement_type for item in observations))
        else:
            _append_optional_official_values(
                certifier, official, self.mappings, company_id, period_end, period_type, binding,
                observations, provider_ids, raw_snapshot_ids, reasons,
            )
        provider_available = max(item.available_to_system_at for item in observations)
        _, source_hash, source_descriptor = self.parquet.write_observations(
            company_id, period_end, provider_available, observations
        )
        facts, certification_reasons = certifier.certify(official, observations, self.mappings)
        reasons.extend(certification_reasons)
        if not facts:
            reasons.append("NO_EXACT_OFFICIAL_FINANCIAL_FACT")
            return self._empty_report(
                company_id,
                period_end,
                period_type,
                provider_ids,
                raw_snapshot_ids,
                FinancialSourceReleaseStatus.NEEDS_INFO,
                reasons,
                observed_statements,
                source_count=len(observations),
                official_snapshot_id=official.snapshot.snapshot_id,
            )
        available = max(
            binding.available_to_system_at,
            official.index_snapshot.available_to_system_at,
            official.snapshot.available_to_system_at,
            *(item.available_to_system_at for item in observations),
            *(fact.created_at for fact in facts),
        )
        _, certified_hash, certified_descriptor = self.parquet.write_facts(
            company_id, period_end, available, facts
        )
        coverage = FinancialSourceCoverage(
            created_at=available,
            provider_ids=provider_ids,
            statements_requested=list(self.config.required_statements),
            statements_observed=observed_statements,
            source_observation_count=len(observations),
            certified_fact_count=len(facts),
            reason_codes=list(dict.fromkeys(reasons)),
        )
        historical_row = self.repository.get(
            company_id,
            period_end.isoformat(),
            period_type.value,
        )
        historical = self._verified_manifest(historical_row) if historical_row is not None else None
        if historical is not None and _release_matches(
            historical,
            binding,
            provider_ids,
            raw_snapshot_ids,
            official,
            source_hash,
            certified_hash,
            available,
            coverage,
        ):
            if historical_row is None:
                raise ValueError("Historical financial release disappeared")
            return _report_from_manifest(
                historical,
                str(historical_row["manifest_object_hash"]),
                [*coverage.reason_codes, *official_gaps, "IDEMPOTENT_EXISTING_RELEASE"],
            )
        current_row = self.repository.get(company_id, period_end.isoformat(), period_type.value)
        current = self._verified_manifest(current_row) if current_row is not None else None
        if current is not None and _release_matches(
            current,
            binding,
            provider_ids,
            raw_snapshot_ids,
            official,
            source_hash,
            certified_hash,
            available,
            coverage,
        ):
            if current_row is None:
                raise ValueError("Financial source head disappeared during verification")
            return _report_from_manifest(
                current,
                str(current_row["manifest_object_hash"]),
                [*coverage.reason_codes, *official_gaps, "IDEMPOTENT_EXISTING_RELEASE"],
            )
        previous = current.release_id if current is not None else None
        if current is not None and current.available_to_system_at > available:
            raise ValueError("Financial source head availability cannot move backwards")
        supersedes = (
            current.release_id
            if current is not None
            and official.supersedes_document_id == current.official_document_id
            else None
        )
        provisional = FinancialSourceReleaseManifest(
            created_at=available,
            release_id="0" * 64,
            company_id=company_id,
            instrument_id=binding.record.instrument_id,
            market=binding.record.market,
            instrument_type=binding.record.instrument_type,
            instrument_release_id=binding.release_id,
            instrument_manifest_artifact_id=binding.manifest_artifact_id,
            instrument_manifest_object_hash=binding.manifest_object_hash,
            instrument_content_hash=binding.content_hash,
            instrument_available_to_system_at=binding.available_to_system_at,
            period_end=period_end,
            period_type=period_type,
            previous_release_id=previous,
            supersedes_release_id=supersedes,
            provider_ids=provider_ids,
            raw_snapshot_ids=raw_snapshot_ids,
            official_document_id=official.document.document_id,
            official_index_snapshot_id=official.index_snapshot.snapshot_id,
            official_lineage_kind=official.lineage_kind,
            official_lineage_snapshot_ids=official.lineage_snapshot_ids,
            official_exhaustive_proof_allowed=(official.exhaustive_proof_allowed),
            official_snapshot_id=official.snapshot.snapshot_id,
            source_files=[source_descriptor],
            certified_files=[certified_descriptor],
            source_content_hash=source_hash,
            certified_content_hash=certified_hash,
            available_to_system_at=available,
            status=FinancialSourceReleaseStatus.CERTIFIED,
            coverage=coverage,
        )
        manifest = provisional.model_copy(
            update={"release_id": content_hash(_release_identity(provisional))}
        )
        object_ref = self.objects.put_bytes(canonical_json_bytes(manifest))
        if not self.objects.verify(object_ref.sha256):
            raise ValueError("Financial source manifest object verification failed")
        self.repository.publish(manifest, object_ref.sha256)
        return _report_from_manifest(
            manifest, object_ref.sha256, [*coverage.reason_codes, *official_gaps],
        )

    def status(
        self,
        company_id: str,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime | None = None,
    ) -> dict[str, object]:
        row = self.repository.get(
            company_id, period_end.isoformat(), period_type.value, as_of=as_of
        )
        if row is None:
            return {
                "schema_version": "financial-source-status-v1",
                "status": "NOT_AVAILABLE",
                "company_id": company_id,
                "period_end": period_end.isoformat(),
                "period_type": period_type.value,
            }
        try:
            manifest = self._verified_manifest(row)
        except (OSError, StorageError, ValueError, ValidationError):
            return {
                "schema_version": "financial-source-status-v1",
                "status": "CORRUPT",
                "company_id": company_id,
                "period_end": period_end.isoformat(),
                "period_type": period_type.value,
                "release_id": str(row["release_id"]),
            }
        return {
            "schema_version": "financial-source-status-v1",
            "status": "AVAILABLE",
            "release": manifest.model_dump(mode="json"),
        }

    def read_certified_release(
        self,
        company_id: str,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime,
    ) -> VerifiedFinancialRelease | None:
        """Read the actually available certified version through the sole verifier."""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("financial release as_of must be timezone-aware")
        row = self.repository.get(
            company_id, period_end.isoformat(), period_type.value, as_of=as_of
        )
        if row is None:
            return None
        manifest = self._verified_manifest(row)
        if not _is_formal_release_visible(manifest, as_of):
            return None
        return VerifiedFinancialRelease(
            manifest=manifest,
            facts=tuple(
                fact for descriptor in manifest.certified_files
                for fact in self.parquet.read_facts(descriptor, historical_pit_id=_pit_id(manifest))
            ),
            observations=tuple(
                item for descriptor in manifest.source_files
                for item in self.parquet.read_observations(descriptor)
            ),
        )

    def build_audit_request(
        self,
        company_id: str,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime,
        industry_profile: FinancialIndustryProfile,
        requested_rule_ids: list[str] | None = None,
        standard_admission_id: str | None = None,
    ) -> FinancialAuditRequest:
        row = self.repository.get(
            company_id, period_end.isoformat(), period_type.value, as_of=as_of
        )
        facts: list[FinancialFact] = []
        if row is not None:
            manifest = self._verified_manifest(row)
            facts = [
                fact for descriptor in manifest.certified_files
                for fact in self.parquet.read_facts(descriptor, historical_pit_id=_pit_id(manifest))
            ]
        return FinancialAuditRequest(
            company_id=company_id,
            as_of=as_of,
            industry_profile=industry_profile,
            facts=facts,
            requested_rule_ids=requested_rule_ids or [],
            standard_admission_id=standard_admission_id,
        )

    def run_audit(
        self,
        company_id: str,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        as_of: datetime,
        industry_profile: FinancialIndustryProfile,
        requested_rule_ids: list[str] | None = None,
        standard_admission_id: str | None = None,
    ) -> Any:
        request = self.build_audit_request(
            company_id,
            period_end,
            period_type,
            as_of=as_of,
            industry_profile=industry_profile,
            requested_rule_ids=requested_rule_ids,
            standard_admission_id=standard_admission_id,
        )
        return (
            FinancialIntegrityService(
                self.state,
                self.objects,
                rule_config_path=self.root / "configs" / "financial_rules.yaml",
                industry_profile_path=self.root / "configs" / "financial_industry_profiles.yaml",
            )
            .run(request)
            .pack
        )

    def audit(self) -> dict[str, object]:
        rows = self.repository.list()
        corrupt = []
        for row in rows:
            try:
                self._verified_manifest(row)
            except (OSError, StorageError, ValueError, ValidationError):
                corrupt.append(str(row["release_id"]))
        return {
            "schema_version": "financial-source-audit-v1",
            "release_count": len(rows),
            "corrupt_release_ids": corrupt,
            "status": "PASS" if not corrupt else "FAIL",
        }

    def _verified_manifest(self, row: dict[str, Any]) -> FinancialSourceReleaseManifest:
        raw = self.objects.get_bytes(str(row["manifest_object_hash"]))
        if sha256_bytes(raw) != str(row["manifest_object_hash"]):
            raise ValueError("Financial release manifest object hash mismatch")
        manifest = _parse_verified_release_identity(raw)
        _verify_release_row(row, manifest)
        expected_inputs = json.dumps(
            [
                manifest.instrument_release_id,
                manifest.instrument_manifest_object_hash,
                manifest.instrument_content_hash,
                *manifest.raw_snapshot_ids,
                *_official_lineage_snapshot_ids(manifest),
                manifest.official_snapshot_id,
                manifest.source_content_hash,
                manifest.certified_content_hash,
            ],
            separators=(",", ":"),
        )
        if row["input_hashes_json"] != expected_inputs:
            raise ValueError("Financial release artifact inputs mismatch")
        for snapshot_id in [
            *manifest.raw_snapshot_ids,
            *_official_lineage_snapshot_ids(manifest),
            manifest.official_snapshot_id,
        ]:
            snapshot = self.state.get_snapshot(snapshot_id)
            if (
                snapshot is None
                or snapshot.available_to_system_at > manifest.available_to_system_at
                or not self.objects.verify(snapshot.object_sha256)
            ):
                raise ValueError("Financial release snapshot chain is invalid")
        _verify_official_lineage(self.state, self.objects, manifest)
        binding = self.instruments.resolve(
            manifest.company_id,
            manifest.market,
            as_of=manifest.available_to_system_at,
        )
        if (
            binding.record.instrument_id != manifest.instrument_id
            or binding.record.instrument_type is not manifest.instrument_type
            or binding.release_id != manifest.instrument_release_id
            or binding.manifest_artifact_id != manifest.instrument_manifest_artifact_id
            or binding.manifest_object_hash != manifest.instrument_manifest_object_hash
            or binding.content_hash != manifest.instrument_content_hash
            or binding.available_to_system_at != manifest.instrument_available_to_system_at
        ):
            raise ValueError("Financial release instrument chain is invalid")
        for descriptor in manifest.source_files:
            if not self.parquet.verify_descriptor(
                descriptor,
                record_kind="SOURCE_OBSERVATION",
                company_id=manifest.company_id,
                period_end=manifest.period_end,
                available_at=descriptor.created_at,
            ):
                raise ValueError("Financial source Parquet is invalid")
        source_observations = [
            observation
            for descriptor in manifest.source_files
            for observation in self.parquet.read_observations(descriptor)
        ]
        if len(source_observations) != manifest.coverage.source_observation_count:
            raise ValueError("Financial source observation count mismatch")
        for observation in source_observations:
            if (
                observation.company_id != manifest.company_id
                or observation.instrument_id != manifest.instrument_id
                or observation.market is not manifest.market
                or observation.instrument_type is not manifest.instrument_type
                or observation.instrument_release_id != manifest.instrument_release_id
                or observation.instrument_manifest_artifact_id
                != manifest.instrument_manifest_artifact_id
                or observation.instrument_manifest_object_hash
                != manifest.instrument_manifest_object_hash
                or observation.instrument_content_hash != manifest.instrument_content_hash
                or observation.source_snapshot_id not in manifest.raw_snapshot_ids
            ):
                raise ValueError("Financial source observation lineage mismatch")
            snapshot = self.state.get_snapshot(observation.source_snapshot_id)
            if snapshot is None:
                raise ValueError("Financial provider snapshot request binding mismatch")
            if observation.provider_id == "official-financial-document":
                if snapshot.snapshot_id != manifest.official_snapshot_id:
                    raise ValueError("Official financial observation snapshot binding mismatch")
            elif snapshot.source_id != (
                f"{observation.provider_id}:{observation.source_request_hash}"
            ):
                raise ValueError("Financial provider snapshot request binding mismatch")
        for descriptor in manifest.certified_files:
            if not self.parquet.verify_descriptor(
                descriptor,
                record_kind="CERTIFIED_FACT",
                company_id=manifest.company_id,
                period_end=manifest.period_end,
                available_at=manifest.available_to_system_at,
            ):
                raise ValueError("Financial fact Parquet is invalid")
        evidence_repository = EvidenceRepository(self.state)
        facts = [
            fact
            for descriptor in manifest.certified_files
            for fact in self.parquet.read_facts(descriptor, historical_pit_id=_pit_id(manifest))
        ]
        if len(facts) != manifest.coverage.certified_fact_count:
            raise ValueError("Financial fact count mismatch")
        for fact in facts:
            if (
                fact.source_snapshot_id != manifest.official_snapshot_id
                or not fact.evidence_ids
            ):
                raise ValueError("Financial fact lineage mismatch")
            for evidence_id in fact.evidence_ids:
                evidence = evidence_repository.get_evidence(evidence_id)
                if evidence is None or evidence.snapshot_id != manifest.official_snapshot_id:
                    raise ValueError("Financial evidence lineage mismatch")
        return manifest

    def _empty_report(
        self,
        company_id: str,
        period_end: date,
        period_type: FinancialPeriodType,
        provider_ids: list[str],
        raw_snapshot_ids: list[str],
        status: FinancialSourceReleaseStatus,
        reasons: list[str],
        observed_statements: list[FinancialStatementType],
        *,
        source_count: int = 0,
        official_snapshot_id: str | None = None,
    ) -> FinancialSourceSyncReport:
        unique_reasons = list(dict.fromkeys(reasons))
        coverage = FinancialSourceCoverage(
            provider_ids=list(dict.fromkeys(provider_ids)),
            statements_requested=list(self.config.required_statements),
            statements_observed=observed_statements,
            source_observation_count=source_count,
            certified_fact_count=0,
            reason_codes=unique_reasons,
        )
        return FinancialSourceSyncReport(
            company_id=company_id,
            period_end=period_end,
            period_type=period_type,
            status=status,
            provider_ids=coverage.provider_ids,
            raw_snapshot_ids=raw_snapshot_ids,
            official_snapshot_id=official_snapshot_id,
            coverage=coverage,
            reason_codes=unique_reasons,
        )


def _official_recovery_observations(
    company_id: str,
    period_end: date,
    period_type: FinancialPeriodType,
    binding: FinancialInstrumentBinding,
    official: OfficialFinancialReport,
    extracted: list[tuple[FinancialFieldMapping, Decimal, FinancialUnit]],
) -> list[FinancialSourceObservation]:
    observations: list[FinancialSourceObservation] = []
    request_hash = content_hash(
        {
            "source": "official-financial-document",
            "document_id": official.document.document_id,
            "snapshot_id": official.snapshot.snapshot_id,
            "company_id": company_id,
            "period_end": period_end,
            "period_type": period_type,
        }
    )
    period_start = date(period_end.year, 1, 1)
    for mapping, value, unit in extracted:
        duration = (
            FinancialDurationSemantics.INSTANT
            if mapping.statement_type is FinancialStatementType.BALANCE_SHEET
            else (
                FinancialDurationSemantics.REPORTED_PERIOD
                if period_type is FinancialPeriodType.ANNUAL
                else FinancialDurationSemantics.YEAR_TO_DATE
            )
        )
        identity = {
            "provider_id": "official-financial-document",
            "source_snapshot_id": official.snapshot.snapshot_id,
            "source_request_hash": request_hash,
            "company_id": company_id,
            "instrument_id": binding.record.instrument_id,
            "period_end": period_end,
            "period_type": period_type,
            "statement_type": mapping.statement_type,
            "field_code": mapping.field_code,
            "value": value,
            "unit": unit,
        }
        observations.append(
            FinancialSourceObservation(
                created_at=official.snapshot.available_to_system_at,
                observation_id=content_hash(identity),
                company_id=company_id,
                instrument_id=binding.record.instrument_id,
                market=binding.record.market,
                instrument_type=InstrumentType.STOCK,
                instrument_release_id=binding.release_id,
                instrument_manifest_artifact_id=binding.manifest_artifact_id,
                instrument_manifest_object_hash=binding.manifest_object_hash,
                instrument_content_hash=binding.content_hash,
                period_start=(
                    None
                    if mapping.statement_type is FinancialStatementType.BALANCE_SHEET
                    else period_start
                ),
                period_end=period_end,
                period_type=period_type,
                duration_semantics=duration,
                statement_type=mapping.statement_type,
                statement_scope=FinancialStatementScope.CONSOLIDATED,
                field_code=mapping.field_code,
                provider_field=f"OFFICIAL:{mapping.field_code.value}",
                reported_value=value,
                unit=unit,
                provider_id="official-financial-document",
                source_snapshot_id=official.snapshot.snapshot_id,
                source_request_hash=request_hash,
                available_to_system_at=official.snapshot.available_to_system_at,
            )
        )
    return observations


def _append_optional_official_values(
    certifier: FinancialPdfCertifier, official: OfficialFinancialReport,
    mappings: list[FinancialFieldMapping], company_id: str, period_end: date,
    period_type: FinancialPeriodType, binding: FinancialInstrumentBinding,
    observations: list[FinancialSourceObservation], provider_ids: list[str],
    raw_snapshot_ids: list[str], reasons: list[str],
) -> None:
    """Enrich an existing release from exact official rows without adding required fields."""
    present = {item.field_code for item in observations if item.reported_value is not None}
    optional = [item for item in mappings if item.optional and item.field_code not in present]
    if not optional:
        return
    extracted, failures = certifier.extract_values(
        official, period_end, period_type, optional,
    )
    reasons.extend(failures)
    if not extracted:
        return
    observations.extend(_official_recovery_observations(
        company_id, period_end, period_type, binding, official, extracted,
    ))
    if "official-financial-document" not in provider_ids:
        provider_ids.append("official-financial-document")
    for snapshot in (official.index_snapshot, official.snapshot):
        if snapshot.snapshot_id not in raw_snapshot_ids:
            raw_snapshot_ids.append(snapshot.snapshot_id)


def _parse_provider(
    payload: FinancialProviderPayload,
    mappings: list[FinancialFieldMapping],
    company_id: str,
    period_end: date,
    period_type: FinancialPeriodType,
    binding: FinancialInstrumentBinding,
    *,
    as_of: datetime | None,
) -> tuple[list[FinancialSourceObservation], list[str]]:
    observations = []
    reasons = []
    period_start = date(period_end.year, 1, 1)
    if (
        payload.request_company_id != company_id
        or payload.request_market is not binding.record.market
        or payload.request_period_end != period_end.isoformat()
    ):
        raise ValueError("Financial provider response request binding mismatch")
    by_statement = {
        statement: [mapping for mapping in mappings if mapping.statement_type is statement]
        for statement in (
            FinancialStatementType.BALANCE_SHEET,
            FinancialStatementType.INCOME_STATEMENT,
            FinancialStatementType.CASH_FLOW_STATEMENT,
        )
    }
    for statement, statement_mappings in by_statement.items():
        rows = payload.tables.get(statement.value)
        snapshot = payload.snapshots_by_statement.get(statement.value)
        request_hash = payload.request_hashes_by_statement.get(statement.value)
        if rows is None or snapshot is None or request_hash is None:
            reasons.append(f"PROVIDER_TABLE_MISSING:{statement.value}")
            continue
        matching = [
            row
            for row in rows
            if str(row.get("company_id")) == company_id
            and str(row.get("period_end"))[:10] == period_end.isoformat()
            and row.get("scope") == FinancialStatementScope.CONSOLIDATED.value
        ]
        if len(matching) != 1:
            reasons.append(f"PROVIDER_PERIOD_OR_SCOPE_NOT_UNIQUE:{statement.value}")
            continue
        row = matching[0]
        if row.get("currency") != "CNY":
            reasons.append(f"PROVIDER_CURRENCY_UNSUPPORTED:{statement.value}")
            continue
        version = (
            FinancialProviderReportVersion.model_validate(row["provider_report_version"])
            if row.get("provider_report_version") is not None else None
        )
        for mapping in statement_mappings:
            if mapping.optional and payload.provider_id not in mapping.provider_fields:
                continue
            provider_field = mapping.provider_field(payload.provider_id)
            raw_value = row.get(provider_field)
            unit = mapping.provider_unit(payload.provider_id)
            value = _strict_decimal(raw_value)
            if raw_value is not None and value is None:
                reasons.append(f"PROVIDER_VALUE_INVALID:{mapping.field_code.value}")
                continue
            duration = (
                FinancialDurationSemantics.INSTANT
                if statement is FinancialStatementType.BALANCE_SHEET
                else (
                    FinancialDurationSemantics.REPORTED_PERIOD
                    if period_type is FinancialPeriodType.ANNUAL
                    else FinancialDurationSemantics.YEAR_TO_DATE
                )
            )
            identity = {
                "provider_id": payload.provider_id,
                "snapshot_id": snapshot.snapshot_id,
                "source_request_hash": request_hash,
                "company_id": company_id,
                "instrument_id": binding.record.instrument_id,
                "market": binding.record.market,
                "instrument_type": InstrumentType.STOCK,
                "instrument_release_id": binding.release_id,
                "instrument_manifest_artifact_id": binding.manifest_artifact_id,
                "instrument_manifest_object_hash": binding.manifest_object_hash,
                "instrument_content_hash": binding.content_hash,
                "period_start": (
                    None if statement is FinancialStatementType.BALANCE_SHEET else period_start
                ),
                "period_end": period_end,
                "period_type": period_type,
                "duration_semantics": duration,
                "statement": statement,
                "statement_scope": FinancialStatementScope.CONSOLIDATED,
                "field_code": mapping.field_code,
                "provider_field": provider_field,
                "value": value,
                "unit": unit,
            }
            if version is not None:
                identity["provider_report_version"] = version.model_dump(mode="json")
            observations.append(
                FinancialSourceObservation(
                    created_at=snapshot.available_to_system_at,
                    observation_id=content_hash(identity),
                    company_id=company_id,
                    instrument_id=binding.record.instrument_id,
                    market=binding.record.market,
                    instrument_type=InstrumentType.STOCK,
                    instrument_release_id=binding.release_id,
                    instrument_manifest_artifact_id=binding.manifest_artifact_id,
                    instrument_manifest_object_hash=binding.manifest_object_hash,
                    instrument_content_hash=binding.content_hash,
                    period_start=(
                        None if statement is FinancialStatementType.BALANCE_SHEET else period_start
                    ),
                    period_end=period_end,
                    period_type=period_type,
                    duration_semantics=duration,
                    statement_type=statement,
                    statement_scope=FinancialStatementScope.CONSOLIDATED,
                    field_code=mapping.field_code,
                    provider_field=provider_field,
                    reported_value=value,
                    unit=unit,
                    provider_id=payload.provider_id,
                    source_snapshot_id=snapshot.snapshot_id,
                    source_request_hash=request_hash,
                    available_to_system_at=snapshot.available_to_system_at,
                    provider_report_version=version,
                )
            )
    return observations, list(dict.fromkeys(reasons))


def _critical_missing(observations: list[FinancialSourceObservation]) -> bool:
    required = {
        FinancialStatementType.BALANCE_SHEET,
        FinancialStatementType.INCOME_STATEMENT,
        FinancialStatementType.CASH_FLOW_STATEMENT,
    }
    observed = {item.statement_type for item in observations if item.reported_value is not None}
    return observed != required


def _cross_provider_conflicts(
    observations: list[FinancialSourceObservation],
) -> list[str]:
    by_field: dict[
        tuple[FinancialStatementType, FinancialFieldCode],
        list[FinancialSourceObservation],
    ] = {}
    for item in observations:
        if item.reported_value is not None:
            by_field.setdefault((item.statement_type, item.field_code), []).append(item)
    conflicts = []
    for (_statement, field), items in by_field.items():
        if len({item.provider_id for item in items}) < 2:
            continue
        reference = items[0]
        assert reference.reported_value is not None
        if any(
            item.reported_value is not None and not values_equivalent(
                reference.reported_value, reference.unit, item.reported_value, item.unit,
            )
            for item in items[1:]
        ):
            conflicts.append(f"SECONDARY_PROVIDER_CONFLICT:{field.value}")
    return conflicts


def _strict_decimal(value: object) -> Decimal | None:
    if value is None or value in {"", "--", "-"}:
        return None
    if not isinstance(value, str):
        return None
    normalized = value.replace(",", "").replace(" ", "")
    if normalized.startswith("(") and normalized.endswith(")"):
        normalized = f"-{normalized[1:-1]}"
    try:
        parsed = Decimal(normalized)
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _verify_official_lineage(
    state: StateStore,
    objects: ObjectStore,
    manifest: FinancialSourceReleaseManifest,
) -> None:
    lineage_ids = _official_lineage_snapshot_ids(manifest)
    snapshots = [state.get_snapshot(snapshot_id) for snapshot_id in lineage_ids]
    if any(snapshot is None for snapshot in snapshots):
        raise ValueError("Financial official lineage snapshot is missing")
    verified = [snapshot for snapshot in snapshots if snapshot is not None]
    kind = manifest.official_lineage_kind
    if kind is OfficialFinancialLineageKind.LEGACY_UNVERIFIED:
        if manifest.official_exhaustive_proof_allowed:
            raise ValueError("legacy financial lineage cannot assert exhaustive proof")
        if any(
            snapshot.source_id != "cninfo-financial:index"
            and snapshot.source_id != "cninfo-disclosures:index"
            and not snapshot.source_id.endswith(":admission")
            for snapshot in verified
        ):
            raise ValueError("legacy financial lineage has an unknown source kind")
        return
    if kind is OfficialFinancialLineageKind.OFFICIAL_WEB_EXACT_ITEM_ADMISSION:
        if len(verified) != 1 or manifest.official_exhaustive_proof_allowed:
            raise ValueError("exact-item admission cannot assert exhaustive proof")
        admission_snapshot = verified[0]
        if not admission_snapshot.source_id.endswith(":admission"):
            raise ValueError("exact-item admission snapshot source is invalid")
        try:
            admission = json.loads(objects.get_bytes(admission_snapshot.object_sha256))
        except (AStockError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("exact-item admission payload is invalid") from exc
        proposal = admission.get("proposal") if isinstance(admission, dict) else None
        decision = admission.get("decision") if isinstance(admission, dict) else None
        if (
            not isinstance(admission, dict)
            or not isinstance(proposal, dict)
            or not isinstance(decision, dict)
            or admission.get("schema_version") != "official-web-admission-v1"
            or admission.get("document_id") != manifest.official_document_id
            or admission.get("document_snapshot_id") != manifest.official_snapshot_id
            or admission.get("exhaustive_proof_allowed") is not False
            or proposal.get("requested_capability") != "financial.official_document"
            or proposal.get("require_complete") is not False
            or decision.get("requested_capability") != "financial.official_document"
            or decision.get("allowed") is not True
            or decision.get("formal_eligible") is not True
            or decision.get("exhaustive_proof_allowed") is not False
            or decision.get("admission_status") != "ADMIT_AFTER_SNAPSHOT"
        ):
            raise ValueError("exact-item admission semantics are invalid")
        return
    if kind is OfficialFinancialLineageKind.RECORDED_EXACT_ITEM_FIXTURE:
        if (
            len(verified) != 1
            or verified[0].source_id != "cninfo-financial:index"
            or manifest.official_exhaustive_proof_allowed
        ):
            raise ValueError("recorded financial exact-item lineage is invalid")
        try:
            payload = json.loads(objects.get_bytes(verified[0].object_sha256))
        except (AStockError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("recorded financial index payload is invalid") from exc
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != "financial-official-index-v1"
        ):
            raise ValueError("recorded financial index schema is invalid")
        return
    if kind is not OfficialFinancialLineageKind.CNINFO_EXHAUSTIVE_ENUMERATION:
        raise ValueError("unknown financial official lineage kind")
    if not manifest.official_exhaustive_proof_allowed or not verified:
        raise ValueError("CNINFO exhaustive lineage flag is invalid")
    if any(snapshot.source_id != "cninfo-disclosures:index" for snapshot in verified):
        raise ValueError("CNINFO exhaustive lineage contains a non-enumeration snapshot")
    expected_total: int | None = None
    seen_ids: set[str] = set()
    for index, snapshot in enumerate(verified):
        try:
            payload = json.loads(objects.get_bytes(snapshot.object_sha256))
        except (AStockError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("CNINFO exhaustive lineage payload is invalid") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("announcements"), list):
            raise ValueError("CNINFO exhaustive lineage payload schema is invalid")
        raw_total = payload.get("totalRecordNum", payload.get("totalAnnouncement"))
        if isinstance(raw_total, bool) or not isinstance(raw_total, (int, str)):
            raise ValueError("CNINFO exhaustive lineage total is invalid")
        try:
            total = int(raw_total)
        except ValueError as exc:
            raise ValueError("CNINFO exhaustive lineage total is invalid") from exc
        if total < 0 or (expected_total is not None and total != expected_total):
            raise ValueError("CNINFO exhaustive lineage total changed across pages")
        expected_total = total
        for announcement in payload["announcements"]:
            if not isinstance(announcement, dict):
                raise ValueError("CNINFO exhaustive lineage announcement is invalid")
            announcement_id = announcement.get("announcementId")
            if not isinstance(announcement_id, str) or not announcement_id:
                raise ValueError("CNINFO exhaustive lineage announcement id is invalid")
            if announcement_id in seen_ids:
                raise ValueError("CNINFO exhaustive lineage contains duplicate announcements")
            seen_ids.add(announcement_id)
        has_more = payload.get("hasMore")
        if has_more is not None:
            normalized = str(has_more).strip().lower() in {"1", "true", "yes"}
            if index < len(verified) - 1 and not normalized:
                raise ValueError("CNINFO exhaustive lineage terminated before the final page")
            if index == len(verified) - 1 and normalized:
                raise ValueError("CNINFO exhaustive lineage has no terminal page")
    if expected_total is None or len(seen_ids) != expected_total:
        raise ValueError("CNINFO exhaustive lineage does not cover total_count")


def _verify_release_row(row: dict[str, Any], manifest: FinancialSourceReleaseManifest) -> None:
    expected = {
        "release_id": manifest.release_id,
        "company_id": manifest.company_id,
        "instrument_id": manifest.instrument_id,
        "market": manifest.market.value,
        "instrument_type": manifest.instrument_type.value,
        "instrument_release_id": manifest.instrument_release_id,
        "instrument_manifest_artifact_id": manifest.instrument_manifest_artifact_id,
        "instrument_manifest_object_hash": manifest.instrument_manifest_object_hash,
        "instrument_content_hash": manifest.instrument_content_hash,
        "instrument_available_to_system_at": (
            manifest.instrument_available_to_system_at.isoformat()
        ),
        "period_end": manifest.period_end.isoformat(),
        "period_type": manifest.period_type.value,
        "previous_release_id": manifest.previous_release_id,
        "supersedes_release_id": manifest.supersedes_release_id,
        "manifest_schema_version": manifest.schema_version,
        "provider_ids_json": canonical_json_bytes(manifest.provider_ids).decode(),
        "raw_snapshot_ids_json": canonical_json_bytes(manifest.raw_snapshot_ids).decode(),
        "official_document_id": manifest.official_document_id,
        "official_index_snapshot_id": manifest.official_index_snapshot_id,
        "official_snapshot_id": manifest.official_snapshot_id,
        "source_files_json": canonical_json_bytes(manifest.source_files).decode(),
        "certified_files_json": canonical_json_bytes(manifest.certified_files).decode(),
        "source_content_hash": manifest.source_content_hash,
        "certified_content_hash": manifest.certified_content_hash,
        "available_to_system_at": manifest.available_to_system_at.isoformat(),
        "status": manifest.status.value,
        "source_observation_count": manifest.coverage.source_observation_count,
        "certified_fact_count": manifest.coverage.certified_fact_count,
        "coverage_json": canonical_json_bytes(manifest.coverage).decode(),
        "artifact_type": "FinancialSourceReleaseManifest",
        "artifact_schema_version": manifest.schema_version,
    }
    if any(row.get(key) != value for key, value in expected.items()):
        raise ValueError("Financial source release row mismatch")
    if row["manifest_object_hash"] != row["artifact_object_hash"]:
        raise ValueError("Financial source manifest artifact mismatch")


def _is_formal_release_visible(
    manifest: FinancialSourceReleaseManifest, as_of: datetime,
) -> bool:
    return (
        manifest.status is FinancialSourceReleaseStatus.CERTIFIED
        and manifest.available_to_system_at <= as_of
        and manifest.schema_version == "financial-source-release-v2"
        and manifest.official_lineage_kind in {
            OfficialFinancialLineageKind.CNINFO_EXHAUSTIVE_ENUMERATION,
            OfficialFinancialLineageKind.OFFICIAL_WEB_EXACT_ITEM_ADMISSION,
        }
    )


def _report_from_manifest(
    manifest: FinancialSourceReleaseManifest,
    manifest_object_hash: str,
    reasons: list[str],
) -> FinancialSourceSyncReport:
    return FinancialSourceSyncReport(
        created_at=manifest.available_to_system_at,
        company_id=manifest.company_id,
        period_end=manifest.period_end,
        period_type=manifest.period_type,
        status=manifest.status,
        release_id=manifest.release_id,
        manifest_object_hash=manifest_object_hash,
        provider_ids=manifest.provider_ids,
        raw_snapshot_ids=manifest.raw_snapshot_ids,
        official_snapshot_id=manifest.official_snapshot_id,
        coverage=manifest.coverage,
        reason_codes=list(dict.fromkeys(reasons)),
    )


def _release_matches(
    manifest: FinancialSourceReleaseManifest,
    binding: FinancialInstrumentBinding,
    provider_ids: list[str],
    raw_snapshot_ids: list[str],
    official: OfficialFinancialReport,
    source_hash: str,
    certified_hash: str,
    available: datetime,
    coverage: FinancialSourceCoverage,
) -> bool:
    return (
        manifest.instrument_id == binding.record.instrument_id
        and manifest.market is binding.record.market
        and manifest.instrument_type is binding.record.instrument_type
        and manifest.instrument_release_id == binding.release_id
        and manifest.instrument_manifest_artifact_id == binding.manifest_artifact_id
        and manifest.instrument_manifest_object_hash == binding.manifest_object_hash
        and manifest.instrument_content_hash == binding.content_hash
        and manifest.instrument_available_to_system_at == binding.available_to_system_at
        and manifest.provider_ids == provider_ids
        and manifest.raw_snapshot_ids == raw_snapshot_ids
        and manifest.official_index_snapshot_id == official.index_snapshot.snapshot_id
        and manifest.official_lineage_kind is official.lineage_kind
        and manifest.official_lineage_snapshot_ids == official.lineage_snapshot_ids
        and manifest.official_exhaustive_proof_allowed is official.exhaustive_proof_allowed
        and manifest.official_snapshot_id == official.snapshot.snapshot_id
        and manifest.source_content_hash == source_hash
        and manifest.certified_content_hash == certified_hash
        and manifest.available_to_system_at == available
        and manifest.coverage == coverage
    )


def _provider_reason_token(provider_id: str) -> str:
    return provider_id.upper().replace("-", "_")


__all__ = ["FinancialSourceService"]
