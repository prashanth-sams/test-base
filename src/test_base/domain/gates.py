"""Quality gates: whether a run is good enough, by rules its team chose.

A run's status says what happened. A gate says whether that is acceptable —
"at least 98% passed", "nothing that passes on main fails here", "nothing failed
in a way never seen before" — and answers ``passed``, ``failed`` or ``pending``.
This module holds the rules, the verdict, and the one function that turns the
first into the second, so that the dashboard, the API and a pull request's check
cannot disagree about the same run. It is the promise
:mod:`test_base.domain.metrics` makes about numbers, extended to the decision
made with them; every number a rule reads is one of those, never recomputed.

**Pending is the verdict that matters.** A gate never passes a run that has not
finished. A sharded run with one shard still uploading has, so far, no failures
in the shard that is going to fail, and "passed" would be a guess presented as
a fact. While the run is in flight the conditions are still worked out — so a
reader can see where it is heading — but the verdict waits.

**A comparison with nothing to compare against is skipped, and says so.** The
rules that read a baseline — newly failing tests, a drop in pass rate — need an
earlier finished run. When there is none the condition is ``skipped``: it does
not fail the run, and it is never quietly reported as met, because "no finished
run on main to compare with" is also exactly what a typo in the baseline branch
looks like, and the reader of a check needs to be able to tell.

**Two rules a gate has unless told otherwise**, because each stops a green build
nobody wanted:

* ``min_tests`` is 1. A report that lost every test — the wrong glob, a
  collection error that skipped the whole suite — has nothing failing in it.
* A project with no gate of its own is judged by :func:`default_rules`: every
  test that ran passed. A gate that passes every run is refused outright; it
  would be a check that can only ever say yes.

The verdict is produced by a server and read by clients that may be older than
it, so the models it is made of ignore fields they do not know instead of
refusing them (:class:`_Answer`). The rules go the other way — a person types
them — and refuse any field they do not know: ``min_pass_rat: 95`` silently
dropped is a gate that is not there.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, ConfigDict, Field, field_validator, model_validator

from test_base.domain.models import (
    RunComparison,
    RunCounts,
    RunDetail,
    RunFailureGroup,
    ShardProgress,
    ShortText,
    Slug,
    TestCase,
    TestRun,
    TestType,
    _Base,
    _VersionedBase,
    utcnow,
)
from test_base.domain.status import RunStatus, is_failureish

__all__ = [
    "MAX_ITEMS",
    "RULES",
    "ConditionStatus",
    "GateBaseline",
    "GateCondition",
    "GateItem",
    "GateList",
    "GateResult",
    "GateRules",
    "GateSource",
    "GateVerdict",
    "ProjectGate",
    "default_rules",
    "evaluate_gate",
]

#: The most tests or failure groups a condition lists by name. The count beside
#: them is always the full one; a pull request comment with four hundred test
#: names in it is a comment nobody reads past the first screen.
MAX_ITEMS = 25

#: Largest count a rule may name. Far beyond any suite; it only stops an
#: overflow-sized number from reaching the database.
_MAX_COUNT = 1_000_000_000

Count = Annotated[int, Field(ge=0, le=_MAX_COUNT)]
Percent = Annotated[float, Field(ge=0, le=100)]

#: Where a verdict's rules came from: the project's own gate, or the default.
GateSource = Literal["project", "default"]


class GateVerdict(StrEnum):
    """What a gate says about a run."""

    PASSED = "passed"  #: every condition held
    FAILED = "failed"  #: at least one did not
    PENDING = "pending"  #: the run is still going; nothing is decided yet


class ConditionStatus(StrEnum):
    """What one condition says."""

    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"  #: could not be evaluated: there was nothing to compare with
    PENDING = "pending"  #: only the run-finished condition, while the run is in flight


# ----------------------------------------------------------------- the rules


class GateRules(_Base):
    """The conditions a project's runs must meet. ``None`` leaves a rule out.

    The thresholds are inclusive — ``min_pass_rate: 95`` passes a run at exactly
    95% — and every one reads a number defined in ``docs/metrics.md``.
    """

    min_tests: Count = Field(
        default=1,
        description="At least this many tests ran: passed, failed or errored — skipped and "
        "cancelled tests did not run. Stops an empty report from passing. 0 turns it off.",
    )
    min_pass_rate: Percent | None = Field(
        default=None, description="The run's pass rate is at least this percentage."
    )
    max_failures: Count | None = Field(
        default=None,
        description="At most this many tests failed — failed, errored or passed when expected "
        "to fail, by their last attempt. A test that passed on a retry did not fail.",
    )
    max_flaky: Count | None = Field(
        default=None,
        description="At most this many tests both failed and passed within the run.",
    )
    max_newly_failing: Count | None = Field(
        default=None,
        description="At most this many tests fail here that did not fail in the baseline run.",
    )
    max_pass_rate_drop: Percent | None = Field(
        default=None,
        description="The pass rate fell by at most this many percentage points against the "
        "baseline run.",
    )
    max_new_failure_groups: Count | None = Field(
        default=None,
        description="At most this many failure groups were seen for the first time in this run.",
    )
    max_regressions: Count | None = Field(
        default=None,
        description="At most this many failure groups that were marked fixed failed again.",
    )
    baseline_branch: ShortText | None = Field(
        default=None,
        description="Compare with the newest finished run on this branch — `main`, for a pull "
        "request — instead of the previous run on the run's own branch. Everything else that "
        "makes runs comparable still has to match: project, team, component, test type and "
        "environment.",
    )

    @field_validator("baseline_branch")
    @classmethod
    def _blank_is_unset(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def _says_something(self) -> GateRules:
        if not self.min_tests and all(getattr(self, name) is None for name in _THRESHOLDS):
            raise ValueError(
                "a gate needs at least one rule: with none, every run would pass it. "
                "Remove the project's gate to judge it by the default gate instead."
            )
        return self


#: The rules that are thresholds, in the order a verdict lists them.
_THRESHOLDS: tuple[str, ...] = (
    "max_failures",
    "min_pass_rate",
    "max_flaky",
    "max_newly_failing",
    "max_pass_rate_drop",
    "max_new_failure_groups",
    "max_regressions",
)

#: Every rule a gate can have, in the order a verdict lists them.
RULES: tuple[str, ...] = ("min_tests", *_THRESHOLDS)


def default_rules() -> GateRules:
    """The gate for a project without one of its own: nothing failed, and something ran.

    A function rather than a module-level instance because the models are
    mutable, and a default that one caller could change for every other caller
    is not a default.
    """
    return GateRules(max_failures=0)


class ProjectGate(_Base):
    """A project's gate: its own rules, or the default ones when it has none."""

    project_key: Slug
    configured: bool = Field(
        description="False when the project has no gate of its own and is judged by the "
        "default gate."
    )
    rules: GateRules
    updated_at: AwareDatetime | None = Field(
        default=None, description="When the project's gate was last set; null for the default."
    )


class GateList(_Base):
    """Every project that has a gate of its own, and the gate the rest are judged by."""

    gates: list[ProjectGate] = Field(default_factory=list)
    default: GateRules = Field(default_factory=default_rules)


# --------------------------------------------------------------- the verdict


class _Answer(_Base):
    """Part of a verdict: produced by a server, read by a client.

    Everything a publisher *sends* refuses unknown fields, because there an
    unknown field is a typo. Here it is a newer server, so it is ignored: a CI
    job pinned to an older ``test-base`` keeps reading the verdicts of a newer
    one, and a condition added later still arrives with its label, its figures
    and its sentence, ready to show.
    """

    model_config = ConfigDict(extra="ignore")


class GateItem(_Answer):
    """A test or a failure group behind one condition's number."""

    kind: Literal["test", "failure_group"]
    id: ShortText = Field(description="A test id, or a failure group's fingerprint.")
    name: ShortText
    detail: ShortText | None = Field(
        default=None, description="The test's suite, or the failure's exception type."
    )


class GateCondition(_Answer):
    """One rule, applied to one run.

    ``threshold`` and ``actual`` are for scripts; ``expected`` and ``observed``
    are the same two values written for a person, so the dashboard, the
    terminal and a pull request comment print them identically without each
    knowing how to format a percentage. ``summary`` is the condition in one
    sentence.
    """

    rule: ShortText = Field(description="The rule's name, or `run_finished`.")
    label: ShortText
    status: ConditionStatus
    threshold: float | None = None
    actual: float | None = None
    expected: ShortText = ""
    observed: ShortText = ""
    summary: ShortText = ""
    compares: bool = Field(
        default=False, description="True when the condition reads the baseline run."
    )
    items: list[GateItem] = Field(
        default_factory=list, description=f"The first {MAX_ITEMS} of them, by name."
    )
    items_total: int = Field(default=0, description="How many items there are in all.")


class GateBaseline(_Answer):
    """The run the comparing conditions were measured against."""

    run_id: uuid.UUID
    branch: ShortText | None = None
    started_at: AwareDatetime | None = None


class GateResult(_VersionedBase):
    """A run's verdict against its project's gate, and every condition behind it."""

    model_config = ConfigDict(extra="ignore")

    run_id: uuid.UUID
    project_key: Slug
    run_name: ShortText | None = None
    test_type: TestType = TestType.OTHER
    environment: ShortText | None = None
    branch: ShortText | None = None
    commit_sha: ShortText | None = None
    run_status: RunStatus
    shards: ShardProgress | None = None
    counts: RunCounts = Field(default_factory=RunCounts)
    verdict: GateVerdict
    summary: ShortText = Field(description="The verdict in one sentence.")
    source: GateSource = Field(description="Whose rules: the project's own gate, or the default.")
    baseline_branch: ShortText | None = Field(
        default=None, description="The gate's baseline branch, when it names one."
    )
    baseline: GateBaseline | None = Field(
        default=None, description="The run it was compared with, when there was one."
    )
    conditions: list[GateCondition] = Field(default_factory=list)
    evaluated_at: AwareDatetime = Field(default_factory=utcnow)


# ---------------------------------------------------------------- evaluation


def evaluate_gate(
    detail: RunDetail,
    rules: GateRules,
    *,
    comparison: RunComparison | None,
    source: GateSource = "project",
    now: datetime | None = None,
) -> GateResult:
    """Judge one run by a gate's rules.

    ``comparison`` is the run measured against its baseline — the newest
    *finished* comparable run, on ``rules.baseline_branch`` when the gate names
    one — or ``None`` when there is no such run. It is passed in rather than
    taken from ``detail.comparison``, which is against the previous run on the
    same branch whether or not that run has finished.
    """
    run = detail.run
    counts = run.counts
    against = f"vs {rules.baseline_branch}" if rules.baseline_branch else "vs the previous run"
    conditions = [_run_finished(run)]
    if rules.min_tests:
        conditions.append(_min_tests(counts, rules.min_tests))
    if rules.max_failures is not None:
        conditions.append(_max_failures(counts, detail.tests, rules.max_failures))
    if rules.min_pass_rate is not None:
        conditions.append(_min_pass_rate(counts, rules.min_pass_rate))
    if rules.max_flaky is not None:
        conditions.append(_max_flaky(counts, detail.tests, rules.max_flaky))
    if rules.max_newly_failing is not None:
        conditions.append(
            _max_newly_failing(comparison, detail.tests, rules, rules.max_newly_failing, against)
        )
    if rules.max_pass_rate_drop is not None:
        conditions.append(_max_pass_rate_drop(comparison, rules, rules.max_pass_rate_drop, against))
    if rules.max_new_failure_groups is not None:
        fresh = [group for group in detail.failure_groups if group.new]
        conditions.append(_max_new_groups(fresh, rules.max_new_failure_groups))
    if rules.max_regressions is not None:
        regressed = [group for group in detail.failure_groups if group.regressed]
        conditions.append(_max_regressions(regressed, rules.max_regressions))

    verdict = _verdict(conditions)
    baseline = (
        GateBaseline(
            run_id=comparison.baseline_run_id,
            branch=rules.baseline_branch or run.context.branch,
            started_at=comparison.baseline_started_at,
        )
        if comparison is not None and comparison.baseline_run_id is not None
        else None
    )
    return GateResult(
        run_id=run.id,
        project_key=run.project_key,
        run_name=run.name,
        test_type=run.test_type,
        environment=run.context.environment,
        branch=run.context.branch,
        commit_sha=run.context.commit_sha,
        run_status=run.status,
        shards=run.shards,
        counts=counts,
        verdict=verdict,
        summary=_summary(verdict, conditions, counts),
        source=source,
        baseline_branch=rules.baseline_branch,
        baseline=baseline,
        conditions=conditions,
        evaluated_at=now or utcnow(),
    )


def _verdict(conditions: Sequence[GateCondition]) -> GateVerdict:
    if any(condition.status is ConditionStatus.PENDING for condition in conditions):
        return GateVerdict.PENDING
    if any(condition.status is ConditionStatus.FAILED for condition in conditions):
        return GateVerdict.FAILED
    return GateVerdict.PASSED


def _summary(verdict: GateVerdict, conditions: Sequence[GateCondition], counts: RunCounts) -> str:
    if verdict is GateVerdict.PENDING:
        return f"Pending: {conditions[0].summary}."
    if verdict is GateVerdict.FAILED:
        failed = [c.summary for c in conditions if c.status is ConditionStatus.FAILED]
        return "Failed: " + "; ".join(failed) + "."
    ran = _plural(counts.executed, "test")
    rate = counts.pass_rate
    return f"Passed: {ran} ran, {_percent(rate)} passed." if rate is not None else f"Passed: {ran}."


# ------------------------------------------------------------ the conditions


def _run_finished(run: TestRun) -> GateCondition:
    shards = run.shards
    if run.is_live:
        status = ConditionStatus.PENDING
        if shards is not None:
            observed = f"{len(shards.finished):,} of {shards.total:,} shards in"
            summary = f"the run is still going, {observed}"
        else:
            observed, summary = "running", "the run is still going"
    elif run.status is RunStatus.CANCELLED:
        status = ConditionStatus.FAILED
        observed, summary = "cancelled", "the run was cancelled before it finished"
    else:
        status = ConditionStatus.PASSED
        observed = f"all {shards.total:,} shards in" if shards is not None else "finished"
        summary = "the run finished"
    return GateCondition(
        rule="run_finished",
        label="Run finished",
        status=status,
        expected="finished",
        observed=observed,
        summary=summary,
    )


def _min_tests(counts: RunCounts, minimum: int) -> GateCondition:
    ran = counts.executed
    met = ran >= minimum
    if met:
        summary = f"{_plural(ran, 'test')} ran"
    else:
        # Skipped tests are the usual reason nothing ran, and the first thing
        # a reader of "no test ran" goes to check.
        notes = [f"needs {minimum:,}"]
        if counts.skipped:
            notes.append(f"{counts.skipped:,} skipped")
        lead = "no test ran" if ran == 0 else f"only {_plural(ran, 'test')} ran"
        summary = f"{lead} ({', '.join(notes)})"
    return GateCondition(
        rule="min_tests",
        label="Tests that ran",
        status=_met(met),
        threshold=minimum,
        actual=ran,
        expected=f"at least {minimum:,}",
        observed=f"{ran:,}",
        summary=summary,
    )


def _max_failures(counts: RunCounts, tests: Sequence[TestCase], maximum: int) -> GateCondition:
    failures = counts.failed + counts.error + counts.xpassed
    met = failures <= maximum
    if failures == 0:
        summary = "no test failed"
    else:
        summary = f"{_plural(failures, 'test')} failed (allows {maximum:,})"
    return GateCondition(
        rule="max_failures",
        label="Failed tests",
        status=_met(met),
        threshold=maximum,
        actual=failures,
        expected=f"at most {maximum:,}",
        observed=f"{failures:,}",
        summary=summary,
        **_tests(test for test in tests if is_failureish(test.status)),
    )


def _min_pass_rate(counts: RunCounts, minimum: float) -> GateCondition:
    rate = counts.pass_rate
    expected = f"at least {_percent(minimum)}"
    if rate is None:
        return GateCondition(
            rule="min_pass_rate",
            label="Pass rate",
            status=ConditionStatus.FAILED,
            threshold=minimum,
            expected=expected,
            observed="—",
            summary="no pass rate, because no test ran",
        )
    return GateCondition(
        rule="min_pass_rate",
        label="Pass rate",
        status=_met(rate >= minimum),
        threshold=minimum,
        actual=rate,
        expected=expected,
        observed=_percent(rate),
        summary=f"{_percent(rate)} passed (needs {_percent(minimum)})",
    )


def _max_flaky(counts: RunCounts, tests: Sequence[TestCase], maximum: int) -> GateCondition:
    flaky = counts.flaky
    summary = (
        "no test was flaky"
        if flaky == 0
        else f"{_plural(flaky, 'flaky test')} (allows {maximum:,})"
    )
    return GateCondition(
        rule="max_flaky",
        label="Flaky tests",
        status=_met(flaky <= maximum),
        threshold=maximum,
        actual=flaky,
        expected=f"at most {maximum:,}",
        observed=f"{flaky:,}",
        summary=summary,
        **_tests(test for test in tests if test.flaky),
    )


def _nothing_to_compare(rules: GateRules) -> str:
    if rules.baseline_branch:
        return f"no finished run on {rules.baseline_branch} to compare with"
    return "no earlier finished run like this one to compare with"


def _max_newly_failing(
    comparison: RunComparison | None,
    tests: Sequence[TestCase],
    rules: GateRules,
    maximum: int,
    against: str,
) -> GateCondition:
    common: dict[str, Any] = {
        "rule": "max_newly_failing",
        "label": "Newly failing",
        "threshold": maximum,
        "expected": f"at most {maximum:,}",
        "compares": True,
    }
    if comparison is None:
        return GateCondition(
            status=ConditionStatus.SKIPPED,
            observed="—",
            summary=_nothing_to_compare(rules),
            **common,
        )
    newly = comparison.newly_failing
    count = len(newly)
    if count == 0:
        summary = f"nothing newly failing {against}"
    else:
        summary = f"{_plural(count, 'test')} newly failing {against} (allows {maximum:,})"
    by_id = {test.id: test for test in tests}
    return GateCondition(
        status=_met(count <= maximum),
        actual=count,
        observed=f"{count:,}",
        summary=summary,
        **_tests(by_id[test_id] for test_id in newly if test_id in by_id),
        **common,
    )


def _max_pass_rate_drop(
    comparison: RunComparison | None, rules: GateRules, maximum: float, against: str
) -> GateCondition:
    common: dict[str, Any] = {
        "rule": "max_pass_rate_drop",
        "label": "Pass-rate drop",
        "threshold": maximum,
        "expected": f"at most {_points(maximum)}",
        "compares": True,
    }
    if comparison is None or comparison.pass_rate_delta is None:
        summary = (
            _nothing_to_compare(rules)
            if comparison is None
            else "no pass rate to compare: no test ran in one of the two runs"
        )
        return GateCondition(
            status=ConditionStatus.SKIPPED, observed="—", summary=summary, **common
        )
    delta = comparison.pass_rate_delta
    drop = max(0.0, -delta)
    if delta < 0:
        observed = f"fell {_points(drop)}"
    elif delta > 0:
        observed = f"rose {_points(delta)}"
    else:
        observed = "unchanged"
    summary = f"pass rate {observed} {against}"
    if drop > maximum:
        summary += f" (allows {_points(maximum)})"
    return GateCondition(
        status=_met(drop <= maximum),
        actual=round(drop, 2),
        observed=observed,
        summary=summary,
        **common,
    )


def _max_new_groups(groups: Sequence[RunFailureGroup], maximum: int) -> GateCondition:
    count = len(groups)
    summary = (
        "no failure is new"
        if count == 0
        else f"{_plural(count, 'new failure group')} (allows {maximum:,})"
    )
    return GateCondition(
        rule="max_new_failure_groups",
        label="New failure groups",
        status=_met(count <= maximum),
        threshold=maximum,
        actual=count,
        expected=f"at most {maximum:,}",
        observed=f"{count:,}",
        summary=summary,
        **_groups(groups),
    )


def _max_regressions(groups: Sequence[RunFailureGroup], maximum: int) -> GateCondition:
    count = len(groups)
    summary = (
        "no failure marked fixed came back"
        if count == 0
        else f"{_plural(count, 'failure')} marked fixed failed again (allows {maximum:,})"
    )
    return GateCondition(
        rule="max_regressions",
        label="Regressions",
        status=_met(count <= maximum),
        threshold=maximum,
        actual=count,
        expected=f"at most {maximum:,}",
        observed=f"{count:,}",
        summary=summary,
        **_groups(groups),
    )


# ------------------------------------------------------------------- helpers


def _met(met: bool) -> ConditionStatus:
    return ConditionStatus.PASSED if met else ConditionStatus.FAILED


def _tests(tests: Iterable[TestCase]) -> dict[str, Any]:
    chosen = list(tests)
    return {
        "items": [
            GateItem(kind="test", id=str(test.id), name=test.name, detail=test.suite_path)
            for test in chosen[:MAX_ITEMS]
        ],
        "items_total": len(chosen),
    }


def _groups(groups: Sequence[RunFailureGroup]) -> dict[str, Any]:
    return {
        "items": [
            GateItem(
                kind="failure_group",
                id=group.fingerprint,
                name=group.title,
                detail=group.exception_type,
            )
            for group in groups[:MAX_ITEMS]
        ],
        "items_total": len(groups),
    }


def _plural(count: int, noun: str) -> str:
    """``1 test``, ``1,204 tests``."""
    return f"{count:,} {noun}" + ("" if count == 1 else "s")


def _number(value: float) -> str:
    """At most two decimals, none that are zeros: ``91.4``, ``95``, ``0.25``."""
    text = f"{value:,.2f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _percent(value: float | None) -> str:
    return "—" if value is None else f"{_number(value)}%"


def _points(value: float) -> str:
    return f"{_number(value)} point" + ("" if value == 1 else "s")
