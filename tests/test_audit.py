"""The audit log: what is recorded, by whom, and what never removes it (ADR-0006 D4 to D6).

Each test drives a real change through the API or a service and reads back the
entry it left — because the promise is not "there is a table", it is "every
audited change has exactly one entry, written in the change's own transaction,
and retention never takes it away".
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from test_base.api.app import create_app
from test_base.config import Settings
from test_base.credentials import hash_token
from test_base.domain.access import AuditAction, Caller, Principal
from test_base.domain.models import FailureDetail, RunContext, utcnow
from test_base.domain.status import TestStatus
from test_base.service.audit import AuditFilter, AuditService, cli_caller, record
from test_base.service.imports import ImportRequest, ImportService
from test_base.service.runtime import create_context
from test_base.storage.models import AuditRow, RunRow
from tests.conftest import EventFactory
from tests.paths import junit

ALPHA = "ths_alpha-publisher-token"
BRAVO = "ths_bravo-publisher-token"
ADMIN = "ths_admin-token-for-audit"


@contextmanager
def server(tmp_path: Path, **overrides: Any) -> Iterator[tuple[Any, Any]]:
    from fastapi.testclient import TestClient

    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "host": "127.0.0.1",
        "store_raw_reports": False,
        "api_token_hashes": [hash_token(ALPHA), hash_token(BRAVO)],
        "admin_token_hashes": [hash_token(ADMIN)],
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


def entries(context: Any, **wanted: Any) -> list[Any]:
    return AuditService(context).page(AuditFilter(limit=500, **wanted)).entries


def actions(context: Any, **wanted: Any) -> list[str]:
    return [entry.action for entry in entries(context, **wanted)]


def as_json(events: list[Any]) -> dict[str, Any]:
    return {"events": [event.model_dump(mode="json", by_alias=True) for event in events]}


# ------------------------------------------------------------------- publishing


def test_opening_a_run_names_who_and_which_request(client: Any) -> None:
    opened = client.post(
        "/api/v1/runs",
        json={"project_key": "pay", "run_key": "build-7"},
        headers={"X-Request-ID": "proxy-abc-123", "User-Agent": "ci/1.0"},
    )
    assert opened.status_code == 201
    assert opened.headers["x-request-id"] == "proxy-abc-123"
    history = client.get(f"/api/v1/runs/{opened.json()['id']}/history").json()["entries"]
    assert len(history) == 1
    entry = history[0]
    assert (entry["action"], entry["actor_id"], entry["via"]) == ("run.opened", "local", "loopback")
    assert entry["project_key"] == "pay"
    assert entry["request_id"] == "proxy-abc-123"
    assert entry["user_agent"] == "ci/1.0"
    assert entry["changes"]["run_key"] == "build-7"


def test_a_request_id_that_does_not_look_like_one_is_replaced(client: Any) -> None:
    response = client.get("/healthz", headers={"X-Request-ID": "has spaces and\ttabs"})
    assert response.headers["x-request-id"] != "has spaces and\ttabs"
    assert len(response.headers["x-request-id"]) == 32


def test_results_are_recorded_once_per_principal_per_run(tmp_path: Path) -> None:
    """The SDK posts one event per test: an entry per batch would be an entry per test."""
    with server(tmp_path) as (api, context):
        run = EventFactory(context.workspace_id, project_key="pay")
        opened = api.post(
            "/api/v1/runs",
            json={"project_key": "pay", "run_id": str(run.run_id)},
            headers=bearer(ALPHA),
        )
        assert opened.status_code == 201
        run._sequence = 2
        suite = run.suite()
        for index in range(3):
            batch = [suite] if index == 0 else []
            batch.append(run.test(f"t{index}", TestStatus.PASSED))
            posted = api.post(
                f"/api/v1/runs/{run.run_id}/events", json=as_json(batch), headers=bearer(ALPHA)
            )
            assert posted.status_code == 200, posted.text
        assert actions(context, target_id=str(run.run_id)) == ["run.opened"]

        # A second token writing into the run is on record from its first event.
        api.post(
            f"/api/v1/runs/{run.run_id}/events",
            json=as_json([run.test("from-bravo", TestStatus.FAILED)]),
            headers=bearer(BRAVO),
        )
        api.post(
            f"/api/v1/runs/{run.run_id}/events",
            json=as_json([run.test("from-bravo-again", TestStatus.PASSED)]),
            headers=bearer(BRAVO),
        )
        history = entries(context, target_id=str(run.run_id))
        assert [entry.action for entry in history] == ["run.published", "run.opened"]
        assert history[0].actor_id.startswith("env:") and history[0].actor_id != history[1].actor_id

        # Forgotten by the process, remembered by the log: still one entry.
        context.publish_memo = type(context.publish_memo)()
        api.post(
            f"/api/v1/runs/{run.run_id}/events",
            json=as_json([run.test("after-restart", TestStatus.PASSED)]),
            headers=bearer(BRAVO),
        )
        assert actions(context, target_id=str(run.run_id)) == ["run.published", "run.opened"]


def test_finishing_a_run_is_recorded_once(client: Any, context: Any) -> None:
    run_id = client.post("/api/v1/runs", json={"project_key": "p"}).json()["id"]
    assert client.post(f"/api/v1/runs/{run_id}/finish", json={}).status_code == 200
    finished = [e for e in entries(context, target_id=run_id) if e.action == "run.finished"]
    assert len(finished) == 1
    assert "status" in finished[0].changes


def test_an_import_is_recorded_and_a_replay_is_not(client: Any, context: Any) -> None:
    def upload() -> Any:
        with junit("simple.xml").open("rb") as handle:
            return client.post(
                "/api/v1/imports",
                files={"file": ("simple.xml", handle, "application/xml")},
                data={"project": "pay", "run_key": "nightly-1"},
            )

    first = upload()
    assert first.status_code == 201, first.text
    run_id = first.json()["run_id"]
    assert upload().status_code == 201
    history = entries(context, target_id=run_id)
    assert [entry.action for entry in history] == ["import.created"]
    assert history[0].changes["files"] == ["simple.xml"]
    assert history[0].changes["adapter"] == "junit-xml"


def test_an_import_on_the_host_is_recorded_as_the_operating_system_user(context: Any) -> None:
    with junit("simple.xml").open("rb") as handle:
        result = ImportService(context).import_stream(
            handle, ImportRequest(project_key="p", filename="simple.xml", context=RunContext())
        )
    (entry,) = entries(context, target_id=str(result.run_id))
    assert entry.action == "import.created"
    assert entry.via == "cli"
    assert entry.actor_id == cli_caller().principal.id


# ---------------------------------------------------------------- decisions


def failing_group(client: Any, context: Any) -> str:
    run = EventFactory(context.workspace_id, project_key="pay")
    events = [run.queued(), run.started(), run.suite()]
    events.append(
        run.test(
            "charges",
            TestStatus.FAILED,
            failure=FailureDetail(type="AssertionError", message="expected 200 but got 502"),
        )
    )
    events.append(run.finished())
    with context.uow_factory() as uow:
        uow.events.apply_events(events)
        uow.commit()
    groups = client.get("/api/v1/failures", params={"window": "30d"}).json()["groups"]
    return str(groups[0]["fingerprint"])


def test_triage_records_each_field_that_moved_from_and_to(client: Any, context: Any) -> None:
    fingerprint = failing_group(client, context)
    patched = client.patch(
        f"/api/v1/failures/{fingerprint}", json={"status": "fixed", "owner": "alice"}
    )
    assert patched.status_code == 200, patched.text
    # The same values again change nothing, and say nothing.
    client.patch(f"/api/v1/failures/{fingerprint}", json={"status": "fixed", "owner": "alice"})
    history = client.get(f"/api/v1/failures/{fingerprint}/history").json()["entries"]
    assert len(history) == 1
    assert history[0]["action"] == "failure.triaged"
    assert history[0]["project_key"] == "pay"
    assert history[0]["changes"] == {
        "status": {"from": "untriaged", "to": "fixed"},
        "owner": {"from": None, "to": "alice"},
    }


def test_a_secret_typed_into_a_note_does_not_reach_the_log(client: Any, context: Any) -> None:
    fingerprint = failing_group(client, context)
    client.patch(
        f"/api/v1/failures/{fingerprint}", json={"note": "rotated it, password=hunter2 now"}
    )
    (entry,) = entries(context, target_id=fingerprint)
    assert "hunter2" not in str(entry.changes)


def test_gate_changes_keep_the_rules_before_and_after(client: Any) -> None:
    client.put("/api/v1/gates/pay", json={"min_pass_rate": 95})
    client.put("/api/v1/gates/pay", json={"min_pass_rate": 90, "max_failures": 0})
    client.delete("/api/v1/gates/pay")
    client.delete("/api/v1/gates/pay")  # clearing a gate it does not have records nothing
    history = client.get("/api/v1/gates/pay/history").json()["entries"]
    assert [entry["action"] for entry in history] == ["gate.cleared", "gate.set", "gate.set"]
    cleared, tightened, first = history
    assert first["changes"]["before"] is None
    assert tightened["changes"]["before"]["min_pass_rate"] == 95
    assert tightened["changes"]["after"]["min_pass_rate"] == 90
    assert cleared["changes"]["after"] is None


# ---------------------------------------------------------------- retention


def test_a_prune_is_recorded_and_the_log_survives_it(client: Any, context: Any) -> None:
    with junit("simple.xml").open("rb") as handle:
        old = ImportService(context).import_stream(
            handle, ImportRequest(project_key="p", filename="simple.xml", context=RunContext())
        )
    with context.uow_factory() as uow:
        row = uow.session.get(RunRow, old.run_id)
        row.started_at = row.created_at = utcnow() - timedelta(days=200)
        uow.commit()
    pruned = client.post(
        "/api/v1/retention/prune", json={"older_than": "90d", "keep_min": 0, "confirm": True}
    )
    assert pruned.json()["runs"] == 1
    assert actions(context, target_type="retention") == ["retention.pruned", "retention.started"]
    assert actions(context, target_id=str(old.run_id)) == ["import.created"], (
        "deleting a run must leave the record of who wrote it"
    )


def test_audit_prune_deletes_only_old_entries_and_records_itself(context: Any) -> None:
    with context.uow_factory() as uow:
        for days in (400, 10):
            record(uow, context.workspace_id, cli_caller(), AuditAction.GATE_SET, target_id="x")
            uow.session.flush()
            newest = uow.session.query(AuditRow).order_by(AuditRow.id.desc()).first()
            newest.at = utcnow() - timedelta(days=days)
        uow.commit()
    service = AuditService(context)
    cutoff = utcnow() - timedelta(days=365)
    assert service.count_older_than(cutoff) == 1
    assert service.prune(cutoff, cli_caller()) == 1
    remaining = actions(context)
    assert remaining == ["audit.pruned", "gate.set"]
    assert entries(context)[0].changes["deleted"] == 1


def test_an_entry_exists_only_if_its_transaction_committed(context: Any) -> None:
    with context.uow_factory() as uow:
        record(uow, context.workspace_id, cli_caller(), AuditAction.GATE_SET, target_id="x")
        # leaving without commit rolls back, entry and all
    assert actions(context) == []


# -------------------------------------------------------------------- access


def test_the_audit_log_needs_the_admin_role_and_history_does_not(tmp_path: Path) -> None:
    with server(tmp_path) as (api, _):
        run_id = api.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(ALPHA)).json()[
            "id"
        ]
        assert api.get("/api/v1/audit", headers=bearer(ALPHA)).status_code == 403
        assert api.get("/api/v1/audit").status_code == 403
        assert api.get(f"/api/v1/runs/{run_id}/history").status_code == 200
        page = api.get("/api/v1/audit", headers=bearer(ADMIN)).json()
        assert "run.opened" in [entry["action"] for entry in page["entries"]]


def test_a_refusal_is_recorded_at_most_once_a_minute(tmp_path: Path) -> None:
    with server(tmp_path) as (api, context):
        for _ in range(3):
            refused = api.post(
                "/api/v1/retention/preview", json={"older_than": "30d"}, headers=bearer(ALPHA)
            )
            assert refused.status_code == 403
            assert refused.json()["detail"] == {"needed": "admin"}
        denied = entries(context, actions=["access.denied"])
        assert len(denied) == 1
        assert denied[0].changes["path"] == "/api/v1/retention/preview"
        assert denied[0].actor_id.startswith("env:")


def test_an_anonymous_refusal_is_not_recorded(tmp_path: Path) -> None:
    with server(tmp_path) as (api, context):
        assert api.post("/api/v1/retention/preview", json={"older_than": "30d"}).status_code == 403
        assert api.post("/api/v1/runs", json={"project_key": "p"}).status_code == 401
        assert actions(context) == []


def test_the_log_pages_newest_first_with_a_cursor(context: Any) -> None:
    caller = Caller(Principal.cli("someone"))
    with context.uow_factory() as uow:
        for index in range(7):
            record(uow, context.workspace_id, caller, AuditAction.GATE_SET, target_id=str(index))
        uow.commit()
    service = AuditService(context)
    first = service.page(AuditFilter(limit=3))
    assert [entry.target_id for entry in first.entries] == ["6", "5", "4"]
    assert first.next_cursor is not None
    second = service.page(AuditFilter(limit=3, before=first.next_cursor))
    assert [entry.target_id for entry in second.entries] == ["3", "2", "1"]
    last = service.page(AuditFilter(limit=3, before=second.next_cursor))
    assert [entry.target_id for entry in last.entries] == ["0"]
    assert last.next_cursor is None
    assert len(list(service.export(AuditFilter()))) == 7
    assert [e.target_id for e in service.page(AuditFilter(actor="someone")).entries][:1] == ["6"]


def test_an_unknown_target_type_is_the_callers_mistake(client: Any) -> None:
    assert client.get("/api/v1/audit", params={"target_type": "spaceship"}).status_code == 422


# ----------------------------------------------------------------------- CLI


@pytest.fixture
def cli_env(tmp_path: Path) -> dict[str, str]:
    import os

    env = {key: value for key, value in os.environ.items() if not key.startswith("TEST_BASE_")}
    env["TEST_BASE_DATA_DIR"] = str(tmp_path / "data")
    env["TEST_BASE_STORE_RAW_REPORTS"] = "false"
    env["TEST_BASE_CONFIG"] = str(tmp_path / "absent.env")
    return env


def test_the_cli_issues_lists_revokes_and_reads_the_log(cli_env: dict[str, str]) -> None:
    from typer.testing import CliRunner

    from test_base.cli import _register
    from test_base.cli import app as cli_app

    _register()
    runner = CliRunner()

    def run(*args: str) -> Any:
        result = runner.invoke(cli_app, list(args), env=cli_env, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result

    issued = run("token", "create", "--name", "ci", "--project", "pay-*", "--json")
    assert '"name": "ci"' in issued.stdout
    assert "pay-*" in run("token", "list").stdout
    run("token", "revoke", "ci")
    listing = run("audit", "list").stdout
    assert "token.revoked" in listing and "token.created" in listing
    exported = run("audit", "export").stdout.strip().splitlines()
    assert len(exported) == 2
    assert "0 audit entries" in run("audit", "prune", "--older-than", "1y").stdout
    refused = runner.invoke(
        cli_app, ["token", "create", "--role", "read"], env=cli_env, catch_exceptions=False
    )
    assert refused.exit_code != 0, "a role needs --name"
