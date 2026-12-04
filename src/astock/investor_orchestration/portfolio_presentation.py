"""Investor-facing portfolio tables derived from the verified recommendation receipt."""
from __future__ import annotations

from decimal import Decimal
from zoneinfo import ZoneInfo

from astock.schemas.full_research import (
    ChallengerAssessment,
    NewsEvent,
    PortfolioPositionPlan,
    RecommendationResearchReceipt,
    RecommendationValuationSnapshot,
    SourceFamily,
)
from astock.schemas.institutional_research import PriceAdmissionReasoning
from astock.schemas.portfolio import PortfolioRiskWindow
from astock.schemas.presentation import ResearchReportTable

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _number(value: Decimal | float | int | str | None, places: int = 4) -> str:
    if value is None:
        return "未能估计"
    rendered = f"{Decimal(str(value)):.{places}f}"
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _money(value: Decimal) -> str:
    # Reproduce the registered cash identity without rounding fractional fees at presentation.
    amount = format(value, "f")
    return amount.rstrip("0").rstrip(".") if "." in amount else amount


def _percent(value: Decimal | float | None) -> str:
    if value is None:
        return "未能估计"
    return _number(Decimal(str(value)) * 100) + "%"


def _quote_label(receipt: RecommendationResearchReceipt, position: PortfolioPositionPlan) -> str:
    execution = next((plan for plan in receipt.execution_plans
                      if plan.instrument_id == position.instrument_id), None)
    if execution is None:
        return "报价时点与来源未单独披露"
    valuation = next(v for v in receipt.valuations if v.instrument_id == position.instrument_id)
    anchors = [a for a in valuation.pressure_anchors if a.quote_price == position.reference_price
               and a.quote_observed_at == execution.quote_observed_at]
    hashes = {a.quote_source_object_hash for a in anchors}
    source = next((s for s in receipt.source_manifest
                   if s.family is SourceFamily.MARKET_PRICE and s.object_hash in hashes), None)
    provider = source.provider if source else "已封存估值报价，供应方未单独披露"
    if any(
        a.source_artifact_id.startswith("TushareMetricCapture:")
        and a.source_bindings[a.source_artifact_id] == a.quote_source_object_hash
        for a in anchors
    ):
        provider = "Tushare 日度指标"
    stamp = execution.quote_observed_at.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")
    if (not anchors and not execution.quote_fresh
            and execution.quote_observed_at == execution.quote_available_to_system_at):
        return f"市场观察时刻未披露；系统可得 {stamp}（上海） · {provider}"
    return f"市场观察 {stamp}（上海） · {provider}"


def _positions(receipt: RecommendationResearchReceipt) -> list[ResearchReportTable]:
    portfolio = receipt.portfolio
    audit = portfolio.allocation_audit
    count = audit.get("reference_count")
    reference = Decimal(1) / count if count else None
    shares_note = ("当前研究不授予即时下单权限，表内为规划股数；执行前需核实有效报价。"
                   if not receipt.publication.instant_trade_parameters_allowed
                   else "表内为模型规划数量，实际成交与研究配置分别记录。")
    holdings = []
    weights = []
    nominal = Decimal(0)
    continuous = audit.get("selected_target_budgets", {})
    for position in portfolio.positions:
        value = position.reference_price * position.target_shares
        nominal += value
        weight = value / portfolio.capital
        code = position.instrument_id
        holdings.append((
            code, str(position.target_shares), _number(position.reference_price),
            _number(value), _number(position.estimated_cost), _number(position.estimated_slippage),
        ))
        weights.append((
            code, _quote_label(receipt, position),
            _number(continuous[code]) if code in continuous else "旧版未记录",
            _percent(weight), _percent(position.target_weight),
            _number((weight - reference) * 100) if reference is not None else "未披露",
        ))
    notes = (shares_note, (
        f"规划本金 {_money(portfolio.capital)} 元 = 名义金额 {_money(nominal)} 元 + "
        f"估算费用 {_money(portfolio.estimated_transaction_cost)} 元 + 滑点 "
        f"{_money(portfolio.estimated_slippage)} 元 + 未配置资金 {_money(portfolio.cash)} 元。"
    ))
    weight_notes = ["连续目标是取整与余款回填前的现金预算；整手、费用和明确限制影响实际配置。"
                    "名义权重以证券市值除以原本金，资金占比另含费用和滑点。"]
    if reference is not None:
        weight_notes.append(f"等权参照为每只 1/{count}（{_percent(reference)}）；"
                            "偏离以实际名义权重减去该共同参照。")
    return [
        ResearchReportTable(
            heading="规划组合与资金核对", columns=("证券", "规划股数", "参考价（元）",
                "名义金额（元）", "费用（元）", "滑点（元）"),
            rows=tuple(holdings), notes=notes,
        ),
        ResearchReportTable(
            heading="报价来源与配置偏离", columns=("证券", "报价时点与来源", "连续目标（元）",
                "名义权重", "含费资金占比", "偏离等权（百分点）"),
            rows=tuple(weights), notes=tuple(weight_notes),
        ),
    ]


def _comparison(receipt: RecommendationResearchReceipt) -> ResearchReportTable | None:
    audit = receipt.portfolio.allocation_audit
    alternatives = audit.get("alternatives", [])
    if not alternatives or audit.get("selected_index") is None:
        return None
    labels: dict[int, list[str]] = {}

    def label(index: int | None, name: str) -> None:
        if index is not None:
            labels.setdefault(index, []).append(name)

    label(audit["selected_index"], "获选方案")
    label(audit.get("highest_nominal_deployment_index"), "已比较方案中名义投入最高")
    label(audit.get("highest_minimum_ticket_subset_index"), "首笔申报成本最高的子集")
    for security, pair in audit.get("security_comparisons", {}).items():
        label(pair["with"], f"含 {security}")
        label(pair["without"], f"排除 {security} 后重配")
    rows = []
    for index, names in labels.items():
        alt = alternatives[index]
        quantities = "、".join(f"{key} × {qty}" for key, qty in alt["quantities"].items())
        rows.append(("；".join(names), quantities, _number(alt["nominal_value"]),
                     _number(alt["fees"]), _number(alt["slippage"]), _number(alt["residual_cash"]),
                     _number(alt["distance"], 8)))
    count = audit["reference_count"]
    projection_checks = audit.get("projection_feasibility_checks")
    projection_count = "旧版未单列" if projection_checks is None else f"{projection_checks} 次"
    notes = (
        f"同一准入名册和本金下，检查 {audit['subsets_examined']}/{audit['subsets_total']} "
        f"个子集。候选与可追加性检查 {audit['quantity_vectors_checked']} 次；"
        f"预算投影可行性检查 {projection_count}。"
        f"验证 {audit['verified_maximal_candidates']} 个不能继续合法增持的候选。",
        f"准入 {audit['eligible_count']} 家，最多 {audit['max_count']} 只，共同参照 {count} 只。"
        f"L2 为各名义权重与 1/{count} 偏差平方及余款占比平方之和的平方根；"
        "未用参照名额按零权重处理。数值越小，配置越接近满额等权参照。",
        "各行使用同一报价与费用；剔除标的后重新分配描述名册敏感性。"
        "比较范围限于已核可行方案，没有全局最优保证。",
    )
    return ResearchReportTable(
        heading="离散配置的取舍与敏感性", columns=("对照", "规划股数", "名义金额（元）",
            "费用（元）", "滑点（元）", "余款（元）", "L2 距离"),
        rows=tuple(rows), notes=notes,
    )


def _risk_basis(receipt: RecommendationResearchReceipt) -> str:
    audit = receipt.risk_audit
    label = {"PRICE_ONLY": "价格收益，不计分红",
             "VERIFIED_GROSS_TOTAL_RETURN": "已验证全收益"}.get(
                 audit.return_basis or "", "收益口径未披露")
    text = f"基准 {audit.benchmark_symbol or '未披露'}，{label}。"
    if audit.benchmark_symbol == "000300" and "PRICE_ONLY_FALLBACK" in audit.diagnostic_codes:
        text += "原请求的沪深300全收益基准 H00300 未满足验证要求，采用价格指数 000300。"
    return text


def _window_coverage(windows: list[PortfolioRiskWindow]) -> ResearchReportTable:
    rows = []
    for w in windows:
        missing = "；".join(f"{'基准' if code == 'BENCHMARK' else code}：{'、'.join(days)}"
                           for code, days in w.missing_sessions_by_asset.items() if days)
        rows.append((str(w.target_sessions), f"{w.start_session} 至 {w.end_session}",
                     str(w.valid_return_count), str(w.benchmark_pair_count), str(w.es_tail_count),
                     "完整" if w.path_complete else "不完整", missing or "无",
                     f"{w.lost_adjacent_edges_count} / {w.excluded_gap_returns_count}"))
    return ResearchReportTable(
        heading="风险样本与缺日",
        columns=("目标会话", "窗口首末交易日", "组合日收益数", "Beta 配对数",
            "ES 实际尾点", "路径", "缺报价日期", "丢失相邻边 / 跨期数"),
        rows=tuple(rows), notes=("ES 取 5% 分位以下及等于分位点的全部实际尾部观测。"
                                "缺报价本身不能证明停牌，跨期收益不摊平或填零。",),
    )


def _risk_tables(receipt: RecommendationResearchReceipt) -> list[ResearchReportTable]:
    windows = [w for w in receipt.risk_audit.risk_windows if w.target_sessions in (250, 500)]
    if not windows:
        if not receipt.portfolio.positions:
            return []
        risk = receipt.risk_audit
        return [ResearchReportTable(
            heading="实际规划组合的历史风险", columns=("窗口", "波动率（年化）", "Beta",
                "单日95% ES", "最大回撤代理"),
            rows=(("原回执汇总", _percent(risk.expected_volatility), _number(risk.portfolio_beta),
                   _percent(risk.expected_shortfall), _percent(risk.max_drawdown_proxy)),),
            notes=("原回执没有独立冻结250/500会话窗口的样本数、尾点与逐日覆盖。",),
        )]
    tables = [ResearchReportTable(
        heading="实际规划组合的历史风险", columns=("目标会话", "波动率（年化）", "Beta",
            "单日95% ES", "最大回撤"),
        rows=tuple((str(w.target_sessions), _percent(w.annualized_volatility),
                    _number(w.beta_to_benchmark), _percent(w.historical_cvar_95),
                    _percent(w.max_drawdown)) for w in windows),
        notes=(_risk_basis(receipt),
               "按规划名义权重计算恒定权重组合；历史结果不代表未来损失上限。"),
    ), _window_coverage(windows)]
    gaps = [(str(w.target_sessions), g.asset, g.start_session, g.end_session, str(g.span_sessions),
             _percent(g.cumulative_return)) for w in windows for g in w.gap_returns]
    if gaps:
        tables.append(ResearchReportTable(
            heading="跨期报价变动", columns=("目标会话", "证券", "前次报价日", "后次报价日",
                "跨越会话", "期间累计变动"), rows=tuple(gaps),
        ))
    pairs = [row for w in windows for row in _conditional_rows(w)]
    if pairs:
        tables.append(ResearchReportTable(
            heading="市场下跌日的相关性", columns=("目标会话", "基准日收益条件", "组合有效日",
                "配对证券", "配对有效日", "条件相关", "样本提示"), rows=tuple(pairs),
            notes=("组合有效日只计组合与基准均可对齐且满足基准跌幅条件的日子；"
                   "每对证券使用各自可核样本。",),
        ))
    contributions = [(str(w.target_sessions), code, _percent(value)) for w in windows
                     for code, value in w.signed_risk_contributions.items()]
    if contributions:
        tables.append(ResearchReportTable(
            heading="组合方差贡献", columns=("目标会话", "证券", "有符号贡献占比"),
            rows=tuple(contributions),
            notes=("按持仓权重和协方差分解，负值代表抵消部分组合方差。",),
        ))
    return tables


def _conditional_rows(window: PortfolioRiskWindow) -> list[tuple[str, ...]]:
    rows = []
    for key, correlation in window.conditional_correlations.items():
        left, right = key.split(":")
        count = window.conditional_pair_sample_counts.get("|".join(sorted((left, right))))
        rows.append((str(window.target_sessions), f"低于 {_percent(window.downside_threshold)}",
                     str(len(window.market_down_dates)), f"{left} / {right}",
                     str(count) if count is not None else "未披露", _number(correlation),
                     "样本较少" if window.conditional_sample_unstable else "见配对有效日"))
    return rows


def _announcement_identities(instrument_id: str) -> set[str]:
    """Honor the issuer's frozen exchange when matching announcement identifiers."""
    if ":" in instrument_id:
        market, symbol = instrument_id.split(":", 1)
    elif "." in instrument_id:
        symbol, market = instrument_id.rsplit(".", 1)
    else:
        return {instrument_id}
    aliases = {"XSHG": ("XSHG", "SSE", "SH"), "XSHE": ("XSHE", "SZSE", "SZ"),
               "BJSE": ("BJSE", "BSE", "BJ")}.get(market, ())
    if not aliases:
        return {instrument_id}
    return {symbol, *(f"{name}:{symbol}" for name in aliases),
            *(f"{symbol}.{name}" for name in aliases)}


def economic_event_labels(
    events: tuple[NewsEvent, ...], *, valuation: RecommendationValuationSnapshot,
    issuer_id: str | None, investment_thesis: str, why_now: str,
    challenger: ChallengerAssessment | None, price_reasoning: PriceAdmissionReasoning | None,
) -> tuple[str, ...]:
    """Promote same-issuer announcements actually cited by the owner, bear or committee."""
    judgments = [investment_thesis, why_now]
    if challenger is not None:
        judgments.append(challenger.market_may_be_right_because)
    if price_reasoning is not None:
        judgments.extend((price_reasoning.decision_reason, price_reasoning.attack.argument))
    issuer = (valuation.pressure_anchors[0].instrument_id if valuation.pressure_anchors
              else issuer_id or valuation.instrument_id)
    identities = _announcement_identities(issuer)
    labels = []
    for event in events:
        if event.instrument_id not in identities:
            continue
        title = event.summary.partition("原件：")[0].split("。")[0].strip()
        url = event.source_id if event.source_id.startswith(("https://", "http://")) else ""
        anchors = tuple(item for item in (title, url, event.pricing_basis) if item)
        referenced = any(anchor in statement for anchor in anchors for statement in judgments)
        if not title or not referenced:
            continue
        # The judgment already supplies the economic interpretation; link the original
        # announcement once without repeating unreviewed PDF tables or administrative detail.
        labels.append(f"{event.event_timestamp:%Y-%m-%d}《{title}》" + (f" {url}" if url else ""))
    return tuple(dict.fromkeys(labels))


def portfolio_report_tables(
    receipt: RecommendationResearchReceipt,
) -> tuple[ResearchReportTable, ...]:
    tables = _positions(receipt) if receipt.portfolio.positions else []
    comparison = _comparison(receipt)
    if comparison:
        tables.append(comparison)
    tables.extend(_risk_tables(receipt))
    return tuple(tables)
