"""Retire absorbed knowledge inputs using existing SQLite closure and lifecycle GC.

Only method/source retirement is decided here. Physical deletion is delegated to
StorageLifecycleService, and current research/financial/ledger references survive.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from astock.core.hashing import content_hash, sha256_bytes
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.knowledge.absorption import KnowledgeMethodAbsorptionService
from astock.knowledge.cold_archive import KnowledgeColdArchiveService
from astock.knowledge.skill_audit import (
    _register_artifact,
    historical_method_registries,
)
from astock.operations import StorageLifecycleService
from astock.settings import ProjectPaths

# Knowledge pipeline storage domains; financial originals and research/ledger rows stay external.
_RAW_PREFIXES = ("knowledge_", "zhihu_", "book_", "private_")
_EXTRA_TABLES = {
    "author_distillation_report", "author_draft_generation_report",
    "distillation_review_queue", "collection_scope", "collection_gap",
    "collection_gap_state_event", "collection_gap_temporal_meta",
}
_KEEP_TABLES = {
    "knowledge_skill_audit_run", "knowledge_skill_audited_registry_release",
    "knowledge_skill_audited_registry_member",
}
_ARTIFACT_PREFIXES = (
    "Knowledge", "Zhihu", "Book", "Private", "AuthorCollection", "AuthorDistillation",
    "AuthorDraft", "Distillation", "DirectKnowledge", "Semantic", "semantic-",
    "VisualEnhanced", "VisualSkill", "RevisedKnowledge", "AuditedKnowledge",
    "ResearchSkillRegistry",
)
_KEEP_ARTIFACT_TYPES = {
    "KnowledgeMethodPolicy", "KnowledgeMethodSources", "KnowledgeSourcePurgeReceipt",
}


class KnowledgeSourceRetirementService:
    def __init__(
        self, paths: ProjectPaths, state: StateStore, objects: ObjectStore,
    ) -> None:
        self.paths, self.state, self.objects = paths, state, objects.bind_state(state)
        self.methods = KnowledgeMethodAbsorptionService(state, objects)
        self.archive = KnowledgeColdArchiveService(
            state, objects, runtime_root=paths.runtime,
        )
        self.lifecycle = StorageLifecycleService(paths, state, objects)

    def _active_release(self, connection: sqlite3.Connection) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM knowledge_skill_audited_registry_release ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        release = dict(row) if row is not None else None
        if release is None:
            raise ValueError("absorb methods before retiring inputs")
        payload = json.loads(str(release["release_json"]))
        if not payload.get("self_contained"):
            raise ValueError("method registry still depends on raw inputs")
        status = self.methods.provider.status(str(release["source_run_id"]))
        if status.status.value != "READY":
            raise ValueError(f"active methods are not readable: {status.reason_code}")
        return release

    @staticmethod
    def _hashes(row: sqlite3.Row) -> set[str]:
        result: set[str] = set()
        for key in row.keys():
            if "hash" in key.lower() or "sha256" in key.lower() or key.endswith("_json"):
                StorageLifecycleService._collect_hashes(row[key], result)
        return result

    def _scopes(
        self, connection: sqlite3.Connection, source_ids: tuple[str, ...],
    ) -> dict[str, str]:
        tables = {str(row[0]) for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )}
        scopes = {
            table: "1" for table in tables
            if (table.startswith(_RAW_PREFIXES) or table in _EXTRA_TABLES)
            and table not in _KEEP_TABLES
        }
        scopes.update({
            "checkpoint": (
                "scope_type IN ('knowledge-distillation','knowledge-drafts',"
                "'knowledge-zhihu-visual-run')"
            ),
            "knowledge_skill_audited_registry_member":
                "release_id IN (SELECT release_id FROM knowledge_skill_audited_registry_release "
                "WHERE COALESCE(json_extract(release_json,'$.self_contained'),0)<>1)",
            "knowledge_skill_audited_registry_release":
                "COALESCE(json_extract(release_json,'$.self_contained'),0)<>1",
            "knowledge_skill_audit_run":
                "audit_run_id NOT IN (SELECT audit_run_id "
                "FROM knowledge_skill_audited_registry_release "
                "WHERE json_extract(release_json,'$.self_contained')=1)",
        })
        self._install_owned_sources(connection, tables, scopes, source_ids)
        documents = "document_id IN (SELECT identity FROM temp.knowledge_disposal_document)"
        for table in (
            "source_document", "document_page", "document_block",
            "document_parse_run", "document_snapshot",
        ):
            scopes[table] = documents
        for table in ("source_snapshot_index", "source_snapshot_detail"):
            scopes[table] = "snapshot_id IN (SELECT identity FROM temp.knowledge_disposal_snapshot)"

        scopes["point_in_time_metadata"] = (
            "source_snapshot_id IS NOT NULL AND source_snapshot_id IN "
            "(SELECT identity FROM temp.knowledge_disposal_private_snapshot) "
            "AND point_in_time_status='NOT_PIT_SAFE' AND availability_basis='FETCH_OBSERVED'"
        )
        return {table: predicate for table, predicate in scopes.items() if table in tables}

    def _prior_private_disposal(
        self, connection: sqlite3.Connection, source_ids: tuple[str, ...],
        residual_hashes: set[str],
    ) -> bool:
        """A committed receipt can authenticate a family after its document rows retired."""
        for receipt_id, manifest_hash in connection.execute(
            "SELECT artifact_id,object_hash FROM artifact_registry "
            "WHERE type='KnowledgeSourcePurgeReceipt' ORDER BY rowid DESC"
        ):
            prefix = "knowledge-source-purge:"
            if not receipt_id.startswith(prefix):
                continue
            receipt_hash = receipt_id[len(prefix):]
            if not self.objects.verify(receipt_hash) or not self.objects.verify(manifest_hash):
                continue
            report = json.loads(self.objects.get_bytes(receipt_hash))
            if (report.get("status") != "RETIRED"
                    or report.get("retirement_basis") != "OWNER_AUTHORIZED_RETIRED_SOURCE_PIPELINES"
                    or sorted(report.get("explicit_private_source_ids", ())) != list(source_ids)):
                continue
            disposal = json.loads(self.objects.get_bytes(manifest_hash))
            if (disposal.get("receipt_hash") == receipt_hash
                    and residual_hashes.issubset(disposal["objects"])):
                return True
        return False

    def _install_owned_sources(
        self, connection: sqlite3.Connection, tables: set[str], scopes: dict[str, str],
        source_ids: tuple[str, ...],
    ) -> None:
        """Row identities establish ownership; equal bytes never expand a source scope."""
        for kind in ("snapshot", "private_snapshot", "document"):
            connection.execute(
                f"CREATE TEMP TABLE knowledge_disposal_{kind}(identity TEXT PRIMARY KEY)"
            )
        for table, predicate in scopes.items():
            columns = {
                str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')
            }
            for column in columns & {"source_snapshot_id", "snapshot_id", "profile_snapshot_id"}:
                connection.execute(
                    "INSERT OR IGNORE INTO temp.knowledge_disposal_snapshot "
                    f'SELECT "{column}" FROM "{table}" WHERE ({predicate}) '
                    f'AND "{column}" IS NOT NULL'
                )
        # An owner selects a private family by its registered ID. Its bytes can
        # also belong to unrelated private files and cannot identify ownership.
        missing_family = False
        residual_hashes: set[str] = set()
        for source_id in source_ids:
            records = connection.execute(
                "SELECT i.snapshot_id,d.document_type,x.rights_status,i.object_hash "
                "FROM source_snapshot_index i "
                "LEFT JOIN document_snapshot ds ON ds.snapshot_id=i.snapshot_id "
                "LEFT JOIN source_document d ON d.document_id=ds.document_id "
                "LEFT JOIN source_snapshot_detail x ON x.snapshot_id=i.snapshot_id "
                "WHERE i.source_id=?", (source_id,),
            ).fetchall()
            missing_family |= not records
            for snapshot, kind, rights, digest in records:
                if rights != "LOCAL_PRIVATE_RESEARCH":
                    raise ValueError(f"unknown or non-private knowledge source family: {source_id}")
                if kind in {"PRIVATE_BOOK", "PRIVATE_DOCX"}:
                    continue
                # An earlier version retired document rows but left their ingestion timestamps.
                if (kind is not None or not snapshot.startswith(("private-pdf:", "private-docx:"))
                        or snapshot.rpartition(":")[2] != digest):
                    raise ValueError(f"unknown or non-private knowledge source family: {source_id}")
                residual_hashes.add(digest)
            for kind in ("snapshot", "private_snapshot"):
                connection.executemany(
                    f"INSERT OR IGNORE INTO temp.knowledge_disposal_{kind} VALUES(?)",
                    ((row[0],) for row in records),
                )
        if (missing_family or residual_hashes) and not self._prior_private_disposal(
            connection, source_ids, residual_hashes,
        ):
            raise ValueError(f"unknown or non-private knowledge source families: {source_ids}")
        if "book_source_manifest" in tables:
            connection.execute(
                "INSERT OR IGNORE INTO temp.knowledge_disposal_document "
                "SELECT document_id FROM book_source_manifest"
            )
        if {"source_document", "document_snapshot"} <= tables:
            connection.execute(
                "INSERT OR IGNORE INTO temp.knowledge_disposal_document "
                "SELECT d.document_id FROM source_document d "
                "JOIN document_snapshot ds ON ds.document_id=d.document_id "
                "WHERE d.document_type IN ('PRIVATE_BOOK','PRIVATE_DOCX') "
                "AND ds.snapshot_id IN (SELECT identity FROM temp.knowledge_disposal_snapshot)"
            )

    def _is_private_sample_report(
        self, row: sqlite3.Row, private_books: set[tuple[str, str]],
    ) -> bool:
        """Match the OCR acceptance artifact to the authorized capture, not to shared bytes."""
        if (not private_books or row["type"] != "Phase2AcceptanceReport"
                or row["schema_version"] != "1.0"):
            return False
        report = json.loads(self.objects.get_bytes(row["object_hash"]))
        report_id = report.get("report_id")
        book = report.get("private_book_sample", {})
        return (
            report.get("schema_version") == "1.0" and report.get("phase") == "PHASE_2"
            and isinstance(report_id, str) and report_id.startswith("phase2-acceptance:")
            and row["artifact_id"] == "Phase2AcceptanceReport:" + report_id
            and book.get("processing_status") == "SAMPLE_ONLY"
            and (book.get("source_id"), book.get("file_sha256")) in private_books
            and book["file_sha256"] in json.loads(row["input_hashes_json"])
        )

    def _historical_methods(
        self, connection: sqlite3.Connection, source_run_id: str,
    ) -> tuple[dict[str, str], set[str], set[str]]:
        """An archived method's immutable result can be read without replaying its training."""
        releases: dict[str, str] = {}
        method_ids: set[str] = set()
        results: set[str] = set()
        for digest, payload in historical_method_registries(connection, self.objects):
            if source_run_id != (payload.get("base_run_id") or payload.get("source_run_id")):
                continue
            releases[payload["release_id"]] = digest
            results.add(digest)
            if payload["schema_version"] != "semantic-admission-registry-release-v1":
                continue
            for member in payload["members"]:
                skill_id, skill_hash = member["final_skill_id"], member["skill_object_hash"]
                registered = connection.execute(
                    "SELECT 1 FROM artifact_registry WHERE type='SemanticAdmissionSkill' "
                    "AND schema_version='semantic-admission-skill-v1' AND artifact_id=? "
                    "AND object_hash=?", (member["skill_artifact_id"], skill_hash),
                ).fetchone()
                if registered is None:
                    continue
                skill = json.loads(self.objects.get_bytes(skill_hash))
                if (member["skill_artifact_id"] == "SemanticAdmissionSkill:" + skill_id
                        and skill.get("schema_version") == "semantic-admission-skill-v1"
                        and skill.get("final_skill_id") == skill_id and skill.get("core_principle")
                        and skill.get("reasoning_steps")
                        and skill.get("community_source_only") is True
                        and skill.get("formal_committee_weight_allowed") is False):
                    method_ids.add(skill_id)
                    results.add(skill_hash)
        return releases, method_ids, results

    def _frozen_provider_namespaces(
        self, connection: sqlite3.Connection, source_run_id: str,
        releases: dict[str, str], artifacts: dict[str, str],
    ) -> dict[str, str]:
        """Resolve provider names in frozen inputs through their original registry binding."""
        schemas = {
            "ResearchRunInputManifest": "research-run-input-manifest-v1",
            "KnowledgeDiscoveryCatalog": "knowledge-discovery-catalog-v1",
            "KnowledgeDiscoveryDispositionBatch": "knowledge-discovery-disposition-batch-v1",
        }
        registries = set(releases.values())
        fields: dict[str, str] = {}
        for kind, schema, digest, inputs in connection.execute(
            "SELECT type,schema_version,object_hash,input_hashes_json FROM artifact_registry "
            "WHERE type IN (?,?,?)", tuple(schemas),
        ):
            bound = registries.intersection(json.loads(inputs))
            if not bound or schema != schemas[kind]:
                continue
            body = json.loads(self.objects.get_bytes(digest))
            if body.get("schema_version") != schema:
                continue
            if kind == "ResearchRunInputManifest":
                key = "knowledge_run_id"
                binding = body.get("resolved_artifact_ids", {}).get("knowledge_registry")
                registry = artifacts.get(binding)
            else:
                key = "run_id"
                registry = body.get("registry_object_hash")
            if body.get(key) == source_run_id and registry in bound:
                fields[digest] = key
        return fields

    def _prepare(
        self, connection: sqlite3.Connection, source_ids: tuple[str, ...], source_run_id: str,
    ) -> tuple[dict[str, str], dict[str, set[int]]]:
        scopes = self._scopes(connection, source_ids)
        parse_reports = {row[0] for row in connection.execute(
            "SELECT report_object_hash FROM document_parse_run WHERE "
            + scopes["document_parse_run"]
        )}
        private_books = {(row[0], row[1]) for row in connection.execute(
            "SELECT i.source_id,i.object_hash FROM source_snapshot_index i "
            "JOIN temp.knowledge_disposal_private_snapshot p ON p.identity=i.snapshot_id "
            "WHERE i.snapshot_id LIKE 'private-pdf:%' OR EXISTS ("
            "SELECT 1 FROM document_snapshot ds JOIN source_document d USING(document_id) "
            "WHERE ds.snapshot_id=i.snapshot_id AND d.document_type='PRIVATE_BOOK')"
        )}
        active_hashes = {
            str(row[0]) for row in connection.execute(
                "SELECT effective_skill_object_hash FROM knowledge_skill_audited_registry_member "
                "WHERE release_id IN (SELECT release_id "
                "FROM knowledge_skill_audited_registry_release "
                "WHERE json_extract(release_json,'$.self_contained')=1)"
            )
        }
        for table, column in (
            ("knowledge_skill_audited_registry_release", "release_object_hash"),
            ("knowledge_skill_audit_run", "run_object_hash"),
        ):
            active_hashes.update(str(row[0]) for row in connection.execute(
                f'SELECT "{column}" FROM "{table}" WHERE NOT ({scopes[table]})'
            ))
        private_pit = {
            "PointInTimeMetadata:" + row["pit_id"]: (
                row["rowid"], sha256_bytes(row["pit_json"].encode("utf-8")),
            )
            for row in connection.execute(
                "SELECT rowid,pit_id,pit_json FROM point_in_time_metadata WHERE "
                + scopes["point_in_time_metadata"]
            )
        }
        pit_artifact_rows: dict[int, int] = {}
        artifacts: dict[str, str] = {}
        retired_artifacts: dict[int, tuple[str, str]] = {}
        for row in connection.execute("SELECT rowid AS __rowid__,* FROM artifact_registry"):
            kind, digest = str(row["type"]), str(row["object_hash"])
            artifact_id = str(row["artifact_id"])
            artifacts[artifact_id] = digest
            pit = private_pit.get(artifact_id)
            if (pit is not None and kind == "PointInTimeMetadata"
                    and row["schema_version"] == "1.0" and digest == pit[1]):
                pit_artifact_rows[int(row["__rowid__"])] = pit[0]
            is_knowledge = (
                kind.startswith(_ARTIFACT_PREFIXES) or kind == "CuratedResearchSkill"
                or (
                    kind == "VisualEvidencePack"
                    and row["schema_version"] == "visual-evidence-pack-v1"
                    and str(row["artifact_id"]).startswith(
                        "VisualEvidencePack:visual-evidence-pack:"
                    )
                )
                or (kind == "DocumentParseReport" and digest in parse_reports)
                or self._is_private_sample_report(row, private_books)
                or int(row["__rowid__"]) in pit_artifact_rows
            )
            if is_knowledge and kind not in _KEEP_ARTIFACT_TYPES and digest not in active_hashes:
                retired_artifacts[int(row["__rowid__"])] = (digest, str(row["input_hashes_json"]))
        connection.execute(
            "CREATE TEMP TABLE knowledge_disposal_artifact(row_id INTEGER PRIMARY KEY)"
        )
        connection.executemany(
            "INSERT INTO temp.knowledge_disposal_artifact VALUES(?)",
            ((rowid,) for rowid in retired_artifacts),
        )
        scopes["artifact_registry"] = (
            "rowid IN (SELECT row_id FROM temp.knowledge_disposal_artifact)"
        )
        # Active use of an original object overrides disposal. FK roots cover row identities.
        external = self.lifecycle.reference_hashes(connection, excluded_rows=scopes)
        seed: dict[str, set[int]] = {}
        identity_columns: dict[str, str] = {}
        for table, predicate in scopes.items():
            seed[table] = set()
            primary = [
                str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')
                if row[5]
            ]
            if len(primary) == 1 and primary[0].endswith("_id"):
                identity_columns[table] = primary[0]
            if predicate != "1":
                seed[table].update(int(row[0]) for row in connection.execute(
                    f'SELECT rowid FROM "{table}" WHERE NOT ({predicate})'
                ))

        # A research FK can retain a retired pack whose payload in turn names an AU.
        # Follow both kinds of edge until every surviving pack's inputs have been visited.
        prior_releases, prior_methods, sealed_results = self._historical_methods(
            connection, source_run_id,
        )
        provider_namespaces = self._frozen_provider_namespaces(
            connection, source_run_id, prior_releases, artifacts,
        )
        followed_rows: set[int] = set()
        seen_objects: set[str] = set()
        roots = external
        while True:
            row_count = sum(map(len, seed.values()))
            identities = self._retaining_identities(
                artifacts, roots, seen_objects, sealed_results, provider_namespaces,
            )
            # Historical readers resolve the sealed release and its published member bytes.
            # A logical method ID does not bind a mutable SQL training pipeline.
            roots.update(prior_releases[key] for key in identities & prior_releases.keys())
            identities.difference_update(prior_releases, prior_methods)
            if identities:
                for table, column in identity_columns.items():
                    seed[table].update(
                        int(row[0]) for row in connection.execute(
                            f'SELECT rowid,"{column}" FROM "{table}" WHERE {scopes[table]}'
                        ) if str(row[1]) in identities
                    )
            seed["artifact_registry"].update(
                rowid for rowid, (digest, _) in retired_artifacts.items() if digest in roots
            )
            if followed_rows and sum(map(len, seed.values())) == row_count:
                return scopes, seed
            protected = self.archive._protected_parent_rowids(connection, tuple(scopes), seed)
            # A PIT row used by real research keeps its immutable registered representation.
            kept_pit = protected.get("point_in_time_metadata", set())
            protected["artifact_registry"].update(
                rowid for rowid, pit_rowid in pit_artifact_rows.items() if pit_rowid in kept_pit
            )
            new_rows = (
                protected.get("artifact_registry", set()) & retired_artifacts.keys()
            ) - followed_rows
            if not new_rows:
                return scopes, protected
            followed_rows.update(new_rows)
            roots = set()
            for rowid in new_rows:
                digest, inputs = retired_artifacts[rowid]
                roots.add(digest)
                if digest not in sealed_results:
                    StorageLifecycleService._collect_hashes(inputs, roots)
            seed = {table: protected.get(table, set()) for table in scopes}

    def _retaining_identities(
        self, artifacts: dict[str, str], roots: set[str], seen: set[str], sealed: set[str],
        provider_namespaces: dict[str, str],
    ) -> set[str]:
        """Typed ID references keep their rows; shared child bytes only keep the bytes."""
        pending = list((set(artifacts.values()) & roots) - seen)
        result: set[str] = set()
        while pending:
            digest = pending.pop()
            if digest in seen:
                continue
            seen.add(digest)
            if digest in sealed:
                continue
            try:
                payload = json.loads(self.objects.get_bytes(digest))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue  # Unstructured bytes contain no typed business-ID references.
            if digest in provider_namespaces:
                payload.pop(provider_namespaces[digest])
            if isinstance(payload, dict) and (
                (payload.get("schema_version") == "audited-knowledge-skill-registry-v2"
                 and payload.get("self_contained") is True)
                or payload.get("schema_version") == "knowledge-method-absorption-run-v1"
            ):
                # The provider namespace and predecessor are provenance, not raw dependencies.
                payload = {
                    key: value for key, value in payload.items()
                    if key not in {"source_run_id", "source_registry_release_id"}
                }
            if isinstance(payload, dict) and payload.get("core_principle") and payload.get(
                "reasoning_steps"
            ):
                # The legacy method already embeds its reasoning. Keep historical
                # research and evidence bindings; these fields only locate its source text.
                locators = {
                    "semantic-admission-skill-v1": ("argument_unit_ids",),
                    "visual-enhanced-knowledge-skill-v1": (
                        "argument_unit_id", "placement_ids", "visual_packet_artifact_ids",
                    ),
                }.get(str(payload.get("schema_version")), ())
                if locators:
                    payload = {key: value for key, value in payload.items() if key not in locators}
            identities: set[str] = set()
            self._collect_identity_fields(payload, identities)
            result.update(identities)
            pending.extend(
                artifacts[identity] for identity in identities
                if identity in artifacts and artifacts[identity] not in seen
            )
        return result

    @staticmethod
    def _collect_identity_fields(payload: object, target: set[str]) -> None:
        stack = [payload]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                for key, child in value.items():
                    if key.endswith(("_id", "_ids")):
                        if isinstance(child, str):
                            target.add(child)
                        elif isinstance(child, list):
                            target.update(item for item in child if isinstance(item, str))
                    if isinstance(child, (dict, list)):
                        stack.append(child)
            elif isinstance(value, list):
                stack.extend(value)

    def _retirement_snapshot(
        self, connection: sqlite3.Connection, source_ids: tuple[str, ...], *, confirm: bool,
    ) -> tuple[dict[str, str], dict[str, object], set[str]]:
        release = self._active_release(connection)
        scopes, protected = self._prepare(
            connection, source_ids, str(release["source_run_id"]),
        )
        # Rights and capture details belong to any exact private snapshot still
        # needed by live research, including one kept through a PIT foreign key.
        kept_captures = protected.get("source_snapshot_index", set())
        for capture_row, detail_row in connection.execute(
            "SELECT i.rowid,d.rowid FROM temp.knowledge_disposal_private_snapshot p "
            "JOIN source_snapshot_index i ON i.snapshot_id=p.identity "
            "JOIN source_snapshot_detail d ON d.snapshot_id=i.snapshot_id"
        ):
            if capture_row in kept_captures:
                protected.setdefault("source_snapshot_detail", set()).add(detail_row)
        self.archive._install_protected_temp(connection, protected)
        removable: dict[str, int] = {}
        candidates: set[str] = set()
        for table in scopes:
            count = 0
            for row in connection.execute(
                f'SELECT * FROM "{table}" WHERE rowid NOT IN '
                "(SELECT protected_rowid FROM temp.cold_archive_protected "
                "WHERE table_name=?)",
                (table,),
            ):
                count += 1
                candidates.update(self._hashes(row))
            removable[table] = count
        # Scope-external rows stay protected for deletion but do not describe
        # this retirement. Its own publication coordination must not change the
        # semantic snapshot used to detect new business dependencies.
        protected_counts: dict[str, int] = {}
        for table, predicate in scopes.items():
            count = int(connection.execute(
                f'SELECT COUNT(*) FROM "{table}" WHERE ({predicate}) AND rowid IN '
                "(SELECT protected_rowid FROM temp.cold_archive_protected "
                "WHERE table_name=?)", (table,),
            ).fetchone()[0])
            if count:
                protected_counts[table] = count
        report: dict[str, object] = {
            "schema_version": "knowledge-source-purge-v1",
            "status": "RETIRED" if confirm else "PLANNED",
            "active_release_id": str(release["release_id"]),
            "active_release_hash": str(release["release_object_hash"]),
            "retirement_basis": "OWNER_AUTHORIZED_RETIRED_SOURCE_PIPELINES",
            "explicit_private_source_ids": list(source_ids),
            "row_counts": removable,
            "deleted_row_count": sum(removable.values()) if confirm else 0,
            "protected_row_counts": protected_counts,
            "candidate_object_count": len(candidates),
            "candidate_object_set_hash": content_hash(sorted(candidates)),
        }
        return scopes, report, candidates

    def retire(
        self, *, confirm: bool = False, source_ids: tuple[str, ...] = (),
    ) -> dict[str, object]:
        source_ids = tuple(sorted(set(source_ids)))
        with closing(self.state.connect()) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN")
            try:
                _, report, candidates = self._retirement_snapshot(
                    connection, source_ids, confirm=confirm,
                )
            finally:
                connection.execute("ROLLBACK")
        if not confirm:
            return report

        # Publication uses its own short write transactions. Finish the planning
        # snapshot first, then revalidate a fresh snapshot before deleting rows.
        receipt_ref = self.objects.put_json(report)
        # This object list is disposal metadata, not a retained input dependency.
        disposal_ref = self.objects.put_json({
            "receipt_hash": receipt_ref.sha256, "objects": sorted(candidates),
        })
        with closing(self.state.connect()) as connection:
            connection.execute("PRAGMA foreign_keys=OFF")
            connection.execute("BEGIN")
            try:
                scopes, current, current_candidates = self._retirement_snapshot(
                    connection, source_ids, confirm=True,
                )
                if current != report or current_candidates != candidates:
                    raise ValueError("knowledge retirement changed while preparing its receipt")
                # SQLite upgrades this exact snapshot at the first DELETE;
                # a concurrent committed reference makes that upgrade fail.
                for table in self.archive._delete_order(connection, tuple(scopes)):
                    connection.execute(
                        f'DELETE FROM "{table}" WHERE rowid NOT IN '
                        "(SELECT protected_rowid FROM temp.cold_archive_protected "
                        "WHERE table_name=?)", (table,),
                    )
                if connection.execute("PRAGMA foreign_key_check").fetchall():
                    raise ValueError("knowledge retirement would break a surviving foreign key")
                _register_artifact(
                    connection, artifact_id=f"knowledge-source-purge:{receipt_ref.sha256}",
                    artifact_type="KnowledgeSourcePurgeReceipt", schema_version="v1",
                    object_hash=disposal_ref.sha256, input_hashes=[receipt_ref.sha256],
                )
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        report["disposal_manifest_hash"] = disposal_ref.sha256
        report["gc"] = self.dispose_objects(disposal_ref.sha256)
        return report

    def dispose_objects(self, manifest_hash: str) -> dict[str, object]:
        if not self.objects.verify(manifest_hash):
            raise ValueError("disposal manifest is missing or corrupt")
        with closing(self.state.connect()) as connection:
            registered = connection.execute(
                "SELECT 1 FROM artifact_registry WHERE type='KnowledgeSourcePurgeReceipt' "
                "AND object_hash=?", (manifest_hash,),
            ).fetchone()
        if registered is None:
            raise ValueError("disposal manifest is not an authorized knowledge retirement")
        payload = json.loads(self.objects.get_bytes(manifest_hash))
        plan = self.lifecycle.plan_object_disposal(
            set(payload["objects"]), reason="ABSORBED_KNOWLEDGE_INPUT_RETIRED",
        )
        self.lifecycle.persist_plan(plan)
        result = self.lifecycle.run(plan, confirm=True, record_audit=True)
        self.lifecycle.record_run(result)
        return result.model_dump(mode="json")
