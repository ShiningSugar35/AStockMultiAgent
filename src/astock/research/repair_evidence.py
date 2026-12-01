"""Verify exact candidate contract nodes against an existing owned runner receipt."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from xml.etree import ElementTree

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.core.validation_fingerprint import validation_fingerprint
from astock.schemas.adaptation import SchemaRepairProposal
from astock.storage_retention import path_has_redirect


def repair_input_bindings(
    state: StateStore, objects: ObjectStore, proposal: SchemaRepairProposal,
) -> dict[str, str]:
    inputs = {}
    for key in proposal.sample_snapshot_ids:
        snapshot = state.get_snapshot(key)
        if snapshot is None or snapshot.source_id != proposal.provider_id:
            raise ValueError("repair sample source identity mismatch")
        inputs[key] = snapshot.object_sha256
    for key in proposal.official_evidence_artifact_ids:
        record = state.artifact_record(key)
        if not record:
            raise ValueError("official repair evidence missing")
        inputs[key] = str(record["object_hash"])
    if not all(objects.verify(digest) for digest in inputs.values()):
        raise ValueError("repair input integrity failure")
    return inputs


def _passed_cases(raw: bytes, candidate: str, inputs: dict[str, str]) -> set[str]:
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise ValueError("invalid repair JUnit XML") from exc
    nodes = set()
    opened: set[str] = set()
    bindings_hash = content_hash(inputs)
    for case in root.iter("testcase"):
        pairs = [(prop.get("name"), prop.get("value"))
                 for prop in case.findall("./properties/property")]
        properties = dict(pairs)
        node = properties.get("repair_nodeid")
        if not node or node in nodes or any(case.find(tag) is not None
                                            for tag in ("skipped", "failure", "error")):
            raise ValueError("invalid or skipped contract node")
        opened.update(value for name, value in pairs if name == "repair_input_read" and value)
        if (properties.get("repair_candidate") != candidate
                or properties.get("repair_inputs") != bindings_hash
                or ("repair_assertion", "passed") not in pairs
                or "repair_expected_failure" in properties):
            raise ValueError("candidate assertion evidence missing")
        nodes.add(node)
    if opened != inputs.keys():
        raise ValueError("contract suite did not exercise its registered inputs")
    return nodes


def _receipt_bytes(root: Path, directory: Path, name: str, limit: int) -> bytes:
    path = directory / name
    if path_has_redirect(root, path) or path.stat().st_size > limit:
        raise ValueError("invalid quality evidence path or size")
    return path.read_bytes()


def verified_contract_run(
    root: Path, run_id: str | None, proposal: SchemaRepairProposal, inputs: dict[str, str],
) -> list[str]:
    if not run_id or not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}", run_id):
        raise ValueError("repair requires an owned runner id")
    directory = root / ".ai-bridge" / "quality-runs" / run_id
    result = json.loads(_receipt_bytes(root, directory, "result.json", 8_388_608))
    candidate = content_hash(proposal.model_dump(mode="json"))
    required = {"run_id": run_id, "status": "COMPLETED", "child_exit_code": 0,
                "returncode": 0, "failure_reason": None, "owned_worker_reaped": True,
                "source_tree_stable": True, "repair_candidate_hash": candidate}
    if not all(result.get(key) == value for key, value in required.items()):
        raise ValueError("repair runner terminal or candidate binding invalid")
    closure = result["input_closure_after"]
    if closure != result["input_closure_before"]:
        raise ValueError("repair validation inputs changed")
    if closure != {"scope": "FULL_WORKSPACE", "files": None}:
        raise ValueError("dynamic repair contract requires the full source fingerprint")
    version = validation_fingerprint(root)
    if version != result["source_hash_before"] or version != result["source_hash_after"]:
        raise ValueError("repair source version changed")
    raw = _receipt_bytes(root, directory, "junit.xml", 8_388_608)
    if hashlib.sha256(raw).hexdigest() != result.get("junit_sha256"):
        raise ValueError("repair junit integrity failure")
    nodes = _passed_cases(raw, candidate, inputs)
    if not nodes or nodes != set(proposal.contract_test_ids):
        raise ValueError("repair pytest node collection mismatch")
    return sorted(nodes)
