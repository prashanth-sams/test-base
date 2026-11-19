"""A verdict as a pull request shows it: a status line, and a Markdown comment.

Both GitHub and GitLab render comments as Markdown, with HTML and @-mentions.
Everything that came from a run — test names, branch names, failure titles —
was written by whoever wrote the tests, so none of it may be read as Markdown:
a test named ``@everyone`` must not notify an organisation, and one named
``[sign in](https://…)`` must not become a link under Test Base's name. Every
such value therefore goes inside a code span (:func:`code`), where neither
service processes Markdown, HTML or mentions, and every sentence around them is
fixed text. The one place run data appears outside a code span is the commit
status description, which both services show as plain text.
"""

from __future__ import annotations

import hashlib
import html
import re
import uuid
from collections.abc import Sequence

from test_base.domain.gates import (
    ConditionStatus,
    GateCondition,
    GateResult,
    GateVerdict,
)
from test_base.domain.models import TestType

__all__ = [
    "COMMENT_LIMIT",
    "DESCRIPTION_LIMIT",
    "check_name",
    "code",
    "description",
    "markdown",
    "marker",
    "run_url",
]

#: GitHub refuses a commit status description longer than this.
DESCRIPTION_LIMIT = 140

#: GitHub refuses a comment over 65,536 characters; GitLab's ceiling is far
#: higher. Kept well under the lower one.
COMMENT_LIMIT = 60_000

#: Longest run value shown in a comment. Test names may be 512 characters long;
#: a table cell that wide is unreadable on a phone and costs the comment room.
_VALUE_LIMIT = 200

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_ICONS = {
    ConditionStatus.PASSED: "✅",
    ConditionStatus.FAILED: "❌",
    ConditionStatus.SKIPPED: "⏭️",
    ConditionStatus.PENDING: "⏳",
}

_HEADINGS = {
    GateVerdict.PASSED: "✅ Quality gate passed",
    GateVerdict.FAILED: "❌ Quality gate failed",
    GateVerdict.PENDING: "⏳ Quality gate pending",
}


def run_url(dashboard_url: str, run_id: uuid.UUID | str) -> str:
    """The run's page on the dashboard."""
    return f"{dashboard_url.rstrip('/')}/#/runs/{run_id}"


def check_name(result: GateResult) -> str:
    """The status a gate posts under: one per project and test type, stable across runs.

    Stable because branch protection requires a status *by name*. The test type
    is part of it so that a project's unit and end-to-end gates are two checks
    rather than one that the slower job keeps overwriting.
    """
    name = f"test-base/{result.project_key}"
    if result.test_type is not TestType.OTHER:
        name += f"/{result.test_type.value}"
    return name


def description(result: GateResult) -> str:
    """The verdict in one line short enough for a commit status."""
    return _clip(result.summary, DESCRIPTION_LIMIT)


def marker(context: str) -> str:
    """The invisible line that tells this gate's comment apart from every other comment.

    A digest of the check's name rather than the name itself: an HTML comment
    cannot contain ``--``, which a project key may.
    """
    digest = hashlib.sha256(context.encode("utf-8")).hexdigest()[:16]
    return f"<!-- test-base:gate:{digest} -->"


def code(text: str, *, table: bool = False) -> str:
    """``text`` as an inline code span, inert whatever it contains.

    Newlines and control characters go, the value is cut to a readable length,
    and the fence is one backtick longer than any run of backticks inside it —
    CommonMark's rule for putting a backtick in a code span. In a table cell a
    pipe would end the cell, code span or not, so it is escaped there.
    """
    value = " ".join(_CONTROL.sub(" ", text).split())
    if not value:
        return "—"
    value = _clip(value, _VALUE_LIMIT)
    if table:
        value = value.replace("|", "\\|")
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{fence}{pad}{value}{pad}{fence}"


def markdown(result: GateResult, *, context: str, dashboard_url: str) -> str:
    """The comment, or the GitHub job summary: verdict, conditions, the tests behind them.

    Lists are shortened until the comment fits :data:`COMMENT_LIMIT`, and
    dropped altogether if even that is not enough; the table and the link to
    the run always survive, because they are what a reviewer needs.
    """
    text = ""
    for limit in (25, 10, 0):
        text = _render(result, context=context, dashboard_url=dashboard_url, items=limit)
        if len(text) <= COMMENT_LIMIT:
            return text
    return _clip(text, COMMENT_LIMIT)  # pragma: no cover - the table alone is a few kilobytes


def _render(result: GateResult, *, context: str, dashboard_url: str, items: int) -> str:
    against = code(result.baseline_branch, table=True) if result.baseline_branch else None
    lines = [
        marker(context),
        f"### {_HEADINGS[result.verdict]} · {code(context)}",
        "",
        "| | Condition | Needs | Got |",
        "|:-:|---|---|---|",
    ]
    for condition in result.conditions:
        label = _cell(condition.label)
        if condition.compares:
            label += f" vs {against}" if against else " vs the previous run"
        got = (
            "nothing to compare with"
            if condition.status is ConditionStatus.SKIPPED
            else _cell(condition.observed)
        )
        lines.append(
            f"| {_ICONS.get(condition.status, '')} | {label} | {_cell(condition.expected)} | "
            f"{got} |"
        )
    lines.append("")
    if items:
        lines.extend(_details(result.conditions, items))
    lines.append(_counts_line(result))
    lines.append("")
    lines.append(_links_line(result, dashboard_url))
    return "\n".join(lines) + "\n"


def _details(conditions: Sequence[GateCondition], limit: int) -> list[str]:
    lines: list[str] = []
    ordered = sorted(conditions, key=lambda entry: entry.status is not ConditionStatus.FAILED)
    for condition in ordered:
        if not condition.items:
            continue
        noun = "failure group" if condition.items[0].kind == "failure_group" else "test"
        total = condition.items_total
        counted = f"{total:,} {noun}" + ("" if total == 1 else "s")
        # Raw HTML: GitHub and GitLab do not read Markdown inside <summary>.
        lines.append(f"<details><summary>{html.escape(condition.label)}: {counted}</summary>")
        lines.append("")
        for item in condition.items[:limit]:
            where = f" in {code(item.detail)}" if item.detail and item.kind == "test" else ""
            lines.append(f"- {code(item.name)}{where}")
        hidden = condition.items_total - min(limit, len(condition.items))
        if hidden > 0:
            lines.append(f"- …and {hidden:,} more")
        lines.append("")
        lines.append("</details>")
        lines.append("")
    return lines


def _counts_line(result: GateResult) -> str:
    counts = result.counts
    parts = [f"**{counts.total:,}** tests"]
    for name in ("passed", "failed", "error", "skipped", "flaky"):
        value = getattr(counts, name)
        if value:
            parts.append(f"{value:,} {name}")
    if counts.pass_rate is not None:
        parts.append(f"{_number(counts.pass_rate)}% pass rate")
    if result.branch:
        parts.append(f"branch {code(result.branch)}")
    if result.commit_sha:
        parts.append(f"commit {code(result.commit_sha[:12])}")
    return " · ".join(parts)


def _links_line(result: GateResult, dashboard_url: str) -> str:
    parts = [f"[Open the run in Test Base]({run_url(dashboard_url, result.run_id)})"]
    if result.baseline is not None:
        parts.append(
            f"[the run it was compared with]({run_url(dashboard_url, result.baseline.run_id)})"
        )
    parts.append(
        "judged by the project's gate"
        if result.source == "project"
        else "judged by the default gate"
    )
    return " · ".join(parts)


def _cell(text: str) -> str:
    """A fixed-vocabulary value — ``at least 95%`` — made safe for a table cell anyway."""
    return " ".join(_CONTROL.sub(" ", text).split()).replace("|", "\\|") or "—"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _number(value: float) -> str:
    text = f"{value:,.2f}"
    return text.rstrip("0").rstrip(".")
