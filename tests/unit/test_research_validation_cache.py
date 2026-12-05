from __future__ import annotations

import threading
from pathlib import Path

import pytest

from astock.core.hashing import content_hash
from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.research.validation_cache import ResearchValidationCache

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _service(tmp_path: Path) -> tuple[StateStore, ObjectStore, ResearchValidationCache]:
    state = StateStore(tmp_path / "state.sqlite", PROJECT_ROOT / "migrations")
    state.migrate()
    objects = ObjectStore(tmp_path / "objects")
    payload = {"schema_version": "dummy-v1", "value": 1}
    ref = objects.put_json(payload)
    state.register_artifact(
        artifact_id="Dummy:1",
        artifact_type="Dummy",
        schema_version="dummy-v1",
        object_hash=ref.sha256,
        input_hashes=[],
    )
    return state, objects, ResearchValidationCache(state, objects)


def _hash(label: str) -> str:
    return content_hash({"label": label})


def test_validation_cache_reuses_only_exact_context(tmp_path: Path) -> None:
    _state, _objects, cache = _service(tmp_path)
    calls = 0

    def validate() -> None:
        nonlocal calls
        calls += 1

    first, first_hit = cache.verify_once(
        artifact_id="Dummy:1",
        validator_hash=_hash("validator-v1"),
        policy_hash=_hash("policy-v1"),
        identity_scope="company:002155",
        fact_state_hash=_hash("facts-v1"),
        validate=validate,
    )
    second, second_hit = cache.verify_once(
        artifact_id="Dummy:1",
        validator_hash=_hash("validator-v1"),
        policy_hash=_hash("policy-v1"),
        identity_scope="company:002155",
        fact_state_hash=_hash("facts-v1"),
        validate=validate,
    )
    assert calls == 1
    assert not first_hit and second_hit
    assert first == second

    _proof, changed_hit = cache.verify_once(
        artifact_id="Dummy:1",
        validator_hash=_hash("validator-v1"),
        policy_hash=_hash("policy-v1"),
        identity_scope="company:002155",
        fact_state_hash=_hash("facts-v2"),
        validate=validate,
    )
    assert not changed_hit
    assert calls == 2


def test_read_only_cache_verifies_misses_and_reuses_writer_proofs(tmp_path: Path) -> None:
    from astock.core.errors import StorageError

    state, objects, writer = _service(tmp_path)
    read_state = StateStore(state.path, read_only=True)
    reader = ResearchValidationCache(read_state, objects)
    calls = 0

    def validate() -> None:
        nonlocal calls
        calls += 1

    def verify(cache: ResearchValidationCache):
        return cache.verify_once(
            artifact_id="Dummy:1", validator_hash=_hash("validator"), policy_hash=_hash("policy"),
            identity_scope="fixture", fact_state_hash=_hash("facts"), validate=validate,
        )

    original_files = {p for p in objects.root.rglob("*") if p.is_file()}
    first, hit = verify(reader)
    assert not hit and calls == 1
    assert original_files == {p for p in objects.root.rglob("*") if p.is_file()}
    with read_state.connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM research_validation_proof_cache"
        ).fetchone()
        assert count[0] == 0
    assert objects.state is state
    persisted, hit = verify(writer)
    assert not hit and calls == 2 and persisted.cache_key == first.cache_key
    cached, hit = verify(reader)
    assert hit and calls == 2 and cached == persisted
    objects.path_for(first.object_hash).write_bytes(b"changed fixture bytes")
    with pytest.raises(StorageError, match="verification failed"):
        verify(reader)


def test_validation_cache_never_persists_failure(tmp_path: Path) -> None:
    _state, _objects, cache = _service(tmp_path)
    attempts = 0

    def fail() -> None:
        nonlocal attempts
        attempts += 1
        raise ValueError("bad artifact")

    for _ in range(2):
        with pytest.raises(ValueError, match="bad artifact"):
            cache.verify_once(
                artifact_id="Dummy:1",
                validator_hash=_hash("validator-v1"),
                policy_hash=_hash("policy-v1"),
                identity_scope="company:002155",
                fact_state_hash=_hash("facts-v1"),
                validate=fail,
            )
    assert attempts == 2


def test_validation_cache_concurrent_writers_share_one_canonical_proof(tmp_path: Path) -> None:
    _state, _objects, cache = _service(tmp_path)
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker() -> None:
        try:
            def validate() -> None:
                barrier.wait(timeout=2)

            results.append(
                cache.verify_once(
                    artifact_id="Dummy:1",
                    validator_hash=_hash("validator-v1"),
                    policy_hash=_hash("policy-v1"),
                    identity_scope="company:002155",
                    fact_state_hash=_hash("facts-v1"),
                    validate=validate,
                )[0]
            )
        except Exception as exc:  # noqa: BLE001 - test captures concurrent failure
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    assert len(results) == 2
    assert results[0] == results[1]
    with _state.connect() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM research_validation_proof_cache"
        ).fetchone()[0]
    assert count == 1
