from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents.cninfo import CninfoDisclosureProvider, freeze_disclosure_batch
from astock.market_data.official_actions import (
    OfficialActionReview,
    ReviewedAction,
    _terms_supported,
)
from astock.market_data.reference import MarketReferenceService
from astock.market_data.reference_storage import ReferenceParquetStore
from astock.paper_trading.operation import MarketReferencePaperVerifier
from astock.schemas import DisclosureExchange, DisclosureSearchRequest, Market, ReferenceDatasetKind

ROOT = Path(__file__).resolve().parents[2]
START = date(2026, 8, 3)
END = date(2026, 11, 30)


def test_registered_zero_action_window_requires_identity_all_pages_and_review(
    tmp_path: Path,
) -> None:
    state = StateStore(tmp_path / "state.sqlite", ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "objects")
    symbol = "920599"
    org = "issuer-identity"

    def reply(request: httpx.Request) -> httpx.Response:
        if "topSearch" in request.url.path:
            return httpx.Response(200, json=[{"code": symbol, "orgId": org}])
        # A populated official index can legitimately contain zero shareholder actions.
        return httpx.Response(
            200,
            json={
                "totalAnnouncement": 1,
                "totalpages": 1,
                "hasMore": False,
                "announcements": [
                    {
                        "announcementId": "ordinary",
                        "announcementTitle": "经营情况",
                        "announcementTime": 1793404800000,
                        "secName": "股份",
                        "secCode": symbol,
                        "orgId": org,
                        "adjunctUrl": "finalpage/2026-10-31/ordinary.PDF",
                    }
                ],
            },
        )

    provider = CninfoDisclosureProvider(
        objects,
        state,
        client=httpx.Client(transport=httpx.MockTransport(reply)),
    )
    pages = provider.search_all(
        DisclosureSearchRequest(
            symbol=symbol,
            exchange=DisclosureExchange.BSE,
            start_date=START,
            end_date=END,
        )
    )
    review = OfficialActionReview(
        symbol=symbol,
        market=Market.BJSE,
        start=START,
        end=END,
        query_artifact_ids=[freeze_disclosure_batch(state, objects, pages[0])],
        reviewed_announcement_ids=["ordinary"],
        disposition="Only an operating update.",
        actions=[],
    )
    service = MarketReferenceService(
        state,
        objects,
        ReferenceParquetStore(tmp_path / "parquet"),
        ROOT / "tests/fixtures/reference",
    )

    def sync(proposal: OfficialActionReview):
        return service.sync_corporate_actions(
            symbol, Market.BJSE, START, END, official_review=proposal
        )

    with pytest.raises(ValueError, match="not all been reviewed"):
        sync(review.model_copy(update={"reviewed_announcement_ids": []}))
    with pytest.raises(ValueError, match="instrument/window"):
        sync(review.model_copy(update={"start": date(2026, 9, 1)}))
    from astock.providers.eastmoney_reference import EastMoneyReferenceProvider

    secondary = EastMoneyReferenceProvider(objects, state, tmp_path)
    url = httpx.URL(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPT_SHAREBONUS_DET",
            "filter": f'(SECURITY_CODE="{symbol}")',
            "pageNumber": "1",
            "pageSize": "20",
        },
    )

    def timeline(ex_day: str, pages: int = 1) -> str:
        response = httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={
                "success": True,
                "result": {
                    "pages": pages,
                    "count": 1,
                    "data": [
                        {
                            "SECURITY_CODE": symbol,
                            "SECUCODE": symbol + ".BJ",
                            "REPORT_DATE": "2025-12-31",
                            "EX_DIVIDEND_DATE": ex_day,
                            "ASSIGN_PROGRESS": "实施分配",
                            "PRETAX_BONUS_RMB": 1,
                            "BONUS_RATIO": None,
                            "IT_RATIO": None,
                        }
                    ],
                },
            },
        )
        return secondary._persist_stable_response(response).snapshot_id

    with pytest.raises(ValueError, match="earlier announcement boundary"):
        sync(review)
    with pytest.raises(ValueError, match="missing pages"):
        sync(review.model_copy(update={"supporting_snapshot_ids": [timeline("2026-07-01", 2)]}))
    with pytest.raises(ValueError, match="chronology differs"):
        sync(review.model_copy(update={"supporting_snapshot_ids": [timeline("2026-08-04")]}))
    review = review.model_copy(update={"supporting_snapshot_ids": [timeline("2026-07-01")]})
    report = sync(review)
    assert report.coverage.official_action_review_snapshot_id in report.raw_snapshot_ids
    assert report.coverage.record_count == 0 and report.status.value == "COMPLETE"
    assert sync(review).release_id == report.release_id
    assert (
        service.sync_corporate_actions(symbol, Market.BJSE, START, END).release_id
        == report.release_id
    )
    assert report.release_id is not None
    assert (
        service.status(ReferenceDatasetKind.CORPORATE_ACTION, f"BJSE:{symbol}")["status"]
        == "AVAILABLE"
    )
    assert (
        MarketReferencePaperVerifier(service).corporate_actions(
            Market.BJSE,
            report.release_id,
            visible_at=datetime.now(UTC),
        )
        == []
    )


def test_dividend_table_rejects_record_date_and_per_ten_share_confusion() -> None:
    quote = [
        "每10股派发现金红利2.00元",
        "股权登记日除权（息）日现金红利发放日2026/10/222026/10/232026/10/23",
    ]
    event = ReviewedAction(
        announcement_id="example",
        document_snapshot_id="pdf",
        ex_date=date(2026, 10, 23),
        cash_per_share=Decimal("0.20"),
        evidence=quote,
    )
    assert _terms_supported(event, quote)
    combined = ["每10股派发现金红利2.00元并转增2股", quote[1]]
    correct = event.model_copy(update={"reserve_stock_per_share": Decimal("0.20")})
    assert _terms_supported(correct, combined)
    assert not _terms_supported(event, quote, document_text="。".join(combined))
    assert not _terms_supported(
        correct.model_copy(update={"cash_per_share": Decimal("0")}),
        combined,
    )

    assert not _terms_supported(event.model_copy(update={"cash_per_share": Decimal("2")}), quote)
    assert not _terms_supported(event.model_copy(update={"ex_date": date(2026, 10, 22)}), quote)
