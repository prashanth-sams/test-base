"""``test-base ingest`` — import a report into the local store.

The offline half of the pair. ``ingest`` writes straight to the local database;
``publish`` sends the same file to a remote server. They take the same options on
purpose, so moving a script from a laptop to CI is a one-word change.

Several files land in one run, all or nothing.
"""

from __future__ import annotations

import contextlib
import uuid
from pathlib import Path
from typing import Annotated

import typer

from test_base.cli.options import (
    BranchOption,
    CommitOption,
    ComponentOption,
    DatabaseUrlOption,
    DataDirOption,
    EnvironmentOption,
    FormatOption,
    ProjectOption,
    RunKeyOption,
    ShardOption,
    TeamOption,
    TestTypeOption,
    TriggerOption,
    exclusive_run,
    parse_shard,
    settings_from_cli,
    storage_location,
)
from test_base.cli.render import render_import_result
from test_base.domain.models import RunContext, TestType, TriggerType


def ingest(
    paths: Annotated[
        list[Path],
        typer.Argument(
            help="Report files to import. Several land in one run, all or nothing.",
            exists=True,
            dir_okay=False,
            readable=True,
        ),
    ],
    project: ProjectOption,
    team: TeamOption = None,
    component: ComponentOption = None,
    type: TestTypeOption = TestType.OTHER,
    trigger: TriggerOption = TriggerType.LOCAL,
    environment: EnvironmentOption = None,
    branch: BranchOption = None,
    commit: CommitOption = None,
    framework: Annotated[str | None, typer.Option("--framework")] = None,
    language: Annotated[str | None, typer.Option("--language")] = None,
    pipeline_id: Annotated[str | None, typer.Option("--pipeline-id")] = None,
    pipeline_url: Annotated[str | None, typer.Option("--pipeline-url")] = None,
    name: Annotated[str | None, typer.Option("--name", help="Human-readable run name.")] = None,
    tags: Annotated[str | None, typer.Option("--tags", help="Comma-separated tags.")] = None,
    run_id: Annotated[
        uuid.UUID | None,
        typer.Option("--run-id", help="Import into an existing run instead of a new one."),
    ] = None,
    run_key: RunKeyOption = None,
    shard: ShardOption = None,
    format: FormatOption = None,
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
) -> None:
    """Import report files into the local store."""
    from test_base.service.imports import ImportRequest, ImportService, ImportUpload
    from test_base.service.runtime import create_context

    exclusive_run(run_id, run_key)
    shard_ref = parse_shard(shard)
    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        service = ImportService(context)
        request = ImportRequest(
            project_key=project,
            run_id=run_id,
            name=name,
            team=team,
            component=component,
            test_type=type,
            trigger=trigger,
            context=RunContext(
                framework=framework,
                language=language,
                environment=environment,
                branch=branch,
                commit_sha=commit,
                pipeline_id=pipeline_id,
                pipeline_url=pipeline_url,
            ),
            tags=[tag.strip() for tag in (tags or "").split(",") if tag.strip()],
            explicit_format=format,
            source="urn:test-base:cli-ingest",
            run_key=run_key,
            shard=shard_ref,
        )
        with contextlib.ExitStack() as stack:
            uploads = [
                ImportUpload(stack.enter_context(path.open("rb")), filename=path.name)
                for path in paths
            ]
            result = service.import_files(uploads, request)
    finally:
        context.close()

    render_import_result(result, json_output=json_output, destination=storage_location(settings))
