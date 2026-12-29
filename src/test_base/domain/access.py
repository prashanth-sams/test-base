"""Who is asking, and what they may do (ADR-0006).

Every request is resolved to a :class:`Principal` before any guard runs — a
stored token, an environment token, a person the proxy signed in, the anonymous
caller of an open server — and every decision about it is made by one function,
:func:`authorize`. That is the promise :func:`test_base.domain.gates.evaluate_gate`
makes about verdicts, made about access: the API, the CLI and the dashboard ask
the same function, so they cannot disagree about the same caller.

**Roles nest, grants do not.** There are five roles (:class:`Role`); ``publish``,
``triage`` and ``maintain`` include ``read``, ``maintain`` includes ``triage``,
and ``admin`` includes everything on every project. A :class:`Grant` gives one
role on one project pattern — a key, a prefix glob such as ``payments-*``, or
``*`` — and a principal holds as many grants as it needs. Nothing is inherited
from anything else: what a principal may do is exactly the union of its grants.

**A token never both publishes and maintains** (ADR-0006 D8). The credential
that posts a project's results must not be able to lower the bar they are judged
by (ADR-0005 D2); :func:`check_token_grants` makes that an invariant of the
grants rather than a property of two hard-coded scopes.

**Who did what is not on the results** (ADR-0006 D12). ``TestRun`` and its
siblings refuse unknown fields and are validated by every SDK in the field, so
a ``published_by`` on them would break the clients reading a newer server. The
audit log carries it instead, and the models it is read through — like every
other model in this module — ignore fields they do not know, so an older CLI
keeps reading a newer server's answers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "ADMIN_GRANTS",
    "ALL_PROJECTS",
    "WRITE_GRANTS",
    "AuditAction",
    "AuditEntry",
    "AuditPage",
    "AuthMethod",
    "Caller",
    "Grant",
    "GrantInfo",
    "GrantList",
    "IssuedToken",
    "Principal",
    "PrincipalInfo",
    "Role",
    "TokenInfo",
    "TokenList",
    "authorize",
    "check_token_grants",
    "project_matches",
    "project_pattern",
    "role_allows",
]

#: The pattern every project matches.
ALL_PROJECTS = "*"

#: A project key (``test_base.domain.models.Slug``), optionally ending in ``*``.
_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\- ]{0,118}\*?")


class _Answer(BaseModel):
    """Produced by a server, read by a client that may be older than it."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


# ----------------------------------------------------------------- principals


class AuthMethod(StrEnum):
    """How a principal proved who it is — the ``via`` of ADR-0006 D1."""

    TOKEN = "token"  # noqa: S105 - the name of a method, not a credential
    """A token from the token store."""
    ENV = "env"
    """A token from ``TEST_BASE_API_TOKEN_HASHES`` or ``TEST_BASE_ADMIN_TOKEN_HASHES``."""
    PROXY = "proxy"
    """A person a trusted reverse proxy signed in."""
    SESSION = "session"
    """A person signed in to the dashboard with a personal token."""
    LOOPBACK = "loopback"
    """Anyone, on a loopback server with no tokens configured."""
    OPEN = "open"
    """An unauthenticated caller, where that is allowed."""
    CLI = "cli"
    """A command run on the host, against the database directly."""


class Role(StrEnum):
    """What a grant allows. See the module docstring for how they nest."""

    READ = "read"
    PUBLISH = "publish"
    TRIAGE = "triage"
    MAINTAIN = "maintain"
    ADMIN = "admin"


_IMPLIES: dict[Role, frozenset[Role]] = {
    Role.READ: frozenset({Role.READ}),
    Role.PUBLISH: frozenset({Role.PUBLISH, Role.READ}),
    Role.TRIAGE: frozenset({Role.TRIAGE, Role.READ}),
    Role.MAINTAIN: frozenset({Role.MAINTAIN, Role.TRIAGE, Role.READ}),
    Role.ADMIN: frozenset(Role),
}


def role_allows(granted: Role, wanted: Role) -> bool:
    """Whether holding ``granted`` is enough for something that needs ``wanted``.

    >>> role_allows(Role.MAINTAIN, Role.TRIAGE)
    True
    >>> role_allows(Role.PUBLISH, Role.TRIAGE)
    False
    """
    return wanted in _IMPLIES[granted]


def project_pattern(value: str) -> str:
    """Validate a project pattern: ``*``, a project key, or a key prefix ending in ``*``.

    >>> project_pattern(" payments-* ")
    'payments-*'
    """
    candidate = value.strip()
    if candidate == ALL_PROJECTS or _PATTERN.fullmatch(candidate):
        return candidate
    raise ValueError(
        f"{value!r} is not a project pattern: use a project key, a prefix ending in * "
        "(payments-*), or * for every project"
    )


def project_matches(pattern: str, project_key: str | None) -> bool:
    """Whether ``pattern`` covers ``project_key``. Only ``*`` covers "no project".

    >>> project_matches("payments-*", "payments-api")
    True
    >>> project_matches("payments-*", "payments")
    False
    >>> project_matches("payments-api", "payments-api")
    True
    """
    if pattern == ALL_PROJECTS:
        return True
    if project_key is None:
        return False
    if pattern.endswith("*"):
        return project_key.startswith(pattern[:-1])
    return project_key == pattern


class Grant(_Answer):
    """One role on one project pattern."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    role: Role
    project: str = Field(
        default=ALL_PROJECTS,
        description="A project key, a prefix ending in * (payments-*), or * for every project.",
    )

    @field_validator("project")
    @classmethod
    def _pattern(cls, value: str) -> str:
        return project_pattern(value)

    def describe(self) -> str:
        """``publish on payments-*`` — how a grant reads in a table."""
        if self.role is Role.ADMIN:
            return "admin"
        where = "every project" if self.project == ALL_PROJECTS else self.project
        return f"{self.role.value} on {where}"


#: What an environment write token, and a stored token issued without roles, may do —
#: exactly what the write scope allowed before ADR-0006 (D3).
WRITE_GRANTS: tuple[Grant, ...] = (
    Grant(role=Role.PUBLISH, project=ALL_PROJECTS),
    Grant(role=Role.TRIAGE, project=ALL_PROJECTS),
)

#: What an administrator may do: everything, everywhere.
ADMIN_GRANTS: tuple[Grant, ...] = (Grant(role=Role.ADMIN, project=ALL_PROJECTS),)


@dataclass(frozen=True, slots=True)
class Principal:
    """A resolved caller: who it is, how it proved it, and what it may do.

    ``id`` is stable and is what the audit log keys on; ``name`` is for people,
    and is copied into each audit entry so the entry still reads correctly after
    the token it names is revoked.
    """

    id: str
    name: str
    via: AuthMethod
    grants: tuple[Grant, ...] = ()
    groups: tuple[str, ...] = ()

    @property
    def is_admin(self) -> bool:
        return any(grant.role is Role.ADMIN for grant in self.grants)

    @property
    def authenticated(self) -> bool:
        """False for the anonymous caller of an open server; true for everyone named."""
        return self.via is not AuthMethod.OPEN

    def may(self, role: Role, project: str | None = None) -> bool:
        """Shorthand for :func:`authorize`."""
        return authorize(self, role, project)

    @classmethod
    def local(cls) -> Principal:
        """Anyone on a loopback server with no tokens: the laptop case.

        An administrator, because anyone who can reach that port can already run
        ``test-base prune`` in a terminal (ADR-0002 D8).
        """
        return cls(id="local", name="local", via=AuthMethod.LOOPBACK, grants=ADMIN_GRANTS)

    @classmethod
    def anonymous(cls, grants: Iterable[Grant] = ()) -> Principal:
        """The unauthenticated caller, with whatever the server's settings leave open."""
        return cls(id="anonymous", name="anonymous", via=AuthMethod.OPEN, grants=tuple(grants))

    @classmethod
    def cli(cls, user: str) -> Principal:
        """A command run on the host. Whoever can run it there already owns the database."""
        name = user.strip() or "unknown"
        return cls(id=f"cli:{name}", name=name, via=AuthMethod.CLI, grants=ADMIN_GRANTS)

    def info(self) -> PrincipalInfo:
        return PrincipalInfo(
            id=self.id,
            name=self.name,
            via=self.via.value,
            grants=list(self.grants),
            groups=list(self.groups),
            admin=self.is_admin,
            authenticated=self.authenticated,
        )


@dataclass(frozen=True, slots=True)
class Caller:
    """A principal, and the request it acted through — everything an audit entry names.

    The service layer is handed one of these rather than a principal alone, so
    an entry it writes can name the request id and the client address without
    the service knowing what HTTP is. The CLI's caller has no request at all.
    """

    principal: Principal
    request_id: str | None = None
    client: str | None = None
    user_agent: str | None = None


def authorize(principal: Principal, role: Role, project: str | None = None) -> bool:
    """Whether ``principal`` may do something that needs ``role`` on ``project``.

    The only function that answers this. ``project=None`` asks "on some
    project" — what a guard asks before it knows which project a request is
    about; the service asks again with the project once it does. An ``admin``
    grant covers every project whatever its pattern says.

    >>> grants = (Grant(role=Role.PUBLISH, project="payments-*"),)
    >>> ci = Principal("token:1", "ci", AuthMethod.TOKEN, grants)
    >>> authorize(ci, Role.PUBLISH, "payments-api"), authorize(ci, Role.PUBLISH, "ledger")
    (True, False)
    >>> authorize(ci, Role.PUBLISH), authorize(ci, Role.TRIAGE)
    (True, False)
    """
    for grant in principal.grants:
        if not role_allows(grant.role, role):
            continue
        if grant.role is Role.ADMIN or project is None:
            return True
        if project_matches(grant.project, project):
            return True
    return False


def check_token_grants(grants: Iterable[Grant]) -> list[Grant]:
    """The grants a new token may carry, deduplicated — or a ``ValueError`` saying why not.

    Two rules. ``admin`` stands alone: it already covers everything, and a token
    that is "admin and publish" reads like a token that is not quite admin. And
    a token never holds both ``publish`` and ``maintain`` (ADR-0006 D8).
    """
    unique = list(dict.fromkeys(grants))
    if not unique:
        raise ValueError("a token needs at least one role")
    roles = {grant.role for grant in unique}
    if Role.ADMIN in roles:
        if len(roles) > 1:
            raise ValueError("an admin token already holds every role; give it no other")
        return [Grant(role=Role.ADMIN, project=ALL_PROJECTS)]
    if Role.PUBLISH in roles and Role.MAINTAIN in roles:
        raise ValueError(
            "a token may not both publish and maintain: the credential that posts a "
            "project's results must not be able to change the gate they are judged by. "
            "Issue two tokens."
        )
    return unique


# ------------------------------------------------------------------- audit


class AuditAction(StrEnum):
    """Every action the audit log records (ADR-0006 D5).

    The values are a contract — scripts filter on them — so a new action is an
    addition and an existing one is never renamed.
    """

    RUN_OPENED = "run.opened"
    RUN_PUBLISHED = "run.published"
    RUN_FINISHED = "run.finished"
    IMPORT_CREATED = "import.created"
    FAILURE_TRIAGED = "failure.triaged"
    GATE_SET = "gate.set"
    GATE_CLEARED = "gate.cleared"
    RETENTION_STARTED = "retention.started"
    RETENTION_PRUNED = "retention.pruned"
    AUDIT_PRUNED = "audit.pruned"
    TOKEN_CREATED = "token.created"  # noqa: S105 - an action's name
    TOKEN_REVOKED = "token.revoked"  # noqa: S105 - an action's name
    ACCESS_GRANTED = "access.granted"
    ACCESS_REMOVED = "access.removed"
    ACCESS_DENIED = "access.denied"
    SESSION_STARTED = "session.started"
    SESSION_ENDED = "session.ended"


class AuditEntry(_Answer):
    """One row of the audit log, as the API and the CLI show it."""

    id: int
    at: AwareDatetime
    actor_id: str
    actor_name: str
    via: str = Field(description="How the actor authenticated: token, env, proxy, session, …")
    action: str = Field(description="What happened: run.opened, gate.set, token.revoked, …")
    project_key: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    changes: dict[str, Any] = Field(default_factory=dict)
    request_id: str | None = None
    client: str | None = None
    user_agent: str | None = None


class AuditPage(_Answer):
    """A page of audit entries, newest first."""

    entries: list[AuditEntry] = Field(default_factory=list)
    next_cursor: int | None = Field(
        default=None, description="Pass as `before` for the next page; null on the last one."
    )


# ------------------------------------------------------------------- tokens


class TokenInfo(_Answer):
    """A token as an administrator sees it: everything but the token."""

    id: str
    name: str
    source: Literal["stored", "environment"]
    grants: list[Grant] = Field(default_factory=list)
    state: Literal["active", "expired", "revoked"] = "active"
    created_at: AwareDatetime | None = None
    created_by: str | None = None
    expires_at: AwareDatetime | None = None
    revoked_at: AwareDatetime | None = None
    last_used_at: AwareDatetime | None = None


class TokenList(_Answer):
    tokens: list[TokenInfo] = Field(default_factory=list)


class IssuedToken(_Answer):
    """The answer to issuing a token: the only time its plaintext exists."""

    token: str = Field(description="Shown once. Test Base keeps only its hash.")
    info: TokenInfo


class PrincipalInfo(_Answer):
    """``GET /api/v1/me``: who the server thinks is asking, and what it may do."""

    id: str
    name: str
    via: str
    grants: list[Grant] = Field(default_factory=list)
    groups: list[str] = Field(default_factory=list)
    admin: bool = False
    authenticated: bool = False


class GrantInfo(_Answer):
    """A grant to a person or a group, as an administrator sees it (ADR-0006 D10)."""

    subject: str = Field(description="user:<login> or group:<name>.")
    role: Role
    project: str = ALL_PROJECTS
    created_at: AwareDatetime | None = None
    created_by: str | None = None


class GrantList(_Answer):
    grants: list[GrantInfo] = Field(default_factory=list)
