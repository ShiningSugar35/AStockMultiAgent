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
    source.items = [source.items[0].model_copy(update={
        "announcement_id": "ann:mirror", "document_id": "doc:mirror",
        "source_url": "https://example.invalid/alias.pdf",
    })]
    assert monitor._process_disclosures(target, NOW + timedelta(seconds=90), False)[:2] == (0, 0)
    task = monitor.repo.claim_next_task(owner_id="extractor", at=NOW)
    assert task is not None
    assert monitor.repo.finish_task(task["task_id"], owner_id="extractor", succeeded=False, at=NOW)
    assert monitor.repo.claim_next_task(owner_id="other", at=NOW) is None
    retry_at = NOW + timedelta(seconds=monitor.config.retry_backoff_seconds[0])
    retry = monitor.repo.claim_next_task(owner_id="extractor", at=retry_at)
    assert retry is not None and retry["task_id"] == task["task_id"] and retry["attempts"] == 2
    assert monitor.repo.finish_task(
        task["task_id"], owner_id="extractor", succeeded=True, at=retry_at,
    )
    source.pdf = b"%PDF-corrected-same-announcement"
    corrected = monitor._process_disclosures(target, NOW + timedelta(minutes=2), False)
    assert corrected[:2] == (1, 1)
    assert len(monitor.repo.list_tasks(pending_only=False)) == 2


def test_versioned_window_waits_for_evidence_then_dispatches_expiry_once(tmp_path):
    from astock.schemas.research_production import CatalystMonitorRequest
    from tests.unit.test_thesis_monitor_review_regressions import _rule

    monitor, target, _, production = _monitor(tmp_path)
    deadline = NOW + timedelta(days=2)
    record = production.register_catalyst(CatalystRecordRequest(
        company_id=target.company_id, thesis_id="margin", catalyst_type="risk",
        expected_from=NOW, expected_to=deadline, kpi_rules=[_rule()],
        affected_modules=[ResearchModule.FORECAST],
    ))
    assert monitor._process_catalysts(target, NOW, False)[:2] == (0, 0)
    assert monitor._process_catalysts(target, deadline, False)[:2] == (1, 1)
    assert monitor._process_catalysts(target, deadline + timedelta(days=1), False)[:2] == (0, 0)
    report = production.monitor_catalyst(CatalystMonitorRequest(
        catalyst_id=record.catalyst_id, as_of=deadline,
    ))
    assert report.review_status == "EXPIRED_NEEDS_REVIEW"
    assert report.observation_status["gross_margin"] == "NOT_DISCLOSED"
    assert report.economic_event_id is None


def test_scope_retires_only_a_confirmed_closed_episode(tmp_path, monkeypatch):
    from astock.schemas.research_production import CatalystPositionScope
    from tests.unit.test_thesis_monitor_review_regressions import _rule

    monitor, target, _, production = _monitor(tmp_path)
    request = CatalystRecordRequest(
        company_id=target.company_id, thesis_id="margin", catalyst_type="risk",
        expected_from=NOW, expected_to=NOW, kpi_rules=[_rule()],
        affected_modules=[ResearchModule.FORECAST],
    )
    shared = production.register_catalyst(request)
    scoped = []
    for account in ("first", "second"):
        scope = CatalystPositionScope(account_lane="ACTUAL", account_id=account,
                                     market=target.market, episode_id="a" * 64)
        bound = request.model_copy(update={"position_scope": scope})
        scoped.append(production.register_catalyst(bound))
    histories = {}
    monkeypatch.setattr("astock.investor_orchestration.position_trade_history.position_trade_history",
                        lambda *args, **kwargs: histories)
    def active():
        return {record.catalyst_id for record in monitor._active_catalysts(target, NOW)}
    all_ids = {shared.catalyst_id, *(record.catalyst_id for record in scoped)}
    assert active() == all_ids
    key = f"ACTUAL:first:{target.market.value}:{target.company_id}"
    histories[key] = {"complete": True, "active": {"quantity": 50}, "closed": []}
    assert active() == all_ids
    histories[key] = {"complete": False, "closed": [{"episode_id": "a" * 64}]}
    assert active() == all_ids
    histories[key]["complete"] = True
    assert active() == {shared.catalyst_id, scoped[1].catalyst_id}


def test_sealed_recommendation_records_each_risk_disposition(tmp_path, monkeypatch):
    import json

    from astock.investor_orchestration.full_research import FullResearchRecommendationService
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.schemas.market import Market
    from tests.unit import test_full_research_recommendation as fixtures
    from tests.unit.test_thesis_monitor_review_regressions import _rule

    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    assert service.objects is not None and service.state is not None
    obj = service.objects.put_json({"company_id": "600001", "basis": "reported margin"})
    service.state.register_artifact(
        artifact_id="issuer-basis", artifact_type="FinancialMetric", schema_version="v1",
        object_hash=obj.sha256, input_hashes=[],
    )
    original_sources = fixtures._sources
    original_narrative = fixtures._narrative

    def sources(*args, **kwargs):
        items = list(original_sources(*args, **kwargs))
        items[1] = items[1].model_copy(update={
            "artifact_id": "issuer-basis", "object_hash": obj.sha256,
        })
        return tuple(items)

    def narrative(code):
        draft = original_narrative(code)
        condition = CatalystRecordRequest(
            company_id="600001", thesis_id="demand", catalyst_type="risk",
            expected_from=fixtures.NOW, expected_to=fixtures.NOW + timedelta(days=30),
            kpi_rules=[_rule()], affected_modules=[ResearchModule.FORECAST],
            issue_refs=(draft.primary_risks[0],),
            source_artifact_ids=["issuer-basis"], source_object_hashes=[obj.sha256],
        )
        return draft.model_copy(update={
            "thesis_catalysts": (condition,),
            "monitor_not_applicable_reasons": {
                draft.primary_risks[1]: "估值复核由已登记的季度估值研究覆盖",
            },
        })

    monkeypatch.setattr(fixtures, "_sources", sources)
    monkeypatch.setattr(fixtures, "_narrative", narrative)
    receipt = fixtures._build_receipt(
        service, fixtures._request("本金10万，请推荐一只股票", request_id="monitor-coverage"),
        seed_markets={"600001": Market.XSHG},
    )
    artifact = service.state.artifact_record("ThesisMonitorCoverage:" + receipt.receipt_hash)
    assert artifact is not None
    report = json.loads(service.objects.get_bytes(artifact["object_hash"]))
    assert [row["status"] for row in report["issues"][:3]] == [
        "MONITORED", "NOT_APPLICABLE", "NEEDS_REVIEW",
    ]
    assert receipt.challengers[0].valuation_fully_priced_risk in {
        row["issue"] for row in report["issues"] if row["status"] == "NEEDS_REVIEW"
    }
    assert len(report["issues"][0]["catalyst_ids"]) == 1
    assert service.monitor_coverage(receipt.receipt_id) == report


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
    other_rule = catalyst.kpi_rules[0].model_copy(update={"kpi_id": "missing_confirmation"})
    independent = production.register_catalyst(CatalystRecordRequest(
        company_id=target.company_id, thesis_id="parallel-risks", catalyst_type="risk",
        expected_from=NOW, expected_to=NOW + timedelta(days=30),
        kpi_rules=[*catalyst.kpi_rules, other_rule], affected_modules=[ResearchModule.EVIDENCE],
    ))
    partial = production.monitor_catalyst(CatalystMonitorRequest(
        catalyst_id=independent.catalyst_id, as_of=NOW, observations=[observation],
    ))
    assert partial.economic_event_id and partial.rerun_modules
    assert partial.missing_kpi_ids == ["missing_confirmation"]
    first = production.monitor_catalyst(CatalystMonitorRequest(
        catalyst_id=catalyst.catalyst_id, as_of=NOW, observations=[observation],
    ))
    second = production.monitor_catalyst(CatalystMonitorRequest(
        catalyst_id=catalyst.catalyst_id, as_of=NOW + timedelta(minutes=1),
        observations=[observation],
    ))
    assert first.evaluated_status.value == "CONFIRMED"
    assert second.economic_event_id == first.economic_event_id
    assert len(monitor.repo.list_tasks(pending_only=False)) == 2
