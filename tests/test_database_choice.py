"""Choosing the database: SQLite unless a PostgreSQL URL says otherwise.

None of these need a database server. They pin how the choice is made — the
URL forms accepted, what is refused and how loudly, and that a password never
reaches a banner, a log line or a command line.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from test_base.cli import app as cli_app
from test_base.config import DEFAULT_REDACTION_PATTERNS, Settings, normalize_database_url
from test_base.errors import ConfigurationError
from test_base.logging import Redactor
from test_base.storage import create_database
from test_base.storage.db import describe_database_url, why_unreachable

# ------------------------------------------------------------------ URLs


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgres://base:pw@db:5432/base", "postgresql+psycopg://base:pw@db:5432/base"),
        ("postgresql://base@db/base", "postgresql+psycopg://base@db/base"),
        ("PostgreSQL://base@db/base", "postgresql+psycopg://base@db/base"),
        ("  postgresql://base@db/base \n", "postgresql+psycopg://base@db/base"),
        # A driver someone chose on purpose is theirs to keep.
        ("postgresql+psycopg2://base@db/base", "postgresql+psycopg2://base@db/base"),
        ("sqlite:////var/lib/test-base/test-base.db", "sqlite:////var/lib/test-base/test-base.db"),
    ],
)
def test_urls_gain_the_shipped_driver(given: str, expected: str) -> None:
    assert normalize_database_url(given) == expected


def test_sqlite_is_the_default(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    assert settings.database_backend == "sqlite"
    assert settings.resolved_database_url.endswith("test-base.db")


def test_a_blank_url_still_means_sqlite(tmp_path: Path) -> None:
    """Compose passes `TEST_BASE_DATABASE_URL: ""` when an interpolated variable is unset."""
    assert Settings(data_dir=tmp_path, database_url="  ").database_backend == "sqlite"


def test_a_postgresql_url_selects_postgresql(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, database_url="postgres://base:pw@db/base")
    assert settings.database_backend == "postgresql"
    assert settings.resolved_database_url.startswith("postgresql+psycopg://")


def test_the_choice_is_read_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_BASE_DATABASE_URL", "postgresql://base@db/base")
    assert Settings(data_dir=tmp_path).database_backend == "postgresql"


# --------------------------------------------------------------- refusals


@pytest.mark.parametrize("url", ["mysql://base:pw@db/base", "mssql+pyodbc://base@db/base"])
def test_unsupported_backends_are_refused_by_name(tmp_path: Path, url: str) -> None:
    with pytest.raises(ConfigurationError, match="SQLite or PostgreSQL") as raised:
        create_database(Settings(data_dir=tmp_path, database_url=url))
    assert raised.value.exit_code == 78
    assert ":pw@" not in str(raised.value.detail), "the password leaked into the error"


def test_a_url_that_is_not_a_url_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="not a database URL"):
        create_database(Settings(data_dir=tmp_path, database_url="localhost:5432"))


def test_a_missing_driver_says_what_to_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stands in for `pip install test-base` without the `postgres` extra."""
    monkeypatch.setitem(sys.modules, "psycopg", None)
    with pytest.raises(ConfigurationError, match=r"pip install 'test-base\[postgres\]'"):
        create_database(Settings(data_dir=tmp_path, database_url="postgresql://base@db/base"))


# --------------------------------------------------------------- secrecy


def test_passwords_are_masked_wherever_the_url_is_shown() -> None:
    shown = describe_database_url("postgresql+psycopg://base:s3cret@db:5432/base")
    assert shown == "postgresql+psycopg://base:***@db:5432/base"


@pytest.mark.parametrize(
    "path",
    [
        r"C:\Users\ana\AppData\Local\test-base\test-base.db",
        "/home/ana/.local/share/test-base/test-base.db",
        "/srv/results at 100%/test-base.db",
    ],
)
def test_a_sqlite_url_names_its_file_as_a_path(path: str) -> None:
    """SQLAlchemy renders a Windows path percent-encoded, so `db check` and the
    serve banner once read `sqlite+pysqlite:///C%3A%5CUsers…` on Windows."""
    assert describe_database_url(f"sqlite+pysqlite:///{path}") == f"sqlite+pysqlite:///{path}"


def test_every_address_tried_is_named_with_its_reason() -> None:
    """For localhost libpq tries ::1 then 127.0.0.1, and psycopg leads with the
    last failure. The first line alone named one address of two, and lost
    libpq's "is the server running?" — exactly the line a person needed."""
    text = (
        'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
        "Connection refused\n"
        "\tIs the server running on that host and accepting TCP/IP connections?\n"
        "Multiple connection attempts failed. All failures were:\n"
        "- host: 'localhost', port: '5432', hostaddr: '::1': connection failed: "
        'connection to server at "::1", port 5432 failed: could not receive data from '
        "server: Connection refused\n"
        "- host: 'localhost', port: '5432', hostaddr: '127.0.0.1': connection failed: "
        'connection to server at "127.0.0.1", port 5432 failed: Connection refused\n'
        "\tIs the server running on that host and accepting TCP/IP connections?"
    )
    assert why_unreachable(text).splitlines() == [
        "",
        "    ::1: could not receive data from server: Connection refused",
        "    127.0.0.1: Connection refused (Is the server running on that host and accepting "
        "TCP/IP connections?)",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
            'FATAL:  password authentication failed for user "base"',
            '10.0.0.5: FATAL: password authentication failed for user "base"',
        ),
        ('invalid dsn: missing "=" after "x"', 'invalid dsn: missing "=" after "x"'),
        ("", "no reason given"),
    ],
)
def test_one_failure_reads_on_one_line(text: str, expected: str) -> None:
    assert why_unreachable(text) == expected


def test_the_location_a_person_reads_has_no_driver_and_no_password(tmp_path: Path) -> None:
    """What the Settings page shows administrators: not even the asterisks."""
    database = create_database(
        Settings(data_dir=tmp_path, database_url="postgresql://base:s3cret@db.internal:5433/tb")
    )
    try:
        assert database.location == "postgresql://base@db.internal:5433/tb"
    finally:
        database.dispose()


def test_the_location_of_sqlite_is_its_file(tmp_path: Path) -> None:
    database = create_database(Settings(data_dir=tmp_path))
    try:
        assert database.location == str(tmp_path / "test-base.db")
    finally:
        database.dispose()


def test_a_role_that_cannot_create_tables_is_told_the_statement_that_fixes_it(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Since PostgreSQL 15 a role may not create tables in `public` unless it
    owns the database: a common way for a first `serve` to fail. A traceback
    from inside Alembic says none of that; this message says what to run."""
    from alembic import command
    from sqlalchemy import exc as sa_exc

    class InsufficientPrivilegeError(Exception):
        sqlstate = "42501"

        def __str__(self) -> str:
            return "permission denied for schema public"

    def denied(*args: Any, **kwargs: Any) -> None:
        raise sa_exc.ProgrammingError(
            "CREATE TABLE alembic_version", {}, InsufficientPrivilegeError()
        )

    monkeypatch.setattr(command, "upgrade", denied)
    database = create_database(settings)
    try:
        with pytest.raises(ConfigurationError) as caught:
            database.upgrade()
    finally:
        database.dispose()
    message = caught.value.message
    assert "cannot create tables" in message
    assert "permission denied for schema public" in message
    assert "ALTER DATABASE" in message
    assert "GRANT CREATE ON SCHEMA" in message
    assert caught.value.exit_code == 78


def test_other_database_errors_during_a_migration_are_not_disguised(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alembic import command
    from sqlalchemy import exc as sa_exc

    def broken(*args: Any, **kwargs: Any) -> None:
        raise sa_exc.ProgrammingError("SELECT", {}, Exception("syntax error"))

    monkeypatch.setattr(command, "upgrade", broken)
    database = create_database(settings)
    try:
        with pytest.raises(sa_exc.ProgrammingError):
            database.upgrade()
    finally:
        database.dispose()


@pytest.mark.parametrize(
    "line",
    [
        "could not connect: postgresql+psycopg://base:s3cret@db/base",
        "DSN postgres://base:s3cret@db.internal:5432/base",
    ],
)
def test_driver_qualified_urls_are_redacted_in_logs(line: str) -> None:
    redacted = Redactor(DEFAULT_REDACTION_PATTERNS).redact(line)
    assert redacted is not None
    assert "s3cret" not in redacted


# ------------------------------------------------------------------- CLI


@pytest.fixture
def runner() -> CliRunner:
    from test_base.cli import _register

    _register()
    return CliRunner()


@pytest.fixture
def cli_env(tmp_path: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("TEST_BASE_")}
    env["TEST_BASE_DATA_DIR"] = str(tmp_path / "data")
    env["NO_COLOR"] = "1"
    return env


def invoke(runner: CliRunner, env: dict[str, str], *args: str) -> Any:
    return runner.invoke(cli_app, list(args), env=env)


def test_a_password_on_the_command_line_is_refused(
    runner: CliRunner, cli_env: dict[str, str]
) -> None:
    """Same rule as tokens: `ps` and shell history would keep it."""
    for command in (["db", "check"], ["serve"], ["demo"], ["prune", "--older-than", "1d"]):
        result = invoke(
            runner, cli_env, *command, "--database-url", "postgresql://base:s3cret@db/base"
        )
        assert isinstance(result.exception, ConfigurationError), command
        assert result.exception.exit_code == 78
        assert "TEST_BASE_DATABASE_URL" in result.exception.message
        assert "s3cret" not in result.output


def test_db_check_and_upgrade_report_the_sqlite_schema(
    runner: CliRunner, cli_env: dict[str, str]
) -> None:
    fresh = invoke(runner, cli_env, "db", "check")
    assert fresh.exit_code == 1, fresh.output
    assert "sqlite" in fresh.output and "empty" in fresh.output

    upgraded = invoke(runner, cli_env, "db", "upgrade")
    assert upgraded.exit_code == 0, upgraded.output
    assert "empty → 0005_failure_groups" in upgraded.output

    ready = invoke(runner, cli_env, "db", "check")
    assert ready.exit_code == 0, ready.output
    assert "0005_failure_groups (up to date)" in ready.output
    assert "SQLite" in ready.output

    again = invoke(runner, cli_env, "db", "upgrade")
    assert "already at 0005_failure_groups" in again.output


def test_db_check_on_an_unreachable_server_exits_78(
    runner: CliRunner, cli_env: dict[str, str]
) -> None:
    """Port 1 refuses instantly, so this needs no server and no timeout."""
    result = invoke(
        runner, cli_env, "db", "check", "--database-url", "postgresql://base@127.0.0.1:1/x"
    )
    assert isinstance(result.exception, ConfigurationError)
    assert result.exception.exit_code == 78
    assert "cannot reach the PostgreSQL database" in result.exception.message
