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
                                price_reasoning=SimpleNamespace(
                                    attack=SimpleNamespace(argument="回款放缓。"),
                                ))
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


def test_formal_risk_tables_keep_real_tail_population_signed_contribution_and_gaps():
    from astock.investor_orchestration.full_research import FullResearchRecommendationService
    from astock.investor_orchestration.portfolio_presentation import portfolio_report_tables
    from tests.unit import test_full_research_recommendation as full
    from tests.unit.test_portfolio_session_risk import SESSIONS, _window

    receipt = full._build_receipt(
        FullResearchRecommendationService(), full._request("本金10万元，请推荐股票"),
        candidate_count=2,
    )
    left, right = (p.instrument_id for p in receipt.portfolio.positions)
    prior = dict(zip(SESSIONS, (100, 98, 97, 96, 97, 101, 102, 104), strict=True))
    sparse = {day: close for day, close in prior.items() if day not in {SESSIONS[2], SESSIONS[-1]}}
    partial = _window({left: sparse, right: prior}, prior).model_copy(update={
        "target_sessions": 250, "signed_risk_contributions": {left: -0.2, right: 1.2},
    })
    complete = _window({left: prior, right: prior}, prior).model_copy(
        update={"target_sessions": 500},
    )
    risk = receipt.risk_audit.model_copy(update={
        "risk_windows": (partial, complete), "benchmark_symbol": "000300",
        "return_basis": "PRICE_ONLY",
        "diagnostic_codes": ("PRICE_ONLY_FALLBACK",),
    })
    receipt = receipt.model_copy(update={"risk_audit": risk})
    tables = {t.heading: t for t in portfolio_report_tables(receipt)}
    assert tables["风险样本与缺日"].columns[1] == "窗口首末交易日"
    coverage = tables["风险样本与缺日"].rows
    assert coverage[0][1] == f"{SESSIONS[0]} 至 {SESSIONS[-1]}"
    assert coverage[0][2:7] == ("4", "4", str(partial.es_tail_count), "不完整",
                                f"{left}：{SESSIONS[2]}、{SESSIONS[-1]}")
    assert coverage[1][2:7] == ("7", "7", str(complete.es_tail_count), "完整", "无")
    metrics = tables["实际规划组合的历史风险"]
    assert metrics.rows[0][-1] == "未能估计"
    assert "000300" in metrics.notes[0] and "H00300" in metrics.notes[0]
    assert tables["市场下跌日的相关性"].rows[0][4:6] == ("1", "未能估计")
    assert tables["组合方差贡献"].rows[0] == ("250", left, "-20%")
    assert tables["跨期报价变动"].rows[0][2:5] == (SESSIONS[1], SESSIONS[3], "2")


def test_only_challenger_cites_exchange_qualified_issuer_announcement(tmp_path):
    from astock.investor_orchestration.answer_projection import narrative_from_receipt
    from astock.investor_orchestration.full_research import FullResearchRecommendationService
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.schemas.institutional_research import (
        PriceAdmissionReasoning,
        PricePressureAnchor,
        PricePressureAttack,
    )
    from astock.schemas.market import Market
    from tests.unit import test_full_research_recommendation as full

    store = InvestorOrchestrationStore(tmp_path / "state.sqlite")
    store.initialize()
    fixture = full._build_receipt(
        FullResearchRecommendationService(store), full._request("本金10万元，请推荐股票"),
        seed_markets={"600018": Market.XSHG},
    )
    valuation = fixture.valuations[0]
    source_id, digest = valuation.source_artifact_ids[0], valuation.source_object_hashes[0]
    anchor = PricePressureAnchor(
        instrument_id="XSHG:600018", method="条件情景", assumption="收费水平维持",
        evidence_ids=("filing",), source_artifact_id=source_id, source_bindings={source_id: digest},
        quote_price=valuation.current_price, quote_observed_at=full.NOW,
        quote_source_object_hash=digest, denominator_basis="每股",
        conditional_price=valuation.current_price,
        price_change_ratio=Decimal(0),
    )
    reasoning = PriceAdmissionReasoning(
        attack=PricePressureAttack(
            anchor_id=anchor.anchor_id, challenged_assumption=anchor.assumption,
            challenged_price_change_ratio=Decimal(0), argument="费率承压。",
            evidence_ids=("filing",),
        ), price_requirement="收费收入企稳。", attack_disposition="ACCEPT",
        decision_reason="复核主营回款。", reconsider_if="经营现金流下降。",
    )
    event = fixture.news_events[0].model_copy(update={
        "instrument_id": "SSE:600018", "summary": "港口月度生产公告。原件：吞吐量上升",
        "source_id": "https://example.org/production.pdf",
    })
    routine = event.model_copy(update={
        "event_id": "routine", "summary": "委员会例行换届。原件：第1页人员名单",
        "source_id": "https://example.org/routine.pdf",
    })
    other = event.model_copy(update={"event_id": "other-exchange", "instrument_id": "SZSE:600018",
                                     "source_id": "https://example.org/unrelated.pdf"})
    challenger = fixture.challengers[0].model_copy(update={
        "market_may_be_right_because": "港口月度生产公告披露的吞吐量尚未转化为收费。",
    })
    independent_risk = "经营许可到期后可能无法续展。"
    independent_invalidation = "经营许可续展被拒绝时退出原投资假设。"
    narrative = fixture.candidate_narratives[0].model_copy(update={
        "price_reasoning": reasoning, "catalysts": (routine.summary,),
        "primary_risks": (independent_risk, reasoning.attack.argument, independent_risk),
        "thesis_invalidation_conditions": (
            independent_invalidation, reasoning.reconsider_if, independent_invalidation,
        ),
    })
    receipt = fixture.model_copy(update={
        "valuations": (valuation.model_copy(update={"pressure_anchors": (anchor,)}),),
        "candidate_narratives": (narrative,), "challengers": (challenger,),
        "news_events": (event, routine, other),
    })
    bundle = narrative_from_receipt(receipt)
    reasons = " ".join(bundle.reasons)
    assert reasons.count("港口月度生产公告") == 1 and event.source_id in reasons
    assert routine.source_id not in reasons and "换届" not in reasons and "原件" not in reasons
    assert other.source_id not in reasons
    brief = recommendation_brief(receipt.model_copy(update={
        "public_research_narrative": bundle.model_copy(update={"reviewed_claims_hash": "a" * 64}),
    }))
    for view in (bundle, brief):
        assert " ".join(view.risks).count(independent_risk) == 1
        assert " ".join(view.risks).count(reasoning.attack.argument) == 1
        assert " ".join(view.change_conditions).count(independent_invalidation) == 1
        assert " ".join(view.change_conditions).count(reasoning.reconsider_if) == 1


def test_legacy_quote_reports_availability_when_observation_is_unknown():
    from astock.investor_orchestration.full_research import FullResearchRecommendationService
    from astock.investor_orchestration.portfolio_presentation import portfolio_report_tables
    from astock.schemas.full_research import SourceFamily
    from tests.unit import test_full_research_recommendation as full

    service = FullResearchRecommendationService()
    receipt = full._build_receipt(
        service, full._request("本金10万元，请推荐股票"), stale_quote=True,
    )
    position = receipt.portfolio.positions[0]
    quote = next(s for s in receipt.source_manifest if s.family is SourceFamily.MARKET_PRICE)
    tables = {t.heading: t for t in portfolio_report_tables(receipt)}
    known = tables["报价来源与配置偏离"].rows[0][1]
    assert not receipt.execution_plans[0].quote_fresh and known.startswith("市场观察 ")
    unknown = quote.model_copy(update={"observed_at": None, "published_at": quote.observed_at})
    executions = service.execution_plans(
        full.NOW, receipt.portfolio, receipt.valuations, {position.instrument_id: unknown},
    )
    assert executions[0].quote_observed_at == unknown.available_to_system_at
    view = receipt.model_copy(update={"execution_plans": executions})
    table = next(t for t in portfolio_report_tables(view) if t.heading == "报价来源与配置偏离")
    assert table.rows[0][1].startswith("市场观察时刻未披露；系统可得 ")


def test_selection_notes_distinguish_search_from_budget_projection():
    from astock.investor_orchestration.full_research import FullResearchRecommendationService
    from astock.investor_orchestration.portfolio_presentation import portfolio_report_tables
    from tests.unit import test_full_research_recommendation as full

    fixture = full._build_receipt(
        FullResearchRecommendationService(), full._request("本金10万元，请推荐股票"),
    )
    for projection_checks, expected in ((None, "旧版未单列"), (0, "0 次"), (17, "17 次")):
        audit = dict(fixture.portfolio.allocation_audit)
        if projection_checks is None:
            audit.pop("projection_feasibility_checks", None)
        else:
            audit["projection_feasibility_checks"] = projection_checks
        view = fixture.model_copy(update={
            "portfolio": fixture.portfolio.model_copy(update={"allocation_audit": audit}),
        })
        table = next(t for t in portfolio_report_tables(view)
                     if t.heading == "离散配置的取舍与敏感性")
        assert f"候选与可追加性检查 {audit['quantity_vectors_checked']} 次" in table.notes[0]
        assert f"预算投影可行性检查 {expected}。" in table.notes[0]


def test_intraday_breadth_is_not_a_cycle():
    from astock.investor_orchestration.full_research_assembly import _cycle_observations

    phase, breadth = _cycle_observations(
        "同业盘中收益横截面中位2.92%，上涨占比96.3%；供需阶段另按订单验证。",
    )
    assert breadth and "上涨占比96.3%" in breadth
    assert "盘中" not in phase and "待" in phase
    operating = "订单和售价共同支持产能上行阶段"
    assert _cycle_observations(operating) == (operating, None)
