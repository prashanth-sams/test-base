"""Who is asking, signing in, and grants for people (ADR-0006 D9 and D10).

``GET /me`` is the request's principal and what it may do. The dashboard reads
it once and shows a form only to someone who can submit it — the rule the
Settings page already followed for retention, everywhere. It is open to every
caller, including the anonymous one: "who am I" is the question a refused
request makes you ask, and the answer is about the caller alone.

``POST /session`` exchanges a token for a dashboard session: an ``HttpOnly``,
``SameSite=Strict`` cookie naming a session stored as a SHA-256 of its value.
The session acts as the token, and ends when the token is revoked or expires.
It is how a person signs in where no reverse proxy does it for them, and how an
administrator uses Settings on a server other machines can reach. ``DELETE
/session`` signs out.

``/access`` holds grants for people and groups — ``user:<login>`` as the proxy
names them, ``group:<name>`` as its groups header lists them — and needs the
``admin`` role.

.. code-block:: shell

    curl -s localhost:8000/api/v1/me -H "Authorization: Bearer $TEST_BASE_TOKEN" | jq .grants
    curl -X POST localhost:8000/api/v1/access -H "Authorization: Bearer $ADMIN" \\
      -H 'content-type: application/json' \\
      -d '{"subject": "group:payments-qa", "role": "triage", "project": "payments-*"}'
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response

from test_base.api.deps import (
    SESSION_COOKIE,
    Context,
    CurrentCaller,
    CurrentPrincipal,
    current_caller,
    get_authenticator,
    get_proxies,
    require_admin,
    resolve_principal,
)
from test_base.api.schemas import GrantRequest, SessionRequest
from test_base.domain.access import GrantInfo, GrantList, PrincipalInfo, Role
from test_base.errors import AuthorizationError
from test_base.service.access import GrantService, SessionService

router = APIRouter(tags=["access"])


@router.get("/me", response_model=PrincipalInfo, summary="Who the server thinks is asking")
def read_me(principal: CurrentPrincipal) -> PrincipalInfo:
    return principal.info()


def _refuse_cross_site(request: Request) -> None:
    """Signing in and out from another site's page is refused (ADR-0006 D11)."""
    if get_proxies(request).browser_says_cross_site(request):
        raise AuthorizationError(
            "signing in to the dashboard has to happen on the dashboard",
            detail={"needed": "same-origin"},
        )


def _cookie_path(request: Request) -> str:
    return (request.scope.get("root_path") or "").rstrip("/") + "/"


@router.post(
    "/session",
    response_model=PrincipalInfo,
    summary="Sign in to the dashboard with a token",
    responses={401: {"description": "The token is not one this server accepts."}},
)
def sign_in(
    request: Request, response: Response, context: Context, body: SessionRequest
) -> PrincipalInfo:
    """Exchange a token for a session cookie. The token is never stored or echoed."""
    _refuse_cross_site(request)
    # Who signs in is whoever the token names; the request contributes only its
    # id, client and user agent to the audit entry.
    caller = current_caller(request, resolve_principal(request, check_origin=False))
    service = SessionService(context, get_authenticator(request))
    cookie, principal, expires = service.start(body.token, caller)
    response.set_cookie(
        SESSION_COOKIE,
        cookie,
        max_age=context.settings.session_hours * 3600,
        expires=expires,
        path=_cookie_path(request),
        httponly=True,
        samesite="strict",
        secure=get_proxies(request).scheme(request) == "https",
    )
    return principal.info()


@router.delete("/session", response_model=PrincipalInfo, summary="Sign out of the dashboard")
def sign_out(request: Request, response: Response, context: Context) -> PrincipalInfo:
    """End this browser's session. Signing out when not signed in is not an error."""
    _refuse_cross_site(request)
    cookie = request.cookies.get(SESSION_COOKIE)
    authenticator = get_authenticator(request)
    signed_in = authenticator.identify_session(cookie)
    if signed_in is not None:
        SessionService(context, authenticator).end(cookie, current_caller(request, signed_in))
    response.delete_cookie(SESSION_COOKIE, path=_cookie_path(request))
    # Who the browser is now: the session has ended, so its cookie names nobody.
    return resolve_principal(request, check_origin=False).info()


@router.get(
    "/access",
    response_model=GrantList,
    summary="List grants for people and groups",
    dependencies=[Depends(require_admin)],
)
def list_access(context: Context, caller: CurrentCaller) -> GrantList:
    return GrantList(
        grants=[
            GrantInfo(
                subject=grant.subject,
                role=Role(grant.role),
                project=grant.project,
                created_at=grant.created_at,
                created_by=grant.created_by,
            )
            for grant in GrantService(context, caller).list()
            if grant.role in Role._value2member_map_
        ]
    )


@router.post(
    "/access",
    response_model=GrantList,
    status_code=201,
    summary="Grant a person or a group a role",
    dependencies=[Depends(require_admin)],
)
def grant_access(context: Context, caller: CurrentCaller, body: GrantRequest) -> GrantList:
    service = GrantService(context, caller)
    service.grant(body.subject, body.role, body.project)
    return list_access(context, caller)


@router.delete(
    "/access",
    response_model=GrantList,
    summary="Take a grant back",
    dependencies=[Depends(require_admin)],
)
def remove_access(
    context: Context,
    caller: CurrentCaller,
    subject: Annotated[str, Query(description="user:<login> or group:<name>.")],
    role: Annotated[Role, Query()],
    project: Annotated[str, Query()] = "*",
) -> GrantList:
    GrantService(context, caller).remove(subject, role, project)
    return list_access(context, caller)
