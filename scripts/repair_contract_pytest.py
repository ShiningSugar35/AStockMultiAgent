"""Opt-in pytest evidence for the owned schema-repair qualification run."""

import os
from pathlib import Path

import pytest

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.research.repair_evidence import repair_input_bindings
from astock.schemas.adaptation import SchemaRepairProposal
from astock.settings import ProjectPaths


def pytest_addoption(parser):
    parser.addoption("--repair-proposal", required=True)


class RepairContract:
    def __init__(self, request):
        self.node = request.node
        self.proposal = SchemaRepairProposal.model_validate_json(
            Path(request.config.getoption("--repair-proposal")).read_bytes()
        )
        root = Path(request.config.rootpath)
        runtime = root / "runtime"
        if os.environ.get("ASTOCK_RUNTIME_ROOT"):
            runtime = ProjectPaths.discover(root).runtime
        self.objects = ObjectStore(runtime / "objects" / "sha256")
        state = StateStore(runtime / "state.sqlite", root / "migrations")
        self.inputs = repair_input_bindings(state, self.objects, self.proposal)
        self.node.user_properties.extend([
            ("repair_nodeid", self.node.nodeid),
            ("repair_candidate", content_hash(self.proposal.model_dump(mode="json"))),
            ("repair_inputs", content_hash(self.inputs)),
        ])

    def input_bytes(self, reference: str) -> bytes:
        payload = self.objects.get_bytes(self.inputs[reference])
        self.node.user_properties.append(("repair_input_read", reference))
        return payload

    def assert_equal(self, observed, expected) -> None:
        if observed != expected:
            raise AssertionError("candidate result differs from the independent expectation")
        self.node.user_properties.append(("repair_assertion", "passed"))


@pytest.fixture
def repair_contract(request):
    """Supply this candidate and its registered immutable inputs to a contract test."""
    return RepairContract(request)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if hasattr(report, "wasxfail"):
        item.user_properties.append(("repair_expected_failure", "true"))
