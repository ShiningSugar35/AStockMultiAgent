"""CLI registration for Phase 11 prospective trial and statistics governance."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

import typer

from astock.schemas.prospective import ProspectiveTrialRecordRequest
from astock.shadow.config import load_shadow_evaluation_policy
from astock.shadow.governance import ProspectiveGovernanceService


def register_prospective_governance_commands(
    app: typer.Typer,
    services: Callable[[], tuple[Any, Any, Any]],
    emit: Callable[[Any], None],
) -> None:
    """Attach Phase 11 all-trials and independence-governance commands."""

    def service() -> ProspectiveGovernanceService:
        paths, state, objects = services()
        policy = load_shadow_evaluation_policy(paths.root / "configs" / "shadow_evaluation.yaml")
        return ProspectiveGovernanceService(state, objects, policy)

    @app.command("prospective-governance-register")
    def prospective_governance_register(
        study_id: Annotated[str, typer.Argument()],
    ) -> None:
        emit(service().register_default_config(study_id))

    @app.command("prospective-trial-register")
    def prospective_trial_register(
        request_file: Annotated[Path, typer.Argument()],
    ) -> None:
        request = ProspectiveTrialRecordRequest.model_validate_json(
            request_file.read_text(encoding="utf-8")
        )
        emit(service().register_trial(request))

    @app.command("prospective-trials-report")
    def prospective_trials_report(study_id: Annotated[str, typer.Argument()]) -> None:
        emit(service().all_trials_report(study_id))

    @app.command("prospective-basket-study")
    def prospective_basket_study(
        study_id: Annotated[str, typer.Argument()],
        market_releases: Annotated[Path, typer.Argument()],
    ) -> None:
        from pydantic import TypeAdapter

        adapter = TypeAdapter(dict[str, dict[str, str]])
        releases = adapter.validate_json(market_releases.read_bytes())
        emit(service().basket_study(study_id, releases))

    @app.command("prospective-basket-compare")
    def prospective_basket_compare(
        trial_event_id: Annotated[str, typer.Argument()],
        market_releases: Annotated[Path, typer.Argument()],
    ) -> None:
        from pydantic import TypeAdapter

        from astock.schemas.prospective import ProspectiveTrialRecord
        from astock.shadow.basket import compare_registered_basket

        governance = service()
        row = governance.state.artifact_record(trial_event_id)
        if row is None or row["type"] != "ProspectiveTrialRecord":
            raise ValueError("comparison requires a registered trial")
        trial = ProspectiveTrialRecord.model_validate_json(
            governance.objects.get_bytes(str(row["object_hash"]))
        )
        if trial.trial_event_id != trial_event_id:
            raise ValueError("registered trial identity mismatch")
        ids = TypeAdapter(dict[str, str]).validate_json(market_releases.read_bytes())
        emit(compare_registered_basket(
            governance.state, governance.objects, trial, ids,
            as_of=governance.clock(), project_root=Path(__file__).resolve().parents[3],
        ))

    @app.command("prospective-selection-diagnostic")
    def prospective_selection_diagnostic(study_id: Annotated[str, typer.Argument()]) -> None:
        from astock.shadow.registered_trials import registered_search_diagnostic

        governance = service()
        emit(registered_search_diagnostic(
            governance.state, governance.objects, study_id, governance.clock(),
        ))

    @app.command("prospective-statistics-plan")
    def prospective_statistics_plan(study_id: Annotated[str, typer.Argument()]) -> None:
        emit(service().statistics_plan(study_id))

    @app.command("prospective-governance-audit")
    def prospective_governance_audit(
        artifact_id: Annotated[str, typer.Argument()],
    ) -> None:
        result = service().audit(artifact_id)
        emit(result)
        if result["status"] != "PASS":
            raise typer.Exit(code=2)


__all__ = ["register_prospective_governance_commands"]
