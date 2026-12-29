"""``test-base access`` — grants for people and groups, on the host (ADR-0006 D10).

::

    test-base access list
    test-base access grant group:payments-qa triage --project 'payments-*'
    test-base access grant user:alice@example.com maintain --project payments-api
    test-base access revoke group:payments-qa triage --project 'payments-*'

People are named by the reverse proxy that signs them in
(``TEST_BASE_IDENTITY_HEADER``), groups by its groups header
(``TEST_BASE_IDENTITY_GROUPS_HEADER``). A grant here is what such a person may
do; ``TEST_BASE_DEFAULT_PERSON_ROLE`` is what everyone signed in may do without
one. Tokens carry their own grants, fixed when they are issued — see
``test-base token``.

These write the database the server uses directly, like ``prune``; every change
lands in the audit log as ``access.granted`` or ``access.removed``.
"""

from __future__ import annotations

from typing import Annotated

import typer

from test_base.cli.options import DatabaseUrlOption, DataDirOption, settings_from_cli
from test_base.domain.access import Role

app = typer.Typer(no_args_is_help=True, help="Grant people and groups roles on projects.")

SubjectArgument = Annotated[
    str, typer.Argument(help="user:<login> as the proxy names them, or group:<name>.")
]
RoleArgument = Annotated[Role, typer.Argument(help="read, publish, triage, maintain or admin.")]
ProjectOption = Annotated[
    str,
    typer.Option("--project", "-p", help="A project key, a prefix ending in * (payments-*), or *."),
]


@app.command("list")
def list_grants(
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
) -> None:
    """Every grant held by a person or a group."""
    from test_base.service.access import GrantService
    from test_base.service.audit import cli_caller
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        grants = GrantService(context, cli_caller()).list()
    finally:
        context.close()
    typer.echo()
    if not grants:
        typer.echo("  No grants for people or groups.")
        default = settings.default_person_role
        typer.secho(
            f"  Anyone the proxy signs in may: {default if default != 'none' else 'nothing'} "
            "(TEST_BASE_DEFAULT_PERSON_ROLE).",
            fg=typer.colors.BRIGHT_BLACK,
        )
        typer.echo()
        return
    for grant in grants:
        where = "every project" if grant.project == "*" else grant.project
        typer.secho(f"  {grant.subject:<40}", bold=True, nl=False)
        typer.echo(f" {grant.role} on {where}" if grant.role != "admin" else " admin")
    typer.echo()


@app.command("grant")
def grant(
    subject: SubjectArgument,
    role: RoleArgument,
    project: ProjectOption = "*",
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
) -> None:
    """Grant a person or a group a role on some projects."""
    from test_base.service.access import GrantService
    from test_base.service.audit import cli_caller
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        added = GrantService(context, cli_caller()).grant(subject, role, project)
    finally:
        context.close()
    typer.echo()
    typer.secho(
        f"  {'granted' if added else 'already held'}  {subject} {role.value} on {project}",
        fg=typer.colors.GREEN if added else typer.colors.BRIGHT_BLACK,
    )
    typer.echo()


@app.command("revoke")
def revoke(
    subject: SubjectArgument,
    role: RoleArgument,
    project: ProjectOption = "*",
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
) -> None:
    """Take a grant back from a person or a group."""
    from test_base.service.access import GrantService
    from test_base.service.audit import cli_caller
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        removed = GrantService(context, cli_caller()).remove(subject, role, project)
    finally:
        context.close()
    typer.echo()
    typer.secho(
        f"  {'removed' if removed else 'not held'}  {subject} {role.value} on {project}",
        fg=typer.colors.GREEN if removed else typer.colors.BRIGHT_BLACK,
    )
    typer.echo()
