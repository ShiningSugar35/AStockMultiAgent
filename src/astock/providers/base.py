"""Provider protocol and shared HTTP response persistence."""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Protocol

import httpx
from httpx import Client as HttpxClient

from astock.core.errors import FailureClass, ProviderError
from astock.core.hashing import content_hash
from astock.core.network_ownership import owned_network_request
from astock.core.object_store import ObjectStore
from astock.core.request_budget import current_request_budget
from astock.core.source_resilience import parse_retry_after_seconds
from astock.core.state import StateStore
from astock.providers.http_resilience import HttpClientLike, configure_owned_http_client
from astock.providers.runtime import build_provider_http_client
from astock.schemas import (
    BarRequest,
    DataProviderCapability,
    MarketDataBatch,
    SourceSnapshot,
)


class MarketDataProvider(Protocol):
    provider_id: str

    def capability(self) -> DataProviderCapability: ...

    def fetch_bars(self, request: BarRequest) -> MarketDataBatch: ...


class HttpProviderBase:
    provider_id: str

    def __init__(
        self,
        object_store: ObjectStore,
        state: StateStore,
        *,
        client: HttpClientLike | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        self.object_store = object_store.bind_state(state)
        self.state = state
        self.client = client or build_provider_http_client(self.provider_id)
        self._network_timeout_seconds = float(
            getattr(self.client, "elapsed_budget_seconds", timeout_seconds)
        )
        if isinstance(self.client, HttpxClient):
            configure_owned_http_client(self.client)

    def _get(self, url: str, *, params: dict[str, str | int]) -> tuple[httpx.Response, int]:
        return self._request("GET", url, params=params)

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        data: Mapping[str, str] | None = None,
        json: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[httpx.Response, int]:
        with owned_network_request(
            self.state, getattr(self, "provider_id", "http-provider"), url,
            timeout_seconds=self._network_timeout_seconds,
        ):
            return self._owned_request(method, url, params=params, data=data, json=json,
                                       headers=headers)

    def _owned_request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int] | None = None,
        data: Mapping[str, str] | None = None,
        json: object = None,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[httpx.Response, int]:
        """Execute one bounded transport request and normalize provider failures once."""

        started = time.perf_counter()
        budget = current_request_budget()
        if budget is not None and not (
            isinstance(self.client, HttpxClient)
            or getattr(self.client, "manages_request_budget", False)
        ):
            budget.reserve_attempt()
        try:
            if budget is not None and isinstance(self.client, HttpxClient):
                response = self.client.request(
                    method,
                    url,
                    params=params,
                    data=data,
                    json=json,
                    headers=headers,
                    timeout=min(
                        [
                            budget.remaining_seconds(),
                            *[
                                value
                                for value in (
                                    self.client.timeout.connect,
                                    self.client.timeout.read,
                                    self.client.timeout.write,
                                    self.client.timeout.pool,
                                )
                                if value is not None
                            ],
                        ]
                    ),
                )
            elif json is None and headers is None:
                response = self.client.request(method, url, params=params, data=data)
            else:
                response = self.client.request(
                    method, url, params=params, data=data, json=json, headers=headers
                )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"{self.provider_id} timed out",
                failure_class=FailureClass.TIMEOUT,
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"{self.provider_id} network request failed",
                failure_class=FailureClass.NETWORK,
                retryable=True,
                details={"error_type": type(exc).__name__},
            ) from exc
        latency_ms = round((time.perf_counter() - started) * 1000)
        if response.status_code == 429:
            retry_after = response.extensions.get("astock_retry_after_seconds")
            if not isinstance(retry_after, (int, float)) or isinstance(retry_after, bool):
                retry_after = parse_retry_after_seconds(response.headers.get("Retry-After"))
            details: dict[str, object] = {"status_code": 429}
            if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool):
                details["retry_after_seconds"] = max(0, int(retry_after))
            raise ProviderError(
                f"{self.provider_id} rate limited the request",
                failure_class=FailureClass.RATE_LIMITED,
                retryable=False,
                details=details,
            )
        if response.status_code in {401, 403}:
            raise ProviderError(
                f"{self.provider_id} denied access",
                failure_class=FailureClass.ACCESS_RESTRICTED,
                retryable=False,
                details={"status_code": response.status_code},
            )
        if response.status_code >= 500:
            raise ProviderError(
                f"{self.provider_id} server error {response.status_code}",
                failure_class=FailureClass.NETWORK,
                retryable=True,
                details={"status_code": response.status_code},
            )
        if response.status_code >= 400:
            raise ProviderError(
                f"{self.provider_id} HTTP error {response.status_code}",
                failure_class=FailureClass.INVALID_RESPONSE,
                retryable=False,
                details={"status_code": response.status_code},
            )
        return response, latency_ms

    def _persist_response(self, response: httpx.Response) -> SourceSnapshot:
        now = datetime.now(UTC)
        object_ref = self.object_store.put_bytes(response.content)
        snapshot = SourceSnapshot(
            snapshot_id=f"{self.provider_id}:{object_ref.sha256}",
            source_id=self.provider_id,
            object_sha256=object_ref.sha256,
            fetched_at=now,
            available_to_system_at=now,
            source_url=str(response.request.url),
            mime=response.headers.get("content-type", "application/octet-stream").split(";")[0],
            byte_size=object_ref.byte_size,
            headers_hash=content_hash(sorted(response.headers.items())),
        )
        self.state.register_snapshot(snapshot)
        return snapshot
