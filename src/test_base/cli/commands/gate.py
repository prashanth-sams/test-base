"""``test-base gate`` — check a run against its project's quality gate, and keep the gates.

::

    test-base gate check   a run's verdict; exits 0 passed, 1 failed, 75 still running
    test-base gate show    the gate a project's runs are judged by
    test-base gate list    every project with a gate of its own
    test-base gate set     replace a project's gate        (maintain, or an admin token)
    test-base gate clear   go back to the default gate      (maintain, or an admin token)

``check`` is the step a pipeline runs once its tests have published. It names
the run the way ``publish`` did — ``--run-key`` and ``--project``, or
``--run-id`` — asks the server for the verdict, prints every condition, and
exits with the verdict, so the step itself is the gate in any CI. ``--github``
or ``--gitlab`` also post it to the pull request (:mod:`test_base.checks`).

The exit codes are the contract, so they never overlap: 0 passed, 1 failed,
75 still running when the wait ran out, 7 decided but the pull request could
not be told, and the taxonomy's codes for everything that stopped a verdict
being reached at all — 3 no such run, 5 a refused token, 75 an unreachable
server. A step that cannot tell "the gate failed" from "the server was down"
will be read the wrong way at the worst moment.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import urlsplit

import typer

from test_base.cli.options import (
    RunKeyOption,
    exclusive_run,
    read_optional_token,
    remote_errors,
)
from test_base.cli.render import render_gate_result, render_project_gate
from test_base.domain.gates import GateResult, GateVerdict
from test_base.errors import IntegrationError, NotFoundError

if TYPE_CHECKING:
    from test_base.checks import Check
    from test_base.sdk import TestBaseClient

app = typer.Typer(
    no_args_is_help=True,
    help="Check a run against its project's quality gate, and keep the gates.",
)

#: Exit codes of `gate check`, beyond the taxonomy's.
EXIT_PASSED = 0
EXIT_FAILED = 1
EXIT_PENDING = 75  # EX_TEMPFAIL: "try again later" — the run has not finished

_MAX_WAIT_SECONDS = 6 * 3600
_FIRST_POLL_SECONDS = 2.0
_LONGEST_POLL_SECONDS = 15.0

#: Replaced in tests, so waiting costs no wall-clock time.
_sleep: Callable[[float], None] = time.sleep
_clock: Callable[[], float] = time.monotonic

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})  # noqa: S104

UrlOption = Annotated[
    str, typer.Option("--url", help="Base URL of the Test Base server.", envvar="TEST_BASE_URL")
]
TokenFileOption = Annotated[
    Path | None, typer.Option("--token-file", help="File containing the API token.")
]
TimeoutOption = Annotated[float, typer.Option("--timeout", help="Seconds per request.")]
InsecureOption = Annotated[
    bool, typer.Option("--insecure", help="Skip TLS certificate verification.")
]
JsonOption = Annotated[bool, typer.Option("--json", help="Print the server's answer as JSON.")]
ProjectArgument = Annotated[str, typer.Option("--project", "-p", help="Project key.")]


# -------------------------------------------------------------------- check


@app.command("check")
def check(
    project: Annotated[
        str | None,
        typer.Option("--project", "-p", help="Project key. Needed with --run-key."),
    ] = None,
    run_id: Annotated[uuid.UUID | None, typer.Option("--run-id", help="The run to check.")] = None,
    run_key: RunKeyOption = None,
    wait: Annotated[
        str,
        typer.Option(
            "--wait",
            help="How long to wait for a run that is still going: 90s, 10m, 1h. "
            "0 answers at once, and a run still going exits 75.",
        ),
    ] = "0",
    github: Annotated[
        bool,
        typer.Option(
            "--github",
            help="Post the verdict to GitHub as a commit status, and write the job summary.",
        ),
    ] = False,
    gitlab: Annotated[
        bool,
        typer.Option("--gitlab", help="Post the verdict to GitLab as a commit status."),
    ] = False,
    comment: Annotated[
        bool,
        typer.Option(
            "--comment",
            help="Also keep one comment on the pull request (merge request) up to date.",
        ),
    ] = False,
    context_name: Annotated[
        str | None,
        typer.Option(
            "--context",
            help="Name of the status to post. Defaults to test-base/PROJECT[/TYPE] — what "
            "branch protection requires.",
        ),
    ] = None,
    dashboard_url: Annotated[
        str | None,
        typer.Option(
            "--dashboard-url",
            envvar="TEST_BASE_DASHBOARD_URL",
            help="Address people open the dashboard at, for the links on the pull request. "
            "Defaults to --url.",
        ),
    ] = None,
    sha: Annotated[
        str | None,
        typer.Option("--sha", help="Commit to post on. Read from the CI job when it can be."),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option(
            "--repo",
            help="GitHub OWNER/NAME, or a GitLab project id or path. Read from the CI job when "
            "it can be.",
        ),
    ] = None,
    pr: Annotated[
        int | None,
        typer.Option("--pr", help="Pull request number, or merge request IID, to comment on."),
    ] = None,
    url: UrlOption = "http://127.0.0.1:8000",
    token_env: Annotated[
        str | None,
        typer.Option("--token-env", help="Environment variable holding the Test Base token."),
    ] = "TEST_BASE_TOKEN",  # noqa: S107 - the NAME of a variable, not a token
    token_file: TokenFileOption = None,
    github_token_env: Annotated[
        str,
        typer.Option("--github-token-env", help="Environment variable holding the GitHub token."),
    ] = "GITHUB_TOKEN",  # noqa: S107 - the NAME of a variable, not a token
    gitlab_token_env: Annotated[
        str,
        typer.Option("--gitlab-token-env", help="Environment variable holding the GitLab token."),
    ] = "GITLAB_TOKEN",  # noqa: S107 - the NAME of a variable, not a token
    timeout: TimeoutOption = 60.0,
    insecure: InsecureOption = False,
    json_output: JsonOption = False,
) -> None:
    """Check a run against its project's quality gate, and exit with the verdict."""
    from test_base.sdk import TestBaseClient

    if github and gitlab:
        raise typer.BadParameter("post to --github or --gitlab, not both", param_hint="--gitlab")
    if comment and not (github or gitlab):
        raise typer.BadParameter(
            "a comment goes on a pull request: add --github or --gitlab", param_hint="--comment"
        )
    exclusive_run(run_id, run_key)
    if run_id is None and run_key is None:
        raise typer.BadParameter(
            "name the run: --run-id, or --run-key with --project", param_hint="--run-key"
        )
    if run_key is not None and not run_key.strip():
        # What `--run-key "$GITHUB_RUN_ID"` becomes wherever that variable is not set.
        raise typer.BadParameter(
            "the run key is empty: is the variable it comes from set in this job?",
            param_hint="--run-key",
        )
    if run_key is not None and not project:
        raise typer.BadParameter(
            "a run key names a run within a project: add --project", param_hint="--project"
        )
    wait_seconds = parse_wait(wait)
    links = (dashboard_url or url).rstrip("/")

    # Before anything is evaluated, so a missing token fails the step now, not
    # after a ten-minute wait for the run.
    target: Check | None = None
    if github or gitlab:
        from test_base.checks import open_check

        target = open_check(
            "github" if github else "gitlab",
            token_env=github_token_env if github else gitlab_token_env,
            repository=repo,
            sha=sha,
            pull_request=pr,
        )
        if _is_loopback(links):
            _note(
                f"links on the pull request point at {links}, which only this machine can "
                "open; pass --dashboard-url with the address people use"
            )

    token = read_optional_token(token_env, token_file, default_env="TEST_BASE_TOKEN")
    post_error: IntegrationError | None = None
    try:
        with (
            remote_errors(),
            _no_gates_here(),
            TestBaseClient(url, token=token, timeout=timeout, verify=not insecure) as client,
        ):
            run = run_id or client.run_id_for_key(str(project), str(run_key))
            payload, result = _evaluate(client, run)
            name = context_name or _default_name(result)
            if result.verdict is GateVerdict.PENDING and wait_seconds:
                # Say so on the pull request while waiting, so a reviewer sees
                # the gate is running rather than missing.
                if target is not None:
                    post_error = _post(target, result, name, links, comment=comment, final=False)
                payload, result = _wait(client, run, payload, result, wait_seconds)
        render_gate_result(
            result,
            json_output=json_output,
            payload=payload,
            name=name,
            link=_run_link(links, result.run_id),
        )
        if target is not None and post_error is None:
            post_error = _post(target, result, name, links, comment=comment, final=True)
    finally:
        if target is not None:
            target.close()

    code = {GateVerdict.PASSED: EXIT_PASSED, GateVerdict.FAILED: EXIT_FAILED}.get(
        result.verdict, EXIT_PENDING
    )
    if result.verdict is GateVerdict.PENDING:
        _note(
            "the run is still going, so there is no verdict yet"
            + ("" if wait_seconds else "; --wait 10m waits for it to finish")
        )
    if post_error is not None and code == EXIT_PASSED:
        code = post_error.exit_code
    raise typer.Exit(code=code)


def parse_wait(text: str) -> float:
    """``90s``, ``10m``, ``1h`` or plain seconds, as seconds."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", text.lower())
    if not match:
        raise typer.BadParameter(
            f"{text!r} is not a duration; write it as 90s, 10m or 1h", param_hint="--wait"
        )
    seconds = float(match.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[match.group(2)]
    if seconds > _MAX_WAIT_SECONDS:
        raise typer.BadParameter("--wait can be at most 6h", param_hint="--wait")
    return seconds


@contextmanager
def _no_gates_here() -> Iterator[None]:
    """A server with no gate endpoint at all says so, rather than "no such run".

    Both are a 404, but only Test Base's own error carries a code: a route the
    server has never heard of is answered by the framework, with none.
    """
    from test_base.sdk import TestBaseClientError

    try:
        yield
    except TestBaseClientError as exc:
        if exc.status_code == 404 and exc.code is None:
            raise NotFoundError(
                "this server has no quality gates: it runs an older Test Base than this "
                "client. Upgrade the server."
            ) from exc
        raise


def _evaluate(client: TestBaseClient, run: uuid.UUID) -> tuple[dict[str, Any], GateResult]:
    payload = client.get_run_gate(run)
    return payload, GateResult.model_validate(payload)


def _wait(
    client: TestBaseClient,
    run: uuid.UUID,
    payload: dict[str, Any],
    result: GateResult,
    wait_seconds: float,
) -> tuple[dict[str, Any], GateResult]:
    """Ask again, less and less often, until the run finishes or the wait runs out."""
    deadline = _clock() + wait_seconds
    delay = _FIRST_POLL_SECONDS
    said = ""
    while result.verdict is GateVerdict.PENDING:
        # A sharded run says how far it has got; one that is not just "running".
        progress = result.conditions[0].observed if result.conditions else ""
        if progress != said:
            shards = f" ({progress})" if "shard" in progress else ""
            _note(f"waiting for the run to finish{shards}")
            said = progress
        remaining = deadline - _clock()
        if remaining <= 0:
            break
        _sleep(min(delay, remaining))
        delay = min(delay * 1.5, _LONGEST_POLL_SECONDS)
        payload, result = _evaluate(client, run)
    return payload, result


def _post(
    target: Check,
    result: GateResult,
    name: str,
    links: str,
    *,
    comment: bool,
    final: bool,
) -> IntegrationError | None:
    """Post to the pull request; the error if it could not be, already reported."""
    try:
        notes = target.post(result, context=name, dashboard_url=links, comment=comment, final=final)
    except IntegrationError as exc:
        typer.secho(f"error: {exc.message}", fg=typer.colors.RED, err=True)
        return exc
    for line in notes:
        _note(line)
    return None


def _default_name(result: GateResult) -> str:
    from test_base.checks.report import check_name

    return check_name(result)


def _run_link(base: str, run: uuid.UUID) -> str:
    from test_base.checks.report import run_url

    return run_url(base, run)


def _is_loopback(address: str) -> bool:
    try:
        host = urlsplit(address).hostname or ""
    except ValueError:
        return False
    return host in _LOOPBACK_HOSTS


def _note(message: str) -> None:
    """A line about what the command is doing, on stderr so ``--json`` stays clean."""
    typer.secho(f"  {message}", fg=typer.colors.BRIGHT_BLACK, err=True)


# ------------------------------------------------------------- the gates


@contextmanager
def _server(
    url: str, token_env: str | None, token_file: Path | None, default_env: str, **kwargs: Any
) -> Iterator[TestBaseClient]:
    from test_base.sdk import TestBaseClient

    token = read_optional_token(token_env, token_file, default_env=default_env)
    with remote_errors(), TestBaseClient(url, token=token, **kwargs) as client:
        yield client


@app.command("show")
def show(
    project: ProjectArgument,
    url: UrlOption = "http://127.0.0.1:8000",
    token_env: Annotated[
        str | None,
        typer.Option("--token-env", help="Environment variable holding the API token."),
    ] = "TEST_BASE_TOKEN",  # noqa: S107 - the NAME of a variable, not a token
    token_file: TokenFileOption = None,
    timeout: TimeoutOption = 60.0,
    insecure: InsecureOption = False,
    json_output: JsonOption = False,
) -> None:
    """Show the gate a project's runs are judged by — its own, or the default."""
    with _server(
        url, token_env, token_file, "TEST_BASE_TOKEN", timeout=timeout, verify=not insecure
    ) as client:
        gate = client.get_gate(project)
    render_project_gate(gate, json_output=json_output)


@app.command("list")
def list_gates(
    url: UrlOption = "http://127.0.0.1:8000",
    token_env: Annotated[
        str | None,
        typer.Option("--token-env", help="Environment variable holding the API token."),
    ] = "TEST_BASE_TOKEN",  # noqa: S107 - the NAME of a variable, not a token
    token_file: TokenFileOption = None,
    timeout: TimeoutOption = 60.0,
    insecure: InsecureOption = False,
    json_output: JsonOption = False,
) -> None:
    """List every project that has a gate of its own, and the default gate."""
    import json

    with _server(
        url, token_env, token_file, "TEST_BASE_TOKEN", timeout=timeout, verify=not insecure
    ) as client:
        listing = client.list_gates()
    if json_output:
        typer.echo(json.dumps(listing, indent=2))
        return
    gates = listing.get("gates") or []
    if not gates:
        typer.echo()
        typer.secho("  no project has a gate of its own", bold=True)
    for gate in gates:
        render_project_gate(gate)
    default = listing.get("default") or {}
    shown = ", ".join(f"{key} {value}" for key, value in default.items() if value is not None)
    typer.secho(f"  every other project: the default gate ({shown})", fg=typer.colors.BRIGHT_BLACK)
    typer.echo()


AdminTokenEnvOption = Annotated[
    str | None,
    typer.Option(
        "--token-env",
        help="Environment variable holding an administrator token, or one with the maintain "
        "role on the project: changing a gate needs one.",
    ),
]


@app.command("set")
def set_gate(
    project: ProjectArgument,
    min_tests: Annotated[
        int | None,
        typer.Option(
            "--min-tests", min=0, help="At least this many tests ran. Default 1; 0 is off."
        ),
    ] = None,
    min_pass_rate: Annotated[
        float | None,
        typer.Option("--min-pass-rate", min=0, max=100, help="Pass rate at least this, in %."),
    ] = None,
    max_failures: Annotated[
        int | None,
        typer.Option("--max-failures", min=0, help="At most this many tests failed."),
    ] = None,
    max_flaky: Annotated[
        int | None,
        typer.Option("--max-flaky", min=0, help="At most this many tests were flaky in the run."),
    ] = None,
    max_newly_failing: Annotated[
        int | None,
        typer.Option(
            "--max-newly-failing",
            min=0,
            help="At most this many tests fail that did not fail in the baseline run.",
        ),
    ] = None,
    max_pass_rate_drop: Annotated[
        float | None,
        typer.Option(
            "--max-pass-rate-drop",
            min=0,
            max=100,
            help="Pass rate fell at most this many points against the baseline run.",
        ),
    ] = None,
    max_new_failure_groups: Annotated[
        int | None,
        typer.Option(
            "--max-new-failure-groups",
            min=0,
            help="At most this many failures never seen before this run.",
        ),
    ] = None,
    max_regressions: Annotated[
        int | None,
        typer.Option(
            "--max-regressions", min=0, help="At most this many failures marked fixed came back."
        ),
    ] = None,
    baseline_branch: Annotated[
        str | None,
        typer.Option(
            "--baseline-branch",
            help="Compare with the newest finished run on this branch (main, for pull requests) "
            "instead of the previous run on the run's own branch.",
        ),
    ] = None,
    url: UrlOption = "http://127.0.0.1:8000",
    token_env: AdminTokenEnvOption = "TEST_BASE_ADMIN_TOKEN",  # noqa: S107 - a variable's name
    token_file: TokenFileOption = None,
    timeout: TimeoutOption = 60.0,
    insecure: InsecureOption = False,
    json_output: JsonOption = False,
) -> None:
    """Replace a project's gate with exactly these rules. A rule left out is not checked."""
    rules: dict[str, Any] = {
        "min_tests": min_tests,
        "min_pass_rate": min_pass_rate,
        "max_failures": max_failures,
        "max_flaky": max_flaky,
        "max_newly_failing": max_newly_failing,
        "max_pass_rate_drop": max_pass_rate_drop,
        "max_new_failure_groups": max_new_failure_groups,
        "max_regressions": max_regressions,
        "baseline_branch": baseline_branch,
    }
    given = {key: value for key, value in rules.items() if value is not None}
    if not set(given) - {"min_tests", "baseline_branch"} and not given.get("min_tests"):
        raise typer.BadParameter(
            "name at least one rule, e.g. --max-failures 0. `test-base gate clear` goes back "
            "to the default gate.",
            param_hint="--max-failures",
        )
    with _server(
        url,
        token_env,
        token_file,
        "TEST_BASE_ADMIN_TOKEN",
        timeout=timeout,
        verify=not insecure,
    ) as client:
        gate = client.set_gate(project, **given)
    render_project_gate(gate, json_output=json_output)


@app.command("clear")
def clear_gate(
    project: ProjectArgument,
    url: UrlOption = "http://127.0.0.1:8000",
    token_env: AdminTokenEnvOption = "TEST_BASE_ADMIN_TOKEN",  # noqa: S107 - a variable's name
    token_file: TokenFileOption = None,
    timeout: TimeoutOption = 60.0,
    insecure: InsecureOption = False,
    json_output: JsonOption = False,
) -> None:
    """Remove a project's gate, so its runs are judged by the default gate again."""
    with _server(
        url,
        token_env,
        token_file,
        "TEST_BASE_ADMIN_TOKEN",
        timeout=timeout,
        verify=not insecure,
    ) as client:
        gate = client.clear_gate(project)
    render_project_gate(gate, json_output=json_output)


__all__ = ["EXIT_FAILED", "EXIT_PASSED", "EXIT_PENDING", "app", "parse_wait"]
