from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

import astock.candidates.seeds as seeds_module
from astock.candidates.discovery_bridge import VERIFIED_DISCOVERY_MARKER
from astock.candidates.discovery_runtime import ActiveDiscoveryRegistryBinding
from astock.candidates.seeds import ResearchSeedProviderRouter, ResearchSeedService, _RawMarketRow
from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.schemas.discovery_runtime import VerifiedDiscoverySeedRelease
from astock.schemas.evidence import SourceSnapshot
from astock.schemas.market import Market
from astock.schemas.research_seeds import (
    ResearchSeed,
    ResearchSeedOrigin,
    ResearchSeedRequest,
    ResearchSeedStatus,
    ResearchUniverseCoverageStatus,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 8, 11, 4, 0, tzinfo=UTC)


class _FakeVisualSkills:
    def __init__(self, release: dict[str, object], rows: list[dict[str, object]]) -> None:
        self.release_row = release
        self.rows = rows

    def latest_release_any(self) -> dict[str, object]:
        return self.release_row

    def overlay_skill_rows(self, release_id: str) -> list[dict[str, object]]:
        assert release_id == self.release_row["release_id"]
        return self.rows

    def release(self, release_id: str) -> dict[str, object] | None:
        return self.release_row if release_id == self.release_row["release_id"] else None


class _FakeSeedProvider:
    def __init__(self, state: StateStore, objects: ObjectStore) -> None:
        self.state = state
        self.objects = objects
        self.market_payloads = {
            Market.XSHG: self._market_payload(
                Market.XSHG,
                [
                    ("600001", "芯片甲", 20.0, 800_000_000.0, 3.0, 50_000_000_000.0, 9.0),
                    ("600002", "银行乙", 10.0, 500_000_000.0, 1.0, 100_000_000_000.0, -8.0),
                ],
            ),
            Market.XSHE: self._market_payload(
                Market.XSHE,
                [
                    ("000001", "芯片丙", 30.0, 650_000_000.0, 2.0, 40_000_000_000.0, -9.5),
                    ("300001", "消费丁", 15.0, 300_000_000.0, 5.0, 20_000_000_000.0, 11.0),
                ],
            ),
            Market.BJSE: self._market_payload(
                Market.BJSE,
                [("920001", "小盘戊", 12.0, 10_000_000.0, 3.0, 1_000_000_000.0, 15.0)],
            ),
        }
        self.boards = {
            "rc": 0,
            "data": {
                "diff": [
                    {"f12": "BK1036", "f14": "半导体"},
                    {"f12": "BK0475", "f14": "银行"},
                    {"f12": "BK0438", "f14": "食品饮料"},
                ]
            },
            "_astock_request": {"purpose": "EXPERT_DOMAIN_TAXONOMY"},
        }
        self.constituents = {
            "BK1036": self._constituent_payload("BK1036", ["600001", "000001"]),
            "BK0475": self._constituent_payload("BK0475", ["600002"]),
            "BK0438": self._constituent_payload("BK0438", ["300001"]),
        }

    @staticmethod
    def _market_payload(
        market: Market,
        rows: list[tuple[str, str, float, float, float, float, float]],
    ) -> dict[str, object]:
        return {
            "rc": 0,
            "data": {
                "total": len(rows),
                "diff": [
                    {
                        "f12": symbol,
                        "f14": name,
                        "f2": price,
                        "f6": amount,
                        "f8": turnover,
                        "f21": float_cap,
                        "f3": pct_change,
                    }
                    for symbol, name, price, amount, turnover, float_cap, pct_change in rows
                ],
            },
            "_astock_request": {"market": market.value, "purpose": "RESEARCH_SEED_ONLY"},
        }

    def _constituent_payload(self, board: str, symbols: list[str]) -> dict[str, object]:
        by_symbol: dict[str, dict[str, object]] = {}
        for payload in self.market_payloads.values():
            rows = cast(dict[str, object], payload["data"])["diff"]
            assert isinstance(rows, list)
            for row in rows:
                assert isinstance(row, dict)
                by_symbol[str(row["f12"])] = row
        return {
            "rc": 0,
            "data": {"diff": [by_symbol[item] for item in symbols]},
            "_astock_request": {
                "board_code": board,
                "purpose": "EXPERT_DOMAIN_CONSTITUENTS",
            },
        }

    def _snapshot(self, label: str, payload: dict[str, object]) -> SourceSnapshot:
        ref = self.objects.put_json(payload)
        snapshot = SourceSnapshot(
            snapshot_id=f"fake-seed:{label}:{ref.sha256}",
            source_id="fake-seed-provider",
            object_sha256=ref.sha256,
            fetched_at=NOW,
            available_to_system_at=NOW,
            source_url=f"https://example.invalid/{label}",
            mime="application/json",
            byte_size=ref.byte_size,
            rights_status="PUBLIC_RESEARCH_FIXTURE",
            created_at=NOW,
        )
        self.state.register_snapshot(snapshot)
        return snapshot

    def fetch_seed_snapshot(
        self, market: Market, *, live: bool = False
    ) -> tuple[dict[str, object], SourceSnapshot]:
        del live
        payload = self.market_payloads[market]
        return payload, self._snapshot(f"market-{market.value}", payload)

    def fetch_industry_boards(
        self, *, live: bool = False
    ) -> tuple[dict[str, object], SourceSnapshot]:
        del live
        return self.boards, self._snapshot("industry-boards", self.boards)

    def fetch_industry_constituents(
        self, board_code: str, *, live: bool = False
    ) -> tuple[dict[str, object], SourceSnapshot]:
        del live
        payload = self.constituents[board_code]
        return payload, self._snapshot(f"industry-{board_code}", payload)


def _skill(author: str, skill_id: str, text: str) -> dict[str, object]:
    payload = {
        "final_skill_id": skill_id,
        "author_source_id": author,
        "skill_name": text,
        "decision_question": f"如何判断{text}？",
        "core_principle": f"围绕{text}建立研究框架并回到公司事实验证。",
        "applicable_conditions": [text],
        "required_evidence": [f"{text}证据"],
        "positive_signals": [],
        "negative_signals": [],
    }
    return {"skill_json": json.dumps(payload, ensure_ascii=False)}


def _service(tmp_path: Path) -> tuple[ResearchSeedService, StateStore, ObjectStore]:
    state = StateStore(tmp_path / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "objects")
    provider = _FakeSeedProvider(state, objects)
    service = ResearchSeedService(
        project_root=PROJECT_ROOT,
        state=state,
        objects=objects,
        provider=provider,
    )
    release_ref = objects.put_json({"release": "test-composite"})
    release: dict[str, object] = {
        "release_id": "knowledge-registry-v2:test",
        "release_object_hash": release_ref.sha256,
    }
    rows = [
        *[_skill("zhihu:expert-a", f"skill:semi:{index}", "半导体芯片") for index in range(5)],
        _skill("zhihu:expert-a", "skill:bank:a", "银行"),
        *[_skill("zhihu:expert-b", f"skill:bank:{index}", "银行") for index in range(4)],
        _skill("zhihu:expert-b", "skill:semi:b", "半导体"),
    ]
    cast(Any, service).visual_skills = _FakeVisualSkills(release, rows)
    service.author_names.update({"zhihu:expert-a": "专家A", "zhihu:expert-b": "专家B"})
    return service, state, objects


def test_market_seed_score_is_not_directional() -> None:
    rows = [
        _RawMarketRow(
            company_id="600001",
            market=Market.XSHG,
            name="上涨股",
            price=10,
            amount_cny=100_000_000,
            turnover_rate=2,
            float_market_cap_cny=10_000_000_000,
            industry_label=None,
            snapshot_id="snap:a",
        ),
        _RawMarketRow(
            company_id="600002",
            market=Market.XSHG,
            name="下跌股",
            price=10,
            amount_cny=100_000_000,
            turnover_rate=2,
            float_market_cap_cny=10_000_000_000,
            industry_label=None,
            snapshot_id="snap:b",
        ),
    ]

    scored = ResearchSeedService._score_market_rows(
        rows,
        minimum_amount=1,
        minimum_float_cap=1,
    )

    assert scored[0].market_score == scored[1].market_score


def test_expert_domains_are_derived_from_current_skill_text(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    request = ResearchSeedRequest(
        as_of=NOW,
        minimum_domain_skill_count=3,
        created_at=NOW,
    )
    rows = cast(Any, service.visual_skills).rows

    profiles = service._expert_profiles(
        release_id="knowledge-registry-v2:test",
        rows=rows,
        boards=[("BK1036", "半导体"), ("BK0475", "银行")],
        request=request,
    )

    by_author = {item.author_source_id: item for item in profiles}
    assert [item.board_name for item in by_author["zhihu:expert-a"].domains] == ["半导体"]
    assert [item.board_name for item in by_author["zhihu:expert-b"].domains] == ["银行"]

    changed = [
        *[_skill("zhihu:expert-a", f"skill:bank-new:{index}", "银行") for index in range(5)],
        _skill("zhihu:expert-a", "skill:semi-old", "半导体"),
    ]
    changed_profiles = service._expert_profiles(
        release_id="knowledge-registry-v2:test2",
        rows=changed,
        boards=[("BK1036", "半导体"), ("BK0475", "银行")],
        request=request,
    )
    assert [item.board_name for item in changed_profiles[0].domains] == ["银行"]


def test_expert_domain_gate_uses_absolute_skill_count_not_author_share(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    rows = [
        *[_skill("zhihu:dilution", f"skill:semi:{index}", "半导体芯片") for index in range(3)],
        *[
            _skill("zhihu:dilution", f"skill:unrelated:{index}", f"通用研究框架{index}")
            for index in range(300)
        ],
    ]
    request = ResearchSeedRequest(
        as_of=NOW,
        minimum_domain_skill_count=3,
        created_at=NOW,
    )

    profiles = service._expert_profiles(
        release_id="knowledge-registry-v2:dilution",
        rows=rows,
        boards=[("BK1036", "半导体")],
        request=request,
    )

    assert len(profiles) == 1
    assert [item.board_name for item in profiles[0].domains] == ["半导体"]
    assert profiles[0].domains[0].matched_skill_count == 3
    assert profiles[0].domains[0].skill_share < 0.015


def test_shadow_missing_history_preserves_seed_membership_and_capabilities(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    request = ResearchSeedRequest(as_of=NOW, max_market_seeds=3, created_at=NOW)
    baseline = service.generate(request)
    shadow = service.generate(request.model_copy(update={"liquidity_release_id": "missing"}))
    assert shadow.seeds == baseline.seeds
    assert shadow.liquidity_comparison is not None
    assert shadow.liquidity_comparison.status == "NOT_EVALUABLE"
    assert "REGISTERED_CANDIDATE_RELEASE_UNAVAILABLE" in shadow.liquidity_comparison.reasons
    assert shadow.universe_coverage_proof == baseline.universe_coverage_proof
    assert not shadow.recommendation_allowed and not shadow.candidate_record_write_allowed


def test_research_seed_report_excludes_legacy_visual_overlay_and_audits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, state, _ = _service(tmp_path)
    monkeypatch.setattr(
        service.visual_skills,
        "latest_release_any",
        lambda: (_ for _ in ()).throw(AssertionError("production must not read visual release")),
    )
    request = ResearchSeedRequest(
        as_of=NOW,
        max_total_seeds=10,
        max_market_seeds=3,
        max_expert_seeds_per_author=2,
        minimum_domain_skill_count=3,
        minimum_amount_cny=20_000_000,
        minimum_float_market_cap_cny=2_000_000_000,
        created_at=NOW,
    )

    report = service.generate(request)

    assert report.status.value == "READY"
    assert report.registry_release_id is None
    assert report.seeds
    assert report.market_seed_count > 0
    assert report.expert_seed_count == 0
    assert "LEGACY_EXPERT_DOMAIN_OVERLAY_RETIRED" in report.warning_codes
    assert report.universe_coverage_status is ResearchUniverseCoverageStatus.FULL
    assert report.universe_coverage_level.value == "ENGINEERING_HIGH_COVERAGE"
    assert not report.formal_full_market_coverage_allowed
    assert "FORMAL_UNIVERSE_DENOMINATOR_NOT_RECONCILED" in report.warning_codes
    assert report.market_coverage_ratios == {
        Market.XSHG: 1.0,
        Market.XSHE: 1.0,
        Market.BJSE: 1.0,
    }
    assert not report.recommendation_allowed
    assert not report.candidate_record_write_allowed
    assert not report.paper_ledger_write_allowed
    semi = next(item for item in report.seeds if item.company_id == "600001")
    assert ResearchSeedOrigin.MARKET in semi.origins
    assert ResearchSeedOrigin.EXPERT_SKILL not in semi.origins
    assert semi.expert_author_source_ids == []
    assert semi.expert_domain_names == []
    assert semi.requires_candidate_evidence
    assert semi.requires_deep_research
    artifact_id = f"ResearchSeedReport:{report.report_id}"
    assert state.artifact_record(artifact_id) is not None
    assert service.audit(artifact_id)["status"] == "PASS"


def test_partial_market_coverage_is_observation_only(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    payload = cast(Any, service.provider).market_payloads[Market.XSHG]
    cast(dict[str, object], payload["data"])["total"] = 3

    report = service.generate(ResearchSeedRequest(as_of=NOW, created_at=NOW))

    assert report.universe_coverage_status is ResearchUniverseCoverageStatus.PARTIAL
    assert not report.formal_full_market_coverage_allowed
    assert report.market_coverage_ratios[Market.XSHG] == 2 / 3
    assert any(
        item.startswith("MARKET_SEED_UNIVERSE_PARTIAL:XSHG:") for item in report.warning_codes
    )


def test_full_universe_with_zero_eligible_market_candidates_is_not_unavailable(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)
    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            minimum_amount_cny=10_000_000_000_000,
            minimum_float_market_cap_cny=10_000_000_000_000,
            created_at=NOW,
        )
    )

    assert report.status is ResearchSeedStatus.EMPTY
    assert report.universe_coverage_status is ResearchUniverseCoverageStatus.FULL
    assert report.universe_coverage_level.value == "ENGINEERING_HIGH_COVERAGE"
    assert not report.formal_full_market_coverage_allowed
    assert report.market_seed_count == 0
    assert "CURRENT_MARKET_SCAN_ZERO_ELIGIBLE_CANDIDATES" in report.warning_codes
    assert "CURRENT_MARKET_SEED_UNIVERSE_UNAVAILABLE" not in report.warning_codes


def test_unavailable_universe_is_distinct_from_zero_eligible_candidates(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)

    def unavailable(*args, **kwargs):
        del args, kwargs
        raise ValueError("all market snapshot providers unavailable")

    cast(Any, service.provider).fetch_seed_snapshot = unavailable
    report = service.generate(ResearchSeedRequest(as_of=NOW, created_at=NOW))

    assert report.universe_coverage_status is ResearchUniverseCoverageStatus.UNAVAILABLE
    assert not report.formal_full_market_coverage_allowed
    assert "CURRENT_MARKET_SEED_UNIVERSE_UNAVAILABLE" in report.warning_codes
    assert "CURRENT_MARKET_SCAN_ZERO_ELIGIBLE_CANDIDATES" not in report.warning_codes


def test_live_seed_router_continues_past_partial_provider_to_full_fallback(
    tmp_path: Path,
) -> None:
    state = StateStore(tmp_path / "router.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "router-objects")
    primary = _FakeSeedProvider(state, objects)
    fallback = _FakeSeedProvider(state, objects)
    cast(dict[str, object], primary.market_payloads[Market.XSHG]["data"])["total"] = 3
    router = ResearchSeedProviderRouter(
        primary,
        fallback,
        minimum_rows_by_market={Market.XSHG: 1, Market.XSHE: 1, Market.BJSE: 1},
        state=state,
        objects=objects,
    )

    payload, _ = router.fetch_seed_snapshot(Market.XSHG, live=True)

    assert cast(dict[str, object], payload["data"])["total"] == 2


def test_seed_id_depends_on_skill_support_and_snapshots(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=10,
            max_market_seeds=3,
            max_expert_seeds_per_author=2,
            minimum_domain_skill_count=3,
            created_at=NOW,
        )
    )
    seed = next(item for item in report.seeds if item.company_id == "600001")
    assert seed.seed_id.startswith("research-seed:")
    assert seed.seed_id != "research-seed:" + content_hash(seed.company_id)


def test_verified_discovery_release_enters_seed_funnel_without_generic_expert_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, state, objects = _service(tmp_path)
    registry_ref = objects.put_json({"registry": "audited-semantic"})
    binding = ActiveDiscoveryRegistryBinding(
        run_id="run:test",
        release_id="knowledge-semantic-admission:test",
        object_hash=registry_ref.sha256,
    )
    monkeypatch.setattr(
        seeds_module,
        "active_discovery_registry_binding",
        lambda _state, _objects: binding,
    )
    discovery_seed = ResearchSeed(
        seed_id="research-seed:verified-test",
        company_id="600001",
        market=Market.XSHG,
        name="芯片甲",
        origins=[ResearchSeedOrigin.EXPERT_SKILL],
        research_priority_score=0.95,
        expert_domain_names=["DISCOVERY_EVENT"],
        expert_domain_support_skill_ids=["EventToAlphaSkill"],
        reason_codes=[
            "DISCOVERY_CHANNEL:EVENT",
            "DISCOVERY_METHOD:EventToAlphaSkill",
            "DISCOVERY_THESIS:thesis:verified-test",
            VERIFIED_DISCOVERY_MARKER,
        ],
    )
    release = VerifiedDiscoverySeedRelease(
        release_id="verified-discovery-seeds:test",
        as_of=NOW,
        active_registry_release_id=binding.release_id,
        active_registry_object_hash=binding.object_hash,
        discovery_method_catalog_hash="b" * 64,
        seeds=[discovery_seed],
        source_object_hashes=[binding.object_hash],
        created_at=NOW,
    )
    release_ref = objects.put_json(release.model_dump(mode="json"))
    state.register_artifact(
        artifact_id=f"VerifiedDiscoverySeedRelease:{release.release_id}",
        artifact_type="VerifiedDiscoverySeedRelease",
        schema_version=release.schema_version,
        object_hash=release_ref.sha256,
        input_hashes=release.source_object_hashes,
    )

    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=10,
            max_market_seeds=3,
            max_expert_seeds_per_author=10,
            created_at=NOW,
        )
    )

    merged = next(item for item in report.seeds if item.company_id == "600001")
    assert ResearchSeedOrigin.MARKET in merged.origins
    assert ResearchSeedOrigin.EXPERT_SKILL in merged.origins
    assert VERIFIED_DISCOVERY_MARKER in merged.reason_codes
    assert "DISCOVERY_THESIS:thesis:verified-test" in merged.reason_codes
    assert report.registry_release_id == binding.release_id
    assert report.registry_release_object_hash == binding.object_hash
    assert release_ref.sha256 in report.source_object_hashes
    assert report.expert_seed_count == 1
    assert "VERIFIED_DISCOVERY_SEED_RELEASE_UNAVAILABLE" not in report.warning_codes
    artifact_id = f"ResearchSeedReport:{report.report_id}"
    assert service.audit(artifact_id)["status"] == "PASS"

    discovery_report = service.generate(ResearchSeedRequest(
        as_of=NOW, max_market_seeds=0, max_breadth_challenger_seeds=0,
        max_long_horizon_value_seeds=0, max_existing_candidate_seeds=0,
        created_at=NOW,
    ))
    screened, = discovery_report.seeds
    assert screened.origins == discovery_seed.origins
    assert screened.seed_id != discovery_seed.seed_id
    assert screened.market_liquidity_score == merged.market_liquidity_score
    assert screened.amount_cny == 800_000_000 and screened.current_price == 20
    assert screened.source_snapshot_ids and discovery_seed.source_snapshot_ids == []
    assert service.audit(f"ResearchSeedReport:{discovery_report.report_id}")["status"] == "PASS"


def test_retired_expert_overlay_priority_bonus_no_longer_changes_seed_priority(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)

    def request(bonus: float) -> ResearchSeedRequest:
        return ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=10,
            max_market_seeds=3,
            max_expert_seeds_per_author=2,
            minimum_domain_skill_count=3,
            expert_overlay_max_priority_bonus=bonus,
            created_at=NOW,
        )

    without_overlay = service.generate(request(0.0))
    with_overlay = service.generate(request(0.20))

    low = next(item for item in without_overlay.seeds if item.company_id == "600001")
    high = next(item for item in with_overlay.seeds if item.company_id == "600001")
    assert high.research_priority_score == low.research_priority_score
    assert "LEGACY_EXPERT_DOMAIN_OVERLAY_RETIRED" in with_overlay.warning_codes


def test_long_horizon_value_challenger_adds_cheap_nonblind_company(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    provider = cast(Any, service.provider)
    for payload in provider.market_payloads.values():
        data = cast(dict[str, object], payload["data"])
        rows = cast(list[dict[str, object]], data["diff"])
        for row in rows:
            symbol = str(row["f12"])
            row["f9"] = {
                "600001": 35.0,
                "600002": 6.0,
                "000001": 80.0,
                "300001": 25.0,
                "920001": 18.0,
            }[symbol]
            row["f23"] = {
                "600001": 3.0,
                "600002": 0.7,
                "000001": 8.0,
                "300001": 2.5,
                "920001": 1.8,
            }[symbol]

    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=1,
            max_long_horizon_value_seeds=1,
            max_breadth_challenger_seeds=0,
            max_expert_seeds_per_author=0,
            minimum_amount_cny=20_000_000,
            minimum_float_market_cap_cny=2_000_000_000,
            created_at=NOW,
        )
    )

    blind = [item for item in report.seeds if ResearchSeedOrigin.MARKET in item.origins]
    value = [
        item
        for item in report.seeds
        if ResearchSeedOrigin.LONG_HORIZON_VALUE in item.origins
        and ResearchSeedOrigin.MARKET not in item.origins
    ]
    assert [item.company_id for item in blind] == ["000001"]
    assert [item.company_id for item in value] == ["600002"]
    assert value[0].pe_ttm == 6.0
    assert value[0].pb_mrq == 0.7
    assert value[0].long_horizon_value_score is not None
    assert "LONG_HORIZON_VALUE_RESEARCH_SEED" in value[0].reason_codes
    assert report.market_seed_count == 1
    assert report.long_horizon_value_seed_count == 1
    assert value[0].recommendation_allowed is False


def test_blind_market_budget_remains_pure_market_score_with_industry_metadata(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)
    provider = cast(Any, service.provider)
    provider.market_payloads[Market.XSHG]["official_industry_by_symbol"] = {
        "600001": "电子元器件制造业",
        "600002": "金融业",
    }
    provider.market_payloads[Market.XSHE]["official_industry_by_symbol"] = {
        "000001": "电子元器件制造业",
        "300001": "食品饮料制造业",
    }

    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=2,
            max_long_horizon_value_seeds=0,
            max_breadth_challenger_seeds=0,
            max_expert_seeds_per_author=0,
            minimum_amount_cny=20_000_000,
            minimum_float_market_cap_cny=2_000_000_000,
            created_at=NOW,
        )
    )

    blind = [item for item in report.seeds if ResearchSeedOrigin.MARKET in item.origins]
    assert {item.company_id for item in blind} == {"600001", "000001"}
    assert {item.industry_label for item in blind} == {"电子元器件制造业"}
    assert all(item.recommendation_allowed is False for item in blind)


def test_long_horizon_value_budget_round_robins_across_industries(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    provider = cast(Any, service.provider)
    provider.market_payloads[Market.XSHG]["official_industry_by_symbol"] = {
        "600001": "金融业",
        "600002": "金融业",
    }
    provider.market_payloads[Market.XSHE]["official_industry_by_symbol"] = {
        "000001": "电子元器件制造业",
        "300001": "食品饮料制造业",
    }
    for payload in provider.market_payloads.values():
        data = cast(dict[str, object], payload["data"])
        rows = cast(list[dict[str, object]], data["diff"])
        for row in rows:
            symbol = str(row["f12"])
            row["f9"] = {
                "600001": 35.0,
                "600002": 6.0,
                "000001": 7.0,
                "300001": 20.0,
                "920001": 18.0,
            }[symbol]
            row["f23"] = {
                "600001": 3.0,
                "600002": 0.7,
                "000001": 0.8,
                "300001": 2.0,
                "920001": 1.8,
            }[symbol]

    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=1,
            max_long_horizon_value_seeds=2,
            max_breadth_challenger_seeds=0,
            max_expert_seeds_per_author=0,
            minimum_amount_cny=20_000_000,
            minimum_float_market_cap_cny=2_000_000_000,
            created_at=NOW,
        )
    )

    value = [
        item
        for item in report.seeds
        if ResearchSeedOrigin.LONG_HORIZON_VALUE in item.origins
        and ResearchSeedOrigin.MARKET not in item.origins
    ]
    assert {item.company_id for item in value} == {"600002", "300001"}
    assert {item.industry_label for item in value} == {"金融业", "食品饮料制造业"}
    assert report.selected_industry_counts["金融业"] == 1
    assert report.selected_industry_counts["食品饮料制造业"] == 1
    assert all(item.recommendation_allowed is False for item in value)


def test_breadth_challenger_adds_only_near_cutoff_unrepresented_domain(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=1,
            max_breadth_challenger_seeds=2,
            breadth_min_market_score_ratio=0.40,
            breadth_max_boards_per_domain=2,
            max_expert_seeds_per_author=0,
            minimum_amount_cny=20_000_000,
            minimum_float_market_cap_cny=2_000_000_000,
            created_at=NOW,
        )
    )

    blind = [item for item in report.seeds if ResearchSeedOrigin.MARKET in item.origins]
    breadth = [
        item
        for item in report.seeds
        if ResearchSeedOrigin.BREADTH_CHALLENGER in item.origins
    ]

    assert [item.company_id for item in blind] == ["000001"]
    assert [item.company_id for item in breadth] == ["600002"]
    assert breadth[0].breadth_domain_ids == ["FINANCIALS"]
    assert "HARD_TECH" in report.blind_breadth_domain_counts
    assert report.breadth_seed_count == 1
    assert report.selected_breadth_domain_counts["FINANCIALS"] == 1
    assert all(item.company_id != "300001" for item in breadth)
    assert "SECTOR_NEUTRAL_BREADTH_RESEARCH_SEED" in breadth[0].reason_codes


def test_live_industry_taxonomy_and_constituents_fall_back_to_verified_cache(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service, state, objects = _service(tmp_path)
    provider = cast(Any, service.provider)
    router = ResearchSeedProviderRouter(
        providers=[provider],
        minimum_rows_by_market={Market.XSHG: 1, Market.XSHE: 1, Market.BJSE: 1},
        state=state,
        objects=objects,
    )
    # Fixture snapshots use a stable historical clock. Production only writes
    # this cache after a live fetch, so widen freshness in this test only.
    monkeypatch.setattr(
        "astock.candidates.seeds._INDUSTRY_CACHE_FRESHNESS",
        timedelta(days=365),
    )

    boards, board_snapshot = router.fetch_industry_boards(live=True)
    constituents, constituent_snapshot = router.fetch_industry_constituents(
        "BK0475",
        live=True,
    )

    attempted: list[str] = []

    def unavailable(*args, **kwargs):
        attempted.append("live")
        del args, kwargs
        raise ValueError("industry endpoint unavailable")

    monkeypatch.setattr(provider, "fetch_industry_boards", unavailable)
    monkeypatch.setattr(provider, "fetch_industry_constituents", unavailable)

    cached_boards, cached_board_snapshot = router.fetch_industry_boards(live=True)
    cached_constituents, cached_constituent_snapshot = router.fetch_industry_constituents(
        "BK0475",
        live=True,
    )

    assert attempted == ["live", "live"]
    assert cached_boards == boards
    assert cached_constituents == constituents
    assert cached_board_snapshot.snapshot_id == board_snapshot.snapshot_id
    assert cached_constituent_snapshot.snapshot_id == constituent_snapshot.snapshot_id


def test_official_industry_description_precedes_coarse_top_level_code(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)

    assert (
        service._breadth_domain_from_industry_label("C39 计算机、通信和其他电子设备制造业")
        == "HARD_TECH"
    )
    assert service._breadth_domain_from_industry_label("C36 汽车制造业") == "AUTOMOTIVE"
    assert service._breadth_domain_from_industry_label("C27 医药制造业") == "HEALTHCARE"
    assert service._breadth_domain_from_industry_label("C 制造业") == "INDUSTRIALS"
    assert service._breadth_domain_from_industry_label("B 采矿业") == "RESOURCES"
    assert service._breadth_domain_from_industry_label("F 批发和零售业") == "COMMERCE_DISTRIBUTION"
    assert service._breadth_domain_from_industry_label("F 批发零售") == "COMMERCE_DISTRIBUTION"
    assert service._breadth_domain_from_industry_label("煤炭开采和洗选业") == "ENERGY_UTILITIES"


def test_official_master_industry_mapping_keeps_breadth_alive_without_board_taxonomy(
    tmp_path: Path,
) -> None:
    service, _, _ = _service(tmp_path)
    provider = cast(Any, service.provider)
    provider.market_payloads[Market.XSHG]["official_industry_by_symbol"] = {
        "600001": "C 制造业",
        "600002": "J 金融业",
    }
    provider.market_payloads[Market.XSHE]["official_industry_by_symbol"] = {
        "000001": "I 信息技术",
        "300001": "F 批发零售",
    }
    provider.market_payloads[Market.BJSE]["official_industry_by_symbol"] = {
        "920001": "专用设备制造业",
    }

    def unavailable(*args, **kwargs):
        del args, kwargs
        raise ValueError("industry board endpoint unavailable")

    provider.fetch_industry_boards = unavailable
    report = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=1,
            max_breadth_challenger_seeds=2,
            breadth_min_market_score_ratio=0.40,
            breadth_max_boards_per_domain=2,
            max_expert_seeds_per_author=0,
            minimum_amount_cny=20_000_000,
            minimum_float_market_cap_cny=2_000_000_000,
            created_at=NOW,
        )
    )

    breadth = [
        item
        for item in report.seeds
        if ResearchSeedOrigin.BREADTH_CHALLENGER in item.origins
    ]
    assert report.blind_breadth_domain_counts == {"HARD_TECH": 1}
    assert breadth
    bank = next(item for item in breadth if item.company_id == "600002")
    assert bank.breadth_domain_ids == ["FINANCIALS"]
    assert {item.company_id for item in breadth} == {"600001", "600002"}
    assert "BREADTH_DOMAIN_MAPPING_UNAVAILABLE" not in report.warning_codes
    assert "BREADTH_DOMAIN_MARKET_TAXONOMY_UNAVAILABLE" not in report.warning_codes


def test_excluded_companies_enable_a_disjoint_incremental_seed_batch(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    first = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=2,
            max_breadth_challenger_seeds=0,
            max_long_horizon_value_seeds=0,
            max_expert_seeds_per_author=0,
            include_existing_candidates=False,
            created_at=NOW,
        )
    )
    first_ids = sorted(item.company_id for item in first.seeds)
    assert len(first_ids) == 2

    second = service.generate(
        ResearchSeedRequest(
            as_of=NOW,
            max_total_seeds=5,
            max_market_seeds=2,
            max_breadth_challenger_seeds=0,
            max_long_horizon_value_seeds=0,
            max_expert_seeds_per_author=0,
            include_existing_candidates=False,
            excluded_company_ids=first_ids,
            created_at=NOW,
        )
    )
    second_ids = {item.company_id for item in second.seeds}
    assert second.excluded_company_ids == first_ids
    assert second_ids
    assert second_ids.isdisjoint(first_ids)
    assert len(second_ids) == 2
    assert first.screening_scope_hash and second.screening_scope_hash == first.screening_scope_hash

    from astock.investor_orchestration.recommendation_fulfillment import _seed_pages_exhausted

    pages = [first, second]
    visited = set(first_ids) | second_ids
    for _ in range(sum(first.screened_market_counts.values())):
        if pages[-1].remaining_market_candidate_count == 0:
            break
        page = service.generate(ResearchSeedRequest(
            as_of=NOW + timedelta(seconds=len(pages)), max_total_seeds=5, max_market_seeds=2,
            max_breadth_challenger_seeds=0, max_long_horizon_value_seeds=0,
            max_expert_seeds_per_author=0, include_existing_candidates=False,
            excluded_company_ids=sorted(visited), created_at=NOW,
        ))
        assert page.screening_scope_hash == first.screening_scope_hash
        assert {seed.company_id for seed in page.seeds} - visited
        pages.append(page)
        visited.update(seed.company_id for seed in page.seeds)
    assert _seed_pages_exhausted(tuple(pages))
    foreign = pages[-1].model_copy(update={"screening_scope_hash": "a" * 64})
    assert not _seed_pages_exhausted((*pages[:-1], foreign))
    missed = pages[-1].model_copy(update={"excluded_company_ids": []})
    assert not _seed_pages_exhausted((*pages[:-1], missed))
