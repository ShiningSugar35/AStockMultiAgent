"""Recorded policy transport repair through the normal pending scheduled checkpoint."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from astock.investor_orchestration.macro import MacroWebSelection, OfficialMacroCaptureService
from astock.investor_orchestration.scheduled import scheduled_preflight_id
from astock.investor_orchestration.scheduled_input_coverage import ScheduledInputFamily
from astock.investor_orchestration.scheduled_preparation import ScheduledSourcePreparationService
from astock.investor_orchestration.scheduled_semantic_worker import ScheduledSemanticWorkService
from astock.research.web_tools import WebToolExecutionService
from astock.schemas.web_tools import WebToolRequest
from tests.unit.test_scheduled_preparation import ROOT, Clock, _pending
from tests.unit.test_web_tools import host, receipt


def test_failed_feed_repairs_same_bucket_without_refetching_independent_originals(
    tmp_path, monkeypatch,
):
    start = datetime(2026, 11, 18, 6, tzinfo=UTC)
    clock = Clock(start)
    monkeypatch.setattr("astock.investor_orchestration.macro.utc_now", clock)
    monkeypatch.setattr("astock.investor_orchestration.scheduled.utc_now", clock)
    store, wake = _pending(tmp_path, wake=start - timedelta(minutes=1))
    moved = "https://www.stats.gov.cn/releases/moved-policy.html"
    broken_item = moved.replace('moved-policy', 'not-a-statistical-release')
    parsed_item = moved.replace("moved-policy", "pmi-observation")
    calls = []
    macro = OfficialMacroCaptureService(store)
    nbs = macro.spec("NBS", "latest-statistical-releases")
    mof = macro.spec("MOF", "fiscal-data-releases")
    pmi = macro.spec("NBS", "manufacturing-pmi-current")
    monkeypatch.setattr(macro, "specs", lambda: (nbs, mof, pmi))

    def transport(request):
        url = str(request.url)
        calls.append(url)
        if url == nbs.url:
            return httpx.Response(503)
        if url in {pmi.url, parsed_item}:
            # The original fixed URL returns a genuine, already parsed, but obsolete release.
            month = 8 if url == pmi.url else 10
            body = (
                f"2026年{month}月中国采购经理指数运行情况。一、中国制造业采购经理指数运行情况。"
                f"2026年{month}月制造业采购经理指数（PMI）为50.2%。生产指数为51.1%，新订单指数为50.4%。"
            )
            return httpx.Response(
                200, headers={"content-type": "text/html; charset=utf-8"}, content=body.encode(),
            )
        assert url in {moved, mof.url, broken_item}
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=b"official release",
        )

    with httpx.Client(transport=httpx.MockTransport(transport)) as client:
        macro.http_client = client
        service = ScheduledSourcePreparationService(store, now=clock, macro_capture=macro)
        monkeypatch.setattr(service, "_subjects", lambda request, at: {
            domain: ("XSHG:600519",) for domain in request.domains
        })
        args = wake.binding_id, wake.schedule_bucket
        before = service.prepare_pending(
            *args, live=True, families=(ScheduledInputFamily.POLICIES,),
        )
        stale, = store.macro_releases(authority="NBS", release_family=pmi.release_family)
        assert stale.parse_status == "PASS"
        assert {
            macro._normalize_period(o.observation_period) for o in stale.observations
        } == {"2026-08"}
        worker = ScheduledSemanticWorkService(store)
        binding, policy = worker._binding_policy(before.request)
        assert binding.binding_id == wake.binding_id
        old_map = worker._report_map(before.request)
        old_request = worker._investor_request(before.request, policy, ("XSHG:600519",), old_map)
        frozen = worker.preflight.build(old_request)
        pending = service.policy_recovery_actions(before.request)
        def capture_hit(action, spec, url):
            public = WebToolRequest.model_validate(action)
            assert public.request_id == wake.run_id
            assert public.evidence_scope == f"{spec.authority}/{spec.release_family}"
            now = clock()
            web = WebToolExecutionService(ROOT, service.state, service.objects, clock=lambda: now)
            view = web.run(public, host(observed_at=now, expires_at=now + timedelta(minutes=5)))
            hit = web.complete_host(receipt(view, observed_at=now, hits=[{"url": url}]))
            assert hit["billing"] == "INCLUDED" and hit["formal_use_allowed"] is False
            selected = MacroWebSelection(
                wake.run_id, view["operation_id"], hit["results"][0]["url"],
            )
            return macro.capture_checked(spec, live=True, web_selection=selected)

        recovery_requests = pending["web_requests"]
        assert isinstance(recovery_requests, list)
        assert all(isinstance(item, dict) for item in recovery_requests)
        actions = {item["evidence_scope"]: item for item in recovery_requests}
        assert len(actions) == 2
        nbs_scope = f"NBS/{nbs.release_family}"
        pmi_scope = f"NBS/{pmi.release_family}"
        capture = capture_hit(actions[nbs_scope], nbs, moved)
        broken = capture_hit(actions[pmi_scope], pmi, broken_item)
        assert broken.release.parse_status == "FAILED"
        bound = (capture.capture_artifact_id, broken.capture_artifact_id)
        after = service.prepare_pending(*args, live=False, policy_captures=bound)
        assert after.interval_start == before.interval_start
        assert after.interval_end == before.interval_end
        assert after.request.run_id == before.request.run_id
        assert after.evidence_cutoff > before.evidence_cutoff
        partial = service.policy_recovery_actions(after.request)["web_requests"]
        assert isinstance(partial, list)
        assert all(isinstance(item, dict) for item in partial)
        assert [item["evidence_scope"] for item in partial] == [pmi_scope]
        new_request = worker._investor_request(
            after.request, policy, ("XSHG:600519",), worker._report_map(after.request),
        )
        assert new_request.request_id == scheduled_preflight_id(
            store, wake.run_id, after.evidence_cutoff,
        )
        assert new_request.request_id != old_request.request_id
        assert worker.preflight.build(new_request).as_of == after.evidence_cutoff
        old_preflight = store.get_preflight_for_request(old_request.request_id)
        assert old_preflight is not None
        assert old_preflight.receipt_id == frozen.receipt_id
        expected_calls = [nbs.url, mof.url, pmi.url, moved, broken_item]
        assert calls == expected_calls
        reports = [service.audit.verify_registered(key) for key in after.source_report_ids]
        new = {report.request.domain: report for report in reports}
        for key in before.source_report_ids:
            old = service.audit.verify_registered(key)
            new_report = new[old.request.domain]
            assert set(new_report.request.policy_capture_artifact_ids) == {
                *old.request.policy_capture_artifact_ids, capture.capture_artifact_id,
            }
            assert new_report.reviewable and new_report.checks[0].checked_through is None
            assert old.artifact_id != new_report.artifact_id
        checkpoint = store.get_scheduled_checkpoint(*args)
        assert checkpoint is not None
        assert checkpoint["request"].source_coverage_artifact_ids == after.source_report_ids
        repeated = service.prepare_pending(*args, live=False, policy_captures=bound)
        assert repeated.request == after.request and calls == expected_calls
        current_item = capture_hit(partial[0], pmi, parsed_item)
        assert current_item.release.parse_status == "PASS"
        assert {
            macro._normalize_period(o.observation_period) for o in current_item.release.observations
        } == {"2026-10"}
        last = service.prepare_pending(
            *args, live=False, policy_captures=(current_item.capture_artifact_id,),
        )
        assert service.policy_recovery_actions(last.request) == {}
        for key in last.source_report_ids:
            report = service.audit.verify_registered(key)
            check = report.checks[0]
            assert report.reviewable and check.checked_through is None
            assert check.reason == "BOUNDED_POLICY_SOURCES" and not check.missing_policy_families
        with pytest.raises(ValueError):
            service.prepare_pending(*args, live=False, policy_captures=("missing-capture",))


@pytest.mark.parametrize("prior_edition", [False, True])
def test_host_page_repairs_blocked_policy_without_retrying_local_http(
    tmp_path, monkeypatch, prior_edition,
):
    start = datetime(2026, 11, 18, 6, tzinfo=UTC)
    clock = Clock(start)
    monkeypatch.setattr("astock.investor_orchestration.macro.utc_now", clock)
    monkeypatch.setattr("astock.investor_orchestration.scheduled.utc_now", clock)
    store, wake = _pending(tmp_path, wake=start - timedelta(minutes=1))
    macro = OfficialMacroCaptureService(store)
    policy = macro.spec("NBS", "manufacturing-pmi-current")
    monkeypatch.setattr(macro, "specs", lambda: (policy,))
    calls = []

    def blocked(request):
        calls.append(str(request.url))
        raise httpx.ConnectError("recorded local official transport failure")

    with httpx.Client(transport=httpx.MockTransport(blocked)) as client:
        macro.http_client = client
        service = ScheduledSourcePreparationService(store, now=clock, macro_capture=macro)
        monkeypatch.setattr(service, "_subjects", lambda request, at: {
            domain: ("XSHG:600519",) for domain in request.domains
        })
        before = service.prepare_pending(
            wake.binding_id, wake.schedule_bucket, live=True,
            families=(ScheduledInputFamily.POLICIES,),
        )
        search_requests = service.policy_recovery_actions(before.request)["web_requests"]
        assert isinstance(search_requests, list)
        search, = search_requests
        assert isinstance(search, dict)
        assert search["query"].startswith("site:www.stats.gov.cn ")
        url = "https://www.stats.gov.cn/releases/current-policy.html"
        body = (
            "2026年10月中国采购经理指数运行情况。一、中国制造业采购经理指数运行情况。"
            "2026年10月制造业采购经理指数（PMI）为50.2%。生产指数为51.1%，新订单指数为50.4%。"
        )
        prior_capture = None
        if prior_edition:
            # A separately captured raw response can share the host page's exact bytes.
            transport = httpx.MockTransport(lambda _: httpx.Response(
                200, content=body.encode(),
                headers={"content-type": "text/plain; charset=utf-8"},
            ))
            with httpx.Client(transport=transport) as prior_client:
                prior_capture = OfficialMacroCaptureService(
                    store, http_client=prior_client,
                ).capture_checked(policy.model_copy(update={"url": url}), live=True)
        request = WebToolRequest.model_validate({
            **search, "operation": "FETCH", "query": None, "url": url,
        })
        now = clock()
        web = WebToolExecutionService(ROOT, service.state, service.objects, clock=lambda: now)
        view = web.run(request, host(observed_at=now, expires_at=now + timedelta(minutes=5)))
        web.complete_host(receipt(view, observed_at=now, hits=[{
            "url": url, "content": body,
        }]))
        capture = macro.capture_checked(
            policy, live=True,
            web_selection=MacroWebSelection(wake.run_id, view["operation_id"], url),
        )
        if prior_capture is not None:
            assert prior_capture.release.source_hash == capture.release.source_hash
            assert prior_capture.release.capture_mode == capture.release.capture_mode == "LIVE"
            assert prior_capture.release.capture_policy_hash != capture.release.capture_policy_hash
            with pytest.raises(ValueError, match="ambiguous macro release source"):
                store.macro_release_by_source(
                    authority=policy.authority, release_family=policy.release_family,
                    source_hash=capture.release.source_hash,
                )
        after = service.prepare_pending(
            wake.binding_id, wake.schedule_bucket, live=False,
            policy_captures=(capture.capture_artifact_id,),
        )
    assert calls == [policy.url]
    assert after.request.run_id == before.request.run_id
    assert after.interval_start == before.interval_start
    assert after.interval_end == before.interval_end
    assert service.policy_recovery_actions(after.request) == {}
    check = macro.verified_capture(capture.capture_artifact_id, web_run_id=wake.run_id)
    assert check.capture_representation == "DERIVED_RECONSTRUCTION"
    for key in after.source_report_ids:
        report = service.audit.verify_registered(key)
        assert report.reviewable and report.checks[0].reason == "BOUNDED_POLICY_SOURCES"
        assert not report.checks[0].missing_policy_families
        assert report.checks[0].checked_through is None
