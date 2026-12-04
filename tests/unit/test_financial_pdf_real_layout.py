from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from astock.core.errors import StorageError
from astock.core.object_store import ObjectStore
from astock.financial_sources.certification import (
    FinancialPdfCertifier,
    _cash_flow_supplement_matches,
    _field_label_pattern,
    _is_rmb_currency_declaration,
    _logical_row_values,
    _NativeReportView,
    _statement_header_identity,
    values_equivalent,
)
from astock.financial_sources.config import FinancialFieldMapping
from astock.financial_sources.official import OfficialFinancialReport
from astock.schemas import (
    FinancialFieldCode,
    FinancialPeriodType,
    FinancialStatementType,
    FinancialUnit,
    PageExtractionMethod,
)


def _mapping(
    field_code: FinancialFieldCode,
    statement_type: FinancialStatementType,
    label: str,
) -> FinancialFieldMapping:
    return FinancialFieldMapping(
        field_code=field_code,
        statement_type=statement_type,
        official_label=label,
        provider_fields={
            "eastmoney-financial": field_code.value,
            "sina-financial": field_code.value.lower(),
        },
        unit=FinancialUnit.TEN_THOUSAND_CNY,
    )


def test_inline_unit_currency_note_column_and_two_periods_are_valid() -> None:
    header = """合并资产负债表
2026 年6 月30 日
编制单位：示例股份有限公司
单位：元币种：人民币
项目 附注七 2026 年6 月30 日 2025 年12 月31 日
流动资产：
"""

    parsed = _statement_header_identity(
        header,
        date(2026, 6, 30),
        FinancialPeriodType.SEMIANNUAL,
        FinancialStatementType.BALANCE_SHEET,
    )

    assert parsed == (FinancialUnit.CNY, 2, 0)


@pytest.mark.parametrize("note_column", ["", "附注 "])
@pytest.mark.parametrize(
    ("heading", "field", "statement", "label", "current", "prior"),
    [
        (
            "利润表", FinancialFieldCode.REVENUE, FinancialStatementType.INCOME_STATEMENT,
            "营业收入", "6,388,883,151.17", "6,144,633,130.71",
        ),
        (
            "现金流量表", FinancialFieldCode.NET_CASH_OPERATING,
            FinancialStatementType.CASH_FLOW_STATEMENT, "经营活动产生的现金流量净额",
            "393,317,437.08", "1,469,908,095.61",
        ),
    ],
)
def test_bare_year_annual_header_uses_current_consolidated_column(
    note_column: str, heading: str, field: FinancialFieldCode,
    statement: FinancialStatementType, label: str, current: str, prior: str,
) -> None:
    # BJSE 920599's 2025 original uses bare year columns on physical pages 118/121.
    note = "五、41 " if note_column else ""
    body = (
        f"（三） 合并{heading}\n\n单位：元\n\n"
        f"项目 {note_column}2025 年 2024 年\n\n{label} {note}{current} {prior}\n"
        f"（四） 母公司{heading}\n单位：元\n"
        f"项目 {note_column}2025 年 2024 年\n{label} 999.00 888.00\n"
    )
    certifier, report = _native_note_report(body)

    matches = certifier._exact_matches(
        report, _mapping(field, statement, label),
        date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )

    assert len(matches) == 1
    _, start, end, value, unit = matches[0]
    assert value == Decimal(current.replace(",", "")) and unit is FinancialUnit.CNY
    quote = body[start:end]
    assert f"合并{heading}" in quote and "2025 年 2024 年" in quote
    assert current in quote and "999.00" not in quote


@pytest.mark.parametrize(
    ("columns", "scope", "currency", "period_type", "period_title"),
    [
        pytest.param(
            "2025 年半年度 2024 年半年度", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="half-year-columns",
        ),
        pytest.param(
            "2025 年1—6 月 2024 年1—6 月", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="month-range-columns",
        ),
        pytest.param(
            "2025 年第三季度 2024 年第三季度", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="quarter-columns",
        ),
        pytest.param(
            "2025 年12 月31 日 2024 年12 月31 日", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="instant-date-columns",
        ),
        pytest.param(
            "2024 年 2023 年", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="wrong-current-year",
        ),
        pytest.param(
            "2025 年 2023 年", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="wrong-prior-year",
        ),
        pytest.param(
            "2025 年", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="missing-comparative-column",
        ),
        pytest.param(
            "2025 年 2025 年", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "", id="duplicate-current-year",
        ),
        pytest.param(
            "2025 年 2024 年", "母公司", "人民币",
            FinancialPeriodType.ANNUAL, "", id="parent-only-statement",
        ),
        pytest.param(
            "2025 年 2024 年", "合并", "美元",
            FinancialPeriodType.ANNUAL, "", id="usd-statement",
        ),
        pytest.param(
            "2025 年 2024 年", "合并", "人民币",
            FinancialPeriodType.SEMIANNUAL, "", id="half-year-report",
        ),
        pytest.param(
            "2025 年 2024 年", "合并", "人民币",
            FinancialPeriodType.QUARTERLY, "", id="quarter-report",
        ),
        pytest.param(
            "2025 年 2024 年", "合并", "人民币",
            FinancialPeriodType.ANNUAL, "2025 年1—6 月\n", id="conflicting-duration-title",
        ),
    ],
)
def test_bare_year_annual_header_rejects_ambiguous_period_scope_or_currency(
    columns: str, scope: str, currency: str, period_type: FinancialPeriodType,
    period_title: str,
) -> None:
    body = (
        f"（三） {scope}利润表\n{period_title}单位：元 币种：{currency}\n"
        f"项目 附注 {columns}\n营业收入 6,388,883,151.17 6,144,633,130.71\n"
    )
    period_end = {
        FinancialPeriodType.ANNUAL: date(2025, 12, 31),
        FinancialPeriodType.SEMIANNUAL: date(2025, 6, 30),
        FinancialPeriodType.QUARTERLY: date(2025, 9, 30),
    }[period_type]
    certifier, report = _native_note_report(body)

    assert not certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.REVENUE, FinancialStatementType.INCOME_STATEMENT,
            "营业收入",
        ), period_end, period_type,
    )


def test_duplicate_unit_is_still_rejected_fail_closed() -> None:
    header = """合并资产负债表
2026 年6 月30 日
单位：元币种：人民币
单位：元
项目 附注七 2026 年6 月30 日 2025 年12 月31 日
"""

    assert (
        _statement_header_identity(
            header,
            date(2026, 6, 30),
            FinancialPeriodType.SEMIANNUAL,
            FinancialStatementType.BALANCE_SHEET,
        )
        is None
    )


def test_split_total_equity_row_extracts_current_period_without_parent_row_confusion() -> None:
    mapping = _mapping(
        FinancialFieldCode.TOTAL_EQUITY,
        FinancialStatementType.BALANCE_SHEET,
        "所有者权益合计",
    )
    text = """归属于母公司所有者权益
55,205,181,437.62 48,389,919,773.01 （或股东权益）合计
所有者权益（或股东权
55,205,181,437.62 48,389,919,773.01 益）合计
负债和所有者权益总计 94,913,197,407.90 90,152,489,325.37
"""

    rows = _logical_row_values(text, _field_label_pattern(mapping), 2)

    assert len(rows) == 1
    assert rows[0][2] == Decimal("55205181437.62")


@pytest.mark.parametrize(
    ("scope", "equity_row"),
    [
        pytest.param(
            "母公司",
            "所有者权益（或股东权益）\n3,282,540,486.23 2,954,439,574.02\n合计\n",
            id="parent-only",
        ),
        pytest.param(
            "合并",
            "归属于母公司所有者权益（或\n3,606,159,442.14 3,104,868,834.02\n股东权益）合计\n",
            id="parent-attributable-equity",
        ),
        pytest.param(
            "合并", "所有者权益（或股东权益）\n3,606,209,358.96\n合计\n",
            id="missing-prior-cell",
        ),
        pytest.param(
            "合并", "所有者权益（或股东权益）\n3,606,209,358.96 3,104,868,834.02\n其他权益合计\n",
            id="different-label-continuation",
        ),
        pytest.param(
            "合并",
            "所有者权益（或股东权益）\n3,606,209,358.96 3,104,868,834.02 999.00\n合计\n",
            id="extra-number-cell",
        ),
        pytest.param(
            "合并", "所有者权益（或股东权益）\n3,606,209,358.96元 3,104,868,834.02元\n合计\n",
            id="non-numeric-cell-content",
        ),
        pytest.param("合并", "", id="only-following-parent-has-total"),
    ],
)
def test_total_equity_three_line_row_rejects_incomplete_or_foreign_rows(
    scope: str, equity_row: str,
) -> None:
    body = (
        f"（一） {scope}资产负债表\n单位：元\n"
        "项目 附注 2025 年12 月31 日 2024 年12 月31 日\n"
        + equity_row
    )
    if scope == "合并":
        body += (
            "（二） 母公司资产负债表\n单位：元\n"
            "项目 附注 2025 年12 月31 日 2024 年12 月31 日\n"
            "所有者权益（或股东权益）\n3,282,540,486.23 2,954,439,574.02\n合计\n"
        )
    certifier, report = _native_note_report(body)

    assert not certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.TOTAL_EQUITY, FinancialStatementType.BALANCE_SHEET,
            "所有者权益合计",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )


def test_total_equity_three_line_row_keeps_consolidated_total() -> None:
    # The native 920599 original's physical page 116 finishes the consolidated
    # statement, then starts the parent statement on the same page.
    body = (
        "（一） 合并资产负债表\n单位：元\n"
        "项目 附注 2025 年12 月31 日 2024 年12 月31 日\n"
        "归属于母公司所有者权益（或                         3,606,159,442.14 3,104,868,834.02\n"
        "股东权益）合计\n\n少数股东权益 49,916.82\n\n"
        "所有者权益（或股东权益）\n"
        "                         3,606,209,358.96 3,104,868,834.02\n"
        "    合计\n\n"
        "负债和所有者权益（或股东\n7,748,155,217.11 7,589,285,397.00\n权益）总计\n"
        "（二） 母公司资产负债表\n单位：元\n"
        "项目 附注 2025 年12 月31 日 2024 年12 月31 日\n"
        "所有者权益（或股东权益）\n3,282,540,486.23 2,954,439,574.02\n合计\n"
    )
    certifier, report = _native_note_report(body)

    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.TOTAL_EQUITY, FinancialStatementType.BALANCE_SHEET,
            "所有者权益合计",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL, row_only=True,
    )

    assert len(matches) == 1
    _, start, end, value, unit = matches[0]
    assert value == Decimal("3606209358.96") and unit is FinancialUnit.CNY
    assert body[start:end].split() == [
        "所有者权益（或股东权益）", "3,606,209,358.96", "3,104,868,834.02", "合计",
    ]


def test_split_exchange_effect_row_extracts_negative_current_period() -> None:
    mapping = _mapping(
        FinancialFieldCode.EXCHANGE_EFFECT,
        FinancialStatementType.CASH_FLOW_STATEMENT,
        "汇率变动对现金及现金等价物的影响",
    )
    text = """三、筹资活动产生的现金流量：
筹资活动产生的现金流量净额 -5,649,576,915.88 -5,433,130,983.11
四、汇率变动对现金及现金等价物的影
-6,246,512.14 -3,121,346.70 响
五、现金及现金等价物净增加额 1,404,525,672.39 799,048,694.59
"""

    rows = _logical_row_values(text, _field_label_pattern(mapping), 2)

    assert len(rows) == 1
    assert rows[0][2] == Decimal("-6246512.14")


@pytest.mark.parametrize(
    ("field_code", "label", "text", "expected"),
    [
        (
            FinancialFieldCode.NET_CASH_OPERATING,
            "经营活动产生的现金流量净额",
            "经营活动产生的现金流\n 2,128,504,212.49 2,032,230,237.01\n量净额\n",
            Decimal("2128504212.49"),
        ),
        (
            FinancialFieldCode.NET_CASH_INVESTING,
            "投资活动产生的现金流量净额",
            "投资活动产生的现金流\n -1,390,656,105.54 -669,335,589.16\n量净额\n",
            Decimal("-1390656105.54"),
        ),
        (
            FinancialFieldCode.NET_CASH_FINANCING,
            "筹资活动产生的现金流量净额",
            "筹资活动产生的现金流\n -516,861,272.54 480,383,029.69\n量净额\n",
            Decimal("-516861272.54"),
        ),
        (
            FinancialFieldCode.EXCHANGE_EFFECT,
            "汇率变动对现金及现金等价物的影响",
            "四、汇率变动对现金及现金等\n -163,212,077.26 129,993,370.57\n价物的影响\n",
            Decimal("-163212077.26"),
        ),
        (
            FinancialFieldCode.CASH_BEGINNING,
            "期初现金及现金等价物余额",
            "加：期初现金及现金等价物\n 9,104,158,718.59 7,130,887,670.48\n余额\n",
            Decimal("9104158718.59"),
        ),
        (
            FinancialFieldCode.CASH_ENDING,
            "期末现金及现金等价物余额",
            "六、期末现金及现金等价物余\n 9,161,933,475.74 9,104,158,718.59\n额\n",
            Decimal("9161933475.74"),
        ),
    ],
)
def test_split_cash_flow_rows_extract_current_period(
    field_code: FinancialFieldCode,
    label: str,
    text: str,
    expected: Decimal,
) -> None:
    mapping = _mapping(field_code, FinancialStatementType.CASH_FLOW_STATEMENT, label)

    rows = _logical_row_values(text, _field_label_pattern(mapping), 2)

    assert len(rows) == 1
    assert rows[0][2] == expected


def test_equivalent_monetary_values_compare_after_unit_normalization() -> None:
    assert values_equivalent(
        Decimal("5520518.143762"),
        FinancialUnit.TEN_THOUSAND_CNY,
        Decimal("55205181437.62"),
        FinancialUnit.CNY,
    )
    assert not values_equivalent(
        Decimal("5520518.143762"),
        FinancialUnit.TEN_THOUSAND_CNY,
        Decimal("55205181437.63"),
        FinancialUnit.CNY,
    )

def test_sse_audit_type_is_not_part_of_currency() -> None:
    header = """合并资产负债表
2026 年9 月30 日
编制单位：真实发行人
单位：元币种：人民币审计类型：未经审计
项目 2026 年9 月30 日 2025 年12 月31 日
"""
    assert _statement_header_identity(
        header, date(2026, 9, 30), FinancialPeriodType.QUARTERLY,
        FinancialStatementType.BALANCE_SHEET,
    ) == (FinancialUnit.CNY, 2, 0)
    assert _statement_header_identity(
        header.replace("人民币", "美元"), date(2026, 9, 30),
        FinancialPeriodType.QUARTERLY, FinancialStatementType.BALANCE_SHEET,
    ) is None
    assert _is_rmb_currency_declaration("人民币审计类型：未经审计")
    assert not _is_rmb_currency_declaration("人民币其他币种：美元")


def test_sse_income_heading_and_currency_across_two_pages() -> None:
    pages = [
        ("p1", "发行人2026年第三季度报告\n合并利润表\n2026 年1—9 月\n编制单位：真实发行人\n"),
        ("p2", "发行人2026年第三季度报告\n单位：元币种：人民币审计类型：未经审计\n"
         "2026 年前三季度     2025 年前三季度\n"
         "项目\n营业收入 7,425,159,497.23 6,408,881,906.05\n"),
    ]
    raw = {key: body.encode("utf-8") for key, body in pages}
    objects = SimpleNamespace(get_bytes=lambda key: raw[key])
    pdf_pages = [
        SimpleNamespace(page_id=key, page_number=index,
                        text_object_sha256=key,
                        extraction_method=PageExtractionMethod.NATIVE_TEXT,
                        ocr_applied=False)
        for index, (key, _) in enumerate(pages, 1)
    ]
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, objects)
    matches = certifier._exact_matches(
        cast(OfficialFinancialReport, SimpleNamespace(pages=pdf_pages)),
        _mapping(FinancialFieldCode.REVENUE, FinancialStatementType.INCOME_STATEMENT,
                 "营业收入"),
        date(2026, 9, 30), FinancialPeriodType.QUARTERLY,
    )
    assert len(matches) == 1
    assert matches[0][3] == Decimal("7425159497.23")
    assert matches[0][4] is FinancialUnit.CNY


@pytest.mark.parametrize("page_footer", ["", "\n     192 / 259"])
@pytest.mark.parametrize(
    ("second_page", "ocr_applied", "page_number", "expected"),
    [
        ("报告年报\n193 / 259\n净利润\n34,949,270,887.55\n32,930,199,395.19\n", False, 193,
         Decimal("34949270887.55")),
        ("报告年报\n193 / 259\n净利润 100 90\n", False, 193, Decimal("100")),
        ("报告年报\n193 / 259\n其他表\n净利润\n100\n90\n", False, 193, None),
        ("报告年报\n193 / 259\n净利润\n100\n", False, 193, None),
        ("报告年报\n193 / 259\n净利润\n100\n90\n", True, 193, None),
        ("报告年报\n194 / 259\n净利润\n100\n90\n", False, 194, None),
        ("报告年报\n193 / 259\n净利润\n100\n其他费用\n90\n", False, 193, None),
    ],
)
def test_cash_flow_supplement_cross_page_first_row(
    second_page: str, ocr_applied: bool, page_number: int, expected: Decimal | None,
    page_footer: str,
) -> None:
    first = (
        "报告年报\n192 / 259\n79、现金流量表补充资料\n(1).现金流量表补充资料\n"
        "单位：元\n币种：人民币\n补充资料\n本期金额\n上期金额\n"
        "1．将净利润调节为经营活动现金流量：\n"
    ) + page_footer
    raw = {"p1": first.encode("utf-8"), "p2": second_page.encode("utf-8")}
    objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda key: raw[key]))
    pages = [
        SimpleNamespace(
            page_id=key, page_number=number, text_object_sha256=key,
            extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=ocr,
        )
        for key, number, ocr in [("p1", 192, False), ("p2", page_number, ocr_applied)]
    ]
    matches = _cash_flow_supplement_matches(
        _NativeReportView(cast(OfficialFinancialReport, SimpleNamespace(pages=pages)), objects),
        _mapping(
            FinancialFieldCode.NET_PROFIT_CASH_FLOW,
            FinancialStatementType.CASH_FLOW_STATEMENT, "净利润",
        ),
        date(2025, 12, 31), FinancialPeriodType.ANNUAL, row_only=False,
    )
    if expected is None:
        assert matches == []
    else:
        assert len(matches) == 1
        page_id, start, end, value, unit = matches[0]
        assert page_id == "p2"
        assert second_page[start:end].strip().startswith("净利润")
        assert value == expected and unit is FinancialUnit.CNY


def test_sparse_cash_flow_without_detected_tables_returns_no_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    page = SimpleNamespace(find_tables=lambda: None)
    monkeypatch.setattr(
        "astock.financial_sources.certification.fitz.open",
        lambda **_: nullcontext({0: page}),
    )
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda _: b"pdf"))
    certifier._sparse_cells = {}
    report = cast(OfficialFinancialReport, SimpleNamespace(
        snapshot=SimpleNamespace(object_sha256="source"),
    ))
    assert certifier._cash_flow_cells(report, 1) == []


def test_cash_flow_sparse_row_cannot_consume_the_following_row() -> None:
    label = _field_label_pattern(_mapping(
        FinancialFieldCode.EXCHANGE_EFFECT, FinancialStatementType.CASH_FLOW_STATEMENT,
        "汇率变动对现金及现金等价物的影响",
    ))
    text = (
        "四、汇率变动对现金及现金等价\n"
        "    -517,095.27物的影响\n"
        "五、现金及现金等价物净增加额 120,119,617.47 -236,245,148.22\n"
    )
    assert not _logical_row_values(text, label, 2)
    assert _logical_row_values(text, label, 1)[0][2] == Decimal("-517095.27")
    from astock.financial_sources.certification import _current_cell_matches
    cases: list[tuple[list[str | None], bool]] = [
        (["汇率变动对现金及现金等价物的影响", "", "-517,095.27", ""], True),
        (["汇率变动对现金及现金等价物的影响", "", "", "-517,095.27"], False),
    ]
    for row, accepted in cases:
        assert _current_cell_matches([row], label, Decimal("-517095.27")) == accepted


def test_current_and_opening_balance_after_repeated_report_masthead() -> None:
    pages = {"heading": "1、合并资产负债表\n编制单位：发行人\n单位：元\n7",
             "body": "发行人2026 年第三季度报告\n项目 期末余额 期初余额\n资产总计 123 100\n"}
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(
        ObjectStore, SimpleNamespace(get_bytes=lambda key: pages[key].encode())
    )
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id=key, page_number=i, text_object_sha256=key,
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False)
        for i, key in enumerate(pages, 1)
    ]))
    matches = certifier._exact_matches(
        report, _mapping(FinancialFieldCode.TOTAL_ASSETS, FinancialStatementType.BALANCE_SHEET,
                         "资产总计"), date(2026, 9, 30), FinancialPeriodType.QUARTERLY,
    )
    assert [match[3] for match in matches] == [Decimal(123)]


def test_unit_at_page_end_still_checks_period_columns_on_next_page() -> None:
    pages = [
        ("a", "合并现金流量表\n2026 年1—9 月\n单位：元币种：人民币\n11 / 13"),
        ("b", "公司2026年第三季度报告\n2026 年前三季度  2025 年前三季度\n项目\n"
              "（1-9 月） （1-9 月）\n"
              "加：期初现金及现金等价物余额 1,034,345,761.65 2,976,121,940.15\n"),
    ]
    raw = {key: body.encode() for key, body in pages}
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=raw.__getitem__))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id=key, page_number=index, text_object_sha256=key,
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False)
        for index, (key, _) in enumerate(pages, 1)
    ]))
    matches = certifier._exact_matches(report, _mapping(
        FinancialFieldCode.CASH_BEGINNING, FinancialStatementType.CASH_FLOW_STATEMENT,
        "期初现金及现金等价物余额",
    ), date(2026, 9, 30), FinancialPeriodType.QUARTERLY)
    assert [row[3] for row in matches] == [Decimal("1034345761.65")]


@pytest.mark.parametrize(("opening", "closing"), [("（", "）"), ("(", ")")])
@pytest.mark.parametrize(
    ("heading", "field", "statement", "label", "period"),
    [
        ("资产负债表", FinancialFieldCode.TOTAL_ASSETS,
         FinancialStatementType.BALANCE_SHEET, "资产总计", "2026年9月30日"),
        ("利润表", FinancialFieldCode.REVENUE,
         FinancialStatementType.INCOME_STATEMENT, "营业收入", "2026年1—9月"),
        ("现金流量表", FinancialFieldCode.NET_CASH_OPERATING,
         FinancialStatementType.CASH_FLOW_STATEMENT,
         "经营活动产生的现金流量净额", "2026年1—9月"),
    ],
)
def test_chinese_parenthesized_headings_stop_at_parent_statement(
    opening: str, closing: str, heading: str, field: FinancialFieldCode,
    statement: FinancialStatementType, label: str, period: str,
) -> None:
    # The official BJSE Q3 report interleaves consolidated and parent statements.
    # Distinct numbers ensure the new heading syntax cannot merge the two scopes.
    body = (
        f"{opening}一{closing} 合并{heading}\n"
        f"{period}\n单位：元 币种：人民币\n项目\n"
        f"{label} 123.45\n"
        f"{opening}二{closing} 母公司{heading}\n"
        f"{period}\n单位：元 币种：人民币\n项目\n"
        f"{label} 999.99\n"
    )
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(
        get_bytes=lambda _: body.encode("utf-8"),
    ))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id="official-page", page_number=1,
                        text_object_sha256="text",
                        extraction_method=PageExtractionMethod.NATIVE_TEXT,
                        ocr_applied=False),
    ]))
    matches = certifier._exact_matches(
        report, _mapping(field, statement, label),
        date(2026, 9, 30), FinancialPeriodType.QUARTERLY,
    )
    assert [match[3] for match in matches] == [Decimal("123.45")]
    # A source containing only the parent table still cannot certify group facts.
    body = body[body.index(f"{opening}二{closing}"):]
    assert not certifier._exact_matches(
        report, _mapping(field, statement, label),
        date(2026, 9, 30), FinancialPeriodType.QUARTERLY,
    )


@pytest.mark.parametrize(("unit", "values", "expected"), [
    ("人民币百万元", "32,483 31,283 103,100 100,668", Decimal("103100")),
    ("美元百万元", "32,483 31,283 103,100 100,668", None),
    ("人民币百万元", "32,483 - 103,100 100,668", None),
    ("人民币百万元", "32,483 31,283 100,668", None),
])
def test_mixed_quarter_and_ytd_columns_use_consolidated_ytd_amount(
    unit: str, values: str, expected: Decimal | None,
) -> None:
    header = "2026年7-9月 2025年7-9月 2026年1-9月 2025年1-9月"
    body = ("合并利润表\n年初至报告期末 变动幅度 变动说明\n项目\n营业收入 999 18% 市场需求增长\n"
            f"合并利润表\n2026年1-9月\n货币单位：{unit}\n项 目 {header}\n"
            f"一、营业收入 {values}\n利润表\n2026年1-9月\n货币单位：人民币百万元\n"
            f"项 目 {header}\n一、营业收入 32,062 30,661 101,643 98,885\n")
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda _: body.encode()))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id="bank-page", page_number=1, text_object_sha256="official",
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False)
    ]))
    matches = certifier._exact_matches(
        report, _mapping(FinancialFieldCode.REVENUE, FinancialStatementType.INCOME_STATEMENT,
                         "营业收入"), date(2026, 9, 30), FinancialPeriodType.QUARTERLY,
    )
    assert [(m[3], m[4]) for m in matches] == (
        [(expected, FinancialUnit.MILLION_CNY)] if expected is not None else []
    )

@pytest.mark.parametrize(("columns", "amounts", "currency", "expected"), [
    ("2025年度合併 2024年度合併 2025年度公司 2024年度公司",
     "123.45 100.00 999.00 888.00", "人民幣元", Decimal("123.45")),
    ("2025年度公司 2024年度公司 2025年度合併 2024年度合併",
     "999.00 888.00 123.45 100.00", "人民幣元", Decimal("123.45")),
    ("2025年度合併 2024年度合併 2025年度公司 2024年度公司",
     "123.45 100.00 – –", "人民幣元", Decimal("123.45")),
    ("2025年度合併 2024年度合併 2025年度公司 2024年度公司",
     "– 100.00 999.00 888.00", "人民幣元", None),
    ("2025年度合併 2024年度合併 2025年度公司 2024年度公司",
     "100.00 999.00 888.00", "人民幣元", None),
    ("2025年度合併 2024年度合併 2025年度公司 2024年度公司",
     "123.45 100.00 999.00 888.00", "美元", None),
    ("2025年度合併 2024年度合併 2025年度合併 2024年度公司",
     "123.45 100.00 999.00 888.00", "人民幣元", None),
    ("2024年度合併 2023年度合併 2024年度公司 2023年度公司",
     "123.45 100.00 999.00 888.00", "人民幣元", None),
])
def test_annual_mixed_scope_uses_explicit_consolidated_column(
    columns: str, amounts: str, currency: str, expected: Decimal | None,
) -> None:
    header = f"合併及公司利潤表\n2025年12月31日止年度\n金額單位為{currency}\n項目 附註 {columns}\n"
    body = header + f"一、營業收入 （四）48、（十五）7 {amounts}\n"
    raw = {"p1": body, "p2": header + "四、淨利潤 55 40 22 11\n"}
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda key: raw[key].encode()))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id=key, page_number=index, text_object_sha256=key,
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False)
        for index, key in enumerate(raw, 1)
    ]))
    matches = certifier._exact_matches(
        report, _mapping(FinancialFieldCode.REVENUE, FinancialStatementType.INCOME_STATEMENT,
                         "营业收入"),
        date(2025, 12, 31), FinancialPeriodType.ANNUAL, row_only=True,
    )
    if expected is None:
        assert matches == []
    else:
        assert len(matches) == 1
        page, start, end, value, unit = matches[0]
        assert page == "p1" and value == expected and unit is FinancialUnit.CNY
        assert body[start:end].startswith("一、營業收入")


@pytest.mark.parametrize("next_heading", [
    "公司利润表", "合并资产负债表", "合併及公司現金流量表",
])
@pytest.mark.parametrize("first_row", ["", "营业收入 123 100 88 77\n"])
def test_mixed_scope_does_not_borrow_following_table_rows(next_heading, first_row) -> None:
    header = (
        "合併及公司利潤表\n金額單位為人民幣元\n"
        "項目 附註 2025年度合併 2024年度合併 2025年度公司 2024年度公司\n"
    )
    body = header + first_row + "其他项目 1 2 3 4\n" * 100
    body += next_heading + "\n营业收入 999 888 777 666\n"
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda _: body.encode()))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id="p", page_number=1, text_object_sha256="p",
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False),
    ]))
    matches = certifier._exact_matches(
        report, _mapping(FinancialFieldCode.REVENUE, FinancialStatementType.INCOME_STATEMENT,
                         "营业收入"), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )
    assert [match[3] for match in matches] == ([Decimal("123")] if first_row else [])


def test_mixed_scope_deduction_and_exact_label() -> None:
    body = (
        "合併及公司利潤表\n金額單位為人民幣元\n"
        "項目 附註 2025年度合併 2024年度合併 2025年度公司 2024年度公司\n"
        "減：營業成本 （四）48 (123.45) (100.00) (999.00) (888.00)\n"
        "1. 持續經營淨利潤 55 40 22 11\n"
        "四、淨利潤 55 40 22 11\n"
    )
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda _: body.encode()))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id="p", page_number=1, text_object_sha256="p",
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False),
    ]))
    for field, label, expected in [
        (FinancialFieldCode.OPERATING_COST, "营业成本", Decimal("123.45")),
        (FinancialFieldCode.NET_PROFIT_INCOME, "净利润", Decimal("55")),
    ]:
        matches = certifier._exact_matches(
            report, _mapping(field, FinancialStatementType.INCOME_STATEMENT, label),
            date(2025, 12, 31), FinancialPeriodType.ANNUAL,
        )
        assert [match[3] for match in matches] == [expected]


def test_mixed_scope_exchange_effect_preserves_signed_consolidated_value() -> None:
    body = (
        "合併及公司現金流量表\n金額單位為人民幣元\n"
        "項目 附註 2025年度合併 2024年度合併 2025年度公司 2024年度公司\n"
        "四、匯率變動對現金及現金等價物的影響 (3,115,599.14) 2,156,741.31 (3,218.53) 1,642.99\n"
    )
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda _: body.encode()))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id="p", page_number=1, text_object_sha256="p",
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False),
    ]))
    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.EXCHANGE_EFFECT, FinancialStatementType.CASH_FLOW_STATEMENT,
            "汇率变动对现金及现金等价物的影响",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )
    assert [match[3] for match in matches] == [Decimal("-3115599.14")]


def test_relative_period_cash_note_without_statement_scope_is_not_certified() -> None:
    text = (
        "公司现金流量表补充资料\n单位：元 币种：人民币\n"
        "补充资料 本期金额 上期金额\n1．将净利润调节为经营活动现金流量：\n"
        "净利润 123 100\n"
    )
    certifier, report = _native_note_report(text)
    assert not certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.NET_PROFIT_CASH_FLOW, FinancialStatementType.CASH_FLOW_STATEMENT,
            "净利润",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )


def _native_note_report(text: str) -> tuple[FinancialPdfCertifier, OfficialFinancialReport]:
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=lambda _: text.encode()))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id="note", page_number=1, text_object_sha256="note",
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False),
    ]))
    return certifier, report


@pytest.mark.parametrize(
    ("changes", "middle_mode", "expected"),
    [
        pytest.param({}, "native", True, id="dated-consolidated-note"),
        pytest.param(
            {"middle": (
                "一、账面原值\n二、累计折旧\n三、减值准备\n四、账面价值\n"
                "一、账面原值：\n二、累计折旧\n三、减值准备\n四、账面价值\n"
                "一、账面原值\n二、累计摊销\n三、减值准备\n四、账面价值\n"
                "三、股份总数 45,752.50 500.00 0.00 0.00 0.00 500.00 46,252.50\n"
            )},
            "native", True, id="observed-numbered-table-components",
        ),
        pytest.param(
            {"middle": "六、账面价值\n"},
            "native", False, id="unknown-number-with-table-label",
        ),
        pytest.param(
            {"middle": "三、股份总数 45,752.50 500.00 46,252.50 其他说明\n"},
            "native", False, id="table-label-with-additional-chinese-text",
        ),
        pytest.param(
            {"middle": "三、股份总数 45,752.50x 500.00 46,252.50\n"},
            "native", False, id="table-label-with-incomplete-number-token",
        ),
        pytest.param(
            {"before_note": "单位：元\n币种：人民币\n"},
            "native", True, id="matching-explicit-unit-and-currency",
        ),
        pytest.param(
            {
                "before_note": "单位：万元\n",
                "cells": "83,934.556327 79,334.055367",
            },
            "native", False, id="conflicting-local-unit",
        ),
        pytest.param(
            {"before_note": "单位：美元\n"},
            "native", False, id="unknown-local-unit",
        ),
        pytest.param(
            {"before_note": "币种：美元\n"},
            "native", False, id="conflicting-local-currency",
        ),
        pytest.param(
            {"scope": "五、母公司财务报表主要项目注释\n"},
            "native", False, id="parent-scope",
        ),
        pytest.param(
            {"scope": "财务报表附注\n"}, "native", False, id="missing-scope",
        ),
        pytest.param({}, "missing", False, id="missing-intermediate-page"),
        pytest.param({}, "ocr", False, id="ocr-intermediate-page"),
        pytest.param(
            {"period": "2024 年1 月1 日至2024 年12 月31 日"},
            "native", False, id="wrong-note-period",
        ),
        pytest.param(
            {"unit": "美元"}, "native", False, id="usd-note-masthead",
        ),
        pytest.param(
            {"cells": "793,340,553.67"}, "native", False, id="missing-current-cell",
        ),
        pytest.param(
            {"cells": "— 793,340,553.67"}, "native", False, id="blank-current-cell",
        ),
        pytest.param(
            {"before_profit": "营业利润 963,135,317.07 914,753,891.29\n"},
            "native", False, id="another-row-before-net-profit",
        ),
        pytest.param(
            {"middle": "十七、母公司财务报表主要项目注释\n"},
            "native", False, id="parent-scope-on-intermediate-page",
        ),
        pytest.param(
            {"middle": "六、合并范围的变更\n"},
            "native", False, id="other-section-ends-consolidated-scope",
        ),
        pytest.param(
            {"before_note": "十七、母公司财务报表主要项目注释\n"},
            "native", False, id="parent-scope-before-note-on-same-page",
        ),
    ],
)
def test_dated_cash_note_requires_continuous_consolidated_scope(
    changes: dict[str, str], middle_mode: str, expected: bool,
) -> None:
    content = {
        "scope": "五、合并财务报表主要项目注释\n",
        "middle": "财务报表附注\n其他项目的说明。\n",
        "period": "2025 年1 月1 日至2025 年12 月31 日",
        "unit": "人民币元",
        "before_note": "",
        "before_profit": "",
        "cells": "839,345,563.27 793,340,553.67",
    }
    content.update(changes)
    # Actual 920599 physical page 198 has its own date/unit masthead. Its note
    # belongs to the section opened on p167 and closed before the parent notes.
    note = (
        "陕西同力重工股份有限公司财务报表附注\n"
        f"{content['period']}\n"
        f"（本财务报表附注除特别注明外，均以{content['unit']}列示）\n\n"
        f"{content['before_note']}"
        "56.现金流量补充资料\n\n(1)现金流量补充资料\n\n"
        "项目 本年金额 上年金额\n\n"
        "1.将净利润调节为经营活动现金流量：\n\n"
        f"{content['before_profit']}净利润 {content['cells']}\n\n"
        "加：资产减值准备 -1,591,422.98 77,157.79\n"
        # A later parent note on the same page must neither invalidate the first
        # note's scope nor contribute a second amount to consolidated extraction.
        "十七、母公司财务报表主要项目注释\n"
        "56.现金流量补充资料\n(1)现金流量补充资料\n"
        "项目 本年金额 上年金额\n"
        "1.将净利润调节为经营活动现金流量：\n净利润 999.00 888.00\n"
    )
    page_data = [(1, content["scope"], False)]
    if middle_mode != "missing":
        page_data.append((2, content["middle"], middle_mode == "ocr"))
    page_data.append((3, note, False))
    raw = {f"p{number}": text.encode("utf-8") for number, text, _ in page_data}
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=raw.__getitem__))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(
            page_id=f"p{number}", page_number=number, text_object_sha256=f"p{number}",
            extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=ocr,
        )
        for number, _, ocr in page_data
    ]))

    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.NET_PROFIT_CASH_FLOW, FinancialStatementType.CASH_FLOW_STATEMENT,
            "净利润",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )

    if not expected:
        assert matches == []
    else:
        assert len(matches) == 1
        page, start, end, value, unit = matches[0]
        assert page == "p3" and value == Decimal("839345563.27") and unit is FinancialUnit.CNY
        quote = note[start:end]
        assert content["period"] in quote and "人民币元" in quote
        assert "净利润 839,345,563.27 793,340,553.67" in quote
        assert "999.00" not in quote


@pytest.mark.parametrize(("columns", "cells", "scope", "currency", "expected"), [
    ("2025年度 2024年度", "6,973,717,681.49 5,870,011,314.88",
     "合併", "人民幣元", Decimal("6973717681.49")),
    ("2024年度 2025年度", "5,870,011,314.88 6,973,717,681.49",
     "合併", "人民幣元", Decimal("6973717681.49")),
    ("2025年度 2024年度", "6,973,717,681.49 5,870,011,314.88",
     "公司", "人民幣元", None),
    ("2024年度 2023年度", "6,973,717,681.49 5,870,011,314.88",
     "合併", "人民幣元", None),
    ("2025年度 2024年度", "6,973,717,681.49",
     "合併", "人民幣元", None),
    ("2025年度 2024年度", "6,973,717,681.49 5,870,011,314.88",
     "合併", "美元", None),
])
def test_annual_consolidated_cash_reconciliation_note(
    columns: str, cells: str, scope: str, currency: str, expected: Decimal | None,
) -> None:
    text = (
        "財務報表附註\n2025年12月31日止年度\n"
        f"（除特別註明外，金額單位為{currency}）\n"
        f"（四）{scope}財務報表專案附註（續）\n"
        "65、現金流量表補充資料\n(1) 現金流量表補充資料\n"
        f"將淨利潤調節為經營活動現金流量\n\n{columns}\n\n淨利潤 {cells}\n"
        "加：資產減值損失 101 99\n"
    )
    certifier, report = _native_note_report(text)
    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.NET_PROFIT_CASH_FLOW, FinancialStatementType.CASH_FLOW_STATEMENT,
            "净利润",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )
    if expected is None:
        assert matches == []
    else:
        assert len(matches) == 1
        _, start, end, value, unit = matches[0]
        assert value == expected and unit is FinancialUnit.CNY
        assert "2025年12月31日止年度" in text[start:end]
        assert "淨利潤 " in text[start:end]


@pytest.mark.parametrize(("when", "total", "a_count", "h_count", "expected"), [
    ("2025年12月31日", "3,708,361,809股", "2,789,289,105", "919,072,704", True),
    ("2024年12月31日", "3,708,361,809股", "2,789,289,105", "919,072,704", False),
    ("2025年12月31日", "370,836.18萬股", "2,789,289,105", "919,072,704", False),
    ("2025年12月31日", "3,708,361,809元", "2,789,289,105", "919,072,704", False),
    ("2025年12月31日", "3,708,361,809股", "2,789,289,104", "919,072,704", False),
])
def test_dated_dual_listed_issuer_share_total_is_not_share_capital(
    when: str, total: str, a_count: str, h_count: str, expected: bool,
) -> None:
    text = (
        "財務報表附註\n（一）公司基本情況（續）\n"
        f"於{when}，本公司股本為3,708,361,809.00元，累計發行股本總數為{total}，其中：境內上\n"
        f"市人民幣普通股{a_count}股（A股），以及境外上市外資股{h_count}股（H股）。"
    )
    certifier, report = _native_note_report(text)
    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.SHARES_OUTSTANDING, FinancialStatementType.BALANCE_SHEET,
            "期末普通股股份总数",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )
    if expected:
        assert len(matches) == 1
        _, start, end, value, unit = matches[0]
        assert value == Decimal("3708361809") and unit is FinancialUnit.SHARES
        assert when in text[start:end] and "（H股）" in text[start:end]
    else:
        assert matches == []

@pytest.mark.parametrize(("text", "expected"), [
    ("以2025年末总股本24,468,217,716股为基数，每10股派发现金股利10元。", [24468217716]),
    ("公司以2025 年\n末总股本24,468,217,716 股为基数，每10 股派发现金股利10元。", [24468217716]),
    # THS 2025 audited original, physical pages 42 and 132: exact year-end date
    # and units of shares, independently of the proposed dividend or stock split.
    ("以公司2025 年12 月31 日的总股本537,600,000 股为基数"
     "向全体股东每10 股派发现金51 元人民币（含税），"
     "以资本公积金每10 股转增4 股。", [537600000]),
    ("以公司2025 年12 月31 日的总股本537,600,000 股为基数\n"
     "向全体股东每10 股派发现金51 元人民币（含税）", [537600000]),
    ("以公司2025年12月30日的总股本537,600,000股为基数向全体股东每10股派发现金51元。", []),
    ("以公司2026年12月31日的总股本537,600,000股为基数向全体股东每10股派发现金51元。", []),
    ("预计以公司2025年12月31日的总股本537,600,000股为基数向全体股东每10股派发现金51元。", []),
    ("以公司2025年12月31日的总股本53,760万股为基数向全体股东每10股派发现金51元。", []),
    ("以公司2025年12月31日的总股本537,600,000元为基数向全体股东每10股派发现金51元。", []),
    ("以2024年末总股本24,468,217,716股为基数，每10股派发现金股利10元。", []),
    ("以2025年末总股本2,446,821.77万股为基数，每10股派发现金股利10元。", []),
    ("以2025年末总股本24,468,217,716元为基数，每10股派发现金股利10元。", []),
    ("预计以2025年末总股本24,468,217,716股为基数，每10股派发现金股利10元。", []),
    ("以权益分派股权登记日总股本24,468,217,716股为基数，每10股派发现金股利10元。", []),
    ("以2025年末总股本100股为基数，每10股派发现金股利10元。\n"
     "以2025年末总股本100股为基数，每10股派发现金股利10元。", [100]),
    ("以2025年末总股本100股为基数，每10股派发现金股利10元。\n"
     "以2025年末总股本101股为基数，每10股派发现金股利10元。", [100, 101]),
])
def test_explicit_year_end_share_total_in_distribution_statement(
    text: str, expected: list[int],
) -> None:
    certifier, report = _native_note_report(text)
    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.SHARES_OUTSTANDING, FinancialStatementType.BALANCE_SHEET,
            "期末普通股股份总数",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )
    assert [match[3] for match in matches] == [Decimal(value) for value in expected]
    assert all(match[4] is FinancialUnit.SHARES for match in matches)
    assert all("年" in text[match[1]:match[2]] for match in matches)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param({}, True, id="dated-ordinary-share-structure"),
        pytest.param({"definition": ""}, False, id="missing-report-period-definition"),
        pytest.param(
            {"definition": "报告期、本报告期、本年度 指 2024年1月1日至2024年12月31日\n"},
            False, id="wrong-report-year",
        ),
        pytest.param(
            {"definition": "报告期、本报告期、本年度 指 2025年1月1日至2025年6月30日\n"},
            False, id="partial-year-definition",
        ),
        pytest.param(
            {"definition": (
                "报告期、本报告期、本年度 指 2025年1月1日至2025年12月31日\n"
                "报告期、本报告期、本年度 指 2025年1月1日至2025年12月31日\n"
            )},
            False, id="duplicate-report-period-definitions",
        ),
        pytest.param(
            {"definition": (
                "报告期、本报告期、本年度 指 2025年1月1日至2025年12月31日\n"
                "报告期、本报告期、本年度 指 2024年1月1日至2024年12月31日\n"
            )},
            False, id="conflicting-report-period-definitions",
        ),
        pytest.param(
            {"section": "第八节 公司治理及内部控制"}, False, id="wrong-section",
        ),
        pytest.param(
            {"share_scope": "一、优先股股本情况", "structure": "(一)优先股股本结构"},
            False, id="preferred-share-scope",
        ),
        pytest.param({"unit": "元"}, False, id="monetary-share-capital"),
        pytest.param({"unit": "万股"}, False, id="non-share-unit"),
        pytest.param({"period_columns": "期初"}, False, id="missing-closing-column"),
        pytest.param(
            {"quantity_columns": "数量 比例%"}, False, id="missing-closing-quantity-column",
        ),
        pytest.param(
            {"total_row": "总股本 457,525,000 - 5,000,000 -\n"},
            False, id="missing-closing-cell",
        ),
        pytest.param(
            {"total_row": "总股本 457,525,000 - 4,000,000 462,525,000 -\n"},
            False, id="inconsistent-share-movement",
        ),
        pytest.param({"total_row": ""}, False, id="total-only-after-table-boundary"),
    ],
)
def test_ordinary_share_structure_binds_unique_report_period_and_closing_column(
    changes: dict[str, str], expected: bool,
) -> None:
    content = {
        "definition": "报告期、本报告期、本年度 指 2025 年1 月1 日至2025 年12 月31 日\n",
        "section": "第六节 股份变动及股东情况",
        "share_scope": "一、普通股股本情况",
        "structure": "(一)普通股股本结构",
        "unit": "股",
        "period_columns": "期初                 期末",
        "quantity_columns": "数量 比例%          数量 比例%",
        "total_row": "总股本 457,525,000 - 5,000,000 462,525,000 -\n",
    }
    content.update(changes)
    # The 920599 original defines the report period on p6 and states ordinary
    # share quantities on p60; monetary registered capital is unrelated proof.
    share_text = (
        f"{content['section']}\n\n{content['share_scope']}\n\n{content['structure']}\n\n"
        f"单位：{content['unit']}\n\n{content['period_columns']}\n"
        "股份性质          本期变动\n"
        f"{content['quantity_columns']}\n\n"
        "无限售股份总数 340,579,743 74.44% 7,994,603 348,574,346 75.36%\n"
        "有限售股份总数 116,945,257 25.56% -2,994,603 113,950,654 24.64%\n"
        f"{content['total_row']}\n普通股股东人数 13,135\n\n"
        "股本结构变动情况：\n总股本 100 - 1 101 -\n"
        "注册资本（元）462,525,000\n"
    )
    page_texts = {
        6: content["definition"],
        60: share_text,
        79: "第八节 公司治理及内部控制\n普通股总股本（股）457,525,000\n"
            "总股本 452,525,000 - 5,000,000 457,525,000 -\n",
    }
    raw = {f"p{number}": text.encode("utf-8") for number, text in page_texts.items()}
    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=raw.__getitem__))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(
            page_id=f"p{number}", page_number=number, text_object_sha256=f"p{number}",
            extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False,
        )
        for number in page_texts
    ]))

    matches = certifier._exact_matches(
        report, _mapping(
            FinancialFieldCode.SHARES_OUTSTANDING, FinancialStatementType.BALANCE_SHEET,
            "期末普通股股份总数",
        ), date(2025, 12, 31), FinancialPeriodType.ANNUAL,
    )

    if not expected:
        assert matches == []
    else:
        assert len(matches) == 1
        page, start, end, value, unit = matches[0]
        assert page == "p60" and value == Decimal("462525000") and unit is FinancialUnit.SHARES
        quote = share_text[start:end]
        assert content["section"] in quote and "单位：股" in quote
        assert "总股本 457,525,000 - 5,000,000 462,525,000 -" in quote
        assert "股本结构变动情况" not in quote and "注册资本" not in quote


@pytest.mark.parametrize("mixed", [False, True])
def test_batch_extraction_reuses_verified_text_only_within_current_call(
    tmp_path: Path, mixed: bool,
) -> None:
    store = ObjectStore(tmp_path / "objects")
    if mixed:
        statement = (
            "合併及公司資產負債表\n2025年12月31日\n金額單位為人民幣元\n"
            "2025年12月31日合併 2024年12月31日合併 "
            "2025年12月31日公司 2024年12月31日公司\n"
            "資產總計 300 250 200 150\n負債合計 100 80 90 70\n"
        )
    else:
        statement = (
            "合并资产负债表\n2025年12月31日\n单位：元 币种：人民币\n"
            "项目 期末余额 期初余额\n资产总计 300 250\n负债合计 100 80\n"
        )
    notes = "以2025年末总股本100股为基数，每10股派发现金股利1元。"
    refs = [store.put_bytes(text.encode("utf-8")) for text in (statement, notes)]
    reads: Counter[str] = Counter()
    original_get = store.get_bytes

    def counted_get(digest: str) -> bytes:
        reads[digest] += 1
        return original_get(digest)

    certifier = FinancialPdfCertifier.__new__(FinancialPdfCertifier)
    certifier.objects = cast(ObjectStore, SimpleNamespace(get_bytes=counted_get))
    report = cast(OfficialFinancialReport, SimpleNamespace(pages=[
        SimpleNamespace(page_id=f"p{index}", page_number=index,
                        text_object_sha256=ref.sha256,
                        extraction_method=PageExtractionMethod.NATIVE_TEXT, ocr_applied=False)
        for index, ref in enumerate(refs, 1)
    ]))
    mappings = [
        _mapping(FinancialFieldCode.TOTAL_ASSETS, FinancialStatementType.BALANCE_SHEET,
                 "资产总计"),
        _mapping(FinancialFieldCode.TOTAL_LIABILITIES, FinancialStatementType.BALANCE_SHEET,
                 "负债合计"),
        _mapping(FinancialFieldCode.SHARES_OUTSTANDING, FinancialStatementType.BALANCE_SHEET,
                 "期末普通股股份总数"),
    ]
    period = date(2025, 12, 31)
    values, reasons = certifier.extract_values(
        report, period, FinancialPeriodType.ANNUAL, mappings,
    )
    assert not reasons
    assert [value for _, value, _ in values] == [Decimal(300), Decimal(100), Decimal(100)]
    assert reads == Counter({ref.sha256: 1 for ref in refs})
    # New invocations must verify the objects again rather than hide corruption
    # behind a long-lived cache. Only this isolated fixture is modified.
    refs[0].path.write_bytes(b"corrupted")
    with pytest.raises(StorageError):
        certifier.extract_values(report, period, FinancialPeriodType.ANNUAL, mappings)
    assert reads[refs[0].sha256] == 2


