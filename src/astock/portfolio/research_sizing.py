"""Conservative, long-only sizing against frozen valuation scenarios and entry costs."""
from __future__ import annotations

from decimal import Decimal
from typing import NamedTuple

from astock.paper_trading.ledger import _commission_for_gross, _round_fee
from astock.schemas.full_research import ValuationScenario, buy_ticket_groups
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
    """Use the effective market declaration minimum and increment."""
    step = rule.buy_lot_size
    minimum = rule.minimum_buy_quantity or rule.buy_lot_size
    return (minimum + step - 1) // step * step, step


def staged_buy_fee(
    shares: int, price: Decimal, minimum: int, step: int,
    scenario_rate: Decimal, schedule: ReplayFeeSchedule | None, maximum: int | None = None,
) -> Decimal:
    """Cover the estimated commission floor and transfer fee on each planned buy leg."""
    estimate = shares * price * scenario_rate
    if schedule is None:
        return estimate
    fees_fen = 0
    for amount, count in buy_ticket_groups(shares, minimum, step, maximum):
        gross = _round_fee(price * amount * 100)
        ticket_fee = _commission_for_gross(gross, schedule)
        ticket_fee += _round_fee(Decimal(gross) * schedule.transfer_fee_rate)
        fees_fen += ticket_fee * count
    return max(estimate, Decimal(fees_fen) / 100)


class SizedPurchase(NamedTuple):
    shares: int
    fee: Decimal
    cost_rate: Decimal
    kelly: Decimal | None
    budget: Decimal


def _declaration_floor(lots: int, minimum: int, step: int, maximum: int | None) -> int:
    """Project onto feasible totals, including gaps between valid ticket counts."""
    if lots * step < minimum:
        return 0
    if maximum is None:
        return lots * step
    capacity = maximum // step
    minimum_lots = (minimum + step - 1) // step
    if capacity < minimum_lots:
        return 0
    tickets = (lots + capacity - 1) // capacity
    if lots < tickets * minimum_lots:
        lots = (tickets - 1) * capacity
    return lots * step


def size_scenario_purchase(
    *, scenarios: tuple[ValuationScenario, ...] | None, price: Decimal, minimum: int, step: int,
    maximum: int | None, cash: Decimal, fee_rate: Decimal, slippage_rate: Decimal,
    schedule: ReplayFeeSchedule | None,
) -> SizedPurchase | None:
    """Find the largest affordable valid total in logarithmic time, including every ticket."""
    upper = int(cash / price)
    low = minimum // step
    high = upper // step
    best = None
    while low <= high:
        lots = (low + high) // 2
        shares = _declaration_floor(lots, minimum, step, maximum)
        if not shares:
            low = lots + 1
            continue
        fee = staged_buy_fee(shares, price, minimum, step, fee_rate, schedule, maximum)
        notional = shares * price
        if notional * (1 + slippage_rate) + fee <= cash:
            best = (shares, fee, fee / notional + slippage_rate)
            low = lots + 1
        else:
            high = lots - 1
    if best is None:
        return None
    shares, fee, rate = best
    kelly = scenario_kelly(scenarios, rate) if scenarios is not None else None
    return SizedPurchase(shares, fee, rate, kelly, cash)

