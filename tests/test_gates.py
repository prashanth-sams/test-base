"""Quality gates, as rules: the verdict a run gets, worked out by hand.

Pure functions over hand-built runs — no database, no server. The API tests in
``test_gates_api.py`` check that the same verdicts come back over HTTP from real
stored runs; this file pins down what each rule means, which is the part a
pull request's check is going to be argued over.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from test_base.domain.gates import (
    MAX_ITEMS,
    ConditionStatus,
    GateResult,
    GateRules,
    GateVerdict,
    default_rules,
    evaluate_gate,
)
from test_base.domain.models import (
    RunComparison,
    RunContext,
    RunCounts,
    RunDetail,
    RunFailureGroup,
    ShardProgress,
    TestAttempt,
    TestCase,
    TestRun,
    utcnow,
)
from test_base.domain.status import RunStatus, TestStatus, is_failureish

RUN_ID = uuid.uuid4()
SUITE_ID = uuid.uuid4()
WORKSPACE = uuid.uuid4()

P = TestStatus.PASSED
F = TestStatus.FAILED
E = TestStatus.ERROR
S = TestStatus.SKIPPED


def case(name: str, *statuses: TestStatus, suite: str = "tests/test_cart.py") -> TestCase:
    """A test with one attempt per status, in order: ``case("t", F, P)`` passed on a retry.

    No status at all is one attempt that passed.
    """
    statuses = statuses or (P,)
    test_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{suite}::{name}")
    return TestCase(
        id=test_id,
        run_id=RUN_ID,
        suite_id=SUITE_ID,
        name=name,
        suite_path=suite,
        attempts=[
            TestAttempt(
                id=uuid.uuid4(),
                test_id=test_id,
                run_id=RUN_ID,
                attempt_number=number,
                status=status,
            )
            for number, status in enumerate(statuses, start=1)
        ],
    )


def run(
    *tests: TestCase,
    status: RunStatus | None = None,
    shards: ShardProgress | None = None,
    groups: tuple[RunFailureGroup, ...] = (),
    branch: str = "feature/basket",
) -> RunDetail:
    """A run of these tests, with its counts folded the way storage folds them."""
    counts = RunCounts()
    for test in tests:
        counts.add(test.status)
        counts.flaky += int(test.flaky)
        counts.retried += int(len(test.attempts) > 1)
    if status is None:
        failing = any(is_failureish(test.status) for test in tests)
        status = RunStatus.FAILED if failing else RunStatus.PASSED
    return RunDetail(
        run=TestRun(
            id=RUN_ID,
            workspace_id=WORKSPACE,
            project_key="payments-api",
            status=status,
            counts=counts,
            shards=shards,
            context=RunContext(branch=branch, environment="ci"),
        ),
        tests=list(tests),
        failure_groups=list(groups),
    )


def compared(
    *, newly_failing: tuple[TestCase, ...] = (), pass_rate_delta: float | None = 0.0
) -> RunComparison:
    return RunComparison(
        baseline_run_id=uuid.uuid4(),
        baseline_started_at=utcnow() - timedelta(hours=3),
        pass_rate_delta=pass_rate_delta,
        newly_failing=[test.id for test in newly_failing],
    )


def group(title: str, *, new: bool = False, regressed: bool = False) -> RunFailureGroup:
    return RunFailureGroup(
        fingerprint=uuid.uuid4().hex[:16], title=title, new=new, regressed=regressed
    )


def judge(
    detail: RunDetail, rules: GateRules | None = None, comparison: RunComparison | None = None
) -> GateResult:
    return evaluate_gate(detail, rules or default_rules(), comparison=comparison)


def condition(result: GateResult, rule: str) -> Any:
    found = [entry for entry in result.conditions if entry.rule == rule]
    assert len(found) == 1, [entry.rule for entry in result.conditions]
    return found[0]


# ------------------------------------------------------------ the default gate


def test_the_default_gate_passes_a_run_where_everything_passed() -> None:
    result = judge(run(case("adds"), case("removes")))
    assert result.verdict is GateVerdict.PASSED
    assert result.summary == "Passed: 2 tests ran, 100% passed."
    assert [entry.rule for entry in result.conditions] == [
        "run_finished",
        "min_tests",
        "max_failures",
    ]


def test_the_default_gate_fails_on_one_failure_and_names_it() -> None:
    result = judge(run(case("adds"), case("removes", F)))
    assert result.verdict is GateVerdict.FAILED
    failures = condition(result, "max_failures")
    assert failures.status is ConditionStatus.FAILED
    assert (failures.actual, failures.threshold) == (1, 0)
    assert [item.name for item in failures.items] == ["removes"]
    assert failures.items[0].detail == "tests/test_cart.py"
    assert result.summary == "Failed: 1 test failed (allows 0)."


def test_errors_and_unexpected_passes_are_failures_as_the_run_status_says() -> None:
    """An xpass fails the run (storage's fold), so it fails the gate: one definition."""
    result = judge(run(case("a", E), case("b", TestStatus.XPASSED), case("c")))
    assert condition(result, "max_failures").actual == 2


def test_a_test_that_passed_on_a_retry_did_not_fail() -> None:
    """Counted by its last attempt, like every number in Test Base — but still flaky."""
    retried = case("flaky", F, P)
    result = judge(run(retried), GateRules(max_failures=0, max_flaky=0))
    assert condition(result, "max_failures").status is ConditionStatus.PASSED
    flaky = condition(result, "max_flaky")
    assert flaky.status is ConditionStatus.FAILED
    assert [item.name for item in flaky.items] == ["flaky"]


# ------------------------------------------------------------- empty reports


def test_a_run_with_no_tests_fails_even_with_nothing_failed() -> None:
    result = judge(run(status=RunStatus.UNKNOWN))
    assert result.verdict is GateVerdict.FAILED
    assert condition(result, "min_tests").summary == "no test ran (needs 1)"


def test_skipped_tests_did_not_run_and_the_gate_says_how_many_were_skipped() -> None:
    result = judge(run(case("a", S), case("b", S)))
    minimum = condition(result, "min_tests")
    assert minimum.status is ConditionStatus.FAILED
    assert minimum.summary == "no test ran (needs 1, 2 skipped)"


def test_min_tests_zero_turns_the_floor_off() -> None:
    result = judge(run(status=RunStatus.UNKNOWN), GateRules(min_tests=0, max_failures=0))
    assert result.verdict is GateVerdict.PASSED
    assert "min_tests" not in [entry.rule for entry in result.conditions]


def test_min_tests_counts_only_tests_that_ran() -> None:
    result = judge(run(case("a"), case("b", S), case("c", F)), GateRules(min_tests=3))
    minimum = condition(result, "min_tests")
    assert (minimum.actual, minimum.status) == (2, ConditionStatus.FAILED)
    assert minimum.summary == "only 2 tests ran (needs 3, 1 skipped)"


# ------------------------------------------------------------------- pending


def test_a_run_still_going_is_pending_however_good_it_looks() -> None:
    result = judge(run(case("a"), status=RunStatus.RUNNING))
    assert result.verdict is GateVerdict.PENDING
    assert condition(result, "run_finished").status is ConditionStatus.PENDING
    assert condition(result, "max_failures").status is ConditionStatus.PASSED


def test_a_run_still_going_is_pending_however_bad_it_looks() -> None:
    """A failure so far may still pass on a retry; the verdict waits for the end."""
    result = judge(run(case("a", F), status=RunStatus.RUNNING))
    assert result.verdict is GateVerdict.PENDING
    assert condition(result, "max_failures").status is ConditionStatus.FAILED


def test_a_sharded_run_says_how_many_shards_are_in() -> None:
    shards = ShardProgress(total=4, finished=[1, 3, 4])
    result = judge(run(case("a"), status=RunStatus.RUNNING, shards=shards))
    finished = condition(result, "run_finished")
    assert finished.observed == "3 of 4 shards in"
    assert result.summary == "Pending: the run is still going, 3 of 4 shards in."


def test_a_cancelled_run_fails_rather_than_passing_on_what_it_managed() -> None:
    result = judge(run(case("a"), status=RunStatus.CANCELLED))
    assert result.verdict is GateVerdict.FAILED
    assert condition(result, "run_finished").summary == "the run was cancelled before it finished"


# ----------------------------------------------------------------- pass rate


def test_the_pass_rate_threshold_is_inclusive() -> None:
    tests = [case(f"t{n}") for n in range(19)] + [case("t19", F)]
    result = judge(run(*tests), GateRules(min_pass_rate=95))
    rate = condition(result, "min_pass_rate")
    assert (rate.actual, rate.status) == (95.0, ConditionStatus.PASSED)
    assert rate.expected == "at least 95%"
    assert rate.observed == "95%"


def test_a_pass_rate_below_the_threshold_fails() -> None:
    result = judge(run(case("a"), case("b"), case("c", F)), GateRules(min_pass_rate=90))
    assert condition(result, "min_pass_rate").summary == "66.67% passed (needs 90%)"
    assert result.verdict is GateVerdict.FAILED


def test_no_pass_rate_at_all_fails_the_pass_rate_rule() -> None:
    result = judge(run(case("a", S)), GateRules(min_tests=0, min_pass_rate=50))
    rate = condition(result, "min_pass_rate")
    assert rate.status is ConditionStatus.FAILED
    assert rate.observed == "—"


# --------------------------------------------------------------- comparisons


def test_newly_failing_is_skipped_when_there_is_nothing_to_compare_with() -> None:
    """Shown, never quietly met: a typo in the baseline branch looks exactly like this."""
    rules = GateRules(max_newly_failing=0, baseline_branch="main")
    result = judge(run(case("a")), rules, comparison=None)
    newly = condition(result, "max_newly_failing")
    assert newly.status is ConditionStatus.SKIPPED
    assert newly.summary == "no finished run on main to compare with"
    assert result.verdict is GateVerdict.PASSED
    assert result.baseline is None


def test_without_a_baseline_branch_it_compares_with_the_previous_run() -> None:
    result = judge(run(case("a")), GateRules(max_newly_failing=0), comparison=None)
    summary = condition(result, "max_newly_failing").summary
    assert summary == "no earlier finished run like this one to compare with"


def test_newly_failing_tests_fail_the_gate_and_are_named() -> None:
    broken = case("totals", F)
    rules = GateRules(max_newly_failing=0, baseline_branch="main")
    result = judge(
        run(case("adds"), broken, case("old", F)),
        rules,
        comparison=compared(newly_failing=(broken,)),
    )
    newly = condition(result, "max_newly_failing")
    assert newly.status is ConditionStatus.FAILED
    assert newly.compares is True
    assert [item.name for item in newly.items] == ["totals"]
    assert newly.summary == "1 test newly failing vs main (allows 0)"
    assert result.baseline is not None
    assert result.baseline.branch == "main"


def test_a_failure_already_failing_on_the_baseline_does_not_count_as_new() -> None:
    """The point of comparing: a pull request is not blamed for what main already broke."""
    rules = GateRules(max_newly_failing=0, baseline_branch="main")
    result = judge(run(case("old", F)), rules, comparison=compared())
    assert result.verdict is GateVerdict.PASSED
    assert condition(result, "max_newly_failing").summary == "nothing newly failing vs main"


@pytest.mark.parametrize(
    ("delta", "observed", "status"),
    [
        (-1.5, "fell 1.5 points", ConditionStatus.PASSED),
        (-2.0, "fell 2 points", ConditionStatus.PASSED),
        (-2.01, "fell 2.01 points", ConditionStatus.FAILED),
        (0.0, "unchanged", ConditionStatus.PASSED),
        (3.0, "rose 3 points", ConditionStatus.PASSED),
    ],
)
def test_the_pass_rate_may_fall_by_at_most_the_allowance(
    delta: float, observed: str, status: ConditionStatus
) -> None:
    result = judge(
        run(case("a")),
        GateRules(max_pass_rate_drop=2),
        comparison=compared(pass_rate_delta=delta),
    )
    drop = condition(result, "max_pass_rate_drop")
    assert (drop.observed, drop.status) == (observed, status)


def test_a_drop_with_no_pass_rate_on_one_side_is_skipped() -> None:
    result = judge(
        run(case("a")), GateRules(max_pass_rate_drop=1), comparison=compared(pass_rate_delta=None)
    )
    assert condition(result, "max_pass_rate_drop").status is ConditionStatus.SKIPPED


# ------------------------------------------------------------ failure groups


def test_new_failure_groups_and_regressions() -> None:
    groups = (
        group("TimeoutError: issuer did not respond", new=True),
        group("AssertionError: expected 200 but got 502", regressed=True),
        group("KeyError: 'scope'"),
    )
    rules = GateRules(max_new_failure_groups=0, max_regressions=0)
    result = judge(run(case("a", F), groups=groups), rules)
    fresh = condition(result, "max_new_failure_groups")
    back = condition(result, "max_regressions")
    assert [item.name for item in fresh.items] == ["TimeoutError: issuer did not respond"]
    assert fresh.items[0].kind == "failure_group"
    assert [item.name for item in back.items] == ["AssertionError: expected 200 but got 502"]
    assert result.verdict is GateVerdict.FAILED
    assert result.summary == (
        "Failed: 1 new failure group (allows 0); 1 failure marked fixed failed again (allows 0)."
    )


# --------------------------------------------------------------------- items


def test_a_condition_names_at_most_max_items_but_counts_all_of_them() -> None:
    tests = [case(f"t{n:03d}", F) for n in range(MAX_ITEMS + 15)]
    failures = condition(judge(run(*tests)), "max_failures")
    assert len(failures.items) == MAX_ITEMS
    assert failures.items_total == MAX_ITEMS + 15


# --------------------------------------------------------------------- rules


def test_a_gate_that_passes_every_run_is_refused() -> None:
    with pytest.raises(ValidationError, match="at least one rule"):
        GateRules(min_tests=0)


def test_a_misspelt_rule_is_refused_not_ignored() -> None:
    """``min_pass_rat`` silently dropped would be a gate that is not there."""
    with pytest.raises(ValidationError):
        GateRules.model_validate({"min_pass_rat": 95})


@pytest.mark.parametrize(
    "rules",
    [{"min_pass_rate": 100.5}, {"min_pass_rate": -1}, {"max_failures": -1}, {"min_tests": -1}],
)
def test_thresholds_are_bounded(rules: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        GateRules.model_validate(rules)


def test_a_blank_baseline_branch_means_none() -> None:
    assert GateRules(max_newly_failing=0, baseline_branch="   ").baseline_branch is None


def test_the_default_gate_is_a_fresh_object_every_time() -> None:
    first = default_rules()
    first.max_failures = 5
    assert default_rules().max_failures == 0


# --------------------------------------------------------- reading a verdict


def test_a_verdict_from_a_newer_server_still_reads() -> None:
    """An older CI client must not fail on a field a newer server added."""
    payload = judge(run(case("a"))).model_dump(mode="json")
    payload["confidence"] = "high"
    payload["conditions"][0]["weight"] = 3
    payload["conditions"][0]["items"] = [{"kind": "test", "id": "x", "name": "y", "flavour": "new"}]
    restored = GateResult.model_validate(payload)
    assert restored.verdict is GateVerdict.PASSED


def test_a_verdict_round_trips() -> None:
    original = judge(run(case("a"), case("b", F)), GateRules(max_failures=0, min_pass_rate=10))
    assert GateResult.model_validate(original.model_dump(mode="json")) == original
