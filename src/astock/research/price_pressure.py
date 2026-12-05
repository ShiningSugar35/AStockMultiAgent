"""Reproducible conditional prices for the existing valuation role and frozen Committee."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from statistics import median

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents.page_repository import DocumentPageRepository
from astock.documents.repository import DocumentRepository
from astock.market_data.official_calendar import load_official_trading_calendar
from astock.providers.tushare_reference import (
    TushareMetricCapture,
    historical_multiple_observations,
    load_metric_capture,
)
from astock.providers.tushare_structured import SHANGHAI
from astock.research.registered_financial_basis import registered_annual_basis
from astock.schemas.evidence import ClaimEvidenceBundle, Evidence
from astock.schemas.full_research import IndustryResearchOutcome
from astock.schemas.institutional_research import (
    EvidenceSufficiencyReport,
    ForecastScenario,
    IndustryPeerBinding,
    InstitutionalArtifactStatus,
    MarketPriceAnchor,
    OperatingReconciliation,
    PricePressureAnchor,
    PricePressureInputs,
    ShareCapitalClaimRef,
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


def registered_current_quote(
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
        if ":" not in instrument and bar.instrument_id.split(":")[-1] == instrument:
            instrument = bar.instrument_id
        if (artifact_id != quote.source_artifact_id or digest != quote.source_object_hash
                or bar.instrument_id != instrument or bar.close != quote.price
                or bar.session_close_at != quote.observed_at
                or manifest.available_to_system_at > quote.available_to_system_at):
            raise ValueError("quote differs from canonical unadjusted close")
        session = bar.session_date
    elif source["type"] == "TushareMetricCapture":
        if ":" not in instrument:
            subject = TushareMetricCapture.model_validate_json(
                objects.get_bytes(quote.source_object_hash)
            ).subject_id
            if subject.split(":")[-1] != instrument:
                raise ValueError("registered quote belongs to a different company")
            instrument = subject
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


class UnverifiedPeerDenominator(ValueError):
    """A typed peer comparison lacks a defensible denominator on one side."""


def _registered_share_capital(
    state: StateStore, objects: ObjectStore, ref: ShareCapitalClaimRef | None,
    instrument: str, session: date, shares: Decimal, as_of: datetime,
) -> dict[str, str]:
    if ref is None:
        return {}
    claim_key = f"ClaimEvidenceBundle:{ref.claim_id}"
    try:
        claim_hash = _registered_hash(state, claim_key, "ClaimEvidenceBundle")
        report_hash = _registered_hash(state, ref.sufficiency_artifact_id,
                                       "EvidenceSufficiencyReport")
        bundle = ClaimEvidenceBundle.model_validate_json(objects.get_bytes(claim_hash))
        report = EvidenceSufficiencyReport.model_validate_json(objects.get_bytes(report_hash))
        claim = bundle.claim
        fact = claim.object_json
        if (
            claim.claim_id != ref.claim_id or claim.subject_id not in {instrument, instrument[5:]}
            or report.company_id not in {instrument, instrument[5:]} or claim.as_of > report.as_of
            or report.as_of > as_of or claim.status.value != "VALIDATED"
            or claim.claim_type.value != "FACT"
            or claim.predicate != "issued_ordinary_share_capital_by_class"
            or fact.get("capital_scope") != "ALL_ISSUED_SHARES"
            or fact.get("issuance_status") != "EFFECTIVE"
            or date.fromisoformat(fact["applicable_through"]) < session
        ):
            return {}
        assessment = next((a for a in report.assessments if a.claim_id == claim.claim_id), None)
        if (
            assessment is None or assessment.state.value != "SUPPORTED"
            or assessment.institutional_claim_type.value != "OBSERVED_FACT"
            or assessment.refute_evidence_ids or assessment.unresolved_conflict_ids
            or report.reviewed_claim_hashes.get(ref.claim_id) != claim_hash
        ):
            return {}
        rec = OperatingReconciliation.model_validate(fact["reconciliation"])
        if (
            rec.total.period_end is None or rec.total.period_end > session
            or rec.total.unit != "SHARES"
            or rec.total.value != shares or shares <= 0 or shares != shares.to_integral_value()
            or rec.tolerance or rec.eliminations.value or set(rec.components) != {instrument}
        ):
            return {}
        rows = (rec.total, rec.eliminations, rec.components[instrument])
        cited = {eid for row in rows for eid in row.evidence_ids}
        supported = {link.evidence_id for link in bundle.links if link.relation.value == "SUPPORT"}
        if not all(row.evidence_ids for row in rows) or not cited <= supported.intersection(
            assessment.support_evidence_ids,
        ):
            return {}
        bindings = {claim_key: claim_hash, ref.sufficiency_artifact_id: report_hash}
        for eid in cited:
            key = f"Evidence:{eid}"
            digest = _registered_hash(state, key, "Evidence")
            evidence = Evidence.model_validate_json(objects.get_bytes(digest))
            if (
                evidence.evidence_id != eid or not evidence.page_id
                or evidence.fact_status.value != "DIRECT"
                or evidence.evidence_grade.value != "PRIMARY_OFFICIAL"
                or evidence.available_to_system_at > as_of
                or (evidence.valid_from and evidence.valid_from.date() > session)
                or (evidence.valid_to and evidence.valid_to.date() < session)
            ):
                return {}
            document = DocumentRepository(state).get_model(evidence.document_id)
            issuer_ids = {instrument, instrument[5:]}
            if (
                document is None or not issuer_ids.intersection(document.company_ids)
                or not issuer_ids.intersection(evidence.entity_ids) or document.published_at > as_of
            ):
                return {}
            page = DocumentPageRepository(state).get_page_by_id(evidence.page_id)
            if page is None or (page.document_id, page.snapshot_id) != (
                evidence.document_id, evidence.snapshot_id,
            ):
                return {}
            raw = objects.get_bytes(page.text_object_sha256).decode("utf-8")
            excerpt = objects.get_bytes(evidence.excerpt_object_sha256).decode("utf-8")
            if not excerpt or raw[evidence.locator.char_start:evidence.locator.char_end] != excerpt:
                return {}
            bindings[key] = digest
        return bindings
    except (KeyError, TypeError, ValueError, FileNotFoundError):
        return {}


def calculate_price_pressure(
    state: StateStore, objects: ObjectStore, inputs: PricePressureInputs,
    quote: MarketPriceAnchor, as_of: datetime,
) -> PricePressureAnchor:
    session, quote_capture = registered_current_quote(
        state, objects, inputs.instrument_id, quote, as_of,
    )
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
                or _value(capture, "close") != quote.price
                or shares is None or shares <= 0):
            raise ValueError("multiple requires positive denominator, shares and current raw close")
        bindings[inputs.source_artifact_id] = _registered_hash(state, inputs.source_artifact_id,
                                                               "TushareMetricCapture")
        peers: set[str] = set()
        selected_lines: dict[str, IndustryPeerBinding] | None = None
        denominator_bindings: dict[str, str] = {}

        def annual_sales_multiple(row: TushareMetricCapture, release_id: str | None,
                                  capital: ShareCapitalClaimRef | None) -> Decimal | None:
            if field != "ps" or inputs.denominator_period_end is None:
                return None
            annual = registered_annual_basis(
                state, objects, row.subject_id, inputs.denominator_period_end, as_of, release_id,
            )
            close = _value(row, "close")
            issued = _value(row, "total_share")
            if annual is None or issued is None or issued <= 0 or close is None or close <= 0:
                return None
            share_bindings = _registered_share_capital(
                state, objects, capital, row.subject_id, session, issued, as_of,
            )
            if not share_bindings:
                return None
            denominator_bindings.update(share_bindings)
            denominator_bindings[f"financial-source:{annual.release_id}"] = annual.object_hash
            return close / (annual.revenue / issued)
        if inputs.peer_group_artifact_id:
            group_hash = _registered_hash(
                state, inputs.peer_group_artifact_id, "IndustryResearchOutcome",
            )
            group = IndustryResearchOutcome.model_validate_json(objects.get_bytes(group_hash))
            if (group.created_at > as_of
                    or not set(group.evidence_ids).intersection(inputs.evidence_ids)):
                raise ValueError("peer group needs available, assumption-bound industry evidence")
            peers = set(group.peer_set)
            if group.peer_bindings:
                peers = {line for peer in group.peer_bindings for line in peer.instrument_ids}
                if inputs.denominator_period_end is None or inputs.denominator_period_end > session:
                    raise UnverifiedPeerDenominator("missing target fiscal period")
                target_multiple = annual_sales_multiple(
                    capture, inputs.financial_release_id, inputs.share_capital_claim,
                )
                if target_multiple is None:
                    raise UnverifiedPeerDenominator("target fiscal denominator is unverified")
                current = target_multiple
                selected_lines = {
                    peer.valuation_instrument_id: peer for peer in group.peer_bindings
                    if peer.valuation_instrument_id is not None
                    and peer.denominator_period_ends.get(field) == inputs.denominator_period_end
                    and inputs.instrument_id not in peer.instrument_ids
                }
            bindings[inputs.peer_group_artifact_id] = group_hash
        if current is None or current <= 0:
            raise ValueError("comparison requires a positive supported current denominator")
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
            if selected_lines is not None:
                peer = selected_lines.get(item.subject_id)
                if peer is None:
                    continue
                # The annual source has company-wide shares, not a class allocation.
                # A multi-listed issuer remains in the industry roster until a
                # registered class-specific per-share denominator is available.
                value = annual_sales_multiple(
                    item, peer.financial_release_id, peer.share_capital_claim,
                ) if len(peer.instrument_ids) == 1 else None
            if value is not None and value > 0:
                sample.append(value)
                dates.append(day)
        if not sample and selected_lines is not None:
            raise UnverifiedPeerDenominator("no verified same-class peer denominators")
        if not sample:
            raise ValueError("comparison has no usable positive observations")
        if denominator_bindings:
            base["denominator_bindings"] = denominator_bindings
        comparison = median(sample)
        conditional = quote.price / current * comparison
        below = sum(value < current for value in sample)
        tied = sum(value == current for value in sample)
        base.update(observed_multiple=current, comparison_multiple=comparison,
                    denominator_basis=(
                        f"Certified annual consolidated revenue {inputs.denominator_period_end}; "
                        "issued ordinary shares applicable at quote; one price per eligible issuer"
                        if denominator_bindings else
                        f"Tushare daily_basic {field} as reported {capture.period}; "
                        "hold current per-share denominator fixed; sample median"
                    ),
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
    calculated = []
    unverified = set()
    for item in inputs:
        try:
            calculated.append(calculate_price_pressure(state, objects, item, quote, pack.as_of))
        except UnverifiedPeerDenominator:
            unverified.add(content_hash(item))
    anchors = tuple(calculated)
    submitted = tuple(
        anchor for anchor in pack.pressure_anchors
        if content_hash(PricePressureInputs.model_validate(
            anchor.model_dump(include=set(PricePressureInputs.model_fields))
        )) not in unverified
    )
    if pack.pressure_anchors and submitted != anchors:
        raise ValueError("submitted conditional prices differ from registered calculations")
    if not unverified and pack.pressure_anchors == anchors:
        return artifact_id, object_hash
    bindings = dict(zip(pack.source_artifact_ids, pack.source_object_hashes, strict=True))
    bindings[quote.source_artifact_id] = quote.source_object_hash
    for anchor in anchors:
        bindings.update(anchor.source_bindings)
        bindings.update(anchor.denominator_bindings)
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
