"""Health attribution through the native D1 route and its actual raw-envelope boundary."""

from datetime import UTC, date, datetime
from pathlib import Path
from socket import gaierror
from ssl import SSLError

import httpx
import pytest

from astock.core.object_store import ObjectStore
from astock.core.request_budget import RequestBudgetExhausted
from astock.core.source_resilience import observed_failure_stage
from astock.core.state import StateStore
from astock.market_data.reference import MarketReferenceService
from astock.market_data.reference_config import ReferenceRouteStep
from astock.market_data.reference_storage import ReferenceParquetStore
from astock.providers.baostock import BaoStockReferenceProvider
from astock.schemas import Market

ROOT = Path(__file__).resolve().parents[2]
DAY = date(2026, 11, 27)
CAP = "market.daily_unadjusted"
FIXTURES = ROOT / "tests" / "fixtures" / "reference"


def _daily(tmp_path, monkeypatch):
    state = StateStore(tmp_path / "state.sqlite", ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "objects")
    service = MarketReferenceService(
        state, objects, ReferenceParquetStore(tmp_path / "parquet"), FIXTURES,
    )
    source = BaoStockReferenceProvider(objects, state, FIXTURES / "baostock")
    step = ReferenceRouteStep(provider_id=source.provider_id, operation="baostock-daily")
    monkeypatch.setattr(service, "_capability_route", lambda *a, **kw: [step])
    monkeypatch.setattr(service, "_route_provider", lambda *a, **kw: source)
    return service, source


@pytest.mark.parametrize(("kind", "failures", "reason"), [
    ("partial", 1, "D1_RAW:PARTIAL"), ("sdk_timeout", 1, "D1_STAGE:UNKNOWN"),
    ("empty", 1, "D1_RAW:SUCCEEDED"), ("lease", 0, "D1_STAGE:LOCAL"),
    ("suspended", 0, "EXPLICIT_SUSPENSION_NO_EXECUTABLE_PRICE_OR_WATERMARK_PROMOTION"),
    ("missing_schema", 1, "BAOSTOCK_RAW_ENVELOPE_INVALID"),
])
def test_daily_health_once_by_actual_raw_stage(tmp_path, monkeypatch, kind, failures, reason):
    service, source = _daily(tmp_path, monkeypatch)
    def capture(capability, request):
        now = datetime(2026, 11, 27, 9, tzinfo=UTC).isoformat()
        fields = ["date", "code", "open", "high", "low", "close", "preclose", "volume",
                  "amount", "adjustflag", "tradestatus", "isST"]
        row = [str(DAY), "sh.600000", "10", "10", "10", "10", "10", "0", "0", "3", "0", "0"]
        return {
            "schema_version": "baostock-raw-envelope-v1", "created_at": now,
            "sdk_version": "0.9.4", "request_started_at": now, "request_finished_at": now,
            "capability": capability, "request": request,
            "login_error_code": {"lease": "LEASE_BUSY", "sdk_timeout": "UNKNOWN"}.get(kind, "0"),
            "login_error_message": "", "result_error_code": {
                "partial": "PARTIAL", "lease": "NOT_RUN", "sdk_timeout": "SDK_TIMEOUT",
            }.get(kind, "0"), "result_error_message": "",
            "fields": fields, "rows": [row] if kind in {"partial", "suspended"} else [],
            "row_contexts": [{}] if kind in {"partial", "suspended", "missing_schema"} else [],
            "complete": kind in {"empty", "suspended", "missing_schema"},
        }
    monkeypatch.setattr(source, "_fetch_live_raw", capture)
    report = service.sync_daily("600000", Market.XSHG, DAY, DAY, live=True)
    assert reason in report.reason_codes
    with service.state.connect() as connection:
        rows = connection.execute(
            "SELECT capability,failure_count FROM source_circuit_breaker WHERE source_id=?",
            (source.provider_id,),
        ).fetchall()
    assert all(row["capability"] == CAP for row in rows)
    assert sum(row["failure_count"] for row in rows) == failures


@pytest.mark.parametrize("error", [KeyboardInterrupt, RequestBudgetExhausted])
def test_local_cancellation_or_budget_consumes_no_upstream_failure(tmp_path, monkeypatch, error):
    service, source = _daily(tmp_path, monkeypatch)
    def cancel(*args, **kwargs):
        raise error()
    monkeypatch.setattr(source, "_fetch_live_raw", cancel)
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            service.sync_daily("600000", Market.XSHG, DAY, DAY, live=True)
    else:
        report = service.sync_daily("600000", Market.XSHG, DAY, DAY, live=True)
        assert "D1_STAGE:LOCAL" in report.reason_codes
    with service.state.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_circuit_breaker").fetchone()[0] == 0


def test_unknown_network_stage_stays_unknown_until_observed():
    timeout = httpx.ConnectTimeout("connect phase or TLS handshake")
    assert observed_failure_stage(timeout) == "UNKNOWN"
    pairs = ((SSLError(), "TLS"), (gaierror(), "DNS"), (ConnectionRefusedError(), "TCP"))
    for error, stage in pairs:
        timeout.__cause__ = error
        assert observed_failure_stage(timeout) == stage


def test_prelisting_and_closed_sessions_do_not_probe_or_penalize_source(tmp_path, monkeypatch):
    service, source = _daily(tmp_path, monkeypatch)
    identity = ReferenceRouteStep(provider_id=source.provider_id, operation="baostock-identity")
    monkeypatch.setattr(service, "_capability_route", lambda *a, **kw: [identity])
    master = service.sync_instrument_identity("920015", Market.BJSE, live=False)
    assert master.coverage.record_count == 1

    def unexpected(*args, **kwargs):
        raise AssertionError("no upstream request applies to this bounded window")
    monkeypatch.setattr(service, "_capability_route", unexpected)
    pre = date(2023, 7, 19)
    report = service.sync_daily("920015", Market.BJSE, pre, pre, live=True)
    assert "BEFORE_VERIFIED_LISTING_DATE" in report.reason_codes
    saturday = date(2026, 11, 28)
    closed = service.sync_daily("600000", Market.XSHG, saturday, saturday, live=True)
    assert "OFFICIAL_MARKET_CLOSED_NO_PRICE_FILL" in closed.reason_codes
    with service.state.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_circuit_breaker").fetchone()[0] == 0
