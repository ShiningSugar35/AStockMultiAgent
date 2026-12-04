"""Deterministic public-answer projection over authenticated domain results.

Registration authenticates bytes, not the meaning of arbitrary prose. This
module has no free-text draft input. Publication can reproduce the answer from
its request, preflight and coverage, and reject any changed public field.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.documents.block_repository import DocumentBlockRepository
from astock.documents.page_repository import DocumentPageRepository
from astock.documents.repository import DocumentRepository
from astock.evidence.repository import EvidenceRepository
from astock.investor_orchestration.domain_contracts import uses_current_research_evidence
from astock.investor_orchestration.models import (
    CapabilityCoverageReceipt,
    CapabilityExecutionPlan,
    CapabilityRunStatus,
    InvestorAnswerDraft,
    InvestorRequestEnvelope,
    InvestorSessionPreflightReceipt,
    RequestIntent,
)
from astock.investor_orchestration.output_validation import RegisteredOutputVerifier, output_model
from astock.investor_orchestration.portfolio_presentation import (
    economic_event_labels,
    portfolio_report_tables,
)
from astock.investor_orchestration.utils import content_hash, utc_now
from astock.research.capital_privacy import (
    CapitalDisclosureError,
    requested_personal_detail_categories,
)
from astock.research.presentation import audit_public_answer, public_research_narrative
from astock.schemas.committee import DecisionPack
from astock.schemas.entry_quality import EntryQualityState
from astock.schemas.evidence import Evidence
from astock.schemas.external_accounts import ExternalAccountOperationReceipt
from astock.schemas.full_research import RecommendationResearchReceipt
from astock.schemas.institutional_research import (
    InstitutionalDecisionContext,
    PriceAdmissionReasoning,
    ValuationPack,
)
from astock.schemas.paper import (
    PaperOperationReport,
    PaperPreparationReceipt,
    PortfolioNAV,
    ReplayExecutionReport,
)
from astock.schemas.presentation import (
    ConclusionStrength,
    ResearchNarrativeBundle,
    ResponseTaskType,
)
from astock.schemas.research_team import ResearchRoleOutput

PROJECTION_POLICY = "verified-investor-answer-projection-v1"
_LOCAL = frozenset(
    {
        "REQUEST_TIME",
        "ENTITY_IDENTITY",
        "SESSION_PREFLIGHT",
        "MARKET_REGIME",
        "SUBJECT_REGISTRY",
        "RESPONSE_GATEWAY",
    }
)
_ENTRY_QUALITY_PUBLIC_TEXT = {
    EntryQualityState.ATTRACTIVE_DISLOCATION: "中长期价格位置较低，且已有企稳迹象",
    EntryQualityState.BASE_BUILDING: "处于中低位筑底区间",
    EntryQualityState.TREND_CONFIRMED: "趋势已经确认，但并非绝对低位",
    EntryQualityState.FALLING_KNIFE_RISK: "价格虽低，但下跌趋势尚未充分企稳",
    EntryQualityState.EXTENDED: "趋势偏强，但相对中期位置已经明显延伸",
    EntryQualityState.NEUTRAL: "价格位置与趋势处于中性区间",
    EntryQualityState.INSUFFICIENT_HISTORY: "可验证的价格位置历史不足",
}


@dataclass(frozen=True)
class VerifiedInputs:
    request: InvestorRequestEnvelope
    preflight: InvestorSessionPreflightReceipt
    coverage: CapabilityCoverageReceipt
    outputs: dict[str, tuple[BaseModel, ...]]
    artifact_ids: tuple[str, ...]
    input_hashes: tuple[str, ...]


def _decimal(value: Decimal | int | float) -> str:
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("public numbers must be finite")
    rendered = format(result.quantize(Decimal("0.01")), "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _risk_estimate(value: Decimal | None, *, percent: bool = False) -> str:
    if value is None:
        return "未能估计"
    return f"{_decimal(value * 100)}%" if percent else _decimal(value)


def _code(value: str) -> str:
    market_names = {"XSHG": "沪市", "XSHE": "深市", "BJSE": "北交所"}
    if ":" in value:
        market, symbol = value.split(":", 1)
    elif "." in value:
        symbol, market = value.rsplit(".", 1)
    else:
        market, symbol = "", value
    if market and market not in market_names:
        raise ValueError("public security identity has an unsupported explicit market")
    if len(symbol) != 6 or not symbol.isascii() or not symbol.isdigit():
        raise ValueError("public security identity is not a resolved A-share code")
    return market_names.get(market, "") + symbol


def _text(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("a required domain narrative is unavailable")
    return value.strip()


def _unique(values: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(value for value in values if value))


@dataclass(frozen=True)
class _FullResearchPublicIndex:
    valuations: dict[str, Any]
    executions: dict[str, Any]
    rankings: dict[str, Any]
    narratives: dict[str, Any]
    industries: dict[str, Any]
    challengers: dict[str, Any]


def _full_research_receipt(inputs: VerifiedInputs) -> RecommendationResearchReceipt:
    receipts = inputs.outputs.get("FULL_RESEARCH_GATE", ())
    if len(receipts) != 1 or not isinstance(receipts[0], RecommendationResearchReceipt):
        raise ValueError("full research decision requires one sealed recommendation receipt")
    receipt = receipts[0]
    if not receipt.publication.formal_recommendation_allowed:
        raise ValueError("full research receipt did not pass publication")
    return receipt


def _full_research_index(receipt: RecommendationResearchReceipt) -> _FullResearchPublicIndex:
    return _FullResearchPublicIndex(
        valuations={item.instrument_id: item for item in receipt.valuations},
        executions={item.instrument_id: item for item in receipt.execution_plans},
        rankings={item.instrument_id: item for item in receipt.candidate_rankings},
        narratives={item.instrument_id: item for item in receipt.candidate_narratives},
        industries={item.industry_id: item for item in receipt.industries},
        challengers={item.instrument_id: item for item in receipt.challengers},
    )


def _full_research_base_reasons(receipt: RecommendationResearchReceipt) -> list[str]:
    assumptions = receipt.request_contract.portfolio_assumptions
    portfolio = receipt.portfolio
    base: list[str] = []
    origins = {
        "CURRENT_USER": "本轮给出",
        "RECENT_HISTORY": "沿用最近已记录值",
        "DEFAULT": "采用模型默认假设",
    }
    capital_origin = (
        origins.get(assumptions.capital_source.value, "组合规划假设")
        if assumptions.capital_source is not None
        else "组合规划假设"
    )
    base.append(
        f"本轮按本金{_decimal(assumptions.capital_rmb)}元（{capital_origin}）进行组合规划。"
    )
    if assumptions.target_annual_return is not None:
        target_origin = (
            origins.get(assumptions.target_annual_return_source.value, "组合规划假设")
            if assumptions.target_annual_return_source is not None
            else "组合规划假设"
        )
        base.append(
            f"目标年化{_decimal(assumptions.target_annual_return * 100)}%（{target_origin}），"
            "用于评估配置和收益路径，不构成收益承诺。"
        )
        if portfolio.annual_profit_target is not None:
            base.append(f"对应全年目标盈利约{_decimal(portfolio.annual_profit_target)}元。")
    base.append(
        f"宏观环境：{_text(receipt.macro.macro_regime)}；流动性：{_text(receipt.macro.liquidity_regime)}；"
        f"风险偏好：{_text(receipt.macro.risk_appetite)}。"
    )
    if portfolio.target_horizon_months is not None and portfolio.target_horizon_return is not None:
        base.append(
            f"按可核实的共同研究期限{_decimal(portfolio.target_horizon_months)}个月折算，"
            f"目标回报约{_decimal(portfolio.target_horizon_return * 100)}%。"
        )
    elif assumptions.target_annual_return is not None:
        base.append(
            f"计划持有期限为{assumptions.horizon_min_months}-{assumptions.horizon_max_months}个月；"
            "估值回报期限尚未统一，因此只展示情景收益率，不直接判断目标年化能否达到。"
        )
    else:
        base.append(
            f"计划持有{assumptions.horizon_min_months}-{assumptions.horizon_max_months}个月，本轮未设年化目标。"
        )
    base.extend(assumptions.expectation_notes)
    return base


def _holding_review_fields(
    receipt: RecommendationResearchReceipt,
    *,
    requested_details: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str], list[str], list[str]]:
    reasons: list[str] = []
    risks: list[str] = []
    actions: list[str] = []
    conditions: list[str] = []
    labels = {
        "HOLD": "继续持有",
        "ADD": "按条件加仓",
        "TRIM": "按条件减仓",
        "EXIT": "按条件退出",
        "REVIEW": "先复核，暂不机械调整",
    }
    for review in receipt.holding_reviews:
        code = _code(review.instrument_id)
        quantity = (
            f"，当前数量{_decimal(review.current_quantity)}股"
            if "holding_quantity" in requested_details and review.current_quantity is not None
            else ""
        )
        weight = (
            f"，当前仓位{_decimal(review.current_weight * 100)}%"
            if review.current_weight is not None
            else ""
        )
        confidence = _decimal(review.action_confidence * 100)
        reasons.append(
            f"{code}持仓复核：投资逻辑{_text(review.thesis_strength_change)}，"
            f"风险变化{_text(review.risk_change)}，置信度{confidence}%{weight}{quantity}。"
        )
        action = labels[review.recommended_action]
        detail = ""
        if review.target_weight_lower is not None and review.target_weight_upper is not None:
            detail += (
                f"，目标权重{_decimal(review.target_weight_lower * 100)}%-"
                f"{_decimal(review.target_weight_upper * 100)}%"
            )
        if review.target_quantity_min is not None and review.target_quantity_max is not None:
            detail += f"，目标数量{review.target_quantity_min}-{review.target_quantity_max}股"
        actions.append(f"{code}：{action}{detail}。")
        if review.risk_change not in {"UNCHANGED", "LOWER"}:
            risks.append(f"{code}持仓风险状态：{_text(review.risk_change)}。")
        conditions.extend(f"{code}执行前提：{_text(value)}" for value in review.preconditions)
        conditions.extend(f"{code}反转条件：{_text(value)}" for value in review.reversal_conditions)
        conditions.extend(
            f"{code}下次复核：{_text(value)}" for value in review.next_review_conditions
        )
    return reasons, risks, actions, conditions


def _full_research_no_buy(
    receipt: RecommendationResearchReceipt,
    reasons: list[str],
    *,
    requested_details: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    watch = "、".join(
        _code(instrument)
        for instrument, rejection_reasons in sorted(receipt.rejected_candidates.items())
        if set(rejection_reasons) == {"COMMITTEE_WATCH"}
    )
    rejected = "、".join(
        _code(instrument)
        for instrument, rejection_reasons in sorted(receipt.rejected_candidates.items())
        if set(rejection_reasons) != {"COMMITTEE_WATCH"}
    )
    if watch:
        reasons.append(
            f"重点观察：{watch}；研究逻辑尚未转化为当前组合仓位，继续等待估值、安全边际或入场条件改善。"
        )
    if rejected:
        reasons.append(f"暂不考虑：{rejected}；至少一项估值、质量、治理、证据或组合约束未达标。")
    holding_reasons, holding_risks, holding_actions, holding_conditions = _holding_review_fields(
        receipt, requested_details=requested_details
    )
    reasons.extend(holding_reasons)
    risks = list(holding_risks)
    risks.append("保留现金同样是组合决策；后续估值、基本面或市场状态变化后需要重新评估。")
    conditions = list(holding_conditions)
    conditions.append("出现新的合格候选，或现有候选安全边际与证据置信度显著改善时重新构建组合。")
    conclusion = (
        "完整研究后当前没有新增买入标的；现有持仓处置已按持仓复核结果纳入本次决策。"
        if receipt.holding_reviews
        else f"本次不建仓，组合保留现金{_decimal(receipt.portfolio.cash)}元。"
    )
    return {
        "conclusion": conclusion,
        "reasons": _unique(reasons),
        "risks": _unique(risks),
        "actions": _unique(holding_actions),
        "change_conditions": _unique(conditions),
    }


def _position_sizing_reason(position: Any) -> str:
    sizing = position.sizing
    budget = _decimal(sizing.budget_before_rounding)
    cost = _decimal(position.estimated_cost + position.estimated_slippage)
    if sizing.allocation_mode == "FULL_INVESTMENT":
        basis = (
            "依据已通过公司质量和独立评审的候选均分预算，不使用未经量化的 Kelly 收益输入；"
            if sizing.allocation_basis == "EQUAL_BUDGET_QUALIFIED_CANDIDATES" else ""
        )
        return (
            f"{_code(position.instrument_id)}按整笔本金全部投资的目标配置，{basis}"
            f"取整前预算{budget}元。按参考价{_decimal(position.reference_price)}元和申报单位计算，"
            f"最终研究配置{_decimal(position.target_amount)}元，占本金"
            f"{_decimal(position.target_weight * 100)}%，已含估算费用和滑点{cost}元。"
        )
    return (
        f"{_code(position.instrument_id)}按悲观、基础、乐观三种估值假设测算，情景凯利仓位为"
        f"{_decimal(sizing.scenario_kelly_weight * 100)}%，取其"
        f"{_decimal(sizing.kelly_fraction * 100)}%，再受分散度、行业余量和入场风险约束。"
        f"取整前预算{budget}元，估算费用和滑点{cost}元。情景权重为研究假设。"
    )


def _position_reasons(index: _FullResearchPublicIndex, position: Any) -> list[str]:
    instrument = position.instrument_id
    valuation = index.valuations[instrument]
    ranking = index.rankings[instrument]
    narrative = index.narratives[instrument]
    industry = index.industries[ranking.industry_id]
    values = [
        f"{_code(instrument)}投资逻辑：{_text(narrative.investment_thesis)}",
        f"{_code(instrument)}为什么是现在：{_text(narrative.why_now)}",
        f"{_code(instrument)}行业观察："
        + ("处于行业周期中段" if industry.cycle_phase == "MID_CYCLE"
           else _text(industry.cycle_phase)),
    ]
    if valuation.qualitative_basis is not None:
        basis = valuation.qualitative_basis
        values.append(
            f"{_code(instrument)}采用定性研究：{_text(basis.method)}；"
            f"参考价格{_decimal(valuation.current_price)}元。{_text(basis.rationale)}"
        )
        values.append(
            f"{_code(instrument)}尚未给出可信目标价、预期收益及安全边际："
            + "；".join(_text(reason) for reason in basis.quantitative_limitations)
            + "。"
        )
    else:
        scenarios = {item.scenario: item for item in valuation.scenarios}
        assert valuation.expected_return_mean is not None and valuation.margin_of_safety is not None
        values.append(
            f"{_code(instrument)}：参考价格{_decimal(valuation.current_price)}元；"
            f"悲观/基础/乐观合理价值分别为{_decimal(scenarios['BEAR'].per_share_value)}/"
            f"{_decimal(scenarios['BASE'].per_share_value)}/{_decimal(scenarios['BULL'].per_share_value)}元；"
            f"期望收益{_decimal(valuation.expected_return_mean * 100)}%，"
            f"安全边际{_decimal(valuation.margin_of_safety * 100)}%，"
            f"证据置信度{_decimal(ranking.evidence_confidence * 100)}%。"
        )
    if position.sizing is not None:
        values.append(_position_sizing_reason(position))
    if valuation.entry_quality_state is not None:
        entry_text = _ENTRY_QUALITY_PUBLIC_TEXT[valuation.entry_quality_state]
        score = (
            f"，入场位置评分{_decimal(valuation.entry_quality_score * 100)}/100"
            if valuation.entry_quality_score is not None
            else ""
        )
        values.append(
            f"{_code(instrument)}入场位置：{entry_text}{score}；该判断只用于建仓节奏。"
        )
    return values


def _position_risks(index: _FullResearchPublicIndex, position: Any) -> list[str]:
    instrument = position.instrument_id
    narrative = index.narratives[instrument]
    challenger = index.challengers.get(instrument)
    if challenger is None:
        raise ValueError("BUY candidate lacks its independent challenger")
    risks = dict.fromkeys(_text(value) for value in narrative.primary_risks)
    rebuttal = _text(challenger.market_may_be_right_because)
    risks.pop(rebuttal, None)
    values = [f"{_code(instrument)}主要风险：{value}" for value in risks]
    downside = (
        f"最大合理下行{_decimal(challenger.maximum_reasonable_downside * 100)}%。"
        if challenger.maximum_reasonable_downside is not None
        else "下行幅度尚无法可信量化，以下反证条件触发重新评估。"
    )
    values.append(
        f"{_code(instrument)}反方：{_text(challenger.market_may_be_right_because)}；{downside}"
    )
    if challenger.qualitative_basis is not None:
        other_risks = dict.fromkeys(_text(risk) for risk in challenger.qualitative_basis.risks)
        values.extend(f"{_code(instrument)}主要风险：{risk}" for risk in other_risks
                      if risk != rebuttal and risk not in risks)
    return values


def _verify_citation_excerpt(item: Evidence, state: StateStore, objects: ObjectStore) -> None:
    if item.page_id:
        unit = DocumentPageRepository(state).get_page_by_id(item.page_id)
    else:
        unit = DocumentBlockRepository(state).get_block_by_id(item.block_id or "")
    if unit is None or (unit.document_id, unit.snapshot_id, unit.parser_version) != (
        item.document_id, item.snapshot_id, item.locator.parser_version,
    ):
        raise ValueError("argument evidence does not identify its registered source unit")
    source = objects.get_bytes(unit.text_object_sha256).decode("utf-8")
    excerpt = source[item.locator.char_start:item.locator.char_end].encode("utf-8")
    if not excerpt or objects.get_bytes(item.excerpt_object_sha256) != excerpt:
        raise ValueError("argument excerpt differs from its exact registered source span")


def _claim_citations(
    code: str, evidence_ids: tuple[str, ...], state: StateStore, objects: ObjectStore,
) -> list[str]:
    evidence_repo = EvidenceRepository(state)
    documents = DocumentRepository(state)
    citations = []
    for identifier in evidence_ids:
        item = evidence_repo.get_evidence(identifier)
        if item is None or item.fact_status.value in {"UNVERIFIED", "CONFLICTED"}:
            raise ValueError("frozen argument lacks verified source evidence")
        doc = documents.get_model(item.document_id)
        if (doc is None or code not in doc.company_ids
                or item.excerpt_sha256 != item.excerpt_object_sha256):
            raise ValueError("argument evidence issuer or excerpt binding mismatch")
        _verify_citation_excerpt(item, state, objects)
        where = (f"PDF物理页{item.locator.page_number}" if item.locator.page_number
                 else f"段落{item.locator.block_index}")
        # Physical page/block already identifies the verified excerpt. OCR-derived section
        # paths can be incomplete headings or unattached figures from an unrelated table.
        citations.append(
            f"{code} {doc.publisher}《{doc.title}》，{doc.published_at.date()}，"
            f"{where} {doc.source_url}"
        )
    return list(dict.fromkeys(citations))


def _registered_price_judgments(
    receipt: RecommendationResearchReceipt, state: StateStore, objects: ObjectStore,
) -> dict[str, tuple[PriceAdmissionReasoning | None, set[str]]]:
    """Check public claims against independently registered committee and valuation inputs once."""
    decisions: dict[str, PriceAdmissionReasoning | None] = {}
    anchors: dict[str, set[str]] = {}
    for artifact_id, digest in receipt.input_artifact_hashes.items():
        kind = artifact_id.partition(":")[0]
        if kind not in {"DecisionPack", "ValuationPack"}:
            continue
        record = state.artifact_record(artifact_id)
        if not record or record["type"] != kind or record["object_hash"] != digest:
            raise ValueError("public price judgment source is not the frozen registered version")
        data = objects.get_bytes(digest)
        if kind == "DecisionPack":
            decision = DecisionPack.model_validate_json(data)
            decisions[decision.company_id] = decision.price_reasoning
        else:
            valuation = ValuationPack.model_validate_json(data)
            anchors[valuation.company_id] = {
                anchor.anchor_id for anchor in valuation.pressure_anchors
            }
    return {code: (judgment, anchors.get(code, set())) for code, judgment in decisions.items()}


_DATED_CLOSE = re.compile(r"(?:\d{4}年)?\d{1,2}月\d{1,2}日收盘(?:价)?\s*\d+(?:\.\d+)?元")


def _priced_case_reasons(
    index: _FullResearchPublicIndex,
    code: str, funded: bool,
) -> list[str]:
    narrative = index.narratives[code]
    ranking = index.rankings[code]
    label = "未获准入"
    if funded:
        label = "配置"
    elif ranking.eligible:
        label = "准入后未配置"
    elif set(ranking.rejection_reasons) == {"COMMITTEE_WATCH"}:
        label = "观察"
    reasons = [f"{_code(code)}（{label}）：{_text(narrative.investment_thesis)}"]
    # Earlier qualitative research sometimes quotes a previous close. Bind that amount
    # to its explicit historical date; use the pressure anchor for the current quote.
    basis = index.valuations[code].qualitative_basis
    prior = _DATED_CLOSE.search(basis.rationale) if basis else None
    if prior:
        pressure = next(a for a in index.valuations[code].pressure_anchors
                        if a.anchor_id == narrative.price_reasoning.anchor_id)
        reasons.append(
            f"{_code(code)}旧研究底稿：{prior.group()}；本轮采用"
            f"{pressure.quote_observed_at:%Y-%m-%d}观察价{_decimal(pressure.quote_price)}元。"
        )
    return list(dict.fromkeys(reasons))


def narrative_from_receipt(
    receipt: RecommendationResearchReceipt, *, state: StateStore | None = None,
    objects: ObjectStore | None = None,
) -> ResearchNarrativeBundle:
    """Lock one portfolio research text from the frozen role judgments and actual selection."""
    index = _full_research_index(receipt)
    positions = {position.instrument_id: position for position in receipt.portfolio.positions}
    selected = list(positions)
    headline = (
        f"本次研究的模型组合配置{len(selected)}只标的："
        f"{'、'.join(_code(code) for code in selected)}。"
        if selected else "本次组合没有新增建仓标的。"
    )
    reasons: list[str] = []
    risks: list[str] = []
    conditions: list[str] = []
    prices: list[str] = []
    cites: list[str] = []
    registered = None
    if state is not None and objects is not None and any(
        item.price_reasoning for item in index.narratives.values()
    ):
        registered = _registered_price_judgments(receipt, state, objects)
    for code, narrative in index.narratives.items():
        reasoning = narrative.price_reasoning
        if code not in positions and reasoning is None:
            continue
        if reasoning:
            reasons.extend(_priced_case_reasons(index, code, code in positions))
        elif code in positions:
            position = positions[code]
            reasons.append(" ".join(_position_reasons(index, position)))
            risks.append(" ".join(_position_risks(index, position)))
        else:
            label = ("符合研究准入、本次未配置" if index.rankings[code].eligible
                     else "本次未获新增资本准入")
            reasons.append(
                f"{_code(code)}{label}。{_text(narrative.investment_thesis)} "
                f"{_text(narrative.why_now)}"
            )
        position = positions.get(code)
        rule = position.declaration_rule if position else None
        labels = economic_event_labels(
            receipt.news_events, valuation=index.valuations[code],
            issuer_id=rule.instrument_id if rule else None,
            investment_thesis=narrative.investment_thesis,
            why_now=narrative.why_now, challenger=index.challengers.get(code),
            price_reasoning=reasoning,
        )
        reasons.extend(f"{_code(code)}论证涉及公告：{label}" for label in labels)
        if reasoning:
            if registered is not None:
                judgment, anchors = registered.get(code, (None, set()))
                if judgment != reasoning or reasoning.anchor_id not in anchors:
                    raise ValueError("public claim differs from the frozen committee or valuation")
            valuation = index.valuations[code]
            pressure = next(
                (a for a in valuation.pressure_anchors if a.anchor_id == reasoning.anchor_id), None,
            )
            if (pressure is None or pressure.instrument_id.split(":")[-1] != code.split(":")[-1]
                    or reasoning.attack.challenged_assumption != pressure.assumption
                    or reasoning.attack.challenged_price_change_ratio
                    != pressure.price_change_ratio):
                raise ValueError("frozen narrative response and price assumption do not match")
            prices.append(f"{_code(code)}价格要求：{reasoning.price_requirement} "
                          f"条件价格{_decimal(pressure.conditional_price)}元，"
                          f"相对现价{_decimal(pressure.price_change_ratio * 100)}%。")
            disposition = "采纳" if reasoning.attack_disposition == "ACCEPT" else "回应并驳回"
            risks.append(f"{_code(code)}反方：{reasoning.attack.argument} "
                         f"投委会{disposition}：{reasoning.decision_reason}")
            conditions.append(f"{_code(code)}重新评估条件：{reasoning.reconsider_if}")
            displayed = {_text(reasoning.attack.argument), _text(reasoning.decision_reason)}
            risks.extend(
                f"{_code(code)}主要风险：{risk}"
                for risk in dict.fromkeys(map(_text, narrative.primary_risks))
                if risk not in displayed
            )
            if state is not None and objects is not None:
                cites.extend(_claim_citations(code, reasoning.attack.evidence_ids, state, objects))
        invalidations = [
            value for value in dict.fromkeys(map(_text, narrative.thesis_invalidation_conditions))
            if reasoning is None or value != _text(reasoning.reconsider_if)
        ]
        if invalidations:
            conditions.append(f"{_code(code)}逻辑失效：{'；'.join(invalidations)}")
        for catalyst in narrative.thesis_catalysts:
            conditions.append(f"{_code(code)}观察{catalyst.catalyst_type}，"
                              f"窗口{catalyst.expected_from.date()}至{catalyst.expected_to.date()}。"
                              + " ".join(rule.threshold_basis or rule.kpi_id
                                         for rule in catalyst.kpi_rules))
    admitted = {code for code, rank in index.rankings.items() if rank.eligible}
    unselected = sorted(admitted - set(positions))
    if unselected:
        reasons.append("本轮已通过资本准入、组合未选：" + "、".join(map(_code, unselected)) + "。")
    audit = receipt.portfolio.allocation_audit
    # Record the review of the actual role/decision inputs, including the bear's polarity,
    # conditions and the real portfolio selection. Editorial variants never enter this identity.
    reviewed_claims = {
        "request": receipt.request_id, "positions": selected, "eligible": sorted(admitted),
        "judgments": [item.model_dump(mode="json") for item in index.narratives.values()
                      if item.instrument_id in positions or item.price_reasoning is not None],
        "prices": [item.model_dump(mode="json") for item in receipt.valuations
                   if item.instrument_id in positions or item.pressure_anchors],
        "sources": cites, "selection": audit,
    }
    tables = portfolio_report_tables(receipt)
    reviewed_claims["portfolio_tables"] = [table.model_dump(mode="json") for table in tables]
    return ResearchNarrativeBundle(
        schema_version="research-narrative-bundle-v2", portfolio_tables=tables,
        reviewed_claims_hash=(content_hash(reviewed_claims) if state and objects else None),
        subject="A股组合研究", task_type=ResponseTaskType.FULL_RESEARCH_RECOMMENDATION,
        headline=headline, conclusion_strength=ConclusionStrength.MODERATE,
        reasons=reasons, valuation_or_odds=prices, risks=risks, change_conditions=conditions,
        data_as_of=receipt.source_snapshot.captured_at, citations=list(dict.fromkeys(cites)),
    )


def _unfunded_outcomes(receipt: RecommendationResearchReceipt, funded: set[str]) -> list[str]:
    groups: dict[str, list[str]] = {}
    for item in receipt.candidate_rankings:
        if item.instrument_id in funded:
            continue
        if item.eligible:
            status = "已获资本准入，本轮未配置"
        elif set(item.rejection_reasons) == {"COMMITTEE_WATCH"}:
            status = "维持观察，本轮未获资本准入"
        else:
            status = "本轮未获资本准入"
        groups.setdefault(status, []).append(_code(item.instrument_id))
    return [f"{status}：{'、'.join(sorted(codes))}。" for status, codes in groups.items()]


def recommendation_brief(receipt: RecommendationResearchReceipt) -> ResearchNarrativeBundle:
    """Read selected price cases from the sealed bundle and group the actual unfunded outcomes."""
    bundle = public_research_narrative(
        receipt.public_research_narrative or narrative_from_receipt(receipt)
    )
    funded = {item.instrument_id for item in receipt.portfolio.positions}
    narratives = [item for item in receipt.candidate_narratives if item.instrument_id in funded]
    if not bundle.reviewed_claims_hash or not narratives or any(
        item.price_reasoning is None for item in narratives
    ):
        return bundle
    codes = tuple(_code(item.instrument_id) for item in narratives)
    reasons = [
        f"{_code(item.instrument_id)}投资逻辑：{item.investment_thesis}" for item in narratives
    ]
    if bundle.portfolio_tables:
        holdings = [
            f"{_code(p.instrument_id)} {p.target_shares}股 × {_decimal(p.reference_price)}元"
            for p in receipt.portfolio.positions
        ]
        reasons.append("规划组合为" + "、".join(holdings)
                       + f"，未配置资金{_decimal(receipt.portfolio.cash)}元。")
    else:
        weights = [f"{_code(p.instrument_id)}占{_decimal(p.target_weight * 100)}%"
                   for p in receipt.portfolio.positions]
        reasons.append("模型配置占本金的比例为" + "、".join(weights)
                       + f"，余款占{_decimal(receipt.portfolio.cash_weight * 100)}%。")
    reasons.extend(_unfunded_outcomes(receipt, funded))
    if receipt.publication.status == "CONDITIONAL_ONLY":
        reasons.append("模型组合仅供条件性配置，需先核实有效报价再确定交易参数。")
    price_starts = tuple(f"{code}价格要求：" for code in codes)
    risk_starts = tuple(
        f"{_code(item.instrument_id)}反方：{item.price_reasoning.attack.argument}"
        for item in narratives if item.price_reasoning is not None
    ) + tuple(code + "主要风险：" for code in codes)
    condition_starts = tuple(
        code + label for code in codes for label in ("重新评估条件：", "逻辑失效：", "观察")
    )
    return bundle.model_copy(update={
        "reasons": reasons,
        "portfolio_tables": (),
        "valuation_or_odds": [text for text in bundle.valuation_or_odds
                              if text.startswith(price_starts)],
        "risks": [text for text in bundle.risks if text.startswith(risk_starts)],
        "change_conditions": [text for text in bundle.change_conditions
                              if text.startswith(condition_starts)],
        "citations": [text for text in bundle.citations
                      if text.startswith(tuple(code + " " for code in codes))],
    })


def _position_actions(
    receipt: RecommendationResearchReceipt,
    index: _FullResearchPublicIndex,
    position: Any,
    *,
    existing_holding: bool = False,
    immediate_parameters: bool,
) -> tuple[list[str], list[str]]:
    instrument = position.instrument_id
    narrative = index.narratives[instrument]
    execution = index.executions.get(instrument)
    if execution is None:
        raise ValueError("portfolio candidate lacks execution planning")
    conditions = [
        f"{_code(instrument)}逻辑失效：{_text(value)}"
        for value in dict.fromkeys((*narrative.thesis_invalidation_conditions,
                                    *execution.thesis_invalidation_conditions))
    ]
    actions: list[str] = []
    if execution.buy_range_low is not None and execution.buy_range_high is not None:
        actions.append(
            f"{_code(instrument)}条件买入区间{_decimal(execution.buy_range_low)}-"
            f"{_decimal(execution.buy_range_high)}元，最大可接受价格"
            f"{_decimal(execution.maximum_acceptable_price or execution.buy_range_high)}"
            f"元；目标权重{_decimal(position.target_weight * 100)}%。"
        )
    actions.extend(
        f"{_code(instrument)}加仓条件：{_text(value)}" for value in execution.add_conditions
    )
    actions.extend(
        f"{_code(instrument)}减仓/退出条件：{_text(value)}"
        for value in execution.reduce_exit_conditions
    )
    if execution.goal_entry_price_ceiling is not None:
        actions.append(f"{_code(instrument)}按基础估值情景与目标年化倒推的条件买入价不高于{_decimal(execution.goal_entry_price_ceiling)}元；这不是价格预测，仍需满足盈利、估值与风险条件。")
    if (
        execution.scenario_profit_rmb is not None
        and execution.downside_loss_rmb is not None
        and position.target_amount > 0
    ):
        scenario_return = execution.scenario_profit_rmb / position.target_amount * 100
        downside_return = execution.downside_loss_rmb / position.target_amount * 100
        actions.append(
            f"{_code(instrument)}相对该标的配置额，情景预期收益率约{_decimal(scenario_return)}%，"
            f"下行情景损失比例约{_decimal(downside_return)}%；盈利假设失效时复核退出。"
        )
    actions.append(f"{_code(instrument)}时间退出：{_text(execution.time_stop_condition)}")
    actions.append(f"{_code(instrument)}估值退出：{_text(execution.valuation_exit_condition)}")
    actions.extend(
        f"{_code(instrument)}重大事件退出：{_text(value)}"
        for value in execution.event_exit_conditions
    )
    if immediate_parameters:
        if execution.initial_shares is None or execution.target_shares is None:
            raise ValueError("instant publication lacks executable share quantities")
        if existing_holding:
            actions.append(
                f"{_code(instrument)}结合现有持仓按条件调整至目标{execution.target_shares}股。"
            )
        else:
            actions.append(
                f"{_code(instrument)}首仓{execution.initial_shares}股，目标{execution.target_shares}股。"
            )
    return actions, conditions


def _portfolio_summary(
    receipt: RecommendationResearchReceipt,
    reasons: list[str],
    risks: list[str],
    actions: list[str],
    *,
    immediate_parameters: bool,
) -> None:
    labels = {
        "VALUE": "价值",
        "QUALITY": "质量",
        "GROWTH": "成长",
        "MOMENTUM": "动量",
        "LOW_VOLATILITY": "低波动",
        "LIQUIDITY": "流动性",
        "SIZE": "规模",
        "EARNINGS_REVISION": "盈利预测修正",
        "PROFITABILITY": "盈利能力",
        "CROWDING": "拥挤度",
    }
    top_factors = sorted(
        ((name, value) for name, value in receipt.portfolio.factor_exposures.items()
         if value is not None), key=lambda item: (-abs(item[1]), item[0]),
    )[:3]
    unquantified = [
        labels.get(name, name) for name, value in receipt.portfolio.factor_exposures.items()
        if value is None
    ]
    if unquantified:
        risks.append("组合以下因子暴露尚无法可信量化：" + "、".join(unquantified) + "。")
    fully_allocated = bool(receipt.portfolio.positions) and all(
        position.sizing is not None and position.sizing.allocation_mode == "FULL_INVESTMENT"
        for position in receipt.portfolio.positions
    )
    cash_explanation = (
        "按申报单位、费用及明确配置限制计算后的余款" if fully_allocated else "保留现金"
    )
    reasons.append(
        f"组合{cash_explanation}{_decimal(receipt.portfolio.cash)}元，"
        f"占本金{_decimal(receipt.portfolio.cash_weight * 100)}%。"
    )
    if top_factors:
        reasons.append(
            "组合主要因子暴露："
            + "、".join(f"{labels.get(name, name)}{_decimal(value)}" for name, value in top_factors)
            + "。"
        )
    if (
        receipt.portfolio.expected_research_return is not None
        and receipt.portfolio.expected_research_profit is not None
        and receipt.portfolio.modeled_downside_loss is not None
    ):
        downside_pct = receipt.portfolio.modeled_downside_loss / receipt.portfolio.capital * 100
        reasons.append(
            f"组合当前估值情景加权预期回报约"
            f"{_decimal(receipt.portfolio.expected_research_return * 100)}%，"
            f"对应预期盈亏约{_decimal(receipt.portfolio.expected_research_profit)}元；"
            f"估值下行情景加权损失约{_decimal(receipt.portfolio.modeled_downside_loss)}元，"
            f"约占组合资产{_decimal(downside_pct)}%。"
        )
    reasons.append(
        f"组合风险：Beta {_risk_estimate(receipt.risk_audit.portfolio_beta)}，"
        f"预期波动{_risk_estimate(receipt.risk_audit.expected_volatility, percent=True)}，"
        f"预期短缺{_risk_estimate(receipt.risk_audit.expected_shortfall, percent=True)}，"
        f"最大回撤代理{_risk_estimate(receipt.risk_audit.max_drawdown_proxy, percent=True)}。"
    )
    if receipt.portfolio.objective_status == "BELOW_HORIZON_TARGET":
        assert receipt.portfolio.return_objective_gap is not None
        gap_percentage_points = max(Decimal("0"), receipt.portfolio.return_objective_gap) * 100
        risks.append(
            f"按当前已通过研究的组合，估值期预期回报距离目标路径仍差约"
            f"{_decimal(gap_percentage_points)}个百分点。继续遵守集中度、流动性和风险上限，"
            "不会为了追求目标年化自动放大杠杆或突破风险约束。"
        )
    elif receipt.portfolio.objective_status == "HORIZON_NOT_COMPARABLE":
        risks.append("各标的估值期限尚未统一或未明确，当前情景盈亏不能直接与目标年化比较；不据此宣称目标可达。")
    elif receipt.portfolio.objective_status == "RETURN_NOT_QUANTIFIED":
        risks.append("组合包含定性研判，预期收益和下行损失未量化，不能据此宣称达到目标年化。")
    elif receipt.portfolio.objective_status == "NO_ELIGIBLE_POSITIONS":
        risks.append("当前没有满足完整研究与风险约束的可配置标的，目标收益暂不具备可执行组合。")
    if any(valuation.qualitative_basis is None for valuation in receipt.valuations):
        risks.append("上述情景盈亏已扣除估算建仓费用和滑点，尚未计入卖出税费；下行情景不是最大亏损保证，跳空和流动性不足可能使实际损失更大。")
    if not immediate_parameters:
        risks.append("当前报价时效不足，执行前需重新核实有效报价。")
    if receipt.rejected_candidates:
        reasons.append(
            "其余候选因估值、质量、治理、财务、证据或组合约束未达标而被保留在淘汰记录中，未为凑数放行。"
        )
    if receipt.portfolio.cash_weight > Decimal("0") and not fully_allocated:
        actions.append("未配置的仓位保留现金，不用低质量或低流动性标的填仓。")


class VerifiedAnswerProjector:
    def __init__(self, verifier: RegisteredOutputVerifier) -> None:
        self.verifier = verifier

    def inputs(
        self,
        preflight: InvestorSessionPreflightReceipt,
        coverage: CapabilityCoverageReceipt,
    ) -> VerifiedInputs:
        preflight = InvestorSessionPreflightReceipt.model_validate(preflight.model_dump())
        coverage = CapabilityCoverageReceipt.model_validate(coverage.model_dump())
        if preflight.request_id != coverage.request_id or preflight.freshness != "FRESH":
            raise ValueError("answer projection requires one fresh, authenticated request")
        if (
            content_hash(coverage.model_dump(exclude={"receipt_id", "receipt_hash"}))
            != coverage.receipt_hash
        ):
            raise ValueError("answer projection coverage payload hash differs")
        if not self.verifier.authenticated_preflight(
            preflight
        ) or not self.verifier.authenticated_coverage(
            coverage.request_id, coverage.receipt_id, coverage.receipt_hash
        ):
            raise ValueError("answer projection requires verified persisted coverage")
        request_record = self.verifier.state.artifact_record(
            f"InvestorRequestEnvelope:{content_hash(coverage.request_id)}"
        )
        if request_record is None or request_record["type"] != "InvestorRequestEnvelope":
            raise ValueError("answer projection has no authenticated original request")
        request = InvestorRequestEnvelope.model_validate_json(
            self.verifier.objects.get_bytes(str(request_record["object_hash"]))
        )
        if (
            request.request_id != coverage.request_id
            or coverage.request_fingerprint != content_hash(request)
            or request.normalized_intent != preflight.normalized_intent
        ):
            raise ValueError("answer projection request/intent binding differs")
        with self.verifier.store.connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM capability_execution_plans WHERE plan_id=?",
                (coverage.plan_id,),
            ).fetchone()
        if row is None:
            raise ValueError("answer projection execution plan is unavailable")
        plan = CapabilityExecutionPlan.model_validate_json(str(row[0]))
        nodes = {node.capability_id: node for node in plan.nodes}
        outputs: dict[str, tuple[BaseModel, ...]] = {}
        identities: list[str] = []
        hashes = {preflight.receipt_hash, coverage.receipt_hash, str(request_record["object_hash"])}
        for record in coverage.records:
            if record.status not in {CapabilityRunStatus.COMPLETED, CapabilityRunStatus.REUSED}:
                continue
            node = nodes[record.capability_id]
            self.verifier.verify(node, record.artifact_ids, request, preflight)
            if record.capability_id in _LOCAL:
                continue
            models = []
            for artifact_id in record.artifact_ids:
                models.append(self.verifier.load(artifact_id, output_model(node.output_schema)))
                registered = self.verifier.state.artifact_record(artifact_id)
                if registered is None:
                    raise ValueError("answer source disappeared during verification")
                hashes.add(str(registered["object_hash"]))
                identities.append(artifact_id)
            outputs[record.capability_id] = tuple(models)
        return VerifiedInputs(
            request, preflight, coverage, outputs, tuple(sorted(identities)), tuple(sorted(hashes))
        )

    def derive(
        self,
        preflight: InvestorSessionPreflightReceipt,
        coverage: CapabilityCoverageReceipt,
    ) -> InvestorAnswerDraft:
        return self._derive(self.inputs(preflight, coverage))

    def freeze(
        self,
        preflight: InvestorSessionPreflightReceipt,
        coverage: CapabilityCoverageReceipt,
    ) -> tuple[str, InvestorAnswerDraft]:
        inputs = self.inputs(preflight, coverage)
        draft = self._derive(inputs)
        reference = self.verifier.objects.put_json(draft.model_dump(mode="json"))
        artifact_id = f"InvestorAnswerDraft:{reference.sha256}"
        self.verifier.state.register_artifact(
            artifact_id=artifact_id,
            artifact_type="InvestorAnswerDraft",
            schema_version=PROJECTION_POLICY,
            object_hash=reference.sha256,
            input_hashes=list(inputs.input_hashes),
        )
        return artifact_id, draft

    def _derive(self, inputs: VerifiedInputs) -> InvestorAnswerDraft:
        request = inputs.request
        evidence_as_of = inputs.preflight.as_of
        if request.normalized_intent is RequestIntent.PAPER_STATUS:
            fields = self._paper_status(inputs)
        elif request.normalized_intent is RequestIntent.PAPER_PREPARE:
            fields = self._paper_prepare(inputs)
        elif request.normalized_intent is RequestIntent.PAPER_CONFIRM:
            fields = self._paper_confirmation(inputs)
        elif request.normalized_intent is RequestIntent.ACCOUNT_FACT_WRITE:
            fields = self._account_operation(inputs)
        elif request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION:
            fields = self._full_research_decision(inputs)
            if uses_current_research_evidence(request):
                evidence_as_of = _full_research_receipt(inputs).source_snapshot.captured_at
        elif request.normalized_intent is RequestIntent.RESEARCH:
            fields = self._research(inputs)
            if uses_current_research_evidence(request):
                evidence_as_of = self._available_evidence_time(inputs, "COMPANY_RESEARCH")
        elif request.normalized_intent is RequestIntent.MONITOR:
            fields = self._monitor(inputs)
            if uses_current_research_evidence(request):
                evidence_as_of = self._available_evidence_time(inputs, "EVENT_RESEARCH")
        else:
            # Account writes and paper confirmation have their own signed,
            # post-write receipts. Never turn this read-only projection into an
            # economic executor or imply that a prepared order was filled.
            raise ValueError("this intent requires its canonical economic-operation presenter")
        reviewed = None
        if request.normalized_intent is RequestIntent.FULL_RESEARCH_RECOMMENDATION:
            bundle = _full_research_receipt(inputs).public_research_narrative
            reviewed = bundle.reviewed_claims_hash if bundle else None
        draft = InvestorAnswerDraft(
            request_id=request.request_id,
            evidence_as_of=evidence_as_of,
            internal_metadata={
                "projection_policy": PROJECTION_POLICY,
                **({"reviewed_claims_hash": reviewed} if reviewed else {}),
                "source_artifact_ids": list(inputs.artifact_ids),
                "coverage_receipt_id": inputs.coverage.receipt_id,
            },
            **fields,
        )
        visible = [
            draft.conclusion,
            *draft.reasons,
            *draft.risks,
            *draft.actions,
            *draft.change_conditions,
            draft.actual_holding_section or "",
            draft.paper_holding_section or "",
        ]
        source_text = "\n".join(part for part in visible if part)
        audit = audit_public_answer(source_text, request_text=request.raw_text)
        if "PRIVATE_CAPITAL_AMOUNT_EXPOSED" in audit.finding_codes:
            raise CapitalDisclosureError()
        if (audit.internal_implementation_exposed or audit.private_path_exposed
                or audit.secret_exposed):
            raise ValueError("public presentation audit rejected protected domain text")
        return draft

    def _available_evidence_time(self, inputs: VerifiedInputs, capability_id: str) -> datetime:
        repository = EvidenceRepository(self.verifier.state)
        ids = {
            identifier for item in inputs.outputs[capability_id]
            if isinstance(item, (InstitutionalDecisionContext, ResearchRoleOutput))
            for identifier in item.evidence_ids
        }
        times = []
        for identifier in ids:
            fact = repository.get_evidence(identifier)
            if fact is None:
                raise ValueError("the research answer references unavailable Evidence")
            times.append(fact.available_to_system_at)
        if not times:
            raise ValueError("the research answer lacks a verified evidence time")
        return max(times)

    @staticmethod
    def _account_operation(inputs: VerifiedInputs) -> dict[str, Any]:
        receipts = inputs.outputs.get("EXTERNAL_ACCOUNT", ())
        if len(receipts) != 1 or not isinstance(receipts[0], ExternalAccountOperationReceipt):
            raise ValueError("account operation requires one canonical account-operation receipt")
        receipt = receipts[0]
        if receipt.request_id != inputs.request.request_id:
            raise ValueError("account operation receipt belongs to another request")
        if receipt.status == "PROVISIONAL":
            precision_names = {
                "DATE_ONLY": "只精确到日期",
                "MONTH_ONLY": "只精确到月份",
                "UNKNOWN": "时间精度未知",
                "EXACT": "精确时间",
            }
            rendered = "、".join(
                precision_names.get(value, value) for value in receipt.date_precisions
            )
            conclusion = "这笔持仓声明已暂存为待核实事实，没有伪造成精确成交记录。"
            reasons = (
                f"当前声明的时间精度为{rendered or '未确定'}。",
                "待补足精确成交事实后，才会进入正式账户成交事件。",
            )
        elif receipt.status == "NO_CHANGE":
            conclusion = "这笔账户事实已存在，本次没有重复增加持仓或现金。"
            reasons = ("系统按原有幂等身份复用了已有记录。",)
        else:
            conclusion = "这笔账户事实已按追加记录方式保存。"
            reasons = (
                f"本次记录了{len(receipt.event_artifact_ids)}条账户事实，并保留原历史记录。",
            )
        return {
            "conclusion": conclusion,
            "reasons": reasons,
            "risks": (
                "账户记录依据本次用户声明或已核实账户事实，不替代券商对账单。",
                "本次处理不会写入模拟账户，也不会向真实券商发单。",
            ),
            "actions": (),
            "change_conditions": (
                "如账户、数量、价格或时间信息有误，应追加更正记录而不是覆盖历史。",
            ),
        }

    @staticmethod
    def _paper_prepare(inputs: VerifiedInputs) -> dict[str, Any]:
        receipts = inputs.outputs.get("PAPER", ())
        if len(receipts) != 1 or not isinstance(receipts[0], PaperPreparationReceipt):
            raise ValueError("paper preparation requires one canonical preparation receipt")
        receipt = receipts[0]
        if receipt.request_id != inputs.request.request_id:
            raise ValueError("paper preparation receipt belongs to another request")
        if receipt.status == "NEEDS_INFO":
            names = {
                "LIMIT_PRICE": "委托价格",
                "ORDER_TYPE": "订单类型",
                "ACCOUNT": "模拟账户",
                "INSTRUMENT": "证券",
            }
            missing = "、".join(names.get(value, value) for value in receipt.missing_fields)
            return {
                "conclusion": "模拟买入请求尚未形成订单。",
                "reasons": (f"还需要确认{missing}，因此没有替你补造交易参数。",),
                "risks": ("未确认的模拟请求不是订单，也不是持仓或成交。",),
                "actions": (),
                "change_conditions": ("补齐交易参数并通过独立确认后，才可进入模拟订单流程。",),
            }
        detail = "模拟订单请求已准备，但尚未确认、尚未成交。"
        if receipt.instrument_id and receipt.quantity:
            detail = (
                f"{_code(receipt.instrument_id)}的模拟订单请求已准备，"
                "但尚未确认、尚未成交。"
            )
        return {
            "conclusion": detail,
            "reasons": ("准备阶段不会创建持仓；只有后续确认并发生模拟成交后才更新持仓。",),
            "risks": ("模拟交易不代表真实账户表现，也不会向真实券商发单。",),
            "actions": (),
            "change_conditions": ("独立确认过期、参数变化或账户约束变化时必须重新准备。",),
        }

    @staticmethod
    def _paper_confirmation(inputs: VerifiedInputs) -> dict[str, Any]:
        reports = inputs.outputs.get("PAPER", ())
        if len(reports) != 1 or not isinstance(reports[0], PaperOperationReport):
            raise ValueError("paper confirmation requires one canonical operation report")
        report = reports[0]
        status = report.status.value
        return {
            "conclusion": f"模拟操作确认结果为{status}。",
            "reasons": ("结果来自已确认的模拟操作记录；是否形成持仓仍以模拟成交为准。",),
            "risks": ("模拟操作不会向真实券商发单。",),
            "actions": (),
            "change_conditions": ("订单状态、成交或结算发生变化后重新查看模拟账户。",),
        }

    @staticmethod
    def _paper_replay_status(
        inputs: VerifiedInputs, report: ReplayExecutionReport
    ) -> dict[str, Any]:
        from zoneinfo import ZoneInfo

        lane = inputs.preflight.context.paper
        account = inputs.request.account_id
        if account is None:
            if len(lane.account_ids) != 1:
                raise ValueError("paper replay account selection is ambiguous")
            account = lane.account_ids[0]
        if report.account_id != account or account not in lane.account_ids:
            raise ValueError("paper replay account differs from the restored portfolio")
        checkpoint = report.checkpoint
        if checkpoint is None or checkpoint.coverage_end is None:
            raise ValueError("paper replay has no verified coverage endpoint")
        label = _code(f"{report.market.value}:{report.symbol}")
        covered = checkpoint.coverage_end.astimezone(ZoneInfo("Asia/Shanghai")).strftime(
            "%Y年%m月%d日 %H:%M"
        )
        outcome = (
            f"本次回放产生{len(report.fill_ids)}笔模拟成交。"
            if report.fill_ids
            else "本次检查未新增模拟成交。"
        )
        risks = (
            "小时行情回放属于近似模拟，不能证明盘口排队或小时内成交先后；"
            "路径存在实质歧义时需用五分钟行情复核。"
            if checkpoint.actual_resolution == "60m"
            else "五分钟行情模拟仍不能证明真实盘口成交，模拟结果不等于实盘成交。"
        )
        return {
            "conclusion": f"已核对{label}的已确认模拟订单，{outcome}",
            "reasons": (
                f"已处理{report.processed_bars}根新增行情柱，回放覆盖至{covered}（北京时间）。",
                "本次只核对既有模拟订单，没有新建订单或修改委托价格；重复检查不会重复成交。",
            ),
            "risks": (risks,),
            "change_conditions": ("行情缺失、确认或费用规则不匹配时应停止回放并复核。",),
            "actions": (),
        }

    @staticmethod
    def _paper_status(inputs: VerifiedInputs) -> dict[str, Any]:
        outputs = inputs.outputs.get("PAPER", ())
        if len(outputs) != 1:
            raise ValueError("paper status needs exactly one canonical paper result")
        if isinstance(outputs[0], ReplayExecutionReport):
            return VerifiedAnswerProjector._paper_replay_status(inputs, outputs[0])
        if not isinstance(outputs[0], PortfolioNAV):
            raise ValueError("paper status requires a registered account NAV or replay report")
        nav = outputs[0]
        lane = inputs.preflight.context.paper
        selected_account = inputs.request.account_id
        if selected_account is None:
            if len(lane.account_ids) != 1:
                raise ValueError(
                    "paper account selection is ambiguous; an explicit account is required"
                )
            selected_account = lane.account_ids[0]
        if selected_account not in lane.account_ids or nav.account_id != selected_account:
            raise ValueError("paper NAV does not belong to the selected account")
        cash = lane.cash_by_account.get(selected_account)
        if cash is None or cash != Decimal(nav.cash_fen) / 100:
            raise ValueError(
                "paper NAV cash is inconsistent with the authenticated account snapshot"
            )
        if nav.nav_fen != (
            nav.cash_fen
            + nav.frozen_cash_fen
            + nav.market_value_fen
            + nav.receivable_fen
            - nav.payable_fen
        ):
            raise ValueError("paper NAV accounting identity does not reconcile")
        if (
            len(lane.account_ids) == 1
            and lane.frozen_cash is not None
            and (Decimal(nav.frozen_cash_fen) / 100 != lane.frozen_cash)
        ):
            raise ValueError("paper frozen cash differs from the account snapshot")
        orders = [item for item in lane.open_orders if item.account_id == nav.account_id]
        positions = [item for item in lane.positions if item.account_id == nav.account_id]
        requested_details = requested_personal_detail_categories(inputs.request.raw_text)
        show_amounts = "account_amount" in requested_details
        show_quantity = "holding_quantity" in requested_details
        reasons = ["账户状态来自同一时点已核对的模拟记录。"]
        if orders:
            reasons.append(f"有{len(orders)}笔未完成模拟订单；订单尚未成交的部分不计为持仓。")
        if nav.frozen_cash_fen:
            if show_amounts:
                reasons.append(
                    f"模拟订单冻结资金为{_decimal(Decimal(nav.frozen_cash_fen) / 100)}元。"
                )
            else:
                reasons.append(
                    f"模拟订单冻结资金占账户资产"
                    f"{_decimal(Decimal(nav.frozen_cash_fen) / Decimal(nav.nav_fen) * 100)}%。"
                    if nav.nav_fen > 0
                    else "存在模拟订单冻结资金；净资产非正时不计算资金比例。"
                )
        section = None
        if positions:
            section = (
                "模拟持仓："
                + "；".join(
                    (
                        f"{_code(position.instrument_id)}，{_decimal(position.quantity)}股"
                        if show_quantity
                        else _code(position.instrument_id)
                    )
                    for position in positions
                )
                + "。"
            )
        return {
            "conclusion": (
                f"该模拟账户可用现金为{_decimal(cash)}元。"
                if show_amounts
                else f"该模拟账户可用现金占账户资产"
                f"{_decimal(Decimal(nav.cash_fen) / Decimal(nav.nav_fen) * 100)}%。"
                if nav.nav_fen > 0
                else "该模拟账户净资产非正，暂不计算资金比例，应先核对账户风险。"
            ),
            "reasons": _unique(reasons),
            "risks": ("模拟结果不代表真实账户表现。",),
            "actions": (),
            "change_conditions": ("账户发生已确认的资金或成交变化后重新核对。",),
            "paper_holding_section": section,
        }

    @staticmethod
    def _research(inputs: VerifiedInputs) -> dict[str, Any]:
        models = inputs.outputs.get("COMPANY_RESEARCH", ())
        if not models or not all(isinstance(item, InstitutionalDecisionContext) for item in models):
            raise ValueError("company research has no completed institutional decision context")
        reasons: list[str] = []
        risks: list[str] = []
        conditions: list[str] = []
        for model in models:
            assert isinstance(model, InstitutionalDecisionContext)
            company = _code(model.company_id)
            reasons.append(f"{company}：{_text(model.draft.investment_thesis.statement)}")
            reasons.append(_text(model.draft.variant_perception.statement))
            risks.extend(
                _text(hypothesis.statement) for hypothesis in model.draft.competing_hypotheses
            )
            conditions.append(
                f"研究期限至{model.draft.decision_horizon_end.isoformat()}；关键假设变化时复核。"
            )
        if not risks:
            raise ValueError("company research has no explicit competing hypothesis")
        return {
            "conclusion": "现有资料支持以下公司研究判断，但这不是对当前买入时点或成交价格的确认。",
            "reasons": _unique(reasons),
            "risks": _unique(risks),
            "actions": (),
            "change_conditions": _unique(conditions),
        }

    @staticmethod
    def _full_research_decision(inputs: VerifiedInputs) -> dict[str, Any]:
        receipt = _full_research_receipt(inputs)
        request = getattr(inputs, "request", None)
        requested_details = requested_personal_detail_categories(
            request.raw_text if request is not None else None
        )
        bundle = recommendation_brief(receipt)
        reasons = [*_full_research_base_reasons(receipt), *bundle.reasons,
                   *bundle.valuation_or_odds, *bundle.citations]
        if not receipt.portfolio.positions:
            fields = _full_research_no_buy(receipt, reasons, requested_details=requested_details)
            fields["risks"] = _unique([*fields["risks"], *bundle.risks])
            fields["change_conditions"] = _unique(
                [*fields["change_conditions"], *bundle.change_conditions]
            )
            return fields
        index = _full_research_index(receipt)
        holding_reasons, holding_risks, holding_actions, holding_conditions = (
            _holding_review_fields(receipt, requested_details=requested_details)
        )
        reasons.extend(holding_reasons)
        risks = [*holding_risks, *bundle.risks]
        actions: list[str] = list(holding_actions)
        conditions = [*holding_conditions, *bundle.change_conditions]
        holding_ids = {item.instrument_id for item in receipt.holding_reviews}
        immediate = receipt.instant_trade_parameters_allowed_at(utc_now())
        for position in receipt.portfolio.positions:

            position_actions, position_conditions = _position_actions(
                receipt,
                index,
                position,
                existing_holding=position.instrument_id in holding_ids,
                immediate_parameters=immediate,
            )
            actions.extend(position_actions)
            conditions.extend(position_conditions)
        _portfolio_summary(receipt, reasons, risks, actions, immediate_parameters=immediate)
        return {
            "conclusion": (
                bundle.headline
                + ("现有持仓处置已纳入同一份完整研究结论。" if receipt.holding_reviews else "")
            ),
            "reasons": _unique(reasons),
            "risks": _unique(risks),
            "actions": _unique(actions),
            "change_conditions": _unique(conditions),
        }

    @staticmethod
    def _monitor(inputs: VerifiedInputs) -> dict[str, Any]:
        outputs = inputs.outputs.get("EVENT_RESEARCH", ())
        if not outputs or not all(isinstance(item, ResearchRoleOutput) for item in outputs):
            raise ValueError("monitor answer requires completed event research")
        return {
            "conclusion": "已完成这次事件资料的研究复核，主要变化与影响如下。",
            "reasons": _unique(
                [_text(item.summary) for item in outputs if isinstance(item, ResearchRoleOutput)]
            ),
            "risks": (
                "事件影响仍取决于后续正式披露、执行进度和经营变化；未经确认的信息不作为交易事实。",
            ),
            "actions": ("结合已确认的新事实复核原有研究判断。",),
            "change_conditions": ("正式公告修订或关键经营假设发生变化时重新评估。",),
        }
