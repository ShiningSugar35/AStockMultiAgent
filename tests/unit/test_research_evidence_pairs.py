"""Read back specifically identified recorded research. Missing local originals are skipped.

These checks constrain what the cited records support. Public correction/replay is
tested separately through InvestorOrchestrationService in test_investor_decision_inputs.
"""
from __future__ import annotations

from decimal import Decimal

import pytest

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.financial_sources.service import FinancialSourceService
from astock.financial_sources.storage import FinancialSourceParquetStore
from astock.schemas.financial_sources import FinancialSourceReleaseManifest
from astock.schemas.institutional_research import ValuationPack
from astock.settings import ProjectPaths


@pytest.fixture(scope="module")
def archive():
    paths = ProjectPaths.discover()
    if not paths.state_db.is_file():
        pytest.skip("recorded AStock research archive is not installed")
    state = StateStore(paths.state_db, read_only=True)
    return paths, state, ObjectStore(paths.objects, state=state)


def _registered(archive, kind, artifact_id, digest):
    _, state, objects = archive
    row = state.artifact_record(artifact_id)
    if row is None:
        pytest.skip(f"recorded case unavailable: {artifact_id}")
    assert row["type"] == kind and row["object_hash"] == digest
    assert objects.verify(digest)
    return objects.get_bytes(digest)


def _public_pair(question, entity, metric, period, unit, value, citation, statement, misreading):
    from astock.research.presentation import ResponseGateway, audit_public_answer
    from astock.schemas.presentation import (
        NarrativeFactBinding,
        ResearchNarrativeBundle,
        ResponseTaskType,
    )

    binding = NarrativeFactBinding(
        entity=entity, metric=metric, period=period, unit=unit, value=value,
        citations=[citation], statement=statement,
    )
    gateway = ResponseGateway()
    context = gateway.context(question, task_type=ResponseTaskType.FACT_QUERY)
    narrative = ResearchNarrativeBundle(
        subject=entity, task_type=context.task_type, headline=statement, fact_bindings=[binding],
    )
    answer = gateway.render(context, narrative=narrative)
    assert answer.audit.safe_to_send
    assert statement in answer.text
    changed = answer.text.replace(statement, misreading)
    assert changed != answer.text
    audit = audit_public_answer(
        changed, context=context, source_text=statement, source_statements=[statement],
        fact_bindings=[binding],
    )
    assert not audit.safe_to_send


def test_reported_net_profit_is_not_operating_cash(archive):
    paths, state, objects = archive
    release_id = "13fb057dddbecb8ced9496fa70bd1047682c9d0067c657fd3ffedfaf38aeb915"
    raw = _registered(archive, "FinancialSourceReleaseManifest", f"financial-source:{release_id}",
                      "b6b9ddddbc47f78988ff265f492da7986b660694786d4fa95a14fad0b6c85bbe")
    manifest = FinancialSourceReleaseManifest.model_validate_json(raw)
    service = FinancialSourceService(
        state, objects, FinancialSourceParquetStore(paths.parquet / "financial_sources"),
        paths.root,
    )
    release = service.read_certified_release(
        manifest.company_id, manifest.period_end, manifest.period_type,
        as_of=manifest.available_to_system_at,
    )
    assert release is not None and release.manifest.release_id == release_id
    from astock.research.registered_financial_basis import registered_annual_basis

    annual = registered_annual_basis(
        state, objects, manifest.instrument_id, manifest.period_end,
        manifest.available_to_system_at, release_id,
    )
    assert annual is not None and annual.release_id == release_id
    assert annual.shares == Decimal("462525000")
    assert registered_annual_basis(
        state, objects, "XSHE:300033", manifest.period_end,
        manifest.available_to_system_at, release_id,
    ) is None
    facts = {str(f.field_code): f for f in release.facts}
    assert facts["REVENUE"].reported_value == annual.revenue
    assert facts["NET_PROFIT_INCOME"].reported_value == Decimal("839345563.27")
    assert facts["NET_PROFIT_CASH_FLOW"].reported_value == facts["NET_PROFIT_INCOME"].reported_value
    operating_cash = facts["NET_CASH_OPERATING"].reported_value
    assert operating_cash != facts["NET_PROFIT_CASH_FLOW"].reported_value
    value = str(facts["NET_PROFIT_INCOME"].reported_value)
    year = str(manifest.period_end.year)
    statement = f"{manifest.company_id}在{year}年年报列示净利润{value}元。"
    _public_pair("年报列示的这笔数是什么？", manifest.company_id, "净利润", year, "元",
                 value, "年报", statement, statement.replace("净利润", "经营现金流净额"))


def test_revenue_growth_uses_registered_prior_year_and_observed_close(
    archive, tmp_path, monkeypatch,
):
    """Scenario inputs are illustrative. Prior revenue and the quote come from the archive."""
    from datetime import date, datetime, time
    from zoneinfo import ZoneInfo

    from astock.providers.tushare_reference import TushareMetricCapture
    from astock.research.institutional import InstitutionalResearchService
    from astock.schemas.institutional_research import (
        DriverNode,
        DriverOperation,
        DriverSensitivityRequest,
        MarketPriceAnchor,
        ValuationBuildRequest,
    )
    from tests.unit import test_institutional_research as sample

    _, source_state, source_objects = archive
    release_id = "45c2533f1d89e442bd7c3a1865e72eb87e70b98d6a80576b09b82d03429e8ca8"
    financial_id = f"financial-source:{release_id}"
    financial_hash = "3a3e4981379d9cede219eade96d6151b20ce9c8610817f777ee5445007d19765"
    _registered(archive, "FinancialSourceReleaseManifest", financial_id, financial_hash)
    quote_hash = "8d61d8ba9038129d16b66b79123dd91a9412b89d2fab7a5c68bc038949069932"
    quote_id = f"TushareMetricCapture:{quote_hash}"
    capture = TushareMetricCapture.model_validate_json(
        _registered(archive, "TushareMetricCapture", quote_id, quote_hash)
    )
    metrics = {m.metric: m.value for m in capture.metrics}
    as_of = capture.available_to_system_at
    observed_close = metrics["close"]
    assert observed_close is not None
    assert capture.subject_id == "XSHG:600018" and observed_close == Decimal("5.87")
    monkeypatch.setattr(sample, "NOW", as_of)
    monkeypatch.setattr(sample, "COMPANY", "600018")
    state, objects, local = sample._runtime(tmp_path)
    claim, evidence = "claim:scenario", "evidence:scenario"
    sample._register_claim_with_evidence(
        state, objects, claim_id=claim, evidence_id=evidence, source_id="scenario",
    )
    pack_id = sample._register_frozen_pack(
        state, objects, claim_ids=[claim], evidence_ids=[evidence],
    )
    request = sample._finalize_request(pack_id, claim, evidence)
    draft = request.driver_tree
    nodes = [
        n.model_copy(update={"unit": "ratio"}) if n.node_id == "units"
        else n.model_copy(update={
            "operation": DriverOperation.ADD, "input_node_ids": ["increment", "price"],
        }) if n.node_id == "revenue" else n
        for n in draft.nodes
    ]
    nodes += [
        DriverNode(node_id="increment", label="Revenue change", unit="CNY",
                   operation=DriverOperation.MULTIPLY, input_node_ids=["price", "units"]),
    ]
    year = date(2026, 12, 31)
    scenarios = []
    for scenario in request.forecast_scenarios:
        values = [v.model_copy(update={"period_end": year})
                  for v in scenario.input_values if v.period_end.year == 2027]
        values = [v.model_copy(update={"value": Decimal("39611497351.53")}) if v.node_id == "price"
                  else v.model_copy(update={"value": Decimal(".10")}) if v.node_id == "units" else v
                  for v in values]
        scenarios.append(scenario.model_copy(update={
            "input_values": sorted(values, key=lambda v: v.node_id),
        }))
    assumptions = [a.model_copy(update={"shares_outstanding": metrics["total_share"]})
                   for a in request.valuation_scenarios]
    request = request.model_copy(update={
        "driver_tree": draft.model_copy(update={"nodes": sorted(nodes, key=lambda n: n.node_id),
            "output_bindings": {**draft.output_bindings, "REVENUE_GROWTH_YOY": "units"}}),
        "forecast_scenarios": scenarios, "valuation_scenarios": assumptions,
    })
    bundle = local.finalize(request)
    # Load the isolated registered forecast through its real verifier. Read quote/financial
    # releases only from the archive, and write the new hypothetical valuation only to tmp_path.
    reader = InstitutionalResearchService(source_state, source_objects)
    monkeypatch.setattr(reader, "_load", local._load)
    monkeypatch.setattr(reader, "_persist", local._persist)
    for digest in (financial_hash, quote_hash):
        assert objects.put_bytes(source_objects.get_bytes(digest)).sha256 == digest
    quote = MarketPriceAnchor(
        price=observed_close,
        observed_at=datetime.combine(date(2026, 12, 1), time(15), ZoneInfo("Asia/Shanghai")),
        available_to_system_at=as_of, source_artifact_id=quote_id, source_object_hash=quote_hash,
    )
    result = reader.build_valuation(ValuationBuildRequest(
        company_id="600018", as_of=as_of, archetype=request.valuation_archetype,
        forecast_pack_artifact_id=bundle.forecast_pack_artifact_id,
        evidence_sufficiency_artifact_id=bundle.evidence_sufficiency_artifact_id,
        company_economics_artifact_id=bundle.company_economics_artifact_id,
        market_price_anchor=quote, scenario_assumptions=assumptions,
        invalidation_conditions=request.valuation_invalidation_conditions,
        driver_sensitivity_requests=[DriverSensitivityRequest(node_id="units", period_end=year,
            lower=Decimal("-.5"), upper=Decimal("3"), prior_financial_release_id=release_id)],
    ))
    stored = state.artifact_record(f"ValuationPack:{result.valuation_id}")
    assert stored is not None
    frozen = ValuationPack.model_validate_json(objects.get_bytes(stored["object_hash"]))
    [growth] = [v for v in frozen.market_implied_expectations if v.growth_measure]
    assert growth.growth_measure == "REVENUE_GROWTH_YOY"
    assert growth.growth_base_release_id == release_id
    assert growth.solution_kind == "UNIQUE_IN_AFFINE_DOMAIN"
    assert growth.research_growth_rate == Decimal(".10")
    sources = dict(zip(frozen.source_artifact_ids, frozen.source_object_hashes, strict=True))
    assert sources[financial_id] == financial_hash
    lo, hi = frozen.driver_sensitivity[0], frozen.driver_sensitivity[-1]
    assert growth.implied_value is not None
    slope = (hi.per_share_value - lo.per_share_value) / (hi.value - lo.value)
    reproduced = lo.per_share_value + (growth.implied_value - lo.value) * slope
    assert abs(reproduced - quote.price) < Decimal("0.000001")


def test_two_archived_revenues_and_quotes_price_a_staged_peer_group(archive, tmp_path, monkeypatch):
    """Prices and annual revenues are archival. The notices and comparison are isolated fixtures."""
    from datetime import date, datetime, time
    from zoneinfo import ZoneInfo

    from astock.investor_orchestration.full_research_assembly import FullResearchReceiptAssembler
    from astock.investor_orchestration.store import InvestorOrchestrationStore
    from astock.providers.tushare_reference import TushareMetricCapture
    from astock.research.price_pressure import UnverifiedPeerDenominator, calculate_price_pressure
    from astock.schemas.institutional_research import (
        IndustryPeerBinding,
        IndustryProfile,
        MarketPriceAnchor,
        PricePressureInputs,
    )
    from tests.unit import test_institutional_research as sample
    from tests.unit.test_institutional_driver_contracts import _capital_announcement

    paths, source, originals = archive
    state, objects, service = sample._runtime(tmp_path)
    archival_reader = FinancialSourceService(
        source, originals, FinancialSourceParquetStore(paths.parquet / "financial_sources"),
        paths.root,
    ).read_certified_release
    # Route only storage for the immutable financial tables to their read-only archive.
    # The production financial reader still replays its original PDF/closure/period checks.
    def archived_release(_self, *args, **kwargs):
        return archival_reader(*args, **kwargs)

    monkeypatch.setattr(FinancialSourceService, "read_certified_release", archived_release)
    refs = {
        "600018": (
            "45c2533f1d89e442bd7c3a1865e72eb87e70b98d6a80576b09b82d03429e8ca8",
            "8d61d8ba9038129d16b66b79123dd91a9412b89d2fab7a5c68bc038949069932", 23279933678,
        ),
        "600183": (
            "28dab47fbcb53c607b1e5af3d527580ca7d4d18ad4043192b81d0bea80059d9b",
            "7a0f09bf27905ac48210ac05bf71f2a822cb956fc7391880dedefdd7467f5d6b", 2429003670,
        ),
    }

    def copy_record(aid):
        row = source.artifact_record(aid)
        if row is None:
            pytest.skip(f"archived registration unavailable: {aid}")
        digest = row["object_hash"]
        assert objects.put_bytes(originals.get_bytes(digest)).sha256 == digest
        state.register_artifact(artifact_id=aid, artifact_type=row["type"],
                                schema_version=row["schema_version"], object_hash=digest,
                                input_hashes=row["input_hashes"])
        return digest

    capital = {}
    boundary = datetime.fromisoformat("2026-12-01T08:08:07.098039+00:00")
    for company, (release, quote_hash, shares) in refs.items():
        copy_record(f"financial-source:{release}")
        copy_record(f"TushareMetricCapture:{quote_hash}")
        capture = TushareMetricCapture.model_validate_json(objects.get_bytes(quote_hash))
        copy_record(capture.capture_artifact_id)
        snapshot = source.get_snapshot(capture.source_snapshot_id)
        assert snapshot is not None
        assert objects.put_bytes(originals.get_bytes(snapshot.object_sha256)).sha256 == (
            snapshot.object_sha256
        )
        state.register_snapshot(snapshot)
        assert boundary == capture.available_to_system_at
        monkeypatch.setattr(sample, "NOW", boundary)
        monkeypatch.setattr(sample, "COMPANY", company)
        capital[company] = _capital_announcement(state, objects, service, "EFFECTIVE", shares)
    period = date(2025, 12, 31)
    target, peer = "600018", "600183"
    monkeypatch.setattr(sample, "COMPANY", target)
    wrong_unit = _capital_announcement(state, objects, service, "EFFECTIVE", refs[target][2], "HKD")
    claim, evidence = "claim:comparison-fixture", "evidence:comparison-fixture"
    sample._register_claim_with_evidence(state, objects, claim_id=claim, evidence_id=evidence,
                                         source_id="isolated-comparison-fixture")
    pack = sample._register_frozen_pack(state, objects, claim_ids=[claim], evidence_ids=[evidence])
    request = sample._finalize_request(pack, claim, evidence)
    listing = f"XSHG:{peer}"
    business_peer = IndustryPeerBinding(
        issuer_id=peer, instrument_ids=(listing,), valuation_instrument_id=listing,
        competition_basis="Isolated functional comparison", evidence_ids=[evidence],
        multiple_fields=("ps",), comparable_basis="Audited CNY annual revenue per issued share",
        denominator_period_ends={"ps": period}, financial_release_id=refs[peer][0],
        share_capital_claim=capital[peer],
    )
    qualitative = IndustryPeerBinding(
        issuer_id="fixture-loss", instrument_ids=("XSHG:600002", "XHKG:00002"),
        competition_basis="Staged loss-making competitor, no verified per-share basis",
        evidence_ids=[evidence],
    )
    quote = MarketPriceAnchor(
        price=Decimal("5.87"), observed_at=datetime.combine(
            date(2026, 12, 1), time(15), ZoneInfo("Asia/Shanghai"),
        ), available_to_system_at=boundary,
        source_artifact_id=f"TushareMetricCapture:{refs[target][1]}",
        source_object_hash=refs[target][1],
    )
    assembler = FullResearchReceiptAssembler(InvestorOrchestrationStore(state.path))
    for group in ((business_peer, qualitative), (qualitative, business_peer)):
        draft = request.industry_profile.model_copy(update={"peer_bindings": group})
        frozen = service.finalize(request.model_copy(update={"industry_profile": draft}))
        registered = state.artifact_record(frozen.industry_profile_artifact_id)
        assert registered is not None
        profile = IndustryProfile.model_validate_json(objects.get_bytes(registered["object_hash"]))
        outcome = assembler._industry(profile).model_copy(update={"created_at": boundary})
        assert set(outcome.peer_set) == {peer, "fixture-loss"}
        ref = objects.put_json(outcome.model_dump(mode="json"))
        group_id = f"IndustryResearchOutcome:{ref.sha256}"
        state.register_artifact(
            artifact_id=group_id, artifact_type="IndustryResearchOutcome",
            schema_version=outcome.schema_version, object_hash=ref.sha256,
            input_hashes=[registered["object_hash"]],
        )
        inputs = PricePressureInputs(
            instrument_id=f"XSHG:{target}", method="same-period P/S",
            assumption="constant sales per ordinary share", evidence_ids=(evidence,),
            source_artifact_id=quote.source_artifact_id, peer_group_artifact_id=group_id,
            comparison_scope="PEERS", multiple_field="ps", denominator_period_end=period,
            financial_release_id=refs[target][0], share_capital_claim=capital[target],
            comparison_artifact_ids=(f"TushareMetricCapture:{refs[peer][1]}",),
        )
        result = calculate_price_pressure(state, objects, inputs, quote, boundary)
        target_ps = Decimal("5.87") * 23279933678 / Decimal("39611497351.53")
        peer_ps = Decimal("74.18") * 2429003670 / Decimal("28431138459.44")
        assert result.usable_observations == 1 and result.comparison_multiple is not None
        assert result.observed_multiple is not None
        assert abs(result.observed_multiple - target_ps) < Decimal("1e-20")
        assert abs(result.comparison_multiple - peer_ps) < Decimal("1e-20")
        conditional = peer_ps * Decimal("39611497351.53") / 23279933678
        assert abs(result.conditional_price - conditional) < Decimal("1e-20")
        for release, _, _ in refs.values():
            assert f"financial-source:{release}" in result.denominator_bindings
        for correction in (
            {"share_capital_claim": capital[peer]}, {"share_capital_claim": wrong_unit},
            {"denominator_period_end": date(2024, 12, 31)},
        ):
            with pytest.raises(UnverifiedPeerDenominator):
                calculate_price_pressure(
                    state, objects, inputs.model_copy(update=correction), quote, boundary,
                )


def test_policy_credit_is_not_issuer_cash(archive):
    import json

    digest = "f41727ebaf483f407203aef947fada3297cc0f0777155ee2cc68d6d029c7da2d"
    profile = json.loads(_registered(
        archive, "PolicyRegimeProfile", f"PolicyRegimeProfile:{digest}", digest,
    ))
    [measure] = profile["measures"]
    assert measure["instrument"] == "CREDIT" and measure["stage"] == "IMPLEMENTING"
    [event] = measure["events"]
    assert "新发放信贷超过28万亿元" in event["source"]["excerpt"]
    assert event["source"]["evidence_id"] in profile["evidence_ids"]
    assert "未回款" in measure["invalidation_condition"] and measure["funding_source"] is None
    excerpt = event["source"]["excerpt"]
    value = "28" if "新发放信贷超过28万亿元" in excerpt else ""
    statement = f"政策文件披露实施期间新发放信贷超过{value}万亿元。"
    _public_pair("这项政策记载的是信贷还是公司回款？", "政策", "新发放信贷", "实施期间",
                 "万亿元", value, "政策文件", statement,
                 statement.replace("新发放信贷", "公司已回款"))


def test_multiple_price_is_conditional_on_an_unchanged_denominator(archive):
    digest = "d32af32fcfc0d0b2451e0670bb4c613bb17fc6f095903719e44e1dd20638dfb0"
    pack = ValuationPack.model_validate_json(
        _registered(archive, "ValuationPack", f"ValuationPack:{digest}", digest)
    )
    anchor = next(a for a in pack.pressure_anchors if a.comparison_scope == "HISTORY")
    assert anchor.multiple_field == "pe_ttm"
    assert anchor.comparison_multiple == Decimal("50.2417")
    assert anchor.observed_multiple is not None and anchor.comparison_multiple is not None
    earnings_per_share = anchor.quote_price / anchor.observed_multiple
    assert anchor.conditional_price == earnings_per_share * anchor.comparison_multiple
    assert pack.company_id == "300033" and not pack.scenario_prices_are_targets
    assert not pack.market_implied_expectations
    value = str(anchor.conditional_price.quantize(Decimal(".01")))
    statement = f"{pack.company_id}历史估值记录显示，每股盈利不变时，条件价格为每股{value}元。"
    _public_pair("每股盈利不变时估值对应多少钱？", pack.company_id, "条件价格", "历史",
                 "元", value, "估值记录", statement, statement.replace("条件价格", "买入目标价"))


def test_undisclosed_thesis_kpi_does_not_trigger_a_breach(archive):
    import json

    key = "catalyst-monitor:794c18955c16c3347148a4f209c5de7e0a7bfac840fd75afe3dd624736ea0a54"
    result = json.loads(_registered(archive, "CatalystMonitorReport", key,
                                    "9e3833174c3a6337d125639cf657c681aabea6e01346bd2feacb0d7cfc616333"))
    kpi = "receivables_growth_less_revenue_growth"
    assert result["observation_status"][kpi] == "NOT_DISCLOSED"
    assert kpi in result["missing_kpi_ids"] and kpi not in result["triggered_kpi_ids"]
    assert result["evaluated_status"] == result["prior_status"]
    statement = "跟踪记录显示，本次应收与收入增速差的披露状态为尚未披露。"
    _public_pair("应收与收入增速差已经触发了吗？", "应收与收入增速差", "披露状态", "本次",
                 "状态", "尚未披露", "跟踪记录", statement, statement.replace("尚未披露", "已触发"))


def test_decision_freeze_keeps_original_question_identity(archive):
    import json

    key = "InvestorDecisionFreeze:b55b16154226d79f6c08c2813964c6f1e2a8213b3059a3561c3861413dbfdea9"
    result = json.loads(_registered(archive, "InvestorDecisionFreeze", key,
                                    "d1f5188b619c339048f67d9ba3f8300b54783aaef5d231b87bef6060fb449131"))
    prior, derived = result["original_request"], result["decision_request"]
    assert derived["parent_request_id"] == prior["request_id"] != derived["request_id"]
    assert derived["raw_text"] == prior["raw_text"]
    assert derived["question_time"] == prior["question_time"]
    assert derived["decision_time"] == result["frozen_at"] and prior["decision_time"] is None
    assert not derived.get("supersedes_request_id")
    day = prior["question_time"][:10]
    statement = f"原始提问记录显示，派生研究沿用{day}提交的问题。"
    _public_pair("这个日期是原提问时间还是一次新提问？", "派生研究", "沿用", day, "问题",
                 day, "原始提问记录", statement, statement.replace("沿用", "替换"))


def test_resumed_research_preserves_request_and_does_not_authorize_trades(archive):
    import json

    digest = "3c0258704187f40dc7fee29f2f7677a546029255690ef2f8d1bcbfe31fa05040"
    run = "3e5f1f063735db00b88a0047bd984ce954cef5a717e18039a0cb51e2d1daf7cb"
    key = f"CurrentResearchContinuation:current-research-continuation:{run}:{digest}"
    result = json.loads(_registered(archive, "CurrentResearchContinuation", key, digest))
    assert result["same_request_continuation_required"] and result["request_id"]
    assert result["status"] == "READY_FOR_INVESTOR_VIEW" and result["investor_view_allowed"]
    assert not result["paper_ledger_write_allowed"]
    statement = "研究续办记录显示，本次办理状态为研究意见可供阅读，尚未授权记账。"
    _public_pair("恢复研究后能否直接记账？", "研究意见", "办理状态", "本次", "状态",
                 "尚未授权记账", "研究续办记录", statement,
                 statement.replace("尚未授权记账", "已授权记账"))
