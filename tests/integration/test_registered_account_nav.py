"""Frozen account-event and unadjusted-price originals reach the transition risk budget."""
from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from astock.core.hashing import canonical_json_bytes, sha256_bytes
from astock.documents.cninfo import CninfoDisclosureProvider, freeze_disclosure_batch
from astock.external_accounts import ExternalAccountRepository
from astock.investor_orchestration.account_operations import ExternalAccountOperationReceiptService
from astock.investor_orchestration.regime import MarketRegimeService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.market_data.official_actions import OfficialActionReview, verify_official_action_review
from astock.market_data.official_calendar import (
    latest_expected_daily_close,
    load_official_trading_calendar,
)
from astock.market_data.reference import MarketReferenceService
from astock.market_data.reference_storage import ReferenceParquetStore
from astock.portfolio.account_nav import _marked_unit
from astock.portfolio.regime_budget import (
    ShadowRiskBudget,
    derive_registered_shadow_budget,
    register_shadow_budget,
)
from astock.providers.eastmoney_reference import EastMoneyReferenceProvider
from astock.schemas import DisclosureExchange, DisclosureSearchRequest
from astock.schemas.external_accounts import ExternalAccountEventDraft
from astock.schemas.market import Market
from astock.schemas.portfolio import PortfolioAnalysisReport, PortfolioConstructionReport
from tests.unit.test_portfolio_decision import PROJECT_ROOT, _register_model, _transition_fixture
from tests.unit.test_regime_risk_binding import features


def _daily_mark(service, root, close, *, symbol="600000", price="10.00", capture_delay=1):
    fixtures = root / f"reference-fixtures-{symbol}-{capture_delay}"
    shutil.copytree(PROJECT_ROOT / "tests/fixtures/reference", fixtures)
    path = fixtures / "baostock/market_daily_unadjusted.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    row = envelope["rows"][-1]
    row[:7] = [str(close.date()), f"sh.{symbol}", "16.00", "16.00", "10.00", price, "12.00"]
    envelope.update(rows=[row], row_contexts=[{}], request_started_at=close.isoformat(),
                    request_finished_at=(close + timedelta(microseconds=capture_delay)).isoformat())
    path.write_text(json.dumps(envelope), encoding="utf-8")
    reference = MarketReferenceService(
        service.state, service.objects, ReferenceParquetStore(root / "data/parquet"), fixtures,
    )
    published = reference.sync_daily(symbol, Market.XSHG, close.date(), close.date())
    assert published.status.value == "COMPLETE"
    assert published.release_id and published.manifest_object_hash
    return published.release_id, published.manifest_object_hash


def _case(tmp_path: Path, *, external_minutes: int = 0, extra: str = "", prepare_history=None):
    service, request = _transition_fixture(tmp_path)
    store = InvestorOrchestrationStore(service.state.path)
    store.initialize()
    now = datetime.now(UTC)
    calendar = load_official_trading_calendar(
        PROJECT_ROOT / "configs/official_trading_calendar.yaml",
    )
    close = latest_expected_daily_close(calendar, Market.XSHG, now)
    assert close is not None
    first_close = close
    current_symbol = "600000"
    if prepare_history is not None:
        prior = latest_expected_daily_close(calendar, Market.XSHG, close - timedelta(minutes=1))
        assert prior
        first_close = prior
        current_symbol = "600001"
        prepare_history(service, first_close, close)
    release_id, price_hash = _daily_mark(service, tmp_path, close, symbol=current_symbol)
    repo = ExternalAccountRepository(service.state, service.objects)
    account_id = "test-actual-nav"
    repo.create_account(account_id=account_id, display_name="Test account",
                        created_at=first_close - timedelta(days=5))
    events: list[dict[str, Any]] = []
    if extra == "redeemed":
        events.extend([
            {"minutes": -240, "event_type": "CASH_DEPOSIT", "amount_cny": 4000},
            {"minutes": -230, "event_type": "CASH_WITHDRAWAL", "amount_cny": 4000},
        ])
    events.extend([
        {"minutes": -180, "event_type": "CASH_DEPOSIT", "amount_cny": 20000},
        {"minutes": -120, "event_type": "TRADE", "market": "XSHG", "symbol": "600000",
         "side": "BUY", "quantity": 1000, "price_cny": 16, "trade_fee_cny": 0,
         "sellable_quantity_after": 0},
        {"minutes": external_minutes, "event_type": "CASH_DEPOSIT", "amount_cny": 10000},
    ])
    if extra == "withdrawal":
        events[-1].update(event_type="CASH_WITHDRAWAL", amount_cny=3500)
    if extra in {"chained", "overnight"}:
        events[1:1] = [
            {"minutes": -170, "event_type": "CASH_DEPOSIT", "amount_cny": 10000},
            {"minutes": -160, "event_type": "CASH_WITHDRAWAL", "amount_cny": 10000},
        ]
        events.append({"minutes": 0, "sequence_no": 1,
                       "event_type": "CASH_WITHDRAWAL", "amount_cny": 3000})
    if extra == "overnight":
        events.extend([
            {"day": close, "minutes": -90, "event_type": "TRADE", "market": "XSHG",
             "symbol": "600000", "side": "SELL", "quantity": 1000, "price_cny": 13,
             "trade_fee_cny": 0, "sellable_quantity_after": 0},
            {"day": close, "minutes": -60, "event_type": "TRADE", "market": "XSHG",
             "symbol": current_symbol, "side": "BUY", "quantity": 100, "price_cny": 10,
             "trade_fee_cny": 0, "sellable_quantity_after": 0},
        ])
    drafts = []
    for index, fields in enumerate(events):
        instant = fields.pop("day", first_close) + timedelta(minutes=fields.pop("minutes"))
        draft = ExternalAccountEventDraft.model_validate({
            "sequence_no": 0, **fields, "account_id": account_id, "occurred_at": instant,
            "available_to_system_at": instant, "idempotency_key": str(index),
            "created_at": instant,
        })
        drafts.append(draft)
    repo.append_drafts(drafts)
    facts = repo.list_events(account_id)
    receipt_service = ExternalAccountOperationReceiptService(store, service.objects)
    frozen_facts = facts[:-1] if extra == "missing_original" else facts
    _, receipt = receipt_service.freeze(request_id="unit-nav", as_of=now, status="RECORDED",
                                        events=frozen_facts)
    nav = {"withdrawal": 10500, "chained": 21000}.get(extra, 24000)
    current, _ = service._load_model(
        request.current_analysis_artifact_id, "PortfolioAnalysisReport", PortfolioAnalysisReport,
    )
    held = next(asset for asset in current.assets if asset.company_id == current_symbol)
    current_risk = 1000 if extra == "overnight" else 10000
    asset = held.model_copy(update={
        "daily_release_id": release_id, "daily_release_object_hash": price_hash,
        "weight": current_risk / nav,
    })
    current = current.model_copy(update={
        "report_id": "unit-nav-account", "as_of": now, "data_cutoff_at": now,
        "assets": [asset],
        "source_object_hashes": sorted({*current.source_object_hashes, price_hash}),
    })
    report_id = f"PortfolioAnalysisReport:{current.report_id}"
    _register_model(service.state, service.objects, report_id, "PortfolioAnalysisReport", current)
    construction, _ = service._load_model(
        request.target_construction_artifact_id, "PortfolioConstructionReport",
        PortfolioConstructionReport,
    )
    construction = construction.model_copy(update={
        "report_id": "unit-nav-target", "as_of": now, "data_cutoff_at": now,
        "proposals": [p.model_copy(update={"weights": {"600000": .2, "600001": .2},
                                           "cash_weight": .6, "max_single_weight": .2})
                      for p in construction.proposals],
    })
    construction_id = f"PortfolioConstructionReport:{construction.report_id}"
    _register_model(service.state, service.objects, construction_id, "PortfolioConstructionReport",
                    construction)
    intent = request.intent.model_copy(update={"as_of": now, "max_single_position": .60,
                                                "max_total_exposure": .80})
    rules: Any = service.portfolio.committee_rules
    rules.max_single_position = Decimal(".60")
    quantities = {"600000": 0, "600001": 100} if extra == "overnight" else (
        {"600000": 1000, "600001": 0}
    )
    request = request.model_copy(update={
        "intent": intent, "implementation_account_id": account_id, "implementation_lane": "ACTUAL",
        "portfolio_nav_fen": nav * 100, "current_quantities": quantities,
        "current_analysis_artifact_id": report_id,
        "target_construction_artifact_id": construction_id,
    })
    original_id, _ = service._freeze("PortfolioTransitionRequest", request.schema_version,
                                     request.model_dump(mode="json"))
    regime = MarketRegimeService(store, PROJECT_ROOT / "configs/market_regime_v2.yaml")
    overlay = regime.overlay(regime.infer(features()), intent)
    key, sha = register_shadow_budget(
        service.state, service.objects, decision_input_id=original_id,
        overlay_id=overlay.overlay_id,
        decision_at=datetime.now(UTC), project_root=PROJECT_ROOT,
    )
    budget = ShadowRiskBudget.model_validate_json(service.objects.get_bytes(sha))
    budgeted = request.model_copy(update={"shadow_budget_artifact_id": key,
                                           "shadow_budget_object_hash": sha})
    return service, budgeted, budget, receipt, price_hash, close


@pytest.mark.parametrize("extra", ["", "withdrawal", "redeemed"])
def test_registered_account_unit_nav_neutralizes_external_cash_at_the_mark(tmp_path, extra):
    service, request, budget, receipt, price_hash, close = _case(tmp_path, extra=extra)
    basis = budget.account_drawdown
    assert basis is not None and basis.basis == "VERIFIED_D1_UNIT_NAV"
    assert basis.last_session == close.date() and basis.episode_start == close - timedelta(hours=3)
    assert (basis.peak_unit_nav, basis.unit_nav) == (Decimal(1), Decimal(".70"))
    assert budget.hard_cap_weight == Decimal(".25")
    assert request.shadow_budget_artifact_id is not None
    row = service.state.artifact_record(request.shadow_budget_artifact_id)
    assert row
    assert {price_hash, *receipt.artifact_object_hashes.values()} <= set(row["input_hashes"])
    result = service.transition(request)
    assert result.target.weights == pytest.approx({"600000": .125, "600001": .125})
    assert request.shadow_budget_artifact_id in result.source_artifact_ids
    assert not result.paper_ledger_write_allowed


def test_repeated_flows_preserve_the_unit_and_the_next_price_change(tmp_path):
    _, _, budget, _, _, _ = _case(tmp_path, extra="chained")
    basis = budget.account_drawdown
    assert basis and basis.basis == "VERIFIED_D1_UNIT_NAV"
    # Two cash-only movements before the fill, followed by the observed 16 -> 10
    # change and two ordered movements at the same exact 10 CNY closing mark.
    assert budget.frozen_nav == Decimal(21000)
    assert (basis.peak_unit_nav, basis.unit_nav) == (Decimal(1), Decimal(".70"))
    assert basis.unit_nav is not None
    # Revalue the resulting 1,000 shares at a hypothetical later 13 CNY.
    later_nav = budget.frozen_nav + 1000 * (Decimal(13) - Decimal(10))
    assert _marked_unit(basis.unit_nav, budget.frozen_nav, later_nav) == Decimal(".8")


@pytest.mark.parametrize(("offset", "extra", "reason"), [
    (-5, "", "EXTERNAL_FLOW_REQUIRES_SAME_TIME_MARK"),
    (0, "missing_original", "EVENT_ORIGINAL_UNAVAILABLE"),
    (-120, "", "SIMULTANEOUS_EVENT_ORDER_UNVERIFIED"),
])
def test_incomplete_performance_evidence_keeps_base_limits(tmp_path, offset, extra, reason):
    service, request, budget, _, _, _ = _case(tmp_path, external_minutes=offset, extra=extra)
    basis = budget.account_drawdown
    assert basis and basis.basis == reason and basis.unit_nav is None
    assert budget.hard_cap_weight == Decimal(".8")
    assert budget.available_cash == Decimal(14000)
    assert service.transition(request).target.weights == pytest.approx({"600000": .2, "600001": .2})


def test_transition_rejects_removed_registered_unit_nav_original(tmp_path):
    service, request, _, receipt, _, _ = _case(tmp_path)
    key = request.shadow_budget_artifact_id
    assert key is not None
    record = service.state.artifact_record(key)
    assert record
    retained = sorted(set(record["input_hashes"]) - set(receipt.artifact_object_hashes.values()))
    with service.state.transaction() as connection:
        connection.execute("UPDATE artifact_registry SET input_hashes_json=? WHERE artifact_id=?",
                           (json.dumps(retained), key))
    with pytest.raises(ValueError, match="registered evidence"):
        service.transition(request)


def test_archived_v1_budget_replays_only_its_original_inputs_and_bytes(tmp_path):
    service, request, current, _, _, _ = _case(tmp_path)
    assert current.decision_input_id and current.decision_at
    legacy, original_inputs = derive_registered_shadow_budget(
        service.state, service.objects, decision_input_id=current.decision_input_id,
        overlay_id=current.source_id, decision_at=current.decision_at, project_root=PROJECT_ROOT,
        account_budget_version="shadow-risk-budget-v1",
    )
    payload = legacy.model_dump(mode="json")
    assert "account_drawdown" not in payload
    assert payload["version"] == "shadow-risk-budget-v1" and legacy.hard_cap_weight == Decimal(".8")
    raw = canonical_json_bytes(payload)
    digest = service.objects.put_bytes(raw).sha256
    decoded = ShadowRiskBudget.model_validate_json(raw)
    assert digest == sha256_bytes(canonical_json_bytes(decoded.model_dump(mode="json")))
    key = f"ShadowRiskBudget:{digest}"
    service.state.register_artifact(
        artifact_id=key, artifact_type="ShadowRiskBudget", schema_version=legacy.version,
        object_hash=digest, input_hashes=sorted(set(original_inputs)),
    )
    assert len(original_inputs) == 2
    archived = request.model_copy(update={"shadow_budget_artifact_id": key,
                                           "shadow_budget_object_hash": digest})
    assert service.transition(archived).target.weights == pytest.approx(
        {"600000": .2, "600001": .2},
    )
    assert service.objects.get_bytes(digest) == raw
    with pytest.raises(ValidationError, match="budget version"):
        ShadowRiskBudget.model_validate({**payload, "version": "shadow-risk-budget-v2"})


def _action_review_inputs(service, root, first_close, last_close):
    symbol = "600000"
    start, end = first_close.date(), last_close.date()

    def index_page(request):
        if "topSearch" in request.url.path:
            return httpx.Response(200, json=[{"code": symbol, "orgId": "recorded-issuer"}])
        return httpx.Response(200, json={
            "totalAnnouncement": 1, "totalpages": 1, "hasMore": False, "announcements": [{
                "announcementId": "operating", "announcementTitle": "经营情况",
                "announcementTime": int(first_close.timestamp()) * 1000,
                "secCode": symbol, "secName": "测试", "orgId": "recorded-issuer",
                "adjunctUrl": f"finalpage/{start}/operating.PDF",
            }],
        })

    with httpx.Client(transport=httpx.MockTransport(index_page)) as client:
        provider = CninfoDisclosureProvider(service.objects, service.state, client=client)
        index, = provider.search_all(DisclosureSearchRequest(
            symbol=symbol, exchange=DisclosureExchange.SSE, start_date=start, end_date=end,
        ))
    secondary = EastMoneyReferenceProvider(service.objects, service.state, root)
    url = httpx.URL("https://datacenter-web.eastmoney.com/api/data/v1/get", params={
        "reportName": "RPT_SHAREBONUS_DET", "filter": f'(SECURITY_CODE="{symbol}")',
        "pageNumber": "1", "pageSize": "20",
    })
    chronology = secondary._persist_stable_response(httpx.Response(
        200, request=httpx.Request("GET", url),
        json={"success": True, "result": {"pages": 1, "count": 0, "data": []}},
    ))
    return OfficialActionReview(
        symbol=symbol, market=Market.XSHG, start=start, end=end,
        query_artifact_ids=[freeze_disclosure_batch(service.state, service.objects, index)],
        reviewed_announcement_ids=["operating"], supporting_snapshot_ids=[chronology.snapshot_id],
        disposition="Operating update. No action in the reviewed sessions.", actions=[],
    )


def test_late_publications_do_not_replace_frozen_overnight_account_evidence(tmp_path):
    prepared = {}

    def prepare(service, first_close, last_close):
        # Both original action reviews are observable before the decision. Only R1 is
        # published as a canonical release then. R2 will be published after the decision.
        price_r1, _ = _daily_mark(service, tmp_path, first_close)
        review = _action_review_inputs(service, tmp_path, first_close, last_close)
        reference = MarketReferenceService(
            service.state, service.objects, ReferenceParquetStore(tmp_path / "data/parquet"),
            PROJECT_ROOT / "tests/fixtures/reference",
        )
        action_r1 = reference.sync_corporate_actions(
            review.symbol, review.market, review.start, review.end, official_review=review,
        )
        assert action_r1.status.value == "COMPLETE" and action_r1.coverage.record_count == 0
        revised = review.model_copy(update={"disposition": "Second review confirmed zero actions."})
        _, _, revisited = verify_official_action_review(
            service.state, service.objects, revised, revised.symbol, revised.market,
            revised.start, revised.end,
        )
        prepared.update(first=first_close, reference=reference, review=revised,
                        price_r1=price_r1, action_r1=action_r1.release_id, revisited=revisited)

    service, request, budget, _, _, _ = _case(tmp_path, extra="overnight", prepare_history=prepare)
    assert budget.decision_at and budget.decision_input_id and request.shadow_budget_artifact_id
    assert budget.account_drawdown and budget.account_drawdown.unit_nav == Decimal(".8")
    assert budget.account_drawdown.peak_unit_nav == 1
    assert budget.hard_cap_weight == Decimal(".625")
    initial = service.transition(request)
    stored = service.state.artifact_record(request.shadow_budget_artifact_id)
    assert stored is not None
    before = tuple(stored["input_hashes"])
    old_bytes = service.objects.get_bytes(stored["object_hash"])

    price_r2, _ = _daily_mark(
        service, tmp_path, prepared["first"], price="11.00", capture_delay=5000,
    )
    revised = prepared["review"]
    action_r2 = prepared["reference"].sync_corporate_actions(
        revised.symbol, revised.market, revised.start, revised.end, official_review=revised,
    )
    assert action_r2.release_id
    assert prepared["revisited"].available_to_system_at <= budget.decision_at
    for first_id, late_id in ((prepared["price_r1"], price_r2),
                              (prepared["action_r1"], action_r2.release_id)):
        original = service.state.artifact_record(f"market-reference:{first_id}")
        late = service.state.artifact_record(f"market-reference:{late_id}")
        assert original and late
        assert original["object_hash"] in before and late["object_hash"] not in before
        assert datetime.fromisoformat(late["created_at"]) > budget.decision_at
        first_manifest = json.loads(service.objects.get_bytes(original["object_hash"]))
        late_manifest = json.loads(service.objects.get_bytes(late["object_hash"]))
        assert (datetime.fromisoformat(first_manifest["available_to_system_at"])
                < datetime.fromisoformat(late_manifest["available_to_system_at"])
                <= budget.decision_at)

    reproduced, hashes = derive_registered_shadow_budget(
        service.state, service.objects, decision_input_id=budget.decision_input_id,
        overlay_id=budget.source_id, decision_at=budget.decision_at, project_root=PROJECT_ROOT,
    )
    assert reproduced == budget and sorted(set(hashes)) == list(before)
    assert canonical_json_bytes(reproduced.model_dump(mode="json")) == old_bytes
    assert service.transition(request) == initial
