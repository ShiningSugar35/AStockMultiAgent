"""A verified price conclusion, independent rebuttal and observation must survive both views."""
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

import pytest

from astock.investor_orchestration import gateway
from astock.investor_orchestration.answer_projection import recommendation_brief
from astock.investor_orchestration.models import (
    InvestorAnswerDraft,
    InvestorSessionPreflightReceipt,
)
from astock.research import presentation
from astock.schemas.full_research import RecommendationResearchReceipt
from astock.schemas.presentation import ResearchNarrativeBundle, ResponseContext, ResponseTaskType


@pytest.mark.parametrize("failure", ["reversal", "timeout"])
def test_receipt_answer_falls_back_to_full_audited_price_case(monkeypatch, failure):
    draft = InvestorAnswerDraft(
        request_id="fixture-request", conclusion="600018继续观察。",
        reasons=("600018条件价为10元。",), risks=("反方认为回款可能不及预期。",),
        actions=(), change_conditions=("全年经营现金流为负时重新研究。",),
        evidence_as_of=datetime(2026, 7, 17, tzinfo=UTC),
        internal_metadata={"reviewed_claims_hash": "a" * 64},
    )
    lane = SimpleNamespace(positions=())
    preflight = cast(
        InvestorSessionPreflightReceipt,
        SimpleNamespace(context=SimpleNamespace(paper=lane, actual=lane)),
    )

    def edit(original, **_):
        if failure == "timeout":
            raise TimeoutError("test editor timed out")
        return original.model_copy(update={"risks": ("反方认为回款超过预期。",)})

    monkeypatch.setattr(gateway, "_localized_investor_draft", edit)
    result = gateway._reviewed_public_draft(draft, preflight, "查看组合")
    assert result == draft


def test_approved_narrative_timeout_keeps_thesis_conditions_in_both_modes(monkeypatch):
    def expired(*_, **__):
        raise TimeoutError("editor exhausted its time budget")

    monkeypatch.setattr(presentation, "_polish_narrative", expired)
    bundle = ResearchNarrativeBundle(
        subject="公司研究", headline="观察回款。", reviewed_claims_hash="a" * 64,
        reasons=["主营利润仍有现金支持。"], valuation_or_odds=["条件价10元。"],
        risks=["反方指出应收款可能上升。"], change_conditions=["现金流转负时复核。"],
    )
    renderer = presentation.ResponseGateway()
    for task in (ResponseTaskType.FULL_RESEARCH_RECOMMENDATION, ResponseTaskType.FORMAL_REPORT):
        result = renderer.render(ResponseContext(task_type=task), narrative=bundle)
        assert result.safe_fallback_used and result.audit.safe_to_send
        for phrase in (*bundle.valuation_or_odds, *bundle.risks, *bundle.change_conditions):
            assert phrase in result.text


@pytest.mark.parametrize("verdict", ["采纳", "回应并驳回"])
def test_sealed_price_case_keeps_polarity_and_separate_official_urls(verdict):
    citations = [
        "600018 年报 第3页 https://example.org/a.pdf",
        "600018 季报 第7页 https://example.org/b.pdf",
    ]
    argument = "回款仍低于盈利。"
    decision = "需要持续观察港口收费。"
    risk = f"600018反方：{argument} 投委会{verdict}：{decision}"
    bundle = ResearchNarrativeBundle(
        subject="组合研究", headline="600018等待回款。", risks=[risk], citations=citations,
        reviewed_claims_hash="a" * 64,
    )
    renderer = presentation.ResponseGateway()
    result = renderer.render(
        ResponseContext(task_type=ResponseTaskType.FULL_RESEARCH_RECOMMENDATION), narrative=bundle,
    )
    assert result.audit.safe_to_send and not result.audit.fact_drift_detected
    assert bundle.risks == [risk]
    assert "投委会" not in result.text
    expected = f"600018反方：{argument} 对该反证的判断是{verdict}：{decision}"
    assert presentation.public_research_narrative(bundle).risks == [expected]
    assert "主要风险在于：" + expected.replace("。 对该反证", "。对该反证") in result.text
    assert presentation.extract_fact_fingerprint(result.text).citations == [
        "https://example.org/a.pdf", "https://example.org/b.pdf",
    ]


def test_brief_preserves_funded_price_case_and_distinguishes_watch_from_unselected():
    bundle = ResearchNarrativeBundle(
        subject="组合研究", headline="模型组合配置600018。", reviewed_claims_hash="a" * 64,
        risks=["600018反方：回款放缓。 投委会采纳：收费需要回升。", "无关原文摘录。"],
        valuation_or_odds=["600018价格要求：现金回报须持续。", "600900价格要求：覆盖额外成本。"],
        change_conditions=["600018重新评估条件：分部收入同比下降。"],
        citations=["600018 季报 https://example.org/a.pdf"],
    )
    positions = [SimpleNamespace(instrument_id="600018", target_weight=Decimal("0.8"))]
    rankings = [
        SimpleNamespace(instrument_id="600018", eligible=True, rejection_reasons=()),
        SimpleNamespace(instrument_id="600900", eligible=False,
                        rejection_reasons=("COMMITTEE_WATCH",)),
        SimpleNamespace(instrument_id="600001", eligible=True, rejection_reasons=()),
    ]
    narrative = SimpleNamespace(instrument_id="600018", investment_thesis="港口收费稳定。",
                                price_reasoning=SimpleNamespace(attack=SimpleNamespace(argument="回款放缓。")))
    receipt = cast(RecommendationResearchReceipt, SimpleNamespace(
        public_research_narrative=bundle, candidate_rankings=rankings,
        candidate_narratives=[narrative],
        portfolio=SimpleNamespace(positions=positions, cash_weight=Decimal("0.2")),
        publication=SimpleNamespace(status="CONDITIONAL_ONLY"),
    ))
    brief = recommendation_brief(receipt)
    assert brief.valuation_or_odds == bundle.valuation_or_odds[:1]
    assert brief.change_conditions == bundle.change_conditions
    assert brief.risks == ["600018反方：回款放缓。 对该反证的判断是采纳：收费需要回升。"]
    assert "维持观察，本轮未获资本准入：600900。" in brief.reasons
    assert "已获资本准入，本轮未配置：600001。" in brief.reasons
    assert any("先核实有效报价" in reason for reason in brief.reasons)
    assert bundle.risks[-1] == "无关原文摘录。"
