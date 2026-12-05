"""Cash-funded selection against a fixed, capped equal-weight reference."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations, product
from math import comb, prod
from time import monotonic
from typing import Any

from astock.portfolio.regime_budget import ShadowRiskBudget
from astock.portfolio.research_sizing import _declaration_floor, research_buy_units, staged_buy_fee
from astock.schemas.paper import ReplayFeeSchedule
from astock.schemas.portfolio_decision import InstrumentTradingUnitRule

_ZERO = Decimal(0)
_ONE = Decimal(1)
SELECTION_VERSION = "full-investment-discrete-selection-v2"


@dataclass(frozen=True)
class SelectionAsset:
    instrument_id: str
    industry_id: str
    price: Decimal
    rule: InstrumentTradingUnitRule
    schedule: ReplayFeeSchedule | None = None
    net_edge: Decimal | None = None

    def cost(
        self, quantity: int, fee_rate: Decimal, slip_rate: Decimal,
    ) -> tuple[Decimal, Decimal, Decimal]:
        nominal = self.price * quantity
        minimum, step = research_buy_units(self.rule)
        fee = staged_buy_fee(quantity, self.price, minimum, step, fee_rate,
                             self.schedule, self.rule.maximum_order_quantity)
        return nominal, fee, nominal * slip_rate

    def floor(self, shares: int) -> int:
        minimum, step = research_buy_units(self.rule)
        return _declaration_floor(shares // step, minimum, step, self.rule.maximum_order_quantity)

    def next_quantity(self, shares: int) -> int:
        minimum, step = research_buy_units(self.rule)
        if not shares:
            return minimum
        proposed = shares + step
        if self.floor(proposed) == proposed:
            return proposed
        maximum = self.rule.maximum_order_quantity
        if maximum is None or maximum // step * step < minimum:
            raise ValueError("invalid declaration capacity")
        return (shares // (maximum // step * step) + 1) * minimum


@dataclass(frozen=True)
class SelectionCandidate:
    quantities: dict[str, int]
    notional: dict[str, Decimal]
    fees: dict[str, Decimal]
    slippage: dict[str, Decimal]
    cash: Decimal
    distance: Decimal
    distance_squared: Decimal

    def summary(self) -> dict[str, Any]:
        return {
            "quantities": self.quantities, "nominal_value": sum(self.notional.values(), _ZERO),
            "fees": sum(self.fees.values(), _ZERO), "slippage": sum(self.slippage.values(), _ZERO),
            "residual_cash": self.cash, "distance": self.distance,
        }


@dataclass(frozen=True)
class SelectionResult:
    selected: SelectionCandidate | None
    audit: dict[str, Any]


@dataclass
class _Search:
    assets: dict[str, SelectionAsset]
    capital: Decimal
    budget: Decimal
    single: Decimal
    industry: Decimal
    count: int
    fee_rate: Decimal
    slip_rate: Decimal
    feasible: Callable[[Mapping[str, Decimal]], bool] | None
    remaining: int
    deadline: float
    shadow_budget: ShadowRiskBudget | None = None
    evaluated: int = 0
    projection_checks: int = 0

    def __post_init__(self) -> None:
        if self.shadow_budget is not None:
            if self.shadow_budget.current_risk_notional or self.shadow_budget.account_id:
                raise ValueError("existing account holdings require the transition selector")
            if self.shadow_budget.frozen_nav != self.capital:
                raise ValueError("selection capital differs from frozen NAV")
            self.budget = min(self.budget, self.shadow_budget.available_cash or _ZERO)
            self.single = min(self.single, self.capital * self.shadow_budget.max_single_weight)

    @property
    def nominal_limit(self) -> Decimal:
        if self.shadow_budget is None:
            return self.capital
        if not self.shadow_budget.allow_new_positions:
            return _ZERO
        open_limit = self.shadow_budget.new_position_limit
        return min(
            self.capital * self.shadow_budget.target_weight, self.shadow_budget.hard_notional,
            self.shadow_budget.gross_buy_limit, self.capital if open_limit is None else open_limit,
        )

    def tick(self) -> bool:
        if self.remaining <= 0 or monotonic() >= self.deadline:
            return False
        self.remaining -= 1
        self.evaluated += 1
        return True

    def price(self, asset: SelectionAsset, quantity: int) -> tuple[Decimal, Decimal, Decimal]:
        return asset.cost(quantity, self.fee_rate, self.slip_rate)

    def evaluate(self, shares: dict[str, int]) -> SelectionCandidate | None:
        nominal, fees, slippage = {}, {}, {}
        industries: dict[str, Decimal] = {}
        for key, quantity in shares.items():
            asset = self.assets[key]
            if not quantity or asset.floor(quantity) != quantity:
                return None
            value, cost, slip = self.price(asset, quantity)
            if asset.net_edge is not None and value * asset.net_edge <= cost + slip:
                return None
            nominal[key], fees[key], slippage[key] = value, cost, slip
            industries[asset.industry_id] = industries.get(asset.industry_id, _ZERO) + value
            if value > self.single or industries[asset.industry_id] > self.industry:
                return None
        spend = sum(nominal.values(), _ZERO) + sum(fees.values()) + sum(slippage.values())
        if spend > self.budget:
            return None
        weights = {key: value / self.capital for key, value in nominal.items()}
        if self.feasible is not None and not self.feasible(weights):
            return None
        weight = self.shadow_budget.target_weight if self.shadow_budget else _ONE
        if self.shadow_budget is not None:
            nominal_total = sum(nominal.values(), _ZERO)
            final_nav = self.capital - (spend - nominal_total)
            if (nominal_total > self.nominal_limit
                    or nominal_total > final_nav * self.shadow_budget.hard_cap_weight
                    or not self.shadow_budget.permits_final_risk(nominal, final_nav)):
                return None
        reference = weight / self.count
        cash = self.capital - spend
        distance_sq = (
            sum((weight - reference) ** 2 for weight in weights.values())
            + (self.count - len(weights)) * reference**2 + (cash / self.capital - (1 - weight)) ** 2
        )
        return SelectionCandidate(dict(sorted(shares.items())), nominal, fees, slippage,
                                  cash, distance_sq.sqrt(), distance_sq)

    def upper(self, shares: dict[str, int], key: str) -> int:
        """Necessary nominal bounds, valid even for joint changes under signed-factor caps."""
        asset = self.assets[key]
        other = {name: self.assets[name].price * quantity for name, quantity in shares.items()
                 if name != key}
        group_spend = sum(value for name, value in other.items()
                          if self.assets[name].industry_id == asset.industry_id)
        available = self.budget / (1 + self.fee_rate + self.slip_rate) - sum(other.values())
        limit = min(self.single, self.industry - group_spend, available)
        if self.shadow_budget is not None:
            limit = min(limit, self.nominal_limit - sum(other.values()))
        return asset.floor(max(0, int(limit / asset.price)))

    def extension(self, candidate: SelectionCandidate) -> bool | None:
        """Search joint increases even when a signed constraint blocks one-leg changes."""
        shares = candidate.quantities.copy()
        keys = tuple(self.assets)
        possible = {}
        for key in keys:
            old = shares.get(key, 0)
            if not old and len(shares) == self.count:
                continue
            first = self.assets[key].next_quantity(old)
            if first <= self.upper(shares, key):
                possible[key] = first
        # Inspect every direct witness before exploring joint increases with signed factors.
        # The per-key upper bounds only decrease as other legs are increased.
        for key, quantity in possible.items():
            if not self.tick():
                return None
            if self.evaluate({**shares, key: quantity}) is not None:
                return True
        keys = tuple(possible)

        def visit(start: int) -> bool | None:
            for index in range(start, len(keys)):
                key = keys[index]
                old = shares.get(key, 0)
                if not old and len(shares) == self.count:
                    continue
                asset = self.assets[key]
                upper = self.upper(shares, key)
                if upper <= old:
                    continue
                quantity = asset.next_quantity(old)
                while quantity <= upper:
                    if not self.tick():
                        return None
                    shares[key] = quantity
                    if self.evaluate(shares) is not None:
                        return True
                    joint = visit(index + 1)
                    if joint is not False:
                        return joint
                    quantity = asset.next_quantity(quantity)
                if old:
                    shares[key] = old
                else:
                    shares.pop(key, None)
            return False

        return visit(0) if keys else False

    def projection_feasible(self, shares: dict[str, int]) -> bool:
        self.projection_checks += 1
        return self.evaluate(shares) is not None

    def fill(self, subset: tuple[str, ...], seed: dict[str, int]) -> dict[str, int]:
        """Grow existing orders within the same list using exact split-ticket fees."""
        shares = dict(seed)
        preserve_feasibility = self.shadow_budget is not None or (
            self.feasible is not None and self.projection_feasible(shares)
        )
        for key in subset:
            asset = self.assets[key]
            _, step = research_buy_units(asset.rule)
            old = shares[key]
            other_spend = sum(sum(self.price(self.assets[name], quantity))
                              for name, quantity in shares.items() if name != key)
            lo, hi = old // step, self.upper(shares, key) // step
            best = old
            while lo <= hi:
                middle = (lo + hi) // 2
                quantity = asset.floor(middle * step)
                feasible = (
                    not preserve_feasibility or self.projection_feasible({**shares, key: quantity})
                )
                if feasible and sum(self.price(asset, quantity)) <= self.budget - other_spend:
                    best = max(best, quantity)
                    lo = middle + 1
                else:
                    hi = middle - 1
            shares[key] = best
        return shares


def continuous_cash_targets(
    industries: Mapping[str, str], *, capital: Decimal, max_total: Decimal,
    max_single: Decimal, max_industry: Decimal,
) -> dict[str, Decimal]:
    """Project equal cash budgets onto the investable total and the symmetric exposure caps."""
    remaining = capital * max_total
    group_counts = Counter(industries.values())
    limits = {key: min(capital * max_single, capital * max_industry / group_counts[group])
              for key, group in industries.items()}
    targets: dict[str, Decimal] = {}
    for key in sorted(limits, key=lambda name: (limits[name], name)):
        # Do not round a recurring equal share repeatedly against a shrinking denominator.
        equal = remaining / (len(limits) - len(targets))
        if limits[key] >= equal:
            targets.update(dict.fromkeys(limits.keys() - targets.keys(), equal))
            break
        targets[key] = limits[key]
        remaining -= limits[key]
    return dict(sorted(targets.items()))


def _equal_seed(
    search: _Search, keys: tuple[str, ...], minimums: dict[str, int], upper: dict[str, int],
) -> dict[str, int]:
    targets = continuous_cash_targets(
        {key: search.assets[key].industry_id for key in keys}, capital=search.capital,
        max_total=search.budget / search.capital, max_single=search.single / search.capital,
        max_industry=search.industry / search.capital,
    )
    rate = 1 + search.fee_rate + search.slip_rate
    equal = {key: min(upper[key], max(minimums[key], search.assets[key].floor(
        int(targets[key] / (rate * search.assets[key].price))
    ))) for key in keys}
    # Begin with a cash-feasible water level even when mandatory expensive lots crowd out
    # equal-sized orders. Every resulting vector is verified at its exact ticket costs.
    low, high = 0, 1024
    while low < high:
        middle = (low + high + 1) // 2
        seed = {key: max(minimums[key], search.assets[key].floor(
            minimums[key] + (equal[key] - minimums[key]) * middle // 1024)) for key in keys}
        spend = sum(sum(search.price(search.assets[key], qty)) for key, qty in seed.items())
        if spend <= search.budget:
            low = middle
        else:
            high = middle - 1
    equal = {key: max(minimums[key], search.assets[key].floor(
        minimums[key] + (equal[key] - minimums[key]) * low // 1024)) for key in keys}
    return equal


def _exchange_seeds(
    search: _Search, current: SelectionCandidate, minimums: Mapping[str, int],
) -> Iterator[dict[str, int]]:
    """Release donor lots, then use the same refill over every held name, including the donor."""
    keys = tuple(current.quantities)
    pairs = sorted(
        ((a, b) for a in keys for b in keys if a != b),
        key=lambda pair: (current.notional[pair[1]] - current.notional[pair[0]], pair),
    )
    for donor, receiver in pairs:
        asset = search.assets[donor]
        _, step = research_buy_units(asset.rule)
        difference = current.notional[donor] - current.notional[receiver]
        crossing = max(1, int(difference / (2 * step * asset.price)))
        for lots in sorted({1, 2, crossing, crossing + 1}):
            quantity = asset.floor(current.quantities[donor] - lots * step)
            if quantity < minimums[donor]:
                continue
            seed = {**current.quantities, donor: quantity}
            order = (receiver, *(key for key in keys if key not in (donor, receiver)), donor)
            yield search.fill(order, seed)


def _subset_candidates(
    search: _Search, keys: tuple[str, ...], local_budget: int, statuses: Counter[str],
) -> tuple[list[SelectionCandidate], int, SelectionCandidate | None]:
    """Find terminal baskets from continuous targets, bounded exact grids and lot exchanges."""
    search.remaining = local_budget
    minimums = {key: research_buy_units(search.assets[key].rule)[0] for key in keys}
    upper = {key: search.upper(minimums, key) for key in keys}
    if any(upper[key] < minimums[key] for key in keys):
        return [], 0, None
    seen: set[tuple[tuple[str, int], ...]] = set()
    maximal: list[SelectionCandidate] = []
    unresolved = 0
    unverified = None

    def consider(shares: dict[str, int]) -> None:
        nonlocal unresolved, unverified
        identity = tuple(sorted(shares.items()))
        if identity in seen or not search.tick():
            return
        seen.add(identity)
        candidate = search.evaluate(shares)
        if candidate is None:
            return
        extension = search.extension(candidate)
        if extension is False:
            maximal.append(candidate)
        elif extension is None:
            unresolved += 1
            if unverified is None or candidate.distance < unverified.distance:
                unverified = candidate

    # Seed every subset before a low-quantity lattice point can consume the proof budget.
    equal = _equal_seed(search, keys, minimums, upper)
    for order in (keys, keys[::-1]):
        consider(search.fill(order, equal))
    consider(equal)
    if not maximal and (search.feasible is not None or search.shadow_budget is not None):
        for order in (keys, keys[::-1]):
            consider(search.fill(order, minimums))
    spaces = [range(minimums[key], upper[key] + 1, search.assets[key].rule.buy_lot_size)
              for key in keys]
    if prod(len(space) for space in spaces) <= min(128, max(1, local_budget // 4)):
        statuses["SMALL_QUANTITY_GRID"] += 1
        for quantities in product(*spaces):
            if search.remaining <= 0 or monotonic() >= search.deadline:
                break
            consider(dict(zip(keys, quantities, strict=True)))
    elif maximal:
        statuses["BOUNDED_LOT_EXCHANGE"] += 1
        for _ in range(16):
            current = _winner(maximal)
            for trial in _exchange_seeds(search, current, minimums):
                if search.remaining <= 0 or monotonic() >= search.deadline:
                    break
                consider(trial)
            if _winner(maximal) == current:
                break
    return maximal, unresolved, unverified


def _winner(candidates: Sequence[SelectionCandidate]) -> SelectionCandidate:
    return min(candidates, key=lambda item: (
        item.distance_squared, item.cash, tuple(item.quantities.items()),
    ))


def _legacy_winner(
    candidates: Sequence[SelectionCandidate], epsilon: Decimal,
) -> SelectionCandidate:
    """Read historical v1 audits with their original tie-breaking semantics."""
    best = min(item.distance for item in candidates)
    return min((item for item in candidates if item.distance <= best + epsilon), key=lambda item: (
        -sum(item.notional.values()), sum(item.fees.values()) + sum(item.slippage.values()),
        tuple(item.quantities.items()),
    ))


def _comparison_indices(
    roster: Mapping[str, SelectionAsset], candidates: Sequence[SelectionCandidate], count: int,
    fee_rate: Decimal, slip_rate: Decimal, epsilon: Decimal,
    index: Callable[[SelectionCandidate], int], *, legacy: bool = False,
) -> dict[str, Any]:
    def ranked(pool: Sequence[SelectionCandidate]) -> int | None:
        if not pool:
            return None
        winner = _legacy_winner(pool, epsilon) if legacy else _winner(pool)
        chosen = index(winner)
        # Preserve the true distance boundary when a tolerance tie changes the winner.
        closest = min(pool, key=lambda item: item.distance)
        if legacy and closest.distance < winner.distance:
            index(closest)
        return chosen

    def minimum_cost(key: str) -> Decimal:
        asset = roster[key]
        minimum, _ = research_buy_units(asset.rule)
        return sum(asset.cost(minimum, fee_rate, slip_rate), _ZERO)

    selected = ranked(candidates)
    highest_deployment = min(candidates, key=lambda item: (
        -sum(item.notional.values()), item.distance, tuple(item.quantities.items()),
    ), default=None)
    highest_index = index(highest_deployment) if highest_deployment is not None else None
    expensive = set(sorted(roster, key=lambda key: (-minimum_cost(key), key))[:count])
    expensive_index = ranked([item for item in candidates if item.quantities.keys() == expensive])
    by_security = {}
    for key in roster:
        by_security[key] = {
            "with": ranked([item for item in candidates if key in item.quantities]),
            "without": ranked([item for item in candidates if key not in item.quantities]),
        }
    return {
        "selected_index": selected, "highest_nominal_deployment_index": highest_index,
        "highest_minimum_ticket_subset_index": expensive_index, "security_comparisons": by_security,
    }


def validate_frozen_comparisons(
    assets: Sequence[SelectionAsset], audit: Mapping[str, Any],
    checked: Sequence[SelectionCandidate],
) -> None:
    """Recompute attribution indices among the audited and independently repriced alternatives."""
    def signature(candidate: SelectionCandidate) -> tuple[tuple[str, int], ...]:
        return tuple(sorted(candidate.quantities.items()))

    by_vector = {signature(item): position for position, item in enumerate(checked)}
    alternatives = audit["alternatives"]
    if len(by_vector) != len(checked) or len(checked) != len(alternatives):
        raise ValueError("frozen alternatives must carry distinct verified quantity vectors")
    if any(item.quantities != row["quantities"]
           for item, row in zip(checked, alternatives, strict=True)):
        raise ValueError("frozen comparison rows differ from the verified order")

    expected = _comparison_indices(
        _unique_assets(assets), checked, int(audit["reference_count"]),
        Decimal(str(audit["cost_rate"])), Decimal(str(audit["slippage_rate"])),
        Decimal(str(audit["absolute_distance_tolerance"])), lambda item: by_vector[signature(item)],
        legacy=audit["schema_version"] == "full-investment-discrete-selection-v1",
    )
    for name, value in expected.items():
        if name != "security_comparisons":
            if name not in audit:
                raise ValueError("missing frozen comparison index")
            _validate_index(audit[name], value)
    actual_groups = audit.get("security_comparisons")
    expected_groups = expected["security_comparisons"]
    if not isinstance(actual_groups, Mapping) or actual_groups.keys() != expected_groups.keys():
        raise ValueError("frozen comparison keys differ from the eligible roster")
    for key, group in expected_groups.items():
        actual = actual_groups[key]
        if not isinstance(actual, Mapping) or actual.keys() != group.keys():
            raise ValueError("frozen alternative group must contain with and without indices")
        for side, expected_index in group.items():
            _validate_index(actual[side], expected_index)


def _validate_index(actual: Any, expected: int | None) -> None:
    if type(actual) is not type(expected) or actual != expected:
        raise ValueError("frozen comparison index differs from the verified alternative")


def _unique_assets(assets: Sequence[SelectionAsset]) -> dict[str, SelectionAsset]:
    roster = {}
    for asset in sorted(assets, key=lambda item: item.instrument_id):
        if asset.instrument_id in roster and roster[asset.instrument_id] != asset:
            raise ValueError("conflicting frozen inputs for " + asset.instrument_id)
        if not asset.price.is_finite() or asset.price <= 0:
            raise ValueError("invalid frozen price")
        roster[asset.instrument_id] = asset
    return roster


def _frozen_candidate(
    assets: Sequence[SelectionAsset], quantities: Mapping[str, int], *, capital: Decimal,
    max_count: int, max_total: Decimal, max_single: Decimal, max_industry: Decimal,
    fee_rate: Decimal, slippage_rate: Decimal, min_count: int = 1,
    feasible: Callable[[Mapping[str, Decimal]], bool] | None = None,
    shadow_budget: ShadowRiskBudget | None = None,
    quantity_budget: int = 4096, time_limit: float = 10,
) -> tuple[_Search, SelectionCandidate]:
    """Replay the cash identity, declaration rules, explicit limits and maximality proof."""
    roster = _unique_assets(assets)
    count = min(len(roster), max_count)
    rates = (max_total, max_single, max_industry, fee_rate, slippage_rate)
    if (not capital.is_finite() or capital <= 0 or quantity_budget < 1 or time_limit <= 0
            or any(not value.is_finite() or not 0 <= value <= 1 for value in rates)):
        raise ValueError("invalid frozen selection bounds")
    if (not 1 <= min_count <= len(quantities) <= count or not quantities.keys() <= roster.keys()
            or any(type(qty) is not int or qty <= 0 for qty in quantities.values())):
        raise ValueError("invalid frozen quantities or cardinality")
    search = _Search(roster, capital, capital * max_total, capital * max_single,
                     capital * max_industry, count, fee_rate, slippage_rate,
                     feasible, quantity_budget, monotonic() + time_limit, shadow_budget)
    candidate = search.evaluate(dict(quantities))
    if candidate is None:
        raise ValueError("frozen selection violates price, cost, lot or explicit constraints")
    return search, candidate


def evaluate_frozen_selection(
    assets: Sequence[SelectionAsset], quantities: Mapping[str, int], *, capital: Decimal,
    max_count: int, max_total: Decimal, max_single: Decimal, max_industry: Decimal,
    fee_rate: Decimal, slippage_rate: Decimal, min_count: int = 1,
    feasible: Callable[[Mapping[str, Decimal]], bool] | None = None,
    shadow_budget: ShadowRiskBudget | None = None,
) -> SelectionCandidate:
    """Verify exact quantities, caps and costs without searching for another allocation."""
    return _frozen_candidate(
        assets, quantities, capital=capital, max_count=max_count, max_total=max_total,
        max_single=max_single, max_industry=max_industry, fee_rate=fee_rate,
        slippage_rate=slippage_rate, min_count=min_count, feasible=feasible,
        shadow_budget=shadow_budget,
    )[1]


def validate_frozen_selection(
    assets: Sequence[SelectionAsset], quantities: Mapping[str, int], *, capital: Decimal,
    max_count: int, max_total: Decimal, max_single: Decimal, max_industry: Decimal,
    fee_rate: Decimal, slippage_rate: Decimal, min_count: int = 1,
    feasible: Callable[[Mapping[str, Decimal]], bool] | None = None,
    shadow_budget: ShadowRiskBudget | None = None,
    quantity_budget: int = 4096, time_limit: float = 10,
) -> SelectionCandidate:
    """Replay the cash identity, declaration rules, explicit limits and maximality proof."""
    search, candidate = _frozen_candidate(
        assets, quantities, capital=capital, max_count=max_count, max_total=max_total,
        max_single=max_single, max_industry=max_industry, fee_rate=fee_rate,
        slippage_rate=slippage_rate, min_count=min_count, feasible=feasible,
        shadow_budget=shadow_budget,
        quantity_budget=quantity_budget, time_limit=time_limit,
    )
    extension = search.extension(candidate)
    if extension is None:
        raise ValueError("FROZEN_SELECTION_MAXIMALITY_UNVERIFIED")
    if extension:
        raise ValueError("frozen selection permits a legal increase")
    return candidate


def select_full_investment(
    assets: Sequence[SelectionAsset], *, capital: Decimal, max_count: int, max_total: Decimal,
    max_single: Decimal, max_industry: Decimal, fee_rate: Decimal, slippage_rate: Decimal,
    epsilon_d: Decimal, min_count: int = 1,
    feasible: Callable[[Mapping[str, Decimal]], bool] | None = None,
    shadow_budget: ShadowRiskBudget | None = None,
    subset_budget: int = 128, quantity_budget: int = 4096, time_limit: float = 10,
) -> SelectionResult:
    if (not capital.is_finite() or capital <= 0 or max_count < 1 or min_count < 1
            or min_count > max_count or subset_budget < 1 or quantity_budget < 1
            or not 0 < time_limit <= 3600):
        raise ValueError("invalid capital, cardinality or search budget")
    rates = (max_total, max_single, max_industry, fee_rate, slippage_rate, epsilon_d)
    if any(not rate.is_finite() or not 0 <= rate <= 1 for rate in rates):
        raise ValueError("allocation caps, costs and distance tolerance must be finite fractions")
    roster = _unique_assets(assets)

    count = min(len(roster), max_count)
    total_subsets = sum(comb(len(roster), size) for size in range(min_count, count + 1))
    planned = min(subset_budget, total_subsets)
    search = _Search(roster, capital, capital * max_total, capital * max_single,
                     capital * max_industry, count, fee_rate, slippage_rate,
                     feasible, quantity_budget, monotonic() + time_limit, shadow_budget)
    checked = unresolved = exhausted = 0
    statuses: Counter[str] = Counter()
    verified: list[SelectionCandidate] = []
    best_unverified: SelectionCandidate | None = None
    for size in range(count, min_count - 1, -1):
        for keys in combinations(roster, size):
            remaining = quantity_budget - search.evaluated
            if checked >= planned or remaining <= 0 or monotonic() >= search.deadline:
                break
            # Preserve a fair share for later subsets under the same frozen budget.
            local_budget = max(1, remaining // (planned - checked))
            candidates, unknown, provisional = _subset_candidates(
                search, keys, local_budget, statuses,
            )
            verified.extend(candidates)
            unresolved += unknown
            if provisional and (
                best_unverified is None or provisional.distance < best_unverified.distance
            ):
                best_unverified = provisional
            exhausted += search.remaining == 0
            checked += 1
        if checked >= planned or monotonic() >= search.deadline:
            break

    selected = _winner(verified) if verified else None
    alternatives: list[dict[str, Any]] = []
    comparison_ids: dict[tuple[tuple[str, int], ...], int] = {}

    def index(candidate: SelectionCandidate) -> int:
        signature = tuple(candidate.quantities.items())
        if signature not in comparison_ids:
            comparison_ids[signature] = len(alternatives)
            alternatives.append(candidate.summary())
        return comparison_ids[signature]

    indices = _comparison_indices(
        roster, verified, count, fee_rate, slippage_rate, epsilon_d, index,
    )
    audit = {
        "schema_version": SELECTION_VERSION,
        "selected_target_budgets": continuous_cash_targets(
            {key: roster[key].industry_id for key in selected.quantities} if selected else {},
            capital=capital, max_total=min(max_total, search.nominal_limit / capital),
            max_single=max_single, max_industry=max_industry,
        ),
        "method": "EQUAL_WEIGHT_CONSTRAINED",
        "objective": "SORTED_NOMINAL_WEIGHTS_AND_RESIDUAL_CASH_L2",
        "eligible_count": len(roster), "reference_count": count,
        "absolute_distance_tolerance": _ZERO, "capital": capital,
        "max_total": max_total, "max_single": max_single, "max_industry": max_industry,
        "min_count": min_count, "max_count": max_count,
        "cost_rate": fee_rate, "slippage_rate": slippage_rate,
        "subset_budget": subset_budget, "quantity_budget": quantity_budget,
        "time_limit_seconds": time_limit, "subsets_total": total_subsets,
        "subsets_examined": checked,
        "quantity_vectors_checked": search.evaluated,
        "projection_feasibility_checks": search.projection_checks,
        "subsets_at_quantity_limit": exhausted,
        "time_limit_reached": monotonic() >= search.deadline, "proxy_search": dict(statuses),
        "verified_maximal_candidates": len(verified), "unverified_maximality_count": unresolved,
        "status": "BEST_VERIFIED_FEASIBLE_FOUND" if selected else (
            "EMPTY_ELIGIBLE_ROSTER" if not roster else "NO_VERIFIED_SOLUTION_IN_SEARCH"
        ),
        "maximality": "NO_LEGAL_COMPONENTWISE_INCREASE" if selected else None,
        "global_optimality_claim": False, **indices, "alternatives": alternatives,
        "unverified_feasible": best_unverified.summary() if best_unverified else None,
    }
    if shadow_budget is not None:
        nominal = sum(selected.notional.values(), _ZERO) if selected else _ZERO
        cash = selected.cash if selected else capital
        available = shadow_budget.available_cash
        restricted = None if available is None else max(_ZERO, capital - available)
        policy_cash = shadow_budget.target_cash
        policy_cash_held = (None if restricted is None
                            else min(policy_cash, max(_ZERO, cash - restricted)))
        audit.update({
            "schema_version": "shadow-budget-selection-v1",
            "shadow_budget": shadow_budget.model_dump(mode="json"),
            "target_policy_cash": policy_cash,
            "policy_cash_held": policy_cash_held,
            "post_cost_nav": nominal + cash,
            "risk_asset_notional": nominal,
            "allocation_mode": "SHADOW",
            "unavailable_cash": restricted,
            "budget_utilization": nominal / search.nominal_limit if search.nominal_limit else None,
            "budget_unspent_available_cash": (
                None if restricted is None or policy_cash_held is None
                else max(_ZERO, cash - restricted - policy_cash_held)
            ),
            "unexecutable_under_budget": [
                key for key, asset in roster.items()
                if search.upper({}, key) < research_buy_units(asset.rule)[0]
                or sum(asset.cost(research_buy_units(asset.rule)[0], fee_rate, slippage_rate))
                > search.budget
            ],
        })
        if not selected and (not roster or len(audit["unexecutable_under_budget"]) == len(roster)):
            audit["status"] = "NO_EXECUTABLE_NEW_POSITION"
    return SelectionResult(selected, audit)
