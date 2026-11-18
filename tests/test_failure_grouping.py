"""Failure groups and triage: what counts as "the same failure", and what a verdict on one does.

Three layers, tested in the order they depend on each other:

* the grouping rules in ``domain.failures`` — pure functions, no database;
* the fold and the API — that failing attempts land in the right groups, that
  the counts are read from the runs a filter selects, and that triage is
  recorded, searched, guarded and never mistaken for a result;
* the migration that backfills groups for history recorded before them, and
  the dashboard store's half of the Failures page.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa

from test_base.api.app import create_app, web_root
from test_base.api.security import generate_token, hash_token
from test_base.config import Settings
from test_base.domain.failures import (
    MAX_SIGNATURE,
    case_location,
    fingerprint_of,
    signature_of,
    title_of,
)
from test_base.domain.models import FailureDetail, utcnow
from test_base.domain.status import TestStatus
from tests.conftest import EventFactory

PROJECT = "payments-api"
JUNIT_TRACE = """org.opentest4j.AssertionFailedError: expected: <true> but was: <false>
\tat org.junit.jupiter.api.AssertionUtils.fail(AssertionUtils.java:55)
\tat org.junit.jupiter.api.AssertTrue.assertTrue(AssertTrue.java:40)
\tat org.junit.jupiter.api.Assertions.assertTrue(Assertions.java:179)
\tat com.example.checkout.{test}(CartTest.java:{line})
\tat java.base/java.lang.reflect.Method.invoke(Method.java:580)"""


def timeout(ms: int) -> FailureDetail:
    return FailureDetail(type="TimeoutError", message=f"issuer did not respond within {ms}ms")


def bad_status(code: int) -> FailureDetail:
    return FailureDetail(type="AssertionError", message=f"expected status 200 but got {code}")


def signature(*args: Any, **kwargs: Any) -> str | None:
    found = signature_of(*args, **kwargs)
    return found.text if found else None


# ================================================================ the rules


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("issuer did not respond within 3000ms", "issuer did not respond within 3412ms"),
        ("took 1.92s, budget 1.50s", "took 2.07s, budget 1.50s"),
        ("lock held since 2026-11-17T08:00:01.123Z", "lock held since 2026-11-18T19:14:59Z"),
        ("deadline 08:00:01 passed", "deadline 23:14:59 passed"),
        (
            "order 3f2c6a1e-8b7d-4c1a-9e2f-0a1b2c3d4e5f was not found",
            "order 9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a was not found",
        ),
        ("commit 9f3ab21c7d4e not deployed", "commit 0c1d2e3f4a5b not deployed"),
        ("<Basket object at 0x7f3a2b10c0d0> is frozen", "<Basket object at 0x10b2f4e80> is frozen"),
        (
            "cannot read /tmp/pytest-of-ci/pytest-12/test_export0/out.json",
            "cannot read /tmp/pytest-of-ci/pytest-97/test_export0/out.json",
        ),
        ("Connection refused: rate-service:8080", "Connection refused: rate-service:18080"),
        ("ledger PAYMENTS-4821 is locked", "ledger PAYMENTS-1907 is locked"),
    ],
)
def test_values_that_change_every_run_do_not_split_a_group(first: str, second: str) -> None:
    assert signature("Error", first, None) == signature("Error", second, None)


def test_small_numbers_are_the_point_of_the_message() -> None:
    """A 502 and a 404 are two different problems; merging them hides one."""
    assert signature("AssertionError", "expected status 200 but got 502", None) != signature(
        "AssertionError", "expected status 200 but got 404", None
    )


def test_only_the_first_line_counts() -> None:
    first = "issuer did not respond within 3000ms\nretry 1 of 3 at 08:00:01\nbody: {...}"
    second = "issuer did not respond within 3000ms\n\nupstream said: 503 at 09:12:44"
    assert signature("TimeoutError", first, None) == signature("TimeoutError", second, None)


def test_a_type_the_message_repeats_is_said_once() -> None:
    assert signature("AssertionError", "AssertionError: ledger is empty", None) == (
        "AssertionError: ledger is empty"
    )
    assert signature("AssertionError", "ledger is empty", None) == "AssertionError: ledger is empty"


def test_a_message_that_names_something_groups_across_tests() -> None:
    """The outage behind twenty red tests is one problem: the test is no part of it."""
    one = signature_of("AssertionError", "expected status 200 but got 502", None, test="t::a")
    two = signature_of("AssertionError", "expected status 200 but got 502", None, test="t::b")
    assert one is not None and two is not None
    assert one == two
    assert one.location is None


@pytest.mark.parametrize(
    "message",
    [
        "expected: <true> but was: <false>",
        "False is not true",
        "assert False",
        "assert 0 == 1",
        "expect(received).toBe(expected) // Object.is equality",
        "expect(locator).toBeVisible() failed",
        "locator.click: Timeout 30000ms exceeded.",
        "expected:<19.99> but was:<19.98>",
    ],
)
def test_a_message_that_names_nothing_is_told_apart_by_its_test(message: str) -> None:
    """Every test that asserts `True` fails with the same words; they are not one failure."""
    one = signature_of("AssertionError", message, None, test=case_location("tests/a.py", "t1"))
    two = signature_of("AssertionError", message, None, test=case_location("tests/a.py", "t2"))
    assert one is not None and two is not None
    assert one.text != two.text
    assert one.location == "in tests/a.py::t1"
    assert one.text.endswith(" in tests/a.py::t1")


def test_a_stack_trace_says_where_past_the_frameworks_own_frames() -> None:
    one = signature_of(
        "org.opentest4j.AssertionFailedError",
        "expected: <true> but was: <false>",
        JUNIT_TRACE.format(test="CartTest.totals", line=42),
        test="CartTest::totals",
    )
    same_place_edited = signature_of(
        "org.opentest4j.AssertionFailedError",
        "expected: <true> but was: <false>",
        JUNIT_TRACE.format(test="CartTest.totals", line=57),
        test="CartTest::totals",
    )
    elsewhere = signature_of(
        "org.opentest4j.AssertionFailedError",
        "expected: <true> but was: <false>",
        JUNIT_TRACE.format(test="CartTest.discounts", line=42),
        test="CartTest::discounts",
    )
    assert one is not None and elsewhere is not None
    assert one.location == "at com.example.checkout.CartTest.totals(CartTest.java)"
    assert one == same_place_edited, "a line number moves with every edit above it"
    assert one != elsewhere


def test_frames_keep_the_file_name_not_the_machines_path() -> None:
    def jest(root: str, line: int) -> str:
        return (
            "Error: expect(received).toBe(expected)\n"
            f"    at Object.toBe ({root}/src/cart.test.js:{line}:15)\n"
            f"    at Promise.then.completed ({root}/node_modules/jest-circus/build/utils.js:298:28)\n"
            "    at new Promise (<anonymous>)"
        )

    ci = signature_of("Error", "expect(received).toBe(expected)", jest("/home/runner/work/app", 12))
    laptop = signature_of("Error", "expect(received).toBe(expected)", jest("/Users/dev/app", 14))
    assert ci is not None
    assert ci == laptop
    assert ci.location == "at Object.toBe (cart.test.js)"


def test_a_python_trace_is_located_in_the_code_not_in_its_libraries() -> None:
    trace = (
        "Traceback (most recent call last):\n"
        '  File "/repo/tests/test_users.py", line 30, in test_lists_users\n'
        '    response = client.get("/users")\n'
        '  File "/usr/lib/python3.12/site-packages/requests/adapters.py", line 501, in send\n'
        "    raise ConnectionError(e, request=request)\n"
    )
    found = signature_of("ConnectionError", None, trace)
    assert found is not None
    assert found.text == "ConnectionError at test_users.py in test_lists_users"


def test_a_trace_of_library_frames_only_falls_back_to_the_test() -> None:
    trace = "\tat org.junit.jupiter.api.AssertionUtils.fail(AssertionUtils.java:55)"
    found = signature_of("AssertionFailedError", None, trace, test="CartTest::totals")
    assert found is not None
    assert found.location == "in CartTest::totals"
    without_test = signature_of("AssertionFailedError", None, trace)
    assert without_test is not None
    assert (
        without_test.location == "at org.junit.jupiter.api.AssertionUtils.fail(AssertionUtils.java)"
    )


def test_the_location_never_falls_off_the_end() -> None:
    """A long message that names nothing must not push out the part that tells it apart."""
    message = "expected: <[" + ", ".join(str(n % 10) for n in range(400)) + "]> but was: <[]>"
    one = signature_of("AssertionError", message, None, test="tests/test_a.py::test_one")
    two = signature_of("AssertionError", message, None, test="tests/test_a.py::test_two")
    assert one is not None and two is not None
    assert len(one.text) <= MAX_SIGNATURE
    assert one.text.endswith("in tests/test_a.py::test_one")
    assert one.text != two.text


def test_nothing_to_group_by_is_no_group() -> None:
    assert signature_of(None, None, None) is None
    assert signature_of("", "   \n  ", "") is None
    assert signature_of(None, None, None, test="tests/a.py::t") is None
    assert signature("AssertionError", None, None) == "AssertionError"
    assert signature("AssertionError", None, None, test="tests/a.py::t") == (
        "AssertionError in tests/a.py::t"
    )


def test_fingerprints_are_stable_and_belong_to_one_project() -> None:
    workspace = uuid.uuid4()
    text = "TimeoutError: issuer did not respond within <n>ms"
    first = fingerprint_of(workspace=workspace, project="payments-api", signature=text)
    assert first == fingerprint_of(workspace=workspace, project="payments-api", signature=text)
    assert first != fingerprint_of(workspace=workspace, project="checkout-web", signature=text)
    assert len(first) == 16
    int(first, 16)


def test_titles_read_like_the_failure() -> None:
    assert title_of("AssertionError", "AssertionError: ledger is empty\nmore") == (
        "AssertionError: ledger is empty"
    )
    assert title_of(None, "boom") == "boom"
    assert title_of("TimeoutError", None) == "TimeoutError"
    assert title_of(None, None) == "(no message)"


def test_a_test_is_named_by_its_path_and_name() -> None:
    assert case_location("tests/test_cart.py", "test_totals") == "tests/test_cart.py::test_totals"
    assert case_location("", "test_totals") == "test_totals"
    assert case_location(None, None) is None


# ============================================================ helpers for the fold


def publish(context: Any, events: list[Any]) -> None:
    with context.uow_factory() as uow:
        uow.events.apply_events(events)
        uow.commit()


def run_events(
    context: Any,
    failures: list[tuple[str, FailureDetail]],
    *,
    project: str = PROJECT,
    start: datetime | None = None,
    passing: tuple[str, ...] = ("test_ok",),
) -> tuple[EventFactory, list[Any]]:
    run = EventFactory(context.workspace_id, project_key=project)
    if start is not None:
        run.start = start
    events = [run.queued(), run.started(), run.suite()]
    events += [run.test(name) for name in passing]
    events += [run.test(name, TestStatus.FAILED, failure=failure) for name, failure in failures]
    events.append(run.finished(finished_at=max(utcnow(), run.start + timedelta(minutes=1))))
    return run, events


def failing_run(context: Any, failures: list[tuple[str, FailureDetail]], **kwargs: Any) -> str:
    """One finished run in which each named test failed as given; its run id."""
    run, events = run_events(context, failures, **kwargs)
    publish(context, events)
    return str(run.run_id)


def groups(client: Any, **params: Any) -> list[dict[str, Any]]:
    response = client.get("/api/v1/failures", params=params)
    assert response.status_code == 200, response.text
    return list(response.json()["groups"])


def only_group(client: Any, **params: Any) -> dict[str, Any]:
    found = groups(client, **params)
    assert len(found) == 1, found
    return found[0]


def by_title(client: Any, **params: Any) -> dict[str, dict[str, Any]]:
    return {group["title"]: group for group in groups(client, **params)}


def hours_ago(hours: float) -> datetime:
    return utcnow() - timedelta(hours=hours)


# ============================================================ grouping, end to end


def test_one_failure_in_many_tests_and_runs_is_one_group(client: Any, context: Any) -> None:
    first = failing_run(
        context,
        [
            ("test_pay", timeout(3000)),
            ("test_refund", timeout(3412)),
            ("test_void", bad_status(502)),
        ],
        start=hours_ago(2),
    )
    failing_run(context, [("test_pay", timeout(2999))], start=hours_ago(1))

    found = by_title(client)
    assert set(found) == {
        "TimeoutError: issuer did not respond within 3000ms",
        "AssertionError: expected status 200 but got 502",
    }
    issuer = found["TimeoutError: issuer did not respond within 3000ms"]
    assert (issuer["occurrences"], issuer["tests"], issuer["runs"]) == (3, 2, 2)
    assert issuer["first_seen_run_id"] == first
    assert issuer["signature"] == "TimeoutError: issuer did not respond within <n>ms"
    assert issuer["location"] is None
    assert issuer["triage"]["status"] == "untriaged"
    assert issuer["regressed"] is False

    recent = [group["title"] for group in groups(client)]
    assert recent[0].startswith("TimeoutError"), "last seen an hour ago, the newest"
    frequent = [group["occurrences"] for group in groups(client, sort="occurrences")]
    assert frequent == sorted(frequent, reverse=True)


def test_failures_that_name_nothing_stay_apart_per_test(client: Any, context: Any) -> None:
    generic = FailureDetail(type="AssertionError", message="assert False")
    failing_run(context, [("test_a", generic), ("test_b", generic)])
    failing_run(context, [("test_a", generic)])

    found = {group["location"]: group for group in groups(client)}
    assert set(found) == {"in tests/test_core.py::test_a", "in tests/test_core.py::test_b"}
    assert found["in tests/test_core.py::test_a"]["occurrences"] == 2
    assert found["in tests/test_core.py::test_a"]["tests"] == 1


def test_replaying_events_changes_nothing(client: Any, context: Any) -> None:
    _, events = run_events(context, [("test_pay", timeout(3000)), ("test_void", bad_status(502))])
    publish(context, events)
    before = groups(client)
    publish(context, events)
    assert groups(client) == before
    with context.uow_factory(read_only=True) as uow:
        assert uow.session.execute(sa.text("SELECT count(*) FROM failure_groups")).scalar_one() == 2


def test_only_failures_are_grouped_and_a_retry_keeps_its_first_attempt(
    client: Any, context: Any
) -> None:
    run = EventFactory(context.workspace_id, project_key=PROJECT)
    publish(
        context,
        [
            run.queued(),
            run.started(),
            run.suite(),
            run.test("test_flaky", TestStatus.FAILED, failure=timeout(3000), attempt=1),
            run.test("test_flaky", TestStatus.PASSED, attempt=2),
            run.test("test_skipped", TestStatus.SKIPPED),
            run.test(
                "test_errored",
                TestStatus.ERROR,
                failure=FailureDetail(type="KeyError", message="'currency'"),
            ),
            run.finished(),
        ],
    )
    found = by_title(client)
    assert set(found) == {
        "TimeoutError: issuer did not respond within 3000ms",
        "KeyError: 'currency'",
    }
    assert found["TimeoutError: issuer did not respond within 3000ms"]["occurrences"] == 1

    detail = client.get(f"/api/v1/runs/{run.run_id}").json()
    flaky = next(test for test in detail["tests"] if test["name"] == "test_flaky")
    by_number = {attempt["attempt_number"]: attempt for attempt in flaky["attempts"]}
    assert (
        by_number[1]["failure_group"]
        == found["TimeoutError: issuer did not respond within 3000ms"]["fingerprint"]
    )
    assert by_number[2]["failure_group"] is None


def test_a_group_never_carries_a_secret_its_attempt_does_not(client: Any, context: Any) -> None:
    leaky = FailureDetail(
        type="AuthError", message="issuer rejected Bearer sk_live_51Hc8abcdefghijkl"
    )
    failing_run(context, [("test_pay", leaky)])
    group = only_group(client)
    assert "sk_live_51Hc8abcdefghijkl" not in group["title"]
    assert "sk_live_51Hc8abcdefghijkl" not in group["signature"]
    assert "***REDACTED***" in group["title"]


def test_an_older_run_imported_late_moves_first_seen_back(client: Any, context: Any) -> None:
    failing_run(context, [("test_pay", timeout(3000))], start=hours_ago(1))
    older = failing_run(context, [("test_pay", timeout(3100))], start=hours_ago(5))
    group = only_group(client)
    assert group["first_seen_run_id"] == older


def test_counts_come_from_the_runs_the_filters_select(client: Any, context: Any) -> None:
    failing_run(context, [("test_pay", timeout(3000))], start=hours_ago(30))
    failing_run(context, [("test_pay", timeout(3000))], start=hours_ago(1))
    failing_run(context, [("test_pay", timeout(3000))], project="checkout-web", start=hours_ago(1))

    assert len(groups(client)) == 2, "one group per project"
    payments = only_group(client, project=PROJECT)
    assert payments["occurrences"] == 2
    today = only_group(client, project=PROJECT, since=hours_ago(24).isoformat())
    assert today["occurrences"] == 1
    assert today["first_seen_at"] < today["last_seen_at"], "first seen is ever, not in the window"
    assert groups(client, project=PROJECT, until=hours_ago(48).isoformat()) == []


# ================================================================== triage


def test_triage_is_recorded_listed_and_searchable(client: Any, context: Any) -> None:
    failing_run(context, [("test_pay", timeout(3000)), ("test_void", bad_status(502))])
    fingerprint = by_title(client)["TimeoutError: issuer did not respond within 3000ms"][
        "fingerprint"
    ]

    response = client.patch(
        f"/api/v1/failures/{fingerprint}",
        json={
            "status": "investigating",
            "owner": "payments-team",
            "issue_url": "https://tracker.example/browse/PAY-77",
            "note": "Issuer sandbox times out under load.",
        },
    )
    assert response.status_code == 200, response.text
    triage = response.json()["triage"]
    assert triage["status"] == "investigating"
    assert triage["owner"] == "payments-team"
    assert triage["triaged_at"] is not None

    detail = client.get(f"/api/v1/failures/{fingerprint}").json()
    assert detail["group"]["triage"]["note"] == "Issuer sandbox times out under load."
    assert detail["latest"]["message"] == "issuer did not respond within 3000ms"
    assert [test["name"] for test in detail["tests"]] == ["test_pay"]
    assert len(detail["occurrences"]) == 1

    assert only_group(client, triage="investigating")["fingerprint"] == fingerprint
    assert fingerprint not in {group["fingerprint"] for group in groups(client, triage="untriaged")}
    assert len(groups(client, triage="investigating,untriaged")) == 2
    assert only_group(client, q="PAY-77")["fingerprint"] == fingerprint
    assert only_group(client, q="payments-TEAM")["fingerprint"] == fingerprint
    assert only_group(client, q="502")["title"] == "AssertionError: expected status 200 but got 502"


def test_only_the_fields_sent_change(client: Any, context: Any) -> None:
    failing_run(context, [("test_pay", timeout(3000))])
    fingerprint = only_group(client)["fingerprint"]
    url = f"/api/v1/failures/{fingerprint}"
    client.patch(url, json={"status": "known", "note": "PAY-12", "owner": "payments"})

    after = client.patch(url, json={"owner": "ledger"}).json()["triage"]
    assert (after["status"], after["owner"], after["note"]) == ("known", "ledger", "PAY-12")
    cleared = client.patch(url, json={"note": None, "owner": ""}).json()["triage"]
    assert (cleared["status"], cleared["owner"], cleared["note"]) == ("known", None, None)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"issue_url": "javascript:alert(1)"},
        {"issue_url": "ftp://tracker.example/PAY-1"},
        {"status": "wontfix"},
        {"status": None},
        {"priority": "high"},
        {"owner": "x" * 121},
    ],
)
def test_a_bad_verdict_is_refused(client: Any, context: Any, body: dict[str, Any]) -> None:
    failing_run(context, [("test_pay", timeout(3000))])
    fingerprint = only_group(client)["fingerprint"]
    assert client.patch(f"/api/v1/failures/{fingerprint}", json=body).status_code == 422
    assert only_group(client)["triage"]["status"] == "untriaged"


def test_an_unknown_group_or_filter_says_so(client: Any, context: Any) -> None:
    failing_run(context, [("test_pay", timeout(3000))])
    assert client.get("/api/v1/failures/0123456789abcdef").status_code == 404
    unknown = client.patch("/api/v1/failures/0123456789abcdef", json={"status": "known"})
    assert unknown.status_code == 404
    assert client.get("/api/v1/failures", params={"triage": "bogus"}).status_code == 422


def fixed_at(context: Any, fingerprint: str, moment: datetime) -> None:
    """Pretend the fix was recorded at ``moment``, so a run can start after it
    without starting in the future."""
    from test_base.storage.models import FailureGroupRow

    with context.uow_factory() as uow:
        uow.session.get(FailureGroupRow, fingerprint).resolved_at = moment
        uow.commit()


def test_a_fixed_failure_that_fails_again_is_a_regression(client: Any, context: Any) -> None:
    before = failing_run(context, [("test_pay", timeout(3000))], start=hours_ago(3))
    fingerprint = only_group(client)["fingerprint"]
    url = f"/api/v1/failures/{fingerprint}"

    fixed = client.patch(url, json={"status": "fixed"}).json()
    assert fixed["regressed"] is False
    assert fixed["triage"]["resolved_at"] is not None
    assert groups(client, triage="regressed") == []

    fixed_at(context, fingerprint, hours_ago(2))
    resolved_at = client.get(url).json()["group"]["triage"]["resolved_at"]
    assert client.get(url).json()["group"]["regressed"] is False, "the old run predates the fix"
    again = failing_run(context, [("test_pay", timeout(3200))], start=hours_ago(1))
    group = only_group(client)
    assert group["regressed"] is True
    assert group["triage"]["status"] == "fixed", "a regression is a fact, not a stored status"
    assert only_group(client, triage="regressed")["fingerprint"] == fingerprint
    assert only_group(client, triage="fixed")["fingerprint"] == fingerprint
    assert client.get(url).json()["group"]["regressed"] is True

    run_groups = client.get(f"/api/v1/runs/{again}").json()["failure_groups"]
    assert [(entry["fingerprint"], entry["regressed"]) for entry in run_groups] == [
        (fingerprint, True)
    ]
    assert client.get(f"/api/v1/runs/{before}").json()["failure_groups"][0]["regressed"] is False

    # Editing the ticket on a regressed group must not hide the regression.
    noted = client.patch(url, json={"note": "came back after the deploy"}).json()
    assert noted["regressed"] is True
    assert noted["triage"]["resolved_at"] == resolved_at
    # Marking it fixed again starts the clock again.
    refixed = client.patch(url, json={"status": "fixed"}).json()
    assert refixed["regressed"] is False
    assert refixed["triage"]["resolved_at"] > resolved_at


def test_marking_a_fixed_group_fixed_again_keeps_its_clock(client: Any, context: Any) -> None:
    failing_run(context, [("test_pay", timeout(3000))])
    url = f"/api/v1/failures/{only_group(client)['fingerprint']}"
    first = client.patch(url, json={"status": "fixed"}).json()["triage"]["resolved_at"]
    assert client.patch(url, json={"status": "fixed"}).json()["triage"]["resolved_at"] == first
    reopened = client.patch(url, json={"status": "investigating"}).json()["triage"]
    assert reopened["resolved_at"] is None


def test_triage_never_changes_a_result(client: Any, context: Any) -> None:
    run_id = failing_run(context, [("test_pay", timeout(3000))])
    before_run = client.get(f"/api/v1/runs/{run_id}").json()["run"]
    before_overview = client.get("/api/v1/overview").json()

    fingerprint = only_group(client)["fingerprint"]
    client.patch(f"/api/v1/failures/{fingerprint}", json={"status": "ignored"})

    after_run = client.get(f"/api/v1/runs/{run_id}").json()["run"]
    assert after_run["status"] == before_run["status"] == "failed"
    assert after_run["counts"] == before_run["counts"]
    after_overview = client.get("/api/v1/overview").json()
    assert after_overview["counts"] == before_overview["counts"]


def test_the_run_page_says_which_failures_are_new(client: Any, context: Any) -> None:
    first = failing_run(context, [("test_pay", timeout(3000)), ("test_refund", timeout(3000))])
    second = failing_run(
        context,
        [
            ("test_pay", timeout(3000)),
            ("test_refund", timeout(3000)),
            ("test_void", bad_status(502)),
        ],
    )
    assert [
        entry["new"] for entry in client.get(f"/api/v1/runs/{first}").json()["failure_groups"]
    ] == [True]
    entries = client.get(f"/api/v1/runs/{second}").json()["failure_groups"]
    assert [(entry["title"], entry["new"], len(entry["test_ids"])) for entry in entries] == [
        ("TimeoutError: issuer did not respond within 3000ms", False, 2),
        ("AssertionError: expected status 200 but got 502", True, 1),
    ], "widest first"


def test_triage_outlives_the_runs_it_was_made_on(client: Any, context: Any) -> None:
    from test_base.service.retention import RetentionPolicy, RetentionService
    from test_base.storage.models import RunRow

    old = failing_run(context, [("test_pay", timeout(3000))])
    fingerprint = only_group(client)["fingerprint"]
    client.patch(
        f"/api/v1/failures/{fingerprint}",
        json={"status": "known", "issue_url": "https://tracker.example/browse/PAY-9"},
    )
    moment = utcnow() - timedelta(days=90)
    with context.uow_factory() as uow:
        row = uow.session.get(RunRow, uuid.UUID(old))
        row.started_at = row.finished_at = row.created_at = moment
        uow.commit()
    result = RetentionService(context).prune(
        RetentionPolicy(cutoff=utcnow() - timedelta(days=30), keep_min=0, grace_seconds=0.0)
    )
    assert result.runs == 1

    kept = client.get(f"/api/v1/failures/{fingerprint}").json()["group"]
    assert kept["triage"]["status"] == "known"
    assert kept["occurrences"] == 0

    new = failing_run(context, [("test_pay", timeout(3300))])
    entry = client.get(f"/api/v1/runs/{new}").json()["failure_groups"][0]
    assert entry["fingerprint"] == fingerprint
    assert entry["triage"]["issue_url"] == "https://tracker.example/browse/PAY-9"
    assert entry["new"] is False, "it was first seen in a run that is gone, not in this one"


# ================================================================ triage auth


@pytest.fixture
def guarded(tmp_path: Path) -> Iterator[Any]:
    """A server with an API token, built per test with or without open triage."""
    from fastapi.testclient import TestClient

    from test_base.service.runtime import create_context

    token = generate_token()
    opened: list[Any] = []

    def build(*, open_triage: bool) -> tuple[Any, Any, str]:
        settings = Settings(
            data_dir=tmp_path / f"guarded-{len(opened)}",
            api_token_hashes=[hash_token(token)],
            open_triage=open_triage,
            store_raw_reports=False,
        )
        context = create_context(settings, configure_logs=False)
        client = TestClient(create_app(settings, context=context))
        client.__enter__()
        opened.append((client, context))
        return client, context, token

    yield build
    for client, context in opened:
        client.__exit__(None, None, None)
        context.close()


def test_triage_needs_a_token_where_writes_do(guarded: Any) -> None:
    client, context, token = guarded(open_triage=False)
    failing_run(context, [("test_pay", timeout(3000))])
    listed = client.get("/api/v1/failures")
    assert listed.status_code == 200, "reading stays as open as every other read"
    url = f"/api/v1/failures/{listed.json()['groups'][0]['fingerprint']}"

    assert client.patch(url, json={"status": "known"}).status_code == 401
    signed = client.patch(
        url, json={"status": "known"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert signed.status_code == 200
    assert (
        client.patch(url, json={"status": "fixed"}, headers={"X-API-Key": token}).status_code == 200
    )


def test_an_operator_can_open_triage_to_every_reader(guarded: Any) -> None:
    client, context, _ = guarded(open_triage=True)
    run_id = failing_run(context, [("test_pay", timeout(3000))])
    url = f"/api/v1/failures/{client.get('/api/v1/failures').json()['groups'][0]['fingerprint']}"
    assert client.patch(url, json={"status": "known"}).status_code == 200
    # Opening triage opens triage — not the other writes.
    assert client.post(f"/api/v1/runs/{run_id}/finish", json={}).status_code == 401


# ================================================================ the migration


def test_the_upgrade_groups_the_failures_already_recorded(
    tmp_path: Path, database_url: str | None
) -> None:
    """Downgrade a populated database past 0005 and upgrade it again: the backfill
    must reach the very fingerprints the fold computed, or the next failure after
    an upgrade would open a second group beside its own history. On PostgreSQL too,
    where the backfill reads through a server-side cursor: the option that asks for
    one once leaked onto the migration's connection, and every statement after it
    — the backfill's own writes, alembic's version stamp — failed."""
    from alembic import command

    from test_base.service.runtime import create_context
    from test_base.storage import create_database
    from test_base.storage.models import AttemptRow, FailureGroupRow

    settings = Settings(
        data_dir=tmp_path / "data", database_url=database_url, store_raw_reports=False
    )
    context = create_context(settings, configure_logs=False)
    generic = FailureDetail(type="AssertionError", message="assert False")
    junit = FailureDetail(
        type="org.opentest4j.AssertionFailedError",
        message="expected: <true> but was: <false>",
        stack_trace=JUNIT_TRACE.format(test="CartTest.totals", line=42),
    )
    try:
        failing_run(
            context,
            [("test_pay", timeout(3000)), ("test_a", generic), ("test_totals", junit)],
            start=hours_ago(3),
        )
        failing_run(context, [("test_pay", timeout(3100)), ("test_b", generic)], start=hours_ago(1))

        def snapshot() -> tuple[dict[Any, Any], dict[Any, Any]]:
            with context.uow_factory(read_only=True) as uow:
                attempts = {
                    (row.run_id, row.test_id, row.attempt_number): row.failure_group
                    for row in uow.session.execute(sa.select(AttemptRow)).scalars()
                }
                found = {
                    row.fingerprint: (
                        row.title,
                        row.signature,
                        row.location,
                        row.first_seen_at,
                        row.first_seen_run_id,
                        row.status,
                    )
                    for row in uow.session.execute(sa.select(FailureGroupRow)).scalars()
                }
            return attempts, found

        attempts_before, groups_before = snapshot()
        assert len(groups_before) == 4
        assert sum(1 for fingerprint in attempts_before.values() if fingerprint) == 5
    finally:
        context.close()

    database = create_database(settings)
    config = database.alembic_config()
    command.downgrade(config, "0004_run_shards")
    with database.engine.connect() as connection:
        assert "failure_groups" not in sa.inspect(connection).get_table_names()
    command.upgrade(config, "head")
    database.engine.dispose()

    context = create_context(settings, configure_logs=False)
    try:
        attempts_after, groups_after = snapshot()
    finally:
        context.close()
    assert attempts_after == attempts_before
    assert groups_after == groups_before


# ================================================================ the dashboard store

NODE = shutil.which("node")
STORE_SCRIPTS = [
    web_root() / "assets/js/00-util.js",
    web_root() / "assets/js/05-windows.js",
    web_root() / "assets/js/10-provider.js",
    web_root() / "assets/js/30-store.js",
]
STORE_HARNESS = r"""
global.window = global;
global.document = {
  documentElement: { setAttribute: function () {}, getAttribute: function () { return 'light'; } }
};
window.localStorage = { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} };
window.location = { hash: '' };
const fs = require('fs');
const vm = require('vm');
for (const file of JSON.parse(process.argv[2])) {
  vm.runInThisContext(fs.readFileSync(file, 'utf8'), { filename: file });
}
const calls = [];
const provider = {
  status: 'live',
  subscribe: function () { return function () {}; },
  listFailures: function (filters, options) {
    calls.push(['list', filters, options]);
    return Promise.resolve({ groups: [{ fingerprint: 'abc', occurrences: 2 }], total: 51 });
  },
  getFailure: function (fingerprint, filters) {
    calls.push(['get', fingerprint, filters]);
    return Promise.resolve({ group: { fingerprint: fingerprint, triage: { status: 'known' } } });
  },
  triageFailure: function (fingerprint, changes) {
    calls.push(['triage', fingerprint, changes]);
    return Promise.resolve({ fingerprint: fingerprint });
  }
};
const store = window.TestBase.store.create(provider);
const steps = JSON.parse(process.argv[3]);
(async function () {
  for (const step of steps) {
    if (step.hash) { store.applyRoute(step.hash); }
    if (step.triage) { await store.triageFailure(step.triage, { status: 'fixed' }); }
    await new Promise(function (resolve) { setTimeout(resolve, 50); });
  }
  process.stdout.write(JSON.stringify({
    calls: calls,
    route: store.state.route.name,
    failures: store.state.failures,
    failure: store.state.failure
  }));
})();
"""


def store_run(tmp_path: Path, steps: list[dict[str, Any]]) -> Any:
    harness = tmp_path / "failures-harness.js"
    harness.write_text(STORE_HARNESS, encoding="utf-8")
    result = subprocess.run(
        [str(NODE), str(harness), json.dumps([str(p) for p in STORE_SCRIPTS]), json.dumps(steps)],
        capture_output=True,
        encoding="utf-8",  # Node's, not the locale's: see test_dashboard_windows.run_js
        env={**os.environ, "TZ": "UTC"},
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_store_asks_for_the_page_the_url_describes(tmp_path: Path) -> None:
    hash_ = (
        "#/failures?window=24h&project=payments-api&triage=regressed&search=PAY"
        "&sort=occurrences&page=2"
    )
    result = store_run(tmp_path, [{"hash": hash_}])
    assert result["route"] == "failures"
    (kind, filters, options) = result["calls"][0]
    assert kind == "list"
    assert filters["project"] == "payments-api"
    since = datetime.fromisoformat(filters["since"].replace("Z", "+00:00"))
    assert abs((utcnow() - since) - timedelta(hours=24)) < timedelta(minutes=5)
    assert "until" not in filters, "a window that ends now has no upper bound"
    assert options == {
        "triage": "regressed",
        "q": "PAY",
        "sort": "occurrences",
        "limit": 50,
        "offset": 50,
    }
    assert result["failures"]["total"] == 51
    assert result["failures"]["page"] == 2


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_store_reads_a_group_back_after_triage(tmp_path: Path) -> None:
    result = store_run(tmp_path, [{"hash": "#/failures/abc?window=7d"}, {"triage": "abc"}])
    kinds = [call[0] for call in result["calls"]]
    assert kinds == ["get", "triage", "get"], "a verdict is read back, not patched in place"
    assert result["calls"][1][2] == {"status": "fixed"}
    assert result["route"] == "failure"
    assert result["failure"]["group"]["fingerprint"] == "abc"
