"""Frozen CNY risk and funding limits for shadow comparisons."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from pathlib import Path

    from astock.core.object_store import ObjectStore
    from astock.core.state import StateStore


class AccountDrawdown(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    basis: str
    episode_start: datetime | None = None
    last_session: date | None = None
    unit_nav: Decimal | None = None
    peak_unit_nav: Decimal | None = None


class ShadowRiskBudget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal["shadow-risk-budget-v1", "shadow-risk-budget-v2"] = "shadow-risk-budget-v1"
    source_id: str = Field(min_length=1)
    decision_input_id: str | None = None
    decision_at: datetime | None = None
    account_id: str | None = None
    account_lane: Literal["ACTUAL", "PAPER"] | None = None
    account_revision: str | None = None
    account_drawdown: AccountDrawdown | None = Field(default=None, exclude_if=lambda v: v is None)
    current_risk_notional: Decimal = Field(default=Decimal(0), ge=0)
    risk_basis: Literal["BASE_POLICY", "REGISTERED_RISK_WINDOW"] = "BASE_POLICY"
    frozen_nav: Decimal = Field(gt=0)
    target_weight: Decimal = Field(ge=0, le=1)
    hard_cap_weight: Decimal = Field(ge=0, le=1)
    gross_buy_limit: Decimal = Field(ge=0)
    new_position_limit: Decimal | None = Field(default=None, ge=0)
    available_cash: Decimal | None = Field(ge=0)
    allow_new_positions: bool
    max_single_weight: Decimal = Field(default=Decimal(1), ge=0, le=1)
    annual_volatility_limit: Decimal | None = Field(default=None, ge=0)
    annual_covariance: dict[str, dict[str, Decimal]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_target(self) -> Self:
        account_fields = (self.account_id, self.account_lane, self.account_revision)
        if any(value is not None for value in account_fields) and not all(account_fields):
            raise ValueError("incomplete frozen account identity")
        if self.version == "shadow-risk-budget-v2" and not all(account_fields):
            raise ValueError("version 2 requires a registered account")
        if (self.account_drawdown is not None) != (self.version == "shadow-risk-budget-v2"):
            raise ValueError("account drawdown evidence must match the budget version")
        if self.current_risk_notional > self.frozen_nav:
            raise ValueError("current risk exceeds unlevered NAV")
        if (self.available_cash is not None
                and self.available_cash + self.current_risk_notional > self.frozen_nav):
            raise ValueError("available cash exceeds frozen unlevered NAV")
        if self.target_weight > self.hard_cap_weight:
            raise ValueError("target weight exceeds hard cap")
        return self

    @property
    def net_increase_limit(self) -> Decimal:
        return max(Decimal(0), self.target_weight * self.frozen_nav - self.current_risk_notional)

    def risk_excess(
        self, notionals: Mapping[str, Decimal], post_cost_nav: Decimal,
    ) -> Decimal | None:
        if self.annual_volatility_limit is None or not any(notionals.values()):
            return Decimal(0)
        covariance = {(left, right): value for left, row in self.annual_covariance.items()
                      for right, value in row.items()}
        sleeve_vol = risk_sleeve_volatility(notionals, covariance)
        if sleeve_vol is None or sleeve_vol <= 0 or post_cost_nav <= 0:
            return None
        return max(Decimal(0), sleeve_vol * sum(notionals.values(), Decimal(0))
                   - self.annual_volatility_limit * post_cost_nav)

    def permits_final_risk(self, notionals: Mapping[str, Decimal], post_cost_nav: Decimal) -> bool:
        return self.risk_excess(notionals, post_cost_nav) == 0

    @property
    def target_cash(self) -> Decimal:
        return self.frozen_nav * (1 - self.target_weight)

    @property
    def hard_notional(self) -> Decimal:
        return self.frozen_nav * self.hard_cap_weight


def risk_sleeve_volatility(
    notionals: Mapping[str, Decimal], annual_covariance: Mapping[tuple[str, str], Decimal],
) -> Decimal | None:
    """Compute risky-sleeve standard deviation with the equity sleeve as denominator."""
    if any(not amount.is_finite() or amount < 0 for amount in notionals.values()):
        raise ValueError("invalid long-only risk notional")
    sleeve = sum(notionals.values(), Decimal(0))
    if not sleeve:
        return None
    weights = {key: amount / sleeve for key, amount in notionals.items() if amount}
    variance = Decimal(0)
    for left, left_weight in weights.items():
        for right, right_weight in weights.items():
            pair = (left, right) if left <= right else (right, left)
            covariance = annual_covariance.get(pair)
            if covariance is None:
                return None
            if not covariance.is_finite() or (left == right and covariance < 0):
                raise ValueError("invalid annualized covariance")
            variance += left_weight * right_weight * covariance
    if variance < 0:
        raise ValueError("risk sleeve has a negative implied variance")
    return variance.sqrt()


def derive_registered_shadow_budget(
    state: StateStore, objects: ObjectStore, *, decision_input_id: str, overlay_id: str,
    decision_at: datetime, project_root: Path,
    account_budget_version: Literal["shadow-risk-budget-v1", "shadow-risk-budget-v2"] = (
        "shadow-risk-budget-v2"
    ),
) -> tuple[ShadowRiskBudget, list[str]]:
    """Derive a flat trial or canonical account budget exclusively from registered inputs."""
    from astock.investor_orchestration.full_research import FullResearchRecommendationService
    from astock.investor_orchestration.regime import MarketRegimeService
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.portfolio.account_nav import derive_account_drawdown
    from astock.portfolio.implementation import _account
    from astock.schemas.full_research import RecommendationResearchReceipt
    from astock.schemas.portfolio import PortfolioAnalysisReport
    from astock.schemas.portfolio_decision import PortfolioTransitionRequest

    if decision_at.tzinfo is None or decision_at.utcoffset() is None:
        raise ValueError("budget decision must be timezone-aware")
    if decision_at > datetime.now(UTC):
        raise ValueError("budget decision cannot be in the future")
    record = state.artifact_record(decision_input_id)
    if record is None or record["type"] not in {
        "RecommendationResearchReceipt", "PortfolioTransitionRequest",
    }:
        raise ValueError("budget requires a registered research receipt or transition request")
    if datetime.fromisoformat(str(record["created_at"])) > decision_at:
        raise ValueError("decision input was registered after the frozen budget decision")
    digest = str(record["object_hash"])
    if not objects.verify(digest) or objects.path_for(digest).stat().st_size > 4_194_304:
        raise ValueError("budget decision input unavailable or oversized")
    payload = objects.get_bytes(digest)
    store = InvestorOrchestrationStore(state.path)
    regime = MarketRegimeService(store, project_root / "configs/market_regime_v2.yaml")
    snapshot, overlay = regime.registered_shadow_overlay(overlay_id, decision_at)
    research = FullResearchRecommendationService(store, project_root=project_root, objects=objects)
    hashes = [digest]
    if record["type"] == "RecommendationResearchReceipt":
        receipt = RecommendationResearchReceipt.model_validate_json(payload)
        research._verify_receipt_identity(receipt)
        if receipt.receipt_id != decision_input_id or receipt.as_of > decision_at:
            raise ValueError("research receipt unavailable at frozen decision")
        nav = receipt.portfolio.capital
        budget = regime.shadow_budget(snapshot, overlay, decision_at=decision_at,
                                      frozen_nav=nav, current_risk_notional=Decimal(0),
                                      available_cash=nav)
        return budget.model_copy(update={"decision_input_id": decision_input_id}), hashes

    request = PortfolioTransitionRequest.model_validate_json(payload)
    if (request.shadow_budget_artifact_id or request.intent.as_of > decision_at
            or request.portfolio_nav_fen is None
            or decision_input_id != f"PortfolioTransitionRequest:{digest}"):
        raise ValueError("budget needs the original unbudgeted account transition at decision time")
    profile_hash = regime._profile_limits(request.intent)["profile_hash"]
    if overlay.user_limit_binding.get("profile_hash") != profile_hash:
        raise ValueError("overlay belongs to a different portfolio intent")
    account = _account(state, objects, request)
    analysis = state.artifact_record(request.current_analysis_artifact_id)
    if (analysis is None or analysis["type"] != "PortfolioAnalysisReport"
            or datetime.fromisoformat(str(analysis["created_at"])) > decision_at):
        raise ValueError("registered account analysis unavailable at budget decision")
    risk_hash = str(analysis["object_hash"])
    if not objects.verify(risk_hash) or objects.path_for(risk_hash).stat().st_size > 4_194_304:
        raise ValueError("account risk report unavailable or oversized")
    report = PortfolioAnalysisReport.model_validate_json(objects.get_bytes(risk_hash))
    if (request.current_analysis_artifact_id != f"PortfolioAnalysisReport:{report.report_id}"
            or report.portfolio_id != request.intent.portfolio_id or report.as_of > decision_at
            or report.data_cutoff_at > decision_at):
        raise ValueError("risk report belongs to another portfolio or time")
    hashes.append(risk_hash)
    for asset in report.assets:
        source = state.artifact_record(f"market-reference:{asset.daily_release_id}")
        if (source is None or source["object_hash"] != asset.daily_release_object_hash
                or asset.daily_release_object_hash not in report.source_object_hashes
                or not objects.verify(asset.daily_release_object_hash)):
            raise ValueError("risk report price release does not match registered evidence")
    quoted = {f"{item.market.value}:{item.company_id}": item for item in report.assets}
    notionals: dict[str, Decimal] = {}
    for key, position in account.positions.items():
        if not position.quantity:
            continue
        asset = quoted.get(key)
        if asset is None or request.current_quantities.get(asset.company_id) != position.quantity:
            raise ValueError("funded account holdings differ from the frozen risk report")
        notionals[asset.company_id] = position.quantity * asset.latest_close_fen / 100
    if set(notionals) != {key for key, qty in request.current_quantities.items() if qty}:
        raise ValueError("transition holdings differ from the canonical account")
    current = sum(notionals.values(), Decimal(0))
    nav = Decimal(request.portfolio_nav_fen) / 100
    if current + account.cash_cny != nav:
        raise ValueError("canonical cash and marked holdings do not equal frozen NAV")
    covariance: dict[tuple[str, str], Decimal] | None = None
    windows = [w for w in report.risk_windows if w.target_sessions == 250 and w.path_complete]
    if report.metrics and len(windows) == 1 and windows[0].valid_return_count > 1:
        research.verify_primary_risk_window(report)
        window = windows[0]
        vols = {item.company_id: Decimal(str(item.annualized_volatility)) for item in report.assets}
        covariance = {(key, key): vol * vol for key, vol in vols.items()}
        for pair, rho in window.pair_correlations.items():
            left, right = pair.split("|")
            if (left in vols and right in vols and rho is not None
                    and window.pair_sample_counts.get(pair) == window.valid_return_count):
                key = min(left, right), max(left, right)
                covariance[key] = Decimal(str(rho)) * vols[left] * vols[right]
    assert request.implementation_account_id is not None
    drawdown = None
    units: tuple[Decimal, ...] = ()
    if account_budget_version == "shadow-risk-budget-v2":
        drawdown, nav_hashes = derive_account_drawdown(
            state, objects, account_id=request.implementation_account_id, account=account,
            report=report, decision_at=decision_at, account_at=request.intent.as_of,
            frozen_nav=nav, project_root=project_root,
        )
        hashes.extend(nav_hashes)
        if drawdown.peak_unit_nav is not None and drawdown.unit_nav is not None:
            units = (drawdown.peak_unit_nav, drawdown.unit_nav)
    if account.reader.revision_vector()[account.lane.value.lower()] != account.revision:
        raise ValueError("account revision changed during frozen valuation")
    budget = regime.shadow_budget(
        snapshot, overlay, decision_at=decision_at, frozen_nav=nav, current_risk_notional=current,
        verified_unit_nav=units,
        available_cash=account.buying_power_cny, risk_notionals=notionals if covariance else None,
        annual_covariance=covariance,
    )
    return budget.model_copy(update={
        "decision_input_id": decision_input_id, "account_id": request.implementation_account_id,
        "account_lane": request.implementation_lane, "account_revision": account.revision,
        "risk_basis": "REGISTERED_RISK_WINDOW" if covariance else "BASE_POLICY",
        "version": account_budget_version, "account_drawdown": drawdown,
    }), hashes


def register_shadow_budget(
    state: StateStore, objects: ObjectStore, *, decision_input_id: str, overlay_id: str,
    decision_at: datetime, project_root: Path,
) -> tuple[str, str]:
    budget, hashes = derive_registered_shadow_budget(
        state, objects, decision_input_id=decision_input_id, overlay_id=overlay_id,
        decision_at=decision_at, project_root=project_root,
    )
    reference = objects.put_json(budget.model_dump(mode="json"))
    artifact_id = f"ShadowRiskBudget:{reference.sha256}"
    state.register_artifact(
        artifact_id=artifact_id, artifact_type="ShadowRiskBudget", schema_version=budget.version,
        object_hash=reference.sha256, input_hashes=sorted(set(hashes)),
    )
    return artifact_id, reference.sha256
