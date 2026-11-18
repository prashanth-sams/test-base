"""``GET /api/v1/server`` — what this server runs on, read-only.

The Settings page draws its server summary from this, and the Help page its "on
this server" lines. There is deliberately no endpoint that changes the answer:
which database a Test Base writes to is decided where the server runs —
``test-base init``, or ``TEST_BASE_DATABASE_URL`` — and takes effect on a restart.
A control that repoints the database is a control that can send every result
somewhere else, and on a server with a ``PGPASSWORD`` in its environment, the
password with them.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request

from test_base.api.deps import Context, is_admin, require_read
from test_base.api.schemas import ServerDatabase, ServerInfoResponse
from test_base.config import default_config_file
from test_base.logging import get_logger

router = APIRouter(tags=["server"])
logger = get_logger(__name__)


@router.get(
    "/server",
    response_model=ServerInfoResponse,
    summary="What this server runs on",
    dependencies=[Depends(require_read)],
)
def read_server(
    request: Request,
    context: Context,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> ServerInfoResponse:
    database = context.database
    auth_enabled = context.settings.auth_enabled
    if not is_admin(request, authorization, x_api_key):
        return ServerInfoResponse(
            admin=False,
            auth_enabled=auth_enabled,
            database=ServerDatabase(backend=database.backend, label=database.backend_label),
        )

    server = None
    try:
        server = database.server_version()
    except Exception as exc:  # a page that describes the server must not fail with it
        logger.warning("could not read the database server's version: %s", exc)
    settings_file = default_config_file()
    return ServerInfoResponse(
        admin=True,
        auth_enabled=auth_enabled,
        database=ServerDatabase(
            backend=database.backend,
            label=database.backend_label,
            server=server,
            location=database.location,
        ),
        artifacts_dir=str(context.settings.resolved_artifacts_dir),
        settings_file=str(settings_file) if settings_file.is_file() else None,
    )
