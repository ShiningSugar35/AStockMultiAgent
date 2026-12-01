"""Funded risk limits and correlation windows must replay from registered source reports."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.market_data.official_calendar import latest_expected_daily_close
from astock.schemas.market import Market
from astock.schemas.portfolio import PortfolioAnalysisRequest, PortfolioHoldingInput
from tests.integration.test_portfolio_service import _register, _service
from tests.unit.test_full_research_recommendation import _build_receipt, _request


@pytest.fixture
def funded_case(tmp_path):
    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    risk_service, _, objects = _service(tmp_path)
    research = FullResearchRecommendationService(store, objects=objects)
    request = _request("本金10万，推荐2只股票", request_id="risk-source-binding")
    markets = {"600001": Market.XSHG, "600002": Market.XSHG}
    receipt = _build_receipt(research, request, seed_markets=markets)
    assert len(receipt.portfolio.positions) == 2
    holdings = [
        PortfolioHoldingInput(
            company_id=p.instrument_id, market=markets[p.instrument_id], industry_tag=p.industry_id,
            weight=float(p.reference_price * p.target_shares / receipt.portfolio.capital),
        )
        for p in receipt.portfolio.positions
    ]
    at = max(receipt.as_of, receipt.source_snapshot.captured_at)
    analysis = PortfolioAnalysisRequest(
        portfolio_id=f"full-research:{request.request_id}", holdings=holdings, as_of=at,
        created_at=at, return_basis="PRICE_ONLY", benchmark_symbol="000300", live=False,
        lookback_sessions=250, comparison_windows=(60, 500), minimum_common_sessions=40,
    )
    report = risk_service.analyze(analysis)
    assert report.status.value == "READY" and report.metrics is not None
    return research, risk_service, receipt, analysis, report


def _attach_report(research, receipt, report, **limits):
    artifact_id = f"PortfolioAnalysisReport:{report.report_id}"
    record = research.state.artifact_record(artifact_id)
    digest = record["object_hash"]
    metrics = report.metrics
    audit = receipt.risk_audit.model_copy(update={
        "portfolio_beta": _decimal(metrics.beta_to_benchmark),
        "expected_volatility": _decimal(metrics.annualized_volatility),
        "expected_shortfall": _decimal(metrics.historical_cvar_95),
        "max_drawdown_proxy": _decimal(metrics.max_drawdown),
        "turnover": _decimal(metrics.invested_weight), "risk_windows": tuple(report.risk_windows),
        "return_basis": report.return_basis, "benchmark_symbol": report.benchmark_symbol,
        "diagnostic_codes": tuple(sorted({*report.warning_codes, *report.hard_breach_codes})),
        "source_artifact_ids": (artifact_id,), "source_object_hashes": (digest,),
    })
    contract = receipt.request_contract
    assumptions = contract.portfolio_assumptions.model_copy(update={
        "user_constraints": {**contract.portfolio_assumptions.user_constraints, **limits},
    })
    return receipt.model_copy(update={
        "risk_audit": audit, "request_contract": contract.model_copy(update={
            "portfolio_assumptions": assumptions,
        }),
        "input_artifact_hashes": {**receipt.input_artifact_hashes, artifact_id: digest},
    })


def _decimal(value):
    return Decimal(str(value)) if value is not None else None


def test_registered_funded_risk_verifies_at_seal_and_replay(funded_case):
    research, _, receipt, _, report = funded_case
    bound = _attach_report(research, receipt, report, target_annualized_volatility=1)
    sealed = research.seal_receipt(bound.model_dump())
    recovered, check = research.load_and_replay(sealed.receipt_id)
    assert check["status"] == "PASS"
    expected_id = f"PortfolioAnalysisReport:{report.report_id}"
    assert recovered.risk_audit.source_artifact_ids == (expected_id,)


@pytest.mark.parametrize("lower_statistic", [False, True])
def test_explicit_volatility_limit_cannot_be_omitted_or_hidden(funded_case, lower_statistic):
    research, _, receipt, _, report = funded_case
    assert report.metrics.annualized_volatility > .0001
    bound = _attach_report(research, receipt, report, target_annualized_volatility=.0001)
    if lower_statistic:
        bound = bound.model_copy(update={"risk_audit": bound.risk_audit.model_copy(update={
            "expected_volatility": Decimal("0.00001"),
        })})
    assert bound.risk_audit.status.value == "PASS" and not bound.risk_audit.violations
    with pytest.raises(ValueError):
        research._verify_funded_risk_audit(bound)


def test_registered_other_weights_cannot_substitute_for_funded_report(funded_case):
    research, risk_service, receipt, analysis, _ = funded_case
    holdings = [h.model_copy(update={"weight": h.weight / 2}) for h in analysis.holdings]
    other_report = risk_service.analyze(analysis.model_copy(update={"holdings": holdings}))
    bound = _attach_report(research, receipt, other_report)
    with pytest.raises(ValueError):
        research._verify_funded_risk_audit(bound)


def test_missing_measured_beta_cannot_pass_an_explicit_beta_cap(funded_case):
    research, _, receipt, _, report = funded_case
    missing = report.model_copy(update={
        "report_id": report.report_id + "-missing-beta",
        "metrics": report.metrics.model_copy(update={"beta_to_benchmark": None}),
        "risk_windows": [
            window.model_copy(update={"beta_to_benchmark": None}) for window in report.risk_windows
        ],
    })
    _register(research.state, research.objects, f"PortfolioAnalysisReport:{missing.report_id}",
              "PortfolioAnalysisReport", missing.model_dump(mode="json"))
    bound = _attach_report(research, receipt, missing, max_market_beta=1)
    assert bound.risk_audit.portfolio_beta is None
    with pytest.raises(ValueError):
        research._verify_funded_risk_audit(bound)


def test_canonical_but_older_pair_report_cannot_substitute_at_seal(funded_case):
    research, risk_service, receipt, analysis, _ = funded_case
    earlier = analysis.as_of - timedelta(days=1)
    earlier_request = analysis.model_copy(update={"as_of": earlier, "created_at": earlier})
    older = risk_service.analyze(earlier_request)
    window = next(w for w in older.risk_windows if w.target_sessions == 250)
    assert window.pair_correlations["600001|600002"] is not None
    artifact_id = f"PortfolioAnalysisReport:{older.report_id}"
    digest = research.state.artifact_record(artifact_id)["object_hash"]
    audit = {
        **receipt.portfolio.allocation_audit,
        "max_corr": "0.99", "pairwise_correlations": window.pair_correlations,
        "pairwise_source": {
            "artifact_id": artifact_id, "object_hash": digest,
            "window_input_hash": window.window_input_hash, "target_sessions": 250,
            "return_basis": older.return_basis, "as_of": earlier.isoformat(),
        },
    }
    stale = receipt.model_copy(update={
        "portfolio": receipt.portfolio.model_copy(update={"allocation_audit": audit}),
        "input_artifact_hashes": {**receipt.input_artifact_hashes, artifact_id: digest},
    })
    with pytest.raises(ValueError):
        research._verify_frozen_correlations(stale)


def _install_dated_histories(
    research, risk_service, analysis, end, monkeypatch, daily_move, *, extra_index=False,
):
    calendar = risk_service.reference.official_calendar.config
    exchange = calendar.quote_exchange(Market.XSHG, "600001")
    days = calendar.open_dates(exchange, date(2024, 1, 1), end)
    assert days is not None and len(days) >= 251
    sessions = [d.isoformat() for d in days[-501:]]
    originals = dict(risk_service._recorded_histories)
    if extra_index:
        originals["000016"] = replace(originals["000300"], company_id="000016")
    histories = {}
    for symbol, history in originals.items():
        closes = {}
        price = 100.0
        for i, day in enumerate(sessions):
            price *= 1 + daily_move(symbol, i, len(sessions))
            closes[day] = price
        release = f"dated-window-{symbol}-{end}"
        digest = _register(
            research.state, research.objects, f"market-reference:{release}",
            "MarketReferenceRelease", {"symbol": symbol, "closes": closes},
        )
        histories[symbol] = replace(
            history, release_id=release, release_object_hash=digest, closes_by_date=closes,
            trading_sessions=tuple(sessions), latest_close_fen=round(price * 100),
            cutoff_at=analysis.as_of,
        )
    monkeypatch.setattr(risk_service, "_recorded_histories", histories)


def test_short_primary_window_cannot_obscure_a_250_day_volatility_breach(funded_case, monkeypatch):
    research, risk_service, receipt, analysis, _ = funded_case

    def daily_move(_symbol, i, count):
        shock = .08 if i < count - 79 else .001
        return shock if i % 2 else -shock

    end = analysis.as_of.date() - timedelta(days=1)
    _install_dated_histories(research, risk_service, analysis, end, monkeypatch, daily_move)
    short = risk_service.analyze(analysis.model_copy(update={
        "lookback_sessions": 79, "comparison_windows": (250, 500),
    }))
    windows = {w.target_sessions: w for w in short.risk_windows}
    assert short.metrics.annualized_volatility == windows[79].annualized_volatility
    assert windows[79].annualized_volatility < .35 < windows[250].annualized_volatility
    assert [windows[n].valid_return_count for n in (79, 250, 500)] == [79, 250, 500]
    bound = _attach_report(research, receipt, short, target_annualized_volatility=.35)
    assert bound.risk_audit.status.value == "PASS"
    with pytest.raises(ValueError):
        research._verify_funded_risk_audit(bound)


def test_same_asof_250_day_report_cannot_end_a_year_before_the_decision(funded_case, monkeypatch):
    research, risk_service, receipt, analysis, _ = funded_case
    end = analysis.as_of.date() - timedelta(days=365)
    _install_dated_histories(
        research, risk_service, analysis, end, monkeypatch,
        lambda _symbol, i, _count: .004 if i % 2 else -.004,
    )
    archived = risk_service.analyze(analysis.model_copy(update={"return_end_session": end}))
    assert archived.as_of == analysis.as_of and archived.common_session_count == 250
    primary = next(w for w in archived.risk_windows if w.target_sessions == 250)
    assert date.fromisoformat(primary.end_session) <= end
    assert primary.annualized_volatility < .35
    bound = _attach_report(research, receipt, archived, target_annualized_volatility=.35)
    with pytest.raises(ValueError):
        research._verify_funded_risk_audit(bound)


def test_substituting_the_index_cannot_lower_the_mandated_market_beta(funded_case, monkeypatch):
    research, risk_service, receipt, analysis, _ = funded_case

    def daily_move(symbol, i, _count):
        move = .03 if symbol == "000016" else .01
        return move if i % 2 else -move

    end = analysis.as_of.date() - timedelta(days=1)
    _install_dated_histories(
        research, risk_service, analysis, end, monkeypatch, daily_move, extra_index=True,
    )
    mandated = risk_service.analyze(analysis)
    substituted = risk_service.analyze(analysis.model_copy(update={"benchmark_symbol": "000016"}))
    assert mandated.common_session_count == substituted.common_session_count == 250
    assert mandated.benchmark_symbol == "000300" and substituted.benchmark_symbol == "000016"
    assert substituted.metrics.beta_to_benchmark < .5 < mandated.metrics.beta_to_benchmark
    bound = _attach_report(research, receipt, substituted, max_market_beta=.5)
    with pytest.raises(ValueError):
        research._verify_funded_risk_audit(bound)


def test_latest_completed_session_and_documented_price_fallback_can_seal(funded_case, monkeypatch):
    research, risk_service, receipt, analysis, _ = funded_case
    calendar = risk_service.reference.official_calendar.config
    close = latest_expected_daily_close(calendar, Market.XSHG, analysis.as_of)
    assert close is not None
    _install_dated_histories(
        research, risk_service, analysis, close.date(), monkeypatch,
        lambda _symbol, i, _count: .004 if i % 2 else -.004,
    )
    read_prices = risk_service._history

    def history_with_unavailable_actions(symbol, market, **options):
        if market is not Market.INDEX and not options.get("price_only"):
            raise ValueError("corporate-action release unavailable for total-return risk")
        return read_prices(symbol, market, **options)

    monkeypatch.setattr(risk_service, "_history", history_with_unavailable_actions)
    request = analysis.model_copy(update={
        "benchmark_symbol": "H00300", "return_basis": "VERIFIED_GROSS_TOTAL_RETURN",
        "return_end_session": close.date(),
    })
    report = risk_service.analyze_with_price_fallback(request)
    primary = next(w for w in report.risk_windows if w.target_sessions == 250)
    assert report.status.value == "READY" and primary.valid_return_count == 250
    assert primary.end_session == close.date().isoformat()
    assert report.requested_benchmark_symbol == "H00300" and report.benchmark_symbol == "000300"
    assert report.return_basis == "PRICE_ONLY" and "PRICE_ONLY_FALLBACK" in report.warning_codes
    parents = [aid for aid in report.source_artifact_ids
               if aid.startswith("PortfolioAnalysisReport:")]
    assert len(parents) == 1
    assert research.state.artifact_record(parents[0])["object_hash"] in report.source_object_hashes
    bound = _attach_report(research, receipt, report, max_market_beta=2)
    sealed = research.seal_receipt(bound.model_dump())
    _, check = research.load_and_replay(sealed.receipt_id)
    assert check["status"] == "PASS"
