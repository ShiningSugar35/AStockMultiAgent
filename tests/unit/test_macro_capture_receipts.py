"""A repeated official fetch is a new check, not a rewrite of first visibility."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.macro import (
    MacroReleaseSpec,
    MacroWebSelection,
    OfficialMacroCaptureService,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.research.web_tools import WebToolExecutionService
from astock.schemas.policy_transmission import policy_public_fact_search
from tests.unit.test_web_tools import NOW, ROOT, host, receipt


@pytest.fixture
def service(tmp_path: Path) -> OfficialMacroCaptureService:
    state = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    state.initialize()
    return OfficialMacroCaptureService(state)


def spec() -> MacroReleaseSpec:
    return MacroReleaseSpec(
        authority="NBS",
        release_family="RECORDING_CAPTURE_TEST",
        url="https://www.stats.gov.cn/recorded-capture",
        parser="document-only",
    )


def test_identical_raw_fetches_retain_both_checks_without_rewriting_first_visibility(
    service,
) -> None:
    at = datetime.now(UTC) - timedelta(hours=2)
    first = service.capture_checked(
        spec(), recorded_content=b"<html>same official body</html>", captured_at=at
    )
    later = service.capture_checked(
        spec(),
        recorded_content=b"<html>same official body</html>",
        captured_at=at + timedelta(hours=1),
    )
    assert first.release == later.release
    assert first.release.captured_at == at
    assert first.capture_artifact_id != later.capture_artifact_id
    first_check = service.verified_capture(first.capture_artifact_id)
    later_check = service.verified_capture(later.capture_artifact_id)
    assert first_check.checked_at == at
    assert later_check.checked_at == at + timedelta(hours=1)
    assert first_check.source_hash == later_check.source_hash == first.release.source_hash
    state = StateStore(service.store.path)
    old = state.get_snapshot(first_check.source_snapshot_id)
    new = state.get_snapshot(later_check.source_snapshot_id)
    assert old is not None and new is not None
    assert old.snapshot_id != new.snapshot_id
    assert old.object_sha256 == new.object_sha256
    with service.store.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM macro_release_snapshots_v2").fetchone()[0] == 1
        )


def test_long_policy_scope_still_produces_bounded_distinct_search_requests():
    common = "适用的辖区与政策文件 " * 40
    a, b = (
        policy_public_fact_search("run", common + suffix, "预算执行 " * 400, NOW)
        for suffix in ("甲", "乙")
    )
    assert a.query is not None
    assert len(a.query) <= 240 and len(a.expected_fact) == 1000
    assert a.evidence_scope != b.evidence_scope
    assert "预算执行" in a.query
    tail = policy_public_fact_search("run", "财政", "预算 " * 600 + "哪个地区已经拨付？", NOW)
    assert tail.query is not None
    assert "哪个地区已经拨付？" in tail.query and "哪个地区已经拨付？" in tail.expected_fact


def test_host_discovered_policy_replaces_failed_endpoint_for_its_run_and_family(service):
    spec = service.spec("NBS", "latest-statistical-releases")
    moved = "https://www.stats.gov.cn/releases/moved.html"
    calls = []

    def respond(request):
        calls.append(str(request.url))
        if str(request.url) == spec.url:
            return httpx.Response(503)
        assert str(request.url) == moved
        return httpx.Response(200, headers={"content-type": "text/html"}, content=b"official body")

    state = StateStore(service.store.path)
    objects = ObjectStore(service.object_store.root)
    web = WebToolExecutionService(ROOT, state, objects, clock=lambda: NOW)
    request = policy_public_fact_search(
        "schedule-1", f"{spec.authority}/{spec.release_family}",
        "official statistical release", NOW,
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        service.http_client = client
        with pytest.raises(httpx.HTTPStatusError):
            service.capture_checked(spec, live=True)
        handoff = web.run(request, host())
        selection = MacroWebSelection("schedule-1", handoff["operation_id"], moved)
        with pytest.raises(ValueError, match="successful Web search"):
            service.capture_checked(spec, live=True, web_selection=selection)
        finished = web.complete_host(receipt(handoff, hits=[{"url": moved, "title": "release"}]))
        for wrong in (
            selection._replace(run_id="other-run"),
            selection._replace(source_url=moved + "/other"),
            selection._replace(source_url="https://www.mof.gov.cn/other"),
        ):
            with pytest.raises(ValueError):
                service.capture_checked(spec, live=True, web_selection=wrong)
        other = service.spec("NBS", "manufacturing-pmi-current")
        with pytest.raises(ValueError, match="run and release family"):
            service.capture_checked(other, live=True, web_selection=selection)
        captured = service.capture_checked(spec, live=True, web_selection=selection)
    assert calls == [spec.url, moved]
    with pytest.raises(ValueError, match="another Web search or run"):
        service.verified_capture(captured.capture_artifact_id, web_run_id="other-run")
    check = service.verified_capture(captured.capture_artifact_id, web_run_id="schedule-1")
    assert check.web_result_hash == finished["result_hash"]
    assert check.final_source_url == moved
    assert objects.get_bytes(check.source_hash) == b"official body"


def test_checked_capture_keeps_legacy_release_return_contract(service) -> None:
    at = datetime.now(UTC) - timedelta(hours=1)
    body = b"<html>recorded unchanged policy</html>"
    ordinary = service.capture(spec(), recorded_content=body, captured_at=at)
    checked = service.capture_checked(spec(), recorded_content=body, captured_at=at)
    assert ordinary == checked.release
    assert service.verified_capture(checked.capture_artifact_id).release_id == ordinary.release_id


def test_forged_receipt_family_does_not_match_its_source_capture(service) -> None:
    from astock.investor_orchestration.utils import content_hash

    at = datetime.now(UTC) - timedelta(hours=1)
    checked = service.capture_checked(
        spec(), recorded_content=b"<html>policy</html>", captured_at=at
    )
    receipt = service.verified_capture(checked.capture_artifact_id)
    wrong = receipt.model_copy(update={"release_family": "A_DIFFERENT_POLICY_SCOPE"})
    objects = ObjectStore(service.object_store.root)
    reference = objects.put_json(wrong.model_dump(mode="json"))
    identifier = f"MacroCaptureReceipt:{content_hash(wrong)}"
    state = StateStore(service.store.path)
    state.register_artifact(
        artifact_id=identifier,
        artifact_type="MacroCaptureReceipt",
        schema_version=wrong.schema_version,
        object_hash=reference.sha256,
        input_hashes=[wrong.source_hash, wrong.capture_policy_hash],
    )
    with pytest.raises(ValueError, match="capture|scope|family|lineage|identity"):
        service.verified_capture(identifier)


@pytest.mark.parametrize("operation", ["FETCH", "SEARCH"])
def test_host_official_page_reuses_text_when_local_http_is_blocked(service, monkeypatch, operation):
    from astock.schemas.web_tools import WebToolRequest

    monkeypatch.setattr("astock.investor_orchestration.macro.utc_now", lambda: NOW)
    policy = service.spec("NBS", "manufacturing-pmi-current")
    url = "https://www.stats.gov.cn/releases/pmi-october.html"
    words = (
        "2026年10月中国采购经理指数运行情况。一、中国制造业采购经理指数运行情况。"
        "2026年10月制造业采购经理指数（PMI）为50.2%。生产指数为51.1%，新订单指数为50.4%。"
    )
    state, objects = StateStore(service.store.path), ObjectStore(service.object_store.root)
    web = WebToolExecutionService(ROOT, state, objects, clock=lambda: NOW)
    request = WebToolRequest.model_validate(service.recovery_request(
        policy, "host-policy", source_url=url if operation == "FETCH" else None,
    ))
    view = web.run(request, host())
    result = web.complete_host(receipt(view, hits=[{"url": url, "content": words}]))
    calls = []

    def blocked(request):
        calls.append(str(request.url))
        raise httpx.ConnectError("local official transport is unavailable")

    with httpx.Client(transport=httpx.MockTransport(blocked)) as client:
        service.http_client = client
        selected = MacroWebSelection("host-policy", view["operation_id"], url)
        captured = service.capture_checked(policy, live=True, web_selection=selected)
    assert calls == []
    check = service.verified_capture(captured.capture_artifact_id, web_run_id="host-policy")
    assert check.web_result_hash == result["result_hash"]
    assert check.checked_at == NOW and check.capture_representation == "DERIVED_RECONSTRUCTION"
    assert objects.get_bytes(check.source_hash) == words.encode("utf-8")
    snapshot = state.get_snapshot(check.source_snapshot_id)
    assert snapshot is not None and snapshot.capture_representation == "DERIVED_RECONSTRUCTION"
    assert snapshot.mime == "text/plain" and snapshot.byte_size == len(words.encode("utf-8"))
    assert captured.release.parse_status == "PASS"
    assert {o.series_key: str(o.value) for o in captured.release.observations} == {
        "manufacturing_pmi": "50.2", "manufacturing_production_index": "51.1",
        "manufacturing_new_orders_index": "50.4",
    }
    assert "HOST_WEB_TEXT_RECONSTRUCTED_NOT_ORIGINAL_RESPONSE_BYTES" in captured.release.warnings
    # Known, directly checkable facts are usable; a page is not full-feed absence proof.
    assert service.feed_fact_coverage(check, captured.release, as_of=NOW) == "BOUNDED"


@pytest.mark.parametrize("content", ["", "   "])
def test_host_fetch_snippet_cannot_replace_the_official_page(service, monkeypatch, content):
    from astock.schemas.web_tools import WebToolRequest

    monkeypatch.setattr("astock.investor_orchestration.macro.utc_now", lambda: NOW)
    policy = service.spec("MOF", "fiscal-data-releases")
    web = WebToolExecutionService(
        ROOT, StateStore(service.store.path), ObjectStore(service.object_store.root),
        clock=lambda: NOW,
    )
    request = WebToolRequest.model_validate(service.recovery_request(
        policy, "snippet-only", source_url=policy.url,
    ))
    view = web.run(request, host())
    web.complete_host(receipt(view, hits=[{
        "url": policy.url, "snippet": "财政预算已公布，含若干金额。", "content": content,
    }]))
    with pytest.raises(ValueError, match="no page content"):
        service.capture_checked(
            policy, live=True,
            web_selection=MacroWebSelection("snippet-only", view["operation_id"], policy.url),
        )


@pytest.mark.parametrize("selected", [False, True])
def test_macro_cli_transport_failure_returns_same_run_host_recovery(
    service, monkeypatch, selected,
):
    import json

    from typer.testing import CliRunner

    from astock.investor_orchestration import cli

    policy = service.spec("NBS", "manufacturing-pmi-current")
    monkeypatch.setattr(cli, "_store", lambda _database: service.store)
    monkeypatch.setattr(cli, "OfficialMacroCaptureService", lambda _store: service)
    monkeypatch.setattr("astock.investor_orchestration.macro.utc_now", lambda: NOW)

    def unavailable(*_args, **_kwargs):
        raise httpx.ConnectError("recorded transport failure")

    monkeypatch.setattr(service, "capture_checked", unavailable)
    args = ["macro-capture", "NBS", policy.release_family, "--live", "--run-id", "same-run"]
    if selected:
        args += ["--web-operation-id", "a" * 64, "--source-url", policy.url]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "PUBLIC_FACT_MISSING" and payload["request_id"] == "same-run"
    request, = payload["web_requests"]
    assert request["request_id"] == "same-run"
    assert request["evidence_scope"] == f"NBS/{policy.release_family}"
    assert request["operation"] == ("FETCH" if selected else "SEARCH")
    assert request.get("url") == (policy.url if selected else None)
    if not selected:
        assert request["query"].startswith("site:www.stats.gov.cn ")
    assert "capture_artifact_id" not in payload
