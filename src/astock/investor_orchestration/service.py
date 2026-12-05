from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import closing
from typing import Any, NamedTuple
from uuid import NAMESPACE_URL, uuid5

from astock.core.errors import StorageError
from astock.core.object_lifecycle import publication_scope
from astock.investor_orchestration.capabilities import (
    CapabilityDependencyContext,
    CapabilityExecutionResult,
    CapabilityExecutor,
    CapabilityHandler,
    CapabilityPlanner,
    DependencyAwareCapabilityHandler,
)
from astock.investor_orchestration.closure import (
    InvestmentClosureDecision,
    InvestmentRequestClosurePolicy,
    InvestmentRequestNotTerminalError,
)
from astock.investor_orchestration.domain_contracts import (
    is_current_allocation_research,
    uses_current_research_evidence,
)
from astock.investor_orchestration.full_research_assembly import FullResearchReceiptAssembler
from astock.investor_orchestration.gateway import InvestorAnswerGateway
from astock.investor_orchestration.models import (
    CapabilityCoverageReceipt,
    CapabilityExecutionPlan,
    CapabilityRequirement,
    CapabilityRunStatus,
    InvestorAnswer,
    InvestorAnswerDraft,
    InvestorRequestEnvelope,
    InvestorSessionPreflightReceipt,
    SubjectEventKind,
)
from astock.investor_orchestration.output_validation import RegisteredOutputVerifier
from astock.investor_orchestration.preflight import InvestorSessionPreflightService
from astock.investor_orchestration.recommendation_fulfillment import (
    RecommendationFulfillmentService,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.subjects import ResearchSubjectRegistryService
from astock.investor_orchestration.utils import content_hash, utc_now
from astock.schemas.full_research import RecommendationResearchReceipt
from astock.schemas.research_continuation import (
    CurrentResearchContinuation,
    PublicRecoveryCoverage,
)


class CurrentRegisteredExecution(NamedTuple):
    """Transport over existing frozen artifacts; not another persisted clock."""

    original_request: InvestorRequestEnvelope
    decision_request: InvestorRequestEnvelope
    preflight: InvestorSessionPreflightReceipt
    plan: CapabilityExecutionPlan
    coverage: CapabilityCoverageReceipt


class InvestorOrchestrationService:
    """Request-level facade over preflight, capability execution and public output."""

    def __init__(
        self,
        store: InvestorOrchestrationStore,
        *,
        preflight_service: InvestorSessionPreflightService | None = None,
        planner: CapabilityPlanner | None = None,
        gateway: InvestorAnswerGateway | None = None,
    ) -> None:
        self.store = store
        self.preflight_service = preflight_service or InvestorSessionPreflightService(store)
        self.planner = planner or CapabilityPlanner(store=store)
        self.gateway = gateway or InvestorAnswerGateway(store)
        self.subjects = ResearchSubjectRegistryService(store)

    def _freeze_investment_expectation(self, request: InvestorRequestEnvelope) -> None:
        """Freeze recommendation objectives before request binding or capability work."""
        if request.normalized_intent.value != "FULL_RESEARCH_RECOMMENDATION":
            return
        from astock.investor_orchestration.full_research import FullResearchRecommendationService

        FullResearchRecommendationService(self.store).request_contract(request)

    @publication_scope()
    def freeze_current_request(
        self, request: InvestorRequestEnvelope, *, artifact_ids: tuple[str, ...]
    ) -> InvestorRequestEnvelope:
        """Freeze CURRENT registered inputs at one immutable post-acquisition decision clock."""

        from astock.investor_orchestration.decision_freeze import DecisionFreezeService

        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        if (
            request.research_mode != "CURRENT"
            or str(request.metadata.get("analysis_mode", "CURRENT")).upper() != "CURRENT"
        ):
            raise ValueError("historical mode cannot use CURRENT post-acquisition freeze")
        self._freeze_investment_expectation(request)
        decision = DecisionFreezeService(self.store).freeze(
            request,
            artifact_ids=artifact_ids,
        )
        self._bind_original_request(request)
        return decision

    def execute_registered(
        self,
        request: InvestorRequestEnvelope,
        *,
        artifacts: Mapping[str, tuple[str, ...]],
    ) -> tuple[InvestorSessionPreflightReceipt, CapabilityExecutionPlan, CapabilityCoverageReceipt]:
        """Registered execution at the request's existing, unmodified evidence cutoff."""
        return self.execute_registered_inputs(request, artifacts)

    @publication_scope()
    def execute_current_registered(
        self,
        request: InvestorRequestEnvelope,
        *,
        artifacts: Mapping[str, tuple[str, ...]],
        resume_research_receipt_id: str | None = None,
    ) -> CurrentRegisteredExecution:
        """Execute CURRENT registered inputs without a historical evidence-cutoff freeze."""
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        if (
            request.research_mode != "CURRENT"
            or str(request.metadata.get("analysis_mode", "CURRENT")).upper() != "CURRENT"
        ):
            raise ValueError("historical mode cannot use CURRENT registered execution")
        if set(artifacts) & set(self._built_in_handlers()):
            raise ValueError("registered inputs cannot override a built-in safety boundary")
        if uses_current_research_evidence(request) or request.decision_time is not None:
            preflight, plan, coverage = self.execute_registered_inputs(
                request, artifacts, resume_research_receipt_id=resume_research_receipt_id,
            )
            return CurrentRegisteredExecution(request, request, preflight, plan, coverage)
        input_ids = tuple(sorted({identifier for ids in artifacts.values() for identifier in ids}))
        decision = self.freeze_current_request(request, artifact_ids=input_ids)
        preflight, plan, coverage = self.execute_registered_inputs(
            decision, artifacts, resume_research_receipt_id=resume_research_receipt_id,
        )
        return CurrentRegisteredExecution(request, decision, preflight, plan, coverage)

    def _bind_original_request(self, request: InvestorRequestEnvelope) -> None:
        """A source request ID cannot silently acquire different semantics on retry."""
        from astock.core.object_store import ObjectStore
        from astock.core.state import StateStore

        state = StateStore(self.store.path)
        objects = ObjectStore(self.store.path.parent / "objects" / "sha256", state=state)
        identity = f"InvestorRequestEnvelope:{content_hash(request.request_id)}"
        existing = state.artifact_record(identity)
        if existing is not None:
            if existing["type"] != "InvestorRequestEnvelope" or existing["schema_version"] != (
                "investor-request-envelope-v1"
            ):
                raise ValueError("request identity collision with another registered artifact")
            persisted = InvestorRequestEnvelope.model_validate_json(
                objects.get_bytes(str(existing["object_hash"]))
            )
            if persisted != request:
                raise ValueError("request identity is already bound to different content")
            return
        input_hashes = []
        if request.supersedes_request_id is not None:
            prior_record = state.artifact_record(
                f"InvestorRequestEnvelope:{content_hash(request.supersedes_request_id)}"
            )
            if (
                prior_record is None or prior_record["type"] != "InvestorRequestEnvelope"
                or prior_record["object_hash"] != request.supersedes_request_hash
            ):
                raise ValueError(
                    "correction does not reference the original registered request bytes"
                )
            prior = InvestorRequestEnvelope.model_validate_json(
                objects.get_bytes(prior_record["object_hash"])
            )
            if (
                prior.request_id != request.supersedes_request_id
                or not prior.conversation_id or prior.conversation_id != request.conversation_id
                or prior.account_id != request.account_id
                or prior.question_time > request.question_time
            ):
                raise ValueError("correction must belong to the original conversation and account")
            input_hashes.append(prior_record["object_hash"])
        reference = objects.put_json(request.model_dump(mode="json"))
        state.register_artifact(
            artifact_id=identity,
            artifact_type="InvestorRequestEnvelope",
            schema_version="investor-request-envelope-v1",
            object_hash=reference.sha256,
            input_hashes=input_hashes,
        )

    @publication_scope()
    def execute_registered_inputs(
        self,
        request: InvestorRequestEnvelope,
        capability_artifacts: Mapping[str, tuple[str, ...]],
        *,
        resume_research_receipt_id: str | None = None,
    ) -> tuple[InvestorSessionPreflightReceipt, CapabilityExecutionPlan, CapabilityCoverageReceipt]:
        """Consume registered read-only domain results; never invoke economic adapters.

        The existing planner, executor and verifier own admission. Stable retries
        read the original receipt under the existing same-host ownership guard.
        """
        from astock.investor_orchestration.capabilities import (
            _BASE_NODES,
            validate_request_permissions,
        )
        from astock.investor_orchestration.models import SideEffectClass
        from astock.investor_orchestration.run_ownership import schedule_run_ownership

        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        if request.decision_time is not None:
            from astock.investor_orchestration.decision_freeze import DecisionFreezeService

            DecisionFreezeService(self.store).verify(request)
        validate_request_permissions(request)
        if request.side_effect not in {
            SideEffectClass.READ,
            SideEffectClass.META,
            SideEffectClass.NONE,
        }:
            raise ValueError(
                "registered execution is read-only and cannot authorize economic writes"
            )
        references = dict(capability_artifacts)
        if set(references) & set(self._built_in_handlers()):
            raise ValueError("registered inputs cannot override a built-in safety boundary")
        if set(references) - set(_BASE_NODES):
            raise ValueError("registered inputs reference unknown capabilities")
        if any(
            not isinstance(ids, tuple)
            or not ids
            or not all(isinstance(value, str) and value.strip() for value in ids)
            for ids in references.values()
        ):
            raise ValueError("registered inputs require non-empty tuples of artifact identities")
        verifier = RegisteredOutputVerifier(self.store)
        self._freeze_investment_expectation(request)
        self._bind_original_request(request)
        with schedule_run_ownership(
            self.store.path, "investor-registered-inputs", request.request_id
        ):
            return self._execute_bound_inputs(
                request, references, verifier, resume_research_receipt_id,
            )

    @staticmethod
    def _reuse_output(ids: tuple[str, ...], revision: str | None = None) -> CapabilityHandler:
        def consume(
            _request: InvestorRequestEnvelope, _preflight: InvestorSessionPreflightReceipt,
        ) -> CapabilityExecutionResult:
            return CapabilityExecutionResult(
                artifact_ids=ids, source_revision=revision, reused=True,
            )

        return consume

    def _execute_bound_inputs(
        self, request: InvestorRequestEnvelope, references: dict[str, tuple[str, ...]],
        verifier: RegisteredOutputVerifier, resume_research_receipt_id: str | None,
    ) -> tuple[InvestorSessionPreflightReceipt, CapabilityExecutionPlan, CapabilityCoverageReceipt]:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT c.payload_json,p.payload_json,c.created_at "
                "FROM capability_coverage_receipts c "
                "JOIN capability_execution_plans p ON p.plan_id=c.plan_id "
                "WHERE c.request_id=? ORDER BY c.rowid DESC LIMIT 1", (request.request_id,),
            ).fetchone()
        bindings = {}
        for key, ids in references.items():
            if len(ids) != len(set(ids)):
                raise ValueError("registered capability contains duplicate input identities")
            pairs = []
            for aid in ids:
                record = verifier.state.artifact_record(aid)
                pairs.append((aid, str(record["object_hash"]) if record else None))
            bindings[key] = tuple(pairs)
        handlers = {**{key: self._reuse_output(ids) for key, ids in references.items()},
                    **self._built_in_handlers()}
        if row is None:
            if resume_research_receipt_id is not None:
                raise ValueError("no existing failed registered execution to resume")
            preflight, plan = self.prepare(request)
        else:
            prior = CapabilityCoverageReceipt.model_validate_json(row[0])
            plan = CapabilityExecutionPlan.model_validate_json(row[1])
            preflight = self._bound_preflight(request, plan, prior, verifier)
            self._verify_retry_bindings(
                request, plan, prior, references, bindings, resume_research_receipt_id,
                str(row[2]), verifier,
            )
            if prior.coverage_complete:
                if not verifier.authenticated_coverage(request.request_id, prior.receipt_id,
                                                       prior.receipt_hash):
                    raise ValueError("persisted execution has not passed verified coverage")
                nodes = {node.capability_id: node for node in plan.nodes}
                for part in prior.records:
                    if part.status in {CapabilityRunStatus.COMPLETED, CapabilityRunStatus.REUSED}:
                        verifier.verify(
                            nodes[part.capability_id], part.artifact_ids, request, preflight,
                        )
                return preflight, plan, prior
            # A successful dependency reuses its exact original output. The normal executor
            # still verifies the object and its domain contract before releasing dependants.
            for part in prior.records:
                if part.status in {CapabilityRunStatus.COMPLETED, CapabilityRunStatus.REUSED}:
                    handlers[part.capability_id] = self._reuse_output(
                        part.artifact_ids, part.source_revision,
                    )
        allowed = {node.capability_id for node in plan.nodes
                   if node.requirement is not CapabilityRequirement.PROHIBITED}
        if set(references) - allowed:
            raise ValueError("registered capability is prohibited or not selected by this request")
        coverage = CapabilityExecutor(handlers, store=self.store).execute(
            plan, request, preflight, registered_input_bindings=bindings,
        )
        return preflight, plan, coverage

    def _bound_preflight(
        self, request: InvestorRequestEnvelope, plan: CapabilityExecutionPlan,
        prior: CapabilityCoverageReceipt, verifier: RegisteredOutputVerifier,
    ) -> InvestorSessionPreflightReceipt:
        preflight = self.store.get_preflight_for_request(request.request_id)
        digest = content_hash(prior.model_dump(exclude={"receipt_id", "receipt_hash"}))
        if (
            preflight is None or preflight.receipt_id != prior.preflight_receipt_id
            or not verifier.authenticated_preflight(preflight)
            or prior.request_id != request.request_id
            or prior.request_fingerprint != content_hash(request)
            or plan.plan_id != prior.plan_id or plan.request_id != request.request_id
            or prior.policy_version != plan.policy_version
            or plan.policy_version != self.planner.policy_version
            or content_hash(plan.model_dump(exclude={"plan_id", "plan_hash"})) != plan.plan_hash
            or digest != prior.receipt_hash
            or prior.receipt_id != f"coverage-{uuid5(NAMESPACE_URL, digest)}"
            or not prior.outputs_verified or prior.prohibited_call_count
        ):
            raise ValueError("registered request identity differs from its persisted execution")
        expected_ids = [node.capability_id for node in plan.nodes]
        if [part.capability_id for part in prior.records] != expected_ids:
            raise ValueError("registered coverage no longer matches its original capability plan")
        return preflight

    def _verify_retry_bindings(
        self, request: InvestorRequestEnvelope, plan: CapabilityExecutionPlan,
        prior: CapabilityCoverageReceipt, references: dict[str, tuple[str, ...]],
        bindings: dict[str, tuple[tuple[str, str | None], ...]], anchor_id: str | None,
        recorded_at: str, verifier: RegisteredOutputVerifier,
    ) -> None:
        builtins = set(self._built_in_handlers())
        known = {part.capability_id: part.artifact_ids for part in prior.records
                 if part.artifact_ids and part.capability_id not in builtins}
        if any(references.get(key) != ids for key, ids in known.items()):
            raise ValueError("request is already bound to different inputs for a capability")
        if prior.registered_input_bindings is not None:
            if prior.registered_input_bindings != bindings:
                raise ValueError("request is already bound to different inputs or policy")
            if anchor_id:
                anchor = verifier.load(anchor_id, RecommendationResearchReceipt)
                if anchor.receipt_id != anchor_id or anchor.request_id != request.request_id:
                    raise ValueError("resume research receipt belongs to another request")
            return
        if prior.coverage_complete:
            if set(known) != set(references):
                raise ValueError("request is already bound to different capability inputs")
            return
        if request.decision_freeze_artifact_id is not None:
            from astock.investor_orchestration.decision_freeze import DecisionFreezeService

            frozen = DecisionFreezeService(self.store).get(request.decision_freeze_artifact_id)
            exact = {item.artifact_id: item.object_hash for item in frozen.input_bindings}
            offered = {aid: digest for pairs in bindings.values() for aid, digest in pairs}
            if frozen.capability_bindings == references and exact == offered:
                return
        if not anchor_id or not is_current_allocation_research(request):
            raise ValueError("legacy incomplete coverage requires a frozen source input binding")
        self._verify_legacy_research_inputs(
            request, plan, known, references, bindings, anchor_id, recorded_at, verifier,
        )

    def _verify_legacy_research_inputs(
        self, request: InvestorRequestEnvelope, plan: CapabilityExecutionPlan,
        known: dict[str, tuple[str, ...]], references: dict[str, tuple[str, ...]],
        bindings: dict[str, tuple[tuple[str, str | None], ...]], anchor_id: str | None,
        recorded_at: str, verifier: RegisteredOutputVerifier,
    ) -> None:
        from astock.investor_orchestration.full_research import FullResearchRecommendationService

        if not anchor_id or not known.get("PORTFOLIO"):
            raise ValueError("legacy coverage lacks a sealed portfolio input binding")
        expected_gate = next(
            node for node in plan.nodes if node.capability_id == "FULL_RESEARCH_GATE"
        )
        external = set(expected_gate.dependencies) - self._built_in_handlers().keys()
        if set(references) != external | known.keys():
            raise ValueError("legacy research requires the entire frozen capability input set")
        self._require_unique_research_anchor(
            request, known, bindings, anchor_id, recorded_at, verifier,
        )
        research = FullResearchRecommendationService(self.store)
        receipt, _ = research.load_and_replay(anchor_id)
        if (
            receipt.receipt_id != anchor_id or receipt.request_id != request.request_id
            or receipt.request_contract != research.request_contract(request)
        ):
            raise ValueError("legacy research receipt did not freeze this request and contract")
        sealed_types: dict[str, set[str]] = {}
        for aid, digest in receipt.input_artifact_hashes.items():
            record = verifier.state.artifact_record(aid)
            if not record or record["object_hash"] != digest:
                raise ValueError("sealed research input is missing or changed")
            sealed_types.setdefault(str(record["type"]), set()).add(aid)
        for pairs in bindings.values():
            if any(not sha or receipt.input_artifact_hashes.get(aid) != sha for aid, sha in pairs):
                raise ValueError("registered input is outside the sealed research receipt")
        self._require_legacy_node_inputs(plan, receipt, sealed_types, known, references)

    def _require_unique_research_anchor(
        self, request: InvestorRequestEnvelope, known: dict[str, tuple[str, ...]],
        bindings: dict[str, tuple[tuple[str, str | None], ...]], anchor_id: str,
        recorded_at: str, verifier: RegisteredOutputVerifier,
    ) -> None:
        # Use the already verified portfolio and other completed outputs to distinguish
        # same-request revisions. A later or ambiguous receipt cannot fill an old gap.
        portfolio_hash = bindings["PORTFOLIO"][0][1]
        with self.store.connect() as connection:
            rows = connection.execute(
                "SELECT artifact_id,object_hash FROM artifact_registry "
                "WHERE type='RecommendationResearchReceipt' "
                "AND julianday(created_at)<=julianday(?) "
                "AND EXISTS (SELECT 1 FROM json_each(input_hashes_json) WHERE value=?)",
                (recorded_at, portfolio_hash),
            ).fetchall()
        matched: list[str] = []
        for identity, digest in rows:
            value = json.loads(verifier.objects.get_bytes(str(digest)))
            if value.get("request_id") != request.request_id:
                continue
            inputs = value.get("input_artifact_hashes", {})
            if all(inputs.get(aid) == sha for key in known for aid, sha in bindings[key]):
                matched.append(str(identity))
        if matched != [anchor_id]:
            raise ValueError("no unique pre-existing research receipt for this failed coverage")

    @staticmethod
    def _require_legacy_node_inputs(
        plan: CapabilityExecutionPlan, receipt: RecommendationResearchReceipt,
        sealed_types: dict[str, set[str]], known: dict[str, tuple[str, ...]],
        references: dict[str, tuple[str, ...]],
    ) -> None:
        role_nodes = {
            "EVENT_RESEARCH": "NEWS_EVENT", "GOVERNANCE": "GOVERNANCE",
            "RED_TEAM": "BEAR_CASE_CHALLENGER",
        }
        dag = {part.node.value: part.artifact_ids for part in receipt.dag.executions}
        for node in plan.nodes:
            key = node.capability_id
            if key in known or key not in references:
                continue
            if key in role_nodes:
                expected = dag.get(role_nodes[key], ())
            else:
                ids = sealed_types.get(node.output_schema, set())
                if key == "COMMITTEE":
                    ids = ids | sealed_types.get("DecisionPack", set())
                expected = tuple(sorted(ids))
            if not expected or references[key] != expected:
                raise ValueError(f"{key} inputs differ from the sealed research dependency")

    @publication_scope()
    def prepare(
        self,
        request: InvestorRequestEnvelope,
        *,
        scenario_requirements: Mapping[str, Any] | None = None,
    ) -> tuple[InvestorSessionPreflightReceipt, CapabilityExecutionPlan]:
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        if request.decision_time is not None:
            from astock.investor_orchestration.decision_freeze import DecisionFreezeService

            DecisionFreezeService(self.store).verify(request)
        self._freeze_investment_expectation(request)
        self._bind_original_request(request)
        preflight = (
            self.store.get_preflight_for_request(request.request_id)
            if is_current_allocation_research(request) else None
        )
        if preflight is None:
            preflight = self.preflight_service.build(request)
        plan = self.planner.plan(
            request,
            preflight,
            scenario_requirements=scenario_requirements,
        )
        return preflight, plan

    @publication_scope()
    def execute(
        self,
        request: InvestorRequestEnvelope,
        *,
        handlers: Mapping[str, CapabilityHandler],
        scenario_requirements: Mapping[str, Any] | None = None,
    ) -> tuple[
        InvestorSessionPreflightReceipt,
        CapabilityExecutionPlan,
        CapabilityCoverageReceipt,
    ]:
        preflight, plan = self.prepare(
            request,
            scenario_requirements=scenario_requirements,
        )
        # Fixed request-time, preflight, registry and gateway handlers are safety
        # boundaries and cannot be replaced by scenario- or model-provided code.
        merged_handlers = {**handlers, **self._built_in_handlers()}
        coverage = CapabilityExecutor(merged_handlers, store=self.store).execute(
            plan,
            request,
            preflight,
        )
        return preflight, plan, coverage

    def _registered_public_recovery(
        self, request: InvestorRequestEnvelope,
    ) -> tuple[PublicRecoveryCoverage, ...]:
        verifier = self.gateway.verifier
        if verifier is None or not request.entity_ids:
            return ()
        from astock.research.recovery_evidence import build_public_recovery_coverage

        with closing(verifier.state.connect()) as connection:
            rows = connection.execute(
                "SELECT cursor_json,object_hash FROM checkpoint "
                "WHERE scope_type='current-research-continuation' "
                "AND json_extract(cursor_json,'$.request_id')=? "
                "ORDER BY committed_at,scope_key LIMIT 33", (request.request_id,),
            ).fetchall()
        if len(rows) > 32:
            return ()
        proofs = []
        for row in rows:
            try:
                identity = json.loads(row["cursor_json"])["artifact_id"]
                registered = verifier.state.artifact_record(identity)
                if (registered is None or registered["type"] != "CurrentResearchContinuation"
                        or registered["object_hash"] != row["object_hash"]
                        or verifier.objects.path_for(row["object_hash"]).stat().st_size > 4194304):
                    return ()
                record = CurrentResearchContinuation.model_validate_json(
                    verifier.objects.get_bytes(row["object_hash"])
                )
                if record.request_id != request.request_id:
                    return ()
                proofs.append(build_public_recovery_coverage(
                    verifier.state, verifier.objects, record,
                ))
            except (OSError, ValueError, KeyError, TypeError, StorageError):
                return ()
        return tuple(proofs)

    def closure_status(
        self,
        request: InvestorRequestEnvelope,
        plan: CapabilityExecutionPlan,
        coverage: CapabilityCoverageReceipt,
        *,
        automatic_resolution_exhausted: bool = False,
        private_user_input_required: bool = False,
        private_input_capabilities: tuple[str, ...] = (),
        automatic_budget_exhausted: bool = False,
    ) -> InvestmentClosureDecision:
        """Return the canonical same-request terminal decision for an investor request."""

        fulfillment = None
        if self.gateway.verifier is not None:
            fulfillment = RecommendationFulfillmentService(
                self.gateway.verifier.state, self.gateway.verifier.objects
            ).assess(request, coverage)
        return InvestmentRequestClosurePolicy.evaluate(
            request,
            plan,
            coverage,
            automatic_resolution_exhausted=automatic_resolution_exhausted,
            public_recovery_evidence=self._registered_public_recovery(request),
            private_user_input_required=private_user_input_required,
            private_input_capabilities=private_input_capabilities,
            automatic_budget_exhausted=automatic_budget_exhausted,
            recommendation_fulfillment=fulfillment,
        )

    @publication_scope()
    def answer(
        self,
        request: InvestorRequestEnvelope,
        draft: InvestorAnswerDraft,
        *,
        handlers: Mapping[str, CapabilityHandler],
        scenario_requirements: Mapping[str, Any] | None = None,
    ) -> InvestorAnswer:
        preflight, plan, coverage = self.execute(
            request,
            handlers=handlers,
            scenario_requirements=scenario_requirements,
        )
        closure = self.closure_status(request, plan, coverage)
        if closure.same_request_continuation_required:
            raise InvestmentRequestNotTerminalError(
                "material investment request has unfinished automatic research capabilities: "
                + ",".join(closure.missing_capabilities)
            )
        return self.gateway.render(
            draft,
            preflight=preflight,
            coverage=coverage,
        )

    def publish_registered(
        self, *, draft_artifact_id: str, coverage_receipt_id: str
    ) -> InvestorAnswer:
        """Read the exact completed request; never repeat an economic handler."""
        return self.gateway.publish_registered(
            draft_artifact_id=draft_artifact_id,
            coverage_receipt_id=coverage_receipt_id,
        )

    @publication_scope()
    def publish_verified(
        self, *, coverage_receipt_id: str, diagnostics: dict[str, Any] | None = None
    ) -> InvestorAnswer:
        """Generate and audit the answer, retaining measured publication substeps."""
        from contextlib import nullcontext

        from astock.research.resource_meter import (
            RequestResourceMeter,
            current_resource_meter,
            research_span,
        )

        active = current_resource_meter()
        meter = active if active is not None else RequestResourceMeter()
        checkpoint = meter.span_checkpoint()
        try:
            with meter.bind() if active is None else nullcontext():
                with research_span("publication", stage="PRESENTATION"):
                    return self.gateway.publish_verified(
                        coverage_receipt_id=coverage_receipt_id, diagnostics=diagnostics
                    )
        finally:
            if diagnostics is not None:
                diagnostics["publication_spans"] = meter.timings_since(checkpoint)

    def _built_in_handlers(self) -> dict[str, CapabilityHandler]:
        return {
            "REQUEST_TIME": lambda request, _: CapabilityExecutionResult(
                artifact_ids=(f"request-time:{request.question_time.isoformat()}",)
            ),
            "ENTITY_IDENTITY": lambda request, _: CapabilityExecutionResult(
                artifact_ids=tuple(f"entity:{item}" for item in request.entity_ids)
                or ("entity:none",)
            ),
            "SESSION_PREFLIGHT": lambda _, preflight: CapabilityExecutionResult(
                artifact_ids=(preflight.receipt_id,),
                source_revision=preflight.context.aggregate_revision,
                reused=preflight.built_from_cache,
            ),
            "MARKET_REGIME": self._market_regime_handler,
            "SUBJECT_REGISTRY": self._subject_registry_handler,
            "FULL_RESEARCH_GATE": DependencyAwareCapabilityHandler(
                self._full_research_gate_handler
            ),
            "RESPONSE_GATEWAY": lambda *_: CapabilityExecutionResult(
                artifact_ids=("gateway:required",)
            ),
        }

    def _market_regime_handler(
        self,
        request: InvestorRequestEnvelope,
        preflight: InvestorSessionPreflightReceipt,
    ) -> CapabilityExecutionResult:
        if uses_current_research_evidence(request, "MARKET_REGIME"):
            observed_at = utc_now()
            snapshot = self.store.latest_valid_regime(observed_at)
            if snapshot is None or snapshot.expires_at <= observed_at:
                return CapabilityExecutionResult(degraded_reason="NO_VALID_MARKET_REGIME_SNAPSHOT")
            return CapabilityExecutionResult(
                artifact_ids=(snapshot.snapshot_id,), source_revision=snapshot.feature_snapshot_id,
            )
        if not preflight.regime.available or preflight.regime.snapshot_id is None:
            return CapabilityExecutionResult(
                degraded_reason=preflight.regime.reason or "REGIME_UNAVAILABLE"
            )
        return CapabilityExecutionResult(
            artifact_ids=(preflight.regime.snapshot_id,),
            source_revision=preflight.context.aggregate_revision,
        )

    def _full_research_gate_handler(
        self,
        request: InvestorRequestEnvelope,
        preflight: InvestorSessionPreflightReceipt,
        context: CapabilityDependencyContext,
    ) -> CapabilityExecutionResult:
        receipt = FullResearchReceiptAssembler(self.store).assemble(request, preflight, context)
        return CapabilityExecutionResult(
            artifact_ids=(receipt.receipt_id,),
            source_revision=receipt.receipt_hash,
        )

    def _subject_registry_handler(
        self,
        request: InvestorRequestEnvelope,
        _preflight: InvestorSessionPreflightReceipt,
    ) -> CapabilityExecutionResult:
        event_ids: list[str] = []
        for instrument_id in request.entity_ids:
            event = self.subjects.append(
                instrument_id=instrument_id,
                event_type=SubjectEventKind.MENTIONED,
                request_id=request.request_id,
                reason="resolved in investor request",
                available_at=request.question_time,
                idempotency_key=(f"mentioned:{request.request_id}:{instrument_id}"),
            )
            event_ids.append(event.event_id)
        return CapabilityExecutionResult(
            artifact_ids=tuple(event_ids) or ("subject-registry:no-entity",)
        )
