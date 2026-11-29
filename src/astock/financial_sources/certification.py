"""Fail-closed native-PDF financial-number certification for real issuer reports."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents import DocumentPageRepository, DocumentRepository
from astock.evidence import ClaimEvidenceService, EvidenceRepository
from astock.financial_sources.config import FinancialFieldMapping
from astock.financial_sources.official import OfficialFinancialReport
from astock.schemas import (
    DocumentPage,
    EvidenceGrade,
    FactStatus,
    FinancialDurationSemantics,
    FinancialFact,
    FinancialFieldCode,
    FinancialPeriodType,
    FinancialSourceObservation,
    FinancialStatementScope,
    FinancialStatementType,
    FinancialUnit,
    PageExtractionMethod,
)

_HEADINGS = {
    FinancialStatementType.BALANCE_SHEET: "合并资产负债表",
    FinancialStatementType.INCOME_STATEMENT: "合并利润表",
    FinancialStatementType.CASH_FLOW_STATEMENT: "合并现金流量表",
}
_UNITS = {
    "元": FinancialUnit.CNY,
    "千元": FinancialUnit.THOUSAND_CNY,
    "万元": FinancialUnit.TEN_THOUSAND_CNY,
    "百万元": FinancialUnit.MILLION_CNY,
    "亿元": FinancialUnit.HUNDRED_MILLION_CNY,
}
_UNIT_MULTIPLIERS = {
    FinancialUnit.CNY: Decimal("1"),
    FinancialUnit.THOUSAND_CNY: Decimal("1000"),
    FinancialUnit.TEN_THOUSAND_CNY: Decimal("10000"),
    FinancialUnit.MILLION_CNY: Decimal("1000000"),
    FinancialUnit.HUNDRED_MILLION_CNY: Decimal("100000000"),
}
_TABLE_HEADING_RE = re.compile(
    r"(?m)^[ \t]*(?:\d+\s*[、.．]\s*)?(?P<title>(?:合并|母公司|公司)?"
    r"(?:年\s*初\s*到\s*报\s*告\s*期\s*末)?"
    r"(?:资产负债表|利润表|现金流量表))[ \t]*$"
)
_YTD_HEADING_RE = re.compile(
    r"(?m)^[ \t]*(?:\d+\s*[、.．]\s*)?合并年\s*初\s*到\s*报\s*告\s*期\s*末"
    r"(?:利润表|现金流量表)[ \t]*$"
)
_YTD_COLUMNS_RE = re.compile(r"本\s*期\s*发\s*生\s*额[\s\S]{0,120}?上\s*期\s*发\s*生\s*额")
_CURRENCY_TOKEN_RE = re.compile(r"币种\s*[:：]\s*人民币")
_CURRENCY_DECLARATION_RE = re.compile(r"币种\s*[:：]\s*(?P<currency>[^\s，,；;]+)")
_UNIT_TOKEN_RE = re.compile(r"单位\s*[:：]\s*(百万元|万元|千元|亿元|元)")
_BALANCE_RELATIVE_PERIOD_RE = re.compile(
    r"期\s*末\s*余\s*额[\s\S]{0,120}?期\s*初\s*余\s*额"
)
_CASH_FLOW_SUPPLEMENT_HEADING_RE = re.compile(r"现\s*金\s*流\s*量\s*表\s*补\s*充\s*资\s*料")
_CURRENT_PRIOR_AMOUNT_RE = re.compile(
    r"本\s*期\s*金\s*额[\s\S]{0,120}?上\s*期\s*金\s*额"
)
_NEXT_SUPPLEMENT_SUBSECTION_RE = re.compile(r"(?m)^[ \t]*[（(]\s*2\s*[）)]")
_GENERIC_PERIOD_TOKEN_RE = re.compile(
    r"\d{4}\s*年\s*(?:"
    r"\d{1,2}\s*月\s*\d{1,2}\s*日|"
    r"度|半\s*年\s*度|(?:(?:第|前)\s*)?[一三123]\s*季\s*度|"
    r"1\s*[-－—至]\s*(?:3|6|9|12)\s*月"
    r")"
)
_NUMBER_TOKEN_RE = re.compile(
    r"(?<![\d.])(?:\([0-9][0-9,]*(?:\.[0-9]+)?\)|"
    r"[−-]?[0-9][0-9,]*(?:\.[0-9]+)?)(?![\d.])"
)
_HEADER_SCAN_CHARS = 1800


def _is_rmb_currency_declaration(value: str) -> bool:
    """Accept an adjacent audit-type column, but never a different currency."""
    return re.sub(r"审计类型\s*[:：][^\s，,；;]*$", "", value) == "人民币"


def financial_amount_cny(value: Decimal, unit: FinancialUnit) -> Decimal:
    """Normalize an explicitly monetary unit; share/ratio units are never money."""
    multiplier = _UNIT_MULTIPLIERS.get(unit)
    if multiplier is None or not value.is_finite():
        raise ValueError("financial amount requires a finite CNY-denominated value")
    return value * multiplier


def _unmatched_value_code(mapping: FinancialFieldMapping, match_count: int) -> str:
    if match_count == 0:
        return "OFFICIAL_VALUE_NOT_FOUND"
    return (
        "OPTIONAL_OFFICIAL_VALUE_AMBIGUOUS" if mapping.optional else "OFFICIAL_VALUE_AMBIGUOUS"
    )


class FinancialPdfCertifier:
    def __init__(self, state: StateStore, objects: ObjectStore) -> None:
        self.objects = objects
        self.pages = DocumentPageRepository(state)
        self.evidence = ClaimEvidenceService(
            objects,
            state,
            self.pages,
            DocumentRepository(state),
            EvidenceRepository(state),
        )

    def extract_values(
        self,
        report: OfficialFinancialReport,
        period_end: date,
        period_type: FinancialPeriodType,
        mappings: list[FinancialFieldMapping],
    ) -> tuple[list[tuple[FinancialFieldMapping, Decimal, FinancialUnit]], list[str]]:
        """Extract uniquely identified values from an official report without secondary hints."""

        values: list[tuple[FinancialFieldMapping, Decimal, FinancialUnit]] = []
        reasons: list[str] = []
        for mapping in mappings:
            matches = self._exact_matches(report, mapping, period_end, period_type)
            if not matches and mapping.optional:
                continue
            if len(matches) != 1:
                code = _unmatched_value_code(mapping, len(matches))
                reasons.append(f"{code}:{mapping.field_code.value}")
                continue
            _page_id, _char_start, _char_end, value, unit = matches[0]
            values.append((mapping, value, unit))
        return values, list(dict.fromkeys(reasons))

    def certify(
        self,
        report: OfficialFinancialReport,
        observations: list[FinancialSourceObservation],
        mappings: list[FinancialFieldMapping],
    ) -> tuple[list[FinancialFact], list[str]]:
        if not observations:
            raise ValueError("Financial PDF certification requires at least one period observation")
        facts: list[FinancialFact] = []
        reasons: list[str] = []
        observed: dict[
            tuple[FinancialStatementType, FinancialFieldCode], FinancialSourceObservation
        ] = {}
        basis = observations[0]
        allow_official_only_recovery = any(
            item.provider_id != "official-financial-document" for item in observations
        )
        for item in observations:
            if item.statement_scope is not FinancialStatementScope.CONSOLIDATED:
                raise ValueError("Financial PDF certification requires CONSOLIDATED hints")
            if (
                item.company_id != basis.company_id
                or item.period_end != basis.period_end
                or item.period_type is not basis.period_type
            ):
                raise ValueError(
                    "Financial PDF certification observations must share one company period"
                )
            if item.reported_value is not None:
                observed.setdefault((item.statement_type, item.field_code), item)
        for mapping in mappings:
            key = (mapping.statement_type, mapping.field_code)
            hint = observed.get(key)
            if hint is None and not allow_official_only_recovery and not mapping.optional:
                reasons.append(f"SECONDARY_FIELD_MISSING:{mapping.field_code.value}")
                continue
            matches = self._exact_matches(report, mapping, basis.period_end, basis.period_type)
            if not matches and mapping.optional:
                continue
            if len(matches) != 1:
                if hint is None and not mapping.optional:
                    reasons.append(f"SECONDARY_FIELD_MISSING:{mapping.field_code.value}")
                code = _unmatched_value_code(mapping, len(matches))
                reasons.append(f"{code}:{mapping.field_code.value}")
                continue
            page_id, char_start, char_end, value, unit = matches[0]
            if hint is not None:
                hint_value = hint.reported_value
                if hint_value is None:
                    raise ValueError("financial certification hint unexpectedly lost its value")
                if not values_equivalent(hint_value, hint.unit, value, unit):
                    reasons.append(f"SECONDARY_VALUE_CONFLICT:{mapping.field_code.value}")
                period_start = hint.period_start
                duration_semantics = hint.duration_semantics
            else:
                reasons.append(f"OFFICIAL_ONLY_FIELD_RECOVERY:{mapping.field_code.value}")
                period_start, duration_semantics = _official_period_semantics(
                    mapping.statement_type,
                    basis.period_end,
                    basis.period_type,
                )
            evidence = self.evidence.create_page_evidence(
                page_id=page_id,
                char_start=char_start,
                char_end=char_end,
                evidence_grade=EvidenceGrade.PRIMARY_OFFICIAL,
                fact_status=FactStatus.DIRECT,
                entity_ids=[basis.company_id, f"company:{basis.company_id}"],
                valid_from=report.document.published_at,
            )
            identity = {
                "company_id": basis.company_id,
                "period_start": period_start,
                "period_end": basis.period_end,
                "period_type": basis.period_type,
                "duration_semantics": duration_semantics,
                "statement_type": mapping.statement_type,
                "field_code": mapping.field_code,
                "reported_value": value,
                "unit": unit,
                "source_snapshot_id": report.snapshot.snapshot_id,
                "evidence_id": evidence.evidence_id,
            }
            facts.append(
                FinancialFact(
                    created_at=report.snapshot.available_to_system_at,
                    fact_id=f"financial-fact:{content_hash(identity)}",
                    company_id=basis.company_id,
                    period_start=period_start,
                    period_end=basis.period_end,
                    period_type=basis.period_type,
                    duration_semantics=duration_semantics,
                    statement_type=mapping.statement_type,
                    field_code=mapping.field_code,
                    reported_value=value,
                    unit=unit,
                    source_snapshot_id=report.snapshot.snapshot_id,
                    evidence_ids=[evidence.evidence_id],
                )
            )
        return facts, list(dict.fromkeys(reasons))

    def _exact_matches(
        self,
        report: OfficialFinancialReport,
        mapping: FinancialFieldMapping,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        row_only: bool = False,
    ) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
        """Match canonical rows; certification keeps the statement header in its evidence."""
        statement = _statement_segments(
            report,
            self.objects,
            _HEADINGS[mapping.statement_type],
        )
        if statement is None:
            return []
        segments, heading_page_id, heading_start = statement
        # Some exchange PDFs split a consolidated heading and its unit across pages.
        # Stay inside the same bounded statement segment, never an adjacent table.
        header_parts: list[str] = []
        for _page_id, text, start, end in segments:
            header_parts.append(text[start:end])
            if _UNIT_TOKEN_RE.search("\n".join(header_parts)):
                break
        header_text = "\n".join(header_parts)[:_HEADER_SCAN_CHARS]
        header = _statement_header_identity(
            header_text,
            period_end,
            period_type,
            mapping.statement_type,
        )
        if header is None:
            return []
        if mapping.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID and not (
            _cash_dividend_header_is_explicit(header_text, period_end, period_type)
        ):
            return []
        statement_unit, period_column_count = header
        field_unit = (
            FinancialUnit.SHARES
            if mapping.unit is FinancialUnit.SHARES
            else statement_unit
        )
        label_re = _field_label_pattern(mapping)
        matches: list[tuple[str, int, int, Decimal, FinancialUnit]] = []
        for page_id, text, segment_start, segment_end in segments:
            segment_text = text[segment_start:segment_end]
            rows = (
                _cash_dividend_rows(segment_text, mapping.official_label, period_column_count)
                if mapping.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID
                else _logical_row_values(segment_text, label_re, period_column_count)
            )
            for row_start, row_end, value in rows:
                absolute_start = segment_start + row_start
                absolute_end = segment_start + row_end
                evidence_start = absolute_start
                if not row_only and page_id == heading_page_id:
                    evidence_start = min(heading_start, absolute_start)
                matches.append(
                    (
                        page_id,
                        evidence_start,
                        absolute_end,
                        value,
                        field_unit,
                    )
                )
        if not matches and mapping.field_code is FinancialFieldCode.NET_PROFIT_CASH_FLOW:
            return _cash_flow_supplement_matches(
                report,
                self.objects,
                mapping,
                period_end,
                period_type,
                row_only=row_only,
            )
        return matches


def _cash_flow_supplement_matches(
    report: OfficialFinancialReport,
    objects: ObjectStore,
    mapping: FinancialFieldMapping,
    period_end: date,
    period_type: FinancialPeriodType,
    *,
    row_only: bool,
) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
    del period_end, period_type
    deduplicated: dict[
        tuple[str, int, int, Decimal, FinancialUnit],
        tuple[str, int, int, Decimal, FinancialUnit],
    ] = {}
    for page in sorted(report.pages, key=lambda item: item.page_number):
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            continue
        text = objects.get_bytes(page.text_object_sha256).decode("utf-8")
        for heading in _CASH_FLOW_SUPPLEMENT_HEADING_RE.finditer(text):
            tail = text[heading.start() :]
            next_subsection = _NEXT_SUPPLEMENT_SUBSECTION_RE.search(tail)
            segment_end = (
                heading.start() + next_subsection.start()
                if next_subsection is not None
                else len(text)
            )
            segment_text = text[heading.start() : segment_end]
            currency_declarations = list(_CURRENCY_DECLARATION_RE.finditer(segment_text))
            units = list(_UNIT_TOKEN_RE.finditer(segment_text))
            if len(units) != 1:
                continue
            if currency_declarations and (
                len(currency_declarations) != 1
                or not _is_rmb_currency_declaration(currency_declarations[0].group("currency"))
            ):
                continue
            if _CURRENT_PRIOR_AMOUNT_RE.search(segment_text[:_HEADER_SCAN_CHARS]) is None:
                continue
            unit = _UNITS[units[0].group(1)]
            for row_start, row_end, value in _logical_row_values(
                segment_text,
                _field_label_pattern(mapping),
                2,
            ):
                absolute_start = heading.start() + row_start
                absolute_end = heading.start() + row_end
                key = (page.page_id, absolute_start, absolute_end, value, unit)
                existing = deduplicated.get(key)
                candidate = key if row_only else (
                    page.page_id, heading.start(), absolute_end, value, unit,
                )
                if existing is None or candidate[1] < existing[1]:
                    deduplicated[key] = candidate
    return list(deduplicated.values())


def _statement_segments(
    report: OfficialFinancialReport,
    objects: ObjectStore,
    heading: str,
) -> tuple[list[tuple[str, str, int, int]], str, int] | None:
    pages = sorted(report.pages, key=lambda item: item.page_number)
    native: list[tuple[DocumentPage, str, list[re.Match[str]]]] = []
    targets: list[tuple[int, re.Match[str]]] = []
    for page in pages:
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            continue
        text = objects.get_bytes(page.text_object_sha256).decode("utf-8")
        headings = list(_TABLE_HEADING_RE.finditer(text))
        native.append((page, text, headings))
        for match in headings:
            normalized = re.sub(
                r"年\s*初\s*到\s*报\s*告\s*期\s*末", "", match.group("title")
            )
            if normalized == heading:
                targets.append((len(native) - 1, match))
    if len(targets) != 1:
        return None
    start_index, target = targets[0]
    segments: list[tuple[str, str, int, int]] = []
    heading_page = native[start_index][0]
    for index in range(start_index, len(native)):
        page, text, headings = native[index]
        if index == start_index:
            segment_start = target.start()
            later = [match.start() for match in headings if match.start() > target.start()]
            segment_end = min(later) if later else len(text)
            segments.append((page.page_id, text, segment_start, segment_end))
            if later:
                break
            continue
        if headings:
            segments.append((page.page_id, text, 0, headings[0].start()))
            break
        segments.append((page.page_id, text, 0, len(text)))
    return segments, heading_page.page_id, target.start()


def _statement_header_identity(
    header_text: str,
    period_end: date,
    period_type: FinancialPeriodType,
    statement_type: FinancialStatementType,
) -> tuple[FinancialUnit, int] | None:
    currency = list(_CURRENCY_TOKEN_RE.finditer(header_text))
    currency_declarations = list(_CURRENCY_DECLARATION_RE.finditer(header_text))
    units = list(_UNIT_TOKEN_RE.finditer(header_text))
    if len(units) != 1 or len(currency) > 1:
        return None
    if currency_declarations and (
        len(currency_declarations) != 1
        or not _is_rmb_currency_declaration(currency_declarations[0].group("currency"))
    ):
        return None
    period_patterns = _target_period_patterns(period_end, period_type, statement_type)
    target_matches: list[re.Match[str]] = []
    for pattern in period_patterns:
        found = list(pattern.finditer(header_text))
        if found:
            target_matches = found
            break
    if not target_matches:
        if (
            statement_type is not FinancialStatementType.BALANCE_SHEET
            and period_type is FinancialPeriodType.QUARTERLY
            and _YTD_HEADING_RE.search(header_text[:200])
            and _YTD_COLUMNS_RE.search(header_text)
        ):
            # The exact official Q3 report supplies year/quarter; its consolidated
            # cumulative table identifies current/prior YTD columns explicitly.
            return _UNITS[units[0].group(1)], 2
        if statement_type is not FinancialStatementType.BALANCE_SHEET:
            return None
        if _GENERIC_PERIOD_TOKEN_RE.search(header_text) is not None:
            return None
        if _BALANCE_RELATIVE_PERIOD_RE.search(header_text) is None:
            return None
        return _UNITS[units[0].group(1)], 2
    period_column_count = (
        2 if statement_type is FinancialStatementType.BALANCE_SHEET
        and _BALANCE_RELATIVE_PERIOD_RE.search(header_text) else 1
    )
    for target in target_matches:
        line_start = header_text.rfind("\n", 0, target.start()) + 1
        line_end = header_text.find("\n", target.end())
        if line_end < 0:
            line_end = len(header_text)
        line = header_text[line_start:line_end]
        period_column_count = max(
            period_column_count,
            len(_GENERIC_PERIOD_TOKEN_RE.findall(line)),
        )
    # Across a page break the explicit target-period title can be on page N,
    # with current/prior column labels starting on page N+1.
    column_header_lines = header_text.splitlines()[:16]
    period_column_count = max(
        period_column_count,
        max((len(_GENERIC_PERIOD_TOKEN_RE.findall(line))
             for line in column_header_lines), default=1),
    )
    return _UNITS[units[0].group(1)], period_column_count


def _official_period_semantics(
    statement_type: FinancialStatementType,
    period_end: date,
    period_type: FinancialPeriodType,
) -> tuple[date | None, FinancialDurationSemantics]:
    if statement_type is FinancialStatementType.BALANCE_SHEET:
        return None, FinancialDurationSemantics.INSTANT
    semantics = (
        FinancialDurationSemantics.REPORTED_PERIOD
        if period_type is FinancialPeriodType.ANNUAL
        else FinancialDurationSemantics.YEAR_TO_DATE
    )
    return date(period_end.year, 1, 1), semantics


def _target_period_patterns(
    period_end: date,
    period_type: FinancialPeriodType,
    statement_type: FinancialStatementType,
) -> list[re.Pattern[str]]:
    year = period_end.year
    if statement_type is FinancialStatementType.BALANCE_SHEET:
        return [
            re.compile(
                rf"{year}\s*年\s*0?{period_end.month}\s*月\s*0?{period_end.day}\s*日"
            )
        ]
    if period_type is FinancialPeriodType.ANNUAL:
        return [re.compile(rf"{year}\s*年\s*度")]
    if period_type is FinancialPeriodType.SEMIANNUAL:
        return [
            re.compile(rf"{year}\s*年\s*半\s*年\s*度"),
            re.compile(rf"{year}\s*年\s*1\s*[-－—至]\s*6\s*月"),
        ]
    quarter = "1" if period_end.month == 3 else "3"
    chinese = "一" if period_end.month == 3 else "三"
    return [
        re.compile(rf"{year}\s*年\s*(?:第\s*)?{chinese}\s*季\s*度"),
        re.compile(rf"{year}\s*年\s*第?{quarter}\s*季\s*度"),
        re.compile(rf"{year}\s*年\s*1\s*[-－—至]\s*{period_end.month}\s*月"),
    ]


def _label_pattern(label: str) -> re.Pattern[str]:
    escaped = r"\s*".join(re.escape(character) for character in label)
    return re.compile(rf"(?<![\u4e00-\u9fff]){escaped}(?![\u4e00-\u9fff])")


def _field_label_pattern(mapping: FinancialFieldMapping) -> re.Pattern[str]:
    if mapping.field_code is FinancialFieldCode.TOTAL_EQUITY:
        canonical = re.compile(
            r"(?<![\u4e00-\u9fff])"
            r"所\s*有\s*者\s*权\s*益"
            r"(?:\s*[（(]\s*或\s*股\s*东\s*权"
            r"[\s\d,().（）−\-]*"
            r"益\s*[）)])?"
            r"\s*合\s*计"
            r"(?![\u4e00-\u9fff])"
        )
    else:
        interleaved_cash_flow_fields = {
            FinancialFieldCode.NET_CASH_OPERATING,
            FinancialFieldCode.NET_CASH_INVESTING,
            FinancialFieldCode.NET_CASH_FINANCING,
            FinancialFieldCode.EXCHANGE_EFFECT,
            FinancialFieldCode.CASH_BEGINNING,
            FinancialFieldCode.CASH_ENDING,
        }
        if mapping.field_code in interleaved_cash_flow_fields:
            label_re = r"[\s\d,().（）−\-]*".join(
                re.escape(character) for character in mapping.official_label
            )
            canonical = re.compile(
                rf"(?<![\u4e00-\u9fff]){label_re}(?![\u4e00-\u9fff])"
            )
        else:
            canonical = _label_pattern(mapping.official_label)
    if not mapping.official_label_aliases:
        return canonical
    # Literal, reviewed aliases only. Multiple matching rows remain ambiguous
    # and are rejected by the existing exact-one-match certification gate.
    patterns = [
        canonical.pattern,
        *(_label_pattern(label).pattern for label in mapping.official_label_aliases),
    ]
    return re.compile("|".join(f"(?:{pattern})" for pattern in patterns))


def _cash_dividend_header_is_explicit(
    header: str, period_end: date, period_type: FinancialPeriodType,
) -> bool:
    if len(_CURRENCY_TOKEN_RE.findall(header)) != 1:
        return False
    patterns = _target_period_patterns(
        period_end, period_type, FinancialStatementType.CASH_FLOW_STATEMENT,
    )
    targets: list[re.Match[str]] = []
    for pattern in patterns:
        targets = list(pattern.finditer(header))
        if targets:
            break
    if not targets:
        return False
    for target in targets:
        start = header.rfind("\n", 0, target.start()) + 1
        end = header.find("\n", target.end())
        line = header[start : end if end >= 0 else len(header)]
        first_period = _GENERIC_PERIOD_TOKEN_RE.search(line)
        if first_period is None or first_period.start() != target.start() - start:
            return False
    return True


def _cash_dividend_rows(
    text: str, label: str, period_column_count: int,
) -> list[tuple[int, int, Decimal]]:
    """Require a complete pure cash-paid row; never borrow a following row's numbers."""
    label_text = r"[ \t]*".join(re.escape(character) for character in label)
    row_re = re.compile(
        rf"^[ \t]*{label_text}[ \t]+(?P<amounts>[0-9,().−\- \t]+)[ \t]*$"
    )
    matches = []
    for line in re.finditer(r"(?m)^.*$", text):
        matched = row_re.fullmatch(line.group())
        if matched is None:
            continue
        values = [_parse_decimal(token) for token in _NUMBER_TOKEN_RE.findall(
            matched["amounts"]
        )]
        if len(values) != period_column_count or any(value is None for value in values):
            continue
        current = values[0]
        if current is not None and current >= 0:
            matches.append((line.start(), line.end(), current))
    return matches


def _logical_row_values(
    segment_text: str,
    label_re: re.Pattern[str],
    period_column_count: int,
) -> list[tuple[int, int, Decimal]]:
    lines = list(re.finditer(r"(?m)^.*(?:\n|$)", segment_text))
    result: list[tuple[int, int, Decimal]] = []
    for start_index, first_line in enumerate(lines):
        first_line_end = first_line.end()
        for size in (1, 2, 3):
            end_index = start_index + size - 1
            if end_index >= len(lines):
                break
            row_start = first_line.start()
            row_end = lines[end_index].end()
            window = segment_text[row_start:row_end]
            label_match = label_re.search(window)
            if label_match is None:
                continue
            first_relative_end = first_line_end - row_start
            if label_match.start() >= first_relative_end:
                continue
            numeric = [
                parsed
                for token in _NUMBER_TOKEN_RE.findall(window)
                if (parsed := _parse_decimal(token)) is not None
            ]
            if len(numeric) < period_column_count:
                continue
            result.append((row_start, row_end, numeric[-period_column_count]))
            break
    return result


def values_equivalent(
    left: Decimal,
    left_unit: FinancialUnit,
    right: Decimal,
    right_unit: FinancialUnit,
) -> bool:
    left_multiplier = _UNIT_MULTIPLIERS.get(left_unit)
    right_multiplier = _UNIT_MULTIPLIERS.get(right_unit)
    if left_multiplier is None or right_multiplier is None:
        return left == right and left_unit is right_unit
    return left * left_multiplier == right * right_multiplier


def _parse_decimal(value: str) -> Decimal | None:
    normalized = (
        value.replace(",", "")
        .replace(" ", "")
        .replace("−", "-")
        .replace("—", "-")
    )
    if normalized in {"", "-", "--", "不适用"}:
        return None
    if normalized.startswith("(") and normalized.endswith(")"):
        normalized = f"-{normalized[1:-1]}"
    try:
        result = Decimal(normalized)
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


__all__ = ["FinancialPdfCertifier"]
