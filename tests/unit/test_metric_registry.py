"""Versioned metadata must agree with the existing single calculators."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from importlib import import_module
from typing import Any

import pytest

from astock.core.metric_registry import (
    FINANCIAL_AMOUNT_CNY,
    FINANCIAL_DSO_TTM,
    LIQUIDITY_AMIHUD,
    LIQUIDITY_COMMONALITY,
    tushare_metric_definition,
    validate_tushare_metric_semantics,
)
from astock.providers.tushare_reference import TushareMetricCapture, normalize_tushare_metrics


@pytest.mark.parametrize("definition", [
    FINANCIAL_AMOUNT_CNY, FINANCIAL_DSO_TTM, LIQUIDITY_AMIHUD, LIQUIDITY_COMMONALITY,
])
def test_definition_points_to_an_existing_domain_calculator(definition):
    module, name = definition.calculator.rsplit(".", 1)
    assert callable(getattr(import_module(module), name))
    assert len(definition.definition_hash) == 64
    assert replace(definition, version="different").definition_hash != definition.definition_hash


def test_semantic_registry_cannot_change_numeric_missing_zero_or_unit_conversions():
    values = {item.metric: item for item in normalize_tushare_metrics(
        "daily_basic", {"total_mv": "2", "total_share": "3", "pe": None, "turnover_rate": "0"},
    )}
    assert values["total_mv"].value == Decimal(20000)
    assert values["total_share"].value == Decimal(30000)
    assert values["pe"].value is None
    assert values["turnover_rate"].value == 0
    assert tushare_metric_definition("daily_basic", "pe").missing_semantics.startswith("NULL")
    with pytest.raises(ValueError, match="semantics"):
        validate_tushare_metric_semantics("daily_basic", "total_mv", unit="SHARE",
                                          period_basis="SESSION_END")


def test_registered_definition_cannot_accept_an_unknown_or_drifted_field():
    with pytest.raises(ValueError, match="semantics"):
        normalize_tushare_metrics("cn_gdp", {"invented_total": 1})
    with pytest.raises(ValueError, match="registered"):
        tushare_metric_definition("cn_cpi", "invented_total")
    assert tushare_metric_definition("cn_gdp", "gdp").duration_semantics == "YTD"
    assert tushare_metric_definition("cn_gdp", "gdp_yoy").period_basis == "QUARTER_YOY"


def test_v2_capture_binds_exact_definition_hashes_and_legacy_wire_stays_readable():
    metrics = normalize_tushare_metrics("daily_basic", {"close": "10"})
    payload: dict[str, Any] = dict(
        endpoint="daily_basic", subject_id="XSHG:600519", period="20261120",
        available_to_system_at=datetime(2026, 11, 20, 8, tzinfo=UTC),
        source_snapshot_id="raw", source_object_hash="a" * 64,
        capture_artifact_id="query", row_hash="b" * 64, metrics=metrics,
    )
    legacy = TushareMetricCapture(**payload)
    assert "metric_definition_hashes" not in legacy.model_dump()
    definitions = {"close": tushare_metric_definition("daily_basic", "close").definition_hash}
    captured = TushareMetricCapture(
        **payload, schema_version="tushare-metric-capture-v2",
        metric_definition_hashes=definitions,
    )
    assert captured.metric_definition_hashes == definitions
    with pytest.raises(ValueError, match="definition"):
        TushareMetricCapture(
            **payload, schema_version="tushare-metric-capture-v2",
            metric_definition_hashes={"close": "c" * 64},
        )
