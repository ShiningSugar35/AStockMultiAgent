"""Bounded official PDF download with DNS-pinned public destinations at every hop."""
from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies, proxy_bypass

from astock.core.request_budget import (
    RequestBudgetExhausted,
    RequestExecutionBudget,
    current_request_budget,
)
from astock.core.source_policy_gate import SourcePolicyGate
from astock.providers.http_resilience import observe_transport_dispatch, retrying_transport
from astock.schemas import AgentSourceProposal
from astock.schemas.web_tools import public_web_url


@dataclass(frozen=True)
class PublicPdfDownload:
    content: bytes
    final_url: str
    redirect_chain: tuple[str, ...]


def _connect(
    host: str, port: int, address: tuple[Any, ...], timeout: float,
) -> http.client.HTTPConnection:
    family, socktype, protocol, _, target = address
    raw = socket.socket(family, socktype, protocol)
    try:
        raw.settimeout(timeout)
        raw.connect(target)
        if raw.getpeername()[0] != target[0]:
            raise ValueError("PDF connection peer differs from the admitted address")
        secured = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise
    connection = http.client.HTTPSConnection(host, port=port, timeout=timeout)
    connection.sock = secured
    return connection


def _configured_local_proxy(host: str) -> tuple[str, int] | None:
    """Reuse only the operator's existing unauthenticated local HTTP proxy."""
    if proxy_bypass(host):
        return None
    value = getproxies().get("https")
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "http" or parsed.hostname is None
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
        ):
            return None
        address = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
        if not ipaddress.ip_address(address).is_loopback:
            return None
        return address, parsed.port or 80
    except ValueError:
        return None


def _connect_via_local_proxy(
    host: str, port: int, address: tuple[Any, ...], timeout: float, *,
    proxy: tuple[str, int],
) -> http.client.HTTPConnection:
    """CONNECT the pinned numeric public destination, then verify TLS for the original host."""
    target = address[4][0]
    if not ipaddress.ip_address(target).is_global:
        raise ValueError("PDF tunnel target is not public")
    tunnel = http.client.HTTPConnection(proxy[0], port=proxy[1], timeout=timeout)
    try:
        tunnel.set_tunnel(target, port=port)
        try:
            tunnel.connect()
        except OSError as exc:
            # HTTPConnection reports an explicit non-200 CONNECT status as OSError.
            # That policy/authentication response must not trigger address failover.
            if str(exc).startswith("Tunnel connection failed: "):
                raise ValueError("Official PDF proxy rejected CONNECT") from exc
            raise
        raw = tunnel.sock
        if raw is None:
            raise ConnectionError("Official PDF proxy did not establish a tunnel")
        secured = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        connection = http.client.HTTPSConnection(host, port=port, timeout=timeout)
        connection.sock = secured
        tunnel.sock = None
        return connection
    finally:
        tunnel.close()


def _resolve_public_addresses(
    host: str, resolver: Callable[..., list[tuple[Any, ...]]],
) -> list[tuple[Any, ...]]:
    try:
        addresses = resolver(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ConnectionError("Official PDF DNS lookup failed") from exc
    if not addresses or any(
        not ipaddress.ip_address(item[4][0]).is_global for item in addresses
    ):
        raise ValueError("Official PDF DNS resolved to a non-public destination")
    # Deduplicate without a second DNS lookup or changing resolver preference.
    return list(dict.fromkeys(addresses))


def _remaining_transport_seconds(
    started: float, timeout_seconds: float, budget: RequestExecutionBudget | None,
) -> float:
    remaining = timeout_seconds - (time.monotonic() - started)
    if remaining <= 0:
        raise TimeoutError("Official PDF elapsed budget exhausted")
    if budget is not None:
        remaining = min(remaining, budget.remaining_seconds())
        if remaining <= 0:
            raise RequestBudgetExhausted("Official PDF request budget exhausted")
    return remaining


def _connect_public_addresses(
    host: str, addresses: list[tuple[Any, ...]], *,
    started: float, timeout_seconds: float, budget: RequestExecutionBudget | None,
    connector: Callable[[str, int, tuple[Any, ...], float], http.client.HTTPConnection],
    proxy: tuple[str, int] | None = None,
) -> http.client.HTTPConnection:
    """Try admitted addresses and the configured transport within the original budget."""
    attempts = [
        (address, use_proxy)
        for address in addresses
        for use_proxy in ((False, True) if proxy is not None else (False,))
    ]
    for index, (address, use_proxy) in enumerate(attempts):
        remaining = _remaining_transport_seconds(started, timeout_seconds, budget)
        if budget is not None:
            budget.reserve_attempt()
            remaining = _remaining_transport_seconds(started, timeout_seconds, budget)
        # Leave time for alternatives without adding a second retry budget.
        connect_timeout = min(remaining, max(1.0, remaining / (len(attempts) - index)))
        with retrying_transport(index > 0):
            observe_transport_dispatch()
            try:
                if use_proxy and proxy is not None:
                    return _connect_via_local_proxy(
                        host, 443, address, connect_timeout, proxy=proxy,
                    )
                return connector(host, 443, address, connect_timeout)
            except ssl.SSLCertVerificationError as exc:
                # Never recover by weakening verification or changing the hostname.
                raise ValueError("Official PDF TLS certificate verification failed") from exc
            except (OSError, http.client.HTTPException) as exc:
                if index == len(attempts) - 1:
                    if isinstance(exc, (ConnectionError, TimeoutError)):
                        raise
                    raise ConnectionError("Official PDF connection failed") from exc
    raise ConnectionError("Official PDF has no usable public address")


def _read_pdf_body(
    connection: http.client.HTTPConnection, response: http.client.HTTPResponse, *,
    started: float, timeout_seconds: float, max_bytes: int,
    budget: RequestExecutionBudget | None,
) -> bytes:
    size = response.getheader("Content-Length")
    expected_size = int(size) if size is not None else None
    if expected_size is not None and not 0 <= expected_size <= max_bytes:
        raise ValueError("Official PDF exceeds the byte budget")
    content = bytearray()
    while True:
        remaining = timeout_seconds - (time.monotonic() - started)
        if budget is not None:
            remaining = min(remaining, budget.remaining_seconds())
        if remaining <= 0:
            raise TimeoutError("Official PDF elapsed budget exhausted")
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        chunk = response.read1(min(65536, max_bytes + 1 - len(content)))
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > max_bytes:
            raise ValueError("Official PDF exceeds the byte budget")
    if expected_size is not None and len(content) != expected_size:
        raise ConnectionError("Official PDF transfer ended before its declared length")
    if not content.lstrip().startswith(b"%PDF-"):
        raise ValueError("Official download is not a PDF")
    return bytes(content)


def fetch_official_pdf(
    proposal: AgentSourceProposal, *, gate: SourcePolicyGate,
    timeout_seconds: float, max_bytes: int, max_redirects: int = 3,
    before_hop: Callable[[str], None] | None = None,
    use_configured_local_proxy: bool = False,
    resolver: Callable[..., list[tuple[Any, ...]]] = socket.getaddrinfo,
    connector: Callable[
        [str, int, tuple[Any, ...], float], http.client.HTTPConnection
    ] = _connect,
) -> PublicPdfDownload:
    """Pinned public destinations; optional operator-configured local proxy, no credentials.

    Socket phase timeouts and elapsed checks are not a hard wall-clock claim for DNS/header
    resolution. The owning research worker supplies cancellation/deadline termination.
    """
    if not 0 < timeout_seconds <= 120 or not 1024 <= max_bytes <= 67108864:
        raise ValueError("Invalid official PDF resource bound")
    if not 0 <= max_redirects <= 5 or proposal.candidate_url is None:
        raise ValueError("Invalid official PDF redirect bound or URL")
    started = time.monotonic()
    current = str(proposal.candidate_url)
    redirects: list[str] = []
    for _ in range(max_redirects + 1):
        public_web_url(current)
        parsed = urlsplit(current)
        if parsed.scheme != "https" or parsed.hostname is None or parsed.port not in {None, 443}:
            raise ValueError("Official PDF download requires HTTPS")
        hop = AgentSourceProposal.model_validate(
            {**proposal.model_dump(), "candidate_url": current}
        )
        decision = gate.validate(hop)
        if not decision.allowed or not decision.formal_eligible:
            raise ValueError("PDF redirect left the admitted official source policy")
        if before_hop is not None:
            before_hop(current)
        budget = current_request_budget()
        if budget is not None and (
            budget.remaining_seconds() <= 0 or budget.remaining_attempts() == 0
        ):
            raise RequestBudgetExhausted("Official PDF request budget exhausted before DNS")
        _remaining_transport_seconds(started, timeout_seconds, budget)
        # Resolve once; all alternatives remain DNS-pinned and TLS-hostname verified.
        addresses = _resolve_public_addresses(parsed.hostname, resolver)
        connection = _connect_public_addresses(
            parsed.hostname, addresses, started=started, timeout_seconds=timeout_seconds,
            budget=budget, connector=connector,
            proxy=_configured_local_proxy(parsed.hostname) if use_configured_local_proxy else None,
        )
        try:
            remaining = _remaining_transport_seconds(started, timeout_seconds, budget)
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            connection.request("GET", target, headers={
                "Host": parsed.netloc, "Accept": "application/pdf",
                "Accept-Encoding": "identity", "User-Agent": "AStockMultiAgent/official-pdf",
            })
            response = connection.getresponse()
            redirects.append(current)
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                if not location:
                    raise ValueError("Official PDF redirect lacks Location")
                current = urljoin(current, location)
                if current in redirects:
                    raise ValueError("Official PDF redirect loop")
                continue
            if response.status != 200:
                raise ValueError(f"Official PDF HTTP status {response.status}")
            content = _read_pdf_body(
                connection, response, started=started, timeout_seconds=timeout_seconds,
                max_bytes=max_bytes, budget=budget,
            )
            return PublicPdfDownload(content, current, tuple(redirects))
        except RequestBudgetExhausted:
            raise
        except (OSError, http.client.HTTPException) as exc:
            # The exchange did not produce a complete PDF. This is not an
            # ambiguous persistence failure and does not justify another GET here.
            if isinstance(exc, (ConnectionError, TimeoutError)):
                raise
            raise ConnectionError("Official PDF HTTP exchange failed") from exc
        finally:
            connection.close()
    raise ValueError("Official PDF redirect budget exhausted")
