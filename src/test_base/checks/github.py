"""GitHub: a commit status branch protection can require, and one comment kept current.

**A commit status, not a check run.** A status can be written by every kind of
token — Actions' own ``GITHUB_TOKEN``, a personal access token, a GitHub App —
and branch protection requires one by its name. A check run can only be
created by a GitHub App, and the ones ``GITHUB_TOKEN`` creates are filed under
whichever workflow GitHub chooses, which is a confusing place to find a gate.
The rich part — the table, the tests behind each number — goes in the comment
and in the job summary instead.

**The pull request's head, not ``GITHUB_SHA``.** On a ``pull_request`` event
``GITHUB_SHA`` is the merge commit GitHub made for the run, and a status on it
never appears on the pull request. The head commit comes from the event payload.

**Forks.** A workflow started by a pull request from a fork gets a read-only
token, so GitHub refuses the status and the comment. That is GitHub's rule, not
a misconfiguration, so in exactly that case the refusal is reported and the job
carries on: its own exit code, which the gate sets, is still the check. The job
summary needs no token and is written regardless.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from test_base.checks import report
from test_base.checks._http import USER_AGENT, explain, send
from test_base.domain.gates import GateResult, GateVerdict
from test_base.errors import ConfigurationError, IntegrationError

__all__ = ["GitHub", "GitHubCheck", "GitHubTarget"]

_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")

#: How many pages of a pull request's comments are searched for this gate's.
_COMMENT_PAGES = 10

_STATES = {
    GateVerdict.PASSED: "success",
    GateVerdict.FAILED: "failure",
    GateVerdict.PENDING: "pending",
}

_STATUS_HINTS = {
    401: "GitHub did not accept the token. In Actions, pass `GITHUB_TOKEN: ${{ github.token }}`.",
    403: "The token cannot write commit statuses: give the job `permissions: statuses: write`, "
    "or use a token with the `repo:status` scope.",
    404: "GitHub found no such repository or commit, or the token cannot see it.",
    422: "GitHub needs the full commit SHA of a commit that has been pushed.",
}
_COMMENT_HINTS = {
    401: _STATUS_HINTS[401],
    403: "The token cannot comment on pull requests: give the job "
    "`permissions: pull-requests: write`.",
    404: "GitHub found no such pull request, or the token cannot see it.",
}


@dataclass(frozen=True, slots=True)
class GitHubTarget:
    """Where a verdict goes on GitHub: which repository, commit and pull request."""

    api_url: str
    repository: str
    sha: str
    pull_request: int | None = None
    #: Set on a ``pull_request`` event whose head is in another repository.
    from_fork: bool = False
    #: ``$GITHUB_STEP_SUMMARY``: the job summary, which needs no token.
    summary_path: Path | None = None

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        *,
        repository: str | None = None,
        sha: str | None = None,
        pull_request: int | None = None,
    ) -> GitHubTarget:
        """Read the target from a GitHub Actions job; anything given explicitly wins.

        Outside Actions — Jenkins building a GitHub pull request, say — pass the
        repository and the commit explicitly; ``GITHUB_API_URL`` names a GitHub
        Enterprise server.
        """
        event_name = env.get("GITHUB_EVENT_NAME", "")
        event = _event(env.get("GITHUB_EVENT_PATH"))
        pull = event.get("pull_request") if event_name.startswith("pull_request") else None
        pull = pull if isinstance(pull, dict) else None

        repo = (repository or env.get("GITHUB_REPOSITORY") or "").strip()
        if not repo:
            raise ConfigurationError(
                "--github needs the repository: run inside GitHub Actions, or pass "
                "--repo OWNER/NAME"
            )
        if not _REPOSITORY.match(repo):
            raise ConfigurationError(f"{repo!r} is not a GitHub repository; write it OWNER/NAME")

        head = (sha or _get(pull, "head", "sha") or env.get("GITHUB_SHA") or "").strip()
        if not head:
            raise ConfigurationError(
                "--github needs the commit to report on: run inside GitHub Actions, or pass --sha"
            )
        if not _SHA.match(head):
            raise ConfigurationError(f"{head!r} is not a commit SHA")

        number = pull_request
        if number is None and pull is not None and isinstance(pull.get("number"), int):
            number = int(pull["number"])

        head_repo = _get(pull, "head", "repo", "full_name")
        base_repo = _get(pull, "base", "repo", "full_name") or repo
        # A fork whose repository has since been deleted has no head repo at all.
        from_fork = event_name == "pull_request" and pull is not None and head_repo != base_repo

        summary = env.get("GITHUB_STEP_SUMMARY", "").strip()
        return cls(
            api_url=(env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/"),
            repository=repo,
            sha=head,
            pull_request=number,
            from_fork=from_fork,
            summary_path=Path(summary) if summary else None,
        )


def _event(path: str | None) -> dict[str, Any]:
    """The event payload Actions wrote for this job, or nothing."""
    if not path:
        return {}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _get(data: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


class GitHub:
    """The two GitHub REST calls a gate needs, and nothing else."""

    def __init__(
        self,
        target: GitHubTarget,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.target = target
        self._client = httpx.Client(
            base_url=target.api_url,
            timeout=timeout,
            transport=transport,
            headers={
                "authorization": f"Bearer {token}",
                "accept": "application/vnd.github+json",
                "x-github-api-version": "2022-11-28",
                "user-agent": USER_AGENT,
            },
        )

    def close(self) -> None:
        self._client.close()

    def set_status(self, *, state: str, description: str, target_url: str, context: str) -> None:
        """Create the commit status. GitHub keeps the newest per ``context``."""
        what = f"setting the {context} status on {self.target.repository}@{self.target.sha[:12]}"
        response = send(
            self._client,
            "POST",
            f"/repos/{self.target.repository}/statuses/{self.target.sha}",
            what=what,
            json={
                "state": state,
                "description": description,
                "target_url": target_url,
                "context": context,
            },
        )
        if response.status_code >= 400:
            raise explain(response, what=what, hints=_STATUS_HINTS)

    def upsert_comment(self, *, marker: str, body: str) -> str:
        """Update this gate's comment on the pull request, or leave one. ``created``/``updated``.

        The comment is found by its marker. One written by a bot account — what
        ``GITHUB_TOKEN`` writes as — is preferred, so a person who quotes the
        marker cannot make the gate rewrite their comment; if editing is
        refused anyway, a new comment is left instead.
        """
        number = self.target.pull_request
        if number is None:  # pragma: no cover - GitHubCheck only calls this for a pull request
            raise IntegrationError("there is no pull request to comment on")
        issue = f"/repos/{self.target.repository}/issues"
        existing = self._find_comment(issue, number, marker)
        if existing is not None:
            what = f"updating the comment on pull request #{number}"
            response = send(
                self._client,
                "PATCH",
                f"{issue}/comments/{existing}",
                what=what,
                json={"body": body},
            )
            if response.status_code < 400:
                return "updated"
            if response.status_code not in (403, 404):
                raise explain(response, what=what, hints=_COMMENT_HINTS)
        what = f"commenting on pull request #{number}"
        response = send(
            self._client, "POST", f"{issue}/{number}/comments", what=what, json={"body": body}
        )
        if response.status_code >= 400:
            raise explain(response, what=what, hints=_COMMENT_HINTS)
        return "created"

    def _find_comment(self, issue: str, number: int, marker: str) -> int | None:
        found: list[tuple[bool, int]] = []
        what = f"reading the comments on pull request #{number}"
        for page in range(1, _COMMENT_PAGES + 1):
            response = send(
                self._client,
                "GET",
                f"{issue}/{number}/comments",
                what=what,
                params={"per_page": 100, "page": page},
            )
            if response.status_code >= 400:
                raise explain(response, what=what, hints=_COMMENT_HINTS)
            comments = response.json()
            if not isinstance(comments, list):
                break
            for comment in comments:
                if isinstance(comment, dict) and marker in str(comment.get("body") or ""):
                    by_bot = _get(comment, "user", "type") == "Bot"
                    found.append((by_bot, int(comment["id"])))
            if len(comments) < 100:
                break
        if not found:
            return None
        bots = [comment_id for by_bot, comment_id in found if by_bot]
        return (bots or [comment_id for _, comment_id in found])[-1]


class GitHubCheck:
    """Posts a verdict to GitHub: the status, the job summary, and the comment if asked."""

    def __init__(self, target: GitHubTarget, github: GitHub) -> None:
        self.target = target
        self.github = github

    def close(self) -> None:
        self.github.close()

    def post(
        self,
        result: GateResult,
        *,
        context: str,
        dashboard_url: str,
        comment: bool,
        final: bool,
    ) -> list[str]:
        """Post ``result``; lines saying what was done, for the log.

        ``final`` is false for the *pending* status set while waiting for a run
        to finish: it changes the status only, so a pull request is not sent a
        comment that will be stale within minutes.
        """
        notes: list[str] = []
        state = _STATES[result.verdict]
        try:
            self.github.set_status(
                state=state,
                description=report.description(result),
                target_url=report.run_url(dashboard_url, result.run_id),
                context=context,
            )
            notes.append(f"GitHub status {context}: {state} on {self.target.sha[:12]}")
        except IntegrationError as exc:
            if not self._fork_refused(exc):
                raise
            notes.append(
                "GitHub refused the status: this pull request comes from a fork, and GitHub "
                "gives its workflows a read-only token. This job's own result is the check."
            )
            comment = False
        if not final:
            return notes

        text = report.markdown(result, context=context, dashboard_url=dashboard_url)
        if self.target.summary_path is not None:
            try:
                with self.target.summary_path.open("a", encoding="utf-8") as handle:
                    handle.write(text + "\n")
                notes.append("GitHub job summary written")
            except OSError as exc:
                notes.append(f"the job summary could not be written: {exc}")
        if comment:
            if self.target.pull_request is None:
                notes.append("not a pull request, so no comment was left")
            else:
                try:
                    done = self.github.upsert_comment(marker=report.marker(context), body=text)
                except IntegrationError as exc:
                    if not self._fork_refused(exc):
                        raise
                    notes.append("GitHub refused the comment: this pull request comes from a fork")
                else:
                    notes.append(f"GitHub comment {done} on #{self.target.pull_request}")
        return notes

    def _fork_refused(self, error: IntegrationError) -> bool:
        return self.target.from_fork and error.detail.get("status") == 403
