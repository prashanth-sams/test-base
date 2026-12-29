# Publishing from GitHub Actions

Two ways to get results into Test Base from a GitHub workflow: upload the report
file when the suite finishes, or stream results while it runs. Start with the
first — it is three lines and works with any framework that can write JUnit XML.

Everything here is plain `curl` or the `test-base` CLI. There is no Test Base
action to install and nothing GitHub-specific in the API.

## Before you start

Create a token on a machine that has Test Base installed:

```shell
$ test-base token create --label github-actions
```

It prints two things. The **token** goes into your repository's secrets as
`TEST_BASE_TOKEN` (Settings → Secrets and variables → Actions). The **hash** goes
into the server's `TEST_BASE_API_TOKEN_HASHES`. The server never sees the token
itself, and nothing can recover it from the server if you lose it.

Or keep the token in the server's own database, limited to this project's
results — run this where the server runs. There is then no hash to configure and
nothing to restart, and `test-base token revoke ci-payments` stops it working at
once:

```shell
$ test-base token create --name ci-payments --project payments-api
```

## Upload a report when the suite finishes

```yaml
name: Tests

on: [push, pull_request]

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install
        run: pip install -e ".[dev]"

      # `--junitxml` is pytest's; every framework has an equivalent. Nothing
      # about the report has to know Test Base exists.
      - name: Run tests
        run: pytest --junitxml=results.xml

      - name: Publish results
        # `always()` is the whole point of this step. Without it the step is
        # skipped exactly when the tests failed — which is the run you most
        # wanted in the dashboard.
        if: always()
        env:
          TEST_BASE_TOKEN: ${{ secrets.TEST_BASE_TOKEN }}
        run: |
          curl --fail-with-body -sS -X POST "$TEST_BASE_URL/api/v1/imports" \
            -H "Authorization: Bearer $TEST_BASE_TOKEN" \
            -F "file=@results.xml" \
            -F "project=payments-api" \
            -F "team=payments" \
            -F "component=checkout" \
            -F "type=component" \
            -F "environment=ci" \
            -F "branch=${GITHUB_REF_NAME}" \
            -F "commit=${GITHUB_SHA}" \
            -F "trigger=${{ github.event_name == 'pull_request' && 'pull_request' || 'push' }}" \
            -F "ci_provider=github-actions" \
            -F "pipeline_id=${GITHUB_RUN_ID}" \
            -F "pipeline_url=${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
        env:
          TEST_BASE_URL: https://test-base.internal
```

`--fail-with-body` matters: without it `curl` exits 0 on a 4xx and the step goes
green while nothing was published. With it, you get the server's
`{"error": "...", "message": "..."}` in the log and a failing step.

If Python is already in the job, the CLI is tidier and gives the same result:

```yaml
      - name: Publish results
        if: always()
        env:
          TEST_BASE_TOKEN: ${{ secrets.TEST_BASE_TOKEN }}
        run: |
          pip install test-base
          test-base publish results.xml \
            --url https://test-base.internal \
            --project payments-api --team payments --type component \
            --branch "$GITHUB_REF_NAME" --commit "$GITHUB_SHA" \
            --pipeline-id "$GITHUB_RUN_ID" \
            --token-env TEST_BASE_TOKEN
```

The token is read from the environment, never passed as an argument — an
argument is visible in `ps` to every other process on the runner and is echoed
into the log if the step is traced.

## Shards that belong to one run

A matrix job produces one report per shard. Published naively that is four runs
with a quarter of the tests each, and the dashboard shows four unrelated
half-red runs instead of one complete one.

Give every shard the same `--run-key` and its own `--shard`. The server turns
the key into one run id, so no job has to run first to generate one:

```yaml
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        shard: [1, 2, 3, 4]
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install -e ".[dev]" test-base

      - run: pytest --junitxml=results.xml --shard=${{ matrix.shard }}/4

      - name: Publish this shard into the shared run
        if: always()
        env:
          TEST_BASE_TOKEN: ${{ secrets.TEST_BASE_TOKEN }}
        run: |
          test-base publish results.xml \
            --url https://test-base.internal \
            --project payments-api --team payments --type component \
            --run-key "$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" \
            --shard ${{ matrix.shard }}/4 \
            --branch "$GITHUB_REF_NAME" --commit "$GITHUB_SHA" \
            --token-env TEST_BASE_TOKEN
```

Four shards produce one run with all the tests. It stays `running` until the
fourth shard is in, whatever order they arrive in, and its start and finish span
all four. A shard with several report files passes them all to one `publish`:
they land together or not at all.

`$GITHUB_RUN_ATTEMPT` in the key makes "Re-run jobs" a new Test Base run. Leave
it out to fold a re-run into the original run instead: an identical report
changes nothing, and a re-run that turns a failure green becomes the test's
second attempt, so the test shows as flaky instead of the failure vanishing.

## Gate the pull request

One job after the tests asks Test Base for the run's verdict against the
project's [quality gate](../quality-gates.md), posts it to the pull request as a
commit status, and fails if the gate does:

```yaml
  gate:
    needs: test
    # Even when a shard failed — the gate is what says why, on the pull request.
    if: always()
    runs-on: ubuntu-latest
    permissions:
      statuses: write        # the commit status
      pull-requests: write   # only for --comment
    steps:
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install test-base

      - name: Quality gate
        env:
          TEST_BASE_TOKEN: ${{ secrets.TEST_BASE_TOKEN }}
          GITHUB_TOKEN: ${{ github.token }}
        run: |
          test-base gate check \
            --url https://test-base.internal \
            --project payments-api \
            --run-key "$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT" \
            --wait 10m --github --comment
```

The same `--run-key` the shards published with finds their run; `--wait 10m`
covers a shard still uploading. The status — `test-base/payments-api/component` —
goes on the pull request's head commit, not on the merge commit `GITHUB_SHA`
names, and links to the run's page. `--comment` keeps one comment on the pull
request up to date, and the job summary gets the same table. To make the gate
required, add the status (or the `gate` job) under branch protection's required
checks.

The rules come from the server, not from this file: set them once with
`test-base gate set` and an administrator token, or a token with the `maintain`
role on the project. Without a gate of its own the
project is judged by the default — no test failed, and at least one ran. For a
pull request, compare with `main`:

```shell
test-base gate set --project payments-api --url https://test-base.internal \
  --max-newly-failing 0 --min-pass-rate 95 --baseline-branch main
```

A pull request from a fork gets a read-only token, so GitHub refuses the status;
`gate check` says so and carries on, and the job's own result is the check. Its
exit codes are the contract: 0 passed, 1 failed, 75 still running, 7 decided but
not posted.

## Streaming results while the suite runs

Worth it when a suite takes long enough that people watch it. Open a run first,
post results as they finish, close it at the end:

```yaml
      - name: Open the run
        id: run
        env:
          TEST_BASE_TOKEN: ${{ secrets.TEST_BASE_TOKEN }}
        run: |
          RUN=$(curl --fail-with-body -sS -X POST "$TEST_BASE_URL/api/v1/runs" \
            -H "Authorization: Bearer $TEST_BASE_TOKEN" \
            -H 'content-type: application/json' \
            -d "{\"project_key\":\"payments-api\",\"test_type\":\"e2e\",
                 \"context\":{\"branch\":\"$GITHUB_REF_NAME\",\"ci_provider\":\"github-actions\"}}" \
            | jq -r .id)
          echo "id=$RUN" >> "$GITHUB_OUTPUT"

      - name: Run the suite
        run: pytest --test-base-run-id="${{ steps.run.outputs.id }}"

      - name: Close the run
        if: always()
        env:
          TEST_BASE_TOKEN: ${{ secrets.TEST_BASE_TOKEN }}
        run: |
          curl --fail-with-body -sS -X POST \
            "$TEST_BASE_URL/api/v1/runs/${{ steps.run.outputs.id }}/finish" \
            -H "Authorization: Bearer $TEST_BASE_TOKEN" \
            -H 'content-type: application/json' -d '{}'
```

The final status is folded from the results that actually arrived, so a
cancelled job that never reaches the close step still shows what it managed to
report — as a run that is still open, which is the truth.

## Attaching screenshots and traces

```shell
curl --fail-with-body -sS -X POST "$TEST_BASE_URL/api/v1/runs/$RUN/artifacts" \
  -H "Authorization: Bearer $TEST_BASE_TOKEN" \
  -F "file=@test-results/failure.png" \
  -F "kind=screenshot" \
  -F "test_id=$TEST_ID"
```

Artifacts are content-addressed, so fifty shards uploading the same screenshot
store one copy.

## Things that go wrong

| Symptom | Cause |
|---|---|
| Step is green, nothing in the dashboard | `curl` without `--fail-with-body`; it exits 0 on a 4xx. |
| Results only appear when tests pass | The publish step is missing `if: always()`. |
| Four runs instead of one | Shards did not share a `--run-key`. |
| The run never leaves `running` | A shard never published — its job failed before the publish step (missing `if: always()`?). Close the run with `POST /api/v1/runs/{id}/finish`. |
| `415 unknown_format` | The file is not JUnit XML or Test Base JSON. `GET /api/v1/adapters` lists what this server accepts. |
| `401 unauthorized` | The secret is unset — a missing secret expands to an empty string rather than failing. |
| Every run says branch `HEAD` | On `pull_request`, `GITHUB_REF_NAME` is `<n>/merge`. Use `github.head_ref` for the source branch. |
| Gate: `Resource not accessible by integration` | The job lacks `permissions: statuses: write` (or `pull-requests: write` for `--comment`); exit 7. |
| Gate exits 75 | The run is still going: a shard never published, or the gate ran before the shards. Add `needs:`, and `--wait`. |
| Gate: `nothing to compare with` | No finished run on the baseline branch with the same team, component, type and environment — publish `main` the same way as the pull request. |
| Gate: the status is on no pull request | In a `workflow_run` workflow, pass `--sha ${{ github.event.workflow_run.head_sha }}`. |
