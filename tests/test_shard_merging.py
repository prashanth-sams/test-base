"""Several report files, and several parallel shards, folding into one run.

The case this exists for: a CI matrix splits a suite four ways and every shard
publishes its own JUnit file into the same run. Before this, the second file to
arrive was silently dropped — the adapters derive event ids from
``(source, run, sequence, type)``, every file numbers its events from 1, so file
two's events looked like duplicates of file one's — and the first shard to
finish marked the whole run passed while three were still running.
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from test_base.domain.models import ImportResult, RunDetail, ShardRef
from test_base.domain.status import RunStatus, TestStatus
from test_base.errors import AdapterError, TestBaseError, ValidationError
from test_base.service.imports import ImportRequest, ImportService, ImportUpload
from test_base.service.runs import RunService

# ------------------------------------------------------------------ helpers


def report(
    suite: str,
    cases: dict[str, str],
    *,
    timestamp: str = "2026-11-17T10:00:00",
    seconds: float = 1.0,
) -> bytes:
    """A JUnit file. ``cases`` maps each test's name to passed, failed or skipped."""
    body = []
    for name, outcome in cases.items():
        inner = {
            "failed": '<failure message="boom">AssertionError: boom</failure>',
            "skipped": "<skipped/>",
        }.get(outcome, "")
        body.append(
            f'<testcase classname="{suite}" name="{name}" time="{seconds}">{inner}</testcase>'
        )
    failures = sum(outcome == "failed" for outcome in cases.values())
    return (
        f'<?xml version="1.0"?><testsuite name="{suite}" tests="{len(cases)}" '
        f'failures="{failures}" time="{seconds * len(cases)}" timestamp="{timestamp}">'
        + "".join(body)
        + "</testsuite>"
    ).encode()


CART = report("tests.cart", {"add": "passed", "remove": "passed", "total": "failed"})
PAY = report(
    "tests.pay",
    {"card": "passed", "refund": "passed", "wallet": "passed"},
    timestamp="2026-11-17T10:00:05",
)
SEARCH = report(
    "tests.search", {"by_name": "passed", "by_tag": "skipped"}, timestamp="2026-11-17T09:59:58"
)


def ingest(context: Any, *files: tuple[str, bytes], **fields: Any) -> ImportResult:
    request = ImportRequest(project_key="web", source="urn:test-base:test", **fields)
    uploads = [ImportUpload(io.BytesIO(data), filename=name) for name, data in files]
    return ImportService(context).import_files(uploads, request)


def detail(context: Any, run_id: uuid.UUID) -> RunDetail:
    with context.uow_factory(read_only=True) as uow:
        found = uow.runs.get_run_detail(run_id, comparison=False)
    assert found is not None
    return found


def cases_by_name(run: RunDetail) -> dict[str, Any]:
    return {test.name: test for test in run.tests}


# ------------------------------------------------- one run, many files


def test_two_files_imported_into_one_run_keep_every_test(context: Any) -> None:
    """The regression: file two used to come back "0 applied, all ignored"."""
    run_id = uuid.uuid4()
    first = ingest(context, ("cart.xml", CART), run_id=run_id)
    second = ingest(context, ("pay.xml", PAY), run_id=run_id)

    assert second.events_applied > 0 and second.events_ignored == 0
    assert second.created is False
    assert first.run_id == second.run_id == run_id
    counts = detail(context, run_id).run.counts
    assert (counts.total, counts.passed, counts.failed) == (6, 5, 1)


def test_the_same_file_again_changes_nothing(context: Any) -> None:
    run_id = uuid.uuid4()
    ingest(context, ("cart.xml", CART), ("pay.xml", PAY), run_id=run_id)
    again = ingest(context, ("pay.xml", PAY), run_id=run_id)

    assert again.events_applied == 0 and again.events_ignored > 0
    run = detail(context, run_id)
    assert run.run.counts.total == 6
    assert all(len(test.attempts) == 1 for test in run.tests)


def test_a_regenerated_report_with_the_same_results_adds_no_attempt(context: Any) -> None:
    """Different bytes, same facts: the same results reported twice, not a retry."""
    run_id = uuid.uuid4()
    ingest(context, ("cart.xml", CART), run_id=run_id)
    regenerated = report(
        "tests.cart", {"add": "passed", "remove": "passed", "total": "failed"}, seconds=1.5
    )
    result = ingest(context, ("cart.xml", regenerated), run_id=run_id)

    assert result.events_applied > 0, "a different file is applied, not ignored"
    run = detail(context, run_id)
    assert all(len(test.attempts) == 1 for test in run.tests)
    assert run.run.counts.retried == 0


def test_a_rerun_that_disagrees_becomes_the_next_attempt(context: Any) -> None:
    """A shard re-run that turns red green must not erase the red: that is the flake."""
    run_id = uuid.uuid4()
    ingest(context, ("cart.xml", CART), run_id=run_id)
    rerun = report("tests.cart", {"total": "passed"}, timestamp="2026-11-17T10:05:00")
    ingest(context, ("cart-rerun.xml", rerun), run_id=run_id)

    total = cases_by_name(detail(context, run_id))["total"]
    assert [attempt.status for attempt in total.attempts] == [TestStatus.FAILED, TestStatus.PASSED]
    assert total.attempts[0].failure is not None, "the first verdict is kept, not overwritten"
    assert total.status is TestStatus.PASSED and total.flaky
    counts = detail(context, run_id).run.counts
    assert (counts.failed, counts.flaky, counts.retried) == (0, 1, 1)


def test_several_files_in_one_import_land_in_one_run(context: Any) -> None:
    result = ingest(context, ("cart.xml", CART), ("pay.xml", PAY), ("search.xml", SEARCH))

    assert result.created is True
    assert [file.filename for file in result.files] == ["cart.xml", "pay.xml", "search.xml"]
    assert all(file.adapter == "junit-xml" and file.events_applied for file in result.files)
    assert result.counts.total == 8
    run = detail(context, result.run_id).run
    assert run.status is RunStatus.FAILED
    assert run.shards is None, "files are not shards unless someone says so"


def test_one_unreadable_file_fails_the_whole_import(context: Any) -> None:
    """All or nothing: a half-imported shard would look like a complete one."""
    run_id = uuid.uuid4()
    with pytest.raises(TestBaseError):
        ingest(context, ("cart.xml", CART), ("broken.xml", b"<testsuite><testcase"), run_id=run_id)
    with context.uow_factory(read_only=True) as uow:
        assert uow.runs.get_run(run_id) is None


def test_an_empty_file_among_several_is_named(context: Any) -> None:
    with pytest.raises(AdapterError) as caught:
        ingest(context, ("cart.xml", CART), ("empty.xml", b""))
    assert caught.value.detail == {"filename": "empty.xml"}


def test_a_second_file_continues_the_runs_sequence(context: Any) -> None:
    """Every file numbers from 1; stored, the run's sequence must still only climb."""
    run_id = uuid.uuid4()
    ingest(context, ("cart.xml", CART), run_id=run_id)
    ingest(context, ("pay.xml", PAY), run_id=run_id)
    with context.uow_factory(read_only=True) as uow:
        sequences = [event.sequence for event in uow.events.list_events(run_id)]
    assert sequences == sorted(set(sequences)), "no sequence number is used twice"
    assert sequences[0] == 1


# ----------------------------------------------------------- shards


def test_a_sharded_run_waits_for_every_shard(context: Any) -> None:
    run_id = uuid.uuid4()
    ingest(context, ("cart.xml", CART), run_id=run_id, shard=ShardRef.parse("1/3"))
    ingest(context, ("pay.xml", PAY), run_id=run_id, shard=ShardRef.parse("2/3"))

    waiting = detail(context, run_id).run
    assert waiting.status is RunStatus.RUNNING, "two of three shards is not a finished run"
    assert waiting.finished_at is None
    assert waiting.shards is not None
    assert (waiting.shards.total, waiting.shards.finished, waiting.shards.waiting) == (
        3,
        [1, 2],
        [3],
    )

    last = ingest(context, ("search.xml", SEARCH), run_id=run_id, shard=ShardRef.parse("3/3"))
    assert last.shard == ShardRef(index=3, total=3)
    done = detail(context, run_id).run
    assert done.status is RunStatus.FAILED
    assert done.shards is not None and done.shards.waiting == []
    assert done.counts.total == 8


def test_shards_may_arrive_in_any_order(context: Any) -> None:
    """The run started with its earliest shard and finished with its latest."""
    run_id = uuid.uuid4()
    for name, data, shard in (
        ("pay", PAY, "2/3"),
        ("search", SEARCH, "3/3"),
        ("cart", CART, "1/3"),
    ):
        ingest(context, (f"{name}.xml", data), run_id=run_id, shard=ShardRef.parse(shard))

    run = detail(context, run_id).run
    assert run.status is RunStatus.FAILED
    assert run.started_at == datetime.fromisoformat("2026-11-17T09:59:58+00:00")  # search
    assert run.finished_at == datetime.fromisoformat(
        "2026-11-17T10:00:08+00:00"
    )  # pay: 10:00:05 + 3s
    assert run.duration_ms == 10_000


def test_finishing_the_run_outright_gives_up_on_a_missing_shard(context: Any) -> None:
    run_id = uuid.uuid4()
    ingest(context, ("cart.xml", CART), run_id=run_id, shard=ShardRef.parse("1/2"))
    finished = RunService(context).finish_run(run_id)

    assert finished.status is RunStatus.FAILED
    assert finished.shards is not None and finished.shards.waiting == [2]


def test_a_run_key_lands_every_shard_in_the_same_run(context: Any) -> None:
    one = ingest(context, ("cart.xml", CART), run_key="gh-1234", shard=ShardRef.parse("1/2"))
    two = ingest(context, ("pay.xml", PAY), run_key="gh-1234", shard=ShardRef.parse("2/2"))

    assert one.run_id == two.run_id
    assert one.created is True and two.created is False
    assert detail(context, one.run_id).run.status is RunStatus.FAILED

    request = ImportRequest(project_key="api", source="urn:test-base:test", run_key="gh-1234")
    elsewhere = ImportService(context).import_files(
        [ImportUpload(io.BytesIO(CART), filename="cart.xml")], request
    )
    assert elsewhere.run_id != one.run_id, "the same CI run in another project is another run"


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"run_key": "gh-1", "run_id": uuid.uuid4()}, "not both"),
        ({"run_key": "   "}, "empty"),
    ],
)
def test_a_run_needs_one_unambiguous_name(
    context: Any, fields: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ingest(context, ("cart.xml", CART), **fields)


@pytest.mark.parametrize("text", ["5/4", "0/4", "2-4", "two/four", "1/1001"])
def test_a_shard_that_cannot_exist_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="shard"):
        ShardRef.parse(text)


# ------------------------------------------------------------- REST


def test_the_import_endpoint_takes_several_files_a_shard_and_a_run_key(client: Any) -> None:
    def post(shard: str, *files: tuple[str, bytes]) -> Any:
        return client.post(
            "/api/v1/imports",
            data={"project": "web", "run_key": "ci-77", "shard": shard},
            files=[("file", (name, data, "application/xml")) for name, data in files],
        )

    first = post("1/2", ("cart.xml", CART), ("pay.xml", PAY))
    assert first.status_code == 201, first.text
    body = first.json()
    assert [file["filename"] for file in body["files"]] == ["cart.xml", "pay.xml"]
    assert body["shard"] == {"index": 1, "total": 2}
    run = client.get(f"/api/v1/runs/{body['run_id']}").json()["run"]
    assert run["status"] == "running"
    assert run["shards"] == {"total": 2, "finished": [1], "waiting": [2]}

    second = post("2/2", ("search.xml", SEARCH))
    assert second.json()["run_id"] == body["run_id"]
    run = client.get(f"/api/v1/runs/{body['run_id']}").json()["run"]
    assert run["status"] == "failed" and run["counts"]["total"] == 8


def test_the_import_endpoint_explains_a_malformed_shard(client: Any) -> None:
    response = client.post(
        "/api/v1/imports",
        data={"project": "web", "shard": "5/4"},
        files={"file": ("cart.xml", CART, "application/xml")},
    )
    assert response.status_code == 422
    assert "INDEX <= TOTAL" in response.text


def test_live_shards_open_one_run_and_finish_it_one_shard_at_a_time(client: Any) -> None:
    opened = [
        client.post(
            "/api/v1/runs",
            json={"project_key": "web", "run_key": "ci-9", "shard": {"index": n, "total": 2}},
        ).json()
        for n in (1, 2)
    ]
    run_id = opened[0]["id"]
    assert opened[1]["id"] == run_id, "the second shard joins the run the first one opened"

    half = client.post(f"/api/v1/runs/{run_id}/finish", json={"shard": {"index": 1, "total": 2}})
    assert half.json()["status"] == "running"
    assert half.json()["shards"]["waiting"] == [2]
    whole = client.post(f"/api/v1/runs/{run_id}/finish", json={"shard": {"index": 2, "total": 2}})
    assert whole.json()["finished_at"] is not None
    assert whole.json()["shards"]["waiting"] == []


# -------------------------------------------------------------- CLI


@pytest.fixture
def runner() -> CliRunner:
    from test_base.cli import _register

    _register()
    return CliRunner()


@pytest.fixture
def cli_env(tmp_path: Path) -> dict[str, str]:
    import os

    env = {key: value for key, value in os.environ.items() if not key.startswith("TEST_BASE_")}
    env["TEST_BASE_DATA_DIR"] = str(tmp_path / "data")
    env["TEST_BASE_STORE_RAW_REPORTS"] = "false"
    return env


def test_ingest_takes_several_files_and_a_shard(
    runner: CliRunner, cli_env: dict[str, str], tmp_path: Path
) -> None:
    from test_base.cli import app

    (tmp_path / "cart.xml").write_bytes(CART)
    (tmp_path / "pay.xml").write_bytes(PAY)
    args = ["ingest", str(tmp_path / "cart.xml"), str(tmp_path / "pay.xml"), "--project", "web"]
    shown = runner.invoke(app, [*args, "--run-key", "ci-5", "--shard", "1/2"], env=cli_env)
    assert shown.exit_code == 0, shown.output
    assert "files     2" in shown.output and "shard     1/2" in shown.output

    again = runner.invoke(
        app, [*args, "--run-key", "ci-5", "--shard", "1/2", "--json"], env=cli_env
    )
    body = json.loads(again.stdout)
    assert body["events_applied"] == 0, "the same files again change nothing"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--run-key", "ci-5", "--run-id", str(uuid.uuid4())], "not both"),
        (["--shard", "3/2"], "is not a shard"),
    ],
)
def test_ingest_refuses_a_contradiction_as_a_usage_error(
    runner: CliRunner, cli_env: dict[str, str], tmp_path: Path, extra: list[str], message: str
) -> None:
    from test_base.cli import app

    (tmp_path / "cart.xml").write_bytes(CART)
    result = runner.invoke(
        app, ["ingest", str(tmp_path / "cart.xml"), "--project", "web", *extra], env=cli_env
    )
    assert result.exit_code == 2
    assert message in result.output


# -------------------------------------------------------------- SDK


@pytest.mark.slow
def test_publish_report_sends_several_files(live_server: Any, tmp_path: Path) -> None:
    from test_base.sdk import TestBaseClient

    (tmp_path / "cart.xml").write_bytes(CART)
    (tmp_path / "pay.xml").write_bytes(PAY)
    with TestBaseClient(live_server.url, retries=0) as sdk:
        result = sdk.publish_report(
            [tmp_path / "cart.xml", tmp_path / "pay.xml"],
            project_key="web",
            run_key="ci-3",
            shard="1/1",
        )
    assert [file.filename for file in result.files] == ["cart.xml", "pay.xml"]
    assert result.shard == ShardRef(index=1, total=1)
    assert result.counts.total == 6


def test_a_retried_upload_sends_the_whole_file_again(tmp_path: Path) -> None:
    """A 503 from a busy server is retried — with the file rewound, not at EOF."""
    from test_base.sdk import TestBaseClient

    bodies: list[bytes] = []

    def server(request: httpx.Request) -> httpx.Response:
        bodies.append(request.read())
        if len(bodies) == 1:
            return httpx.Response(503, headers={"retry-after": "0"}, json={"error": "busy"})
        return httpx.Response(
            201,
            json={"run_id": str(uuid.uuid4()), "project_key": "web", "adapter": "junit-xml"},
        )

    (tmp_path / "cart.xml").write_bytes(CART)
    transport = httpx.Client(base_url="http://test-base", transport=httpx.MockTransport(server))
    with TestBaseClient("http://test-base", client=transport, retries=1) as sdk:
        sdk.publish_report([tmp_path / "cart.xml"], project_key="web")

    assert len(bodies) == 2
    assert CART in bodies[0] and CART in bodies[1], "the retry carried the whole report"
