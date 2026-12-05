"""Flat-start shadow basket replay over one frozen research cohort, with no ledger writes."""

from __future__ import annotations

from bisect import bisect_left
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from functools import partial
from math import ceil
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from astock.core.errors import StorageError
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.experiments.market_evaluator import (
    FrozenMarketRelease,
    Session,
    quote_session_fill,
    validate_release_actions,
)
from astock.experiments.validation import Policy, digest
from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.investor_orchestration.regime import MarketRegimeService
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.market_data.official_calendar import load_official_trading_calendar
from astock.portfolio.regime_budget import ShadowRiskBudget, derive_registered_shadow_budget
from astock.schemas.full_research import RecommendationResearchReceipt
from astock.schemas.market import Market
from astock.schemas.portfolio_decision import InstrumentTradingUnitRule
from astock.schemas.prospective import ProspectiveTrialRecord
from astock.shadow.statistics import deterministic_cluster_bootstrap, maximum_drawdown

ZERO = Decimal(0)
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _basket_bytes(objects: ObjectStore, sha: str) -> bytes:
    try:
        size = objects.path_for(sha).stat().st_size
        if size > Policy().max_artifact_bytes:
            raise ValueError(f"basket input exceeds byte budget: {sha}")
        return objects.get_bytes(sha)
    except FileNotFoundError as error:
        raise ValueError(f"missing basket object: {sha}") from error
    except StorageError as error:
        if error.__cause__ is not None and not isinstance(error.__cause__, FileNotFoundError):
            raise
        raise ValueError(f"missing or corrupt basket object: {sha}") from error


def _registered[Model: BaseModel](
    state: StateStore, objects: ObjectStore, key: str, kind: str, model: type[Model],
) -> Model:
    row = state.artifact_record(key)
    if not row or row["type"] != kind:
        raise ValueError(f"missing registered {kind}")
    return model.model_validate_json(_basket_bytes(objects, str(row["object_hash"])))


def _security_key(identity: str) -> tuple[Market, str]:
    """Resolve the qualified security key used by market bars and research receipts."""
    if ":" in identity:
        venue, symbol = identity.split(":")
    else:
        symbol, venue = identity.split(".")
    return Market(venue), symbol


def _market_window(
    state: StateStore, objects: ObjectStore, release_ids: dict[str, str],
    sessions: list[date], benchmark: str, as_of: datetime,
) -> dict[str, FrozenMarketRelease]:
    if not release_ids or len(release_ids) * len(sessions) > Policy().max_bars:
        raise ValueError("empty or oversized comparison market window")
    releases = {}
    benchmark_path = None
    seen_securities: set[tuple[Market, str]] = set()
    for key, artifact_id in sorted(release_ids.items()):
        security = _security_key(key)
        if security in seen_securities:
            raise ValueError("duplicate market and symbol in frozen basket")
        seen_securities.add(security)
        release = _registered(
            state, objects, artifact_id, "StrategyCanonicalMarketRelease", FrozenMarketRelease,
        )
        if artifact_id != "StrategyCanonicalMarketRelease:" + digest(release):
            raise ValueError("canonical release identity mismatch")
        registered = state.artifact_record(artifact_id)
        if registered is None or datetime.fromisoformat(str(registered["created_at"])) > as_of:
            raise ValueError("canonical release unavailable at evaluation time")
        if len(release.source_snapshot_ids) > Policy().max_bars:
            raise ValueError("canonical source reference budget exceeded")
        for snapshot_id in release.source_snapshot_ids:
            snapshot = state.get_snapshot(snapshot_id)
            if (snapshot is None or snapshot.fetch_status != "SUCCEEDED"
                    or snapshot.available_to_system_at > as_of):
                raise ValueError("canonical source snapshot unavailable")
            _basket_bytes(objects, snapshot.object_sha256)
        bars = release.sessions
        if [s.bar.timestamp.astimezone(SHANGHAI).date() for s in bars] != sessions:
            raise ValueError("market dates must match every official session from decision close")
        if any(
            (s.bar.market, s.bar.symbol) != security or s.bar.symbol != release.symbol
            or s.bar.timestamp > as_of or s.bar.timestamp != s.benchmark.timestamp
            or s.benchmark.symbol != benchmark or s.bar.frequency != "1d"
            or s.bar.adjustment_mode != "NONE" or not s.limit_down <= s.bar.close <= s.limit_up
            for s in bars
        ):
            raise ValueError("market identity, dates or price basis differs from frozen comparison")
        path = tuple((s.benchmark.timestamp, s.benchmark.close) for s in bars)
        if (release.benchmark_id != benchmark
                or (benchmark_path is not None and path != benchmark_path)):
            raise ValueError("arms require the same benchmark path")
        benchmark_path = path
        validate_release_actions(release, Policy().max_bars, deferred_cash_dividends=True)
        economic_events = {(a.symbol, a.event_type, a.record_date, a.ex_date, a.pay_date)
                           for a in release.corporate_actions}
        if len(economic_events) != len(release.corporate_actions):
            raise ValueError("ambiguous duplicate economic action")
        releases[key] = release
    return releases


@dataclass(frozen=True)
class _Review:
    event: ProspectiveTrialRecord
    object_hash: str
    receipt: RecommendationResearchReceipt
    budget: ShadowRiskBudget
    basis: dict[str, str]
    prefix: dict[str, str]
    rules: dict[str, InstrumentTradingUnitRule]


def _eligible(receipt: RecommendationResearchReceipt) -> set[str]:
    return {c.instrument_id for c in receipt.candidate_rankings if c.eligible}


def _review_reference(event: ProspectiveTrialRecord, kind: str) -> str:
    refs = [r.artifact_id for r in event.frozen_inputs if r.artifact_type == kind]
    if len(refs) != 1:
        raise ValueError(f"review {event.funnel_event_id} requires one frozen {kind}")
    return refs[0]


def _review_inputs(
    state: StateStore, objects: ObjectStore, trial: ProspectiveTrialRecord, root: Path,
) -> dict[date, _Review]:
    protocol = trial.basket_protocol
    assert protocol is not None
    if not protocol.review_events:
        return {}
    reviews = {}
    research = FullResearchRecommendationService(project_root=root)
    with closing(state.connect()) as connection:
        for day, funnel in sorted(protocol.review_events.items()):
            row = connection.execute(
                "SELECT trial_event_id,object_hash FROM prospective_trial_event_index "
                "WHERE study_id=? AND funnel_event_id=?", (trial.study_id, funnel),
            ).fetchone()
            if row is None:
                raise ValueError(f"missing preregistered review {day} {funnel}")
            event = _registered(state, objects, row[0], "ProspectiveTrialRecord",
                                ProspectiveTrialRecord)
            artifact = state.artifact_record(row[0])
            if (not artifact or artifact["object_hash"] != row[1] or event.trial_event_id != row[0]
                    or event.study_id != trial.study_id or event.funnel_event_id != funnel
                    or event.research_trial_id != trial.research_trial_id
                    or event.independence_unit_id != trial.independence_unit_id
                    or event.governance_config_artifact_id != trial.governance_config_artifact_id
                    or event.governance_config_object_hash != trial.governance_config_object_hash
                    or event.basket_protocol is not None
                    or event.decision_time.astimezone(SHANGHAI).date() != day
                    or not trial.registered_at < event.registered_at <= event.decision_time
                    or datetime.fromisoformat(str(artifact["created_at"])) > event.decision_time):
                raise ValueError(f"late or unrelated basket review {day} {funnel}")
            _check_references(state, objects, event)
            receipt_id = _review_reference(event, "RecommendationResearchReceipt")
            budget_id = _review_reference(event, "ShadowRiskBudget")
            receipt = _registered(state, objects, receipt_id,
                                  "RecommendationResearchReceipt", RecommendationResearchReceipt)
            budget = _registered(state, objects, budget_id, "ShadowRiskBudget", ShadowRiskBudget)
            basis = _verify_regime_basis(state, objects, event, budget, root,
                                         receipt_id=receipt_id, budget_id=budget_id)
            if (receipt.as_of > event.registered_at or receipt.receipt_id != receipt_id
                    or receipt.as_of.astimezone(SHANGHAI).date() != day):
                raise ValueError(f"stale or unavailable review receipt {funnel}")
            assets = research._verify_full_investment_allocation(receipt)
            prefix = {}
            for ref in event.frozen_inputs:
                if ref.artifact_type == "StrategyCanonicalMarketRelease":
                    release = _registered(state, objects, ref.artifact_id, ref.artifact_type,
                                          FrozenMarketRelease)
                    bar = release.sessions[0].bar
                    key = f"{bar.market.value}:{bar.symbol}"
                    if key in prefix:
                        raise ValueError("duplicate security in frozen review history")
                    prefix[key] = ref.artifact_id
            if not receipt.portfolio.allocation_audit and receipt.portfolio.positions:
                raise ValueError(f"missing audited selection for review {funnel}")
            reviews[day] = _Review(event, str(row[1]), receipt, budget, basis, prefix,
                                   {a.instrument_id: a.rule for a in assets})
    return reviews


def _check_references(
    state: StateStore, objects: ObjectStore, trial: ProspectiveTrialRecord,
) -> None:
    if len(trial.frozen_inputs) > Policy().max_bars:
        raise ValueError("review input budget exceeded")
    for reference in trial.frozen_inputs:
        row = state.artifact_record(reference.artifact_id)
        if (row is None or row["type"] != reference.artifact_type
                or row["object_hash"] != reference.object_sha256
                or datetime.fromisoformat(str(row["created_at"])) > trial.registered_at
                or reference.available_at > trial.registered_at):
            raise ValueError("registered trial input binding changed")
        _basket_bytes(objects, reference.object_sha256)


def _verify_prefix(
    state: StateStore, objects: ObjectStore, review: _Review, covered: set[str],
    markets: dict[str, FrozenMarketRelease], dates: list[date], benchmark: str,
) -> None:
    qualified = {f"{venue.value}:{symbol}": key for key in covered
                 for venue, symbol in [_security_key(key)]}
    if qualified.keys() != review.prefix.keys():
        raise ValueError("review market prefix does not cover the prior and current basket")
    prefixes = _market_window(state, objects, review.prefix, dates, benchmark,
                              review.event.registered_at)
    prices = {v.instrument_id: v.current_price for v in review.receipt.valuations}
    for instrument, prefix in prefixes.items():
        key = qualified[instrument]
        release = markets[key]
        through = dates[-1]
        if (prefix.sessions != release.sessions[:len(dates)]
                or prefix.slippage_bps != release.slippage_bps
                or prefix.maximum_participation != release.maximum_participation
                or [v for v in prefix.fees if v.effective_from <= through]
                != [v for v in release.fees if v.effective_from <= through]
                or [v for v in prefix.corporate_actions if date.fromisoformat(v.ex_date) <= through]
                != [v for v in release.corporate_actions
                    if date.fromisoformat(v.ex_date) <= through]
                or prefix.sessions[-1].bar.timestamp > review.receipt.as_of
                or (key in _eligible(review.receipt)
                    and prices.get(key) != prefix.sessions[-1].bar.close)):
            raise ValueError("review prefix differs from the frozen execution or decision price")


def _review_budget(
    review: _Review, arm: str, fixed_weight: Decimal, regime: MarketRegimeService,
    nav: Decimal, cash: Decimal, equity: Decimal, units: list[Decimal],
) -> ShadowRiskBudget:
    decision_at = review.budget.decision_at
    assert decision_at is not None
    snapshot, overlay = regime.registered_shadow_overlay(review.budget.source_id, decision_at)
    if arm == "THREE_REGIME":
        return regime.shadow_budget(snapshot, overlay, decision_at=decision_at, frozen_nav=nav,
                                    current_risk_notional=equity, available_cash=cash,
                                    verified_unit_nav=units)
    return _static_budget(review.event.trial_event_id, review.receipt, overlay.user_limit_binding,
                          nav, cash, equity,
                          fixed_weight if arm == "FIXED_CONSERVATIVE" else Decimal(1))


def _static_budget(
    source_id: str, receipt: RecommendationResearchReceipt, limits: dict, nav: Decimal,
    cash: Decimal, equity: Decimal, weight: Decimal,
) -> ShadowRiskBudget:
    audit = receipt.portfolio.allocation_audit
    cap = Decimal(str(audit.get("max_total", 1)))
    single = Decimal(str(audit.get("max_single", 1)))
    if limits.get("profile_status") != "CONSERVATIVE_DEFAULT":
        cap = min(cap, Decimal(str(limits["max_total_equity_weight"])),
                  1 - Decimal(str(limits["minimum_cash_weight"])))
        single = min(single, Decimal(str(limits["max_single_name_weight"])))
    return ShadowRiskBudget(
        source_id=source_id, frozen_nav=nav, current_risk_notional=equity,
        target_weight=min(cap, weight), hard_cap_weight=cap, available_cash=cash,
        gross_buy_limit=nav * Decimal(str(limits.get("max_turnover", 1))),
        allow_new_positions=True, max_single_weight=single,
    )


def _review_targets(
    receipt: RecommendationResearchReceipt, allocation: ShadowRiskBudget, held: dict[str, int],
) -> dict[str, int]:
    # Preserve the receipt's admitted roster and pre-rounding relative targets.
    audit = receipt.portfolio.allocation_audit
    budgets = audit.get("selected_target_budgets")
    if not receipt.portfolio.positions:
        return dict.fromkeys(held, 0)
    if budgets is None:
        raise ValueError("review requires frozen pre-rounding targets")
    total = sum((Decimal(str(x)) for x in budgets.values()), ZERO)
    if total <= 0 and receipt.portfolio.positions:
        raise ValueError("review targets require positive frozen budgets")
    target = dict.fromkeys(held, 0)
    for p in receipt.portfolio.positions:
        amount = Decimal(str(budgets[p.instrument_id]))
        fraction = min(total / receipt.portfolio.capital, allocation.target_weight)
        target[p.instrument_id] = int(allocation.frozen_nav * fraction * amount
                                      / total / p.reference_price)
    return target


def _allows_buy(
    q: int, fee: int, *, key: str, price: int, cash: Decimal, equity: Decimal,
    receivable: Decimal, shares: dict[str, int], marks: dict[str, Decimal],
    buys: Decimal, sales: Decimal,
    new_buys: Decimal, is_new: bool, allocation: ShadowRiskBudget,
    review: _Review, candidates: dict, pairs: dict[str, Decimal],
) -> bool:
    audit = review.receipt.portfolio.allocation_audit
    held = shares.get(key, 0)
    purchase = q * price
    marked = {k: n * marks[k] for k, n in shares.items() if n}
    marked[key] = (held + q) * marks[key]
    nav = cash + equity + receivable - fee - q * (price - marks[key])
    if (nav <= 0 or purchase + fee > cash or buys + purchase > allocation.gross_buy_limit * 100
            or sum(marked.values()) > max(
                allocation.current_risk_notional * 100, allocation.target_weight * nav,
            )
            or buys + purchase - sales > allocation.net_increase_limit * 100
            or (is_new and (not allocation.allow_new_positions
                or (allocation.new_position_limit is not None
                    and new_buys + purchase > allocation.new_position_limit * 100)))
            or sum(marked.values()) > min(allocation.hard_cap_weight,
                Decimal(str(audit["max_total"]))) * nav
            or max(marked.values()) > min(allocation.max_single_weight,
                Decimal(str(audit["max_single"]))) * nav
            or marked.keys() - candidates.keys()
            or len(marked) > audit["max_count"]
            or not allocation.permits_final_risk(
                {k: v / 100 for k, v in marked.items()}, nav / 100)):
        return False
    weights = {k: v / nav for k, v in marked.items()}
    industries: dict[str, Decimal] = {}
    for instrument, weight in weights.items():
        group = candidates[instrument].industry_id
        industries[group] = industries.get(group, ZERO) + weight
    return (max(industries.values()) <= Decimal(str(audit["max_industry"]))
            and FullResearchRecommendationService._selection_feasible(
                weights, candidates, Decimal(str(audit["max_factor"])),
                Decimal(str(audit["max_corr"])), audit["require_factor_data"], pairs,
            ))



def _review_fills(
    target: dict[str, int], shares: dict[str, int], cash: Decimal, allocation: ShadowRiskBudget,
    review: _Review, rules: dict[str, InstrumentTradingUnitRule],
    markets: dict[str, FrozenMarketRelease], index: int, day: date, receivable: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal, list[dict[str, Any]]]:
    initial = dict(shares)
    buys = sales = new_buys = fees = slips = ZERO
    fills = []
    audit = review.receipt.portfolio.allocation_audit
    candidates = {c.instrument_id: c for c in review.receipt.candidate_rankings}
    pairs = {key: Decimal(str(value))
             for key, value in audit.get("pairwise_correlations", {}).items()}
    marks = {k: market.sessions[index].bar.close * 100 for k, market in markets.items()}
    equity = sum((q * marks[k] for k, q in shares.items()), ZERO)
    deltas = {k: q - shares.get(k, 0) for k, q in target.items() if q != shares.get(k, 0)}
    for key, delta in sorted(deltas.items(), key=lambda item: (item[1] > 0, item[0])):
        release = markets[key]
        session = release.sessions[index]
        held = shares.get(key, 0)
        rule = rules.get(key)
        choices = []
        reason = "DECLARATION_RULE_UNAVAILABLE"
        if (rule and rule.effective_from <= day
                and (not rule.effective_until or day <= rule.effective_until)):
            choices = rule.quantity_ranges(sell=delta < 0, balance=held, lower=1, upper=abs(delta))
            reason = "ILLEGAL_DECLARATION"
        requested = max((r[-1] for r in choices), default=0) * (-1 if delta < 0 else 1)
        quote = quote_session_fill(release, session, requested) if requested else None
        quantity = requested
        if quantity and quote is None:
            reason = "MARKET_CONSTRAINT"
        if quote is not None:
            price, cost, fee_rule = quote
            if requested < 0:
                if -requested * price < cost:
                    quote = None
                    reason = "FEES_EXCEED_PROCEEDS"
            else:
                allowed = partial(
                    _allows_buy, key=key, price=price, cash=cash, equity=equity, shares=shares,
                    marks=marks, receivable=receivable, buys=buys, sales=sales, new_buys=new_buys,
                    is_new=not initial.get(key), allocation=allocation, review=review,
                    candidates=candidates, pairs=pairs,
                )

                if not allowed(quantity, cost):
                    # Buy declarations have one arithmetic progression. Reduce the frozen
                    # order only to fit actual cash, costs and remaining exposure.
                    best = 0
                    options = choices[0]
                    low, high = 0, len(options) - 2
                    while low <= high:
                        mid = (low + high) // 2
                        trial_qty = options[mid]
                        candidate_quote = quote_session_fill(release, session, trial_qty)
                        if candidate_quote and allowed(trial_qty, candidate_quote[1]):
                            best = trial_qty
                            low = mid + 1
                        else:
                            high = mid - 1
                    quantity = best
                    quote = quote_session_fill(release, session, quantity) if quantity else None
                    reason = "FUNDING_OR_RISK_CONSTRAINT"
        entry: dict[str, Any] = {"instrument": key, "session": day, "requested": delta,
                                 "quantity": 0, "event_id": review.event.trial_event_id}
        if quote is not None:
            price, cost, fee_rule = quote
            amount = abs(quantity) * price
            cash -= quantity * price + cost
            equity += quantity * marks[key]
            shares[key] = held + quantity
            if not shares[key]:
                del shares[key]
            if quantity < 0:
                sales += amount
            else:
                buys += amount
                if not initial.get(key):
                    new_buys += amount
            fees += cost
            slips += quantity * (price - marks[key])
            entry.update(quantity=quantity, price_fen=price, fee_fen=cost, fee_rule=fee_rule)
        if entry["quantity"] != delta:
            entry.update(reason=reason, unfilled=delta-entry["quantity"])
        fills.append(entry)
    return cash, buys+sales, fees, slips, fills


def _terminal_quantity(
    held: int, settled: int, capacity: int, rule: InstrumentTradingUnitRule | None, day: date,
) -> tuple[int, str]:
    upper = min(settled, capacity)
    if not settled:
        return 0, "T_PLUS_ONE"
    if not upper:
        return 0, "SESSION_PARTICIPATION_LIMIT"
    reason = ("T_PLUS_ONE" if settled < held and settled <= capacity
              else "SESSION_PARTICIPATION_LIMIT")
    if rule is None:
        return upper, reason
    if rule.effective_from > day or (rule.effective_until and rule.effective_until < day):
        return 0, "DECLARATION_RULE_UNAVAILABLE"
    ranges = rule.quantity_ranges(sell=True, balance=held, lower=1, upper=upper)
    if settled < held:
        available = rule.quantity_ranges(sell=True, balance=settled, lower=1, upper=upper)
        ranges = [r for r in ranges if any(r[-1] in choices for choices in available)]
    quantity = max((r[-1] for r in ranges), default=0)
    return quantity, reason if quantity == upper else "ILLEGAL_DECLARATION"


def _replay(
    capital: Decimal, target: dict[str, int], allocation: ShadowRiskBudget,
    markets: dict[str, FrozenMarketRelease], sessions: list[date], flows: dict[date, int],
    *, liquidate_at_end: bool = False, reviews: dict[date, _Review] | None = None,
    arm: str = "FULL", fixed_weight: Decimal = Decimal(1),
    regime: MarketRegimeService | None = None,
    initial_rules: dict[str, InstrumentTradingUnitRule] | None = None,
) -> dict[str, Any]:
    cash = previous = capital * 100
    shares: dict[str, int] = {}
    rows: list[dict[str, Any]] = []
    returns: list[Decimal] = []
    fills: list[dict[str, Any]] = []
    unit = peak = Decimal(1)
    underwater = longest = 0
    entry_limit = min(allocation.gross_buy_limit, allocation.net_increase_limit)
    if allocation.new_position_limit is not None:
        entry_limit = min(entry_limit, allocation.new_position_limit)
    if not allocation.allow_new_positions:
        entry_limit = ZERO
    decisions = []
    rules = dict(initial_rules or {})
    receivable = ZERO
    accruals: dict[date, int] = {}
    payments: dict[date, int] = {}
    actions: dict[date, list[tuple[str, date, date, int]]] = {}
    for key, release in markets.items():
        for action in release.corporate_actions:
            if action.record_date and action.pay_date:
                actions.setdefault(date.fromisoformat(action.record_date), []).append(
                    (key, date.fromisoformat(action.ex_date), date.fromisoformat(action.pay_date),
                     action.cash_fen or 0),
                )
    benchmark = next(iter(markets.values())).sessions
    for i, day in enumerate(sessions[1:], start=1):
        flow = flows.get(day, 0)
        prior_cash = cash
        prior_equity = previous - cash - receivable
        first_fill = len(fills)
        opening = previous + flow
        cash += flow
        available_to_sell = dict(shares)
        accrued = accruals.pop(day, 0)
        dividend = payments.pop(day, 0)
        receivable += accrued - dividend
        cash += dividend
        if cash < 0 or opening <= 0:
            raise ValueError("common opening withdrawal cannot be funded by every arm")
        turnover = fee = slip = ZERO
        if i == 1:
            opening_risk = ZERO
            for key, qty in sorted(target.items()):
                if not qty:
                    continue
                market = markets[key]
                session: Session = market.sessions[i]
                quote = quote_session_fill(market, session, qty)
                reason = "MARKET_CONSTRAINT"
                if quote is not None:
                    price, cost, fee_rule = quote
                    notional = Decimal(qty * price)
                    mark = qty * session.bar.close * 100
                    post_cost = opening - fee - slip - cost - (notional - mark)
                    reason = "FUNDING_OR_RISK_CONSTRAINT"
                    notionals = {
                        k: quantity * markets[k].sessions[i].bar.close
                        for k, quantity in shares.items()
                    }
                    notionals[key] = mark / 100
                    if (notional + cost <= cash
                            and opening_risk + mark <= allocation.hard_cap_weight * post_cost
                            and mark <= allocation.max_single_weight * post_cost
                            and turnover + notional <= entry_limit * 100
                            and allocation.permits_final_risk(notionals, post_cost / 100)):
                        cash -= notional + cost
                        shares[key] = qty
                        fee += cost
                        slip += notional - mark
                        turnover += notional
                        opening_risk += mark
                        fills.append({"instrument": key, "quantity": qty, "price_fen": price,
                                      "fee_fen": cost, "fee_rule": fee_rule, "session": day})
                        continue
                fills.append({"instrument": key, "quantity": 0, "requested": qty,
                              "reason": reason, "session": day})
        review = (reviews or {}).get(sessions[i-1])
        if review is not None:
            assert regime is not None
            rules.update(review.rules)
            review_budget = _review_budget(review, arm, fixed_weight, regime, previous / 100,
                                           prior_cash / 100, prior_equity / 100,
                                           [Decimal(1), *(r["unit_nav"] for r in rows)])
            approved = review.event.outcome.value in {
                "COMMITTEE_APPROVE_SIMULATION", "FORMAL_ASSIGNMENT_REGISTERED",
            }
            desired = (_review_targets(review.receipt, review_budget, shares)
                       if approved else dict(shares))
            cash, turnover, fee, slip, changes = _review_fills(
                desired, shares, cash, review_budget, review, rules, markets, i, day, receivable,
            )
            fills.extend(changes)
            exposure = sum((n * markets[k].sessions[i].bar.close * 100
                            for k, n in shares.items()), ZERO)
            decisions.append({"event_id": review.event.trial_event_id,
                              "registered_at": review.event.registered_at,
                              "frozen_inputs_hash": review.event.frozen_input_set_sha256,
                              "receipt_id": review.receipt.receipt_id,
                              "budget_id": _review_reference(review.event, "ShadowRiskBudget"),
                              "decision_time": review.event.decision_time, "session": day,
                              "outcome": review.event.outcome.value, "target_quantities": desired,
                              "actual_quantities": dict(shares),
                              "budget": review_budget.model_dump(mode="json"),
                              "remaining_hard_excess_fen": max(
                                  ZERO, exposure - (cash+exposure+receivable)
                                  * review_budget.hard_cap_weight,
                              ),
                              "regime_basis": review.basis, "market_prefix": review.prefix})
        if liquidate_at_end and day == sessions[-1]:
            # Every earlier fill in this arm consumes the same security/session capacity.
            used: dict[str, int] = {}
            for fill in fills[first_fill:]:
                symbol = fill["instrument"]
                used[symbol] = used.get(symbol, 0) + abs(fill["quantity"])
            for key, qty in sorted(shares.items()):
                market = markets[key]
                session = market.sessions[i]
                capacity = int(session.bar.volume * market.maximum_participation) - used.get(key, 0)
                quantity, reason = _terminal_quantity(
                    qty, min(qty, available_to_sell.get(key, 0)), max(0, capacity),
                    rules.get(key), day,
                )
                quote = quote_session_fill(market, session, -quantity) if quantity else None
                if quote is None:
                    fills.append({"instrument": key, "quantity": 0, "requested": -qty,
                                  "reason": "MARKET_CONSTRAINT" if quantity else reason,
                                  "session": day})
                    continue
                price, cost, fee_rule = quote
                notional = Decimal(quantity * price)
                if notional < cost:
                    fills.append({"instrument": key, "quantity": 0, "requested": -qty,
                                  "reason": "FEES_EXCEED_PROCEEDS", "session": day})
                    continue
                cash += notional - cost
                fee += cost
                slip += quantity * session.bar.close * 100 - notional
                turnover += notional
                shares[key] -= quantity
                if not shares[key]:
                    del shares[key]
                fills.append({"instrument": key, "quantity": -quantity, "price_fen": price,
                              "fee_fen": cost, "fee_rule": fee_rule, "session": day})
                if qty > quantity:
                    fills.append({"instrument": key, "quantity": 0, "requested": quantity - qty,
                                  "reason": reason, "session": day})
        for key, ex_day, pay_day, rate in actions.get(day, ()):
            amount = shares.get(key, 0) * rate
            accruals[ex_day] = accruals.get(ex_day, 0) + amount
            pay_index = bisect_left(sessions, pay_day)
            if pay_index < len(sessions):
                valuation = sessions[pay_index]
                payments[valuation] = payments.get(valuation, 0) + amount
        equity = sum(
            (q * markets[k].sessions[i].bar.close * 100 for k, q in shares.items()), ZERO,
        )
        nav = cash + equity + receivable
        value = nav / opening - 1
        returns.append(value)
        unit *= 1 + value
        peak = max(peak, unit)
        underwater = underwater + 1 if unit < peak else 0
        longest = max(longest, underwater)
        market_return = benchmark[i].benchmark.close / benchmark[i-1].benchmark.close - 1
        rows.append({"session": day, "opening_flow_fen": flow, "cash_fen": cash,
                     "equity_fen": equity, "dividend_receivable_fen": receivable,
                     "dividend_accrued_fen": accrued,
                     "nav_fen": nav, "unit_nav": unit, "net_return": value,
                     "benchmark_return": market_return,
                     "opening_equity_weight": prior_equity / opening,
                     "matched_benchmark_return": prior_equity / opening * market_return,
                     "dividend_fen": dividend, "fees_fen": fee, "slippage_fen": slip,
                     "turnover_fen": turnover})
        previous = nav
    tail = sorted(returns)[:max(1, ceil(len(returns) / 20))]
    avg = sum(returns, ZERO) / len(returns)
    variance = sum(((x - avg) ** 2 for x in returns), ZERO)
    return {"daily": rows, "fills": fills, "reviews": decisions, "quantities": shares,
            "total_return": unit - 1,
            "maximum_drawdown": maximum_drawdown(returns),
            "worst_5pct_mean_return": sum(tail, ZERO) / len(tail),
            "daily_volatility": (variance / (len(returns)-1)).sqrt() if len(returns) > 1 else None,
            "longest_underwater_sessions": longest}


def _verify_regime_basis(
    state: StateStore, objects: ObjectStore, trial: ProspectiveTrialRecord,
    budget: ShadowRiskBudget, root: Path, *, receipt_id: str, budget_id: str,
) -> dict[str, str]:
    if budget.decision_at is None or budget.decision_at > trial.registered_at:
        raise ValueError("budget must already be frozen when the trial is registered")
    expected, hashes = derive_registered_shadow_budget(
        state, objects, decision_input_id=receipt_id, overlay_id=budget.source_id,
        decision_at=budget.decision_at, project_root=root,
    )
    row = state.artifact_record(budget_id)
    if (expected != budget or row is None or row["input_hashes"] != sorted(set(hashes))
            or budget_id != f"ShadowRiskBudget:{row['object_hash']}"):
        raise ValueError("archived budget differs from its registered decision and risk inputs")
    store = InvestorOrchestrationStore(state.path)
    service = MarketRegimeService(store, root / "configs/market_regime_v2.yaml")
    snapshot, overlay = service.registered_shadow_overlay(budget.source_id, trial.decision_time)
    return {"version": snapshot.policy_version, "snapshot_id": snapshot.snapshot_id,
            "regime": snapshot.selected_state.value, "overlay_id": overlay.overlay_id}


def compare_registered_basket(
    state: StateStore, objects: ObjectStore, trial: ProspectiveTrialRecord,
    release_ids: dict[str, str], *, as_of: datetime, project_root: Path,
) -> dict[str, Any]:
    stored = _registered(
        state, objects, trial.trial_event_id, "ProspectiveTrialRecord", ProspectiveTrialRecord,
    )
    if stored != trial:
        raise ValueError("comparison cannot modify the registered decision or protocol")
    record = state.artifact_record(trial.trial_event_id)
    if (record is None or trial.registered_at > trial.decision_time
            or datetime.fromisoformat(str(record["created_at"])) > trial.decision_time):
        raise ValueError("basket protocol was registered after the decision cutoff")
    _check_references(state, objects, trial)
    protocol = trial.basket_protocol
    if protocol is None:
        raise ValueError("legacy trial has no preregistered basket protocol")
    receipt = _registered(state, objects, protocol.receipt_artifact_id,
                          "RecommendationResearchReceipt", RecommendationResearchReceipt)
    budget = _registered(
        state, objects, protocol.regime_budget_artifact_id, "ShadowRiskBudget", ShadowRiskBudget,
    )
    if receipt.receipt_id != protocol.receipt_artifact_id:
        raise ValueError("trial must bind the frozen receipt and causal overlay budget")
    regime_basis = _verify_regime_basis(
        state, objects, trial, budget, project_root, receipt_id=receipt.receipt_id,
        budget_id=protocol.regime_budget_artifact_id,
    )
    start = trial.decision_time.astimezone(SHANGHAI).date()
    if (receipt.as_of > trial.registered_at
            or protocol.final_session > as_of.astimezone(SHANGHAI).date()):
        raise ValueError("basket research or observation falls outside its frozen window")
    calendar_path = project_root / "configs/official_trading_calendar.yaml"
    calendar = load_official_trading_calendar(calendar_path)
    open_dates = calendar.open_dates(Market.XSHG, start, protocol.final_session)
    if open_dates is None:
        raise ValueError("official market calendar unavailable for basket window")
    sessions = list(open_dates)
    if len(sessions) < 2 or sessions[0] != start or sessions[-1] != protocol.final_session:
        raise ValueError("basket dates must be distinct open market sessions")
    if set(protocol.opening_flows_fen) - set(sessions[1:]):
        raise ValueError("cash flow outside common valuation sessions")
    if set(protocol.review_events) - set(sessions[1:-1]):
        raise ValueError("review slots must be intermediate official sessions")
    reviews = _review_inputs(state, objects, trial, project_root)
    eligible = _eligible(receipt)
    universe = eligible.union(*(_eligible(review.receipt) for review in reviews.values()))
    if universe != set(release_ids):
        raise ValueError("market evidence must cover the entire eligible research basket")
    markets = _market_window(state, objects, release_ids, sessions, protocol.benchmark_id, as_of)
    frozen_prices = {v.instrument_id: v.current_price for v in receipt.valuations}
    covered = set(eligible)
    prefix_work = 0
    for day, review in reviews.items():
        covered |= _eligible(review.receipt)
        end = sessions.index(day) + 1
        prefix_work += len(covered) * end
        if prefix_work > Policy().max_work_units:
            raise ValueError("review market prefix work budget exceeded")
        _verify_prefix(state, objects, review, covered, markets, sessions[:end],
                       protocol.benchmark_id)
    for key in eligible:
        close = markets[key].sessions[0].bar
        if close.timestamp > trial.decision_time or frozen_prices.get(key) != close.close:
            raise ValueError("decision price or time differs from archived D1 close")
    capital = receipt.portfolio.capital
    if budget.frozen_nav != capital or budget.available_cash != capital:
        raise ValueError("flat-start comparison requires a fully funded common initial portfolio")
    weights = {"FULL": Decimal(1), "FIXED_CONSERVATIVE": protocol.fixed_conservative_weight}
    arms = {name: ShadowRiskBudget(source_id=trial.trial_event_id, frozen_nav=capital,
                                   target_weight=w, hard_cap_weight=Decimal(1),
                                   gross_buy_limit=capital,
                                   available_cash=capital, allow_new_positions=True)
            for name, w in weights.items()}
    arms["THREE_REGIME"] = budget
    service = FullResearchRecommendationService(project_root=project_root)
    regime = None
    initial_rules = {}
    if reviews or protocol.liquidate_at_final_close:
        assets = service._verify_full_investment_allocation(receipt)
        initial_rules = {a.instrument_id: a.rule for a in assets}
    if reviews:
        regime = MarketRegimeService(InvestorOrchestrationStore(state.path),
                                     project_root / "configs/market_regime_v2.yaml")
        _, overlay = regime.registered_shadow_overlay(budget.source_id, trial.decision_time)
        for name, weight in weights.items():
            arms[name] = _static_budget(trial.trial_event_id, receipt, overlay.user_limit_binding,
                                        capital, capital, ZERO, weight)
    results = {}
    for arm, allocation in arms.items():
        selection = service.build_shadow_portfolio(receipt, allocation)
        quantities = selection.selected.quantities if selection.selected else {}
        result = _replay(
            capital, quantities, allocation, markets, sessions, protocol.opening_flows_fen,
            liquidate_at_end=protocol.liquidate_at_final_close, reviews=reviews, arm=arm,
            fixed_weight=protocol.fixed_conservative_weight, regime=regime,
            initial_rules=initial_rules,
        )
        result["selection_audit"] = selection.audit
        results[arm] = result
    dynamic = results["THREE_REGIME"]
    comparisons = {
        base: {"tail_mean_improvement": (
                   dynamic["worst_5pct_mean_return"] - results[base]["worst_5pct_mean_return"]
               ),
               "net_return_opportunity_cost": (
                   results[base]["total_return"] - dynamic["total_return"]
               ),
               "paired_daily_active_return_difference": [
                   (right["net_return"] - right["matched_benchmark_return"])
                   - (left["net_return"] - left["matched_benchmark_return"])
                   for left, right in zip(results[base]["daily"], dynamic["daily"], strict=True)
               ],
               "missed_positive_return_sum": sum((
                   max(ZERO, left["net_return"] - right["net_return"])
                   for left, right in zip(results[base]["daily"], dynamic["daily"], strict=True)
                   if left["net_return"] > 0), ZERO)}
        for base in weights
    }
    version = "shadow-basket-comparison-v2"
    basis = {
        "version": version, "trial_object_hash": record["object_hash"],
        "reviews": {day.isoformat(): {"trial_event_id": review.event.trial_event_id,
                                      "object_hash": review.object_hash}
                    for day, review in reviews.items()},
        "market_releases": release_ids, "as_of": as_of.isoformat(),
    }
    return {"schema_version": version, "comparison_input_hash": digest(basis),
            "comparison_inputs": basis, "trial_event_id": trial.trial_event_id,
            "independence_unit_id": trial.independence_unit_id,
            "regime_basis": regime_basis,
            "legacy_regime_binding": {
                "id": trial.market_regime_id, "version": trial.market_regime_rule_version,
                "mapping": "SAME_FROZEN_DECISION_ONLY",
            },
            "market_releases": release_ids,
            "review_clusters": sorted({str(kind) + ":" + key for review in reviews.values()
                                       for kind, keys in review.event.cluster_ids.items()
                                       for key in keys}),
            "benchmark_id": protocol.benchmark_id, "arms": results,
            "paired": comparisons, "protocol": protocol.model_dump(mode="json"),
            "scope": ("PREREGISTERED_REVIEWS_NEXT_CLOSE_CARRIED_POSITIONS" if reviews
                      else "SINGLE_FLAT_START_COHORT_NEXT_CLOSE_THEN_MARK_TO_MARKET"),
            "cash_flow_basis": "PREREGISTERED_COMMON_SCENARIO",
            "production_admission": "NOT_ADMITTED",
            "pass_badge_allowed": False}


def summarize_registered_cohorts(
    records: list[ProspectiveTrialRecord], reports: dict[str, dict[str, Any]], *,
    replicates: int, confidence: Decimal, minimum_units: int, as_of: datetime,
) -> dict[str, Any]:
    """Compare paired effects across whole dependent batches, never individual trading days."""
    eligible = {r.trial_event_id: r for r in records if r.basket_protocol is not None}
    if reports.keys() - eligible.keys():
        raise ValueError("unregistered cohort in paired comparison")
    groups: list[tuple[set[str], set[str]]] = []
    for key, report in sorted(reports.items()):
        trial = eligible[key]
        tags = {"unit:" + trial.independence_unit_id, "batch:" + trial.research_trial_id}
        for instrument in report["market_releases"]:
            venue, symbol = _security_key(instrument)
            tags.add(f"stock:{venue.value}:{symbol}")
        tags.update("session:" + str(row["session"]) for row in report["arms"]["FULL"]["daily"])
        tags.update(str(kind) + ":" + v for kind, vals in trial.cluster_ids.items() for v in vals)
        tags.update(report.get("review_clusters", ()))
        members = {key}
        separate = []
        for group_tags, group_members in groups:
            if group_tags & tags:
                tags |= group_tags
                members |= group_members
            else:
                separate.append((group_tags, group_members))
        groups = [*separate, (tags, members)]
    by_trial = {key: min(members) for _, members in groups for key in members}
    metrics = {}
    keys = sorted(reports)
    if len(groups) >= 2:
        for base in ("FULL", "FIXED_CONSERVATIVE"):
            for metric in ("tail_mean_improvement", "net_return_opportunity_cost"):
                result, _ = deterministic_cluster_bootstrap(
                    [reports[key]["paired"][base][metric] for key in keys],
                    [by_trial[key] for key in keys], seed=f"{base}:{metric}:{','.join(keys)}",
                    replicates=replicates, confidence_level=confidence, metric=metric,
                    created_at=as_of,
                )
                metrics[f"{base}:{metric}"] = result.model_dump(mode="json")
    findings = []
    if len(groups) < minimum_units:
        findings.append("INDEPENDENCE_SAMPLE_FLOOR_NOT_REACHED")
    if eligible.keys() - reports.keys():
        findings.append("REGISTERED_BASKET_COHORTS_INCOMPLETE")
    return {
        "registered_funnel_events": len(records), "basket_trials": len(eligible),
        "missing_trial_event_ids": sorted(eligible.keys() - reports.keys()),
        "independent_clusters": len(groups), "paired_intervals": metrics,
        "finding_codes": findings, "production_admission": "NOT_ADMITTED",
        "pass_badge_allowed": False,
    }

