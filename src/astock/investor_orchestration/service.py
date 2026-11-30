from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import closing
from typing import Any, NamedTuple

from astock.core.errors import StorageError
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
    InvestorAnswer,
    InvestorAnswerDraft,
    InvestorRequestEnvelope,
    InvestorSessionPreflightReceipt,
    SubjectEventKind,
)
from astock.investor_orchestration.preflight import InvestorSessionPreflightService
from astock.investor_orchestration.recommendation_fulfillment import (
    RecommendationFulfillmentService,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.subjects import ResearchSubjectRegistryService
from astock.investor_orchestration.utils import utc_now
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

    def execute_current_registered(
        self,
        request: InvestorRequestEnvelope,
        *,
        artifacts: Mapping[str, tuple[str, ...]],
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
            preflight, plan, coverage = self.execute_registered(request, artifacts=artifacts)
            return CurrentRegisteredExecution(request, request, preflight, plan, coverage)
        input_ids = tuple(sorted({identifier for ids in artifacts.values() for identifier in ids}))
        decision = self.freeze_current_request(request, artifact_ids=input_ids)
        preflight, plan, coverage = self.execute_registered_inputs(decision, artifacts)
        return CurrentRegisteredExecution(request, decision, preflight, plan, coverage)

    def _bind_original_request(self, request: InvestorRequestEnvelope) -> None:
        """A source request ID cannot silently acquire different semantics on retry."""
        from astock.core.object_store import ObjectStore
        from astock.core.state import StateStore
        from astock.investor_orchestration.utils import content_hash

        objects = ObjectStore(self.store.path.parent / "objects" / "sha256")
        state = StateStore(self.store.path)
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
        reference = objects.put_json(request.model_dump(mode="json"))
        state.register_artifact(
            artifact_id=identity,
            artifact_type="InvestorRequestEnvelope",
            schema_version="investor-request-envelope-v1",
            object_hash=reference.sha256,
            input_hashes=[],
        )

    def execute_registered_inputs(
        self,
        request: InvestorRequestEnvelope,
        capability_artifacts: Mapping[str, tuple[str, ...]],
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
        from astock.investor_orchestration.output_validation import RegisteredOutputVerifier
        from astock.investor_orchestration.run_ownership import schedule_run_ownership
        from astock.investor_orchestration.utils import content_hash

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
            with self.store.connect() as connection:
                row = connection.execute(
                    "SELECT c.payload_json,p.payload_json FROM capability_coverage_receipts c "
                    "JOIN capability_execution_plans p ON p.plan_id=c.plan_id "
                    "WHERE c.request_id=? ORDER BY c.rowid DESC LIMIT 1",
                    (request.request_id,),
                ).fetchone()
            if row is not None:
                coverage = CapabilityCoverageReceipt.model_validate_json(str(row[0]))
                plan = CapabilityExecutionPlan.model_validate_json(str(row[1]))
                preflight = self.store.get_preflight_for_request(request.request_id)
                if preflight is None or coverage.request_fingerprint != content_hash(request):
                    raise ValueError(
                        "registered request identity differs from its persisted execution"
                    )
                nodes = {node.capability_id: node for node in plan.nodes}
                records = {record.capability_id: record for record in coverage.records}
                if plan.policy_version != self.planner.policy_version or any(
                    key not in records or records[key].artifact_ids != ids
                    for key, ids in references.items()
                ):
                    raise ValueError("request is already bound to different inputs or policy")
                external_used = {
                    key
                    for key, record in records.items()
                    if key not in self._built_in_handlers() and record.artifact_ids
                }
                if external_used != set(references):
                    raise ValueError("request is already bound to different capability inputs")
                if not verifier.authenticated_preflight(
                    preflight
                ) or not verifier.authenticated_coverage(
                    request.request_id, coverage.receipt_id, coverage.receipt_hash
                ):
                    raise ValueError("persisted execution has not passed verified coverage")
                for key, ids in references.items():
                    verifier.verify(nodes[key], ids, request, preflight)
                return preflight, plan, coverage

            def handler_for(ids: tuple[str, ...]) -> CapabilityHandler:
                def consume(
                    _request: InvestorRequestEnvelope,
                    _preflight: InvestorSessionPreflightReceipt,
                ) -> CapabilityExecutionResult:
                    return CapabilityExecutionResult(artifact_ids=ids, reused=True)

                return consume

            from astock.investor_orchestration.models import CapabilityRequirement

            preflight, plan = self.prepare(request)
            selected = {node.capability_id: node for node in plan.nodes}
            if any(
                key not in selected or selected[key].requirement is CapabilityRequirement.PROHIBITED
                for key in references
            ):
                raise ValueError(
                    "registered capability is prohibited or not selected by this request"
                )
            handlers = {
                **{key: handler_for(ids) for key, ids in references.items()},
                **self._built_in_handlers(),
            }
            coverage = CapabilityExecutor(handlers, store=self.store).execute(
                plan, request, preflight
            )
            return preflight, plan, coverage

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

    def publish_verified(
        self, *, coverage_receipt_id: str, diagnostics: dict[str, Any] | None = None
    ) -> InvestorAnswer:
        """Generate and audit the answer from already-verified domain artifacts."""
        return self.gateway.publish_verified(
            coverage_receipt_id=coverage_receipt_id, diagnostics=diagnostics
        )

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
