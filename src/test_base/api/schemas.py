"""Request and response bodies for ``/api/v1``.

These are the *public* contract — separate from the canonical domain models they
wrap, and separate again from the ORM (ADR-0001 D3). Responses mostly re-export
domain models unchanged; requests are their own thing, because what a publisher
is allowed to *send* is a much smaller surface than what Test Base *stores*. You
cannot, for instance, post a run's counts: they are derived, and accepting them
would create two sources of truth for the number on the front page.

Every model forbids unknown fields. A publisher with a typo in a field name gets
a 422 naming the field rather than a silently ignored value and a wrong dashboard.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from test_base.domain.access import Role, project_pattern
from test_base.domain.events import DomainEvent
from test_base.domain.failures import TriageStatus
from test_base.domain.models import (
    Artifact,
    ArtifactKind,
    ImportResult,
    Project,
    RunContext,
    RunCounts,
    RunSummary,
    ShardRef,
    TestRun,
    TestType,
    TriggerType,
    utcnow,
)
from test_base.domain.status import RunStatus
from test_base.version import SCHEMA_VERSION, __version__

__all__ = [
    "ArtifactResponse",
    "CreateRunRequest",
    "ErrorResponse",
    "EventsRequest",
    "EventsResponse",
    "FinishRunRequest",
    "GrantRequest",
    "HealthResponse",
    "ImportResponse",
    "ProjectListResponse",
    "PruneRequest",
    "PruneResponse",
    "RetentionSettingsResponse",
    "RunListResponse",
    "ServerDatabase",
    "ServerInfoResponse",
    "SessionRequest",
    "TokenRequest",
]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


class _Response(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------ requests


class CreateRunRequest(_Request):
    """``POST /api/v1/runs``.

    ``run_id`` is optional and, when supplied, makes the call idempotent: a CI
    step that is retried announces the same run rather than creating a second.
    Publishers that can generate a UUID should always send one.
    """

    project_key: Annotated[str, Field(min_length=1, max_length=120)]
    run_id: uuid.UUID | None = None
    name: str | None = None
    team: str | None = None
    component: str | None = None
    test_type: TestType = TestType.OTHER
    trigger: TriggerType = TriggerType.UNKNOWN
    context: RunContext = Field(default_factory=RunContext)
    tags: list[str] = Field(default_factory=list, max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)
    expected_tests: int | None = Field(
        default=None, ge=0, description="Collected test count, if known before execution."
    )
    started: bool = Field(
        default=True, description="False to open the run as queued rather than running."
    )
    run_key: str | None = Field(
        default=None,
        max_length=512,
        description="Name of the CI run, e.g. $GITHUB_RUN_ID, instead of run_id: every "
        "publisher sending the same key and project opens the same run.",
    )
    shard: ShardRef | None = Field(
        default=None,
        description="Which slice of a sharded run this publisher is; the run then stays open "
        "until every shard has finished.",
    )


class EventsRequest(_Request):
    """``POST /api/v1/runs/{run_id}/events``.

    Send ``sequence: 0`` on every event to have the server allocate a contiguous
    block; send your own monotonic numbers if you want gap detection, which you
    probably do for a long-running suite.
    """

    events: Annotated[list[DomainEvent], Field(min_length=1, max_length=5000)]


class FinishRunRequest(_Request):
    """``POST /api/v1/runs/{run_id}/finish``.

    ``status`` is advisory and only honoured for ``cancelled``; every other
    outcome is folded from the results that were actually reported.
    """

    finished_at: AwareDatetime | None = None
    status: RunStatus | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)
    shard: ShardRef | None = Field(
        default=None,
        description="Finish one shard rather than the run. Without it the whole run closes, "
        "including shards that never reported.",
    )


# ----------------------------------------------------------------- responses


class ImportResponse(_Response):
    """``POST /api/v1/imports``.

    Deliberately verbose: which adapter was chosen and how confident detection
    was are the first two questions asked when an import produces a surprise.
    """

    result: ImportResult


class RunListResponse(_Response):
    runs: list[RunSummary]
    total: int
    limit: int
    offset: int


class ProjectListResponse(_Response):
    projects: list[Project]


class EventsResponse(_Response):
    """What applying a batch did.

    ``ignored`` is how a publisher confirms idempotency worked: repost a batch
    and every event comes back ignored, with the counts unchanged.
    """

    run_id: uuid.UUID
    applied: int
    ignored: int
    created_run: bool
    counts: RunCounts
    status: RunStatus


class ArtifactResponse(_Response):
    artifact: Artifact
    deduplicated: bool = Field(
        default=False, description="True when identical content was already stored."
    )


class RunResponse(_Response):
    run: TestRun


class ArtifactListResponse(_Response):
    artifacts: list[Artifact]


class ErrorResponse(_Response):
    """The single error shape every failing endpoint returns."""

    error: str = Field(description="Stable machine-readable code, e.g. `unknown_format`.")
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)


class AdapterInfo(_Response):
    """One row of ``GET /api/v1/adapters``.

    Extra keys from an adapter's ``describe()`` are ignored rather than rejected:
    a third-party adapter is entitled to describe itself with fields this build
    has never heard of, and refusing the whole listing over one of them would
    make an unrelated plugin able to break the endpoint.
    """

    model_config = ConfigDict(extra="ignore")

    name: str
    display_name: str = ""
    description: str = ""
    priority: int = 0
    extensions: list[str] = Field(default_factory=list)
    content_types: list[str] = Field(default_factory=list)


class AdapterListResponse(_Response):
    adapters: list[AdapterInfo]


class HealthResponse(_Response):
    """``GET /healthz`` — cheap enough for a container healthcheck every 10s."""

    status: str = "ok"
    version: str = __version__
    schema_version: int = SCHEMA_VERSION
    database: str = "ok"
    workspace_id: uuid.UUID | None = None
    live_subscribers: int = 0
    time: AwareDatetime = Field(default_factory=utcnow)


class ServerDatabase(_Response):
    """The database this server writes to."""

    backend: str = Field(description="`sqlite` or `postgresql`.")
    label: str = Field(description="`SQLite` or `PostgreSQL`, for display.")
    server: str | None = Field(
        default=None,
        description="Engine and version, such as `PostgreSQL 16.4`. Administrators only.",
    )
    location: str | None = Field(
        default=None,
        description="The SQLite file, or the PostgreSQL URL without driver or password. "
        "Administrators only.",
    )


class ServerInfoResponse(_Response):
    """``GET /api/v1/server`` — what this server runs on, for Settings and Help.

    Which kind of database is no secret; where it lives is. A host name, a
    database user and a home directory in a path are a small map of the
    infrastructure, so those fields are filled for administrators only
    (:func:`test_base.api.deps.is_admin`) and are ``null`` for everyone else.
    """

    admin: bool = Field(description="Whether this caller may see the details.")
    auth_enabled: bool = Field(
        description="Whether publishing needs a token. No secret: an unauthenticated POST "
        "answers the same question with a 401."
    )
    version: str = Field(default=__version__, description="The Test Base version.")
    database: ServerDatabase
    artifacts_dir: str | None = Field(default=None, description="Administrators only.")
    settings_file: str | None = Field(
        default=None,
        description="The settings file `test-base init` saved, when there is one. "
        "Administrators only.",
    )


ARTIFACT_KINDS = [kind.value for kind in ArtifactKind]


# ----------------------------------------------------------------- retention


class RetentionSettingsResponse(_Response):
    """What the dashboard needs to draw the retention panel.

    ``admin`` is about *this caller*, not about the server: it answers "may the
    person holding this page delete anything", which is the only question the UI
    can act on. A dashboard that drew a delete button and then got a 403 would be
    worse than one that never drew it.
    """

    admin: bool = Field(description="Whether this caller may run a prune.")
    retention_days: int | None = Field(
        default=None, description="The configured default cutoff, if any."
    )
    min_runs: int = Field(description="Runs always kept per project.")
    grace_hours: float = Field(description="How long a new artifact blob is protected.")
    units: dict[str, int] = Field(description="The duration grammar, in hours per unit.")


class PruneRequest(_Request):
    """A cutoff, expressed the way the caller prefers.

    Exactly one of ``older_than`` and ``before``. ``confirm`` is required for the
    destructive endpoint and ignored by the preview: an API that deletes a year
    of history on a request a client sent by accident is an API with one field
    missing.
    """

    older_than: str | None = Field(
        default=None,
        description="A duration: 90d, 6m, 2w, 1y, 12h, or a bare number of days.",
    )
    before: AwareDatetime | None = Field(
        default=None, description="An absolute cutoff. Runs at or before it are removed."
    )
    keep_min: int | None = Field(
        default=None, ge=0, description="Runs kept per project. Defaults to the server setting."
    )
    project_keys: list[str] = Field(default_factory=list, description="Restrict to these projects.")
    by_import_date: bool = Field(
        default=False, description="Cut on when the run was imported, not when it ran."
    )
    include_unfinished: bool = Field(
        default=False, description="Also remove queued and running runs past the cutoff."
    )
    confirm: bool = Field(default=False, description="Required by the destructive endpoint.")


class PruneResponse(_Response):
    """What a prune did, or — when ``dry_run`` — what it would do."""

    dry_run: bool
    cutoff: AwareDatetime
    runs: int
    rows: int
    deleted: dict[str, int]
    blobs_unlinked: int
    blobs_retained: int
    bytes_freed: int
    skipped_live: int
    protected: int
    batches: int
    vacuumed: bool = Field(
        default=False,
        description=(
            "Always false over HTTP. VACUUM rewrites the whole database behind an "
            "exclusive lock, which is not something a web request should start; run "
            "`test-base prune --vacuum` on the host to reclaim the file space."
        ),
    )
    by_project: dict[str, int]
    oldest: AwareDatetime | None = None
    newest: AwareDatetime | None = None


# ------------------------------------------------------------------ triage


class TriageRequest(_Request):
    """``PATCH /api/v1/failures/{fingerprint}``.

    Only the fields present change. ``null`` or an empty string clears
    ``owner``, ``issue_url`` and ``note``; ``status`` cannot be cleared, only
    set — ``untriaged`` is how to take a verdict back.
    """

    status: TriageStatus | None = None
    owner: Annotated[str, Field(max_length=120)] | None = None
    issue_url: Annotated[str, Field(max_length=2048)] | None = None
    note: Annotated[str, Field(max_length=4000)] | None = None

    @field_validator("status", mode="before")
    @classmethod
    def _settable(cls, value: object) -> object:
        # Sent as null, it would be a verdict that changes nothing yet still
        # stamps the group as triaged just now.
        if value is None:
            raise ValueError("status cannot be cleared; set it to untriaged instead")
        return value

    @field_validator("owner", "issue_url", "note", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("issue_url")
    @classmethod
    def _web_link(cls, value: str | None) -> str | None:
        # A link the dashboard renders as an <a href>: only http(s), so a
        # `javascript:` URL can never become one.
        if value and not value.lower().startswith(("http://", "https://")):
            raise ValueError("issue_url must be an http:// or https:// link")
        return value or None


# ------------------------------------------------------------------- tokens


class TokenRequest(_Request):
    """``POST /api/v1/tokens`` — issue a stored token (ADR-0006 D2).

    With no ``roles`` the token may publish and triage, which is what a token
    could always do; with ``admin`` it may do everything. ``roles`` and
    ``projects`` combine: every role on every project pattern listed.
    """

    name: Annotated[str, Field(min_length=1, max_length=120)]
    admin: bool = False
    roles: list[Role] = Field(
        default_factory=list,
        description="read, publish, triage or maintain. Empty means publish and triage.",
    )
    projects: list[str] = Field(
        default_factory=list,
        description="Project keys or prefixes ending in * (payments-*). Empty means every project.",
    )
    expires_in: str | None = Field(
        default=None,
        description="How long until it stops working: 12h, 90d, 2w, 6m, 1y. Empty: never.",
    )

    @field_validator("projects")
    @classmethod
    def _patterns(cls, value: list[str]) -> list[str]:
        return [project_pattern(item) for item in value]


class SessionRequest(_Request):
    """``POST /api/v1/session`` — sign in to the dashboard with a token (ADR-0006 D10)."""

    token: Annotated[str, Field(min_length=1, max_length=512)]


class GrantRequest(_Request):
    """``POST /api/v1/access`` — grant a person or a group a role on some projects."""

    subject: Annotated[str, Field(min_length=6, max_length=330)] = Field(
        description="user:<login> as the proxy names them, or group:<name>."
    )
    role: Role
    project: str = Field(
        default="*", description="A project key, a prefix ending in * (payments-*), or *."
    )

    @field_validator("project")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return project_pattern(value)
