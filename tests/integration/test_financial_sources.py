from __future__ import annotations

import base64
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from astock.candidates.financial_policy import financial_pack_is_candidate_eligible
from astock.cli import app
from astock.core.errors import FailureClass, ProviderError, StorageError
from astock.core.hashing import canonical_json_bytes, content_hash, sha256_bytes
from astock.core.object_store import ObjectStore
from astock.core.request_budget import RequestBudgetExhausted
from astock.core.source_resilience import CircuitState, SourceFailureClass
from astock.core.state import StateStore
from astock.documents import OfficialWebDocumentCaptureService
from astock.evidence import EvidenceRepository
from astock.financial_sources import FinancialSourceParquetStore, FinancialSourceService
from astock.financial_sources.certification import FinancialPdfCertifier
from astock.financial_sources.config import FinancialFieldMapping
from astock.financial_sources.official import OfficialFinancialReport, _exact_report_title
from astock.financial_sources.service import (
    _cross_provider_conflicts,
    _parse_provider,
    _strict_decimal,
)
from astock.market_data import MarketReferenceService, ReferenceParquetStore
from astock.providers.financial_base import (
    FinancialProviderPayload,
    FinancialRawCaptureError,
)
from astock.providers.tushare_financial import STATEMENT_ENDPOINTS, TushareFinancialProvider
from astock.schemas import (
    AgentSourceProposal,
    DocumentPage,
    DocumentType,
    FinancialCoverageStatus,
    FinancialFieldCode,
    FinancialIndustryProfile,
    FinancialPeriodType,
    FinancialSourceReleaseStatus,
    FinancialUnit,
    Market,
    OfficialFinancialLineageKind,
    ProviderHealthStatus,
    RunStatus,
    SourceClass,
    SourceSnapshot,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PERIOD_END = date(2025, 12, 31)
ORIGINAL_AS_OF = datetime(2026, 7, 22, 12, tzinfo=UTC)
CORRECTION_AS_OF = datetime(2026, 7, 23, 12, tzinfo=UTC)


def _service(tmp_path: Path, instrument_market: Market = Market.XSHE) -> FinancialSourceService:
    state = StateStore(tmp_path / "状态.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "对象" / "sha256")
    parquet_root = tmp_path / "数据" / "parquet"
    # Historical financial PIT regressions use the legacy July recorded ALL master.
    # The new official SSE/SZSE freezes were observed on 2026-09-02 and must not be
    # backdated into 2026-07 as-of queries.
    instrument_report = MarketReferenceService(
        state,
        objects,
        ReferenceParquetStore(parquet_root),
        PROJECT_ROOT / "tests" / "fixtures" / "reference",
    ).sync_instruments()
    assert instrument_report.release_id is not None
    service = FinancialSourceService(
        state,
        objects,
        FinancialSourceParquetStore(parquet_root / "financial_sources"),
        PROJECT_ROOT,
    )
    # Existing recorded fixture cases isolate the two providers their transport mocks cover.
    # Tushare's native boundary is exercised separately and must never use real CI credentials.
    service.providers.pop("tushare-financial")
    service.config = replace(
        service.config, provider_order=("sina-financial", "eastmoney-financial"),
    )
    return service


def _payload_at(
    service: FinancialSourceService,
    payload: FinancialProviderPayload,
    available_at: datetime,
) -> FinancialProviderPayload:
    original = payload.snapshots[0]
    request_hash = content_hash({"old": original.snapshot_id, "available_at": available_at})
    snapshot = SourceSnapshot(
        created_at=available_at,
        snapshot_id=f"test-financial:{request_hash}",
        source_id=f"{payload.provider_id}:{request_hash}",
        object_sha256=original.object_sha256,
        fetched_at=available_at,
        available_to_system_at=available_at,
        source_url=original.source_url,
        mime=original.mime,
        byte_size=original.byte_size,
        headers_hash=original.headers_hash,
        fetch_status=original.fetch_status,
        rights_status=original.rights_status,
    )
    service.state.register_snapshot(snapshot)
    return FinancialProviderPayload(
        payload.provider_id,
        payload.request_company_id,
        payload.request_market,
        payload.request_period_end,
        payload.tables,
        {statement: snapshot for statement in payload.snapshots_by_statement},
        {statement: request_hash for statement in payload.request_hashes_by_statement},
    )


def _replace_page_text(
    service: FinancialSourceService, page: DocumentPage, changed_text: str
) -> None:
    text_ref = service.objects.put_bytes(changed_text.encode("utf-8"))
    changed = page.model_copy(
        update={
            "text_object_sha256": text_ref.sha256,
            "text_sha256": sha256_bytes(changed_text.encode("utf-8")),
            "text_char_count": len(changed_text),
        }
    )
    page_json = canonical_json_bytes(changed.model_dump(mode="json")).decode("utf-8")
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE document_page SET text_object_hash=?,text_sha256=?,"
            "text_char_count=?,page_manifest_hash=?,page_json=? WHERE page_id=?",
            (
                text_ref.sha256,
                changed.text_sha256,
                changed.text_char_count,
                content_hash(changed),
                page_json,
                page.page_id,
            ),
        )


def _cash_statement_page(
    service: FinancialSourceService, report: OfficialFinancialReport,
) -> tuple[DocumentPage, str]:
    matches = []
    for page in report.pages:
        text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
        if "合并现金流量表" in text and "经营活动产生的现金流量净额" in text:
            matches.append((page, text))
    assert len(matches) == 1, "recorded report must have one explicit cash flow statement page"
    return matches[0]


def test_live_financial_route_does_not_readd_health_excluded_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    sina_definition = next(
        item for item in service.provider_registry.providers if item.provider_id == "sina-financial"
    )
    monkeypatch.setattr(
        service.provider_factory,
        "definitions_for_capability",
        lambda *args, **kwargs: [sina_definition],
    )
    monkeypatch.setattr(
        service.providers["sina-financial"],
        "fetch",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("sina unavailable")),
    )

    eastmoney_called = False

    def eastmoney_fetch(*args, **kwargs):
        nonlocal eastmoney_called
        del args, kwargs
        eastmoney_called = True
        raise AssertionError("health-excluded provider must not be called")

    monkeypatch.setattr(service.providers["eastmoney-financial"], "fetch", eastmoney_fetch)
    monkeypatch.setattr(service.official, "get", lambda *args, **kwargs: None)

    report = service._sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=True,
        cross_check=False,
        explicit_as_of=False,
    )

    assert not eastmoney_called
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert "EASTMONEY_FINANCIAL_HEALTH_OR_BREAKER_SKIPPED" in report.reason_codes


@pytest.mark.parametrize("half_open", [False, True])
def test_issuer_period_gap_does_not_open_shared_financial_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, half_open: bool,
) -> None:
    service = _service(tmp_path)
    capability = "financial.statement_values"
    preferred = "sina-financial"
    breaker = service.provider_factory.source_breaker
    if half_open:
        breaker.record_failure(
            preferred, capability, SourceFailureClass.RATE_LIMITED,
            at=datetime.now(UTC) - timedelta(days=1),
        )
    before = breaker.status(preferred, capability)
    calls: list[tuple[str, date]] = []

    def replay_fetch(provider_id, fetch):
        def fetch_recorded(company_id, market, period_end, *, live=False):
            assert live
            calls.append((provider_id, period_end))
            return fetch(company_id, market, period_end, live=False)

        return fetch_recorded

    for provider_id, provider in service.providers.items():
        monkeypatch.setattr(provider, "fetch", replay_fetch(provider_id, provider.fetch))
    monkeypatch.setattr(service.official, "get", lambda *args, **kwargs: None)
    missing_period = date(2024, 3, 31)
    missing = service.sync(
        "000001", Market.XSHE, missing_period, FinancialPeriodType.QUARTERLY, live=True,
    )
    assert missing.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert missing.release_id is None
    assert missing.raw_snapshot_ids
    assert "SINA_FINANCIAL_CRITICAL_PERIOD_OR_TABLE_MISSING" in missing.reason_codes
    assert calls == [(preferred, missing_period), ("eastmoney-financial", missing_period)]
    after = breaker.status(preferred, capability)
    if half_open:
        assert after["state"] == CircuitState.HALF_OPEN.value
        assert after["failure_count"] == before["failure_count"]
        assert after["retry_after_at"] == before["retry_after_at"]
    else:
        assert after == before
    assert breaker.is_available(preferred, capability)
    calls.clear()

    # Same source, different period: do not wait for a cooldown caused by absent rows.
    available = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
    )
    assert calls == [(preferred, PERIOD_END)]
    assert available.provider_ids == [preferred]
    assert available.coverage.source_observation_count > 0
    assert available.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert available.release_id is None
    assert breaker.status(preferred, capability)["state"] == CircuitState.CLOSED.value
    assert breaker.status(preferred, capability)["failure_count"] == 0


def test_actual_financial_dialect_failure_still_opens_capability_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    fallback = service.providers["eastmoney-financial"]
    recorded = fallback.fetch("000001", Market.XSHE, PERIOD_END)

    def malformed(*args, **kwargs):
        raise FinancialRawCaptureError("FINANCIAL_DIALECT_UNRECOGNIZED", [])

    monkeypatch.setattr(service.providers["sina-financial"], "fetch", malformed)
    monkeypatch.setattr(fallback, "fetch", lambda *args, **kwargs: recorded)
    monkeypatch.setattr(service.official, "get", lambda *args, **kwargs: None)
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
    )
    assert report.provider_ids == ["eastmoney-financial"]
    assert "SINA_FINANCIAL_FINANCIAL_FAILED" in report.reason_codes
    assert "EASTMONEY_FINANCIAL_FALLBACK_USED" in report.reason_codes
    assert report.release_id is None
    breaker = service.provider_factory.source_breaker
    assert not breaker.is_available("sina-financial", "financial.statement_values")


def test_all_secondary_financial_sources_can_recover_from_official_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    for provider in service.providers.values():
        monkeypatch.setattr(
            provider,
            "fetch",
            lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("secondary unavailable")),
        )

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )

    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["official-financial-document"]
    assert report.coverage.certified_fact_count == 18
    assert "STRUCTURED_FINANCIAL_SOURCES_UNAVAILABLE" in report.reason_codes
    assert "OFFICIAL_DOCUMENT_RECOVERY_USED" in report.reason_codes
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    assert manifest.available_to_system_at > ORIGINAL_AS_OF
    historical = service.run_audit(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        industry_profile=FinancialIndustryProfile.GENERAL_INDUSTRIAL,
    )
    assert historical.status is RunStatus.NEEDS_INFO
    assert historical.input_fact_ids == []
    assert historical.verified_numbers == []
    pack = service.run_audit(
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=manifest.available_to_system_at,
        industry_profile=FinancialIndustryProfile.GENERAL_INDUSTRIAL,
    )
    assert pack.status is RunStatus.SUCCEEDED, json.dumps({
        "company_id": report.company_id,
        "period_end": PERIOD_END.isoformat(),
        "request_as_of": manifest.available_to_system_at.isoformat(),
        "release_available_at": manifest.available_to_system_at.isoformat(),
        "report_created_at": report.created_at.isoformat(),
        "input_fact_ids": pack.input_fact_ids,
        "evidence_gaps": [gap.model_dump(mode="json") for gap in pack.evidence_gaps],
    }, ensure_ascii=False)
    assert len(pack.verified_numbers) == 18


def test_corrupt_historical_official_capture_does_not_block_valid_financial_recovery(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    bad_ref = service.objects.put_bytes(b"{not-json")
    service.state.register_artifact(
        artifact_id="OfficialWebDocumentCapture:corrupt-history",
        artifact_type="OfficialWebDocumentCapture",
        schema_version="1.0",
        object_hash=bad_ref.sha256,
        input_hashes=[],
    )

    fixture = json.loads(
        (
            PROJECT_ROOT / "tests" / "fixtures" / "financial_sources" / "cninfo_reports_000001.json"
        ).read_text(encoding="utf-8")
    )
    pdf = base64.b64decode(fixture["reports"][0]["pdf_base64"], validate=True)
    observed = datetime(2026, 8, 27, 8, 0, tzinfo=UTC)
    proposal = AgentSourceProposal.model_validate(
        {
            "requested_capability": "financial.official_document",
            "query": "recover exact annual report from the exchange",
            "candidate_url": "https://www.szse.cn/disclosure/listedinfo/valid-annual.pdf",
            "expected_fact": "official 2025 annual-report values",
            "preferred_source_class": SourceClass.PRIMARY_OFFICIAL_WEB,
            "formal_use": True,
            "require_complete": False,
            "reason": "exercise local official capture recovery",
        }
    )
    capture = OfficialWebDocumentCaptureService(service.state, service.objects).capture(
        proposal,
        pdf,
        title="平安银行股份有限公司2025年年度报告",
        company_ids=["000001"],
        published_at=observed - timedelta(days=1),
        period_end=PERIOD_END,
        document_type=DocumentType.ANNUAL_REPORT,
        disclosure_id="szse-valid-annual-000001-2025",
        observed_at=observed,
    )

    candidates = service.official._captured_candidates(
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
    )

    assert len(candidates) == 1
    assert candidates[0].document.document_id == capture.document_id


def test_cninfo_and_secondary_outage_recovers_limited_frozen_exchange_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    fixture = json.loads(
        (
            PROJECT_ROOT / "tests" / "fixtures" / "financial_sources" / "cninfo_reports_000001.json"
        ).read_text(encoding="utf-8")
    )
    pdf = base64.b64decode(fixture["reports"][0]["pdf_base64"], validate=True)
    observed = datetime(2026, 8, 27, 8, 0, tzinfo=UTC)
    proposal = AgentSourceProposal.model_validate(
        {
            "requested_capability": "financial.official_document",
            "query": "recover exact annual report from the exchange",
            "candidate_url": "https://www.szse.cn/disclosure/listedinfo/example-annual.pdf",
            "expected_fact": "limited official 2025 annual-report values",
            "preferred_source_class": SourceClass.PRIMARY_OFFICIAL_WEB,
            "formal_use": True,
            "require_complete": False,
            "reason": "CNINFO and secondary financial providers are unavailable",
        }
    )
    capture = OfficialWebDocumentCaptureService(service.state, service.objects).capture(
        proposal,
        pdf,
        title="平安银行股份有限公司2025年年度报告",
        company_ids=["000001"],
        published_at=observed - timedelta(days=1),
        period_end=PERIOD_END,
        document_type=DocumentType.ANNUAL_REPORT,
        disclosure_id="szse-limited-annual-000001-2025",
        observed_at=observed,
    )

    for provider in service.providers.values():
        monkeypatch.setattr(
            provider,
            "fetch",
            lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("secondary unavailable")),
        )

    factory_calls: list[str] = []

    def cninfo_unavailable(
        capability: str,
        _expected_type: type[object],
        *,
        formal_use: bool,
        require_complete: bool,
    ) -> object:
        factory_calls.append(capability)
        assert capability == "disclosure.enumerate"
        assert formal_use
        assert require_complete
        raise ProviderError(
            "CNINFO enumeration unavailable",
            failure_class=FailureClass.NETWORK,
            retryable=False,
        )

    monkeypatch.setattr(
        service.official.provider_factory,
        "create_for_capability",
        cninfo_unavailable,
    )
    core_fields = {
        FinancialFieldCode.TOTAL_ASSETS,
        FinancialFieldCode.TOTAL_LIABILITIES,
        FinancialFieldCode.TOTAL_EQUITY,
        FinancialFieldCode.REVENUE,
        FinancialFieldCode.NET_PROFIT_INCOME,
        FinancialFieldCode.NET_CASH_OPERATING,
    }
    original_extract = FinancialPdfCertifier.extract_values

    def limited_extract(
        certifier: FinancialPdfCertifier,
        report: OfficialFinancialReport,
        period_end: date,
        period_type: FinancialPeriodType,
        mappings: list[FinancialFieldMapping],
    ) -> tuple[list[tuple[FinancialFieldMapping, Decimal, FinancialUnit]], list[str]]:
        values, reasons = original_extract(
            certifier,
            report,
            period_end,
            period_type,
            mappings,
        )
        limited = [item for item in values if item[0].field_code in core_fields]
        assert {item[0].field_code for item in limited} == core_fields
        return limited, [*reasons, "OFFICIAL_LIMITED_RECOVERY_TEST"]

    monkeypatch.setattr(FinancialPdfCertifier, "extract_values", limited_extract)
    as_of = observed + timedelta(minutes=1)
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=as_of,
        live=True,
    )

    assert factory_calls == ["disclosure.enumerate"]
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["official-financial-document"]
    assert report.coverage.certified_fact_count == len(core_fields)
    assert "STRUCTURED_FINANCIAL_SOURCES_UNAVAILABLE" in report.reason_codes
    assert "OFFICIAL_DOCUMENT_RECOVERY_USED" in report.reason_codes
    assert "OFFICIAL_REVISION_CHECK_INCOMPLETE" in report.reason_codes
    assert "OFFICIAL_REPORT_ACQUISITION_FAILED:NETWORK" in report.reason_codes
    assert "OFFICIAL_REVISION_CHECK_INCOMPLETE" not in report.coverage.reason_codes
    assert capture.snapshot_id in report.raw_snapshot_ids
    assert capture.admission_snapshot_id in report.raw_snapshot_ids
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    assert (
        manifest.official_lineage_kind
        is OfficialFinancialLineageKind.OFFICIAL_WEB_EXACT_ITEM_ADMISSION
    )
    assert manifest.official_lineage_snapshot_ids == [capture.admission_snapshot_id]
    assert not manifest.official_exhaustive_proof_allowed

    pack = service.run_audit(
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=as_of,
        industry_profile=FinancialIndustryProfile.GENERAL_INDUSTRIAL,
    )
    assert pack.status is RunStatus.NEEDS_INFO
    assert pack.coverage_status is FinancialCoverageStatus.PARTIAL
    assert {item.field_code for item in pack.verified_numbers} == core_fields
    assert financial_pack_is_candidate_eligible(pack)


def test_recorded_financial_source_reaches_existing_audit_contract(tmp_path: Path) -> None:
    service = _service(tmp_path)
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.coverage.certified_fact_count == 18
    assert report.provider_ids == ["sina-financial"]
    assert service.status("000001", PERIOD_END, FinancialPeriodType.ANNUAL)["status"] == "AVAILABLE"
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    pack = service.run_audit(
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=manifest.available_to_system_at,
        industry_profile=FinancialIndustryProfile.GENERAL_INDUSTRIAL,
    )
    assert pack.status is RunStatus.SUCCEEDED, json.dumps({
        "company_id": report.company_id,
        "period_end": PERIOD_END.isoformat(),
        "request_as_of": manifest.available_to_system_at.isoformat(),
        "release_available_at": manifest.available_to_system_at.isoformat(),
        "report_created_at": report.created_at.isoformat(),
        "input_fact_ids": pack.input_fact_ids,
        "evidence_gaps": [gap.model_dump(mode="json") for gap in pack.evidence_gaps],
    }, ensure_ascii=False)
    assert len(pack.verified_numbers) == 18
    assert not pack.evidence_gaps
    assert len(pack.source_snapshot_ids) == 1
    assert pack.input_fact_ids


def test_explicit_as_of_does_not_hide_current_official_report(tmp_path: Path) -> None:
    service = _service(tmp_path)
    first = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=datetime(2026, 7, 22, 9, 5, tzinfo=UTC),
    )
    assert first.status is FinancialSourceReleaseStatus.CERTIFIED
    assert "OFFICIAL_REPORT_NOT_AVAILABLE_AT_AS_OF" not in first.reason_codes
    repeated = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert repeated.release_id == first.release_id
    current = service.repository.get(
        "000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value
    )
    assert current is not None
    assert current["release_id"] == first.release_id

def test_explicit_as_of_accepts_current_primary_provider(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    primary = service.providers["sina-financial"].fetch("000001", Market.XSHE, PERIOD_END)
    late = _payload_at(service, primary, CORRECTION_AS_OF)
    monkeypatch.setattr(service.providers["sina-financial"], "fetch", lambda *args, **kwargs: late)
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["sina-financial"]
    assert not any(code.startswith("PROVIDER_SNAPSHOT_LATE:") for code in report.reason_codes)
    assert late.snapshots[0].snapshot_id in report.raw_snapshot_ids


def test_live_default_cutoff_includes_completed_capture(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    primary = service.providers["sina-financial"].fetch("000001", Market.XSHE, PERIOD_END)
    capture_finished = datetime.now(UTC) + timedelta(seconds=1)
    completed = _payload_at(service, primary, capture_finished)
    monkeypatch.setattr(
        service.providers["sina-financial"],
        "fetch",
        lambda *args, **kwargs: completed,
    )
    original_get = service.official.get
    observed_cutoffs: list[datetime] = []

    def recorded_official(*args, **kwargs):
        observed_cutoffs.append(kwargs["as_of"])
        kwargs["live"] = False
        return original_get(*args, **kwargs)

    monkeypatch.setattr(service.official, "get", recorded_official)
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        live=True,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert observed_cutoffs[0] >= capture_finished
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    assert manifest.available_to_system_at >= capture_finished


def test_instrument_market_binding_and_official_index_lineage(tmp_path: Path) -> None:
    service = _service(tmp_path)
    with pytest.raises(ValueError, match="instrument"):
        service.sync(
            "000001",
            Market.XSHG,
            PERIOD_END,
            FinancialPeriodType.ANNUAL,
            as_of=ORIGINAL_AS_OF,
        )
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None and report.release_id == row["release_id"]
    manifest = service._verified_manifest(row)
    assert manifest.instrument_id == "XSHE:000001"
    assert manifest.instrument_type.value == "STOCK"
    assert service.state.get_snapshot(manifest.official_index_snapshot_id) is not None
    assert manifest.official_index_snapshot_id != manifest.official_snapshot_id


def test_historical_financial_manifest_uses_as_of_instrument_binding(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    row = service.repository.get(
        "000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value
    )
    assert row is not None

    original = service.state.get_market_reference_release
    observed_as_of: list[datetime | None] = []

    def historical_reference(dataset_kind: str, scope_key: str, *, as_of=None):
        observed_as_of.append(as_of)
        assert as_of is not None
        return original(dataset_kind, scope_key, as_of=as_of)

    monkeypatch.setattr(service.state, "get_market_reference_release", historical_reference)
    manifest = service._verified_manifest(row)

    assert manifest.release_id == report.release_id
    assert observed_as_of
    assert all(value == manifest.available_to_system_at for value in observed_as_of)


def test_bjse_without_exact_item_capture_fails_closed_without_exhaustive_claim(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path, Market.BJSE)
    report = service.sync(
        "920015",
        Market.BJSE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        live=True,
    )
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert report.release_id is None and report.coverage.certified_fact_count == 0
    assert report.coverage.source_observation_count > 0
    assert report.reason_codes == [
        "STRUCTURED_FINANCIAL_VALUES_AVAILABLE_UNCERTIFIED",
        "OFFICIAL_REPORT_NOT_AVAILABLE_AT_AS_OF",
        "OFFICIAL_EXCHANGE_FALLBACK_BLOCKED",
    ]


def test_live_official_financial_report_enumerates_all_pages_for_exact_match(
    tmp_path: Path, monkeypatch
) -> None:
    from types import SimpleNamespace

    service = _service(tmp_path)
    observed = datetime(2026, 3, 20, 8, tzinfo=UTC)

    def registered_snapshot(label: str) -> SourceSnapshot:
        ref = service.objects.put_json({"label": label})
        snapshot = SourceSnapshot(
            snapshot_id=f"test-cninfo:{label}:{ref.sha256}",
            source_id=f"test-cninfo:{label}",
            object_sha256=ref.sha256,
            fetched_at=observed,
            available_to_system_at=observed,
            source_url=f"https://www.cninfo.com.cn/test/{label}",
            mime="application/json",
            byte_size=ref.byte_size,
        )
        service.state.register_snapshot(snapshot)
        return snapshot

    first_index = registered_snapshot("page-1")
    second_index = registered_snapshot("page-2")
    document_snapshot = registered_snapshot("document")
    first_page_noise = SimpleNamespace(
        announcement_id="noise",
        title="平安银行2025年度报告摘要",
        published_at=observed - timedelta(days=1),
    )
    exact_report = SimpleNamespace(
        announcement_id="exact",
        title="平安银行2025年年度报告",
        published_at=observed,
    )

    class FakeCninfoProvider:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def search(self, *args, **kwargs):
            pytest.fail("official financial recovery must not use discovery-only search")

        def search_all(self, request):
            assert request.symbol == "000001"
            return [
                SimpleNamespace(
                    raw_snapshot_id=first_index.snapshot_id,
                    announcements=[first_page_noise],
                ),
                SimpleNamespace(
                    raw_snapshot_id=second_index.snapshot_id,
                    announcements=[exact_report],
                ),
            ]

        def download(self, announcement):
            assert announcement.announcement_id == "exact"
            return SimpleNamespace(
                document=SimpleNamespace(document_id="cninfo:exact"),
                snapshot=document_snapshot,
            )

    fake_provider = FakeCninfoProvider()

    def create_for_capability(
        capability: str,
        _expected_type: type[object],
        *,
        formal_use: bool,
        require_complete: bool,
    ) -> FakeCninfoProvider:
        assert capability == "disclosure.enumerate"
        assert formal_use
        assert require_complete
        return fake_provider

    monkeypatch.setattr(
        service.official.provider_factory,
        "create_for_capability",
        create_for_capability,
    )
    candidates = service.official._live_candidates(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
    )

    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.document.document_id == "cninfo:exact"
    assert candidate.snapshot.snapshot_id == document_snapshot.snapshot_id
    assert candidate.index_snapshot.snapshot_id == second_index.snapshot_id
    assert [item.snapshot_id for item in candidate.lineage_snapshots] == [
        first_index.snapshot_id,
        second_index.snapshot_id,
    ]
    assert candidate.lineage_kind is OfficialFinancialLineageKind.CNINFO_EXHAUSTIVE_ENUMERATION
    assert candidate.exhaustive_proof_allowed
    assert candidate.declared_supersedes is None


def test_captured_exchange_financial_report_recovers_when_cninfo_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    observed = datetime(2026, 3, 20, 8, tzinfo=UTC)
    proposal = AgentSourceProposal.model_validate(
        {
            "requested_capability": "financial.official_document",
            "query": "recover exact annual report from the exchange",
            "candidate_url": "https://www.szse.cn/disclosure/listedinfo/example-annual.pdf",
            "expected_fact": "official 2025 annual-report values",
            "preferred_source_class": SourceClass.PRIMARY_OFFICIAL_WEB,
            "formal_use": True,
            "require_complete": False,
            "reason": "CNINFO unavailable; use exact issuer report on SZSE",
        }
    )
    capture = OfficialWebDocumentCaptureService(service.state, service.objects).capture(
        proposal,
        b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n",
        title="平安银行2025年年度报告",
        company_ids=["000001"],
        published_at=observed - timedelta(days=1),
        period_end=PERIOD_END,
        document_type=DocumentType.ANNUAL_REPORT,
        disclosure_id="szse-annual-000001-2025",
        observed_at=observed,
    )

    factory_calls: list[str] = []

    def cninfo_unavailable(
        capability: str,
        _expected_type: type[object],
        *,
        formal_use: bool,
        require_complete: bool,
    ) -> object:
        factory_calls.append(capability)
        assert capability == "disclosure.enumerate"
        assert formal_use
        assert require_complete
        raise RuntimeError("CNINFO enumeration unavailable")

    monkeypatch.setattr(
        service.official.provider_factory,
        "create_for_capability",
        cninfo_unavailable,
    )
    monkeypatch.setattr(
        service.official.parser,
        "parse",
        lambda *args, **kwargs: SimpleNamespace(page_ids=[]),
    )

    report = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=observed + timedelta(minutes=1),
        live=True,
    )

    assert factory_calls == ["disclosure.enumerate"]
    assert report is not None
    assert report.document.document_id == capture.document_id
    assert report.snapshot.snapshot_id == capture.snapshot_id
    assert report.index_snapshot.snapshot_id == capture.admission_snapshot_id
    assert report.lineage_kind is OfficialFinancialLineageKind.OFFICIAL_WEB_EXACT_ITEM_ADMISSION
    assert report.lineage_snapshot_ids == [capture.admission_snapshot_id]
    assert report.exhaustive_proof_allowed is False
    assert report.snapshot.snapshot_id == capture.snapshot_id


def test_bjse_exact_item_financial_report_uses_formal_exchange_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path, Market.BJSE)
    observed = datetime(2026, 3, 20, 8, tzinfo=UTC)
    proposal = AgentSourceProposal.model_validate(
        {
            "requested_capability": "financial.official_document",
            "query": "recover exact BJSE annual report",
            "candidate_url": "https://www.bse.cn/disclosure/2026/annual-report-920015.pdf",
            "expected_fact": "official 2025 annual-report values",
            "preferred_source_class": SourceClass.PRIMARY_OFFICIAL_WEB,
            "formal_use": True,
            "require_complete": False,
            "reason": "bounded exact-item issuer report on BJSE",
        }
    )
    capture = OfficialWebDocumentCaptureService(service.state, service.objects).capture(
        proposal,
        b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\n%%EOF\n",
        title="锦波生物2025年年度报告",
        company_ids=["920015"],
        published_at=observed - timedelta(days=1),
        period_end=PERIOD_END,
        document_type=DocumentType.ANNUAL_REPORT,
        disclosure_id="bse-annual-920015-2025",
        observed_at=observed,
    )

    factory_calls: list[str] = []

    def enumeration_unavailable(
        capability: str,
        _expected_type: type[object],
        *,
        formal_use: bool,
        require_complete: bool,
    ) -> object:
        factory_calls.append(capability)
        assert capability == "disclosure.enumerate"
        assert formal_use
        assert require_complete
        raise RuntimeError("enumeration unavailable")

    monkeypatch.setattr(
        service.official.provider_factory,
        "create_for_capability",
        enumeration_unavailable,
    )
    monkeypatch.setattr(
        service.official.parser,
        "parse",
        lambda *args, **kwargs: SimpleNamespace(page_ids=[]),
    )

    report = service.official.get(
        "920015",
        Market.BJSE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=observed + timedelta(minutes=1),
        live=True,
    )

    assert service.config.official_market_coverage[Market.BJSE] == "AVAILABLE"
    assert factory_calls == []
    assert report is not None
    assert report.document.document_id == capture.document_id
    assert report.snapshot.snapshot_id == capture.snapshot_id
    assert report.index_snapshot.snapshot_id == capture.admission_snapshot_id
    assert report.lineage_kind is OfficialFinancialLineageKind.OFFICIAL_WEB_EXACT_ITEM_ADMISSION
    assert report.lineage_snapshot_ids == [capture.admission_snapshot_id]
    assert report.exhaustive_proof_allowed is False
    assert report.snapshot.snapshot_id == capture.snapshot_id


def test_official_annual_financial_report_title_is_recognized() -> None:
    assert _exact_report_title(
        "示例股份2025年年度财务报告",
        date(2025, 12, 31),
        FinancialPeriodType.ANNUAL,
    )
    assert _exact_report_title(
        "示例股份2025年年度报告",
        date(2025, 12, 31),
        FinancialPeriodType.ANNUAL,
    )


def test_common_first_and_third_quarter_titles_are_exactly_recognized() -> None:
    assert _exact_report_title(
        "示例股份2025年第一季度报告",
        date(2025, 3, 31),
        FinancialPeriodType.QUARTERLY,
    )
    assert _exact_report_title(
        "示例股份2025年三季度报告（修订）",
        date(2025, 9, 30),
        FinancialPeriodType.QUARTERLY,
    )
    assert not _exact_report_title(
        "示例股份2025年第二季度报告",
        date(2025, 9, 30),
        FinancialPeriodType.QUARTERLY,
    )


def test_pdf_evidence_covers_table_period_unit_subject_and_value(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    facts = service.parquet.read_facts(manifest.certified_files[0])
    shares = next(fact for fact in facts if fact.field_code.value == "SHARES_OUTSTANDING")
    evidence = EvidenceRepository(service.state).get_evidence(shares.evidence_ids[0])
    assert evidence is not None
    excerpt = service.objects.get_bytes(evidence.excerpt_object_sha256).decode("utf-8")
    assert "合并资产负债表" in excerpt
    assert "2025年12月31日" in excerpt
    assert "币种：人民币" in excerpt and "单位：万元" in excerpt
    assert "期末普通股股份总数（股） 19405918198" in excerpt


def test_numbered_statement_headings_and_implicit_rmb_are_certified(tmp_path: Path) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace("合并资产负债表", "1、合并资产负债表", 1)
    changed_text = changed_text.replace("合并利润表", "3、合并利润表", 1)
    changed_text = changed_text.replace("合并现金流量表", "5、合并现金流量表", 1)
    changed_text = changed_text.replace("币种：人民币\n", "")
    _replace_page_text(service, page, changed_text)

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.coverage.certified_fact_count == 18


def test_balance_relative_period_headers_certify_current_column(tmp_path: Path) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace("2025年12月31日", "项目 期末余额 期初余额", 1)
    # Both declared columns must be observable on the same row.
    changed_text = changed_text.replace("资产总计 1000", "资产总计 1000 900", 1)
    _replace_page_text(service, page, changed_text)

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    facts = service.parquet.read_facts(manifest.certified_files[0])
    total_assets = next(
        fact for fact in facts if fact.field_code is FinancialFieldCode.TOTAL_ASSETS
    )
    assert total_assets.reported_value == Decimal("1000")


def test_missing_secondary_hint_can_recover_unique_official_value(tmp_path: Path) -> None:
    service = _service(tmp_path)
    payload = service.providers["sina-financial"].fetch("000001", Market.XSHE, PERIOD_END)
    binding = service.instruments.resolve("000001", Market.XSHE, as_of=ORIGINAL_AS_OF)
    observations, _ = _parse_provider(
        payload,
        service.mappings,
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        binding,
        as_of=ORIGINAL_AS_OF,
    )
    observations = [
        item
        for item in observations
        if item.field_code is not FinancialFieldCode.NET_PROFIT_CASH_FLOW
    ]
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    facts, reasons = FinancialPdfCertifier(service.state, service.objects).certify(
        official,
        observations,
        service.mappings,
    )
    recovered = [
        fact for fact in facts if fact.field_code is FinancialFieldCode.NET_PROFIT_CASH_FLOW
    ]
    assert len(recovered) == 1
    assert recovered[0].reported_value == Decimal("100")
    assert "OFFICIAL_ONLY_FIELD_RECOVERY:NET_PROFIT_CASH_FLOW" in reasons
    assert "SECONDARY_FIELD_MISSING:NET_PROFIT_CASH_FLOW" not in reasons


def test_explicit_non_rmb_currency_still_blocks_certification(tmp_path: Path) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace("币种：人民币", "币种：美元", 1)
    _replace_page_text(service, page, changed_text)

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert "OFFICIAL_VALUE_NOT_FOUND:TOTAL_ASSETS" in report.reason_codes
    assert report.coverage.certified_fact_count < 18


def test_pdf_unit_ambiguity_blocks_affected_statement(tmp_path: Path) -> None:
    duplicate = "单位：万元"
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace(duplicate, f"{duplicate}\n{duplicate}", 1)
    text_ref = service.objects.put_bytes(changed_text.encode("utf-8"))
    changed = page.model_copy(
        update={
            "text_object_sha256": text_ref.sha256,
            "text_sha256": sha256_bytes(changed_text.encode("utf-8")),
            "text_char_count": len(changed_text),
        }
    )
    page_json = canonical_json_bytes(changed.model_dump(mode="json")).decode("utf-8")
    with service.state.transaction() as connection:
        connection.execute(
            "UPDATE document_page SET text_object_hash=?,text_sha256=?,"
            "text_char_count=?,page_manifest_hash=?,page_json=? WHERE page_id=?",
            (
                text_ref.sha256,
                changed.text_sha256,
                changed.text_char_count,
                content_hash(changed),
                page_json,
                page.page_id,
            ),
        )
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert "OFFICIAL_VALUE_NOT_FOUND:TOTAL_ASSETS" in report.reason_codes
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    facts = service.parquet.read_facts(manifest.certified_files[0])
    assert all(fact.statement_type.value != "BALANCE_SHEET" for fact in facts)


def test_pdf_value_in_parent_company_table_is_not_certified(tmp_path: Path) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace("资产总计 1000", "", 1).rstrip()
    changed_text += "\n\n母公司资产负债表\n\n资产总计 1000\n"
    _replace_page_text(service, page, changed_text)

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert "OFFICIAL_VALUE_NOT_FOUND:TOTAL_ASSETS" in report.reason_codes
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    facts = service.parquet.read_facts(manifest.certified_files[0])
    assert all(fact.field_code.value != "TOTAL_ASSETS" for fact in facts)


def test_pdf_missing_target_period_blocks_affected_statement(tmp_path: Path) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace("2025年12月31日", "2024年12月31日")
    _replace_page_text(service, page, changed_text)

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert "OFFICIAL_VALUE_NOT_FOUND:TOTAL_ASSETS" in report.reason_codes
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    facts = service.parquet.read_facts(manifest.certified_files[0])
    assert all(fact.statement_type.value != "BALANCE_SHEET" for fact in facts)


def test_legal_parent_and_foreign_currency_subjects_do_not_reject_consolidated_table(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        live=False,
    )
    assert official is not None
    page = official.pages[0]
    text = service.objects.get_bytes(page.text_object_sha256).decode("utf-8")
    changed_text = text.replace(
        "所有者权益合计 400",
        "所有者权益合计 400\n\n归属于母公司所有者权益合计 400\n\n外币报表折算差额 0",
        1,
    )
    _replace_page_text(service, page, changed_text)

    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.coverage.certified_fact_count == 18


def test_cross_check_and_fallback_remain_secondary_hints(tmp_path: Path, monkeypatch) -> None:
    cross_checked = _service(tmp_path / "交叉核验")
    report = cross_checked.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
        cross_check=True,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["sina-financial", "eastmoney-financial"]
    assert "SECONDARY_PROVIDER_CONFLICT:REVENUE" in report.reason_codes

    fallback = _service(tmp_path / "回退")

    def fail_primary(*args, **kwargs):
        raise FinancialRawCaptureError("RECORDED_FAILURE", [])

    monkeypatch.setattr(fallback.providers["sina-financial"], "fetch", fail_primary)
    fallback_report = fallback.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert fallback_report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert fallback_report.provider_ids == ["eastmoney-financial"]
    assert "EASTMONEY_FINANCIAL_FALLBACK_USED" in fallback_report.reason_codes


def test_recorded_provider_uses_raw_native_envelope_and_request_identity(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    first = service.providers["eastmoney-financial"].fetch("000001", Market.XSHE, PERIOD_END)
    raw = service.objects.get_bytes(first.snapshots[0].object_sha256)
    payload = json.loads(raw)
    assert set(payload) == {
        "schema_version",
        "available_to_system_at",
        "responses",
    }
    assert "tables" not in payload
    assert set(payload["responses"]) == {
        "BALANCE_SHEET",
        "INCOME_STATEMENT",
        "CASH_FLOW_STATEMENT",
    }
    second = service.providers["eastmoney-financial"].fetch("000002", Market.XSHE, PERIOD_END)
    assert second.snapshots[0].object_sha256 == first.snapshots[0].object_sha256
    assert second.snapshots[0].snapshot_id != first.snapshots[0].snapshot_id
    assert second.request_company_id == "000002"


def test_live_normalization_failure_reports_persisted_raw_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    service = _service(tmp_path)
    captured: list[SourceSnapshot] = []

    def malformed_capture(url: str, *, params: dict, request_context: dict):
        payload = {
            "success": True,
            "result": {
                "data": [
                    {
                        "SECURITY_CODE": "000001",
                        "REPORT_DATE": PERIOD_END.isoformat(),
                    }
                ]
            },
        }
        raw = canonical_json_bytes(payload)
        observed_at = datetime.now(UTC)
        snapshot = service.providers["eastmoney-financial"]._persist(
            raw,
            source_url=url,
            content_type="application/json",
            observed_at=observed_at,
            request={"url": url, "params": params, "context": request_context},
        )
        captured.append(snapshot)
        return payload, snapshot

    def fail_backup(*args, **kwargs):
        raise FinancialRawCaptureError("RECORDED_FAILURE", [])

    monkeypatch.setattr(
        service.providers["eastmoney-financial"],
        "_capture_json",
        malformed_capture,
    )
    monkeypatch.setattr(service.providers["sina-financial"], "fetch", fail_backup)
    # This test exercises structured-provider normalization failure only. Keep the
    # independent official-report recovery lane offline so CI never reaches CNINFO.
    monkeypatch.setattr(service.official, "get", lambda *args, **kwargs: None)
    report = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        live=True,
    )
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert len(captured) == 1
    assert captured[0].snapshot_id in report.raw_snapshot_ids
    assert "STRUCTURED_FINANCIAL_SOURCES_UNAVAILABLE" in report.reason_codes
    assert service.state.get_snapshot(captured[0].snapshot_id) is not None
    assert service.objects.verify(captured[0].object_sha256)


def test_observation_identity_includes_request_and_instrument_lineage(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    payload = service.providers["eastmoney-financial"].fetch("000001", Market.XSHE, PERIOD_END)
    binding = service.instruments.resolve("000001", Market.XSHE, as_of=ORIGINAL_AS_OF)
    baseline, _ = _parse_provider(
        payload,
        service.mappings,
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        binding,
        as_of=ORIGINAL_AS_OF,
    )
    changed_request = replace(
        payload,
        request_hashes_by_statement={
            statement: "f" * 64 for statement in payload.request_hashes_by_statement
        },
    )
    request_observations, _ = _parse_provider(
        changed_request,
        service.mappings,
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        binding,
        as_of=ORIGINAL_AS_OF,
    )
    changed_binding = replace(
        binding,
        release_id="1" * 64,
        manifest_artifact_id=f"market-reference:{'1' * 64}",
        manifest_object_hash="2" * 64,
        content_hash="3" * 64,
    )
    instrument_observations, _ = _parse_provider(
        payload,
        service.mappings,
        "000001",
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        changed_binding,
        as_of=ORIGINAL_AS_OF,
    )
    baseline_ids = {item.observation_id for item in baseline}
    assert baseline_ids.isdisjoint(item.observation_id for item in request_observations)
    assert baseline_ids.isdisjoint(item.observation_id for item in instrument_observations)


def test_parquet_tamper_is_reported_as_corrupt(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    descriptor = manifest.certified_files[0]
    (service.parquet.root / descriptor.path).write_bytes(b"tampered")
    status = service.status("000001", PERIOD_END, FinancialPeriodType.ANNUAL)
    assert status["status"] == "CORRUPT"
    assert service.audit()["status"] == "FAIL"
    with pytest.raises((OSError, ValueError)):
        service.run_audit(
            "000001",
            PERIOD_END,
            FinancialPeriodType.ANNUAL,
            as_of=manifest.available_to_system_at,
            industry_profile=FinancialIndustryProfile.GENERAL_INDUSTRIAL,
        )


def test_manifest_corruption_is_not_downgraded_to_needs_info(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    service.objects.path_for(str(row["manifest_object_hash"])).write_bytes(b"tampered")
    assert service.status("000001", PERIOD_END, FinancialPeriodType.ANNUAL)["status"] == "CORRUPT"
    with pytest.raises(StorageError):
        service.run_audit(
            "000001",
            PERIOD_END,
            FinancialPeriodType.ANNUAL,
            as_of=manifest.available_to_system_at,
            industry_profile=FinancialIndustryProfile.GENERAL_INDUSTRIAL,
        )


def test_publish_crash_leaves_no_head_and_retry_succeeds(tmp_path: Path, monkeypatch) -> None:
    service = _service(tmp_path)
    publish = service.repository.publish

    def crash(*args, **kwargs):
        raise RuntimeError("simulated publish crash")

    monkeypatch.setattr(service.repository, "publish", crash)
    with pytest.raises(RuntimeError, match="simulated publish crash"):
        service.sync(
            "000001",
            Market.XSHE,
            PERIOD_END,
            FinancialPeriodType.ANNUAL,
            as_of=ORIGINAL_AS_OF,
        )
    assert (
        service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
        is None
    )
    monkeypatch.setattr(service.repository, "publish", publish)
    retry = service.sync(
        "000001",
        Market.XSHE,
        PERIOD_END,
        FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert retry.status is FinancialSourceReleaseStatus.CERTIFIED


def test_financial_source_cli_sync_status_and_audit(tmp_path: Path, monkeypatch) -> None:
    runtime = tmp_path / "命令行运行时"
    monkeypatch.setenv("ASTOCK_PROJECT_ROOT", str(PROJECT_ROOT))
    monkeypatch.setenv("ASTOCK_RUNTIME_ROOT", str(runtime))
    runner = CliRunner()
    instrument = runner.invoke(app, ["sync-instruments"])
    assert instrument.exit_code == 0, instrument.output
    synced = runner.invoke(
        app,
        [
            "sync-financial",
            "000001",
            "--market",
            "XSHE",
            "--period-end",
            "2025-12-31",
            "--as-of",
            ORIGINAL_AS_OF.isoformat(),
        ],
    )
    assert synced.exit_code == 0, synced.output
    assert '"status": "CERTIFIED"' in synced.output

    status = runner.invoke(
        app,
        ["financial-source-status", "000001", "--period-end", "2025-12-31"],
    )
    assert status.exit_code == 0, status.output
    assert '"status": "AVAILABLE"' in status.output
    audit = runner.invoke(app, ["financial-source-audit"])
    assert audit.exit_code == 0, audit.output
    assert '"status": "PASS"' in audit.output

    invalid = runner.invoke(
        app,
        ["sync-financial", "000001", "--period-end", "not-a-date"],
    )
    assert invalid.exit_code == 2
    assert "FINANCIAL_SOURCE_SYNC_FAILED" in invalid.output
    assert str(runtime) not in invalid.output


def test_financial_source_cli_live_without_as_of_preserves_capture_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTOCK_PROJECT_ROOT", str(PROJECT_ROOT))
    monkeypatch.setenv("ASTOCK_RUNTIME_ROOT", str(tmp_path / "runtime"))
    captured: dict[str, object] = {}

    def stop_after_capture(
        _service: FinancialSourceService,
        _company_id: str,
        _market: Market,
        _period_end: date,
        _period_type: FinancialPeriodType,
        **kwargs: object,
    ) -> None:
        captured.update(kwargs)
        raise ValueError("stop after argument capture")

    monkeypatch.setattr(FinancialSourceService, "sync", stop_after_capture)
    result = CliRunner().invoke(
        app,
        [
            "sync-financial",
            "000001",
            "--market",
            "XSHE",
            "--period-end",
            "2025-12-31",
            "--live",
        ],
    )

    assert result.exit_code == 2
    assert captured["as_of"] is None
    assert captured["live"] is True


def _capture_existing_annual(
    service: FinancialSourceService, *, extra_cash_rows: str = "",
    version_suffix: str = "", observed: datetime | None = None,
    content_override: bytes | None = None,
    title_suffix: str = "", published: datetime | None = None,
):
    fixture = json.loads(
        (PROJECT_ROOT / "tests/fixtures/financial_sources/cninfo_reports_000001.json").read_text(
            encoding="utf-8"
        )
    )
    observed = observed or datetime.now(UTC)
    proposal = AgentSourceProposal.model_validate({
        "requested_capability": "financial.official_document",
        "query": "exact annual report",
        "candidate_url": f"https://www.szse.cn/disclosure/listedinfo/offline-annual{version_suffix}.pdf",
        "expected_fact": "2025 annual-report values",
        "preferred_source_class": SourceClass.PRIMARY_OFFICIAL_WEB,
        "formal_use": True, "require_complete": False,
        "reason": "reuse a captured original after the network budget is spent",
    })
    content = content_override or base64.b64decode(
        fixture["reports"][0]["pdf_base64"], validate=True,
    )
    if extra_cash_rows:
        import pymupdf

        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            page = pdf[-1]
            page.insert_text(
                (40, page.rect.height - 60), extra_cash_rows, fontname="china-s", fontsize=9,
            )
            content = pdf.tobytes()
    return OfficialWebDocumentCaptureService(service.state, service.objects).capture(
        proposal,
        content,
        title=f"平安银行股份有限公司2025年年度报告{title_suffix}",
        company_ids=["000001"], published_at=published or observed - timedelta(days=1),
        period_end=PERIOD_END, document_type=DocumentType.ANNUAL_REPORT,
        disclosure_id=f"offline-annual-000001-2025{version_suffix}", observed_at=observed,
    )


def _install_tushare_financial_mock(service, monkeypatch, *, rejected_endpoint=None):
    monkeypatch.setenv("TUSHARE_TOKEN", "financial-pipeline-mock-credential")
    legacy = service.providers["sina-financial"].fetch("000001", Market.XSHE, PERIOD_END)

    def no_unmocked_fallback(*args, **kwargs):
        raise AssertionError("financial pipeline tests must not use real fallback transports")

    for existing in service.providers.values():
        monkeypatch.setattr(existing, "fetch", no_unmocked_fallback)
    responses = {}
    for statement, endpoint in STATEMENT_ENDPOINTS.items():
        legacy_row = legacy.tables[statement][0]
        row: dict[str, str | None] = {
            "ts_code": "000001.SZ", "ann_date": "20260722", "f_ann_date": "20260722",
            "end_date": "20251231", "report_type": "1", "comp_type": "2", "update_flag": "1",
        }
        for mapping in service.mappings:
            if mapping.optional and not mapping.provider_fields:
                continue
            if mapping.statement_type.value == statement:
                value = legacy_row[mapping.provider_field("sina-financial")]
                # Reuse the established legacy number contract for mock wire conversion:
                # thousands separators/parenthesized negatives are not native Tushare strings.
                parsed = _strict_decimal(value)
                assert parsed is not None or value in (None, "", "--", "-")
                multiplier = (
                    Decimal(1) if mapping.unit is FinancialUnit.SHARES else Decimal(10000)
                )
                row[mapping.provider_field("tushare-financial")] = (
                    str(parsed * multiplier) if parsed is not None else None
                )
        fields = list(row)
        responses[endpoint] = {"code": 0, "data": {
            "fields": fields, "items": [[row[key] for key in fields]],
        }}
    calls = []

    def transport(request):
        wire = json.loads(request.content)
        endpoint = wire["api_name"]
        assert wire["params"] == {
            "ts_code": "000001.SZ", "period": "20251231", "report_type": "1",
        }
        calls.append(endpoint)
        if endpoint == rejected_endpoint:
            return httpx.Response(200, json={"code": 2002, "msg": "权限不足"})
        return httpx.Response(200, json=responses[endpoint])

    client = httpx.Client(transport=httpx.MockTransport(transport))
    provider = TushareFinancialProvider(
        service.objects, service.state, project_root=PROJECT_ROOT, client=client,
    )
    service.providers["tushare-financial"] = provider
    service.config = replace(service.config, provider_order=(
        "tushare-financial", "sina-financial", "eastmoney-financial",
    ))
    return client, calls, legacy


def _deny_network_and_fixtures(service, monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("local-only financial recovery must not acquire data or use fixtures")

    for provider in service.providers.values():
        monkeypatch.setattr(provider, "fetch", denied)
    monkeypatch.setattr(service.official, "_live_candidates", denied)
    monkeypatch.setattr(service.official, "_recorded_candidates", denied)


def test_tushare_routes_through_existing_official_certifier_once(
    tmp_path: Path, monkeypatch,
) -> None:
    import astock.financial_sources.service as financial_service

    service = _service(tmp_path)
    capture = _capture_existing_annual(service)
    client, calls, legacy = _install_tushare_financial_mock(service, monkeypatch)

    def source_health(provider_id: str, _capability: str) -> ProviderHealthStatus:
        return (
            ProviderHealthStatus.HEALTHY if provider_id == "sina-financial"
            else ProviderHealthStatus.NOT_PROBED
        )

    monkeypatch.setattr(service.provider_factory, "capability_health_status", source_health)
    monkeypatch.setattr(service.official, "_live_candidates", lambda *args, **kwargs: [])
    parse_calls = []
    parse = financial_service._parse_provider

    def counted_parse(payload, *args, **kwargs):
        parse_calls.append(payload.provider_id)
        return parse(payload, *args, **kwargs)

    monkeypatch.setattr(financial_service, "_parse_provider", counted_parse)
    try:
        ranked = service.provider_factory.definitions_for_capability(
            "financial.statement_values", source_hint="tushare-financial",
        )
        assert ranked[0].provider_id == "sina-financial"
        assert any(item.provider_id == "tushare-financial" for item in ranked)
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["tushare-financial"]
    assert calls == ["balancesheet", "income", "cashflow"]
    assert parse_calls == ["tushare-financial"]
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    observations = service.parquet.read_observations(manifest.source_files[0])
    assert len(observations) == 18
    assert all(item.provider_report_version is not None for item in observations)
    assert all(
        item.unit is (
            FinancialUnit.SHARES if item.field_code is FinancialFieldCode.SHARES_OUTSTANDING
            else FinancialUnit.CNY
        ) for item in observations
    )
    facts = service.parquet.read_facts(manifest.certified_files[0])
    assert len(facts) == 18
    assert all(item.source_snapshot_id == capture.snapshot_id for item in facts)
    assert manifest.official_lineage_kind is (
        OfficialFinancialLineageKind.OFFICIAL_WEB_EXACT_ITEM_ADMISSION
    )
    binding = service.instruments.resolve("000001", Market.XSHE, as_of=datetime.now(UTC))
    legacy_observations, _ = _parse_provider(
        legacy, service.mappings, "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        binding, as_of=None,
    )
    assert not _cross_provider_conflicts([*observations, *legacy_observations])


@pytest.mark.parametrize(
    "blocked_health", [ProviderHealthStatus.UNAVAILABLE, ProviderHealthStatus.CORRUPT],
)
def test_financial_preference_does_not_restore_an_unavailable_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_health: ProviderHealthStatus,
) -> None:
    service = _service(tmp_path)
    client, calls, legacy = _install_tushare_financial_mock(service, monkeypatch)

    def source_health(provider_id: str, _capability: str) -> ProviderHealthStatus:
        if provider_id == "tushare-financial":
            return blocked_health
        return (
            ProviderHealthStatus.HEALTHY if provider_id == "sina-financial"
            else ProviderHealthStatus.NOT_PROBED
        )

    monkeypatch.setattr(service.provider_factory, "capability_health_status", source_health)
    monkeypatch.setattr(service.providers["sina-financial"], "fetch", lambda *a, **k: legacy)
    monkeypatch.setattr(service.official, "get", lambda *args, **kwargs: None)
    try:
        ranked = service.provider_factory.definitions_for_capability(
            "financial.statement_values", source_hint="tushare-financial",
        )
        assert all(item.provider_id != "tushare-financial" for item in ranked)
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert calls == []
    assert report.provider_ids == ["sina-financial"]
    assert "TUSHARE_FINANCIAL_HEALTH_OR_BREAKER_SKIPPED" in report.reason_codes
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert report.release_id is None


def test_tushare_success_without_official_original_is_never_certified(
    tmp_path: Path, monkeypatch,
) -> None:
    service = _service(tmp_path)
    client, calls, _legacy = _install_tushare_financial_mock(service, monkeypatch)
    monkeypatch.setattr(service.official, "get", lambda *args, **kwargs: None)
    try:
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert len(calls) == 3
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert report.coverage.certified_fact_count == 0 and report.release_id is None
    assert report.provider_ids == ["tushare-financial"]
    assert report.coverage.source_observation_count > 0
    assert "STRUCTURED_FINANCIAL_VALUES_AVAILABLE_UNCERTIFIED" in report.reason_codes


def test_unavailable_official_market_still_captures_paid_financial_values(
    tmp_path: Path, monkeypatch,
) -> None:
    service = _service(tmp_path)
    client, calls, _legacy = _install_tushare_financial_mock(service, monkeypatch)
    service.config = replace(service.config, official_market_coverage={
        **service.config.official_market_coverage, Market.XSHE: "UNAVAILABLE",
    })

    def local_only(*args, **kwargs):
        assert kwargs["allow_network"] is False
        return None

    monkeypatch.setattr(service.official, "get", local_only)
    try:
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert calls == ["balancesheet", "income", "cashflow"]
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert report.coverage.source_observation_count > 0
    assert report.coverage.certified_fact_count == 0 and report.release_id is None
    assert report.provider_ids == ["tushare-financial"]
    assert "STRUCTURED_FINANCIAL_VALUES_AVAILABLE_UNCERTIFIED" in report.reason_codes


@pytest.mark.parametrize("failure_class", [
    FailureClass.NETWORK, FailureClass.CAPABILITY_UNAVAILABLE,
])
def test_live_official_failure_preserves_secondary_evidence(
    tmp_path: Path, monkeypatch, failure_class: FailureClass,
) -> None:
    service = _service(tmp_path)
    client, calls, _legacy = _install_tushare_financial_mock(service, monkeypatch)

    def unavailable(*args, **kwargs):
        raise ProviderError("controlled official source failure", failure_class=failure_class)

    monkeypatch.setattr(service.official, "get", unavailable)
    try:
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert len(calls) == 3
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert report.coverage.certified_fact_count == 0 and report.release_id is None
    assert report.provider_ids == ["tushare-financial"]
    assert report.coverage.source_observation_count > 0
    assert len(report.raw_snapshot_ids) == 3
    assert all(service.state.get_snapshot(item) for item in report.raw_snapshot_ids)
    assert f"OFFICIAL_REPORT_ACQUISITION_FAILED:{failure_class.value}" in report.reason_codes
    assert "OFFICIAL_EXCHANGE_FALLBACK_REQUIRED" in report.reason_codes
    assert "OFFICIAL_REPORT_NOT_AVAILABLE_AT_AS_OF" not in report.reason_codes


@pytest.mark.parametrize("failure_class", [
    FailureClass.NETWORK, FailureClass.CAPABILITY_UNAVAILABLE, None,
])
def test_live_refresh_reuses_verified_exact_period_without_new_release(
    tmp_path: Path, monkeypatch, failure_class: FailureClass | None,
) -> None:
    service = _service(tmp_path)
    _capture_existing_annual(service)
    original = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert original.status is FinancialSourceReleaseStatus.CERTIFIED
    before = service.repository.list()
    client, calls, _legacy = _install_tushare_financial_mock(service, monkeypatch)

    def unavailable(*args, **kwargs):
        if failure_class is not None:
            raise ProviderError("controlled official refresh failure", failure_class=failure_class)
        return None

    monkeypatch.setattr(service.official, "get", unavailable)
    try:
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert len(calls) == 3
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.release_id == original.release_id
    assert report.manifest_object_hash == original.manifest_object_hash
    assert report.coverage == original.coverage
    assert report.created_at == original.created_at
    assert set(original.raw_snapshot_ids).issubset(report.raw_snapshot_ids)
    assert len(report.raw_snapshot_ids) > len(original.raw_snapshot_ids)
    assert service.repository.list() == before
    assert "EXISTING_CERTIFIED_RELEASE_REUSED" in report.reason_codes
    assert "OFFICIAL_REVISION_CHECK_INCOMPLETE" in report.reason_codes
    assert "OFFICIAL_REPORT_NOT_AVAILABLE_AT_AS_OF" not in report.reason_codes
    if failure_class is None:
        assert "OFFICIAL_DISCOVERY_NO_MATCH" in report.reason_codes
    else:
        assert f"OFFICIAL_REPORT_ACQUISITION_FAILED:{failure_class.value}" in report.reason_codes


def test_live_official_integrity_failure_is_not_downgraded(
    tmp_path: Path, monkeypatch,
) -> None:
    service = _service(tmp_path)
    _capture_existing_annual(service)
    prior = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert prior.status is FinancialSourceReleaseStatus.CERTIFIED
    client, _calls, _legacy = _install_tushare_financial_mock(service, monkeypatch)

    def corrupt(*args, **kwargs):
        raise ProviderError("controlled integrity failure", failure_class=FailureClass.DATA_QUALITY)

    monkeypatch.setattr(service.official, "_live_candidates", corrupt)
    try:
        with pytest.raises(ProviderError, match="controlled integrity failure"):
            service.sync(
                "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
            )
    finally:
        client.close()


def test_tushare_permission_failure_falls_back_with_partial_raw_retained(
    tmp_path: Path, monkeypatch,
) -> None:
    service = _service(tmp_path)
    _capture_existing_annual(service)
    client, calls, legacy = _install_tushare_financial_mock(
        service, monkeypatch, rejected_endpoint="income",
    )
    monkeypatch.setattr(service.providers["sina-financial"], "fetch", lambda *a, **k: legacy)

    def unavailable_eastmoney(*args, **kwargs):
        raise ValueError("controlled Eastmoney transport outage")

    monkeypatch.setattr(service.providers["eastmoney-financial"], "fetch", unavailable_eastmoney)
    monkeypatch.setattr(service.official, "_live_candidates", lambda *args, **kwargs: [])
    try:
        report = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
    finally:
        client.close()
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["sina-financial"]
    assert calls == ["balancesheet", "income"]
    assert "TUSHARE_FINANCIAL_ACCESS_RESTRICTED" in report.reason_codes
    assert "SINA_FINANCIAL_FALLBACK_USED" in report.reason_codes
    with service.state.connect() as connection:
        captured = connection.execute(
            "SELECT snapshot_id FROM source_snapshot_index "
            "WHERE source_id LIKE 'tushare-financial:%'"
        ).fetchall()
    assert len(captured) == 1
    assert service.state.get_snapshot(captured[0]["snapshot_id"]) is not None


@pytest.mark.parametrize("has_original", [False, True])
def test_financial_budget_exhaustion_preserves_raw_capture_and_local_original(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_original: bool,
) -> None:
    service = _service(tmp_path)
    original = _capture_existing_annual(service) if has_original else None
    preferred = "sina-financial"
    capability = "financial.statement_values"
    breaker = service.provider_factory.source_breaker
    breaker.record_failure(
        preferred, capability, SourceFailureClass.RATE_LIMITED,
        at=datetime.now(UTC) - timedelta(days=1),
    )
    before = breaker.status(preferred, capability)
    payload = service.providers[preferred].fetch("000001", Market.XSHE, PERIOD_END)
    snapshot = payload.snapshots[0]
    calls = []

    def budget_exhausted(*args, **kwargs):
        calls.append(preferred)
        try:
            raise RequestBudgetExhausted("controlled local limit")
        except RequestBudgetExhausted as exc:
            raise FinancialRawCaptureError("FINANCIAL_NETWORK_FAILED", [snapshot]) from exc

    def unexpected_network(*args, **kwargs):
        raise AssertionError("no new transport after request budget exhaustion")

    monkeypatch.setattr(service.providers[preferred], "fetch", budget_exhausted)
    monkeypatch.setattr(service.providers["eastmoney-financial"], "fetch", unexpected_network)
    monkeypatch.setattr(service.official, "_live_candidates", unexpected_network)
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
    )
    assert calls == [preferred]
    assert snapshot.snapshot_id in report.raw_snapshot_ids
    assert "FINANCIAL_REQUEST_BUDGET_EXHAUSTED" in report.reason_codes
    assert "OFFICIAL_REVISION_CHECK_INCOMPLETE" in report.reason_codes
    after = breaker.status(preferred, capability)
    assert after["state"] == CircuitState.HALF_OPEN.value
    assert after["failure_count"] == before["failure_count"]
    assert after["retry_after_at"] == before["retry_after_at"]
    assert breaker.is_available(preferred, capability)
    if original is not None:
        assert report.status is FinancialSourceReleaseStatus.CERTIFIED
        assert report.official_snapshot_id == original.snapshot_id
        assert report.coverage.certified_fact_count > 0
        monkeypatch.setattr(service.official, "_captured_candidates", lambda *a, **k: [])
        reused = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, live=True,
        )
        assert reused.release_id == report.release_id
        assert snapshot.snapshot_id in reused.raw_snapshot_ids
        assert "FINANCIAL_REQUEST_BUDGET_EXHAUSTED" in reused.reason_codes
        assert "OFFICIAL_REVISION_CHECK_INCOMPLETE" in reused.reason_codes
    else:
        assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
        assert report.release_id is None


def test_tushare_budget_exhaustion_retains_prior_statement_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(tmp_path)
    client, calls, _ = _install_tushare_financial_mock(service, monkeypatch)
    provider = service.providers["tushare-financial"]
    assert isinstance(provider, TushareFinancialProvider)
    query = provider.structured.query

    def query_with_limit(request):
        if request.endpoint == "income":
            raise RequestBudgetExhausted("controlled request limit")
        return query(request)

    monkeypatch.setattr(provider.structured, "query", query_with_limit)
    try:
        with pytest.raises(FinancialRawCaptureError) as error:
            provider.fetch("000001", Market.XSHE, PERIOD_END, live=True)
    finally:
        client.close()
    assert calls == ["balancesheet"]
    assert error.value.failure_code == "FINANCIAL_REQUEST_BUDGET_EXHAUSTED"
    assert isinstance(error.value.__cause__, RequestBudgetExhausted)
    assert len(error.value.snapshots) == 1
    assert service.state.get_snapshot(error.value.snapshots[0].snapshot_id) is not None


def test_financial_network_budget_does_not_block_captured_original(
    tmp_path: Path, monkeypatch,
) -> None:
    service = _service(tmp_path)
    capture = _capture_existing_annual(service)
    _deny_network_and_fixtures(service, monkeypatch)
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.provider_ids == ["official-financial-document"]
    assert report.coverage.certified_fact_count == 18
    assert report.official_snapshot_id == capture.snapshot_id
    # Reuse a verified release even if its capture is not in the current discovery index.
    monkeypatch.setattr(service.official, "_captured_candidates", lambda *a, **k: [])
    reused = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert reused.release_id == report.release_id
    assert "EXISTING_CERTIFIED_RELEASE_REUSED" in reused.reason_codes


@pytest.mark.parametrize("recorded_release_exists", [False, True])
def test_financial_local_only_never_substitutes_recorded_release_or_fixture(
    tmp_path: Path, monkeypatch, recorded_release_exists: bool,
) -> None:
    service = _service(tmp_path)
    if recorded_release_exists:
        recorded = service.sync(
            "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
            as_of=ORIGINAL_AS_OF,
        )
        assert recorded.status is FinancialSourceReleaseStatus.CERTIFIED
    _deny_network_and_fixtures(service, monkeypatch)
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert report.status is FinancialSourceReleaseStatus.NEEDS_INFO
    assert report.release_id is None and report.coverage.certified_fact_count == 0


@pytest.mark.parametrize(("dividend_row", "expected_value"), [
    ("向本公司普通股股东支付的现金股利 20", Decimal("20")),
    ("", None),
    ("分配股利、利润或偿付利息支付的现金 20", None),
    ("拟向本公司普通股股东支付的现金股利 20", None),
    ("向本公司普通股股东支付的现金股利（每股） 20", None),
    ("向本公司普通股股东支付的现金股利（含利息） 20", None),
    ("子公司支付给少数股东的股利、利润 20", None),
    ("向本公司普通股股东支付的现金股利\n其他现金支付 20", None),
    ("向本公司普通股股东支付的现金股利 20\n向本公司普通股股东支付的现金股利 30", None),
])
def test_optional_pure_cash_dividends_use_official_paid_row_only(
    tmp_path: Path, dividend_row: str, expected_value: Decimal | None,
) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF, live=False,
    )
    assert official is not None
    page, text = _cash_statement_page(service, official)
    changed = text.replace(
        "经营活动产生的现金流量净额",
        dividend_row + "\n经营活动产生的现金流量净额", 1,
    )
    assert changed != text
    _replace_page_text(service, page, changed)
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    row = service.repository.get("000001", PERIOD_END.isoformat(), FinancialPeriodType.ANNUAL.value)
    assert row is not None
    manifest = service._verified_manifest(row)
    facts = service.parquet.read_facts(manifest.certified_files[0])
    dividends = [item for item in facts
                 if item.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID]
    assert report.coverage.certified_fact_count == 18 + (expected_value is not None)
    if expected_value is None:
        assert not dividends
        return
    assert len(dividends) == 1 and dividends[0].reported_value == expected_value
    assert dividends[0].unit is FinancialUnit.TEN_THOUSAND_CNY
    assert dividends[0].period_end == PERIOD_END
    observations = service.parquet.read_observations(manifest.source_files[0])
    bound = [item for item in observations
             if item.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID]
    assert len(bound) == 1 and bound[0].provider_id == "official-financial-document"
    assert bound[0].statement_scope.value == "CONSOLIDATED"
    assert bound[0].source_snapshot_id == manifest.official_snapshot_id
    assert bound[0].period_start == date(PERIOD_END.year, 1, 1)


@pytest.mark.parametrize("header_change", ["currency", "period", "parent"])
def test_pure_cash_dividends_require_explicit_consolidated_period_and_currency(
    tmp_path: Path, header_change: str,
) -> None:
    service = _service(tmp_path)
    official = service.official.get(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF, live=False,
    )
    assert official is not None
    page, text = _cash_statement_page(service, official)
    changed = text.replace(
        "经营活动产生的现金流量净额",
        "向本公司普通股股东支付的现金股利 20\n经营活动产生的现金流量净额", 1,
    )
    cash_start = changed.index("合并现金流量表")
    cash = changed[cash_start:]
    if header_change == "currency":
        cash = cash.replace("币种：人民币", "")
    elif header_change == "period":
        cash = cash.replace("2025", "2024")
    else:
        cash = cash.replace("合并现金流量表", "母公司现金流量表")
    _replace_page_text(service, page, changed[:cash_start] + cash)
    reloaded = service.official.get(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=ORIGINAL_AS_OF, live=False,
    )
    assert reloaded is not None
    mapping = next(item for item in service.mappings
                   if item.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID)
    extracted, _ = FinancialPdfCertifier(service.state, service.objects).extract_values(
        reloaded, PERIOD_END, FinancialPeriodType.ANNUAL, [mapping],
    )
    assert extracted == []


@pytest.mark.parametrize("ambiguous", [False, True])
def test_optional_dividend_official_original_keeps_required_release_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ambiguous: bool,
) -> None:
    service = _service(tmp_path)
    cash_rows = "向本公司普通股股东支付的现金股利 20"
    if ambiguous:
        cash_rows += "\n向本公司普通股股东支付的现金股利 30"
    capture = _capture_existing_annual(service, extra_cash_rows=cash_rows)
    _deny_network_and_fixtures(service, monkeypatch)
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    assert report.official_snapshot_id == capture.snapshot_id
    assert report.coverage.certified_fact_count == (18 if ambiguous else 19)
    assert "SECONDARY_FIELD_MISSING:CASH_DIVIDENDS_PAID" not in report.reason_codes
    if ambiguous:
        assert "OPTIONAL_OFFICIAL_VALUE_AMBIGUOUS:CASH_DIVIDENDS_PAID" in report.reason_codes
    verified = service.read_certified_release(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=datetime.now(UTC) + timedelta(seconds=1),
    )
    assert verified is not None
    cash_facts = [item for item in verified.facts
                  if item.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID]
    assert len(cash_facts) == (0 if ambiguous else 1)
    assert len(verified.facts) - len(cash_facts) == 18
