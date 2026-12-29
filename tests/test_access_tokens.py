"""The token store: issuing, naming, revoking and expiring tokens (ADR-0006 D1 to D3).

What is pinned here is mostly refusal and continuity: a revoked or expired token
is refused on the very next request, a stored token can carry only the powers it
was given, and nothing an operator configured before the store existed changes
what it may do.
"""

from __future__ import annotations

import string
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from test_base.api.app import create_app
from test_base.config import Settings
from test_base.credentials import (
    generate_stored_token,
    generate_token,
    hash_token,
    stored_token_id,
    verify_token_hash,
)
from test_base.domain.access import (
    ADMIN_GRANTS,
    ALL_PROJECTS,
    WRITE_GRANTS,
    AuthMethod,
    Grant,
    Principal,
    Role,
    authorize,
    check_token_grants,
    project_matches,
)
from test_base.domain.models import utcnow
from test_base.errors import ConfigurationError, ConflictError, NotFoundError, ValidationError
from test_base.service.access import TokenService, stored_tokens_turn_auth_on
from test_base.service.audit import cli_caller
from test_base.service.runtime import create_context
from test_base.storage.models import ApiTokenRow

PUBLISHER = "ths_publisher-token-for-tests"
ADMIN = "ths_admin-token-for-tests"


@contextmanager
def server(tmp_path: Path, **overrides: Any) -> Iterator[tuple[Any, Any]]:
    """A TestClient and its context, with whatever settings the test needs."""
    from fastapi.testclient import TestClient

    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "host": "127.0.0.1",
        "store_raw_reports": False,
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


def secured(tmp_path: Path) -> Any:
    """A server with an environment write token and an environment admin token."""
    return server(
        tmp_path,
        api_token_hashes=[hash_token(PUBLISHER)],
        admin_token_hashes=[hash_token(ADMIN)],
    )


# ---------------------------------------------------------------- the format


def test_a_stored_token_carries_its_id_and_cannot_pass_for_an_environment_one() -> None:
    token_id, token = generate_stored_token()
    assert stored_token_id(token) == token_id
    assert len(token) == 60
    assert stored_token_id(generate_token()) is None, "47 characters, no id"
    assert stored_token_id(token + "x") is None
    assert stored_token_id(None) is None


def test_a_stored_token_selects_whole_with_a_double_click() -> None:
    """No `-` anywhere: terminals and editors stop a word selection at one."""
    for _ in range(50):
        _, token = generate_stored_token()
        assert set(token) <= set(string.ascii_letters + string.digits + "_")


# ------------------------------------------------------------------ the rules


def test_roles_nest_and_patterns_match_by_prefix() -> None:
    ci = Principal("token:x", "ci", AuthMethod.TOKEN, (Grant(role=Role.PUBLISH, project="pay-*"),))
    assert authorize(ci, Role.PUBLISH, "pay-api")
    assert authorize(ci, Role.READ, "pay-api"), "publish includes read"
    assert not authorize(ci, Role.PUBLISH, "ledger")
    assert not authorize(ci, Role.TRIAGE, "pay-api")
    assert authorize(ci, Role.PUBLISH), "some project: the guard's question"
    admin = Principal("env-admin:x", "a", AuthMethod.ENV, ADMIN_GRANTS)
    assert authorize(admin, Role.MAINTAIN, "anything")
    assert project_matches(ALL_PROJECTS, None)
    assert not project_matches("pay-*", None)


def test_a_token_never_both_publishes_and_maintains() -> None:
    """ADR-0005 D2 as an invariant: the credential that posts results must not move
    the bar they are judged by."""
    with pytest.raises(ValueError, match="publish and maintain"):
        check_token_grants(
            [Grant(role=Role.PUBLISH, project="a"), Grant(role=Role.MAINTAIN, project="b")]
        )
    with pytest.raises(ValueError, match="admin"):
        check_token_grants([Grant(role=Role.ADMIN), Grant(role=Role.PUBLISH)])
    assert check_token_grants(WRITE_GRANTS + WRITE_GRANTS) == list(WRITE_GRANTS)


# ------------------------------------------------------------------ the store


def test_issuing_keeps_only_a_hash(context: Any) -> None:
    issued = TokenService(context, cli_caller()).issue("ci")
    with context.uow_factory(read_only=True) as uow:
        stored_hash = uow.session.get(ApiTokenRow, issued.info.id).token_hash
    assert issued.token not in stored_hash
    assert verify_token_hash(issued.token, stored_hash)
    assert issued.info.grants == list(WRITE_GRANTS)
    assert issued.info.created_by is not None and issued.info.created_by.startswith("cli:")


def test_a_name_belongs_to_one_live_token_at_a_time(context: Any) -> None:
    tokens = TokenService(context, cli_caller())
    tokens.issue("ci")
    with pytest.raises(ConflictError):
        tokens.issue("ci")
    tokens.revoke("ci")
    replacement = tokens.issue("ci")
    states = {(token.id, token.state) for token in tokens.list().tokens}
    assert (replacement.info.id, "active") in states
    assert sum(1 for _, state in states if state == "revoked") == 1


def test_issuing_refuses_impossible_tokens(context: Any) -> None:
    tokens = TokenService(context, cli_caller())
    with pytest.raises(ValidationError):
        tokens.issue("ci", [Grant(role=Role.PUBLISH), Grant(role=Role.MAINTAIN)])
    with pytest.raises(ValidationError):
        tokens.issue("/etc/passwd")
    with pytest.raises(ValidationError):
        tokens.issue("ci", expires_at=utcnow() - timedelta(seconds=1))


def test_revoking_names_the_token_or_says_it_cannot(context: Any) -> None:
    tokens = TokenService(context, cli_caller())
    with pytest.raises(NotFoundError):
        tokens.revoke("nobody")
    with pytest.raises(ValidationError, match="environment"):
        tokens.revoke("env:1a2b3c4d")
    issued = tokens.issue("ci")
    first = tokens.revoke(issued.info.id)
    again = tokens.revoke(issued.info.id)
    assert first.state == again.state == "revoked"
    assert first.revoked_at == again.revoked_at, "revoking twice changes nothing"


def test_only_a_non_admin_token_turns_authentication_on(context: Any) -> None:
    tokens = TokenService(context, cli_caller())
    tokens.issue("root", ADMIN_GRANTS)
    assert not stored_tokens_turn_auth_on(context), "admin tokens never have"
    tokens.issue("ci")
    assert stored_tokens_turn_auth_on(context)
    tokens.revoke("ci")
    assert not stored_tokens_turn_auth_on(context)


# --------------------------------------------------------------- over HTTP


def test_a_stored_token_publishes_under_its_own_name(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, _):
        issued = api.post("/api/v1/tokens", json={"name": "ci-pay"}, headers=bearer(ADMIN))
        assert issued.status_code == 201, issued.text
        token = issued.json()["token"]
        token_id = issued.json()["info"]["id"]
        opened = api.post("/api/v1/runs", json={"project_key": "pay"}, headers=bearer(token))
        assert opened.status_code == 201, opened.text
        history = api.get(f"/api/v1/runs/{opened.json()['id']}/history").json()["entries"]
        assert [(e["action"], e["actor_id"], e["actor_name"], e["via"]) for e in history] == [
            ("run.opened", f"token:{token_id}", "ci-pay", "token")
        ]


def test_a_revoked_token_is_refused_on_the_very_next_request(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, _):
        token = api.post("/api/v1/tokens", json={"name": "ci"}, headers=bearer(ADMIN)).json()[
            "token"
        ]
        assert api.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(token)).is_success
        assert api.delete("/api/v1/tokens/ci", headers=bearer(ADMIN)).status_code == 200
        refused = api.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(token))
        assert refused.status_code == 401
        assert refused.json()["error"] == "unauthorized"


def test_an_expired_token_is_refused(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, context):
        issued = TokenService(context, cli_caller()).issue(
            "short", expires_at=utcnow() + timedelta(hours=1)
        )
        assert api.post(
            "/api/v1/runs", json={"project_key": "p"}, headers=bearer(issued.token)
        ).is_success
        with context.uow_factory() as uow:
            uow.session.get(ApiTokenRow, issued.info.id).expires_at = utcnow() - timedelta(
                seconds=1
            )
            uow.commit()
        assert (
            api.post(
                "/api/v1/runs", json={"project_key": "p"}, headers=bearer(issued.token)
            ).status_code
            == 401
        )


def test_issuing_a_token_turns_authentication_on(client: Any) -> None:
    """The rule environment tokens follow: a laptop that ran open now needs a token."""
    assert client.post("/api/v1/runs", json={"project_key": "p"}).status_code == 201
    issued = client.post("/api/v1/tokens", json={"name": "ci"})
    assert issued.status_code == 201, "loopback with no tokens is an administrator"
    assert client.post("/api/v1/runs", json={"project_key": "p"}).status_code == 401
    token = issued.json()["token"]
    assert client.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(token)).is_success


def test_an_admin_only_store_leaves_authentication_off(client: Any) -> None:
    assert client.post("/api/v1/tokens", json={"name": "root", "admin": True}).status_code == 201
    assert client.post("/api/v1/runs", json={"project_key": "p"}).status_code == 201


def test_the_token_routes_need_the_admin_role(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, _):
        assert api.get("/api/v1/tokens", headers=bearer(PUBLISHER)).status_code == 403
        assert api.get("/api/v1/tokens").status_code == 403
        assert (
            api.post("/api/v1/tokens", json={"name": "x"}, headers=bearer(PUBLISHER)).status_code
            == 403
        )
        assert api.get("/api/v1/tokens", headers=bearer(ADMIN)).status_code == 200


def test_a_token_request_is_checked_before_anything_is_stored(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, _):
        admin = bearer(ADMIN)
        bad = [
            {"name": "x", "roles": ["publish", "maintain"]},
            {"name": "x", "admin": True, "roles": ["read"]},
            {"name": "x", "roles": ["admin"]},
            {"name": "x", "projects": ["no/slashes"]},
            {"name": "x", "expires_in": "soon"},
        ]
        for body in bad:
            assert api.post("/api/v1/tokens", json=body, headers=admin).status_code == 422, body
        tokens = api.get("/api/v1/tokens", headers=admin).json()["tokens"]
        assert [token["source"] for token in tokens] == ["environment", "environment"]


def test_environment_tokens_are_listed_by_salt_with_todays_powers(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, _):
        api.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(PUBLISHER))
        tokens = {
            t["id"]: t for t in api.get("/api/v1/tokens", headers=bearer(ADMIN)).json()["tokens"]
        }
        writer = next(t for i, t in tokens.items() if i.startswith("env:"))
        admin = next(t for i, t in tokens.items() if i.startswith("env-admin:"))
        assert {(g["role"], g["project"]) for g in writer["grants"]} == {
            ("publish", "*"),
            ("triage", "*"),
        }
        assert [g["role"] for g in admin["grants"]] == ["admin"]
        assert writer["last_used_at"] is not None, "known to the running process"
        refused = api.delete(f"/api/v1/tokens/{writer['id']}", headers=bearer(ADMIN))
        assert refused.status_code == 422


def test_an_environment_write_token_still_cannot_change_a_gate(tmp_path: Path) -> None:
    """D3: no existing token gains maintain — it would lower its own bar."""
    with secured(tmp_path) as (api, _):
        refused = api.put("/api/v1/gates/p", json={"min_pass_rate": 1}, headers=bearer(PUBLISHER))
        assert refused.status_code == 403


def test_last_use_is_written_by_the_flush_not_by_the_request(tmp_path: Path) -> None:
    with secured(tmp_path) as (api, context):
        issued = TokenService(context, cli_caller()).issue("ci")
        api.post("/api/v1/runs", json={"project_key": "p"}, headers=bearer(issued.token))
        with context.uow_factory(read_only=True) as uow:
            assert uow.session.get(ApiTokenRow, issued.info.id).last_used_at is None
        assert api.app.state.authenticator.flush_usage() == 1
        with context.uow_factory(read_only=True) as uow:
            assert uow.session.get(ApiTokenRow, issued.info.id).last_used_at is not None


def test_a_public_bind_with_only_stored_tokens_is_authenticated_not_refused(
    tmp_path: Path,
) -> None:
    from test_base.cli.commands.serve import _consult_token_store

    settings = Settings(data_dir=tmp_path / "data", host="0.0.0.0")
    with pytest.raises(ConfigurationError):
        settings.check_bind_safety()
    context = create_context(settings, configure_logs=False)
    try:
        TokenService(context, cli_caller()).issue("ci")
    finally:
        context.close()
    _consult_token_store(settings)
    assert settings.auth_enabled
    settings.check_bind_safety()


def test_only_the_token_that_turns_authentication_on_says_so(tmp_path: Path) -> None:
    import os

    from typer.testing import CliRunner

    from test_base.cli import _register
    from test_base.cli import app as cli_app

    env = {key: value for key, value in os.environ.items() if not key.startswith("TEST_BASE_")}
    env["TEST_BASE_DATA_DIR"] = str(tmp_path / "data")
    env["TEST_BASE_CONFIG"] = str(tmp_path / "absent.env")
    _register()
    runner = CliRunner()

    def create(name: str) -> str:
        result = runner.invoke(
            cli_app, ["token", "create", "--name", name], env=env, catch_exceptions=False
        )
        assert result.exit_code == 0, result.output
        return result.stdout

    assert "Authentication is now on" in create("first")
    assert "Authentication is now on" not in create("second"), "it already was"
