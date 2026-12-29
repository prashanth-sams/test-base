"""``test-base gate``, run the way a pipeline runs it: against a real server.

The exit code is the product here — a CI step is the gate whatever else it
prints — so most of these assert on it: 0 passed, 1 failed, 75 still running,
7 decided but not posted, and the taxonomy's codes when no verdict was reached.

Every CI variable of the machine running the suite is removed first. This file
runs inside GitHub Actions too, where ``GITHUB_REPOSITORY``, ``GITHUB_TOKEN`` and
``GITHUB_STEP_SUMMARY`` are all real, and a test that inherited them would post
to this repository's pull requests or write into its job summary.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import test_base.checks as checks
from test_base.cli import app as cli_app
from test_base.cli.commands import gate as gate_module
from test_base.cli.options import remote_errors
from test_base.domain.models import FailureDetail, RunContext, utcnow
from test_base.domain.status import TestStatus
from test_base.errors import (
    AuthenticationError,
    NotFoundError,
    StorageBusyError,
    TestBaseError,
    UnavailableError,
    UnknownFormatError,
    ValidationError,
    error_for,
)
from test_base.sdk import TestBaseClientError
from tests.conftest import EventFactory

PROJECT = "payments-api"
SHA = "0123456789abcdef0123456789abcdef01234567"


# ------------------------------------------------------------------ plumbing


@pytest.fixture
def runner() -> CliRunner:
    from test_base.cli import _register

    _register()
    return CliRunner()


@pytest.fixture
def env() -> dict[str, str | None]:
    """The machine's CI variables removed — ``None`` unsets a variable for the run."""
    prefixes = ("GITHUB_", "GITLAB_", "CI_", "TEST_BASE_")
    scrubbed: dict[str, str | None] = {
        key: None for key in os.environ if key.startswith(prefixes) or key == "CI"
    }
    return scrubbed


def invoke(runner: CliRunner, env: dict[str, str | None], *args: str) -> Any:
    return runner.invoke(cli_app, ["gate", *args], env=env)


def exit_code(result: Any) -> int:
    """What the console script would exit with: ``main()`` maps Test Base's errors."""
    if isinstance(result.exception, TestBaseError):
        return result.exception.exit_code
    return int(result.exit_code)


def said(result: Any) -> str:
    parts = [result.output or ""]
    if isinstance(result.exception, TestBaseError):
        parts.append(result.exception.message)
    return "\n".join(parts)


def publish(
    context: Any, outcomes: dict[str, TestStatus], *, finished: bool = True
) -> EventFactory:
    run = EventFactory(context.workspace_id, project_key=PROJECT)
    events = [
        run.queued(context=RunContext(environment="ci", branch="main", commit_sha=SHA)),
        run.started(),
        run.suite(),
    ]
    for name, status in outcomes.items():
        failure = (
            FailureDetail(type="AssertionError", message="boom")
            if status.value == "failed"
            else None
        )
        events.append(run.test(name, status, failure=failure))
    if finished:
        events.append(run.finished(finished_at=utcnow()))
    with context.uow_factory() as uow:
        uow.events.apply_events(events)
        uow.commit()
    return run


def finish(context: Any, run: EventFactory) -> None:
    with context.uow_factory() as uow:
        uow.events.apply_events([run.finished(finished_at=utcnow() + timedelta(seconds=1))])
        uow.commit()


class FakeTime:
    """A clock that moves only when the command sleeps, and a hook for each sleep."""

    def __init__(self, on_sleep: Any = None) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []
        self.on_sleep = on_sleep

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep()


# --------------------------------------------------------- exit codes, pure


def test_every_server_error_has_the_exit_code_it_has_locally() -> None:
    assert isinstance(error_for("unauthorized", 401, "no"), AuthenticationError)
    assert isinstance(error_for("not_found", 404, "no"), NotFoundError)
    assert isinstance(error_for("storage_busy", 503, "busy"), StorageBusyError)
    assert isinstance(error_for("unknown_format", 415, "x"), UnknownFormatError)
    assert isinstance(error_for(None, 422, "x"), ValidationError)
    assert isinstance(error_for(None, 502, "proxy"), UnavailableError)
    assert isinstance(error_for(None, None, "unreachable"), UnavailableError)
    assert isinstance(error_for("test_base_error", 500, "?"), UnavailableError)
    error = error_for("validation_error", 422, "bad", {"field": "x"})
    assert (error.message, error.detail, error.exit_code) == ("bad", {"field": "x"}, 2)


def test_a_failed_request_never_exits_one() -> None:
    """1 is "the gate failed"; nothing that stopped a verdict may say it."""
    for code, status in [(None, None), (None, 500), ("test_base_error", 500), (None, 400)]:
        assert error_for(code, status, "x").exit_code != 1


def test_remote_errors_turns_the_client_error_into_the_taxonomy() -> None:
    with pytest.raises(AuthenticationError), remote_errors():
        raise TestBaseClientError("token", status_code=401, code="unauthorized")


def test_a_server_without_gates_says_so() -> None:
    with pytest.raises(NotFoundError, match="older Test Base"), gate_module._no_gates_here():
        raise TestBaseClientError("404 Not Found", status_code=404, code=None)
    with pytest.raises(TestBaseClientError), gate_module._no_gates_here():
        raise TestBaseClientError("run x does not exist", status_code=404, code="not_found")


@pytest.mark.parametrize(
    ("text", "seconds"), [("0", 0), ("90", 90), ("90s", 90), ("10m", 600), ("1.5h", 5400)]
)
def test_waits_are_written_like_people_write_them(text: str, seconds: float) -> None:
    assert gate_module.parse_wait(text) == seconds


# ----------------------------------------------------- usage, before anything


@pytest.mark.parametrize(
    "args",
    [
        ["check", "--run-id", str(uuid.uuid4()), "--github", "--gitlab"],
        ["check", "--run-id", str(uuid.uuid4()), "--comment"],
        ["check"],
        ["check", "--run-key", "pipeline-1"],
        ["check", "--run-key", " ", "--project", PROJECT],
        ["check", "--run-id", str(uuid.uuid4()), "--run-key", "k", "--project", "p"],
        ["check", "--run-id", str(uuid.uuid4()), "--wait", "soon"],
        ["check", "--run-id", str(uuid.uuid4()), "--wait", "7h"],
        ["set", "--project", PROJECT],
        ["set", "--project", PROJECT, "--baseline-branch", "main"],
    ],
)
def test_a_command_that_cannot_mean_anything_is_a_usage_error(
    runner: CliRunner, env: dict[str, str | None], args: list[str]
) -> None:
    assert exit_code(invoke(runner, env, *args)) == 2


def test_a_missing_github_token_fails_before_the_server_is_asked(
    runner: CliRunner, env: dict[str, str | None]
) -> None:
    """Port 9 is discard: if the command got as far as the server, this would be a 75."""
    env.update({"GITHUB_REPOSITORY": "acme/app", "GITHUB_SHA": SHA})
    result = invoke(
        runner,
        env,
        "check",
        "--run-id",
        str(uuid.uuid4()),
        "--github",
        "--url",
        "http://127.0.0.1:9",
    )
    assert exit_code(result) == 78
    assert "GITHUB_TOKEN" in said(result)


# --------------------------------------------------------- against a server

slow = pytest.mark.slow


@slow
def test_a_passing_run_exits_zero(runner: CliRunner, env: Any, live_server: Any) -> None:
    run = publish(live_server.context, {"adds": TestStatus.PASSED, "removes": TestStatus.PASSED})
    result = invoke(runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url)
    assert exit_code(result) == 0, said(result)
    assert "quality gate PASSED" in result.stdout
    assert f"{live_server.url}/#/runs/{run.run_id}" in result.stdout


@slow
def test_a_failing_run_exits_one_and_names_the_tests(
    runner: CliRunner, env: Any, live_server: Any
) -> None:
    run = publish(live_server.context, {"adds": TestStatus.PASSED, "totals": TestStatus.FAILED})
    result = invoke(runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url)
    assert exit_code(result) == 1
    assert "quality gate FAILED" in result.stdout
    assert "totals" in result.stdout


@slow
def test_json_is_the_servers_answer_and_nothing_else(
    runner: CliRunner, env: Any, live_server: Any
) -> None:
    run = publish(live_server.context, {"totals": TestStatus.FAILED})
    result = invoke(
        runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url, "--json"
    )
    body = json.loads(result.stdout)
    assert body["verdict"] == "failed"
    assert body["run_id"] == str(run.run_id)


@slow
def test_a_run_key_finds_the_run_its_shards_published(
    runner: CliRunner, env: Any, live_server: Any, tmp_path: Path
) -> None:
    report = tmp_path / "results.xml"
    report.write_text(
        '<testsuite name="s" tests="1"><testcase classname="c" name="t"/></testsuite>',
        encoding="utf-8",
    )
    published = runner.invoke(
        cli_app,
        [
            "publish",
            str(report),
            "--project",
            PROJECT,
            "--run-key",
            "pipeline-9",
            "--url",
            live_server.url,
        ],
        env=env,
    )
    assert published.exit_code == 0, published.output
    result = invoke(
        runner,
        env,
        "check",
        "--project",
        PROJECT,
        "--run-key",
        "pipeline-9",
        "--url",
        live_server.url,
    )
    assert exit_code(result) == 0, said(result)


@slow
def test_an_unknown_run_exits_three(runner: CliRunner, env: Any, live_server: Any) -> None:
    result = invoke(runner, env, "check", "--run-id", str(uuid.uuid4()), "--url", live_server.url)
    assert exit_code(result) == 3


@slow
def test_a_run_still_going_exits_75_and_says_how_to_wait(
    runner: CliRunner, env: Any, live_server: Any
) -> None:
    run = publish(live_server.context, {"adds": TestStatus.PASSED}, finished=False)
    result = invoke(runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url)
    assert exit_code(result) == 75
    assert "--wait" in result.output


@slow
def test_waiting_ends_when_the_run_finishes(
    runner: CliRunner, env: Any, live_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = publish(live_server.context, {"adds": TestStatus.PASSED}, finished=False)
    fake = FakeTime(on_sleep=lambda: finish(live_server.context, run))
    monkeypatch.setattr(gate_module, "_sleep", fake.sleep)
    monkeypatch.setattr(gate_module, "_clock", fake.clock)
    result = invoke(
        runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url, "--wait", "10m"
    )
    assert exit_code(result) == 0, said(result)
    assert fake.sleeps == [2.0]


@slow
def test_waiting_gives_up_at_the_deadline(
    runner: CliRunner, env: Any, live_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = publish(live_server.context, {"adds": TestStatus.PASSED}, finished=False)
    fake = FakeTime()
    monkeypatch.setattr(gate_module, "_sleep", fake.sleep)
    monkeypatch.setattr(gate_module, "_clock", fake.clock)
    result = invoke(
        runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url, "--wait", "60s"
    )
    assert exit_code(result) == 75
    assert sum(fake.sleeps) == pytest.approx(60.0)
    assert max(fake.sleeps) <= 15.0, "it asks less and less often, but at least every 15s"


@slow
def test_github_gets_the_status_and_the_job_summary(
    runner: CliRunner,
    env: Any,
    live_server: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    posted: list[dict[str, Any]] = []

    def github(request: httpx.Request) -> httpx.Response:
        posted.append({"path": request.url.path, "body": json.loads(request.content)})
        return httpx.Response(201, json={})

    monkeypatch.setattr(checks, "_transport", httpx.MockTransport(github))
    summary = tmp_path / "summary.md"
    env.update(
        {
            "GITHUB_REPOSITORY": "acme/app",
            "GITHUB_SHA": SHA,
            "GITHUB_TOKEN": "ghs_test",
            "GITHUB_STEP_SUMMARY": str(summary),
        }
    )
    run = publish(live_server.context, {"totals": TestStatus.FAILED})
    result = invoke(
        runner,
        env,
        "check",
        "--run-id",
        str(run.run_id),
        "--url",
        live_server.url,
        "--github",
        "--dashboard-url",
        "https://test-base.example.com",
    )
    assert exit_code(result) == 1, said(result)
    assert [entry["path"] for entry in posted] == [f"/repos/acme/app/statuses/{SHA}"]
    assert posted[0]["body"]["state"] == "failure"
    assert posted[0]["body"]["context"] == "test-base/payments-api/unit"
    assert posted[0]["body"]["target_url"] == f"https://test-base.example.com/#/runs/{run.run_id}"
    assert "Quality gate failed" in summary.read_text(encoding="utf-8")


@slow
def test_a_passing_gate_that_could_not_be_posted_exits_seven(
    runner: CliRunner, env: Any, live_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = httpx.MockTransport(lambda request: httpx.Response(403, json={"message": "no"}))
    monkeypatch.setattr(checks, "_transport", refused)
    env.update({"GITHUB_REPOSITORY": "acme/app", "GITHUB_SHA": SHA, "GITHUB_TOKEN": "ghs_test"})
    run = publish(live_server.context, {"adds": TestStatus.PASSED})
    result = invoke(
        runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url, "--github"
    )
    assert exit_code(result) == 7
    assert "statuses: write" in result.output
    assert "quality gate PASSED" in result.stdout, "the verdict is still printed"


@slow
def test_links_to_a_loopback_dashboard_are_called_out(
    runner: CliRunner, env: Any, live_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = httpx.MockTransport(lambda request: httpx.Response(201, json={}))
    monkeypatch.setattr(checks, "_transport", accepted)
    env.update({"GITHUB_REPOSITORY": "acme/app", "GITHUB_SHA": SHA, "GITHUB_TOKEN": "ghs_test"})
    run = publish(live_server.context, {"adds": TestStatus.PASSED})
    result = invoke(
        runner, env, "check", "--run-id", str(run.run_id), "--url", live_server.url, "--github"
    )
    assert exit_code(result) == 0
    assert "--dashboard-url" in result.output


@slow
def test_setting_showing_and_clearing_a_gate(runner: CliRunner, env: Any, live_server: Any) -> None:
    url = ["--url", live_server.url]
    set_result = invoke(
        runner,
        env,
        "set",
        "--project",
        PROJECT,
        "--min-pass-rate",
        "95",
        "--max-newly-failing",
        "0",
        "--baseline-branch",
        "main",
        *url,
    )
    assert exit_code(set_result) == 0, said(set_result)
    assert (
        "test-base gate set --project payments-api --min-pass-rate 95 --max-newly-failing 0 "
        "--baseline-branch main" in set_result.stdout
    )

    shown = json.loads(invoke(runner, env, "show", "--project", PROJECT, *url, "--json").stdout)
    assert shown["configured"] is True
    assert shown["rules"]["min_pass_rate"] == 95

    listed = invoke(runner, env, "list", *url)
    assert PROJECT in listed.stdout

    cleared = json.loads(invoke(runner, env, "clear", "--project", PROJECT, *url, "--json").stdout)
    assert cleared["configured"] is False


@slow
def test_publish_to_an_unreachable_server_exits_75_without_a_traceback(
    runner: CliRunner, env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import test_base.sdk.client as client_module

    monkeypatch.setattr(client_module.time, "sleep", lambda seconds: None)
    report = tmp_path / "results.xml"
    report.write_text('<testsuite name="s"><testcase name="t"/></testsuite>', encoding="utf-8")
    result = runner.invoke(
        cli_app,
        ["publish", str(report), "--project", PROJECT, "--url", "http://127.0.0.1:9"],
        env=env,
    )
    assert isinstance(result.exception, UnavailableError)
    assert exit_code(result) == 75
