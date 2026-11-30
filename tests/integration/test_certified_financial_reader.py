from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from astock.schemas import FinancialPeriodType, FinancialSourceReleaseStatus, Market
from tests.integration.test_financial_sources import (
    PERIOD_END,
    _capture_existing_annual,
    _service,
)


def test_certified_reader_obeys_actual_availability_and_replays_raw_lineage(tmp_path, monkeypatch):
    service = _service(tmp_path)
    capture = _capture_existing_annual(service)
    for provider in service.providers.values():
        monkeypatch.setattr(provider, "fetch",
                            lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("offline")))
    report = service.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert report.status is FinancialSourceReleaseStatus.CERTIFIED
    after = datetime.now(UTC) + timedelta(seconds=1)
    verified = service.read_certified_release(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=after
    )
    assert verified is not None and len(verified.facts) == report.coverage.certified_fact_count
    assert service.read_certified_release(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=verified.manifest.available_to_system_at - timedelta(microseconds=1),
    ) is None
    service.objects.path_for(capture.object_sha256).write_bytes(b"corrupt official original")
    with pytest.raises(ValueError, match="snapshot chain"):
        service.read_certified_release(
            "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=after
        )

def test_legacy_v2_pit_is_identity_bound_and_new_fields_stay_strict(tmp_path):
    import json

    from astock.core.hashing import canonical_json_bytes, content_hash
    from astock.financial_sources.repository import _release_identity
    from astock.financial_sources.service import _parse_verified_release_identity

    service = _service(tmp_path)
    _capture_existing_annual(service)
    service.sync("000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
                 live=True, allow_network=False)
    release = service.read_certified_release(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=datetime.now(UTC),
    )
    assert release is not None
    historical = release.manifest.model_dump(mode="json")
    pit = "pit:" + "7" * 64
    historical["official_pit_id"] = pit
    historical["release_id"] = content_hash({**_release_identity(release.manifest),
                                              "official_pit_id": pit})
    verified = _parse_verified_release_identity(canonical_json_bytes(historical))
    assert verified.release_id == historical["release_id"]
    historical["official_pit_id"] = "pit:" + "8" * 64
    with pytest.raises(ValueError, match="identity mismatch"):
        _parse_verified_release_identity(json.dumps(historical).encode())
    with pytest.raises(ValueError, match="Extra inputs"):
        _parse_verified_release_identity(canonical_json_bytes({**historical, "unexpected": 1}))
