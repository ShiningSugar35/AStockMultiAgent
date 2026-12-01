"""BaoStock reference adapter with immutable raw SDK envelopes."""

from __future__ import annotations

import importlib
import json
import re
import threading
import time as monotonic_time
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from astock.core.hashing import canonical_json_bytes, content_hash
from astock.core.object_store import ObjectStore
from astock.core.project_root import resolve_project_root
from astock.core.request_budget import RequestBudgetExhausted, current_request_budget
from astock.core.state import StateStore
from astock.providers.symbols import baostock_code
from astock.schemas import BaoStockRawEnvelopeV1, FetchStatus, Market, SourceSnapshot

_SESSION_LOCK = threading.Lock()
_ALLOWED_REQUEST_KEYS = {"symbol", "market", "start", "end", "exchange", "adjustflag"}
_LEASE_KEY = "provider:baostock-reference:sdk-session"
_LEASE_TTL = timedelta(seconds=30)
_LEASE_HEARTBEAT_SECONDS = 5.0


class _SdkCleanupUnconfirmed(RuntimeError):
    """Keep the session fenced when the SDK process may still be running."""

    def __init__(self, cancellation: BaseException | None = None) -> None:
        super().__init__("SDK worker termination unconfirmed")
        self.cancellation = cancellation


class BaoStockCaptureError(ValueError):
    """A strict envelope failure whose immutable raw snapshot was retained."""

    def __init__(self, failure_code: str, snapshot: SourceSnapshot) -> None:
        super().__init__(failure_code)
        self.failure_code = failure_code
        self.snapshot = snapshot


class BaoStockReferenceProvider:
    provider_id = "baostock-reference"
    mime = "application/vnd.astock.baostock-envelope+json"

    def __init__(
        self, objects: ObjectStore, state: StateStore, fixture_root: Path, *,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.objects = objects
        self.state = state
        self.fixture_root = fixture_root.resolve()
        self.timeout_seconds = timeout_seconds

    @property
    def sdk_version(self) -> str:
        try:
            return version("baostock")
        except PackageNotFoundError:
            return "NOT_INSTALLED"

    def fetch(
        self,
        capability: str,
        request: dict[str, str],
        *,
        live: bool = False,
    ) -> tuple[BaoStockRawEnvelopeV1, SourceSnapshot]:
        safe_request = _validate_request(request)
        raw_envelope = (
            self._fetch_live_raw(capability, safe_request)
            if live
            else self._fetch_recorded_raw(capability, safe_request)
        )
        raw = canonical_json_bytes(raw_envelope)
        object_ref = self.objects.put_bytes(raw)
        snapshot_id = f"{self.provider_id}:{object_ref.sha256}"
        finished = _safe_timestamp(raw_envelope.get("request_finished_at"))
        rows = raw_envelope.get("rows")
        complete = raw_envelope.get("complete") is True
        status = FetchStatus.SUCCEEDED if complete else (
            FetchStatus.PARTIAL if isinstance(rows, list) and rows else FetchStatus.FETCH_FAILED
        )
        snapshot = SourceSnapshot(
            created_at=finished,
            snapshot_id=snapshot_id,
            source_id=self.provider_id,
            object_sha256=object_ref.sha256,
            fetched_at=finished,
            available_to_system_at=finished,
            source_url=f"baostock://{capability}",
            mime=self.mime,
            byte_size=object_ref.byte_size,
            headers_hash=content_hash(
                {
                    "sdk_version": raw_envelope.get(
                        "sdk_version", BaoStockRawEnvelopeV1.model_fields["sdk_version"].default
                    ),
                    "capability": capability,
                }
            ),
            fetch_status=status,
            capture_representation="SDK_NORMALIZED_OUTPUT",
            rights_status="PUBLIC_REFERENCE_DATA",
        )
        self.state.register_snapshot(snapshot)
        try:
            envelope = BaoStockRawEnvelopeV1.model_validate(raw_envelope)
        except ValidationError as exc:
            raise BaoStockCaptureError("BAOSTOCK_RAW_ENVELOPE_INVALID", snapshot) from exc
        return envelope, snapshot

    def _fetch_recorded_raw(
        self, capability: str, request: dict[str, str]
    ) -> dict[str, Any]:
        name = capability.replace(".", "_") + ".json"
        path = (self.fixture_root / name).resolve()
        if not path.is_relative_to(self.fixture_root) or not path.is_file():
            raise ValueError("Missing recorded BaoStock fixture")
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Recorded BaoStock fixture root must be an object")
        payload["request"] = request
        payload["created_at"] = payload.get("request_finished_at", datetime.now(UTC).isoformat())
        if (
            isinstance(payload.get("row_contexts"), list)
            and all(not item for item in payload["row_contexts"])
            and isinstance(payload.get("rows"), list)
        ):
            payload["row_contexts"] = [{} for _ in payload["rows"]]
        return payload

    def _fetch_live_raw(self, capability: str, request: dict[str, str]) -> dict[str, Any]:
        owner = uuid4().hex
        token: int | None = None
        started = datetime.now(UTC)
        budget = current_request_budget()
        timeout = (
            min(self.timeout_seconds, budget.remaining_seconds())
            if budget is not None else self.timeout_seconds
        )
        if timeout <= 0:
            raise RequestBudgetExhausted("request elapsed budget exhausted")
        deadline = monotonic_time.monotonic() + timeout
        deadline_at = started + timedelta(seconds=timeout)
        if not _SESSION_LOCK.acquire(timeout=max(0.0, deadline - monotonic_time.monotonic())):
            return _failure_envelope(self.sdk_version, capability, request, started, "LEASE_BUSY")
        try:
            while token is None and monotonic_time.monotonic() < deadline:
                now = datetime.now(UTC)
                token = self.state.acquire_reference_provider_lease(
                    _LEASE_KEY,
                    owner,
                    now=now,
                    lease_until=now + _LEASE_TTL,
                )
                if token is None:
                    remaining = max(0.0, deadline - monotonic_time.monotonic())
                    monotonic_time.sleep(min(0.05, remaining))
            if token is None:
                return _failure_envelope(
                    self.sdk_version,
                    capability,
                    request,
                    started,
                    "LEASE_BUSY",
                )

            fence = token

            def renew_once() -> bool:
                return self._renew_session(owner, fence)

            heartbeat_stop = threading.Event()
            heartbeat_lost = threading.Event()

            def heartbeat() -> None:
                while not heartbeat_stop.wait(_LEASE_HEARTBEAT_SECONDS):
                    if not renew_once():
                        heartbeat_lost.set()
                        return

            heartbeat_thread = threading.Thread(
                target=heartbeat,
                name="astock-baostock-lease-heartbeat",
                daemon=True,
            )
            heartbeat_thread.start()

            release_lease = True
            try:
                raw = self._owned_capture(capability, request, started, owner, fence, deadline_at)
                if heartbeat_lost.is_set() or not renew_once():
                    raw.update(
                        complete=False, result_error_code="LEASE_LOST",
                        result_error_message="provider lease was lost",
                    )
                return raw
            except _SdkCleanupUnconfirmed as exc:
                release_lease = False
                if exc.cancellation is not None:
                    raise exc.cancellation from None
                return _failure_envelope(
                    self.sdk_version, capability, request, started, "UNKNOWN",
                    result_code="SDK_CLEANUP_UNCONFIRMED", result_message=str(exc),
                )
            finally:
                heartbeat_stop.set()
                heartbeat_thread.join(timeout=_LEASE_HEARTBEAT_SECONDS + 1.0)
                if release_lease:
                    self.state.release_reference_provider_lease(
                        _LEASE_KEY, owner, fence, now=datetime.now(UTC),
                    )
        finally:
            _SESSION_LOCK.release()

    def _renew_session(self, owner: str, fence: int) -> bool:
        now = datetime.now(UTC)
        try:
            return self.state.renew_reference_provider_lease(
                _LEASE_KEY, owner, fence, now=now, lease_until=now + _LEASE_TTL,
            )
        except Exception:
            return False

    def _owned_capture(
        self, capability: str, request: dict[str, str], started: datetime, owner: str, fence: int,
        deadline_at: datetime,
    ) -> dict[str, Any]:
        from astock.research.process_worker import KillableResearchWorker, WorkerDeadlineError

        root = resolve_project_root(module_file=Path(__file__))
        if datetime.now(UTC) >= deadline_at:
            return _failure_envelope(self.sdk_version, capability, request, started, "LEASE_BUSY")
        budget = current_request_budget()
        if budget is not None:
            budget.reserve_attempt()
        worker = KillableResearchWorker(
            self._capture_object, (capability, request, started, owner, fence),
            deadline_at=deadline_at,
            project_root=root, scratch_root=root / ".scratchpad",
        )
        try:
            digest = worker()
        except BaseException as exc:
            cancellation = _worker_cancellation(exc)
            if not worker.cleanup_confirmed:
                raise _SdkCleanupUnconfirmed(cancellation) from exc
            if cancellation is not None:
                raise cancellation from None
            if not isinstance(exc, (WorkerDeadlineError, RuntimeError, OSError)):
                raise
            return _failure_envelope(
                self.sdk_version, capability, request, started, "UNKNOWN",
                result_code="SDK_TIMEOUT" if isinstance(exc, WorkerDeadlineError)
                else "SDK_WORKER_FAILED",
                result_message=_exception_class(exc),
            )
        if not worker.cleanup_confirmed:
            raise _SdkCleanupUnconfirmed()
        return json.loads(self.objects.get_bytes(digest))

    def _capture_object(
        self, capability: str, request: dict[str, str], started: datetime, owner: str, fence: int,
    ) -> str:
        # StateStore opens SQLite per operation. The child receives no live SQLite/SDK socket.
        raw = self._run_sdk_raw(
            capability, request, started, lambda: self._renew_session(owner, fence)
        )
        return self.objects.put_json(raw).sha256

    def _run_sdk_raw(
        self,
        capability: str,
        request: dict[str, str],
        started: datetime,
        renew: Callable[[], bool],
    ) -> dict[str, Any]:
        login_code = "NOT_RUN"
        login_message = "login was not attempted"
        result_code = "NOT_RUN"
        result_message = "query was not run"
        fields: list[str] = []
        rows: list[list[str]] = []
        row_contexts: list[dict[str, str]] = []
        complete = False
        bs: Any | None = None
        login_attempted = False
        try:
            if not renew():
                raise _SdkCaptureFailure("LEASE_LOST", "provider lease was lost")
            try:
                bs = importlib.import_module("baostock")
            except Exception as exc:
                login_code = "IMPORT_FAILED"
                login_message = _exception_class(exc)
                raise _SdkCaptureFailure(login_code, login_message) from exc
            try:
                login_attempted = True
                login = _quiet_sdk_call(bs.login)
                login_code = str(login.error_code)
                login_message = _safe_message(login.error_msg)
            except Exception as exc:
                login_code = "LOGIN_EXCEPTION"
                login_message = _exception_class(exc)
                raise _SdkCaptureFailure(login_code, login_message) from exc
            if login_code != "0":
                result_code = "LOGIN_FAILED"
                result_message = "login did not succeed"
            else:
                complete = True
                for query, context in _query_specs(bs, capability, request):
                    if not renew():
                        raise _SdkCaptureFailure("LEASE_LOST", "provider lease was lost")
                    try:
                        result = _quiet_sdk_call(query)
                    except Exception as exc:
                        raise _SdkCaptureFailure("QUERY_EXCEPTION", _exception_class(exc)) from exc
                    try:
                        result_code = str(result.error_code)
                        result_message = _safe_message(result.error_msg)
                        current_fields = [str(item) for item in result.fields]
                    except Exception as exc:
                        raise _SdkCaptureFailure(
                            "RESULT_SHAPE_EXCEPTION", _exception_class(exc)
                        ) from exc
                    if fields and current_fields != fields:
                        complete = False
                        result_code = "FIELD_DRIFT"
                        result_message = "SDK field layout changed between queries"
                        break
                    fields = current_fields
                    if result_code != "0":
                        complete = False
                        break
                    while True:
                        if not renew():
                            raise _SdkCaptureFailure("LEASE_LOST", "provider lease was lost")
                        try:
                            has_next = bool(_quiet_sdk_call(result.next))
                        except Exception as exc:
                            raise _SdkCaptureFailure(
                                "NEXT_EXCEPTION", _exception_class(exc)
                            ) from exc
                        if not has_next:
                            break
                        try:
                            row = [str(item) for item in _quiet_sdk_call(result.get_row_data)]
                        except Exception as exc:
                            raise _SdkCaptureFailure(
                                "GET_ROW_EXCEPTION", _exception_class(exc)
                            ) from exc
                        rows.append(row)
                        row_contexts.append(context)
                        if len(row) != len(fields):
                            raise _SdkCaptureFailure("ROW_WIDTH_MISMATCH", "SDK row width changed")
                    try:
                        result_code = str(result.error_code)
                        result_message = _safe_message(result.error_msg)
                    except Exception as exc:
                        raise _SdkCaptureFailure(
                            "RESULT_FINALIZE_EXCEPTION", _exception_class(exc)
                        ) from exc
                    if result_code != "0":
                        complete = False
                        break
        except _SdkCaptureFailure as exc:
            complete = False
            result_code = exc.code
            result_message = exc.safe_message
        finally:
            if bs is not None and login_attempted:
                try:
                    _quiet_sdk_call(bs.logout)
                except Exception as exc:
                    complete = False
                    result_code = "LOGOUT_FAILED"
                    result_message = _exception_class(exc)
        if not renew():
            complete = False
            result_code = "LEASE_LOST"
            result_message = "provider lease was lost"
        return {
            "schema_version": "baostock-raw-envelope-v1",
            "created_at": datetime.now(UTC).isoformat(),
            "sdk_version": self.sdk_version,
            "capability": capability,
            "request": request,
            "request_started_at": started.isoformat(),
            "request_finished_at": datetime.now(UTC).isoformat(),
            "login_error_code": login_code,
            "login_error_message": login_message,
            "result_error_code": result_code,
            "result_error_message": result_message,
            "fields": fields,
            "rows": rows,
            "row_contexts": row_contexts,
            "complete": complete,
        }


def _worker_cancellation(error: BaseException) -> BaseException | None:
    """A cleanup failure in the worker's finally block can mask its cancellation."""
    from astock.research.process_worker import WorkerCancelledError

    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if not isinstance(current, Exception) or isinstance(current, WorkerCancelledError):
            return current
        if current.__context__ is not None:
            pending.append(current.__context__)
        if current.__cause__ is not None:
            pending.append(current.__cause__)
    return None


def _quiet_sdk_call(action: Callable[[], Any]) -> Any:
    """Prevent third-party SDK console chatter from corrupting structured CLI output."""

    stdout = StringIO()
    stderr = StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        return action()


class _SdkCaptureFailure(Exception):
    def __init__(self, code: str, safe_message: str) -> None:
        super().__init__(code)
        self.code = code
        self.safe_message = safe_message


def _query_specs(
    bs: Any, capability: str, request: dict[str, str]
) -> list[tuple[Callable[[], Any], dict[str, str]]]:
    symbol = request.get("symbol")
    market = Market(request["market"]) if request.get("market") else None
    code = baostock_code(symbol, market) if symbol and market else None
    if capability == "instrument.master":
        return [(lambda: bs.query_stock_basic(code=code or ""), {})]
    if capability == "market.calendar":
        return [(
            lambda: bs.query_trade_dates(start_date=request["start"], end_date=request["end"]),
            {},
        )]
    if capability == "market.daily_unadjusted":
        if request.get("adjustflag", "3") != "3":
            raise _SdkCaptureFailure("INVALID_QUERY", "daily query requires adjustflag=3")
        if not code:
            raise _SdkCaptureFailure("INVALID_QUERY", "daily query requires an instrument")
        return [(
            lambda: bs.query_history_k_data_plus(
                code,
                "date,code,open,high,low,close,preclose,volume,amount,adjustflag,tradestatus,isST",
                start_date=request["start"],
                end_date=request["end"],
                frequency="d",
                adjustflag="3",
            ),
            {},
        )]
    if capability == "corporate_actions.structured_hint":
        if not code:
            raise _SdkCaptureFailure(
                "INVALID_QUERY", "corporate-action query requires an instrument"
            )
        start_year = int(request["start"][:4])
        end_year = int(request["end"][:4])
        return [
            (
                lambda year=year: bs.query_dividend_data(
                    code=code, year=str(year), yearType="report"
                ),
                {"report_period": str(year)},
            )
            for year in range(start_year, end_year + 1)
        ]
    raise _SdkCaptureFailure("UNSUPPORTED_CAPABILITY", "unsupported capability")


def _failure_envelope(
    sdk_version: str,
    capability: str,
    request: dict[str, str],
    started: datetime,
    code: str,
    *,
    result_code: str = "NOT_RUN",
    result_message: str = "query was not run",
) -> dict[str, Any]:
    finished = datetime.now(UTC)
    return {
        "schema_version": "baostock-raw-envelope-v1",
        "created_at": finished.isoformat(),
        "sdk_version": sdk_version,
        "capability": capability,
        "request": request,
        "request_started_at": started.isoformat(),
        "request_finished_at": finished.isoformat(),
        "login_error_code": code,
        "login_error_message": "worker did not return login status" if code == "UNKNOWN"
        else "provider session unavailable",
        "result_error_code": result_code,
        "result_error_message": result_message,
        "fields": [],
        "rows": [],
        "row_contexts": [],
        "complete": False,
    }


def _safe_timestamp(value: object) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(UTC)
    except ValueError:
        pass
    return datetime.now(UTC)


def _validate_request(request: dict[str, str]) -> dict[str, str]:
    if set(request).difference(_ALLOWED_REQUEST_KEYS):
        raise ValueError("BaoStock request contains a forbidden field")
    result = {str(key): str(value) for key, value in request.items()}
    for value in result.values():
        if len(value) > 64 or re.search(r"(?i)(cookie|token|secret|password|profile)", value):
            raise ValueError("Unsafe BaoStock request value")
    return result


def _safe_message(value: object) -> str:
    text = str(value)[:256]
    return re.sub(
        r"(?i)(token|cookie|secret|password)\s*[=:]\s*[^\s;,]+",
        r"\1=[REDACTED]",
        text,
    )


def _exception_class(exc: Exception) -> str:
    return type(exc).__name__[:128]


__all__ = ["BaoStockCaptureError", "BaoStockReferenceProvider"]
