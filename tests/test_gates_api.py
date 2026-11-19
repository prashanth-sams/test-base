"""Quality gates over HTTP, judged from runs that were really stored.

``test_gates.py`` pins down what each rule means. This file checks the parts only
a database can: which run a gate compares with — another branch's, never one
still in flight — that a sharded run stays pending until its last shard, that a
gate is guarded by the admin scope and read by everyone, and that a gate is
configuration rather than history, so retention leaves it alone.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from test_base.api.app import create_app
from test_base.api.security import generate_token, hash_token
from test_base.config import Settings
from test_base.domain.models import FailureDetail, RunContext, utcnow
from test_base.domain.status import TestStatus
from tests.conftest import EventFactory
from tests.paths import junit

PROJECT = "payments-api"
GATE = f"/api/v1/gates/{PROJECT}"

P = TestStatus.PASSED
F = TestStatus.FAILED


def publish(context: Any, events: list[Any]) -> None:
    with context.uow_factory() as uow:
        uow.events.apply_events(events)
        uow.commit()


def stored_run(
    context: Any,
    outcomes: dict[str, TestStatus],
    *,
    branch: str = "main",
    started: datetime | None = None,
    finished: bool = True,
) -> str:
    """A run of these outcomes on ``branch``; its id. Same team, component, type and
    environment every time, so runs on one branch are comparable."""
    run = EventFactory(context.workspace_id, project_key=PROJECT)
    run.start = started or utcnow() - timedelta(minutes=5)
    events = [
        run.queued(context=RunContext(environment="ci", branch=branch)),
        run.started(),
        run.suite(),
    ]
    for name, status in outcomes.items():
        failure = (
            FailureDetail(type="AssertionError", message=f"{name} broke") if status is F else None
        )
        events.append(run.test(name, status, failure=failure))
    if finished:
        events.append(run.finished(finished_at=run.start + timedelta(minutes=2)))
    publish(context, events)
    return str(run.run_id)


def gate_of(client: Any, run_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/runs/{run_id}/gate")
    assert response.status_code == 200, response.text
    return dict(response.json())


def condition(body: dict[str, Any], rule: str) -> dict[str, Any]:
    found = [entry for entry in body["conditions"] if entry["rule"] == rule]
    assert len(found) == 1, [entry["rule"] for entry in body["conditions"]]
    return dict(found[0])


def hours_ago(hours: float) -> datetime:
    return utcnow() - timedelta(hours=hours)


# -------------------------------------------------------------- the verdict


def test_a_run_without_a_project_gate_is_judged_by_the_default(client: Any, context: Any) -> None:
    run_id = stored_run(context, {"adds": P, "removes": F})
    body = gate_of(client, run_id)
    assert body["source"] == "default"
    assert body["verdict"] == "failed"
    assert body["schema_version"] == 1
    assert body["run_id"] == run_id
    assert body["counts"]["failed"] == 1
    assert [item["name"] for item in condition(body, "max_failures")["items"]] == ["removes"]


def test_a_project_gate_replaces_the_default(client: Any, context: Any) -> None:
    run_id = stored_run(context, {"a": P, "b": P, "c": P, "d": F})
    assert client.put(GATE, json={"min_pass_rate": 75}).status_code == 200
    body = gate_of(client, run_id)
    assert body["source"] == "project"
    assert body["verdict"] == "passed", "one failure is within a 75% pass rate"
    assert "max_failures" not in [entry["rule"] for entry in body["conditions"]]


def test_an_unknown_run_is_a_404(client: Any) -> None:
    response = client.get("/api/v1/runs/00000000-0000-4000-8000-000000000000/gate")
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_a_run_still_going_is_pending(client: Any, context: Any) -> None:
    run_id = stored_run(context, {"a": P}, finished=False)
    body = gate_of(client, run_id)
    assert body["verdict"] == "pending"
    assert body["run_status"] == "running"


def test_a_sharded_run_is_pending_until_its_last_shard(client: Any) -> None:
    # Two different reports: the same bytes twice is a replay, and changes nothing.
    def shard(index: int, report: str) -> dict[str, Any]:
        with junit(report).open("rb") as handle:
            response = client.post(
                "/api/v1/imports",
                files={"file": (report, handle)},
                data={"project": PROJECT, "run_key": "pipeline-77", "shard": f"{index}/2"},
            )
        assert response.status_code == 201, response.text
        return dict(response.json())

    run_id = shard(1, "simple.xml")["run_id"]
    body = gate_of(client, run_id)
    assert body["verdict"] == "pending"
    assert condition(body, "run_finished")["observed"] == "1 of 2 shards in"

    shard(2, "nested-suites.xml")
    body = gate_of(client, run_id)
    assert body["verdict"] == "failed", "simple.xml has a failure and an error"
    assert condition(body, "run_finished")["observed"] == "all 2 shards in"


# ------------------------------------------------------------- the baseline


def test_a_pull_request_is_compared_with_main(client: Any, context: Any) -> None:
    stored_run(context, {"adds": P, "totals": P, "old": F}, branch="main", started=hours_ago(3))
    feature = stored_run(
        context, {"adds": P, "totals": F, "old": F}, branch="feature/basket", started=hours_ago(1)
    )
    client.put(GATE, json={"max_newly_failing": 0, "baseline_branch": "main"})

    body = gate_of(client, feature)
    newly = condition(body, "max_newly_failing")
    assert newly["status"] == "failed"
    assert [item["name"] for item in newly["items"]] == ["totals"], "`old` was broken on main too"
    assert body["baseline"]["branch"] == "main"
    assert body["baseline_branch"] == "main"


def test_without_a_baseline_branch_a_branchs_first_run_has_nothing_to_compare(
    client: Any, context: Any
) -> None:
    stored_run(context, {"totals": P}, branch="main", started=hours_ago(3))
    feature = stored_run(context, {"totals": F}, branch="feature/basket", started=hours_ago(1))
    client.put(GATE, json={"max_newly_failing": 0})
    newly = condition(gate_of(client, feature), "max_newly_failing")
    assert newly["status"] == "skipped"


def test_a_baseline_still_in_flight_is_passed_over(client: Any, context: Any) -> None:
    """Half a run's results would make every test it has not reached yet look fine."""
    finished = stored_run(context, {"totals": P}, branch="main", started=hours_ago(3))
    stored_run(context, {}, branch="main", started=hours_ago(2), finished=False)
    feature = stored_run(context, {"totals": F}, branch="feature/basket", started=hours_ago(1))
    client.put(GATE, json={"max_newly_failing": 0, "baseline_branch": "main"})
    body = gate_of(client, feature)
    assert body["baseline"]["run_id"] == finished
    assert condition(body, "max_newly_failing")["status"] == "failed"


def test_the_baseline_is_older_than_the_run_so_a_verdict_never_changes_later(
    client: Any, context: Any
) -> None:
    feature = stored_run(context, {"totals": F}, branch="feature/basket", started=hours_ago(2))
    stored_run(context, {"totals": P}, branch="main", started=hours_ago(1))
    client.put(GATE, json={"max_newly_failing": 0, "baseline_branch": "main"})
    assert condition(gate_of(client, feature), "max_newly_failing")["status"] == "skipped"


def test_the_run_page_comparison_is_unchanged(client: Any, context: Any) -> None:
    """`GET /runs/{id}` still compares with the previous run, finished or not."""
    stored_run(context, {"totals": P}, branch="main", started=hours_ago(3))
    live = stored_run(context, {"totals": P}, branch="main", started=hours_ago(2), finished=False)
    latest = stored_run(context, {"totals": F}, branch="main", started=hours_ago(1))
    detail = client.get(f"/api/v1/runs/{latest}").json()
    assert detail["comparison"]["baseline_run_id"] == live


# ---------------------------------------------------------------- the gates


def test_reading_a_projects_gate(client: Any) -> None:
    default = client.get(GATE).json()
    assert default["configured"] is False
    assert default["rules"]["max_failures"] == 0
    assert default["updated_at"] is None

    client.put(GATE, json={"min_pass_rate": 95, "baseline_branch": "main"})
    own = client.get(GATE).json()
    assert own["configured"] is True
    assert own["rules"]["min_pass_rate"] == 95
    assert own["rules"]["max_failures"] is None, "setting a gate replaces every rule"
    assert own["updated_at"]


def test_listing_gates_names_only_projects_with_one_and_the_default(client: Any) -> None:
    client.put("/api/v1/gates/ledger-worker", json={"max_flaky": 2})
    client.put(GATE, json={"min_pass_rate": 95})
    body = client.get("/api/v1/gates").json()
    assert [gate["project_key"] for gate in body["gates"]] == ["ledger-worker", PROJECT]
    assert body["default"]["max_failures"] == 0


def test_setting_a_gate_twice_keeps_one(client: Any) -> None:
    client.put(GATE, json={"min_pass_rate": 90})
    client.put(GATE, json={"min_pass_rate": 99})
    gates = client.get("/api/v1/gates").json()["gates"]
    assert [gate["rules"]["min_pass_rate"] for gate in gates] == [99]


def test_removing_a_gate_returns_the_project_to_the_default(client: Any, context: Any) -> None:
    run_id = stored_run(context, {"a": P, "b": F})
    client.put(GATE, json={"min_pass_rate": 10})
    assert gate_of(client, run_id)["verdict"] == "passed"
    removed = client.delete(GATE)
    assert removed.status_code == 200
    assert removed.json()["configured"] is False
    assert gate_of(client, run_id)["verdict"] == "failed"
    assert client.delete(GATE).status_code == 200, "removing a gate that is not there is fine"


@pytest.mark.parametrize(
    "body",
    [{"min_pass_rat": 95}, {"min_tests": 0}, {"min_pass_rate": 101}, {"max_failures": "some"}],
)
def test_a_gate_that_cannot_be_judged_by_is_refused(client: Any, body: dict[str, Any]) -> None:
    response = client.put(GATE, json=body)
    assert response.status_code == 422
    assert response.json()["error"] == "validation_error"
    assert client.get(GATE).json()["configured"] is False


def test_a_project_key_that_is_not_one_is_refused(client: Any) -> None:
    response = client.put("/api/v1/gates/not%20ok!", json={"max_failures": 0})
    assert response.status_code == 422
    assert "project key" in response.json()["message"]


def test_a_gate_can_be_set_before_the_projects_first_run(client: Any) -> None:
    """Setting it is the first thing a team does; it must not create an empty project."""
    client.put("/api/v1/gates/brand-new", json={"max_failures": 0})
    assert client.get("/api/v1/gates/brand-new").json()["configured"] is True
    projects = client.get("/api/v1/projects").json()["projects"]
    assert "brand-new" not in [project["key"] for project in projects]


def test_a_gate_outlives_the_runs_retention_deletes(client: Any, context: Any) -> None:
    stored_run(context, {"a": P}, started=utcnow() - timedelta(days=120))
    client.put(GATE, json={"min_pass_rate": 95})
    pruned = client.post(
        "/api/v1/retention/prune", json={"older_than": "30d", "keep_min": 0, "confirm": True}
    )
    assert pruned.json()["runs"] == 1
    assert client.get(GATE).json()["configured"] is True


# --------------------------------------------------------------- the scopes


@pytest.fixture
def guarded(tmp_path: Path) -> Iterator[Any]:
    """A server with a publishing token and an admin token."""
    from fastapi.testclient import TestClient

    from test_base.service.runtime import create_context

    write, admin = generate_token(), generate_token()
    settings = Settings(
        data_dir=tmp_path / "guarded",
        api_token_hashes=[hash_token(write)],
        admin_token_hashes=[hash_token(admin)],
        store_raw_reports=False,
    )
    context = create_context(settings, configure_logs=False)
    with TestClient(create_app(settings, context=context)) as client:
        yield client, context, write, admin
    context.close()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_the_publishing_token_cannot_change_a_gate(guarded: Any) -> None:
    client, _context, write, _admin = guarded
    for response in (
        client.put(GATE, json={"min_pass_rate": 1}, headers=bearer(write)),
        client.put(GATE, json={"min_pass_rate": 1}),
        client.delete(GATE, headers=bearer(write)),
    ):
        assert response.status_code == 403
        assert "administrator token" in response.json()["message"]
    assert client.get(GATE).json()["configured"] is False


def test_the_admin_token_changes_a_gate_and_anyone_may_read_it(guarded: Any) -> None:
    client, context, _write, admin = guarded
    assert client.put(GATE, json={"min_pass_rate": 95}, headers=bearer(admin)).status_code == 200
    assert client.get(GATE).json()["configured"] is True, "reads stay open"
    run_id = stored_run(context, {"a": P})
    assert client.get(f"/api/v1/runs/{run_id}/gate").status_code == 200
    assert client.delete(GATE, headers={"X-API-Key": admin}).status_code == 200


def test_an_open_public_bind_is_not_an_open_gate(tmp_path: Path) -> None:
    """`--insecure-no-auth` opens writes by choice; lowering a gate is a second choice."""
    from fastapi.testclient import TestClient

    from test_base.service.runtime import create_context

    settings = Settings(
        data_dir=tmp_path / "public",
        host="0.0.0.0",
        insecure_no_auth=True,
        store_raw_reports=False,
    )
    context = create_context(settings, configure_logs=False)
    try:
        with TestClient(create_app(settings, context=context)) as client:
            assert client.put(GATE, json={"max_failures": 3}).status_code == 403
    finally:
        context.close()
