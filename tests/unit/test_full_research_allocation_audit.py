"""Negative receipt replays protect the mandate and attribution, beyond object hashes."""
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest

from astock.investor_orchestration.full_research import FullResearchRecommendationService
from astock.paper_trading.operation import load_paper_trading_rules
from astock.paper_trading.replay import load_fee_schedule
from tests.unit.test_full_research_recommendation import (
    NOW,
    _build_receipt,
    _candidate,
    _factor,
    _request,
    _valuation,
)


def _receipt(count=2):
    service = FullResearchRecommendationService()
    receipt = _build_receipt(
        service, _request(f"本金10万，推荐{count}只股票", request_id=f"audit-{count}"),
        candidate_count=count,
    )
    return service, receipt


def _audit_copy(receipt):
    audit = deepcopy(receipt.portfolio.allocation_audit)
    changed = receipt.model_copy(update={
        "portfolio": receipt.portfolio.model_copy(update={"allocation_audit": audit}),
    })
    return changed, audit


def test_new_receipt_replays_versioned_decimal_policy():
    service, receipt = _receipt()
    service._verify_full_investment_allocation(receipt, require_current=True)


@pytest.mark.parametrize(
    "field", ["fees", "slippage", "residual_cash", "nominal_value", "distance"],
)
def test_alternative_amount_cannot_be_forged(field):
    service, original = _receipt()
    changed, audit = _audit_copy(original)
    audit["alternatives"][0][field] = Decimal(str(audit["alternatives"][0][field])) + 1
    with pytest.raises(ValueError, match="frozen alternative"):
        service._verify_full_investment_allocation(changed, require_current=True)


def test_partial_roster_cannot_shrink_equal_weight_reference():
    service, original = _receipt()
    changed, audit = _audit_copy(original)
    assert len(audit["roster_inputs"]) == 2
    audit["roster_inputs"] = audit["roster_inputs"][:1]
    audit["eligible_count"] = audit["reference_count"] = 1
    with pytest.raises(ValueError, match="complete economic admission"):
        service._verify_full_investment_allocation(changed, require_current=True)


def test_frozen_audit_cannot_relax_explicit_single_name_limit():
    service, receipt = _receipt()
    contract = receipt.request_contract
    assumptions = contract.portfolio_assumptions.model_copy(update={
        "user_constraints": {"max_single_weight": 0.4},
    })
    changed = receipt.model_copy(update={
        "request_contract": contract.model_copy(update={"portfolio_assumptions": assumptions}),
    })
    with pytest.raises(ValueError, match="explicit investor constraint"):
        service._verify_full_investment_allocation(changed)


def test_missing_correlation_source_cannot_justify_empty_basket():
    service, original = _receipt()
    changed, audit = _audit_copy(original)
    audit["max_corr"] = Decimal("0.6")
    audit["pairwise_source"] = {}
    audit["pairwise_correlations"] = {}
    changed = changed.model_copy(update={
        "portfolio": changed.portfolio.model_copy(update={"positions": ()}),
    })
    with pytest.raises(ValueError, match="frozen risk source"):
        service._verify_frozen_correlations(changed)


@pytest.mark.parametrize("explicit_clock", [False, True], ids=["undated-rules", "dated-rules"])
def test_independent_fee_rule_loads_reproduce_selection_roster(tmp_path, explicit_clock):
    service = FullResearchRecommendationService()
    config = service.project_root / "configs"
    fee_file = tmp_path / "fees.yaml"
    data = (config / "fee_rules.yaml").read_text(encoding="utf-8")
    source_time = NOW - timedelta(days=3)
    if explicit_clock:
        data += f'\ncreated_at: "{source_time.isoformat()}"\n'
    fee_file.write_text(data, encoding="utf-8")
    rules = load_paper_trading_rules(config / "paper_trading_rules.yaml")
    code = "XSHG:600000"
    candidate = _candidate(code, _factor(code))
    valuation = _valuation(code)
    rosters = []
    for _ in range(2):
        fees = load_fee_schedule(fee_file)
        assert ("created_at" in fees.model_fields_set) is explicit_clock
        assets, exclusions = service._selection_assets(
            eligible=(candidate,), return_limits=(None, None), valuations={code: valuation},
            rules=rules, fees=fees, as_of=NOW, transaction_cost_rate=Decimal("0.0003"),
            slippage_rate=Decimal("0.0002"), security_markets={}, minimum_margin=Decimal("0.1"),
        )
        assert not exclusions and len(assets) == 1
        schedule = assets[0].schedule
        assert schedule is not None
        assert schedule.created_at == (source_time if explicit_clock else NOW)
        terms = fees.model_dump(exclude={"created_at"})
        assert schedule.model_dump(exclude={"created_at"}) == terms
        rosters.append(assets)
    assert rosters[0] == rosters[1]
