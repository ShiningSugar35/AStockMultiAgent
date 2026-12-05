"""Absorb reviewed reasoning into the existing audited Skill registry.

Semantic judgments come from the review input. This service checks identities,
coverage and immutable content; it does not decide truth from keywords.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from astock.core.hashing import canonical_json_bytes, content_hash
from astock.core.object_lifecycle import guard_object_references
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.knowledge.completion_repository import KnowledgeCompletionRepository
from astock.knowledge.provider import RepositoryKnowledgeSkillProvider
from astock.knowledge.skill_audit import KnowledgeSkillAuditRepository, _register_artifact
from astock.schemas.direct_source_distillation import DirectSkillModule
from astock.schemas.knowledge_skill_audit import (
    AuditedKnowledgeSkillRegistryMember,
    AuditedKnowledgeSkillRegistryRelease,
    CuratedResearchSkill,
    KnowledgeSkillAuditRun,
    KnowledgeSkillAuditStatus,
    KnowledgeSkillOrigin,
)

_POLICY = {
    "schema_version": "knowledge-method-absorption-policy-v1",
    "admission": "READY_UNLESS_AUTHORITATIVE_FACTUAL_REFUTATION_OR_OBVIOUS_LOGICAL_ERROR",
    "application": "LLM_RESOLVES_CURRENT_CONTEXT_AND_APPLICABILITY",
    "authority_and_funding": "CURRENT_EVIDENCE_PER_ISSUE_JURISDICTION_AND_DATE",
    "storage": "SELF_CONTAINED_METHODS_WITH_SOURCE_LOCATORS_NO_RAW_DEPENDENCY",
    "quantification": "CALCULATE_WHEN_SUPPORTED_OTHERWISE_QUALITATIVE",
}
_MODULE = DirectSkillModule.FUNDAMENTAL_RESEARCH


def _json(value: object) -> str:
    return canonical_json_bytes(value).decode("utf-8")


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("method list fields must contain strings")
    return [item.strip() for item in value if item.strip()]


def _source_locators(payload: dict[str, Any]) -> list[str]:
    locators = _strings(payload.get("source_locators", []))
    for ref in payload.get("source_refs", []):
        if isinstance(ref, dict):
            locators.append(":".join(str(ref.get(key, "")) for key in (
                "source_id", "source_file_hash", "original_locator",
            )))
    locators.extend(str(item) for item in payload.get("source_snapshot_ids", []))
    return sorted(set(locators))


def _selection_row(skill: CuratedResearchSkill, object_hash: str) -> dict[str, object]:
    return {
        "member_ordinal": 0, "final_skill_id": skill.skill_id,
        "skill_object_hash": object_hash,
        "skill_artifact_id": f"knowledge-active-method:{skill.skill_id}",
        "admission_basis": "READY", "source_hashes_json": _json(skill.source_hashes),
        "status": "ACTIVE", "skill_name": skill.skill_name,
        "primary_module": skill.primary_module.value,
        "secondary_modules_json": _json([item.value for item in skill.secondary_modules]),
        "decision_question": skill.decision_question, "core_principle": skill.core_principle,
        "skill_json": _json(skill.model_dump(mode="json")), "skill_origin": "CURATED",
    }


class KnowledgeMethodAbsorptionService:
    """One writer for active methods; storage remains the audited registry."""

    def __init__(self, state: StateStore, objects: ObjectStore) -> None:
        self.state = state
        self.objects = objects.bind_state(state)
        self.repository = KnowledgeSkillAuditRepository(state)
        self.provider = RepositoryKnowledgeSkillProvider(
            KnowledgeCompletionRepository(state), objects,
        )

    def legacy_methods(self, run_id: str | None = None) -> list[CuratedResearchSkill]:
        resolved = run_id or self.provider.default_run_id()
        if resolved is None:
            return []
        status = self.provider.status(resolved)
        if status.status.value != "READY":
            raise ValueError(f"existing method registry is not readable: {status.reason_code}")
        methods = []
        for row in self.provider._eligible_rows(resolved, status):
            payload = json.loads(str(row["skill_json"]))
            if payload.get("activation") == "ACTIVE":
                methods.append(CuratedResearchSkill.model_validate(payload))
                continue
            source_hash = str(row["skill_object_hash"])
            if not self.objects.verify(source_hash):
                raise ValueError("existing method object is missing or corrupt")
            identity = {"legacy_method": str(row["final_skill_id"]), "object_hash": source_hash}
            methods.append(CuratedResearchSkill(
                schema_version="curated-research-skill-v2",
                skill_id=f"active-method:{content_hash(identity)}",
                skill_name=str(row["skill_name"]),
                primary_module=DirectSkillModule(str(row["primary_module"])),
                secondary_modules=sorted(
                    {DirectSkillModule(item) for item in payload.get("secondary_modules", [])},
                    key=lambda item: item.value,
                ),
                decision_question=str(row["decision_question"]),
                core_principle=str(row["core_principle"]),
                applicable_conditions=_strings(payload.get("applicable_conditions", [])),
                reasoning_steps=_strings(payload.get("reasoning_steps", [])),
                invalidation_conditions=_strings(payload.get("invalidation_conditions", [])),
                method_limits=_strings(
                    payload.get("method_limits", payload.get("failure_modes", []))
                ),
                source_locators=_source_locators(payload),
                source_hashes=sorted(
                    set(json.loads(str(row["source_hashes_json"]))) | {source_hash}
                ),
                external_evidence_ids=sorted(set(payload.get("external_evidence_ids", []))),
                activation="ACTIVE", shadow_or_prospective_only=False,
            ))
        return methods

    def _method(
        self, raw: dict[str, Any], *, review_hash: str, source_hashes: list[str],
    ) -> CuratedResearchSkill:
        key = str(raw["method_key"]).strip()
        if not key:
            raise ValueError("method_key must be nonempty")
        locators = _strings(raw.get("verification_sources", []))
        locators += _strings(raw.get("source_locators", []))
        identity = {key: value for key, value in raw.items() if key != "item_ids"}
        return CuratedResearchSkill(
            schema_version="curated-research-skill-v2",
            skill_id=f"active-method:{content_hash(identity)}",
            skill_name=str(raw["title"]),
            primary_module=DirectSkillModule(raw.get("primary_module", _MODULE.value)),
            secondary_modules=sorted(
                {DirectSkillModule(item) for item in raw.get("secondary_modules", [])},
                key=lambda item: item.value,
            ),
            decision_question=str(raw.get("decision_question") or raw["title"]),
            core_principle=str(raw["method_text"]),
            applicable_conditions=_strings(raw["applies_when"]),
            reasoning_steps=_strings(raw["reasoning_steps"]),
            invalidation_conditions=_strings(raw["falsifiers"]),
            method_limits=_strings(raw.get("limits", [])),
            source_locators=sorted(set(locators)),
            source_hashes=sorted(set(source_hashes or [review_hash])),
            activation="ACTIVE", shadow_or_prospective_only=False,
        )

    @staticmethod
    def _review_items(batch: dict[str, Any], method_keys: set[str]) -> dict[str, object]:
        reviews = batch.get("item_reviews", [])
        if not isinstance(reviews, list) or not reviews:
            raise ValueError("absorption requires reviewed source coverage")
        ids: set[str] = set()
        outcomes: Counter[str] = Counter()
        for item in reviews:
            key = str(item["item_id"])
            if key in ids:
                raise ValueError("duplicate reviewed source identity")
            ids.add(key)
            outcomes[KnowledgeMethodAbsorptionService._item_outcome(item, method_keys)] += 1
        expected = batch.get("expected_item_ids")
        if expected is not None and set(_strings(expected)) != ids:
            raise ValueError("review does not cover the supplied source universe")
        return {
            "reviewed_item_count": len(ids), "disposition_counts": dict(outcomes),
            "review_mapping_hash": content_hash(reviews),
        }

    @staticmethod
    def _item_outcome(item: dict[str, Any], method_keys: set[str]) -> str:
        selected = set(_strings(item.get("method_keys", [])))
        if selected - method_keys:
            raise ValueError("review points to an unknown method")
        exclusion = item.get("exclusion")
        if selected:
            if exclusion:
                raise ValueError("an accepted item cannot also be rejected")
            return "READY"
        if not isinstance(exclusion, dict) or not exclusion.get("reason"):
            raise ValueError("unmapped item requires a specific disposition")
        kind = exclusion.get("kind")
        if kind == "AUTHORITATIVE_FACTUAL_REFUTATION":
            if not exclusion.get("verification_sources"):
                raise ValueError("factual refutation requires authoritative source locators")
        elif kind not in {"OBVIOUS_LOGICAL_ERROR", "NO_PROPOSITION"}:
            raise ValueError("missing corroboration is not a rejection reason")
        return str(kind)

    def publish(
        self, review_file: Path, *, inherit_existing: bool = True,
    ) -> AuditedKnowledgeSkillRegistryRelease:
        batch = json.loads(review_file.read_text(encoding="utf-8"))
        if batch.get("review_completed") is not True or not str(batch.get("reviewer", "")).strip():
            raise ValueError("absorption requires a completed semantic review and its actual actor")
        review_hash = content_hash(batch)
        previous = self.repository.latest_release()
        if previous:
            old = json.loads(str(previous["release_json"]))
            if old.get("absorption_receipt", {}).get("review_input_hash") == review_hash:
                return AuditedKnowledgeSkillRegistryRelease.model_validate(old)
        raw_methods = batch.get("methods")
        if not isinstance(raw_methods, list) or not raw_methods:
            raise ValueError("absorption requires at least one self-contained method")
        keys = [str(raw["method_key"]) for raw in raw_methods]
        if len(keys) != len(set(keys)):
            raise ValueError("method keys must be unique")
        receipt = self._review_items(batch, set(keys))
        source_hashes = sorted({
            str(item["source_sha256"]) for item in batch["item_reviews"]
            if item.get("source_sha256")
        })
        new_methods = [
            self._method(raw, review_hash=review_hash, source_hashes=source_hashes)
            for raw in raw_methods
        ]
        legacy = self.legacy_methods() if inherit_existing else []
        by_id = {method.skill_id: method for method in [*legacy, *new_methods]}
        receipt.update({
            "review_input_hash": review_hash, "reviewer": str(batch["reviewer"]),
            "new_method_count": len(new_methods), "inherited_method_count": len(legacy),
        })
        return self._publish_models(list(by_id.values()), receipt, previous)

    def _publish_models(
        self, methods: list[CuratedResearchSkill], receipt: dict[str, object],
        previous: dict[str, Any] | None,
    ) -> AuditedKnowledgeSkillRegistryRelease:
        policy = self.objects.put_json(_POLICY)
        catalog = self.objects.put_json(sorted({
            locator for method in methods for locator in method.source_locators
        }))
        rows: list[dict[str, object]] = []
        members: list[AuditedKnowledgeSkillRegistryMember] = []
        for index, method in enumerate(sorted(methods, key=lambda value: value.skill_id), 1):
            ref = self.objects.put_json(method.model_dump(mode="json"))
            row = _selection_row(method, ref.sha256)
            row["member_ordinal"] = index
            rows.append(row)
            members.append(AuditedKnowledgeSkillRegistryMember(
                member_ordinal=index, effective_skill_id=method.skill_id,
                effective_skill_object_hash=ref.sha256,
                effective_skill_artifact_id=str(row["skill_artifact_id"]),
                skill_origin=KnowledgeSkillOrigin.CURATED, admission_basis="OWNER_REVIEW_READY",
                source_hashes=method.source_hashes,
            ))
        seed = {
            "policy_hash": policy.sha256, "receipt": receipt,
            "members": [
                (item.effective_skill_id, item.effective_skill_object_hash) for item in members
            ],
        }
        digest = content_hash(seed)
        source_run_id = str(previous["source_run_id"]) if previous else f"active-methods:{digest}"
        source_id = str(previous["release_id"]) if previous else f"review-input:{digest}"
        source_hash = str(previous["release_object_hash"]) if previous else policy.sha256
        run = KnowledgeSkillAuditRun(
            schema_version="knowledge-method-absorption-run-v1",
            audit_run_id=f"knowledge-absorption:{digest}", source_run_id=source_run_id,
            source_registry_release_id=source_id, source_registry_object_hash=source_hash,
            policy_hash=policy.sha256, evidence_catalog_hash=catalog.sha256,
            expected_skill_count=len(members), decision_count=len(members),
            status=KnowledgeSkillAuditStatus.PUBLISHED,
        )
        release_id = f"knowledge-audited-registry:{digest}"
        release = AuditedKnowledgeSkillRegistryRelease(
            schema_version="audited-knowledge-skill-registry-v2", self_contained=True,
            absorption_receipt=receipt, release_id=release_id, audit_run_id=run.audit_run_id,
            source_run_id=source_run_id, source_registry_release_id=source_id,
            source_registry_object_hash=source_hash, policy_hash=policy.sha256,
            evidence_catalog_hash=catalog.sha256, source_skill_count=len(members),
            decision_count=len(members), keep_count=len(members), keep_scoped_count=0,
            revise_count=0, retire_count=0, curated_count=0, active_skill_count=len(members),
            members=members, release_artifact_id=f"knowledge-audited-registry-release:{release_id}",
        )
        self._store(run, release, rows, policy.sha256, catalog.sha256)
        return release

    def _store(
        self, run: KnowledgeSkillAuditRun, release: AuditedKnowledgeSkillRegistryRelease,
        rows: list[dict[str, object]], policy_hash: str, catalog_hash: str,
    ) -> None:
        run_ref = self.objects.put_json(run.model_dump(mode="json"))
        release_ref = self.objects.put_json(release.model_dump(mode="json"))
        now = release.created_at.isoformat()
        with self.state.transaction() as connection:
            guard_object_references(
                connection, required_hashes=[
                    policy_hash, catalog_hash, run_ref.sha256, release_ref.sha256,
                    *[str(row["skill_object_hash"]) for row in rows],
                ],
            )
            for row in rows:
                _register_artifact(
                    connection, artifact_id=str(row["skill_artifact_id"]),
                    artifact_type="CuratedResearchSkill",
                    schema_version="curated-research-skill-v2",
                    object_hash=str(row["skill_object_hash"]), input_hashes=[],
                )
            for artifact_id, kind, version, object_hash, inputs in (
                (f"knowledge-method-policy:{policy_hash}",
                 "KnowledgeMethodPolicy", "v1", policy_hash, []),
                (f"knowledge-method-sources:{catalog_hash}",
                 "KnowledgeMethodSources", "v1", catalog_hash, []),
                (f"knowledge-absorption-run:{run.audit_run_id}", "KnowledgeSkillAuditRun",
                 run.schema_version, run_ref.sha256, [policy_hash, catalog_hash]),
                (release.release_artifact_id, "AuditedKnowledgeSkillRegistryRelease",
                 release.schema_version, release_ref.sha256,
                 [policy_hash, catalog_hash, run_ref.sha256,
                  *[str(row["skill_object_hash"]) for row in rows]]),
            ):
                _register_artifact(connection, artifact_id=artifact_id, artifact_type=kind,
                                   schema_version=version, object_hash=object_hash,
                                   input_hashes=inputs)
            connection.execute(
                "INSERT INTO knowledge_skill_audit_run("
                "audit_run_id,source_run_id,source_registry_release_id,source_registry_object_hash,"
                "policy_hash,evidence_catalog_hash,expected_skill_count,decision_count,status,"
                "run_artifact_id,run_object_hash,run_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run.audit_run_id, run.source_run_id, run.source_registry_release_id,
                 run.source_registry_object_hash, policy_hash, catalog_hash,
                 run.expected_skill_count,
                 run.decision_count, run.status.value,
                 f"knowledge-absorption-run:{run.audit_run_id}",
                 run_ref.sha256, _json(run.model_dump(mode="json")), now, now),
            )
            values = release.model_dump(mode="json")
            columns = (
                "release_id", "audit_run_id", "source_run_id", "source_registry_release_id",
                "source_registry_object_hash", "policy_hash", "evidence_catalog_hash",
                "source_skill_count", "decision_count", "keep_count", "keep_scoped_count",
                "revise_count", "retire_count", "curated_count", "active_skill_count",
                "release_artifact_id",
            )
            connection.execute(
                "INSERT INTO knowledge_skill_audited_registry_release("
                + ",".join(columns) + ",release_object_hash,release_json,created_at) VALUES("
                + ",".join("?" for _ in range(len(columns) + 3)) + ")",
                (*[values[column] for column in columns], release_ref.sha256, _json(values), now),
            )
            for row, member in zip(rows, release.members, strict=True):
                connection.execute(
                    "INSERT INTO knowledge_skill_audited_registry_member("
                    "release_id,member_ordinal,effective_skill_id,effective_skill_object_hash,"
                    "effective_skill_artifact_id,source_skill_id,decision_id,skill_origin,"
                    "admission_basis,source_hashes_json,selection_row_json) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (release.release_id, member.member_ordinal, member.effective_skill_id,
                     member.effective_skill_object_hash, member.effective_skill_artifact_id,
                     None, None, "CURATED", member.admission_basis,
                     _json(member.source_hashes), _json(row)),
                )
