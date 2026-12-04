from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from astock.core.artifact_reading import ArtifactReadError
from astock.core.errors import StorageError
from astock.investor_orchestration.models import (
    CapabilityCoverageReceipt,
    InvestorAnswer,
    InvestorAnswerDraft,
    InvestorRequestEnvelope,
    InvestorSessionPreflightReceipt,
)
from astock.investor_orchestration.output_validation import RegisteredOutputVerifier
from astock.investor_orchestration.store import InvestorOrchestrationStore
from astock.investor_orchestration.utils import content_hash, utc_now
from astock.research.capital_privacy import CapitalDisclosureError, capital_disclosure_findings
from astock.research.presentation import audit_public_answer, normalize_public_text
from astock.research.public_polish import polish_public_text

_LOG = logging.getLogger(__name__)




def _localized_investor_draft(
    draft: InvestorAnswerDraft, *, request_text: str = "",
) -> InvestorAnswerDraft:
    """Apply the shared public editor only after source-bound decision verification."""

    empty = "当前暂无可展示的投资结论。"

    def clean(value: str | None) -> str | None:
        if value is None:
            return None
        return normalize_public_text(
            polish_public_text(value, request_text=request_text).text
        )

    def clean_many(values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            value for item in values
            if (value := clean(item)) and value != empty
        )

    return draft.model_copy(
        update={
            "conclusion": clean(draft.conclusion) or empty,
            "reasons": clean_many(draft.reasons),
            "risks": clean_many(draft.risks),
            "actions": clean_many(draft.actions),
            "change_conditions": clean_many(draft.change_conditions),
            "actual_holding_section": clean(draft.actual_holding_section),
            "paper_holding_section": clean(draft.paper_holding_section),
        }
    )


def _visible_statements(
    draft: InvestorAnswerDraft, preflight: InvestorSessionPreflightReceipt,
) -> tuple[str, ...]:
    return tuple(value for value in (
        draft.conclusion, *draft.reasons, *draft.risks, *draft.actions,
        *draft.change_conditions,
        draft.actual_holding_section if preflight.context.actual.positions else None,
        draft.paper_holding_section if preflight.context.paper.positions else None,
    ) if value)


def _reviewed_public_draft(
    draft: InvestorAnswerDraft, preflight: InvestorSessionPreflightReceipt, request_text: str,
    *, verified_draft: InvestorAnswerDraft | None = None,
) -> InvestorAnswerDraft | None:
    source = _visible_statements(draft, preflight)
    source_text = "\n".join(source)
    locked = bool(draft.internal_metadata.get("reviewed_claims_hash"))
    try:
        edited = _localized_investor_draft(draft, request_text=request_text)
    except TimeoutError:
        edited = draft
    output = _visible_statements(edited, preflight)
    audit = audit_public_answer(
        "\n".join(output), source_text=source_text, request_text=request_text,
    )
    # A certified portfolio may not lose an issuer, condition or rebuttal to editing.
    if audit.safe_to_send and (not locked or output == source):
        return edited
    reference = _visible_statements(verified_draft, preflight) if verified_draft else ()
    reference_audit = audit_public_answer(
        source_text, source_text="\n".join(reference) if reference else None,
        source_statements=reference or source, request_text=request_text,
    )
    return draft if reference_audit.safe_to_send else None


class InvestorDecisionAssembler:
    """Read a frozen answer bound to the exact verified decision inputs.

    This adapter deliberately has no free-text-to-admitted-answer write API. A
    domain's validated research exporter must register its immutable draft with
    the preflight and coverage hashes as inputs before public presentation.
    """

    def __init__(self, verifier: RegisteredOutputVerifier) -> None:
        self.verifier = verifier

    def assemble(
        self,
        artifact_id: str,
        preflight: InvestorSessionPreflightReceipt,
        coverage: CapabilityCoverageReceipt,
    ) -> InvestorAnswerDraft:
        draft, _ = self._assemble_with_request(artifact_id, preflight, coverage)
        return draft

    def _assemble_with_request(
        self,
        artifact_id: str,
        preflight: InvestorSessionPreflightReceipt,
        coverage: CapabilityCoverageReceipt,
    ) -> tuple[InvestorAnswerDraft, str]:
        record = self.verifier.state.artifact_record(artifact_id)
        if record is None:
            raise ValueError("answer is not registered")
        inputs = record["input_hashes"]
        if not {preflight.receipt_hash, coverage.receipt_hash}.issubset(set(inputs)):
            raise ValueError("answer is not bound to the verified decision inputs")
        loaded = self.verifier.load(artifact_id, InvestorAnswerDraft)
        draft = InvestorAnswerDraft.model_validate(loaded.model_dump())
        if draft.request_id != preflight.request_id:
            raise ValueError("answer belongs to another request")
        from astock.investor_orchestration.answer_projection import VerifiedAnswerProjector

        projector = VerifiedAnswerProjector(self.verifier)
        verified_inputs = projector.inputs(preflight, coverage)
        if not set(verified_inputs.input_hashes).issubset(set(inputs)):
            raise ValueError("answer does not bind every verified source object")
        derived = projector._derive(verified_inputs)
        if derived != draft:
            raise ValueError("registered answer differs from its verified domain projection")
        return derived, verified_inputs.request.raw_text


class InvestorAnswerGateway:
    """Fail closed across the entire public response, not just its headline."""

    def __init__(self, store: InvestorOrchestrationStore | None = None) -> None:
        self.verifier = RegisteredOutputVerifier(store) if store is not None else None

    def publish_registered(
        self, *, draft_artifact_id: str, coverage_receipt_id: str
    ) -> InvestorAnswer:
        """Publish a completed frozen request without rerunning research or trades."""
        if self.verifier is None:
            raise ValueError("public output requires the canonical stores")
        with self.verifier.store.connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM capability_coverage_receipts WHERE receipt_id=?",
                (coverage_receipt_id,),
            ).fetchone()
        if row is None:
            raise ValueError("coverage receipt is unavailable")
        coverage = CapabilityCoverageReceipt.model_validate_json(str(row[0]))
        preflight = self.verifier.store.get_preflight_for_request(coverage.request_id)
        if preflight is None:
            raise ValueError("request preflight is unavailable")
        draft = InvestorDecisionAssembler(self.verifier).assemble(
            draft_artifact_id, preflight, coverage
        )
        return self.render(
            draft,
            preflight=preflight,
            coverage=coverage,
            draft_artifact_id=draft_artifact_id,
        )

    def publish_verified(
        self, *, coverage_receipt_id: str, diagnostics: dict[str, Any] | None = None
    ) -> InvestorAnswer:
        """Derive the public answer from source artifacts; no free-form draft input."""
        from astock.investor_orchestration.answer_projection import VerifiedAnswerProjector
        from astock.research.resource_meter import research_span

        if diagnostics is not None:
            diagnostics.clear()
        if self.verifier is None:
            raise ValueError("public output requires the canonical stores")
        with self.verifier.store.connect() as connection:
            row = connection.execute(
                "SELECT payload_json FROM capability_coverage_receipts WHERE receipt_id=?",
                (coverage_receipt_id,),
            ).fetchone()
        if row is None:
            raise ValueError("coverage receipt is unavailable")
        coverage = CapabilityCoverageReceipt.model_validate_json(str(row[0]))
        preflight = self.verifier.store.get_preflight_for_request(coverage.request_id)
        if preflight is None:
            raise ValueError("request preflight is unavailable")
        self._aware_not_future(preflight.as_of, utc_now())
        try:
            projector = VerifiedAnswerProjector(self.verifier)
            request_artifact_id = (
                f"InvestorRequestEnvelope:{content_hash(coverage.request_id)}"
            )
            request = self.verifier.load(request_artifact_id, InvestorRequestEnvelope)
            if (
                request.request_id != coverage.request_id
                or coverage.request_fingerprint != content_hash(request)
                or request.normalized_intent != preflight.normalized_intent
            ):
                raise ValueError("publication request binding differs")
            from astock.investor_orchestration.recommendation_fulfillment import (
                RecommendationFulfillmentService,
            )

            with research_span("publication.fulfillment", stage="PRESENTATION"):
                fulfillment = RecommendationFulfillmentService(
                    self.verifier.state, self.verifier.objects
                ).assess(request, coverage)
            if fulfillment is not None and not fulfillment.satisfied:
                if diagnostics is not None:
                    diagnostics.update(
                        {
                            "code": "RECOMMENDATION_TARGET_NOT_SATISFIED",
                            "state": fulfillment.state.value,
                            "next_action": fulfillment.next_action,
                        }
                    )
                return InvestorAnswer(
                    request_id=coverage.request_id,
                    conclusion="当前研究尚未形成足够数量的可建仓标的，本次不作为最终荐股结果。",
                    reasons=("现有观察对象不会被用来凑足可建仓数量，研究仍需继续扩展并核验候选。",),
                    risks=("在正式研究与入场条件完成前，不应把观察名单当作当前买入组合。",),
                    actions=("继续完成当前请求的候选扩展、深度研究与组合核验。",),
                    change_conditions=("达到本次荐股数量目标并通过全部研究与发布核验后再形成最终组合。",),
                    evidence_as_of=preflight.as_of,
                    degraded=True,
                    degradation_reason="荐股数量目标尚未满足。",
                )
            with research_span("publication.freeze", stage="PRESENTATION"):
                artifact_id, draft = projector.freeze(preflight, coverage)
        except (ValueError, OSError, StorageError) as exc:
            diagnostic = (
                exc.diagnostic() if isinstance(exc, ArtifactReadError)
                else {"code": (
                    "PRIVACY_REVIEW_FAILED" if isinstance(exc, CapitalDisclosureError)
                    else "CANONICAL_STORAGE_FAILURE" if isinstance(exc, (OSError, StorageError))
                    else "SCHEMA_VALIDATION_FAILED" if isinstance(exc, ValidationError)
                    else "DOMAIN_VALIDATION_FAILED"
                )}
            )
            if diagnostics is not None:
                diagnostics.update(diagnostic)
            _LOG.warning("verified answer projection rejected: %s", diagnostic["code"])
            fallback = InvestorAnswerDraft(
                request_id=coverage.request_id,
                conclusion="关键资料尚未核实完整。",
                reasons=(),
                risks=(),
                actions=(),
                change_conditions=(),
                evidence_as_of=preflight.as_of,
            )
            return self._safe_answer(
                fallback,
                preflight,
                privacy_blocked=isinstance(exc, CapitalDisclosureError),
                research_fault=isinstance(
                    exc, (ArtifactReadError, ValidationError, OSError, StorageError)
                ),
            )
        with research_span("publication.render", stage="PRESENTATION"):
            return self.render(
                draft,
                preflight=preflight,
                coverage=coverage,
                draft_artifact_id=artifact_id,
            )

    @staticmethod
    def _aware_not_future(value: datetime, now: datetime) -> None:
        if value.tzinfo is None or value.utcoffset() is None or value > now:
            raise ValueError("public evidence time is ambiguous or in the future")

    def render(
        self,
        draft: InvestorAnswerDraft,
        *,
        preflight: InvestorSessionPreflightReceipt,
        coverage: CapabilityCoverageReceipt,
        draft_artifact_id: str | None = None,
    ) -> InvestorAnswer:
        # Frozen Pydantic objects can still be copied with unvalidated updates.
        draft = InvestorAnswerDraft.model_validate(draft.model_dump())
        preflight = InvestorSessionPreflightReceipt.model_validate(preflight.model_dump())
        coverage = CapabilityCoverageReceipt.model_validate(coverage.model_dump())
        if draft.request_id != preflight.request_id or draft.request_id != coverage.request_id:
            raise ValueError("draft, preflight and coverage request ids do not match")
        now = utc_now()
        self._aware_not_future(draft.evidence_as_of, now)
        self._aware_not_future(preflight.as_of, now)
        if coverage.prohibited_call_count:
            raise ValueError("prohibited capability call reached public gateway")

        verified = (
            preflight.freshness == "FRESH"
            and coverage.coverage_complete
            and coverage.outputs_verified
            and not coverage.unresolved_conflicts
            and coverage.preflight_receipt_id == preflight.receipt_id
        )
        if (
            content_hash(coverage.model_dump(exclude={"receipt_id", "receipt_hash"}))
            != coverage.receipt_hash
        ):
            verified = False
        request_text = ""
        frozen = None
        if verified and draft_artifact_id is not None and self.verifier is not None:
            try:
                assembler = InvestorDecisionAssembler(self.verifier)
                frozen, request_text = assembler._assemble_with_request(
                    draft_artifact_id, preflight, coverage
                )
                verified = frozen == draft
            except (ValueError, OSError, StorageError):
                verified = False
        else:
            verified = False
        # A verified projection derives its clock from the bound request and source receipt.
        if draft.evidence_as_of > preflight.as_of and not verified:
            raise ValueError("answer evidence is later than the frozen decision time")
        if not verified:
            return self._safe_answer(draft, preflight)

        public_draft = _reviewed_public_draft(draft, preflight, request_text, verified_draft=frozen)
        if public_draft is None:
            return self._safe_answer(draft, preflight, request_text=request_text)
        actual_section = (
            public_draft.actual_holding_section if preflight.context.actual.positions else None
        )
        paper_section = (
            public_draft.paper_holding_section if preflight.context.paper.positions else None
        )
        return InvestorAnswer(
            request_id=public_draft.request_id,
            conclusion=public_draft.conclusion,
            reasons=public_draft.reasons,
            risks=public_draft.risks,
            actions=public_draft.actions,
            change_conditions=public_draft.change_conditions,
            actual_holding_section=actual_section,
            paper_holding_section=paper_section,
            evidence_as_of=draft.evidence_as_of,
        )

    @staticmethod
    def _safe_answer(
        draft: InvestorAnswerDraft,
        preflight: InvestorSessionPreflightReceipt,
        *,
        privacy_blocked: bool = False,
        research_fault: bool = False,
        request_text: str | None = None,
    ) -> InvestorAnswer:
        visible = "\n".join(
            (
                draft.conclusion, *draft.reasons, *draft.risks, *draft.actions,
                *draft.change_conditions, draft.actual_holding_section or "",
                draft.paper_holding_section or "",
            )
        )
        if privacy_blocked or capital_disclosure_findings(
            visible, request_text=request_text
        ):
            return InvestorAnswer(
                request_id=draft.request_id,
                conclusion="为保护账户隐私，本次暂不展示涉及账户信息的投资建议。",
                reasons=("对外展示采用仓位、收益和风险比例，不公开账户金额或持仓数量。",),
                risks=("尚未通过核验的投资结论不能作为买卖依据。",),
                actions=(),
                change_conditions=("完成隐私处理与必要核验后再展示投资建议。",),
                evidence_as_of=min(draft.evidence_as_of, preflight.as_of),
                degraded=True,
                degradation_reason="账户信息需要隐藏后再展示。",
            )
        if research_fault:
            return InvestorAnswer(
                request_id=draft.request_id,
                conclusion="本次研究结果未能完成读取与核验，暂不能作为当前买卖依据。",
                reasons=("这是研究结果的处理故障，不能据此判断市场缺乏投资机会。",),
                risks=("未经重新核验的历史结论不代表当前的投资判断。",),
                actions=("恢复核验后，继续完成本次研究。",),
                change_conditions=("本次研究的结果通过必要核验后，再形成正式判断。",),
                evidence_as_of=min(draft.evidence_as_of, preflight.as_of),
                degraded=True,
                degradation_reason="研究结果处理未完成。",
            )
        # Never retain unchecked directions, numbers, dates or credentials from
        # any draft field in the fallback. Diagnostics stay out of the public model.
        return InvestorAnswer(
            request_id=draft.request_id,
            conclusion="现有材料尚不足以支持可靠的买卖或仓位判断，暂不形成正式结论。",
            reasons=("需要先核实会影响结论的关键事实及其来源。",),
            risks=("资料不完整时，具体价格和调整建议可能误导决策。",),
            actions=("核实关键事实后重新评估。",),
            change_conditions=("取得可核验的新证据，并完成相应研究。",),
            evidence_as_of=min(draft.evidence_as_of, preflight.as_of),
            degraded=True,
            degradation_reason="关键资料尚未核实完整。",
        )
