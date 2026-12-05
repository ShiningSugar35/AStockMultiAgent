"""CLI surface for durable research-team orchestration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from pydantic import BaseModel, ValidationError

from astock.research.industry_archetypes import IndustryResearchRegistry
from astock.research.industry_methodologies import IndustryMethodologyRegistry
from astock.research.role_context import RoleFieldError, parse_role_submission
from astock.research.team import ResearchTeamService
from astock.schemas.research_team import (
    FullResearchInputReadinessRequest,
    ResearchCoverageRequest,
    ResearchExecutionBackend,
    ResearchRoleOutput,
    ResearchRoleResult,
    ResearchTeamDepth,
)


def _submit[ModelT: BaseModel](
    path: Path, model: type[ModelT], register: Callable[[ModelT], dict[str, object]],
    emit: Callable[[Any], None],
) -> None:
    try:
        request, repairs = parse_role_submission(path.read_text(encoding="utf-8"), model)
        receipt = register(request)
    except ValidationError as exc:
        issues = [
            {"location": list(issue["loc"]), "reason": issue["msg"]}
            for issue in exc.errors(include_input=False, include_url=False)
        ]
    except RoleFieldError as exc:
        issues = [{"location": [exc.location], "reason": str(exc)}]
    except ValueError as exc:
        issues = [{"location": [model.__name__], "reason": str(exc)}]
    else:
        emit({**receipt, "format_repairs": repairs} if repairs else receipt)
        return
    emit({"status": "REVIEW_REQUIRED", "issues": issues})
    raise typer.Exit(code=3)


def register_research_team_commands(
    app: typer.Typer,
    services: Callable[[], tuple[Any, Any, Any]],
    emit: Callable[[Any], None],
) -> None:
    """Register full-market team planning, durable role results, and recommendation gates."""

    def team() -> ResearchTeamService:
        paths, state, objects = services()
        return ResearchTeamService(
            project_root=paths.root,
            state=state,
            objects=objects,
        )

    def industry_registry() -> IndustryResearchRegistry:
        paths, _, _ = services()
        return IndustryResearchRegistry.load(
            paths.root / "configs" / "industry_research_archetypes.yaml"
        )

    def industry_methodology_registry() -> IndustryMethodologyRegistry:
        paths, _, _ = services()
        return IndustryMethodologyRegistry.load(
            paths.root / "configs" / "industry_methodologies.yaml",
            archetypes=industry_registry(),
        )

    @app.command("research-runtime-profile")
    def research_runtime_profile() -> None:
        emit(team().runtime_profile())

    @app.command("research-team-schema")
    def research_team_schema() -> None:
        emit(
            {
                "role_output": ResearchRoleOutput.model_json_schema(),
                "role_result": ResearchRoleResult.model_json_schema(),
                "recommendation_readiness_request": (
                    FullResearchInputReadinessRequest.model_json_schema()
                ),
                "research_coverage_request": ResearchCoverageRequest.model_json_schema(),
            }
        )

    @app.command("industry-research-archetypes")
    def industry_research_archetypes() -> None:
        emit(industry_registry().inventory())

    @app.command("industry-research-resolve")
    def industry_research_resolve(query: Annotated[str, typer.Argument()]) -> None:
        emit(industry_registry().resolve(query))

    @app.command("industry-research-methodologies")
    def industry_research_methodologies() -> None:
        emit(industry_methodology_registry().inventory())

    @app.command("industry-research-methodology")
    def industry_research_methodology(query: Annotated[str, typer.Argument()]) -> None:
        emit(industry_methodology_registry().resolve(query))

    @app.command("research-team-plan")
    def research_team_plan(
        as_of: Annotated[str | None, typer.Option("--as-of")] = None,
        backend: Annotated[ResearchExecutionBackend | None, typer.Option()] = None,
        depth: Annotated[ResearchTeamDepth, typer.Option()] = ResearchTeamDepth.INSTITUTIONAL,
    ) -> None:
        timestamp = datetime.fromisoformat(as_of) if as_of else datetime.now(UTC)
        emit(team().create_full_market_plan(as_of=timestamp, backend=backend, depth=depth))

    @app.command("research-team-company-plan")
    def research_team_company_plan(
        company_id: Annotated[str, typer.Argument()],
        acquisition_report_artifact_id: Annotated[str, typer.Argument()],
        as_of: Annotated[str | None, typer.Option("--as-of")] = None,
        backend: Annotated[ResearchExecutionBackend | None, typer.Option()] = None,
        depth: Annotated[ResearchTeamDepth, typer.Option()] = ResearchTeamDepth.INSTITUTIONAL,
    ) -> None:
        timestamp = datetime.fromisoformat(as_of) if as_of else datetime.now(UTC)
        emit(
            team().create_company_plan(
                company_id=company_id,
                acquisition_report_artifact_id=acquisition_report_artifact_id,
                as_of=timestamp,
                backend=backend,
                depth=depth,
            )
        )

    @app.command("research-coverage-score")
    def research_coverage_score(
        request_file: Annotated[
            Path,
            typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True),
        ],
    ) -> None:
        request = ResearchCoverageRequest.model_validate_json(
            request_file.read_text(encoding="utf-8")
        )
        emit(team().evaluate_coverage(request))

    @app.command("research-team-status")
    def research_team_status(plan_id: Annotated[str, typer.Argument()]) -> None:
        emit(team().status(plan_id))

    @app.command("research-team-task-context")
    def research_team_task_context(
        plan_id: Annotated[str, typer.Argument()], task_id: Annotated[str, typer.Argument()],
        page: Annotated[int, typer.Option(min=0)] = 0,
        evidence_id: Annotated[str | None, typer.Option()] = None,
        offset: Annotated[int | None, typer.Option(min=0)] = None,
        literal_query: Annotated[str | None, typer.Option()] = None,
        include_method: Annotated[bool, typer.Option("--include-method")] = False,
        member_artifact_id: Annotated[str | None, typer.Option()] = None,
        output_artifact_id: Annotated[str | None, typer.Option()] = None,
        output_page: Annotated[int, typer.Option(min=0)] = 0,
        member_page: Annotated[int, typer.Option(min=0)] = 0,
    ) -> None:
        emit(team().task_context(
            plan_id, task_id, page=page, evidence_id=evidence_id, offset=offset,
            include_method=include_method, member_artifact_id=member_artifact_id,
            literal_query=literal_query,
            output_artifact_id=output_artifact_id, output_page=output_page, member_page=member_page,
        ))

    _register_reviewer_commands(app, team, emit)

    @app.command("research-team-role-output")
    def research_team_role_output(
        request_file: Annotated[
            Path,
            typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True),
        ],
    ) -> None:
        _submit(request_file, ResearchRoleOutput, team().register_role_output, emit)

    @app.command("research-team-task-result")
    def research_team_task_result(
        request_file: Annotated[
            Path,
            typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True),
        ],
    ) -> None:
        _submit(request_file, ResearchRoleResult, team().register_role_result, emit)

    @app.command("research-full-research-readiness")
    def research_full_research_readiness(
        request_file: Annotated[
            Path,
            typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True),
        ],
    ) -> None:
        request = FullResearchInputReadinessRequest.model_validate_json(
            request_file.read_text(encoding="utf-8")
        )
        report = team().evaluate_readiness(request)
        emit(report)
        if not report.full_research_input_ready:
            raise typer.Exit(code=3)


def _register_reviewer_commands(
    app: typer.Typer,
    team: Callable[[], ResearchTeamService],
    emit: Callable[[Any], None],
) -> None:
    """Keep the bounded reviewer transport separate from role/task registration."""

    @app.command("research-team-reviewer-prepare")
    def research_team_reviewer_prepare(plan_id: Annotated[str, typer.Argument()]) -> None:
        """Reserve at most one optional host review; no model is called here."""
        emit(team().run_dispute_reviewer(plan_id))

    @app.command("research-team-reviewer-complete")
    def research_team_reviewer_complete(
        input_artifact_id: Annotated[str, typer.Argument()],
        operation_id: Annotated[str, typer.Option()],
        input_hash: Annotated[str, typer.Option()],
        response_file: Annotated[
            Path, typer.Argument(exists=True, file_okay=True, dir_okay=False, readable=True)
        ],
    ) -> None:
        if response_file.stat().st_size > 65536:
            raise typer.BadParameter("reviewer response exceeds bounded input")
        emit(team().complete_dispute_reviewer(
            input_artifact_id, operation_id=operation_id, input_hash=input_hash,
            response=response_file.read_text(encoding="utf-8"),
        ))


__all__ = ["register_research_team_commands"]

