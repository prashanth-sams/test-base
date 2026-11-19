"""GitLab: an external commit status on the pipeline, and one merge request note kept current.

**The token.** Setting a commit status and writing a note are API calls that
``CI_JOB_TOKEN`` is not allowed to make, so they need a project access token
(or a personal one) with the ``api`` scope and at least the Developer role,
kept in a masked CI/CD variable — ``GITLAB_TOKEN`` by default. Without one, a
gate still blocks a merge request the way every GitLab job does: the job fails,
the pipeline fails, and "Pipelines must succeed" holds the merge.

**The pipeline.** Inside GitLab CI the status names ``CI_PIPELINE_ID``, so it is
filed under the pipeline that ran the tests — shown beside its jobs and counted
in its result — rather than under a pipeline of its own.

**Posting twice.** GitLab refuses to move a status into the state it is already
in (``Cannot transition status via :enqueue from :pending``). Waiting for a run
posts the same state more than once, so that one refusal is not an error.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from test_base.checks import report
from test_base.checks._http import USER_AGENT, explain, send
from test_base.domain.gates import GateResult, GateVerdict
from test_base.errors import ConfigurationError, IntegrationError

__all__ = ["GitLab", "GitLabCheck", "GitLabTarget"]

_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")

#: How many pages of a merge request's notes are searched for this gate's.
_NOTE_PAGES = 10

_STATES = {
    GateVerdict.PASSED: "success",
    GateVerdict.FAILED: "failed",
    # "running", not "pending": GitLab's pending means not started yet, and
    # this is a run that is under way.
    GateVerdict.PENDING: "running",
}

_STATUS_HINTS = {
    401: "GitLab did not accept the token in the GitLab token variable.",
    403: "The token cannot set commit statuses: it needs the `api` scope and at least the "
    "Developer role. CI_JOB_TOKEN cannot do this; use a project access token.",
    404: "GitLab found no such project or commit, or the token cannot see it.",
}
_NOTE_HINTS = {
    401: _STATUS_HINTS[401],
    403: "The token cannot comment on merge requests: it needs the `api` scope.",
    404: "GitLab found no such merge request, or the token cannot see it.",
}


def _number(value: str | None) -> int | None:
    text = (value or "").strip()
    return int(text) if text.isdigit() else None


@dataclass(frozen=True, slots=True)
class GitLabTarget:
    """Where a verdict goes on GitLab: which project, commit, merge request and pipeline."""

    api_url: str
    project: str
    sha: str
    merge_request: int | None = None
    pipeline_id: int | None = None

    @classmethod
    def from_environment(
        cls,
        env: Mapping[str, str],
        *,
        project: str | None = None,
        sha: str | None = None,
        merge_request: int | None = None,
    ) -> GitLabTarget:
        """Read the target from a GitLab CI job; anything given explicitly wins.

        Outside GitLab CI pass the project (its id, or ``group/name``) and the
        commit; ``CI_API_V4_URL`` names a self-managed GitLab.
        """
        server = env.get("CI_SERVER_URL", "").rstrip("/")
        api_url = env.get("CI_API_V4_URL") or (f"{server}/api/v4" if server else "")
        name = (project or env.get("CI_PROJECT_ID") or "").strip()
        if not name:
            raise ConfigurationError(
                "--gitlab needs the project: run inside GitLab CI, or pass --repo with the "
                "project's id or path"
            )
        commit = (sha or env.get("CI_COMMIT_SHA") or "").strip()
        if not commit:
            raise ConfigurationError(
                "--gitlab needs the commit to report on: run inside GitLab CI, or pass --sha"
            )
        if not _SHA.match(commit):
            raise ConfigurationError(f"{commit!r} is not a commit SHA")
        # A status for some other commit belongs to that commit's pipeline, not this one.
        same_commit = commit == env.get("CI_COMMIT_SHA", "").strip()
        return cls(
            api_url=(api_url or "https://gitlab.com/api/v4").rstrip("/"),
            project=name,
            sha=commit,
            merge_request=(
                merge_request
                if merge_request is not None
                else _number(env.get("CI_MERGE_REQUEST_IID"))
            ),
            pipeline_id=_number(env.get("CI_PIPELINE_ID")) if same_commit else None,
        )


class GitLab:
    """The GitLab REST calls a gate needs, and nothing else."""

    def __init__(
        self,
        target: GitLabTarget,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.target = target
        self._project = f"/projects/{quote(target.project, safe='')}"
        self._client = httpx.Client(
            base_url=target.api_url,
            timeout=timeout,
            transport=transport,
            headers={"private-token": token, "user-agent": USER_AGENT},
        )

    def close(self) -> None:
        self._client.close()

    def set_status(self, *, state: str, description: str, target_url: str, name: str) -> None:
        """Set the commit status named ``name``."""
        what = f"setting the {name} status on {self.target.project}@{self.target.sha[:12]}"
        body: dict[str, object] = {
            "state": state,
            "name": name,
            "description": description,
            "target_url": target_url,
        }
        if self.target.pipeline_id is not None:
            body["pipeline_id"] = self.target.pipeline_id
        response = send(
            self._client,
            "POST",
            f"{self._project}/statuses/{self.target.sha}",
            what=what,
            json=body,
        )
        if response.status_code == 400 and "cannot transition status" in response.text.lower():
            return
        if response.status_code >= 400:
            raise explain(response, what=what, hints=_STATUS_HINTS)

    def upsert_note(self, *, marker: str, body: str) -> str:
        """Update this gate's note on the merge request, or leave one. ``created``/``updated``.

        Only a note written by the token's own user is updated, so quoting the
        marker in a comment of your own cannot make the gate overwrite it.
        """
        iid = self.target.merge_request
        if iid is None:  # pragma: no cover - GitLabCheck only calls this for a merge request
            raise IntegrationError("there is no merge request to comment on")
        notes = f"{self._project}/merge_requests/{iid}/notes"
        existing = self._find_note(notes, iid, marker)
        if existing is not None:
            what = f"updating the note on merge request !{iid}"
            response = send(
                self._client, "PUT", f"{notes}/{existing}", what=what, json={"body": body}
            )
            if response.status_code >= 400:
                raise explain(response, what=what, hints=_NOTE_HINTS)
            return "updated"
        what = f"commenting on merge request !{iid}"
        response = send(self._client, "POST", notes, what=what, json={"body": body})
        if response.status_code >= 400:
            raise explain(response, what=what, hints=_NOTE_HINTS)
        return "created"

    def _me(self) -> int | None:
        """The token's own user id, when GitLab will say."""
        try:
            response = send(self._client, "GET", "/user", what="reading the token's user")
        except IntegrationError:
            return None
        if response.status_code >= 400:
            return None
        payload = response.json()
        return int(payload["id"]) if isinstance(payload, dict) and "id" in payload else None

    def _find_note(self, notes: str, iid: int, marker: str) -> int | None:
        me = self._me()
        found: int | None = None
        what = f"reading the notes on merge request !{iid}"
        for page in range(1, _NOTE_PAGES + 1):
            response = send(
                self._client,
                "GET",
                notes,
                what=what,
                params={"per_page": 100, "page": page, "sort": "asc", "order_by": "created_at"},
            )
            if response.status_code >= 400:
                raise explain(response, what=what, hints=_NOTE_HINTS)
            page_notes = response.json()
            if not isinstance(page_notes, list):
                break
            for note in page_notes:
                if not isinstance(note, dict) or marker not in str(note.get("body") or ""):
                    continue
                author = note.get("author")
                author_id = author.get("id") if isinstance(author, dict) else None
                if me is None or author_id == me:
                    found = int(note["id"])
            if len(page_notes) < 100:
                break
        return found


class GitLabCheck:
    """Posts a verdict to GitLab: the commit status, and the merge request note if asked."""

    def __init__(self, target: GitLabTarget, gitlab: GitLab) -> None:
        self.target = target
        self.gitlab = gitlab

    def close(self) -> None:
        self.gitlab.close()

    def post(
        self,
        result: GateResult,
        *,
        context: str,
        dashboard_url: str,
        comment: bool,
        final: bool,
    ) -> list[str]:
        """Post ``result``; lines saying what was done, for the log."""
        state = _STATES[result.verdict]
        self.gitlab.set_status(
            state=state,
            description=report.description(result),
            target_url=report.run_url(dashboard_url, result.run_id),
            name=context,
        )
        notes = [f"GitLab status {context}: {state} on {self.target.sha[:12]}"]
        if not final or not comment:
            return notes
        if self.target.merge_request is None:
            notes.append("not a merge request pipeline, so no note was left")
            return notes
        text = report.markdown(result, context=context, dashboard_url=dashboard_url)
        done = self.gitlab.upsert_note(marker=report.marker(context), body=text)
        notes.append(f"GitLab note {done} on !{self.target.merge_request}")
        return notes
