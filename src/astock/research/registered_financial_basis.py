"""Read a specified annual denominator through the existing financial release verifier."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.financial_sources.service import FinancialSourceService
from astock.financial_sources.storage import FinancialSourceParquetStore
from astock.schemas.financial import FinancialFieldCode, FinancialPeriodType, FinancialUnit


@dataclass(frozen=True)
class AnnualFinancialBasis:
    release_id: str
    object_hash: str
    revenue: Decimal
    shares: Decimal | None


def registered_annual_basis(
    state: StateStore, objects: ObjectStore, company: str, period_end: date,
    as_of: datetime, release_id: str | None,
) -> AnnualFinancialBasis | None:
    if release_id is None or (period_end.month, period_end.day) != (12, 31):
        return None
    record = state.artifact_record(f"financial-source:{release_id}")
    if record is None or record["type"] != "FinancialSourceReleaseManifest":
        return None
    parquet = FinancialSourceParquetStore(
        state.path.parent / "data" / "parquet" / "financial_sources"
    )
    service = FinancialSourceService(state, objects, parquet, Path(__file__).resolve().parents[3])
    release = service.read_certified_release(
        company.split(":")[-1], period_end, FinancialPeriodType.ANNUAL, as_of=as_of,
    )
    if release is None or release.manifest.release_id != release_id or (
        ":" in company and release.manifest.instrument_id != company
    ):
        return None

    def number(field: FinancialFieldCode, unit: FinancialUnit) -> Decimal | None:
        matches = [
            f for f in release.facts if f.field_code == field and f.unit == unit
            and f.company_id == release.manifest.company_id
            and f.period_type == FinancialPeriodType.ANNUAL
            and f.period_end == period_end and f.evidence_ids
        ]
        if len(matches) != 1:
            return None
        value = matches[0].reported_value
        return value if value.is_finite() and value > 0 else None

    revenue = number(FinancialFieldCode.REVENUE, FinancialUnit.CNY)
    if revenue is None:
        return None
    return AnnualFinancialBasis(
        release_id, str(record["object_hash"]), revenue,
        number(FinancialFieldCode.SHARES_OUTSTANDING, FinancialUnit.SHARES),
    )
