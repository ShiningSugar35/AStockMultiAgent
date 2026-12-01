from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from astock.core.object_store import ObjectStore
from astock.market_data.quality import cross_validate_batches, validate_batch
from astock.providers import EastMoney5mProvider, Sina5mProvider
from astock.schemas import (
    AdjustmentMode,
    BarRequest,
    InstrumentType,
    Market,
    QualityStatus,
)

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.getenv("ASTOCK_RUN_LIVE") != "1",
        reason="set ASTOCK_RUN_LIVE=1 for low-frequency external provider probes",
    ),
]

SHANGHAI = ZoneInfo("Asia/Shanghai")
CASES = [
    ("600519", Market.XSHG, InstrumentType.STOCK),
    ("000001", Market.XSHE, InstrumentType.STOCK),
    ("300750", Market.XSHE, InstrumentType.STOCK),
    ("688981", Market.XSHG, InstrumentType.STOCK),
    ("920015", Market.BJSE, InstrumentType.STOCK),
    ("000300", Market.INDEX, InstrumentType.INDEX),
]


@pytest.mark.parametrize(("symbol", "market", "instrument_type"), CASES)
def test_dual_provider_recent_5m_contract(
    symbol: str,
    market: Market,
    instrument_type: InstrumentType,
    tmp_path: Path,
    state,
    subtests: pytest.Subtests,
) -> None:
    now = datetime.now(SHANGHAI)
    request = BarRequest(
        symbol=symbol,
        market=market,
        instrument_type=instrument_type,
        requested_start=now - timedelta(days=14),
        requested_end=now,
        adjustment_mode=AdjustmentMode.NONE,
    )
    objects = ObjectStore(tmp_path / "objects")
    batches = []
    for provider_type in (EastMoney5mProvider, Sina5mProvider):
        with subtests.test(provider=provider_type.provider_id):
            provider = provider_type(objects, state)
            try:
                batch = provider.fetch_bars(request)
            finally:
                provider.client.close()
            assert validate_batch(batch).quality_status is not QualityStatus.FAIL
            batches.append(batch)
    if len(batches) != 2:
        return  # The failed source subtest records the failure. Both are needed to compare.
    report = cross_validate_batches(batches[0], batches[1])
    assert report.quality_status is not QualityStatus.FAIL
    coverage_ratio = report.cross_source_diffs["coverage_ratio"]
    assert isinstance(coverage_ratio, float)
    assert coverage_ratio >= 0.98
