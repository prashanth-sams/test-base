# Publishing from GitLab CI

The same two steps as everywhere else — upload the report when the suite
finishes, then, for a merge request, ask Test Base whether the run passes its
project's quality gate — expressed as a `.gitlab-ci.yml`. Nothing here needs a
GitLab integration on the Test Base server; `curl` and the `test-base` CLI are the
whole of it.

## Before you start

Create a publishing token on a machine that has Test Base installed:

```shell
$ test-base token create --label gitlab
```

Add the **token** as a CI/CD variable named `TEST_BASE_TOKEN` (Settings → CI/CD →
Variables), masked and protected as your branches allow. The **hash** goes into
the server's `TEST_BASE_API_TOKEN_HASHES`. Add `TEST_BASE_URL` beside it.

Or keep the token in the server's own database, limited to this project's
results — run this where the server runs. There is then no hash to configure and
nothing to restart, and `test-base token revoke ci-payments` stops it working at
once:

```shell
$ test-base token create --name ci-payments --project payments-api
```

For the merge request check you also need a **GitLab** token: setting a commit
status and leaving a note are API calls `CI_JOB_TOKEN` may not make. Create a
project access token (Settings → Access tokens) with the `api` scope and at least
the Developer role, and add it as a masked variable named `GITLAB_TOKEN`. Without
it the gate still blocks merges — the job fails — but posts nothing.

## Upload a report when the suite finishes

```yaml
test:
  stage: test
  image: python:3.12
  script:
    - pip install -e ".[dev]" test-base
    # Record the result instead of stopping on it: the failing run is the one
    # you most want in the dashboard. The job still fails at the end.
    - pytest --junitxml=results.xml || status=$?
    - |
      test-base publish results.xml \
        --url "$TEST_BASE_URL" \
        --project payments-api --team payments --type component \
        --branch "${CI_MERGE_REQUEST_SOURCE_BRANCH_NAME:-$CI_COMMIT_REF_NAME}" \
        --commit "$CI_COMMIT_SHA" \
        --pipeline-id "$CI_PIPELINE_ID" --pipeline-url "$CI_PIPELINE_URL" \
        --run-key "$CI_PIPELINE_ID" \
        --token-env TEST_BASE_TOKEN
    - exit ${status:-0}
  artifacts:
    when: always
    reports:
      junit: results.xml   # GitLab's own test view, if you use it
```

`--token-env` names the variable; the token never appears on a command line,
where every process on the runner could read it and a traced script would print
it.

Without Python on the image, `curl` does the same:

```shell
curl --fail-with-body -sS -X POST "$TEST_BASE_URL/api/v1/imports" \
  -H "Authorization: Bearer $TEST_BASE_TOKEN" \
  -F "file=@results.xml" -F "project=payments-api" -F "type=component" \
  -F "branch=$CI_COMMIT_REF_NAME" -F "commit=$CI_COMMIT_SHA" \
  -F "run_key=$CI_PIPELINE_ID" -F "ci_provider=gitlab" \
  -F "pipeline_id=$CI_PIPELINE_ID" -F "pipeline_url=$CI_PIPELINE_URL"
```

## Parallel jobs that belong to one run

`parallel: 4` starts four copies of the job, each told its place by
`CI_NODE_INDEX` and `CI_NODE_TOTAL` — exactly a shard. Every copy publishes with
the pipeline's id as the run key and its own shard, and the server builds one run
from all four:

```yaml
test:
  stage: test
  parallel: 4
  script:
    - pip install -e ".[dev]" test-base
    - pytest --junitxml=results.xml --shard="$CI_NODE_INDEX/$CI_NODE_TOTAL" || status=$?
    - |
      test-base publish results.xml --url "$TEST_BASE_URL" \
        --project payments-api --type component \
        --run-key "$CI_PIPELINE_ID" --shard "$CI_NODE_INDEX/$CI_NODE_TOTAL" \
        --branch "$CI_COMMIT_REF_NAME" --commit "$CI_COMMIT_SHA" \
        --token-env TEST_BASE_TOKEN
    - exit ${status:-0}
```

The run stays `running` until the fourth shard is in, in whatever order they
arrive.

## Gate the merge request

A job in a later stage asks for the run's verdict against the project's
[quality gate](../quality-gates.md), posts it, and fails when the gate does:

```yaml
stages: [test, gate]

quality-gate:
  stage: gate
  image: python:3.12-slim
  # Run even when tests failed: the gate is what says why, on the merge request.
  when: always
  script:
    - pip install --quiet test-base
    - |
      test-base gate check \
        --url "$TEST_BASE_URL" \
        --project payments-api \
        --run-key "$CI_PIPELINE_ID" \
        --wait 10m --gitlab --comment
```

It sets a commit status named `test-base/payments-api/component` on the pipeline's
commit, filed under this pipeline beside its jobs, linking to the run's page —
pass `--dashboard-url` when people open Test Base at another address than the
runner uses. In a merge request pipeline (`CI_MERGE_REQUEST_IID` is set),
`--comment` keeps one note on the merge request up to date; in a branch pipeline
there is no merge request to comment on, and it says so.

To block merging on it, turn on Settings → Merge requests → **Pipelines must
succeed**: the job fails with the gate, so the pipeline does.

The rules come from the server: set them once with an administrator token — or
one with the `maintain` role on the project, which no publishing token can hold —
and compare merge requests with `main`:

```shell
test-base gate set --project payments-api --url "$TEST_BASE_URL" \
  --max-newly-failing 0 --min-pass-rate 95 --baseline-branch main
```

A project without a gate of its own is judged by the default — no test failed,
and at least one ran.

`gate check` exits 0 when the gate passed, 1 when it failed, 75 when the run was
still going at the end of the wait, and 7 when the verdict was reached but GitLab
refused the status.

## Things that go wrong

| Symptom | Cause |
|---|---|
| Job green, nothing in the dashboard | `curl` without `--fail-with-body`; it exits 0 on a 4xx. |
| Results only for passing pipelines | `pytest` failing the script before the publish line; record its status instead, as above. |
| One run per parallel job | The jobs did not share `--run-key`. |
| Gate: `CI_JOB_TOKEN cannot do this` | `GITLAB_TOKEN` is unset, or lacks the `api` scope or the Developer role. Exit 7 when the gate passed. |
| Gate exits 75 | The run is still going: a parallel job never published. Use `--wait`, and check the test jobs' logs. |
| Gate: `nothing to compare with` | No finished run on the baseline branch with the same team, component, type and environment. |
| No note on the merge request | The pipeline is a branch pipeline; only merge request pipelines carry `CI_MERGE_REQUEST_IID`. |
