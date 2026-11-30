"""Reconcile reviewed issuer announcements with their official CNINFO query and PDF bytes."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import cast
from urllib.parse import parse_qsl, urlparse
from zoneinfo import ZoneInfo

import fitz
from pydantic import Field

from astock.core.hashing import canonical_json_bytes, content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents.cninfo import load_disclosure_batch
from astock.schemas import (
    CorporateActionObservation,
    CorporateActionStatus,
    DisclosureAnnouncement,
    DisclosureCategory,
    DisclosureExchange,
    FetchStatus,
    Market,
)
from astock.schemas.base import AStockModel
from astock.schemas.evidence import SourceSnapshot

_SHANGHAI = ZoneInfo("Asia/Shanghai")


class ReviewedAction(AStockModel):
    """Per-share terms for ordinary shareholders, with verbatim PDF evidence."""

    announcement_id: str
    document_snapshot_id: str
    ex_date: date
    cash_per_share: Decimal = Field(ge=0)
    stock_per_share: Decimal = Field(default=Decimal("0"), ge=0)
    reserve_stock_per_share: Decimal = Field(default=Decimal("0"), ge=0)
    evidence: list[str] = Field(min_length=1)


class OfficialActionReview(AStockModel):
    symbol: str = Field(pattern=r"^\d{6}$")
    market: Market
    start: date
    end: date
    query_artifact_ids: list[str] = Field(min_length=1)
    reviewed_announcement_ids: list[str]
    disposition: str = Field(min_length=1)
    actions: list[ReviewedAction]
    supporting_snapshot_ids: list[str] = Field(default_factory=list)


def _frozen_review(
    state: StateStore,
    objects: ObjectStore,
    payload: dict[str, object],
) -> SourceSnapshot:
    blob = objects.put_bytes(canonical_json_bytes(payload))
    source = "corporate-action:official-window-review"
    snap_id = f"{source}:{blob.sha256}"
    previous = state.get_snapshot(snap_id)
    if previous is not None:
        return previous
    now = datetime.now(UTC)
    snapshot = SourceSnapshot(
        created_at=now,
        fetched_at=now,
        available_to_system_at=now,
        snapshot_id=snap_id,
        source_id=source,
        object_sha256=blob.sha256,
        byte_size=blob.byte_size,
        mime="application/json",
        rights_status="LOCAL_RESEARCH",
        capture_representation="DERIVED_RECONSTRUCTION",
    )
    state.register_snapshot(snapshot)
    return snapshot


def _official_index(
    state: StateStore,
    objects: ObjectStore,
    review: OfficialActionReview,
) -> tuple[dict[str, DisclosureAnnouncement], list[str]]:
    exchange = {
        Market.XSHG: DisclosureExchange.SSE,
        Market.XSHE: DisclosureExchange.SZSE,
        Market.BJSE: DisclosureExchange.BSE,
    }.get(review.market)
    batches = sorted(
        (load_disclosure_batch(state, objects, key) for key in review.query_artifact_ids),
        key=lambda batch: batch.request.page_number,
    )
    rows: dict[str, DisclosureAnnouncement] = {}
    ids = []
    first = batches[0]
    if (
        first.request.symbol != review.symbol
        or first.request.exchange != exchange
        or first.request.start_date > review.start
        or first.request.end_date < review.end
        or first.request.category is not DisclosureCategory.ALL
        or first.request.keyword
    ):
        raise ValueError("official query does not establish unfiltered issuer/window coverage")
    scope = first.request.model_dump(exclude={"page_number", "created_at"})
    organizations: set[str] = set()
    for identity_id in first.resolution_snapshot_ids:
        identity = state.get_snapshot(identity_id)
        if identity is None or identity.source_id != "cninfo-disclosures:org-discovery":
            continue
        payload = json.loads(objects.get_bytes(identity.object_sha256))
        candidates = payload if isinstance(payload, list) else payload.get("announcements", [])
        organizations.update(
            str(entry["orgId"])
            for entry in candidates
            if (entry.get("code", entry.get("secCode")) == review.symbol and entry.get("orgId"))
        )
    if len(organizations) != 1:
        raise ValueError("official query lacks a unique issuer identity")
    for page, batch in enumerate(batches, 1):
        source = state.get_snapshot(batch.raw_snapshot_id)
        assert source is not None  # load_disclosure_batch verified bytes and registration
        raw = json.loads(objects.get_bytes(source.object_sha256))
        raw_rows = raw.get("announcements") or []
        actual_ids = [str(record["announcementId"]) for record in raw_rows]
        expected_more = page < len(batches)
        if (
            batch.provider_id != "cninfo-disclosures"
            or batch.request.page_number != page
            or batch.request.model_dump(exclude={"page_number", "created_at"}) != scope
            or batch.total_count != first.total_count
            or batch.has_more != expected_more
            or "announcements" not in raw
            or raw.get("totalAnnouncement") != first.total_count
            or raw.get("hasMore") is not expected_more
            or actual_ids != [record.announcement_id for record in batch.announcements]
            or any(
                raw_row.get("secCode") != review.symbol
                or str(raw_row.get("orgId")) not in organizations
                for raw_row in raw_rows
            )
        ):
            raise ValueError("official corporate-action page or terminal count mismatch")
        for record, raw_row in zip(batch.announcements, raw_rows, strict=True):
            official_url = "https://static.cninfo.com.cn/" + str(raw_row["adjunctUrl"]).lstrip("/")
            raw_title = html.unescape(re.sub(r"<[^>]+>", "", raw_row["announcementTitle"])).strip()
            if (
                record.source_url != official_url
                or record.published_at.timestamp() != int(raw_row["announcementTime"]) / 1000
                or raw_title != record.title
                or record.symbol != review.symbol
                or record.org_id not in organizations
                or record.announcement_id in rows
            ):
                raise ValueError("official corporate-action issuer or item identity mismatch")
            rows[record.announcement_id] = record
        ids.extend([*batch.resolution_snapshot_ids, batch.raw_snapshot_id])
    if (
        len(rows) != first.total_count
        or len({row.org_id for row in rows.values()}) > 1
        or not all(batch.resolution_snapshot_ids for batch in batches)
    ):
        raise ValueError("official corporate-action enumeration lacks issuer/terminal proof")
    return rows, ids


def _verify_effective_window(
    state: StateStore,
    objects: ObjectStore,
    review: OfficialActionReview,
    announcements: dict[str, DisclosureAnnouncement],
) -> None:
    """Reconcile operating dates across the publication-date edge of an issuer index."""
    # An unfiltered official issuer index that includes its original listing prospectus
    # already starts before this instrument traded. It needs no second-source proof.
    listing_notices = {
        row.source_url: row
        for row in announcements.values()
        if "上市公告书" in row.title
        and ("首次公开发行" in row.title or "向不特定合格投资者公开发行" in row.title)
        and not any(term in row.title for term in ("摘要", "补充", "更正", "提示"))
    }
    from_listing = False
    pages: dict[int, dict] = {}
    query_scope = None
    for key in review.supporting_snapshot_ids:
        source = state.get_snapshot(key)
        if (
            source is None
            or not source.source_url
            or source.fetch_status is not FetchStatus.SUCCEEDED
        ):
            continue
        listing = listing_notices.get(source.source_url)
        if listing is not None and source.source_url.startswith("https://static.cninfo.com.cn/"):
            with fitz.open(stream=objects.get_bytes(source.object_sha256), filetype="pdf") as pdf:
                body = "".join(
                    "".join(cast(str, page.get_text("text")).split()) for page in pdf
                )
            listed = re.search(r"(?:股票)?上市日期[：:]?(\d{4})年(\d{1,2})月(\d{1,2})日", body)
            if listed and re.search(rf"(?:股票|证券)代码[：:]?{review.symbol}(?!\d)", body):
                listed_day = date(*map(int, listed.groups()))
                from_listing |= listing.published_at.astimezone(_SHANGHAI).date() <= listed_day
        if source.source_id != "eastmoney-reference":
            continue
        url = urlparse(source.source_url)
        query = dict(parse_qsl(url.query))
        if (
            url.hostname != "datacenter-web.eastmoney.com"
            or url.path != "/api/data/v1/get"
            or query.get("reportName") != "RPT_SHAREBONUS_DET"
        ):
            continue
        if (
            query.get("filter") != f'(SECURITY_CODE="{review.symbol}")'
            or source.fetch_status is not FetchStatus.SUCCEEDED
        ):
            raise ValueError("dividend chronology belongs to another instrument or failed query")
        page = int(query.pop("pageNumber"))
        if page < 1 or page in pages or (query_scope is not None and query != query_scope):
            raise ValueError("dividend chronology page scope or identity differs")
        query_scope = query
        payload = json.loads(objects.get_bytes(source.object_sha256))
        if payload.get("success") is not True or not isinstance(payload.get("result"), dict):
            raise ValueError("dividend chronology source did not confirm a result")
        pages[page] = payload["result"]
    if not pages:
        if from_listing:
            return
        raise ValueError("effective-date coverage is needed for the earlier announcement boundary")
    _verify_dividend_chronology(pages, review)


def _verify_dividend_chronology(pages: dict[int, dict], review: OfficialActionReview) -> None:
    first = pages.get(1, {})
    total_pages = first.get("pages")
    if not isinstance(total_pages, int) or set(pages) != set(range(1, total_pages + 1)):
        raise ValueError("dividend effective-date chronology is missing pages")
    events = []
    seen = set()
    market_tag = {Market.XSHG: "SH", Market.XSHE: "SZ", Market.BJSE: "BJ"}[review.market]
    for page in pages.values():
        if page["pages"] != total_pages or page["count"] != first["count"]:
            raise ValueError("dividend chronology changed between pages")
        for row in page["data"]:
            if (
                row["SECURITY_CODE"] != review.symbol
                or row["SECUCODE"] != f"{review.symbol}.{market_tag}"
                or row["REPORT_DATE"] in seen
            ):
                raise ValueError("dividend chronology instrument/period identity differs")
            seen.add(row["REPORT_DATE"])
            day = row["EX_DIVIDEND_DATE"]
            if not day:
                continue
            ex_date = date.fromisoformat(day[:10])
            if review.start <= ex_date <= review.end:
                if row["ASSIGN_PROGRESS"] != "实施分配":
                    raise ValueError("dividend ex date has conflicting implementation status")
                ratios = tuple(
                    Decimal(str(row[name] or 0)) / 10
                    for name in (
                        "PRETAX_BONUS_RMB",
                        "BONUS_RATIO",
                        "IT_RATIO",
                    )
                )
                events.append((ex_date, *ratios))
    if len(seen) != first["count"]:
        raise ValueError("dividend chronology lacks terminal record count")
    reviewed = sorted(
        (item.ex_date, item.cash_per_share, item.stock_per_share, item.reserve_stock_per_share)
        for item in review.actions
        if review.start <= item.ex_date <= review.end
    )
    if sorted(events) != reviewed:
        raise ValueError("effective-date dividend chronology differs from official reviewed terms")


def verify_official_action_review(
    state: StateStore,
    objects: ObjectStore,
    review: OfficialActionReview,
    symbol: str,
    market: Market,
    start: date,
    end: date,
) -> tuple[list[CorporateActionObservation], list[str], SourceSnapshot]:
    if (
        (review.symbol, review.market, review.start, review.end) != (symbol, market, start, end)
        or start > end
        or market is Market.INDEX
    ):
        raise ValueError(
            "official corporate-action review does not cover the requested instrument/window"
        )
    rows, ids = _official_index(state, objects, review)
    if len(rows) != len(review.reviewed_announcement_ids) or set(rows) != set(
        review.reviewed_announcement_ids
    ):
        raise ValueError("official announcements changed or have not all been reviewed")
    actions = []
    expected = {
        key
        for key, row in rows.items()
        if "实施" in row.title
        and any(term in row.title for term in ("权益分派", "分红派息", "利润分配", "现金分红"))
        and not any(term in row.title for term in ("提议", "预案", "法律意见"))
    }
    if any(
        any(term in row.title for term in ("配股", "缩股", "拆股", "合并股份", "股份拆细"))
        and any(term in row.title for term in ("实施", "除权", "缴款", "认购", "结果"))
        for row in rows.values()
    ):
        raise ValueError("rights offering or share reorganization requires dedicated return terms")
    seen = set()
    for item in review.actions:
        row = rows.get(item.announcement_id)
        if (
            row is None
            or item.announcement_id in seen
            or not any((item.cash_per_share, item.stock_per_share, item.reserve_stock_per_share))
        ):
            raise ValueError(
                "corporate-action review has a missing or duplicate event or no verified terms"
            )
        seen.add(item.announcement_id)
        doc = state.get_snapshot(item.document_snapshot_id)
        url = row.source_url
        if (
            doc is None
            or doc.fetch_status is not FetchStatus.SUCCEEDED
            or doc.source_url != url
            or not url.startswith("https://static.cninfo.com.cn/")
            or not url.lower().endswith(".pdf")
        ):
            raise ValueError(
                "reviewed corporate-action PDF does not match the official announcement"
            )
        raw = objects.get_bytes(doc.object_sha256)
        with fitz.open(stream=raw, filetype="pdf") as pdf:
            body = "".join("".join(cast(str, page.get_text("text")).split()) for page in pdf)
        quotes = ["".join(quote.split()) for quote in item.evidence]
        if any(not quote or quote not in body for quote in quotes):
            raise ValueError("reviewed corporate-action quotation does not match the original PDF")
        if symbol not in body or not _terms_supported(item, quotes, document_text=body):
            raise ValueError(
                "corporate-action ex date or terms lack matching official quoted values"
            )
        ids.append(doc.snapshot_id)
        if not start <= item.ex_date <= end:
            continue
        terms = {
            "dividCashPsBeforeTax": str(item.cash_per_share),
            "dividStocksPs": str(item.stock_per_share),
            "dividReserveToStockPs": str(item.reserve_stock_per_share),
        }
        actions.append(
            CorporateActionObservation(
                created_at=doc.available_to_system_at,
                market=market,
                symbol=symbol,
                instrument_id=f"{market.value}:{symbol}",
                ex_date=item.ex_date,
                observation_id=content_hash(
                    [market.value, symbol, item.announcement_id, item.ex_date, terms]
                ),
                action_type="STOCK_DISTRIBUTION"
                if item.stock_per_share or item.reserve_stock_per_share
                else "CASH_DIVIDEND",
                announcement_date=row.published_at.astimezone(_SHANGHAI).date(),
                status=CorporateActionStatus.TERMS_VERIFIED,
                structured_terms=terms,
                official_document_snapshot_id=doc.snapshot_id,
                official_document_url=url,
                official_announcement_id=item.announcement_id,
                ledger_eligible=False,
                source_snapshot_id=doc.snapshot_id,
                available_to_system_at=doc.available_to_system_at,
            )
        )
    if not expected.issubset(seen):
        raise ValueError("an official implementation notice lacks reviewed terms")
    for key in review.supporting_snapshot_ids:
        evidence = state.get_snapshot(key)
        if (
            evidence is None
            or evidence.fetch_status is not FetchStatus.SUCCEEDED
            or not objects.verify(evidence.object_sha256)
        ):
            raise ValueError("corporate-action supporting evidence is unavailable")
    _verify_effective_window(state, objects, review, rows)
    ids.extend(review.supporting_snapshot_ids)
    receipt = _frozen_review(
        state,
        objects,
        {
            "review": review.model_dump(
                mode="json",
                exclude={
                    "created_at": True,
                    "actions": {"__all__": {"created_at"}},
                },
            ),
            "source_snapshot_ids": list(dict.fromkeys(ids)),
        },
    )
    return actions, list(dict.fromkeys([*ids, receipt.snapshot_id])), receipt


def _terms_supported(
    item: ReviewedAction,
    quotes: list[str],
    *,
    document_text: str | None = None,
) -> bool:
    day = item.ex_date
    dates = {
        f"{day.year}年{day.month}月{day.day}日",
        day.isoformat(),
        f"{day.year}/{day.month}/{day.day}",
        day.strftime("%Y/%m/%d"),
    }

    def ex_date_matches(quote: str) -> bool:
        direct = re.search(
            r"除权(?:除息|[（(]息[）)])?日(?:期)?(?:为|是)?[：:]?(\d{4}年\d{1,2}月\d{1,2}日"
            r"|\d{4}[-/]\d{1,2}[-/]\d{1,2})",
            quote,
        )
        if direct:
            return direct[1] in dates
        if "股权登记日" in quote and re.search(r"除权(?:除息|[（(]息[）)])?日", quote):
            # Preserve adjacent dates from PDF table cells, e.g. 2026/9/182026/9/18.
            values = re.findall(r"\d{4}/\d{1,2}/\d{1,2}(?=\D|\d{4}/|$)", quote)
            return len(values) >= 2 and values[1] in dates
        return False

    if not any(ex_date_matches(quote) for quote in quotes):
        return False
    patterns = (
        (item.cash_per_share, r"(?:派发?现金(?:红利)?|现金红利|派(?:发)?)(?:人民币)?([\d.]+)元"),
        (item.stock_per_share, r"(?:送(?:红股)?)([\d.]+)股"),
        (item.reserve_stock_per_share, r"(?:转增(?:股本)?)([\d.]+)股"),
    )
    for value, pattern in patterns:
        if not value:
            # The quoted extract may omit the other leg of a cash-and-stock distribution.
            # Check affirmative per-share terms throughout the implementation PDF.
            for clause in re.findall(
                r"每(?:10)?股([^每。；;]+)", document_text or "。".join(quotes)
            ):
                if any(Decimal(match[1]) > 0 for match in re.finditer(pattern, clause)):
                    return False
            continue
        supported = False
        for quote in quotes:
            for scale, text in re.findall(r"每(10)?股([^每]*)", quote):
                match = re.search(pattern, text)
                if match and Decimal(match[1]) / (10 if scale else 1) == value:
                    supported = True
        if not supported:
            return False
    return True
