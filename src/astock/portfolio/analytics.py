"""Pure numerical portfolio analytics with no storage, network, or ledger access."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import pairwise
from math import fsum, sqrt
from typing import Any

import numpy as np
from sklearn.cluster import AgglomerativeClustering
from sklearn.covariance import LedoitWolf

from astock.core.hashing import content_hash
from astock.schemas.portfolio import GapReturn, PortfolioRiskWindow

_ANNUALIZATION = 252.0
_WEIGHT_TOLERANCE = 1e-10


@dataclass(frozen=True, slots=True)
class AlignedPortfolioData:
    company_ids: list[str]
    asset_returns: np.ndarray
    benchmark_returns: np.ndarray
    common_session_count: int
    covariance: np.ndarray
    correlation: np.ndarray
    sessions: tuple[str, ...] = ()
    all_asset_edges: np.ndarray | None = None
    all_benchmark_edges: np.ndarray | None = None
    return_dates: tuple[str, ...] = ()
    missing_sessions: dict[str, list[str]] = field(default_factory=dict)
    gap_returns: tuple[GapReturn, ...] = ()

    @property
    def path_complete(self) -> bool:
        return not self.sessions or self.common_session_count == len(self.sessions) - 1



@dataclass(frozen=True, slots=True)
class PortfolioRiskStatistics:
    annualized_return: float | None
    annualized_volatility: float
    annualized_downside_deviation: float
    beta_to_benchmark: float | None
    annualized_tracking_error: float | None
    max_drawdown: float | None
    historical_var_95: float
    historical_cvar_95: float
    historical_cdar_95: float | None
    concentration_hhi: float
    effective_number_of_positions: float
    max_abs_pair_correlation: float
    risk_contribution_fractions: np.ndarray


def align_return_histories(
    company_ids: list[str],
    close_histories: list[dict[str, float]],
    benchmark_closes: dict[str, float],
    *,
    lookback_sessions: int,
    minimum_sessions: int,
    trading_sessions: tuple[str, ...],
) -> AlignedPortfolioData:
    if not company_ids or len(company_ids) != len(close_histories):
        raise ValueError("portfolio asset identities and histories must correspond")
    if tuple(sorted(set(trading_sessions))) != trading_sessions:
        raise ValueError("exchange sessions must be ordered and unique")
    sessions = trading_sessions[-(lookback_sessions + 1) :]
    missing = {}
    gaps = []
    for company, history in [*zip(company_ids, close_histories, strict=True),
                             ("BENCHMARK", benchmark_closes)]:
        observed = [i for i, day in enumerate(sessions) if day in history]
        values = [history[sessions[i]] for i in observed]
        if any(not np.isfinite(value) or value <= 0 for value in values):
            raise ValueError("portfolio closes must be finite and positive")
        missing[company] = [day for day in sessions if day not in history]
        for before, after in pairwise(observed):
            if after - before > 1:
                start, end = sessions[before], sessions[after]
                gaps.append(GapReturn(asset=company, start_session=start, end_session=end,
                                      span_sessions=after - before,
                                      cumulative_return=history[end] / history[start] - 1))
    def daily_edges(history: dict[str, float]) -> np.ndarray:
        return np.asarray([
            history[b] / history[a] - 1 if a in history and b in history else np.nan
            for a, b in pairwise(sessions)
        ])

    full_assets = np.column_stack([daily_edges(history) for history in close_histories])
    full_benchmark = daily_edges(benchmark_closes)
    valid = np.all(np.isfinite(full_assets), axis=1)
    asset_returns = full_assets[valid]
    benchmark_returns = full_benchmark[valid]
    if len(asset_returns) < max(2, minimum_sessions):
        raise ValueError("portfolio has insufficient common point-in-time sessions")
    if asset_returns.shape[1] == 1:
        variance = float(np.var(asset_returns[:, 0], ddof=1))
        covariance = np.array([[max(variance, 1e-12)]], dtype=float)
        correlation = np.array([[1.0]], dtype=float)
    else:
        covariance = np.asarray(LedoitWolf().fit(asset_returns).covariance_, dtype=float)
        correlation = np.asarray(
            np.nan_to_num(
                np.corrcoef(asset_returns, rowvar=False),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            ),
            dtype=float,
        )
        np.fill_diagonal(correlation, 1.0)
    return AlignedPortfolioData(
        company_ids=company_ids,
        asset_returns=asset_returns,
        benchmark_returns=benchmark_returns,
        common_session_count=asset_returns.shape[0],
        sessions=sessions,
        return_dates=tuple(day for day, ok in zip(sessions[1:], valid, strict=True) if ok),
        all_asset_edges=full_assets,
        all_benchmark_edges=full_benchmark,
        missing_sessions=missing,
        gap_returns=tuple(gaps),
        covariance=covariance,
        correlation=correlation,
    )


def portfolio_risk_statistics(
    aligned: AlignedPortfolioData,
    weights: np.ndarray,
) -> PortfolioRiskStatistics:
    """Evaluate daily constant-weight research returns, not an account NAV history.

    Weights are fractions of total NAV; uninvested cash has zero return. Do not
    renormalize the risky sleeve. The initial NAV of one anchors drawdowns but is
    not an additional daily observation for CDaR, VaR, or annualization.
    """
    invested = float(weights.sum())
    if invested <= 0:
        raise ValueError("portfolio weights require positive invested exposure")
    portfolio_returns = aligned.asset_returns @ weights
    benchmark_returns = aligned.benchmark_returns
    variance = float(weights @ aligned.covariance @ weights)
    annualized_volatility = sqrt(max(variance, 0.0) * _ANNUALIZATION)
    downside = np.minimum(portfolio_returns, 0.0)
    annualized_downside_deviation = float(
        sqrt(max(float(np.mean(downside**2)), 0.0) * _ANNUALIZATION)
    )
    pairs = np.isfinite(benchmark_returns)
    paired_portfolio = portfolio_returns[pairs]
    paired_benchmark = benchmark_returns[pairs]
    beta = benchmark_beta(paired_portfolio, paired_benchmark)
    tracking_error = (
        float(np.std(paired_portfolio - paired_benchmark, ddof=1) * sqrt(_ANNUALIZATION))
        if len(paired_benchmark) >= 2 else None
    )
    annualized_return = max_drawdown = cdar95 = None
    if aligned.path_complete:
        cumulative = np.cumprod(1.0 + portfolio_returns)
        annualized_return = float(cumulative[-1] ** (_ANNUALIZATION / len(cumulative)) - 1)
        running_peak = np.maximum(1.0, np.maximum.accumulate(cumulative))
        drawdowns = 1.0 - cumulative / running_peak
        max_drawdown = float(np.max(drawdowns))
        drawdown_tail = drawdowns[drawdowns >= np.quantile(drawdowns, 0.95)]
        cdar95 = float(drawdown_tail.mean())
    quantile = float(np.quantile(portfolio_returns, 0.05))
    tail = portfolio_returns[portfolio_returns <= quantile]
    var95 = max(0.0, -quantile)
    cvar95 = max(0.0, -float(tail.mean()) if tail.size else var95)
    normalized = weights / invested
    hhi = float(np.sum(normalized**2))
    effective_n = 1.0 / hhi if hhi > 0 else 0.0
    if len(weights) > 1:
        off_diag = aligned.correlation.copy()
        np.fill_diagonal(off_diag, 0.0)
        max_corr = float(np.max(np.abs(off_diag)))
    else:
        max_corr = 0.0
    marginal = aligned.covariance @ weights
    contributions = weights * marginal
    total_risk = float(contributions.sum())
    fractions = (
        contributions / total_risk
        if abs(total_risk) > 1e-15
        else np.zeros_like(weights)
    )
    return PortfolioRiskStatistics(
        annualized_return=annualized_return,
        annualized_volatility=annualized_volatility,
        annualized_downside_deviation=annualized_downside_deviation,
        beta_to_benchmark=beta,
        annualized_tracking_error=tracking_error,
        max_drawdown=max_drawdown,
        historical_var_95=var95,
        historical_cvar_95=cvar95,
        historical_cdar_95=cdar95,
        concentration_hhi=hhi,
        effective_number_of_positions=effective_n,
        max_abs_pair_correlation=max_corr,
        risk_contribution_fractions=fractions,
    )


def benchmark_beta(returns: np.ndarray, benchmark: np.ndarray) -> float | None:
    mask = np.isfinite(benchmark) & np.isfinite(returns)
    if mask.sum() < 2:
        return None
    matched = benchmark[mask]
    variance = float(np.var(matched, ddof=1))
    if variance < 1e-15:
        return None
    return float(np.cov(returns[mask], matched, ddof=1)[0, 1]) / variance


def _pair_correlation(sample: np.ndarray) -> float | None:
    if len(sample) < 2 or np.any(np.ptp(sample, axis=0) <= 1e-14):
        return None
    return float(np.clip(np.corrcoef(sample.T)[0, 1], -1.0, 1.0))


def risk_window(
    aligned: AlignedPortfolioData, weights: np.ndarray, *, target: int,
    downside_threshold: float, input_versions: dict[str, Any],
) -> PortfolioRiskWindow:
    stats = portfolio_risk_statistics(aligned, weights)
    returns = aligned.asset_returns @ weights
    # Prices are decimal observations. Ignore machine epsilon around strict threshold equality.
    benchmark = aligned.benchmark_returns
    down = (benchmark < downside_threshold) & ~np.isclose(
        benchmark, downside_threshold, atol=1e-14, rtol=0,
    )
    sample = aligned.asset_returns[down]
    full = aligned.all_asset_edges
    full_benchmark = aligned.all_benchmark_edges
    assert full is not None and full_benchmark is not None
    stress_days = (full_benchmark < downside_threshold) & ~np.isclose(
        full_benchmark, downside_threshold, atol=1e-14, rtol=0,
    )
    pairs = {}
    conditional = {}
    pair_counts = {}
    conditional_counts = {}
    for i, left in enumerate(aligned.company_ids):
        for j in range(i + 1, len(aligned.company_ids)):
            right = aligned.company_ids[j]
            name = "|".join(sorted((left, right)))
            values = full[:, [i, j]]
            valid_pair = np.all(np.isfinite(values), axis=1)
            pair = values[valid_pair]
            conditioned = values[valid_pair & stress_days]
            pair_counts[name] = len(pair)
            conditional_counts[name] = len(conditioned)
            pairs[name] = _pair_correlation(pair)
            conditional[f"{left}:{right}"] = _pair_correlation(conditioned)
    return PortfolioRiskWindow(
        target_sessions=target, start_session=aligned.sessions[0], end_session=aligned.sessions[-1],
        valid_return_count=len(returns), benchmark_pair_count=int(np.isfinite(benchmark).sum()),
        es_tail_count=int((returns <= np.quantile(returns, .05)).sum()),
        path_complete=aligned.path_complete, missing_sessions_by_asset=aligned.missing_sessions,
        lost_adjacent_edges_count=len(aligned.sessions) - 1 - len(returns),
        excluded_gap_returns_count=len(aligned.gap_returns), gap_returns=list(aligned.gap_returns),
        annualized_volatility=stats.annualized_volatility,
        historical_cvar_95=stats.historical_cvar_95,
        beta_to_benchmark=stats.beta_to_benchmark,
        annualized_tracking_error=stats.annualized_tracking_error,
        annualized_return=stats.annualized_return, max_drawdown=stats.max_drawdown,
        historical_cdar_95=stats.historical_cdar_95, downside_threshold=downside_threshold,
        market_down_dates=[d for d, use in zip(aligned.return_dates, down, strict=True) if use],
        conditional_mean_return=float(returns[down].mean()) if down.any() else None,
        conditional_common_decline_count=int(np.all(sample < 0, axis=1).sum()),
        pair_correlations=pairs, pair_sample_counts=pair_counts,
        conditional_pair_sample_counts=conditional_counts,
        conditional_correlations=conditional, conditional_sample_unstable=len(sample) < 5,
        signed_risk_contributions=dict(zip(
            aligned.company_ids, stats.risk_contribution_fractions.tolist(), strict=True,
        )),
        window_input_hash=content_hash({"versions": input_versions, "target": target,
                                       "sessions": aligned.sessions, "edges": aligned.return_dates,
                                       "threshold": downside_threshold,
                                       "weights": weights.tolist()}),
    )


def minimum_variance_weights(covariance: np.ndarray) -> np.ndarray:
    n = covariance.shape[0]
    weights = np.full(n, 1.0 / n, dtype=float)
    largest = max(float(np.linalg.eigvalsh(covariance).max()), 1e-12)
    step = 1.0 / (2.0 * largest)
    for _ in range(1000):
        candidate = project_simplex(weights - step * (2.0 * covariance @ weights))
        if float(np.linalg.norm(candidate - weights, ord=1)) < 1e-10:
            weights = candidate
            break
        weights = candidate
    return weights


def project_simplex(values: np.ndarray) -> np.ndarray:
    vector = np.asarray(values, dtype=float)
    ordered = np.sort(vector)[::-1]
    cumulative = np.cumsum(ordered)
    condition = ordered - (cumulative - 1.0) / (np.arange(len(vector)) + 1) > 0
    indices = np.nonzero(condition)[0]
    if not len(indices):
        return np.full(len(vector), 1.0 / len(vector), dtype=float)
    rho = int(indices[-1])
    theta = float((cumulative[rho] - 1.0) / (rho + 1))
    return np.maximum(vector - theta, 0.0)


def hierarchical_risk_weights(aligned: AlignedPortfolioData) -> np.ndarray:
    """Average-linkage tree risk allocation, not canonical HRP serial bisection.

    Distance is sqrt((1-correlation)/2); each dendrogram branch gets inverse
    cluster variance, using inverse-diagonal variance within that cluster.
    The historical API name stays compatible without claiming standard HRP.
    """
    n = len(aligned.company_ids)
    if n == 1:
        return np.ones(1, dtype=float)
    if n == 2:
        variances = np.maximum(np.diag(aligned.covariance), 1e-12)
        inverse = 1.0 / variances
        return inverse / inverse.sum()
    distance = np.sqrt(np.maximum(0.0, 0.5 * (1.0 - aligned.correlation)))
    np.fill_diagonal(distance, 0.0)
    model = AgglomerativeClustering(
        n_clusters=1,
        metric="precomputed",
        linkage="average",
        compute_full_tree="auto",
    ).fit(distance)
    children = model.children_
    leaves: dict[int, list[int]] = {index: [index] for index in range(n)}
    for offset, (left, right) in enumerate(children):
        leaves[n + offset] = [*leaves[int(left)], *leaves[int(right)]]
    weights = np.ones(n, dtype=float)

    def cluster_variance(indices: list[int]) -> float:
        sub = aligned.covariance[np.ix_(indices, indices)]
        diagonal = np.maximum(np.diag(sub), 1e-12)
        inverse = 1.0 / diagonal
        inverse /= inverse.sum()
        return max(float(inverse @ sub @ inverse), 1e-12)

    def allocate(node: int, scale: float) -> None:
        if node < n:
            weights[node] = scale
            return
        left, right = children[node - n]
        left_indices = leaves[int(left)]
        right_indices = leaves[int(right)]
        left_variance = cluster_variance(left_indices)
        right_variance = cluster_variance(right_indices)
        left_share = right_variance / (left_variance + right_variance)
        allocate(int(left), scale * left_share)
        allocate(int(right), scale * (1.0 - left_share))

    allocate(n + len(children) - 1, 1.0)
    return weights / weights.sum()


def constrain_scores(
    company_ids: list[str],
    raw_scores: np.ndarray,
    groups: dict[str, str],
    *,
    target: float,
    max_single: float,
    max_group: float,
) -> tuple[dict[str, float], set[str]]:
    """Allocate long-only scores within a total-NAV budget and position/group caps.

    Finite negative scores retain the existing zero-floor semantics. Only an
    entirely zero effective vector uses the existing equal-weight fallback;
    zero scores in a mixed vector never receive leftover exposure. Infeasible
    exposure stays in cash. Invalid numerical inputs must not become equal weight.
    """
    scores = np.asarray(raw_scores, dtype=float)
    if scores.shape != (len(company_ids),):
        raise ValueError("portfolio scores must match the company vector")
    if len(set(company_ids)) != len(company_ids):
        raise ValueError("portfolio allocation requires unique company ids")
    if any(company_id not in groups for company_id in company_ids):
        raise ValueError("portfolio allocation requires a group for every company")
    if not np.isfinite(scores).all():
        raise ValueError("portfolio scores must be finite")
    if any(
        not np.isfinite(value) or not 0.0 <= value <= 1.0
        for value in (target, max_single, max_group)
    ):
        raise ValueError("portfolio target and caps must be finite fractions within zero and one")
    scores = np.maximum(scores, 0.0)
    if not np.any(scores):
        scores = np.ones(len(company_ids), dtype=float)
    weights = {company_id: 0.0 for company_id in company_ids}
    binding: set[str] = set()
    remaining = target
    # Each productive pass exhausts the budget or binds at least one asset/group.
    for _ in range(len(company_ids) + 1):
        if remaining <= _WEIGHT_TOLERANCE:
            break
        group_used: dict[str, float] = {}
        for company_id, weight in weights.items():
            group = groups[company_id]
            group_used[group] = group_used.get(group, 0.0) + weight
        eligible: list[tuple[int, str]] = []
        for index, company_id in enumerate(company_ids):
            single_room = max(0.0, max_single - weights[company_id])
            group_room = max(
                0.0,
                max_group - group_used.get(groups[company_id], 0.0),
            )
            if scores[index] > 0 and min(single_room, group_room) > 1e-12:
                eligible.append((index, company_id))
        if not eligible:
            break
        # Scale within each remaining set, avoiding overflow and preserving tiny
        # positive scores for later passes once larger-scored assets hit a cap.
        peak_score = max(float(scores[index]) for index, _ in eligible)
        eligible_score = fsum(float(scores[index]) / peak_score for index, _ in eligible)
        distributed = 0.0
        for index, company_id in eligible:
            group = groups[company_id]
            single_room = max(0.0, max_single - weights[company_id])
            group_room = max(0.0, max_group - group_used.get(group, 0.0))
            room = min(single_room, group_room, max(0.0, remaining - distributed))
            score = float(scores[index]) / peak_score
            allocation = min(room, remaining * score / eligible_score)
            weights[company_id] += allocation
            group_used[group] = group_used.get(group, 0.0) + allocation
            distributed += allocation
        remaining = max(0.0, target - fsum(weights.values()))
        if distributed <= 1e-12:
            break
    if remaining > _WEIGHT_TOLERANCE:
        binding.add("CASH_RESIDUAL_CONSTRAINT_BOUND")
    if any(abs(value - max_single) <= 1e-8 for value in weights.values()):
        binding.add("MAX_SINGLE_POSITION_BOUND")
    group_totals: dict[str, float] = {}
    for company_id, weight in weights.items():
        group = groups[company_id]
        group_totals[group] = group_totals.get(group, 0.0) + weight
    if any(abs(value - max_group) <= 1e-8 for value in group_totals.values()):
        binding.add("MAX_GROUP_EXPOSURE_BOUND")
    if (
        fsum(weights.values()) > target + _WEIGHT_TOLERANCE
        or any(not 0.0 <= value <= max_single + _WEIGHT_TOLERANCE for value in weights.values())
        or any(value > max_group + _WEIGHT_TOLERANCE for value in group_totals.values())
    ):
        raise ValueError("portfolio allocation violated its budget or exposure caps")
    return weights, binding


__all__ = [
    "AlignedPortfolioData",
    "PortfolioRiskStatistics",
    "align_return_histories",
    "constrain_scores",
    "hierarchical_risk_weights",
    "minimum_variance_weights",
    "portfolio_risk_statistics",
    "project_simplex",
]
