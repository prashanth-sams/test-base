"""``test-base audit`` — read, export and prune the audit log, on the host.

::

    test-base audit list                    the latest entries, newest first
    test-base audit list --since 7d --action token.revoked
    test-base audit export --since 30d > audit.jsonl
    test-base audit prune --older-than 1y   the only way anything leaves the log

The audit log records who changed what — runs opened and published to, imports,
triage, gates, prunes, tokens — in the same transaction as the change
(ADR-0006 D4). These commands read the database the server uses directly, like
``prune``, so run them where the server runs; ``GET /api/v1/audit`` is the same
log over HTTP for an administrator token.

**Retention never touches it** (ADR-0006 D6). ``test-base prune`` deletes runs
and leaves the record of who deleted them; ``audit prune`` is a separate decision
with its own cutoff, and the entry recording that prune is written in the same
transaction as the delete, so it always survives it.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from test_base.cli.options import DatabaseUrlOption, DataDirOption, settings_from_cli

if TYPE_CHECKING:  # pragma: no cover - typing only
    from test_base.domain.access import AuditEntry

app = typer.Typer(no_args_is_help=True, help="Read, export and prune the audit log.")

SinceOption = Annotated[
    str | None,
    typer.Option(
        "--since", help="Entries from this long ago (12h, 7d, 2w) or from this date (2026-11-01)."
    ),
]
UntilOption = Annotated[
    str | None, typer.Option("--until", help="Entries before this date, or this long ago.")
]
ActorOption = Annotated[
    str | None,
    typer.Option("--actor", help="A token name, a principal id (token:…, env:…, user:…)."),
]
ActionOption = Annotated[
    list[str] | None,
    typer.Option("--action", help="run.opened, gate.set, token.revoked, … Repeatable."),
]
ProjectOption = Annotated[str | None, typer.Option("--project", "-p", help="A project key.")]


def _instant(text: str | None) -> datetime | None:
    """A duration back from now (``7d``) or a date or time (``2026-11-01``), in UTC."""
    if not text:
        return None
    from test_base.errors import ConfigurationError
    from test_base.service.retention import parse_duration

    try:
        return datetime.now(UTC) - parse_duration(text)
    except ConfigurationError:
        pass
    try:
        parsed = datetime.fromisoformat(text.strip())
    except ValueError as exc:
        raise typer.BadParameter(
            f"{text!r} is neither a duration (7d, 12h) nor a date (2026-11-01)"
        ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@app.command("list")
def list_entries(
    since: SinceOption = None,
    until: UntilOption = None,
    actor: ActorOption = None,
    action: ActionOption = None,
    project: ProjectOption = None,
    target_type: Annotated[
        str | None, typer.Option("--target-type", help="run, failure_group, gate, token, …")
    ] = None,
    target_id: Annotated[str | None, typer.Option("--target-id", help="A run id, …")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, max=500)] = 50,
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
    json_output: Annotated[bool, typer.Option("--json", help="Print the page as JSON.")] = False,
) -> None:
    """The latest audit entries, newest first."""
    from test_base.service.audit import AuditFilter, AuditService
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        page = AuditService(context).page(
            AuditFilter(
                since=_instant(since),
                until=_instant(until),
                actor=actor,
                actions=action or (),
                project_key=project,
                target_type=target_type,
                target_id=target_id,
                limit=limit,
            )
        )
    finally:
        context.close()
    if json_output:
        typer.echo(page.model_dump_json(indent=2))
        return
    typer.echo()
    if not page.entries:
        typer.echo("  No audit entries match.")
        typer.echo()
        return
    for entry in page.entries:
        render_entry(entry)
    if page.next_cursor is not None:
        typer.echo()
        typer.secho(
            f"  {len(page.entries)} shown; there are older ones — narrow with --since, or raise "
            "--limit.",
            fg=typer.colors.BRIGHT_BLACK,
        )
    typer.echo()


def render_entry(entry: AuditEntry) -> None:
    """One entry on one line, then what changed, indented beneath it."""
    when = entry.at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    typer.secho(f"  {when}  ", fg=typer.colors.BRIGHT_BLACK, nl=False)
    colour = typer.colors.RED if entry.action == "access.denied" else typer.colors.CYAN
    typer.secho(f"{entry.action:<18}", fg=colour, nl=False)
    typer.echo(f" {entry.actor_name}", nl=False)
    typer.secho(f" ({entry.via})", fg=typer.colors.BRIGHT_BLACK, nl=False)
    where = " ".join(
        part
        for part in (
            entry.project_key or "",
            f"{entry.target_type} {entry.target_id}"
            if entry.target_type and entry.target_id
            else "",
        )
        if part
    )
    typer.echo(f"  {where}" if where else "")
    summary = summarize(entry.changes)
    if summary:
        typer.secho(f"      {summary}", fg=typer.colors.BRIGHT_BLACK)


def summarize(changes: dict[str, Any], *, width: int = 110) -> str:
    """``status: untriaged → fixed; owner: — → alice`` — what an entry changed, on one line.

    Two shapes are read as a change rather than a value: a field as
    ``{"from", "to"}`` (triage), and a whole ``before``/``after`` pair (a gate),
    which is shown rule by rule — only the rules that moved.
    """
    parts: list[str] = []
    if set(changes) == {"before", "after"}:
        before = changes["before"] if isinstance(changes["before"], dict) else {}
        after = changes["after"] if isinstance(changes["after"], dict) else {}
        if changes["after"] is None:
            parts.append("gate removed; the default applies")
        for key in sorted(set(before) | set(after)):
            if before.get(key) != after.get(key):
                parts.append(f"{key}: {_plain(before.get(key))} → {_plain(after.get(key))}")
    else:
        for key, value in changes.items():
            if isinstance(value, dict) and set(value) == {"from", "to"}:
                parts.append(f"{key}: {_plain(value['from'])} → {_plain(value['to'])}")
            else:
                parts.append(f"{key}: {_plain(value)}")
    text = "; ".join(parts)
    return text if len(text) <= width else text[: width - 1] + "…"


def _plain(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}={_plain(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return ", ".join(_plain(item) for item in value) or "—"
    return str(value)


@app.command("export")
def export(
    since: SinceOption = None,
    until: UntilOption = None,
    actor: ActorOption = None,
    action: ActionOption = None,
    project: ProjectOption = None,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write here instead of stdout.")
    ] = None,
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
) -> None:
    """Every matching entry as JSON lines, newest first — for a SIEM, or a ticket."""
    from test_base.service.audit import AuditFilter, AuditService
    from test_base.service.runtime import create_context

    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    wanted = AuditFilter(
        since=_instant(since),
        until=_instant(until),
        actor=actor,
        actions=action or (),
        project_key=project,
    )
    context = create_context(settings)
    count = 0
    try:
        handle = output.open("w", encoding="utf-8") if output else sys.stdout
        try:
            for entry in AuditService(context).export(wanted):
                handle.write(entry.model_dump_json() + "\n")
                count += 1
        finally:
            if output:
                handle.close()
    finally:
        context.close()
    if output:
        typer.secho(f"  wrote {count} entr{'y' if count == 1 else 'ies'} to {output}", err=True)


@app.command("prune")
def prune(
    older_than: Annotated[
        str,
        typer.Option(
            "--older-than",
            help="Delete entries older than this: 90d, 6m, 1y, 2y.",
            show_default=False,
        ),
    ],
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Count what would go. Deletes nothing.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
    data_dir: DataDirOption = None,
    database_url: DatabaseUrlOption = None,
) -> None:
    """Delete audit entries older than a cutoff. Nothing else ever does."""
    from test_base.service.audit import AuditService, cli_caller
    from test_base.service.retention import parse_duration
    from test_base.service.runtime import create_context

    cutoff = datetime.now(UTC) - parse_duration(older_than)
    settings = settings_from_cli(data_dir=data_dir, database_url=database_url)
    context = create_context(settings)
    try:
        service = AuditService(context)
        doomed = service.count_older_than(cutoff)
        stamp = cutoff.strftime("%Y-%m-%d %H:%M UTC")
        if dry_run or not doomed:
            typer.echo()
            typer.echo(f"  {doomed} audit entr{'y' if doomed == 1 else 'ies'} older than {stamp}")
            if dry_run and doomed:
                typer.secho("  nothing deleted (--dry-run)", fg=typer.colors.BRIGHT_BLACK)
            typer.echo()
            return
        if not yes:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise typer.BadParameter(
                    f"this would delete {doomed} audit entries, and there is no terminal to "
                    "confirm at. Pass --yes to go ahead, or --dry-run to count them.",
                    param_hint="--yes",
                )
            typer.confirm(f"  delete {doomed} audit entries older than {stamp}?", abort=True)
        deleted = service.prune(cutoff, cli_caller())
    finally:
        context.close()
    typer.echo()
    typer.secho(f"  deleted {deleted} audit entries older than {stamp}", fg=typer.colors.GREEN)
    typer.secho("  The prune itself is recorded: audit.pruned.", fg=typer.colors.BRIGHT_BLACK)
    typer.echo()
