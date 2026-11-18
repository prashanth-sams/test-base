"""``test-base init`` — choose a database, prove it works, and remember the choice.

Without it, PostgreSQL is an environment variable every shell has to carry:
``TEST_BASE_DATABASE_URL`` set in the terminal that runs ``serve`` and forgotten in
the one that runs ``prune``. ``init`` asks once, checks every answer against the
real thing — the server answers, the schema can be created — and saves the result
in the settings file every command reads (:func:`test_base.config.default_config_file`)::

    test-base init            ask: SQLite or PostgreSQL, where the data lives, a CI token
    test-base init --yes      SQLite in the data directory, no questions
    test-base init --yes --database-url postgresql://test_base@db.internal/test_base \\
        --password-env DB_PASSWORD --save-password

Run it again to change your mind: it updates the settings it owns and keeps every
other line in the file.

Three things it will not do. It never writes a password into the settings file —
libpq reads ``~/.pgpass``, so that is where a password goes, and only when asked.
It never takes a password as an argument, for the same reason no command takes a
token as one. And it never moves data: a Test Base pointed at a new database starts
with an empty one (docs/deployment.md, "Choosing a database").
"""

from __future__ import annotations

import codecs
import contextlib
import importlib.util
import os
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, unquote, urlsplit

import typer

from test_base.config import (
    CONFIG_FILE_ENV,
    SUPPORTED_DATABASES,
    Settings,
    backend_of,
    default_config_file,
    default_data_dir,
    normalize_database_url,
)
from test_base.errors import ConfigurationError

__all__ = ["Backend", "init", "pgpass_file", "read_settings", "save_pgpass", "write_settings"]

DATABASE_URL = "TEST_BASE_DATABASE_URL"
DATA_DIR = "TEST_BASE_DATA_DIR"
TOKEN_HASHES = "TEST_BASE_API_TOKEN_HASHES"  # noqa: S105 - a setting's name

#: The first line of the header ``init`` writes, so a re-run can find and replace
#: its own header without touching anything a person added below it.
HEADER_MARK = "# Test Base settings, saved by `test-base init`"


class Backend(StrEnum):
    sqlite = "sqlite"
    postgresql = "postgresql"


# ------------------------------------------------------------- the settings file


#: python-dotenv's own patterns: a quoted value, and the escapes decoded inside it.
_SINGLE_QUOTED = re.compile(r"'((?:\\.|[^'\\])*)'")
_DOUBLE_QUOTED = re.compile(r'"((?:\\.|[^"\\])*)"')
_SINGLE_QUOTED_ESCAPES = re.compile(r"\\[\\']")
_DOUBLE_QUOTED_ESCAPES = re.compile(r"\\[\\'\"abfnrtv]")


def _quote(value: str) -> str:
    """A dotenv value that reads back exactly as written.

    Single-quoted, escaping the two things python-dotenv decodes there — ``\\``
    and ``\\'`` — exactly as its own ``set_key`` does, so a Windows UNC path or a
    name with an apostrophe survives the round trip. One thing cannot be written
    at all: python-dotenv expands ``${…}`` in every value, quoted or not, and has
    no escape for ``$``.
    """
    if "\n" in value or "\r" in value:
        raise ConfigurationError("a setting cannot span lines", detail={"value": value[:40]})
    if "${" in value:
        raise ConfigurationError(
            "a setting cannot contain ${ — every reader of a settings file expands it",
            detail={"value": value[:40]},
        )
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _unquote(raw: str) -> str:
    """A value as python-dotenv reads it — a comment after it allowed — unexpanded."""
    text = raw.strip()
    single = _SINGLE_QUOTED.match(text)
    if single:
        return _SINGLE_QUOTED_ESCAPES.sub(lambda match: match.group(0)[1], single.group(1))
    double = _DOUBLE_QUOTED.match(text)
    if double:
        return _DOUBLE_QUOTED_ESCAPES.sub(
            lambda match: codecs.decode(match.group(0), "unicode-escape"), double.group(1)
        )
    return re.sub(r"\s+#.*", "", text).rstrip()


def _key_of(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    return stripped.split("=", 1)[0].strip().removeprefix("export ").strip()


def read_settings(path: Path) -> dict[str, str]:
    """The ``KEY=value`` pairs in a settings file, quotes removed."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        key = _key_of(line)
        if key:
            values[key] = _unquote(line.split("=", 1)[1])
    return values


def _write_private(path: Path, text: str) -> None:
    """Write beside ``path`` and rename into place, readable only by its owner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    partial.replace(path)
    with contextlib.suppress(OSError):  # no such mode on some filesystems
        path.chmod(0o600)


def write_settings(path: Path, values: dict[str, str | None]) -> None:
    """Set — or, for ``None``, remove — these keys in ``path``; keep every other line.

    Owner-only, because it can hold token hashes; and renamed into place, because
    a half-written settings file is a Test Base that does not start.
    """
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    if lines and lines[0].startswith(HEADER_MARK):
        # Our own header: its first line, the comments under it, and the one
        # blank line that ends it. Comments further down are someone's notes.
        lines.pop(0)
        while lines and lines[0].lstrip().startswith("#"):
            lines.pop(0)
        if lines and not lines[0].strip():
            lines.pop(0)
    kept = [line for line in lines if _key_of(line) not in values]
    while kept and not kept[0].strip():
        kept.pop(0)

    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    assigned = [f"{key}={_quote(value)}" for key, value in values.items() if value is not None]
    body = [
        f"{HEADER_MARK} on {stamp}.",
        "#",
        "# Every line is a TEST_BASE_* setting, spelt as its environment variable.",
        "# The environment, and a .env file in the working directory, override it.",
        "# No password is kept here: PostgreSQL reads PGPASSWORD or ~/.pgpass.",
        "",
        *assigned,
    ]
    if kept:
        body += ["", *kept] if assigned else kept
    _write_private(path, "\n".join(body) + "\n")


# ----------------------------------------------------------------- ~/.pgpass


def pgpass_file() -> Path:
    """Where libpq looks for passwords: ``PGPASSFILE``, else its per-platform default."""
    override = os.environ.get("PGPASSFILE")
    if override:
        return Path(override).expanduser()
    if str(sys.platform).startswith("win"):
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "postgresql" / "pgpass.conf"
    return Path.home() / ".pgpass"


def _pgpass_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:")


def _pgpass_fields(line: str) -> list[str]:
    """Split one line on the colons that are not escaped."""
    fields: list[str] = []
    current: list[str] = []
    escaped = False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(char)
    fields.append("".join(current))
    return fields


def save_pgpass(host: str, port: int, database: str, user: str, password: str) -> Path:
    """Add or replace this server's line in the password file, owner-only.

    libpq ignores a password file its group or the world can read, so the mode is
    not decoration: written any wider, ``serve`` would fail to connect with a
    message about the password rather than about the file.
    """
    path = pgpass_file()
    wanted = [host, str(port), database, user]
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    kept = [line for line in lines if line.startswith("#") or _pgpass_fields(line)[:4] != wanted]
    kept.append(":".join(_pgpass_escape(part) for part in [*wanted, password]))
    _write_private(path, "\n".join(kept) + "\n")
    return path


# -------------------------------------------------------------------- helpers


def _say(label: str, text: str, color: str = typer.colors.BRIGHT_BLACK) -> None:
    typer.secho(f"  {label:<9} {text}", fg=color)


def _postgres_url(host: str, port: int, database: str, user: str) -> str:
    """A URL with no password in it — the only kind that is ever saved."""
    netloc = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"postgresql://{quote(user, safe='')}@{netloc}:{port}/{quote(database, safe='')}"


def _parts_of(url: str) -> tuple[str, int, str, str]:
    """Host, port, database and user, as libpq will look them up in ``~/.pgpass``."""
    parsed = urlsplit(url)
    user = unquote(parsed.username or "") or os.environ.get("USER") or "postgres"
    return (
        parsed.hostname or "localhost",
        parsed.port or 5432,
        unquote(parsed.path.lstrip("/")) or user,
        user,
    )


def _driver_missing(url: str) -> str | None:
    """The module the URL's driver needs, when it is not installed."""
    scheme = normalize_database_url(url).partition("://")[0].lower()
    module = {"postgresql+psycopg": "psycopg", "postgresql+psycopg2": "psycopg2"}.get(scheme)
    if module and importlib.util.find_spec(module) is None:
        return module
    return None


@contextlib.contextmanager
def _password(password: str | None) -> Iterator[None]:
    """``PGPASSWORD`` for the length of the check, then exactly as it was."""
    previous = os.environ.get("PGPASSWORD")
    if password:
        os.environ["PGPASSWORD"] = password
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("PGPASSWORD", None)
        else:
            os.environ["PGPASSWORD"] = previous


def _overridden(values: dict[str, str | None]) -> dict[str, str]:
    """What this shell, or a ``.env`` here, would say instead of the saved file."""
    local = read_settings(Path(".env"))
    notes = {key: f"{key} in ./.env wins over the saved value" for key in values if key in local}
    notes.update(
        (key, f"{key} is set in this shell, and wins over the saved value")
        for key, value in values.items()
        if key in os.environ and os.environ[key] != (value or "")
    )
    return notes


def _current_database() -> str | None:
    """The database Test Base would have used before this run, if settings can say."""
    try:
        return Settings().resolved_database_url
    except ValueError:  # a broken setting elsewhere is not this command's to report
        return None


def _left_behind(before: str | None, after: str) -> str | None:
    """A line saying where the runs were, when this changes the database in use.

    The answer to "can I switch databases?" is yes, and nothing comes along — so
    the moment of switching is the moment to say so.
    """
    if before is None or normalize_database_url(before) == normalize_database_url(after):
        return None
    if backend_of(before) == "sqlite":
        path = before.partition(":///")[2].split("?", 1)[0]
        if not path or not Path(path).is_file():
            return None  # nothing there to leave behind
        shown = path
    else:
        from test_base.storage.db import describe_database_url

        shown = describe_database_url(before)
    return f"runs already in {shown} stay there — nothing is copied across"


def _prepare(url: str | None, data_dir: Path, *, confirm: bool) -> None:
    """Prove the database answers, and bring its schema to head."""
    from test_base.storage import create_database

    settings = Settings(database_url=url, data_dir=data_dir)
    settings.ensure_directories()
    database = create_database(settings)
    try:
        _say("database", database.display_url, typer.colors.CYAN)
        database.ping()
        _say("server", database.server_version())
        before = database.current_revision()
        head = database.head_revision()
        if before == head:
            _say("schema", f"{before} (up to date)")
            return
        _say("schema", "empty" if before is None else f"{before}, {head} available")
        if confirm and not _confirm("  Create Test Base's tables now?", default=True):
            _say("schema", "left as it is — `test-base serve` creates it on start")
            return
        database.upgrade()
        _say("schema", f"{before or 'empty'} → {database.current_revision()}", typer.colors.GREEN)
    finally:
        database.dispose()


def _platform_data_dir() -> Path:
    """The data directory with nothing configured: the platform's own default."""
    saved = os.environ.pop(DATA_DIR, None)
    try:
        return default_data_dir().expanduser().resolve()
    finally:
        if saved is not None:
            os.environ[DATA_DIR] = saved


def _discard_typeahead() -> None:
    """Forget keys pressed before the question was on screen.

    Starting up and checking a server both pause, and an Enter pressed during a
    pause would otherwise answer the next question with its default — one the
    person never saw. That is how "PostgreSQL" became SQLite in a folder named
    ``2``: the stray Enter chose option 1, and the ``2`` meant for that question
    answered the next. Best effort, and only at a terminal: piped answers are
    meant to be read.
    """
    if not sys.stdin.isatty():
        return
    with contextlib.suppress(Exception):  # an odd terminal is no reason to fail setup
        if sys.platform == "win32":
            import msvcrt

            while msvcrt.kbhit():
                msvcrt.getwch()
        else:
            import termios

            termios.tcflush(sys.stdin, termios.TCIFLUSH)


#: Answers are checked by a plain ``value_proc``, not a ``type=``: what ``type``
#: accepts changed between Typer releases (click's types, then Python
#: annotations), and a ``value_proc`` that raises ``BadParameter`` re-asks in all.


def _ask(text: str, **options: Any) -> Any:
    _discard_typeahead()
    return typer.prompt(text, **options)


def _confirm(text: str, *, default: bool) -> bool:
    _discard_typeahead()
    return bool(typer.confirm(text, default=default))


_BACKEND_ANSWERS = {
    "1": Backend.sqlite,
    "sqlite": Backend.sqlite,
    "2": Backend.postgresql,
    "postgresql": Backend.postgresql,
    "postgres": Backend.postgresql,
    "pg": Backend.postgresql,
}


def _backend_answer(value: str) -> Backend:
    picked = _BACKEND_ANSWERS.get(str(value).strip().lower())
    if picked is None:
        raise typer.BadParameter("type 1 for SQLite or 2 for PostgreSQL")
    return picked


def _port(value: str) -> int:
    text = str(value).strip()
    if text.isdigit() and 1 <= int(text) <= 65535:
        return int(text)
    raise typer.BadParameter("a port is a number from 1 to 65535")


def _ask_postgres(defaults: tuple[str, int, str, str]) -> str:
    host = _ask("  Host", default=defaults[0])
    port: int = _ask("  Port", default=str(defaults[1]), value_proc=_port)
    name = _ask("  Database", default=defaults[2])
    user = _ask("  User", default=defaults[3])
    return _postgres_url(host, port, name, user)


#: What a driver says when nothing at the address is accepting connections yet.
_NOT_LISTENING = (
    "connection refused",
    "could not receive data",
    "closed the connection unexpectedly",
    "timeout expired",
    "timed out",
)


def _hint_for(reason: str, url: str, *, ask: bool) -> str | None:
    """One line on what to try next, for the failures people actually hit."""
    text = reason.lower()
    host, port, database, user = _parts_of(url)
    if "no password supplied" in text:
        if ask:
            return "the server wants a password — type it at the Password prompt"
        return "the server wants a password — name its variable with --password-env"
    if "password authentication failed" in text:
        return f"the password for {user} is wrong — or {user} is not a user there"
    if f'database "{database.lower()}" does not exist' in text:
        return f"there is no database {database} yet: CREATE DATABASE {database} OWNER {user};"
    if f'role "{user.lower()}" does not exist' in text:
        return f"there is no user {user} on that server: CREATE ROLE {user} LOGIN PASSWORD '…';"
    if any(sign in text for sign in _NOT_LISTENING):
        tip = (
            f"nothing is accepting connections on {host}:{port}. Is PostgreSQL running? "
            "In Docker it takes a few seconds to start: `docker logs <container>` says "
            "when it is ready"
        )
        return tip + (" — or try 127.0.0.1, which skips IPv6" if host == "localhost" else "")
    if "could not translate host name" in text or "nodename nor servname" in text:
        return f"{host} does not resolve — check the spelling"
    return None


def _shown(path: Path) -> str:
    """``path`` with the home directory written as ``~``, the way people know it."""
    with contextlib.suppress(ValueError):
        return str(Path("~") / path.relative_to(Path.home()))
    return str(path)


def _postgres_password(
    password_env: str | None, *, ask: bool, previous: str | None = None
) -> str | None:
    """The password to connect with: a named variable, ``PGPASSWORD``, or a prompt.

    ``previous`` is what was typed before a failed attempt: a wrong port should
    not cost a second round of typing the password.
    """
    if password_env:
        password = os.environ.get(password_env, "")
        if not password:
            raise ConfigurationError(
                f"environment variable {password_env} is not set or is empty; export it first"
            )
        return password
    if os.environ.get("PGPASSWORD"):
        _say("password", "from PGPASSWORD in this shell")
        return os.environ["PGPASSWORD"]
    if not ask:
        return None
    hint = (
        "empty to use the same one again"
        if previous
        else f"empty if {_shown(pgpass_file())} has it, or the server needs none"
    )
    entered: str = _ask(f"  Password ({hint})", default="", hide_input=True, show_default=False)
    return entered or previous


def _password_step(url: str, password: str, save: bool | None, *, ask: bool) -> None:
    """Every later command needs the password too: keep it where libpq looks, or say so."""
    if save is None:
        save = ask and _confirm(
            f"  Keep the password in {_shown(pgpass_file())}, readable only by you, so every "
            "command can connect?",
            default=True,
        )
    if save:
        path = save_pgpass(*_parts_of(url), password)
        _say("password", f"kept in {path}, readable only by you", typer.colors.GREEN)
    else:
        _say("password", "not saved — set PGPASSWORD where Test Base runs", typer.colors.YELLOW)


# -------------------------------------------------------------------- command


def init(
    database: Annotated[
        Backend | None,
        typer.Option(
            "--database",
            help="sqlite or postgresql. Asked when not given.",
            case_sensitive=False,
            show_default=False,
        ),
    ] = None,
    database_url: Annotated[
        str | None,
        typer.Option(
            "--database-url",
            help="The database, without a password: postgresql://user@host:5432/dbname, or a "
            "sqlite:/// path. Chooses the backend too.",
            show_default=False,
        ),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            help="Where artifacts — and the SQLite file — are kept. Default: the platform's "
            "data directory.",
            show_default=False,
        ),
    ] = None,
    password_env: Annotated[
        str | None,
        typer.Option(
            "--password-env",
            help="Environment variable holding the PostgreSQL password. Otherwise it is "
            "taken from PGPASSWORD, or asked for.",
            show_default=False,
        ),
    ] = None,
    save_password: Annotated[
        bool | None,
        typer.Option(
            "--save-password/--no-save-password",
            help="Keep the PostgreSQL password in ~/.pgpass, libpq's own file, so every "
            "command can connect. Asked when not given; with --yes, no.",
            show_default=False,
        ),
    ] = None,
    token: Annotated[
        bool | None,
        typer.Option(
            "--token/--no-token",
            help="Create a token for CI to publish with; only its hash is saved. Turns "
            "authentication on. Asked when not given; with --yes, no.",
            show_default=False,
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes", "-y", help="Never ask: the default for anything not given as a flag."
        ),
    ] = False,
) -> None:
    """Choose SQLite or PostgreSQL, check it works, create the tables, and save the choice."""
    from test_base.cli.options import _refuse_inline_password

    ask = not yes
    target = default_config_file()
    existing = read_settings(target)
    before = _current_database()
    typer.echo()
    typer.secho(f"  Test Base setup — saves {target}", bold=True)
    if existing:
        typer.secho(
            "  It exists already: the database, data directory and tokens are updated, "
            "and every other line in it is kept.",
            fg=typer.colors.BRIGHT_BLACK,
        )
    typer.echo()

    # ---------------------------------------------------------------- which
    if database_url:
        _refuse_inline_password(database_url)
        named = backend_of(database_url)
        if named not in SUPPORTED_DATABASES:
            raise ConfigurationError(f"Test Base runs on SQLite or PostgreSQL, not {named!r}")
        backend = Backend(named)
    elif database is not None:
        backend = database
    elif ask:
        typer.echo("  Where should results be kept?")
        typer.echo("    1  SQLite      a file on this machine, nothing to install")
        typer.echo("    2  PostgreSQL  a database server you already run")
        backend = _ask("  Choose", default="1", value_proc=_backend_answer)
    else:
        backend = Backend.sqlite

    # ---------------------------------------------------------------- where
    # Not asked: the default suits nearly everyone, and a second free-text answer
    # straight after a numbered menu is where a "2" meant for the menu lands.
    # Saved: anything but the platform's own default — a directory that only
    # TEST_BASE_DATA_DIR in this shell chose would otherwise be forgotten by
    # every other shell.
    chosen_dir = (data_dir or default_data_dir()).expanduser().resolve()
    values: dict[str, str | None] = {
        DATABASE_URL: None,
        DATA_DIR: None if chosen_dir == _platform_data_dir() else str(chosen_dir),
    }

    # ------------------------------------------------------------- database
    if ask:
        typer.echo()
    if backend is Backend.sqlite:
        values[DATABASE_URL] = database_url
        _prepare(database_url, chosen_dir, confirm=False)
    else:
        url, password = _connect_postgres(database_url, password_env, chosen_dir, ask=ask)
        values[DATABASE_URL] = url
        if password:
            _password_step(url, password, save_password, ask=ask)

    # ---------------------------------------------------------------- token
    hashes = [part for part in existing.get(TOKEN_HASHES, "").split(",") if part.strip()]
    dropped = False
    if hashes and ask and token is None:
        count = "the CI token" if len(hashes) == 1 else f"the {len(hashes)} CI tokens"
        if not _confirm(f"\n  Keep {count} already saved?", default=True):
            hashes, dropped = [], True
    if token is None:
        question = (
            "\n  Create another CI token?"
            if hashes
            else "\n  Create a token for CI to publish with? Authentication turns on: "
            "publishing needs the token, the dashboard stays readable, and clearing old "
            "data moves to `test-base prune`"
        )
        token = ask and _confirm(question, default=False)
    plaintext = None
    if token:
        from test_base.api.security import generate_token, hash_token

        plaintext = generate_token()
        hashes.append(hash_token(plaintext))
    values[TOKEN_HASHES] = ",".join(hashes) or None

    # ----------------------------------------------------------------- save
    write_settings(target, values)
    typer.echo()
    label = "PostgreSQL" if backend is Backend.postgresql else "SQLite"
    _say(
        "using",
        f"{label} — {values[DATABASE_URL] or chosen_dir / 'test-base.db'}",
        typer.colors.GREEN,
    )
    _say("data", f"{chosen_dir}  (artifacts; --data-dir moves it)")
    _say("saved", str(target), typer.colors.GREEN)
    if dropped:
        _say("tokens", "removed — publishing needs no token again", typer.colors.YELLOW)
    if os.environ.get(CONFIG_FILE_ENV):
        _say("note", f"{CONFIG_FILE_ENV} chose this file — keep it set where Test Base runs")
    overridden = _overridden(values)
    for note in overridden.values():
        _say("note", note, typer.colors.YELLOW)
    if DATABASE_URL not in overridden:
        after = Settings(database_url=values[DATABASE_URL], data_dir=chosen_dir)
        moved = _left_behind(before, after.resolved_database_url)
        if moved:
            _say("note", moved, typer.colors.YELLOW)

    if plaintext:
        typer.echo()
        typer.secho("  CI token (shown once — copy it now):", bold=True)
        typer.secho(f"  {plaintext}", fg=typer.colors.GREEN, bold=True)
        typer.secho(
            "  In CI: export TEST_BASE_TOKEN, then test-base publish results.xml "
            "--url https://… --project p --token-env TEST_BASE_TOKEN",
            fg=typer.colors.BRIGHT_BLACK,
        )

    typer.echo()
    typer.secho("  Next:", bold=True)
    typer.echo("    test-base db check     confirm the database is ready")
    typer.echo("    test-base serve        start the dashboard on http://127.0.0.1:8000")
    typer.echo()


def _connect_postgres(
    url: str | None, password_env: str | None, data_dir: Path, *, ask: bool
) -> tuple[str, str | None]:
    """Ask for the server until it answers — or, without questions, try once."""
    if url is None and not ask:
        raise ConfigurationError(
            "PostgreSQL without questions needs --database-url postgresql://user@host:5432/dbname"
        )
    defaults = ("localhost", 5432, "test_base", "test_base")
    password: str | None = None
    while True:
        candidate = url or _ask_postgres(defaults)
        missing = _driver_missing(candidate)
        if missing:
            raise ConfigurationError(
                f"PostgreSQL needs its driver ({missing}), which is not installed: "
                "pip install 'test-base[postgres]'"
            )
        password = _postgres_password(password_env, ask=ask, previous=password)
        try:
            with _password(password):
                _prepare(candidate, data_dir, confirm=ask)
        except ConfigurationError as exc:
            hint = _hint_for(exc.message, candidate, ask=ask)
            # A typo in a host name should cost a retype, not the whole setup.
            if url is not None or not ask:
                if hint is None:
                    raise
                raise ConfigurationError(f"{exc.message}\nhint: {hint}", detail=exc.detail) from exc
            typer.secho(f"  {exc.message}", fg=typer.colors.RED)
            if hint:
                _say("hint", hint, typer.colors.YELLOW)
            if not _confirm("  Try different details?", default=True):
                raise
            defaults = _parts_of(candidate)
            continue
        return candidate, password
