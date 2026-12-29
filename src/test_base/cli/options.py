"""Options shared by more than one command, and the settings overlay they build.

Kept together so that ``--project`` means the same thing, and reads the same in
``--help``, whichever command you type it after. The function at the bottom is
the only place CLI flags are allowed to become :class:`~test_base.config.Settings`
— flags override the environment, the environment overrides the ``.env`` file,
and nothing else may reorder that.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any

import typer

from test_base.config import Settings, get_settings
from test_base.domain.models import ShardRef, TestType, TriggerType
from test_base.errors import ConfigurationError, error_for

__all__ = [
    "BranchOption",
    "CommitOption",
    "ComponentOption",
    "DataDirOption",
    "DatabaseUrlOption",
    "EnvironmentOption",
    "FormatOption",
    "ProjectOption",
    "TeamOption",
    "TestTypeOption",
    "TriggerOption",
    "read_optional_token",
    "read_token",
    "remote_errors",
    "settings_from_cli",
    "storage_location",
]

ProjectOption = Annotated[
    str, typer.Option("--project", "-p", help="Project key, e.g. payments-api.")
]
TeamOption = Annotated[str | None, typer.Option("--team", help="Team that owns this run.")]
ComponentOption = Annotated[
    str | None, typer.Option("--component", help="Component or service under test.")
]
TestTypeOption = Annotated[
    TestType, typer.Option("--type", help="Test type.", case_sensitive=False)
]
TriggerOption = Annotated[
    TriggerType, typer.Option("--trigger", help="What caused this run.", case_sensitive=False)
]
EnvironmentOption = Annotated[
    str | None, typer.Option("--environment", "--env", help="Environment the tests ran against.")
]
BranchOption = Annotated[str | None, typer.Option("--branch", help="Source branch.")]
CommitOption = Annotated[str | None, typer.Option("--commit", help="Commit SHA.")]
ShardOption = Annotated[
    str | None,
    typer.Option(
        "--shard",
        help="This job's slice of a sharded run, as INDEX/TOTAL (e.g. 2/4). The run stays "
        "running until every shard has published.",
    ),
]
RunKeyOption = Annotated[
    str | None,
    typer.Option(
        "--run-key",
        help="Name of the CI run, e.g. $GITHUB_RUN_ID. Every job that publishes with the same "
        "key and project lands in the same run — no run id to generate and hand around.",
    ),
]


def parse_shard(value: str | None) -> ShardRef | None:
    """``--shard 2/4`` as a :class:`ShardRef`; a typo is a usage error, not a traceback."""
    if value is None:
        return None
    try:
        return ShardRef.parse(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--shard") from exc


def exclusive_run(run_id: object, run_key: str | None) -> None:
    """``--run-id`` and ``--run-key`` both name the run; refuse being told twice."""
    if run_id is not None and run_key is not None:
        raise typer.BadParameter("give --run-id or --run-key, not both", param_hint="--run-key")


FormatOption = Annotated[
    str | None,
    typer.Option(
        "--format",
        "-f",
        help="Force a report adapter by name instead of auto-detecting. See `test-base formats`.",
    ),
]
DataDirOption = Annotated[
    Path | None,
    typer.Option(
        "--data-dir",
        help="Where Test Base keeps its database and artifacts.",
        envvar="TEST_BASE_DATA_DIR",
    ),
]
#: No ``envvar=`` on purpose. TEST_BASE_DATABASE_URL is read by Settings, where it
#: may carry a password; routing it through this option would put it under the
#: command-line password check below, which exists for the command line only.
DatabaseUrlOption = Annotated[
    str | None,
    typer.Option(
        "--database-url",
        help=(
            "Database to use: postgresql://user@host:5432/dbname, or a sqlite:/// path. "
            "Defaults to TEST_BASE_DATABASE_URL, else SQLite in the data directory. "
            "No passwords here — put those in TEST_BASE_DATABASE_URL or PGPASSWORD."
        ),
        show_default=False,
    ),
]


def read_token(token_env: str | None, token_file: Path | None) -> str | None:
    """Resolve a token from an environment variable or a file. Never from a flag.

    A token passed as ``--token secret`` is visible in shell history and in
    ``ps`` to every other user on the machine, and CI systems routinely echo the
    command they are about to run. There is deliberately no such flag.
    """
    if token_file is not None:
        if not token_file.is_file():
            raise ConfigurationError(f"token file {token_file} does not exist")
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise ConfigurationError(f"token file {token_file} is empty")
        return token
    if token_env:
        token = os.environ.get(token_env, "").strip()
        if not token:
            raise ConfigurationError(
                f"environment variable {token_env} is not set or is empty; "
                f"export it before running, or use --token-file"
            )
        return token
    return None


def read_optional_token(
    token_env: str | None, token_file: Path | None, *, default_env: str
) -> str | None:
    """A token if one was given; ``None`` when only the default variable was named and is unset.

    An unauthenticated local server is the normal development case, so the
    default variable being empty is not an error. Naming a file, or a variable
    of your own, and then leaving it empty is — that is a typo, and it would
    otherwise surface as a 401 that reads like the server's fault.
    """
    try:
        return read_token(token_env, token_file)
    except ConfigurationError:
        if token_file is not None or token_env not in (None, default_env):
            raise
        return None


@contextlib.contextmanager
def remote_errors() -> Iterator[None]:
    """Give a failed request to a Test Base server the exit code its reason has.

    The SDK raises its own ``TestBaseClientError``, which carries the error code
    the server sent. Translated into the taxonomy here, a rejected token exits
    5 and an unreachable server 75 — the codes they exit with locally — instead
    of escaping as a traceback and exit 1, which ``test-base gate check`` uses
    for "the gate failed".
    """
    from test_base.sdk import TestBaseClientError

    try:
        yield
    except TestBaseClientError as exc:
        raise error_for(exc.code, exc.status_code, str(exc), exc.detail) from exc


def _refuse_inline_password(url: str) -> None:
    """A database password on the command line is a token on the command line.

    Same reasoning as :func:`read_token`: ``ps`` shows it to every user on the
    machine, shell history keeps it, and CI logs echo it. The environment and
    libpq's own password sources are where it belongs.
    """
    from urllib.parse import urlsplit

    try:
        password = urlsplit(url).password
    except ValueError:
        password = None
    if password:
        raise ConfigurationError(
            "--database-url must not contain a password: a command line is visible to every "
            "user on this machine and is kept in shell history. Set the whole URL in "
            "TEST_BASE_DATABASE_URL instead, or leave the password out of the URL and provide "
            "it with PGPASSWORD or a ~/.pgpass entry."
        )


def settings_from_cli(**overrides: Any) -> Settings:
    """Build settings with CLI flags layered on top of the environment."""
    supplied = {key: value for key, value in overrides.items() if value is not None}
    if "database_url" in supplied:
        _refuse_inline_password(str(supplied["database_url"]))
    if not supplied:
        return get_settings()
    base = get_settings().model_dump()
    base.update(supplied)
    return Settings(**base)


def storage_location(settings: Settings) -> str:
    """Where results went, for a ``stored in …`` line: a directory, or a masked URL."""
    if settings.database_backend == "sqlite":
        return str(settings.data_dir)
    from test_base.storage.db import describe_database_url

    return describe_database_url(settings.resolved_database_url)
