<!-- One logo for every theme: a <picture> picks its image by the browser's
     colour scheme, which need not match GitHub's theme. -->
<p align="center">
  <img alt="Test Base" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/logo.svg" width="400">
</p>

<p align="center">
  <strong>One live dashboard for every test run — any team, any framework, any CI.</strong>
</p>

<p align="center">
  <a href="https://github.com/prashanth-sams/test-base/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/prashanth-sams/test-base/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/test-base/"><img alt="PyPI version" src="https://badge.fury.io/py/test-base.svg"></a>
  <a href="https://pypi.org/project/test-base/"><img alt="Python" src="https://img.shields.io/pypi/pyversions/test-base"></a>
  <a href="https://github.com/prashanth-sams/test-base/blob/main/LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
  <a href="https://prashanth-sams.github.io/test-base/"><img alt="Documentation" src="https://img.shields.io/badge/docs-test--base-blue"></a>
</p>

Test Base collects unit, integration and end-to-end results from developers, QA
and CI pipelines, normalizes them into one model, and shows them as they happen.
If it can send an HTTP request, it can publish — `curl` included.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/overview-dark.png">
  <img alt="The overview: the filter bar, KPI tiles and the live test execution timeline, with the activity panel beside them" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/overview-light.png" width="100%">
</picture>

## Quick start

```shell
pip install test-base
test-base demo      # five projects, two weeks of history, one run still going
test-base serve     # → http://127.0.0.1:8000
```

One process and SQLite — nothing else to install. Starting on PostgreSQL instead?
`pip install "test-base[postgres]"`, then `test-base init`: it asks for the server,
checks it answers, creates the tables and remembers the choice for every command.

## Why Test Base

- **Any framework, any CI.** JUnit/xUnit XML and Test Base JSON out of the box; new formats are plugins.
- **Live.** Results stream in over Server-Sent Events, a run lands on the timeline the moment it starts, and an activity panel beside every page shows what is running, what just ran and the last 24 hours.
- **One time window, every page.** 1 hour to 90 days, or any range on a calendar — kept in the URL, so a link shares it.
- **Flakiness you can see.** A retry is a new attempt, never an overwrite; flaky tests are caught within a run and across runs.
- **Every run compared.** Against the previous comparable run: newly failing, newly passing, still failing.
- **Failures, grouped and triaged.** One row per distinct failure across tests and runs, with an owner, an issue link and a verdict that outlives the runs — and *Regressed* when a fixed one comes back.
- **Quality gates on every pull request.** Each project sets the bar — a pass rate, nothing newly failing against `main`, no new kind of failure — and one CI step puts the verdict on the GitHub pull request or GitLab merge request, and fails when the gate does.
- **Stable test identity.** A test keeps its history when it is reordered, moved or run on another machine.
- **Who did what, and who may.** Tokens with names, roles and per-project grants, revocable without a restart; people signed in through your proxy or with a token; and an audit log of every run opened, import, triage, gate change, prune and token — written with the change itself.
- **Safe to retry.** Repost an event, a batch or a whole report — nothing duplicates, no count moves.
- **Secure by default.** Loopback-only bind, hashed tokens, hardened XML parsing, a strict CSP.
- **Runs anywhere.** SQLite by default, PostgreSQL through `test-base init` or one variable, Docker Compose included.
- **No Node, no CDN.** The dashboard ships inside the wheel and works air-gapped.

## A tour

Every screenshot follows the theme you are reading in — the dashboard does too,
until you flip the switch in its rail.

<table>
  <tr>
    <td width="50%"><b>Pick any window</b> — presets from 1 hour to 90 days, or a range on one calendar: quick ranges, first day then last, optional times.</td>
    <td width="50%"><b>Read the trend</b> — pass rate per day against the window's overall rate, and run duration as p50 to p95 with the median.</td>
  </tr>
  <tr>
    <td>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/range-picker-dark.png">
        <img alt="The range picker: quick ranges beside a month calendar with a week selected" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/range-picker-light.png" width="100%">
      </picture>
    </td>
    <td>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/trends-dark.png">
        <img alt="Health, volume, pass rate trend and run duration cards" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/trends-light.png" width="100%">
      </picture>
    </td>
  </tr>
</table>

**Analytics** — failures grouped by the exception that raised them, suite hotspots, owners, where the time goes, and a verdict for every test.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/analytics-dark.png">
  <img alt="Analytics" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/analytics-light.png" width="100%">
</picture>

**Failures** — every distinct way the tests failed, grouped across tests and runs: how often, where, since when, and what the team decided about it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/failures-dark.png">
  <img alt="Failures: failure groups with their triage, counts, and first and last seen" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/failures-light.png" width="100%">
</picture>

**Run detail** — context, outcome, the comparison with the previous run, the suite tree and every test.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/run-detail-dark.png">
  <img alt="Run detail" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/run-detail-light.png" width="100%">
</picture>

**Test detail** — the failure with its stack trace and logs, every attempt, and the test's history across runs.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/test-detail-dark.png">
  <img alt="Test detail" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/test-detail-light.png" width="100%">
</picture>

<table>
  <tr>
    <td width="72%"><b>Runs</b> — every execution, newest first; filters and sort live in the URL.</td>
    <td><b>On a phone</b> — the same dashboard, re-laid out.</td>
  </tr>
  <tr>
    <td>
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/runs-dark.png">
        <img alt="Runs" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/runs-light.png" width="100%">
      </picture>
    </td>
    <td><img alt="The overview on a phone" src="https://raw.githubusercontent.com/prashanth-sams/test-base/main/docs/images/mobile-overview-light.png" width="100%"></td>
  </tr>
</table>

## Publish results

**From a report file** — any JUnit/xUnit XML (pytest, Surefire, Gradle, Jest, Playwright…) or Test Base JSON:

```shell
test-base ingest results.xml --project payments-api --team payments --type component
```

```
  imported run 776525a3-e310-420c-9b5b-eb0e8be86592
  adapter   junit-xml (detected, 90% confident)
  project   payments-api
  5 tests  2 passed  1 failed  1 error  1 skipped  50.0% pass
```

**From CI, to a shared server** — the token is read from the environment, never from the command line, where `ps`, shell history and CI logs would see it:

```shell
export TEST_BASE_TOKEN='ths_…'          # from `test-base token create`
test-base publish results.xml --url https://test-base.internal \
  --project payments-api --team payments --type component --token-env TEST_BASE_TOKEN
```

**Without Python** — the API is the product:

```shell
curl -X POST https://test-base.internal/api/v1/imports \
  -H "Authorization: Bearer $TEST_BASE_TOKEN" \
  -F "file=@target/surefire-reports/TEST-com.example.LedgerTest.xml" \
  -F "project=ledger-worker" -F "type=integration" -F "branch=$GIT_BRANCH"
```

**Live, while the suite runs** — open a run, stream its events, finish it. Every call is safe to retry:

```shell
RUN=$(curl -sX POST "$BASE/api/v1/runs" -H 'content-type: application/json' \
  -d '{"project_key":"storefront-web","test_type":"e2e"}' | jq -r .id)
curl -X POST "$BASE/api/v1/runs/$RUN/events" -H 'content-type: application/json' \
  -H "X-Idempotency-Key: batch-1" -d @events.json
curl -X POST "$BASE/api/v1/runs/$RUN/finish" -H 'content-type: application/json' -d '{}'
```

Worked pipelines: [GitHub Actions](https://github.com/prashanth-sams/test-base/blob/main/docs/ci/github-actions.md) · [GitLab CI](https://github.com/prashanth-sams/test-base/blob/main/docs/ci/gitlab.md) · [Jenkins](https://github.com/prashanth-sams/test-base/blob/main/docs/ci/jenkins.md). Every endpoint: [REST API](https://github.com/prashanth-sams/test-base/blob/main/docs/api.md).

## Gate pull requests

Give a project a quality gate once — with an administrator token, or one with the
`maintain` role on the project, so the publishing token in CI cannot lower its own
bar:

```shell
test-base gate set --project payments-api --url https://test-base.internal \
  --min-pass-rate 95 --max-newly-failing 0 --baseline-branch main
```

Then, after the tests have published, one step asks for the run's verdict, posts
it to the pull request as a commit status branch protection can require, and
exits with it — `0` passed, `1` failed, `75` still running:

```shell
test-base gate check --project payments-api --run-key "$GITHUB_RUN_ID" \
  --url https://test-base.internal --wait 10m --github --comment
```

`--gitlab` does the same on a merge request. The verdict is worked out by the
server from the stored results — every shard, each test's last attempt, compared
with `main` so a pull request is not blamed for what `main` already broke — and
the run's page shows the same verdict with every condition behind it. The check
is posted from CI with CI's own token: the server holds no GitHub or GitLab
credential and makes no outbound call. Without a gate of its own, a project is
judged by the default: no test failed, and at least one ran. Every rule:
[quality gates](https://github.com/prashanth-sams/test-base/blob/main/docs/quality-gates.md).

## Run it for a team

| | |
|---|---|
| **Database** | SQLite by default — the faster choice for one Test Base. For PostgreSQL, `pip install "test-base[postgres]"` and run `test-base init`, or set `TEST_BASE_DATABASE_URL=postgresql://…`; confirm with `test-base db check`. Settings shows which one is in use. See [choosing a database](https://github.com/prashanth-sams/test-base/blob/main/docs/deployment.md#choosing-a-database). |
| **Docker** | `docker compose up -d` — add `-f docker-compose.postgres.yml` for PostgreSQL. See [deployment](https://github.com/prashanth-sams/test-base/blob/main/docs/deployment.md). |
| **Tokens** | `test-base token create --name ci-payments --project 'payments-*'` keeps a token in the database: limited to its projects, revocable at once with `test-base token revoke`. `test-base init` (or `token create` without `--name`) puts a hash in the environment instead. The dashboard's Help page has the steps for macOS, Linux and Windows. |
| **People** | Behind oauth2-proxy, Authelia, Cloudflare Access or Tailscale, set `TEST_BASE_IDENTITY_HEADER` and `TEST_BASE_TRUSTED_PROXIES` and grant roles with `test-base access grant`; without one, people sign in to the dashboard with a token. See [people in the dashboard](https://github.com/prashanth-sams/test-base/blob/main/docs/security.md#people-in-the-dashboard). |
| **Audit** | `test-base audit list --since 7d`, the Audit log card in Settings, or `GET /api/v1/audit`. Kept until you run `test-base audit prune`. |
| **Retention** | `test-base prune --older-than 90d --dry-run` — SQLite or PostgreSQL — or the Settings page of a local server without tokens, which previews exactly what would go before anything does. |
| **Scale** | Where the ceilings are, measured: [scaling](https://github.com/prashanth-sams/test-base/blob/main/docs/scaling.md). |

## How the numbers are calculated

- **Pass rate** = (passed + xfailed) ÷ executed. Skipped and cancelled tests are not executed; each test counts once, by its last attempt.
- **Failure rate** = (failed + error + xpassed) ÷ executed.
- **Duration** = wall clock — with parallel workers, the sum of test durations is not a duration anyone means.
- **Flaky** = failed and passed within one run, or disagreed with its own recent history.

Counts are always folded from the stored attempts, never taken from a publisher's own totals. Every formula is in [docs/metrics.md](https://github.com/prashanth-sams/test-base/blob/main/docs/metrics.md).

## Supported formats

| Adapter | Format |
|---|---|
| `junit-xml` | JUnit / xUnit XML — pytest, Surefire, Gradle, Jest, Playwright and the rest of the family, retries included. |
| `testbase-json` | Test Base canonical JSON — a report, or a raw event stream. |

Input that matches no adapter is refused with a list of what is installed — never guessed at. New formats are entry-point plugins; see the [adapter guide](https://github.com/prashanth-sams/test-base/blob/main/docs/adapters.md).

## Security

- Binds `127.0.0.1`. Any other interface requires authentication, or an explicit `--insecure-no-auth` that warns on every start.
- API tokens are stored as PBKDF2 hashes; the plaintext is shown once. A stored token is checked against its row on every request, so revoking one takes effect on the next.
- Writes are authorized per project: a token, session or person writes only where it holds the role, and every refusal is audited.
- XML is parsed with DTDs and external entities refused, and uploads are size-capped while they are read.
- Artifacts are content-addressed, and every value reaches the page as text under a `default-src 'none'` CSP.
- Secret redaction runs over everything stored.

Threat model and hardening: [SECURITY.md](https://github.com/prashanth-sams/test-base/blob/main/SECURITY.md) · [docs/security.md](https://github.com/prashanth-sams/test-base/blob/main/docs/security.md).

## Documentation

| | |
|---|---|
| [Documentation site](https://prashanth-sams.github.io/test-base/) | Guides, the dashboard tour and the CLI reference |
| [Architecture](https://github.com/prashanth-sams/test-base/blob/main/docs/architecture.md) | How it fits together, and why |
| [REST API](https://github.com/prashanth-sams/test-base/blob/main/docs/api.md) | Every endpoint, with `curl` |
| [Canonical schemas](https://github.com/prashanth-sams/test-base/blob/main/docs/schemas/README.md) | The versioned wire contract |
| [Event contract](https://github.com/prashanth-sams/test-base/blob/main/docs/events.md) | The CloudEvents envelope and every event type |
| [Metrics](https://github.com/prashanth-sams/test-base/blob/main/docs/metrics.md) | Every formula, exactly |
| [Quality gates](https://github.com/prashanth-sams/test-base/blob/main/docs/quality-gates.md) | Every rule, and the checks on GitHub and GitLab |
| [Adapter guide](https://github.com/prashanth-sams/test-base/blob/main/docs/adapters.md) | Writing and publishing a format plugin |
| [Deployment](https://github.com/prashanth-sams/test-base/blob/main/docs/deployment.md) | Docker, PostgreSQL, reverse proxies, backups |
| [Scaling](https://github.com/prashanth-sams/test-base/blob/main/docs/scaling.md) | Where the ceilings are, and what lifts them |
| [Security](https://github.com/prashanth-sams/test-base/blob/main/docs/security.md) | Threat model and hardening |
| Decisions | [Architecture](https://github.com/prashanth-sams/test-base/blob/main/docs/adr/0001-architecture.md) · [Retention](https://github.com/prashanth-sams/test-base/blob/main/docs/adr/0002-data-retention.md) · [No offline export](https://github.com/prashanth-sams/test-base/blob/main/docs/adr/0003-drop-the-offline-export.md) · [PostgreSQL](https://github.com/prashanth-sams/test-base/blob/main/docs/adr/0004-postgresql.md) · [Quality gates](https://github.com/prashanth-sams/test-base/blob/main/docs/adr/0005-quality-gates.md) · [Access, identity and audit](https://github.com/prashanth-sams/test-base/blob/main/docs/adr/0006-access-identity-audit.md) |
| [Contributing](https://github.com/prashanth-sams/test-base/blob/main/CONTRIBUTING.md) | Setup, layering rules, releases |

## Not in scope yet

Test authoring, test execution, AI failure analysis, SSO/SAML in the server (a
reverse proxy signs people in instead), per-project read scoping, multi-tenancy,
Kubernetes manifests and server-side notifications — deliberately, with the
extension points left in place. (Pull request checks are posted from CI by
`test-base gate check`; the server itself still sends nothing.)

## Licence

[Apache-2.0](https://github.com/prashanth-sams/test-base/blob/main/LICENSE).
