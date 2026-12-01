"""Discrete selection and independent small-lattice checks on frozen ticket rules."""

from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal
from itertools import product
from typing import TypedDict, Unpack

import pytest

from astock.portfolio.selection import (
    SelectionAsset,
    evaluate_frozen_selection,
    select_full_investment,
    validate_frozen_comparisons,
    validate_frozen_selection,
)
from astock.schemas import InstrumentType, Market, ReplayFeeSchedule
from astock.schemas.portfolio_decision import InstrumentTradingUnitRule, SettlementCycle

D = Decimal


def asset(key, price, *, minimum=100, step=100, maximum=None, schedule=None):
    rule = InstrumentTradingUnitRule(
        instrument_id=key, instrument_type=InstrumentType.STOCK,
        buy_lot_size=step, sell_lot_size=step, minimum_buy_quantity=minimum,
        maximum_order_quantity=maximum, tick_size_cny=D(".01"),
        settlement_cycle=SettlementCycle.T1, effective_from=date(2024, 1, 1),
        source_urls=["https://www.sse.com.cn/"],
    )
    return SelectionAsset(key, key, D(price), rule, schedule)


class _SearchOptions(TypedDict, total=False):
    subset_budget: int
    quantity_budget: int
    feasible: Callable[[Mapping[str, Decimal]], bool]


def select(
    assets: list[SelectionAsset], capital: int | str, count: int, **options: Unpack[_SearchOptions],
):
    return select_full_investment(
        assets, capital=D(capital), max_count=count, max_total=D(1), max_single=D(1),
        max_industry=D(1), fee_rate=D(0), slippage_rate=D(0), epsilon_d=D("1e-12"), **options,
    )


def test_thirteen_fen_is_worth_retaining_for_real_equal_weight():
    assets = [asset("A", "50.01"), asset("B", "24.87", step=1, minimum=200), asset("C", 100)]
    result = select(assets, 10000, 2)
    assert result.selected is not None
    assert result.selected.quantities == {"A": 100, "B": 201}
    assert result.selected.cash == D(".13")
    assert abs(result.selected.distance**2 - D("2.2938e-8")) < D("1e-30")
    cash_first = result.audit["alternatives"][result.audit["highest_nominal_deployment_index"]]
    assert cash_first["quantities"] == {"C": 100}
    assert abs(cash_first["distance"]**2 - D(".5")) < D("1e-26")
    assert select([*reversed(assets), assets[0]], 10000, 2).selected == result.selected


def test_cash_penalty_and_common_reference_across_all_rosters():
    assets = [asset(str(i), 10 if i < 4 else 161) for i in range(8)]
    result = select(assets, 80000, 4, subset_budget=170, quantity_budget=16000)
    assert result.selected is not None and result.selected.distance == 0
    assert result.selected.quantities == dict.fromkeys("0123", 2000)
    index = result.audit["highest_minimum_ticket_subset_index"]
    expensive = result.audit["alternatives"][index]
    assert expensive["quantities"] == dict.fromkeys("4567", 100)
    assert expensive["residual_cash"] == 15600
    assert abs(expensive["distance"]**2 - D(".04753125")) < D("1e-26")
    bounds = {key: result.audit[key] for key in (
        "capital", "max_count", "max_total", "max_single", "max_industry", "slippage_rate",
    )}
    bounds["fee_rate"] = result.audit["cost_rate"]
    replay = validate_frozen_selection(assets, expensive["quantities"], **bounds)
    assert replay.summary() == expensive
    assert evaluate_frozen_selection(assets, expensive["quantities"], **bounds) == replay
    with pytest.raises(ValueError):
        evaluate_frozen_selection(assets, {"4": 101}, **bounds)
    seven = select(assets[:-1], 80000, 4)
    assert seven.audit["subsets_total"] == 98 and seven.audit["reference_count"] == 4
    assert seven.selected == result.selected
    assert not seven.audit["global_optimality_claim"]


def test_split_tickets_charge_each_rounded_fee_and_reconcile_capital():
    schedule = ReplayFeeSchedule(
        rule_version="recorded", effective_from=date(2024, 1, 1), applicable_markets=[Market.XSHG],
        commission_rate=D(".00025"), minimum_commission_fen=500, stamp_tax_sell_rate=D(".0005"),
        transfer_fee_rate=D(".00001"),
    )
    result = select([asset("A", "10", maximum=200, schedule=schedule)], "3011", 4)
    candidate = result.selected
    assert candidate and candidate.quantities == {"A": 300}
    assert candidate.fees == {"A": D("10.03")}
    assert candidate.cash == D(".97") and candidate.notional["A"] == 3000
    assert result.audit["reference_count"] == 1


def test_joint_increases_obey_signed_constraints_and_budget_proof():
    assets = [asset("A", 10), asset("B", 10)]
    result = select(assets, 10000, 2,
                    feasible=lambda w: w.get("A", 0) == w.get("B", 0))
    assert result.selected and result.selected.quantities == {"A": 500, "B": 500}
    assert result.audit["maximality"] == "NO_LEGAL_COMPONENTWISE_INCREASE"
    limited = select(assets, 10000, 2, quantity_budget=1)
    assert limited.selected and limited.selected.cash == 0
    assert limited.audit["quantity_vectors_checked"] == 1
    assert not limited.audit["global_optimality_claim"]
    # Only one vector may be inspected. The predicate rejects that first balanced seed.
    excluded_first = select(assets, 10000, 2, quantity_budget=1,
                            feasible=lambda w: w.get("A", 0) != w.get("B", 0))
    assert excluded_first.selected is None
    assert excluded_first.audit["status"] == "NO_VERIFIED_SOLUTION_IN_SEARCH"


def test_small_search_matches_independent_terminal_lattice():
    assets = [asset("A", 13), asset("B", 19), asset("C", 23)]
    result = select(assets, 7100, 2)
    assert result.selected
    feasible = []
    for vector in product(range(0, 601, 100), repeat=3):
        if not 0 < sum(bool(qty) for qty in vector) <= 2:
            continue
        notionals = [item.price * qty for item, qty in zip(assets, vector, strict=True)]
        cash = D(7100) - sum(notionals)
        if cash >= 0:
            weights = sorted((v / D(7100) for v in notionals), reverse=True)[:2]
            objective = sum((w - D(".5"))**2 for w in weights) + (cash / D(7100))**2
            feasible.append((vector, objective))
    terminal = [score for v, score in feasible if not any(
        v != u and all(a <= b for a, b in zip(v, u, strict=True)) for u, _ in feasible
    )]
    assert abs(result.selected.distance**2 - min(terminal)) < D("1e-25")
    empty = select([], 7100, 2)
    assert empty.selected is None and empty.audit["selected_index"] is None
    assert empty.audit["eligible_count"] == empty.audit["reference_count"] == 0
    assert empty.audit["alternatives"] == [] and empty.audit["subsets_examined"] == 0
    assert empty.audit["status"] == "EMPTY_ELIGIBLE_ROSTER"
    assert select([asset("A", 100)], 7100, 2).selected is None


def test_frozen_comparison_indices_bind_the_attributed_alternatives():
    assets = [asset("A", "50.01"), asset("B", "24.87", step=1, minimum=200), asset("920599", 100)]
    audit = select(assets, 10000, 2).audit
    bounds = {"capital": D(10000), "max_count": 2, "max_total": D(1),
              "max_single": D(1), "max_industry": D(1), "fee_rate": D(0), "slippage_rate": D(0)}
    checked = [evaluate_frozen_selection(assets, row["quantities"], **bounds)
               for row in audit["alternatives"]]
    validate_frozen_comparisons(assets, audit, checked)
    original = audit["security_comparisons"]["920599"]
    swapped = {**audit["security_comparisons"], "920599": {
        "with": original["without"], "without": original["with"],
    }}
    for changes in (
        {"security_comparisons": swapped},
        {"highest_minimum_ticket_subset_index": len(checked)},
        {"highest_nominal_deployment_index": audit["selected_index"]},
        {"selected_index": False},
    ):
        with pytest.raises(ValueError, match="index"):
            validate_frozen_comparisons(assets, audit | changes, checked)

    empty = select([], 10000, 2).audit
    validate_frozen_comparisons([], empty, [])
    with pytest.raises(ValueError, match="index"):
        validate_frozen_comparisons([], empty | {"highest_nominal_deployment_index": 0}, [])
