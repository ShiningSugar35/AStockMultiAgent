"""CURRENT event coverage uses the real acquisition boundary without changing request time."""
from datetime import timedelta
from pathlib import Path

import pytest

from astock.core.state import StateStore
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.schemas.full_research import FullResearchComponentType, NewsEventResearchPack
from tests.unit.test_full_research_recommendation import _build_receipt, _request, _sources


@pytest.fixture(scope="module")
def receipt():
    service = FullResearchRecommendationService()
    return _build_receipt(service, _request("推荐1只股票", request_id="current-event-clock"))


def test_current_news_coverage_tracks_later_acquisition_boundary(receipt):
    end = receipt.as_of + timedelta(hours=1)
    current = receipt.model_copy(update={
        "source_snapshot": receipt.source_snapshot.model_copy(update={"captured_at": end}),
        "news_coverage": receipt.news_coverage.model_copy(update={"as_of": end}),
    })
    current._validate_news_coverage()
    assert (
        current.request_contract.resource_started_at
        == receipt.request_contract.resource_started_at
    )
    assert current.as_of == receipt.as_of


def test_current_event_coverage_cannot_silently_keep_the_question_time(receipt):
    current = receipt.model_copy(update={
        "source_snapshot": receipt.source_snapshot.model_copy(update={
            "captured_at": receipt.as_of + timedelta(hours=1),
        }),
    })
    with pytest.raises(ValueError, match="source cutoff"):
        current._validate_news_coverage()


def test_historical_event_window_cannot_advance_with_later_capture(receipt):
    end = receipt.as_of + timedelta(hours=1)
    historical = receipt.model_copy(update={
        "request_contract": receipt.request_contract.model_copy(update={
            "current_recommendation": False,
        }),
        "source_snapshot": receipt.source_snapshot.model_copy(update={"captured_at": end}),
        "news_coverage": receipt.news_coverage.model_copy(update={"as_of": end}),
    })
    with pytest.raises(ValueError, match="source cutoff"):
        historical._validate_news_coverage()


@pytest.fixture
def registered_service(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    StateStore(store.path, Path(__file__).resolve().parents[2] / "migrations").migrate()
    service = FullResearchRecommendationService(store)
    _sources(service)
    return service


def _with_registered_pack(service, receipt, *, offset=timedelta()):
    cutoff = max(receipt.as_of, receipt.source_snapshot.captured_at)
    as_of = cutoff + offset
    announced = receipt.news_events[0].model_copy(update={
        "created_at": cutoff - timedelta(minutes=10),
        "event_timestamp": cutoff + timedelta(days=30),
        "summary": "公司已公告新条款，下月生效",
    })
    pack = NewsEventResearchPack(
        instrument_id=receipt.candidate_universe[0], created_at=as_of, as_of=as_of,
        events=(announced,), coverage=receipt.news_coverage.model_copy(update={"as_of": as_of}),
    )
    record = service.register_component(
        FullResearchComponentType.EVENT_RESEARCH, pack.model_dump(mode="json"),
    )
    inputs = {**receipt.input_artifact_hashes, record["artifact_id"]: record["object_hash"]}
    assert receipt.portfolio.allocation_audit
    return receipt.model_copy(update={"news_events": pack.events, "input_artifact_hashes": inputs})


def test_bound_future_effective_event_accepts_already_available_announcement(
    registered_service, receipt,
):
    bound = _with_registered_pack(registered_service, receipt)
    cutoff = max(bound.as_of, bound.source_snapshot.captured_at)
    assert bound.news_events[0].created_at < cutoff < bound.news_events[0].event_timestamp
    registered_service._verify_receipt_news_lineage(bound)


@pytest.mark.parametrize("change", ["summary", "created_at", "omission", "duplicate"])
def test_same_id_event_substitution_or_set_change_breaks_bound_pack(
    registered_service, receipt, change,
):
    bound = _with_registered_pack(registered_service, receipt)
    event = bound.news_events[0]
    substitutions = {
        "summary": (event.model_copy(update={"summary": "未公告的重大变更"}),),
        "created_at": (
            event.model_copy(update={"created_at": event.created_at - timedelta(days=1)}),
        ),
        "omission": (),
        "duplicate": (event, event),
    }
    altered = bound.model_copy(update={"news_events": substitutions[change]})
    with pytest.raises(ValueError, match="news event content"):
        registered_service._verify_receipt_news_lineage(altered)


def test_bound_pack_must_exist_at_the_frozen_cutoff(registered_service, receipt):
    too_late = _with_registered_pack(registered_service, receipt, offset=timedelta(microseconds=1))
    with pytest.raises(ValueError, match="news pack source cutoff"):
        registered_service._verify_receipt_news_lineage(too_late)


@pytest.mark.parametrize("wrong_binding", ["missing", "digest", "type"])
def test_declared_typed_pack_cannot_downgrade_to_manifest(
    registered_service, receipt, wrong_binding,
):
    bound = _with_registered_pack(registered_service, receipt)
    bindings = dict(bound.input_artifact_hashes)
    pack_id = next(key for key in bindings if key.startswith("NewsEventResearchPack:"))
    real_hash = bindings.pop(pack_id)
    if wrong_binding == "digest":
        bindings[pack_id] = "0" * 64
    else:
        invalid_id = "NewsEventResearchPack:" + "a" * 64
        bindings[invalid_id] = real_hash
        if wrong_binding == "type":
            assert registered_service.state is not None
            registered_service.state.register_artifact(
                artifact_id=invalid_id, artifact_type="FullResearchTestInput",
                schema_version="v1", object_hash=real_hash, input_hashes=[],
            )
    with pytest.raises(ValueError, match="news pack hash|declared news input"):
        registered_service._verify_receipt_news_lineage(
            bound.model_copy(update={"input_artifact_hashes": bindings})
        )


@pytest.mark.parametrize("problem", ["unknown_source", "late_capture"])
def test_manifest_fallback_requires_identified_available_source(receipt, problem):
    service = FullResearchRecommendationService()
    event = receipt.news_events[0]
    cutoff = max(receipt.as_of, receipt.source_snapshot.captured_at)
    sources = tuple(
        source.model_copy(update={"available_to_system_at": cutoff + timedelta(seconds=1)})
        if problem == "late_capture" and source.source_id == event.source_id else source
        for source in receipt.source_manifest
    )
    if problem == "unknown_source":
        event = event.model_copy(update={"source_id": "absent"})
    events = (event,)
    updated = receipt.model_copy(update={"source_manifest": sources, "news_events": events})
    with pytest.raises(ValueError, match="frozen source"):
        service._verify_receipt_news_lineage(updated)
    historical = updated.model_copy(update={
        "portfolio": updated.portfolio.model_copy(update={"allocation_audit": {}}),
    })
    service._verify_receipt_news_lineage(historical)
