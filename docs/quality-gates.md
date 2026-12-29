# Quality gates

A quality gate says whether a run is good enough — **passed**, **failed**, or
**pending** while it is still going — by rules each project chooses: "at least
98% passed", "nothing that passes on `main` fails here", "nothing failed in a way
never seen before". Every run page shows its verdict, `GET /api/v1/runs/{id}/gate`
returns it, and one CI step puts it on the pull request it tested.

The server works the verdict out from the stored results every time it is asked,
with the same numbers the dashboard shows, so the run page and the pull request's
check cannot disagree. The decisions behind it are in
[ADR-0005](adr/0005-quality-gates.md).

## The verdict

| Verdict | Means |
|---|---|
| `passed` | Every condition held. |
| `failed` | At least one did not. |
| `pending` | The run has not finished. A gate never passes a run that is still going — a sharded run with one shard still uploading has, so far, no failures in the shard that is going to fail. The conditions are still worked out, so you can see where it is heading. |

Each condition is `passed`, `failed`, or `skipped` — a comparison with nothing to
compare against, which does not fail the run and is always shown, because "no
finished run on main to compare with" is also what a typo in the branch name
looks like. A cancelled run fails.

## The rules

All are optional, and the thresholds are inclusive: `--min-pass-rate 95` passes a
run at exactly 95%. Every number is one defined in [metrics.md](metrics.md).

| Rule | Flag | Passes when |
|---|---|---|
| `min_tests` | `--min-tests` | At least this many tests ran — passed, failed or errored; skipped and cancelled tests did not run. **1 unless set to 0**, so a report that lost every test cannot pass. |
| `max_failures` | `--max-failures` | At most this many tests failed — failed, errored, or passed when expected to fail — by their last attempt. A test that passed on a retry did not fail. |
| `min_pass_rate` | `--min-pass-rate` | The pass rate is at least this percentage. No pass rate — nothing ran — fails it. |
| `max_flaky` | `--max-flaky` | At most this many tests both failed and passed within the run. |
| `max_newly_failing` | `--max-newly-failing` | At most this many tests fail that did not fail in the baseline run. |
| `max_pass_rate_drop` | `--max-pass-rate-drop` | The pass rate fell by at most this many percentage points against the baseline run. |
| `max_new_failure_groups` | `--max-new-failure-groups` | At most this many [failure groups](metrics.md#failure-groups) were seen for the first time in this run. |
| `max_regressions` | `--max-regressions` | At most this many failure groups that someone marked *fixed* failed again. |
| `baseline_branch` | `--baseline-branch` | Not a rule: which branch the comparing rules compare with. See below. |

A project with no gate of its own is judged by the **default gate**: no test
failed, and at least one ran. A gate with no rule at all is refused — it would be
a check that can only ever say yes.

### The baseline

`max_newly_failing` and `max_pass_rate_drop` compare the run with its baseline:
the newest **finished** run that started before it with the same project, team,
component, test type, environment and branch. Runs still in flight, and cancelled
ones, are passed over — half a baseline's results would make every test it had
not reached yet look fine.

`baseline_branch` changes one of those keys: the branch. With
`--baseline-branch main`, a pull request's run is compared with the newest
finished run on `main`, so it is blamed only for what it broke — a test already
failing on `main` is not newly failing. Everything else still has to match, so
publish the pull request's run with the same team, component, type and
environment as `main`'s.

Because the baseline started before the run, re-checking a run later gives the
same answer: a `main` run that lands afterwards does not move it.

## Setting a gate

Changing a gate needs the **`maintain` role on the project**, or an
**administrator token** — the publishing token lives in every repository's CI
settings, and must not be able to lower the bar its own results are judged by,
which is why no token may hold `publish` and `maintain` together
([ADR-0006](adr/0006-access-identity-audit.md) D8). A local server with no tokens
configured needs none. A team lead can own their project's gate without the global
admin token:

```shell
$ test-base token create --name pay-lead --role maintain --project payments-api
$ test-base token create --admin          # or: its hash goes in TEST_BASE_ADMIN_TOKEN_HASHES
$ export TEST_BASE_ADMIN_TOKEN='ths_…'

$ test-base gate set --project payments-api --url https://test-base.internal \
    --min-pass-rate 95 --max-newly-failing 0 --baseline-branch main

  payments-api  its own gate, set 2026-11-19T09:12:44.103582Z
    min_tests          1
    min_pass_rate      95
    max_newly_failing  0
    baseline_branch    main

  test-base gate set --project payments-api --min-pass-rate 95 --max-newly-failing 0 --baseline-branch main
```

`set` replaces the whole gate: a rule you leave out is no longer checked. `show`
prints a project's gate with the command that sets it, so a gate can be copied to
another project; `list` shows every project that has one; `clear` returns a
project to the default gate. A gate can be set before the project's first run.

Over the API:

```shell
curl -X PUT https://test-base.internal/api/v1/gates/payments-api \
  -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" -H 'content-type: application/json' \
  -d '{"min_pass_rate": 95, "max_newly_failing": 0, "baseline_branch": "main"}'
```

A misspelt rule is a `422` naming it, never a rule silently dropped.

## Checking a run

`test-base gate check` names the run the way `publish` did — `--run-key` and
`--project`, or `--run-id` — prints every condition, and exits with the verdict:

```
$ test-base gate check --project payments-api --run-key "$GITHUB_RUN_ID" --url https://test-base.internal

  quality gate FAILED  test-base/payments-api/component
  Failed: 75% passed (needs 80%); 3 tests newly failing vs main (allows 0).

    passed   Run finished           finished
    passed   Tests that ran         12        at least 1
    FAILED   Pass rate              75%       at least 80%
    FAILED   Newly failing vs main  3         at most 0

    Newly failing (3)
      test_retries_a_soft_decline_once  tests/checkout/test_authorization.py
      test_refunds_partially_twice  tests/checkout/test_refunds.py
      test_declines_when_the_issuer_times_out  tests/checkout/test_authorization.py

  12 tests  9 passed  1 failed  2 error  75.0% pass
  run       https://test-base.internal/#/runs/bb068ec5-1ad8-41dd-8ca9-553cfb8f0c9e
  judged by the project's gate
```

| Exit | Means |
|---|---|
| `0` | The gate passed. |
| `1` | The gate failed. |
| `75` | The run is still going — no verdict yet. `--wait 10m` waits for it. |
| `7` | The verdict was reached, but GitHub or GitLab refused the check. Only replaces a `0`: a failed gate still exits 1. |
| `3` / `5` | No such run / a token the server refused. |

Nothing that stops a verdict being reached exits 1 — an unreachable server is 75 —
so a pipeline can tell "the change broke the tests" from "the server was down".
`--json` prints the server's answer for `jq`; progress lines go to stderr.

A sharded run is `pending` until its last shard is in, so a gate job that runs
after the shard jobs normally finds it finished. `--wait 10m` covers a straggler:
it asks again every few seconds, then every 15, until the run finishes or the
wait runs out.

Without the CLI, the verdict is one request:

```shell
curl -s https://test-base.internal/api/v1/runs/$RUN/gate | jq -r .verdict
```

## On the pull request

`--github` and `--gitlab` post the verdict from the CI job, with the token the job
already has. The server never holds a GitHub or GitLab credential and never calls
out, so this works with an air-gapped Test Base.

Both post a **commit status** named `test-base/<project>/<type>` (`--context`
names it otherwise), linking to the run's page — pass `--dashboard-url` with the
address people open, when the job reaches the server by another one. Require that
status in branch protection, or rely on the job itself: it fails when the gate
does, which blocks a merge on its own. `--comment` keeps **one** comment on the
pull request, updated in place on every push:

> ### ❌ Quality gate failed · `test-base/payments-api/component`
>
> | | Condition | Needs | Got |
> |:-:|---|---|---|
> | ✅ | Run finished | finished | finished |
> | ✅ | Tests that ran | at least 1 | 12 |
> | ❌ | Pass rate | at least 80% | 75% |
> | ❌ | Newly failing vs `main` | at most 0 | 3 |
>
> **12** tests · 9 passed · 1 failed · 2 error · 75% pass rate · branch `feature/basket-rework`
>
> Open the run in Test Base · the run it was compared with · judged by the project's gate

Test names and branch names are written by whoever wrote the tests, so they reach
a comment only inside code spans, where neither GitHub nor GitLab renders
Markdown, HTML or @-mentions: a test named `@everyone` notifies nobody.

| | GitHub | GitLab |
|---|---|---|
| Token | `GITHUB_TOKEN` — Actions' own. The job needs `permissions: statuses: write`, and `pull-requests: write` for `--comment`. | `GITLAB_TOKEN` — a project access token with the `api` scope and at least the Developer role, in a masked variable. `CI_JOB_TOKEN` cannot set statuses. |
| Commit | The pull request's head, read from the event — not the merge commit `GITHUB_SHA` names. | `CI_COMMIT_SHA`, filed under the pipeline that ran (`CI_PIPELINE_ID`). |
| Also | The job summary, written whatever happens. | — |
| Forks | A fork's token is read-only: the refusal is reported and the job goes on, its own result standing in for the status. | — |

Outside GitHub Actions and GitLab CI — Jenkins building a GitHub pull request, say
— pass `--repo`, `--sha` and `--pr`; `GITHUB_API_URL` or `CI_API_V4_URL` name a
self-hosted server. Worked pipelines: [GitHub Actions](ci/github-actions.md#gate-the-pull-request)
· [GitLab CI](ci/gitlab.md) · [Jenkins](ci/jenkins.md#gate-the-build).

## Limits

- One gate per project. Unit and end-to-end runs of one project share it; set
  rules both can meet, or publish them as two projects.
- A changed gate re-judges every run under it, old ones included: a run page
  shows today's gate.
- The dashboard shows gates; `test-base gate set` and the API change them.
