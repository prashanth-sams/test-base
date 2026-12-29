"""Terminal output for the CLI.

Separated from the commands so that every command reports an import the same way,
and so the ``--json`` path is a genuine alternative rather than a second
formatter that drifts. Colour goes through Typer, which already knows to drop it
when the output is not a terminal — so piping to a file gives clean text and CI
logs stay readable.
"""

from __future__ import annotations

import json
from typing import Any

import typer

from test_base.domain.gates import RULES, ConditionStatus, GateResult, GateVerdict
from test_base.domain.models import ImportResult, RunCounts
from test_base.service.retention import PruneResult

__all__ = [
    "render_counts",
    "render_gate_result",
    "render_import_result",
    "render_project_gate",
    "render_prune_result",
    "render_warnings",
]

_STATUS_COLOURS = {
    "passed": typer.colors.GREEN,
    "failed": typer.colors.RED,
    "error": typer.colors.BRIGHT_RED,
    "skipped": typer.colors.YELLOW,
    "xfailed": typer.colors.MAGENTA,
    "xpassed": typer.colors.MAGENTA,
    "flaky": typer.colors.YELLOW,
    "running": typer.colors.BLUE,
}


def render_counts(counts: RunCounts) -> None:
    """One line of totals, colour-coded, zero counts omitted."""
    parts: list[str] = [typer.style(f"{counts.total} tests", bold=True)]
    for name in ("passed", "failed", "error", "skipped", "xfailed", "xpassed", "flaky"):
        value = getattr(counts, name)
        if value:
            parts.append(typer.style(f"{value} {name}", fg=_STATUS_COLOURS.get(name)))
    rate = counts.pass_rate
    parts.append(f"{rate:.1f}% pass" if rate is not None else "pass rate —")
    typer.echo("  " + "  ".join(parts))


def render_warnings(warnings: list[Any], *, limit: int = 10) -> None:
    """Parser warnings, capped so a pathological file cannot flood the terminal."""
    if not warnings:
        return
    typer.echo()
    typer.secho(f"  {len(warnings)} parser warning(s):", fg=typer.colors.YELLOW)
    for warning in warnings[:limit]:
        location = f" [{warning.location}]" if warning.location else ""
        typer.secho(
            f"    {warning.code}{location}: {warning.message}", fg=typer.colors.BRIGHT_BLACK
        )
    if len(warnings) > limit:
        typer.secho(f"    … and {len(warnings) - limit} more", fg=typer.colors.BRIGHT_BLACK)


def render_import_result(
    result: ImportResult,
    *,
    json_output: bool = False,
    destination: str | None = None,
) -> None:
    """Report an import, either as JSON or as a short human summary."""
    if json_output:
        typer.echo(json.dumps(result.model_dump(mode="json"), indent=2))
        return

    typer.echo()
    verb = "imported" if result.created else "updated"
    typer.secho(
        f"  {verb} run {result.run_id}",
        fg=typer.colors.GREEN if result.created else typer.colors.CYAN,
        bold=True,
    )
    confidence = (
        f" (detected, {result.detection_confidence:.0%} confident)"
        if result.detection_confidence is not None
        else ""
    )
    typer.secho(f"  adapter   {result.adapter}{confidence}", fg=typer.colors.BRIGHT_BLACK)
    typer.secho(f"  project   {result.project_key}", fg=typer.colors.BRIGHT_BLACK)
    if len(result.files) > 1:
        typer.secho(f"  files     {len(result.files)}", fg=typer.colors.BRIGHT_BLACK)
    if result.shard is not None:
        typer.secho(f"  shard     {result.shard}", fg=typer.colors.BRIGHT_BLACK)
    if destination:
        typer.secho(f"  stored in {destination}", fg=typer.colors.BRIGHT_BLACK)
    render_counts(result.counts)
    if result.events_ignored:
        typer.secho(
            f"  {result.events_ignored} event(s) had already been applied and were ignored",
            fg=typer.colors.BRIGHT_BLACK,
        )
    render_warnings(result.warnings)
    typer.echo()


# ------------------------------------------------------------- quality gates

#: Words, not ✓ and ✗: CI logs on Windows are written in the console's code page,
#: where neither exists, and a status that crashes the step it reports on is a
#: poor status.
_VERDICT_STYLES = {
    GateVerdict.PASSED: ("PASSED", typer.colors.GREEN),
    GateVerdict.FAILED: ("FAILED", typer.colors.RED),
    GateVerdict.PENDING: ("PENDING", typer.colors.BLUE),
}
_CONDITION_STYLES = {
    ConditionStatus.PASSED: ("passed", typer.colors.GREEN),
    ConditionStatus.FAILED: ("FAILED", typer.colors.RED),
    ConditionStatus.SKIPPED: ("skipped", typer.colors.YELLOW),
    ConditionStatus.PENDING: ("pending", typer.colors.BLUE),
}
#: Tests named per failed condition before "… and N more".
_ITEMS_SHOWN = 10


def render_gate_result(
    result: GateResult,
    *,
    json_output: bool = False,
    payload: dict[str, Any] | None = None,
    name: str | None = None,
    link: str | None = None,
) -> None:
    """A verdict: every condition on one line, and the tests behind the ones that failed.

    ``payload`` is the server's answer as it arrived; ``--json`` prints that
    rather than the model, so fields a newer server added are not lost on the
    way through an older client.
    """
    if json_output:
        typer.echo(json.dumps(payload or result.model_dump(mode="json"), indent=2))
        return
    word, colour = _VERDICT_STYLES.get(result.verdict, (str(result.verdict).upper(), None))
    typer.echo()
    heading = typer.style(f"  quality gate {word}", fg=colour, bold=True)
    typer.echo(heading + typer.style(f"  {name or result.project_key}", bold=True))
    typer.echo(f"  {result.summary}")
    typer.echo()

    against = f" vs {result.baseline_branch}" if result.baseline_branch else " vs previous run"
    labels = [entry.label + (against if entry.compares else "") for entry in result.conditions]
    width = max((len(label) for label in labels), default=0)
    observed = max((len(entry.observed) for entry in result.conditions), default=0)
    for entry, label in zip(result.conditions, labels, strict=True):
        status, status_colour = _CONDITION_STYLES.get(entry.status, (str(entry.status), None))
        # "finished — finished" says nothing twice; the run-finished line has no threshold.
        expected = "" if entry.rule == "run_finished" else entry.expected
        line = f"    {typer.style(f'{status:<8}', fg=status_colour)} {label:<{width}}  "
        line += f"{entry.observed:<{observed}}  {expected}"
        if entry.status in (ConditionStatus.SKIPPED, ConditionStatus.PENDING):
            line += typer.style(f"  {entry.summary}", fg=typer.colors.BRIGHT_BLACK)
        typer.echo(line.rstrip())

    for entry in result.conditions:
        if entry.status is not ConditionStatus.FAILED or not entry.items:
            continue
        typer.echo()
        typer.secho(f"    {entry.label} ({entry.items_total:,})", bold=True)
        for item in entry.items[:_ITEMS_SHOWN]:
            detail = typer.style(f"  {item.detail}", fg=typer.colors.BRIGHT_BLACK)
            typer.echo(f"      {item.name}" + (detail if item.detail else ""))
        if entry.items_total > _ITEMS_SHOWN:
            typer.secho(
                f"      … and {entry.items_total - _ITEMS_SHOWN:,} more",
                fg=typer.colors.BRIGHT_BLACK,
            )

    typer.echo()
    render_counts(result.counts)
    if link:
        typer.secho(f"  run       {link}", fg=typer.colors.BRIGHT_BLACK)
    whose = "the project's gate" if result.source == "project" else "the default gate"
    typer.secho(f"  judged by {whose}", fg=typer.colors.BRIGHT_BLACK)
    typer.echo()


def gate_command(project_key: str, rules: dict[str, Any]) -> str:
    """The ``test-base gate set`` line that sets exactly these rules."""
    parts = ["test-base gate set", f"--project {_quoted(project_key)}"]
    for rule in (*RULES, "baseline_branch"):
        value = rules.get(rule)
        if value is None or (rule == "min_tests" and value == 1):
            continue
        parts.append(f"--{rule.replace('_', '-')} {_quoted(_plain(value))}")
    return " ".join(parts)


def _plain(value: Any) -> str:
    """A rule's value as a person writes it: ``95``, not the ``95.0`` JSON carries."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def render_project_gate(gate: dict[str, Any], *, json_output: bool = False) -> None:
    """One project's gate: its rules, and the command that sets them."""
    if json_output:
        typer.echo(json.dumps(gate, indent=2))
        return
    rules: dict[str, Any] = gate.get("rules") or {}
    typer.echo()
    whose = (
        f"its own gate, set {gate['updated_at']}"
        if gate.get("configured")
        else "the default gate — it has none of its own"
    )
    typer.echo(typer.style(f"  {gate.get('project_key')}", bold=True) + f"  {whose}")
    names = [rule for rule in (*RULES, "baseline_branch") if rules.get(rule) is not None]
    width = max((len(rule) for rule in names), default=0)
    for rule in names:
        typer.echo(f"    {rule:<{width}}  {_plain(rules[rule])}")
    if gate.get("configured"):
        typer.echo()
        typer.secho(f"  {gate_command(str(gate['project_key']), rules)}", fg=typer.colors.CYAN)
    typer.echo()


def _quoted(value: str) -> str:
    """A shell word: bare when it is safe, single-quoted when it is not."""
    if value and all(character.isalnum() or character in "._-/:" for character in value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def human_bytes(count: int) -> str:
    """Bytes in the largest unit that keeps the number readable."""
    size = float(count)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"  # pragma: no cover - unreachable, kept for mypy


def render_prune_plan(result: PruneResult) -> None:
    """The plan, before anything is deleted. What `--dry-run` prints."""
    typer.echo()
    if not result.runs:
        typer.secho("  nothing to prune", fg=typer.colors.GREEN, bold=True)
        _render_prune_notes(result)
        typer.echo()
        return

    typer.secho(f"  {result.runs} run(s) would be removed", fg=typer.colors.YELLOW, bold=True)
    if result.oldest and result.newest:
        typer.secho(
            f"  spanning  {result.oldest:%Y-%m-%d} to {result.newest:%Y-%m-%d}",
            fg=typer.colors.BRIGHT_BLACK,
        )
    for key, count in sorted(result.by_project.items(), key=lambda item: (-item[1], item[0])):
        typer.secho(f"    {key:<28} {count}", fg=typer.colors.BRIGHT_BLACK)
    _render_prune_rows(result)
    _render_prune_notes(result)
    typer.echo()


def render_prune_result(
    result: PruneResult, *, json_output: bool = False, backend: str = "sqlite"
) -> None:
    """What the prune actually committed."""
    if json_output:
        typer.echo(json.dumps(result.as_dict(), indent=2))
        return
    if result.dry_run:
        render_prune_plan(result)
        return

    typer.echo()
    if not result.runs:
        typer.secho("  nothing to prune", fg=typer.colors.GREEN, bold=True)
        _render_prune_notes(result)
        typer.echo()
        return

    typer.secho(
        f"  pruned {result.runs} run(s) in {result.batches} batch(es)",
        fg=typer.colors.GREEN,
        bold=True,
    )
    if result.oldest and result.newest:
        typer.secho(
            f"  spanning  {result.oldest:%Y-%m-%d} to {result.newest:%Y-%m-%d}",
            fg=typer.colors.BRIGHT_BLACK,
        )
    _render_prune_rows(result)
    _render_prune_notes(result)

    if not result.vacuumed and result.rows and backend == "sqlite":
        # Without this line an operator who pruned to free a disk sees the file
        # unchanged and concludes the command did nothing.
        typer.secho(
            "  the database file has not shrunk; SQLite reuses the freed pages. "
            "Pass --vacuum to return them to the filesystem.",
            fg=typer.colors.BRIGHT_BLACK,
        )
    elif not result.vacuumed and result.rows:
        typer.secho(
            "  PostgreSQL reuses the freed space once it is vacuumed; autovacuum will "
            "get to it, or pass --vacuum to do it now.",
            fg=typer.colors.BRIGHT_BLACK,
        )
    typer.echo()


def _render_prune_rows(result: PruneResult) -> None:
    parts = [
        f"{result.suites} suites",
        f"{result.test_cases} tests",
        f"{result.attempts} attempts",
        f"{result.events} events",
        f"{result.artifacts} artifact rows",
    ]
    if result.idempotency_keys:
        parts.append(f"{result.idempotency_keys} idempotency keys")
    typer.secho(f"  rows      {result.rows} total", fg=typer.colors.BRIGHT_BLACK)
    typer.secho("            " + ", ".join(parts), fg=typer.colors.BRIGHT_BLACK)
    if result.blobs_unlinked or result.blobs_retained:
        freed = human_bytes(result.bytes_freed)
        shared = (
            f", {result.blobs_retained} kept (still referenced or inside the grace window)"
            if result.blobs_retained
            else ""
        )
        typer.secho(
            f"  artifacts {result.blobs_unlinked} blob(s), {freed}{shared}",
            fg=typer.colors.BRIGHT_BLACK,
        )


def _render_prune_notes(result: PruneResult) -> None:
    if result.protected:
        typer.secho(
            f"  {result.protected} run(s) held back by the per-project floor (--keep-min)",
            fg=typer.colors.BRIGHT_BLACK,
        )
    if result.skipped_live:
        typer.secho(
            f"  {result.skipped_live} run(s) past the cutoff are still queued or running "
            f"and were left alone (--include-unfinished takes them)",
            fg=typer.colors.YELLOW,
        )
