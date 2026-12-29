"""The audit log: an entry beside every change, and the log read back (ADR-0006 D4 to D6).

**An entry is written in the change's own transaction.** A service records it
with :func:`record`, inside the unit of work that makes the change and before
that unit commits, so the change and the entry that names who made it land
together or not at all. There is no "log it afterwards": a log that can disagree
with the database is not evidence of anything.

**Results are recorded per principal per run, not per batch** (D5). The SDK's
``finish_test`` posts one event per test, so an entry per batch would be an entry
per test. :func:`note_publish` writes ``run.published`` the first time a
principal sends events or an artifact to a run and never again for that pair:
the second token writing into someone else's run is on record from its first
event, and a token streaming ten thousand results costs one row. Which pairs are
already on record is remembered per process (:class:`PublishMemo`) and, after a
restart, asked of the log itself.

**Reading is for administrators; history is for readers.** :class:`AuditService`
pages through the whole log for the ``admin`` role. :meth:`AuditService.history`
answers the narrower question a run, failure or gate panel asks — who touched
*this* — and is open to whoever may read the thing itself.
"""

from __future__ import annotations

import getpass
import uuid
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from typing import TYPE_CHECKING, Any

from test_base.domain.access import AuditAction, AuditEntry, AuditPage, Caller, Principal
from test_base.domain.models import utcnow
from test_base.errors import ValidationError
from test_base.logging import get_logger
from test_base.storage.base import AuditQuery, AuditRecord
from test_base.storage.uow import SqlUnitOfWork

if TYPE_CHECKING:  # pragma: no cover - typing only; runtime imports this module
    from test_base.service.runtime import AppContext

__all__ = [
    "PUBLISHING_ACTIONS",
    "AuditFilter",
    "AuditService",
    "PublishMemo",
    "cli_caller",
    "note_publish",
    "record",
]

logger = get_logger(__name__)

#: The entries that already say "this principal wrote to this run", so a later
#: batch from the same principal needs no ``run.published`` of its own.
PUBLISHING_ACTIONS: tuple[str, ...] = (
    AuditAction.RUN_OPENED.value,
    AuditAction.RUN_PUBLISHED.value,
    AuditAction.IMPORT_CREATED.value,
)

#: The targets an entry can name, and so the targets history can be asked about.
TARGET_TYPES = frozenset({"run", "failure_group", "gate", "token", "grant", "retention", "audit"})


def cli_caller() -> Caller:
    """The caller of a command run on the host: whoever the operating system says it is.

    ``getpass.getuser`` reads the environment and then the password database,
    and either can come up empty in a container; the entry then says
    ``unknown`` rather than the command failing.
    """
    try:
        user = getpass.getuser()
    except Exception:  # KeyError or OSError, depending on the platform
        user = "unknown"
    return Caller(Principal.cli(user))


def record(
    uow: SqlUnitOfWork,
    workspace_id: uuid.UUID,
    caller: Caller,
    action: AuditAction,
    *,
    project_key: str | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    changes: Mapping[str, Any] | None = None,
) -> int:
    """Append one entry in ``uow``'s transaction. The caller commits, or nothing is kept."""
    principal = caller.principal
    return uow.audit.record(
        workspace_id,
        AuditRecord(
            action=action.value,
            actor_id=principal.id,
            actor_name=principal.name,
            via=principal.via.value,
            project_key=project_key,
            target_type=target_type,
            target_id=target_id,
            changes=dict(changes or {}),
            request_id=caller.request_id,
            client=caller.client,
            user_agent=caller.user_agent,
        ),
    )


class PublishMemo:
    """Which (run, principal) pairs the log already has a publishing entry for.

    Bounded, so a server that has seen a million runs does not remember a
    million pairs; a pair that falls out is looked up in the log again, which is
    one indexed query, never a duplicate entry.
    """

    def __init__(self, size: int = 4096) -> None:
        self._size = size
        self._pairs: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._lock = Lock()

    def __contains__(self, pair: object) -> bool:
        with self._lock:
            if pair in self._pairs:
                self._pairs.move_to_end(pair)  # type: ignore[arg-type]
                return True
            return False

    def add(self, pair: tuple[str, str]) -> None:
        with self._lock:
            self._pairs[pair] = None
            self._pairs.move_to_end(pair)
            while len(self._pairs) > self._size:
                self._pairs.popitem(last=False)


def note_publish(
    uow: SqlUnitOfWork,
    workspace_id: uuid.UUID,
    memo: PublishMemo,
    caller: Caller,
    run_id: uuid.UUID,
    project_key: str | None,
    *,
    changes: Mapping[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Record ``run.published`` unless this principal is already on record for this run.

    Returns the pair to hand :meth:`PublishMemo.add` once the transaction has
    committed — remembering it before then would let a rolled-back batch hide
    the next one — or ``None`` when the memo already knew.
    """
    pair = (str(run_id), caller.principal.id)
    if pair in memo:
        return None
    known = uow.audit.has(
        workspace_id,
        actions=PUBLISHING_ACTIONS,
        target_type="run",
        target_id=str(run_id),
        actor_id=caller.principal.id,
    )
    if not known:
        record(
            uow,
            workspace_id,
            caller,
            AuditAction.RUN_PUBLISHED,
            project_key=project_key,
            target_type="run",
            target_id=str(run_id),
            changes=changes,
        )
    return pair


@dataclass(slots=True)
class AuditFilter:
    """The filters ``GET /audit`` and ``test-base audit list`` accept."""

    since: datetime | None = None
    until: datetime | None = None
    actor: str | None = None
    actions: Sequence[str] = ()
    project_key: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    before: int | None = None
    limit: int = 100


class AuditService:
    """Read, page, export and prune the audit log."""

    def __init__(self, context: AppContext) -> None:
        self._context = context

    @property
    def _workspace(self) -> uuid.UUID:
        return self._context.workspace_id

    def page(self, wanted: AuditFilter) -> AuditPage:
        """One page, newest first. ``next_cursor`` continues it; ``None`` on the last page."""
        if wanted.target_type is not None and wanted.target_type not in TARGET_TYPES:
            raise ValidationError(
                f"{wanted.target_type!r} is not something the audit log records; use one of "
                + ", ".join(sorted(TARGET_TYPES)),
                detail={"target_type": wanted.target_type},
            )
        limit = max(1, min(wanted.limit, 500))
        query = AuditQuery(
            workspace_id=self._workspace,
            since=wanted.since,
            until=wanted.until,
            actor=(wanted.actor or "").strip() or None,
            actions=tuple(action.strip() for action in wanted.actions if action.strip()),
            project_key=wanted.project_key,
            target_type=wanted.target_type,
            target_id=wanted.target_id,
            before=wanted.before,
            limit=limit,
        )
        with self._context.uow_factory(read_only=True) as uow:
            entries = uow.audit.page(query)
        cursor = entries[-1].id if len(entries) == limit else None
        return AuditPage(entries=entries, next_cursor=cursor)

    def history(self, target_type: str, target_id: str, *, limit: int = 50) -> AuditPage:
        """Who touched one run, failure group or gate — newest first."""
        return self.page(AuditFilter(target_type=target_type, target_id=target_id, limit=limit))

    def export(self, wanted: AuditFilter) -> Iterator[AuditEntry]:
        """Every matching entry, newest first, a page at a time — for ``audit export``."""
        cursor = wanted.before
        while True:
            page = self.page(
                AuditFilter(
                    since=wanted.since,
                    until=wanted.until,
                    actor=wanted.actor,
                    actions=wanted.actions,
                    project_key=wanted.project_key,
                    target_type=wanted.target_type,
                    target_id=wanted.target_id,
                    before=cursor,
                    limit=500,
                )
            )
            yield from page.entries
            if page.next_cursor is None:
                return
            cursor = page.next_cursor

    def count_older_than(self, cutoff: datetime) -> int:
        """How many entries a prune with this cutoff would delete."""
        with self._context.uow_factory(read_only=True) as uow:
            return uow.audit.count_before(self._workspace, cutoff)

    def prune(self, cutoff: datetime, caller: Caller) -> int:
        """Delete entries older than ``cutoff``, and record that it happened (D6).

        The ``audit.pruned`` entry is written in the same transaction as the
        delete, and it is newer than any cutoff can be, so the record of a prune
        always survives the prune it records.
        """
        if cutoff > utcnow():
            raise ValidationError("an audit cutoff in the future would delete everything")
        with self._context.uow_factory() as uow:
            deleted = uow.audit.prune(self._workspace, cutoff)
            record(
                uow,
                self._workspace,
                caller,
                AuditAction.AUDIT_PRUNED,
                target_type="audit",
                changes={"cutoff": cutoff.isoformat(), "deleted": deleted},
            )
            uow.commit()
        logger.info("pruned %d audit entries older than %s", deleted, cutoff.isoformat())
        return deleted
