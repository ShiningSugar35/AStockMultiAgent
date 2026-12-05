"""Knowledge-side implementation of the narrow research KnowledgeSkillProvider port."""

from __future__ import annotations

import json
import re
from time import perf_counter
from typing import Any

from astock.core.hashing import canonical_json_bytes, sha256_bytes
from astock.core.object_store import ObjectStore
from astock.knowledge.completion_repository import KnowledgeCompletionRepository
from astock.knowledge.semantic_admission_repository import SemanticAdmissionRepository
from astock.knowledge.visual_skill_repository import VisualSkillRepository
from astock.schemas.direct_source_distillation import DirectSkillModule
from astock.schemas.knowledge_completion import (
    KnowledgeAdmissionBasis,
    KnowledgeProviderMode,
    KnowledgeProviderReadiness,
    KnowledgeProviderStatus,
    KnowledgeSkillInventoryMember,
    KnowledgeSkillInventorySnapshot,
    KnowledgeSkillQuery,
    KnowledgeSkillSelection,
    KnowledgeSkillSummary,
)
from astock.schemas.knowledge_skill_audit import CuratedResearchSkill, KnowledgeSkillOrigin

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_QUERY_CHUNK_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}")


def _terms(text: str) -> set[str]:
    return {item.casefold() for item in _TOKEN_RE.findall(text) if item.strip()}


def _cjk_ngrams(text: str) -> set[str]:
    result: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        for size in (2, 3, 4):
            if len(run) < size:
                continue
            result.update(run[index : index + size] for index in range(len(run) - size + 1))
    return result


def _search_score(query_text: str, searchable: str) -> int:
    """Deterministic lexical score that gives phrases priority over single CJK characters."""

    query_folded = " ".join(query_text.casefold().split())
    searchable_folded = " ".join(searchable.casefold().split())
    score = len(_terms(query_text) & _terms(searchable))
    query_chunks = {item.casefold() for item in _QUERY_CHUNK_RE.findall(query_text) if item.strip()}
    for chunk in query_chunks:
        if chunk in searchable_folded:
            score += 80 + min(len(chunk), 20)
    score += 8 * len(_cjk_ngrams(query_text) & _cjk_ngrams(searchable))
    if query_folded and query_folded in searchable_folded:
        score += 500
    return score


def _estimated_tokens(byte_count: int) -> int:
    return (byte_count + 3) // 4


class RepositoryKnowledgeSkillProvider:
    """Bounded admitted-Skill retrieval over one immutable registry release."""

    def __init__(
        self,
        repository: KnowledgeCompletionRepository,
        objects: ObjectStore,
    ) -> None:
        self.repository = repository
        self.visual_repository = VisualSkillRepository(repository.state)
        self.semantic_admission_repository = SemanticAdmissionRepository(repository.state)
        self.objects = objects
        self._cache: dict[str, KnowledgeSkillSelection] = {}
        self.call_count = 0

    def default_run_id(self) -> str | None:
        """Return the latest published immutable registry base run."""

        from astock.knowledge.skill_audit import KnowledgeSkillAuditRepository

        release = KnowledgeSkillAuditRepository(self.repository.state).latest_release()
        if release and json.loads(str(release["release_json"])).get("self_contained") is True:
            return str(release["source_run_id"])
        return self.repository.latest_published_run_id()

    def status(self, run_id: str, *, prefer_audited: bool = True) -> KnowledgeProviderStatus:
        if prefer_audited:
            active = self._compacted_audited_status(run_id, self_contained_only=True)
            if active is not None:
                return active
        completion = self.repository.completion_status(run_id)
        total = int(completion["total_skill_count"])
        ready = int(completion["ready_skill_count"])
        pending = int(completion["pending_review_count"])
        approved = int(completion["approved_count"])
        rejected = int(completion["rejected_count"])
        release = self.repository.registry_release(run_id)

        if str(completion["source_run_stage"]) != "FINALIZED":
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="DIRECT_RUN_NOT_FINALIZED",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        if pending > 0:
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="DIRECT_REVIEW_PENDING",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        if prefer_audited:
            compacted = self._compacted_audited_status(run_id)
            if compacted is not None:
                return self._semantic_admission_status(compacted)
        if release is None:
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_RELEASE_MISSING",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        eligible = int(release["admitted_skill_count"])
        if eligible != ready + approved:
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_COUNT_DRIFT",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        release_artifact_id = str(release["release_artifact_id"])
        release_object_hash = str(release["release_object_hash"])
        if not self.objects.verify(release_object_hash):
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_OBJECT_MISSING",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        if self.repository.artifact_object_hash(release_artifact_id) != release_object_hash:
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_ARTIFACT_DRIFT",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        members = self.repository.registry_members(str(release["release_id"]))
        if len(members) != eligible:
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_MEMBER_COUNT_DRIFT",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        if any(not self.objects.verify(str(member["skill_object_hash"])) for member in members):
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_MEMBER_OBJECT_MISSING",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        if any(
            self.repository.artifact_object_hash(str(member["skill_artifact_id"]))
            != str(member["skill_object_hash"])
            for member in members
        ):
            return KnowledgeProviderStatus(
                run_id=run_id,
                status=KnowledgeProviderReadiness.NEEDS_INFO,
                mode=KnowledgeProviderMode.BLOCKED,
                reason_code="REGISTRY_MEMBER_ARTIFACT_DRIFT",
                total_skill_count=total,
                ready_skill_count=ready,
                pending_review_count=pending,
                approved_count=approved,
                rejected_count=rejected,
                eligible_skill_count=0,
            )
        baseline = KnowledgeProviderStatus(
            run_id=run_id,
            status=KnowledgeProviderReadiness.READY,
            mode=KnowledgeProviderMode.REGISTRY_RELEASE,
            reason_code="REGISTRY_READY",
            total_skill_count=total,
            ready_skill_count=ready,
            pending_review_count=pending,
            approved_count=approved,
            rejected_count=rejected,
            eligible_skill_count=eligible,
            registry_release_id=str(release["release_id"]),
            registry_artifact_id=str(release["release_artifact_id"]),
            registry_object_hash=str(release["release_object_hash"]),
        )
        composite = self._composite_status(baseline, release)
        if not prefer_audited or composite.reason_code != "COMPOSITE_REGISTRY_READY":
            return composite
        return self._audited_status(composite)

    def _audited_status(self, composite: KnowledgeProviderStatus) -> KnowledgeProviderStatus:
        from astock.knowledge.skill_audit import KnowledgeSkillAuditRepository

        audit_repository = KnowledgeSkillAuditRepository(self.repository.state)
        release = audit_repository.latest_release(composite.run_id)
        if release is None:
            return composite
        if str(release["source_registry_release_id"]) != str(composite.registry_release_id) or str(
            release["source_registry_object_hash"]
        ) != str(composite.registry_object_hash):
            return self._blocked_composite_status(composite, "AUDITED_REGISTRY_SOURCE_DRIFT")
        release_hash = str(release["release_object_hash"])
        artifact_id = str(release["release_artifact_id"])
        if not self.objects.verify(release_hash):
            return self._blocked_composite_status(composite, "AUDITED_REGISTRY_OBJECT_MISSING")
        if self.repository.artifact_object_hash(artifact_id) != release_hash:
            return self._blocked_composite_status(composite, "AUDITED_REGISTRY_ARTIFACT_DRIFT")
        members = audit_repository.release_members(str(release["release_id"]))
        if len(members) != int(release["active_skill_count"]):
            return self._blocked_composite_status(composite, "AUDITED_REGISTRY_MEMBER_COUNT_DRIFT")
        for member in members:
            object_hash = str(member["effective_skill_object_hash"])
            if not self.objects.verify(object_hash):
                return self._blocked_composite_status(
                    composite, "AUDITED_REGISTRY_MEMBER_OBJECT_MISSING"
                )
            if (
                self.repository.artifact_object_hash(str(member["effective_skill_artifact_id"]))
                != object_hash
            ):
                return self._blocked_composite_status(
                    composite, "AUDITED_REGISTRY_MEMBER_ARTIFACT_DRIFT"
                )
            try:
                selection_row = json.loads(str(member["selection_row_json"]))
            except json.JSONDecodeError:
                return self._blocked_composite_status(
                    composite, "AUDITED_REGISTRY_SELECTION_ROW_INVALID"
                )
            if (
                not isinstance(selection_row, dict)
                or str(selection_row.get("skill_object_hash")) != object_hash
            ):
                return self._blocked_composite_status(
                    composite, "AUDITED_REGISTRY_SELECTION_ROW_DRIFT"
                )
        return KnowledgeProviderStatus(
            run_id=composite.run_id,
            status=KnowledgeProviderReadiness.READY,
            mode=KnowledgeProviderMode.REGISTRY_RELEASE,
            reason_code="AUDITED_REGISTRY_READY",
            total_skill_count=composite.total_skill_count + int(release["curated_count"]),
            ready_skill_count=composite.ready_skill_count,
            pending_review_count=0,
            approved_count=composite.approved_count,
            rejected_count=composite.rejected_count,
            eligible_skill_count=int(release["active_skill_count"]),
            registry_release_id=str(release["release_id"]),
            registry_artifact_id=artifact_id,
            registry_object_hash=release_hash,
        )

    def _compacted_audited_status(
        self, run_id: str, *, self_contained_only: bool = False,
    ) -> KnowledgeProviderStatus | None:
        """Use the audited active registry directly after explicit retired-Skill compaction."""
        from astock.knowledge.skill_audit import KnowledgeSkillAuditRepository

        audit_repository = KnowledgeSkillAuditRepository(self.repository.state)
        release = audit_repository.latest_release(run_id)
        if release is None:
            return None
        self_contained = json.loads(str(release["release_json"])).get("self_contained") is True
        if self_contained_only and not self_contained:
            return None
        if not self_contained and audit_repository.retired_tombstone_count() == 0:
            return None
        active_count = int(release["active_skill_count"])
        members = audit_repository.release_members(str(release["release_id"]))
        bindings = audit_repository.release_artifact_bindings(str(release["release_id"]))
        issue = self._audited_registry_issue(release, members, bindings, self_contained)
        return KnowledgeProviderStatus(
            run_id=run_id,
            status=(
                KnowledgeProviderReadiness.NEEDS_INFO if issue else KnowledgeProviderReadiness.READY
            ),
            mode=KnowledgeProviderMode.BLOCKED if issue else KnowledgeProviderMode.REGISTRY_RELEASE,
            reason_code=issue or "AUDITED_REGISTRY_READY",
            total_skill_count=active_count, ready_skill_count=0 if issue else active_count,
            pending_review_count=0, approved_count=0, rejected_count=0,
            eligible_skill_count=0 if issue else active_count,
            registry_release_id=None if issue else str(release["release_id"]),
            registry_artifact_id=None if issue else str(release["release_artifact_id"]),
            registry_object_hash=None if issue else str(release["release_object_hash"]),
        )

    def _audited_registry_issue(
        self, release: dict[str, Any], members: list[dict[str, Any]],
        bindings: dict[str, str | None], self_contained: bool,
    ) -> str | None:
        release_hash = str(release["release_object_hash"])
        if not self.objects.verify(release_hash):
            return "AUDITED_REGISTRY_OBJECT_MISSING"
        artifact_hash = self.repository.artifact_object_hash(str(release["release_artifact_id"]))
        if artifact_hash != release_hash:
            return "AUDITED_REGISTRY_ARTIFACT_DRIFT"
        if len(members) != int(release["active_skill_count"]):
            return "AUDITED_REGISTRY_MEMBER_COUNT_DRIFT"
        if self_contained:
            issue = self._self_contained_release_issue(release, members)
            if issue:
                return issue
        for member in members:
            object_hash = str(member["effective_skill_object_hash"])
            if not self.objects.verify(object_hash):
                return "AUDITED_REGISTRY_MEMBER_OBJECT_MISSING"
            if bindings.get(str(member["effective_skill_artifact_id"])) != object_hash:
                return "AUDITED_REGISTRY_MEMBER_ARTIFACT_DRIFT"
        return None

    @staticmethod
    def _self_contained_release_issue(
        release: dict[str, Any], members: list[dict[str, Any]],
    ) -> str | None:
        stored_json = str(release["release_json"])
        if sha256_bytes(stored_json.encode("utf-8")) != str(release["release_object_hash"]):
            return "AUDITED_REGISTRY_JSON_HASH_DRIFT"
        sealed = json.loads(stored_json)
        identity_keys = (
            "member_ordinal", "effective_skill_id", "effective_skill_object_hash",
            "effective_skill_artifact_id",
        )
        expected = [
            tuple(member.get(key) for key in identity_keys) for member in sealed["members"]
        ]
        actual = [tuple(member.get(key) for key in identity_keys) for member in members]
        if expected != actual:
            return "AUDITED_REGISTRY_MEMBERSHIP_DRIFT"
        selection_keys = (
            "member_ordinal", "final_skill_id", "skill_object_hash", "skill_artifact_id",
        )
        for member, identity in zip(members, actual, strict=True):
            try:
                row = json.loads(str(member["selection_row_json"]))
                selected = tuple(row[key] for key in selection_keys)
                payload_hash = sha256_bytes(str(row["skill_json"]).encode("utf-8"))
            except (KeyError, TypeError, json.JSONDecodeError):
                return "AUDITED_REGISTRY_SELECTION_INVALID"
            if selected != identity or payload_hash != member["effective_skill_object_hash"]:
                return "AUDITED_REGISTRY_SELECTION_DRIFT"
        return None

    def _semantic_admission_status(
        self,
        audited: KnowledgeProviderStatus,
    ) -> KnowledgeProviderStatus:
        """Layer one reviewed semantic release over the compacted audited registry."""

        release = self.semantic_admission_repository.latest_release(audited.run_id)
        if release is None:
            return audited
        if audited.reason_code != "AUDITED_REGISTRY_READY":
            return self._blocked_composite_status(
                audited,
                "SEMANTIC_ADMISSION_PARENT_NOT_AUDITED",
            )
        if (
            str(release["parent_audited_release_id"])
            != str(audited.registry_release_id)
            or str(release["parent_audited_object_hash"])
            != str(audited.registry_object_hash)
            or int(release["parent_active_skill_count"])
            != audited.eligible_skill_count
        ):
            return self._blocked_composite_status(
                audited,
                "SEMANTIC_ADMISSION_PARENT_DRIFT",
            )
        release_hash = str(release["release_object_hash"])
        artifact_id = str(release["release_artifact_id"])
        if not self.objects.verify(release_hash):
            return self._blocked_composite_status(
                audited,
                "SEMANTIC_ADMISSION_RELEASE_OBJECT_MISSING",
            )
        if self.repository.artifact_object_hash(artifact_id) != release_hash:
            return self._blocked_composite_status(
                audited,
                "SEMANTIC_ADMISSION_RELEASE_ARTIFACT_DRIFT",
            )
        members = self.semantic_admission_repository.members(str(release["release_id"]))
        approved = int(release["approved_skill_count"])
        rejected = int(release["rejected_skill_count"])
        active = int(release["active_skill_count"])
        if (
            len(members) != approved
            or active != audited.eligible_skill_count + approved
        ):
            return self._blocked_composite_status(
                audited,
                "SEMANTIC_ADMISSION_RELEASE_COUNT_DRIFT",
            )
        for member in members:
            skill_hash = str(member["skill_object_hash"])
            if not self.objects.verify(skill_hash):
                return self._blocked_composite_status(
                    audited,
                    "SEMANTIC_ADMISSION_MEMBER_OBJECT_MISSING",
                )
            if (
                self.repository.artifact_object_hash(str(member["skill_artifact_id"]))
                != skill_hash
            ):
                return self._blocked_composite_status(
                    audited,
                    "SEMANTIC_ADMISSION_MEMBER_ARTIFACT_DRIFT",
                )
            try:
                source_hashes = json.loads(str(member["source_hashes_json"]))
            except json.JSONDecodeError:
                return self._blocked_composite_status(
                    audited,
                    "SEMANTIC_ADMISSION_SOURCE_HASHES_INVALID",
                )
            if (
                not isinstance(source_hashes, list)
                or not source_hashes
                or not all(
                    isinstance(value, str) and self.objects.verify(value)
                    for value in source_hashes
                )
            ):
                return self._blocked_composite_status(
                    audited,
                    "SEMANTIC_ADMISSION_SOURCE_OBJECT_MISSING",
                )
        return KnowledgeProviderStatus(
            run_id=audited.run_id,
            status=KnowledgeProviderReadiness.READY,
            mode=KnowledgeProviderMode.REGISTRY_RELEASE,
            reason_code="AUDITED_SEMANTIC_REGISTRY_READY",
            total_skill_count=audited.total_skill_count + approved + rejected,
            ready_skill_count=audited.ready_skill_count,
            pending_review_count=0,
            approved_count=audited.approved_count + approved,
            rejected_count=audited.rejected_count + rejected,
            eligible_skill_count=active,
            registry_release_id=str(release["release_id"]),
            registry_artifact_id=artifact_id,
            registry_object_hash=release_hash,
        )

    def _composite_status(
        self,
        baseline: KnowledgeProviderStatus,
        base_release: dict[str, object],
    ) -> KnowledgeProviderStatus:
        overlay = self.visual_repository.latest_release(baseline.run_id)
        if overlay is None:
            return baseline
        if (
            str(overlay["base_registry_release_id"]) != str(base_release["release_id"])
            or str(overlay["base_registry_object_hash"]) != str(base_release["release_object_hash"])
            or int(overlay["base_admitted_skill_count"]) != baseline.eligible_skill_count
        ):
            return self._blocked_composite_status(baseline, "COMPOSITE_BASE_REGISTRY_DRIFT")
        release_hash = str(overlay["release_object_hash"])
        artifact_id = str(overlay["release_artifact_id"])
        if not self.objects.verify(release_hash):
            return self._blocked_composite_status(baseline, "COMPOSITE_REGISTRY_OBJECT_MISSING")
        if self.repository.artifact_object_hash(artifact_id) != release_hash:
            return self._blocked_composite_status(baseline, "COMPOSITE_REGISTRY_ARTIFACT_DRIFT")
        members = self.visual_repository.release_members(str(overlay["release_id"]))
        overlay_admitted = int(overlay["overlay_admitted_skill_count"])
        if len(members) != overlay_admitted:
            return self._blocked_composite_status(baseline, "COMPOSITE_REGISTRY_MEMBER_COUNT_DRIFT")
        for member in members:
            skill_hash = str(member["skill_object_hash"])
            if not self.objects.verify(skill_hash):
                return self._blocked_composite_status(
                    baseline,
                    "COMPOSITE_REGISTRY_MEMBER_OBJECT_MISSING",
                )
            if self.repository.artifact_object_hash(str(member["skill_artifact_id"])) != skill_hash:
                return self._blocked_composite_status(
                    baseline,
                    "COMPOSITE_REGISTRY_MEMBER_ARTIFACT_DRIFT",
                )
            try:
                source_hashes = json.loads(str(member["source_hashes_json"]))
            except json.JSONDecodeError:
                return self._blocked_composite_status(
                    baseline,
                    "COMPOSITE_REGISTRY_SOURCE_HASHES_INVALID",
                )
            if not isinstance(source_hashes, list) or not all(
                isinstance(item, str) and self.objects.verify(item) for item in source_hashes
            ):
                return self._blocked_composite_status(
                    baseline,
                    "COMPOSITE_REGISTRY_SOURCE_OBJECT_MISSING",
                )
        composite = int(overlay["composite_admitted_skill_count"])
        if composite != baseline.eligible_skill_count + overlay_admitted:
            return self._blocked_composite_status(baseline, "COMPOSITE_REGISTRY_COUNT_DRIFT")
        return KnowledgeProviderStatus(
            run_id=baseline.run_id,
            status=KnowledgeProviderReadiness.READY,
            mode=KnowledgeProviderMode.REGISTRY_RELEASE,
            reason_code="COMPOSITE_REGISTRY_READY",
            total_skill_count=baseline.total_skill_count + int(overlay["overlay_candidate_count"]),
            ready_skill_count=baseline.ready_skill_count,
            pending_review_count=0,
            approved_count=baseline.approved_count + int(overlay["overlay_approved_count"]),
            rejected_count=baseline.rejected_count + int(overlay["overlay_rejected_count"]),
            eligible_skill_count=composite,
            registry_release_id=str(overlay["release_id"]),
            registry_artifact_id=artifact_id,
            registry_object_hash=release_hash,
        )

    @staticmethod
    def _blocked_composite_status(
        baseline: KnowledgeProviderStatus,
        reason_code: str,
    ) -> KnowledgeProviderStatus:
        return KnowledgeProviderStatus(
            run_id=baseline.run_id,
            status=KnowledgeProviderReadiness.NEEDS_INFO,
            mode=KnowledgeProviderMode.BLOCKED,
            reason_code=reason_code,
            total_skill_count=baseline.total_skill_count,
            ready_skill_count=baseline.ready_skill_count,
            pending_review_count=0,
            approved_count=baseline.approved_count,
            rejected_count=baseline.rejected_count,
            eligible_skill_count=0,
        )

    def _blocked_selection(
        self,
        *,
        query: KnowledgeSkillQuery,
        provider_status: KnowledgeProviderStatus,
        cache_key: str,
        reason_code: str,
        started: float,
    ) -> KnowledgeSkillSelection:
        blocked_status = KnowledgeProviderStatus(
            run_id=provider_status.run_id,
            status=KnowledgeProviderReadiness.NEEDS_INFO,
            mode=KnowledgeProviderMode.BLOCKED,
            reason_code=reason_code,
            total_skill_count=provider_status.total_skill_count,
            ready_skill_count=provider_status.ready_skill_count,
            pending_review_count=provider_status.pending_review_count,
            approved_count=provider_status.approved_count,
            rejected_count=provider_status.rejected_count,
            eligible_skill_count=0,
        )
        result_hash = sha256_bytes(
            canonical_json_bytes(
                {
                    "cache_key": cache_key,
                    "reason_code": reason_code,
                    "skills": [],
                }
            )
        )
        selection = KnowledgeSkillSelection(
            query=query,
            provider_status=blocked_status,
            skills=[],
            candidate_count=0,
            selected_count=0,
            latency_ms=max(0, int((perf_counter() - started) * 1000)),
            context_bytes=0,
            estimated_tokens=0,
            cache_key=cache_key,
            cache_hit=False,
            result_hash=result_hash,
            reason_code=reason_code,
        )
        self._cache[cache_key] = selection
        return selection

    def source_composite_rows(
        self,
        run_id: str,
        provider_status: KnowledgeProviderStatus,
    ) -> list[dict[str, object]]:
        rows = [dict(row) for row in self.repository.eligible_skill_rows(run_id)]
        for row in rows:
            row["skill_origin"] = "DIRECT"
        overlay = self.visual_repository.latest_release(run_id)
        if (
            overlay is not None
            and provider_status.registry_release_id == str(overlay["release_id"])
            and provider_status.reason_code == "COMPOSITE_REGISTRY_READY"
        ):
            overlay_rows = [
                dict(row)
                for row in self.visual_repository.overlay_skill_rows(str(overlay["release_id"]))
            ]
            for row in overlay_rows:
                row["skill_origin"] = "VISUAL_OVERLAY"
            rows.extend(overlay_rows)
        return rows

    def _eligible_rows(
        self,
        run_id: str,
        provider_status: KnowledgeProviderStatus,
    ) -> list[dict[str, object]]:
        if provider_status.reason_code == "AUDITED_SEMANTIC_REGISTRY_READY":
            from astock.knowledge.skill_audit import KnowledgeSkillAuditRepository

            semantic_release = self.semantic_admission_repository.release(
                str(provider_status.registry_release_id)
            )
            if semantic_release is None:
                return []
            audit_repository = KnowledgeSkillAuditRepository(self.repository.state)
            parent_rows = audit_repository.selection_rows(
                str(semantic_release["parent_audited_release_id"])
            )
            overlay_rows = self.semantic_admission_repository.overlay_skill_rows(
                str(semantic_release["release_id"])
            )
            for row in overlay_rows:
                row["skill_origin"] = "SEMANTIC_OVERLAY"
            return [*parent_rows, *overlay_rows]
        if provider_status.reason_code == "AUDITED_REGISTRY_READY":
            from astock.knowledge.skill_audit import KnowledgeSkillAuditRepository

            audit_repository = KnowledgeSkillAuditRepository(self.repository.state)
            release = audit_repository.release(str(provider_status.registry_release_id))
            if release is None:
                return []
            return audit_repository.selection_rows(str(provider_status.registry_release_id))
        return self.source_composite_rows(run_id, provider_status)

    @staticmethod
    def _inventory_snapshot(
        *,
        run_id: str,
        provider_status: KnowledgeProviderStatus,
        members: list[KnowledgeSkillInventoryMember],
    ) -> KnowledgeSkillInventorySnapshot:
        result_hash = sha256_bytes(
            canonical_json_bytes(
                {
                    "run_id": run_id,
                    "registry_object_hash": provider_status.registry_object_hash,
                    "reason_code": provider_status.reason_code,
                    "members": [item.model_dump(mode="json") for item in members],
                }
            )
        )
        return KnowledgeSkillInventorySnapshot(
            run_id=run_id,
            provider_status=provider_status,
            members=members,
            member_count=len(members),
            result_hash=result_hash,
        )

    def inventory(self, run_id: str) -> KnowledgeSkillInventorySnapshot:
        """Return the complete effective registry as read-only typed metadata."""

        provider_status = self.status(run_id)
        if provider_status.status is not KnowledgeProviderReadiness.READY:
            return self._inventory_snapshot(
                run_id=run_id,
                provider_status=provider_status,
                members=[],
            )

        members: list[KnowledgeSkillInventoryMember] = []
        for raw_row in self._eligible_rows(run_id, provider_status):
            row = dict(raw_row)
            skill_hash = str(row["skill_object_hash"])
            skill_json = str(row["skill_json"])
            if sha256_bytes(skill_json.encode("utf-8")) != skill_hash:
                return self._inventory_snapshot(
                    run_id=run_id,
                    provider_status=self._blocked_composite_status(
                        provider_status,
                        "REGISTRY_SKILL_JSON_HASH_DRIFT",
                    ),
                    members=[],
                )
            try:
                secondary_values = json.loads(str(row["secondary_modules_json"]))
                source_hash_values = json.loads(str(row["source_hashes_json"]))
                if not isinstance(secondary_values, list) or not all(
                    isinstance(item, str) for item in secondary_values
                ):
                    raise ValueError("invalid secondary modules")
                if not isinstance(source_hash_values, list) or not all(
                    isinstance(item, str) for item in source_hash_values
                ):
                    raise ValueError("invalid source hashes")
                member_ordinal = row.get("member_ordinal", 0)
                if not isinstance(member_ordinal, int) or isinstance(member_ordinal, bool):
                    raise ValueError("invalid member ordinal")
                member = KnowledgeSkillInventoryMember(
                    member_ordinal=member_ordinal,
                    final_skill_id=str(row["final_skill_id"]),
                    skill_name=str(row["skill_name"]),
                    primary_module=DirectSkillModule(str(row["primary_module"])),
                    secondary_modules=[
                        DirectSkillModule(str(item)) for item in secondary_values
                    ],
                    decision_question=str(row["decision_question"]),
                    core_principle=str(row["core_principle"]),
                    source_hashes=sorted(set(source_hash_values)),
                    artifact_id=str(row["skill_artifact_id"]),
                    object_hash=skill_hash,
                    admission_basis=KnowledgeAdmissionBasis(str(row["admission_basis"])),
                    skill_origin=str(row.get("skill_origin", "DIRECT")),
                    status=str(row["status"]),
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                return self._inventory_snapshot(
                    run_id=run_id,
                    provider_status=self._blocked_composite_status(
                        provider_status,
                        "REGISTRY_SKILL_METADATA_INVALID",
                    ),
                    members=[],
                )
            members.append(member)

        members.sort(key=lambda item: item.final_skill_id)
        if len(members) != provider_status.eligible_skill_count:
            return self._inventory_snapshot(
                run_id=run_id,
                provider_status=self._blocked_composite_status(
                    provider_status,
                    "REGISTRY_INVENTORY_COUNT_DRIFT",
                ),
                members=[],
            )
        return self._inventory_snapshot(
            run_id=run_id,
            provider_status=provider_status,
            members=members,
        )

    def select(self, run_id: str, query: KnowledgeSkillQuery) -> KnowledgeSkillSelection:
        started = perf_counter()
        self.call_count += 1
        provider_status = self.status(run_id)
        release_hash = provider_status.registry_object_hash or "0" * 64
        cache_key = sha256_bytes(
            canonical_json_bytes(
                {
                    "run_id": run_id,
                    "registry_object_hash": release_hash,
                    "query": query.model_dump(mode="json"),
                }
            )
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            elapsed_ms = int((perf_counter() - started) * 1000)
            return cached.model_copy(update={"cache_hit": True, "latency_ms": elapsed_ms})
        if provider_status.status is not KnowledgeProviderReadiness.READY:
            return self._blocked_selection(
                query=query,
                provider_status=provider_status,
                cache_key=cache_key,
                reason_code=provider_status.reason_code,
                started=started,
            )

        requested_modules = set(query.modules)
        query_terms = _terms(query.query)
        scored: list[tuple[int, str, dict[str, object]]] = []
        for raw_row in self._eligible_rows(run_id, provider_status):
            row = dict(raw_row)
            skill_hash = str(row["skill_object_hash"])
            skill_json = str(row["skill_json"])
            if sha256_bytes(skill_json.encode("utf-8")) != skill_hash:
                return self._blocked_selection(
                    query=query,
                    provider_status=provider_status,
                    cache_key=cache_key,
                    reason_code="REGISTRY_SKILL_JSON_HASH_DRIFT",
                    started=started,
                )
            try:
                skill_payload = json.loads(skill_json)
                secondary_values = json.loads(str(row["secondary_modules_json"]))
                source_hash_values = json.loads(str(row["source_hashes_json"]))
            except (json.JSONDecodeError, TypeError):
                return self._blocked_selection(
                    query=query,
                    provider_status=provider_status,
                    cache_key=cache_key,
                    reason_code="REGISTRY_SKILL_JSON_INVALID",
                    started=started,
                )
            if (
                not isinstance(skill_payload, dict)
                or not isinstance(secondary_values, list)
                or not isinstance(source_hash_values, list)
                or not all(isinstance(item, str) for item in source_hash_values)
            ):
                return self._blocked_selection(
                    query=query,
                    provider_status=provider_status,
                    cache_key=cache_key,
                    reason_code="REGISTRY_SKILL_JSON_INVALID",
                    started=started,
                )
            member_source_hashes = sorted(set(source_hash_values))
            origin = str(row.get("skill_origin", "DIRECT"))
            if origin in {
                KnowledgeSkillOrigin.REVISED.value,
                KnowledgeSkillOrigin.CURATED.value,
            }:
                curated_payload = dict(skill_payload)
                legacy_broker_execution = curated_payload.pop(
                    "broker_execution_allowed",
                    None,
                )
                if legacy_broker_execution not in {None, False}:
                    return self._blocked_selection(
                        query=query,
                        provider_status=provider_status,
                        cache_key=cache_key,
                        reason_code="AUDITED_SKILL_SCHEMA_INVALID",
                        started=started,
                    )
                try:
                    curated = CuratedResearchSkill.model_validate(curated_payload)
                except ValueError:
                    return self._blocked_selection(
                        query=query,
                        provider_status=provider_status,
                        cache_key=cache_key,
                        reason_code="AUDITED_SKILL_SCHEMA_INVALID",
                        started=started,
                    )
                binding_valid = (
                    str(row["admission_basis"]) == KnowledgeAdmissionBasis.READY.value
                    and str(row["status"]) == (
                        "ACTIVE" if curated.activation == "ACTIVE" else "READY_FOR_SHADOW"
                    )
                    and curated.skill_id == str(row["final_skill_id"])
                    and curated.skill_name == str(row["skill_name"])
                    and curated.primary_module.value == str(row["primary_module"])
                    and [item.value for item in curated.secondary_modules] == secondary_values
                    and curated.decision_question == str(row["decision_question"])
                    and curated.core_principle == str(row["core_principle"])
                    and curated.formal_committee_weight_allowed is False
                    and curated.source_hashes == member_source_hashes
                )
            else:
                if origin == "VISUAL_OVERLAY":
                    raw_payload_sources = skill_payload.get("source_hashes", [])
                    payload_source_hashes = (
                        sorted(set(raw_payload_sources))
                        if isinstance(raw_payload_sources, list)
                        and all(isinstance(item, str) for item in raw_payload_sources)
                        else []
                    )
                    payload_status_valid = (
                        skill_payload.get("status") == "READY_FOR_SHADOW"
                    )
                    binding_valid = (
                        str(row["admission_basis"]) == KnowledgeAdmissionBasis.APPROVED.value
                        and str(row["status"]) == "READY_FOR_SHADOW"
                        and skill_payload.get("community_source_only") is True
                        and skill_payload.get("factual_use_requires_stronger_source") is True
                        and skill_payload.get("standalone_visual_distillation") is False
                        and skill_payload.get("merge_policy") == "MERGE_WITH_BOTH"
                    )
                elif origin == "SEMANTIC_OVERLAY":
                    raw_payload_sources = skill_payload.get("source_hashes", [])
                    payload_source_hashes = (
                        sorted(set(raw_payload_sources))
                        if isinstance(raw_payload_sources, list)
                        and all(isinstance(item, str) for item in raw_payload_sources)
                        else []
                    )
                    payload_status_valid = True
                    binding_valid = (
                        str(row["admission_basis"]) == KnowledgeAdmissionBasis.APPROVED.value
                        and str(row["status"]) == "READY_FOR_SHADOW"
                        and skill_payload.get("community_source_only") is True
                        and skill_payload.get("factual_use_requires_stronger_source") is True
                        and skill_payload.get("paper_ledger_write_allowed") is False
                    )
                else:
                    payload_source_hashes = sorted(
                        {
                            str(item.get("source_object_hash"))
                            for item in skill_payload.get("source_refs", [])
                            if isinstance(item, dict) and item.get("source_object_hash")
                        }
                    )
                    expected_status = (
                        "READY_FOR_SHADOW"
                        if str(row["admission_basis"]) == KnowledgeAdmissionBasis.READY.value
                        else "NEEDS_USER_REVIEW"
                    )
                    payload_status_valid = (
                        skill_payload.get("status") == str(row["status"])
                    )
                    binding_valid = str(row["status"]) == expected_status
                binding_valid = binding_valid and payload_status_valid and not (
                    skill_payload.get("final_skill_id") != str(row["final_skill_id"])
                    or skill_payload.get("skill_name") != str(row["skill_name"])
                    or skill_payload.get("primary_module") != str(row["primary_module"])
                    or skill_payload.get("secondary_modules") != secondary_values
                    or skill_payload.get("decision_question") != str(row["decision_question"])
                    or skill_payload.get("core_principle") != str(row["core_principle"])
                    or skill_payload.get("formal_committee_weight_allowed") is not False
                    or payload_source_hashes != member_source_hashes
                )
            if not binding_valid:
                return self._blocked_selection(
                    query=query,
                    provider_status=provider_status,
                    cache_key=cache_key,
                    reason_code="REGISTRY_SKILL_BINDING_DRIFT",
                    started=started,
                )
            try:
                primary = DirectSkillModule(str(row["primary_module"]))
                secondary = {DirectSkillModule(str(item)) for item in secondary_values}
            except (TypeError, ValueError):
                return self._blocked_selection(
                    query=query,
                    provider_status=provider_status,
                    cache_key=cache_key,
                    reason_code="REGISTRY_SKILL_MODULE_INVALID",
                    started=started,
                )
            if requested_modules and not ({primary, *secondary} & requested_modules):
                continue
            searchable = " ".join(
                (
                    str(row["skill_name"]),
                    str(row["decision_question"]),
                    str(row["core_principle"]),
                )
            )
            score = _search_score(query.query, searchable)
            # Conditions are retrieval cues. Keep their polarity in the returned summary,
            # and cap their contribution so repeating one cue cannot boost a method.
            limits = skill_payload.get("method_limits", skill_payload.get("failure_modes", []))
            for conditions in (
                skill_payload.get("applicable_conditions", []),
                skill_payload.get("invalidation_conditions", []),
                limits,
            ):
                if not isinstance(conditions, list):
                    continue
                for condition in conditions[:8]:
                    if isinstance(condition, str):
                        score = max(score, _search_score(query.query, condition[:256]) // 2)
            if query_terms and score == 0:
                continue
            scored.append((score, str(row["final_skill_id"]), row))
        scored.sort(key=lambda item: (-item[0], item[1]))
        candidate_count = len(scored)

        selected: list[KnowledgeSkillSummary] = []
        context_bytes = 0
        byte_limited = token_limited = False
        for _, _, row in scored:
            if len(selected) >= query.top_k:
                break
            source_hashes = sorted(set(json.loads(str(row["source_hashes_json"]))))
            payload = json.loads(str(row["skill_json"]))
            summary = KnowledgeSkillSummary(
                final_skill_id=str(row["final_skill_id"]),
                skill_name=str(row["skill_name"]),
                primary_module=DirectSkillModule(str(row["primary_module"])),
                decision_question=str(row["decision_question"]),
                summary=str(row["core_principle"]),
                applicable_conditions=list(payload.get("applicable_conditions", [])),
                reasoning_steps=list(payload.get("reasoning_steps", [])),
                invalidation_conditions=list(payload.get("invalidation_conditions", [])),
                method_limits=list(payload.get("method_limits", payload.get("failure_modes", []))),
                source_locators=list(payload.get("source_locators", [])),
                activation=str(payload.get("activation", "LEGACY_SHADOW")),
                source_hashes=source_hashes,
                artifact_id=str(row["skill_artifact_id"]),
                object_hash=str(row["skill_object_hash"]),
                admission_basis=KnowledgeAdmissionBasis(str(row["admission_basis"])),
            )
            encoded = canonical_json_bytes(summary.model_dump(mode="json"))
            new_bytes = context_bytes + len(encoded)
            exceeds_bytes = new_bytes > query.max_context_bytes
            exceeds_tokens = _estimated_tokens(new_bytes) > query.max_estimated_tokens
            if exceeds_bytes or exceeds_tokens:
                byte_limited |= exceeds_bytes
                token_limited |= exceeds_tokens
                continue
            selected.append(summary)
            context_bytes = new_bytes

        reason_code = "SELECTION_READY" if selected else "NO_MATCHING_ADMITTED_SKILL"
        if (byte_limited or token_limited) and len(selected) < query.top_k:
            if selected:
                reason_code = "SELECTION_PARTIAL_BUDGET"
            elif byte_limited and token_limited:
                reason_code = "CONTEXT_BYTE_AND_ESTIMATED_TOKEN_BUDGET_EXHAUSTED"
            elif byte_limited:
                reason_code = "CONTEXT_BYTE_BUDGET_EXHAUSTED"
            else:
                reason_code = "ESTIMATED_TOKEN_BUDGET_EXHAUSTED"
        result_seed = {
            "cache_key": cache_key,
            "candidate_count": candidate_count,
            "skills": [item.model_dump(mode="json") for item in selected],
            "context_bytes": context_bytes,
            "estimated_tokens": _estimated_tokens(context_bytes),
            "reason_code": reason_code,
        }
        selection = KnowledgeSkillSelection(
            query=query,
            provider_status=provider_status,
            skills=selected,
            candidate_count=candidate_count,
            selected_count=len(selected),
            latency_ms=max(0, int((perf_counter() - started) * 1000)),
            context_bytes=context_bytes,
            estimated_tokens=_estimated_tokens(context_bytes),
            cache_key=cache_key,
            cache_hit=False,
            result_hash=sha256_bytes(canonical_json_bytes(result_seed)),
            reason_code=reason_code,
        )
        self._cache[cache_key] = selection
        return selection


__all__ = ["RepositoryKnowledgeSkillProvider"]
