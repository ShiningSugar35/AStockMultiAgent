"""Conservative, long-only sizing against frozen valuation scenarios and entry costs."""
from __future__ import annotations

from decimal import Decimal
from math import lcm
from typing import NamedTuple

from astock.paper_trading.ledger import _commission_for_gross, _round_fee
from astock.schemas.full_research import ValuationScenario, initial_buy_shares
from astock.schemas.paper import ReplayFeeSchedule
from astock.schemas.portfolio_decision import InstrumentTradingUnitRule


def scenario_kelly(scenarios: tuple[ValuationScenario, ...], cost_rate: Decimal) -> Decimal:
    """Maximise weighted log wealth on [0,1] under the stated scenario assumptions.

    Common one-way entry costs consume capital even in the bear case. Scenario weights
    are research assumptions. They are never interpreted as historical win frequencies.
    """
    outcomes = [
        (s.probability, (s.expected_return - cost_rate) / (1 + cost_rate))
        for s in scenarios if s.probability > 0
    ]
    if sum(p * r for p, r in outcomes) <= 0:
        return Decimal(0)

    def increasing(weight: Decimal) -> bool:
        if any(1 + weight * r <= 0 for _, r in outcomes):
            return False
        return sum(p * r / (1 + weight * r) for p, r in outcomes) > 0

    if increasing(Decimal(1)):
        return Decimal(1)
    low, high = Decimal(0), Decimal(1)
    for _ in range(32):
        mid = (low + high) / 2
        if increasing(mid):
            low = mid
        else:
            high = mid
    return low


def research_buy_units(rule: InstrumentTradingUnitRule) -> tuple[int, int]:
    """Intersect the strategy's board lots with the effective exchange declaration."""
    step = lcm(100, rule.buy_lot_size)
    minimum = rule.minimum_buy_quantity or rule.buy_lot_size
    return (minimum + step - 1) // step * step, step


def staged_buy_fee(
    shares: int, price: Decimal, minimum: int, step: int,
    scenario_rate: Decimal, schedule: ReplayFeeSchedule | None,
) -> Decimal:
    """Cover the estimated commission floor and transfer fee on each planned buy leg."""
    estimate = shares * price * scenario_rate
    if schedule is None:
        return estimate
    first = initial_buy_shares(shares, minimum, step)
    fees_fen = 0
    for amount in (first, shares - first):
        if amount:
            gross = _round_fee(price * amount * 100)
            fees_fen += _commission_for_gross(gross, schedule)
            fees_fen += _round_fee(Decimal(gross) * schedule.transfer_fee_rate)
    return max(estimate, Decimal(fees_fen) / 100)


class SizedPurchase(NamedTuple):
    shares: int
    fee: Decimal
    cost_rate: Decimal
    kelly: Decimal
    budget: Decimal


def size_scenario_purchase(
    *, scenarios: tuple[ValuationScenario, ...], price: Decimal, minimum: int, step: int,
    maximum: int | None, cash: Decimal, adjusted_capital: Decimal, risk_weight: Decimal,
    fraction: Decimal, fee_rate: Decimal, slippage_rate: Decimal,
    schedule: ReplayFeeSchedule | None,
) -> SizedPurchase | None:
    """Round down until the actual ticket fits its own fee-adjusted Kelly and cash budgets."""
    rate = fee_rate + slippage_rate
    ceiling = maximum
    # Repricing only reduces quantity. Usually the first ticket already uses the modeled fee.
    for _ in range(16):
        kelly = scenario_kelly(scenarios, rate)
        budget = min(cash, adjusted_capital * min(kelly * fraction, risk_weight))
        shares = int(budget / (price * (1 + rate)))
        shares = min(shares, ceiling if ceiling is not None else shares) // step * step
        if shares < minimum:
            return None
        notional = price * shares
        fee = staged_buy_fee(shares, price, minimum, step, fee_rate, schedule)
        actual = fee / notional + slippage_rate
        if actual != rate:
            kelly = scenario_kelly(scenarios, actual)
            budget = min(cash, adjusted_capital * min(kelly * fraction, risk_weight))
        if notional * (1 + slippage_rate) + fee <= budget:
            return SizedPurchase(shares, fee, actual, kelly, budget)
        rate, ceiling = actual, shares - step
    return None

