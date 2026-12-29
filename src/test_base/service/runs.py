"""Live publishing — creating a run and streaming results into it.

The other half of ingestion. :mod:`test_base.service.imports` handles "here is a
finished report file"; this module handles "here is a run that is happening right
now, and here are its results as they arrive". Both end at the same
``apply_events`` call, so a live-published run and an imported one are
indistinguishable once stored — which is exactly the property that lets the
dashboard show them side by side.

Sequence numbers are the subtle part. A publisher may assign its own (and should:
it is the only way to detect a gap), but many will not bother. When a batch
arrives with sequence 0 everywhere, we allocate a contiguous block from the run's
current high-water mark inside the same transaction, so two publishers posting
concurrently cannot be given the same numbers.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import IO, Any

from test_base.domain.access import AuditAction, Caller, Role
from test_base.domain.events import (
    DomainEvent,
    EventType,
    RunFinishedData,
    RunQueuedData,
    RunStartedData,
    make_event,
)
from test_base.domain.identity import run_id_for_key
from test_base.domain.models import (
    Artifact,
    ArtifactKind,
    RunContext,
    ShardRef,
    TestRun,
    TestType,
    TriggerType,
    utcnow,
)
from test_base.domain.status import RunStatus
from test_base.errors import ConflictError, NotFoundError, ValidationError
from test_base.logging import get_logger
from test_base.service.access import require_role
from test_base.service.audit import cli_caller, note_publish, record
from test_base.service.imports import read_bounded
from test_base.service.runtime import AppContext
from test_base.storage.base import WriteResult
from test_base.storage.uow import SqlUnitOfWork

__all__ = ["ArtifactUpload", "RunService", "RunSpec"]

logger = get_logger(__name__)

#: Characters that must never reach the filesystem or a Content-Disposition
#: header, whatever a publisher calls its screenshot.
_UNSAFE_NAME = set('/\\\x00\r\n"')
_WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *{f"com{n}" for n in range(1, 10)},
    *{f"lpt{n}" for n in range(1, 10)},
}


@dataclass(slots=True)
class RunSpec:
    """What a publisher says when it opens a run."""

    project_key: str
    run_id: uuid.UUID | None = None
    name: str | None = None
    team: str | None = None
    component: str | None = None
    test_type: TestType = TestType.OTHER
    trigger: TriggerType = TriggerType.UNKNOWN
    context: RunContext | None = None
    tags: list[str] | None = None
    metadata: dict[str, Any] | None = None
    expected_tests: int | None = None
    started: bool = True
    source: str = "urn:test-base:api"
    run_key: str | None = None
    shard: ShardRef | None = None


@dataclass(slots=True)
class ArtifactUpload:
    """A file being attached to a run."""

    name: str
    stream: IO[bytes]
    kind: ArtifactKind = ArtifactKind.OTHER
    content_type: str = "application/octet-stream"
    test_id: uuid.UUID | None = None
    attempt_id: uuid.UUID | None = None
    metadata: dict[str, Any] | None = None


def _queued_projects(events: list[DomainEvent]) -> list[str]:
    """Every project the batch's ``run.queued`` events name."""
    return [
        str(event.data["project_key"])
        for event in events
        if event.type is EventType.RUN_QUEUED and event.data.get("project_key")
    ]


def _queued_project(events: list[DomainEvent]) -> str | None:
    """The project a batch that opens its own run names in its ``run.queued``."""
    named = _queued_projects(events)
    return named[0] if named else None


def safe_artifact_name(name: str) -> str:
    """Reduce a publisher-supplied filename to something safe to store and serve.

    Artifacts are stored content-addressed, so this name is only ever a *label*
    — but it is a label we put in a ``Content-Disposition`` header and show in a
    browser, so it still has to be free of separators, traversal, control
    characters and Windows device names.
    """
    cleaned = "".join(
        character for character in name.strip() if character not in _UNSAFE_NAME
    ).replace("..", "_")
    cleaned = "".join(character if character.isprintable() else "_" for character in cleaned).strip(
        ". "
    )
    if not cleaned:
        return "artifact"
    if cleaned.split(".", 1)[0].lower() in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    return cleaned[:255]


class RunService:
    """Create runs, accept events for them, close them, attach files to them.

    Every write is audited in its own transaction (ADR-0006 D5): opening a run,
    the first results each principal sends to it, and each finish. ``caller``
    is who the entries name — the request's principal over the API, the
    operating-system user for a command run on the host.
    """

    def __init__(self, context: AppContext, caller: Caller | None = None) -> None:
        self._context = context
        self._settings = context.settings
        self._caller = caller or cli_caller()

    # ------------------------------------------------------------- create

    def create_run(self, spec: RunSpec) -> TestRun:
        """Open a run and return it. Idempotent on ``run_id``.

        Re-posting the same run id returns the existing run rather than
        erroring: a retried CI step should not fail because the first attempt
        already announced the run.
        """
        require_role(self._context, self._caller, Role.PUBLISH, spec.project_key)
        run_id = self._run_id_for(spec)
        with self._context.uow_factory(read_only=True) as uow:
            existing = uow.runs.get_run(run_id)
        if existing is not None:
            # Answering with another project's run would tell this token what is
            # in it; the run's own project is what it needs.
            require_role(self._context, self._caller, Role.PUBLISH, existing.project_key)
            logger.debug("run %s already exists; returning it unchanged", run_id)
            return existing

        now = utcnow()
        events = [
            make_event(
                EventType.RUN_QUEUED,
                run_id=run_id,
                workspace_id=self._context.workspace_id,
                sequence=1,
                source=spec.source,
                time=now,
                data=RunQueuedData(
                    project_key=spec.project_key,
                    name=spec.name,
                    team=spec.team,
                    component=spec.component,
                    test_type=spec.test_type,
                    trigger=spec.trigger,
                    context=spec.context or RunContext(),
                    tags=list(spec.tags or []),
                    metadata=dict(spec.metadata or {}),
                    expected_tests=spec.expected_tests,
                    shard=spec.shard,
                ),
            )
        ]
        if spec.started:
            events.append(
                make_event(
                    EventType.RUN_STARTED,
                    run_id=run_id,
                    workspace_id=self._context.workspace_id,
                    sequence=2,
                    source=spec.source,
                    time=now,
                    data=RunStartedData(
                        started_at=now, project_key=spec.project_key, shard=spec.shard
                    ),
                )
            )

        with self._context.uow_factory() as uow:
            result = uow.events.apply_events(events)
            if result.created_run:
                self._opened(uow, run_id, spec.project_key, spec)
            uow.commit()
        if result.created_run:
            self._context.publish_memo.add((str(run_id), self._caller.principal.id))
        self._context.bus.publish_nowait(self._context.workspace_id, result.emitted)

        with self._context.uow_factory(read_only=True) as uow:
            run = uow.runs.get_run(run_id)
        if run is None:  # pragma: no cover - would mean apply_events lied
            raise ConflictError(f"run {run_id} was not created")
        logger.info("run %s opened for project %s", run_id, spec.project_key)
        return run

    def _run_id_for(self, spec: RunSpec) -> uuid.UUID:
        """The run a publisher means: its id, the id its run key derives, or a new one."""
        if spec.run_key is None:
            return spec.run_id or uuid.uuid4()
        run_key = spec.run_key.strip()
        if not run_key:
            raise ValidationError("the run key is empty")
        if spec.run_id is not None:
            raise ValidationError("give a run id or a run key, not both")
        return run_id_for_key(
            workspace=self._context.workspace_id, project=spec.project_key, run_key=run_key
        )

    def _opened(
        self, uow: SqlUnitOfWork, run_id: uuid.UUID, project_key: str, spec: RunSpec | None
    ) -> None:
        """Record ``run.opened`` in ``uow``'s transaction."""
        changes: dict[str, Any] = {}
        if spec is not None:
            context = spec.context or RunContext()
            changes = {
                key: value
                for key, value in {
                    "test_type": str(spec.test_type),
                    "branch": context.branch,
                    "commit": context.commit_sha,
                    "run_key": spec.run_key,
                    "shard": str(spec.shard) if spec.shard else None,
                }.items()
                if value is not None
            }
        record(
            uow,
            self._context.workspace_id,
            self._caller,
            AuditAction.RUN_OPENED,
            project_key=project_key,
            target_type="run",
            target_id=str(run_id),
            changes=changes,
        )

    # -------------------------------------------------------------- events

    def post_events(
        self,
        run_id: uuid.UUID,
        events: list[DomainEvent],
        *,
        idempotency_key: str | None = None,
        allow_unknown_run: bool = False,
    ) -> WriteResult:
        """Apply a batch of events to a run.

        ``allow_unknown_run`` exists for the one legitimate race: a publisher
        that posts ``run.queued`` and the first results in the same batch. Every
        other caller wants the 404, because silently inventing a run from a typo
        in a URL is how you get orphaned data.
        """
        if not events:
            raise ValidationError("no events were supplied")
        if len(events) > self._settings.max_events_per_batch:
            raise ValidationError(
                f"batch of {len(events)} events exceeds the limit of "
                f"{self._settings.max_events_per_batch}"
            )

        mismatched = {event.run_id for event in events} - {run_id}
        if mismatched:
            raise ValidationError(
                "every event in the batch must carry the run id from the URL",
                detail={"url_run_id": str(run_id), "event_run_ids": sorted(map(str, mismatched))},
            )

        workspace_id = self._context.workspace_id
        foreign = {event.workspace_id for event in events} - {workspace_id}
        if foreign:
            raise ValidationError(
                "events belong to a different workspace",
                detail={"expected": str(workspace_id)},
            )

        # Every project the batch writes to: the run's, and any a `run.queued`
        # in it names. Asked before the write lock is taken (ADR-0006 D7).
        with self._context.uow_factory(read_only=True) as uow:
            current = uow.runs.get_run(run_id)
        projects = {current.project_key} if current is not None else set()
        projects.update(_queued_projects(events))
        for project in sorted(projects):
            require_role(self._context, self._caller, Role.PUBLISH, project)

        with self._context.uow_factory() as uow:
            run = uow.runs.get_run(run_id)
            opens_run = any(event.type is EventType.RUN_QUEUED for event in events)
            if run is None and not (allow_unknown_run or opens_run):
                raise NotFoundError(f"run {run_id} does not exist")

            numbered = self._assign_sequences(uow, run_id, events)
            result = uow.events.apply_events(numbered, idempotency_key=idempotency_key)
            remember: tuple[str, str] | None = None
            owner = run.project_key if run is not None else _queued_project(events)
            if result.created_run:
                self._opened(uow, run_id, owner or "unknown", None)
                remember = (str(run_id), self._caller.principal.id)
            elif result.applied:
                remember = note_publish(
                    uow,
                    workspace_id,
                    self._context.publish_memo,
                    self._caller,
                    run_id,
                    owner,
                    changes={"events": result.applied},
                )
            uow.commit()
        if remember is not None:
            self._context.publish_memo.add(remember)

        self._context.bus.publish_nowait(workspace_id, result.emitted)
        logger.debug(
            "run %s: %s events applied, %s ignored", run_id, result.applied, result.ignored
        )
        return result

    def _assign_sequences(
        self, uow: Any, run_id: uuid.UUID, events: list[DomainEvent]
    ) -> list[DomainEvent]:
        """Fill in sequence numbers the publisher did not supply.

        Done inside the caller's transaction, against the run's current
        high-water mark, so two publishers posting at the same moment get
        disjoint blocks instead of both starting at 1.
        """
        if all(event.sequence > 0 for event in events):
            return events
        cursor = uow.events.next_sequence(run_id)
        numbered: list[DomainEvent] = []
        for event in events:
            if event.sequence > 0:
                numbered.append(event)
                continue
            numbered.append(event.model_copy(update={"sequence": cursor}))
            cursor += 1
        return numbered

    # -------------------------------------------------------------- finish

    def finish_run(
        self,
        run_id: uuid.UUID,
        *,
        status: RunStatus | None = None,
        finished_at: Any = None,
        duration_ms: int | None = None,
        metadata: dict[str, Any] | None = None,
        source: str = "urn:test-base:api",
        shard: ShardRef | None = None,
    ) -> TestRun:
        """Close a run — or, given ``shard``, one shard of it.

        The final status is folded from the attempts, not trusted.

        A publisher's ``status`` is honoured only for ``cancelled`` — the one
        outcome that cannot be derived from the results, because a cancelled run
        looks exactly like a run that simply stopped reporting.
        """
        with self._context.uow_factory(read_only=True) as uow:
            run = uow.runs.get_run(run_id)
            if run is None:
                raise NotFoundError(f"run {run_id} does not exist")
            sequence = uow.events.next_sequence(run_id)
        require_role(self._context, self._caller, Role.PUBLISH, run.project_key)

        event = make_event(
            EventType.RUN_FINISHED,
            run_id=run_id,
            workspace_id=self._context.workspace_id,
            sequence=sequence,
            source=source,
            data=RunFinishedData(
                finished_at=finished_at or utcnow(),
                status=status,
                duration_ms=duration_ms,
                metadata=dict(metadata or {}),
                shard=shard,
            ),
        )
        with self._context.uow_factory() as uow:
            result = uow.events.apply_events([event])
            if result.applied:
                folded = uow.runs.get_run(run_id)
                record(
                    uow,
                    self._context.workspace_id,
                    self._caller,
                    AuditAction.RUN_FINISHED,
                    project_key=run.project_key,
                    target_type="run",
                    target_id=str(run_id),
                    changes={
                        key: value
                        for key, value in {
                            "status": str(folded.status) if folded is not None else None,
                            "shard": str(shard) if shard else None,
                        }.items()
                        if value is not None
                    },
                )
            uow.commit()
        self._context.bus.publish_nowait(self._context.workspace_id, result.emitted)

        with self._context.uow_factory(read_only=True) as uow:
            finished = uow.runs.get_run(run_id)
        if finished is None:  # pragma: no cover
            raise NotFoundError(f"run {run_id} disappeared while finishing")
        logger.info("run %s finished as %s", run_id, finished.status)
        return finished

    # ------------------------------------------------------------ artifacts

    def add_artifact(self, run_id: uuid.UUID, upload: ArtifactUpload) -> Artifact:
        """Store a file against a run and announce it as an event."""
        with self._context.uow_factory(read_only=True) as uow:
            owner = uow.runs.get_run(run_id)
            if owner is None:
                raise NotFoundError(f"run {run_id} does not exist")
        require_role(self._context, self._caller, Role.PUBLISH, owner.project_key)

        buffer = read_bounded(upload.stream, self._settings.max_artifact_bytes, what="artifact")
        size = buffer.getbuffer().nbytes
        if size == 0:
            raise ValidationError("the uploaded artifact is empty")

        name = safe_artifact_name(upload.name)
        artifact_id = uuid.uuid4()

        with self._context.uow_factory() as uow:
            stored = uow.artifacts.put(buffer, max_bytes=self._settings.max_artifact_bytes)
            artifact = Artifact(
                id=artifact_id,
                run_id=run_id,
                test_id=upload.test_id,
                attempt_id=upload.attempt_id,
                kind=upload.kind,
                name=name,
                content_type=upload.content_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
                url=f"/api/v1/artifacts/{artifact_id}",
                metadata=dict(upload.metadata or {}),
            )
            recorded = uow.artifacts.record(artifact)
            sequence = uow.events.next_sequence(run_id)
            event = make_event(
                EventType.ARTIFACT_PUBLISHED,
                run_id=run_id,
                workspace_id=self._context.workspace_id,
                sequence=sequence,
                data={
                    "artifact_id": str(recorded.id),
                    "name": recorded.name,
                    "kind": recorded.kind.value,
                    "content_type": recorded.content_type,
                    "size_bytes": recorded.size_bytes,
                    "sha256": recorded.sha256,
                    "test_id": str(upload.test_id) if upload.test_id else None,
                    "attempt_id": str(upload.attempt_id) if upload.attempt_id else None,
                    "url": recorded.url,
                    "metadata": recorded.metadata,
                },
            )
            result = uow.events.apply_events([event])
            remember = note_publish(
                uow,
                self._context.workspace_id,
                self._context.publish_memo,
                self._caller,
                run_id,
                owner.project_key,
                changes={"artifact": name},
            )
            uow.commit()
        if remember is not None:
            self._context.publish_memo.add(remember)

        self._context.bus.publish_nowait(self._context.workspace_id, result.emitted)
        logger.info("artifact %s (%s bytes) attached to run %s", name, size, run_id)
        return recorded
