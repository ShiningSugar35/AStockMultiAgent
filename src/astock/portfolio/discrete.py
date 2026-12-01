"""Bounded one-order-per-target-band HiGHS comparison, expressed in pre-trade NAV."""
from __future__ import annotations

import warnings
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from time import perf_counter

import numpy as np

from astock.paper_trading.ledger import _commission_for_gross, _round_fee
from astock.portfolio.allocation import AllocationContext
from astock.schemas import ReplayFeeSchedule
from astock.schemas.portfolio_decision import DiscreteSolverComparison


@dataclass(frozen=True)
class TradeLeg:
    symbol: str
    held: int
    price: int
    sign: int
    choices: tuple[range, ...]
    target: float
    estimated_rate: float

    def cost(self, delta: int, fees: ReplayFeeSchedule) -> int:
        if not delta:
            return 0
        gross = abs(delta) * self.price
        statutory = _commission_for_gross(gross, fees) + _round_fee(
            Decimal(gross) * fees.transfer_fee_rate
        )
        if delta < 0:
            statutory += _round_fee(Decimal(gross) * fees.stamp_tax_sell_rate)
        # The verified all-in estimate can include these same costs.
        return max(statutory, _round_fee(Decimal(gross) * Decimal(str(self.estimated_rate))))


@dataclass(frozen=True)
class BuyLimits:
    """Cash-funded purchase bounds without requiring a return-history matrix."""

    current_weights: tuple[float, ...]
    groups: tuple[tuple[str, ...], ...]
    group_caps: dict[str, float]
    target_exposure: float
    max_single: float
    min_cash: float = 0.0
    max_turnover: float | None = None

    def bounds(self) -> tuple[np.ndarray, np.ndarray]:
        size = len(self.current_weights)
        return np.zeros(size), np.full(size, self.max_single)


def solve_discrete(
    legs: list[TradeLeg], context: AllocationContext | BuyLimits, fees: ReplayFeeSchedule | None,
    nav: int, cash: int, *, time_limit: float, node_limit: int, relative_gap: float,
) -> tuple[DiscreteSolverComparison, dict[str, int] | None]:
    start = perf_counter()

    def audit(status, *, reason=None, gap=None):
        return DiscreteSolverComparison(
            status=status, elapsed_seconds=perf_counter()-start, reason=reason, relative_gap=gap,
        )

    # AllocationContext admits at most 20 names and each declaration has at most
    # the ordinary and odd-lot progressions. Bound the dense model before building it.
    if len(legs) != len(context.current_weights) or len(legs) > 20 or any(
        not 1 <= len(leg.choices) <= 2 for leg in legs
    ):
        return audit("UNAVAILABLE", reason="DISCRETE_MODEL_SIZE_BUDGET"), None
    if not (0 < time_limit <= 10 and 0 < node_limit <= 10000 and 0 <= relative_gap <= .1):
        return audit("ERROR", reason="INVALID_SOLVER_BUDGET"), None
    try:
        from scipy.optimize import milp
    except ImportError:
        return audit("UNAVAILABLE", reason="SCIPY_MILP_UNAVAILABLE"), None

    # Each legal progression uses one selector and one integer step count. There is
    # no enumeration by NAV or quantity; an odd-lot option costs two extra columns.
    n = len(legs)
    size = 3*n + 2*sum(len(leg.choices) for leg in legs)
    upper = np.full(size, np.inf)
    integer = np.zeros(size, dtype=int)
    objective = np.zeros(size)
    rows: list[np.ndarray] = []
    lower_bounds: list[float] = []
    upper_bounds: list[float] = []

    def constraint(row, low=-np.inf, high=np.inf):
        rows.append(row)
        lower_bounds.append(low)
        upper_bounds.append(high)

    def row():
        return np.zeros(size)

    holdings, changes, cash_use = row(), row(), row()
    group_rows = {group: row() for group in context.group_caps}
    held_by_group = dict.fromkeys(context.group_caps, 0.0)
    index = 3*n
    for i, leg in enumerate(legs):
        # First blocks: unsigned share change, absolute target deviation, fee in fen.
        integer[i] = 1
        count, selected = row(), row()
        count[i] = 1
        for values in leg.choices:
            flag, steps = index, index+1
            index += 2
            upper[flag], upper[steps] = 1, len(values)-1
            integer[flag] = integer[steps] = 1
            count[flag], count[steps] = -values.start, -values.step
            selected[flag] = 1
            bound = row()
            bound[steps], bound[flag] = 1, -(len(values)-1)
            constraint(bound, high=0)
        constraint(count, 0, 0)
        constraint(selected, 1, 1)
        price_weight = leg.price / nav
        signed_weight = leg.sign * price_weight
        held = leg.held * price_weight
        holdings[i], changes[i] = signed_weight, price_weight
        cash_use[i], cash_use[2*n+i] = leg.sign * leg.price, 1
        objective[n+i], objective[2*n+i] = 1, 1/nav
        for sign in (-1, 1):
            dev = row()
            dev[i], dev[n+i] = sign*signed_weight, -1
            constraint(dev, high=sign*(leg.target-held))
        single = row()
        single[i] = signed_weight
        lower, higher = context.bounds()
        constraint(single, lower[i]-held, higher[i]-held)
        for group in context.groups[i]:
            group_rows[group][i] = signed_weight
            held_by_group[group] += held
        if leg.sign:
            fee_lines = [(leg.estimated_rate, 0)]
            if fees is not None:
                tax = fees.stamp_tax_sell_rate if leg.sign < 0 else Decimal(0)
                charges = float(tax + fees.transfer_fee_rate)
                minimum = fees.minimum_commission_fen if fees.commission_rate else 0
                fee_lines.extend(((charges + float(fees.commission_rate), 0), (charges, minimum)))
            for rate, fixed in fee_lines:
                fee = row()
                fee[i], fee[2*n+i] = leg.price*rate, -1
                constraint(fee, high=-fixed)

    constraint(holdings, high=context.target_exposure-sum(context.current_weights))
    constraint(cash_use, high=cash-context.min_cash*nav)
    for group, cap in context.group_caps.items():
        constraint(group_rows[group], high=cap-held_by_group[group])
    if context.max_turnover is not None:
        constraint(changes, high=context.max_turnover)
    try:
        with warnings.catch_warnings():
            # SciPy forwards the native HiGHS thread option and warns about forwarding.
            warnings.filterwarnings("ignore", message="Unrecognized options detected.*threads.*")
            result = milp(
                objective, integrality=integer, bounds=(np.zeros(size), upper),
                constraints=(np.array(rows), lower_bounds, upper_bounds),
                options={"time_limit": time_limit, "node_limit": node_limit,
                         "mip_rel_gap": relative_gap, "threads": 1},
            )
    except (RuntimeError, ValueError, OverflowError) as exc:
        return audit("ERROR", reason=type(exc).__name__), None
    status = {0: "OPTIMAL", 1: "LIMIT", 2: "INFEASIBLE"}.get(result.status, "ERROR")
    gap = getattr(result, "mip_gap", None)
    gap = float(gap) if gap is not None and isfinite(gap) and gap >= 0 else None
    report = audit(status, gap=gap)
    if result.status not in (0, 1) or result.x is None:
        return report.model_copy(update={"reason": "NO_SOLVER_INCUMBENT"}), None
    deltas = np.asarray(result.x[:n], dtype=float)
    if deltas.shape != (n,) or not np.isfinite(deltas).all() or any(
        abs(x-round(x)) > 1e-6 for x in deltas
    ):
        return report.model_copy(update={"reason": "NONINTEGRAL_INCUMBENT"}), None
    return report, {
        leg.symbol: leg.held + leg.sign*round(float(delta))
        for leg, delta in zip(legs, deltas, strict=True)
    }
