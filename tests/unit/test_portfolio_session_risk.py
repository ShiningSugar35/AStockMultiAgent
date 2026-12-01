"""Frozen exchange-session and benchmark edge regressions for portfolio risk."""
from __future__ import annotations

import numpy as np
import pytest

from astock.portfolio.analytics import align_return_histories, risk_window

# October 1–8 were exchange holidays. Sep 26 was Friday.
SESSIONS = ("2025-09-25", "2025-09-26", "2025-09-29", "2025-09-30",
            "2025-10-09", "2025-10-10", "2025-10-13", "2025-10-14")


def _window(assets, benchmark, *, threshold=-0.015):
    data = align_return_histories(
        list(assets), list(assets.values()), benchmark,
        lookback_sessions=len(SESSIONS)-1, minimum_sessions=2, trading_sessions=SESSIONS,
    )
    weights = np.ones(len(assets)) / len(assets)
    return risk_window(data, weights, target=7, downside_threshold=threshold, input_versions={})


def test_scheduled_closures_are_adjacent_but_a_missing_quote_loses_both_edges():
    prices = dict(zip(SESSIONS, [100, 98, 97, 96, 97, 101, 102, 104], strict=True))
    complete = _window({"A":prices}, prices)
    assert complete.valid_return_count == 7
    assert complete.path_complete
    assert complete.max_drawdown == pytest.approx(0.04)
    sparse = {d:p for d,p in prices.items() if d != SESSIONS[2]}
    result = _window({"A":sparse}, prices)
    assert result.valid_return_count == 5
    assert result.lost_adjacent_edges_count == 2
    assert result.excluded_gap_returns_count == 1
    assert result.missing_sessions_by_asset["A"] == [SESSIONS[2]]
    gap = result.gap_returns[0]
    assert (gap.start_session, gap.end_session, gap.span_sessions) == (SESSIONS[1], SESSIONS[3], 2)
    assert gap.cumulative_return == pytest.approx(96/98-1)
    assert result.annualized_return is result.max_drawdown is result.historical_cdar_95 is None


def test_unknown_stale_marks_are_not_filled_and_the_reopening_stress_is_retained():
    observed = (SESSIONS[0], SESSIONS[1], SESSIONS[6], SESSIONS[7])
    sparse = dict(zip(observed, [100, 100, 60, 60], strict=True))
    result = _window({"A":sparse}, {})
    assert result.historical_cvar_95 == 0
    assert result.es_tail_count == 2
    assert result.gap_returns[0].span_sessions == 5
    assert result.gap_returns[0].cumulative_return == pytest.approx(-0.40)
    assert result.beta_to_benchmark is None
    assert result.annualized_tracking_error is None
    # A separate, proved daily holding valuation retains the reopening loss on its actual session.
    marked = dict(zip(SESSIONS, [100,100,100,100,100,100,60,60], strict=True))
    assert _window({"A":marked}, {}).historical_cvar_95 == pytest.approx(.4)


def test_missing_benchmark_crash_day_does_not_erase_own_loss():
    asset = dict(zip(SESSIONS, [100,100,100,50,51,51,52,52], strict=True))
    benchmark = dict(zip(SESSIONS, [100,102,99,80,82,83,85,84], strict=True))
    complete = _window({"A":asset}, benchmark)
    del benchmark[SESSIONS[3]]
    sparse = _window({"A":asset}, benchmark)
    assert complete.historical_cvar_95 == sparse.historical_cvar_95 == pytest.approx(0.5)
    assert sparse.benchmark_pair_count == 5 and sparse.valid_return_count == 7
    assert sparse.path_complete and sparse.max_drawdown == pytest.approx(.5)


@pytest.mark.parametrize(("bench","n"), [
    ([0,0,0,0,0,0,0],0),
    ([-0.015,-0.02,0,0,0,0,0],1),
    ([-0.015,-0.02,-0.04,0,0,0,0],2),
])
def test_market_down_condition_is_strict_and_keeps_signed_returns(bench, n):
    def levels(changes):
        return dict(zip(SESSIONS, np.cumprod([100., *[1+x for x in changes]]), strict=True))
    report = _window({"A":levels([0.01]*7), "B":levels([0.02]*7)}, levels(bench))
    assert len(report.market_down_dates) == n
    assert report.conditional_correlations["A:B"] is None
    assert report.conditional_sample_unstable
    assert report.conditional_mean_return == (pytest.approx(0.015) if n else None)
    assert report.conditional_common_decline_count == 0
