"""Fail-closed native-PDF financial-number certification for real issuer reports."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

import fitz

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
_STATEMENT_NUMBER_PREFIX = (
    r"(?:(?:\d+\s*[、.．]|[（(]\s*[一二三四五六七八九十百零〇\d]+\s*[）)])\s*)?"
)
_TABLE_HEADING_RE = re.compile(
    rf"(?m)^[ \t]*{_STATEMENT_NUMBER_PREFIX}(?P<title>(?:合并及公司|合并|母公司|公司)?"
    r"(?:年\s*初\s*到\s*报\s*告\s*期\s*末)?"
    r"(?:资产负债表|利润表|现金流量表))[ \t]*$"
)
_YTD_HEADING_RE = re.compile(
    rf"(?m)^[ \t]*{_STATEMENT_NUMBER_PREFIX}合并年\s*初\s*到\s*报\s*告\s*期\s*末"
    r"(?:利润表|现金流量表)[ \t]*$"
)
_YTD_COLUMNS_RE = re.compile(r"本\s*期\s*发\s*生\s*额[\s\S]{0,120}?上\s*期\s*发\s*生\s*额")
_CURRENCY_TOKEN_RE = re.compile(r"币种\s*[:：]\s*人民币")
_CURRENCY_DECLARATION_RE = re.compile(r"币种\s*[:：]\s*(?P<currency>[^\s，,；;]+)")
_UNIT_TOKEN_RE = re.compile(r"单位\s*[:：]\s*(?:人民币\s*)?(百万元|万元|千元|亿元|元)")
_BALANCE_RELATIVE_PERIOD_RE = re.compile(
    r"期\s*末\s*余\s*额[\s\S]{0,120}?期\s*初\s*余\s*额"
)
_CASH_FLOW_SUPPLEMENT_HEADING_RE = re.compile(r"现\s*金\s*流\s*量\s*表\s*补\s*充\s*资\s*料")
_CURRENT_PRIOR_AMOUNT_RE = re.compile(
    r"本\s*期\s*金\s*额[\s\S]{0,120}?上\s*期\s*金\s*额"
)
_NEXT_SUPPLEMENT_SUBSECTION_RE = re.compile(r"(?m)^[ \t]*[（(]\s*2\s*[）)]")
_RECONCILIATION_START_RE = re.compile(
    r"1\s*[．.、]\s*将\s*净\s*利\s*润\s*调\s*节\s*为\s*"
    r"经\s*营\s*活\s*动\s*现\s*金\s*流\s*量\s*[:：]"
    r"\s*(?:\d+\s*/\s*\d+\s*)?$"
)
_PAGE_COUNTER_RE = re.compile(r"\s*\d+\s*/\s*\d+\s*")
_GENERIC_PERIOD_TOKEN_RE = re.compile(
    r"\d{4}\s*年\s*(?:"
    r"\d{1,2}\s*月\s*\d{1,2}\s*日|"
    r"度|半\s*年\s*度|(?:(?:第|前)\s*)?[一三123]\s*季\s*度|"
    r"(?:1[0-2]|[1-9])\s*[-－—至]\s*(?:1[0-2]|[1-9])\s*月"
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


class _NativeReportView:
    """Verified text and statement locations scoped to one extraction/verification call."""

    def __init__(self, report: OfficialFinancialReport, objects: ObjectStore) -> None:
        self.report = report
        self.objects = objects
        self._texts: dict[str, str] = {}
        self._normalized: dict[str, str] = {}
        self._segments: dict[
            str, tuple[list[tuple[str, str, int, int]], str, int] | None
        ] = {}

    def text(self, page: DocumentPage, *, normalized: bool = False) -> str:
        key = page.text_object_sha256
        if key not in self._texts:
            self._texts[key] = self.objects.get_bytes(key).decode("utf-8")
        if not normalized:
            return self._texts[key]
        if key not in self._normalized:
            self._normalized[key] = self._texts[key].translate(_FINANCIAL_GLYPHS)
        return self._normalized[key]

    def statement_segments(
        self, heading: str,
    ) -> tuple[list[tuple[str, str, int, int]], str, int] | None:
        if heading not in self._segments:
            self._segments[heading] = _statement_segments(self, heading)
        return self._segments[heading]


class FinancialPdfCertifier:
    def __init__(self, state: StateStore, objects: ObjectStore) -> None:
        self.objects = objects.bind_state(state)
        self._sparse_cells: dict[tuple[str, int], list[list[str | None]]] = {}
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
        view = _NativeReportView(report, self.objects)
        for mapping in mappings:
            matches = self._match_view(view, mapping, period_end, period_type)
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
        view = _NativeReportView(report, self.objects)
        for mapping in mappings:
            key = (mapping.statement_type, mapping.field_code)
            hint = observed.get(key)
            if hint is None and not allow_official_only_recovery and not mapping.optional:
                reasons.append(f"SECONDARY_FIELD_MISSING:{mapping.field_code.value}")
                continue
            matches = self._match_view(view, mapping, basis.period_end, basis.period_type)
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

    def _cash_flow_cells(
        self, report: OfficialFinancialReport, page_number: int,
    ) -> list[list[str | None]]:
        """Preserve empty comparative cells when the text layer omits them."""
        key = (report.snapshot.object_sha256, page_number)
        if key not in self._sparse_cells:
            with fitz.open(stream=self.objects.get_bytes(key[0]), filetype="pdf") as document:
                page = document[page_number - 1]
                tables = page.find_tables()
                self._sparse_cells[key] = (
                    [row for table in tables.tables for row in table.extract()]
                    if tables is not None else []
                )
        return self._sparse_cells[key]

    def _exact_matches(
        self,
        report: OfficialFinancialReport,
        mapping: FinancialFieldMapping,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        row_only: bool = False,
    ) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
        """Resolve one field independently (also used by presentation validation)."""
        return self._match_view(
            _NativeReportView(report, self.objects), mapping, period_end, period_type,
            row_only=row_only,
        )

    def _match_view(
        self, view: _NativeReportView, mapping: FinancialFieldMapping,
        period_end: date, period_type: FinancialPeriodType, *, row_only: bool = False,
    ) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
        """Resolve a statement row first, then the existing official-note evidence path."""
        matches = self._statement_exact_matches(
            view, mapping, period_end, period_type, row_only=row_only,
        )
        if matches:
            return matches
        if mapping.field_code is FinancialFieldCode.SHARES_OUTSTANDING:
            return _period_end_share_matches(view, period_end)
        return []

    def _statement_exact_matches(
        self,
        view: _NativeReportView,
        mapping: FinancialFieldMapping,
        period_end: date,
        period_type: FinancialPeriodType,
        *,
        row_only: bool,
    ) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
        """Match canonical rows; certification keeps the statement header in its evidence."""
        report = view.report
        statement = view.statement_segments(_HEADINGS[mapping.statement_type])
        if statement is None:
            matches = _mixed_scope_matches(
                view, mapping, period_end, period_type, row_only=row_only,
            )
            if not matches and mapping.field_code is FinancialFieldCode.NET_PROFIT_CASH_FLOW:
                return _cash_flow_supplement_matches(
                    view, mapping, period_end, period_type,
                    row_only=row_only, allow_relative_period=False,
                )
            return matches
        segments, heading_page_id, heading_start = statement
        # Some exchange PDFs split a consolidated heading and its unit across pages.
        # Stay inside the same bounded statement segment, never an adjacent table.
        header_parts: list[str] = []
        for _page_id, text, start, end in segments[:2]:
            part = text[start:end]
            if header_parts:
                part = part[:500]
                # A repeated issuer/report masthead is not a statement date column.
                part = re.sub(
                    r"(?m)^[^\n]{0,100}\d{4}\s*年\s*第[一二三四1234]季度报告[ \t]*$",
                    "", part, count=1,
                )
            header_parts.append(part)
            if _UNIT_TOKEN_RE.search(part) and "项目" in part:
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
        statement_unit, period_column_count, target_column = header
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
                else _logical_row_values(segment_text, label_re, period_column_count, target_column)
            )
            if (
                not rows and period_column_count == 2
                and mapping.statement_type is FinancialStatementType.CASH_FLOW_STATEMENT
                and mapping.field_code is not FinancialFieldCode.CASH_DIVIDENDS_PAID
            ):
                candidates = _logical_row_values(segment_text, label_re, 1)
                if candidates:
                    page = next(item for item in report.pages if item.page_id == page_id)
                    cells = self._cash_flow_cells(report, page.page_number)
                    rows = [
                        row for row in candidates if _current_cell_matches(cells, label_re, row[2])
                    ]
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
                view, mapping, period_end, period_type, row_only=row_only,
            )
        return matches


# Match only equivalent financial glyphs, preserving offsets into immutable PDF text.
_FINANCIAL_GLYPHS = str.maketrans(
    "併資產負債潤現額幣為註應賬帳貨預項東權計營業淨經動籌匯變對價餘減終歸屬總萬億適單響"
    "財務報專續將調節補於發內國數",
    "并资产负债润现额币为注应账账货预项东权计营业净经动筹汇变对价余减终归属总万亿适单响"
    "财务报专续将调节补于发内国数",
)
_MIXED_SCOPE_COLUMN_RE = re.compile(
    r"(\d{4}\s*年\s*(?:\d{1,2}\s*月\s*\d{1,2}\s*日|度))\s*(合并|公司)"
)
_MIXED_SCOPE_UNIT_RE = re.compile(r"金额单位为人民币\s*(百万元|万元|千元|亿元|元)")
_NOTE_PREFIX_RE = re.compile(
    r"^(?:[（(][一二三四五六七八九十]+[）)]\s*\d+(?:[（(]\d+[）)])?\s*、?\s*)+"
)
_ROW_PREFIX_RE = re.compile(
    r"^\s*(?:(?:[一二三四五六七八九十]+|\d+)[、.．]\s*|加\s*[:：]\s*|减\s*[:：]\s*)?"
)


def _mixed_scope_column(
    header: str, period_end: date, statement_type: FinancialStatementType,
) -> tuple[FinancialUnit, int] | None:
    """Bind the consolidated current year column from explicit, complete scope/date labels."""
    units = list(_MIXED_SCOPE_UNIT_RE.finditer(header))
    if len(units) != 1:
        return None
    current = (
        f"{period_end.year}年12月31日"
        if statement_type is FinancialStatementType.BALANCE_SHEET
        else f"{period_end.year}年度"
    )
    prior = current.replace(str(period_end.year), str(period_end.year - 1), 1)
    expected = {(period, scope) for period in (current, prior) for scope in ("合并", "公司")}
    columns = [
        [(re.sub(r"\s+", "", match[1]), match[2]) for match in matches]
        for line in header.splitlines()
        if (matches := list(_MIXED_SCOPE_COLUMN_RE.finditer(line)))
    ]
    if len(columns) != 1 or len(columns[0]) != 4 or set(columns[0]) != expected:
        return None
    return _UNITS[units[0][1]], columns[0].index((current, "合并"))


def _mixed_scope_rows(
    text: str, mapping: FinancialFieldMapping, column: int,
) -> list[tuple[int, int, Decimal]]:
    labels = [mapping.official_label, *mapping.official_label_aliases]
    result: list[tuple[int, int, Decimal]] = []
    for line in re.finditer(r"(?m)^.*$", text):
        prefix = _ROW_PREFIX_RE.match(line.group())
        if prefix is None:
            continue
        row = line.group()[prefix.end():]
        label = next(
            (label for label in labels if re.match(re.escape(label) + r"[ \t]", row)), None,
        )
        if label is None:
            continue
        amounts = _NOTE_PREFIX_RE.sub("", row[len(label):].strip()).split()
        if len(amounts) != 4 or any(
            not _NUMBER_TOKEN_RE.fullmatch(token) and token not in {"–", "—", "-", "不适用"}
            for token in amounts
        ):
            continue
        value = _parse_decimal(amounts[column])
        if value is None:
            continue
        # A signed deduction row explicitly represents expense magnitude.
        if mapping.field_code is FinancialFieldCode.OPERATING_COST and "减" in prefix.group():
            value = abs(value)
        if mapping.field_code is FinancialFieldCode.CASH_DIVIDENDS_PAID and value < 0:
            continue
        result.append((line.start(), line.end(), value))
    return result


def _mixed_scope_matches(
    view: _NativeReportView,
    mapping: FinancialFieldMapping,
    period_end: date,
    period_type: FinancialPeriodType,
    *,
    row_only: bool,
) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
    """Read annual consolidated-and-parent tables with explicit scope per amount column."""
    if (
        period_type is not FinancialPeriodType.ANNUAL
        or (period_end.month, period_end.day) != (12, 31)
    ):
        return []
    if mapping.unit is FinancialUnit.SHARES:
        return []
    heading = _HEADINGS[mapping.statement_type].replace("合并", "合并及公司", 1)
    heading_re = re.compile(rf"(?m)^[ \t]*{heading}[ \t]*$")
    matches: list[tuple[str, int, int, Decimal, FinancialUnit]] = []
    previous_page: int | None = None
    for page in sorted(view.report.pages, key=lambda item: item.page_number):
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            continue
        text = view.text(page, normalized=True)
        headings = list(heading_re.finditer(text))
        if not headings:
            continue
        if len(headings) != 1 or (
            previous_page is not None and page.page_number != previous_page + 1
        ):
            return []
        previous_page = page.page_number
        start = headings[0].start()
        following = _TABLE_HEADING_RE.search(text, headings[0].end())
        end = following.start() if following else len(text)
        segment = text[start:end]
        parsed = _mixed_scope_column(segment[:900], period_end, mapping.statement_type)
        if parsed is None:
            return []
        unit, column = parsed
        for row_start, row_end, value in _mixed_scope_rows(segment, mapping, column):
            matches.append((
                page.page_id, start + row_start if row_only else start,
                start + row_end, value, unit,
            ))
    return matches


def _annual_share_period_is_explicit(view: _NativeReportView, period_end: date) -> bool:
    definition = re.compile(
        r"(?m)^[ \t]*报告期、本报告期、本年度[ \t]+指[ \t]+(?P<period>[^\n]+)$",
    )
    periods = [
        re.sub(r"\s+", "", match["period"])
        for page in view.report.pages
        if page.extraction_method is PageExtractionMethod.NATIVE_TEXT and not page.ocr_applied
        for match in definition.finditer(view.text(page, normalized=True))
    ]
    expected = f"{period_end.year}年1月1日至{period_end.year}年12月31日"
    return periods == [expected]


def _annual_share_structure_matches(
    view: _NativeReportView, period_end: date,
) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
    """Read an explicitly share-denominated closing column tied to the report glossary."""
    if (
        (period_end.month, period_end.day) != (12, 31)
        or not _annual_share_period_is_explicit(view, period_end)
    ):
        return []
    section = re.compile(
        r"(?m)^[ \t]*第[一二三四五六七八九十]+节[ \t]+股份变动及股东情况[ \t]*\n"
        r"\s*一、[ \t]*普通股股本情况[ \t]*\n"
        r"\s*[（(]一[）)][ \t]*普通股股本结构[ \t]*$",
    )
    columns = re.compile(
        r"(?m)^[ \t]*期初[ \t]+期末[ \t]*\n\s*"
        r"股份性质[ \t]+本期变动[ \t]*\n\s*"
        r"数量[ \t]+比例%[ \t]+数量[ \t]+比例%[ \t]*$",
    )
    integer = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
    total_re = re.compile(
        rf"(?m)^[ \t]*总股本[ \t]+(?P<opening>{integer})[ \t]+-[ \t]+"
        rf"(?P<change>-?{integer})[ \t]+(?P<closing>{integer})[ \t]+-[ \t]*$",
    )
    matches = []
    for page in view.report.pages:
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            continue
        text = view.text(page, normalized=True)
        for heading in section.finditer(text):
            end = text.find("股本结构变动情况", heading.end())
            if end < 0:
                continue
            body = text[heading.end():end]
            units = re.findall(r"(?m)^[ \t]*单位[ \t]*[:：][ \t]*([^\n]+)$", body)
            headers = list(columns.finditer(body))
            totals = list(total_re.finditer(body))
            if [unit.strip() for unit in units] != ["股"] or len(headers) != 1 or len(totals) != 1:
                continue
            total = totals[0]
            if headers[0].end() > total.start():
                continue
            opening, change, closing = (
                Decimal(total[key].replace(",", "")) for key in ("opening", "change", "closing")
            )
            if min(opening, closing) <= 0 or opening + change != closing:
                continue
            matches.append((
                page.page_id, heading.start(), heading.end() + total.end(),
                closing, FinancialUnit.SHARES,
            ))
    return matches


def _period_end_share_matches(
    view: _NativeReportView, period_end: date,
) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
    """Use a dated issuer disclosure in shares, not its adjacent monetary share capital.

    Dual-listed issuers can identify the total and reconcile A/H components.
    Annual distribution disclosures can independently state the exact year-end
    total in shares; never derive it from a dividend or share-capital amount.
    """
    period = (
        rf"{period_end.year}\s*年\s*0?{period_end.month}\s*月\s*0?{period_end.day}\s*日"
    )
    integer = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
    pattern = re.compile(
        rf"(?:截至|于)\s*{period}\s*[,，]\s*本公司"
        rf"(?:股本为[\d,.]+\s*元\s*[,，]\s*)?"
        rf"累计发行股本总数为\s*(?P<total>{integer})\s*股\s*[,，]\s*其中\s*[:：]\s*"
        rf"境内上\s*市人民币普通股\s*(?P<a>{integer})\s*股\s*[（(]A股[）)]"
        rf"\s*[,，]\s*以及境外上市外资股\s*(?P<h>{integer})\s*股\s*[（(]H股[）)]"
    )
    distribution_pattern = re.compile(
        rf"(?m)(?:^[ \t]*|[,，]\s*)(?:本公司|公司)?"
        rf"(?P<quote>以\s*(?:本公司|公司)?\s*"
        rf"(?:{period_end.year}\s*年\s*末|{period}\s*的?)\s*总股本\s*"
        rf"(?P<total>{integer})\s*股\s*为基数)\s*[,，]?\s*"
        rf"(?:向全体股东\s*)?每\s*10\s*股派发现金(?:股利|红利|\s*\d+(?:\.\d+)?\s*元)"
    )
    matches: dict[Decimal, tuple[str, int, int, Decimal, FinancialUnit]] = {
        match[3]: match for match in _annual_share_structure_matches(view, period_end)
    }
    for page in view.report.pages:
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            continue
        text = view.text(page, normalized=True)
        for match in pattern.finditer(text):
            total = Decimal(match["total"].replace(",", ""))
            a_shares = Decimal(match["a"].replace(",", ""))
            h_shares = Decimal(match["h"].replace(",", ""))
            if total <= 0 or total != a_shares + h_shares:
                return []
            matches.setdefault(total, (
                page.page_id, match.start(), match.end(), total, FinancialUnit.SHARES,
            ))
        if (period_end.month, period_end.day) == (12, 31):
            for match in distribution_pattern.finditer(text):
                total = Decimal(match["total"].replace(",", ""))
                if total > 0:
                    matches.setdefault(total, (
                        page.page_id, match.start("quote"), match.end("quote"),
                        total, FinancialUnit.SHARES,
                    ))
    # Repeated assertions of the same fact are corroboration; conflicting exact
    # totals remain distinct so the existing unique-value consumer rejects them.
    return list(matches.values())


def _dated_consolidated_reconciliation(
    text: str, period_end: date, period_type: FinancialPeriodType,
) -> list[tuple[int, int, int, Decimal, FinancialUnit]]:
    """Recognize an explicitly consolidated annual reconciliation with year-labelled columns."""
    if period_type is not FinancialPeriodType.ANNUAL:
        return []
    text = text.translate(_FINANCIAL_GLYPHS)
    # Bind the note to a page's own period and currency, not a neighbouring page.
    period = rf"{period_end.year}\s*年\s*12\s*月\s*31\s*日止年度"
    period_match = re.search(period, text[:_HEADER_SCAN_CHARS])
    if period_match is None:
        return []
    units = list(_MIXED_SCOPE_UNIT_RE.finditer(text[:_HEADER_SCAN_CHARS]))
    if len(units) != 1:
        return []
    unit = _UNITS[units[0][1]]
    scope = re.compile(
        r"(?m)^[ \t]*[（(][一二三四五六七八九十]+[）)]\s*"
        r"合并财务报表(?:专案|项目)?附注(?:[（(]续[）)])?[ \t]*$"
    )
    # The first numeric row after the exact reconciliation heading must be net
    # profit; never borrow numbers from a different subsection or a later row.
    reconciliation = re.compile(
        r"(?m)^[ \t]*将净利润调节为经营活动现金流量\s*[:：]?[ \t]*\n"
        r"[ \t\n]*(?P<y1>\d{4})年度[ \t]+(?P<y2>\d{4})年度[ \t]*\n"
        r"[ \t\n]*(?P<row>净利润[ \t]+(?P<cells>[^\n]+))[ \t]*$"
    )
    matches: list[tuple[int, int, int, Decimal, FinancialUnit]] = []
    for match in reconciliation.finditer(text):
        prefix = text[:match.start()]
        scopes = list(scope.finditer(prefix))
        if not scopes:
            continue
        scope_match = scopes[-1]
        if max(period_match.end(), units[0].end()) > scope_match.start():
            continue
        heading = _CASH_FLOW_SUPPLEMENT_HEADING_RE.search(prefix, scope_match.end())
        if heading is None or re.fullmatch(
            r"\s*(?:\d+[、.．]\s*)?", prefix[scope_match.end():heading.start()],
        ) is None:
            continue
        # Restrict the intervening text to the identified note's repeated heading.
        if re.fullmatch(
            r"(?:[ \t\n]|[（(]1[）)]|现金流量表补充资料)*",
            prefix[heading.end():],
        ) is None:
            continue
        years = (int(match["y1"]), int(match["y2"]))
        if set(years) != {period_end.year, period_end.year - 1}:
            continue
        amounts = match["cells"].split()
        if len(amounts) != 2 or not all(_NUMBER_TOKEN_RE.fullmatch(a) for a in amounts):
            continue
        values = [_parse_decimal(a) for a in amounts]
        value = values[years.index(period_end.year)]
        if value is not None and all(v is not None for v in values):
            evidence_start = min(period_match.start(), units[0].start())
            matches.append((evidence_start, match.start("row"), match.end("row"), value, unit))
    return matches


def _consolidated_note_spans(
    view: _NativeReportView,
) -> list[tuple[str, str, int, int]]:
    """Keep note scope inside consecutive native pages and same-level section bounds."""
    section_re = re.compile(
        r"(?m)^[ \t]*[一二三四五六七八九十]+[、.．][ \t]*(?P<title>[^\n]+)$",
    )
    table_component_re = re.compile(
        r"[ \t]*(?:一、账面原值|二、累计折旧|二、累计摊销|"
        r"三、减值准备|四、账面价值|三、股份总数)[ \t]*[:：]?"
        rf"(?:[ \t]+{_NUMBER_TOKEN_RE.pattern})*[ \t]*",
    )
    spans: list[tuple[str, str, int, int]] = []
    active = False
    previous_page: int | None = None
    for page in sorted(view.report.pages, key=lambda item: item.page_number):
        if previous_page is not None and page.page_number != previous_page + 1:
            active = False
        previous_page = page.page_number
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            active = False
            continue
        text = view.text(page, normalized=True)
        start = 0
        for section in section_re.finditer(text):
            # These exact numbered rows are financial table components, not new chapters.
            if table_component_re.fullmatch(section.group()):
                continue
            if active:
                spans.append((page.page_id, text, start, section.start()))
            active = re.sub(r"\s+", "", section["title"]) == "合并财务报表主要项目注释"
            start = section.end()
        if active:
            spans.append((page.page_id, text, start, len(text)))
    return spans


def _conflicting_note_declarations(text: str, unit: FinancialUnit) -> bool:
    """An explicit override cannot inherit the note masthead's default monetary unit."""
    declarations = re.findall(r"单位[ \t]*[:：][ \t]*([^\s，,；;]+)", text)
    if any(_UNITS.get(value.removeprefix("人民币")) is not unit for value in declarations):
        return True
    return any(
        not _is_rmb_currency_declaration(match["currency"])
        for match in _CURRENCY_DECLARATION_RE.finditer(text)
    )


def _scoped_annual_reconciliation_matches(
    view: _NativeReportView, period_end: date, period_type: FinancialPeriodType,
    *, row_only: bool,
) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
    """Read the first comparative net-profit row under a dated consolidated note."""
    if (
        period_type is not FinancialPeriodType.ANNUAL
        or (period_end.month, period_end.day) != (12, 31)
    ):
        return []
    year = period_end.year
    date_re = re.compile(
        rf"(?m)^[ \t]*{year}\s*年\s*1\s*月\s*1\s*日至"
        rf"{year}\s*年\s*12\s*月\s*31\s*日[ \t]*$",
    )
    unit_re = re.compile(
        r"[（(]本财务报表附注除特别注明外，均以人民币"
        r"(?P<unit>百万元|万元|千元|亿元|元)列示[）)]",
    )
    number = _NUMBER_TOKEN_RE.pattern
    row_re = re.compile(
        r"(?m)^[ \t]*(?:\d+[.．、][ \t]*)?现金流量(?:表)?补充资料[ \t]*\n"
        r"\s*(?:[（(]1[）)][ \t]*现金流量(?:表)?补充资料[ \t]*\n\s*)?"
        r"项[ \t]*目[ \t]+本年金额[ \t]+上年金额[ \t]*\n\s*"
        r"1[.．、][ \t]*将净利润调节为经营活动现金流量[:：][ \t]*\n\s*"
        rf"(?P<row>净利润[ \t]+(?P<current>{number})[ \t]+"
        rf"(?P<prior>{number}))[ \t]*$",
    )
    matches: list[tuple[str, int, int, Decimal, FinancialUnit]] = []
    for page_id, text, start, end in _consolidated_note_spans(view):
        masthead = text[:min(500, end)]
        dates = list(date_re.finditer(masthead))
        units = list(unit_re.finditer(masthead))
        if len(dates) != 1 or len(units) != 1:
            continue
        for row in row_re.finditer(text, start, end):
            if max(dates[0].end(), units[0].end()) > row.start():
                continue
            unit = _UNITS[units[0]["unit"]]
            start_of_evidence = min(dates[0].start(), units[0].start())
            if _conflicting_note_declarations(text[start_of_evidence:row.end()], unit):
                continue
            value, prior = _parse_decimal(row["current"]), _parse_decimal(row["prior"])
            if value is None or prior is None:
                continue
            evidence_start = row.start("row") if row_only else start_of_evidence
            matches.append((
                page_id, evidence_start, row.end("row"), value, unit,
            ))
    return matches


def _cash_flow_supplement_matches(
    view: _NativeReportView,
    mapping: FinancialFieldMapping,
    period_end: date,
    period_type: FinancialPeriodType,
    *,
    row_only: bool,
    allow_relative_period: bool = True,
) -> list[tuple[str, int, int, Decimal, FinancialUnit]]:
    deduplicated: dict[
        tuple[str, int, int, Decimal, FinancialUnit],
        tuple[str, int, int, Decimal, FinancialUnit],
    ] = {}
    native_pages = {
        page.page_number: page for page in view.report.pages
        if page.extraction_method is PageExtractionMethod.NATIVE_TEXT and not page.ocr_applied
    }
    label_re = _field_label_pattern(mapping)
    for page_number, page in sorted(native_pages.items()):
        text = view.text(page)
        for start, row_start, row_end, value, unit in _dated_consolidated_reconciliation(
            text, period_end, period_type,
        ):
            key = (page.page_id, row_start, row_end, value, unit)
            deduplicated[key] = key if row_only else (
                page.page_id, start, row_end, value, unit,
            )
        if not allow_relative_period:
            continue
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
                label_re,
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
            # A supplement can start at the foot of one page and put its first
            # row on the next. Require its actual reconciliation heading, the
            # immediately adjacent native page and the first complete row.
            next_page = native_pages.get(page_number + 1)
            if (
                segment_end == len(text)
                and _RECONCILIATION_START_RE.search(segment_text)
                and next_page is not None
            ):
                next_text = view.text(next_page)
                row = _continued_supplement_first_row(text, next_text, label_re)
                if row is not None:
                    start, end, value = row
                    key = (next_page.page_id, start, end, value, unit)
                    deduplicated[key] = key
    return [
        *deduplicated.values(),
        *_scoped_annual_reconciliation_matches(
            view, period_end, period_type, row_only=row_only,
        ),
    ]


def _continued_supplement_first_row(
    previous_text: str, next_text: str, label_re: re.Pattern[str],
) -> tuple[int, int, Decimal] | None:
    """Read only the first row after a repeated page masthead/page counter."""
    previous_lines = [line.strip() for line in previous_text.splitlines() if line.strip()]
    lines = [
        line for line in re.finditer(r"(?m)^.*(?:\n|$)", next_text)
        if line.group().strip()
    ]
    if previous_lines and lines and lines[0].group().strip() == previous_lines[0]:
        lines = lines[1:]
    if lines and _PAGE_COUNTER_RE.fullmatch(lines[0].group()):
        lines = lines[1:]
    if not lines:
        return None
    start = lines[0].start()
    # Only an exact label followed by the two complete comparative cells.
    # Do not borrow a number from another row or another statement.
    for line in lines[:3]:
        end = line.end()
        row = next_text[start:end].strip()
        label = label_re.match(row)
        if label is None:
            return None
        cells = row[label.end():].split()
        if len(cells) > 2 or any(not _NUMBER_TOKEN_RE.fullmatch(cell) for cell in cells):
            return None
        if len(cells) == 2:
            value = _parse_decimal(cells[0])
            if value is not None and _parse_decimal(cells[1]) is not None:
                return start, end, value
    return None


def _statement_segments(
    view: _NativeReportView, heading: str,
) -> tuple[list[tuple[str, str, int, int]], str, int] | None:
    pages = sorted(view.report.pages, key=lambda item: item.page_number)
    native: list[tuple[DocumentPage, str, list[re.Match[str]]]] = []
    targets: list[tuple[int, re.Match[str]]] = []
    for page in pages:
        if page.extraction_method is not PageExtractionMethod.NATIVE_TEXT or page.ocr_applied:
            continue
        text = view.text(page)
        # Management variance tables may wrap the column name “合并资产负债表项目”
        # after “表”. The explicit variance/explanation header distinguishes them
        # from consolidated statements, including when both appear in one report.
        headings = [
            item for item in _TABLE_HEADING_RE.finditer(text)
            if not re.search(r"变动幅度[^\n]{0,60}变动说明", text[item.end():item.end() + 160])
        ]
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


def _fallback_statement_columns(
    header_text: str, period_end: date, period_type: FinancialPeriodType,
    statement_type: FinancialStatementType,
) -> tuple[int, int] | None:
    """Bind only explicit relative columns or a complete bare-year annual header."""
    if statement_type is FinancialStatementType.BALANCE_SHEET:
        if _GENERIC_PERIOD_TOKEN_RE.search(header_text) is not None:
            return None
        return (2, 0) if _BALANCE_RELATIVE_PERIOD_RE.search(header_text) else None
    if (
        period_type is FinancialPeriodType.QUARTERLY
        and _YTD_HEADING_RE.search(header_text[:200])
        and _YTD_COLUMNS_RE.search(header_text)
    ):
        return 2, 0
    if (
        period_type is not FinancialPeriodType.ANNUAL
        or (period_end.month, period_end.day) != (12, 31)
        or _GENERIC_PERIOD_TOKEN_RE.search(header_text) is not None
    ):
        return None
    columns = list(re.finditer(
        r"(?m)^[ \t]*项[ \t]*目[ \t]+(?:附[ \t]*注[ \t]+)?"
        r"(?P<first>\d{4})[ \t]*年[ \t]+(?P<second>\d{4})[ \t]*年[ \t]*$",
        header_text,
    ))
    if len(columns) != 1:
        return None
    years = (int(columns[0]["first"]), int(columns[0]["second"]))
    if set(years) != {period_end.year, period_end.year - 1}:
        return None
    return 2, years.index(period_end.year)


def _statement_header_identity(
    header_text: str,
    period_end: date,
    period_type: FinancialPeriodType,
    statement_type: FinancialStatementType,
) -> tuple[FinancialUnit, int, int] | None:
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
        fallback = _fallback_statement_columns(
            header_text, period_end, period_type, statement_type,
        )
        if fallback is None:
            return None
        return _UNITS[units[0].group(1)], fallback[0], fallback[1]
    period_column_count = (
        2 if statement_type is FinancialStatementType.BALANCE_SHEET
        and _BALANCE_RELATIVE_PERIOD_RE.search(header_text) else 1
    )
    bound_column: int | None = None
    for target in target_matches:
        line_start = header_text.rfind("\n", 0, target.start()) + 1
        line_end = header_text.find("\n", target.end())
        if line_end < 0:
            line_end = len(header_text)
        line = header_text[line_start:line_end]
        columns = list(_GENERIC_PERIOD_TOKEN_RE.finditer(line))
        if len(columns) > 1:
            offset = target.start() - line_start
            selected = [i for i, column in enumerate(columns) if column.start() == offset]
            if len(selected) != 1:
                return None
            index = selected[0]
            if index:
                # A quarter and year-to-date amount can share one expressly labelled
                # income row. Accept only the complete current/prior-period quartet.
                periods = {
                    re.sub(r"[－—至]", "-", re.sub(r"\s+", "", column.group()))
                    for column in columns
                }
                quarter_start = period_end.month - 2
                expected = {
                    f"{year}年{start}-{period_end.month}月"
                    for year in (period_end.year, period_end.year - 1)
                    for start in (1, quarter_start)
                }
                if (statement_type is not FinancialStatementType.INCOME_STATEMENT
                        or period_type is not FinancialPeriodType.QUARTERLY
                        or len(columns) != 4 or len(expected) != 4 or periods != expected):
                    return None
            if bound_column is not None and index != bound_column:
                return None
            bound_column = index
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
    return _UNITS[units[0].group(1)], period_column_count, bound_column or 0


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
            r"(?:[ \t]*\n[ \t]*"
            rf"{_NUMBER_TOKEN_RE.pattern}[ \t]+{_NUMBER_TOKEN_RE.pattern}"
            r"[ \t]*\n[ \t]*)?"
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


def _current_cell_matches(
    cells: list[list[str | None]], label: re.Pattern[str], value: Decimal,
) -> bool:
    matches = [row for row in cells if len(row) in {3, 4} and label.search(row[0] or "")]
    if len(matches) != 1:
        return False
    current = (matches[0][-2] or "").strip()
    return bool(_NUMBER_TOKEN_RE.fullmatch(current)) and _parse_decimal(current) == value


def _logical_row_values(
    segment_text: str,
    label_re: re.Pattern[str],
    period_column_count: int,
    target_column: int = 0,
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
            if re.search(r"[一-鿿]", window[label_match.end():].partition("\n")[2]):
                break
            if target_column:
                # A missing cell or document note must not shift a later YTD value.
                amounts = window[label_match.end():].strip().split()
                if len(amounts) != period_column_count or not all(
                    _NUMBER_TOKEN_RE.fullmatch(token) for token in amounts
                ):
                    break
                value = _parse_decimal(amounts[target_column])
                if value is not None:
                    result.append((row_start, row_end, value))
                break
            numeric = [
                parsed
                for token in _NUMBER_TOKEN_RE.findall(window)
                if (parsed := _parse_decimal(token)) is not None
            ]
            if period_column_count == 1 and len(numeric) > 1:
                break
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
