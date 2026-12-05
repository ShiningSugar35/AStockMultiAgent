"""Discrete selection and independent small-lattice checks on frozen ticket rules."""

from collections.abc import Callable, Mapping
from datetime import date
from decimal import Decimal
from itertools import product
from typing import TypedDict, Unpack

import pytest

from astock.portfolio.regime_budget import ShadowRiskBudget, risk_sleeve_volatility
from astock.portfolio.selection import (
    SelectionAsset,
    continuous_cash_targets,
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


class _CashTerms(TypedDict):
    capital: Decimal
    max_total: Decimal
    max_single: Decimal
    max_industry: Decimal
    fee_rate: Decimal
    slippage_rate: Decimal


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


@pytest.mark.parametrize(("target", "expected_quantity"),
                         [("1", 800), (".75", 600), (".5", 400), ("0", 0)])
def test_shadow_budget_resizes_real_lots_on_frozen_nav(target: str, expected_quantity: int):
    budget = ShadowRiskBudget(
        source_id="frozen", frozen_nav=D(80000), target_weight=D(target),
        hard_cap_weight=D(1), gross_buy_limit=D(80000), available_cash=D(80000),
        allow_new_positions=True,
    )
    result = select_full_investment(
        [asset("A", "100")], capital=budget.frozen_nav, max_count=1,
        max_total=D(1), max_single=D(1), max_industry=D(1), fee_rate=D(0),
        slippage_rate=D(0), epsilon_d=D(0), shadow_budget=budget,
    )
    if expected_quantity:
        assert result.selected is not None
        assert result.selected.quantities == {"A": expected_quantity}
        assert result.selected.cash == budget.target_cash
        assert result.selected.distance == 0
    else:
        assert result.selected is None
        assert result.audit["budget_utilization"] is None
    assert result.audit["reference_count"] == 1


@pytest.mark.parametrize(("cash", "new_positions", "expected"), [
    (D(24000), True, {"B": 100}), (D(20900), True, {}), (None, True, {}),
    (D(80000), False, {}),
])
def test_shadow_cash_fee_and_new_position_bounds(cash, new_positions, expected):
    budget = ShadowRiskBudget(
        source_id="frozen", frozen_nav=D(80000), target_weight=D(".30"),
        hard_cap_weight=D(1), gross_buy_limit=D(24000), available_cash=cash,
        allow_new_positions=new_positions,
    )
    result = select_full_investment(
        [asset("A", "150", minimum=200, step=1), asset("B", "209")],
        capital=budget.frozen_nav, max_count=2, max_total=D(1), max_single=D(1),
        max_industry=D(1), fee_rate=D(".001"), slippage_rate=D(0),
        epsilon_d=D(0), shadow_budget=budget,
    )
    assert (result.selected.quantities if result.selected else {}) == expected
    assert result.audit["target_policy_cash"] == D(56000)
    assert "A" in result.audit["unexecutable_under_budget"]
    assert result.audit["eligible_count"] == 2


def test_final_lot_mix_rechecks_risky_sleeve_and_post_cost_nav():
    budget = ShadowRiskBudget(
        source_id="frozen", frozen_nav=D(80000), target_weight=D(1), hard_cap_weight=D(1),
        available_cash=D(80000), gross_buy_limit=D(80000), allow_new_positions=True,
        annual_covariance={"A": {"A": D(".16")}}, annual_volatility_limit=D(".1"),
    )
    result = select_full_investment(
        [asset("A", "100")], capital=budget.frozen_nav, max_count=1,
        max_total=D(1), max_single=D(1), max_industry=D(1), fee_rate=D(".001"),
        slippage_rate=D(0), epsilon_d=D(0), shadow_budget=budget,
    )
    assert result.selected is not None
    assert result.selected.quantities == {"A": 100}
    assert budget.permits_final_risk(result.selected.notional, D(79990))
    assert not budget.permits_final_risk({"A": D(20000)}, D(79980))


def test_existing_account_cannot_enter_flat_selection():
    budget = ShadowRiskBudget(
        source_id="overlay", frozen_nav=D(80000), current_risk_notional=D(24000),
        target_weight=D(".3"), hard_cap_weight=D(1), gross_buy_limit=D(24000),
        available_cash=D(56000), allow_new_positions=True,
    )
    with pytest.raises(ValueError, match="transition"):
        select_full_investment(
            [asset("A", "100")], capital=D(80000), max_count=1, max_total=D(1),
            max_single=D(1), max_industry=D(1), fee_rate=D(0), slippage_rate=D(0),
            epsilon_d=D(0), shadow_budget=budget,
        )


def test_cash_and_equity_scale_do_not_dilute_risk_asset_volatility():
    covariance = {("A", "A"): D(".16"), ("B", "B"): D(".16"), ("A", "B"): D(".16")}
    assert risk_sleeve_volatility({"A": D(5000), "B": D(5000)}, covariance) == D(".4")
    assert risk_sleeve_volatility({"A": D(50000), "B": D(50000)}, covariance) == D(".4")
    assert risk_sleeve_volatility({"A": D(5000), "C": D(5000)}, covariance) is None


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


def test_exchange_refines_the_three_admitted_names_at_eighty_thousand():
    assets = [asset("300033", "201.95"), asset("600018", "5.87"), asset("601607", "16.18")]
    bounds = _CashTerms(
        capital=D(80000), max_total=D(1), max_single=D(1), max_industry=D(1),
        fee_rate=D(".0012"), slippage_rate=D(".0008"),
    )

    def checked(shares: tuple[int, int, int]):
        quantities = dict(zip((item.instrument_id for item in assets), shares, strict=True))
        return validate_frozen_selection(assets, quantities, max_count=4, **bounds)

    original = checked((100, 4600, 2000))
    first = checked((100, 4900, 1900))
    second = checked((100, 5100, 1800))
    assert (original.cash, first.cash, second.cash) == (D("283.886"), D("140.6"), D("585.488"))
    assert sum(first.notional.values()) > sum(original.notional.values())
    assert second.distance < first.distance < original.distance
    result = select_full_investment(assets, max_count=4, epsilon_d=D("1e-12"), **bounds)
    assert result.selected is not None and result.audit["reference_count"] == 3
    assert result.selected.distance_squared <= second.distance_squared
    assert result.audit["absolute_distance_tolerance"] == D(0)
    assert set(result.audit["selected_target_budgets"].values()) == {D(80000) / 3}
    assert result.audit["quantity_vectors_checked"] <= 4096
    assert not result.audit["global_optimality_claim"]


def test_strict_distance_and_cash_break_ties_without_deployment_override():
    from dataclasses import replace

    from astock.portfolio.selection import _winner

    result = select([asset("A", 10)], 10000, 1)
    assert result.selected is not None
    best = result.selected
    worse = replace(best, distance_squared=best.distance_squared + D("1e-24"), cash=D(0))
    assert _winner([worse, best]) == best
    cash_heavier = replace(best, cash=best.cash + D(1))
    assert _winner([cash_heavier, best]) == best


def test_exchange_refills_all_held_names():
    from time import monotonic

    from astock.portfolio.selection import _exchange_seeds, _Search

    roster = {a.instrument_id: a for a in [asset("A", 20), asset("B", 14), asset("C", 6)]}
    search = _Search(roster, D(10000), D(10000), D(10000), D(10000), 3,
                     D(0), D(0), None, 4096, monotonic() + 10)
    start = search.evaluate({"A": 400, "B": 100, "C": 100})
    assert start is not None
    assert {"A": 300, "B": 200, "C": 200} in list(
        _exchange_seeds(search, start, dict.fromkeys(roster, 100))
    )


def test_continuous_targets_share_industry_cap_and_redistribute_remaining_budget():
    result = continuous_cash_targets(
        {"A": "x", "B": "x", "C": "y"}, capital=D(100000), max_total=D(".8"),
        max_single=D(".5"), max_industry=D(".4"),
    )
    assert result == {"A": D(20000), "B": D(20000), "C": D(40000)}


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
    # The one-candidate budget is separate from bounded projection feasibility probes.
    # The predicate rejects that first balanced seed.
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


@pytest.mark.parametrize("with_constraint", [False, True])
def test_search_and_projection_counters_reconcile_all_feasibility_checks(
    monkeypatch, with_constraint,
):
    from astock.portfolio import selection

    observed = 0
    original = selection._Search.evaluate

    def measured(search, shares):
        nonlocal observed
        observed += 1
        return original(search, shares)

    monkeypatch.setattr(selection._Search, "evaluate", measured)
    options: _SearchOptions = {}
    if with_constraint:
        options["feasible"] = lambda weights: weights.get("A", D(0)) <= D(".6")
    result = select([asset("A", 10), asset("B", 17)], 100000, 2, **options)
    assert result.selected is not None
    assert observed == (result.audit["quantity_vectors_checked"]
                        + result.audit["projection_feasibility_checks"])
    assert (result.audit["projection_feasibility_checks"] > 0) == with_constraint
