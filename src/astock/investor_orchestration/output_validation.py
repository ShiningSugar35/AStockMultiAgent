"""Read-only verification of capability references in the canonical artifact store."""

from __future__ import annotations

import inspect
from datetime import datetime
from importlib import import_module
from typing import Any

from pydantic import BaseModel

from astock import schemas
from astock.core import artifact_reading
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.investor_orchestration import verification_reads
from astock.investor_orchestration.domain_contracts import (
    DomainContractAudit,
    uses_current_research_evidence,
)
from astock.investor_orchestration.models import (
    CapabilityCoverageReceipt,
    CapabilityExecutionPlan,
    CapabilityNode,
    CapabilityRequirement,
    CapabilityRunStatus,
    InvestorRequestEnvelope,
    InvestorSessionPreflightReceipt,
    RequestIntent,
    ResearchSubjectEvent,
)
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.utils import content_hash, utc_now
from astock.research.institutional import require_active_institutional_inputs
from astock.research.price_pressure import calculate_price_pressure
from astock.research.validation_cache import ResearchValidationCache
from astock.schemas.full_research import (
    RecommendationResearchReceipt,
    RecommendationValuationSnapshot,
)
from astock.schemas.institutional_research import PricePressureInputs, ValuationPack
from astock.schemas.research_team import FullResearchInputReadinessReport, ResearchRoleOutput

_SCHEMA_MODULES = {
    "MarketPriceAnchor": "astock.schemas.institutional_research",
    "ClassifiedTradeProtocol": "astock.schemas.research_runtime",
    "ResearchRoleOutput": "astock.schemas.research_team",
    "InvestorRequestEnvelope": "astock.investor_orchestration.models",
    "ResearchIntent": "astock.schemas.research_team",
    "CompanyResearchIntent": "astock.schemas.research_team",
    "PolicyRegimeProfile": "astock.schemas.research_team",
    "MarketRiskProfile": "astock.schemas.research_team",
    "BlindCandidateShortlist": "astock.schemas.research_team",
    "MarketContextPack": "astock.schemas.research_team",
    "IndependentBullCase": "astock.schemas.research_team",
    "IndependentBearCase": "astock.schemas.research_team",
    "ModelRiskValidationReport": "astock.schemas.research_team",
    "FullResearchInputReadinessReport": "astock.schemas.research_team",
    "RecommendationResearchReceipt": "astock.schemas.full_research",
    "MacroResearchOutcome": "astock.schemas.full_research",
    "IndustryResearchOutcome": "astock.schemas.full_research",
    "CompanyFundamentalSnapshot": "astock.schemas.full_research",
    "FinancialQualityAssessment": "astock.schemas.full_research",
    "GovernanceAssessment": "astock.schemas.full_research",
    "NewsEventResearchPack": "astock.schemas.full_research",
    "QuantFactorResearchPack": "astock.schemas.full_research",
    "ChallengerAssessment": "astock.schemas.full_research",
    "ExternalAccountProjection": "astock.schemas.external_accounts",
    "ExternalAccountEvent": "astock.schemas.external_accounts",
    "ExternalAccountOperationReceipt": "astock.schemas.external_accounts",
    "PaperPreparationReceipt": "astock.schemas.paper",
    "ReplayExecutionReport": "astock.schemas.paper",
    "ResearchNarrativeBundle": "astock.schemas.presentation",
    "PortfolioAnalysisReport": "astock.schemas.portfolio",
    "ETFResearchMetrics": "astock.schemas.portfolio_decision",
    "ResearchTeamPlan": "astock.schemas.research_team",
    "ResearchRoleResult": "astock.schemas.research_team",
    "ResearchSeedReport": "astock.schemas.research_seeds",
}
_LOCAL_OUTPUTS = frozenset(
    {
        "REQUEST_TIME",
        "ENTITY_IDENTITY",
        "SESSION_PREFLIGHT",
        "MARKET_REGIME",
        "SUBJECT_REGISTRY",
        "RESPONSE_GATEWAY",
    }
)
# These outputs are created deterministically after the decision input set is frozen.
# They must still pass their full canonical domain contract and lineage verification;
# they simply cannot, by construction, already be members of the frozen input set.
_POST_FREEZE_DERIVED_OUTPUTS = frozenset({"FULL_RESEARCH_GATE"})


def output_model(name: str) -> type[BaseModel]:
    module = import_module(_SCHEMA_MODULES[name]) if name in _SCHEMA_MODULES else schemas
    model = getattr(module, name, None)
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        raise ValueError(f"no canonical output contract for {name}")
    return model


class RegisteredOutputVerifier:
    """An identifier is only a reference; it does not certify research completion."""

    def __init__(
        self, store: InvestorOrchestrationStore, objects: ObjectStore | None = None
    ) -> None:
        self.store = store
        self.state = StateStore(store.path)
        # Domain admission only reads; avoid reissuing writable WAL/durability PRAGMAs
        # for every evidence/lineage lookup. Proof and draft writes retain self.state.
        self.read_state = verification_reads.VerificationReadState(store.path)
        self.objects = (
            objects or ObjectStore(store.path.parent / "objects" / "sha256")
        ).bind_state(self.state)
        self.read_objects = ObjectStore(self.objects.root, state=self.read_state)
        self.validation_cache = ResearchValidationCache(self.state, self.objects)
        try:
            self._validator_hash = content_hash(
                {
                    "registered_output_verifier": inspect.getsource(type(self)),
                    "verification_reads": inspect.getsource(verification_reads),
                    "domain_contract_audit": inspect.getsource(DomainContractAudit),
                    "research_evidence_clock": inspect.getsource(uses_current_research_evidence),
                    "artifact_reading": inspect.getsource(artifact_reading),
                    "price_pressure": inspect.getsource(calculate_price_pressure),
                }
            )
        except (OSError, TypeError):
            self._validator_hash = content_hash(
                {"contract": "registered-output-verifier-source-unavailable-v1"}
            )

    def load[ModelT: BaseModel](self, artifact_id: str, model: type[ModelT]) -> ModelT:
        record = self.read_state.artifact_record(artifact_id)
        if record is None or record["type"] != model.__name__:
            raise ValueError("output is not registered with the required artifact type")
        require_active_institutional_inputs(self.read_state, [str(record["object_hash"])])
        return artifact_reading.decode_registered_artifact(
            self.objects.get_bytes(str(record["object_hash"])),
            model,
            registry_schema_version=str(record["schema_version"]),
        )

    def verify(
        self,
        node: CapabilityNode,
        artifact_ids: tuple[str, ...],
        request: InvestorRequestEnvelope,
        preflight: InvestorSessionPreflightReceipt,
    ) -> None:
        with self.read_state.session():
            self._verify(node, artifact_ids, request, preflight)

    def _verify(
        self,
        node: CapabilityNode,
        artifact_ids: tuple[str, ...],
        request: InvestorRequestEnvelope,
        preflight: InvestorSessionPreflightReceipt,
    ) -> None:
        request = InvestorRequestEnvelope.model_validate(request.model_dump())
        if not artifact_ids or any(not value.strip() for value in artifact_ids):
            raise ValueError("required typed output is missing")
        if len(artifact_ids) != len(set(artifact_ids)):
            raise ValueError("duplicate output identifiers are not independent coverage")
        if self._verify_local(node.capability_id, artifact_ids, request, preflight):
            return
        model = output_model(node.output_schema)
        # These immutable outputs certify the currently active role checkpoints.
        if model in (ResearchRoleOutput, FullResearchInputReadinessReport):
            for artifact_id in artifact_ids:
                self._verify_registered_artifact(
                    node=node, artifact_id=artifact_id, model=model, request=request,
                )
            return
        policy_hash = content_hash(node.model_dump(mode="json"))
        current = uses_current_research_evidence(request, node.capability_id)
        identity_scope = content_hash(
            {
                "capability_id": node.capability_id,
                "request_id": request.request_id,
                "account_id": request.account_id,
                "entity_ids": sorted(request.entity_ids),
                "mandate": content_hash(request.model_dump(mode="json")),
            }
        )
        fact_state_hash = content_hash(
            {
                "preflight": preflight.model_dump(mode="json"),
                "analysis_as_of": request.analysis_as_of,
            }
        )
        current_sla = current and node.freshness_seconds is not None
        for artifact_id in artifact_ids:
            if current_sla:
                payload = self.load(artifact_id, model).model_dump(mode="json")
                self._check_time(payload, freshness_seconds=node.freshness_seconds)
            record = self.read_state.artifact_record(artifact_id)
            if record is not None:
                # Mutable premise eligibility is never inherited from an immutable cache proof.
                require_active_institutional_inputs(self.read_state, [str(record["object_hash"])])
            self.validation_cache.verify_once(
                artifact_id=artifact_id,
                validator_hash=self._validator_hash,
                policy_hash=policy_hash,
                identity_scope=identity_scope,
                fact_state_hash=fact_state_hash,
                validate=lambda artifact_id=artifact_id: self._verify_registered_artifact(
                    node=node,
                    artifact_id=artifact_id,
                    model=model,
                    request=request,
                ),
            )

    def _verify_registered_artifact(
        self,
        *,
        node: CapabilityNode,
        artifact_id: str,
        model: type[BaseModel],
        request: InvestorRequestEnvelope,
    ) -> None:
        if (
            request.decision_freeze_artifact_id is not None
            and node.capability_id not in _POST_FREEZE_DERIVED_OUTPUTS
        ):
            from astock.investor_orchestration.decision_freeze import DecisionFreezeService

            frozen = DecisionFreezeService(self.store, self.objects).get(
                request.decision_freeze_artifact_id
            )
            frozen_ids = {binding.artifact_id for binding in frozen.input_bindings}
            if artifact_id not in frozen_ids:
                raise ValueError("output is not bound to the frozen decision input identity")
        output = self.load(artifact_id, model)
        payload = output.model_dump(mode="json")
        cutoff = (
            None if uses_current_research_evidence(request, node.capability_id)
            else request.analysis_as_of
        )
        self._check_output_time(output, payload, cutoff, node.freshness_seconds)
        self._verify_model_lineage(output)
        if payload.get("request_id") not in (None, request.request_id):
            raise ValueError("output belongs to another request")
        if request.account_id is not None and payload.get("account_id") not in (
            None,
            request.account_id,
        ):
            raise ValueError("output belongs to another account")
        entity = payload.get("instrument_id", payload.get("company_id"))
        if (
            entity is not None
            and request.entity_ids
            and not any(self._same_identity(str(entity), target) for target in request.entity_ids)
        ):
            raise ValueError("output belongs to another security")
        status = str(payload.get("status", payload.get("coverage_status", "")))
        safe_prepare_needs_info = (
            node.output_schema == "PaperPreparationReceipt"
            and request.normalized_intent is RequestIntent.PAPER_PREPARE
            and status == "NEEDS_INFO"
        )
        if (
            status in {"FAILED", "BLOCKED", "NEEDS_INFO", "DEGRADED", "INCOMPLETE"}
            and not safe_prepare_needs_info
        ):
            raise ValueError("output did not pass its domain-specific completion gate")
        DomainContractAudit(self).check(node, artifact_id, output, request)

    @classmethod
    def _check_output_time(
        cls, output: BaseModel, payload: dict[str, Any], cutoff: datetime | None,
        freshness_seconds: int | None,
    ) -> None:
        if cutoff is not None and isinstance(output, RecommendationResearchReceipt):
            # Receipt assembly may follow the decision. Check its real registration clocks
            # before applying the evidence cutoff to the source facts and all other fields.
            cls._check_time(payload)
            payload = output.model_dump(mode="json", exclude={
                "request_contract": {"created_at": True, "portfolio_assumptions": {"created_at"}},
                "source_manifest": {"__all__": {"created_at"}},
                "source_snapshot": {"sources": {"__all__": {"created_at"}}},
            })
        cls._check_time(payload, cutoff, freshness_seconds)

    @staticmethod
    def _payload_mappings(payload: dict[str, Any]) -> list[dict[str, Any]]:
        mappings: list[dict[str, Any]] = []
        stack: list[tuple[Any, int]] = [(payload, 0)]
        visited = 0
        while stack:
            value, depth = stack.pop()
            visited += 1
            if depth > 64 or len(value) > 100_000 or visited + len(stack) > 100_000:
                raise ValueError("artifact lineage exceeds the bounded inspection budget")
            if isinstance(value, dict):
                mappings.append(value)
                children = value.values()
            else:
                children = value
            # Scalar values are inspected by their parent. Only containers need traversal.
            stack.extend(
                (child, depth + 1) for child in children if isinstance(child, (dict, list, tuple))
            )
        return mappings

    def _verify_reference(self, artifact_id: str, digest: str) -> None:
        if not isinstance(artifact_id, str) or not isinstance(digest, str):
            raise ValueError("artifact lineage id/hash must be strings")
        record = self.read_state.artifact_record(artifact_id)
        if record is None or record["object_hash"] != digest:
            raise ValueError("artifact lineage does not match the canonical registry")
        self.objects.get_bytes(digest)

    def _verify_model_lineage(self, output: BaseModel) -> None:
        if isinstance(output, RecommendationResearchReceipt):
            self._verify_receipt_price_anchors(output)
            for valuation in output.valuations:
                self._verify_model_lineage(valuation)
            self._verify_linked_hashes(output.model_dump(mode="json", exclude={"valuations"}))
        elif isinstance(output, (ValuationPack, RecommendationValuationSnapshot)) and (
            output.pressure_anchors
        ):
            self._verify_valuation_lineage(output)
        else:
            self._verify_linked_hashes(output.model_dump(mode="json"))

    def _verify_receipt_price_anchors(self, receipt: RecommendationResearchReceipt) -> None:
        required = {
            tuple(anchor.anchor_id for anchor in valuation.pressure_anchors)
            for valuation in receipt.valuations if valuation.pressure_anchors
        }
        if not required:
            return
        for artifact_id, digest in receipt.input_artifact_hashes.items():
            record = self.read_state.artifact_record(artifact_id)
            if record is None or record["type"] != "ValuationPack":
                continue
            if record["object_hash"] != digest:
                raise ValueError("sealed valuation input differs from the registered object")
            pack = self.load(artifact_id, ValuationPack)
            if pack.pressure_anchors:
                self._replay_valuation_pressure(pack)
                required.discard(tuple(anchor.anchor_id for anchor in pack.pressure_anchors))
        if required:
            raise ValueError("projected price anchors differ from the sealed valuation inputs")

    def _replay_valuation_pressure(self, valuation: ValuationPack) -> None:
        quote = valuation.market_price_anchor
        if quote is None:
            raise ValueError("price pressure is missing its frozen market quote")
        fields = set(PricePressureInputs.model_fields)
        inputs = tuple(
            PricePressureInputs.model_validate(anchor.model_dump(include=fields))
            for anchor in valuation.pressure_anchors
        )
        if valuation.pressure_inputs and valuation.pressure_inputs != inputs:
            raise ValueError("price pressure inputs differ from their frozen anchors")
        for item, anchor in zip(inputs, valuation.pressure_anchors, strict=True):
            calculated = calculate_price_pressure(
                self.read_state, self.read_objects, item, quote, valuation.as_of,
            )
            if calculated != anchor:
                raise ValueError("price pressure differs from registered calculation inputs")

    def _verify_valuation_lineage(
        self, valuation: ValuationPack | RecommendationValuationSnapshot,
    ) -> None:
        # These two contracts bind IDs to hashes in the same order, including the quote.
        sources = dict(zip(
            valuation.source_artifact_ids, valuation.source_object_hashes, strict=True,
        ))
        if len(sources) != len(valuation.source_artifact_ids):
            raise ValueError("duplicate source identifier in valuation lineage")
        if isinstance(valuation, ValuationPack):
            self._replay_valuation_pressure(valuation)
        for anchor in valuation.pressure_anchors:
            if anchor.quote_source_object_hash not in sources.values() or (
                not anchor.source_bindings.items() <= sources.items()
            ):
                raise ValueError("price pressure inputs or quote differ from valuation lineage")
        for artifact_id, digest in sources.items():
            self._verify_reference(artifact_id, digest)
        self._verify_linked_hashes(valuation.model_dump(
            mode="json",
            exclude={"pressure_inputs", "pressure_anchors", "source_artifact_ids",
                     "source_object_hashes"},
        ))

    def _verify_linked_hashes(self, payload: dict[str, Any]) -> None:
        requirements: list[tuple[str, frozenset[str]]] = []
        digests: set[str] = set()
        for part in self._payload_mappings(payload):
            self._collect_lineage(part, requirements, digests)
        # Fetch the union once for this validation, not one SELECT per occurrence.
        # Re-read on every subsequent validation; mutable eligibility is checked separately.
        records = self.read_state.artifact_records(aid for aid, _ in requirements)
        for aid, allowed_hashes in requirements:
            record = records.get(aid)
            if record is None or record["object_hash"] not in allowed_hashes:
                raise ValueError("artifact lineage does not match the canonical registry")
        for digest in sorted(digests):
            self.objects.get_bytes(digest)

    @staticmethod
    def _collect_lineage(
        part: dict[str, Any], requirements: list[tuple[str, frozenset[str]]],
        digests: set[str],
    ) -> None:
        def bind(artifact_id: Any, digest: Any) -> None:
            if not isinstance(artifact_id, str) or not isinstance(digest, str):
                raise ValueError("artifact lineage id/hash must be strings")
            requirements.append((artifact_id, frozenset((digest,))))
            digests.add(digest)

        stems = {"source", "decision_pack", "committee_protocol", "trading_classification"}
        stems.update(
            key.removesuffix("_artifact_id")
            for key in part
            if key.endswith("_artifact_id")
            and key.removesuffix("_artifact_id") + "_object_hash" in part
        )
        for stem in stems:
            artifact_id = part.get(f"{stem}_artifact_id")
            digest = part.get(f"{stem}_object_hash")
            if artifact_id is None and digest is None:
                continue
            if not artifact_id or not digest:
                raise ValueError("artifact lineage id/hash binding is incomplete")
            bind(artifact_id, digest)
        ids = part.get("source_artifact_ids", [])
        hashes = part.get("source_object_hashes", [])
        if not isinstance(ids, (list, tuple)) or not isinstance(hashes, (list, tuple)):
            raise ValueError("source lineage collections must be explicit arrays")
        if any(not isinstance(value, str) or not value for value in (*ids, *hashes)):
            raise ValueError("source lineage collections contain invalid references")
        if len(ids) != len(set(ids)):
            raise ValueError("source lineage identifiers must not be duplicated")
        # Canonical models sort IDs and hashes independently; do not invent a pairing.
        allowed = frozenset(hashes)
        requirements.extend((aid, allowed) for aid in ids)
        digests.update(allowed)
        bindings = part.get("artifact_object_hashes", {})
        if not isinstance(bindings, dict):
            raise ValueError("artifact lineage hash bindings must be a mapping")
        for artifact_id, digest in bindings.items():
            bind(artifact_id, digest)

    @staticmethod
    def _same_identity(left: str, right: str) -> bool:
        def split(value: str) -> tuple[str | None, str] | None:
            if len(value) == 6 and value.isascii() and value.isdigit():
                return None, value
            if value.count(":") == 1 and "." not in value:
                market, code = value.split(":")
            elif value.count(".") == 1 and ":" not in value:
                code, market = value.split(".")
            else:
                return None
            if market not in {"XSHG", "XSHE", "BJSE"}:
                return None
            if len(code) != 6 or not code.isascii() or not code.isdigit():
                return None
            return market, code

        left_parts, right_parts = split(left), split(right)
        if left_parts is None or right_parts is None:
            return False
        left_market, left_code = left_parts
        right_market, right_code = right_parts
        return left_code == right_code and (
            left_market is None or right_market is None or left_market == right_market
        )

    @staticmethod
    def _check_time(
        payload: dict[str, Any],
        cutoff_or_freshness: datetime | int | None = None,
        freshness_seconds: int | None = None,
    ) -> None:
        """Validate immutable visibility and freshness without restoring legacy PIT gates.

        Current allocation research admits verified post-question evidence. Historical
        replay and execution validate the supplied clock. A modeled future event is
        distinct from an observation or publication.
        """

        cutoff: datetime | None = None
        if isinstance(cutoff_or_freshness, int):
            if freshness_seconds is not None:
                raise ValueError("freshness SLA was supplied twice")
            freshness_seconds = cutoff_or_freshness
        else:
            cutoff = cutoff_or_freshness
            if cutoff is not None and (
                cutoff.tzinfo is None or cutoff.utcoffset() is None
            ):
                raise ValueError("output visibility cutoff must be timezone-aware")
        reference_time = cutoff or utc_now()
        observed: datetime | None = None
        root_has_time = False
        fields = (
            "as_of",
            "data_as_of",
            "data_cutoff_at",
            "available_at",
            "available_to_system_at",
            "captured_at",
            "published_at",
            "observed_at",
            "created_at",
            "completed_at",
            "question_time",
        )
        for part in RegisteredOutputVerifier._payload_mappings(payload):
            for key in fields:
                raw = part.get(key)
                if raw is None:
                    continue
                timestamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                    raise ValueError("output has an ambiguous timestamp")
                if cutoff is None and timestamp > reference_time:
                    raise ValueError(
                        "output contains an observation later than the verification clock"
                    )
                if cutoff is not None and timestamp > cutoff:
                    raise ValueError(
                        "output contains data not available at its frozen analysis time"
                    )
                if part is payload:
                    root_has_time = True
                    if key in {"observed_at", "as_of", "data_as_of"}:
                        observed = timestamp
        if not root_has_time:
            raise ValueError("output lacks a verifiable current-data timestamp")
        if freshness_seconds is not None and (
            observed is None
            or freshness_seconds < 0
            or (reference_time - observed).total_seconds() > freshness_seconds
        ):
            raise ValueError("output is stale under the capability freshness policy")

    def authenticated_preflight(self, preflight: InvestorSessionPreflightReceipt) -> bool:
        stored = self.store.get_preflight_for_request(preflight.request_id)
        fields = {"receipt_id", "receipt_hash", "built_from_cache"}
        body = preflight.model_dump(exclude=fields)
        # Preserve the existing receipt producer's nested typed serialization.
        # Flattening nested AwareDatetime fields changes Z/+00:00 representations.
        body["context"] = preflight.context
        body["regime"] = preflight.regime
        return (
            stored is not None
            and stored.model_dump(exclude={"built_from_cache"})
            == preflight.model_dump(exclude={"built_from_cache"})
            and content_hash(body) == preflight.receipt_hash
        )

    def _verify_local(
        self,
        capability_id: str,
        artifact_ids: tuple[str, ...],
        request: InvestorRequestEnvelope,
        preflight: InvestorSessionPreflightReceipt,
    ) -> bool:
        if capability_id == "REQUEST_TIME":
            expected = (f"request-time:{request.question_time.isoformat()}",)
        elif capability_id == "ENTITY_IDENTITY":
            expected = tuple(f"entity:{item}" for item in request.entity_ids) or ("entity:none",)
        elif capability_id == "SESSION_PREFLIGHT":
            if not self.authenticated_preflight(preflight):
                raise ValueError("preflight is not the persisted request receipt")
            expected = (preflight.receipt_id,)
        elif capability_id == "MARKET_REGIME":
            if uses_current_research_evidence(request, capability_id):
                snapshot = self.store.valid_regime_by_id(artifact_ids[0], utc_now())
            else:
                snapshot = self.store.latest_valid_regime(preflight.as_of)
                if snapshot is not None and snapshot.snapshot_id != preflight.regime.snapshot_id:
                    snapshot = None
            if snapshot is None:
                raise ValueError("no valid persisted market regime for this request")
            expected = (snapshot.snapshot_id,)
        elif capability_id == "SUBJECT_REGISTRY":
            if not request.entity_ids:
                expected = ("subject-registry:no-entity",)
            else:
                # Primary-key reads are proportional to this request, not the
                # user's entire cross-session research history.
                instruments: set[str] = set()
                with self.store.connect() as connection:
                    for artifact_id in artifact_ids:
                        row = connection.execute(
                            "SELECT payload_json FROM research_subject_events WHERE event_id=?",
                            (artifact_id,),
                        ).fetchone()
                        if row is None:
                            raise ValueError("research subject event is unavailable")
                        event = ResearchSubjectEvent.model_validate_json(str(row[0]))
                        if (
                            event.event_id != artifact_id
                            or event.request_id != request.request_id
                        ):
                            raise ValueError("research subject receipt belongs to another request")
                        instruments.add(event.instrument_id)
                if instruments != set(request.entity_ids):
                    raise ValueError("research subject receipts do not cover the resolved entities")
                expected = artifact_ids
        elif capability_id == "RESPONSE_GATEWAY":
            # An obligation, not a claim that a not-yet-rendered answer passed.
            expected = ("gateway:required",)
        else:
            return False
        if artifact_ids != expected:
            raise ValueError("local capability output does not match its deterministic contract")
        return True

    def authenticated_coverage(self, request_id: str, receipt_id: str, receipt_hash: str) -> bool:
        with self.store.connect() as connection:
            row = connection.execute(
                "SELECT c.payload_json, p.payload_json FROM capability_coverage_receipts c "
                "JOIN capability_execution_plans p ON p.plan_id=c.plan_id WHERE c.receipt_id=?",
                (receipt_id,),
            ).fetchone()
        if row is None:
            return False
        receipt = CapabilityCoverageReceipt.model_validate_json(str(row[0]))
        plan = CapabilityExecutionPlan.model_validate_json(str(row[1]))
        if (
            receipt.request_id != request_id
            or plan.request_id != request_id
            or receipt.receipt_hash != receipt_hash
            or not receipt.outputs_verified
            or content_hash(receipt.model_dump(exclude={"receipt_id", "receipt_hash"}))
            != receipt_hash
            or content_hash(plan.model_dump(exclude={"plan_id", "plan_hash"})) != plan.plan_hash
        ):
            return False
        nodes = {node.capability_id: node for node in plan.nodes}
        records = {record.capability_id: record for record in receipt.records}
        if (
            len(nodes) != len(plan.nodes)
            or len(records) != len(receipt.records)
            or nodes.keys() != records.keys()
        ):
            return False
        required = {
            key for key, node in nodes.items() if node.requirement is CapabilityRequirement.REQUIRED
        }
        successful = {
            key
            for key, record in records.items()
            if record.status in {CapabilityRunStatus.COMPLETED, CapabilityRunStatus.REUSED}
        }
        if (
            not required
            or required - successful
            or not receipt.coverage_complete
            or receipt.required_capability_coverage != 1.0
            or receipt.prohibited_call_count != 0
            or receipt.unresolved_conflicts
        ):
            return False
        for key, node in nodes.items():
            record = records[key]
            if record.status in {CapabilityRunStatus.FAILED, CapabilityRunStatus.DEGRADED}:
                return False
            if node.requirement is CapabilityRequirement.PROHIBITED and record.status not in {
                CapabilityRunStatus.PROHIBITED,
                CapabilityRunStatus.SKIPPED,
            }:
                return False
            if key in successful and (
                not record.artifact_ids or any(not item.strip() for item in record.artifact_ids)
            ):
                return False
        for key in successful - _LOCAL_OUTPUTS:
            for artifact_id in records[key].artifact_ids:
                self.load(artifact_id, output_model(nodes[key].output_schema))
        return True
