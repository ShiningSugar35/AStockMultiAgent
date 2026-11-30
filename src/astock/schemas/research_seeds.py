"""Research-seed contracts for low-cost market and expert-domain discovery."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from astock.schemas.base import AStockModel
from astock.schemas.market import Market
from astock.schemas.universe_coverage import UniverseCoverageLevel, UniverseCoverageProof

_SHA256_PATTERN = r"^[0-9a-f]{64}$"


class ResearchSeedStatus(StrEnum):
    READY = "READY"
    EMPTY = "EMPTY"
    NEEDS_INFO = "NEEDS_INFO"


class ResearchUniverseCoverageStatus(StrEnum):
    FULL = "FULL"
    PARTIAL = "PARTIAL"
    UNAVAILABLE = "UNAVAILABLE"


class ResearchSeedOrigin(StrEnum):
    EXISTING_CANDIDATE = "EXISTING_CANDIDATE"
    MARKET = "MARKET"
    BREADTH_CHALLENGER = "BREADTH_CHALLENGER"
    LONG_HORIZON_VALUE = "LONG_HORIZON_VALUE"
    EXPERT_SKILL = "EXPERT_SKILL"


class ExpertDomainEvidence(AStockModel):
    board_code: str = Field(min_length=1)
    board_name: str = Field(min_length=1)
    matched_skill_count: int = Field(ge=1)
    author_skill_count: int = Field(ge=1)
    skill_share: float = Field(gt=0, le=1, allow_inf_nan=False)
    support_skill_ids: list[str] = Field(min_length=1)

    @field_validator("support_skill_ids")
    @classmethod
    def validate_support(cls, value: list[str]) -> list[str]:
        if value != sorted(set(value)):
            raise ValueError("expert-domain support skills must be sorted and unique")
        return value


class ExpertDomainProfile(AStockModel):
    author_source_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    registry_release_id: str = Field(min_length=1)
    total_admitted_skill_count: int = Field(ge=1)
    domains: list[ExpertDomainEvidence]
    profile_confidence: float = Field(ge=0, le=1, allow_inf_nan=False)
    board_taxonomy_source: Literal["EASTMONEY_PUBLIC_INDUSTRY_BOARD"] = (
        "EASTMONEY_PUBLIC_INDUSTRY_BOARD"
    )
    formal_company_fact_allowed: Literal[False] = False
    recommendation_allowed: Literal[False] = False

    @model_validator(mode="after")
    def validate_domains(self) -> ExpertDomainProfile:
        identities = [item.board_code for item in self.domains]
        if len(identities) != len(set(identities)):
            raise ValueError("expert-domain board codes must be unique")
        if any(item.author_skill_count != self.total_admitted_skill_count for item in self.domains):
            raise ValueError("expert-domain author skill counts must reconcile")
        return self


class FactorPriorityOverlay(BaseModel):
    """One explicit research-order hypothesis over an already frozen factor panel."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    panel_artifact_id: str = Field(min_length=1, max_length=240)
    direction: Literal["HIGH_FIRST", "LOW_FIRST"]
    ranking_hypothesis: str = Field(min_length=1, max_length=500)
    maximum_priority_bonus: float = Field(default=0.05, ge=0, le=0.1, allow_inf_nan=False)
    max_age_hours: int = Field(default=24, ge=1, le=720)


class FactorPriorityBinding(BaseModel):
    """A provenance reference for queue ordering, never another independent vote."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    specification: FactorPriorityOverlay
    panel_object_hash: str = Field(pattern=_SHA256_PATTERN)
    factor_id: str
    dependency_fingerprint: str = Field(pattern=_SHA256_PATTERN)
    comparable_count: int = Field(ge=2, le=200)
    comparable_member_ids: tuple[str, ...] = Field(min_length=2, max_length=200)
    base_seed_id: str = Field(min_length=1)
    percentile: float = Field(ge=0, le=1, allow_inf_nan=False)
    base_priority: float = Field(ge=0, le=1, allow_inf_nan=False)
    priority_bonus: float = Field(ge=0, le=0.1, allow_inf_nan=False)
    independent_vote_weight: Literal[0] = 0
    recommendation_allowed: Literal[False] = False


    @model_validator(mode="after")
    def distinct_comparable_members(self) -> FactorPriorityBinding:
        if (self.comparable_member_ids != tuple(sorted(set(self.comparable_member_ids)))
                or self.comparable_count != len(self.comparable_member_ids)):
            raise ValueError("factor overlay comparable identities must reconcile")
        return self


class ResearchSeed(AStockModel):
    seed_id: str = Field(min_length=1)
    company_id: str = Field(pattern=r"^\d{6}$")
    market: Market
    name: str = Field(min_length=1)
    origins: list[ResearchSeedOrigin] = Field(min_length=1)
    research_priority_score: float = Field(ge=0, le=1, allow_inf_nan=False)
    market_liquidity_score: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    current_price: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    amount_cny: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    turnover_rate: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    float_market_cap_cny: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    industry_label: str | None = None
    pe_ttm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    pb_mrq: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    long_horizon_value_score: float | None = Field(
        default=None, ge=0, le=1, allow_inf_nan=False
    )
    candidate_version_id: str | None = None
    candidate_strength: str | None = None
    feature_priority: FactorPriorityBinding | None = None
    expert_author_source_ids: list[str] = Field(default_factory=list)
    expert_domain_names: list[str] = Field(default_factory=list)
    expert_domain_support_skill_ids: list[str] = Field(default_factory=list)
    breadth_domain_ids: list[str] = Field(default_factory=list)
    reason_codes: list[str] = Field(min_length=1)
    source_snapshot_ids: list[str] = Field(default_factory=list)
    requires_candidate_evidence: Literal[True] = True
    requires_deep_research: Literal[True] = True
    recommendation_allowed: Literal[False] = False
    paper_ledger_write_allowed: Literal[False] = False

    @field_validator(
        "origins",
        "expert_author_source_ids",
        "expert_domain_names",
        "expert_domain_support_skill_ids",
        "breadth_domain_ids",
        "reason_codes",
        "source_snapshot_ids",
    )
    @classmethod
    def validate_sets(cls, value: list[object]) -> list[object]:
        if value != sorted(set(value), key=str):
            raise ValueError("research-seed list values must be sorted and unique")
        return value


class SeedLiquidityRank(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    instrument_id: str
    original_rank: int = Field(ge=1)
    baseline_rank: int = Field(ge=1)
    robust_rank: int = Field(ge=1)
    median_amount_cny: float = Field(ge=0, allow_inf_nan=False)
    mean_amount_cny: float = Field(ge=0, allow_inf_nan=False)
    nonzero_ratio: float = Field(ge=0, le=1)
    liquidity_pass: bool
    latest_to_median: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    movement: Literal["ENTERED", "LEFT", "RETAINED", "OUTSIDE"]


class SeedLiquidityComparison(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    method_version: Literal["seed-liquidity-shadow-v1", "seed-liquidity-shadow-v2"] = (
        "seed-liquidity-shadow-v1"
    )
    status: Literal["PAIRED_DESCRIPTIVE", "NOT_EVALUABLE"]
    scope: Literal["SNAPSHOT_ELIGIBLE", "FROZEN_SEEDS"]
    as_of: AwareDatetime
    release_id: str
    release_hash: str | None = None
    baseline_input_hash: str | None = None
    prior_input_hashes: tuple[str, ...] = ()
    completed_sessions: dict[str, str] = Field(default_factory=dict)
    scope_hash: str
    scope_count: int = Field(ge=0)
    matched_count: int = Field(ge=0)
    requested_seats: int = Field(ge=1)
    reasons: dict[str, int]
    ranks: list[SeedLiquidityRank] = Field(default_factory=list)
    metrics: dict[str, float | int | None] = Field(default_factory=dict)
    comparison_config_hash: str
    calendar_definition_hash: str | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    session_window_hash: str | None = Field(default=None, exclude_if=lambda value: value is None)
    baseline_amount_basis: Literal["SEED_SNAPSHOT_SESSION_UNVERIFIED"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    prospective_trial_status: Literal["NOT_APPLICABLE_DESCRIPTIVE_COMPARISON"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    registered_trial_count: Literal[0] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    economic_outcome_status: Literal["NOT_EVALUABLE"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    observed_rule_count: Literal[2] = 2
    historical_trial_count: None = None
    recommendation_allowed: Literal[False] = False


class ResearchSeedRequest(AStockModel):
    schema_version: str = "research-seed-request-v1"
    as_of: AwareDatetime
    # Expand research breadth without lowering downstream quality gates. More
    # seeds enter the research funnel; Committee and Publication rules remain
    # unchanged.
    max_total_seeds: int = Field(default=80, ge=5, le=100)
    max_market_seeds: int = Field(default=40, ge=0, le=60)
    max_breadth_challenger_seeds: int = Field(default=12, ge=0, le=20)
    max_long_horizon_value_seeds: int = Field(default=16, ge=0, le=30)
    max_verified_discovery_seeds: int = Field(default=8, ge=0)
    max_existing_candidate_seeds: int = Field(default=4, ge=0)
    breadth_min_market_score_ratio: float = Field(default=0.82, ge=0, le=1)
    breadth_max_boards_per_domain: int = Field(default=3, ge=1, le=8)
    max_expert_seeds_per_author: int = Field(default=10, ge=0, le=30)
    market_fetch_workers: int = Field(default=2, ge=1, le=3)
    max_domains_per_author: int = Field(default=5, ge=1, le=10)
    minimum_domain_skill_count: int = Field(default=3, ge=2, le=50)
    expert_overlay_max_priority_bonus: float = Field(default=0.15, ge=0, le=0.25)
    minimum_amount_cny: float = Field(default=20_000_000.0, ge=0)
    minimum_float_market_cap_cny: float = Field(default=2_000_000_000.0, ge=0)
    include_existing_candidates: bool = True
    feature_overlay: FactorPriorityOverlay | None = None
    liquidity_release_id: str | None = Field(
        default=None, min_length=1, max_length=160, exclude_if=lambda value: value is None,
    )
    excluded_company_ids: list[str] = Field(default_factory=list)
    live: bool = False

    @field_validator("excluded_company_ids")
    @classmethod
    def validate_excluded_company_ids(cls, value: list[str]) -> list[str]:
        if value != sorted(set(value)):
            raise ValueError("excluded company ids must be sorted and unique")
        if any(re.fullmatch(r"\d{6}", item) is None for item in value):
            raise ValueError("excluded company ids must be six-digit security codes")
        return value


class ResearchSeedReport(AStockModel):
    schema_version: str = "research-seed-report-v2"
    report_id: str = Field(min_length=1)
    as_of: AwareDatetime
    data_cutoff_at: AwareDatetime
    status: ResearchSeedStatus
    registry_release_id: str | None = None
    registry_release_object_hash: str | None = Field(default=None, pattern=_SHA256_PATTERN)
    profiles: list[ExpertDomainProfile]
    seeds: list[ResearchSeed]
    excluded_company_ids: list[str] = Field(default_factory=list)
    source_snapshot_ids: list[str]
    source_object_hashes: list[str]
    warning_codes: list[str]
    liquidity_comparison: SeedLiquidityComparison | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    market_coverage_ratios: dict[Market, float] = Field(default_factory=dict)
    universe_coverage_level: UniverseCoverageLevel = UniverseCoverageLevel.UNAVAILABLE
    universe_coverage_proof: UniverseCoverageProof | None = None
    universe_coverage_status: ResearchUniverseCoverageStatus = (
        ResearchUniverseCoverageStatus.UNAVAILABLE
    )
    formal_full_market_coverage_allowed: bool = False
    screening_scope_hash: str | None = Field(
        default=None, pattern=_SHA256_PATTERN, exclude_if=lambda v: v is None,
    )
    screened_market_counts: dict[Market, int] = Field(
        default_factory=dict, exclude_if=lambda v: not v,
    )
    remaining_market_candidate_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None,
    )
    market_seed_count: int = Field(ge=0)
    breadth_seed_count: int = Field(default=0, ge=0)
    long_horizon_value_seed_count: int = Field(default=0, ge=0)
    selected_industry_counts: dict[str, int] = Field(default_factory=dict)
    blind_breadth_domain_counts: dict[str, int] = Field(default_factory=dict)
    selected_breadth_domain_counts: dict[str, int] = Field(default_factory=dict)
    expert_seed_count: int = Field(ge=0)
    existing_candidate_seed_count: int = Field(ge=0)
    recommendation_allowed: Literal[False] = False
    candidate_record_write_allowed: Literal[False] = False
    paper_ledger_write_allowed: Literal[False] = False

    @field_validator(
        "excluded_company_ids", "source_snapshot_ids", "source_object_hashes", "warning_codes"
    )
    @classmethod
    def validate_sorted_sets(cls, value: list[str]) -> list[str]:
        if value != sorted(set(value)):
            raise ValueError("research-seed report lists must be sorted and unique")
        return value

    @property
    def screening_denominator_complete(self) -> bool:
        proof = self.universe_coverage_proof
        return bool(proof and proof.formal_full_market_coverage_allowed and all(
            item.missing_count == 0 and item.extra_count == 0
            and self.screened_market_counts.get(item.market) == item.denominator_count
            for item in proof.market_reconciliations
        ))

    @model_validator(mode="before")
    @classmethod
    def derive_coverage_authority(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        payload = dict(value)
        proof = payload.get("universe_coverage_proof")
        if proof is None:
            raw_ratios = payload.get("market_coverage_ratios")
            ratios: dict[str, float] = {}
            if isinstance(raw_ratios, dict):
                for key, raw in raw_ratios.items():
                    try:
                        ratios[str(key)] = float(raw)
                    except (TypeError, ValueError):
                        continue
            equity = {Market.XSHG.value, Market.XSHE.value, Market.BJSE.value}
            level = (
                UniverseCoverageLevel.ENGINEERING_HIGH_COVERAGE
                if set(ratios) == equity and all(item >= 0.995 for item in ratios.values())
                else (
                    UniverseCoverageLevel.PARTIAL if ratios else UniverseCoverageLevel.UNAVAILABLE
                )
            )
            payload["universe_coverage_level"] = level.value
            # v1 allowed callers to persist this boolean. Missing typed denominator
            # evidence always downgrades the claim instead of upgrading it.
            payload["formal_full_market_coverage_allowed"] = False
            return payload
        proof_level = (
            proof.coverage_level
            if isinstance(proof, UniverseCoverageProof)
            else (
                proof.get("coverage_level")
                if isinstance(proof, dict)
                else UniverseCoverageLevel.UNAVAILABLE
            )
        )
        try:
            normalized = UniverseCoverageLevel(str(proof_level))
        except ValueError:
            normalized = UniverseCoverageLevel.UNAVAILABLE
        payload["universe_coverage_level"] = normalized.value
        payload["formal_full_market_coverage_allowed"] = (
            normalized is UniverseCoverageLevel.OFFICIAL_DENOMINATOR_RECONCILED
        )
        return payload

    @field_validator("screened_market_counts")
    @classmethod
    def validate_screened_counts(cls, counts: dict[Market, int]) -> dict[Market, int]:
        if any(count < 0 for count in counts.values()):
            raise ValueError("screened market counts must be nonnegative")
        return counts

    @model_validator(mode="after")
    def validate_counts(self) -> ResearchSeedReport:
        if any(re.fullmatch(r"\d{6}", item) is None for item in self.excluded_company_ids):
            raise ValueError("excluded company ids must be six-digit security codes")
        if {item.company_id for item in self.seeds}.intersection(self.excluded_company_ids):
            raise ValueError("excluded companies cannot re-enter the research-seed report")
        market = sum(ResearchSeedOrigin.MARKET in item.origins for item in self.seeds)
        breadth = sum(
            ResearchSeedOrigin.BREADTH_CHALLENGER in item.origins for item in self.seeds
        )
        expert = sum(ResearchSeedOrigin.EXPERT_SKILL in item.origins for item in self.seeds)
        existing = sum(ResearchSeedOrigin.EXISTING_CANDIDATE in item.origins for item in self.seeds)
        if (market, breadth, expert, existing) != (
            self.market_seed_count,
            self.breadth_seed_count,
            self.expert_seed_count,
            self.existing_candidate_seed_count,
        ):
            raise ValueError("research-seed origin counts do not reconcile")
        for counts in (self.blind_breadth_domain_counts, self.selected_breadth_domain_counts):
            if any(not key or value < 0 for key, value in counts.items()):
                raise ValueError("research-seed breadth domain counts are invalid")
        derived_blind: dict[str, int] = {}
        derived_selected: dict[str, int] = {}
        for seed in self.seeds:
            for domain_id in seed.breadth_domain_ids:
                derived_selected[domain_id] = derived_selected.get(domain_id, 0) + 1
                if ResearchSeedOrigin.MARKET in seed.origins:
                    derived_blind[domain_id] = derived_blind.get(domain_id, 0) + 1
            if ResearchSeedOrigin.BREADTH_CHALLENGER in seed.origins:
                if not seed.breadth_domain_ids:
                    raise ValueError("breadth challenger requires a derived breadth domain")
                if "SECTOR_NEUTRAL_BREADTH_RESEARCH_SEED" not in seed.reason_codes:
                    raise ValueError("breadth challenger requires its research-budget reason")
        if dict(sorted(derived_blind.items())) != self.blind_breadth_domain_counts:
            raise ValueError("blind breadth-domain counts do not reconcile")
        if dict(sorted(derived_selected.items())) != self.selected_breadth_domain_counts:
            raise ValueError("selected breadth-domain counts do not reconcile")
        if self.status is ResearchSeedStatus.READY and not self.seeds:
            raise ValueError("READY research-seed report requires at least one seed")
        if self.status is ResearchSeedStatus.EMPTY and self.seeds:
            raise ValueError("EMPTY research-seed report cannot contain seeds")
        if any(value < 0 or value > 1 for value in self.market_coverage_ratios.values()):
            raise ValueError("market coverage ratios must stay in [0,1]")
        equity_markets = {Market.XSHG, Market.XSHE, Market.BJSE}
        engineering_full = set(self.market_coverage_ratios) == equity_markets and all(
            value >= 0.995 for value in self.market_coverage_ratios.values()
        )
        if self.universe_coverage_proof is not None:
            if self.universe_coverage_level is not self.universe_coverage_proof.coverage_level:
                raise ValueError("research-seed coverage level must match typed proof")
            if self.universe_coverage_proof.as_of > self.data_cutoff_at:
                raise ValueError("Universe coverage proof cannot postdate the report data cutoff")
            proof_ratios = {
                item.market: item.coverage_ratio
                for item in self.universe_coverage_proof.market_reconciliations
                if item.coverage_ratio is not None
            }
            if proof_ratios != self.market_coverage_ratios:
                raise ValueError("legacy market coverage ratios must match typed proof")
            proof_snapshot_ids = {
                snapshot_id
                for item in self.universe_coverage_proof.market_reconciliations
                for snapshot_id in item.source_snapshot_ids
            }
            if not proof_snapshot_ids.issubset(self.source_snapshot_ids):
                raise ValueError("Universe coverage proof snapshots must be report inputs")
            proof_hashes = {
                object_hash
                for item in self.universe_coverage_proof.market_reconciliations
                for object_hash in (item.denominator_object_hash, item.numerator_object_hash)
                if object_hash is not None
            }
            if not proof_hashes.issubset(self.source_object_hashes):
                raise ValueError("Universe coverage proof hashes must be report inputs")
        elif self.universe_coverage_level is UniverseCoverageLevel.OFFICIAL_DENOMINATOR_RECONCILED:
            raise ValueError("formal Universe coverage requires a typed denominator proof")
        expected_level = (
            UniverseCoverageLevel.ENGINEERING_HIGH_COVERAGE
            if engineering_full
            else (
                UniverseCoverageLevel.PARTIAL
                if self.market_coverage_ratios
                else UniverseCoverageLevel.UNAVAILABLE
            )
        )
        if (
            self.universe_coverage_proof is None
            and self.universe_coverage_level is not expected_level
        ):
            raise ValueError("legacy Universe coverage level does not match market ratios")
        expected_status = (
            ResearchUniverseCoverageStatus.FULL
            if self.universe_coverage_level
            in {
                UniverseCoverageLevel.ENGINEERING_HIGH_COVERAGE,
                UniverseCoverageLevel.OFFICIAL_DENOMINATOR_RECONCILED,
            }
            else (
                ResearchUniverseCoverageStatus.PARTIAL
                if self.universe_coverage_level is UniverseCoverageLevel.PARTIAL
                else ResearchUniverseCoverageStatus.UNAVAILABLE
            )
        )
        if self.universe_coverage_status is not expected_status:
            raise ValueError("research-seed universe coverage status does not match proof level")
        full_scan = expected_status is ResearchUniverseCoverageStatus.FULL
        if self.status is ResearchSeedStatus.EMPTY and not full_scan:
            raise ValueError(
                "EMPTY research-seed status requires high engineering Universe coverage"
            )
        if self.status is ResearchSeedStatus.NEEDS_INFO and full_scan and not self.seeds:
            raise ValueError("high-coverage zero-result reports must use EMPTY status")
        formal = (
            self.universe_coverage_proof is not None
            and self.universe_coverage_proof.formal_full_market_coverage_allowed
        )
        if self.formal_full_market_coverage_allowed != formal:
            raise ValueError("formal full-market authority must derive from typed coverage proof")
        return self


__all__ = [
    "ExpertDomainEvidence",
    "FactorPriorityBinding",
    "FactorPriorityOverlay",
    "ExpertDomainProfile",
    "ResearchSeed",
    "ResearchSeedOrigin",
    "ResearchSeedReport",
    "ResearchSeedRequest",
    "ResearchSeedStatus",
    "ResearchUniverseCoverageStatus",
    "UniverseCoverageLevel",
    "UniverseCoverageProof",
]
