"""``test-base token`` — issue, list and revoke tokens, or hash one for the environment.

::

    test-base token create                  a token and the hash to put in the environment
    test-base token create --name ci-pay    a token kept in the token store (ADR-0006 D2)
    test-base token list                    every token, stored and configured
    test-base token revoke ci-pay           stop a stored token working, at once
    test-base token hash                    hash a token you already have

Test Base keeps only hashes, so ``create`` is the only moment a token exists in
plaintext. It prints it once and never writes it to disk; a lost token is
revoked and replaced, never recovered.

Two homes for a token, and ``--name`` chooses. **Without it** you get a token
and a hash for ``TEST_BASE_API_TOKEN_HASHES``, exactly as before the token store
existed; revoking it means editing the environment and restarting. **With it**
the token is kept in the database the server uses — this command writes there
directly, like ``prune``, so run it where the server runs — and can carry roles,
projects and an expiry, show when it was last used, and be revoked without a
restart.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from test_base.cli.options import DatabaseUrlOption, DataDirOption, settings_from_cli
from test_base.credentials import generate_token, hash_token
from test_base.domain.access import (
    ADMIN_GRANTS,
    ALL_PROJECTS,
    WRITE_GRANTS,
    Grant,
    IssuedToken,
    Role,
    TokenInfo,
    project_pattern,
)

app = typer.Typer(no_args_is_help=True, help="Issue, list and revoke API tokens.")

_ROLES = ", ".join(role.value for role in Role if role is not Role.ADMIN)

JsonOption = Annotated[bool, typer.Option("--json", help="Print the answer as JSON.")]


@app.command("create")
def create(
    label: Annotated[str, typer.Option("--label", help="A note for your own records.")] = "ci",
    admin: Annotated[
        bool,
        typer.Option(
            "--admin",
            help="An administrator token, which may delete data. Separate from "
            "publisher tokens on purpose.",
        ),
    ] = False,
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            help="Keep the token in the token store under this name, so it can be listed, "
            "limited, expired and revoked without a restart.",
        ),
    ] = None,
    role: Annotated[
        list[str] | None,
        typer.Option(
            "--role",
            help=f"What the stored token may do: {_ROLES}. Repeatable. "
            "Default: publish and triage.",
        ),
    ] = None,
    project: Annotated[
        list[str] | None,
        typer.Option(
            "--project",
            "-p",
            help="Limit the stored token to these projects: a key, or a prefix ending in * "
            "(payments-*). Repeatable. Default: every project.",
        ),
    ] = None,
    expires: Annotated[
        str | None,
        typer.Option(
            "--expires", help="Stop working after this long: 12h, 90d, 2w, 6m, 1y. Default: never."
        ),
    ] = None,
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
    json_output: JsonOption = False,
) -> None:
    """Create a token: for the environment, or — with ``--name`` — for the token store.

    ``--admin`` produces a token for the retention endpoints, the token store and
    changing quality gates. Without ``--name`` it is a *different* list on the
    server (``TEST_BASE_ADMIN_TOKEN_HASHES``) because the publisher token lives
    in every repository's CI settings and gets copied between projects: a
    credential that can post a test result must not also be able to delete a
    year of them (ADR-0002 D8).
    """
    if name is None:
        if role or project or expires:
            raise typer.BadParameter(
                "roles, projects and an expiry belong to a stored token; add --name",
                param_hint="--name",
            )
        _create_for_environment(label=label, admin=admin)
        return
    _create_stored(
        name,
        grants=_grants(admin=admin, roles=role or [], projects=project or []),
        expires=expires,
        data_dir=data_dir,
        database_url=database_url,
        json_output=json_output,
    )


def _grants(*, admin: bool, roles: list[str], projects: list[str]) -> tuple[Grant, ...]:
    """The grants the flags ask for: every role on every project pattern given."""
    if admin:
        if roles or projects:
            raise typer.BadParameter(
                "an admin token holds every role on every project; drop --role and --project",
                param_hint="--admin",
            )
        return ADMIN_GRANTS
    try:
        patterns = [project_pattern(item) for item in projects] or [ALL_PROJECTS]
        chosen = [Role(item.strip().lower()) for item in roles]
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc
    if Role.ADMIN in chosen:
        raise typer.BadParameter("use --admin for an administrator token", param_hint="--role")
    if not chosen:
        if patterns == [ALL_PROJECTS]:
            return WRITE_GRANTS
        chosen = [Role.PUBLISH, Role.TRIAGE]
    return tuple(Grant(role=item, project=pattern) for item in chosen for pattern in patterns)


def _create_for_environment(*, label: str, admin: bool) -> None:
    token = generate_token()
    digest = hash_token(token)
    variable = "TEST_BASE_ADMIN_TOKEN_HASHES" if admin else "TEST_BASE_API_TOKEN_HASHES"

    typer.echo()
    typer.secho(
        f"  {'Administrator token' if admin else 'Token'} (shown once — copy it now)", bold=True
    )
    typer.secho(f"  {token}", fg=typer.colors.GREEN, bold=True)
    typer.echo()
    typer.secho("  Configure the server with the hash, not the token:", bold=True)
    typer.secho(f'  export {variable}="{digest}"', fg=typer.colors.CYAN)
    typer.echo()
    if admin:
        typer.secho("  This token may delete data:", bold=True)
        typer.secho(
            "  It unlocks the Settings page in the dashboard, the /retention endpoints, the "
            "token store and changing quality gates. Keep it out of CI.",
            fg=typer.colors.YELLOW,
        )
    else:
        typer.secho("  Publishers use the token itself:", bold=True)
        typer.secho(f'  export TEST_BASE_TOKEN="{token}"   # label: {label}', fg=typer.colors.CYAN)
        typer.secho(
            "  test-base publish results.xml --url https://… --project p"
            " --token-env TEST_BASE_TOKEN",
            fg=typer.colors.BRIGHT_BLACK,
        )
    typer.echo()
    typer.secho(
        "  Test Base keeps only the hash. Nothing can recover this token from the server.",
        fg=typer.colors.BRIGHT_BLACK,
    )
    typer.secho(
        "  To revoke it without a restart, issue a stored one instead: token create --name …",
        fg=typer.colors.BRIGHT_BLACK,
    )
    typer.echo()


def _create_stored(
    name: str,
    *,
    grants: tuple[Grant, ...],
    expires: str | None,
    data_dir: Path | None,
    database_url: str | None,
    json_output: bool,
) -> None:
    from test_base.domain.models import utcnow
    from test_base.service.access import TokenService, stored_tokens_turn_auth_on
    from test_base.service.audit import cli_caller
    from test_base.service.retention import parse_duration
    from test_base.service.runtime import create_context

    expires_at = utcnow() + parse_duration(expires) if expires else None
    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        # On already — by a token in the environment or one stored earlier — is
        # not this token's doing, and saying so would send someone hunting.
        was_on = settings.auth_enabled or stored_tokens_turn_auth_on(context)
        issued = TokenService(context, cli_caller()).issue(name, grants, expires_at=expires_at)
        now_on = stored_tokens_turn_auth_on(context)
    finally:
        context.close()
    if json_output:
        typer.echo(issued.model_dump_json(indent=2))
        return
    _render_issued(issued, turns_auth_on=now_on and not was_on)


def _render_issued(issued: IssuedToken, *, turns_auth_on: bool) -> None:
    info = issued.info
    typer.echo()
    typer.secho(f"  Token {info.name} (shown once — copy it now)", bold=True)
    typer.secho(f"  {issued.token}", fg=typer.colors.GREEN, bold=True)
    typer.echo()
    _row("id", info.id)
    _row("may", "; ".join(grant.describe() for grant in info.grants))
    _row("expires", _when(info.expires_at) if info.expires_at else "never")
    typer.echo()
    if Role.ADMIN in {grant.role for grant in info.grants}:
        typer.secho(
            "  This token may delete data and manage tokens. Keep it out of CI.",
            fg=typer.colors.YELLOW,
        )
    else:
        typer.secho("  Publishers use the token itself:", bold=True)
        typer.secho(f'  export TEST_BASE_TOKEN="{issued.token}"', fg=typer.colors.CYAN)
    if turns_auth_on:
        typer.echo()
        typer.secho(
            "  Authentication is now on for this server: publishing needs a token. A server "
            "already running without tokens starts requiring them when it restarts.",
            fg=typer.colors.YELLOW,
        )
    typer.echo()
    typer.secho(
        f"  Revoke it at any time — no restart: test-base token revoke {info.name}",
        fg=typer.colors.BRIGHT_BLACK,
    )
    typer.echo()


@app.command("list")
def list_tokens(
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
    json_output: JsonOption = False,
) -> None:
    """Every token: the stored ones, revoked included, then those in the environment."""
    from test_base.service.access import TokenService
    from test_base.service.audit import cli_caller
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        tokens = TokenService(context, cli_caller()).list().tokens
    finally:
        context.close()
    if json_output:
        typer.echo(json.dumps([token.model_dump(mode="json") for token in tokens], indent=2))
        return
    if not tokens:
        typer.echo()
        typer.echo("  No tokens. Publishing needs none until one exists:")
        typer.secho("  test-base token create --name ci", fg=typer.colors.CYAN)
        typer.echo()
        return
    typer.echo()
    for token in tokens:
        _render_token(token)
    typer.echo()


def _render_token(token: TokenInfo) -> None:
    colour = {"active": typer.colors.GREEN, "expired": typer.colors.YELLOW}.get(
        token.state, typer.colors.RED
    )
    source = "" if token.source == "stored" else "  (environment)"
    typer.secho(f"  {token.name}", bold=True, nl=False)
    typer.secho(f"  {token.state}", fg=colour, nl=False)
    typer.secho(source, fg=typer.colors.BRIGHT_BLACK)
    if token.source == "stored":
        _row("id", token.id)
    _row("may", "; ".join(grant.describe() for grant in token.grants) or "nothing")
    if token.created_at:
        by = f" by {token.created_by}" if token.created_by else ""
        _row("created", f"{_when(token.created_at)}{by}")
    if token.expires_at:
        _row("expires", _when(token.expires_at))
    if token.revoked_at:
        _row("revoked", _when(token.revoked_at))
    _row("last used", _when(token.last_used_at) if token.last_used_at else "not yet seen")


@app.command("revoke")
def revoke(
    token: Annotated[str, typer.Argument(help="The stored token's name or id.")],
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
    json_output: JsonOption = False,
) -> None:
    """Stop a stored token working. It is refused from the next request, no restart."""
    from test_base.service.access import TokenService
    from test_base.service.audit import cli_caller
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        info = TokenService(context, cli_caller()).revoke(token)
    finally:
        context.close()
    if json_output:
        typer.echo(info.model_dump_json(indent=2))
        return
    typer.echo()
    typer.secho(f"  revoked  {info.name} ({info.id})", fg=typer.colors.GREEN)
    typer.secho(
        "  Requests carrying it are refused from now on. Its history stays in the audit log.",
        fg=typer.colors.BRIGHT_BLACK,
    )
    typer.echo()


@app.command("hash")
def hash_command(
    token_env: Annotated[
        str,
        typer.Option("--token-env", help="Environment variable holding the token to hash."),
    ] = "TEST_BASE_TOKEN",  # noqa: S107 - the NAME of a variable, not a token
) -> None:
    """Hash an existing token so it can be configured on a server.

    Reads from the environment rather than an argument, for the same reason
    ``publish`` does: an argument is world-readable in ``ps`` and lands in shell
    history.
    """
    token = os.environ.get(token_env, "").strip()
    if not token:
        typer.secho(
            f"  environment variable {token_env} is not set or is empty",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    typer.echo(hash_token(token))


def _row(key: str, value: str) -> None:
    typer.secho(f"    {key:<10}", fg=typer.colors.BRIGHT_BLACK, nl=False)
    typer.echo(f" {value}")


def _when(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value else "—"
