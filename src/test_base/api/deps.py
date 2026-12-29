"""FastAPI dependencies — the bridge from the app's state to the service layer.

The :class:`~test_base.service.runtime.AppContext` is created once in the
lifespan handler and hung off ``app.state``. Everything else reaches it through
these dependencies, which keeps the routes free of any knowledge about how the
context was built and lets a test swap the whole thing for a temporary one.

Repository work is synchronous (SQLAlchemy, SQLite), so every route that touches
the database is declared ``def`` rather than ``async def``. FastAPI then runs it
in a worker thread and the event loop — which is also serving SSE streams — is
never blocked by a slow query. Getting this backwards is the classic way to make
a live dashboard stutter whenever somebody imports a large report.

**Every request is resolved to a principal first** (ADR-0006 D1).
:func:`current_principal` turns whatever the request carries into a
:class:`~test_base.domain.access.Principal` — a stored token, an environment
token, the loopback user, the anonymous caller — once per request: FastAPI
caches a dependency for the life of the request, so the guard, the service and
the audit entry all see the same one. The guards below only ask that principal
what it may do; none of them reads a header.

A request is resolved in this order (ADR-0006 D10): a token in
``Authorization`` or ``X-API-Key``; then the dashboard's session cookie; then the
person a trusted reverse proxy names in ``TEST_BASE_IDENTITY_HEADER``. The last
two are *ambient* — the browser sends them on its own — so a write carrying only
one of them must come from this site (D11, :mod:`test_base.api.proxies`).

What an unauthenticated caller may do follows from the settings, exactly as it
did before principals existed:

* a loopback server with no tokens — the laptop — is ``local``, an administrator;
* ``--insecure-no-auth`` on a public interface is ``anonymous`` with writes open
  and deletes closed (ADR-0002 D8);
* with tokens configured, ``anonymous`` may read unless reads need a token, and
  may triage only with ``TEST_BASE_OPEN_TRIAGE=true``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, Request

from test_base.api.proxies import SAFE_METHODS, ProxyTrust
from test_base.api.security import parse_authorization
from test_base.domain.access import (
    ALL_PROJECTS,
    WRITE_GRANTS,
    Caller,
    Grant,
    Principal,
    Role,
)
from test_base.errors import AuthenticationError, AuthorizationError
from test_base.logging import get_logger
from test_base.service.access import Authenticator, refuse
from test_base.service.imports import ImportService
from test_base.service.runs import RunService
from test_base.service.runtime import AppContext

__all__ = [
    "SESSION_COOKIE",
    "Context",
    "CurrentCaller",
    "CurrentPrincipal",
    "Imports",
    "Runs",
    "current_caller",
    "current_principal",
    "deny",
    "get_context",
    "get_import_service",
    "get_run_service",
    "is_admin",
    "require_admin",
    "require_gate_admin",
    "require_maintain",
    "require_read",
    "require_triage",
    "require_write",
]

logger = get_logger(__name__)

#: The dashboard's session cookie (ADR-0006 D10): HttpOnly, SameSite=Strict.
SESSION_COOKIE = "test_base_session"

_UNAUTHENTICATED = (
    "a valid bearer token is required; send it as `Authorization: Bearer <token>` "
    "or `X-API-Key: <token>`"
)


def get_context(request: Request) -> AppContext:
    """The application context for this request."""
    return request.app.state.context  # type: ignore[no-any-return]


def get_authenticator(request: Request) -> Authenticator:
    return request.app.state.authenticator  # type: ignore[no-any-return]


def get_proxies(request: Request) -> ProxyTrust:
    return request.app.state.proxies  # type: ignore[no-any-return]


Context = Annotated[AppContext, Depends(get_context)]


def _presented(authorization: str | None, x_api_key: str | None) -> str | None:
    """The token a request carries. ``X-API-Key`` is accepted beside ``Authorization:
    Bearer`` because a surprising number of CI systems make the second hard to set on a
    generic HTTP step. It is the same token and the same check."""
    return parse_authorization(authorization) or (x_api_key or "").strip() or None


def _ambient(request: Request) -> Principal | None:
    """The person a session cookie or a trusted proxy's header names, or ``None``."""
    context = get_context(request)
    settings = context.settings
    authenticator = get_authenticator(request)
    principal = authenticator.identify_session(request.cookies.get(SESSION_COOKIE))
    if principal is not None:
        return principal
    proxies = get_proxies(request)
    if settings.identity_header and proxies.from_proxy(request):
        login = request.headers.get(settings.identity_header, "").strip()
        if login:
            groups_header = settings.identity_groups_header
            groups = request.headers.get(groups_header, "") if groups_header else ""
            return authenticator.identify_person(login, groups.split(","))
    return None


def resolve_principal(
    request: Request,
    authorization: str | None = None,
    x_api_key: str | None = None,
    *,
    check_origin: bool = True,
) -> Principal:
    """Who is asking.

    Raises only for a cross-site write that a session cookie or a proxy's
    header would otherwise have authorized (ADR-0006 D11); for everything else,
    whether nobody is good enough is the guard's call. Signing in and out make
    their own origin check and pass ``check_origin=False``.
    """
    context = get_context(request)
    settings = context.settings
    principal = get_authenticator(request).identify(_presented(authorization, x_api_key))
    if principal is not None:
        return principal
    ambient = _ambient(request)
    if ambient is not None:
        cross_site = not get_proxies(request).same_origin(request)
        if check_origin and request.method not in SAFE_METHODS and cross_site:
            raise AuthorizationError(
                "this request came from another site, so the dashboard's sign-in does not "
                "count for it; send a token in Authorization instead",
                detail={"needed": "same-origin"},
            )
        return ambient
    if not settings.auth_enabled:
        if settings.is_loopback:
            return Principal.local()
        return Principal.anonymous(WRITE_GRANTS)
    grants = [Grant(role=Role.TRIAGE, project=ALL_PROJECTS)] if settings.open_triage else []
    return Principal.anonymous(grants)


def current_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> Principal:
    """The request's principal (ADR-0006 D1). Cached by FastAPI for the request."""
    return resolve_principal(request, authorization, x_api_key)


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


def request_id_of(request: Request) -> str | None:
    """The id the request-id middleware gave this request (``X-Request-ID``)."""
    value = getattr(request.state, "request_id", None)
    return str(value) if value else None


def client_of(request: Request) -> str | None:
    """The client address an audit entry records — past a trusted proxy, the real one."""
    return get_proxies(request).client(request)


def current_caller(request: Request, principal: CurrentPrincipal) -> Caller:
    """The principal and the request it acted through — what an audit entry names."""
    return Caller(
        principal=principal,
        request_id=request_id_of(request),
        client=client_of(request),
        user_agent=request.headers.get("user-agent"),
    )


CurrentCaller = Annotated[Caller, Depends(current_caller)]


def deny(
    request: Request,
    principal: Principal,
    needed: Role,
    project: str | None,
    message: str | None = None,
) -> AuthorizationError:
    """The 403 for ``principal``, recorded as ``access.denied`` when it names somebody.

    One implementation with the services' refusals
    (:func:`test_base.service.access.refuse`), plus the method and path, which
    only the API knows.
    """
    return refuse(
        get_context(request),
        current_caller(request, principal),
        needed,
        project,
        message,
        changes={"method": request.method, "path": request.url.path},
    )


def require_write(request: Request, principal: CurrentPrincipal) -> None:
    """Guard publishing: the ``publish`` role on some project.

    Which project is known only once the body is read, so the service asks
    again with it (ADR-0006 D7); this guard turns away whoever may publish
    nowhere at all.
    """
    if principal.may(Role.PUBLISH):
        return
    if not principal.authenticated:
        raise AuthenticationError(_UNAUTHENTICATED)
    raise deny(request, principal, Role.PUBLISH, None)


def require_read(request: Request, principal: CurrentPrincipal) -> None:
    """Guard read endpoints — only when the operator asked for that.

    Reads are open by default even with auth on, because the common deployment
    is "anyone in the team may look, only CI may write". Set
    ``TEST_BASE_REQUIRE_AUTH_FOR_READS=true`` to close them too; then any named
    principal reads every project (ADR-0006 D9).
    """
    context = get_context(request)
    if not context.settings.require_auth_for_reads:
        return
    if principal.authenticated and principal.may(Role.READ):
        return
    raise AuthenticationError(_UNAUTHENTICATED)


def require_triage(request: Request, principal: CurrentPrincipal) -> None:
    """Guard triage: the ``triage`` role — which ``TEST_BASE_OPEN_TRIAGE=true`` hands to
    every reader, because the people triaging are the team reading the dashboard, not the
    CI that holds the token. Triage annotates failures and never changes a result."""
    if principal.may(Role.TRIAGE):
        return
    if not principal.authenticated:
        raise AuthenticationError(_UNAUTHENTICATED)
    raise deny(request, principal, Role.TRIAGE, None)


def is_admin(
    request: Request,
    authorization: str | None = None,
    x_api_key: str | None = None,
) -> bool:
    """Whether this caller may run destructive maintenance.

    Two ways in, and no third:

    **An admin token.** A separate list from the write tokens — or a stored token
    issued with ``--admin`` — because the write token is the one that lives in
    every repository's CI settings, and a credential that can post a test result
    must not also be able to delete a year of them (ADR-0002 D8).

    **An unauthenticated loopback instance.** The laptop case: the port is
    reachable only from this machine, and anyone who can reach it can already
    run ``test-base prune`` in a terminal, so refusing here would protect nothing
    and only make the dashboard lie about what it can do.

    Note what is *not* on that list: an instance bound to a public interface with
    ``--insecure-no-auth``. Writes are open there by the operator's explicit
    choice, but "anyone on the network may add data" and "anyone on the network
    may destroy it" are different enough that the second needs saying out loud —
    with an admin token.
    """
    return resolve_principal(request, authorization, x_api_key).is_admin


def require_admin(request: Request, principal: CurrentPrincipal) -> None:
    """Guard destructive maintenance. See :func:`is_admin` for the rules."""
    if principal.is_admin:
        return
    raise deny(
        request,
        principal,
        Role.ADMIN,
        None,
        "this endpoint needs an administrator token. Create one with "
        "`test-base token create --admin` and set TEST_BASE_ADMIN_TOKEN_HASHES, "
        "or run `test-base prune` on the host.",
    )


def require_gate_admin(request: Request, principal: CurrentPrincipal) -> None:
    """Guard changes to a quality gate: the admin scope, by :func:`is_admin`'s rules.

    The publishing token lives in every repository's CI settings, and a token
    that can post a run must not also be able to lower the bar that run is
    judged by — any more than it may delete a year of them (ADR-0005 D2).
    """
    if principal.is_admin:
        return
    raise deny(
        request,
        principal,
        Role.ADMIN,
        None,
        "changing a quality gate needs an administrator token: the publishing token must "
        "not be able to lower the bar its own results are judged by. Create one with "
        "`test-base token create --admin` and set TEST_BASE_ADMIN_TOKEN_HASHES.",
    )


def require_maintain(request: Request, principal: CurrentPrincipal) -> None:
    """Guard changes to a quality gate: ``maintain`` on some project (ADR-0006 D7).

    Which project is in the path; :class:`~test_base.service.gates.GateService`
    asks again with it. ``maintain`` is a role a publishing token can never hold
    (ADR-0006 D8), so the token that posts a project's results still cannot
    lower the bar they are judged by (ADR-0005 D2).
    """
    if principal.may(Role.MAINTAIN):
        return
    # A 403 for the anonymous caller too, as before roles existed: even where
    # writes are open, lowering a gate is a choice that needs a credential.
    raise deny(
        request,
        principal,
        Role.MAINTAIN,
        None,
        "changing a quality gate needs the maintain role on the project, or an administrator "
        "token: the publishing token must not be able to lower the bar its own results are "
        "judged by. Issue one with `test-base token create --name … --role maintain`.",
    )


def get_import_service(context: Context, caller: CurrentCaller) -> ImportService:
    return ImportService(context, caller)


def get_run_service(context: Context, caller: CurrentCaller) -> RunService:
    return RunService(context, caller)


def iter_context(request: Request) -> Iterator[AppContext]:  # pragma: no cover - convenience
    yield get_context(request)


Imports = Annotated[ImportService, Depends(get_import_service)]
Runs = Annotated[RunService, Depends(get_run_service)]
