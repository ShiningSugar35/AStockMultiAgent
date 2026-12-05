"""Compact deterministic holding views over completed, evidence-bound scheduled runs."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import suppress
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from statistics import pstdev
from typing import TYPE_CHECKING

from astock.core.errors import AStockError
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration.canonical_state import normalized_instrument
from astock.investor_orchestration.models import (
    InvestorRequestEnvelope,
    ScheduledRunOutcome,
    ScheduledRunReceipt,
)
from astock.investor_orchestration.output_validation import RegisteredOutputVerifier
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.utils import content_hash
from astock.schemas import MarketBar
from astock.schemas.reference_data import DailyBarObservation

if TYPE_CHECKING:
    from astock.investor_orchestration.scheduled_input_coverage import ScheduledInputCoverageReport


_QUOTED = {"AVAILABLE", "INSUFFICIENT_HISTORY"}


def summarize_bars(
    bars: Sequence[MarketBar | DailyBarObservation], observed_at: datetime, source: str,
) -> dict[str, object]:
    """Use at most 21 closed raw bars; reference levels exclude the current bar."""
    tail = bars[-21:]
    if not tail:
        return {"status": "UNAVAILABLE"}
    latest = tail[-1]
    previous = tail[:-1]
    summary: dict[str, object] = {
        "status": "AVAILABLE" if previous else "INSUFFICIENT_HISTORY",
        "observed_at": observed_at.isoformat(), "source": source, "bar_count": len(tail),
        "close": str(latest.close), "adjustment": "NONE",
    }
    if not previous:
        return summary
    returns = [float(right.close / left.close - 1) for left, right in pairwise(tail)]
    avg_volume = sum((row.volume for row in previous), Decimal(0)) / len(previous)
    summary.update({
        "return_over_window": round(float(latest.close / previous[0].close - 1), 8),
        "support": str(min(row.low for row in previous)),
        "resistance": str(max(row.high for row in previous)),
        "volume_ratio": round(float(latest.volume / avg_volume), 8) if avg_volume else None,
        "return_volatility_per_bar": round(pstdev(returns), 8) if len(returns) >= 2 else None,
    })
    return summary


def only_source_gaps(reasons: Sequence[str]) -> bool:
    return bool(reasons) and all(reason.startswith((
        "SOURCE_CHECK_", "SOURCE_BACKFILL_PENDING:",
        "INCOMPLETE_SOURCE_CHECK_CANNOT_PROVE_NO_CHANGE",
    )) for reason in reasons)


def _relevant_coverage(store, state, objects, receipt, holdings) -> bool:
    """Use the sealed run scope before reading individual source reports."""
    from astock.investor_orchestration.scheduled_input_coverage import (
        ScheduledCapabilityCoverageReceipt,
    )

    attempt = receipt.outcome is ScheduledRunOutcome.DEGRADED
    if not attempt and holdings is None:
        return True
    if not receipt.capability_receipt_id:
        return not attempt  # Older final receipts still carry individually bound reports.
    record = state.artifact_record(receipt.capability_receipt_id)
    if not record or record["type"] != "ScheduledCapabilityCoverageReceipt":
        return False
    coverage = ScheduledCapabilityCoverageReceipt.model_validate_json(
        objects.get_bytes(record["object_hash"])
    )
    identity = content_hash(coverage.model_dump(exclude={
        "schema_version", "receipt_id", "receipt_hash",
    }))
    if (coverage.receipt_id != receipt.capability_receipt_id
            or coverage.receipt_id != f"ScheduledCapabilityCoverageReceipt:{identity}"
            or coverage.receipt_hash != identity or coverage.run_id != receipt.run_id
            or coverage.report_ids != receipt.source_coverage_artifact_ids):
        return False
    if holdings is not None and not any(
        (key := (domain.value, normalized_instrument(instrument))) in holdings
        and coverage.requested_at >= holdings[key]
        for domain, instrument in coverage.subject_bindings
    ):
        return False
    if not attempt:
        return True
    return _verified_partial_attempt(store, objects, state, receipt, coverage, record)


def _verified_partial_attempt(store, objects, state, receipt, coverage, record) -> bool:
    if not (only_source_gaps(receipt.degradation_reasons) and coverage.semantic_coverage_complete
            and coverage.verified_subject_count and coverage.semantic_capability_receipt_id):
        return False
    request_id = f"scheduled:{receipt.run_id}"
    request = state.artifact_record(f"InvestorRequestEnvelope:{content_hash(request_id)}")
    if not request or request["type"] != "InvestorRequestEnvelope":
        return False
    envelope = InvestorRequestEnvelope.model_validate_json(
        objects.get_bytes(request["object_hash"])
    )
    if (envelope.request_id != request_id or coverage.requested_at != envelope.question_time
            or receipt.completed_at < coverage.requested_at
            or envelope.metadata.get("binding_id") != receipt.binding_id
            or envelope.metadata.get("schedule_bucket") != receipt.schedule_bucket):
        return False
    with store.connect() as conn:
        row = conn.execute(
            "SELECT receipt_hash FROM capability_coverage_receipts WHERE request_id=? "
            "AND receipt_id=?", (request_id, coverage.semantic_capability_receipt_id),
        ).fetchone()
    return bool(row and row[0] in record["input_hashes"]
                and RegisteredOutputVerifier(store, objects).authenticated_coverage(
                    request_id, coverage.semantic_capability_receipt_id, str(row[0]),
                ))


def recent_source_reports(
    store: InvestorOrchestrationStore, *, as_of: datetime, binding_id: str | None = None,
    holdings: dict[tuple[str, str], datetime] | None = None,
) -> Iterator[ScheduledInputCoverageReport]:
    """Stream relevant frozen CAS; a failed source never certifies its own watermark."""
    from astock.investor_orchestration.scheduled_input_coverage import ScheduledInputCoverageReport

    if holdings == {}:
        return
    state = StateStore(store.path)
    objects = ObjectStore(store.path.parent / "objects/sha256", state=state)
    where = "AND binding_id=?" if binding_id is not None else ""
    params = [as_of.isoformat()]
    if holdings:
        where += " AND julianday(completed_at) >= julianday(?)"
    if binding_id is not None:
        params.append(binding_id)
    if holdings:
        params.append(min(holdings.values()).isoformat())
    with store.connect() as conn:
        rows = conn.execute(
            "SELECT payload_json FROM ("
            "SELECT payload_json,completed_at,binding_id,receipt_id FROM scheduled_research_runs "
            "UNION ALL SELECT payload_json,attempted_at,binding_id,attempt_id "
            "FROM scheduled_research_attempts) WHERE julianday(completed_at) <= julianday(?) "
            "AND json_array_length(payload_json,'$.source_coverage_artifact_ids') > 0 "
            f"{where} ORDER BY completed_at DESC,receipt_id DESC", params,
        )
        for row in rows:
            receipt = ScheduledRunReceipt.model_validate_json(row[0])
            if holdings and receipt.completed_at < min(holdings.values()):
                break
            try:
                if not _relevant_coverage(store, state, objects, receipt, holdings):
                    continue
            except (AStockError, ValueError, OSError):
                continue
            for report_id in receipt.source_coverage_artifact_ids:
                with suppress(AStockError, ValueError, OSError):
                    record = state.artifact_record(report_id)
                    if record is None or record["type"] != "ScheduledInputCoverageReport":
                        continue
                    report = ScheduledInputCoverageReport.model_validate_json(
                        objects.get_bytes(str(record["object_hash"]))
                    )
                    key = (report.request.domain.value,
                           normalized_instrument(report.request.scope.instrument_id))
                    if holdings is not None and (
                        key not in holdings or report.request.as_of < holdings[key]
                    ):
                        continue
                    if (report.request.as_of <= receipt.completed_at <= as_of
                            and report.request.run_id == receipt.run_id
                            and report_id == report.artifact_id
                            and report.report_hash == content_hash({
                                "request": report.request, "policy": report.policy,
                                "checks": report.checks,
                                "all_families_checked": report.all_families_checked,
                            })):
                        yield report


def latest_holding_technicals(
    store: InvestorOrchestrationStore, *, as_of: datetime,
    holdings: dict[tuple[str, str], datetime],
) -> dict[tuple[str, str], dict[str, dict[str, object]]]:
    floors = dict(holdings)
    windows: dict[tuple[str, str, str], tuple[tuple[datetime, str], dict[str, object]]] = {}
    prices: dict[
        tuple[str, str, str], tuple[tuple[datetime, datetime, str], dict[str, object]]
    ] = {}
    visible: dict[tuple[str, str], dict[str, dict[str, object]]] = {}
    for report in recent_source_reports(store, as_of=as_of, holdings=floors):
        key = (report.request.domain.value,
               normalized_instrument(report.request.scope.instrument_id))
        technicals = next((c.technicals for c in report.checks if c.technicals), {})
        for period, summary in technicals.items():
            at = report.request.as_of
            slot = (*key, period)
            rank = (at, report.report_hash)
            if slot not in windows or rank > windows[slot][0]:
                windows[slot] = rank, summary
            if summary.get("status") in _QUOTED:
                observed = datetime.fromisoformat(str(summary["observed_at"]))
                price_rank = (observed, at, report.report_hash)
                if (holdings[key] <= observed <= at
                        and (slot not in prices or price_rank > prices[slot][0])):
                    prices[slot] = price_rank, summary
            current = windows[slot][1]
            if current.get("status") in _QUOTED and slot in prices:
                current = prices[slot][1]
            visible.setdefault(key, {})[period] = current
        # A report completed before this bound cannot contain a newer visible observation.
        bounds = []
        for period in ("1d", "60m"):
            slot = (*key, period)
            if slot not in windows:
                bounds.append(holdings[key])
            elif windows[slot][1].get("status") in _QUOTED and slot in prices:
                bounds.append(prices[slot][0][0])
            else:
                bounds.append(windows[slot][0][0])
        floors[key] = max(holdings[key], min(bounds))
    return visible
