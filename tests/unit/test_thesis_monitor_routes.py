"""Integration of applicable thesis routes with immutable document events."""
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from astock.documents.cninfo import CninfoDisclosureProvider
from astock.monitoring.config import load_continuous_monitor_config
from astock.monitoring.news import GdeltNewsLeadProvider
from astock.monitoring.service import ContinuousMonitorService
from astock.research.production import ResearchProductionService
from astock.schemas.documents import (
    DisclosureAnnouncement,
    DisclosureCategory,
    DisclosureExchange,
    DisclosureSearchBatch,
    DisclosureSearchRequest,
    DocumentType,
    DownloadedDocument,
    SourceDocument,
)
from astock.schemas.evidence import SourceSnapshot
from astock.schemas.research_production import (
    CatalystKPIRule,
    CatalystRecordRequest,
    KPIComparison,
    ResearchModule,
)
from astock.settings import ProjectPaths
from tests.unit.test_continuous_monitoring import NOW, PROJECT_ROOT, _repo, _target
from tests.unit.test_phase12_research_production import _service as production_service


class Disclosures:
    def __init__(self, state, objects):
        self.state, self.objects = state, objects
        self.polls = self.downloads = 0
        self.pdf = b"%PDF-original-reviewed-document"
        self.items = [DisclosureAnnouncement(
            announcement_id="ann:1", document_id="doc:1", symbol="600519",
            company_name="example", title="2026年第三季度报告", published_at=NOW,
            adjunct_path="/fixture.pdf", source_url="https://example.invalid/fixture.pdf",
            document_type=DocumentType.QUARTERLY_REPORT,
        )]

    def search(self, request):
        self.polls += 1
        return DisclosureSearchBatch(
            batch_id=f"batch:{self.polls}", provider_id="fixture", request=request,
            announcements=self.items, total_count=len(self.items), total_pages=1,
            raw_snapshot_id=f"poll:{self.polls}", provider_latency_ms=1,
        )

    def search_all(self, request):
        return [self.search(request)]

    def download(self, announcement):
        self.downloads += 1
        raw = self.objects.put_bytes(self.pdf)
        source_id = f"fixture:document:{announcement.announcement_id}"
        snapshot = SourceSnapshot(
            snapshot_id=f"{source_id}:{raw.sha256}", source_id=source_id,
            object_sha256=raw.sha256, fetched_at=NOW, available_to_system_at=NOW,
            source_url=announcement.source_url, mime="application/pdf", byte_size=len(self.pdf),
        )
        self.state.register_snapshot(snapshot)
        return DownloadedDocument(
            snapshot=snapshot,
            document=SourceDocument(
                document_id=announcement.document_id, title=announcement.title,
                publisher="CNINFO", document_type=announcement.document_type,
                company_ids=[announcement.symbol], published_at=announcement.published_at,
                disclosure_id=announcement.announcement_id, source_url=announcement.source_url,
                rights_status="PUBLIC_DISCLOSURE",
            ),
        )


def _monitor(tmp_path):
    repo = _repo(tmp_path)
    target = _target(repo)
    paths = ProjectPaths(
        root=PROJECT_ROOT, runtime=tmp_path, objects=tmp_path / "objects",
        parquet=tmp_path / "parquet", manifests=tmp_path / "manifests",
        state_db=repo.state.path,
    )
    source = Disclosures(repo.state, repo.objects)
    monitor = ContinuousMonitorService(
        paths, repo.state, repo.objects,
        load_continuous_monitor_config(PROJECT_ROOT / "configs/continuous_monitor.yaml"),
        repository=repo, disclosure_provider=cast(CninfoDisclosureProvider, source),
        news_provider=cast(GdeltNewsLeadProvider, SimpleNamespace()),
    )
    prod, _, _ = production_service(tmp_path / "config-only")
    production = ResearchProductionService(repo.state, repo.objects, prod.registry)
    return monitor, target, source, production


def test_repeated_poll_combines_rules_without_repeating_document_task(tmp_path: Path):
    monitor, target, source, production = _monitor(tmp_path)
    production.register_catalyst(CatalystRecordRequest(
        company_id=target.company_id, thesis_id="cash-conversion", catalyst_type="financial",
        expected_from=NOW, expected_to=NOW + timedelta(days=120),
        kpi_rules=[
            CatalystKPIRule(
                kpi_id=name, comparison=KPIComparison.LT, threshold=0,
                rule_version="v1", unit="CNY", period_basis="SINGLE_YEAR",
                threshold_basis="negative annual operating cash flow requires review",
                observation_route="ANNOUNCEMENT",
                announcement_categories=("QUARTERLY_REPORT",),
            )
            for name in ("cash_flow", "profit")
        ],
        affected_modules=[ResearchModule.EVIDENCE, ResearchModule.VALUATION],
    ))
    first = monitor._process_disclosures(target, NOW, False)
    assert first[:2] == (1, 1)
    second = monitor._process_disclosures(target, NOW + timedelta(minutes=1), False)
    assert second[:2] == (0, 0)
    assert len(monitor.repo.list_tasks(pending_only=False)) == 1
    source.pdf = b"%PDF-corrected-same-announcement"
    corrected = monitor._process_disclosures(target, NOW + timedelta(minutes=2), False)
    assert corrected[:2] == (1, 1)
    assert len(monitor.repo.list_tasks(pending_only=False)) == 2


def test_irrelevant_rule_does_not_download_document(tmp_path):
    monitor, target, source, production = _monitor(tmp_path)
    production.register_catalyst(CatalystRecordRequest(
        company_id=target.company_id, thesis_id="litigation", catalyst_type="event",
        expected_from=NOW, expected_to=NOW + timedelta(days=120),
        kpi_rules=[CatalystKPIRule(
            kpi_id="event_confirmed", comparison=KPIComparison.EQ, threshold=1,
            rule_version="v1", unit="BOOLEAN", period_basis="POINT_IN_TIME",
            threshold_basis="a material lawsuit requires review",
            observation_route="ANNOUNCEMENT", announcement_categories=("诉讼",),
        )],
        affected_modules=[ResearchModule.EVIDENCE],
    ))
    monitor._process_disclosures(target, NOW, False)
    assert source.downloads == 0


def test_complete_pagination_precedes_cursor_advance(tmp_path):
    monitor, target, source, _ = _monitor(tmp_path)
    first = source.items[0]
    second = first.model_copy(update={"announcement_id": "ann:2", "document_id": "doc:2"})
    request = DisclosureSearchRequest(
        symbol=target.symbol, exchange=DisclosureExchange.SSE,
        start_date=NOW.date(), end_date=NOW.date(), category=DisclosureCategory.ALL,
    )
    partial = DisclosureSearchBatch(
        batch_id="partial", provider_id="fixture", request=request, announcements=[first],
        total_count=2, total_pages=2, has_more=True, raw_snapshot_id="p1", provider_latency_ms=1,
    )
    terminal = partial.model_copy(update={
        "batch_id": "last", "announcements": [second], "has_more": False,
    })
    source.search = lambda request: partial
    source.search_all = lambda request: [partial, terminal]
    result = monitor._process_disclosures(target, NOW, False)
    assert result[:2] == (2, 2)


def test_observed_catalyst_dispatches_once_to_its_company(tmp_path: Path):
    from astock.schemas.research_production import CatalystMonitorRequest, ThesisKPIObservation

    monitor, target, _, production = _monitor(tmp_path)
    payload = {
        "company_id": target.company_id, "value": True, "unit": "BOOLEAN",
        "period_basis": "POINT_IN_TIME", "period_start": NOW.date().isoformat(),
        "period_end": NOW.date().isoformat(), "available_to_system_at": NOW.isoformat(),
    }
    obj = monitor.objects.put_json(payload)
    source_id = "KPIObservationSource:" + obj.sha256
    monitor.state.register_artifact(
        artifact_id=source_id, artifact_type="KPIObservationSource",
        schema_version="kpi-observation-source-v1", object_hash=obj.sha256, input_hashes=[],
    )
    catalyst = production.register_catalyst(CatalystRecordRequest(
        company_id=target.company_id, thesis_id="documented-event", catalyst_type="event",
        expected_from=NOW, expected_to=NOW + timedelta(days=30),
        kpi_rules=[CatalystKPIRule(
            kpi_id="event_confirmed", comparison=KPIComparison.EQ, threshold=1,
            rule_version="v1", unit="BOOLEAN", period_basis="POINT_IN_TIME",
            threshold_basis="a verified material event needs an incremental review",
            observation_route="STRUCTURED", source_fact_path="value",
        )],
        affected_modules=[ResearchModule.EVIDENCE],
        source_artifact_ids=[source_id], source_object_hashes=[obj.sha256],
    ))
    observation = ThesisKPIObservation(
        kpi_id="event_confirmed", value=1, observed_at=NOW,
        source_artifact_id=source_id, source_object_hash=obj.sha256,
        rule_version="v1", unit="BOOLEAN", period_basis="POINT_IN_TIME",
        period_start=NOW.date(), period_end=NOW.date(),
    )
    first = production.monitor_catalyst(CatalystMonitorRequest(
        catalyst_id=catalyst.catalyst_id, as_of=NOW, observations=[observation],
    ))
    second = production.monitor_catalyst(CatalystMonitorRequest(
        catalyst_id=catalyst.catalyst_id, as_of=NOW + timedelta(minutes=1),
        observations=[observation],
    ))
    assert first.evaluated_status.value == "CONFIRMED"
    assert second.economic_event_id == first.economic_event_id
    assert len(monitor.repo.list_tasks(pending_only=False)) == 1
