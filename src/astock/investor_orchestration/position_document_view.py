"""Bounded, human-readable views of the canonical holding episode and its research."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

DIRECTIONS = {"BULLISH": "看多", "UNCHANGED": "维持不变", "BEARISH": "看空"}

_DIMENSIONS = (
    ("macro", "宏观与流动性"),
    ("policy", "政策"),
    ("fundamentals", "基本面与财务"),
    ("governance", "公司治理与内部人信号"),
    ("industry", "产业上下游、供应商与客户"),
    ("competitors", "竞品与行业相对位置"),
    ("valuation", "估值锚点"),
    ("technical", "日线与60分钟技术走势"),
)


def short(value: object, limit: int = 320) -> str:
    return " ".join(str(value).split())[:limit] if value is not None else ""


def _research_lines(research: dict[str, Any]) -> list[str]:
    return [
        f"{label}：{short(research[key])}"
        for key, label in (("investment_thesis", "投资逻辑"), ("why_now", "时点判断"))
        if research.get(key)
    ]


def _entry(item: dict[str, Any]) -> list[str]:
    snapshot = item["entry_snapshot"]
    baseline = item.get("research_baseline") or snapshot.get("formal_research") or {}
    entry_kind = item.get("entry_time_kind")
    entry_label = "转入记录" if entry_kind == "TRANSFER" else "实际首次买入"
    lines = [
        "### 静态建仓锚点（首次快照）",
        f"{entry_label}：{item.get('entry_trade_time') or '日期未核实'}；"
        f"初始数量 {item.get('entry_quantity') or '未核实'} 股，"
        f"记录价格 {item.get('entry_trade_price') or '未知'} 元。",
    ]
    price = snapshot.get("first_observed_price")
    if price and snapshot.get("first_observed_price_source") == "VALUATION":
        observed_at = snapshot["first_observed_price_as_of"]
        lines.append(f"首次记录时按持仓估值折算每股 {price} 元（{observed_at}）。")
    if baseline:
        source = "推荐建仓冻结" if item.get("baseline_kind") == "RECOMMENDATION" else "首次研判冻结"
        lines.append(f"基准来源：{source}；研判可知时间："
                     f"{baseline.get('knowledge_as_of') or baseline.get('as_of')}。")
        lines.extend(_research_lines(baseline))
        if baseline.get("triggers"):
            lines.append("冻结触发条件：" + short(baseline["triggers"], 960))
    else:
        lines.append("基准来源：等待首次完整研判。")
    return lines


def _current(item: dict[str, Any]) -> list[str]:
    research = item.get("current_research") or {}
    lines = [
        "### 当前状态快照",
        f"持有 {item['quantity']} 股；单位成本 {item['average_cost'] or '未知'} 元。",
    ]
    if item.get("coverage") == "UNAVAILABLE":
        lines.append("本次未能完整核实该账户，暂保留上次记录；不视为清仓。")
    if item.get("market_value") is not None:
        lines.append(f"已记录持仓市值 {item['market_value']} 元；"
                     f"按该估值折算每股 {item.get('price_from_valuation')} 元。")
        if at := item.get("valuation_as_of"):
            lines.append(f"估值行情时点：{at}。")
    else:
        lines.append("当前报价尚未核实。")
        if old := item.get("previous_close"):
            lines.append(f"上次可核验行情：{old['at']}，每股 {old['price']} 元。")
    lines.append(f"账户仓位：{item.get('weight') or '未核实'}；"
                 f"浮动盈亏：{item.get('unrealized_pnl') or '未核实'}。")
    if research:
        lines.append("最新复核")
        lines.extend(_research_lines(research))
    dimensions = {
        **research,
        "macro": research.get("macro") or item.get("current_market_regime"),
        "fundamentals": "；".join(
            filter(None, [research.get("fundamental"), research.get("financial_audit")])
        ),
        **item.get("dimension_updates", {}),
    }
    for key, label in _DIMENSIONS:
        lines.append(f"{label}：{short(dimensions.get(key)) or '待核实'}。")
    if item.get("technical_summary"):
        lines.extend(item["technical_summary"])
    calendar = item.get("calendar") or []
    events = "；".join(calendar) if calendar else "暂无已核实待办或近期落地节点"
    lines.append(f"催化剂日历：{events}。")
    baseline = item.get("research_baseline") or item["entry_snapshot"].get("formal_research") or {}
    triggers = research.get("triggers") or baseline.get("triggers") or "待核实"
    lines.append("多空量化触发条件：" + short(triggers, 960))
    if item.get("catalyst_note"):
        lines.append("近期催化剂复核：" + item["catalyst_note"]["text"])
    if item.get("decision_conditions"):
        lines.append("最新触发条件：" + short("；".join(item["decision_conditions"]), 640))
    if item.get("baseline_direction") in DIRECTIONS:
        lines.append("对照买入基准：" + DIRECTIONS[item["baseline_direction"]])
    for event in item.get("current_events", {}).values():
        lines.append("关注事项：" + short(event["summary"]))
    return lines


def render_active(state: dict[str, Any], as_of: str) -> str:
    lines = ["# 当前持仓", ""]
    for key in sorted(state["active"]):
        item = state["active"][key]
        lane = "实盘" if item["lane"] == "ACTUAL" else "模拟盘"
        name = item.get("display_name") or "名称待核实"
        lines += [f"## {short(name, 64)} · {item['instrument_id']} · {lane}", ""]
        lines += _entry(item) + [""] + _current(item) + ["", "### 有界追加区", "操作日志"]
        for row in item.get("operations", ()):
            action = {"BUY": "加仓", "SELL": "减仓", "DISTRIBUTION": "分红送股"}[row["action"]]
            detail = (f"到账 {row['cash']} 元，派股 {row['quantity']} 股"
                      if row["action"] == "DISTRIBUTION"
                      else f"{row['quantity']} 股，每股 {row.get('price') or '未知'} 元")
            lines.append(f"- {row['at']} {action}，{detail}。{short(row.get('reason'), 120)}")
        lines.append("结论变更记录")
        for row in item.get("conclusion_changes", ()):
            lines.append(f"- {row['at']} {row['direction']}，{short(row['reason'], 160)}")
        lines.append("")
    if not state["active"]:
        lines.append("当前没有已记录的持仓。")
    return "\n".join(lines)


def _rule_text(rule: dict[str, Any]) -> str:
    metric = {"LAST_PRICE": "价格", "RETURN_5D": "五日涨跌幅"}.get(str(rule.get("metric")))
    operators = {"GT": ">", "GE": "≥", "LT": "<", "LE": "≤"}
    comparison = operators.get(str(rule.get("comparison")))
    action = {"TRIM_REVIEW": "复核减仓", "ADD_REVIEW": "复核加仓", "REVIEW": "复核风险"}.get(
        str(rule.get("action")), "复核"
    )
    if not metric or not comparison or rule.get("threshold") is None:
        return ""
    return f"{metric} {comparison} {rule['threshold']} 时{action}"


def research_controls(payload, matching, review, narrative) -> dict[str, object]:
    result: dict[str, object] = {}
    portfolio = payload.get("portfolio") or {}
    result["recommended"] = bool(
        matching(portfolio.get("positions"))
        and (payload.get("publication") or {}).get("formal_recommendation_allowed")
    )
    if review:
        result["holding_reviewed"] = True
        result["holding_revision"] = review.get("portfolio_context_revision")
        result["position_id"] = review.get("position_id")
        result["holding_review_hash"] = review.get("source_object_hash")
        result["investment_thesis"] = review.get("thesis_strength_change", "")
        result["why_now"] = review.get("risk_change", "")
    plan = matching(payload.get("execution_plans"))
    conditions = []
    if plan:
        conditions.extend(plan.get("add_conditions", ()))
        conditions += [plan.get("valuation_exit_condition"), plan.get("time_stop_condition")]
        conditions.extend(plan.get("reduce_exit_conditions", ()))
        conditions.extend(plan.get("thesis_invalidation_conditions", ()))
        conditions.extend(_rule_text(rule) for rule in plan.get("monitor_rules", ()))
    if review:
        conditions.extend(review.get("reversal_conditions", ()))
    if narrative:
        conditions.extend(narrative.get("thesis_invalidation_conditions", ()))
    if conditions:
        parts = dict.fromkeys(short(v, 140) for v in conditions if v)
        result["triggers"] = "；".join(parts)[:960]
    return result


def governance_and_valuation(governance, valuation) -> dict[str, object]:
    result: dict[str, object] = {}
    if governance is not None:
        parts = []
        score = governance.get("governance_score")
        stability = governance.get("management_stability")
        if score is not None:
            parts.append(f"治理评分{score}/100")
        if isinstance(stability, str) and stability and not stability.isupper():
            parts.append(f"管理层稳定性：{stability}")
        flags = (
            governance.get("critical_veto_reasons")
            if governance.get("critical_veto") is True
            else governance.get("red_flags")
        )
        if isinstance(flags, list) and flags and isinstance(flags[0], str):
            prefix = (
                "重大治理否决："
                if governance.get("critical_veto") is True
                else "主要治理关注："
            )
            flag = flags[0] if not flags[0].isupper() else "已记录治理风险，需核查原披露"
            parts.append(prefix + flag)
        for key, label in (("insider_reductions", "内部人减持"), ("share_pledges", "股权质押"),
                           ("director_executive_changes", "高管人事")):
            check = governance.get("checks", {}).get(key)
            if isinstance(check, bool):
                observation = "有登记信号" if check else "本次未报告"
                parts.append(f"{label}：{observation}")
            elif isinstance(check, str) and not check.isupper():
                parts.append(f"{label}：{short(check, 90)}")
        if parts:
            result["governance"] = "；".join(parts)
    if valuation is not None and valuation.get("current_price") is not None:
        result["research_price"] = str(valuation["current_price"])
        amounts = [f"研究价 {valuation['current_price']} 元"]
        for key, label in (("margin_of_safety", "安全边际"), ("historical_percentile", "历史分位")):
            if valuation.get(key) is not None:
                amounts.append(f"{label} {Decimal(str(valuation[key])):.1%}")
        for scenario in valuation.get("scenarios", ()):
            label = {"BEAR": "悲观", "BASE": "基准", "BULL": "乐观"}.get(scenario.get("scenario"))
            if label and scenario.get("per_share_value") is not None:
                amounts.append(f"{label} {scenario['per_share_value']} 元")
        result["valuation"] = "；".join(amounts)
    return result
