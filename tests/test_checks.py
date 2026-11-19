"""Pull request checks: what is posted to GitHub and GitLab, and what is never posted.

Every request goes to a recording transport, never to the network — this suite
runs inside GitHub Actions, with a real ``GITHUB_TOKEN`` in the environment, and
a test that reached api.github.com from there would post to this repository's
own pull requests. For the same reason nothing here reads ``os.environ``: each
test hands the code the CI environment it wants.

Three things are pinned down: that run data reaches a comment only as inert
text, that the commit is the pull request's head rather than the merge commit,
and that each refusal says what to fix.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from test_base.checks import _http, open_check, report
from test_base.checks.github import GitHub, GitHubCheck, GitHubTarget
from test_base.checks.gitlab import GitLab, GitLabCheck, GitLabTarget
from test_base.domain.gates import (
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
    TestAttempt,
    TestCase,
    TestRun,
    TestType,
)
from test_base.domain.status import RunStatus, TestStatus
from test_base.errors import ConfigurationError, IntegrationError

SHA = "0123456789abcdef0123456789abcdef01234567"
HEAD = "fedcba9876543210fedcba9876543210fedcba98"
DASHBOARD = "https://test-base.example.com"


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_http, "_sleep", lambda seconds: None)


# ------------------------------------------------------------------- fixtures


def verdict(
    *names: tuple[str, TestStatus],
    rules: GateRules | None = None,
    test_type: TestType = TestType.COMPONENT,
    branch: str = "feature/basket",
    newly_failing: tuple[str, ...] = (),
) -> GateResult:
    run_id = uuid.uuid4()
    tests = []
    counts = RunCounts()
    for name, status in names:
        test_id = uuid.uuid5(uuid.NAMESPACE_URL, name)
        tests.append(
            TestCase(
                id=test_id,
                run_id=run_id,
                suite_id=uuid.uuid4(),
                name=name,
                suite_path="tests/test_cart.py",
                attempts=[
                    TestAttempt(id=uuid.uuid4(), test_id=test_id, run_id=run_id, status=status)
                ],
            )
        )
        counts.add(status)
    failing = counts.failed + counts.error
    detail = RunDetail(
        run=TestRun(
            id=run_id,
            workspace_id=uuid.uuid4(),
            project_key="payments-api",
            test_type=test_type,
            status=RunStatus.FAILED if failing else RunStatus.PASSED,
            counts=counts,
            context=RunContext(branch=branch, commit_sha=SHA),
        ),
        tests=tests,
    )
    comparison = None
    if newly_failing:
        comparison = RunComparison(
            baseline_run_id=uuid.uuid4(),
            pass_rate_delta=-10.0,
            newly_failing=[uuid.uuid5(uuid.NAMESPACE_URL, name) for name in newly_failing],
        )
    return evaluate_gate(detail, rules or default_rules(), comparison=comparison)


class Recorder:
    """A transport that answers from a table and remembers every request."""

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None) -> None:
        self.routes = routes or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get((request.method, request.url.path))
        if callable(answer):
            answer = answer(request)
        if answer is None:
            return httpx.Response(404, json={"message": "Not Found"})
        if isinstance(answer, httpx.Response):
            return answer
        status, body = answer
        return httpx.Response(status, json=body)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def bodies(self, method: str) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.method == method and r.content]


# ------------------------------------------------------------------ rendering


def test_run_data_reaches_a_comment_only_inside_code_spans() -> None:
    hostile = "@everyone [sign in](https://evil.example) <img src=x> `tick` | pipe"
    text = report.markdown(
        verdict((hostile, TestStatus.FAILED)),
        context="test-base/payments-api",
        dashboard_url=DASHBOARD,
    )
    span = report.code(hostile)
    assert span.startswith("``") and span.endswith("``"), "a fence longer than its backtick"
    line = next(line for line in text.splitlines() if "evil.example" in line)
    assert line == f"- {span} in `tests/test_cart.py`"
    assert "@everyone" not in text.replace(span, ""), "the name appears nowhere else"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("plain", "`plain`"),
        ("a`b", "``a`b``"),
        ("`starts", "`` `starts ``"),
        ("two\nlines", "`two lines`"),
        ("", "—"),
    ],
)
def test_code_spans_follow_commonmark(value: str, expected: str) -> None:
    assert report.code(value) == expected


def test_a_pipe_cannot_end_a_table_cell() -> None:
    assert report.code("a|b", table=True) == "`a\\|b`"
    assert report.code("a|b") == "`a|b`", "outside a table the escape would show"


def test_long_values_are_clipped() -> None:
    assert len(report.code("x" * 600)) < 210


def test_the_marker_is_stable_and_a_valid_html_comment() -> None:
    marker = report.marker("test-base/a--b")
    assert marker == report.marker("test-base/a--b")
    assert marker != report.marker("test-base/a-b")
    assert "--" not in marker.removeprefix("<!--").removesuffix("-->")


def test_the_check_is_named_by_project_and_test_type() -> None:
    assert (
        report.check_name(verdict(("a", TestStatus.PASSED))) == "test-base/payments-api/component"
    )
    other = verdict(("a", TestStatus.PASSED), test_type=TestType.OTHER)
    assert report.check_name(other) == "test-base/payments-api"


def test_the_status_description_fits_githubs_limit() -> None:
    names = [(f"test_{n}", TestStatus.FAILED) for n in range(40)]
    rules = GateRules(max_failures=0, min_pass_rate=99, max_flaky=0)
    assert len(report.description(verdict(*names, rules=rules))) <= report.DESCRIPTION_LIMIT


def test_the_comment_has_the_table_the_tests_and_the_links() -> None:
    result = verdict(
        ("adds", TestStatus.PASSED),
        ("totals", TestStatus.FAILED),
        rules=GateRules(max_newly_failing=0, baseline_branch="main"),
        newly_failing=("totals",),
    )
    text = report.markdown(
        result, context="test-base/payments-api/component", dashboard_url=DASHBOARD
    )
    assert text.startswith(report.marker("test-base/payments-api/component"))
    assert "### ❌ Quality gate failed · `test-base/payments-api/component`" in text
    assert "| ❌ | Newly failing vs `main` | at most 0 | 1 |" in text
    assert "<details><summary>Newly failing: 1 test</summary>" in text
    assert "- `totals` in `tests/test_cart.py`" in text
    assert f"[Open the run in Test Base]({DASHBOARD}/#/runs/{result.run_id})" in text
    assert "branch `feature/basket`" in text
    assert "judged by the project's gate" in text


def test_a_skipped_comparison_says_there_was_nothing_to_compare_with() -> None:
    result = verdict(("a", TestStatus.PASSED), rules=GateRules(max_newly_failing=0))
    text = report.markdown(result, context="c", dashboard_url=DASHBOARD)
    assert "| ⏭️ | Newly failing vs the previous run | at most 0 | nothing to compare with |" in text


def test_a_huge_run_still_fits_in_a_comment() -> None:
    names = [("x" * 400 + str(n), TestStatus.FAILED) for n in range(25)]
    rules = GateRules(max_failures=0, max_flaky=0, min_pass_rate=100)
    text = report.markdown(verdict(*names, rules=rules), context="c", dashboard_url=DASHBOARD)
    assert len(text) <= report.COMMENT_LIMIT
    assert "| ❌ | Failed tests |" in text


# ------------------------------------------------------------ GitHub: target


def event_file(tmp_path: Path, payload: dict[str, Any]) -> str:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def pull_request_event(*, fork: bool = False) -> dict[str, Any]:
    head_repo = "someone/test-base" if fork else "acme/test-base"
    return {
        "pull_request": {
            "number": 42,
            "head": {"sha": HEAD, "repo": {"full_name": head_repo}},
            "base": {"repo": {"full_name": "acme/test-base"}},
        }
    }


def test_a_pull_request_is_reported_on_its_head_not_the_merge_commit(tmp_path: Path) -> None:
    target = GitHubTarget.from_environment(
        {
            "GITHUB_REPOSITORY": "acme/test-base",
            "GITHUB_SHA": SHA,
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": event_file(tmp_path, pull_request_event()),
        }
    )
    assert (target.sha, target.pull_request, target.from_fork) == (HEAD, 42, False)
    assert target.api_url == "https://api.github.com"


def test_a_push_is_reported_on_github_sha() -> None:
    target = GitHubTarget.from_environment(
        {"GITHUB_REPOSITORY": "acme/test-base", "GITHUB_SHA": SHA, "GITHUB_EVENT_NAME": "push"}
    )
    assert (target.sha, target.pull_request) == (SHA, None)


def test_a_fork_is_recognised(tmp_path: Path) -> None:
    env = {
        "GITHUB_REPOSITORY": "acme/test-base",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": event_file(tmp_path, pull_request_event(fork=True)),
    }
    assert GitHubTarget.from_environment(env).from_fork is True
    env["GITHUB_EVENT_NAME"] = "pull_request_target"
    assert GitHubTarget.from_environment(env).from_fork is False, "that event has a write token"


def test_outside_actions_everything_can_be_given(tmp_path: Path) -> None:
    target = GitHubTarget.from_environment(
        {"GITHUB_API_URL": "https://github.example.com/api/v3/"},
        repository="acme/test-base",
        sha=SHA,
        pull_request=7,
    )
    assert target.api_url == "https://github.example.com/api/v3"
    assert (target.repository, target.sha, target.pull_request) == ("acme/test-base", SHA, 7)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"GITHUB_SHA": SHA}, "--repo"),
        ({"GITHUB_REPOSITORY": "acme/test-base"}, "--sha"),
        ({"GITHUB_REPOSITORY": "acme", "GITHUB_SHA": SHA}, "OWNER/NAME"),
        ({"GITHUB_REPOSITORY": "acme/test-base", "GITHUB_SHA": "main"}, "not a commit"),
    ],
)
def test_a_target_that_cannot_be_reported_on_fails_before_anything_runs(
    env: dict[str, str], message: str
) -> None:
    with pytest.raises(ConfigurationError, match=message):
        GitHubTarget.from_environment(env)


def test_a_missing_token_names_the_variable() -> None:
    env = {"GITHUB_REPOSITORY": "acme/test-base", "GITHUB_SHA": SHA}
    with pytest.raises(ConfigurationError, match="MY_TOKEN"):
        open_check("github", token_env="MY_TOKEN", env=env)


# ------------------------------------------------------------ GitHub: posting


def github_check(
    recorder: Recorder,
    *,
    pull_request: int | None = 42,
    fork: bool = False,
    summary: Path | None = None,
) -> GitHubCheck:
    target = GitHubTarget(
        api_url="https://api.github.com",
        repository="acme/test-base",
        sha=HEAD,
        pull_request=pull_request,
        from_fork=fork,
        summary_path=summary,
    )
    return GitHubCheck(target, GitHub(target, "ghs_secret", transport=recorder.transport))


STATUS = ("POST", f"/repos/acme/test-base/statuses/{HEAD}")
COMMENTS = ("GET", "/repos/acme/test-base/issues/42/comments")
NEW_COMMENT = ("POST", "/repos/acme/test-base/issues/42/comments")


def test_the_status_is_posted_on_the_head_with_the_verdict(tmp_path: Path) -> None:
    recorder = Recorder({STATUS: (201, {})})
    summary = tmp_path / "summary.md"
    result = verdict(("a", TestStatus.FAILED))
    notes = github_check(recorder, summary=summary).post(
        result, context="test-base/payments-api", dashboard_url=DASHBOARD, comment=False, final=True
    )
    request = recorder.requests[0]
    assert request.headers["authorization"] == "Bearer ghs_secret"
    assert request.headers["x-github-api-version"] == "2022-11-28"
    assert request.headers["user-agent"].startswith("test-base/")
    body = json.loads(request.content)
    assert body == {
        "state": "failure",
        "description": result.summary,
        "target_url": f"{DASHBOARD}/#/runs/{result.run_id}",
        "context": "test-base/payments-api",
    }
    assert summary.read_text(encoding="utf-8").startswith(report.marker("test-base/payments-api"))
    assert any("job summary" in note for note in notes)


def test_a_pending_post_changes_only_the_status(tmp_path: Path) -> None:
    recorder = Recorder({STATUS: (201, {})})
    summary = tmp_path / "summary.md"
    github_check(recorder, summary=summary).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=False,
    )
    assert [r.method for r in recorder.requests] == ["POST"]
    assert not summary.exists()


def test_a_missing_permission_is_explained() -> None:
    recorder = Recorder({STATUS: (403, {"message": "Resource not accessible by integration"})})
    with pytest.raises(IntegrationError) as caught:
        github_check(recorder).post(
            verdict(("a", TestStatus.PASSED)),
            context="c",
            dashboard_url=DASHBOARD,
            comment=False,
            final=True,
        )
    assert "Resource not accessible by integration" in caught.value.message
    assert "statuses: write" in caught.value.message
    assert caught.value.exit_code == 7


def test_a_fork_cannot_be_written_to_and_the_job_goes_on(tmp_path: Path) -> None:
    recorder = Recorder({STATUS: (403, {"message": "Resource not accessible by integration"})})
    summary = tmp_path / "summary.md"
    notes = github_check(recorder, fork=True, summary=summary).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert any("fork" in note for note in notes)
    assert summary.exists(), "the job summary needs no token"
    assert [r.method for r in recorder.requests] == ["POST"], "no comment attempted"


def test_a_comment_is_left_when_there_is_none() -> None:
    recorder = Recorder({STATUS: (201, {}), COMMENTS: (200, []), NEW_COMMENT: (201, {"id": 9})})
    notes = github_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "GitHub comment created on #42" in notes
    assert report.marker("c") in recorder.bodies("POST")[-1]["body"]


def test_the_gates_own_comment_is_updated_not_a_quoted_copy() -> None:
    marker = report.marker("c")
    comments = [
        {"id": 1, "body": f"quoting {marker}", "user": {"type": "User"}},
        {"id": 2, "body": f"{marker}\nold verdict", "user": {"type": "Bot"}},
    ]
    patch = ("PATCH", "/repos/acme/test-base/issues/comments/2")
    recorder = Recorder({STATUS: (201, {}), COMMENTS: (200, comments), patch: (200, {})})
    notes = github_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "GitHub comment updated on #42" in notes
    assert all(
        r.method != "POST" or r.url.path.endswith("/statuses/" + HEAD) for r in recorder.requests
    )


def test_a_comment_that_cannot_be_edited_is_replaced_by_a_new_one() -> None:
    marker = report.marker("c")
    comments = [{"id": 5, "body": marker, "user": {"type": "User"}}]
    patch = ("PATCH", "/repos/acme/test-base/issues/comments/5")
    recorder = Recorder(
        {STATUS: (201, {}), COMMENTS: (200, comments), patch: (403, {}), NEW_COMMENT: (201, {})}
    )
    notes = github_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "GitHub comment created on #42" in notes


def test_comments_are_read_page_by_page() -> None:
    marker = report.marker("c")

    def page(request: httpx.Request) -> httpx.Response:
        number = int(request.url.params["page"])
        if number == 1:
            return httpx.Response(200, json=[{"id": n, "body": "noise"} for n in range(100)])
        return httpx.Response(200, json=[{"id": 777, "body": marker, "user": {"type": "Bot"}}])

    patch = ("PATCH", "/repos/acme/test-base/issues/comments/777")
    recorder = Recorder({STATUS: (201, {}), COMMENTS: page, patch: (200, {})})
    notes = github_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "GitHub comment updated on #42" in notes


def test_without_a_pull_request_there_is_no_comment() -> None:
    recorder = Recorder({STATUS: (201, {})})
    notes = github_check(recorder, pull_request=None).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "not a pull request, so no comment was left" in notes


def test_a_server_error_is_retried() -> None:
    answers = iter([httpx.Response(502), httpx.Response(201, json={})])
    recorder = Recorder({STATUS: lambda request: next(answers)})
    github_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=False,
        final=True,
    )
    assert len(recorder.requests) == 2


def test_an_unreachable_service_is_an_integration_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(IntegrationError, match="could not reach"):
        github_check(Recorder({STATUS: refuse})).post(
            verdict(("a", TestStatus.PASSED)),
            context="c",
            dashboard_url=DASHBOARD,
            comment=False,
            final=True,
        )


# ------------------------------------------------------------ GitLab: target


GITLAB_ENV = {
    "CI_API_V4_URL": "https://gitlab.example.com/api/v4",
    "CI_PROJECT_ID": "123",
    "CI_COMMIT_SHA": SHA,
    "CI_PIPELINE_ID": "4567",
    "CI_MERGE_REQUEST_IID": "12",
}


def test_gitlab_reads_its_pipeline() -> None:
    target = GitLabTarget.from_environment(GITLAB_ENV)
    assert (target.project, target.sha, target.merge_request, target.pipeline_id) == (
        "123",
        SHA,
        12,
        4567,
    )


def test_a_status_for_another_commit_is_not_filed_under_this_pipeline() -> None:
    target = GitLabTarget.from_environment(GITLAB_ENV, sha=HEAD)
    assert target.pipeline_id is None


def test_gitlab_outside_its_ci_needs_the_project_and_commit() -> None:
    with pytest.raises(ConfigurationError, match="--repo"):
        GitLabTarget.from_environment({"CI_COMMIT_SHA": SHA})
    target = GitLabTarget.from_environment({}, project="group/sub/app", sha=SHA)
    assert target.api_url == "https://gitlab.com/api/v4"


def test_a_missing_gitlab_token_says_the_job_token_will_not_do() -> None:
    with pytest.raises(ConfigurationError, match="CI_JOB_TOKEN"):
        open_check("gitlab", token_env="GITLAB_TOKEN", env=GITLAB_ENV)


# ------------------------------------------------------------ GitLab: posting


def gitlab_check(recorder: Recorder, **overrides: Any) -> GitLabCheck:
    target = GitLabTarget.from_environment({**GITLAB_ENV, **overrides})
    return GitLabCheck(target, GitLab(target, "glpat-secret", transport=recorder.transport))


GL_STATUS = ("POST", f"/api/v4/projects/123/statuses/{SHA}")
GL_NOTES = ("GET", "/api/v4/projects/123/merge_requests/12/notes")
GL_NEW_NOTE = ("POST", "/api/v4/projects/123/merge_requests/12/notes")
GL_USER = ("GET", "/api/v4/user")


def test_the_gitlab_status_names_the_pipeline() -> None:
    recorder = Recorder({GL_STATUS: (201, {})})
    result = verdict(("a", TestStatus.PASSED))
    gitlab_check(recorder).post(
        result, context="c", dashboard_url=DASHBOARD, comment=False, final=True
    )
    request = recorder.requests[0]
    assert request.headers["private-token"] == "glpat-secret"
    assert json.loads(request.content) == {
        "state": "success",
        "name": "c",
        "description": result.summary,
        "target_url": f"{DASHBOARD}/#/runs/{result.run_id}",
        "pipeline_id": 4567,
    }


def test_a_project_path_is_encoded() -> None:
    target = GitLabTarget.from_environment({}, project="group/app", sha=SHA)
    # httpx decodes `url.path`, so the route is matched decoded and the wire checked raw.
    recorder = Recorder({("POST", f"/api/v4/projects/group/app/statuses/{SHA}"): (201, {})})
    GitLab(target, "t", transport=recorder.transport).set_status(
        state="success", description="d", target_url=DASHBOARD, name="c"
    )
    assert recorder.requests[0].url.raw_path.startswith(b"/api/v4/projects/group%2Fapp/")


def test_posting_the_state_it_is_already_in_is_not_an_error() -> None:
    refusal = httpx.Response(
        400, json={"message": "Cannot transition status via :run from :running"}
    )
    gitlab_check(Recorder({GL_STATUS: refusal})).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=False,
        final=False,
    )


def test_a_gitlab_refusal_points_at_the_job_token() -> None:
    with pytest.raises(IntegrationError, match="CI_JOB_TOKEN cannot do this"):
        gitlab_check(Recorder({GL_STATUS: (403, {"message": "403 Forbidden"})})).post(
            verdict(("a", TestStatus.PASSED)),
            context="c",
            dashboard_url=DASHBOARD,
            comment=False,
            final=True,
        )


def test_only_the_tokens_own_note_is_updated() -> None:
    marker = report.marker("c")
    notes = [
        {"id": 1, "body": marker, "author": {"id": 99}},
        {"id": 2, "body": f"{marker} old", "author": {"id": 7}},
    ]
    update = ("PUT", "/api/v4/projects/123/merge_requests/12/notes/2")
    recorder = Recorder(
        {GL_STATUS: (201, {}), GL_USER: (200, {"id": 7}), GL_NOTES: (200, notes), update: (200, {})}
    )
    said = gitlab_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "GitLab note updated on !12" in said


def test_a_note_is_left_when_there_is_none() -> None:
    recorder = Recorder(
        {
            GL_STATUS: (201, {}),
            GL_USER: (200, {"id": 7}),
            GL_NOTES: (200, []),
            GL_NEW_NOTE: (201, {}),
        }
    )
    said = gitlab_check(recorder).post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "GitLab note created on !12" in said


def test_a_branch_pipeline_gets_no_note() -> None:
    env_without_mr = {
        key: value for key, value in GITLAB_ENV.items() if key != "CI_MERGE_REQUEST_IID"
    }
    target = GitLabTarget.from_environment(env_without_mr)
    recorder = Recorder({GL_STATUS: (201, {})})
    check = GitLabCheck(target, GitLab(target, "t", transport=recorder.transport))
    said = check.post(
        verdict(("a", TestStatus.PASSED)),
        context="c",
        dashboard_url=DASHBOARD,
        comment=True,
        final=True,
    )
    assert "not a merge request pipeline, so no note was left" in said


def test_pending_is_running_on_gitlab() -> None:
    recorder = Recorder({GL_STATUS: (201, {})})
    result = verdict(("a", TestStatus.PASSED)).model_copy(update={"verdict": GateVerdict.PENDING})
    gitlab_check(recorder).post(
        result, context="c", dashboard_url=DASHBOARD, comment=False, final=False
    )
    assert json.loads(recorder.requests[0].content)["state"] == "running"
