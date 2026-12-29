"""Who a credential names, and the token store behind it (ADR-0006 D1 to D3).

:class:`Authenticator` turns a presented token into a
:class:`~test_base.domain.access.Principal`. There is one per process, on the
API's state, because it remembers two things a request should not pay for twice:
which presented tokens already passed PBKDF2, and when each token was last used.

**A stored token's row is read on every request.** Not cached: revoking a token,
or letting it expire, takes effect on the very next request — "revoked within a
few seconds" is a sentence nobody should have to put in a security document — and
a primary-key read costs less than the explanation (D2). What *is* memoized is
the expensive part: PBKDF2 runs once per process per token, keyed on a SHA-256 of
the presented text.

**Environment tokens keep exactly today's powers** (D3): a write token holds
``publish`` and ``triage`` on every project, an admin token holds ``admin``. They
are named by their salt (``env:1a2b3c4d``) so the audit log can tell two apart.

**``last_used_at`` never costs a request a write.** Each use is noted in memory
and :meth:`Authenticator.flush_usage` writes the lot once a minute, so a busy
publisher's requests never queue behind SQLite's write lock to update a
timestamp. Environment tokens have no row; their last use is known only to the
running process.

:class:`TokenService` issues, lists and revokes stored tokens, from the API and
from ``test-base token`` on the host alike, and records each change in the audit
log in the same transaction.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from pydantic import ValidationError as PydanticValidationError

from test_base.credentials import (
    STORED_TOKEN_ID_LENGTH,
    TokenVerifier,
    fingerprint,
    generate_stored_token,
    hash_token,
    stored_token_id,
    verify_token_hash,
)
from test_base.domain.access import (
    ADMIN_GRANTS,
    ALL_PROJECTS,
    WRITE_GRANTS,
    AuditAction,
    AuthMethod,
    Caller,
    Grant,
    IssuedToken,
    Principal,
    Role,
    TokenInfo,
    TokenList,
    check_token_grants,
    project_pattern,
)
from test_base.domain.models import Slug, utcnow
from test_base.errors import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    ValidationError,
)
from test_base.logging import get_logger
from test_base.service.audit import record
from test_base.storage.base import StoredGrant, StoredSession, StoredToken
from test_base.storage.uow import SqlUnitOfWork

if TYPE_CHECKING:  # pragma: no cover - typing only
    from test_base.config import Settings
    from test_base.service.runtime import AppContext

__all__ = [
    "Authenticator",
    "DenialLimiter",
    "GrantService",
    "SessionService",
    "TokenService",
    "enable_auth_if_tokens_stored",
    "grants_of",
    "person_subject",
    "refuse",
    "require_role",
    "session_id_of",
    "stored_tokens_turn_auth_on",
    "token_subject",
]

logger = get_logger(__name__)

_NAME = TypeAdapter(Slug)
#: Distinct bad stored tokens remembered, so a flood of them cannot grow the process.
_REJECTED_LIMIT = 4096


def token_subject(token_id: str) -> str:
    """The grant subject of a stored token."""
    return f"token:{token_id}"


def grants_of(stored: Iterable[StoredGrant]) -> tuple[Grant, ...]:
    """Stored grants as the domain reads them. A row this version cannot read is skipped
    with a warning — a role a later version added must not lock everyone out."""
    grants: list[Grant] = []
    for row in stored:
        try:
            grants.append(Grant(role=Role(row.role), project=row.project))
        except (ValueError, PydanticValidationError):
            logger.warning(
                "ignoring a grant this version cannot read: %s %s on %s",
                row.subject,
                row.role,
                row.project,
            )
    return tuple(dict.fromkeys(grants))


def _env_tokens(settings: Settings) -> list[tuple[str, tuple[Grant, ...]]]:
    """``(principal id, grants)`` for every token configured in the environment."""
    tokens: list[tuple[str, tuple[Grant, ...]]] = []
    for label in TokenVerifier.admin_from_settings(settings).labels:
        tokens.append((f"env-admin:{label}", ADMIN_GRANTS))
    writers = TokenVerifier.from_settings(settings)
    for label in writers.labels:
        tokens.append((f"env:{label}", WRITE_GRANTS))
    return tokens


def stored_tokens_turn_auth_on(context: AppContext) -> bool:
    """Whether the token store holds a usable token that is not an admin token.

    The rule environment tokens have always followed (``Settings``): any token
    that is not an admin token turns authentication on (ADR-0006 D2).
    """
    now = utcnow()
    workspace = context.workspace_id
    with context.uow_factory(read_only=True) as uow:
        active = [token for token in uow.tokens.list(workspace) if token.state(now) == "active"]
        if not active:
            return False
        grants = uow.grants.for_subjects(workspace, [token_subject(token.id) for token in active])
    return any(grant.role != Role.ADMIN.value for grant in grants)


class DenialLimiter:
    """At most one ``access.denied`` entry a minute per principal, role and project.

    A pipeline retrying with a token that lacks a grant would otherwise write an
    entry per retry — the opposite of what an audit log is for (ADR-0006 D5).
    """

    def __init__(self, window_seconds: float = 60.0, size: int = 4096) -> None:
        self._window = window_seconds
        self._size = size
        self._seen: dict[tuple[str, str, str], float] = {}
        self._lock = threading.Lock()

    def admit(self, principal_id: str, needed: str, project: str | None) -> bool:
        key = (principal_id, needed, project or "")
        now = time.monotonic()
        with self._lock:
            last = self._seen.get(key)
            if last is not None and now - last < self._window:
                return False
            if len(self._seen) >= self._size:
                self._seen = {k: t for k, t in self._seen.items() if now - t < self._window}
            self._seen[key] = now
            return True


_VERBS = {
    Role.READ: "read",
    Role.PUBLISH: "publish to",
    Role.TRIAGE: "triage failures in",
    Role.MAINTAIN: "change the quality gate of",
    Role.ADMIN: "do this; it needs the admin role, on",
}


def refuse(
    context: AppContext,
    caller: Caller,
    needed: Role,
    project: str | None,
    message: str | None = None,
    *,
    changes: Mapping[str, object] | None = None,
) -> AuthorizationError:
    """The 403 for ``caller`` — recorded as ``access.denied`` when it names somebody.

    The anonymous caller is not recorded: with nobody named there is nothing to
    attribute, and an unauthenticated flood would fill the table. The entry is
    best-effort, in its own transaction, at most once a minute per principal,
    role and project (:class:`DenialLimiter`) — the request is failing, and a
    busy database must not turn a 403 into a 503.
    """
    principal = caller.principal
    if principal.authenticated and context.denials.admit(principal.id, needed.value, project):
        try:
            with context.uow_factory() as uow:
                record(
                    uow,
                    context.workspace_id,
                    caller,
                    AuditAction.ACCESS_DENIED,
                    project_key=project,
                    changes={"needed": needed.value, **dict(changes or {})},
                )
                uow.commit()
        except Exception as exc:  # the 403 matters more than its entry
            logger.warning("could not record a refused request: %s", exc)
    if message is None:
        where = f"project {project}" if project else "any project"
        holds = "; ".join(grant.describe() for grant in principal.grants) or "nothing"
        message = f"{principal.name} may not {_VERBS[needed]} {where}: it holds {holds}"
    detail: dict[str, object] = {"needed": needed.value}
    if project is not None:
        detail["project"] = project
    return AuthorizationError(message, detail=detail)


def require_role(context: AppContext, caller: Caller, role: Role, project: str | None) -> None:
    """Raise :func:`refuse`'s 403 unless ``caller`` holds ``role`` on ``project`` (ADR-0006 D7).

    The services ask this once they know which project a request is about; the
    API's guards asked the coarser question — "on some project?" — before the
    body was even read.
    """
    if caller.principal.may(role, project):
        return
    raise refuse(context, caller, role, project)


def enable_auth_if_tokens_stored(context: AppContext) -> bool:
    """Turn authentication on when the token store holds a usable non-admin token.

    Called as the server starts and after it issues a token. It only ever turns
    authentication on: revoking the last token leaves it on and every write
    refused, which is the safe way to be wrong. Returns whether it is on.
    """
    settings = context.settings
    if not settings.auth_enabled and stored_tokens_turn_auth_on(context):
        object.__setattr__(settings, "auth_enabled", True)
        logger.info("stored tokens exist, so authentication is on")
    return bool(settings.auth_enabled)


class Authenticator:
    """Resolves presented tokens to principals. One per process."""

    def __init__(self, context: AppContext) -> None:
        self._context = context
        self._writers = TokenVerifier.from_settings(context.settings)
        self._admins = TokenVerifier.admin_from_settings(context.settings)
        self._verified: dict[str, str] = {}
        self._rejected: set[str] = set()
        self._lock = threading.Lock()
        self._used: dict[str, datetime] = {}
        self._env_used: dict[str, datetime] = {}

    # ------------------------------------------------------------ identify

    def identify(self, token: str | None) -> Principal | None:
        """The principal ``token`` names, or ``None``: unknown, revoked, expired or malformed.

        Never raises for a bad token. Whether a missing principal is an error is
        the guard's decision, not this one's — a server with authentication off
        still wants to know who a valid token belongs to.
        """
        if not token:
            return None
        token_id = stored_token_id(token)
        if token_id is not None:
            principal = self._stored(token, token_id)
            if principal is not None:
                return principal
        label = self._admins.match(token)
        if label is not None:
            return self._env(f"env-admin:{label}", ADMIN_GRANTS)
        label = self._writers.match(token)
        if label is not None:
            return self._env(f"env:{label}", WRITE_GRANTS)
        return None

    def _env(self, principal_id: str, grants: tuple[Grant, ...]) -> Principal:
        with self._lock:
            self._env_used[principal_id] = utcnow()
        return Principal(id=principal_id, name=principal_id, via=AuthMethod.ENV, grants=grants)

    def _stored(self, token: str, token_id: str) -> Principal | None:
        key = fingerprint(token)
        with self._lock:
            if key in self._rejected:
                return None
            verified = self._verified.get(key) == token_id
        workspace = self._context.workspace_id
        with self._context.uow_factory(read_only=True) as uow:
            row = uow.tokens.get(token_id)
            if row is None:
                return None
            grants = uow.grants.for_subjects(workspace, [token_subject(token_id)])
        now = utcnow()
        if row.state(now) != "active":
            return None
        if not verified:
            # PBKDF2 outside the transaction: it is the slow part, and a read
            # transaction held open for it would hold a snapshot for nothing.
            if not verify_token_hash(token, row.token_hash):
                with self._lock:
                    if len(self._rejected) < _REJECTED_LIMIT:
                        self._rejected.add(key)
                return None
            with self._lock:
                self._verified[key] = token_id
        with self._lock:
            self._used[token_id] = now
        return Principal(
            id=token_subject(token_id),
            name=row.name,
            via=AuthMethod.TOKEN,
            grants=grants_of(grants),
        )

    # ------------------------------------------------------------- people

    def session_principal_id(self, principal_id: str) -> Principal | None:
        """The principal a session acts as — if it can still act at all.

        Checked on every request, so a session ends with its token: a revoked
        or expired stored token, or an environment token whose hash is no longer
        configured, signs every session it opened out.
        """
        kind, _, rest = principal_id.partition(":")
        if kind == "token":
            workspace = self._context.workspace_id
            with self._context.uow_factory(read_only=True) as uow:
                row = uow.tokens.get(rest)
                grants = uow.grants.for_subjects(workspace, [principal_id])
            if row is None or row.state(utcnow()) != "active":
                return None
            return Principal(principal_id, row.name, AuthMethod.SESSION, grants_of(grants))
        if kind == "env-admin" and rest in self._admins.labels:
            return Principal(principal_id, principal_id, AuthMethod.SESSION, ADMIN_GRANTS)
        if kind == "env" and rest in self._writers.labels:
            return Principal(principal_id, principal_id, AuthMethod.SESSION, WRITE_GRANTS)
        return None

    def identify_session(self, cookie: str | None) -> Principal | None:
        """The principal a dashboard session cookie signs in as, or ``None``."""
        if not cookie:
            return None
        with self._context.uow_factory(read_only=True) as uow:
            session = uow.sessions.get(session_id_of(cookie))
        if session is None or not session.live(utcnow()):
            return None
        return self.session_principal_id(session.principal_id)

    def identify_person(self, login: str, groups: Sequence[str] = ()) -> Principal:
        """A person the trusted proxy signed in: their grants, their groups', and the default.

        The login is lower-cased, so ``Alice@Example.com`` and ``alice@example.com``
        are one person with one set of grants.
        """
        name = login.strip()
        subject = person_subject(name)
        group_subjects = [f"group:{group.strip()}" for group in groups if group.strip()]
        with self._context.uow_factory(read_only=True) as uow:
            stored = uow.grants.for_subjects(self._context.workspace_id, [subject, *group_subjects])
        grants = list(grants_of(stored))
        default = self._context.settings.default_person_role
        if default != "none":
            grants.append(Grant(role=Role(default), project=ALL_PROJECTS))
        return Principal(
            id=subject,
            name=name,
            via=AuthMethod.PROXY,
            grants=tuple(dict.fromkeys(grants)),
            groups=tuple(group.strip() for group in groups if group.strip()),
        )

    # --------------------------------------------------------------- usage

    def env_last_used(self) -> dict[str, datetime]:
        """When each environment token was last used by this process."""
        with self._lock:
            return dict(self._env_used)

    def flush_usage(self) -> int:
        """Write the stored tokens' last use, noted since the last flush. Never raises.

        Called once a minute by the server and once more as it stops. A flush
        that cannot get the write lock puts its timestamps back for the next one.
        """
        with self._lock:
            pending, self._used = self._used, {}
        if not pending:
            return 0
        try:
            with self._context.uow_factory() as uow:
                uow.tokens.touch(pending)
                uow.commit()
        except Exception as exc:  # a timestamp is never worth failing anything for
            logger.debug("could not record token use yet (%s); will retry", exc)
            with self._lock:
                for token_id, when in pending.items():
                    current = self._used.get(token_id)
                    if current is None or when > current:
                        self._used[token_id] = when
            return 0
        return len(pending)


def person_subject(login: str) -> str:
    """The grant subject of a person the proxy names: ``user:<login>``, lower-cased."""
    return f"user:{login.strip().lower()}"


def session_id_of(cookie: str) -> str:
    """What a session is stored under: a SHA-256 of the cookie, never the cookie.

    A plain hash is enough here, unlike for tokens: the value is 256 random bits
    the server chose, not something a person could have picked weakly.
    """
    return hashlib.sha256(cookie.encode("utf-8")).hexdigest()


class SessionService:
    """Sign a person in to the dashboard with a token, and out again (ADR-0006 D10)."""

    def __init__(self, context: AppContext, authenticator: Authenticator) -> None:
        self._context = context
        self._authenticator = authenticator

    def start(self, token: str, request: Caller) -> tuple[str, Principal, datetime]:
        """Exchange a token for a session: ``(cookie value, principal, expiry)``.

        ``request`` carries the request's id, client and user agent; its
        principal is ignored — who signs in is whoever the token names.
        """
        principal = self._authenticator.identify(token.strip())
        if principal is None:
            raise AuthenticationError("that token is not one this server accepts")
        now = utcnow()
        expires = now + timedelta(hours=self._context.settings.session_hours)
        cookie = secrets.token_urlsafe(32)
        caller = Caller(principal, request.request_id, request.client, request.user_agent)
        with self._context.uow_factory() as uow:
            uow.sessions.start(
                self._context.workspace_id,
                StoredSession(
                    id=session_id_of(cookie),
                    principal_id=principal.id,
                    created_at=now,
                    expires_at=expires,
                    client=request.client,
                    user_agent=request.user_agent,
                ),
            )
            record(
                uow,
                self._context.workspace_id,
                caller,
                AuditAction.SESSION_STARTED,
                target_type="token" if principal.id.startswith("token:") else None,
                target_id=principal.id.partition(":")[2] or None,
                changes={"expires_at": expires.isoformat()},
            )
            uow.commit()
        signed_in = Principal(principal.id, principal.name, AuthMethod.SESSION, principal.grants)
        return cookie, signed_in, expires

    def end(self, cookie: str | None, caller: Caller) -> bool:
        """End the session ``cookie`` names. False when it was not a live session."""
        if not cookie:
            return False
        with self._context.uow_factory() as uow:
            ended = uow.sessions.end(session_id_of(cookie), at=utcnow())
            if ended:
                record(uow, self._context.workspace_id, caller, AuditAction.SESSION_ENDED)
            uow.commit()
        return ended


class GrantService:
    """Grants for people and groups — ``user:<login>`` and ``group:<name>`` (ADR-0006 D10).

    A token's grants are fixed when it is issued and are not managed here:
    changing what a token may do is revoking it and issuing another, which
    leaves both in the audit log.
    """

    def __init__(self, context: AppContext, caller: Caller) -> None:
        self._context = context
        self._caller = caller

    @staticmethod
    def subject(value: str) -> str:
        """Validate a subject: ``user:<login>`` (lower-cased) or ``group:<name>``."""
        kind, _, name = value.strip().partition(":")
        name = name.strip()
        if kind not in ("user", "group") or not name or len(name) > 320:
            raise ValidationError(
                f"{value!r} is not a person or a group: use user:<login> or group:<name>",
                detail={"subject": value},
            )
        return person_subject(name) if kind == "user" else f"group:{name}"

    def grant(self, subject: str, role: Role, project: str = ALL_PROJECTS) -> bool:
        """Grant ``role`` on ``project`` to a person or group. False if it already held it."""
        who = self.subject(subject)
        where = self._pattern(role, project)
        with self._context.uow_factory() as uow:
            added = uow.grants.add(
                self._context.workspace_id, who, role.value, where, by=self._caller.principal.id
            )
            if added:
                record(
                    uow,
                    self._context.workspace_id,
                    self._caller,
                    AuditAction.ACCESS_GRANTED,
                    # A single project only: a pattern is not a project, and
                    # `payments-` would read as one. The pattern is in `changes`.
                    project_key=None if where.endswith("*") else where,
                    target_type="grant",
                    target_id=who,
                    changes={"subject": who, "role": role.value, "project": where},
                )
            uow.commit()
        return added

    def remove(self, subject: str, role: Role, project: str = ALL_PROJECTS) -> bool:
        """Take a grant back. False when there was no such grant."""
        who = self.subject(subject)
        where = self._pattern(role, project)
        with self._context.uow_factory() as uow:
            removed = uow.grants.remove(self._context.workspace_id, who, role.value, where)
            if removed:
                record(
                    uow,
                    self._context.workspace_id,
                    self._caller,
                    AuditAction.ACCESS_REMOVED,
                    target_type="grant",
                    target_id=who,
                    changes={"subject": who, "role": role.value, "project": where},
                )
            uow.commit()
        return removed

    def list(self) -> list[StoredGrant]:
        """Every grant held by a person or a group, by subject."""
        with self._context.uow_factory(read_only=True) as uow:
            people = uow.grants.list(self._context.workspace_id, prefix="user:")
            groups = uow.grants.list(self._context.workspace_id, prefix="group:")
        return people + groups

    @staticmethod
    def _pattern(role: Role, project: str) -> str:
        if role is Role.ADMIN:
            return ALL_PROJECTS
        try:
            return project_pattern(project)
        except ValueError as exc:
            raise ValidationError(str(exc), detail={"project": project}) from exc


class TokenService:
    """Issue, list and revoke stored tokens; every change is audited."""

    def __init__(self, context: AppContext, caller: Caller) -> None:
        self._context = context
        self._caller = caller

    @property
    def _workspace(self) -> uuid.UUID:
        return self._context.workspace_id

    def issue(
        self,
        name: str,
        grants: Sequence[Grant] = WRITE_GRANTS,
        *,
        expires_at: datetime | None = None,
    ) -> IssuedToken:
        """Store a new token and return it — the only time its plaintext exists."""
        name = self._name(name)
        try:
            granted = check_token_grants(grants)
        except ValueError as exc:
            raise ValidationError(
                str(exc), detail={"grants": [g.describe() for g in grants]}
            ) from exc
        now = utcnow()
        if expires_at is not None and expires_at <= now:
            raise ValidationError("a token that has already expired would be useless")

        with self._context.uow_factory() as uow:
            token_id, token = generate_stored_token()
            while uow.tokens.get(token_id) is not None:  # pragma: no cover - 48 random bits
                token_id, token = generate_stored_token()
            stored = uow.tokens.add(
                self._workspace,
                StoredToken(
                    id=token_id,
                    name=name,
                    token_hash=hash_token(token),
                    created_at=now,
                    created_by=self._caller.principal.id,
                    expires_at=expires_at,
                ),
            )
            for grant in granted:
                uow.grants.add(
                    self._workspace,
                    token_subject(token_id),
                    grant.role.value,
                    grant.project,
                    by=self._caller.principal.id,
                )
            record(
                uow,
                self._workspace,
                self._caller,
                AuditAction.TOKEN_CREATED,
                target_type="token",
                target_id=token_id,
                changes={
                    "name": name,
                    "grants": [grant.describe() for grant in granted],
                    "expires_at": expires_at.isoformat() if expires_at else None,
                },
            )
            uow.commit()
        logger.info("token %s (%s) issued", name, token_id)
        return IssuedToken(token=token, info=self._info(stored, tuple(granted), now))

    def list(self, *, env_last_used: Mapping[str, datetime] | None = None) -> TokenList:
        """Every token: the stored ones, revoked included, then those in the environment."""
        now = utcnow()
        with self._context.uow_factory(read_only=True) as uow:
            stored = uow.tokens.list(self._workspace)
            grants = uow.grants.for_subjects(
                self._workspace, [token_subject(token.id) for token in stored]
            )
        by_subject: dict[str, list[StoredGrant]] = {}
        for grant in grants:
            by_subject.setdefault(grant.subject, []).append(grant)
        tokens = [
            self._info(token, grants_of(by_subject.get(token_subject(token.id), [])), now)
            for token in stored
        ]
        used = env_last_used or {}
        for principal_id, env_grants in _env_tokens(self._context.settings):
            tokens.append(
                TokenInfo(
                    id=principal_id,
                    name=principal_id,
                    source="environment",
                    grants=list(env_grants),
                    last_used_at=used.get(principal_id),
                )
            )
        return TokenList(tokens=tokens)

    def revoke(self, name_or_id: str) -> TokenInfo:
        """Revoke a stored token by id or name. Revoking a revoked token is not an error."""
        wanted = name_or_id.strip()
        if not wanted:
            raise ValidationError("name the token to revoke")
        if wanted.startswith(("env:", "env-admin:")):
            raise ValidationError(
                f"{wanted} is configured in the environment, and only the environment can "
                "revoke it: remove its hash from TEST_BASE_API_TOKEN_HASHES (or "
                "TEST_BASE_ADMIN_TOKEN_HASHES) and restart.",
                detail={"token": wanted},
            )
        now = utcnow()
        with self._context.uow_factory() as uow:
            token = self._find(uow, wanted)
            if token is None:
                raise NotFoundError(f"no stored token is called or numbered {wanted!r}")
            grants = grants_of(uow.grants.for_subjects(self._workspace, [token_subject(token.id)]))
            if token.revoked_at is not None:
                return self._info(token, grants, now)
            revoked = uow.tokens.revoke(token.id, at=now, by=self._caller.principal.id)
            if revoked is None:  # pragma: no cover - found a moment ago, in this transaction
                raise NotFoundError(f"token {wanted!r} disappeared while being revoked")
            record(
                uow,
                self._workspace,
                self._caller,
                AuditAction.TOKEN_REVOKED,
                target_type="token",
                target_id=token.id,
                changes={"name": token.name},
            )
            uow.commit()
        logger.info("token %s (%s) revoked", token.name, token.id)
        return self._info(revoked, grants, now)

    def _find(self, uow: SqlUnitOfWork, wanted: str) -> StoredToken | None:
        if len(wanted) == STORED_TOKEN_ID_LENGTH:
            found = uow.tokens.get(wanted)
            if found is not None:
                return found
        return uow.tokens.by_name(self._workspace, wanted)

    @staticmethod
    def _name(value: str) -> str:
        try:
            return str(_NAME.validate_python(value.strip()))
        except PydanticValidationError as exc:
            raise ValidationError(
                f"{value!r} is not a token name: it starts with a letter or a digit and may "
                "contain letters, digits, spaces and . _ -",
                detail={"name": value},
            ) from exc

    @staticmethod
    def _info(token: StoredToken, grants: tuple[Grant, ...], now: datetime) -> TokenInfo:
        return TokenInfo(
            id=token.id,
            name=token.name,
            source="stored",
            grants=list(grants),
            state=token.state(now),
            created_at=token.created_at,
            created_by=token.created_by,
            expires_at=token.expires_at,
            revoked_at=token.revoked_at,
            last_used_at=token.last_used_at,
        )
