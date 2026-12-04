from __future__ import annotations

import socket
import ssl
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from io import BytesIO
from typing import cast

import pytest
from pydantic import HttpUrl

from astock.core.request_budget import RequestBudgetExhausted, RequestExecutionBudget
from astock.core.source_policy_gate import SourcePolicyGate
from astock.documents.public_pdf import _configured_local_proxy, fetch_official_pdf
from astock.providers.http_resilience import observe_transport_attempts
from astock.schemas import AgentSourceProposal, SourceClass

URL = "https://www.sse.com.cn/disclosure/listedinfo/report.pdf"


def proposal(url=URL):
    return AgentSourceProposal(
        requested_capability="financial.official_document", query="official report",
        candidate_url=HttpUrl(url), expected_fact="published annual financial statements",
        preferred_source_class=SourceClass.PRIMARY_OFFICIAL_WEB, formal_use=True,
        require_complete=False, reason="bounded original evidence",
    )


def addresses(host, port, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class Response:
    def __init__(self, status=200, body=b"%PDF-1.4\n%%EOF", headers=None):
        self.status, self.body, self.headers = status, body, headers or {}
    def getheader(self, name):
        return self.headers.get(name)
    def read1(self, count):
        result, self.body = self.body[:count], self.body[count:]
        return result


class Connection:
    sock = None
    def __init__(self, response):
        self.response, self.closed, self.requests = response, False, []
    def request(self, *args, **kwargs):
        self.requests.append((args, kwargs))
    def getresponse(self):
        return self.response
    def close(self):
        self.closed = True


def test_dns_is_resolved_once_and_numeric_admitted_address_is_connected():
    resolved, connected = [], []
    connection = Connection(Response())
    def resolve(*args, **kwargs):
        resolved.append(args[0])
        return addresses(*args, **kwargs)
    def connect(host, port, address, timeout):
        connected.append(address[4][0])
        return cast(HTTPConnection, connection)
    result = fetch_official_pdf(proposal(), gate=SourcePolicyGate(), timeout_seconds=5,
                                max_bytes=1024, resolver=resolve, connector=connect)
    assert result.content.startswith(b"%PDF-")
    assert resolved == ["www.sse.com.cn"] and connected == ["93.184.216.34"]
    assert connection.closed and result.redirect_chain == (URL,)


def test_mixed_private_dns_answer_rejected_without_connection():
    calls = []
    def resolve(*args, **kwargs):
        return addresses(*args, **kwargs) + [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    def connect(*args):
        calls.append(args)
        raise AssertionError("private DNS answer must not reach a connection")
    with pytest.raises(ValueError, match="non-public"):
        fetch_official_pdf(proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                           resolver=resolve, connector=connect)
    assert calls == []


@pytest.mark.parametrize("destination", ["https://127.0.0.1/private.pdf",
                                        "https://example.com/forged.pdf"])
def test_each_redirect_is_re_admitted_and_private_or_nonofficial_hop_never_connects(destination):
    connection = Connection(Response(302, headers={"Location": destination}))
    calls = []
    def connect(*args):
        calls.append(args)
        return cast(HTTPConnection, connection)
    with pytest.raises(ValueError):
        fetch_official_pdf(proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                           resolver=addresses, connector=connect)
    assert len(calls) == 1 and connection.closed


@pytest.mark.parametrize("response", [
    Response(body=b"not PDF"),
    Response(body=b"%PDF-" + b"x" * 1024),
    Response(headers={"Content-Length": "2048"}),
])
def test_non_pdf_and_byte_budget_failure_close_owned_connection(response):
    connection = Connection(response)
    with pytest.raises(ValueError):
        fetch_official_pdf(proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                           resolver=addresses,
                           connector=lambda *args: cast(HTTPConnection, connection))
    assert connection.closed


@pytest.mark.parametrize("expired", [False, True])
def test_exhausted_request_starts_neither_dns_nor_pdf_connection(state, expired):
    budget = RequestExecutionBudget(
        state, "pdf-exhausted", datetime.now(UTC) + timedelta(seconds=-1 if expired else 30), 1,
    )
    if not expired:
        budget.reserve_attempt()
    dns, connections = [], []
    def resolve(*args, **kwargs):
        dns.append(args)
        raise AssertionError("exhausted request must not resolve DNS")
    def connect(*args):
        connections.append(args)
        raise AssertionError("exhausted request must not connect")
    with budget.bind(), pytest.raises(RequestBudgetExhausted):
        fetch_official_pdf(
            proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
            resolver=resolve, connector=connect,
        )
    assert dns == [] and connections == []



def test_redirect_checks_owned_domain_capacity_before_second_dns_or_connection():
    next_url = "https://static.sse.com.cn/disclosure/listedinfo/next.pdf"
    first = Connection(Response(302, headers={"Location": next_url}))
    admitted, resolved, connected = [], [], []

    def before_hop(url):
        admitted.append(url)
        if url == next_url:
            raise ValueError("OWNED_DOMAIN_CONCURRENCY")

    def resolve(*args, **kwargs):
        resolved.append(args[0])
        return addresses(*args, **kwargs)

    def connect(*args):
        connected.append(args[0])
        return cast(HTTPConnection, first)

    with pytest.raises(ValueError, match="OWNED_DOMAIN_CONCURRENCY"):
        fetch_official_pdf(
            proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
            resolver=resolve, connector=connect, before_hop=before_hop,
        )
    assert admitted == [URL, next_url]
    assert resolved == connected == ["www.sse.com.cn"]
    assert first.closed


def _alternate_addresses(host, port, **kwargs):
    first = addresses(host, port, **kwargs)[0]
    second = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port))
    return [first, first, second]


@pytest.mark.parametrize("attempt_limit", [1, 2])
def test_public_address_failover_respects_original_budget_and_observes_real_attempts(
    state, attempt_limit,
):
    budget = RequestExecutionBudget(
        state, f"pdf-address-failover-{attempt_limit}",
        datetime.now(UTC) + timedelta(seconds=30), attempt_limit,
    )
    resolved, connected, observed = [], [], []
    connection = Connection(Response())

    def resolve(*args, **kwargs):
        resolved.append(args[0])
        return _alternate_addresses(*args, **kwargs)

    def connect(host, port, address, timeout):
        connected.append(address[4][0])
        if len(connected) == 1:
            raise ConnectionResetError("first CDN address refused")
        return cast(HTTPConnection, connection)

    with budget.bind(), observe_transport_attempts(observed.append):
        if attempt_limit == 1:
            with pytest.raises(RequestBudgetExhausted):
                fetch_official_pdf(
                    proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                    resolver=resolve, connector=connect,
                )
        else:
            result = fetch_official_pdf(
                proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                resolver=resolve, connector=connect,
            )
            assert result.content.startswith(b"%PDF-")
            assert connection.closed and len(connection.requests) == 1
    assert resolved == ["www.sse.com.cn"]
    assert connected == ["93.184.216.34", "93.184.216.35"][:attempt_limit]
    assert observed == [False, True][:attempt_limit]
    assert budget.remaining_attempts() == 0


def test_dns_failure_is_known_transport_failure_without_reserving_attempt(state):
    budget = RequestExecutionBudget(
        state, "pdf-dns-failure", datetime.now(UTC) + timedelta(seconds=30), 2,
    )
    calls = []

    def resolve(*args, **kwargs):
        raise socket.gaierror(socket.EAI_AGAIN, "temporary resolution failure")

    def connect(*args):
        calls.append(args)
        raise AssertionError("DNS failure cannot dispatch")

    with budget.bind(), observe_transport_attempts(calls.append):
        with pytest.raises(ConnectionError, match="DNS lookup failed"):
            fetch_official_pdf(
                proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                resolver=resolve, connector=connect,
            )
    assert calls == [] and budget.remaining_attempts() == 2


def test_certificate_rejection_never_tries_another_address():
    observed, connected = [], []

    def connect(*args):
        connected.append(args[2][4][0])
        raise ssl.SSLCertVerificationError(1, "untrusted certificate")

    with observe_transport_attempts(observed.append):
        with pytest.raises(ValueError, match="TLS certificate verification failed"):
            fetch_official_pdf(
                proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                resolver=_alternate_addresses, connector=connect,
            )
    assert connected == ["93.184.216.34"] and observed == [False]


def test_truncated_pdf_exchange_is_definite_failure_not_another_get():
    connection = Connection(Response(headers={"Content-Length": "256"}))
    observed, connected = [], []

    def connect(*args):
        connected.append(args[2][4][0])
        return cast(HTTPConnection, connection)

    with observe_transport_attempts(observed.append):
        with pytest.raises(ConnectionError, match="declared length"):
            fetch_official_pdf(
                proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                resolver=_alternate_addresses, connector=connect,
            )
    assert connected == ["93.184.216.34"] and observed == [False]
    assert connection.closed and len(connection.requests) == 1


@pytest.mark.parametrize("limit", [1, 2])
def test_configured_local_proxy_fallback_uses_original_budget_and_pinned_address(
    state, monkeypatch, limit,
):
    budget = RequestExecutionBudget(
        state, f"pdf-local-proxy-{limit}", datetime.now(UTC) + timedelta(seconds=30), limit,
    )
    proxy = ("127.0.0.1", 7890)
    monkeypatch.setattr("astock.documents.public_pdf._configured_local_proxy", lambda host: proxy)
    observed, direct, tunneled = [], [], []
    connection = Connection(Response())

    def connect(host, port, address, timeout):
        direct.append((host, address[4][0]))
        raise ConnectionResetError("controlled direct route failure")

    def tunnel(host, port, address, timeout, *, proxy):
        tunneled.append((host, address[4][0], proxy))
        return cast(HTTPConnection, connection)

    monkeypatch.setattr("astock.documents.public_pdf._connect_via_local_proxy", tunnel)
    def download():
        return fetch_official_pdf(
            proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
            resolver=addresses, connector=connect, use_configured_local_proxy=True,
        )

    with budget.bind(), observe_transport_attempts(observed.append):
        if limit == 1:
            with pytest.raises(RequestBudgetExhausted):
                download()
        else:
            result = download()
            assert result.content.startswith(b"%PDF-") and connection.closed
    assert direct == [("www.sse.com.cn", "93.184.216.34")]
    assert tunneled == ([("www.sse.com.cn", "93.184.216.34", proxy)] if limit == 2 else [])
    assert observed == [False, True][:limit] and budget.remaining_attempts() == 0


@pytest.mark.parametrize("failure", ["certificate", "http403"])
def test_proxy_not_used_after_certificate_or_http_rejection(monkeypatch, failure):
    calls = []
    monkeypatch.setattr(
        "astock.documents.public_pdf._configured_local_proxy", lambda host: ("127.0.0.1", 7890),
    )

    def no_proxy(*args, **kwargs):
        calls.append(args)
        raise AssertionError("must not change route after identity or access rejection")

    def connect(*args):
        if failure == "certificate":
            raise ssl.SSLCertVerificationError(1, "untrusted certificate")
        return cast(HTTPConnection, Connection(Response(403)))

    monkeypatch.setattr("astock.documents.public_pdf._connect_via_local_proxy", no_proxy)
    with pytest.raises(ValueError):
        fetch_official_pdf(
            proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
            resolver=addresses, connector=connect, use_configured_local_proxy=True,
        )
    assert calls == []


@pytest.mark.parametrize(
    ("status", "reason"),
    [(403, "Forbidden"), (407, "Proxy Authentication Required")],
)
def test_proxy_connect_rejection_stops_all_address_failover(
    state, monkeypatch, status, reason,
):
    budget = RequestExecutionBudget(
        state, f"pdf-proxy-denial-{status}", datetime.now(UTC) + timedelta(seconds=30), 4,
    )
    proxy = ("127.0.0.1", 7890)
    monkeypatch.setattr("astock.documents.public_pdf._configured_local_proxy", lambda host: proxy)
    observed, direct, proxy_connections = [], [], []
    proxy_wire: list[bytes] = []
    unused_connection = Connection(Response())

    class RecordedProxySocket:
        closed = False

        def setsockopt(self, *_args):
            pass

        def sendall(self, data):
            proxy_wire.append(bytes(data))

        def makefile(self, mode):
            assert mode == "rb"
            return BytesIO(f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\n\r\n".encode())

        def close(self):
            self.closed = True

    proxy_socket = RecordedProxySocket()

    def connect_proxy(endpoint, *_args, **_kwargs):
        proxy_connections.append(endpoint)
        assert endpoint == proxy
        return proxy_socket

    def connect(host, port, address, timeout):
        direct.append(address[4][0])
        if len(direct) == 1:
            raise ConnectionResetError("first public address failed")
        return cast(HTTPConnection, unused_connection)

    # Exercise the real CONNECT parser and proxy helper without opening a socket.
    monkeypatch.setattr(socket, "create_connection", connect_proxy)
    with budget.bind(), observe_transport_attempts(observed.append):
        with pytest.raises(ValueError):
            fetch_official_pdf(
                proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
                resolver=_alternate_addresses, connector=connect, use_configured_local_proxy=True,
            )

    assert direct == ["93.184.216.34"] and proxy_connections == [proxy]
    assert len(proxy_wire) == 1
    assert proxy_wire[0].startswith(b"CONNECT 93.184.216.34:443 HTTP/")
    assert b"GET " not in b"".join(proxy_wire)
    assert proxy_socket.closed and unused_connection.requests == []
    assert observed == [False, True] and budget.remaining_attempts() == 2


@pytest.mark.parametrize("failure", [ConnectionResetError, TimeoutError])
def test_proxy_transport_failure_preserves_budgeted_address_failover(
    state, monkeypatch, failure,
):
    budget = RequestExecutionBudget(
        state, f"pdf-proxy-transport-{failure.__name__}",
        datetime.now(UTC) + timedelta(seconds=30), 3,
    )
    proxy = ("127.0.0.1", 7890)
    monkeypatch.setattr("astock.documents.public_pdf._configured_local_proxy", lambda host: proxy)
    observed, direct, proxy_connections = [], [], []
    connection = Connection(Response())

    def connect_proxy(endpoint, *_args, **_kwargs):
        proxy_connections.append(endpoint)
        assert endpoint == proxy
        raise failure("controlled proxy transport failure")

    def connect(host, port, address, timeout):
        direct.append(address[4][0])
        if len(direct) == 1:
            raise ConnectionResetError("first public address failed")
        return cast(HTTPConnection, connection)

    monkeypatch.setattr(socket, "create_connection", connect_proxy)
    with budget.bind(), observe_transport_attempts(observed.append):
        result = fetch_official_pdf(
            proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
            resolver=_alternate_addresses, connector=connect, use_configured_local_proxy=True,
        )

    assert result.content.startswith(b"%PDF-")
    assert direct == ["93.184.216.34", "93.184.216.35"] and proxy_connections == [proxy]
    assert connection.closed and len(connection.requests) == 1
    assert observed == [False, True, True] and budget.remaining_attempts() == 0


@pytest.mark.parametrize(
    ("value", "bypass", "expected"),
    [
        ("http://127.0.0.1:7890", False, ("127.0.0.1", 7890)),
        ("http://localhost:7890", False, ("127.0.0.1", 7890)),
        ("http://127.0.0.1:7890", True, None),
        ("http://proxy.example:7890", False, None),
        ("https://127.0.0.1:7890", False, None),
        ("http://user@127.0.0.1:7890", False, None),
        ("http://127.0.0.1:7890/path", False, None),
    ],
)
def test_only_operator_loopback_proxy_configuration_is_consumed(
    monkeypatch, value, bypass, expected,
):
    monkeypatch.setattr("astock.documents.public_pdf.proxy_bypass", lambda host: bypass)
    monkeypatch.setattr("astock.documents.public_pdf.getproxies", lambda: {"https": value})
    assert _configured_local_proxy("www.sse.com.cn") == expected


def test_redirect_after_address_failover_is_not_counted_as_retry():
    next_url = "https://static.sse.com.cn/disclosure/listedinfo/next.pdf"
    first = Connection(Response(302, headers={"Location": next_url}))
    second = Connection(Response())
    observed, connected = [], []

    def connect(host, port, address, timeout):
        connected.append((host, address[4][0]))
        if len(connected) == 1:
            raise TimeoutError("first address timed out")
        return cast(HTTPConnection, first if host == "www.sse.com.cn" else second)

    with observe_transport_attempts(observed.append):
        result = fetch_official_pdf(
            proposal(), gate=SourcePolicyGate(), timeout_seconds=5, max_bytes=1024,
            resolver=_alternate_addresses, connector=connect,
        )
    assert result.redirect_chain == (URL, next_url)
    assert observed == [False, True, False]
    assert first.closed and second.closed
