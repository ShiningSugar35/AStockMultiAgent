"""Versioned semantic pointers to existing calculators, never a formula engine."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from functools import lru_cache

from astock.core.hashing import content_hash


@dataclass(frozen=True, slots=True)
class MetricDefinition:
    metric_id: str
    version: str
    unit: str
    currency: str | None
    period_basis: str
    calculation_window: str
    market_security_scope: str
    price_basis: str
    statement_scope: str
    duration_semantics: str
    missing_semantics: str
    zero_semantics: str
    availability_semantics: str
    lineage_requirement: str
    calculator: str

    @property
    def definition_hash(self) -> str:
        return _definition_hash(self)


@lru_cache(maxsize=128)
def _definition_hash(definition: MetricDefinition) -> str:
    return content_hash(asdict(definition))


_DAILY = frozenset({
    "close", "turnover_rate", "turnover_rate_f", "volume_ratio", "pe", "pe_ttm",
    "pb", "ps", "ps_ttm", "dv_ratio", "dv_ttm", "total_share", "float_share",
    "free_share", "total_mv", "circ_mv",
})
_GDP = frozenset({"gdp", "gdp_yoy", "pi", "pi_yoy", "si", "si_yoy", "ti", "ti_yoy"})
_CPI = frozenset({
    "nt_val", "nt_yoy", "nt_mom", "nt_accu", "town_val", "town_yoy", "town_mom",
    "town_accu", "cnt_val", "cnt_yoy", "cnt_mom", "cnt_accu",
})


@lru_cache(maxsize=64)
def tushare_metric_definition(endpoint: str, field: str) -> MetricDefinition:
    allowed = {"daily_basic": _DAILY, "cn_gdp": _GDP, "cn_cpi": _CPI}
    if endpoint not in allowed or field not in allowed[endpoint]:
        raise ValueError("metric semantics are not registered")
    if endpoint == "daily_basic":
        unit = (
            "SHARE" if field in {"total_share", "float_share", "free_share"}
            else "CNY" if field in {"close", "total_mv", "circ_mv"}
            else "PERCENT" if field in {"turnover_rate", "turnover_rate_f", "dv_ratio", "dv_ttm"}
            else "RATIO"
        )
        basis = "SESSION_END"
        window = "TTM" if field.endswith("_ttm") else "PROVIDER_DECLARED_AT_SESSION"
        price = "UNADJUSTED_SESSION_CLOSE" if field == "close" else "PROVIDER_RATIO_NOT_RETURN"
        scope = "CN_A_EQUITY_EXCHANGE_QUALIFIED"
        duration = "TTM" if field.endswith("_ttm") else "PROVIDER_DECLARED"
    elif endpoint == "cn_gdp":
        unit = "PERCENT" if field.endswith("_yoy") else "CNY"
        basis = "QUARTER_YOY" if field == "gdp_yoy" else "YTD"
        window, price, scope, duration = basis, "NOT_PRICE", "CN_MACRO", basis
    else:
        unit = "PERCENT" if field.endswith(("_yoy", "_mom")) else "INDEX"
        basis = "YTD" if field.endswith("_accu") else "MONTH"
        window, price, scope, duration = basis, "NOT_PRICE", "CN_MACRO", basis
    return MetricDefinition(
        metric_id=f"tushare.{endpoint}.{field}", version="1", unit=unit,
        currency="CNY" if unit == "CNY" else None, period_basis=basis,
        calculation_window=window, market_security_scope=scope, price_basis=price,
        statement_scope="PROVIDER_DECLARED_NOT_CERTIFIED_FINANCIAL_STATEMENT",
        duration_semantics=duration, missing_semantics="NULL_REMAINS_MISSING_NO_FILL",
        zero_semantics="EXPLICIT_SOURCE_ZERO_ONLY_NOT_MISSING",
        availability_semantics="ORIGINAL_CAPTURE_TIME_NOT_HISTORICAL_PUBLICATION",
        lineage_requirement="REGISTERED_QUERY_RAW_SNAPSHOT_ROW_HASH_EXACT_REPLAY",
        calculator="astock.providers.tushare_reference.normalize_tushare_metrics",
    )


FINANCIAL_DSO_TTM = MetricDefinition(
    metric_id="financial.dso_ttm_days", version="1", unit="DAYS", currency=None,
    period_basis="CONTIGUOUS_TTM", calculation_window="ACTUAL_365_OR_366_DAYS",
    market_security_scope="GENERAL_INDUSTRIAL_RESOURCE_MINING_REAL_ESTATE",
    price_basis="NOT_PRICE", statement_scope="SAME_ISSUER_CONSOLIDATED_CERTIFIED",
    duration_semantics="MEAN_OPENING_CLOSING_RECEIVABLES_DIV_POSITIVE_TTM_REVENUE",
    missing_semantics="MISSING_PERIOD_OR_SCOPE_UNIT_CONFLICT_NOT_ZERO",
    zero_semantics="TRUE_ZERO_RECEIVABLES_WITH_POSITIVE_REVENUE",
    availability_semantics="CERTIFIED_FACT_AVAILABILITY_BY_FEATURE_CUTOFF",
    lineage_requirement="RECEIVABLE_BALANCES_CONTIGUOUS_REVENUE_AND_PERIOD_DAYS",
    calculator="astock.candidates.discovery_features.build_discovery_features",
)

FINANCIAL_AMOUNT_CNY = MetricDefinition(
    metric_id="financial.amount_cny", version="1", unit="CNY", currency="CNY",
    period_basis="FACT_PERIOD_PRESERVED", calculation_window="NO_AGGREGATION",
    market_security_scope="ISSUER_FACT_EXACT_ENTITY",
    price_basis="NOT_PRICE", statement_scope="FACT_SCOPE_PRESERVED_NOT_PARENT_TO_GROUP",
    duration_semantics="FACT_DURATION_PRESERVED_NOT_YTD_TO_QUARTER",
    missing_semantics="MISSING_NOT_ACCEPTED_BY_CALCULATOR",
    zero_semantics="EXPLICIT_SOURCE_ZERO_PRESERVED",
    availability_semantics="CERTIFIED_FACT_AVAILABILITY_UNCHANGED",
    lineage_requirement="OFFICIAL_FACT_AND_EVIDENCE_LOCATOR",
    calculator="astock.financial_sources.certification.financial_amount_cny",
)


def validate_tushare_metric_semantics(
    endpoint: str, field: str, *, unit: str, period_basis: str,
) -> MetricDefinition:
    definition = tushare_metric_definition(endpoint, field)
    if definition.unit != unit or definition.period_basis != period_basis:
        raise ValueError("metric calculator output disagrees with its versioned semantics")
    return definition


LIQUIDITY_AMIHUD = MetricDefinition(
    metric_id="liquidity.amihud_per_million_cny", version="1", unit="RETURN_PER_MILLION_CNY",
    currency="CNY", period_basis="MATCHED_SESSION", calculation_window="REQUEST_BOUND_TRAILING",
    market_security_scope="EXACT_INSTRUMENT_WITH_ACTION_COVERAGE",
    price_basis="ACTION_CONSISTENT_RETURN_AND_RAW_TRADED_AMOUNT",
    statement_scope="NOT_APPLICABLE", duration_semantics="ONE_PERIOD_RETURN",
    missing_semantics="MISSING_ACTION_OR_NONPOSITIVE_AMOUNT_NOT_ZERO",
    zero_semantics="TRUE_ZERO_RETURN_WITH_VALID_POSITIVE_AMOUNT",
    availability_semantics="ALL_INPUTS_AVAILABLE_BY_DECISION_TIME",
    lineage_requirement="DAILY_RELEASE_ACTION_RELEASE_AND_REQUEST_SPEC",
    calculator="astock.investor_orchestration.regime_liquidity.amihud_per_million_cny",
)

LIQUIDITY_COMMONALITY = MetricDefinition(
    metric_id="liquidity.commonality_leave_one_out", version="1", unit="CORRELATION",
    currency=None, period_basis="PAIRED_SESSIONS", calculation_window="REQUEST_BOUND_TRAILING",
    market_security_scope="TIME_BOUND_QUALIFIED_CROSS_SECTION_EXCLUDING_SELF",
    price_basis="AMIHUD_CHANGE_NOT_PRICE_LEVEL", statement_scope="NOT_APPLICABLE",
    duration_semantics="PAIRED_TIME_CORRELATION",
    missing_semantics="PAIRWISE_MISSING_OR_CONSTANT_OR_INSUFFICIENT_STAYS_MISSING",
    zero_semantics="MEASURED_ZERO_CORRELATION_ONLY",
    availability_semantics="UNIVERSE_AND_ALL_MEMBERS_AVAILABLE_BY_DECISION_TIME",
    lineage_requirement="INPUT_SERIES_UNIVERSE_WINDOW_AND_METRIC_DEFINITION_HASH",
    calculator=(
        "astock.investor_orchestration.regime_liquidity.liquidity_commonality_leave_one_out"
    ),
)
