"""The token store over HTTP — issue, list and revoke (ADR-0006 D2).

Every route here needs the ``admin`` role. ``POST /tokens`` is the only answer
that ever contains a token: Test Base keeps a PBKDF2 hash and nothing that can
give the token back, so a lost token is revoked and replaced, never recovered.

.. code-block:: shell

    curl -X POST localhost:8000/api/v1/tokens \\
      -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" -H 'content-type: application/json' \\
      -d '{"name": "ci-payments", "projects": ["payments-*"], "expires_in": "90d"}'

    curl -X DELETE localhost:8000/api/v1/tokens/ci-payments \\
      -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN"

Environment tokens are listed too, named by their salt, and cannot be revoked
here: they live in the server's environment, and only the environment can take
them away.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from test_base.api.deps import Context, CurrentCaller, require_admin
from test_base.api.schemas import TokenRequest
from test_base.domain.access import (
    ADMIN_GRANTS,
    ALL_PROJECTS,
    WRITE_GRANTS,
    Grant,
    IssuedToken,
    Role,
    TokenInfo,
    TokenList,
)
from test_base.domain.models import utcnow
from test_base.errors import ConfigurationError, ValidationError
from test_base.service.access import TokenService, enable_auth_if_tokens_stored
from test_base.service.retention import parse_duration

router = APIRouter(tags=["access"], dependencies=[Depends(require_admin)])

_ADMIN_ONLY: dict[int | str, dict[str, Any]] = {
    403: {"description": "An administrator token is required."}
}


def requested_grants(body: TokenRequest) -> tuple[Grant, ...]:
    """The grants a token request asks for: every role on every project pattern listed."""
    if body.admin:
        if body.roles or body.projects:
            raise ValidationError(
                "an admin token holds every role on every project; send no others"
            )
        return ADMIN_GRANTS
    if not body.roles:
        if not body.projects:
            return WRITE_GRANTS
        roles = [Role.PUBLISH, Role.TRIAGE]
    else:
        roles = list(body.roles)
    if Role.ADMIN in roles:
        raise ValidationError('ask for an admin token with "admin": true')
    projects = body.projects or [ALL_PROJECTS]
    return tuple(Grant(role=role, project=project) for role in roles for project in projects)


@router.get("/tokens", response_model=TokenList, summary="List tokens", responses=_ADMIN_ONLY)
def list_tokens(request: Request, context: Context, caller: CurrentCaller) -> TokenList:
    """Stored tokens, revoked ones included, and the tokens configured in the environment."""
    authenticator = request.app.state.authenticator
    return TokenService(context, caller).list(env_last_used=authenticator.env_last_used())


@router.post(
    "/tokens",
    response_model=IssuedToken,
    status_code=201,
    summary="Issue a token",
    responses={
        **_ADMIN_ONLY,
        409: {"description": "A token with that name exists and is not revoked."},
    },
)
def issue_token(context: Context, caller: CurrentCaller, body: TokenRequest) -> IssuedToken:
    """Store a new token and return it — the only time it is ever shown."""
    expires_at = None
    if body.expires_in:
        try:
            expires_at = utcnow() + parse_duration(body.expires_in)
        except ConfigurationError as exc:
            # The same grammar as `prune --older-than`; from a client, a typo is a 422.
            raise ValidationError(exc.message, detail=exc.detail) from exc
    issued = TokenService(context, caller).issue(
        body.name, requested_grants(body), expires_at=expires_at
    )
    enable_auth_if_tokens_stored(context)
    return issued


@router.delete(
    "/tokens/{token}",
    response_model=TokenInfo,
    summary="Revoke a token",
    responses={**_ADMIN_ONLY, 404: {"description": "No stored token has that name or id."}},
)
def revoke_token(context: Context, caller: CurrentCaller, token: str) -> TokenInfo:
    """Revoke a stored token by name or id. It stops working on the next request."""
    return TokenService(context, caller).revoke(token)
