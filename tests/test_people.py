"""People in the dashboard: the proxy's word, personal-token sessions, grants (ADR-0006 D10, D11).

The proxy's identity header is believed only from a trusted proxy; a session
acts as the token it was opened with and ends when that token does; and a write
that only an ambient credential — a cookie, a proxy header — authorizes must
come from this site. ``TestClient`` connects as the peer ``testclient`` and
addresses the host ``testserver``, which is what the settings below trust.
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
from test_base.domain.access import ADMIN_GRANTS, Grant, Role
from test_base.domain.models import FailureDetail
from test_base.domain.status import TestStatus
from test_base.service.access import GrantService, TokenService
from test_base.service.audit import AuditFilter, AuditService, cli_caller
from test_base.service.runtime import create_context
from tests.conftest import EventFactory

WRITER = "ths_environment-writer-for-people"
ADMIN = "ths_environment-admin-for-people"
SAME_SITE = {"Sec-Fetch-Site": "same-origin"}


@contextmanager
def server(tmp_path: Path, **overrides: Any) -> Iterator[tuple[Any, Any]]:
    from fastapi.testclient import TestClient

    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "host": "127.0.0.1",
        "store_raw_reports": False,
        "api_token_hashes": [hash_token(WRITER)],
        "admin_token_hashes": [hash_token(ADMIN)],
        "identity_header": "X-Forwarded-Email",
        "identity_groups_header": "X-Forwarded-Groups",
        "trusted_proxies": ["testclient"],
    }
    values.update(overrides)
    settings = Settings(**values)
    context = create_context(settings, configure_logs=False)
    try:
        with TestClient(create_app(settings, context=context)) as client:
            yield client, context
    finally:
        context.close()


def person(email: str, groups: str = "", **extra: str) -> dict[str, str]:
    headers = {"X-Forwarded-Email": email, **extra}
    if groups:
        headers["X-Forwarded-Groups"] = groups
    return headers


def entries(context: Any, *actions: str) -> list[Any]:
    return AuditService(context).page(AuditFilter(actions=list(actions), limit=100)).entries


def failing_group(context: Any, project: str) -> str:
    run = EventFactory(context.workspace_id, project_key=project)
    failure = FailureDetail(type="AssertionError", message=f"{project} broke")
    events = [run.queued(), run.started(), run.suite()]
    events += [run.test("t", TestStatus.FAILED, failure=failure), run.finished()]
    with context.uow_factory() as uow:
        uow.events.apply_events(events)
        uow.commit()
    from test_base.storage.base import RunFilter

    with context.uow_factory(read_only=True) as uow:
        groups = uow.failures.list_groups(RunFilter(workspace_id=context.workspace_id)).groups
    return next(str(g.fingerprint) for g in groups if g.project_key == project)


# --------------------------------------------------------------- the proxy


def test_the_proxy_names_the_person_only_when_it_is_trusted(tmp_path: Path) -> None:
    with server(tmp_path) as (api, _):
        me = api.get("/api/v1/me", headers=person("Alice@Example.com")).json()
        assert (me["id"], me["name"], me["via"]) == (
            "user:alice@example.com",
            "Alice@Example.com",
            "proxy",
        )
    with server(tmp_path / "untrusted", trusted_proxies=[]) as (api, _):
        me = api.get("/api/v1/me", headers=person("alice@example.com")).json()
        assert me["id"] == "anonymous", "anyone can type a header"


def test_a_persons_grants_come_from_their_name_their_groups_and_the_default(
    tmp_path: Path,
) -> None:
    with server(tmp_path, default_person_role="read") as (api, context):
        grants = GrantService(context, cli_caller())
        grants.grant("group:payments-qa", Role.TRIAGE, "pay-*")
        grants.grant("user:bob@example.com", Role.MAINTAIN, "ledger")
        alice = api.get("/api/v1/me", headers=person("alice@example.com", "payments-qa, other"))
        assert {(g["role"], g["project"]) for g in alice.json()["grants"]} == {
            ("triage", "pay-*"),
            ("read", "*"),
        }
        assert alice.json()["groups"] == ["payments-qa", "other"]
        bob = api.get("/api/v1/me", headers=person("BOB@example.com"))
        assert ("maintain", "ledger") in {(g["role"], g["project"]) for g in bob.json()["grants"]}

        mine = failing_group(context, "pay-api")
        theirs = failing_group(context, "ledger")
        headers = person("alice@example.com", "payments-qa", **SAME_SITE)
        assert api.patch(
            f"/api/v1/failures/{mine}", json={"owner": "alice"}, headers=headers
        ).is_success
        refused = api.patch(f"/api/v1/failures/{theirs}", json={"owner": "x"}, headers=headers)
        assert refused.status_code == 403
        (triaged,) = entries(context, "failure.triaged")
        assert (triaged.actor_id, triaged.via) == ("user:alice@example.com", "proxy")


def test_a_write_carried_only_by_the_proxy_header_must_come_from_this_site(
    tmp_path: Path,
) -> None:
    with server(tmp_path, default_person_role="triage") as (api, context):
        fingerprint = failing_group(context, "pay-api")
        url = f"/api/v1/failures/{fingerprint}"
        body = {"owner": "carol"}
        bare = api.patch(url, json=body, headers=person("carol@example.com"))
        assert bare.status_code == 403
        assert bare.json()["detail"] == {"needed": "same-origin"}
        cross = person("carol@example.com", **{"Sec-Fetch-Site": "cross-site"})
        assert api.patch(url, json=body, headers=cross).status_code == 403
        forged_origin = person("carol@example.com", Origin="https://evil.example")
        assert api.patch(url, json=body, headers=forged_origin).status_code == 403
        own_origin = person("carol@example.com", Origin="http://testserver")
        assert api.patch(url, json=body, headers=own_origin).is_success
        assert api.patch(
            url, json=body, headers=person("carol@example.com", **SAME_SITE)
        ).is_success
        # A bearer token is not ambient and needs no proof of origin.
        assert api.post(
            "/api/v1/runs", json={"project_key": "p"}, headers={"Authorization": f"Bearer {WRITER}"}
        ).is_success


def test_the_client_address_is_read_past_a_trusted_proxy_only(tmp_path: Path) -> None:
    headers = {"Authorization": f"Bearer {WRITER}", "X-Forwarded-For": "203.0.113.9, 198.51.100.4"}
    with server(tmp_path) as (api, context):
        api.post("/api/v1/runs", json={"project_key": "p"}, headers=headers)
        (opened,) = entries(context, "run.opened")
        assert opened.client == "198.51.100.4", "the rightmost hop the proxy saw"
    with server(tmp_path / "direct", trusted_proxies=[]) as (api, context):
        api.post("/api/v1/runs", json={"project_key": "p"}, headers=headers)
        (opened,) = entries(context, "run.opened")
        assert opened.client == "testclient", "a client cannot pick its own address"


# ---------------------------------------------------------------- sessions


def test_a_token_signs_the_browser_in_with_a_cookie_it_cannot_read(tmp_path: Path) -> None:
    with server(tmp_path, identity_header=None) as (api, context):
        token = TokenService(context, cli_caller()).issue("dana", ADMIN_GRANTS).token
        signed = api.post("/api/v1/session", json={"token": token}, headers=SAME_SITE)
        assert signed.status_code == 200, signed.text
        cookie = signed.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert token not in signed.text, "the token is never echoed"
        me = api.get("/api/v1/me").json()
        assert (me["name"], me["via"], me["admin"]) == ("dana", "session", True)
        assert api.get("/api/v1/retention").json()["admin"] is True, "Settings, from a browser"
        (started,) = entries(context, "session.started")
        assert started.actor_name == "dana"

        prune = {"older_than": "30d", "confirm": True}
        assert api.post("/api/v1/retention/prune", json=prune).status_code == 403, "no origin"
        assert api.post("/api/v1/retention/prune", json=prune, headers=SAME_SITE).is_success


def test_a_session_ends_when_its_token_is_revoked(tmp_path: Path) -> None:
    with server(tmp_path, identity_header=None) as (api, context):
        tokens = TokenService(context, cli_caller())
        token = tokens.issue("erin", [Grant(role=Role.TRIAGE)]).token
        api.post("/api/v1/session", json={"token": token}, headers=SAME_SITE)
        assert api.get("/api/v1/me").json()["via"] == "session"
        tokens.revoke("erin")
        assert api.get("/api/v1/me").json()["id"] == "anonymous"


def test_signing_out_ends_the_session_and_is_recorded(tmp_path: Path) -> None:
    with server(tmp_path, identity_header=None) as (api, context):
        api.post("/api/v1/session", json={"token": ADMIN}, headers=SAME_SITE)
        assert api.get("/api/v1/me").json()["via"] == "session", "an environment token too"
        cookie = api.cookies.get("test_base_session")
        out = api.delete("/api/v1/session", headers=SAME_SITE)
        assert out.status_code == 200
        assert out.json()["id"] == "anonymous"
        assert len(entries(context, "session.ended")) == 1
        # The old cookie, replayed by hand, names nobody now.
        api.cookies.set("test_base_session", cookie)
        assert api.get("/api/v1/me").json()["id"] == "anonymous"


def test_signing_in_refuses_bad_tokens_and_other_sites(tmp_path: Path) -> None:
    with server(tmp_path, identity_header=None) as (api, _):
        assert api.post("/api/v1/session", json={"token": "ths_nope"}).status_code == 401
        cross = {"Sec-Fetch-Site": "cross-site"}
        assert api.post("/api/v1/session", json={"token": ADMIN}, headers=cross).status_code == 403
        assert "test_base_session" not in api.cookies


# ------------------------------------------------------------------ grants


def test_grants_for_people_are_an_administrators_and_are_audited(tmp_path: Path) -> None:
    with server(tmp_path) as (api, context):
        admin = {"Authorization": f"Bearer {ADMIN}"}
        body = {"subject": "group:payments-qa", "role": "triage", "project": "pay-*"}
        assert (
            api.post(
                "/api/v1/access", json=body, headers={"Authorization": f"Bearer {WRITER}"}
            ).status_code
            == 403
        )
        added = api.post("/api/v1/access", json=body, headers=admin)
        assert added.status_code == 201
        assert [(g["subject"], g["role"], g["project"]) for g in added.json()["grants"]] == [
            ("group:payments-qa", "triage", "pay-*")
        ]
        bad = api.post("/api/v1/access", json={**body, "subject": "token:abc"}, headers=admin)
        assert bad.status_code == 422
        removed = api.delete(
            "/api/v1/access",
            params={"subject": "group:payments-qa", "role": "triage", "project": "pay-*"},
            headers=admin,
        )
        assert removed.json()["grants"] == []
        assert [e.action for e in entries(context, "access.granted", "access.removed")] == [
            "access.removed",
            "access.granted",
        ]


def test_the_cli_grants_and_takes_back(tmp_path: Path) -> None:
    import os

    from typer.testing import CliRunner

    from test_base.cli import _register
    from test_base.cli import app as cli_app

    env = {key: value for key, value in os.environ.items() if not key.startswith("TEST_BASE_")}
    env["TEST_BASE_DATA_DIR"] = str(tmp_path / "data")
    env["TEST_BASE_CONFIG"] = str(tmp_path / "absent.env")
    _register()
    runner = CliRunner()

    def run(*args: str) -> str:
        result = runner.invoke(cli_app, list(args), env=env, catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.stdout

    assert "granted" in run("access", "grant", "user:Fay@Example.com", "maintain", "-p", "ledger")
    assert "already held" in run(
        "access", "grant", "user:fay@example.com", "maintain", "-p", "ledger"
    )
    assert "user:fay@example.com" in run("access", "list")
    assert "removed" in run("access", "revoke", "user:fay@example.com", "maintain", "-p", "ledger")
    assert "No grants" in run("access", "list")


@pytest.mark.parametrize("value", ["10.0.0.0/8", "192.168.1.4", "::1", "proxy.internal"])
def test_trusted_proxies_accept_addresses_networks_and_names(value: str) -> None:
    assert Settings(trusted_proxies=[value]).trusted_proxies == [value]


def test_a_mistyped_trusted_proxy_is_refused_rather_than_trusting_everyone() -> None:
    with pytest.raises(ValueError):
        Settings(trusted_proxies=["10.0.0.0/8 or anything"])


def test_a_client_that_is_not_a_browser_can_sign_in_again_over_its_own_cookie(
    tmp_path: Path,
) -> None:
    """No Sec-Fetch-Site, no Origin: not a browser, so nothing to forge — and an old
    session cookie must not turn a fresh sign-in into a cross-site refusal."""
    with server(tmp_path, identity_header=None) as (api, _):
        assert api.post("/api/v1/session", json={"token": ADMIN}).status_code == 200
        again = api.post("/api/v1/session", json={"token": ADMIN})
        assert again.status_code == 200, again.text
        assert api.delete("/api/v1/session").status_code == 200


def test_a_grant_on_a_pattern_names_no_project_in_its_audit_entry(tmp_path: Path) -> None:
    """`payments-` is not a project; the pattern belongs in `changes`."""
    with server(tmp_path) as (_, context):
        grants = GrantService(context, cli_caller())
        grants.grant("group:qa", Role.TRIAGE, "payments-*")
        grants.grant("user:lee@example.com", Role.MAINTAIN, "ledger")
        projects = [
            (e.changes["project"], e.project_key) for e in entries(context, "access.granted")
        ]
        assert projects == [("ledger", "ledger"), ("payments-*", None)]
