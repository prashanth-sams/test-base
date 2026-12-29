"""Project permissions: a token may write only where it was granted (ADR-0006 D7 to D9).

Every write path is driven with a token scoped to ``pay-*`` and pointed at
``ledger``: opening a run, importing, posting events, finishing, attaching a
file, triaging and changing a gate. Each must refuse with a 403 that names the
role and the project, and leave an ``access.denied`` entry naming the token.
Reads stay as they were (D9): open by default, and any named principal reads
everything when reads need a token.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from test_base.api.app import create_app
from test_base.config import Settings
from test_base.credentials import hash_token
from test_base.domain.access import Grant, Role
from test_base.domain.models import FailureDetail
from test_base.domain.status import TestStatus
from test_base.service.access import TokenService
from test_base.service.audit import AuditFilter, AuditService, cli_caller
from test_base.service.runtime import create_context
from tests.conftest import EventFactory
from tests.paths import junit

WRITER = "ths_environment-writer-token"


@contextmanager
def server(tmp_path: Path, **overrides: Any) -> Iterator[tuple[Any, Any]]:
    from fastapi.testclient import TestClient

    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "host": "127.0.0.1",
        "store_raw_reports": False,
        "api_token_hashes": [hash_token(WRITER)],
    }
    values.update(overrides)
    settings = Settings(**values)
    context = create_context(settings, configure_logs=False)
    try:
        with TestClient(create_app(settings, context=context)) as client:
            yield client, context
    finally:
        context.close()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def issue(context: Any, name: str, *grants: Grant) -> str:
    return TokenService(context, cli_caller()).issue(name, grants).token


def denied(context: Any) -> list[Any]:
    return AuditService(context).page(AuditFilter(actions=["access.denied"], limit=100)).entries


def refused(response: Any, role: str, project: str) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == {"needed": role, "project": project}


@pytest.fixture
def scoped(tmp_path: Path) -> Iterator[tuple[Any, Any, str]]:
    with server(tmp_path) as (api, context):
        token = issue(
            context,
            "ci-pay",
            Grant(role=Role.PUBLISH, project="pay-*"),
            Grant(role=Role.TRIAGE, project="pay-*"),
        )
        yield api, context, token


# ----------------------------------------------------------------- publishing


def test_a_scoped_token_publishes_inside_its_projects_only(scoped: Any) -> None:
    api, context, token = scoped
    assert api.post(
        "/api/v1/runs", json={"project_key": "pay-api"}, headers=bearer(token)
    ).is_success
    refused(
        api.post("/api/v1/runs", json={"project_key": "ledger"}, headers=bearer(token)),
        "publish",
        "ledger",
    )
    (entry,) = denied(context)
    assert entry.actor_name == "ci-pay"
    assert entry.project_key == "ledger"
    assert entry.changes["needed"] == "publish"


def test_a_scoped_token_cannot_import_into_another_project(scoped: Any) -> None:
    api, _, token = scoped
    with junit("simple.xml").open("rb") as handle:
        response = api.post(
            "/api/v1/imports",
            files={"file": ("simple.xml", handle, "application/xml")},
            data={"project": "ledger"},
            headers=bearer(token),
        )
    refused(response, "publish", "ledger")


def test_writing_into_another_projects_run_is_refused_whatever_the_path(scoped: Any) -> None:
    api, context, token = scoped
    ledger = api.post("/api/v1/runs", json={"project_key": "ledger"}, headers=bearer(WRITER))
    run_id = ledger.json()["id"]
    run = EventFactory(context.workspace_id, project_key="ledger")
    run.run_id = ledger.json()["id"]
    event = run.test("sneaky", TestStatus.PASSED)
    body = {"events": [event.model_dump(mode="json", by_alias=True)]}
    refused(
        api.post(f"/api/v1/runs/{run_id}/events", json=body, headers=bearer(token)),
        "publish",
        "ledger",
    )
    refused(
        api.post(f"/api/v1/runs/{run_id}/finish", json={}, headers=bearer(token)),
        "publish",
        "ledger",
    )
    upload = api.post(
        f"/api/v1/runs/{run_id}/artifacts",
        files={"file": ("shot.png", b"\x89PNG fake", "image/png")},
        headers=bearer(token),
    )
    refused(upload, "publish", "ledger")
    # Asking for an existing run by id must not hand back another project's run.
    reopened = api.post(
        "/api/v1/runs", json={"project_key": "pay-api", "run_id": run_id}, headers=bearer(token)
    )
    refused(reopened, "publish", "ledger")


def test_a_batch_that_opens_a_run_in_another_project_is_refused(scoped: Any) -> None:
    api, context, token = scoped
    run = EventFactory(context.workspace_id, project_key="ledger")
    events = [run.queued(), run.started()]
    body = {"events": [event.model_dump(mode="json", by_alias=True) for event in events]}
    refused(
        api.post(f"/api/v1/runs/{run.run_id}/events", json=body, headers=bearer(token)),
        "publish",
        "ledger",
    )


def test_an_import_reusing_another_projects_run_id_is_refused(scoped: Any) -> None:
    api, _, token = scoped
    run_id = api.post(
        "/api/v1/runs", json={"project_key": "ledger"}, headers=bearer(WRITER)
    ).json()["id"]
    with junit("simple.xml").open("rb") as handle:
        response = api.post(
            "/api/v1/imports",
            files={"file": ("simple.xml", handle, "application/xml")},
            data={"project": "pay-api", "run_id": run_id},
            headers=bearer(token),
        )
    refused(response, "publish", "ledger")


def test_a_read_only_token_cannot_publish_but_reads_when_reads_are_closed(tmp_path: Path) -> None:
    with server(tmp_path, require_auth_for_reads=True) as (api, context):
        reader = issue(context, "dash", Grant(role=Role.READ))
        assert api.get("/api/v1/runs", headers=bearer(reader)).status_code == 200
        assert api.get("/api/v1/runs").status_code == 401
        response = api.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(reader))
        assert response.status_code == 403
        assert response.json()["detail"] == {"needed": "publish"}


def test_an_environment_write_token_still_writes_everywhere(scoped: Any) -> None:
    api, _, _ = scoped
    for project in ("pay-api", "ledger", "anything"):
        assert api.post(
            "/api/v1/runs", json={"project_key": project}, headers=bearer(WRITER)
        ).is_success


# ------------------------------------------------------------------ decisions


def failing_group(context: Any, project: str) -> str:
    run = EventFactory(context.workspace_id, project_key=project)
    failure = FailureDetail(type="AssertionError", message=f"{project} broke")
    events = [
        run.queued(),
        run.started(),
        run.suite(),
        run.test("t", TestStatus.FAILED, failure=failure),
    ]
    with context.uow_factory() as uow:
        uow.events.apply_events([*events, run.finished()])
        uow.commit()
    with context.uow_factory(read_only=True) as uow:
        from test_base.storage.base import RunFilter

        groups = uow.failures.list_groups(RunFilter(workspace_id=context.workspace_id)).groups
    return next(str(g.fingerprint) for g in groups if g.project_key == project)


def test_triage_needs_the_role_on_the_groups_project(scoped: Any) -> None:
    api, context, token = scoped
    mine = failing_group(context, "pay-api")
    theirs = failing_group(context, "ledger")
    assert api.patch(
        f"/api/v1/failures/{mine}", json={"status": "known"}, headers=bearer(token)
    ).is_success
    refused(
        api.patch(f"/api/v1/failures/{theirs}", json={"status": "known"}, headers=bearer(token)),
        "triage",
        "ledger",
    )


def test_a_maintainer_owns_its_projects_gate_and_no_other(tmp_path: Path) -> None:
    with server(tmp_path) as (api, context):
        lead = issue(context, "pay-lead", Grant(role=Role.MAINTAIN, project="pay-api"))
        assert api.put(
            "/api/v1/gates/pay-api", json={"min_pass_rate": 90}, headers=bearer(lead)
        ).is_success
        refused(
            api.put("/api/v1/gates/ledger", json={"min_pass_rate": 1}, headers=bearer(lead)),
            "maintain",
            "ledger",
        )
        assert api.delete("/api/v1/gates/pay-api", headers=bearer(lead)).is_success
        # Maintain includes triage, and nothing that publishes.
        assert (
            api.post(
                "/api/v1/runs", json={"project_key": "pay-api"}, headers=bearer(lead)
            ).status_code
            == 403
        )


# ------------------------------------------------------------------------ /me


def test_me_says_who_is_asking_and_what_it_may_do(scoped: Any) -> None:
    api, _, token = scoped
    me = api.get("/api/v1/me", headers=bearer(token)).json()
    assert me["name"] == "ci-pay"
    assert me["via"] == "token"
    assert me["authenticated"] is True
    assert me["admin"] is False
    assert {(g["role"], g["project"]) for g in me["grants"]} == {
        ("publish", "pay-*"),
        ("triage", "pay-*"),
    }
    anonymous = api.get("/api/v1/me").json()
    assert (anonymous["id"], anonymous["authenticated"], anonymous["grants"]) == (
        "anonymous",
        False,
        [],
    )


def test_me_on_a_laptop_is_the_local_administrator(client: Any) -> None:
    me = client.get("/api/v1/me").json()
    assert (me["id"], me["via"], me["admin"]) == ("local", "loopback", True)
