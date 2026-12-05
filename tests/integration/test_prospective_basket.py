"""Synthetic mechanisms in isolated stores; these observations confer no market qualification."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from astock.experiments.validation import digest
from astock.portfolio.regime_budget import ShadowRiskBudget, register_shadow_budget
from astock.schemas.market import Market
from astock.schemas.paper import CorporateActionType
from astock.schemas.prospective import ProspectiveTrialRecordRequest, ShadowBasketProtocol
from astock.schemas.shadow import ShadowArtifactReference
from astock.shadow.basket import _replay, compare_registered_basket, summarize_registered_cohorts
from astock.shadow.formal_study import ensure_default_formal_study
from tests.unit.test_phase11_prospective_governance import NOW, PROJECT_ROOT, _services
from tests.unit.test_strategy_validation import canonical_fixture, register_canonical

D = Decimal
DAYS = [date(2026, 9, day) for day in (11, 14, 15)]
CLOSE = datetime(2026, 9, 11, 7, tzinfo=UTC)
END = datetime(2026, 9, 15, 8, tzinfo=UTC)


def _market(instrument, prices, *, blocked=False, days=DAYS):
    release, _ = canonical_fixture()
    if ":" in instrument:
        market, symbol = instrument.split(":")
    else:
        symbol, market = instrument.split(".")
    sessions = []
    for index, (day, price) in enumerate(zip(days, prices, strict=True)):
        template = release.sessions[index]
        timestamp = datetime.combine(day, CLOSE.timetz())
        bar = template.bar.model_copy(update={
            "timestamp": timestamp, "symbol": symbol, "market": Market(market),
            "open": price, "high": price, "low": price, "close": price,
        })
        bench = template.benchmark.model_copy(update={"timestamp": timestamp})
        sessions.append(template.model_copy(update={
            "bar": bar, "benchmark": bench, "limit_down": D(".01"),
            "limit_up": price if blocked and index == 1 else price * 2,
        }))
    fee = release.fees[0].model_copy(update={
        "commission_rate": D(".00001"), "minimum_commission_fen": 500, "transfer_fee_rate": D(0),
        "applicable_markets": [Market(market)],
    })
    return release.model_copy(update={
        "symbol": symbol, "sessions": tuple(sessions), "fees": (fee,), "slippage_bps": D(0),
        "source_snapshot_ids": ("synthetic-basket:" + instrument,),
    })


def _budget():
    return ShadowRiskBudget(source_id="test", frozen_nav=D(10000), target_weight=D(1),
                            hard_cap_weight=D(1), gross_buy_limit=D(10000),
                            available_cash=D(10000), allow_new_positions=True)


def test_two_stock_daily_nav_and_flow_adjustment_by_hand():
    a, b = "XSHG:600000", "XSHE:000001"
    markets = {a: _market(a, list(map(D, [9, 10, 11]))),
               b: _market(b, list(map(D, [19, 20, 18])))}
    series = _replay(D(10000), {a: 100, b: 100}, _budget(), markets, DAYS, {DAYS[2]: 100000})
    entry, final = series["daily"]
    assert [f["session"] for f in series["fills"]] == [DAYS[1], DAYS[1]]
    assert {f["instrument"]: f["price_fen"] for f in series["fills"]} == {a: 1000, b: 2000}
    # ¥10,000 - 100*¥10 - 100*¥20 - 2*¥5 = ¥6,990 in cash at entry.
    assert (entry["cash_fen"], entry["equity_fen"], entry["nav_fen"]) == (699000, 300000, 999000)
    assert entry["net_return"] == D("-.001")
    # ¥1,000 opening deposit. Stocks change by +¥100 and -¥200. No terminal sale.
    assert (final["cash_fen"], final["equity_fen"], final["nav_fen"]) == (799000, 290000, 1089000)
    assert final["net_return"] == D(1089000) / D(1099000) - 1
    assert final["turnover_fen"] == 0
    assert series["quantities"] == {a: 100, b: 100}


@pytest.mark.parametrize("blocked", [False, True])
def test_precommitted_exit_marks_unsold_stock_and_charges_sell_tax_only_on_fill(blocked):
    key = "XSHG:600000"
    market = _market(key, list(map(D, [9, 10, 11])))
    if blocked:
        last = market.sessions[-1].model_copy(update={"limit_down": D(11)})
        market = market.model_copy(update={"sessions": (*market.sessions[:-1], last)})
    result = _replay(D(10000), {key: 100}, _budget(), {key: market}, DAYS, {},
                     liquidate_at_end=True)
    final = result["daily"][-1]
    if blocked:
        assert (final["cash_fen"], final["equity_fen"]) == (899500, 110000)
        assert final["fees_fen"] == 0 and result["fills"][-1]["quantity"] == 0
    else:
        # ¥1,100 gross proceeds less ¥5 commission and ¥1.10 stamp tax.
        assert final["cash_fen"] == 1008890
        assert final["equity_fen"] == 0 and final["fees_fen"] == 610
        assert result["fills"][-1]["quantity"] == -100


def test_same_session_terminal_exit_respects_t_plus_one():
    key = "XSHG:600000"
    market = _market(key, list(map(D, [9, 10, 11])))
    result = _replay(D(10000), {key: 100}, _budget(), {key: market}, DAYS[:2], {},
                     liquidate_at_end=True)
    assert result["quantities"] == {key: 100}
    assert result["fills"][-1]["reason"] == "T_PLUS_ONE"


@pytest.mark.parametrize("restriction", ["locked_limit_up", "new_cash_limit", "soft_target"])
def test_blocked_entry_never_retrofits_a_fill_on_the_rebound(restriction):
    key = "XSHG:600000"
    market = _market(key, list(map(D, [9, 10, 15])), blocked=restriction == "locked_limit_up")
    budget = _budget()
    if restriction == "new_cash_limit":
        budget = budget.model_copy(update={"new_position_limit": D(950)})
    elif restriction == "soft_target":
        budget = budget.model_copy(update={"target_weight": D(".095")})
    result = _replay(D(10000), {key: 100}, budget, {key: market}, DAYS, {})
    assert result["fills"][0]["quantity"] == 0
    assert [row["nav_fen"] for row in result["daily"]] == [1000000, 1000000]
    assert not result["quantities"] and result["total_return"] == 0


def test_market_identity_accepts_qualified_aliases_but_never_swaps_venues(tmp_path, monkeypatch):
    from astock.shadow.basket import _market_window

    monkeypatch.setattr("astock.core.state.utc_now_text", lambda: END.isoformat())
    _, service = _services(tmp_path)
    release = _market("XSHG:600000", list(map(D, [9, 10, 11])))
    artifact = register_canonical(service.state, service.objects, release)

    def window(keys):
        return _market_window(service.state, service.objects, dict.fromkeys(keys, artifact),
                              DAYS, "000300", END)

    for key in ("XSHG:600000", "600000.XSHG"):
        assert window([key])[key].symbol == "600000"
    with pytest.raises(ValueError, match="market identity"):
        window(["600000.XSHE"])
    with pytest.raises(ValueError, match="duplicate market and symbol"):
        window(["600000.XSHG", "XSHG:600000"])


def test_market_release_cannot_use_an_outcome_source_unavailable_at_evaluation(
    tmp_path, monkeypatch,
):
    from astock.schemas.evidence import SourceSnapshot
    from astock.shadow.basket import _market_window

    monkeypatch.setattr("astock.core.state.utc_now_text", lambda: END.isoformat())
    _, service = _services(tmp_path)
    state, objects = service.state, service.objects
    key = "XSHG:600000"
    release = _market(key, list(map(D, [9, 10, 11])))
    raw = objects.put_bytes(b"isolated late correction")
    snapshot = SourceSnapshot(
        snapshot_id=release.source_snapshot_ids[0], source_id="fixture", object_sha256=raw.sha256,
        fetched_at=END + timedelta(hours=1), available_to_system_at=END + timedelta(hours=1),
        mime="text/plain", byte_size=len(b"isolated late correction"),
    )
    state.register_snapshot(snapshot)
    payload = objects.put_json(release.model_dump(mode="json"))
    key_id = "StrategyCanonicalMarketRelease:" + digest(release)
    state.register_artifact(
        artifact_id=key_id, artifact_type="StrategyCanonicalMarketRelease",
        schema_version=release.schema_version, object_hash=payload.sha256,
        input_hashes=[raw.sha256],
    )
    with pytest.raises(ValueError, match="source snapshot unavailable"):
        _market_window(state, objects, {key: key_id}, DAYS, "000300", END)


def test_registered_three_arm_study_uses_frozen_receipt_and_reports_missing_markets(
    tmp_path, monkeypatch,
):
    from astock.investor_orchestration.regime import MarketRegimeService
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.schemas.evidence import SourceSnapshot
    from tests.unit.test_full_research_allocation_audit import _receipt
    from tests.unit.test_regime_risk_binding import features

    # Simulate the registry clock, retaining the real receipt, risk, allocator and NAV services.
    decision = CLOSE + timedelta(minutes=2)
    budget_time = CLOSE + timedelta(seconds=30)
    protocol_time = CLOSE + timedelta(minutes=1)
    registry_time = CLOSE
    monkeypatch.setattr("astock.core.state.utc_now_text", lambda: registry_time.isoformat())
    monkeypatch.setattr("astock.investor_orchestration.store.utc_now", lambda: CLOSE)
    monkeypatch.setattr("astock.investor_orchestration.regime.utc_now", lambda: decision)
    shadow, service = _services(tmp_path)
    study, _ = ensure_default_formal_study(shadow, now=NOW)
    config = service.register_default_config(study.study_id)
    state, objects = service.state, service.objects
    config_id = service.config_artifact_id(config.config_version)
    config_row = state.artifact_record(config_id)
    assert config_row is not None
    _, receipt = _receipt()
    receipt_ref = objects.put_json(receipt.model_dump(mode="json"))
    state.register_artifact(
        artifact_id=receipt.receipt_id, artifact_type="RecommendationResearchReceipt",
        schema_version=receipt.schema_version, object_hash=receipt_ref.sha256, input_hashes=[],
    )
    regime = MarketRegimeService(InvestorOrchestrationStore(state.path),
                                 PROJECT_ROOT / "configs/market_regime_v2.yaml")
    snapshot = regime.infer(features(as_of=CLOSE), persist=True)
    overlay = regime.overlay(snapshot, None, persist=True)
    registry_time = budget_time
    budget_id, budget_hash = register_shadow_budget(
        state, objects, decision_input_id=receipt.receipt_id, overlay_id=overlay.overlay_id,
        decision_at=budget_time, project_root=PROJECT_ROOT,
    )
    inputs = [
        ShadowArtifactReference(artifact_id=key, artifact_type=kind, object_sha256=sha,
                                available_at=budget_time if kind == "ShadowRiskBudget" else CLOSE)
        for key, kind, sha in [(receipt.receipt_id, "RecommendationResearchReceipt",
                                receipt_ref.sha256), (budget_id, "ShadowRiskBudget", budget_hash)]
    ]
    protocol = ShadowBasketProtocol(
        receipt_artifact_id=receipt.receipt_id, regime_budget_artifact_id=budget_id,
        fixed_conservative_weight=D(".5"), final_session=DAYS[-1], benchmark_id="000300",
        opening_flows_fen={DAYS[-1]: 100000}, minimum_tail_improvement=D(".005"),
        maximum_return_cost=D(".02"), created_at=protocol_time,
    )
    request = ProspectiveTrialRecordRequest.model_validate({
        "study_id": study.study_id, "research_trial_id": "basket-001",
        "funnel_event_id": "basket-1",
        "governance_config_artifact_id": config_id,
        "governance_config_object_hash": config_row["object_hash"], "decision_time": decision,
        "stage": "COMMITTEE", "outcome": "COMMITTEE_APPROVE_SIMULATION",
        "independence_unit_id": "unit-1", "cluster_ids": {"DECISION_DATE": [str(DAYS[0])]},
        "frozen_inputs": inputs, "basket_protocol": protocol, "created_at": protocol_time,
    })
    registry_time = protocol_time
    service.clock = lambda: registry_time
    trial = service.register_trial(request)
    assert budget_time < trial.registered_at == protocol_time < trial.decision_time

    # Same Shanghai date, distinct identity: a second protocol chosen after close is too late.
    registry_time = decision + timedelta(hours=7)
    with pytest.raises(ValueError, match="after the decision cutoff"):
        service.register_trial(request.model_copy(update={"funnel_event_id": "late-branch"}))
    assert service.register_trial(request) == trial  # read the earlier decision unchanged

    # Legacy late object imported into this isolated registry cannot enter a prospective replay.
    late = trial.model_copy(update={"trial_event_id": "synthetic-legacy-late",
                                    "registered_at": registry_time})
    raw = objects.put_json(late.model_dump(mode="json"))
    state.register_artifact(artifact_id=late.trial_event_id, artifact_type="ProspectiveTrialRecord",
                            schema_version=late.schema_version, object_hash=raw.sha256,
                            input_hashes=[receipt_ref.sha256, budget_hash])
    with pytest.raises(ValueError, match="after the decision cutoff"):
        compare_registered_basket(state, objects, late, {}, as_of=END, project_root=PROJECT_ROOT)

    registry_time = END
    market_ids = {}
    for valuation in receipt.valuations:
        key, price = valuation.instrument_id, valuation.current_price
        assert price is not None
        release = _market(key, [price, price, price + D(1)])
        # One synthetic provider supplies two distinct security histories.
        history = objects.put_json({
            "instrument_id": key,
            "sessions": [session.model_dump(mode="json") for session in release.sessions],
        })
        state.register_snapshot(SourceSnapshot(
            snapshot_id=release.source_snapshot_ids[0], source_id="synthetic-basket-provider",
            object_sha256=history.sha256, fetched_at=END, available_to_system_at=END,
            mime="application/json", byte_size=len(objects.get_bytes(history.sha256)),
        ))
        frozen = objects.put_json(release.model_dump(mode="json"))
        market_ids[key] = "StrategyCanonicalMarketRelease:" + digest(release)
        state.register_artifact(
            artifact_id=market_ids[key], artifact_type="StrategyCanonicalMarketRelease",
            schema_version=release.schema_version, object_hash=frozen.sha256,
            input_hashes=[history.sha256],
        )
    service.clock = lambda: END
    study_report = service.basket_study(study.study_id, {trial.trial_event_id: market_ids})
    assert study_report["failures"] == {}
    report = study_report["cohorts"][trial.trial_event_id]
    assert set(report["arms"]) == {"FULL", "FIXED_CONSERVATIVE", "THREE_REGIME"}
    for arm in report["arms"].values():
        day1, day2 = arm["daily"]
        assert day1["nav_fen"] + day1["fees_fen"] == receipt.portfolio.capital * 100
        assert day2["nav_fen"] - day1["nav_fen"] == 100000 + 100 * sum(arm["quantities"].values())
    assert report["arms"]["FULL"]["daily"][0]["equity_fen"] > 0
    assert study_report["independent_clusters"] == 1
    assert study_report["production_admission"] == "NOT_ADMITTED"
    missing = service.basket_study(study.study_id, {trial.trial_event_id: {}})
    assert missing["missing_trial_event_ids"] == [trial.trial_event_id]
    assert "entire eligible research basket" in missing["failures"][trial.trial_event_id]
    with pytest.raises(ValueError, match="frozen window"):
        compare_registered_basket(state, objects, trial, market_ids,
                                  as_of=decision, project_root=PROJECT_ROOT)

    # Different batch and unit ids still share the same stocks and dates.
    overlap = trial.model_copy(update={"trial_event_id": "second", "research_trial_id": "other",
                                       "independence_unit_id": "another"})
    stats = summarize_registered_cohorts(
        [trial, overlap], {trial.trial_event_id: report, "second": report},
        replicates=100, confidence=D(".95"), minimum_units=100, as_of=END,
    )
    assert stats["basket_trials"] == 2 and stats["independent_clusters"] == 1
    assert stats["paired_intervals"] == {}

    # Two disjoint observations, with a missing third cohort kept in the denominator.
    independent = overlap.model_copy(update={"cluster_ids": {"DECISION_DATE": ["later"]}})
    later = {
        **report, "market_releases": {"000001.XSHE": "different-frozen-release"},
        "arms": {"FULL": {"daily": [{"session": date(2026, 10, 12)}]}},
        "paired": {
            base: {key: value + D(".02") for key, value in effects.items()
                   if key in {"tail_mean_improvement", "net_return_opportunity_cost"}}
            for base, effects in report["paired"].items()
        },
    }
    third = trial.model_copy(update={"trial_event_id": "not-observed"})
    independent_stats = summarize_registered_cohorts(
        [trial, independent, third], {trial.trial_event_id: report, "second": later},
        replicates=100, confidence=D(".95"), minimum_units=100, as_of=END,
    )
    assert independent_stats["independent_clusters"] == 2
    interval = independent_stats["paired_intervals"]["FULL:tail_mean_improvement"]
    assert D(interval["estimate"]) == report["paired"]["FULL"]["tail_mean_improvement"] + D(".01")
    assert independent_stats["missing_trial_event_ids"] == ["not-observed"]

    # An unavailable artifact in one registered cohort cannot suppress the other report.
    registry_time = protocol_time
    service.clock = lambda: registry_time
    other = service.register_trial(request.model_copy(update={
        "funnel_event_id": "independent-registration", "research_trial_id": "second-batch",
    }))
    registry_time = END
    first_key = next(iter(market_ids))
    first_row = state.artifact_record(market_ids[first_key])
    assert first_row is not None
    from astock.experiments.market_evaluator import FrozenMarketRelease

    release = FrozenMarketRelease.model_validate_json(objects.get_bytes(first_row["object_hash"]))
    other_release = release.model_copy(update={"slippage_bps": D(5)})
    obj = objects.put_json(other_release.model_dump(mode="json"))
    other_market_id = "StrategyCanonicalMarketRelease:" + digest(other_release)
    state.register_artifact(
        artifact_id=other_market_id, artifact_type="StrategyCanonicalMarketRelease",
        schema_version=release.schema_version, object_hash=obj.sha256,
        input_hashes=first_row["input_hashes"],
    )
    supplied = {trial.trial_event_id: market_ids, other.trial_event_id: {
        **market_ids, first_key: other_market_id,
    }}
    other_row = state.artifact_record(other.trial_event_id)
    assert other_row is not None
    for sha in (obj.sha256, other_row["object_hash"]):
        with monkeypatch.context() as local:
            original_path = objects.path_for
            local.setattr(objects, "path_for", lambda h, sha=sha, base=original_path:
                          tmp_path / "missing-object" if h == sha else base(h))
            partial = service.basket_study(study.study_id, supplied)
        assert set(partial["cohorts"]) == {trial.trial_event_id}
        assert partial["missing_trial_event_ids"] == [other.trial_event_id]
        assert "missing basket object" in partial["failures"][other.trial_event_id]


@pytest.mark.parametrize("final_review", ["valid", "late", "different_batch"])
def test_registered_review_slots_carry_holdings_through_blocked_sale_and_reentry(
    tmp_path, monkeypatch, final_review,
):
    from astock.core.hashing import content_hash
    from astock.investor_orchestration.regime import MarketRegimeService
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.schemas.paper import CorporateActionEvent
    from tests.unit.test_full_research_allocation_audit import _receipt
    from tests.unit.test_regime_risk_binding import features

    days = [date(2026, 9, d) for d in (11, 14, 15, 16, 17)]
    now = CLOSE
    monkeypatch.setattr("astock.core.state.utc_now_text", lambda: now.isoformat())
    monkeypatch.setattr("astock.investor_orchestration.store.utc_now", lambda: now)
    monkeypatch.setattr("astock.investor_orchestration.regime.utc_now", lambda: now)
    shadow, service = _services(tmp_path)
    study, _ = ensure_default_formal_study(shadow, now=NOW)
    config = service.register_default_config(study.study_id)
    service.clock = lambda: now
    state, objects = service.state, service.objects
    regime = MarketRegimeService(InvestorOrchestrationStore(state.path),
                                 PROJECT_ROOT / "configs/market_regime_v2.yaml")
    config_id = service.config_artifact_id(config.config_version)
    cfg = state.artifact_record(config_id)
    assert cfg is not None
    slots = {day: f"review-{day}" for day in days[1:-1]}
    first, second = "600001.XSHG", "600002.XSHG"
    markets = {}
    for key in (first, second):
        prices = [D(10), D(10), D(9), D(10), D(10)] if key == second else [D(10)] * len(days)
        market = _market(key, prices, days=days)
        bars = list(market.sessions)
        if key == second:
            bars[2] = bars[2].model_copy(update={"limit_down": D(9)})
        else:
            final_bar = bars[-1].bar.model_copy(update={"volume": D(60000)})
            bars[-1] = bars[-1].model_copy(update={"bar": final_bar})
        action = CorporateActionEvent(
            event_id=key+"-dividend", symbol=market.symbol,
            event_type=CorporateActionType.CASH_DIVIDEND,
            record_date=days[1].isoformat(),
            ex_date=(days[2] if key == second else days[-1]).isoformat(),
            pay_date=days[-1].isoformat(), cash_fen=100 if key == second else 5,
            source_id="fixture", rule_version="v1",
        )
        markets[key] = market.model_copy(update={
            "sessions": tuple(bars), "corporate_actions": (action,),
        })

    def release_id(key, index, *, corrected=False):
        from astock.schemas.evidence import SourceSnapshot

        full = markets[key]
        bars = full.sessions[:index+1]
        if corrected:
            bars = (bars[0], bars[1].model_copy(update={"suspended": True}), *bars[2:])

        release = full.model_copy(update={
            "sessions": bars,
            "corporate_actions": tuple(a for a in full.corporate_actions
                                       if a.ex_date <= days[index].isoformat()),
        })
        raw = objects.put_json({
            "instrument_id": key,
            **release.model_dump(mode="json", exclude={"source_snapshot_ids"}),
        })
        snapshot_id = f"synthetic-basket-history:{raw.sha256}"
        state.register_snapshot(SourceSnapshot(
            snapshot_id=snapshot_id, source_id="synthetic-basket-provider",
            object_sha256=raw.sha256, fetched_at=now, available_to_system_at=now,
            mime="application/json", byte_size=raw.byte_size,
        ))
        release = release.model_copy(update={"source_snapshot_ids": (snapshot_id,)})
        frozen = objects.put_json(release.model_dump(mode="json"))
        artifact_id = "StrategyCanonicalMarketRelease:" + frozen.sha256
        state.register_artifact(
            artifact_id=artifact_id, artifact_type="StrategyCanonicalMarketRelease",
            schema_version=release.schema_version, object_hash=frozen.sha256,
            input_hashes=[raw.sha256],
        )
        return artifact_id

    def register(index, count, *, late=False, batch="sequence", funnel=None):
        nonlocal now
        stamp = datetime.combine(days[index], CLOSE.timetz())
        now = stamp
        monkeypatch.setattr("tests.unit.test_full_research_recommendation.NOW", stamp)
        _, receipt = _receipt(count)
        obj = objects.put_json(receipt.model_dump(mode="json"))
        state.register_artifact(
            artifact_id=receipt.receipt_id, artifact_type="RecommendationResearchReceipt",
            schema_version=receipt.schema_version, object_hash=obj.sha256, input_hashes=[],
        )
        adverse = dict(trend_score=-1., breadth_score=-1., tail_risk_score=-1.,
                       liquidity_score=-1.) if index in (1, 2) else {}
        snap = regime.infer(features(as_of=stamp, feature_snapshot_id=f"f-{index}", **adverse))
        overlay = regime.overlay(snap, {"max_total_exposure": 1, "max_single_position": 1,
                                        "minimum_cash_weight": 0})
        now += timedelta(seconds=1)
        budget_id, _ = register_shadow_budget(
            state, objects, decision_input_id=receipt.receipt_id, overlay_id=overlay.overlay_id,
            decision_at=now, project_root=PROJECT_ROOT,
        )
        refs = [receipt.receipt_id, budget_id]
        if index:
            refs.extend(release_id(key, index) for key in markets)
        now += timedelta(seconds=1)
        protocol = None if index else ShadowBasketProtocol(
            receipt_artifact_id=receipt.receipt_id, regime_budget_artifact_id=budget_id,
            fixed_conservative_weight=D(".5"), benchmark_id="000300", final_session=days[-1],
            opening_flows_fen={days[-1]: 100000},
            minimum_tail_improvement=D(0), maximum_return_cost=D(0),
            created_at=now, review_events=slots, liquidate_at_final_close=True,
        )
        if protocol:
            legacy = protocol.model_copy(update={"review_events": {}})
            raw = legacy.model_dump(mode="python")
            assert "review_events" not in raw and content_hash(raw) == content_hash(legacy)
        inputs = []
        for ref in sorted(refs):
            row = state.artifact_record(ref)
            assert row is not None
            inputs.append(ShadowArtifactReference(
                artifact_id=ref, artifact_type=row["type"], object_sha256=row["object_hash"],
                available_at=now,
            ))
        request = ProspectiveTrialRecordRequest.model_validate({
            "study_id": study.study_id, "research_trial_id": batch, "funnel_event_id": (
                funnel or slots.get(days[index], "root")
            ), "governance_config_artifact_id": config_id,
            "governance_config_object_hash": cfg["object_hash"], "decision_time": now,
            "stage": "COMMITTEE", "outcome": "COMMITTEE_APPROVE_SIMULATION",
            "independence_unit_id": "one", "cluster_ids": {"DECISION_DATE": [str(days[index])]},
            "frozen_inputs": inputs, "basket_protocol": protocol, "created_at": now,
        })
        if late:
            now += timedelta(seconds=1)
        return service.register_trial(request)

    root = register(0, 2)
    register(1, 1)
    register(2, 1)
    now = datetime.combine(days[-1], END.timetz())
    final = {key: release_id(key, 4) for key in markets}
    missing = service.basket_study(study.study_id, {root.trial_event_id: final})
    assert "missing preregistered review" in missing["failures"][root.trial_event_id]
    assert missing["missing_trial_event_ids"] == [root.trial_event_id]
    register(3, 2, late=final_review == "late",
             batch="other" if final_review == "different_batch" else "sequence")
    now = datetime.combine(days[-1], END.timetz())
    result = service.basket_study(study.study_id, {root.trial_event_id: final})
    if final_review != "valid":
        assert "late or unrelated" in result["failures"][root.trial_event_id]
        assert result["missing_trial_event_ids"] == [root.trial_event_id]
        return
    assert result["failures"] == {}
    assert result["registered_funnel_events"] == 4 and result["independent_clusters"] == 1
    cohort = result["cohorts"][root.trial_event_id]
    for arm in cohort["arms"].values():
        entry = {f["instrument"]: f["quantity"] for f in arm["fills"] if f["session"] == days[1]}
        day1, ex, interim, paid = arm["daily"]
        assert ex["dividend_receivable_fen"] == 100 * entry[second]
        assert interim["dividend_receivable_fen"] == ex["dividend_receivable_fen"]
        assert paid["dividend_receivable_fen"] == 0
        assert paid["dividend_fen"] == 5*entry[first] + 100*entry[second]
        assert ex["nav_fen"] + ex["fees_fen"] + ex["slippage_fen"] == day1["nav_fen"]
        assert all(d["nav_fen"] == d["cash_fen"] + d["equity_fen"] + d["dividend_receivable_fen"]
                   for d in arm["daily"])
        assert [r["session"] for r in arm["reviews"]] == days[2:]
        failed, exited, restored = arm["reviews"]
        assert failed["actual_quantities"][second] > 0 and failed["target_quantities"][second] == 0
        assert second not in exited["actual_quantities"]
        assert restored["actual_quantities"][second] > 0
        assert any(f.get("reason") == "MARKET_CONSTRAINT" and f["instrument"] == second
                   for f in arm["fills"] if f["session"] == days[2])
        assert any(f["quantity"] < 0 and f["fee_fen"] > 0 and f["session"] == days[3]
                   for f in arm["fills"] if f["instrument"] == second)
        assert D(failed["budget"]["current_risk_notional"]) == arm["daily"][0]["equity_fen"] / 100
        assert D(exited["budget"]["available_cash"]) == ex["cash_fen"] / 100
        assert D(exited["budget"]["current_risk_notional"]) == ex["equity_fen"] / 100
        assert D(exited["budget"]["frozen_nav"]) == ex["nav_fen"] / 100
    full = cohort["arms"]["FULL"]
    final_legs = [f for f in full["fills"] if f["instrument"] == first and f["session"] == days[-1]]
    assert sum(abs(f["quantity"]) for f in final_legs) <= 6000
    assert full["quantities"][first] > 0
    assert any(f.get("reason") == "SESSION_PARTICIPATION_LIMIT" for f in final_legs)
    changed = {**final, first: release_id(first, 4, corrected=True)}
    drift = service.basket_study(study.study_id, {root.trial_event_id: changed})
    assert "review prefix differs" in drift["failures"][root.trial_event_id]


@pytest.mark.parametrize(("payment_day", "cash_index"), [(17, 4), (19, 6)])
def test_ex_dividend_nav_and_cash_on_or_after_payment(payment_day, cash_index):
    from astock.experiments.market_evaluator import validate_release_actions
    from astock.schemas.paper import CorporateActionEvent

    days = [date(2026, 9, d) for d in (11, 14, 15, 16, 17, 18, 21)]
    key = "600000.XSHG"
    market = _market(key, [D(10), D(10), *([D(9)] * 5)], days=days)
    dividend = CorporateActionEvent(
        event_id="cash-1", symbol=market.symbol,
        event_type=CorporateActionType.CASH_DIVIDEND,
        record_date=days[1].isoformat(), ex_date=days[2].isoformat(),
        pay_date=date(2026, 9, payment_day).isoformat(), cash_fen=100,
        source_id="isolated-fixture", rule_version="dividend-v1",
    )
    market = market.model_copy(update={"corporate_actions": (dividend,)})
    with pytest.raises(ValueError, match="unsupported"):
        validate_release_actions(market, 100)
    validate_release_actions(market, 100, deferred_cash_dividends=True)
    for bad in (None, days[1].isoformat()):
        invalid = dividend.model_copy(update={"pay_date": bad})
        with pytest.raises(ValueError, match="unsupported"):
            validate_release_actions(market.model_copy(update={"corporate_actions": (invalid,)}),
                                     100, deferred_cash_dividends=True)

    budget = _budget().model_copy(update={"frozen_nav": D(1005), "available_cash": D(1005)})

    def replay(window, flows):
        return _replay(D(1005), {key: 100}, budget, {key: market}, window, flows)

    result = replay(days, {})
    for index, row in enumerate(result["daily"], 1):
        assert row["nav_fen"] == 100000  # entry commission is the only P&L
        assert row["equity_fen"] == (100000 if index == 1 else 90000)
        assert row["dividend_receivable_fen"] == (10000 if 2 <= index < cash_index else 0)
        assert row["cash_fen"] == (10000 if index >= cash_index else 0)
        if index > 1:
            assert row["net_return"] == 0
    assert result["daily"][2]["opening_equity_weight"] == D(".9")
    shortened = replay(days[:4], {})
    assert shortened["total_return"] == result["total_return"]
    assert shortened["daily"][-1]["dividend_receivable_fen"] == 10000
    with pytest.raises(ValueError, match="withdrawal cannot be funded"):
        replay(days[:4], {days[3]: -1})
    funded = replay(days, {days[cash_index]: -10000})
    assert funded["daily"][cash_index-1]["cash_fen"] == 0
