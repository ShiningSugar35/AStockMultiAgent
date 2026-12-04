"""Reproducible conditional prices for the existing valuation role and frozen Committee."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.market_data.official_calendar import load_official_trading_calendar
from astock.providers.tushare_reference import (
    TushareMetricCapture,
    historical_multiple_observations,
    load_metric_capture,
)
from astock.providers.tushare_structured import SHANGHAI
from astock.schemas.full_research import IndustryResearchOutcome
from astock.schemas.institutional_research import (
    ForecastScenario,
    InstitutionalArtifactStatus,
    MarketPriceAnchor,
    PricePressureAnchor,
    PricePressureInputs,
    ValuationPack,
)
from astock.schemas.market import Market
from astock.schemas.reference_data import DatasetReleaseManifest
from astock.technical.registered import load_daily_release


def _registered_hash(state: StateStore, artifact_id: str, kind: str) -> str:
    row = state.artifact_record(artifact_id)
    if row is None or row["type"] != kind:
        raise ValueError(f"conditional price requires registered {kind}")
    return str(row["object_hash"])


def _current_quote(
    state: StateStore, objects: ObjectStore, instrument: str, quote: MarketPriceAnchor,
    as_of: datetime,
) -> tuple[date, TushareMetricCapture | None]:
    capture = None
    if as_of.tzinfo is None or quote.available_to_system_at > as_of:
        raise ValueError("quote unavailable at valuation boundary")
    source = state.artifact_record(quote.source_artifact_id)
    if source is None or source["object_hash"] != quote.source_object_hash:
        raise ValueError("quote lacks registered price lineage")
    if source["type"] == "DatasetReleaseManifest":
        manifest = DatasetReleaseManifest.model_validate_json(
            objects.get_bytes(quote.source_object_hash)
        )
        _, bars, artifact_id, digest = load_daily_release(
            state, objects, manifest.release_id, limit=1,
        )
        bar = bars[-1]
        if (artifact_id != quote.source_artifact_id or digest != quote.source_object_hash
                or bar.instrument_id != instrument or bar.close != quote.price
                or bar.session_close_at != quote.observed_at
                or manifest.available_to_system_at > quote.available_to_system_at):
            raise ValueError("quote differs from canonical unadjusted close")
        session = bar.session_date
    elif source["type"] == "TushareMetricCapture":
        capture = load_metric_capture(state, objects, quote.source_artifact_id,
                                      subject_id=instrument, as_of=as_of)
        session = datetime.strptime(capture.period, "%Y%m%d").date()
        if (_value(capture, "close") != quote.price or capture.endpoint != "daily_basic"
                or quote.observed_at != datetime.combine(session, time(15), SHANGHAI)
                or capture.available_to_system_at > quote.available_to_system_at):
            raise ValueError("quote differs from registered daily_basic close")
    else:
        raise ValueError("conditional valuation requires a supported observed price source")
    validate_quote_session(instrument, quote.observed_at, as_of)
    return session, capture


def validate_quote_session(instrument: str, observed_at: datetime, as_of: datetime) -> None:
    """Check availability at the decision boundary separately from acquisition lineage."""
    session = observed_at.astimezone(SHANGHAI).date()
    local = as_of.astimezone(SHANGHAI)
    end = local.date() if local.time() >= time(15) else local.date() - timedelta(days=1)
    calendar = load_official_trading_calendar(
        Path(__file__).resolve().parents[3] / "configs/official_trading_calendar.yaml"
    )
    sessions = calendar.open_dates(Market(instrument.split(":")[0]), session, end)
    if sessions != (session,):
        raise ValueError("conditional valuation requires the latest closed exchange session")


def _value(capture: TushareMetricCapture, field: str) -> Decimal | None:
    return next((item.value for item in capture.metrics if item.metric == field), None)


def calculate_price_pressure(
    state: StateStore, objects: ObjectStore, inputs: PricePressureInputs,
    quote: MarketPriceAnchor, as_of: datetime,
) -> PricePressureAnchor:
    session, quote_capture = _current_quote(state, objects, inputs.instrument_id, quote, as_of)
    base = inputs.model_dump()
    bindings: dict[str, str] = {}
    if inputs.multiple_field is None:
        source = _registered_hash(state, inputs.source_artifact_id, "ValuationPack")
        model = ValuationPack.model_validate_json(objects.get_bytes(source))
        if (model.status is not InstitutionalArtifactStatus.READY or model.qualitative_basis
                or model.company_id not in {inputs.instrument_id, inputs.instrument_id[5:]}
                or model.as_of > as_of
                or not set(inputs.evidence_ids) <= set(model.assumption_evidence_ids)):
            raise ValueError("conditional scenario requires applicable quantitative valuation")
        bear = next(item for item in model.results if item.scenario is ForecastScenario.BEAR)
        if bear.per_share_value <= 0 or bear.equity_value <= 0:
            raise ValueError("a non-positive scenario cannot identify the share denominator")
        # Only the quantitative builder registers this identity and forecast lineage.
        if (inputs.source_artifact_id != f"ValuationPack:{model.valuation_id}"
                or not model.forecast_pack_object_hash
                or model.forecast_pack_object_hash not in model.source_object_hashes):
            raise ValueError("scenario must come from registered forecast-based valuation")
        bindings[inputs.source_artifact_id] = source
        conditional = bear.per_share_value
        base.update(denominator_basis=f"{bear.method.value}/BEAR/CNY per ordinary share",
                    shares_outstanding=bear.equity_value / conditional)
    else:
        field = inputs.multiple_field
        capture = quote_capture if inputs.source_artifact_id == quote.source_artifact_id else None
        if capture is None:
            capture = load_metric_capture(state, objects, inputs.source_artifact_id,
                                          subject_id=inputs.instrument_id, as_of=as_of)
        current = _value(capture, field)
        shares = _value(capture, "total_share")
        if (capture.endpoint != "daily_basic" or capture.period != session.strftime("%Y%m%d")
                or _value(capture, "close") != quote.price or current is None or current <= 0
                or shares is None or shares <= 0):
            raise ValueError("multiple requires positive denominator, shares and current raw close")
        bindings[inputs.source_artifact_id] = _registered_hash(state, inputs.source_artifact_id,
                                                               "TushareMetricCapture")
        peers: set[str] = set()
        if inputs.peer_group_artifact_id:
            group_hash = _registered_hash(
                state, inputs.peer_group_artifact_id, "IndustryResearchOutcome",
            )
            group = IndustryResearchOutcome.model_validate_json(objects.get_bytes(group_hash))
            if (group.created_at > as_of
                    or not set(group.evidence_ids).intersection(inputs.evidence_ids)):
                raise ValueError("peer group needs available, assumption-bound industry evidence")
            peers = set(group.peer_set)
            bindings[inputs.peer_group_artifact_id] = group_hash
        sample: list[Decimal] = []
        dates: list[date] = []
        seen: set[tuple[str, date]] = set()
        for aid in inputs.comparison_artifact_ids:
            if inputs.comparison_scope == "HISTORY" and aid.startswith("TushareStructuredCapture:"):
                digest, observations = historical_multiple_observations(
                    state, objects, aid, instrument=inputs.instrument_id, field=field, as_of=as_of,
                )
                bindings[aid] = digest
                for day, value in observations.items():
                    key = inputs.instrument_id, day
                    if day >= session or key in seen:
                        raise ValueError("historical ranges overlap or contain a current session")
                    seen.add(key)
                    if value is not None and value > 0:
                        sample.append(value)
                        dates.append(day)
                continue
            digest = _registered_hash(state, aid, "TushareMetricCapture")
            item = TushareMetricCapture.model_validate_json(objects.get_bytes(digest))
            item = load_metric_capture(state, objects, aid, subject_id=item.subject_id, as_of=as_of)
            day = datetime.strptime(item.period, "%Y%m%d").date()
            key = item.subject_id, day
            if (item.endpoint != "daily_basic" or key in seen
                    or item.available_to_system_at < datetime.combine(day, time(15), SHANGHAI)):
                raise ValueError("duplicate or inconsistent comparison observation")
            if inputs.comparison_scope == "HISTORY":
                if item.subject_id != inputs.instrument_id or day >= session:
                    raise ValueError("history requires prior sessions of the same security")
            elif (day != session or item.subject_id == inputs.instrument_id
                  or not peers.intersection((item.subject_id, item.subject_id.split(":")[1]))):
                raise ValueError("peer must be in the frozen comparable group and same session")
            seen.add(key)
            bindings[aid] = digest
            value = _value(item, field)
            if value is not None and value > 0:
                sample.append(value)
                dates.append(day)
        if not sample:
            raise ValueError("comparison has no usable positive observations")
        comparison = median(sample)
        conditional = quote.price / current * comparison
        below = sum(value < current for value in sample)
        tied = sum(value == current for value in sample)
        base.update(observed_multiple=current, comparison_multiple=comparison,
                    denominator_basis=f"Tushare daily_basic {field} as reported {capture.period}; "
                                      "hold current per-share denominator fixed; sample median",
                    shares_outstanding=shares, multiple_premium_ratio=current / comparison - 1,
                    sample_percentile=(Decimal(below) + Decimal(tied) / 2) / len(sample),
                    sample_start=min(dates), sample_end=max(dates),
                    usable_observations=len(sample), excluded_observations=len(seen) - len(sample))
    return PricePressureAnchor(**base, quote_price=quote.price, quote_observed_at=quote.observed_at,
                               quote_source_object_hash=quote.source_object_hash,
                               conditional_price=conditional,
                               price_change_ratio=conditional / quote.price - 1,
                               source_bindings=bindings)


def freeze_role_price_pressure(
    state: StateStore, objects: ObjectStore, pack: ValuationPack,
    artifact_id: str, object_hash: str,
) -> tuple[str, str]:
    if not pack.pressure_inputs and not pack.pressure_anchors:
        return artifact_id, object_hash
    quote = pack.market_price_anchor
    if quote is None:
        raise ValueError("price pressure requires a frozen market quote")
    inputs = pack.pressure_inputs or tuple(
        PricePressureInputs.model_validate(anchor.model_dump(include=set(PricePressureInputs.model_fields)))
        for anchor in pack.pressure_anchors
    )
    anchors = tuple(
        calculate_price_pressure(state, objects, item, quote, pack.as_of) for item in inputs
    )
    if pack.pressure_anchors and pack.pressure_anchors != anchors:
        raise ValueError("submitted conditional prices differ from registered calculations")
    if pack.pressure_anchors == anchors:
        return artifact_id, object_hash
    bindings = dict(zip(pack.source_artifact_ids, pack.source_object_hashes, strict=True))
    bindings[quote.source_artifact_id] = quote.source_object_hash
    for anchor in anchors:
        bindings.update(anchor.source_bindings)
    ids = sorted(bindings)
    payload = pack.model_dump()
    payload.update(pressure_inputs=(), pressure_anchors=anchors,
                   valuation_id="valuation-pack:" + content_hash(
                       [object_hash, [a.anchor_id for a in anchors]]
                   ),
                   source_artifact_ids=ids, source_object_hashes=[bindings[aid] for aid in ids])
    enriched = ValuationPack.model_validate(payload)
    digest = objects.put_json(enriched.model_dump(mode="json")).sha256
    derived_id = "ValuationPack:" + digest
    state.register_artifact(artifact_id=derived_id, artifact_type="ValuationPack",
                            schema_version=enriched.schema_version, object_hash=digest,
                            input_hashes=sorted({object_hash, *bindings.values()}))
    return derived_id, digest
