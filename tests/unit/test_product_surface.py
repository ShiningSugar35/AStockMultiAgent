from __future__ import annotations

from pathlib import Path

from astock.cli import app

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = PROJECT_ROOT / ".agents" / "skills"


def test_web_agent_product_commands_are_registered() -> None:
    commands = {command.name for command in app.registered_commands if command.name}
    assert {
        "research-seeds-schema",
        "research-seeds",
        "research-seeds-status",
        "research-seeds-audit",
        "research-seeds-promote",
        "research-seeds-promote-status",
        "research-seeds-promote-audit",
        "candidate-input-schema",
        "candidate-input-stage",
        "candidate-input-run",
        "research-plan",
        "research-run-company",
        "research-status",
        "research-audit",
        "trade-plan-view",
        "portfolio-schema",
        "portfolio-paper-evaluate",
        "portfolio-evaluate",
        "portfolio-construct",
        "portfolio-status",
        "portfolio-audit",
        "portfolio-decision-schema",
        "portfolio-import-declared-trade",
        "portfolio-local-snapshot",
        "external-account-schema",
        "external-account-create",
        "external-account-list",
        "external-account-event-append",
        "external-account-import-preview",
        "external-account-import-confirm",
        "external-account-projection",
        "external-account-audit",
        "external-account-migrate-legacy-default",
        "portfolio-complement-screen",
        "portfolio-etf-profile-register",
        "portfolio-fund-profile-register",
        "portfolio-index-profile-register",
        "portfolio-product-constituents-register",
        "portfolio-etf-nav-register",
        "portfolio-etf-market-price-register",
        "portfolio-etf-premium-discount",
        "portfolio-etf-metrics",
        "portfolio-hedge-evaluate",
        "portfolio-transition",
        "portfolio-decision-status",
        "portfolio-decision-audit",
    } <= commands


def test_natural_language_skills_route_company_trade_and_portfolio_questions() -> None:
    orchestrator = (SKILLS_ROOT / "astock-research-orchestrator" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    company = (SKILLS_ROOT / "company-deep-research" / "SKILL.md").read_text(encoding="utf-8")
    portfolio = (SKILLS_ROOT / "portfolio-manager" / "SKILL.md").read_text(encoding="utf-8")

    for term in (
        "$company-deep-research",
        "$portfolio-manager",
        "$candidate-scan",
        "trade-plan-view",
        "ClassifiedTradeProtocol",
        "research-seeds-promote",
        "JuglarCycleStageSkill",
        "research-seeds --live",
    ):
        assert term in orchestrator
    assert "trade-plan-view" in company
    assert "scenario" in company.casefold()
    assert "portfolio-paper-evaluate" in portfolio
    assert "EQUAL_WEIGHT_CONSTRAINED" in portfolio
    assert "inverse volatility" in portfolio.casefold()
    assert "hierarchical risk" in portfolio.casefold()
    assert "Ledoit-Wolf" in portfolio
    assert "RESEARCH_READY" in portfolio
    assert "portfolio-transition" in portfolio
    assert "portfolio-hedge-evaluate" in portfolio
    assert "no-trade band" in portfolio
    assert "EXPLICIT_HEDGE" in portfolio
    assert "PLANNED_PURCHASE_PORTFOLIO_COMPLETION" in orchestrator
    assert "HELD_POSITION_REBALANCE_REVIEW" in orchestrator


def test_scheme_safety_boundary_disallows_model_risk_bypass_and_broker_gate_restore() -> None:
    rules = (PROJECT_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "彻底删除真实券商禁止字段、检查与规则" in rules
    assert "不新增券商执行功能" in rules
    assert "broker_execution_allowed" not in rules
    boundary = next(
        (line for line in rules.splitlines() if line.lstrip().startswith("- 来源真实性")), "",
    )
    for required in (
        "来源真实性、证券身份、对象完整性、事实冲突",
        "数学/会计/账本平衡、模拟盘人工确认",
        "公司质量/CriticalVeto及正式发布权限不可绕过",
    ):
        assert required in boundary
