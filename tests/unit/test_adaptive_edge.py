from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.core.validation_fingerprint import validation_fingerprint
from astock.providers.dialects import load_provider_dialects
from astock.research.acquisition import CurrentResearchAcquisitionService
from astock.research.adaptation import AdaptiveEdgeService
from astock.research.repair_evidence import repair_input_bindings, verified_contract_run
from astock.schemas import FetchStatus, FinancialPeriodType, SourceSnapshot
from astock.schemas.adaptation import (
    AdaptiveProposalStatus,
    ProviderFailureDiagnostic,
    ProviderRecoveryProposal,
    ResearchModule,
    ResearchPlannerProposal,
    SchemaRepairProposal,
)
from astock.schemas.documents import DownloadedDocument
from astock.schemas.provider import ProviderHealthStatus
from astock.schemas.reference_data import Market
from astock.schemas.research_acquisition import (
    AcquisitionAttempt,
    AcquisitionAttemptStatus,
    AcquisitionCapability,
)
from astock.settings import ProjectPaths
from scripts.run_local_quality import quality_input_scope

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 8, 13, 8, 0, tzinfo=UTC)


def _runtime(tmp_path: Path) -> tuple[StateStore, ObjectStore, AdaptiveEdgeService]:
    state = StateStore(tmp_path / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "objects")
    return state, objects, AdaptiveEdgeService(state, objects, PROJECT_ROOT)


def _snapshot(
    state: StateStore,
    objects: ObjectStore,
    suffix: str,
    *,
    source_id: str = "sina-financial",
) -> SourceSnapshot:
    raw = f"raw-schema-sample:{suffix}".encode()
    ref = objects.put_bytes(raw)
    snapshot = SourceSnapshot(
        created_at=NOW,
        snapshot_id=f"{source_id}:{suffix}:{ref.sha256}",
        source_id=source_id,
        object_sha256=ref.sha256,
        fetched_at=NOW,
        available_to_system_at=NOW,
        source_url=f"https://example.invalid/{suffix}",
        mime="application/json",
        byte_size=len(raw),
        fetch_status=FetchStatus.SUCCEEDED,
        rights_status="PUBLIC_REFERENCE_DATA",
    )
    state.register_snapshot(snapshot)
    return snapshot


def _official_artifact(
    state: StateStore,
    objects: ObjectStore,
    *,
    artifact_id: str = "financial-source:official-cross-check",
    artifact_type: str = "FinancialSourceReleaseManifest",
) -> str:
    ref = objects.put_json({"official": True, "as_of": NOW.isoformat()})
    state.register_artifact(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        schema_version="test-v1",
        object_hash=ref.sha256,
        input_hashes=[],
    )
    return artifact_id


def _planner_proposal(*, proposal_id: str = "planner:test") -> ResearchPlannerProposal:
    return ResearchPlannerProposal(
        created_at=NOW,
        proposal_id=proposal_id,
        company_id="600989",
        market=Market.XSHG,
        requested_modules=[ResearchModule.COMMITTEE],
        skipped_optional_reasons={
            ResearchModule.SPECIALISTS: "not needed for this narrow question",
            ResearchModule.KNOWLEDGE: "no method-library delta requested",
            ResearchModule.TRADING_CLASSIFICATION: "research conclusion only",
        },
        requested_acquisition_capabilities=[],
        specialist_budget=4,
    )


def test_research_planner_adds_mandatory_gates_and_freezes_validated_plan(
    tmp_path: Path,
) -> None:
    state, objects, service = _runtime(tmp_path)
    proposal = _planner_proposal()

    plan = service.validate_research_plan(proposal)

    assert plan.status is AdaptiveProposalStatus.VALIDATED
    assert plan.specialist_budget == 4
    assert plan.ordered_modules == [
        ResearchModule.EVIDENCE,
        ResearchModule.FINANCIAL_INTEGRITY,
        ResearchModule.FUNDAMENTAL_MODEL,
        ResearchModule.BASE_CASE,
        ResearchModule.COMMITTEE,
    ]
    assert set(plan.acquisition_capabilities) == {
        AcquisitionCapability.INSTRUMENT_IDENTITY,
        AcquisitionCapability.DAILY_MARKET,
        AcquisitionCapability.FINANCIAL_ANNUAL,
        AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
    }
    assert plan.paper_ledger_write_allowed is False
    assert state.artifact_record(proposal.proposal_id) is not None
    plan_record = state.artifact_record(plan.plan_id)
    assert plan_record is not None
    assert service.audit_artifact(plan.plan_id).status == "PASS"
    assert objects.verify(str(plan_record["object_hash"]))


def test_research_planner_cannot_enable_execution_or_skip_optional_without_reason(
    tmp_path: Path,
) -> None:
    _state, _objects, service = _runtime(tmp_path)
    with pytest.raises(ValueError, match="explain every skipped optional module"):
        service.validate_research_plan(
            ResearchPlannerProposal(
                created_at=NOW,
                proposal_id="planner:missing-skip-reasons",
                company_id="600989",
                market=Market.XSHG,
                requested_modules=[],
            )
        )


def test_validated_planner_plan_changes_optional_current_acquisition_but_core_remains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, objects, edge = _runtime(tmp_path)
    plan = edge.validate_research_plan(_planner_proposal(proposal_id="planner:acquisition"))
    runtime_root = tmp_path / "runtime"
    paths = ProjectPaths(
        root=PROJECT_ROOT,
        runtime=runtime_root,
        objects=tmp_path / "objects",
        parquet=runtime_root / "parquet",
        manifests=runtime_root / "manifests",
        state_db=tmp_path / "state.sqlite",
    )
    times = iter([NOW, NOW + timedelta(seconds=1)])
    acquisition = CurrentResearchAcquisitionService(
        paths,
        state,
        objects,
        clock=lambda: next(times),
    )
    monkeypatch.setattr(
        acquisition,
        "_discover_financial_periods",
        lambda *_args, **_kwargs: (
            [
                (
                    AcquisitionCapability.FINANCIAL_ANNUAL,
                    date(2025, 12, 31),
                    FinancialPeriodType.ANNUAL,
                ),
                (
                    AcquisitionCapability.FINANCIAL_LATEST_INTERIM,
                    date(2026, 6, 30),
                    FinancialPeriodType.SEMIANNUAL,
                ),
            ],
            [],
            [],
        ),
    )

    def successful_reference(
        capability: AcquisitionCapability, _action: object
    ) -> AcquisitionAttempt:
        return AcquisitionAttempt(
            created_at=NOW,
            capability=capability,
            status=AcquisitionAttemptStatus.SUCCEEDED,
            provider_path=["fixture-provider"],
            fallback_used=False,
            record_count=1,
            latency_ms=1,
        )

    def successful_financial(
        capability: AcquisitionCapability,
        *_args: object,
        **_kwargs: object,
    ) -> AcquisitionAttempt:
        return AcquisitionAttempt(
            created_at=NOW,
            capability=capability,
            status=AcquisitionAttemptStatus.SUCCEEDED,
            provider_path=["fixture-financial"],
            fallback_used=False,
            record_count=1,
            latency_ms=1,
        )

    monkeypatch.setattr(acquisition, "_reference_attempt", successful_reference)
    monkeypatch.setattr(acquisition, "_financial_attempt", successful_financial)

    report = acquisition.acquire(
        "600989",
        Market.XSHG,
        planner_plan_artifact_id=plan.plan_id,
    )

    capabilities = {item.capability for item in report.attempts}
    assert AcquisitionCapability.CORPORATE_ACTIONS not in capabilities
    assert capabilities == set(plan.acquisition_capabilities)
    assert report.planner_plan_artifact_id == plan.plan_id
    assert report.schedule_artifact_id is not None


def test_provider_recovery_validates_only_allowlisted_capability_paths(tmp_path: Path) -> None:
    _state, _objects, service = _runtime(tmp_path)
    proposal = ProviderRecoveryProposal(
        created_at=NOW,
        proposal_id="recovery:daily",
        requested_capability="market.daily_unadjusted",
        diagnostics=[
            ProviderFailureDiagnostic(
                provider_id="eastmoney-reference",
                capability="market.daily_unadjusted",
                failure_class="NETWORK",
                retryable=False,
                health_status=ProviderHealthStatus.UNAVAILABLE,
                transport_profile="eastmoney-browser-v1",
            )
        ],
        proposed_provider_ids=["sina-reference"],
    )

    validation = service.validate_recovery(proposal)

    assert validation.status is AdaptiveProposalStatus.VALIDATED
    assert validation.allowed_provider_ids == ["sina-reference"]
    assert validation.manual_last is True
    rejected = service.validate_recovery(
        proposal.model_copy(
            update={
                "proposal_id": "recovery:invalid",
                "proposed_provider_ids": ["imaginary-provider"],
            }
        )
    )
    assert rejected.status is AdaptiveProposalStatus.REJECTED
    assert "UNKNOWN_PROVIDER:imaginary-provider" in rejected.rejection_codes
    assert "NO_ALLOWLISTED_RECOVERY_PATH" in rejected.rejection_codes


def _repair_run(root, proposal):
    run_id = "20261201T120000Z-01234567"
    directory = root / ".ai-bridge" / "quality-runs" / run_id
    directory.mkdir(parents=True)
    node = proposal.contract_test_ids[0]
    candidate = content_hash(proposal.model_dump(mode="json"))
    junit_path = directory / "junit.xml"
    proposal_path = root / "candidate.json"
    proposal_path.write_text(proposal.model_dump_json(), encoding="utf-8")
    child = subprocess.run([
        sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider",
        "--rootdir", str(root), "--basetemp", str(root / "owned-temp"),
        "-p", "scripts.repair_contract_pytest", "--repair-proposal", str(proposal_path),
        "--junitxml", str(junit_path), str(root / node.partition("::")[0]) + "::test_rename",
    ], cwd=PROJECT_ROOT, env={**os.environ, "ASTOCK_RUNTIME_ROOT": str(root / "runtime")},
        capture_output=True, check=False, timeout=60)
    assert child.returncode == 0, child.stdout.decode("utf-8", errors="replace")
    raw = junit_path.read_bytes()
    closure = quality_input_scope(root, [node], repair=True)
    assert closure == {"scope": "FULL_WORKSPACE", "files": None}
    version = validation_fingerprint(root)
    receipt = {
        "run_id": run_id, "status": "COMPLETED", "child_exit_code": 0, "returncode": 0,
        "failure_reason": None, "owned_worker_reaped": True, "source_tree_stable": True,
        "repair_candidate_hash": candidate, "junit_sha256": hashlib.sha256(raw).hexdigest(),
        "source_hash_before": version, "source_hash_after": version,
        "input_closure_before": closure, "input_closure_after": closure,
    }
    result_path = directory / "result.json"
    result_path.write_text(json.dumps(receipt), "utf-8")
    return run_id, result_path, junit_path


def test_schema_repair_requires_raw_official_and_contract_evidence_before_candidate_admission(
    tmp_path: Path,
) -> None:
    (tmp_path / "runtime").mkdir()
    state = StateStore(tmp_path / "runtime" / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "runtime" / "objects" / "sha256")
    service = AdaptiveEdgeService(state, objects, PROJECT_ROOT)
    first = _snapshot(state, objects, "one")
    second = _snapshot(state, objects, "two")
    official = _official_artifact(state, objects)
    dialect_path = PROJECT_ROOT / "configs" / "provider_dialects.yaml"
    before = dialect_path.read_bytes()
    proposal = SchemaRepairProposal(
        created_at=NOW,
        proposal_id="schema-repair:sina:vnext",
        provider_id="sina-financial",
        base_dialect_version="sina-finance-report-2026-v1",
        candidate_field_mapping={"TOTAL_ASSET_NEW": "total_assets"},
        candidate_response_paths={"report_list": "result.payload.report_list"},
        candidate_native_monetary_unit="CNY",
        sample_snapshot_ids=[first.snapshot_id, second.snapshot_id],
        official_evidence_artifact_ids=[official],
        contract_test_ids=[
            "tests/unit/test_provider_contract.py::test_rename"
        ],
    )

    node = proposal.contract_test_ids[0]
    service.root = tmp_path
    target = tmp_path / node.split("::")[0]
    target.parent.mkdir(parents=True)
    contract = (
        "import json\n"
        "def test_rename(repair_contract):\n"
        "    c = repair_contract\n"
        "    actual = [c.input_bytes(key) for key in c.proposal.sample_snapshot_ids]\n"
        "    official = json.loads(c.input_bytes(c.proposal.official_evidence_artifact_ids[0]))\n"
        "    c.assert_equal(actual, [b'raw-schema-sample:one', b'raw-schema-sample:two'])\n"
        "    c.assert_equal(official['official'], True)\n"
        "    mapping = c.proposal.candidate_field_mapping\n"
        "    c.assert_equal(mapping['TOTAL_ASSET_NEW'], 'total_assets')\n"
    )
    target.write_text(contract, encoding="utf-8")
    run_id, result_path, junit_path = _repair_run(tmp_path, proposal)
    early = service.validate_schema_repair(proposal)
    assert early.status is AdaptiveProposalStatus.REJECTED
    assert not early.verified_contract_test_ids
    validation = service.validate_schema_repair(proposal, test_run_id=run_id)

    assert validation.status is AdaptiveProposalStatus.VALIDATED
    assert validation.formal_fact_write_allowed is False
    assert validation.active_runtime_mutation_allowed is False
    with pytest.raises(ValueError, match="explicit approval"):
        service.admit_schema_repair(validation.validation_id, explicit_approval=False)
    release = service.admit_schema_repair(validation.validation_id, explicit_approval=True)
    assert release.status is AdaptiveProposalStatus.ADMITTED
    assert release.explicit_approval_bound is True
    assert release.formal_fact_write_allowed is False
    assert release.active_runtime_mutation_allowed is False
    assert dialect_path.read_bytes() == before
    assert service.audit_artifact(release.release_id).status == "PASS"
    rollback = service.rollback_dialect_candidate(release.release_id)
    assert rollback.status is AdaptiveProposalStatus.REJECTED
    assert rollback.restored_active_dialect_version == "sina-finance-report-2026-v1"
    assert rollback.active_runtime_mutation_allowed is False
    dynamic = tmp_path / "src" / "loaded_parser.py"
    dynamic.parent.mkdir()
    dynamic.write_text("changed dynamically loaded source", encoding="utf-8")
    with pytest.raises(ValueError, match="source version changed"):
        service.admit_schema_repair(validation.validation_id, explicit_approval=True)
    dynamic.unlink()
    inputs = repair_input_bindings(state, objects, proposal)
    receipt = json.loads(result_path.read_text("utf-8"))
    narrow = {"scope": "DEPENDENCY_CLOSURE", "files": [node.partition("::")[0]]}
    for delta in ({"input_closure_before": narrow, "input_closure_after": narrow},
                  {"status": "TIMED_OUT"}, {"repair_candidate_hash": "0" * 64},
                  {"child_exit_code": 1}, {"owned_worker_reaped": False}):
        result_path.write_text(json.dumps(receipt | delta), "utf-8")
        with pytest.raises(ValueError):
            verified_contract_run(tmp_path, run_id, proposal, inputs)
    xml = junit_path.read_bytes()
    for modified in (
        xml.replace(b"repair_nodeid", b"missing_nodeid"),
        xml.replace(b"repair_assertion", b"missing_assertion"),
        xml.replace(b"</testcase>", b"<skipped/></testcase>"),
        xml.replace(b"repair_assertion", b"repair_expected_failure"),
        b"<testsuites/>",
    ):
        junit_path.write_bytes(modified)
        result_path.write_text(json.dumps(receipt | {
            "junit_sha256": hashlib.sha256(modified).hexdigest(),
        }), "utf-8")
        with pytest.raises(ValueError):
            verified_contract_run(tmp_path, run_id, proposal, inputs)


def test_schema_repair_rejects_unknown_mapping_bad_official_type_and_missing_contract(
    tmp_path: Path,
) -> None:
    state, objects, service = _runtime(tmp_path)
    first = _snapshot(state, objects, "bad-one")
    second = _snapshot(state, objects, "bad-two")
    fake_official = _official_artifact(
        state,
        objects,
        artifact_id="fake:official",
        artifact_type="RandomInternalArtifact",
    )
    proposal = SchemaRepairProposal(
        created_at=NOW,
        proposal_id="schema-repair:rejected",
        provider_id="sina-financial",
        base_dialect_version="sina-finance-report-2026-v1",
        candidate_field_mapping={"MYSTERY": "invented_canonical_fact"},
        candidate_response_paths={"report_list": "future.path"},
        candidate_native_monetary_unit="CNY",
        sample_snapshot_ids=[first.snapshot_id, second.snapshot_id],
        official_evidence_artifact_ids=[fake_official],
        contract_test_ids=["tests/unit/does_not_exist.py::test_fake"],
    )

    validation = service.validate_schema_repair(proposal)

    assert validation.status is AdaptiveProposalStatus.REJECTED
    assert "UNKNOWN_CANONICAL_FIELD_TARGET" in validation.rejection_codes
    assert f"NON_OFFICIAL_ARTIFACT_TYPE:{fake_official}" in validation.rejection_codes
    assert "OFFICIAL_CROSS_CHECK_REQUIRED" in validation.rejection_codes
    assert any(code.startswith("CONTRACT_TEST_NOT_FOUND:") for code in validation.rejection_codes)


def test_recorded_sina_balance_and_cash_flow_repair_contract(request: pytest.FixtureRequest):
    """Compare candidate-decoded statement values with the independent recorded CNINFO PDF."""
    if not request.config.getoption("--repair-proposal", default=None):
        pytest.skip("requires an owned run with an explicit schema repair proposal")
    contract = request.getfixturevalue("repair_contract")
    proposal = contract.proposal
    dialects = load_provider_dialects(PROJECT_ROOT / "configs/provider_dialects.yaml")
    base = dialects[proposal.provider_id]
    dialect = replace(base, response_paths=proposal.candidate_response_paths)
    official_id, = proposal.official_evidence_artifact_ids
    official = DownloadedDocument.model_validate_json(contract.input_bytes(official_id))
    contract.assert_equal(official.document.company_ids, ["000001"])
    contract.assert_equal(official.document.disclosure_id, "TEST-2025-ANNUAL-CORRECTION")
    with pymupdf.open(stream=contract.objects.get_bytes(official.snapshot.object_sha256)) as pdf:
        text = "\n".join(str(page.get_text()) for page in pdf)
    contract.assert_equal("单位：万元" in text, True)
    contract.assert_equal(proposal.candidate_native_monetary_unit, "TEN_THOUSAND_CNY")
    labels = {"total_assets": "资产总计", "net_cash_operating": "经营活动产生的现金流量净额"}
    actual = {}
    for sample_id in proposal.sample_snapshot_ids:
        rows = dialect.value_at(json.loads(contract.input_bytes(sample_id)), "rows")
        assert isinstance(rows, list)
        row, = rows
        contract.assert_equal((row["symbol"], row["report_date"]), ("000001", "2025-12-31"))
        contract.assert_equal((row["currency"], row["statement_scope"]), ("CNY", "CONSOLIDATED"))
        for field, canonical in proposal.candidate_field_mapping.items():
            if field in row:
                actual[canonical] = Decimal(row[field])
    expected = {}
    for canonical, label in labels.items():
        matched = re.search(r"(?m)^" + re.escape(label) + r"\s+([\d,.]+)", text)
        assert matched is not None
        expected[canonical] = Decimal(matched[1].replace(",", ""))
    contract.assert_equal(actual, expected)
