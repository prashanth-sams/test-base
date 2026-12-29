"""Pull request checks: a quality gate's verdict, on the change being reviewed.

``test-base gate check --github`` (or ``--gitlab``) asks the Test Base server for
a run's verdict, then posts it from the CI job — as a commit status branch
protection can require, and, with ``--comment``, as one comment it keeps up to
date. The job's own exit code is the gate too, so a pipeline is blocked even
where no status could be posted.

**Posted from CI, never from the server** (ADR-0005 D3). The job already holds
a token scoped to the repository and the minutes it runs for — ``GITHUB_TOKEN``,
a GitLab project token in a masked variable — and it can reach GitHub or GitLab,
which is the point of a CI job. The server would need a long-lived credential
for every repository it hears from, and a route out to the internet that an
air-gapped install does not have. So the server only ever answers "what is the
verdict?", which is a read, and this package does the rest.

Only the CLI imports this package. It imports :mod:`test_base.domain` and talks
to GitHub and GitLab over HTTP, the way :mod:`test_base.sdk` talks to Test Base.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Protocol

import httpx

from test_base.checks.github import GitHub, GitHubCheck, GitHubTarget
from test_base.checks.gitlab import GitLab, GitLabCheck, GitLabTarget
from test_base.domain.gates import GateResult
from test_base.errors import ConfigurationError

__all__ = [
    "Check",
    "GitHub",
    "GitHubCheck",
    "GitHubTarget",
    "GitLab",
    "GitLabCheck",
    "GitLabTarget",
    "open_check",
]


class Check(Protocol):
    """Somewhere a verdict can be posted."""

    def post(
        self,
        result: GateResult,
        *,
        context: str,
        dashboard_url: str,
        comment: bool,
        final: bool,
    ) -> list[str]: ...

    def close(self) -> None: ...


#: Where the clients send their requests; ``None`` is the network. Replaced in
#: tests, which must never reach GitHub — least of all from this repository's
#: own CI, where a real ``GITHUB_TOKEN`` is in the environment.
_transport: httpx.BaseTransport | None = None


def open_check(
    provider: str,
    *,
    token_env: str,
    env: Mapping[str, str] | None = None,
    repository: str | None = None,
    sha: str | None = None,
    pull_request: int | None = None,
    transport: httpx.BaseTransport | None = None,
) -> Check:
    """The check for ``provider`` — ``github`` or ``gitlab`` — read from a CI job's environment.

    Everything is resolved here, before anything is evaluated, so a missing
    token or repository fails the step at once with a configuration error
    rather than after a ten-minute wait for the run.
    """
    environment = os.environ if env is None else env
    transport = transport or _transport
    token = environment.get(token_env, "").strip()
    if provider == "github":
        github_target = GitHubTarget.from_environment(
            environment, repository=repository, sha=sha, pull_request=pull_request
        )
        if not token:
            raise ConfigurationError(
                f"--github needs a token in {token_env}: in GitHub Actions, add "
                f"`{token_env}: ${{{{ github.token }}}}` to the step's env"
            )
        return GitHubCheck(github_target, GitHub(github_target, token, transport=transport))
    if provider == "gitlab":
        gitlab_target = GitLabTarget.from_environment(
            environment, project=repository, sha=sha, merge_request=pull_request
        )
        if not token:
            raise ConfigurationError(
                f"--gitlab needs a token in {token_env}: a project access token with the api "
                "scope, in a masked CI/CD variable. CI_JOB_TOKEN cannot set commit statuses."
            )
        return GitLabCheck(gitlab_target, GitLab(gitlab_target, token, transport=transport))
    raise ValueError(f"unknown provider {provider!r}")
