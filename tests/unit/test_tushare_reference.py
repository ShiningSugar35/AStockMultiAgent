from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from astock.financial_sources.certification import financial_amount_cny
from astock.investor_orchestration.macro import (
    ImmutableRawObjectStore,
    MacroReleaseSpec,
    OfficialMacroCaptureService,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.providers.tushare_reference import (
    TushareReferenceProvider,
    load_metric_capture,
    normalize_calendar,
    normalize_daily,
    normalize_dividends,
    normalize_instruments,
    normalize_tushare_metrics,
)
from astock.providers.tushare_structured import DEFAULT_FIELDS, TushareQueryRequest
from astock.schemas import FinancialUnit, Market, SourceSnapshot

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 21, 7, tzinfo=UTC)


def snapshot():
    return SourceSnapshot(
        snapshot_id="tushare-reference:" + "a" * 64, source_id="tushare-reference",
        object_sha256="a" * 64, fetched_at=NOW, available_to_system_at=NOW,
        source_url="https://api.tushare.pro", mime="application/json", byte_size=1,
    )


def daily(**overrides):
    return {"ts_code": "600519.SH", "trade_date": "20261120", "open": 10, "high": 12,
            "low": 9, "close": 11, "pre_close": 10, "vol": "2.01", "amount": "2.1",
            **overrides}


def test_daily_hands_thousand_yuan_and_actual_visibility_are_preserved():
    item = normalize_daily(
        [daily()], snapshot(), "600519", Market.XSHG, date(2026, 11, 20), date(2026, 11, 20)
    )[0]
    assert item.volume == Decimal(201)
    assert item.amount == Decimal(2100)
    assert item.available_to_system_at == NOW
    assert item.session_close_at < item.available_to_system_at


@pytest.mark.parametrize("rows", [[daily(), daily()], [daily(ts_code="000001.SZ")],
                                 [daily(vol="-1")], [daily(high=8)]])
def test_daily_rejects_duplicate_foreign_or_invalid_bars(rows):
    with pytest.raises(ValueError):
        normalize_daily(rows, snapshot(), "600519", Market.XSHG,
                        date(2026, 11, 20), date(2026, 11, 20))


def test_identity_does_not_invent_historical_listing_status():
    row = {"ts_code": "600519.SH", "symbol": "600519", "name": "贵州茅台",
           "exchange": "SSE", "curr_type": "CNY", "list_status": "L",
           "list_date": "20010827", "delist_date": None}
    item = normalize_instruments([row], snapshot(), Market.XSHG)[0]
    assert item.instrument_id == "XSHG:600519"
    assert item.status_date == NOW.date()
    with pytest.raises(ValueError):
        normalize_instruments([{**row, "curr_type": "USD"}], snapshot(), Market.XSHG)


def test_valuation_capture_roundtrip_checks_raw_units_identity_and_cutoff(
    object_store, state, monkeypatch,
):
    monkeypatch.setenv("TUSHARE_TOKEN", "unit-reference-token")
    row: dict[str, object] = {key: None for key in DEFAULT_FIELDS["daily_basic"]}
    row.update(ts_code="600519.SH", trade_date="20261120", close="10",
               total_share="2", total_mv="20", pe_ttm=None, turnover_rate="1.5")
    rows = [list(dict(row, ts_code=f"{i:06d}.SZ").values()) for i in range(1, 1001)]
    payload = {"code": 0, "data": {"fields": list(row), "items": [*rows, list(row.values())]}}
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=payload))
    ) as client:
        provider = TushareReferenceProvider(object_store, state, project_root=ROOT, client=client,
                                           clock=lambda: NOW)
        captured = provider.valuation_metrics("600519", Market.XSHG, date(2026, 11, 20))
    from astock.providers import tushare_reference

    original_hash = tushare_reference.content_hash
    checks = []

    def counted_hash(value):
        checks.append(value)
        return original_hash(value)

    monkeypatch.setattr(tushare_reference, "content_hash", counted_hash)
    artifact_id = captured.artifact_id
    read = load_metric_capture(
        state, object_store, artifact_id, subject_id="XSHG:600519", as_of=NOW
    )
    assert checks == [row]
    duplicate = dict(payload["data"], items=[*rows, list(row.values()), list(row.values())])
    with pytest.raises(ValueError, match="normalization"):
        tushare_reference._select_metric_row(duplicate, captured)
    values = {item.metric: item for item in read.metrics}
    assert values["total_share"].value == Decimal(20000)
    assert values["total_mv"].value == Decimal(200000)
    assert values["turnover_rate"].unit == "PERCENT"
    assert values["pe_ttm"].value is None
    assert not read.formal_use_allowed and not read.historical_vintage_verified
    with pytest.raises(ValueError, match="cutoff"):
        load_metric_capture(state, object_store, artifact_id, subject_id="XSHG:600519",
                            as_of=NOW - timedelta(seconds=1))
    with pytest.raises(ValueError, match="subject"):
        load_metric_capture(state, object_store, artifact_id, subject_id="XSHE:600519", as_of=NOW)
    object_store.path_for(read.source_object_hash).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="lineage"):
        load_metric_capture(state, object_store, artifact_id, subject_id="XSHG:600519", as_of=NOW)


def test_macro_period_basis_and_unknown_fields():
    values = {item.metric: item for item in normalize_tushare_metrics(
        "cn_gdp", {"quarter": "2026Q3", "gdp": "100", "gdp_yoy": "5"}
    )}
    assert values["gdp"].value == Decimal("10000000000")
    assert values["gdp"].period_basis == "YTD"
    assert values["gdp_yoy"].period_basis == "QUARTER_YOY"
    with pytest.raises(ValueError, match="semantics"):
        normalize_tushare_metrics("daily_basic", {"unknown_amount": 1})


@pytest.mark.parametrize("unit", [FinancialUnit.SHARES, FinancialUnit.PERCENT, FinancialUnit.RATIO])
def test_non_monetary_values_cannot_become_cny(unit):
    with pytest.raises(ValueError, match="CNY"):
        financial_amount_cny(Decimal(1), unit)
    assert financial_amount_cny(Decimal(2), FinancialUnit.TEN_THOUSAND_CNY) == Decimal(20000)


def test_macro_comparison_uses_official_period_units_and_detects_corrupt_original(
    object_store, state, monkeypatch,
):
    monkeypatch.setenv("TUSHARE_TOKEN", "unit-macro-token")
    row: dict[str, object] = {key: None for key in DEFAULT_FIELDS["cn_gdp"]}
    row.update(quarter="2026Q3", gdp="100", gdp_yoy="5")
    payload = {"code": 0, "data": {"fields": list(row), "items": [list(row.values())]}}
    with httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=payload))
    ) as client:
        provider = TushareReferenceProvider(object_store, state, project_root=ROOT, client=client,
                                           clock=lambda: NOW)
        captured = provider.macro_metrics("cn_gdp", "2026Q3")
    artifact_id = captured.artifact_id
    store = InvestorOrchestrationStore(state.path)
    store.initialize()
    official = OfficialMacroCaptureService(
        store, config_path=ROOT / "configs/macro_current_releases_v1.yaml",
        object_store=ImmutableRawObjectStore(object_store.root),
    )
    spec = MacroReleaseSpec(
        authority="NBS", release_family="test-gdp", url="https://www.stats.gov.cn/test-gdp",
        parser="regex-v1", regex_observations=({
            "series_key": "gdp_ytd", "unit": "hundred_million_cny",
            "pattern": r"period=(?P<period>[0-9Q-]+); value=(?P<value>[0-9.]+)",
        },),
    )
    official.config["release_specs"].append(spec.model_dump())
    original = official.capture(
        spec, recorded_content=b"period=2026-Q3; value=99",
        recorded_headers={"content-type": "text/plain; charset=utf-8",
                          "last-modified": "Fri, 20 Nov 2026 01:00:00 GMT"},
        captured_at=NOW - timedelta(minutes=1),
    )
    result = official.compare_tushare(
        capture_artifact_id=artifact_id, metric="gdp", release_family="test-gdp",
        as_of=NOW, state=state, objects=object_store,
    )
    assert result["status"] == "COMPARABLE" and result["difference"] == "100000000"
    assert result["period_basis"] == "YTD" and not result["official_authority_replaced"]
    with pytest.raises(ValueError, match="semantics"):
        official.compare_tushare(
            capture_artifact_id=artifact_id, metric="pi", release_family="test-gdp",
            as_of=NOW, state=state, objects=object_store,
        )
    object_store.path_for(original.source_hash).write_bytes(b"corrupt official")
    with pytest.raises(ValueError, match="lineage"):
        official.compare_tushare(
            capture_artifact_id=artifact_id, metric="gdp", release_family="test-gdp",
            as_of=NOW, state=state, objects=object_store,
        )


def test_paid_reference_calendar_and_dividend_share_native_capture_and_cache(
    object_store, state, monkeypatch,
):
    monkeypatch.setenv("TUSHARE_TOKEN", "unit-reference-token")
    calendar_rows = [
        {"exchange": "SSE", "cal_date": "20261120", "is_open": 1, "pretrade_date": "20261119"},
        {"exchange": "SSE", "cal_date": "20261121", "is_open": 0, "pretrade_date": "20261120"},
    ]
    dividend = dict.fromkeys(DEFAULT_FIELDS["dividend"])
    dividend.update(
        ts_code="600519.SH", end_date="20251231", ann_date="20260501", div_proc="实施",
        imp_ann_date="20261119", ex_date="20261120", cash_div_tax="3.25",
        cash_div="2.6", stk_div=0, stk_bo_rate=0, stk_co_rate=0,
    )
    dividend_rows = [dividend, dict(dividend, div_proc="预案"), dividend]
    calls = []

    def handler(request):
        import json

        body = json.loads(request.content)
        endpoint = body["api_name"]
        calls.append(endpoint)
        rows = calendar_rows if endpoint == "trade_cal" else dividend_rows
        fields = list(rows[0])
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": fields, "items": [[row[key] for key in fields] for row in rows],
        }})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = TushareReferenceProvider(
            object_store, state, project_root=ROOT, client=client, clock=lambda: NOW,
        )
        start, end = date(2026, 11, 20), date(2026, 11, 21)
        sessions, cal_source = provider.fetch_calendar(Market.XSHG, start, end, live=True)
        actions, div_source = provider.fetch_corporate_action_hints(
            "600519", Market.XSHG, start, end, live=True,
        )
        reused, reused_source = provider.fetch_corporate_action_hints(
            "600519", Market.XSHG, start, start, live=True,
        )
    assert calls == ["trade_cal", "dividend"]
    assert [item.is_open for item in sessions] == [True, False]
    assert object_store.verify(cal_source.object_sha256)
    assert object_store.verify(div_source.object_sha256)
    assert len(actions) == 1 and actions == reused
    assert reused_source.snapshot_id == div_source.snapshot_id
    assert actions[0].report_period == "2025"
    assert actions[0].announcement_date == date(2026, 11, 19)
    assert actions[0].action_type == "CASH_DIVIDEND_HINT"
    assert actions[0].structured_terms["cash_div_tax"] == "3.25"
    assert not actions[0].ledger_eligible
    assert actions[0].official_document_snapshot_id is None


@pytest.mark.parametrize("params", [
    {}, {"exchange": "BSE", "start_date": "20261120", "end_date": "20261121"},
    {"exchange": "SSE", "start_date": "20261121", "end_date": "20261120"},
])
def test_paid_calendar_requires_exact_supported_window(params):
    with pytest.raises(ValueError):
        TushareQueryRequest(endpoint="trade_cal", params=params)


def test_paid_hints_reject_wrong_identity_and_do_not_invent_null_values():
    with pytest.raises(ValueError):
        TushareQueryRequest(endpoint="dividend", params={})
    start, end = date(2026, 11, 20), date(2026, 11, 21)
    row = {"exchange": "SSE", "cal_date": "20261120", "is_open": 1}
    with pytest.raises(ValueError):
        normalize_calendar([row, row], snapshot(), Market.XSHG, start, end)
    dividend = {"ts_code": "600519.SH", "end_date": "20251231", "ann_date": "20261120",
                "div_proc": "实施", "ex_date": "20261121", "cash_div_tax": None}
    hints = normalize_dividends([dividend], snapshot(), "600519", Market.XSHG, start, end)
    assert hints[0].action_type == "DISTRIBUTION_HINT"
    assert "cash_div_tax" not in hints[0].structured_terms
    with pytest.raises(ValueError):
        normalize_dividends([dividend], snapshot(), "000001", Market.XSHE, start, end)


@pytest.mark.parametrize("paid_available", [True, False])
def test_corporate_hint_prefers_paid_source_and_falls_back_only_on_gap(
    tmp_path, object_store, state, monkeypatch, paid_available,
):
    import json

    from astock.market_data import MarketReferenceService, ReferenceParquetStore

    monkeypatch.setenv("TUSHARE_TOKEN", "unit-reference-token")
    service = MarketReferenceService(
        state, object_store, ReferenceParquetStore(tmp_path / "parquet"),
        ROOT / "tests" / "fixtures" / "reference",
    )
    called = []
    row = dict.fromkeys(DEFAULT_FIELDS["dividend"])
    row.update(ts_code="600519.SH", end_date="20251231", ann_date="20260501",
               div_proc="实施", imp_ann_date="20261119", ex_date="20261120",
               cash_div_tax="3.25", stk_div=0, stk_bo_rate=0, stk_co_rate=0)

    def handler(request):
        called.append(json.loads(request.content)["api_name"])
        if not paid_available:
            return httpx.Response(403)
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": list(row), "items": [list(row.values())],
        }})

    def fallback(step, symbol, market, start, end, *, live):
        called.append(step.provider_id)
        return [], None, ["CONTROLLED_LEGACY_EMPTY"], False

    monkeypatch.setattr(service, "_structured_action_hints", fallback)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = TushareReferenceProvider(
            object_store, state, project_root=ROOT, client=client, clock=lambda: NOW,
        )
        monkeypatch.setattr(service, "_route_provider", lambda *args, **kwargs: provider)
        records, snapshots, gaps, failed, provider_id = service._preferred_action_hints(
            "600519", Market.XSHG, date(2026, 11, 20), date(2026, 11, 21), live=True,
        )
    assert not failed
    if paid_available:
        assert called == ["dividend"]
        assert provider_id == "tushare-reference"
        assert len(records) == 1 and len(snapshots) == 1
        assert records[0].source_snapshot_id == snapshots[0].snapshot_id
        assert not records[0].ledger_eligible
    else:
        assert called == ["dividend", "baostock-reference"]
        assert "TUSHARE_CORPORATE_HINT_FAILED" in gaps
        assert not records


def test_paid_report_period_discovery_uses_actual_date_and_reuses_raw_capture(
    object_store, state, monkeypatch,
):
    from astock.providers.tushare_financial import TushareFinancialProvider

    monkeypatch.setenv("TUSHARE_TOKEN", "unit-reference-token")
    fields = ["ts_code", "end_date", "actual_date", "ann_date", "pre_date"]
    items = [
        ["600519.SH", "20251231", "20260430", "20260430", "20260429"],
        ["600519.SH", "20260930", "20261029", "20261029", "20261030"],
        ["600519.SH", "20260930", "20261029", "20261029", "20261030"],
        ["600519.SH", "20260630", None, "20260801", "20260830"],
        ["600519.SH", "20260331", "20261230", "20260430", "20260430"],
    ]
    calls = []

    def handler(request):
        import json

        calls.append(json.loads(request.content)["api_name"])
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": fields, "items": items,
        }})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = TushareFinancialProvider(
            object_store, state, project_root=ROOT, client=client,
        )
        provider.structured.clock = lambda: NOW
        provider.structured.quota.clock = lambda: NOW
        periods, source = provider.discover_report_periods("600519", Market.XSHG, live=True)
        reused, reused_source = provider.discover_report_periods("600519", Market.XSHG, live=True)
    assert calls == ["disclosure_date"]
    assert periods == reused == [date(2026, 9, 30), date(2025, 12, 31)]
    assert reused_source.snapshot_id == source.snapshot_id
    assert object_store.verify(source.object_sha256)
    assert state.get_snapshot(source.snapshot_id) is not None


@pytest.mark.parametrize("row", [
    ["000001.SZ", "20251231", "20260430", "20260430", "20260429"],
    ["600519.SH", "20251230", "20260430", "20260430", "20260429"],
    ["600519.SH", "20251231", "20251230", "20260430", "20260429"],
])
def test_paid_report_period_rejects_wrong_identity_or_invalid_dates(
    object_store, state, monkeypatch, row,
):
    from astock.core.errors import ProviderError
    from astock.providers.tushare_financial import TushareFinancialProvider

    monkeypatch.setenv("TUSHARE_TOKEN", "unit-reference-token")
    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(
        200, json={"code": 0, "data": {
            "fields": ["ts_code", "end_date", "actual_date", "ann_date", "pre_date"],
            "items": [row],
        }},
    ))) as client:
        provider = TushareFinancialProvider(
            object_store, state, project_root=ROOT, client=client,
        )
        with pytest.raises(ProviderError):
            provider.discover_report_periods("600519", Market.XSHG, live=True)


@pytest.mark.parametrize("occupied", ["duplicate", "tushare", "network"])
def test_local_capacity_does_not_poison_observed_tushare_permission(
    object_store, state, monkeypatch, occupied,
):
    from contextlib import ExitStack

    from astock.core.errors import LocalSourceDeferred
    from astock.core.network_ownership import OwnedNetworkLimits, owned_network_request
    from astock.providers.tushare_structured import TushareStructuredProvider

    monkeypatch.setenv("TUSHARE_TOKEN", "unit-reference-token")
    fields = list(DEFAULT_FIELDS["disclosure_date"])
    row = dict.fromkeys(fields)
    row.update(ts_code="600519.SH", end_date="20251231", actual_date="20260430")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"code": 0, "data": {
            "fields": fields, "items": [list(row.values())],
        }})

    request = TushareQueryRequest(
        endpoint="disclosure_date", params={"ts_code": "600519.SH"}, refresh=True,
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = TushareStructuredProvider(
            object_store, state, project_root=ROOT, client=client, clock=lambda: NOW,
        )
        first = provider.query(request)
        observed = provider.schema("disclosure_date")["endpoints"]["disclosure_date"]
        assert observed["observed_permission"]["status"] == "RESPONSE_ACCEPTED"
        with ExitStack() as stack:
            if occupied == "duplicate":
                stack.enter_context(provider.quota.reserve(
                    request.endpoint, first["request_fingerprint"],
                ))
            elif occupied == "tushare":
                for index in range(provider.config.max_concurrency):
                    stack.enter_context(provider.quota.reserve(request.endpoint, f"other-{index}"))
            else:
                limits = OwnedNetworkLimits()
                for _ in range(limits.max_owned_per_domain):
                    stack.enter_context(owned_network_request(
                        state, "tushare-structured", "https://api.tushare.pro",
                        timeout_seconds=20, limits=limits,
                    ))
            with pytest.raises(LocalSourceDeferred):
                provider.query(request)
            assert len(calls) == 1
            assert provider.schema("disclosure_date")["endpoints"]["disclosure_date"] == observed
        assert provider.query(request)["record_count"] == 1
        assert len(calls) == 2


def test_paid_report_period_requires_single_security():
    with pytest.raises(ValueError):
        TushareQueryRequest(endpoint="disclosure_date", params={})
