from __future__ import annotations

import json
import shutil
import threading
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pyarrow.parquet as pq
import pytest

import astock.providers.baostock as baostock_module
from astock.core.errors import FailureClass, ProviderError
from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.market_data import MarketReferenceService, ReferenceParquetStore
from astock.providers import (
    BaoStockReferenceProvider,
    EastMoneyReferenceProvider,
    SinaReferenceProvider,
)
from astock.providers.baostock import BaoStockCaptureError
from astock.research.process_worker import WorkerCancelledError
from astock.schemas import FetchStatus, Market

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = PROJECT_ROOT / "tests" / "fixtures" / "reference"


def _state(tmp_path: Path) -> StateStore:
    state = StateStore(tmp_path / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    return state


def test_partial_sdk_envelope_preserves_fetched_prefix_and_snapshot(tmp_path: Path) -> None:
    fixture_root = tmp_path / "fixtures"
    shutil.copytree(FIXTURES / "baostock", fixture_root)
    path = fixture_root / "market_daily_unadjusted.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rows"] = payload["rows"][:1]
    payload["complete"] = False
    payload["result_error_code"] = "ITERATION_INTERRUPTED"
    payload["result_error_message"] = "simulated interruption"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    state = _state(tmp_path)
    objects = ObjectStore(tmp_path / "objects")
    provider = BaoStockReferenceProvider(objects, state, fixture_root)

    envelope, snapshot = provider.fetch(
        "market.daily_unadjusted",
        {
            "symbol": "600519",
            "market": "XSHG",
            "start": "2026-07-20",
            "end": "2026-07-22",
            "adjustflag": "3",
        },
    )

    assert envelope.sdk_version == "0.8.9"
    assert snapshot.headers_hash == content_hash(
        {"sdk_version": envelope.sdk_version, "capability": envelope.capability}
    )
    assert not envelope.complete and len(envelope.rows) == 1
    assert snapshot.fetch_status is FetchStatus.PARTIAL
    assert objects.verify(snapshot.object_sha256)
    assert state.get_snapshot(snapshot.snapshot_id) is not None


def test_malformed_baostock_envelope_is_snapshotted_before_strict_rejection(
    tmp_path: Path,
) -> None:
    fixture_root = tmp_path / "fixtures"
    shutil.copytree(FIXTURES / "baostock", fixture_root)
    path = fixture_root / "market_daily_unadjusted.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rows"][1] = payload["rows"][1][:-1]
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    state = _state(tmp_path)
    objects = ObjectStore(tmp_path / "objects")
    provider = BaoStockReferenceProvider(objects, state, fixture_root)

    with pytest.raises(BaoStockCaptureError) as raised:
        provider.fetch(
            "market.daily_unadjusted",
            {
                "symbol": "600519",
                "market": "XSHG",
                "start": "2026-07-20",
                "end": "2026-07-22",
                "adjustflag": "3",
            },
        )

    snapshot = raised.value.snapshot
    assert objects.verify(snapshot.object_sha256)
    raw = json.loads(objects.get_bytes(snapshot.object_sha256))
    assert len(raw["rows"]) == 3
    assert len(raw["rows"][1]) == len(raw["fields"]) - 1


@pytest.fixture
def in_process_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the capture inline only for tests that inject a local SDK double."""
    def capture(provider, capability, request, started, owner, fence, deadline_at):
        digest = provider._capture_object(capability, request, started, owner, fence)
        return json.loads(provider.objects.get_bytes(digest))

    monkeypatch.setattr(BaoStockReferenceProvider, "_owned_capture", capture)


@pytest.mark.parametrize("occupied", ["local", "database"])
def test_waiting_for_sdk_uses_request_deadline_without_spending_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: str,
) -> None:
    state = _state(tmp_path)
    provider = BaoStockReferenceProvider(ObjectStore(tmp_path / "objects"), state, FIXTURES)
    now = baostock_module.datetime.now(baostock_module.UTC)
    guard = None
    if occupied == "local":
        lock = threading.Lock()
        lock.acquire()
        monkeypatch.setattr(baostock_module, "_SESSION_LOCK", lock)
        guard = threading.Timer(3, lock.release)
        guard.start()
    else:
        assert state.acquire_reference_provider_lease(
            baostock_module._LEASE_KEY, "other", now=now,
            lease_until=now + baostock_module.timedelta(seconds=3),
        ) is not None
    budget = SimpleNamespace(
        remaining_seconds=lambda: 0.05,
        reserve_attempt=lambda: pytest.fail("no SDK attempt should start"),
    )
    monkeypatch.setattr(baostock_module, "current_request_budget", lambda: budget)
    started = time.monotonic()
    try:
        envelope, _ = provider.fetch("instrument.master", {}, live=True)
    finally:
        if guard is not None:
            guard.cancel()
            guard.join()
    assert time.monotonic() - started < 2
    assert envelope.login_error_code == "LEASE_BUSY"
    assert not envelope.complete and not envelope.rows


def test_waited_lease_does_not_reset_worker_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astock.research import process_worker

    state = _state(tmp_path)
    timeout = 0.8
    provider = BaoStockReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES, timeout_seconds=timeout,
    )
    now = baostock_module.datetime.now(baostock_module.UTC)
    assert state.acquire_reference_provider_lease(
        baostock_module._LEASE_KEY, "other", now=now,
        lease_until=now + baostock_module.timedelta(seconds=0.15),
    ) is not None
    deadlines = []

    class DeadlineProbe:
        cleanup_confirmed = True

        def __init__(self, *args, deadline_at, **kwargs):
            deadlines.append(deadline_at)

        def __call__(self):
            raise process_worker.WorkerDeadlineError("simulated deadline")

    monkeypatch.setattr(process_worker, "KillableResearchWorker", DeadlineProbe)
    envelope, _ = provider.fetch("instrument.master", {}, live=True)
    assert envelope.result_error_code == "SDK_TIMEOUT"
    assert deadlines == [envelope.request_started_at + baostock_module.timedelta(seconds=timeout)]
    assert envelope.request_finished_at >= now + baostock_module.timedelta(seconds=0.15)


@pytest.fixture
def anonymous_reference_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> MarketReferenceService:
    monkeypatch.setattr(
        "astock.market_data.reference.credential_is_configured", lambda *args, **kwargs: False
    )
    return MarketReferenceService(
        _state(tmp_path), ObjectStore(tmp_path / "objects"), ReferenceParquetStore(tmp_path / "pq"),
        FIXTURES,
    )


def test_unconfirmed_sdk_cleanup_keeps_fence_until_expiry_and_routes_to_eastmoney(
    anonymous_reference_service: MarketReferenceService, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astock.research import process_worker

    class UnconfirmedWorker:
        cleanup_confirmed = False

        def __init__(self, *args, **kwargs):
            pass

        def __call__(self):
            raise RuntimeError("simulated cleanup failure")

    def exact_identity(_client, request: httpx.Request, **kwargs) -> httpx.Response:
        assert request.url.host == "push2.eastmoney.com"
        assert request.url.path == "/api/qt/stock/get"
        assert request.url.params["secid"] == "1.600989"
        return httpx.Response(
            200, request=request,
            json={"rc": 0, "data": {"f57": "600989", "f58": "宝丰能源", "f189": 20190516}},
        )

    monkeypatch.setattr(process_worker, "KillableResearchWorker", UnconfirmedWorker)
    monkeypatch.setattr(httpx.Client, "send", exact_identity)
    service = anonymous_reference_service
    report = service.sync_instrument_identity("600989", Market.XSHG, live=True)
    assert report.status.value == "COMPLETE"
    assert report.provider_id == "eastmoney-reference"
    assert {"BAOSTOCK_INCOMPLETE", "EASTMONEY_FALLBACK_USED"} <= set(report.reason_codes)
    release = service.status(report.dataset_kind, report.scope_key)["release"]
    state = service.state
    failed_id, success_id = release["raw_snapshot_ids"]
    failed = state.get_snapshot(failed_id)
    assert failed is not None and failed.source_id == "baostock-reference"
    assert failed.fetch_status is FetchStatus.FETCH_FAILED
    raw = json.loads(service.objects.get_bytes(failed.object_sha256))
    assert raw["complete"] is False and raw["rows"] == []
    assert raw["login_error_code"] == "UNKNOWN"
    assert raw["result_error_code"] == "SDK_CLEANUP_UNCONFIRMED"
    success = state.get_snapshot(success_id)
    assert success is not None and success.source_id == "eastmoney-reference"
    assert success.fetch_status is FetchStatus.SUCCEEDED
    now = baostock_module.datetime.now(baostock_module.UTC)
    assert state.acquire_reference_provider_lease(
        baostock_module._LEASE_KEY, "next", now=now, lease_until=now + baostock_module._LEASE_TTL,
    ) is None
    after_expiry = now + baostock_module._LEASE_TTL
    assert state.acquire_reference_provider_lease(
        baostock_module._LEASE_KEY, "next", now=after_expiry,
        lease_until=after_expiry + baostock_module._LEASE_TTL,
    ) is not None


@pytest.mark.parametrize("exception_type", [KeyboardInterrupt, SystemExit, WorkerCancelledError])
@pytest.mark.parametrize("cleanup_confirmed", [True, False])
def test_sdk_cancellation_reaches_caller_without_fallback(
    anonymous_reference_service: MarketReferenceService, monkeypatch: pytest.MonkeyPatch,
    exception_type: type[BaseException], cleanup_confirmed: bool,
) -> None:
    from astock.research import process_worker

    cancellation = exception_type("simulated cancellation")

    class CancelledWorker:
        def __init__(self, *args, **kwargs):
            self.cleanup_confirmed = cleanup_confirmed

        def __call__(self):
            try:
                raise cancellation
            finally:
                if not self.cleanup_confirmed:
                    raise RuntimeError("simulated cleanup failure")

    def unexpected_fallback(*args, **kwargs):
        pytest.fail("a cancelled request attempted another data source")

    monkeypatch.setattr(process_worker, "KillableResearchWorker", CancelledWorker)
    monkeypatch.setattr(httpx.Client, "send", unexpected_fallback)
    service = anonymous_reference_service
    with pytest.raises(exception_type) as raised:
        service.sync_instrument_identity("600989", Market.XSHG, live=True)
    assert raised.value is cancellation
    now = baostock_module.datetime.now(baostock_module.UTC)
    next_lease = service.state.acquire_reference_provider_lease(
        baostock_module._LEASE_KEY, "next", now=now, lease_until=now + baostock_module._LEASE_TTL,
    )
    assert (next_lease is not None) == cleanup_confirmed


def _block_sdk_worker(*_args: object) -> str:
    time.sleep(60)
    raise AssertionError("the deadline should reap this process")


def test_blocked_sdk_worker_releases_lease_and_records_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _state(tmp_path)
    provider = BaoStockReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES / "baostock", timeout_seconds=0.5,
    )
    monkeypatch.setattr(
        BaoStockReferenceProvider, "_capture_object", staticmethod(_block_sdk_worker)
    )
    started = time.monotonic()
    envelope, snapshot = provider.fetch("instrument.master", {}, live=True)

    assert time.monotonic() - started < 10
    assert envelope.result_error_code == "SDK_TIMEOUT"
    assert envelope.login_error_code == "UNKNOWN"
    assert not envelope.complete and not envelope.rows
    assert snapshot.fetch_status is FetchStatus.FETCH_FAILED
    now = baostock_module.datetime.now(baostock_module.UTC)
    assert state.acquire_reference_provider_lease(
        baostock_module._LEASE_KEY, "following-request", now=now,
        lease_until=now + baostock_module.timedelta(seconds=1),
    ) is not None


@pytest.mark.usefixtures("in_process_sdk")
def test_baostock_anonymous_login_failure_preserves_sdk_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = BaoStockReferenceProvider(
        ObjectStore(tmp_path / "objects"), _state(tmp_path), FIXTURES / "baostock"
    )
    sdk = SimpleNamespace(
        login=lambda: SimpleNamespace(error_code="10002007", error_msg="network receive error"),
        logout=lambda: None,
    )
    monkeypatch.setattr(baostock_module.importlib, "import_module", lambda _name: sdk)

    envelope, snapshot = provider.fetch("instrument.master", {}, live=True)

    assert envelope.login_error_code == "10002007"
    assert envelope.result_error_code == "LOGIN_FAILED"
    assert not envelope.complete and not envelope.rows
    assert snapshot.fetch_status is FetchStatus.FETCH_FAILED


@pytest.mark.usefixtures("in_process_sdk")
def test_baostock_login_exception_still_logs_out_and_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BrokenLoginSdk:
        logout_calls = 0

        @staticmethod
        def login() -> object:
            raise OSError("simulated login failure")

        @classmethod
        def logout(cls) -> None:
            cls.logout_calls += 1

    state = _state(tmp_path)
    objects = ObjectStore(tmp_path / "objects")
    provider = BaoStockReferenceProvider(objects, state, FIXTURES / "baostock")
    monkeypatch.setattr(
        baostock_module.importlib, "import_module", lambda _name: BrokenLoginSdk
    )

    envelope, snapshot = provider.fetch("instrument.master", {}, live=True)

    assert envelope.complete is False
    assert envelope.login_error_code == "LOGIN_EXCEPTION"
    assert envelope.result_error_code == "LOGIN_EXCEPTION"
    assert BrokenLoginSdk.logout_calls == 1
    assert snapshot.fetch_status is FetchStatus.FETCH_FAILED
    assert objects.verify(snapshot.object_sha256)



@pytest.mark.usefixtures("in_process_sdk")
def test_baostock_sdk_console_chatter_cannot_corrupt_structured_cli_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Result:
        error_code = "0"
        error_msg = "success"
        fields = ["code", "code_name", "ipoDate", "outDate", "type", "status"]

        @staticmethod
        def next() -> bool:
            print("sdk-next-noise")
            return False

    class NoisySdk:
        @staticmethod
        def login() -> object:
            print("sdk-login-noise")
            return type("Login", (), {"error_code": "0", "error_msg": "success"})()

        @staticmethod
        def query_stock_basic(*, code: str) -> Result:
            assert code == ""
            print("sdk-query-noise")
            return Result()

        @staticmethod
        def logout() -> None:
            print("sdk-logout-noise")

    state = _state(tmp_path)
    provider = BaoStockReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES / "baostock"
    )
    monkeypatch.setattr(
        baostock_module.importlib, "import_module", lambda _name: NoisySdk
    )

    envelope, _ = provider.fetch("instrument.master", {}, live=True)
    captured = capsys.readouterr()

    assert envelope.complete is True
    assert captured.out == ""
    assert captured.err == ""


@pytest.mark.usefixtures("in_process_sdk")
def test_baostock_heartbeat_renews_during_blocking_sdk_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    query_started = threading.Event()
    release_query = threading.Event()

    class Result:
        error_code = "0"
        error_msg = "success"
        fields = ["code", "code_name", "ipoDate", "outDate", "type", "status"]

        @staticmethod
        def next() -> bool:
            return False

    class BlockingSdk:
        @staticmethod
        def login() -> object:
            return type("Login", (), {"error_code": "0", "error_msg": "success"})()

        @staticmethod
        def query_stock_basic(*, code: str) -> Result:
            assert code == ""
            query_started.set()
            assert release_query.wait(timeout=3)
            return Result()

        @staticmethod
        def logout() -> None:
            return None

    state = _state(tmp_path)
    second_state = StateStore(state.path, PROJECT_ROOT / "migrations")
    provider = BaoStockReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES / "baostock"
    )
    monkeypatch.setattr(
        baostock_module.importlib, "import_module", lambda _name: BlockingSdk
    )
    monkeypatch.setattr(baostock_module, "_LEASE_TTL", baostock_module.timedelta(seconds=0.2))
    monkeypatch.setattr(baostock_module, "_LEASE_HEARTBEAT_SECONDS", 0.03)
    result: list[object] = []

    worker = threading.Thread(
        target=lambda: result.append(provider.fetch("instrument.master", {}, live=True)),
        daemon=True,
    )
    worker.start()
    assert query_started.wait(timeout=2)
    time.sleep(0.5)
    now = baostock_module.datetime.now(baostock_module.UTC)
    intruder = second_state.acquire_reference_provider_lease(
        baostock_module._LEASE_KEY,
        "intruder",
        now=now,
        lease_until=now + baostock_module.timedelta(seconds=1),
    )
    release_query.set()
    worker.join(timeout=3)

    assert intruder is None
    assert len(result) == 1


def test_eastmoney_default_client_uses_browser_compatible_live_headers(tmp_path: Path) -> None:
    state = _state(tmp_path)
    provider = EastMoneyReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES / "eastmoney"
    )

    assert provider.client.headers["user-agent"].startswith("Mozilla/5.0")
    assert provider.client.headers["referer"] == "https://quote.eastmoney.com/"
    provider.client.close()


def test_eastmoney_exact_identity_uses_single_security_endpoint(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/qt/stock/get"
        assert request.url.params["secid"] == "1.600989"
        return httpx.Response(
            200,
            json={
                "rc": 0,
                "data": {
                    "f57": "600989",
                    "f58": "宝丰能源",
                    "f189": 20190516,
                },
            },
            request=request,
        )

    state = _state(tmp_path)
    provider = EastMoneyReferenceProvider(
        ObjectStore(tmp_path / "objects"),
        state,
        FIXTURES / "eastmoney",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    payload, snapshot = provider.fetch_identity("600989", Market.XSHG, live=True)

    assert payload["rc"] == 0
    assert payload["_astock_request"] == {
        "market": "XSHG",
        "symbol": "600989",
        "purpose": "INSTRUMENT_IDENTITY_EXACT",
    }
    assert snapshot.fetch_status is FetchStatus.SUCCEEDED


def test_sina_reference_recorded_identity_and_daily_are_raw_first(tmp_path: Path) -> None:
    state = _state(tmp_path)
    provider = SinaReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES / "sina"
    )

    identity, identity_snapshot = provider.fetch_identity(
        "600989", Market.XSHG, live=False
    )
    daily, daily_snapshot = provider.fetch_daily(
        "600989",
        Market.XSHG,
        "2026-08-10",
        "2026-08-12",
        live=False,
    )

    assert identity["provider_symbol"] == "sh600989"
    assert identity["name"] == "宝丰能源"
    identity_request = identity["_astock_request"]
    assert isinstance(identity_request, dict)
    assert identity_request["purpose"] == "INSTRUMENT_IDENTITY_EXACT"
    result = daily["result"]
    assert isinstance(result, dict)
    status = result["status"]
    data = result["data"]
    assert isinstance(status, dict)
    assert isinstance(data, list)
    assert status["code"] == 0
    assert len(data) == 3
    assert state.get_snapshot(identity_snapshot.snapshot_id) is not None
    assert state.get_snapshot(daily_snapshot.snapshot_id) is not None


@pytest.mark.parametrize(
    ("exception", "failure_class"),
    [
        (httpx.ConnectError("offline"), FailureClass.NETWORK),
        (httpx.ReadTimeout("slow"), FailureClass.TIMEOUT),
    ],
)
def test_eastmoney_live_transport_failures_are_classified(
    tmp_path: Path, exception: Exception, failure_class: FailureClass
) -> None:
    def fail(_request: httpx.Request) -> httpx.Response:
        raise exception

    state = _state(tmp_path)
    provider = EastMoneyReferenceProvider(
        ObjectStore(tmp_path / "objects"),
        state,
        FIXTURES / "eastmoney",
        client=httpx.Client(transport=httpx.MockTransport(fail)),
    )
    with pytest.raises(ProviderError) as raised:
        provider.fetch_master(Market.BJSE, live=True)
    assert raised.value.failure_class is failure_class


def test_incomplete_baostock_daily_uses_direct_eastmoney_not_akshare(tmp_path: Path) -> None:
    fixture_root = tmp_path / "reference"
    shutil.copytree(FIXTURES, fixture_root)
    path = fixture_root / "baostock" / "market_daily_unadjusted.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rows"] = []
    payload["complete"] = False
    payload["result_error_code"] = "NETWORK"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    state = _state(tmp_path)
    service = MarketReferenceService(
        state,
        ObjectStore(tmp_path / "objects"),
        ReferenceParquetStore(tmp_path / "parquet"),
        fixture_root,
    )

    report = service.sync_daily(
        "600519",
        Market.XSHG,
        date(2026, 7, 20),
        date(2026, 7, 22),
    )

    assert report.provider_id == "eastmoney-reference"
    assert report.status.value == "COMPLETE"
    assert "EASTMONEY_FALLBACK_USED" in report.reason_codes
    assert all("akshare" not in item.lower() for item in report.reason_codes)
    status = service.status(report.dataset_kind, report.scope_key)
    descriptor = status["release"]["canonical_files"][0]
    row = json.loads(
        pq.ParquetFile(service.parquet.root / descriptor["path"])
        .read()
        .column("record_json")
        .to_pylist()[0]
    )
    assert row["volume"] == "2500000"
    assert row["volume_unit"] == "SHARE"
    average_price = Decimal(row["amount"]) / Decimal(row["volume"])
    assert Decimal(row["low"]) <= average_price <= Decimal(row["high"])


def test_eastmoney_same_body_returns_original_persisted_snapshot(tmp_path: Path) -> None:
    state = _state(tmp_path)
    provider = EastMoneyReferenceProvider(
        ObjectStore(tmp_path / "objects"), state, FIXTURES / "eastmoney"
    )
    _, first = provider.fetch_daily(
        "600519", Market.XSHG, "2026-07-20", "2026-07-22"
    )
    _, second = provider.fetch_daily(
        "600519", Market.XSHG, "2026-07-20", "2026-07-22"
    )
    assert second == first
