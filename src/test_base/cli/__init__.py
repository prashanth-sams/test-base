"""The ``test-base`` command line.

Each command is a thin wrapper over the service layer — nothing here contains
business logic::

    test-base init       choose SQLite or PostgreSQL, check it, and save the choice
    test-base serve      start the API and the dashboard
    test-base ingest     import a report into the local store
    test-base publish    send a report to a remote Test Base
    test-base gate       check a run against its project's quality gate; keep the gates
    test-base demo       fill the store with realistic sample data
    test-base prune      delete runs older than a retention cutoff
    test-base db         check the configured database and migrate it
    test-base token      issue, list and revoke API tokens
    test-base audit      read, export and prune the audit log
    test-base access     grant people and groups roles on projects
    test-base formats    list the installed report adapters

Everything here is also reachable over HTTP and from Python. The destructive
parts — pruning runs, issuing and revoking tokens, reading the audit log — need
the ``admin`` role over HTTP, never the write token every CI publisher holds
(ADR-0002 D8, ADR-0006); on the host they need only the database.

One rule shows up everywhere: **tokens are never taken as arguments.** A token on
a command line lands in shell history, in ``ps`` output for every user on the
box, and in the CI log if the step is echoed. ``--token-env`` and ``--token-file``
are the supported ways in.
"""

from __future__ import annotations

import sys
from typing import Annotated

import typer

from test_base.errors import TestBaseError
from test_base.version import SCHEMA_VERSION, __version__

__all__ = ["app", "main"]

app = typer.Typer(
    name="test-base",
    help="One live dashboard for every test run — any team, any framework, any CI.",
    no_args_is_help=True,
    add_completion=True,
    rich_markup_mode="rich",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"test-base {__version__} (canonical schema v{SCHEMA_VERSION})")
        raise typer.Exit


@app.callback()
def _root(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
) -> None:
    """Test Base."""


def _register() -> None:
    """Attach the sub-commands.

    Imported lazily and inside a function so that ``test-base --help`` does not
    pay for importing FastAPI, SQLAlchemy and every adapter. On a cold cache that
    is the difference between a command that feels instant and one that does not.
    """
    from test_base.cli.commands import (
        access,
        audit,
        db,
        demo,
        formats,
        gate,
        ingest,
        prune,
        publish,
        serve,
        token,
    )
    from test_base.cli.commands import init as setup

    app.command(
        "init", help="Set up Test Base: choose SQLite or PostgreSQL, check it, save the choice."
    )(setup.init)
    app.command("serve", help="Start the API and serve the dashboard.")(serve.serve)
    app.command("ingest", help="Import a report file into the local store.")(ingest.ingest)
    app.command("publish", help="Send a report to a remote Test Base server.")(publish.publish)
    app.command("demo", help="Populate the store with realistic sample data.")(demo.demo)
    app.command("prune", help="Delete runs older than a retention cutoff.")(prune.prune)
    app.command("formats", help="List the installed report adapters.")(formats.formats)
    app.add_typer(
        gate.app,
        name="gate",
        help="Check a run against its project's quality gate; keep the gates.",
    )
    app.add_typer(token.app, name="token", help="Issue, list and revoke API tokens.")
    app.add_typer(audit.app, name="audit", help="Read, export and prune the audit log.")
    app.add_typer(access.app, name="access", help="Grant people and groups roles on projects.")
    app.add_typer(db.app, name="db", help="Check the configured database and migrate it.")


def main() -> None:
    """Console-script entry point.

    Catches :class:`~test_base.errors.TestBaseError` and turns it into a clean
    message plus that error's own exit code, so a CI step can branch on *why* it
    failed rather than only on the fact that it did.
    """
    _register()
    try:
        app()
    except TestBaseError as exc:
        typer.secho(f"error: {exc.message}", fg=typer.colors.RED, err=True)
        for key, value in exc.detail.items():
            typer.secho(f"  {key}: {value}", fg=typer.colors.BRIGHT_BLACK, err=True)
        raise SystemExit(exc.exit_code) from exc
    except KeyboardInterrupt:  # pragma: no cover - interactive
        typer.secho("interrupted", fg=typer.colors.YELLOW, err=True)
        raise SystemExit(130) from None


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())  # type: ignore[func-returns-value]
