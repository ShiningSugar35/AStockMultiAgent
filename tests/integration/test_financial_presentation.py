"""Recorded official PDF as evidence for shadow semantic proposal; no network or trading."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from astock.core.hashing import sha256_bytes
from astock.documents import DocumentPageRepository
from astock.financial_sources.certification import values_equivalent
from astock.financial_sources.presentation import FinancialPresentationService
from astock.schemas import FinancialPeriodType, FinancialStatementScope, FinancialUnit, Market
from astock.schemas.financial_presentation import (
    FinancialPageAnchor,
    FinancialPresentationProposal,
    PresentationReviewStatus,
    PresentationSourceMode,
)
from tests.integration.test_financial_sources import (
    PERIOD_END,
    _capture_existing_annual,
    _cash_statement_page,
    _service,
)


def test_recorded_issuer_semantics_preserve_authority_and_negative_anchors(
    tmp_path, monkeypatch,
) -> None:
    sources = _service(tmp_path)
    _capture_existing_annual(sources, extra_cash_rows="同业经营活动产生的现金流量净额 200")
    for provider in sources.providers.values():
        monkeypatch.setattr(
            provider, "fetch",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("offline only")),
        )
    sync = sources.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    assert sync.status.value == "CERTIFIED"
    engine = FinancialPresentationService(sources)
    as_of = datetime.now(UTC) + timedelta(seconds=5)
    text_context = engine.context(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=as_of,
    )
    assert text_context["release_id"] == sync.release_id
    assert text_context["formal_financial_authority"] is False
    assert text_context["available_page_numbers"]
    assert text_context["page_excerpts"]

    bound = engine._bound("000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of)
    page, text, position = None, None, None
    for candidate in bound.report.pages:
        raw = sources.objects.get_bytes(candidate.text_object_sha256).decode("utf-8")
        found = raw.find("合并资产负债表")
        if found >= 0:
            page, text, position = candidate, raw, found
            break
    assert page is not None and text is not None and position is not None
    anchor = FinancialPageAnchor(
        page_id=page.page_id, page_number=page.page_number,
        text_sha256=page.text_sha256, start=position,
        end=position + len("合并资产负债表"), quote="合并资产负债表",
    )
    base = {
        "company_id": "000001", "instrument_id": "XSHE:000001",
        "release_id": text_context["release_id"],
        "official_document_id": text_context["official_document_id"],
        "official_snapshot_id": text_context["official_snapshot_id"],
        "official_source_hash": text_context["official_source_hash"],
        "period_end": PERIOD_END, "period_type": FinancialPeriodType.ANNUAL,
        "as_of": as_of, "model_id": "chat-host-llm-test",
        "prompt_version": "wp78-structured-v1",
        "statement_scope": "CONSOLIDATED",
        "scope_evidence": [anchor.model_dump(mode="json")],
    }
    good = FinancialPresentationProposal.model_validate(base)
    report = engine.review(good, persist=True)
    assert report.status is PresentationReviewStatus.EVIDENCE_BOUND
    assert report.formal_financial_authority is False
    assert not report.active_parser_changed
    assert engine.review(good, persist=True).proposal_hash == report.proposal_hash
    preview = engine.rule_preview(good)
    assert preview.approval_status == "SHADOW_ONLY_NOT_ADMITTED"
    assert preview.formal_financial_authority is False
    assert {"balance_sheet_identity", "cash_flow_identity"}.issubset(
        preview.core_rule_ids_preserved
    )
    assert "ISSUER_ACTUAL_ADOPTION_NOT_CONFIRMED" in preview.unresolved_reasons
    with sources.state.connect() as connection:
        rows = connection.execute(
            "SELECT type FROM artifact_registry WHERE type IN "
            "('FinancialPresentationProposal','FinancialPresentationReview')"
        ).fetchall()
    assert len(rows) == 2, "identical shadow review must be idempotent"
    assert {row["type"] for row in rows} == {
        "FinancialPresentationProposal", "FinancialPresentationReview",
    }

    # Field aliases proposed by the LLM must be re-parsed in the existing
    # FinancialPdfCertifier and checked against already certified facts.
    assets = next(
        item for item in sources.mappings if item.field_code.value == "TOTAL_ASSETS"
    )
    official_row = f"{assets.official_label} 1000"
    row_start = text.find(official_row)
    assert row_start >= 0
    row_anchor = FinancialPageAnchor(
        page_id=page.page_id, page_number=page.page_number,
        text_sha256=page.text_sha256, start=row_start,
        end=row_start + len(official_row), quote=official_row,
    )
    proposed_line = {
        "field_code": "TOTAL_ASSETS", "statement_type": "BALANCE_SHEET",
        "statement_scope": "CONSOLIDATED", "original_label": assets.official_label,
        "numeric_text": "1000", "unit": "TEN_THOUSAND_CNY",
        "evidence": row_anchor.model_dump(mode="json"),
    }
    line_ok = engine.review(FinancialPresentationProposal.model_validate({
        **base, "lines": [proposed_line],
    }))
    assert line_ok.status is PresentationReviewStatus.EVIDENCE_BOUND
    assert line_ok.line_reviews[0].exact_official_match

    assert "page_images" not in text_context
    image, = engine.context(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=as_of, image_pages=[page.page_number],
    )["page_images"]
    assert sources.objects.get_bytes(image["image_sha256"]).startswith(b"\x89PNG")
    visual = {
        "page_number": page.page_number, "image_sha256": image["image_sha256"],
        "box_px": [0, 0, image["width"], image["height"]],
        "original_label": "资产总计", "numeric_text": "999999",
        "statement_type": "BALANCE_SHEET", "column_date": PERIOD_END,
    }

    def visual_proposal(**patch):
        return FinancialPresentationProposal.model_validate({
            **base, "lines": [proposed_line], "visual_candidates": [{**visual, **patch}],
        })

    mixed_visual = engine.review(visual_proposal(), persist=True)
    assert mixed_visual.status is PresentationReviewStatus.INCONCLUSIVE
    assert mixed_visual.reason_codes == ["VISUAL_ROW_REQUIRES_INDEPENDENT_VERIFICATION"]
    assert mixed_visual.checked_line_count == 1
    assert mixed_visual.line_reviews[0].exact_official_match
    stored = sources.state.artifact_record(
        f"financial-presentation-proposal:{mixed_visual.proposal_hash}"
    )
    assert stored and image["image_sha256"] in stored["input_hashes"]
    for patch, code in (
        ({"page_number": 99999}, "ANCHOR_VISUAL_PAGE_INVALID_OR_OVER_BUDGET"),
        ({"image_sha256": "0" * 64}, "ANCHOR_VISUAL_IMAGE_HASH_MISMATCH"),
        ({"box_px": [0, 0, image["width"] + 1, 10]}, "ANCHOR_VISUAL_REGION_OUTSIDE_PAGE"),
    ):
        rejected = engine.review(visual_proposal(**patch))
        assert rejected.status is PresentationReviewStatus.REJECTED
        assert code in rejected.reason_codes

    # The statement header gives monetary units; the share-count row has its own unit.
    share_label = "期末普通股股份总数"
    share_row = f"{share_label}（股） 19405918198"
    share_start = text.index(share_row)
    share_line = {
        **proposed_line, "field_code": "SHARES_OUTSTANDING", "original_label": share_label,
        "numeric_text": "19405918198", "unit": "SHARES",
        "evidence": row_anchor.model_copy(update={
            "start": share_start, "end": share_start + len(share_row), "quote": share_row,
        }),
    }
    unit_quote = "单位：万元"
    unit_start = text.index(unit_quote)
    mixed = FinancialPresentationProposal.model_validate({
        **base, "declared_unit": "TEN_THOUSAND_CNY", "unit_evidence": [
            anchor.model_copy(update={
                "start": unit_start, "end": unit_start + len(unit_quote), "quote": unit_quote,
            }),
        ], "lines": [proposed_line, share_line],
    })
    mixed_review = engine.review(mixed)
    assert mixed_review.status is PresentationReviewStatus.EVIDENCE_BOUND
    assert all(item.exact_official_match for item in mixed_review.line_reviews)

    assert bound.verified is not None
    covered = tuple(fact for fact in bound.verified.facts if fact.field_code != assets.field_code)
    with monkeypatch.context() as scoped:
        sparse = replace(bound, verified=replace(bound.verified, facts=covered))
        scoped.setattr(engine, "_bound", lambda *args: sparse)
        unresolved = mixed.lines[1].model_copy(update={"field_code": None})
        partial = mixed.model_copy(update={"lines": [*mixed.lines, unresolved]})
        sparse_review = engine.review(partial)
    absent, present, unclassified = sparse_review.line_reviews
    assert absent.status is PresentationReviewStatus.INCONCLUSIVE
    assert absent.reason_codes == ["FINANCIAL_FACT_NOT_YET_CERTIFIED"]
    assert present.status is PresentationReviewStatus.EVIDENCE_BOUND
    assert unclassified.status is PresentationReviewStatus.INCONCLUSIVE
    assert unclassified.reason_codes == ["CANONICAL_CONCEPT_UNRESOLVED"]
    assert sparse_review.status is PresentationReviewStatus.INCONCLUSIVE
    assert sparse_review.formal_financial_authority is False

    # Two same-page labels in the controlled PDF contain the same amount.
    cash_page, cash_text = _cash_statement_page(sources, bound.report)
    label = "经营活动产生的现金流量净额"
    current = cash_text.index(label)
    amount_end = cash_text.index("200", current) + len("200")
    peer = cash_text.index("同业" + label)
    peer_end = cash_text.index("200", peer) + len("200")
    cash_lines = []
    for start, end in (
        (current, amount_end), (cash_text.index("合并现金流量表"), amount_end),
        (peer, peer_end), (amount_end - 1, peer_end),
    ):
        cash_anchor = FinancialPageAnchor(
            page_id=cash_page.page_id, page_number=cash_page.page_number,
            text_sha256=cash_page.text_sha256, start=start, end=end, quote=cash_text[start:end],
        )
        cash_line = {
            **proposed_line, "statement_type": "CASH_FLOW_STATEMENT",
            "field_code": "NET_CASH_OPERATING", "original_label": label,
            "numeric_text": "200", "evidence": cash_anchor,
        }
        cash_lines.append(cash_line)
    candidate = FinancialPresentationProposal.model_validate({**base, "lines": cash_lines})
    checked = engine.review(candidate)
    assert checked.status is PresentationReviewStatus.REJECTED
    assert [line.status for line in checked.line_reviews] == (
        [PresentationReviewStatus.EVIDENCE_BOUND] * 2 + [PresentationReviewStatus.REJECTED] * 2
    )
    assert all(
        line.reason_codes == ["OFFICIAL_ROW_ANCHOR_MISMATCH"] for line in checked.line_reviews[2:]
    )

    # A plausible numerical substring in the same real row is not the actual cell.
    line_false = engine.review(FinancialPresentationProposal.model_validate({
        **base, "lines": [{**proposed_line, "numeric_text": "0"}],
    }))
    assert line_false.status is PresentationReviewStatus.REJECTED
    assert "OFFICIAL_VALUE_OR_UNIT_MISMATCH" in line_false.line_reviews[0].reason_codes
    wrong_unit = engine.review(FinancialPresentationProposal.model_validate({
        **base, "lines": [{**proposed_line, "unit": "CNY"}],
    }))
    assert wrong_unit.status is PresentationReviewStatus.REJECTED

    # A quote on an unrelated page cannot be laundered by a syntactically valid JSON.
    wrong_quote = anchor.model_copy(update={"quote": "伪并资产负债表"})
    wrong = FinancialPresentationProposal.model_validate({
        **base, "scope_evidence": [wrong_quote.model_dump(mode="json")]
    })
    denied = engine.review(wrong)
    assert denied.status is PresentationReviewStatus.REJECTED
    assert "ANCHOR_QUOTE_OR_OFFSET_MISMATCH" in denied.reason_codes

    # Matching page text proves its existence, NOT whether the company adopted a new standard.
    claimed = FinancialPresentationProposal.model_validate({
        **base, "framework": "PRC_ASBE",
        "standard_version_candidate": "CAS30-2026",
        "adoption": "CONFIRMED",
        "adoption_evidence": [anchor.model_dump(mode="json")],
    })
    unresolved = engine.review(claimed)
    assert unresolved.status is PresentationReviewStatus.INCONCLUSIVE
    assert "ADOPTION_SEMANTICS_REQUIRE_INDEPENDENT_REVIEW" in unresolved.reason_codes

    mismatched_release = FinancialPresentationProposal.model_validate({
        **base, "release_id": "f" * 64,
    })
    assert engine.review(mismatched_release).status is PresentationReviewStatus.REJECTED

    # PIT must not peek at a later certified source release.
    assert bound.verified is not None
    old_asof = bound.verified.manifest.available_to_system_at - timedelta(microseconds=1)
    from pytest import raises

    pending_adoption = FinancialPresentationProposal.model_validate({
        **claimed.model_dump(mode="json"), "standard_version_candidate": "CAS30-2014",
        "adoption_effective_date": "2014-07-01", "industry_profile_candidate": "BANK",
        "industry_evidence": [anchor], "declared_currency": "CNY", "currency_evidence": [anchor],
        "visual_candidates": [visual],
    })
    with raises(ValueError, match="unresolved source, mapping or adoption"):
        engine.admit_standard(
            pending_adoption, independently_reviewed_by="independent-accountant", approve=True,
            independent_review_note="Recorded independent review fixture for visual conflicts.",
        )
    with monkeypatch.context() as blocked_source:
        def fail_if_read(*args, **kwargs):
            raise AssertionError("over-budget visual selection reached the official source")

        blocked_source.setattr(engine.sources, "read_certified_release", fail_if_read)
        for invalid_pages in ([1, 2, 3], [1, 1], [0]):
            with raises(ValueError, match="one or two distinct"):
                engine.context("000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=as_of,
                               image_pages=invalid_pages)
    pictures = engine.context(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=as_of,
        image_pages=[1, 2], max_pages=1,
    )
    assert len(pictures["page_excerpts"]) == 1 and len(pictures["page_images"]) == 2
    with raises(ValueError, match="no verifiable official"):
        engine.context("000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=old_asof)

    # Two different parser texts for the *same official PDF page* may not be
    # silently ordered by parser version or accepted as proof of any financial fact.
    altered_text = text + "\\nADVERSARIAL_REPARSE_ROW\\n"
    altered_bytes = altered_text.encode("utf-8")
    altered = sources.objects.put_bytes(altered_bytes)
    duplicate = page.model_copy(update={
        "page_id": f"synthetic-conflict:{page.page_id}",
        "parser_version": "wp78-conflicting-parser-v99",
        "text_object_sha256": altered.sha256,
        "text_sha256": sha256_bytes(altered_bytes),
        "text_char_count": len(altered_text),
    })
    DocumentPageRepository(sources.state).register_page(duplicate)
    with raises(ValueError, match="conflicting parser versions"):
        engine.context("000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=as_of)


def test_financial_values_compare_only_within_their_dimension() -> None:
    units = FinancialUnit
    for sign in (Decimal(1), Decimal(-1)):
        assert values_equivalent(sign, units.SHARES, sign, units.SHARES)
        assert not values_equivalent(sign, units.SHARES, sign, units.CNY)
        assert not values_equivalent(sign, units.CNY, sign, units.SHARES)
        assert not values_equivalent(sign, units.PERCENT, sign, units.RATIO)
        assert values_equivalent(sign, units.PERCENT, sign, units.PERCENT)
        assert values_equivalent(sign * 10000, units.CNY, sign, units.TEN_THOUSAND_CNY)
        assert values_equivalent(
            sign * 10000, units.TEN_THOUSAND_CNY, sign, units.HUNDRED_MILLION_CNY,
        )


def test_semantic_context_explicit_source_pages_stay_bounded(tmp_path, monkeypatch) -> None:
    sources = _service(tmp_path)
    _capture_existing_annual(sources)
    for provider in sources.providers.values():
        monkeypatch.setattr(
            provider, "fetch",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("offline")),
        )
    sources.sync(
        "000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL,
        live=True, allow_network=False,
    )
    service = FinancialPresentationService(sources)
    as_of = datetime.now(UTC) + timedelta(seconds=5)
    context = service.context(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=as_of, page_numbers=[1], max_pages=2,
    )
    assert [page["page_number"] for page in context["page_excerpts"]] == [1]
    from pytest import raises

    with raises(ValueError, match="outside official source"):
        service.context(
            "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
            as_of=as_of, page_numbers=[999999], max_pages=2,
        )



def test_shadow_capture_selects_latest_visible_registered_version(tmp_path) -> None:
    import pytest

    sources = _service(tmp_path)
    original = _capture_existing_annual(sources)
    corrected = _capture_existing_annual(
        sources, extra_cash_rows="更正金额 200", version_suffix="-corrected",
        observed=original.observed_at + timedelta(hours=2),
    )
    engine = FinancialPresentationService(sources)

    def context(at):
        return engine.context(
            "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=at,
            market=Market.XSHE, allow_uncertified_capture=True,
        )

    with pytest.raises(ValueError, match="no verified offline official document capture"):
        context(original.observed_at - timedelta(microseconds=1))
    # The correction is already published, but its capture is not system-visible yet.
    historical = context(corrected.observed_at - timedelta(microseconds=1))
    latest = context(corrected.observed_at)
    assert historical["official_snapshot_id"] == original.snapshot_id
    assert latest["official_snapshot_id"] == corrected.snapshot_id
    assert historical["official_source_hash"] != latest["official_source_hash"]
    assert historical["release_id"] is latest["release_id"] is None
    assert not latest["financial_facts_certified"]
    assert sources.objects.verify(original.object_sha256)


def test_same_publication_time_needs_a_unique_official_revision(tmp_path) -> None:
    import pytest

    # Both A/Z identity orders must select the explicitly revised report, even when
    # the underlying original is fetched later. Without the marker, surface the conflict.
    for folder, revised_id, original_id, title in (
        ("forward", "-A", "-Z", "（更正后）"), ("reverse", "-Z", "-A", "（修订）"),
        ("unresolved", "-A", "-Z", ""),
    ):
        directory = tmp_path / folder
        directory.mkdir()
        sources = _service(directory)
        observed = datetime.now(UTC)
        published = observed - timedelta(hours=2)
        revised = _capture_existing_annual(
            sources, extra_cash_rows="更正金额 200", observed=observed, published=published,
            version_suffix=revised_id, title_suffix=title,
        )
        old = _capture_existing_annual(
            sources, version_suffix=original_id, published=published,
            observed=observed + timedelta(minutes=1),
        )
        engine = FinancialPresentationService(sources)
        args = ("000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, old.observed_at)
        if not title:
            with pytest.raises(ValueError, match="conflicting official captures"):
                engine._captured_bound(*args)
            continue
        bound = engine._captured_bound(*args)
        assert bound.report.snapshot.snapshot_id == revised.snapshot_id
        assert bound.report.supersedes_document_id == old.document_id


def test_shadow_capture_parses_only_the_selected_pdf(tmp_path, monkeypatch) -> None:
    import pytest

    sources = _service(tmp_path)
    old = _capture_existing_annual(sources, content_override=b"%PDF-1.7\ninvalid original")
    new = _capture_existing_annual(
        sources, version_suffix="-corrected", observed=old.observed_at + timedelta(minutes=1),
    )
    parser = sources.official.parser
    parse = parser.parse
    parsed_ids = []

    def count_parse(document, snapshot, **kwargs):
        parsed_ids.append(snapshot.snapshot_id)
        return parse(document, snapshot, **kwargs)

    monkeypatch.setattr(parser, "parse", count_parse)
    engine = FinancialPresentationService(sources)
    args = ("000001", Market.XSHE, PERIOD_END, FinancialPeriodType.ANNUAL, new.observed_at)
    bound = engine._captured_bound(*args)
    assert bound.report.snapshot.snapshot_id == new.snapshot_id
    assert parsed_ids == [new.snapshot_id]
    assert bound.report.supersedes_document_id == old.document_id

    sources.objects.path_for(new.object_sha256).write_bytes(b"corrupted selected PDF")
    with pytest.raises(ValueError, match="selected official capture PDF integrity"):
        engine._captured_bound(*args)
    assert parsed_ids == [new.snapshot_id]


def test_admitted_official_pdf_before_certification_is_safe_semantic_recovery(
    tmp_path, monkeypatch,
) -> None:
    """A new table layout may break certification; the LLM must still see official text."""
    import pytest
    from pydantic import ValidationError

    sources = _service(tmp_path)
    _capture_existing_annual(sources)
    for provider in sources.providers.values():
        monkeypatch.setattr(
            provider, "fetch",
            lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("offline only")),
        )
    engine = FinancialPresentationService(sources)
    as_of = datetime.now(UTC) + timedelta(seconds=5)
    assert sources.read_certified_release(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=as_of,
    ) is None
    with pytest.raises(ValueError, match="no verifiable official certified"):
        engine.context("000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=as_of)

    context = engine.context(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
        as_of=as_of, market=Market.XSHE, allow_uncertified_capture=True,
    )
    assert context["source_mode"] == "OFFICIAL_CAPTURE_ONLY"
    assert context["release_id"] is None
    assert not context["financial_facts_certified"]
    assert context["available_page_numbers"]
    assert context["formal_financial_authority"] is False
    images = engine.context(
        "000001", PERIOD_END, FinancialPeriodType.ANNUAL, as_of=as_of,
        market=Market.XSHE, allow_uncertified_capture=True, image_pages=[1],
    )["page_images"]
    assert len(images) == 1
    visual_only = FinancialPresentationProposal.model_validate({
        "company_id": "000001", "instrument_id": "XSHE:000001",
        "source_mode": "OFFICIAL_CAPTURE_ONLY",
        "official_document_id": context["official_document_id"],
        "official_source_hash": context["official_source_hash"],
        "official_snapshot_id": context["official_snapshot_id"], "period_end": PERIOD_END,
        "period_type": "ANNUAL", "as_of": as_of, "model_id": "host-llm", "prompt_version": "v1",
        "visual_candidates": [{
            "page_number": 1, "image_sha256": images[0]["image_sha256"],
            "box_px": [1, 1, 10, 10], "original_label": "资产总计", "numeric_text": "999999",
            "statement_type": "BALANCE_SHEET",
        }],
    })
    visual_review = engine.review(visual_only)
    assert visual_review.status is PresentationReviewStatus.INCONCLUSIVE
    assert visual_review.anchored_claim_count == visual_review.checked_line_count == 0
    assert "VISUAL_ROW_REQUIRES_INDEPENDENT_VERIFICATION" in visual_review.reason_codes

    report = engine._captured_bound("000001", Market.XSHE, PERIOD_END,
                                     FinancialPeriodType.ANNUAL, as_of)
    exact = None
    for page in report.report.pages:
        content = sources.objects.get_bytes(page.text_object_sha256).decode("utf-8")
        pos = content.find("合并资产负债表")
        if pos >= 0:
            exact = FinancialPageAnchor(
                page_id=page.page_id, page_number=page.page_number,
                text_sha256=page.text_sha256, start=pos,
                end=pos + len("合并资产负债表"), quote="合并资产负债表",
            )
            break
    assert exact is not None
    proposal = FinancialPresentationProposal(
        company_id="000001", instrument_id="XSHE:000001",
        source_mode=PresentationSourceMode.OFFICIAL_CAPTURE_ONLY, release_id=None,
        official_document_id=context["official_document_id"],
        official_snapshot_id=context["official_snapshot_id"],
        official_source_hash=context["official_source_hash"],
        period_end=PERIOD_END, period_type=FinancialPeriodType.ANNUAL,
        as_of=as_of, model_id="host-llm", prompt_version="capture-shadow-v1",
        statement_scope=FinancialStatementScope.CONSOLIDATED, scope_evidence=[exact],
    )
    review = engine.review(proposal, persist=True)
    assert review.release_id is None
    assert review.status is PresentationReviewStatus.INCONCLUSIVE
    assert "OFFICIAL_CAPTURE_HAS_NO_CERTIFIED_FINANCIAL_FACTS" in review.reason_codes
    preview = engine.rule_preview(proposal)
    assert preview.release_id is None and not preview.formal_financial_authority
    assert "OFFICIAL_CAPTURE_HAS_NO_CERTIFIED_FINANCIAL_FACTS" in preview.unresolved_reasons
    assert {"balance_sheet_identity", "cash_flow_identity"}.issubset(
        preview.core_rule_ids_preserved
    )
    with pytest.raises(ValidationError, match="uncertified capture cannot claim"):
        FinancialPresentationProposal.model_validate({
            **proposal.model_dump(mode="json"), "release_id": "a" * 64,
        })
    with pytest.raises(ValueError):
        engine.context(
            "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
            as_of=as_of, market=Market.XSHG, allow_uncertified_capture=True,
        )
    with pytest.raises(ValueError, match="no verified offline official document capture"):
        engine.context(
            "000001", PERIOD_END, FinancialPeriodType.ANNUAL,
            as_of=report.report.snapshot.available_to_system_at - timedelta(microseconds=1),
            market=Market.XSHE, allow_uncertified_capture=True,
        )
