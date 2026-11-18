"""``GET /api/v1/server`` — what the Settings page's Database card is drawn from.

Two things are pinned here. Where the data lives is shown to administrators
only: a host name, a database user and a home directory in a path are a small
map of the infrastructure. And nothing over HTTP changes the database — that is
decided where the server runs, never from a page.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from test_base.api.app import create_app
from test_base.api.security import hash_token
from test_base.config import Settings
from test_base.service.runtime import create_context

SERVER = "/api/v1/server"


def client_for(settings: Settings) -> Any:
    from fastapi.testclient import TestClient

    context = create_context(settings, configure_logs=False)
    return TestClient(create_app(settings, context=context)), context


def authenticated(tmp_path: Path, **extra: Any) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        host="127.0.0.1",
        api_token_hashes=[hash_token("ths_publisher")],
        auth_enabled=True,
        store_raw_reports=False,
        **extra,
    )


def test_the_local_dashboard_sees_where_its_data_lives(client: Any, context: Any) -> None:
    """Loopback with no authentication is the laptop case, and admin."""
    body = client.get(SERVER).json()
    assert body["admin"] is True
    assert body["auth_enabled"] is False
    database = body["database"]
    assert database["backend"] == context.database.backend
    assert database["label"] in ("SQLite", "PostgreSQL")
    assert database["location"] == context.database.location
    assert database["server"].startswith(database["label"] + " ")
    assert body["artifacts_dir"] == str(context.settings.resolved_artifacts_dir)
    assert body["settings_file"] is None, "conftest points TEST_BASE_CONFIG at no file"


def test_the_settings_file_is_named_once_init_has_saved_one(
    client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = tmp_path / "config.env"
    saved.write_text("# saved by test-base init\n", encoding="utf-8")
    monkeypatch.setenv("TEST_BASE_CONFIG", str(saved))
    assert client.get(SERVER).json()["settings_file"] == str(saved)


def test_everyone_else_learns_only_the_kind_of_database(tmp_path: Path) -> None:
    test_client, context = client_for(authenticated(tmp_path))
    try:
        with test_client as api:
            for headers in ({}, {"Authorization": "Bearer ths_publisher"}):
                body = api.get(SERVER, headers=headers).json()
                assert body["admin"] is False
                assert body["auth_enabled"] is True, "why the page cannot clear data"
                assert body["database"] == {
                    "backend": "sqlite",
                    "label": "SQLite",
                    "server": None,
                    "location": None,
                }
                assert body["artifacts_dir"] is None
                assert body["settings_file"] is None
                assert str(tmp_path) not in json.dumps(body)
    finally:
        context.close()


def test_an_admin_token_sees_the_details(tmp_path: Path) -> None:
    settings = authenticated(tmp_path, admin_token_hashes=[hash_token("ths_admin")])
    test_client, context = client_for(settings)
    try:
        with test_client as api:
            body = api.get(SERVER, headers={"X-API-Key": "ths_admin"}).json()
            assert body["admin"] is True
            assert body["database"]["location"] == str(tmp_path / "data" / "test-base.db")
    finally:
        context.close()


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_nothing_over_http_changes_the_database(client: Any, method: str) -> None:
    """A control that repoints the database can send every result somewhere else."""
    assert getattr(client, method)(SERVER).status_code == 405
