"""Read-only domain admission over existing typed research and account artifacts.

A ResearchRoleOutput is a container, not proof that governance, catalysts and
independent review are interchangeable. Resolve its canonical plan, task and
completed checkpoint before accepting it for a capability.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from astock.evidence.repository import EvidenceRepository
from astock.investor_orchestration.canonical_state import normalized_instrument
from astock.investor_orchestration.models import CapabilityNode, InvestorRequestEnvelope
from astock.investor_orchestration.utils import content_hash, utc_now
from astock.schemas.committee import CommitteeDecisionScope, DecisionPack, TradeProtocolOutcome
from astock.schemas.financial import FinancialIntegrityEvidencePack
from astock.schemas.full_research import (
    ChallengerAssessment,
    CompanyFundamentalSnapshot,
    FinancialQualityAssessment,
    GovernanceAssessment,
    NewsEventResearchPack,
    RecommendationResearchReceipt,
)
from astock.schemas.institutional_research import (
    FundamentalModelBundle,
    IndustryProfile,
    InstitutionalDecisionContext,
    ValuationPack,
)
from astock.schemas.knowledge import HoldingReviewPack
from astock.schemas.paper import ReplayExecutionReport
from astock.schemas.portfolio import PortfolioAnalysisReport
from astock.schemas.portfolio_decision import ETFResearchMetrics
from astock.schemas.research_runtime import ClassifiedTradeProtocol
from astock.schemas.research_seeds import ResearchSeedReport
from astock.schemas.research_team import (
    FullResearchInputReadinessReport,
    ResearchRoleOutput,
    ResearchRoleResult,
    ResearchTeamPlan,
)

if TYPE_CHECKING:
    from astock.investor_orchestration.output_validation import RegisteredOutputVerifier

_ROLE_CONTRACTS = {
    "GOVERNANCE": ("GOVERNANCE", "GOVERNANCE_QUALITY"),
    "EVENT_RESEARCH": ("CATALYST", "CATALYST_RISK"),
    "RED_TEAM": ("REVIEWER", "INDEPENDENT_REVIEW"),
}
type _RoleMember = GovernanceAssessment | NewsEventResearchPack | ChallengerAssessment
_ROLE_MEMBERS: dict[str, type[_RoleMember]] = {
    "GOVERNANCE": GovernanceAssessment,
    "EVENT_RESEARCH": NewsEventResearchPack,
    "RED_TEAM": ChallengerAssessment,
}


def _seed_identity(identity: str, markets: dict[str, set[str]]) -> str:
    normalized = normalized_instrument(identity)
    market, separator, code = normalized.partition(":")
    if separator:
        if market not in markets.get(code, set()):
            raise ValueError("research security market differs from the plan's seed roster")
        return normalized
    matches = markets.get(normalized, set())
    if len(matches) != 1:
        raise ValueError("research security has no unique market in the plan's seed roster")
    return f"{next(iter(matches))}:{normalized}"


def uses_current_research_evidence(
    request: InvestorRequestEnvelope, capability_id: str | None = None,
) -> bool:
    """Use verified acquisition time for an unfrozen, read-only research request."""
    return (
        request.research_mode == "CURRENT"
        and str(request.metadata.get("analysis_mode", "CURRENT")).upper() == "CURRENT"
        and request.decision_time is None and request.decision_freeze_artifact_id is None
        and request.normalized_intent.value in {
            "RESEARCH", "FULL_RESEARCH_RECOMMENDATION", "MONITOR",
        }
        and request.side_effect.value in {"READ", "NONE"}
        and capability_id not in {"PAPER", "EXTERNAL_ACCOUNT"}
    )


def is_current_allocation_research(request: InvestorRequestEnvelope) -> bool:
    return (
        request.research_mode == "CURRENT"
        and request.normalized_intent.value == "FULL_RESEARCH_RECOMMENDATION"
        and request.side_effect.value in {"READ", "NONE"}
        and not request.metadata.get("full_research_holding_context")
    )


class DomainContractAudit:
    def __init__(self, verifier: RegisteredOutputVerifier) -> None:
        self.verifier = verifier
        self._current_allocation = False
        self._cutoff: datetime | None = None
        self._task_results: dict[tuple[str, str], ResearchRoleResult] = {}
        self._checkpoint_witnesses: dict[str, object] = {}

    def check(
        self,
        node: CapabilityNode,
        artifact_id: str,
        output: BaseModel,
        request: InvestorRequestEnvelope,
    ) -> None:
        self._current_allocation = is_current_allocation_research(request)
        self._cutoff = (
            None if uses_current_research_evidence(request, node.capability_id)
            else request.analysis_as_of
        )
        self._task_results.clear()
        self._checkpoint_witnesses.clear()
        self._check(node, artifact_id, output, request)
        for key, expected in self._checkpoint_witnesses.items():
            if self.verifier.read_state.get_checkpoint("research-team-task", key) != expected:
                raise ValueError("research dependency changed during output verification")

    def _check(
        self,
        node: CapabilityNode,
        artifact_id: str,
        output: BaseModel,
        request: InvestorRequestEnvelope,
    ) -> None:
        payload = output.model_dump(mode="json")
        if isinstance(output, ReplayExecutionReport):
            from astock.investor_orchestration.replay_output import verify_replay_output

            verify_replay_output(self.verifier, output, request)
        elif isinstance(output, DecisionPack):
            self._committee_decision(node, artifact_id, output, request)
        elif isinstance(output, ClassifiedTradeProtocol) and self._current_allocation:
            decision = self.verifier.load(output.decision_pack_artifact_id, DecisionPack)
            if decision.company_id != output.company_id or (
                output.final_outcome is TradeProtocolOutcome.APPROVE_SIMULATION
                and decision.verdict.value != "PAPER_ELIGIBLE"
            ):
                raise ValueError("classified protocol differs from its committee decision")
            self._committee_decision(node, output.decision_pack_artifact_id, decision, request)
        elif isinstance(output, FinancialIntegrityEvidencePack):
            if output.status.value != "SUCCEEDED" or output.coverage_status.value != "COMPLETE":
                raise ValueError(
                    "financial domain completion requires SUCCEEDED and COMPLETE coverage together"
                )
            if not output.input_fact_ids or not output.source_snapshot_ids:
                raise ValueError("financial integrity is missing its canonical input lineage")
            if output.hard_blocks:
                raise ValueError("financial integrity has unresolved hard blocks")
        elif isinstance(output, IndustryProfile):
            if output.status.value != "READY" or output.missing_codes:
                raise ValueError("industry research has not reached READY")
            self._evidence(output.evidence_ids)
        elif isinstance(output, ValuationPack):
            if output.status.value != "READY" or output.blocking_codes or (
                not output.results and output.qualitative_basis is None
            ):
                raise ValueError("valuation has not reached its deterministic completion gate")
            self._evidence(output.assumption_evidence_ids)
        elif isinstance(output, InstitutionalDecisionContext):
            self._company_context(output)
            self._evidence(output.evidence_ids)
        elif isinstance(output, ResearchRoleOutput):
            self._role(node, artifact_id, output, request)
        elif isinstance(output, FullResearchInputReadinessReport):
            self._readiness(output, request)
        elif isinstance(output, RecommendationResearchReceipt):
            self._sealed_recommendation(artifact_id, output, request)
        elif isinstance(output, PortfolioAnalysisReport):
            if output.status.value not in {"READY", "EMPTY"}:
                raise ValueError("portfolio analysis has missing inputs")
            if output.status.value == "READY" and (output.metrics is None or not output.assets):
                raise ValueError("portfolio READY result lacks assets or computed metrics")
            if output.status.value == "EMPTY" and output.assets:
                raise ValueError("empty portfolio result cannot hide populated assets")
        elif isinstance(output, HoldingReviewPack):
            if output.hard_blocks or output.degradation_codes or output.unresolved_conflicts:
                raise ValueError("holding review has unresolved evidence or rule conflicts")
            from astock.research.lifecycle_repository import LifecycleRepository

            repository = LifecycleRepository(self.verifier.read_state, self.verifier.read_objects)
            if output.plan_id is None:
                raise ValueError("holding review is missing its canonical monitoring plan identity")
            plan = repository.get_plan(output.plan_id)
            if plan is None or plan.position_id != output.position_id:
                raise ValueError("holding review has no matching canonical monitoring plan")
            self._require_company(plan.company_id, request)
            self._evidence(output.evidence_ids)
        elif isinstance(output, ETFResearchMetrics):
            if output.observation_count <= 0 or not output.source_artifact_ids:
                raise ValueError("ETF metrics have no observed source data")
            # Metrics are research evidence, not permission to recommend or trade.
            if output.recommendation_allowed or output.portfolio_weight_allowed:
                raise ValueError("ETF metrics cannot self-authorize recommendation or weights")
        if payload.get("paper_ledger_write_allowed", False):
            raise ValueError("research artifacts cannot authorize paper-ledger writes")

    def _sealed_recommendation(
        self, artifact_id: str, output: RecommendationResearchReceipt,
        request: InvestorRequestEnvelope,
    ) -> None:
        from astock.investor_orchestration.full_research import (
            FullResearchRecommendationService,
        )

        if artifact_id != output.receipt_id:
            raise ValueError("full-research capability must expose the sealed receipt identity")
        if output.request_id != request.request_id:
            raise ValueError("recommendation receipt belongs to another request")
        research = FullResearchRecommendationService(
            self.verifier.store, objects=self.verifier.objects
        )
        if not research.matches_request_contract(request, output.request_contract):
            raise ValueError("recommendation receipt differs from its frozen investor mandate")
        replay = research.verify_receipt(output)
        if replay["status"] != "PASS" or not output.publication.formal_recommendation_allowed:
            raise ValueError("full-research recommendation has not passed its publication gate")
        for source in output.source_manifest:
            if source.artifact_id is None:
                continue
            self.verifier._verify_reference(source.artifact_id, source.object_hash)
        for source_id, digest in output.input_artifact_hashes.items():
            self.verifier._verify_reference(source_id, digest)

    def _committee_decision(
        self, node: CapabilityNode, artifact_id: str, decision: DecisionPack,
        request: InvestorRequestEnvelope,
    ) -> None:
        from astock.committee import CommitteeRepository, CommitteeService

        if (node.capability_id != "COMMITTEE" or not is_current_allocation_research(request)
                or decision.scope is not CommitteeDecisionScope.NEW_CANDIDATE
                or artifact_id != f"DecisionPack:{decision.decision_id}"):
            raise ValueError("committee decision cannot authorize this research scope")
        self._require_company(decision.company_id, request)
        repository = CommitteeRepository(self.verifier.read_state, self.verifier.read_objects)
        bundle = repository.get_bundle(decision.bundle_id)
        if bundle is None:
            raise ValueError("committee decision is missing its frozen bundle")
        envelopes = [ref for ref in bundle.artifact_references
                     if ref.artifact_type == "InvestorRequestEnvelope"]
        if len(envelopes) != 1 or self.verifier.load(
            envelopes[0].artifact_id, InvestorRequestEnvelope
        ) != request:
            raise ValueError("committee decision must freeze the same investor mandate")
        rules = repository.get_rules(bundle.rules_version)
        if rules is None:
            raise ValueError("committee decision has no registered rules")
        service = CommitteeService(self.verifier.read_state, self.verifier.read_objects, rules)
        if service.audit(decision.decision_id)["status"] != "PASS":
            raise ValueError("committee decision failed canonical audit")

    def _company_context(self, output: InstitutionalDecisionContext) -> None:
        if output.qualitative_basis is not None:
            snapshots: list[CompanyFundamentalSnapshot] = []
            for artifact_id in output.source_artifact_ids:
                record = self.verifier.read_state.artifact_record(artifact_id)
                if record is None or record["type"] != "CompanyFundamentalSnapshot":
                    continue
                snapshot = self.verifier.load(artifact_id, CompanyFundamentalSnapshot)
                assert isinstance(snapshot, CompanyFundamentalSnapshot)
                if not self.verifier._same_identity(snapshot.instrument_id, output.company_id):
                    raise ValueError(
                        "qualitative decision and fundamental company identities differ"
                    )
                self.verifier._check_time(snapshot.model_dump(mode="json"), self._cutoff)
                self.verifier._verify_linked_hashes(snapshot.model_dump(mode="json"))
                snapshots.append(snapshot)
            if len(snapshots) != 1 or not snapshots[0].recommendation_ready():
                raise ValueError("qualitative decision requires one evidenced fundamental snapshot")
            return
        assert output.fundamental_model_bundle_artifact_id is not None
        bundle = self.verifier.load(
            output.fundamental_model_bundle_artifact_id, FundamentalModelBundle,
        )
        assert isinstance(bundle, FundamentalModelBundle)
        if bundle.company_id != output.company_id or bundle.as_of != output.as_of:
            raise ValueError("institutional decision and fundamental bundle identities differ")
        if bundle.status.value != "READY" or bundle.blocking_codes:
            raise ValueError("institutional decision requires a READY fundamental bundle")
        self.verifier._check_time(bundle.model_dump(mode="json"), self._cutoff)
        self.verifier._verify_linked_hashes(bundle.model_dump(mode="json"))

    def _require_company(self, company_id: str | None, request: InvestorRequestEnvelope) -> None:
        if request.entity_ids and (
            company_id is None
            or not any(
                self.verifier._same_identity(company_id, item) for item in request.entity_ids
            )
        ):
            raise ValueError("domain research belongs to another security")

    def _evidence(self, evidence_ids: list[str]) -> None:
        if not evidence_ids:
            raise ValueError("domain research requires verifiable evidence")
        repository = EvidenceRepository(self.verifier.read_state)
        visible_at = self._cutoff or utc_now()
        for evidence_id in evidence_ids:
            evidence = repository.get_evidence(evidence_id)
            if evidence is None:
                raise ValueError("domain research references unavailable Evidence")
            if evidence.available_to_system_at > visible_at:
                raise ValueError("domain evidence is not yet available at the verification cutoff")
            if evidence.fact_status.value in {"CONFLICTED", "UNVERIFIED"}:
                raise ValueError(
                    "unverified or conflicted Evidence cannot certify domain completion"
                )
            self.verifier.objects.get_bytes(evidence.excerpt_object_sha256)

    def _role(
        self,
        node: CapabilityNode,
        artifact_id: str,
        output: ResearchRoleOutput,
        request: InvestorRequestEnvelope,
    ) -> None:
        contract = _ROLE_CONTRACTS.get(node.capability_id)
        if contract is None:
            raise ValueError("research role container is not allowed for this capability")
        plan = self.verifier.load(f"ResearchTeamPlan:{output.plan_id}", ResearchTeamPlan)
        assert isinstance(plan, ResearchTeamPlan)
        self.verifier._check_time(plan.model_dump(mode="json"), self._cutoff)
        scoped_market = (
            plan.scope.value == "FULL_MARKET" and self._current_allocation and request.entity_ids
        )
        if not scoped_market:
            self._require_company(plan.company_id, request)
        task = next((item for item in plan.tasks if item.task_id == output.task_id), None)
        if (
            task is None
            or task.role.value != contract[0]
            or task.output_contract != output.output_contract
        ):
            raise ValueError("research output role/contract does not match the required capability")
        if contract[1] not in task.readiness_checks:
            raise ValueError("planned role omitted its mandatory domain check")
        if set(output.readiness_check_results) != set(task.readiness_checks) or not all(
            output.readiness_check_results.values()
        ):
            raise ValueError("research role has incomplete domain readiness checks")
        completed = self._completed_task(plan, task.task_id, set())
        if artifact_id not in completed.output_artifact_ids:
            raise ValueError("research role output is not the canonical completed task output")
        if scoped_market:
            self._verify_scoped_market_role(plan, node.capability_id, output, request)
        self._evidence(output.evidence_ids)
        if node.capability_id == "RED_TEAM":
            bull = self._completed_task(plan, "bull-case", set())
            bear = self._completed_task(plan, "bear-case", set())
            if bull.independent_context_id == bear.independent_context_id:
                raise ValueError("red-team review requires independent bull and bear contexts")

    def _verify_scoped_market_role(
        self, plan: ResearchTeamPlan, capability: str, output: ResearchRoleOutput,
        request: InvestorRequestEnvelope,
    ) -> None:
        self._verify_request_plan(plan, request)
        markets = self._seed_markets(plan)
        expected = {_seed_identity(item, markets) for item in request.entity_ids}
        identities = [
            _seed_identity(
                self.verifier.load(member_id, _ROLE_MEMBERS[capability]).instrument_id, markets,
            )
            for member_id in output.member_artifact_ids
        ]
        if len(identities) != len(expected) or set(identities) != expected:
            raise ValueError("research role members must cover the exact requested securities")

    def _seed_markets(self, plan: ResearchTeamPlan) -> dict[str, set[str]]:
        result = self._completed_task(plan, "universe-acquisition", set())
        reports: list[ResearchSeedReport] = []
        for output_id in result.output_artifact_ids:
            output = self.verifier.load(output_id, ResearchRoleOutput)
            for member_id in output.member_artifact_ids:
                record = self.verifier.read_state.artifact_record(member_id)
                if record is not None and record["type"] == ResearchSeedReport.__name__:
                    reports.append(self.verifier.load(member_id, ResearchSeedReport))
        if len(reports) != 1 or reports[0].status.value != "READY":
            raise ValueError("scoped research requires one ready seed roster from the same plan")
        markets: dict[str, set[str]] = {}
        for seed in reports[0].seeds:
            markets.setdefault(seed.company_id, set()).add(seed.market.value)
        return markets

    def _verify_request_plan(
        self, plan: ResearchTeamPlan, request: InvestorRequestEnvelope,
    ) -> None:
        from astock.committee import CommitteeRepository

        request_id = f"InvestorRequestEnvelope:{content_hash(request.request_id)}"
        if self.verifier.load(request_id, InvestorRequestEnvelope) != request:
            raise ValueError("research role differs from the registered investor request")
        pinned = request.metadata.get("reused_research_plan_id")
        if pinned is not None:
            if pinned != plan.plan_id:
                raise ValueError("investor request specifies another research plan")
            return
        expected = {}
        for identifier, name in (
            (request_id, "InvestorRequestEnvelope"),
            (f"ResearchTeamPlan:{plan.plan_id}", "ResearchTeamPlan"),
        ):
            record = self.verifier.read_state.artifact_record(identifier)
            assert record is not None
            expected[name] = str(record["object_hash"])
        with self.verifier.read_state.connect() as connection:
            rows = connection.execute(
                "SELECT r.bundle_id FROM committee_bundle_input_index r "
                "JOIN committee_bundle_input_index p ON r.bundle_id=p.bundle_id "
                "WHERE r.artifact_type='InvestorRequestEnvelope' AND r.object_hash=? "
                "AND p.artifact_type='ResearchTeamPlan' AND p.object_hash=? ORDER BY r.bundle_id",
                (expected["InvestorRequestEnvelope"], expected["ResearchTeamPlan"]),
            ).fetchall()
        repository = CommitteeRepository(self.verifier.read_state, self.verifier.read_objects)
        for row in rows:
            bundle = repository.get_bundle(str(row["bundle_id"]))
            if bundle is None:
                continue
            refs = [ref for ref in bundle.artifact_references if ref.artifact_type in {
                "ResearchTeamPlan", "InvestorRequestEnvelope",
            }]
            if len(refs) == 2 and {
                ref.artifact_type: ref.object_sha256 for ref in refs
            } == expected:
                for ref in refs:
                    self.verifier._verify_reference(ref.artifact_id, ref.object_sha256)
                return
        raise ValueError("no frozen committee input binds this investor request and research plan")

    def _checkpoint_result(
        self, plan_id: str, task_id: str,
    ) -> tuple[ResearchRoleResult, list[str]]:
        checkpoint_key = f"{plan_id}:{task_id}"
        checkpoint = self.verifier.read_state.get_checkpoint("research-team-task", checkpoint_key)
        self._checkpoint_witnesses[checkpoint_key] = checkpoint
        if checkpoint is None or checkpoint["status"] != "COMPLETE":
            raise ValueError("research task dependency is not complete")
        artifact_id = checkpoint["cursor"].get("artifact_id")
        if not artifact_id:
            raise ValueError("research checkpoint has no registered result identity")
        result = self.verifier.load(str(artifact_id), ResearchRoleResult)
        assert isinstance(result, ResearchRoleResult)
        record = self.verifier.read_state.artifact_record(str(artifact_id))
        if record is None or record["object_hash"] != checkpoint["object_hash"]:
            raise ValueError("research checkpoint and registered result hashes differ")
        if (
            result.plan_id != plan_id
            or result.task_id != task_id
            or result.state.value != "COMPLETE"
        ):
            raise ValueError("research checkpoint points to a different task or result state")
        self.verifier._check_time(result.model_dump(mode="json"), self._cutoff)
        return result, record["input_hashes"]

    def _completed_task(
        self,
        plan: ResearchTeamPlan,
        task_id: str,
        visiting: set[str],
    ) -> ResearchRoleResult:
        if task_id in visiting or len(visiting) > 100:
            raise ValueError("research dependency graph is cyclic or exceeds its bounded depth")
        cached = self._task_results.get((plan.plan_id, task_id))
        if cached is not None:
            return cached
        task = next((item for item in plan.tasks if item.task_id == task_id), None)
        if task is None:
            raise ValueError("research dependency references an unknown task")
        result, input_hashes = self._checkpoint_result(plan.plan_id, task_id)
        evidence_ids: set[str] = set()
        for output_id in result.output_artifact_ids:
            output = self.verifier.load(output_id, ResearchRoleOutput)
            assert isinstance(output, ResearchRoleOutput)
            if (
                output.plan_id != plan.plan_id
                or output.task_id != task_id
                or output.output_contract != task.output_contract
                or not output.member_artifact_ids
            ):
                raise ValueError("research role member lineage differs from the canonical plan")
            self.verifier._check_time(output.model_dump(mode="json"), self._cutoff)
            output_record = self.verifier.read_state.artifact_record(output_id)
            assert output_record is not None
            if set(output.readiness_check_results) != set(task.readiness_checks) or not all(
                output.readiness_check_results.values()
            ):
                raise ValueError("research dependency has missing or failed readiness checks")
            if output_record["object_hash"] not in input_hashes:
                raise ValueError("research result is not bound to its output hashes")
            for member_id in output.member_artifact_ids:
                from astock.investor_orchestration.output_validation import output_model

                member = self.verifier.read_state.artifact_record(member_id)
                if member is None or member["object_hash"] not in output_record["input_hashes"]:
                    raise ValueError(
                        "research role member is not bound to its registered input hashes"
                    )
                model = self.verifier.load(member_id, output_model(str(member["type"])))
                member_payload = model.model_dump(mode="json")
                company = member_payload.get("company_id") or member_payload.get("instrument_id")
                if plan.company_id and company and not self.verifier._same_identity(
                    company, plan.company_id,
                ):
                    raise ValueError("research member belongs to another company")
                self.verifier._check_time(member_payload, self._cutoff)
                self.verifier._verify_model_lineage(model)
                if (
                    isinstance(model, FinancialIntegrityEvidencePack)
                    and model.coverage_status.value == "PARTIAL"
                    and self._current_allocation and task.role.value == "FINANCIAL_INTEGRITY"
                    and self._reviewed_partial_member(model, output)
                ):
                    continue
                if member_payload.get("status") in {
                    "FAILED",
                    "BLOCKED",
                    "NEEDS_INFO",
                    "DEGRADED",
                    "INCOMPLETE",
                }:
                    raise ValueError("research role relies on an incomplete member artifact")
                if isinstance(model, FinancialIntegrityEvidencePack) and (
                    model.status.value != "SUCCEEDED" or model.coverage_status.value != "COMPLETE"
                ):
                    raise ValueError("research role relies on incomplete financial coverage")
            evidence_ids.update(output.evidence_ids)
        if evidence_ids != set(result.evidence_ids):
            raise ValueError("research role result Evidence differs from its outputs")
        for dependency in task.dependencies:
            self._completed_task(plan, dependency, visiting | {task_id})
            witness = self._checkpoint_witnesses[f"{plan.plan_id}:{dependency}"]
            if (
                not isinstance(witness, dict)
                or witness.get("object_hash") not in input_hashes
            ):
                raise ValueError("research result is not bound to its current dependency hashes")
        self._task_results[(plan.plan_id, task_id)] = result
        return result

    def _reviewed_partial_member(
        self, pack: FinancialIntegrityEvidencePack, output: ResearchRoleOutput,
    ) -> bool:
        from astock.research.team import ResearchTeamService

        quality = []
        for member_id in output.member_artifact_ids:
            if not member_id.startswith("FinancialQualityAssessment:"):
                continue
            member = self.verifier.load(member_id, FinancialQualityAssessment)
            if self.verifier._same_identity(member.instrument_id, pack.company_id):
                quality.append(member)
        if len(quality) != 1:
            return False
        team = ResearchTeamService(
            project_root=Path(__file__).resolve().parents[3],
            state=self.verifier.read_state, objects=self.verifier.read_objects,
        )
        return team.reviewed_financial_member(pack, quality[0], set(output.evidence_ids))

    def _readiness(
        self,
        output: FullResearchInputReadinessReport,
        request: InvestorRequestEnvelope,
    ) -> None:
        from astock.research.team import ResearchTeamService

        service = ResearchTeamService(
            project_root=Path(__file__).resolve().parents[3],
            state=self.verifier.read_state,
            objects=self.verifier.read_objects,
        )
        plan = service.get_plan(output.plan_id)
        if plan is None or plan.scope.value != "FULL_MARKET":
            raise ValueError("full-market capability requires a canonical FULL_MARKET plan")
        required = set(service._required_checks(plan))
        if (
            output.status.value != "READY"
            or not output.full_research_input_ready
            or set(output.required_checks) != required
            or set(output.passed_checks) != required
            or output.missing_or_failed_checks
        ):
            raise ValueError("full-market research has not passed every upstream readiness gate")
        derived = service._derived_readiness_checks(plan)
        if not service._team_dag_complete(plan) or not all(
            derived.get(key) is True for key in required - {"TEAM_DAG_COMPLETE"}
        ):
            raise ValueError(
                "readiness report does not match the current canonical research results"
            )
        self.verifier._check_time(plan.model_dump(mode="json"), self._cutoff)
        for task in plan.tasks:
            if task.required_for_recommendation:
                self._completed_task(plan, task.task_id, set())

