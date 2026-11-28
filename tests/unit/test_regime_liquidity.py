"""Liquidity diagnostics on recorded controls; no observed market performance."""
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from astock.core.hashing import content_hash, sha256_bytes
from astock.core.metric_registry import LIQUIDITY_AMIHUD, LIQUIDITY_COMMONALITY
from astock.investor_orchestration.regime_features import (
    LiquiditySeriesAudit,
    RegimeFeatureBuilder,
    RegimeFeaturePolicy,
)
from astock.investor_orchestration.regime_liquidity import (
    LiquiditySeriesSpec,
    _daily_impacts,
    amihud_per_million_cny,
    liquidity_commonality_leave_one_out,
)
from astock.schemas.evidence import SourceSnapshot
from astock.schemas.reference_data import ReferenceDatasetKind
from astock.technical.registered import load_daily_release
from tests.integration.test_strategy_canonical_assembly import (
    DAYS,
    complete_action_parent,
    native_inputs,
)

ROOT = Path(__file__).resolve().parents[2]


def spec(**changes):
    calendar = ROOT / "configs/official_trading_calendar.yaml"
    fields = dict(
        series_id="impact", instrument_id="XSHG:600001", metric="AMIHUD",
        minimum_amount_cny=1000, minimum_observations=3, window=3, scale=1, direction=-1,
        metric_definition_hash=LIQUIDITY_AMIHUD.definition_hash,
        calendar_sha256=sha256_bytes(calendar.read_bytes()),
    )
    return LiquiditySeriesSpec.model_validate({**fields, **changes})


def test_amihud_has_return_per_million_units_and_floors_small_denominators():
    for amount in (Decimal(0), Decimal(-1), Decimal(99), Decimal("NaN")):
        assert amihud_per_million_cny(
            Decimal(".01"), amount, minimum_amount_cny=Decimal(100),
        ) is None
    assert amihud_per_million_cny(Decimal("-.02"), Decimal(2_000_000),
                                  minimum_amount_cny=Decimal(100)) == .01
    assert amihud_per_million_cny(Decimal(0), Decimal(100),
                                  minimum_amount_cny=Decimal(100)) == 0


def test_commonality_excludes_the_target_and_keeps_the_same_peers_in_a_pair():
    dates = [date(2026, 6, 1) + timedelta(days=i) for i in range(6)]
    traces = {
        name: dict(zip(dates, levels, strict=True))
        for name, levels in {
            "self": [10, 210, 310, 610, 810, 910],
            "peer1": [10, 8, 7, 4, 2, 1], "peer2": [10, 8, 7, 4, 2, 1],
        }.items()
    }

    def correlate():
        return liquidity_commonality_leave_one_out("self", traces, dates, minimum_observations=3)

    corr, count = correlate()
    assert count == 5 and corr == pytest.approx(-1)
    previous = traces["peer2"].pop(dates[-2])
    assert dates[-1] in traces["peer2"]
    assert correlate() == (None, 3)  # enough older pairs, but no latest paired change
    traces["peer2"][dates[-2]] = previous
    del traces["peer2"][dates[2]]
    corr, count = correlate()
    assert count == 3 and corr == pytest.approx(-1)
    traces["peer2"].pop(dates[-1])
    assert correlate() == (None, 2)
    for name in ("peer1", "peer2"):
        traces[name] = dict.fromkeys(dates, 10)
    assert correlate() == (None, 5)


def test_liquidity_series_cannot_relabel_the_metric_or_include_itself():
    with pytest.raises(ValueError, match="definition hash"):
        spec(metric_definition_hash="0" * 64)
    with pytest.raises(ValueError, match="exclude"):
        spec(metric="LEAVE_ONE_OUT_COMMONALITY",
             metric_definition_hash=LIQUIDITY_COMMONALITY.definition_hash,
             peer_ids=("XSHG:600001", "XSHG:600002"))


def test_builder_uses_verified_raw_amount_and_action_window_and_registered_reconstruction(tmp_path):
    state, objects, reference, request = complete_action_parent(native_inputs(tmp_path))
    _, bars, daily_id, _ = load_daily_release(state, objects, request.daily_release_id, limit=10)
    assert request.corporate_action_release_id is not None
    action_id = "market-reference:" + request.corporate_action_release_id
    series = spec()
    policy = RegimeFeaturePolicy(version="recorded-impact", history_tier="ENRICHED_HISTORY",
                                 series=(series,))
    builder = RegimeFeatureBuilder(state, objects, policy)

    def build(ids, at=request.as_of):
        return builder.build(as_of=at, artifact_ids_by_series={"impact": ids})

    missing_action = build([daily_id]).series_audits[0]
    assert isinstance(missing_action, LiquiditySeriesAudit)
    assert missing_action.reason_code == "ACTION_COVERAGE_UNAVAILABLE"
    assert build([daily_id, action_id]).snapshot.liquidity_score is None  # no amount fields
    recorded = [bar.model_copy(update={"amount": Decimal(1_000_000)}) for bar in bars]
    # Publish a distinct, explicitly synthetic amount observation/revision.
    later = request.as_of + timedelta(seconds=1)
    raw = objects.put_json({"fixture": "changed-amount",
                            "raw_session_amounts_cny": [str(bar.amount) for bar in recorded]})
    source = SourceSnapshot(
        snapshot_id="amount-fixture:" + raw.sha256, source_id="recorded-amount",
        object_sha256=raw.sha256, byte_size=raw.byte_size, fetched_at=later,
        available_to_system_at=later, created_at=later, mime="application/json",
    )
    state.register_snapshot(source)
    recorded = [bar.model_copy(update={
        "source_snapshot_id": source.snapshot_id, "available_to_system_at": later,
        "observation_id": content_hash({
            "source": source.snapshot_id, "original": bar.observation_id,
        }),
    }) for bar in recorded]
    updated = reference._release(
        command="recorded-amount", dataset_kind=ReferenceDatasetKind.DAILY_UNADJUSTED,
        scope_key="XSHG:600001", provider_id="recorded-amount",
        raw_snapshot_ids=[source.snapshot_id], records=recorded,
        requested_start=DAYS[0], requested_end=DAYS[-1], available_at=later,
        complete=True, reasons=[],
    )
    assert updated.release_id is not None
    daily_id = "market-reference:" + updated.release_id
    future = build([daily_id, action_id], request.as_of)
    future_audit = future.series_audits[0]
    assert isinstance(future_audit, LiquiditySeriesAudit)
    assert future_audit.reason_code == "RAW_DAILY_PANEL_INCOMPLETE"
    assert daily_id not in future_audit.source_artifact_ids
    report = build([daily_id, action_id], later)
    audit = report.series_audits[0]
    assert audit.status == "READY" and audit.observation_count == 3
    assert audit.raw_transformed_value is not None
    assert audit.raw_transformed_value == pytest.approx(float(Decimal(".1") / Decimal("10.3")))
    assert audit.normalized_value == pytest.approx(-audit.raw_transformed_value)
    assert RegimeFeatureBuilder.load_registered(state, objects, builder.register(report)) == report

    # A later official revision visible at the same cutoff cannot replace a frozen parent.
    _, _, _, revision = complete_action_parent(
        (state, objects, reference, request.model_copy(update={"as_of": later})), in_window=True,
    )
    head = state.get_market_reference_release("CORPORATE_ACTION", series.instrument_id, as_of=later)
    assert head is not None
    assert head["release_id"] == revision.corporate_action_release_id
    assert head["release_id"] != request.corporate_action_release_id
    assert build([daily_id, action_id], later) == report

    common = spec(series_id="peers", metric="LEAVE_ONE_OUT_COMMONALITY",
                  metric_definition_hash=LIQUIDITY_COMMONALITY.definition_hash,
                  peer_ids=("XSHG:600002", "XSHG:600003"))
    enriched = RegimeFeatureBuilder(state, objects, policy.model_copy(update={
        "series": (series, common),
    })).build(as_of=later, artifact_ids_by_series={"impact": [daily_id, action_id]})
    assert enriched.snapshot.family_coverage["liquidity"] == .5
    assert enriched.snapshot.liquidity_score is None

    excluded = _daily_impacts(recorded, DAYS, {DAYS[3]}, Decimal(1000))
    assert DAYS[3] not in excluded and DAYS[4] in excluded
    gap = _daily_impacts(recorded[:2] + recorded[3:], DAYS, set(), Decimal(1000))
    assert DAYS[2] not in gap and DAYS[3] not in gap
