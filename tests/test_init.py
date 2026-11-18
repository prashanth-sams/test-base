"""``test-base init``, the settings file it saves, and the password file it can keep.

Every test runs in a shell with nothing configured — no ``TEST_BASE_*`` variable,
no ``PGPASSWORD``, a settings file and a password file of its own, and a working
directory with no ``.env`` — so what is asserted is what ``init`` itself did, and
nothing here can touch the developer's real Test Base.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from test_base.api.security import verify_token_hash
from test_base.cli import app as cli_app
from test_base.cli.commands.init import (
    HEADER_MARK,
    pgpass_file,
    read_settings,
    save_pgpass,
    write_settings,
)
from test_base.config import Settings, default_config_file, reset_settings_cache
from test_base.errors import ConfigurationError

POSIX = os.name == "posix"


@pytest.fixture
def runner() -> CliRunner:
    from test_base.cli import _register

    _register()
    return CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A shell with nothing configured, whose settings and passwords live here."""
    for key in list(os.environ):
        if key.startswith("TEST_BASE_") and key != "TEST_BASE_TEST_DATABASE_URL":
            monkeypatch.delenv(key)
    monkeypatch.delenv("PGPASSWORD", raising=False)
    monkeypatch.setenv("TEST_BASE_CONFIG", str(tmp_path / "config" / "config.env"))
    monkeypatch.setenv("PGPASSFILE", str(tmp_path / "pgpass"))
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.chdir(tmp_path)
    reset_settings_cache()
    return tmp_path


def invoke(runner: CliRunner, *args: str, input: str | None = None) -> Any:
    # Each invocation is a fresh process in real life; `get_settings` is cached.
    reset_settings_cache()
    return runner.invoke(cli_app, list(args), input=input)


def said(result: Any) -> str:
    """Everything a run printed, and the error it ended with, for assertion messages."""
    return f"{result.output}\n{result.exception!r}"


def config(home: Path) -> Path:
    return home / "config" / "config.env"


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ----------------------------------------------------------------- SQLite


def test_yes_sets_up_sqlite_and_remembers_the_data_directory(runner: CliRunner, home: Path) -> None:
    data = home / "data"
    result = invoke(runner, "init", "--yes", "--data-dir", str(data))
    assert result.exit_code == 0, said(result)
    assert (data / "test-base.db").is_file(), "init creates the schema, not just a file"
    assert "0005_failure_groups" in result.output

    assert read_settings(config(home)) == {"TEST_BASE_DATA_DIR": str(data.resolve())}
    if POSIX:
        assert mode_of(config(home)) == 0o600

    # Another shell, with nothing in its environment, finds the same database.
    check = invoke(runner, "db", "check")
    assert check.exit_code == 0, said(check)
    assert "ready" in check.output
    assert str(data.resolve()) in check.output


@pytest.mark.skipif(not POSIX, reason="moves the home directory through HOME")
def test_the_platform_default_is_not_written_down(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved, it would pin the path a machine had on the day init ran."""
    monkeypatch.setenv("HOME", str(home / "user"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "user" / "share"))
    result = invoke(runner, "init", "--yes")
    assert result.exit_code == 0, said(result)
    assert read_settings(config(home)) == {}
    assert list((home / "user").rglob("test-base.db")), "the database is in the platform default"


def test_a_rerun_keeps_every_line_it_does_not_own(runner: CliRunner, home: Path) -> None:
    mine = ["# my notes", "TEST_BASE_RETENTION_DAYS='30'", "export TEST_BASE_LOG_LEVEL=debug"]
    config(home).parent.mkdir(parents=True)
    config(home).write_text("\n".join(mine) + "\n", encoding="utf-8")

    for directory in ("first", "second", "second"):
        result = invoke(runner, "init", "--yes", "--data-dir", str(home / directory))
        assert result.exit_code == 0, said(result)

    text = config(home).read_text(encoding="utf-8")
    assert text.count(HEADER_MARK) == 1
    assert text.count("TEST_BASE_DATA_DIR=") == 1
    for line in mine:
        assert line in text
    assert read_settings(config(home))["TEST_BASE_DATA_DIR"] == str((home / "second").resolve())
    reset_settings_cache()
    assert Settings().retention_days == 30


@pytest.mark.skipif(not POSIX, reason="moves the home directory through HOME")
def test_notes_survive_a_rerun_that_saves_nothing(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing of its own to save, init's header sits right on top of a
    person's notes — and a rerun must take the header, not the notes."""
    monkeypatch.setenv("HOME", str(home / "user"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "user" / "share"))
    config(home).parent.mkdir(parents=True)
    config(home).write_text("# keep me\nTEST_BASE_LOG_LEVEL='debug'\n", encoding="utf-8")
    for _ in range(3):
        assert invoke(runner, "init", "--yes").exit_code == 0
    text = config(home).read_text(encoding="utf-8")
    assert text.count("# keep me") == 1
    assert "\n\n\n" not in text


def test_switching_says_what_stays_behind(runner: CliRunner, home: Path) -> None:
    """Nothing moves between databases, and the moment of switching is when to say so."""
    assert invoke(runner, "init", "--yes", "--data-dir", str(home / "old")).exit_code == 0
    result = invoke(runner, "init", "--yes", "--data-dir", str(home / "new"))
    assert result.exit_code == 0, said(result)
    assert "runs already in" in result.output
    assert "nothing is copied across" in result.output
    assert str((home / "old" / "test-base.db").resolve()) in result.output


def test_a_setting_in_the_shell_is_named_as_the_winner(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_BASE_DATABASE_URL", f"sqlite:///{home / 'elsewhere.db'}")
    result = invoke(runner, "init", "--yes", "--data-dir", str(home / "data"))
    assert result.exit_code == 0, said(result)
    assert "TEST_BASE_DATABASE_URL is set in this shell" in result.output


# ----------------------------------------------------------------- tokens


def test_a_token_is_shown_once_and_only_its_hash_is_kept(runner: CliRunner, home: Path) -> None:
    data = str(home / "data")
    first = invoke(runner, "init", "--yes", "--data-dir", data, "--token")
    assert first.exit_code == 0, said(first)
    match = re.search(r"ths_[A-Za-z0-9_-]{20,}", first.output)
    assert match, first.output
    token = match.group(0)

    text = config(home).read_text(encoding="utf-8")
    assert token not in text
    saved = read_settings(config(home))["TEST_BASE_API_TOKEN_HASHES"]
    assert verify_token_hash(token, saved)

    # The hash is full of `$`: it has to survive the dotenv parser untouched,
    # or authentication turns on with a hash nothing can match.
    reset_settings_cache()
    settings = Settings()
    assert settings.auth_enabled
    assert settings.api_token_hashes == [saved]

    assert invoke(runner, "init", "--yes", "--data-dir", data, "--token").exit_code == 0
    assert len(read_settings(config(home))["TEST_BASE_API_TOKEN_HASHES"].split(",")) == 2
    assert invoke(runner, "init", "--yes", "--data-dir", data).exit_code == 0
    assert len(read_settings(config(home))["TEST_BASE_API_TOKEN_HASHES"].split(",")) == 2, (
        "a rerun without --token keeps the tokens CI already uses"
    )


# ------------------------------------------------------------- refusals


def test_a_password_in_the_url_is_refused(runner: CliRunner, home: Path) -> None:
    result = invoke(
        runner, "init", "--yes", "--database-url", "postgresql://base:s3cret@db.internal/base"
    )
    assert isinstance(result.exception, ConfigurationError)
    assert "must not contain a password" in result.exception.message
    assert "s3cret" not in result.output
    assert not config(home).exists()


def test_postgresql_without_questions_needs_a_url(runner: CliRunner, home: Path) -> None:
    result = invoke(runner, "init", "--yes", "--database", "postgresql")
    assert isinstance(result.exception, ConfigurationError)
    assert "--database-url" in result.exception.message
    assert not config(home).exists()


def test_an_unsupported_database_is_refused(runner: CliRunner, home: Path) -> None:
    result = invoke(runner, "init", "--yes", "--database-url", "mysql://base@db/base")
    assert isinstance(result.exception, ConfigurationError)
    assert "SQLite or PostgreSQL" in result.exception.message
    assert not config(home).exists()


def test_an_unreachable_postgresql_saves_nothing(runner: CliRunner, home: Path) -> None:
    """Port 1 refuses at once. A setup that saved a database it never reached
    would leave every later command failing with no idea why."""
    result = invoke(
        runner,
        "init",
        "--yes",
        "--data-dir",
        str(home / "data"),
        "--database-url",
        "postgresql://base@127.0.0.1:1/base",
    )
    assert isinstance(result.exception, ConfigurationError)
    assert result.exception.exit_code == 78
    assert "hint: nothing is accepting connections on 127.0.0.1:1" in result.exception.message
    assert not config(home).exists()


def test_a_password_variable_that_is_not_set_is_named(runner: CliRunner, home: Path) -> None:
    result = invoke(
        runner,
        "init",
        "--yes",
        "--data-dir",
        str(home / "data"),
        "--database-url",
        "postgresql://base@127.0.0.1:1/base",
        "--password-env",
        "NOT_SET_ANYWHERE",
    )
    assert isinstance(result.exception, ConfigurationError)
    assert "NOT_SET_ANYWHERE" in result.exception.message


# ------------------------------------------------------------ questions


def test_interactive_sqlite(runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_BASE_DATA_DIR", str(home / "data"))
    result = invoke(runner, "init", input="1\nn\n")  # SQLite; no token
    assert result.exit_code == 0, said(result)
    assert "Where should results be kept?" in result.output
    assert "Data directory" not in result.output, "a second free-text answer is a trap"
    assert read_settings(config(home)) == {"TEST_BASE_DATA_DIR": str((home / "data").resolve())}
    assert "is set in this shell" not in result.output, "the shell and the file agree"


def test_the_summary_says_which_database_is_now_in_use(runner: CliRunner, home: Path) -> None:
    data = home / "data"
    result = invoke(runner, "init", "--yes", "--data-dir", str(data))
    assert result.exit_code == 0, said(result)
    assert f"using     SQLite — {data.resolve() / 'test-base.db'}" in result.output


def test_a_wrong_answer_is_asked_again(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_BASE_DATA_DIR", str(home / "data"))
    result = invoke(runner, "init", input="3\n1\nn\n")
    assert result.exit_code == 0, said(result)
    assert "type 1 for SQLite or 2 for PostgreSQL" in result.output


def test_postgresql_can_be_chosen_by_name(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_BASE_DATA_DIR", str(home / "data"))
    answers = ["Postgres", "127.0.0.1", "1", "base", "base", "", "n"]
    result = invoke(runner, "init", input="\n".join(answers) + "\n")
    assert "Host [localhost]" in result.output
    assert isinstance(result.exception, ConfigurationError), "port 1 refuses"


def test_a_rerun_can_drop_the_saved_token(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token turns authentication on, so taking it back has to be possible
    without editing the file by hand."""
    data = str(home / "data")
    assert invoke(runner, "init", "--yes", "--data-dir", data, "--token").exit_code == 0
    assert "TEST_BASE_API_TOKEN_HASHES" in read_settings(config(home))

    # SQLite; keep the token already saved? no; create one? no.
    result = invoke(runner, "init", "--data-dir", data, input="1\nn\nn\n")
    assert result.exit_code == 0, said(result)
    assert "Keep the CI token already saved?" in result.output
    assert "removed — publishing needs no token again" in result.output
    assert "TEST_BASE_API_TOKEN_HASHES" not in read_settings(config(home))
    reset_settings_cache()
    assert Settings().auth_enabled is False


@pytest.mark.skipif(not POSIX, reason="needs a pseudo-terminal")
def test_keys_pressed_before_a_question_do_not_answer_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Enter pressed while init was starting once answered "SQLite or
    PostgreSQL?" with the default nobody saw — and the "2" typed for it went to
    the next question. Keys waiting at the terminal are dropped before asking."""
    import pty
    import select
    import sys

    from test_base.cli.commands import init as setup

    leader, follower = pty.openpty()
    try:
        terminal = os.fdopen(follower, "r", closefd=False)
        monkeypatch.setattr(sys, "stdin", terminal)
        os.write(leader, b"\n")
        assert select.select([follower], [], [], 2)[0], "the keypress is waiting"
        setup._discard_typeahead()
        assert not select.select([follower], [], [], 0.2)[0], "and is gone"
    finally:
        os.close(leader)
        os.close(follower)


def test_a_server_that_does_not_answer_can_be_retyped_or_given_up(
    runner: CliRunner, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A port that is not a port is asked again; a server that refuses offers
    another try; declining it ends the setup with nothing saved."""
    monkeypatch.setenv("TEST_BASE_DATA_DIR", str(home / "data"))
    answers = [
        "2",  # PostgreSQL
        "127.0.0.1",
        "not-a-port",
        "1",  # a port that refuses
        "base",
        "base",
        "",  # no password
        "n",  # do not try again
    ]
    result = invoke(runner, "init", input="\n".join(answers) + "\n")
    assert "a port is a number from 1 to 65535" in result.output
    assert isinstance(result.exception, ConfigurationError)
    # The driver's reason reaches the person in its own words, whatever they are.
    # They differ by platform: libpq says "Connection refused" on Linux and "could
    # not receive data from server: Connection refused" (libpq 18) on macOS, and on
    # Windows psycopg gives up with "connection timeout expired". Keeping libpq's
    # hint when it gives one is pinned by test_every_address_tried_is_named_with_its_reason.
    assert "cannot reach the PostgreSQL database" in result.exception.message
    assert result.exception.message in result.output, "the driver's own reason is shown"
    assert "hint      nothing is accepting connections on 127.0.0.1:1" in result.output
    assert "Try different details?" in result.output
    assert not config(home).exists()


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "connection failed: … failed: fe_sendauth: no password supplied",
            "type it at the Password",
        ),
        (
            'FATAL:  password authentication failed for user "base"',
            "the password for base is wrong",
        ),
        ('FATAL:  database "results" does not exist', "CREATE DATABASE results OWNER base;"),
        ('FATAL:  role "base" does not exist', "there is no user base"),
        ('could not translate host name "db.internl" to address', "db.internl does not resolve"),
        ("could not receive data from server: Connection refused", "or try 127.0.0.1"),
    ],
)
def test_the_hint_names_the_likely_fix(reason: str, expected: str) -> None:
    from test_base.cli.commands.init import _hint_for

    host = "db.internl" if "translate" in reason else "localhost"
    hint = _hint_for(reason, f"postgresql://base@{host}:5432/results", ask=True)
    assert hint is not None
    assert expected in hint


def test_an_unfamiliar_failure_gets_no_guess() -> None:
    from test_base.cli.commands.init import _hint_for

    assert _hint_for("SSL SYSCALL error: EOF detected", "postgresql://base@db/x", ask=True) is None


# ---------------------------------------------------------- the file itself


@pytest.mark.parametrize(
    "name",
    [
        "it's here",
        "cost $HOME",
        "a # b",
        "back\\slash",
        "\\\\server\\share",
        "trailing\\",
        'say "hi"',
        "both ' and \\'",
    ],
)
def test_awkward_values_read_back_exactly(home: Path, name: str) -> None:
    """Through the same dotenv parser every command reads the file with — and
    through init's own reader, which a rerun uses to keep the tokens."""
    target = home / "dirs" / name
    write_settings(default_config_file(), {"TEST_BASE_DATA_DIR": str(target)})
    reset_settings_cache()
    assert Settings().data_dir == target
    assert read_settings(default_config_file()) == {"TEST_BASE_DATA_DIR": str(target)}


def test_hand_written_lines_are_read_as_dotenv_reads_them(home: Path) -> None:
    path = default_config_file()
    path.parent.mkdir(parents=True)
    path.write_text(
        "TEST_BASE_A='quoted' # a note\n"
        'TEST_BASE_B="double \\"quoted\\""\n'
        "export TEST_BASE_C=bare  # another\n"
        "# TEST_BASE_D=commented out\n",
        encoding="utf-8",
    )
    assert read_settings(path) == {
        "TEST_BASE_A": "quoted",
        "TEST_BASE_B": 'double "quoted"',
        "TEST_BASE_C": "bare",
    }


def test_values_that_cannot_be_written_are_refused(home: Path) -> None:
    """python-dotenv expands ${…} in every value, quoted or not, with no escape."""
    for value in ("two\nlines", "${HOME}/data"):
        with pytest.raises(ConfigurationError):
            write_settings(default_config_file(), {"TEST_BASE_DATA_DIR": value})
    assert not default_config_file().exists()


def test_the_saved_file_loses_to_the_environment_and_dotenv(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Precedence: flags, then the environment, then ./.env, then the saved file."""
    write_settings(default_config_file(), {"TEST_BASE_RETENTION_DAYS": "30"})
    assert Settings().retention_days == 30
    (home / ".env").write_text("TEST_BASE_RETENTION_DAYS=40\n", encoding="utf-8")
    assert Settings().retention_days == 40
    monkeypatch.setenv("TEST_BASE_RETENTION_DAYS", "50")
    assert Settings().retention_days == 50
    assert Settings(retention_days=60).retention_days == 60


# ------------------------------------------------------------- ~/.pgpass


def test_the_password_file_is_escaped_replaced_and_private(home: Path) -> None:
    path = pgpass_file()
    assert path == home / "pgpass"
    path.write_text("# kept\nother:5432:db:u:pw\n", encoding="utf-8")

    save_pgpass("db.internal", 5432, "test_base", "test_base", "first")
    save_pgpass("db.internal", 5432, "test_base", "test_base", "pa:ss\\word")
    save_pgpass("::1", 5432, "test_base", "test_base", "v6")
    save_pgpass("::1", 5432, "test_base", "test_base", "v6-again")

    assert path.read_text(encoding="utf-8").splitlines() == [
        "# kept",
        "other:5432:db:u:pw",
        "db.internal:5432:test_base:test_base:pa\\:ss\\\\word",
        "\\:\\:1:5432:test_base:test_base:v6-again",
    ]
    if POSIX:
        assert mode_of(path) == 0o600, "libpq ignores a password file others can read"


# ------------------------------------------------------------- PostgreSQL


@pytest.mark.postgres
def test_postgresql_setup_keeps_the_password_out_of_the_settings_file(
    runner: CliRunner, home: Path, postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.engine import URL, make_url

    url = make_url(postgres_url)
    if not url.password:
        pytest.skip("the test server needs no password")
    password = str(url.password)
    # Not `url.set(password=None)`: `set` reads None as "unchanged".
    bare = URL.create(
        url.drivername,
        username=url.username,
        host=url.host,
        port=url.port,
        database=url.database,
        query=url.query,
    ).render_as_string(hide_password=False)
    monkeypatch.setenv("DB_PASSWORD", password)

    result = invoke(
        runner,
        "init",
        "--yes",
        "--data-dir",
        str(home / "data"),
        "--database-url",
        bare,
        "--password-env",
        "DB_PASSWORD",
        "--save-password",
    )
    assert result.exit_code == 0, said(result)
    # Checked by structure, not by searching for the password: CI's is
    # "test_base", which is also the user's name and the database's.
    saved = read_settings(config(home))
    assert set(saved) == {"TEST_BASE_DATABASE_URL", "TEST_BASE_DATA_DIR"}
    assert saved["TEST_BASE_DATABASE_URL"] == bare
    assert make_url(bare).password is None
    escaped = password.replace("\\", "\\\\").replace(":", "\\:")  # libpq's own escaping
    assert pgpass_file().read_text(encoding="utf-8").rstrip().endswith(":" + escaped)

    # A new shell: no variable, no PGPASSWORD — the two files are enough.
    monkeypatch.delenv("DB_PASSWORD")
    check = invoke(runner, "db", "check")
    assert check.exit_code == 0, said(check)
    assert "PostgreSQL" in check.output
    assert "ready" in check.output
