"""The token store, grants and the audit log, as stored (ADR-0006).

Three small repositories that share one module because they are read together:
a request's token row, then the grants that token carries; an audited change,
then the entry that says who made it, in the same transaction.

**The audit log is written through :meth:`SqlAuditRepository.record` only, and
nothing here updates a row.** The one way anything leaves it is
:meth:`SqlAuditRepository.prune`, which is what ``test-base audit prune`` calls —
retention never does (ADR-0006 D6).

**What goes into an entry is squeezed and redacted on the way in**, exactly like
test output: strings are cut to fit their column and passed through the same
redactor, so a triage note or a user agent that happens to carry a token does not
carry it into the one table nobody prunes.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from test_base.domain.access import AuditEntry
from test_base.domain.models import utcnow
from test_base.errors import ConflictError
from test_base.logging import get_redactor
from test_base.storage.base import (
    AuditQuery,
    AuditRecord,
    StoredGrant,
    StoredSession,
    StoredToken,
)
from test_base.storage.models import (
    SHORT_TEXT_MAX,
    AccessGrantRow,
    ApiTokenRow,
    AuditRow,
    SessionRow,
    coerce_slug,
    short_text,
)
from test_base.storage.repositories import _insert_if_absent

__all__ = [
    "SqlAuditRepository",
    "SqlGrantRepository",
    "SqlSessionRepository",
    "SqlTokenRepository",
]

#: The longest a page of the audit log may be, whatever a caller asks for.
MAX_AUDIT_PAGE = 500


def _token(row: ApiTokenRow) -> StoredToken:
    return StoredToken(
        id=row.id,
        name=row.name,
        token_hash=row.token_hash,
        created_at=row.created_at,
        created_by=row.created_by,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        revoked_by=row.revoked_by,
        last_used_at=row.last_used_at,
    )


class SqlTokenRepository:
    """Issues, finds, lists and revokes stored tokens."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, workspace_id: uuid.UUID, token: StoredToken) -> StoredToken:
        """Store a new token. A name already held by a token that is not revoked is a 409."""
        if self.by_name(workspace_id, token.name) is not None:
            raise ConflictError(
                f"a token named {token.name!r} already exists; revoke it first, or pick "
                "another name",
                detail={"name": token.name},
            )
        row = ApiTokenRow(
            id=token.id,
            workspace_id=workspace_id,
            name=token.name,
            token_hash=token.token_hash,
            created_at=token.created_at,
            created_by=short_text(token.created_by),
            expires_at=token.expires_at,
        )
        self._session.add(row)
        try:
            self._session.flush()
        except IntegrityError as exc:
            # The index caught what the read above could not: another writer
            # issuing the same name in the same instant, on PostgreSQL.
            raise ConflictError(
                f"a token named {token.name!r} already exists", detail={"name": token.name}
            ) from exc
        return _token(row)

    def get(self, token_id: str) -> StoredToken | None:
        row = self._session.get(ApiTokenRow, token_id)
        return _token(row) if row is not None else None

    def by_name(self, workspace_id: uuid.UUID, name: str) -> StoredToken | None:
        """The token holding ``name`` — the one that is not revoked; there is at most one."""
        row = self._session.execute(
            select(ApiTokenRow).where(
                ApiTokenRow.workspace_id == workspace_id,
                ApiTokenRow.name == name,
                ApiTokenRow.revoked_at.is_(None),
            )
        ).scalar_one_or_none()
        return _token(row) if row is not None else None

    def list(self, workspace_id: uuid.UUID) -> list[StoredToken]:
        """Every stored token, revoked ones included, newest first."""
        rows = self._session.execute(
            select(ApiTokenRow)
            .where(ApiTokenRow.workspace_id == workspace_id)
            .order_by(ApiTokenRow.created_at.desc(), ApiTokenRow.id.asc())
        ).scalars()
        return [_token(row) for row in rows]

    def revoke(self, token_id: str, *, at: datetime, by: str | None) -> StoredToken | None:
        """Revoke a token. Revoking one already revoked changes nothing and is not an error."""
        row = self._session.get(ApiTokenRow, token_id)
        if row is None:
            return None
        if row.revoked_at is None:
            row.revoked_at = at
            row.revoked_by = short_text(by)
            self._session.flush()
        return _token(row)

    def touch(self, used: Mapping[str, datetime]) -> None:
        """Record when tokens were last used. Never moves a timestamp backwards."""
        for token_id, when in used.items():
            self._session.execute(
                sa.update(ApiTokenRow)
                .where(
                    ApiTokenRow.id == token_id,
                    sa.or_(ApiTokenRow.last_used_at.is_(None), ApiTokenRow.last_used_at < when),
                )
                .values(last_used_at=when)
            )
        self._session.flush()


class SqlGrantRepository:
    """Grants: one role on one project pattern, for a subject."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(
        self,
        workspace_id: uuid.UUID,
        subject: str,
        role: str,
        project: str,
        *,
        by: str | None = None,
    ) -> bool:
        """Grant ``role`` on ``project`` to ``subject``. False when it was already granted."""
        exists = self._find(workspace_id, subject, role, project) is not None
        if exists:
            return False
        _insert_if_absent(
            self._session,
            AccessGrantRow.__table__,
            {
                "id": uuid.uuid4(),
                "workspace_id": workspace_id,
                "subject": subject,
                "role": role,
                "project": project,
                "created_at": utcnow(),
                "created_by": short_text(by),
            },
        )
        self._session.flush()
        return True

    def remove(self, workspace_id: uuid.UUID, subject: str, role: str, project: str) -> bool:
        """Take one grant back. False when there was no such grant."""
        row = self._find(workspace_id, subject, role, project)
        if row is None:
            return False
        self._session.delete(row)
        self._session.flush()
        return True

    def for_subjects(self, workspace_id: uuid.UUID, subjects: Collection[str]) -> list[StoredGrant]:
        """Every grant held by any of ``subjects``: a token, or a person and their groups."""
        if not subjects:
            return []
        rows = self._session.execute(
            select(AccessGrantRow)
            .where(
                AccessGrantRow.workspace_id == workspace_id,
                AccessGrantRow.subject.in_(list(subjects)),
            )
            .order_by(AccessGrantRow.subject, AccessGrantRow.role, AccessGrantRow.project)
        ).scalars()
        return [self._grant(row) for row in rows]

    def list(self, workspace_id: uuid.UUID, *, prefix: str | None = None) -> list[StoredGrant]:
        """Every grant, or every grant whose subject starts with ``prefix`` (``user:``…)."""
        query = select(AccessGrantRow).where(AccessGrantRow.workspace_id == workspace_id)
        if prefix:
            query = query.where(AccessGrantRow.subject.startswith(prefix, autoescape=True))
        rows = self._session.execute(
            query.order_by(AccessGrantRow.subject, AccessGrantRow.role, AccessGrantRow.project)
        ).scalars()
        return [self._grant(row) for row in rows]

    def _find(
        self, workspace_id: uuid.UUID, subject: str, role: str, project: str
    ) -> AccessGrantRow | None:
        return self._session.execute(
            select(AccessGrantRow).where(
                AccessGrantRow.workspace_id == workspace_id,
                AccessGrantRow.subject == subject,
                AccessGrantRow.role == role,
                AccessGrantRow.project == project,
            )
        ).scalar_one_or_none()

    @staticmethod
    def _grant(row: AccessGrantRow) -> StoredGrant:
        return StoredGrant(
            subject=row.subject,
            role=row.role,
            project=row.project,
            created_at=row.created_at,
            created_by=row.created_by,
        )


class SqlSessionRepository:
    """Dashboard sign-ins, keyed by a SHA-256 of the cookie (ADR-0006 D10)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def start(self, workspace_id: uuid.UUID, session: StoredSession) -> None:
        # Sessions past their expiry are of no use to anyone; clearing them as
        # new ones start keeps the table the size of the people signed in.
        self._session.execute(
            sa.delete(SessionRow).where(
                SessionRow.workspace_id == workspace_id, SessionRow.expires_at < session.created_at
            )
        )
        self._session.add(
            SessionRow(
                id=session.id,
                workspace_id=workspace_id,
                principal_id=session.principal_id,
                created_at=session.created_at,
                expires_at=session.expires_at,
                client=(session.client or None) and session.client[:64],
                user_agent=short_text(session.user_agent),
            )
        )
        self._session.flush()

    def get(self, session_id: str) -> StoredSession | None:
        row = self._session.get(SessionRow, session_id)
        if row is None:
            return None
        return StoredSession(
            id=row.id,
            principal_id=row.principal_id,
            created_at=row.created_at,
            expires_at=row.expires_at,
            ended_at=row.ended_at,
            client=row.client,
            user_agent=row.user_agent,
        )

    def end(self, session_id: str, *, at: datetime) -> bool:
        """End a session. False when there was none, or it had already ended."""
        row = self._session.get(SessionRow, session_id)
        if row is None or row.ended_at is not None:
            return False
        row.ended_at = at
        self._session.flush()
        return True


def _redacted(value: Any) -> Any:
    """``value`` with every string redacted and cut to fit, at any depth."""
    if isinstance(value, str):
        return short_text(get_redactor().redact(value), SHORT_TEXT_MAX * 4)
    if isinstance(value, Mapping):
        return {str(key): _redacted(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_redacted(item) for item in value]
    return value


def _jsonable(changes: Mapping[str, Any]) -> dict[str, Any]:
    """``changes`` as plain JSON — a datetime or a UUID becomes its string."""
    result: dict[str, Any] = json.loads(json.dumps(dict(changes), default=str))
    return result


class SqlAuditRepository:
    """Appends to the audit log, and reads it back."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(self, workspace_id: uuid.UUID, record: AuditRecord) -> int:
        """Append one entry, in the caller's transaction. Returns its id."""
        redactor = get_redactor()
        row = AuditRow(
            workspace_id=workspace_id,
            at=record.at or utcnow(),
            actor_id=short_text(record.actor_id) or "unknown",
            actor_name=short_text(record.actor_name) or "unknown",
            via=record.via[:16],
            action=record.action[:64],
            project_key=coerce_slug(record.project_key),
            target_type=(record.target_type or None) and record.target_type[:32],
            target_id=short_text(record.target_id),
            changes=_redacted(_jsonable(record.changes)),
            request_id=(record.request_id or None) and record.request_id[:64],
            client=(record.client or None) and record.client[:64],
            user_agent=short_text(redactor.redact(record.user_agent))
            if record.user_agent
            else None,
        )
        self._session.add(row)
        self._session.flush()
        return int(row.id)

    def page(self, query: AuditQuery) -> list[AuditEntry]:
        """Entries matching ``query``, newest first; at most ``query.limit`` of them."""
        statement = select(AuditRow).where(AuditRow.workspace_id == query.workspace_id)
        if query.since is not None:
            statement = statement.where(AuditRow.at >= query.since)
        if query.until is not None:
            statement = statement.where(AuditRow.at < query.until)
        if query.actor:
            statement = statement.where(
                sa.or_(AuditRow.actor_id == query.actor, AuditRow.actor_name == query.actor)
            )
        if query.actions:
            statement = statement.where(AuditRow.action.in_(list(query.actions)))
        if query.project_key:
            statement = statement.where(AuditRow.project_key == query.project_key)
        if query.target_type:
            statement = statement.where(AuditRow.target_type == query.target_type)
        if query.target_id:
            statement = statement.where(AuditRow.target_id == query.target_id)
        if query.before is not None:
            statement = statement.where(AuditRow.id < query.before)
        limit = max(1, min(query.limit, MAX_AUDIT_PAGE))
        rows = self._session.execute(statement.order_by(AuditRow.id.desc()).limit(limit)).scalars()
        return [self._entry(row) for row in rows]

    def has(
        self,
        workspace_id: uuid.UUID,
        *,
        actions: Collection[str],
        target_type: str,
        target_id: str,
        actor_id: str,
    ) -> bool:
        """Whether this actor already has an entry for one of ``actions`` on this target."""
        found = self._session.execute(
            select(AuditRow.id)
            .where(
                AuditRow.workspace_id == workspace_id,
                AuditRow.target_type == target_type,
                AuditRow.target_id == target_id,
                AuditRow.action.in_(list(actions)),
                AuditRow.actor_id == actor_id,
            )
            .limit(1)
        ).first()
        return found is not None

    def count_before(self, workspace_id: uuid.UUID, cutoff: datetime) -> int:
        """How many entries are older than ``cutoff``: what a prune would delete."""
        return int(
            self._session.execute(
                select(sa.func.count())
                .select_from(AuditRow)
                .where(AuditRow.workspace_id == workspace_id, AuditRow.at < cutoff)
            ).scalar_one()
        )

    def prune(self, workspace_id: uuid.UUID, cutoff: datetime) -> int:
        """Delete every entry older than ``cutoff``. The only delete in this module."""
        result = self._session.execute(
            sa.delete(AuditRow).where(AuditRow.workspace_id == workspace_id, AuditRow.at < cutoff)
        )
        self._session.flush()
        return int(getattr(result, "rowcount", 0) or 0)

    @staticmethod
    def _entry(row: AuditRow) -> AuditEntry:
        return AuditEntry(
            id=row.id,
            at=row.at,
            actor_id=row.actor_id,
            actor_name=row.actor_name,
            via=row.via,
            action=row.action,
            project_key=row.project_key,
            target_type=row.target_type,
            target_id=row.target_id,
            changes=dict(row.changes or {}),
            request_id=row.request_id,
            client=row.client,
            user_agent=row.user_agent,
        )
