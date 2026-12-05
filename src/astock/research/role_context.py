"""Read-only role projections and lossless input framing for the research team."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from astock.core.errors import StorageError
from astock.core.hashing import sha256_bytes
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.evidence.repository import EvidenceRepository
from astock.research.debate_evaluation import QualityPolicy
from astock.schemas.research_team import ResearchRoleOutput, ResearchTeamPlan, ResearchTeamTask

_ROLE_SKILLS = {
    "MACRO": "macro-policy-regime", "POLICY": "macro-policy-regime",
    "LIQUIDITY_RISK": "macro-policy-regime", "UNIVERSE": "candidate-scan",
    "BLIND_CANDIDATE": "candidate-scan", "INDUSTRY": "industry-value-chain",
    "FUNDAMENTAL": "company-deep-research", "FINANCIAL_INTEGRITY": "financial-integrity-audit",
    "CATALYST": "catalyst-event-research", "GOVERNANCE": "governance-management-quality",
    "MARKET_CONTEXT": "company-deep-research", "VALUATION": "company-deep-research",
    "MODEL_RISK": "model-risk-backtest-validation",
    "QUANT_FACTOR": "model-risk-backtest-validation",
    "BULL": "company-deep-research", "BEAR": "investment-red-team",
    "REVIEWER": "investment-red-team", "PORTFOLIO": "portfolio-manager",
}


class ReviewFinding(BaseModel):
    """A grounded assessment submitted to the existing dispute review."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["FACT", "CALCULATION", "INFERENCE", "FORECAST", "OPINION"]
    outcome: Literal["YES", "NO", "UNKNOWN", "NOT_APPLICABLE", "CONFLICTED"]
    reason: str = Field(min_length=1)
    source_hashes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def grounded(self) -> ReviewFinding:
        minimum = {"YES": 1, "NO": 1, "CONFLICTED": 2}.get(self.outcome, 0)
        if not self.reason.strip() or len(set(self.source_hashes)) < minimum:
            raise ValueError("supply a reason and the distinct sources required for this outcome")
        return self


class StructuredReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["role-review-v1"]
    findings: list[ReviewFinding] = Field(min_length=1)


# A bracketed citation such as [1] may open a sentence. A scalar followed by a
# comma or the end of the array marks an actual JSON submission.
_JSON_ARRAY_START = re.compile(
    r'\[\s*(?:[\[{"\]]|(?:true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*'
    r'(?:,|\]\s*(?:```\s*)?$|$))'
)


def _structured_review(response: str) -> bool:
    text = response.lstrip()
    if text.startswith("```"):
        fence, _, body = text.partition("\n")
        if re.match(r"```json\b", fence, re.IGNORECASE):
            return True
        if fence.strip() != "```":
            return False
        text = body.lstrip()
    # A list of numbered sources can introduce prose or a Markdown link.
    if re.match(r"\[\s*[0-9]+(?:\s*,\s*[0-9]+)*\s*\]\s*(?=[^\W\d_]|[\[(])", text):
        return False
    return text.startswith("{") or _JSON_ARRAY_START.match(text) is not None


def validate_review(response: str, source_hashes: set[str]) -> None:
    """Allow old free-text responses; validate explicitly typed responses in-place."""
    if not _structured_review(response):
        return
    review, _repairs = parse_role_submission(response, StructuredReview)
    for finding in review.findings:
        if not set(finding.source_hashes).issubset(source_hashes):
            raise ValueError("REVIEWER_SOURCE_OUTSIDE_FROZEN_INPUT")


REVIEW_ANCHORS = {
    "FACT": "Check the cited original excerpt and scope.",
    "CALCULATION": "Recompute with the cited inputs, units and period.",
    "INFERENCE": "Test the premises and counterevidence.",
    "FORECAST": "Identify the conditions, horizon and invalidation evidence.",
    "OPINION": "Label the judgment and distinguish its supporting premises.",
}


def parse_role_submission[ModelT: BaseModel](
    text: str, model: type[ModelT],
) -> tuple[ModelT, list[str]]:
    """Only remove a single outer Markdown JSON fence. Re-run the original validator."""
    try:
        return model.model_validate_json(text), []
    except ValidationError:
        lines = text.strip().splitlines(keepends=True)
        if (
            len(lines) < 3 or lines[0].strip() not in {"```json", "```"}
            or lines[-1].strip() != "```"
        ):
            raise
        return model.model_validate_json("".join(lines[1:-1])), ["OUTER_JSON_FENCE"]


class RoleFieldError(ValueError):
    def __init__(self, location: str, reason: str) -> None:
        super().__init__(reason)
        self.location = location


def role_method(
    root: Path, plan: ResearchTeamPlan, task: ResearchTeamTask, include_method: bool,
) -> dict[str, Any]:
    skill = _ROLE_SKILLS.get(task.role.value, "astock-research-orchestrator")
    path = Path(".agents/skills") / skill / "SKILL.md"
    member_name = task.output_contract.removesuffix("Set")
    if member_name == "CandidateUniverseProof":
        member_name = "ResearchSeedReport"
    descriptor = {
        "policy_version": plan.policy_version, "role": task.role.value,
        "primary_skill": path.as_posix(), "output_contract": task.output_contract,
        "member_model": None if member_name == "ApprovedPortfolioProposal" else member_name,
        "wrapper_model": ResearchRoleOutput.__name__,
        "permission": "Use only assigned dependencies; no publication or allocation authority.",
    }
    if not include_method:
        return descriptor
    from astock.investor_orchestration.output_validation import output_model

    method = (root / path).read_bytes()
    return {
        **descriptor, "method_sha256": sha256_bytes(method), "method": method.decode("utf-8"),
        "member_schema": (
            output_model(member_name).model_json_schema() if descriptor["member_model"] else None
        ),
        "role_output_schema": ResearchRoleOutput.model_json_schema(),
    }


def evidence_window(
    value: str, limit: int, offset: int | None = None, *, literal_query: str | None = None,
) -> dict[str, Any]:
    """Expose original character offsets; preview includes the last rows of long excerpts."""
    if offset is not None and not 0 <= offset <= len(value):
        raise ValueError("excerpt offset outside frozen text")
    match: dict[str, int | None] = {}
    if literal_query is not None:
        if not literal_query:
            raise ValueError("literal query must contain at least one character")
        start = value.find(literal_query, offset or 0)
        found = start >= 0
        end = start + len(literal_query)
        match = {
            "match_start": start if found else None,
            "match_end": end if found else None,
            "next_match_offset": start + 1 if found and end < len(value) else None,
        }
        if found:
            padding = max(0, limit - len(literal_query)) // 2
            offset = max(0, min(start - padding, len(value) - limit))
    if offset is not None:
        spans = [(offset, min(offset + limit, len(value)))]
    elif len(value) <= limit:
        spans = [(0, len(value))]
    else:
        head = (limit + 1) // 2
        spans = [(0, head), (len(value) - (limit - head), len(value))]
    return {
        **match,
        "segments": [{"start": a, "end": b, "excerpt": value[a:b]} for a, b in spans],
        "total_chars": len(value),
        "truncated": sum(b - a for a, b in spans) < len(value),
        "next_offset": spans[0][1] if spans[0][1] < len(value) else None,
    }


def project_evidence(
    state: StateStore, objects: ObjectStore, bindings: dict[str, list[frozenset[str]]],
    policy: QualityPolicy, *, page: int, evidence_id: str | None, offset: int | None,
    literal_query: str | None = None,
) -> dict[str, Any]:
    if page < 0 or page and page * policy.context_page_size >= len(bindings):
        raise ValueError("evidence page outside this task")
    if evidence_id is not None and evidence_id not in bindings:
        raise ValueError("evidence outside this task's frozen dependencies")
    if literal_query is not None and evidence_id is None:
        raise ValueError("literal query requires a bound evidence ID")
    if offset is not None and evidence_id is None:
        raise ValueError("excerpt offset requires a bound evidence ID")
    start = page * policy.context_page_size
    selected = (
        [evidence_id] if evidence_id is not None
        else sorted(bindings)[start:start + policy.context_page_size]
    )
    repository = EvidenceRepository(state)
    items = []
    for key in selected:
        evidence = repository.get_evidence(key)
        if evidence is None:
            items.append({"evidence_id": key, "status": "EVIDENCE_UNAVAILABLE"})
            continue
        digest = evidence.excerpt_object_sha256
        if digest != evidence.excerpt_sha256 or not any(digest in group for group in bindings[key]):
            items.append({"evidence_id": key, "status": "EXCERPT_IDENTITY_MISMATCH"})
            continue
        try:
            value = objects.get_bytes(digest).decode("utf-8")
        except (StorageError, UnicodeDecodeError):
            items.append({
                "evidence_id": key, "object_hash": digest, "status": "EXCERPT_UNAVAILABLE",
            })
            continue
        items.append({
            "status": "AVAILABLE", "evidence_id": key, "document_id": evidence.document_id,
            "snapshot_id": evidence.snapshot_id, "object_hash": digest,
            "fact_status": evidence.fact_status.value, "entities": evidence.entity_ids,
            "rights_status": evidence.rights_status, "grade": evidence.evidence_grade.value,
            "locator": evidence.locator.model_dump(mode="json"),
            **evidence_window(
                value, policy.context_excerpt_chars, offset, literal_query=literal_query,
            ),
        })
    return {
        "total_evidence": len(bindings), "returned": len(items),
        "available_on_page": sum(item["status"] == "AVAILABLE" for item in items),
        "next_page": (
            page + 1 if evidence_id is None and start + len(items) < len(bindings) else None
        ),
        "items": items, "expand_command": "research-team-task-context",
    }

