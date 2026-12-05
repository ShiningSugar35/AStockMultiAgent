"""Read-only transition assessment using the existing account projection and lot bands."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

import numpy as np

from astock.core.errors import AStockError
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.canonical_state import CanonicalStateProjectionReader
from astock.investor_orchestration.models import PortfolioLane, PositionView
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.portfolio.allocation import (
    AllocationContext,
    ReturnBasis,
    revalidate_implementation,
    validate_allocation,
)
from astock.portfolio.analytics import AlignedPortfolioData
from astock.portfolio.discrete import TradeLeg, solve_discrete
from astock.schemas import InstrumentType, Market, ReplayFeeSchedule
from astock.schemas.knowledge import PositionAction
from astock.schemas.portfolio import (
    PortfolioAllocationConstraints,
    PortfolioAllocationProposal,
    PortfolioConstructionReport,
    PortfolioConstructionRequest,
)
from astock.schemas.portfolio_decision import (
    InstrumentTradingUnitRule,
    PortfolioImplementationAssessment,
    PortfolioTransitionRequest,
    PositionTargetBand,
)

if TYPE_CHECKING:
    from astock.portfolio.allocation import AllocationResult
    from astock.portfolio.regime_budget import ShadowRiskBudget


class _MissingProof(ValueError):
    pass


@dataclass(frozen=True)
class _Account:
    reader: CanonicalStateProjectionReader
    revision: str
    lane: PortfolioLane
    positions: dict[str, PositionView]
    cash_cny: Decimal
    buying_power_cny: Decimal | None


def _account(
    state: StateStore, objects: ObjectStore, request: PortfolioTransitionRequest,
) -> _Account:
    if request.implementation_account_id is None or request.implementation_lane is None:
        raise _MissingProof("CANONICAL_ACCOUNT_BINDING_REQUIRED")
    reader = CanonicalStateProjectionReader(InvestorOrchestrationStore(state.path), objects)
    healthy, reason = reader.bounded_health_check()
    lane = PortfolioLane(request.implementation_lane)
    revision = reader.revision_vector()[lane.value.lower()]
    view = reader.lane_snapshot(
        lane, revision, health_ok=healthy, health_reason=reason, as_of=request.intent.as_of,
    )
    account = request.implementation_account_id
    if account not in view.account_ids or view.audit_status != "PASS":
        raise _MissingProof("CANONICAL_ACCOUNT_UNAVAILABLE")
    cash = view.cash_by_account.get(account)
    if cash is None or any(item.account_id == account for item in view.open_orders):
        raise _MissingProof("KNOWN_CASH_WITHOUT_PENDING_ORDERS_REQUIRED")
    positions = {item.instrument_id: item for item in view.positions if item.account_id == account}
    if any(item.quantity < 0 or item.quantity != item.quantity.to_integral_value()
           for item in positions.values()):
        raise _MissingProof("CANONICAL_INTEGRAL_POSITION_REQUIRED")
    buying_power = (
        view.buying_power_by_account.get(account) if lane is PortfolioLane.ACTUAL else cash
    )
    return _Account(reader, revision, lane, positions, cash, buying_power)


def _construction_request(
    state: StateStore, objects: ObjectStore, report: PortfolioConstructionReport,
) -> PortfolioConstructionRequest:
    ids = [item for item in report.source_artifact_ids
           if item.startswith("PortfolioConstructionRequest:")]
    if len(ids) != 1:
        raise _MissingProof("FROZEN_CONSTRUCTION_CONSTRAINTS_REQUIRED")
    record = state.artifact_record(ids[0])
    if (record is None or record["type"] != "PortfolioConstructionRequest"
            or record["object_hash"] not in report.source_object_hashes
            or not objects.verify(str(record["object_hash"]))):
        raise _MissingProof("CONSTRUCTION_CONSTRAINT_LINEAGE_INVALID")
    raw = objects.get_bytes(str(record["object_hash"]))
    if len(raw) > 262144:
        raise _MissingProof("CONSTRUCTION_CONSTRAINT_BYTE_BUDGET")
    original = PortfolioConstructionRequest.model_validate_json(raw)
    if original.portfolio_id != report.portfolio_id or original.as_of != report.as_of:
        raise _MissingProof("CONSTRUCTION_CONSTRAINT_IDENTITY_MISMATCH")
    return original


def _observed_weights(
    account: _Account, request: PortfolioTransitionRequest, bands: list[PositionTargetBand],
    prices: dict[str, int], expected: dict[str, float],
) -> tuple[float, ...]:
    nav = request.portfolio_nav_fen
    if nav is None:
        raise _MissingProof("EXPLICIT_NAV_REQUIRED")
    identities = {item.instrument_id for item in bands}
    if set(account.positions) - identities:
        raise _MissingProof("ACCOUNT_HAS_UNMODELED_POSITIONS")
    actual_weights: dict[str, float] = {}
    market_value = Decimal(0)
    for band in bands:
        symbol = band.instrument_id.split(":", 1)[1]
        position = account.positions.get(band.instrument_id)
        quantity = int(position.quantity) if position else 0
        if request.current_quantities.get(symbol) != quantity:
            raise _MissingProof("CURRENT_QUANTITY_DRIFT")
        value = Decimal(quantity * prices[symbol])
        actual_weights[symbol] = float(value / nav)
        market_value += value
    if abs(market_value + account.cash_cny*100 - nav) > 1:
        raise _MissingProof("CURRENT_NAV_DRIFT")
    if any(abs(actual_weights[symbol]-expected.get(symbol, 0)) > 1e-6
           for symbol in actual_weights):
        raise _MissingProof("CURRENT_WEIGHT_DRIFT")
    return tuple(actual_weights[symbol] for symbol in sorted(actual_weights))


def _trade_legs(
    account: _Account, request: PortfolioTransitionRequest, bands: list[PositionTargetBand],
    prices: dict[str, int], rules: dict[str, InstrumentTradingUnitRule],
    fees: ReplayFeeSchedule, context: AllocationContext, *, allow_partial: bool,
) -> list[TradeLeg]:
    legs = []
    for index, band in enumerate(bands):
        market, symbol = band.instrument_id.split(":", 1)
        held = request.current_quantities[symbol]
        sign = 0 if band.action is PositionAction.HOLD else (
            1 if band.action is PositionAction.ADD else -1
        )
        choices = [range(1)]
        if sign:
            available = None
            rule = rules.get(symbol)
            if rule is None or band.target_quantity_min is None or band.target_quantity_max is None:
                if allow_partial:
                    legs.append(TradeLeg(symbol, held, prices[symbol], 0, (range(1),),
                                         band.target_weight_mid, context.one_way_costs[index]))
                    continue
                raise _MissingProof("EXACT_LOT_PROJECTION_UNAVAILABLE:" + symbol)
            trade_date = request.intent.as_of.astimezone(ZoneInfo("Asia/Shanghai")).date()
            if (rule.instrument_type is not InstrumentType.STOCK or Market(market)
                    not in fees.applicable_markets or trade_date < fees.effective_from):
                if allow_partial:
                    legs.append(TradeLeg(symbol, held, prices[symbol], 0, (range(1),),
                                         band.target_weight_mid, context.one_way_costs[index]))
                    continue
                raise _MissingProof("INSTRUMENT_FEE_SCHEDULE_UNAVAILABLE:" + symbol)
            deltas = (abs(band.target_quantity_min-held), abs(band.target_quantity_max-held))
            lower, upper = min(deltas), max(deltas)
            if allow_partial:
                lower = 1
            if sign < 0:
                position = account.positions.get(band.instrument_id)
                available = position.available_quantity if position else None
                if available is None and allow_partial:
                    available = Decimal(0)
                if available is None:
                    raise _MissingProof("SETTLEMENT_AVAILABILITY_UNKNOWN:" + symbol)
                upper = min(upper, int(available))
                if upper < lower and not allow_partial:
                    raise _MissingProof("T1_AVAILABLE_QUANTITY_EXCEEDED:" + symbol)
            choices = rule.quantity_ranges(sell=sign < 0, balance=held, lower=lower, upper=upper)
            if sign < 0 and available is not None and int(available) != held:
                choices = [values for values in choices if rule.quantity_ranges(
                    sell=True, balance=int(available), lower=values.start, upper=values.start,
                )]
            if not choices and allow_partial:
                choices = [range(1)]
            if not choices:
                raise _MissingProof("NO_LEGAL_DECLARATION_IN_BAND:" + symbol)
        legs.append(TradeLeg(symbol, held, prices[symbol], sign, tuple(choices),
                             band.target_weight_mid, context.one_way_costs[index]))
    return legs


def _context(
    original: PortfolioConstructionRequest, request: PortfolioTransitionRequest,
    aligned: AlignedPortfolioData, current: tuple[float, ...],
    target: tuple[float, ...], *, max_total: float, max_single: float, max_group: float,
    return_basis: ReturnBasis,
) -> AllocationContext:
    assumptions = original.allocation_constraints or PortfolioAllocationConstraints()
    ids = aligned.company_ids
    primary = {item.company_id: item.risk_group for item in original.candidates}
    if set(ids) - set(primary):
        raise _MissingProof("ORIGINAL_GROUP_CONTEXT_INCOMPLETE")
    if assumptions.current_weights and any(
        abs(assumptions.current_weights.get(symbol, 0)-held) > 1e-6
        for symbol, held in zip(ids, current, strict=True)
    ):
        raise _MissingProof("ALLOCATION_HOLDING_CONTEXT_CHANGED")
    costs = {item.instrument_id.split(":", 1)[1]: item for item in request.implementation_costs}
    one_way = []
    for symbol, held, desired in zip(ids, current, target, strict=True):
        cost = costs.get(symbol)
        if abs(desired-held) > 1e-12 and (cost is None or not cost.verified):
            raise _MissingProof("VERIFIED_IMPLEMENTATION_COST_REQUIRED:" + symbol)
        one_way.append(cost.estimated_round_trip_cost_bps/20000 if cost and cost.verified else 0)
    caps = {group: max_group for group in primary.values()}
    for group, cap in assumptions.group_caps.items():
        caps[group] = min(caps.get(group, 1), cap)
    turn_limits = [value for value in (
        assumptions.max_turnover,
        2*request.intent.maximum_turnover_weight
        if request.intent.maximum_turnover_weight is not None else None,
    ) if value is not None]
    return AllocationContext(
        aligned=aligned, current_weights=current,
        groups=tuple(tuple(sorted({primary[key], *assumptions.additional_groups.get(key, [])}))
                     for key in ids),
        group_caps=caps, target_exposure=min(
            max_total, original.target_total_exposure
            if original.target_total_exposure is not None else max_total
        ), max_single=max_single,
        min_cash=max(assumptions.min_cash, request.intent.minimum_cash_weight),
        max_turnover=min(turn_limits) if turn_limits else None,
        can_buy=tuple(assumptions.can_buy.get(key, True) for key in ids),
        can_sell=tuple(assumptions.can_sell.get(key, True)
                       and key not in request.intent.user_locked_company_ids for key in ids),
        one_way_costs=tuple(one_way), return_basis=return_basis,
    )


def assess_transition_implementation(
    state: StateStore, objects: ObjectStore, request: PortfolioTransitionRequest,
    construction: PortfolioConstructionReport, proposal: PortfolioAllocationProposal,
    aligned: AlignedPortfolioData, bands: list[PositionTargetBand], prices: dict[str, int],
    current_weights: dict[str, float], target_weights: dict[str, float],
    *, max_total: float, max_single: float, max_group: float,
    rules: dict[str, InstrumentTradingUnitRule], fees: ReplayFeeSchedule,
    solver_policy: dict[str, float], check_risk: Callable[[dict[str, float]], None],
    return_basis: ReturnBasis = "PRICE_ONLY",
    shadow_budget: ShadowRiskBudget | None = None,
) -> PortfolioImplementationAssessment:
    """Called by the real transition exit, after its bands, lot rounding and cost checks."""
    def declined(
        code: str, *, status: Literal["UNQUALIFIED", "INFEASIBLE", "STALE_CONTEXT"] = "UNQUALIFIED",
    ) -> PortfolioImplementationAssessment:
        return PortfolioImplementationAssessment(
            status=status, reason_codes=[code], created_at=request.intent.as_of,
        )
    try:
        if aligned.company_ids != sorted(current_weights.keys() | target_weights.keys()):
            raise _MissingProof("IMPLEMENTATION_SECURITY_ORDER_MISMATCH")
        account = _account(state, objects, request)
        original_request = _construction_request(state, objects, construction)
        observed = _observed_weights(account, request, bands, prices, current_weights)
        target = tuple(target_weights.get(key, 0) for key in aligned.company_ids)
        context = _context(
            original_request, request, aligned, observed, target,
            max_total=max_total, max_single=max_single, max_group=max_group,
            return_basis=return_basis,
        )
        if shadow_budget:
            context = replace(context, target_exposure=max_total)
        # The account/cost context is explicitly rebuilt here. A prior solver's
        # objective/optimality cannot be carried into this different context.
        baseline = validate_allocation(
            context, np.array(target), method=str(proposal.method), status="REBASED_RESEARCH",
        )
        if not baseline.weights:
            return declined("ORIGINAL_TARGET_VIOLATES_CURRENT_CONSTRAINTS", status="INFEASIBLE")
        assert request.portfolio_nav_fen is not None
        nav = request.portfolio_nav_fen
        cash = int(account.cash_cny * 100)
        legs = _trade_legs(
            account, request, bands, prices, rules, fees, context,
            allow_partial=shadow_budget is not None or account.lane is PortfolioLane.ACTUAL,
        )
        original_notional = {leg.symbol: Decimal(leg.held * leg.price) / 100 for leg in legs}
        if shadow_budget and (
            shadow_budget.account_id != request.implementation_account_id
            or shadow_budget.account_lane != account.lane.value
            or shadow_budget.account_revision != account.revision
            or shadow_budget.decision_at is None
            or shadow_budget.decision_at < request.intent.as_of
            or shadow_budget.current_risk_notional != sum(original_notional.values())
        ):
            return declined("FROZEN_SHADOW_ACCOUNT_DRIFT", status="STALE_CONTEXT")

        def excess(notionals: dict[str, Decimal], denominator: Decimal):
            assert shadow_budget is not None
            risk = shadow_budget.risk_excess(notionals, denominator)
            if risk is None:
                return None
            caps = {
                "TOTAL_CNY": sum(notionals.values()) - shadow_budget.hard_cap_weight * denominator,
                "COVARIANCE_CNY": risk,
            }
            single_cap = min(Decimal(str(max_single)), shadow_budget.max_single_weight)
            for symbol, amount in notionals.items():
                caps["SINGLE_CNY:" + symbol] = amount - single_cap * denominator
            for group, cap in context.group_caps.items():
                total = sum(
                    notionals[leg.symbol]
                    for leg, memberships in zip(legs, context.groups, strict=True)
                    if group in memberships
                )
                caps["GROUP_CNY:" + group] = total - Decimal(str(cap)) * denominator
            return {key: max(Decimal(0), value) for key, value in caps.items()}

        def verify(
            candidate: dict[str, int], *, partial: bool = False,
        ) -> tuple[AllocationResult, float | None]:
            weights = []
            cost = 0
            spent = purchases = sale_proceeds = buy_cost = 0
            for leg in legs:
                delta = candidate[leg.symbol] - leg.held
                if delta != leg.sign*abs(delta) or delta and not any(
                    abs(delta) in values for values in leg.choices
                ):
                    invalid = replace(baseline, weights=(), reason_codes=("ILLEGAL_DECLARATION",))
                    return invalid, None
                fee = leg.cost(delta, fees)
                if delta < 0 and fee > abs(delta)*leg.price:
                    invalid = replace(baseline, weights=(), reason_codes=("FEES_EXCEED_PROCEEDS",))
                    return invalid, None
                gross = delta * leg.price
                if delta > 0:
                    purchases += gross
                    buy_cost += fee
                    if shadow_budget and not shadow_budget.allow_new_positions and not leg.held:
                        return replace(
                            baseline, weights=(), reason_codes=("NEW_POSITION_RESTRICTED",)
                        ), None
                elif delta < 0:
                    sale_proceeds += -gross - fee
                cost += fee
                spent += gross
                weights.append(candidate[leg.symbol]*leg.price/nav)
            result = revalidate_implementation(
                context, baseline, tuple(weights), observed_current_weights=observed,
            )
            if not result.weights and not partial:
                return result, None
            after = cash-spent-cost
            power = account.buying_power_cny
            if shadow_budget:
                if shadow_budget.available_cash is None:
                    power = None
                elif power is not None:
                    power = min(power, shadow_budget.available_cash)
                opened = sum(
                    candidate[leg.symbol] * leg.price for leg in legs if not leg.held
                )
                if shadow_budget.new_position_limit is not None and (
                    opened > shadow_budget.new_position_limit * 100
                ):
                    return replace(result, weights=(), reason_codes=("NEW_POSITION_LIMIT",)), None
                if purchases > shadow_budget.gross_buy_limit * 100:
                    return replace(result, weights=(), reason_codes=("GROSS_BUY_LIMIT",)), None
            if purchases and (power is None or purchases + buy_cost > power * 100 + sale_proceeds):
                return replace(result, weights=(), reason_codes=("BUYING_POWER_UNAVAILABLE",)), None
            if nav <= cost:
                return replace(result, weights=(), reason_codes=("NONPOSITIVE_POST_NAV",)), None
            if shadow_budget and (
                sum(candidate[leg.symbol] * leg.price for leg in legs) / Decimal(100)
                - shadow_budget.current_risk_notional > shadow_budget.net_increase_limit
            ):
                return replace(result, weights=(), reason_codes=("NET_INCREASE_LIMIT",)), None
            if shadow_budget and not partial and (
                sum(candidate[leg.symbol] * leg.price for leg in legs)
                > shadow_budget.hard_cap_weight * (nav - cost)
                or any(candidate[leg.symbol] * leg.price
                       > shadow_budget.max_single_weight * (nav - cost)
                       for leg in legs)
            ):
                return replace(result, weights=(), reason_codes=("SHADOW_HARD_CAP",)), None
            if Decimal(after) < Decimal(nav)*Decimal(str(context.min_cash)):
                return replace(result, weights=(), reason_codes=("CASH_AFTER_FEES",)), None
            try:
                notionals = {
                    leg.symbol: Decimal(candidate[leg.symbol] * leg.price) / 100 for leg in legs
                }
                post_nav = Decimal(nav - cost) / 100
                if partial:
                    assert shadow_budget is not None
                    before = excess(original_notional, Decimal(nav) / 100)
                    held_after_fees = excess(original_notional, post_nav)
                    residual = excess(notionals, post_nav)
                    if (
                        purchases or not sale_proceeds or before is None
                        or held_after_fees is None or residual is None
                        or any(value > held_after_fees[key] for key, value in residual.items())
                        or not any(value < before[key] for key, value in residual.items())
                    ):
                        raise ValueError("no component-wise reduction of the existing excess")
                    # A candidate with no excess must pass the original, unrelaxed constraints.
                    if not any(residual.values()):
                        return verify(candidate)
                    relaxed = replace(
                        context, target_exposure=1.0, max_single=1.0,
                        group_caps={group: 1.0 for group in context.group_caps},
                    )
                    result = validate_allocation(
                        relaxed, np.asarray(weights), method=baseline.method,
                        status="PARTIAL_REDUCTION",
                    )
                    if not result.weights:
                        return result, None
                elif shadow_budget and not shadow_budget.permits_final_risk(notionals, post_nav):
                    raise ValueError("portfolio exceeds frozen covariance budget")
                check_risk({
                    company: float(notionals[leg.symbol] / post_nav)
                    for company, leg in zip(aligned.company_ids, legs, strict=True)
                })
            except ValueError:
                return replace(result, weights=(), reason_codes=("PROJECTED_RISK_LIMIT",)), None
            error = sum((weight - leg.target) ** 2
                        for weight, leg in zip(weights, legs, strict=True))
            error += (after / nav - (1 - sum(leg.target for leg in legs))) ** 2
            return replace(result, cash_after_cost=after/nav, one_off_cost_fraction=cost/nav), (
                error + request.transaction_cost_penalty * cost/nav
            )

        held = {leg.symbol: leg.held for leg in legs}
        quantities = dict(held)
        result, no_trade = verify(held)
        objective = no_trade
        preferred = {}
        minimum = {}
        for leg in legs:
            target_delta = abs(leg.target * nav / leg.price - leg.held)
            options = [
                values[min(len(values)-1, max(0, round((target_delta-values.start)/values.step)))]
                for values in leg.choices
            ]
            delta = min(options, key=lambda value: abs(value-target_delta))
            preferred[leg.symbol] = leg.held + leg.sign * delta
            minimum[leg.symbol] = leg.held + leg.sign * min(values.start for values in leg.choices)
        proposals = [
            {leg.symbol: preferred[leg.symbol] if leg.sign > 0 else leg.held for leg in legs},
            preferred, minimum,
        ]
        for leg in legs:
            proposals.append({**held, leg.symbol: preferred[leg.symbol]})
            proposals.append({**held, leg.symbol: minimum[leg.symbol]})
        for candidate in proposals:
            checked, score = verify(candidate)
            if score is not None and (objective is None or score < objective - 1e-12):
                quantities, result, objective = candidate, checked, score
        # Reinvest the proceeds of an eligible sale across individually affordable buy lots.
        sales = {leg.symbol: preferred[leg.symbol] if leg.sign < 0 else leg.held for leg in legs}
        for base in (held, sales):
            basket = dict(base)
            ordered = sorted(legs, key=lambda leg: -abs(leg.target - leg.held * leg.price / nav))
            for leg in ordered:
                if leg.sign <= 0:
                    continue
                for grid in leg.choices:
                    desired = preferred[leg.symbol] - leg.held
                    hi = min(len(grid) - 1, (desired - grid.start) // grid.step)
                    lo = 0
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        trial = {**basket, leg.symbol: leg.held + grid[mid]}
                        checked, score = verify(trial)
                        if score is None:
                            hi = mid - 1
                        else:
                            basket = trial
                            if objective is None or score < objective - 1e-12:
                                quantities, result, objective = trial, checked, score
                            lo = mid + 1
        comparison = None
        if request.compare_milp:
            comparison, incumbent = solve_discrete(
                legs, context, fees, nav, cash, time_limit=solver_policy["time_limit_seconds"],
                node_limit=int(solver_policy["node_limit"]),
                relative_gap=solver_policy["relative_gap"],
            )
            heuristic_score = objective
            selected = "HEURISTIC" if objective is not None else "NONE"
            reason = comparison.reason
            score = None
            if incumbent is not None:
                alternative, score = verify(incumbent)
                if score is None:
                    reason = ",".join(alternative.reason_codes)
                elif objective is None or score < objective - 1e-12:
                    quantities, result, objective, selected = incumbent, alternative, score, "MILP"
            comparison = comparison.model_copy(update={
                "heuristic_objective": heuristic_score, "objective": score,
                "feasible": score is not None,
                "selected_method": selected, "reason": reason or "LINEAR_SURROGATE_CANDIDATE",
                "status": "LIMIT" if comparison.status == "OPTIMAL" else comparison.status,
                "relative_gap": None,
            })
        if no_trade is not None and objective is not None and (
            no_trade - objective < request.minimum_objective_improvement
        ):
            quantities = held
            result, objective = verify(held)
        if account.reader.revision_vector()[account.lane.value.lower()] != account.revision:
            return declined("ACCOUNT_REVISION_CHANGED_DURING_ASSESSMENT", status="STALE_CONTEXT")
        residual_cny: dict[str, Decimal] = {}
        if objective is None and shadow_budget:
            for candidate in [sales, *proposals]:
                checked, score = verify(candidate, partial=True)
                if score is not None and (objective is None or score < objective):
                    quantities, result, objective = candidate, checked, score
            if objective is not None:
                fee = sum(leg.cost(quantities[leg.symbol] - leg.held, fees) for leg in legs)
                notionals = {
                    leg.symbol: Decimal(quantities[leg.symbol] * leg.price) / 100 for leg in legs
                }
                residual_cny = {key: value for key, value in (
                    excess(notionals, Decimal(nav - fee) / 100) or {}
                ).items() if value > 0}
        if objective is None or not result.weights:
            return PortfolioImplementationAssessment(
                status="INFEASIBLE", reason_codes=list(result.reason_codes),
                account_revision=account.revision, created_at=request.intent.as_of,
                solver_comparison=comparison,
            )
        charged = sum(leg.cost(quantities[leg.symbol] - leg.held, fees) for leg in legs)
        post_nav = nav - charged
        return PortfolioImplementationAssessment(
            status="PARTIAL_RISK_REDUCTION" if residual_cny else "RESEARCH_PROJECTED",
            residual_risk_cny=residual_cny, projected_quantities=quantities,
            review_triggers=(
                ["ACCOUNT_CASH_OR_SELLABILITY_CHANGED", "REGISTERED_RISK_BUDGET_REVISED"]
                if shadow_budget and (
                    residual_cny or sum(quantities[leg.symbol] * leg.price for leg in legs)
                    != shadow_budget.target_weight * post_nav
                ) else []
            ),
            delta_quantities={leg.symbol: quantities[leg.symbol] - leg.held for leg in legs},
            post_trade_nav_fen=post_nav, implementation_cost_fen=charged,
            post_trade_weights={
                leg.symbol: quantities[leg.symbol] * leg.price / post_nav for leg in legs
            },
            no_trade_objective=no_trade, selected_objective=objective,
            solver_comparison=comparison,
            projected_weights=dict(zip(aligned.company_ids, result.weights, strict=True)),
            reason_codes=["READ_ONLY_PROJECTION_NOT_EXECUTION_AUTHORIZATION",
                          "REBASED_ACCOUNT_AND_COST_CONTEXT"],
            context_fingerprint=result.context_fingerprint, account_revision=account.revision,
            total_l1_turnover=result.turnover, one_off_cost_fraction=result.one_off_cost_fraction,
            cash_after_cost=result.cash_after_cost,
            annualized_volatility=result.annualized_volatility,
            target_exposure_deviation=result.target_deviation, created_at=request.intent.as_of,
        )
    except _MissingProof as exc:
        return declined(
            str(exc), status=(
                "STALE_CONTEXT"
                if "DRIFT" in str(exc) or "CONTEXT_CHANGED" in str(exc) else "UNQUALIFIED"
            ),
        )
    except (OSError, ValueError, AStockError, sqlite3.Error):
        return declined("CANONICAL_IMPLEMENTATION_PROOF_INVALID")
