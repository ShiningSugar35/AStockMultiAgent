"""Read a study's registered search history without rerunning a historical query."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import closing
from datetime import datetime
from typing import Any

from astock.core.object_store import ObjectStore
from astock.core.state import StateStore
from astock.experiments.market_evaluator import registered_training_panel
from astock.experiments.selection_seal import ExperimentRunUnavailable, RegisteredExperimentRun
from astock.experiments.validation import Budget, Plan, Policy, digest
from astock.shadow.governance import diagnose_selection_bias


def registered_search_diagnostic(
    state: StateStore, objects: ObjectStore, study_id: str, created_at: datetime,
) -> dict[str, Any]:
    """Include abandoned runs and unattempted selections in the coverage disclosure."""
    policy = Policy()
    budget = Budget(policy.max_cpu_seconds)
    findings: set[str] = set()
    counts: Counter[str] = Counter()
    attempted_candidates = 0
    panel: dict[str, list[float]] = {}
    runs: list[dict[str, Any]] = []
    comparison_basis = None
    raw_count = 0
    preregistered = True
    # Run identity is content addressed. Study identity is in the frozen manifest.
    # Never silently truncate the history and diagnose a surviving subset.
    with closing(state.connect()) as connection:
        rows = connection.execute(
            "SELECT artifact_id,object_hash FROM artifact_registry WHERE type=? "
            "ORDER BY artifact_id LIMIT ?", ("StrategyExperimentRun", policy.max_bars + 1),
        ).fetchall()
    if len(rows) > policy.max_bars:
        findings.add("RUN_INVENTORY_BUDGET_EXCEEDED")
        rows = []
    for artifact_id, object_hash in rows:
        budget.check()
        if objects.path_for(object_hash).stat().st_size > policy.max_artifact_bytes:
            findings.add("RUN_MANIFEST_SIZE_LIMIT")
            break
        manifest = json.loads(objects.get_bytes(object_hash))
        if manifest["plan"]["request"]["study_id"] != study_id:
            continue
        plan = Plan.model_validate(manifest["plan"])
        run = RegisteredExperimentRun(state, objects, plan, manifest["market_release_artifact_id"])
        if artifact_id != run.artifact_id or digest(manifest) != run.manifest_hash:
            raise ValueError("study run manifest identity mismatch")
        request = plan.request
        raw_count += len(request.candidates)
        preregistered &= (
            request.analysis_timing == "DECLARED_BEFORE_ANALYSIS" and bool(request.hypothesis)
        )
        window = plan.final_train
        basis = (request.benchmark_id, request.input_release_hash, request.executor_version,
                 request.timestamps[window.start:window.stop])
        if comparison_basis is None:
            comparison_basis = basis
        elif comparison_basis != basis:
            findings.add("INCOMPARABLE_DATES_BENCHMARK_OR_MARKET_RELEASE")
        summary: dict[str, Any] = {
            "run_artifact_id": artifact_id, "plan_hash": run.plan_hash,
            "candidate_count": len(request.candidates), "benchmark_id": request.benchmark_id,
            "input_release_hash": request.input_release_hash,
            "analysis_timing": request.analysis_timing,
        }
        runs.append(summary)
        try:
            report = run._replay(manifest, recover_recorded=False)
        except ExperimentRunUnavailable as error:
            inventory = run._inventory()
            attempts = inventory["attempts"]
            attempted_candidates += len({
                item["candidate_id"] for item in attempts if item["status"] != "NOT_ATTEMPTED"
            })
            summary["attempt_status_counts"] = dict(Counter(item["status"] for item in attempts))
            summary["status"] = error.report["experiment_status"]
            findings.add("REGISTERED_RUN_FAILED_OR_INCOMPLETE")
            continue
        training = [trial for trial in report["trials"] if trial["query"]["phase"] == "FINAL_TRAIN"]
        attempted_candidates += len(request.candidates)
        counts.update(trial["query"]["phase"] for trial in report["trials"])
        summary["status"] = "SUCCEEDED"
        work = raw_count * window.size * 70
        if raw_count > policy.max_candidates or work > policy.max_work_units:
            findings.add("DIAGNOSTIC_WORK_BUDGET_EXCEEDED")
            continue
        series = registered_training_panel(state, objects, plan, training)
        panel.update({artifact_id + "/" + name: values for name, values in series.items()})
    if not runs:
        findings.add("NO_REGISTERED_STUDY_RUN")
    if len(panel) != raw_count:
        findings.add("ALL_TRIAL_RETURN_PANEL_INCOMPLETE")
    if raw_count == 1 and not preregistered:
        findings.add("SINGLE_RULE_NOT_PREREGISTERED")
    diagnostic = None
    if not findings:
        # Raw-N is a conservative sensitivity, never an estimate of independence.
        winner = max(panel, key=lambda name: (sum(panel[name]) / len(panel[name]), name))
        diagnostic = diagnose_selection_bias(
            panel, selected_candidate=winner, effective_independent_trials=float(raw_count),
            return_frequency="DAILY",
            selection_metric="MEAN", created_at=created_at,
        )
    return {
        "study_id": study_id, "coverage": "REGISTERED_STUDY_RUNS_ONLY", "runs": runs,
        "planned_candidate_count": raw_count, "attempted_candidate_count": attempted_candidates,
        "completed_query_counts": dict(counts),
        "registered_series_count": len(panel), "frequency": "DAILY",
        "return_basis": "GROSS_MINUS_FEES_SLIPPAGE_AND_BENCHMARK",
        "status": "INSUFFICIENT_INPUT" if findings or raw_count > 1 else "NOT_APPLICABLE",
        "raw_n_sensitivity": diagnostic.model_dump(mode="json") if diagnostic else None,
        "finding_codes": sorted(
            findings | ({"EFFECTIVE_TRIAL_COUNT_UNKNOWN"} if raw_count > 1 else set())
        ),
        "pass_badge_allowed": False, "admission": "NOT_ADMITTED",
    }
