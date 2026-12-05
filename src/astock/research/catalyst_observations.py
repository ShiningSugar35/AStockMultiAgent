"""Comparable, source-bound thesis observations; persistence stays in production/monitoring."""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any

from astock.core.hashing import content_hash
from astock.schemas.research_production import (
    CatalystKPIRule,
    CatalystRecord,
    CatalystRecordRequest,
    KPIComparison,
    ThesisKPIObservation,
)


def position_episode_closed(catalyst: CatalystRecord, histories: dict[str, dict[str, Any]]) -> bool:
    scope = catalyst.position_scope
    if scope is None:
        return False
    key = f"{scope.account_lane}:{scope.account_id}:{scope.market.value}:{catalyst.company_id}"
    history = histories.get(key)
    return bool(history and history["complete"] and any(
        item["episode_id"] == scope.episode_id for item in history["closed"]
    ))


def semantic_payload(value: Any) -> Any:
    """Creation/poll times are not the identity of an economic fact."""
    if isinstance(value, dict):
        return {
            key: semantic_payload(item) for key, item in value.items()
            if key not in {"created_at", "observed_at"}
        }
    if isinstance(value, list):
        return [semantic_payload(item) for item in value]
    return value


def catalyst_request_hash(request: CatalystRecordRequest) -> str:
    return content_hash(semantic_payload(request.model_dump(mode="json")))


def observation_identity(observation: ThesisKPIObservation) -> dict[str, Any]:
    data = semantic_payload(observation.model_dump(mode="json"))
    # A wrapper recapture cannot create another economic event for the same fact.
    data.pop("source_artifact_id", None)
    data.pop("source_object_hash", None)
    return data


def observation_key(item: ThesisKPIObservation) -> tuple[str, str, str]:
    return item.kpi_id, str(item.period_start or ""), str(item.period_end or "")


def _superseded_versions(
    observations: list[ThesisKPIObservation],
) -> set[tuple[tuple[str, str, str], str]]:
    return {
        (observation_key(item), item.supersedes_object_hash)
        for item in observations
        if item.availability == "OBSERVED" and item.supersedes_object_hash
    }


def merge_observations(
    previous: list[ThesisKPIObservation], incoming: list[ThesisKPIObservation],
) -> list[ThesisKPIObservation]:
    merged = {(observation_key(item), item.source_object_hash): item for item in previous}
    retired = _superseded_versions(previous)
    for item in incoming:
        key = observation_key(item)
        if (key, item.source_object_hash) in retired:
            # An old capture replay cannot resurrect a superseded fact.
            continue
        if item.supersedes_object_hash:
            if item.availability != "OBSERVED":
                raise ValueError(
                    "unavailable observations cannot supersede verified economic facts"
                )
            prior_key = (key, item.supersedes_object_hash)
            if prior_key == (key, item.source_object_hash):
                raise ValueError("an economic fact cannot supersede itself")
            if prior_key not in merged and (key, item.source_object_hash) not in merged:
                raise ValueError("correction must name the prior version of this economic period")
            # Retain the version chain in this existing checkpoint, including A→B→C.
            retired.add(prior_key)
        if item.availability == "OBSERVED":
            same_fact = False
            for old_key, old in list(merged.items()):
                if observation_key(old) != key:
                    continue
                if old.availability != "OBSERVED":
                    merged.pop(old_key)
                elif observation_identity(old) == observation_identity(item):
                    same_fact = True
            if same_fact:
                continue
        previous_version = merged.get((key, item.source_object_hash))
        if (previous_version is not None and previous_version.availability == "OBSERVED"
                and item.availability != "OBSERVED"):
            continue
        merged[(key, item.source_object_hash)] = item
    return sorted(
        merged.values(), key=lambda item: (*observation_key(item), item.source_object_hash)
    )

def compare(value: float, comparison: KPIComparison, threshold: float) -> bool:
    return {
        KPIComparison.GE: value >= threshold,
        KPIComparison.LE: value <= threshold,
        KPIComparison.GT: value > threshold,
        KPIComparison.LT: value < threshold,
        KPIComparison.EQ: value == threshold,
    }[comparison]


def _standalone_period(item: ThesisKPIObservation, basis: str) -> bool:
    start, end = item.period_start, item.period_end
    if start is None or end is None:
        return False
    if basis == "SINGLE_YEAR":
        return start == date(end.year, 1, 1) and end == date(end.year, 12, 31)
    if basis == "SINGLE_QUARTER":
        month = ((end.month - 1) // 3) * 3 + 1
        last_month = month + 2
        return (
            start == date(end.year, month, 1)
            and end == date(end.year, last_month, calendar.monthrange(end.year, last_month)[1])
        )
    return True


def evaluate_rule(
    rule: CatalystKPIRule, observations: list[ThesisKPIObservation],
) -> tuple[str, list[ThesisKPIObservation]]:
    retired = _superseded_versions(observations)
    relevant = [
        item for item in observations if item.kpi_id == rule.kpi_id
        and (observation_key(item), item.source_object_hash) not in retired
    ]
    if not relevant:
        return "NOT_DISCLOSED", []
    by_period: dict[tuple[str, str, str], list[ThesisKPIObservation]] = {}
    for item in relevant:
        by_period.setdefault(observation_key(item), []).append(item)
    groups = [items for _, items in sorted(by_period.items())][-rule.consecutive_periods:]
    if len(groups) != rule.consecutive_periods:
        return "INSUFFICIENT_PERIODS", []
    window = []
    for group in groups:
        usable = [item for item in group if item.availability == "OBSERVED"]
        if not usable:
            return max(group, key=lambda item: item.observed_at).availability, []
        if rule.rule_version is not None and any(
            item.rule_version != rule.rule_version or item.unit != rule.unit
            or item.period_basis != rule.period_basis
            or not _standalone_period(item, rule.period_basis or "")
            for item in usable
        ):
            return "INCOMPARABLE_PERIOD_OR_UNIT", []
        if len({content_hash(observation_identity(item)) for item in usable}) > 1:
            return "CONFLICTED_VERSION", []
        window.append(usable[-1])
    if rule.consecutive_periods > 1 and any(
        left.period_end is None or right.period_start != left.period_end + timedelta(days=1)
        for left, right in zip(window, window[1:], strict=False)
    ):
        return "NONCONSECUTIVE_PERIODS", []
    passed = all(
        item.value is not None and compare(item.value, rule.comparison, rule.threshold)
        for item in window
    )
    return ("TRIGGERED" if passed else "NOT_TRIGGERED"), window


def registered_fact(payload: dict[str, Any], path: str) -> tuple[Any, dict[str, Any]]:
    current: Any = payload
    parent = payload
    for part in path.split("."):
        parent = current
        if isinstance(current, list) and part.isdigit():
            current = current[int(part)]
        elif isinstance(current, dict):
            current = current[part]
        else:
            raise ValueError("thesis fact path does not resolve to a registered field")
    if not isinstance(parent, dict):
        raise ValueError("thesis field must carry comparable fact metadata")
    return current, parent


def validate_fact_binding(
    observation: ThesisKPIObservation, payload: dict[str, Any], path: str,
    *, company_id: str,
) -> None:
    value, parent = registered_fact(payload, path)
    metadata = {**payload, **parent}
    if observation.value is None or (
        isinstance(value, bool) and observation.unit != "BOOLEAN"
    ) or float(value) != observation.value:
        raise ValueError("thesis observation value differs from the registered source field")
    if str(metadata.get("company_id") or metadata.get("subject_id") or "") != company_id:
        raise ValueError("thesis observation source issuer mismatch")
    for key in ("unit", "period_basis", "period_start", "period_end"):
        expected = getattr(observation, key)
        if expected is None or str(metadata.get(key)) != str(expected):
            raise ValueError(f"thesis observation source {key} mismatch")
