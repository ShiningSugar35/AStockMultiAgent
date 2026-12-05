"""Recorded holding lifecycle through canonical account, sealed research and active document."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.external_accounts import ExternalAccountRepository
from astock.investor_orchestration.canonical_state import CanonicalStateProjectionReader
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.models import PortfolioLane, SubjectEventKind
from astock.investor_orchestration.position_documents import PositionDocumentProjector
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.subjects import ResearchSubjectRegistryService
from astock.schemas.external_accounts import ExternalAccountEventType
from tests.unit.test_external_accounts import _buy
from tests.unit.test_full_research_recommendation import NOW, _build_receipt, _request
from tests.unit.test_position_document_safety import receipt


def test_external_buy_cold_research_twelve_quiet_checks_and_close(tmp_path: Path) -> None:
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    state = StateStore(store.path)
    accounts = ExternalAccountRepository(state, ObjectStore(tmp_path / "objects" / "sha256"))
    account = "projection-test"
    entry = NOW - timedelta(days=2)
    accounts.create_account(account_id=account, display_name="样例账户", created_at=entry)
    first = _buy(account, "initial-buy", quantity=500, price="10", occurred_at=entry)
    first = first.model_copy(update={"symbol": "600001"})
    accounts.append_drafts([first, _buy(account, "other-buy", occurred_at=entry)])
    projector = PositionDocumentProjector(tmp_path, ResearchSubjectRegistryService(store))
    reader = CanonicalStateProjectionReader(store)

    def snapshot(at: datetime):
        template = receipt(at=at, revision="portfolio-context-rev-1")
        lane = reader.lane_snapshot(
            PortfolioLane.ACTUAL, reader.revision_vector()["actual"],
            health_ok=True, health_reason=None, as_of=at,
        )
        context = template.context.model_copy(update={"actual": lane})
        return template.model_copy(update={"context": context})

    def refresh(at: datetime) -> None:
        assert not projector.update(snapshot(at)).get("deferred")

    def item():
        data = json.loads((projector.root / ".projection.json").read_text(encoding="utf-8"))
        return data["active"][f"ACTUAL:{account}:XSHG:600001"]

    initial = snapshot(entry)
    stale_lane = initial.context.actual.model_copy(update={"source_revision": "stale"})
    stale = initial.model_copy(update={"context": initial.context.model_copy(
        update={"actual": stale_lane}
    )})
    assert projector.update(stale)["reason"] == "ACCOUNT_HISTORY_NOT_CURRENT"
    assert not (projector.root / ".projection.json").exists()
    refresh(entry)
    assert not item().get("research_baseline")
    req = _request("已买500股，请跟踪这只持仓是否该减仓").model_copy(update={"account_id": account})
    store.save_preflight(snapshot(NOW).model_copy(update={"request_id": req.request_id}))
    full = _build_receipt(
        FullResearchRecommendationService(store), req,
        holding_action="TRIM", all_ineligible=True,
    )
    assert not full.portfolio.positions
    refresh(NOW)
    assert not item().get("research_baseline"), "A later seal must not be visible at trade time"
    at = datetime.now(UTC) + timedelta(seconds=1)
    refresh(at)
    original = item()
    assert original["entry_quantity"] == 500 and original["entry_trade_price"] == "10"
    assert original["entry_trade_time"] == entry.isoformat()
    baseline = original["research_baseline"]
    assert original["baseline_kind"] == "FIRST_ASSESSMENT"
    assert baseline["receipt_id"] == full.receipt_id
    assert datetime.fromisoformat(baseline["knowledge_as_of"]) > entry
    assert baseline["triggers"] and not original["entry_snapshot"].get("formal_research")
    document = projector.root / "当前持仓.md"
    before = document.read_bytes()
    for minute in range(1, 13):
        refresh(at + timedelta(minutes=minute))
    assert document.read_bytes() == before
    assert not item()["conclusion_changes"]
    document.write_text("伪造的持仓数量：99999股", encoding="utf-8")
    refresh(at + timedelta(minutes=13))
    assert document.read_bytes() == before
    assert len(accounts.list_events(account)) == 2
    sold_at = at + timedelta(minutes=14)
    sale = first.model_copy(update={
        "event_type": ExternalAccountEventType.TRADE, "side": "SELL",
        "occurred_at": sold_at, "available_to_system_at": sold_at, "idempotency_key": "exit",
    })
    accounts.append_drafts([sale])
    refresh(sold_at)
    text = document.read_text(encoding="utf-8")
    assert "600001" not in text and "600519" in text
    assert len(accounts.list_events(account)) == 3
    assert accounts.projection(account, as_of=sold_at).positions[0].symbol == "600519"


def test_first_sealed_assessment_rejects_foreign_accounts_and_misbound_subjects(
    tmp_path: Path, monkeypatch,
):
    from astock.investor_orchestration import scheduled_technicals

    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    service = FullResearchRecommendationService(store)
    objects = ObjectStore(tmp_path / "objects" / "sha256")
    accounts = ExternalAccountRepository(StateStore(store.path), objects)
    registry = ResearchSubjectRegistryService(store)
    entry = NOW - timedelta(days=2)
    security = "XSHG:600001"
    for owner, bought_at in (("alpha", entry), ("bravo", entry + timedelta(hours=1))):
        accounts.create_account(account_id=owner, display_name=owner, created_at=entry)
        accounts.append_drafts([
            _buy(owner, f"buy-{owner}", occurred_at=bought_at).model_copy(
                update={"symbol": "600001"}
            )
        ])
    reader = CanonicalStateProjectionReader(store)
    lane = reader.lane_snapshot(
        PortfolioLane.ACTUAL, reader.revision_vector()["actual"],
        health_ok=True, health_reason=None, as_of=NOW,
    )
    template = receipt(at=NOW, revision="portfolio-context-rev-1")
    context = template.context.model_copy(update={"actual": lane})

    def seal(owner, action):
        req = _request("我持有这只股票，现在是否减仓？", request_id=f"analyze-{owner}").model_copy(
            update={"account_id": owner}
        )
        store.save_preflight(template.model_copy(update={
            "context": context, "request_id": req.request_id,
            "receipt_id": f"preflight-{owner}", "receipt_hash": f"preflight-hash-{owner}",
        }))
        return _build_receipt(service, req, all_ineligible=True, holding_action=action)

    other = seal("bravo", "EXIT")
    own = seal("alpha", "HOLD")
    when = datetime.now(UTC) + timedelta(seconds=1)
    for n in range(36):
        registry.append(
            instrument_id=security, event_type=SubjectEventKind.RESEARCHED,
            request_id=f"foreign-request-{n}", artifact_id=other.receipt_id, available_at=when,
        )
    # The index may point at a genuine object under a different ID; it grants no authority.
    state = StateStore(store.path)
    original = state.artifact_record(other.receipt_id)
    assert original
    state.register_artifact(
        artifact_id="wrong-id", artifact_type="RecommendationResearchReceipt",
        schema_version=other.schema_version, object_hash=original["object_hash"], input_hashes=[],
    )
    registry.append(
        instrument_id=security, event_type=SubjectEventKind.RESEARCHED, request_id=own.request_id,
        artifact_id="wrong-id", available_at=when,
    )
    lookup = scheduled_technicals.latest_holding_technicals
    scopes = []

    def capture(store, *, as_of, holdings):
        scopes.append(holdings)
        return lookup(store, as_of=as_of, holdings=holdings)

    monkeypatch.setattr(scheduled_technicals, "latest_holding_technicals", capture)
    projector = PositionDocumentProjector(tmp_path, registry)
    result = projector.update(template.model_copy(update={"context": context, "as_of": when}))
    assert not result.get("deferred")
    assert scopes == [{("ACTUAL_HOLDING", security): entry}]
    rows = json.loads((projector.root / ".projection.json").read_text(encoding="utf-8"))["active"]
    for owner, expected in (("alpha", own), ("bravo", other)):
        item = rows[f"ACTUAL:{owner}:{security}"]
        assert item["research_baseline"]["receipt_id"] == expected.receipt_id
        assert item["current_research"]["receipt_id"] == expected.receipt_id


def test_holding_review_resolves_only_its_frozen_monitoring_plan(tmp_path: Path, state):
    from tests.integration.test_position_lifecycle import _PRIVATE_RULE, _review, _service_and_plan

    service, plan, _ = _service_and_plan(tmp_path, state)
    assert plan.plan_id and plan.as_of
    cutoff = plan.as_of + timedelta(days=1)
    review = service.review(_review(plan.plan_id, plan.as_of, cutoff)).review
    assert review.review_id
    digest = service.repository.review_object_hash(review.review_id)
    store = InvestorOrchestrationStore(state.path)
    source = {"position_id": plan.position_id, "holding_review_hash": digest}
    bound = dict(source)
    attach = PositionDocumentProjector._attach_plan
    attach(bound, "XSHE:000001", store, service.object_store, cutoff)
    assert bound["monitoring_plan_id"] == plan.plan_id and _PRIVATE_RULE in bound["triggers"]
    for patch, security, as_of in (
        ({"position_id": "another-owner"}, "XSHE:000001", cutoff),
        ({"holding_review_hash": "absent"}, "XSHE:000001", cutoff),
        ({}, "XSHG:600001", cutoff),
        ({}, "XSHE:000001", plan.as_of - timedelta(seconds=1)),
    ):
        unbound = {**source, **patch}
        attach(unbound, security, store, service.object_store, as_of)
        assert "triggers" not in unbound and "monitoring_plan_id" not in unbound
