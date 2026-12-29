"""Storage interfaces.

The shipped implementation is SQLite plus a local filesystem (ADR-0001 D4). These
protocols are the seam where PostgreSQL, S3-compatible object storage and a real
message bus will land, and the reason nothing above them has to change when they
do. ``docs/scaling.md`` maps each protocol to what would implement it.

Everything is scoped by ``workspace_id``, including in the open-source edition
that only ever creates one workspace.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import IO, Any, Literal, Protocol, runtime_checkable

from test_base.domain.access import AuditEntry
from test_base.domain.events import DomainEvent
from test_base.domain.gates import GateRules, ProjectGate
from test_base.domain.models import (
    Artifact,
    FailureGroupDetail,
    FailureGroupList,
    FailureGroupSummary,
    FailureTriage,
    OverviewSnapshot,
    ParserWarning,
    Project,
    RunComparison,
    RunDetail,
    RunSummary,
    TestDetail,
    TestRun,
    Workspace,
)
from test_base.domain.status import RunStatus

__all__ = [
    "ArtifactStore",
    "ArtifactSweep",
    "AuditQuery",
    "AuditRecord",
    "AuditRepository",
    "EventBus",
    "EventRepository",
    "GateRepository",
    "GrantRepository",
    "OverviewWindow",
    "RunFilter",
    "RunRepository",
    "SessionRepository",
    "StoredArtifact",
    "StoredGrant",
    "StoredSession",
    "StoredToken",
    "TokenRepository",
    "UnitOfWork",
    "WriteResult",
]


@dataclass(slots=True)
class RunFilter:
    """The facets every run listing supports.

    One object rather than a dozen keyword arguments, because exactly the same
    filter is applied by the REST layer and the demo seeder, and a new facet
    should be one field in one place.
    """

    workspace_id: uuid.UUID | None = None
    project_keys: Sequence[str] = ()
    teams: Sequence[str] = ()
    components: Sequence[str] = ()
    test_types: Sequence[str] = ()
    environments: Sequence[str] = ()
    branches: Sequence[str] = ()
    statuses: Sequence[RunStatus] = ()
    tags: Sequence[str] = ()
    search: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    live_only: bool = False
    limit: int = 50
    offset: int = 0

    def cache_key(self) -> str:
        """A stable string for this filter, for future caching layers."""
        parts = [
            str(self.workspace_id),
            ",".join(sorted(self.project_keys)),
            ",".join(sorted(self.teams)),
            ",".join(sorted(self.components)),
            ",".join(sorted(self.test_types)),
            ",".join(sorted(self.environments)),
            ",".join(sorted(self.branches)),
            ",".join(sorted(str(status) for status in self.statuses)),
            ",".join(sorted(self.tags)),
            self.search or "",
            self.since.isoformat() if self.since else "",
            self.until.isoformat() if self.until else "",
            str(self.live_only),
            f"{self.limit}:{self.offset}",
        ]
        return "|".join(parts)


@dataclass(frozen=True, slots=True)
class OverviewWindow:
    """The stretch of time an overview covers.

    Either a length ending now — the dashboard's 1h … 90d — or a fixed range.
    ``since`` alone is a range that ends now and keeps growing; ``until``
    alone is ``length`` ending there. Frozen, so it can key a shared
    computation (``test_base.service.coalesce``): two requests for the same
    window are the same question.
    """

    length: timedelta = timedelta(days=30)
    since: datetime | None = None
    until: datetime | None = None

    def bounds(self, now: datetime) -> tuple[datetime, datetime]:
        """The window's first and last instant, for a clock reading ``now``."""
        end = self.until if self.until is not None else now
        start = self.since if self.since is not None else end - self.length
        return start, end


@dataclass(slots=True)
class WriteResult:
    """What applying a batch of events changed.

    ``ignored`` is the idempotency signal: a replayed batch comes back with
    ``applied == 0`` and ``ignored == len(batch)``, and no counts move.
    """

    run_id: uuid.UUID
    applied: int = 0
    ignored: int = 0
    created_run: bool = False
    suites_touched: int = 0
    tests_touched: int = 0
    attempts_created: int = 0
    emitted: list[DomainEvent] = field(default_factory=list)


@dataclass(slots=True)
class StoredArtifact:
    """The result of putting bytes into the artifact store."""

    sha256: str
    size_bytes: int
    path: str
    created: bool


@dataclass(slots=True)
class ArtifactSweep:
    """What a garbage-collection pass over the blob store did.

    ``retained`` counts digests that were candidates but survived, either
    because a row still points at them — content addressing means one blob can
    back rows in many runs — or because they were written inside the grace
    window and an uncommitted import may still be about to claim them.
    """

    unlinked: int = 0
    bytes_freed: int = 0
    retained: int = 0

    def __add__(self, other: ArtifactSweep) -> ArtifactSweep:
        return ArtifactSweep(
            unlinked=self.unlinked + other.unlinked,
            bytes_freed=self.bytes_freed + other.bytes_freed,
            retained=self.retained + other.retained,
        )


@dataclass(slots=True)
class StoredToken:
    """A row of the token store (ADR-0006 D2): everything but the token itself."""

    id: str
    name: str
    token_hash: str
    created_at: datetime
    created_by: str | None = None
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    revoked_by: str | None = None
    last_used_at: datetime | None = None

    def state(self, now: datetime) -> Literal["active", "expired", "revoked"]:
        """``active``, ``expired`` or ``revoked`` — revoked wins over expired."""
        if self.revoked_at is not None:
            return "revoked"
        if self.expires_at is not None and self.expires_at <= now:
            return "expired"
        return "active"


@dataclass(slots=True)
class StoredSession:
    """A dashboard sign-in (ADR-0006 D10). ``id`` is a SHA-256 of the cookie's value."""

    id: str
    principal_id: str
    created_at: datetime
    expires_at: datetime
    ended_at: datetime | None = None
    client: str | None = None
    user_agent: str | None = None

    def live(self, now: datetime) -> bool:
        return self.ended_at is None and self.expires_at > now


@dataclass(slots=True)
class StoredGrant:
    """One role on one project pattern, for a token, a person or a group (ADR-0006 D7)."""

    subject: str
    role: str
    project: str
    created_at: datetime | None = None
    created_by: str | None = None


@dataclass(slots=True)
class AuditRecord:
    """What a service hands the audit log: one action, and who took it (ADR-0006 D4)."""

    action: str
    actor_id: str
    actor_name: str
    via: str
    project_key: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    changes: Mapping[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    client: str | None = None
    user_agent: str | None = None
    at: datetime | None = None


@dataclass(slots=True)
class AuditQuery:
    """Which audit entries to read. Every filter is optional; ``before`` is the cursor."""

    workspace_id: uuid.UUID
    since: datetime | None = None
    until: datetime | None = None
    actor: str | None = None
    actions: Sequence[str] = ()
    project_key: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    before: int | None = None
    limit: int = 100


@runtime_checkable
class RunRepository(Protocol):
    """Reads and writes runs, suites, tests and attempts."""

    def ensure_workspace(self, slug: str, name: str) -> Workspace: ...

    def get_workspace(self, workspace_id: uuid.UUID) -> Workspace | None: ...

    def ensure_project(self, workspace_id: uuid.UUID, key: str, **fields: Any) -> Project: ...

    def list_projects(self, workspace_id: uuid.UUID) -> list[Project]: ...

    def get_run(self, run_id: uuid.UUID) -> TestRun | None: ...

    def get_run_detail(self, run_id: uuid.UUID, *, comparison: bool = True) -> RunDetail | None: ...

    def list_runs(self, run_filter: RunFilter) -> list[RunSummary]: ...

    def count_runs(self, run_filter: RunFilter) -> int: ...

    def overview(
        self,
        workspace_id: uuid.UUID,
        *,
        window_days: int = 30,
        window: OverviewWindow | None = None,
    ) -> OverviewSnapshot: ...

    def get_test_detail(
        self, test_id: uuid.UUID, *, workspace_id: uuid.UUID, history: int = 30
    ) -> TestDetail | None: ...

    def compare_run(
        self,
        run_id: uuid.UUID,
        *,
        baseline_branch: str | None = None,
        finished_only: bool = False,
    ) -> RunComparison | None:
        """Measure a run against the newest earlier comparable run.

        ``baseline_branch`` looks for that run on another branch — a pull
        request's against ``main`` — instead of the run's own. ``finished_only``
        passes over runs still in flight or cancelled: half a baseline's
        failures compared as if they were all of them is a wrong answer, which
        a quality gate cannot afford to give.
        """
        ...

    def facets(self, workspace_id: uuid.UUID) -> dict[str, list[str]]: ...

    def annotate_run(
        self,
        run_id: uuid.UUID,
        *,
        source_adapter: str | None = None,
        warnings: Sequence[ParserWarning] | None = None,
        name: str | None = None,
    ) -> None:
        """Attach import-time facts to a run that the event stream cannot carry.

        Which adapter parsed the file, and what it could not represent exactly,
        are properties of *this import* rather than of the test run itself, so
        they arrive after the events have been folded. Passing ``None`` for a
        field leaves it untouched; warnings are appended, not replaced, because
        one run can be built from several imported shards.
        """
        ...


@runtime_checkable
class EventRepository(Protocol):
    """The append-only event log, and the fold that turns it into rows.

    :meth:`apply_events` is the only write path in the system. It must be atomic
    and idempotent: re-applying an event already stored under the same
    ``(source, id)`` changes nothing and is counted as ignored.
    """

    def apply_events(
        self,
        events: Sequence[DomainEvent],
        *,
        idempotency_key: str | None = None,
        merge: bool = False,
        rebase: bool = False,
        refold: bool = True,
    ) -> WriteResult: ...

    def replay(self, idempotency_key: str, batch_size: int) -> WriteResult | None: ...

    def remember(self, idempotency_key: str, result: WriteResult) -> None: ...

    def refold(self, run_id: uuid.UUID) -> None: ...

    def list_events(
        self, run_id: uuid.UUID, *, after_sequence: int = 0, limit: int = 1000
    ) -> list[DomainEvent]: ...

    def next_sequence(self, run_id: uuid.UUID) -> int: ...


@runtime_checkable
class ArtifactStore(Protocol):
    """Content-addressed blob storage.

    The filesystem implementation writes ``<root>/<aa>/<bb>/<sha256>``; an S3
    implementation would use the same digest as the key, so the two are
    interchangeable without touching a caller.
    """

    def put(self, stream: IO[bytes], *, max_bytes: int) -> StoredArtifact: ...

    def open(self, sha256: str) -> IO[bytes]: ...

    def exists(self, sha256: str) -> bool: ...

    def delete(self, sha256: str) -> bool: ...

    def record(self, artifact: Artifact) -> Artifact: ...

    def list_for_run(self, run_id: uuid.UUID) -> list[Artifact]: ...

    def get(self, artifact_id: uuid.UUID) -> Artifact | None: ...

    def collect_unreferenced(
        self,
        digests: Iterable[str],
        *,
        grace_seconds: float,
        excluding_runs: Collection[uuid.UUID] = (),
        apply: bool = True,
    ) -> ArtifactSweep: ...


@runtime_checkable
class EventBus(Protocol):
    """Fan-out of applied events to live dashboard subscribers.

    In-process today (ADR-0001 D6). The ``last_event_id`` parameter is what makes
    a reconnect cheap; an implementation that cannot replay from a given id must
    say so by yielding a ``resync`` directive rather than silently skipping.
    """

    async def publish(self, workspace_id: uuid.UUID, events: Iterable[DomainEvent]) -> None: ...

    def subscribe(
        self, workspace_id: uuid.UUID, *, last_event_id: str | None = None
    ) -> AsyncIterator[Any]: ...

    @property
    def subscriber_count(self) -> int: ...


@runtime_checkable
class FailureRepository(Protocol):
    """Failure groups: read from their attempts, triaged by people."""

    def list_groups(
        self,
        run_filter: RunFilter,
        *,
        triage: Sequence[str] = (),
        search: str | None = None,
        sort: str = "recent",
    ) -> FailureGroupList: ...

    def get_group(
        self,
        fingerprint: str,
        run_filter: RunFilter,
        *,
        tests_limit: int = 50,
        occurrences_limit: int = 30,
    ) -> FailureGroupDetail | None: ...

    def triage(
        self, fingerprint: str, workspace_id: uuid.UUID, changes: Mapping[str, Any]
    ) -> FailureGroupSummary | None: ...

    def current_triage(
        self, fingerprint: str, workspace_id: uuid.UUID
    ) -> tuple[str, FailureTriage] | None: ...


@runtime_checkable
class GateRepository(Protocol):
    """Projects' quality gates. A project without one is judged by the default."""

    def get(self, workspace_id: uuid.UUID, project_key: str) -> ProjectGate | None: ...

    def list(self, workspace_id: uuid.UUID) -> list[ProjectGate]: ...

    def put(self, workspace_id: uuid.UUID, project_key: str, rules: GateRules) -> ProjectGate: ...

    def delete(self, workspace_id: uuid.UUID, project_key: str) -> bool: ...


@runtime_checkable
class TokenRepository(Protocol):
    """The token store. Revoked tokens keep their rows; nothing deletes one."""

    def add(self, workspace_id: uuid.UUID, token: StoredToken) -> StoredToken: ...

    def get(self, token_id: str) -> StoredToken | None: ...

    def by_name(self, workspace_id: uuid.UUID, name: str) -> StoredToken | None: ...

    def list(self, workspace_id: uuid.UUID) -> list[StoredToken]: ...

    def revoke(self, token_id: str, *, at: datetime, by: str | None) -> StoredToken | None: ...

    def touch(self, used: Mapping[str, datetime]) -> None: ...


@runtime_checkable
class GrantRepository(Protocol):
    """Grants, keyed by subject: ``token:<id>``, ``user:<login>`` or ``group:<name>``."""

    def add(
        self,
        workspace_id: uuid.UUID,
        subject: str,
        role: str,
        project: str,
        *,
        by: str | None = None,
    ) -> bool: ...

    def remove(self, workspace_id: uuid.UUID, subject: str, role: str, project: str) -> bool: ...

    def for_subjects(
        self, workspace_id: uuid.UUID, subjects: Collection[str]
    ) -> list[StoredGrant]: ...

    def list(self, workspace_id: uuid.UUID, *, prefix: str | None = None) -> list[StoredGrant]: ...


@runtime_checkable
class SessionRepository(Protocol):
    """Dashboard sign-ins. Ended sessions keep their rows until their expiry passes."""

    def start(self, workspace_id: uuid.UUID, session: StoredSession) -> None: ...

    def get(self, session_id: str) -> StoredSession | None: ...

    def end(self, session_id: str, *, at: datetime) -> bool: ...


@runtime_checkable
class AuditRepository(Protocol):
    """The audit log: appended to in the change's own transaction, never updated."""

    def record(self, workspace_id: uuid.UUID, record: AuditRecord) -> int: ...

    def page(self, query: AuditQuery) -> list[AuditEntry]: ...

    def has(
        self,
        workspace_id: uuid.UUID,
        *,
        actions: Collection[str],
        target_type: str,
        target_id: str,
        actor_id: str,
    ) -> bool: ...

    def count_before(self, workspace_id: uuid.UUID, cutoff: datetime) -> int: ...

    def prune(self, workspace_id: uuid.UUID, cutoff: datetime) -> int: ...


class UnitOfWork(Protocol):
    """Groups repositories into one transactional scope."""

    runs: RunRepository
    events: EventRepository
    failures: FailureRepository
    gates: GateRepository
    tokens: TokenRepository
    grants: GrantRepository
    sessions: SessionRepository
    audit: AuditRepository
    artifacts: ArtifactStore

    def __enter__(self) -> UnitOfWork: ...

    def __exit__(self, *exc: Any) -> None: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...
