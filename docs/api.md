# REST API

Everything Test Base does is reachable over plain HTTP. There is no required
client library — the Python SDK in `test_base.sdk` and the `test-base publish`
command are conveniences built on top of the same endpoints, and `curl` is a
first-class publisher. If your CI system can make an HTTP request, it can
publish results.

Every example below was run against a live server started with:

```shell
$ export TEST_BASE_DATA_DIR=/tmp/tb-docs
$ test-base demo
$ test-base serve --port 8123
```

and the responses are the real ones, only trimmed where a long list adds
nothing (an elision is always marked `…`).

## Conventions

| | |
|---|---|
| Base path | `/api/v1`. `/healthz` sits outside it on purpose — see below. |
| Request bodies | JSON, except `POST /imports` and `POST /runs/{id}/artifacts`, which are `multipart/form-data` so a file can stream instead of being base64'd into a string. |
| Unknown fields | Rejected with 422. Every request model is `extra="forbid"`, so a typo in a field name is an error rather than a silently ignored value. |
| Timestamps | RFC 3339 with an offset, on the way in and on the way out. A naive datetime is a 422; Test Base does not guess your timezone. |
| Ids | UUIDs. Run ids may be chosen by the publisher; test and suite ids are *derived* (see [Adapters](adapters.md#identity)) and must not be invented. |
| Versioning | Every response carries `schema_version` (currently `1`). A breaking change to the wire shape bumps it. |
| OpenAPI | `/api/openapi.json`, with Swagger UI at `/api/docs` and ReDoc at `/api/redoc`. |
| CORS | Off unless `TEST_BASE_CORS_ALLOW_ORIGINS` is set. Browser code on another origin cannot reach this API by default. |
| Request ids | Every response carries `X-Request-ID`: the one a proxy sent, when it looks like one (up to 64 of `A–Z a–z 0–9 . _ : -`), otherwise a new one. The [audit log](#get-apiv1audit) records it, so an entry can be matched with the proxy's log line. |

## Authentication

Authentication is off by default, because the default bind is `127.0.0.1` and
nothing else can reach it. It switches itself on the moment tokens are
configured, and binding to a non-loopback interface without it is refused
outright — see [Security](security.md#binding).

Create a token on any machine that has Test Base installed:

```shell
$ test-base token create --label ci

  Token (shown once — copy it now)
  ths_930NYCSZN-jva--X3gJWFk2Sst-esPPNs7O8rsmQ-P4

  Configure the server with the hash, not the token:
  export TEST_BASE_API_TOKEN_HASHES="pbkdf2_sha256$120000$a98cad7071abf1fd43739cf0827bbb8a$74872c1d8e0b249632f78199d9a9d23900e03ae7bbe16775585101177d96d214"

  Publishers use the token itself:
  export TEST_BASE_TOKEN="ths_930NYCSZN-jva--X3gJWFk2Sst-esPPNs7O8rsmQ-P4"   # label: ci
```

That token lives in the environment: revoking it means removing the hash and
restarting. Give it a name instead and it is kept in the database — it can be
limited to some projects and roles, can expire, shows when it was last used, and
is refused from the next request once revoked ([ADR-0006](adr/0006-access-identity-audit.md) D2):

```shell
$ test-base token create --name ci-payments --project 'payments-*' --expires 90d
$ test-base token revoke ci-payments
```

Run that where the server runs — it writes to the server's database, like
`prune` — or issue one over HTTP with [`POST /tokens`](#post-apiv1tokens). A
stored token reads `ths_<12 hex>_<43 alphanumerics>`.

Two header forms are accepted, and they are the same token checked the same way:

```shell
-H "Authorization: Bearer $TEST_BASE_TOKEN"
-H "X-API-Key: $TEST_BASE_TOKEN"
```

### Roles

What a caller may do is a set of roles, each on a project pattern — a key, a
prefix ending in `*` such as `payments-*`, or `*` for every project
([ADR-0006](adr/0006-access-identity-audit.md) D7):

| Role | Allows |
|---|---|
| `read` | Reading results — every `GET` except the token store, grants and the audit log, which need `admin`. Only meaningful when `TEST_BASE_REQUIRE_AUTH_FOR_READS=true`: reads are open otherwise. |
| `publish` | Imports, opening and finishing runs, events and artifacts — for its projects. |
| `triage` | `PATCH /failures/{fingerprint}` — for its projects. |
| `maintain` | Triage, plus `PUT` and `DELETE /gates/{project_key}` — for its projects. |
| **`admin`** | Everything, on every project: `/retention/*` — the only endpoints that delete runs — the token store, grants and the audit log. |

`publish`, `triage` and `maintain` include `read`; `maintain` includes `triage`.
A token never holds both `publish` and `maintain`: the credential that posts a
project's results must not be able to lower the bar they are judged by
([ADR-0005](adr/0005-quality-gates.md) D2). Issuing one is a 422.

Tokens from the environment keep the powers they always had: a write token
(`TEST_BASE_API_TOKEN_HASHES`) holds `publish` and `triage` on every project, an
admin token (`TEST_BASE_ADMIN_TOKEN_HASHES`) holds `admin`. Admin is a separate
list, not a flag on a write token, because the write token is the one that lives
in every repository's CI settings and gets copied between projects. A credential
that can post a test result must not also be able to delete a year of them
([ADR-0002](adr/0002-data-retention.md) D8).

```shell
$ test-base token create --admin                     # for the environment
$ test-base token create --name ops --admin          # in the token store
$ test-base token create --name pay-lead --role maintain --project payments-api
```

`PATCH /failures/{fingerprint}` — triage — annotates a failure and never changes
a result, so an operator whose dashboard readers are the people doing the triage
may set `TEST_BASE_OPEN_TRIAGE=true`, which hands `triage` on every project to
everyone who can read, and nothing else.

An unauthenticated **loopback** instance is admin without a token — anyone who can
reach that port can already run `test-base prune` on the host. A public bind with
`--insecure-no-auth` is not: writes are open there, deletes and gates are not.

People can be callers too: a person a trusted reverse proxy signs in, or a
browser signed in with a token ([`POST /session`](#post-apiv1session-and-delete-apiv1session)).
A write carried only by a session cookie or a proxy's header must come from this
site — `Sec-Fetch-Site: same-origin`, or a matching `Origin` — or it is refused
with a 403; see [Security](security.md#people-in-the-dashboard).

`X-API-Key` exists because a surprising number of CI systems make it awkward to
set an `Authorization` header on a generic HTTP step. Prefer `Bearer` when you
have the choice.

**Writes are guarded; reads are not.** With authentication on, `POST` endpoints
require a token and `GET` endpoints do not, because the common arrangement is
"anyone on the team may look, only CI may write". Verified against a server with
one token hash configured:

```shell
$ curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8125/api/v1/runs
200
$ curl -s -X POST http://127.0.0.1:8125/api/v1/imports -F file=@results.xml -F project=p
{"error":"unauthorized","message":"a valid bearer token is required; send it as `Authorization: Bearer <token>` or `X-API-Key: <token>`"}
```

Set `TEST_BASE_REQUIRE_AUTH_FOR_READS=true` to close the reads too. A 401 always
carries `WWW-Authenticate: Bearer`, and the message is identical for a missing,
malformed and wrong token — telling a caller which of those it was is free
information for an attacker.

## Errors

Every failure — validation, auth, adapter, storage — comes back in one shape, so
a client needs exactly one error parser:

```json
{
  "error": "unknown_format",
  "message": "no installed adapter recognised this input (…)",
  "detail": {"installed_adapters": [ … ]}
}
```

`detail` is **omitted when it is empty**, so treat it as optional:

```shell
$ curl -s http://127.0.0.1:8123/api/v1/runs/00000000-0000-0000-0000-000000000000
{"error":"not_found","message":"run 00000000-0000-0000-0000-000000000000 does not exist"}
```

`error` is a stable machine-readable code. Branch on it, not on the message.

| `error` | HTTP | CLI exit | Means |
|---|---|---|---|
| `validation_error` | 422 | 2 | The body was well-formed JSON but did not match the schema, or said something impossible. |
| `adapter_error` | 422 | 2 | An adapter recognised the input and then could not parse it. Also what a refused DTD produces. |
| `unknown_format` | 415 | 2 | No installed adapter recognised the input. `detail.installed_adapters` lists what would have worked. |
| `not_found` | 404 | 3 | No such run, test or artifact. |
| `conflict` | 409 | 4 | A write contradicted a write that already landed. |
| `unauthorized` | 401 | 5 | Missing, malformed or wrong token. |
| `forbidden` | 403 | 5 | The caller lacks the role. `detail.needed` names it and `detail.project` the project, when there is one. An anonymous caller gets a 403 rather than a 401 where no token could have helped it by default — the admin endpoints and changing a gate. A cross-site write that only a session cookie or a proxy header would have authorized has `needed: same-origin`. |
| `payload_too_large` | 413 | 6 | The upload exceeded `TEST_BASE_MAX_REPORT_BYTES` or `TEST_BASE_MAX_ARTIFACT_BYTES`. |
| `storage_busy` | 503 | 75 | Other writers held the database for longer than this request would wait — on SQLite, under a burst of publishers. Nothing was written: send the same request again after the `Retry-After` seconds. The SDK does this by itself. 75 is `EX_TEMPFAIL`. |
| `configuration_error` | 500 | 78 | The server was asked to start in a state that is not coherent or not safe. 78 is `EX_CONFIG`, so a supervisor can tell it apart from a crash. |

The exit-code column is what `test-base ingest` returns for the same condition —
the taxonomy is mapped to HTTP in one place and to an exit code in one place, so
the two never drift.

FastAPI's own validation failures are rewritten into the same shape rather than
its default `{"detail": [...]}`:

```shell
$ curl -s -X POST http://127.0.0.1:8123/api/v1/runs \
    -H 'content-type: application/json' -d '{"project_key":"p","nonsense":1}'
{"error":"validation_error","message":"the request body did not match the expected schema","detail":{"errors":[{"type":"extra_forbidden","loc":["body","nonsense"],"msg":"Extra inputs are not permitted","input":1}]}}
```

## Idempotency

CI steps get retried, networks time out after the server already committed, and
a publisher that cannot retry safely is a publisher that loses data. Three
mechanisms, in increasing order of coverage:

1. **`(source, id)` on every event is unique.** Repost an event and it is
   ignored. This is enforced by the store, not by an endpoint, so it holds for
   file imports and live publishing alike.
2. **`run_id` on `POST /runs` and `POST /imports`.** Supplying one makes the
   call idempotent at the run level: a retried step announces the same run
   instead of creating a second.
3. **`X-Idempotency-Key` on `POST /imports` and `POST /runs/{id}/events`.**
   Covers a whole batch. The first call's result is remembered; a repost returns
   `applied: 0` and changes nothing.

Reposting a batch of events under the same key, verified:

```shell
$ curl -s -X POST "$BASE/api/v1/runs/$RUN/events" \
    -H 'content-type: application/json' -H 'X-Idempotency-Key: batch-1' -d @events.json
{"run_id":"4ae82e39-…","applied":3,"ignored":0,"created_run":false,"counts":{…},"status":"running"}

$ # exactly the same request again
{"run_id":"4ae82e39-…","applied":0,"ignored":3,"created_run":false,"counts":{…},"status":"running"}
```

Note the counts are identical across the two calls. That is the property worth
testing in your own pipeline.

Three traps, all of them real:

- **An idempotency key is global, not scoped to a run.** It is stored by the key
  string alone. Reusing `batch-1` for a *different* batch returns the first
  batch's answer and applies nothing. Derive keys from something unique —
  `"$CI_JOB_ID-$SHARD-$ATTEMPT"` — and never from a constant.
- **Events without an `id` are not self-deduplicating.** `id` defaults to a
  fresh UUIDv4 when you omit it, so two posts of the same JSON body are two
  different events. Either send your own stable `id` per event, or send
  `X-Idempotency-Key`. The batch above relies on the header.
- **On a replayed import the returned `run_id` is not the stored run.**
  `POST /imports` with a repeated `X-Idempotency-Key` correctly applies nothing,
  but the `ImportResult` it returns carries the run id this attempt *would*
  have created and `created: true`, not the id of the run that actually exists.
  Verified:

  ```shell
  $ curl -sX POST … -H 'X-Idempotency-Key: demo-key-1' -F file=@simple.xml -F project=idem-test
  run_id 67332d8c-…  created True   events_applied 10  events_ignored 0
  $ # same file, same key
  run_id d1ad6c00-…  created True   events_applied 0   events_ignored 10
  $ curl -s "$BASE/api/v1/runs?project=idem-test"
  total runs: 1   → 67332d8c-…
  ```

  The store is right and the response is misleading. Until that is fixed, pass
  an explicit `run_id` on an import you intend to retry, and trust
  `events_applied == 0` rather than `run_id` as the "this was a replay" signal.

## Pagination

Only `GET /api/v1/runs` pages. `limit` (1–500, default 50) and `offset` (≥ 0),
with `total` in the body so a client can tell whether there is more:

```shell
$ curl -s "$BASE/api/v1/runs?limit=1&offset=2" | jq '{total, limit, offset, returned: (.runs|length)}'
{"total": 37, "limit": 1, "offset": 2, "returned": 1}
```

Everything else is bounded by its own parameter instead: `GET /tests/{id}` takes
`history` (1–200, default 30), `GET /overview` takes a window of at most 366
days (`window_days`, `window_hours`, or a `since`/`until` range — default 30
days), and `GET /runs/{id}` returns the whole run — every suite, test and
attempt — with no way to page it. That last one is a deliberate altitude
decision, not an oversight; see [Scaling](scaling.md) for where it stops being
free.

## Filters

`GET /runs` and `GET /overview` share one filter dependency, so a dashboard can
carry a user's selection from one view to the other without translating it.
Every list parameter accepts both repetition and a comma-separated list —
`?team=a&team=b` and `?team=a,b` are the same query.

| Parameter | Type | Matches |
|---|---|---|
| `project` | list | Run's project key. |
| `team` | list | Owning team. |
| `component` | list | Component or service under test. |
| `type` | list | Test type: `unit`, `component`, `integration`, `contract`, `functional`, `e2e`, `api`, `ui`, `performance`, `security`, `accessibility`, `smoke`, `regression`, `acceptance`, `other`. |
| `environment` | list | Environment the tests ran against. |
| `branch` | list | Source branch. |
| `status` | list | Run status: `queued`, `running`, `passed`, `failed`, `error`, `cancelled`, `unknown`. Anything else is a 422. |
| `tag` | list | Run tag. |
| `search` | string, ≤ 200 chars | Substring of run name, project key, branch, commit SHA, commit message or pipeline id. Case-sensitive `LIKE`, with `%` and `_` escaped. |
| `live` | bool | `true` restricts to runs that are queued or running. |
| `since` / `until` | ISO 8601 timestamp **with an offset** | Runs that started at or after / at or before that instant (a run that never started is placed at when it was created). A timestamp without an offset — `2026-11-10T08:00:00` — is a 422 rather than being guessed at as UTC; send `Z` or `+05:30`. This is how the overview's live timeline asks for the runs in its span. `/overview` takes the same two names for its window — see below. |
| `limit` / `offset` | int | Paging, `/runs` only. |

Real results against the demo data set:

```
team=payments                      total=14
status=failed                      total=10
type=e2e,unit                      total=16
branch=main&environment=staging    total=12
live=true                          total=1
search=basket                      total=7
```

Time is filtered with `since` and `until` on `/runs`, and with the overview's
own window on `/overview`.

Use `GET /api/v1/facets` to populate filter dropdowns with values that actually
exist in this workspace.

---

# Endpoints

## `GET /healthz`

Liveness and readiness, deliberately **outside** `/api/v1`: it is
infrastructure, not part of the versioned contract, and a container healthcheck
should not need editing when the API version moves. It touches the database — a
Test Base that cannot read its own store is not healthy however well it serves
HTTP.

```shell
$ curl -s http://127.0.0.1:8123/healthz
{"status":"ok","version":"0.1.1","schema_version":1,"database":"ok","workspace_id":"b037a4b3-53f8-5326-a5d5-f5fad3c31052","live_subscribers":0,"time":"2026-09-08T21:09:39.655537Z"}
```

`status` is `ok` or `degraded`; it is `degraded` (with `database: "error"`) when
the store cannot be read, and the endpoint still returns 200 with a body rather
than raising, because a healthcheck that throws tells you nothing. It is cheap:
measured at ~2 700 requests/second on a laptop at eight concurrent clients.

## `POST /api/v1/imports`

Upload a finished report file. This is the endpoint every CI system can use
without a client library.

`multipart/form-data`. `file` and `project` are required; everything else is
optional metadata that ends up on the run.

| Field | Notes |
|---|---|
| `file` | The report. Detected by content, not by extension. Repeat it to import several files into one run, all or nothing. |
| `project` | Project key, e.g. `payments-api`. |
| `team`, `component`, `name` | Free text. |
| `type` | One of the test types above. Default `other`. |
| `trigger` | `manual`, `push`, `pull_request`, `schedule`, `api`, `retry`, `local`, `unknown`. Default `unknown`. |
| `environment`, `branch`, `commit` | Run context. |
| `framework`, `language` | Run context, when the file does not say. |
| `pipeline_id`, `pipeline_url`, `ci_provider` | Links back to the build. |
| `tags` | Comma-separated. |
| `run_id` | Reuse an existing run id instead of creating one. |
| `run_key` | Name the CI run instead — `$GITHUB_RUN_ID`, say. Every upload with the same key and project lands in the same run. Not with `run_id`. |
| `shard` | This upload's slice of a sharded run, as `INDEX/TOTAL`, e.g. `2/4`. The run stays running until every shard is in. |
| `format` | Force an adapter by name; skips detection entirely. |
| `X-Idempotency-Key` (header) | Makes a retried upload a no-op. |

```shell
$ curl -s -X POST http://127.0.0.1:8123/api/v1/imports \
    -F "file=@tests/fixtures/junit/simple.xml" \
    -F "project=checkout-service" \
    -F "team=payments" \
    -F "type=unit" \
    -F "environment=ci" \
    -F "branch=main"
```

```json
{
  "schema_version": 1,
  "run_id": "502f828b-245a-4d89-9a16-2c4898958f5f",
  "project_key": "checkout-service",
  "adapter": "junit-xml",
  "format": "junit-xml",
  "detection_confidence": 0.9,
  "created": true,
  "counts": {
    "total": 5, "passed": 2, "failed": 1, "error": 1, "skipped": 1,
    "xfailed": 0, "xpassed": 0, "cancelled": 0, "unknown": 0,
    "running": 0, "queued": 0, "flaky": 0, "retried": 0,
    "completed": 5, "executed": 4, "pass_rate": 50.0, "failure_rate": 50.0
  },
  "suites_imported": 1,
  "tests_imported": 5,
  "attempts_imported": 5,
  "events_applied": 10,
  "events_ignored": 0,
  "warnings": [
    {
      "code": "naive_timestamp",
      "message": "timestamps in this report carry no UTC offset; they are read as UTC",
      "severity": "info",
      "location": "testsuite[com.example.checkout.CartTotalsTest]",
      "detail": {}
    },
    {
      "code": "suite_output_lifted",
      "message": "suite-level <system-out> has nowhere to live on a suite event, so it is attached to the run's metadata",
      "severity": "info",
      "location": "com.example.checkout.CartTotalsTest",
      "detail": {}
    }
  ],
  "duration_ms": 21
}
```

Status is **201**. `detection_confidence` is what the winning adapter scored;
`1.0` means you passed `format=` and nothing was guessed. `warnings` is the
part worth logging in CI — it is where "your report said 5 tests and I found 4"
shows up.

`counts.executed` excludes skipped and cancelled tests, which is why five tests
with one skip give a 50% pass rate rather than 40%. The formulas are in
[docs/metrics.md](metrics.md).

Failure modes: 413 when a file exceeds `TEST_BASE_MAX_REPORT_BYTES` or there are
more than `TEST_BASE_MAX_IMPORT_FILES` files (1000), 415 when nothing recognises
a file, 422 when an adapter recognised a file and then could not parse it. With
several files, the error names the file.

### Several files, one run

Repeat `file` to send several reports in one request. Gradle and Surefire write
one file per test class, so this is the ordinary case rather than a corner:

```shell
$ curl -s -X POST "$BASE/api/v1/imports" \
    -F "file=@build/test-results/test/TEST-CartTest.xml" \
    -F "file=@build/test-results/test/TEST-PaymentTest.xml" \
    -F "project=checkout-service"
```

Every file lands in the run, or none does: they are all parsed before anything
is written, so one unreadable file fails the whole request and retrying it is
safe. The top-level numbers in the response add the files up; `files` has one
entry per file, in upload order:

```json
"files": [
  {"filename": "TEST-CartTest.xml", "adapter": "junit-xml", "detection_confidence": 0.9,
   "tests_imported": 3, "events_applied": 8, "events_ignored": 0},
  {"filename": "TEST-PaymentTest.xml", "adapter": "junit-xml", "detection_confidence": 0.9,
   "tests_imported": 3, "events_applied": 8, "events_ignored": 0}
]
```

Files can also arrive in separate requests with the same `run_id` or `run_key`,
and they merge the same way:

- **Each upload is its own source.** An event's source names the upload's
  content digest, so two different files can never be mistaken for each other's
  duplicates — while the *same* file uploaded again still changes nothing
  (`events_applied: 0`).
- **Sequence numbers continue.** A second file's events are numbered after the
  run's last event, so the run's log only ever climbs.
- **A rerun is a retry, not an overwrite.** When a later upload reports a test
  that an earlier upload recorded with a *different* result — a shard that was
  re-run, a second report from rerunning the failures — it becomes the test's
  next attempt. The first verdict stays, so a test that failed and then passed
  is green *and* flaky. The same result reported again lands on the same
  attempt, which is what keeps a regenerated copy of a report from inventing
  retries. A later attempt is later by *arrival*: JUnit files carry no
  per-test timestamps to order them by.
- **The run spans all of it.** It started when its earliest file says it
  started and finished when its latest file says it finished.

A matrix of *configurations* — the same tests on three Python versions — is
three runs, not one: the same test reported three times would read as three
attempts. Give each configuration its own `run_key`.

### Shards

A CI matrix that splits one suite across parallel jobs is one run in several
uploads. Give every job the same `run_key` — whatever names the CI run — and
its own `shard`:

```shell
$ curl -s -X POST "$BASE/api/v1/imports" -F "file=@results.xml" \
    -F "project=checkout-service" -F "run_key=$GITHUB_RUN_ID" -F "shard=2/4"
```

- `run_key` becomes the run id, scoped to the workspace and the project, so
  every shard arrives at the same run without a job in front of them to
  generate a UUID and hand it out. Send `run_id` or `run_key`, not both.
- `shard=INDEX/TOTAL` tells the run how many shards to expect. It stays
  `running` until every one of them has finished, however their uploads
  interleave, and the run's `shards` says how far it has got:

```json
"shards": {"total": 4, "finished": [1, 2, 4], "waiting": [3]}
```

A shard that never reports — its job was cancelled — keeps the run open, which
is the truth. Close it anyway with `POST /api/v1/runs/{run_id}/finish` and no
`shard`.

## `GET /api/v1/adapters`

What this server can parse. The same list appears inside a 415, but a publisher
can check it up front.

```shell
$ curl -s http://127.0.0.1:8123/api/v1/adapters
```

```json
{
  "adapters": [
    {
      "name": "junit-xml",
      "display_name": "JUnit XML",
      "description": "JUnit/xUnit XML from pytest, Surefire, Gradle, Jest, Playwright and friends.",
      "priority": 50,
      "extensions": [".xml", ".junit", ".junit.xml"],
      "content_types": ["application/xml", "text/xml", "application/x-junit+xml"]
    },
    {
      "name": "testbase-json",
      "display_name": "Test Base JSON",
      "description": "Test Base's own report and raw event JSON (kind: test-base-report/-events).",
      "priority": 100,
      "extensions": [".json"],
      "content_types": ["application/json", "text/json", "application/vnd.test-base+json"]
    }
  ]
}
```

Install a third-party adapter and it appears here with no configuration — see
the [adapter guide](adapters.md).

## `POST /api/v1/runs`

Open a run so results can stream into it while the suite is still running.

```shell
$ curl -sX POST http://127.0.0.1:8123/api/v1/runs \
    -H 'content-type: application/json' \
    -d '{"project_key":"storefront-web","test_type":"e2e","name":"live demo",
         "team":"growth","context":{"branch":"main","environment":"staging"}}'
```

```json
{
  "schema_version": 1,
  "id": "4ae82e39-684e-4b0c-ac2a-74985be381cd",
  "workspace_id": "b037a4b3-53f8-5326-a5d5-f5fad3c31052",
  "project_key": "storefront-web",
  "name": "live demo",
  "team": "growth",
  "component": null,
  "test_type": "e2e",
  "trigger": "unknown",
  "status": "running",
  "context": {"environment": "staging", "branch": "main", "framework": null, "…": null},
  "started_at": "2026-09-08T21:13:57.816990Z",
  "finished_at": null,
  "duration_ms": null,
  "counts": {"total": 0, "…": 0}
}
```

Status **201**. Body fields: `project_key` (required), `run_id`, `name`, `team`,
`component`, `test_type`, `trigger`, `context`, `tags`, `metadata`,
`expected_tests`, `started`, `run_key`, `shard`. Set `started: false` to open the
run as `queued` rather than `running`.

Send your own `run_id` whenever you can generate a UUID: it is what makes this
call idempotent, and it is what lets every shard of a matrix build agree on
which run they are writing into without a coordination step. Reposting a known
`run_id` returns the existing run unchanged.

Or send a `run_key` — `$GITHUB_RUN_ID`, say — and let the server derive the id.
For a live sharded run, every shard posts the same `run_key` with its own
`shard` (`{"index": 2, "total": 4}`): the first opens the run, the rest get it
back, and each closes its own shard with `POST /runs/{run_id}/finish`.

You cannot post `counts`. They are derived from the stored attempts, and
accepting a publisher's totals would create two sources of truth for the number
on the front page.

## `POST /api/v1/runs/{run_id}/events`

Append results to an open run. The body is `{"events": [ … ]}` with 1–5000
CloudEvents-shaped envelopes (`TEST_BASE_MAX_EVENTS_PER_BATCH`, default 5000).

A minimal event needs `type`, `workspace_id`, `run_id`, `sequence` and `data`.
`id` defaults to a fresh UUID, `source` to
`https://test-base.dev/source/unknown`, `time` to now. The full envelope and
every payload type are documented in [docs/events.md](events.md).

**Sequence numbers.** Send `"sequence": 0` on every event and the server
allocates a contiguous block from the run's current high-water mark, inside the
same transaction, so two publishers posting at the same moment get disjoint
blocks instead of both starting at 1. Send your own monotonic numbers if you
want gap detection — which you probably do for a long suite, and which you
cannot have if you let the server allocate.

```shell
$ cat events.json
{"events": [
  {"type": "suite.started", "workspace_id": "$WS", "run_id": "$RUN", "sequence": 0,
   "data": {"suite_id": "$SUITE", "name": "checkout", "path": "specs/checkout"}},
  {"type": "test.finished", "workspace_id": "$WS", "run_id": "$RUN", "sequence": 0,
   "data": {"suite_id": "$SUITE", "suite_path": "specs/checkout",
            "name": "declines an expired card", "class_name": "CheckoutPayment",
            "status": "failed", "duration_ms": 812,
            "failure": {"type": "AssertionError", "message": "expected 402, got 500"}}},
  {"type": "test.finished", "workspace_id": "$WS", "run_id": "$RUN", "sequence": 0,
   "data": {"suite_id": "$SUITE", "suite_path": "specs/checkout",
            "name": "declines an expired card", "class_name": "CheckoutPayment",
            "attempt_number": 2, "status": "passed", "duration_ms": 774}}
]}

$ curl -sX POST "$BASE/api/v1/runs/$RUN/events" \
    -H 'content-type: application/json' -H 'X-Idempotency-Key: batch-1' -d @events.json
```

```json
{
  "run_id": "4ae82e39-684e-4b0c-ac2a-74985be381cd",
  "applied": 3,
  "ignored": 0,
  "created_run": false,
  "counts": {
    "total": 1, "passed": 1, "failed": 0, "error": 0, "skipped": 0,
    "flaky": 1, "retried": 1, "completed": 1, "executed": 1,
    "pass_rate": 100.0, "failure_rate": 0.0
  },
  "status": "running"
}
```

Two `test.finished` events for the same test produced **one** test with two
attempts, `flaky: 1`, and a 100% pass rate — the last attempt is the outcome and
the disagreement between attempts is the flake. A retry is a new attempt, never
a correction of the earlier one; that is the whole reason flakiness is
observable at all.

`workspace_id` must be this server's workspace (get it from `/healthz`), and
every event's `run_id` must match the URL. Both are 422 otherwise. A 404 means
the run does not exist — unless the batch itself opens it with a `run.queued`
event, which is the one legitimate race.

`suite_id` is not free-form: derive it as
`uuid5(TEST_BASE_NAMESPACE, "suite\x1f<project>\x1f<suite_path>")`. Omit
`test_id` and the server derives it for you from the identity components, which
is usually what you want.

## `POST /api/v1/runs/{run_id}/finish`

Close a run.

```shell
$ curl -sX POST "$BASE/api/v1/runs/$RUN/finish" -H 'content-type: application/json' -d '{}'
```

```
status passed  finished_at 2026-09-08T21:14:18.704654Z  duration_ms 20888
counts {'total': 1, 'passed': 1, 'failed': 0, …, 'pass_rate': 100.0}
```

Body fields are all optional: `finished_at`, `status`, `duration_ms`,
`metadata`, `shard`. With `shard` (`{"index": 2, "total": 4}`) only that shard
closes, and the run finishes when its last shard does; without it the whole run
closes, shards that never reported included. `status` is advisory and is
honoured only for `cancelled` — every
other outcome is folded from the results that were actually reported, because a
cancelled run is the one outcome that looks exactly like a run that simply
stopped reporting.

Note the run above closed as `passed` even though its first attempt failed. That
is correct: the test passed on retry, and the run's status is folded from each
test's *last* attempt.

## `POST /api/v1/runs/{run_id}/artifacts`

Attach a screenshot, video, trace, log or coverage file to a run, optionally to
a specific test or attempt.

`multipart/form-data` with `file`, and optional `kind`
(`screenshot`, `video`, `log`, `trace`, `report`, `coverage`, `raw_report`,
`other`), `test_id`, `attempt_id` and `name`.

```shell
$ curl -sX POST "$BASE/api/v1/runs/$RUN/artifacts" -F "file=@shot.png" -F "kind=screenshot"
```

```json
{
  "artifact": {
    "id": "24dedd68-0095-4778-8a8c-4ca4b18d574e",
    "run_id": "4ae82e39-684e-4b0c-ac2a-74985be381cd",
    "test_id": null,
    "attempt_id": null,
    "kind": "screenshot",
    "name": "shot.png",
    "content_type": "image/png",
    "size_bytes": 26,
    "sha256": "4a8bc502d26defa6f7d1828bc5586a17c254a9a2c14d6fc6d5cf30880b3f738d",
    "url": "/api/v1/artifacts/24dedd68-0095-4778-8a8c-4ca4b18d574e",
    "created_at": "2026-09-08T21:16:46.416532Z",
    "metadata": {}
  },
  "deduplicated": false
}
```

Storage is content-addressed: fifty shards uploading the same 400 KiB screenshot
occupy 400 KiB on disk, keyed by that `sha256`. Verified — two uploads of
identical bytes left exactly one file under `artifacts/4a/8b/`.

**`deduplicated` is always `false` in this release.** The store knows whether it
created the blob, but the value is not threaded through to the response, and
each upload still gets its own artifact row and id. Do not use the field to
detect a retry; compare `sha256` if you need to.

413 when the file exceeds `TEST_BASE_MAX_ARTIFACT_BYTES` (default 128 MiB).

## `GET /api/v1/runs`

List runs. Takes every filter above.

```shell
$ curl -s "http://127.0.0.1:8123/api/v1/runs?limit=2"
```

```json
{
  "runs": [
    {
      "id": "dabb72a8-61cc-46ff-8393-be7dc6b8fe22",
      "project_key": "payments-api",
      "name": "Payments API #1425",
      "team": "payments",
      "component": "checkout",
      "test_type": "component",
      "trigger": "schedule",
      "status": "running",
      "environment": "staging",
      "branch": "main",
      "commit_sha": "f096247eff60",
      "framework": "pytest",
      "language": "python",
      "pipeline_url": "https://ci.example.com/payments-api/builds/1425",
      "started_at": "2026-09-08T21:05:29.080268Z",
      "finished_at": null,
      "duration_ms": 11051,
      "counts": {
        "total": 9, "passed": 7, "failed": 2, "error": 0, "skipped": 0,
        "flaky": 1, "retried": 1, "completed": 9, "executed": 9,
        "pass_rate": 77.78, "failure_rate": 22.22
      },
      "tags": ["payments", "staging"],
      "is_live": true
    },
    { "…": "…" }
  ],
  "total": 31,
  "limit": 2,
  "offset": 0
}
```

This is a *summary* shape — enough for a table row, deliberately without suites,
tests or attempts. `is_live` is true while the run is queued or running.

## `GET /api/v1/runs/{run_id}`

One run in full: the run, every suite, every test with all of its attempts, its
artifacts, and the comparison against the previous comparable run.

```shell
$ curl -s "$BASE/api/v1/runs/$RUN"
```

Top-level keys: `schema_version`, `run`, `suites`, `tests`, `artifacts`,
`comparison`, `failure_groups`.

- `run` — the same shape as `POST /runs` returns, plus `warnings`,
  `source_adapter`, `metadata` and `shards` (`null` unless the run was sharded:
  `total`, `finished`, `waiting`).
- `suites[]` — `id`, `run_id`, `name`, `path`, `parent_id`, `started_at`,
  `finished_at`, `duration_ms`, `counts`, `metadata`. `parent_id` chains nested
  suites; `path` is the full slash-joined path.
- `tests[]` — `id` (the stable identity), `suite_id`, `name`, `class_name`,
  `suite_path`, `params`, `full_name`, `file`, `owner`, `tags`, `markers`,
  `status`, `duration_ms`, `flaky`, and `attempts[]`.
- `attempts[]` — `attempt_number`, `status`, `original_status` (the framework's
  own word, always kept), `started_at`, `finished_at`, `duration_ms`, `failure`,
  `failure_group` (the fingerprint of a failed or errored attempt's
  [failure group](#get-apiv1failures), else `null`), `stdout`, `stderr`, `logs`,
  `skip_reason`, `worker`, `artifact_ids`, `metadata`.
- `failure_groups[]` — the run's failures, once per distinct failure, widest
  first: `fingerprint`, `title`, `exception_type`, `location`, `triage`,
  `first_seen_at`, `new` (this run is the first one it was ever seen in),
  `regressed`, `occurrences` and `test_ids`.

`?compare=false` skips the comparison, which is the expensive part.

The comparison is against the previous run with the same project, team,
component, type, environment *and* branch — comparing a staging run against a
production one would be noise, so Test Base does not:

```json
{
  "baseline_run_id": "ff8e4eb3-60e5-421b-9439-ce12a104c1fd",
  "baseline_started_at": "2026-09-04T03:22:38.181906Z",
  "pass_rate_delta": -5.55,
  "duration_delta_ms": -4440,
  "total_delta": -3,
  "newly_failing": ["28c6073c-460f-50fd-b150-1cd50089a1e2", "b1d4ff64-9777-5c09-80c4-54ad00198a50"],
  "newly_passing": ["a810dc37-5427-5afb-9e16-2a4dc9cb62ac", "abb270b2-ca14-5f46-94db-dd9d8b6629d9"],
  "still_failing": [],
  "added": [],
  "removed": ["055d95a1-a0cc-55fe-8e12-57f1892d010b", "aa43f995-31d8-59d8-bf3b-3049c32371b6", "ff609dd7-e7f6-5b36-a552-d9bebae977b4"]
}
```

The five arrays hold **test identities**, which are exactly what
`GET /tests/{test_id}` takes. `comparison` is `null` when no comparable
predecessor exists — a first run on a new branch has nothing to be measured
against, and inventing a baseline would be worse than admitting it.

## `GET /api/v1/tests/{test_id}`

One test identity across runs. `?history=N` (1–200, default 30) bounds how far
back it looks.

```shell
$ curl -s "$BASE/api/v1/tests/35eceeb7-dd1c-5fc2-b555-3af1386bca5e?history=3"
```

Keys: `schema_version`, `test_id`, `project_key`, `name`, `class_name`,
`suite_path`, `params`, `full_name`, `owner`, `tags`, `latest` (the full test
object from its most recent run, attempts included), `history[]`, `flake_rate`,
`failure_rate`, `average_duration_ms`.

Each `history` entry is `{run_id, started_at, status, duration_ms, attempts,
branch, environment}`. Because the identity is derived from what the test *is*
and never from when or where it ran, this history follows a test across a
rename of the file it lives in, a reordering of its parameters and a move to a
different machine — see [Adapters § Identity](adapters.md#identity).

404 when nothing has ever been recorded under that identity.

## `GET /api/v1/failures`

The distinct ways the tests failed, grouped by what they failed with — see
[Metrics § Failure groups](metrics.md#failure-groups) for what counts as the
same failure. Takes every [filter](#filters) the run list takes, `since` and
`until` included, plus:

| Parameter | Meaning |
|---|---|
| `triage` | `untriaged`, `investigating`, `known`, `fixed`, `ignored`, or `regressed` (fixed, and failing again). Repeat or comma-separate. |
| `q` | Search titles, signatures, owners and issue links (case-insensitive). |
| `sort` | `recent` (last seen first, the default) or `occurrences` (most failures first). |
| `limit`, `offset` | As everywhere: 1–500, default 50. |

```shell
$ curl -s "$BASE/api/v1/failures?project=payments-api&sort=occurrences&limit=1"
{
  "groups": [
    {
      "fingerprint": "4e532a97a798b53c",
      "project_key": "payments-api",
      "title": "TimeoutError: issuer did not respond within 3000ms",
      "exception_type": "TimeoutError",
      "signature": "TimeoutError: issuer did not respond within <n>ms",
      "location": null,
      "triage": {"status": "untriaged", "owner": null, "issue_url": null, "note": null,
                 "triaged_at": null, "resolved_at": null},
      "regressed": false,
      "first_seen_at": "2026-11-10T10:43:26.843287Z",
      "first_seen_run_id": "90c94b27-38ac-40c5-b55c-3cee7e3cbb67",
      "last_seen_at": "2026-11-17T14:12:44.658989Z",
      "occurrences": 3,
      "tests": 3,
      "runs": 3
    }
  ],
  "total": 5,
  "limit": 1,
  "offset": 0
}
```

`occurrences`, `tests`, `runs` and `last_seen_at` are counted inside the filters;
`first_seen_at` is ever. Only groups that failed inside the filters are listed.
`location` is set when the message names nothing that tells the failure apart —
`expected: <true> but was: <false>` — and the group is told apart by where it
failed instead.

## `GET /api/v1/failures/{fingerprint}`

One group, narrowed by the same filters: `schema_version`, `group` (the shape
above), `latest` (the newest failure in full: `type`, `message`, `stack_trace`,
…), `tests[]` (`test_id`, `name`, `suite_path`, `occurrences`, `last_seen_at`,
`last_run_id`, the most frequent first, up to 50) and `occurrences[]` (`run_id`,
`run_name`, `project_key`, `branch`, `environment`, `started_at`, `test_id`,
`test_name`, `attempt_number`, `status`, `message`, the newest first, up to 30).

404 when no group has that fingerprint. A group whose runs retention has deleted
is still found, with its triage and zero occurrences.

## `PATCH /api/v1/failures/{fingerprint}`

Record triage. Only the fields sent change; `null` or `""` clears `owner`,
`issue_url` and `note`. `status` can only be set — `untriaged` is how to take a
verdict back. Needs `triage` on the group's project, unless the server runs with
`TEST_BASE_OPEN_TRIAGE=true` ([Roles](#roles)). Who changed what is in
[`GET /failures/{fingerprint}/history`](#get-apiv1runsrun_idhistory).

```shell
$ curl -s -X PATCH "$BASE/api/v1/failures/4e532a97a798b53c" \
    -H "Authorization: Bearer $TEST_BASE_TOKEN" -H 'Content-Type: application/json' \
    -d '{"status": "known", "owner": "payments", "issue_url": "https://tracker.example/browse/PAY-412"}'
```

The answer is the group, as listed. `triage` now reads:

```json
{"status": "known", "owner": "payments", "issue_url": "https://tracker.example/browse/PAY-412",
 "note": null, "triaged_at": "2026-11-17T14:17:04.676957Z", "resolved_at": null}
```

| Field | Rules |
|---|---|
| `status` | `untriaged`, `investigating`, `known`, `fixed`, `ignored`. `fixed` sets `resolved_at`, from which a later failure is a regression; any other status clears it. |
| `owner` | Up to 120 characters. |
| `issue_url` | `http://` or `https://` only, up to 2048 characters: the dashboard renders it as a link, and a `javascript:` URL must never become one. |
| `note` | Up to 4000 characters. |

422 for an empty body, an unknown field or status, `status: null` or a non-web
link; 404 for an unknown fingerprint. Triage never changes a result: an ignored
failure still fails its run.

## `GET /api/v1/runs/{run_id}/gate`

The run's verdict against its project's [quality gate](quality-gates.md) —
`passed`, `failed`, or `pending` while the run is still going — with every
condition behind it. Worked out from the stored results on every request and
never stored, so it is safe to poll: asking writes nothing, and a sharded run
reads `pending` until its last shard is in. A read, open as every read is.

```shell
$ curl -s "$BASE/api/v1/runs/bb068ec5-1ad8-41dd-8ca9-553cfb8f0c9e/gate"
{
  "schema_version": 1,
  "run_id": "bb068ec5-1ad8-41dd-8ca9-553cfb8f0c9e",
  "project_key": "payments-api",
  "test_type": "component",
  "branch": "main",
  "run_status": "error",
  "counts": {"total": 12, "passed": 9, "failed": 1, "error": 2, "pass_rate": 75.0, …},
  "verdict": "failed",
  "summary": "Failed: 75% passed (needs 80%); 3 tests newly failing vs main (allows 0).",
  "source": "project",
  "baseline_branch": "main",
  "baseline": {"run_id": "c485ff2f-7e04-40fa-9031-79f301eb3c2b", "branch": "main",
               "started_at": "2026-11-07T03:53:32.526038Z"},
  "conditions": [
    {"rule": "run_finished", "label": "Run finished", "status": "passed",
     "expected": "finished", "observed": "finished", "summary": "the run finished", …},
    {"rule": "min_pass_rate", "label": "Pass rate", "status": "failed",
     "threshold": 80.0, "actual": 75.0, "expected": "at least 80%", "observed": "75%",
     "summary": "75% passed (needs 80%)", "compares": false, "items": [], "items_total": 0},
    {"rule": "max_newly_failing", "label": "Newly failing", "status": "failed",
     "threshold": 0.0, "actual": 3.0, "expected": "at most 0", "observed": "3",
     "summary": "3 tests newly failing vs main (allows 0)", "compares": true,
     "items": [{"kind": "test", "id": "93caf7bd-f621-5925-8f0c-ef570c1b383a",
                "name": "test_retries_a_soft_decline_once",
                "detail": "tests/checkout/test_authorization.py"}, …],
     "items_total": 3}
  ],
  "evaluated_at": "2026-11-18T21:23:32.408366Z"
}
```

| Field | Meaning |
|---|---|
| `verdict` | `passed`, `failed` or `pending`. |
| `source` | `project` — the project's own gate — or `default`: no test failed, and at least one ran. |
| `conditions[].status` | `passed`, `failed`, `skipped` (a comparison with no finished baseline; shown, never failed), or `pending` (only `run_finished`, while the run is in flight). |
| `conditions[].threshold`, `actual` | The numbers, for scripts. |
| `conditions[].expected`, `observed`, `summary` | The same, written for a person — the dashboard, the CLI and pull request comments print these, so all three read alike. |
| `conditions[].compares` | The condition reads the baseline: label it "vs `baseline_branch`", or "vs the previous run" when that is null. |
| `conditions[].items` | The tests, or failure groups, behind the number — the first 25; `items_total` counts them all. |
| `baseline` | The run the comparing conditions were measured against: the newest **finished** comparable run that started before this one, on `baseline_branch` when the gate names one. Null when there is none. |

A client should ignore fields it does not know — a newer server may add
conditions, which arrive with their label and sentences ready to show. 404 when
the run does not exist.

## `GET /api/v1/gates` and `GET /api/v1/gates/{project_key}`

The gates verdicts are made by. The list holds every project with a gate of its
own, by project key, and `default`, the gate every other project is judged by.
One project's answers whether or not it has one — `configured` says which:

```shell
$ curl -s "$BASE/api/v1/gates/payments-api"
{"project_key": "payments-api", "configured": true,
 "rules": {"min_tests": 1, "min_pass_rate": 80.0, "max_failures": null, "max_flaky": null,
           "max_newly_failing": 0, "max_pass_rate_drop": null, "max_new_failure_groups": null,
           "max_regressions": null, "baseline_branch": "main"},
 "updated_at": "2026-11-18T21:21:10.519002Z"}
```

The rules, and what each passes on, are in [Quality gates](quality-gates.md#the-rules).

## `PUT /api/v1/gates/{project_key}`

Replace the project's gate with exactly the rules sent: a rule left out is no
longer checked, and `min_tests` returns to 1 unless sent. Needs **`maintain` on
the project, or `admin`** ([Roles](#roles)): a role no publishing token can hold,
because the publishing token must not be able to lower the bar its own results are
judged by. A project may be given a gate before its first
run; no empty project is created for it.

```shell
$ curl -s -X PUT "$BASE/api/v1/gates/payments-api" \
    -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" -H 'Content-Type: application/json' \
    -d '{"min_pass_rate": 95, "max_newly_failing": 0, "baseline_branch": "main"}'
```

The answer is the gate, as read. 422 for a misspelt rule — never silently
dropped — a threshold out of range (percentages 0–100, counts from 0), a gate
with no rule at all (`{"min_tests": 0}` would pass every run), or a project key
that is not one; 403 without `maintain` on the project.

## `DELETE /api/v1/gates/{project_key}`

Judge the project by the default gate again. `maintain` on the project, or
`admin`. Removing a gate the project does not have is not an error; the answer is
the gate now in force.

## `GET /api/v1/overview`

The portfolio altitude: totals, trend, project health, live runs and the worst
offenders, for one window of time. Ask for it one of three ways:

| Parameters | Window |
|---|---|
| `window_days=N` (1–365) | The last N days. The default is 30. |
| `window_hours=N` (1–8784) | The last N hours — for windows under a day (`1`, `6`, `24`), or that are not a whole number of days. |
| `since=…&until=…` | A fixed range, ISO 8601 with an offset, at most 366 days. `since` alone runs to now and keeps growing; `until` alone is the `window_days` or `window_hours` before it. |

`window_days` with `window_hours`, or `since` with either length, is a 422 —
each says something the other contradicts — and so is a `since` in the future,
a `since` at or after `until`, and a range longer than 366 days:

```shell
$ curl -s "$BASE/api/v1/overview?window_days=7&window_hours=6"
{"error":"validation_error","message":"pass window_days or window_hours, not both"}
```

The answer says exactly which window it covers — `window_start` and
`window_end` (which is `generated_at` unless you named `until`) — and how wide
its trend buckets are. A window of two days or less is bucketed **by the clock**,
in the narrowest step that keeps it to 24 points — five minutes for an hour, a
quarter of an hour for six, an hour for a day — starting on multiples of that
step; anything longer is bucketed by the UTC date, widening past 60 points:

```shell
$ curl -s "$BASE/api/v1/overview?window_hours=6" | jq -c '{window_days, window_start,
    window_end, trend_bucket_seconds, buckets: (.trend|length), first: .trend[0].bucket}'
{"window_days":1,"window_start":"2026-11-12T04:04:15.061872Z","window_end":"2026-11-12T10:04:15.061872Z","trend_bucket_seconds":900,"buckets":25,"first":"2026-11-12T04:00:00Z"}

$ curl -s "$BASE/api/v1/overview?since=2026-11-11T18:00:00Z&until=2026-11-12T06:30:00Z" \
    | jq -c '{window_start, window_end, trend_bucket_seconds, buckets: (.trend|length)}'
{"window_start":"2026-11-11T18:00:00Z","window_end":"2026-11-12T06:30:00Z","trend_bucket_seconds":3600,"buckets":13}
```

`window_days` is still in every answer: the window's length in days, rounded up,
so a six-hour window says `1`. Each `projects[]` entry's `runs_24h` is the last
24 hours whatever the window is — an hour's window does not undercount it and
last week's does not make it zero.

`?after=N` is for clients on the event stream: `N` is the cursor (the SSE `id:`)
of the newest change the caller has seen, and the answer includes it and every
change before it. Every open dashboard asks for the overview the moment a result
lands, and saying which change it needs is what lets the server answer all of
them with one computation instead of one each. Without `after`, the answer is as
new as the request.

Keys: `schema_version`, `generated_at`, `window_days`, `window_start`,
`window_end`, `trend_bucket_seconds`, `counts`, `total_runs`,
`total_runs_all_time`, `live_runs[]`, `recent_runs[]` (20), `projects[]`,
`trend[]`, `top_failing_tests[]`, `flakiest_tests[]`, `filters`.

Each entry in `projects[]` carries `last_run`: that project's newest run inside
the window as a full run summary — counts, trigger, branch, `is_live` — finished
or still going, or `null` if it has not run in the window. It is what the
dashboard's *Test status by project* row draws, and it is the cheap way to ask
"what does every project look like right now" from a script:

```shell
$ curl -s "$BASE/api/v1/overview" | jq -r '.projects[] | select(.last_run)
    | "\(.project_key) \(.last_run.trigger) \(.last_run.status) \(.last_run.counts.pass_rate)"'
identity-service pull_request failed 83.33
ledger-worker push passed 100.0
notification-gateway schedule passed 100.0
payments-api schedule running 100.0
storefront-web push failed 80.0
```

That is `test-base demo`, whose payments-api run is the one it leaves going —
which is why its status is `running`: a run in flight is its project's latest.

```json
{
  "window_days": 14,
  "counts": {"total": 269, "passed": 239, "failed": 19, "error": 6, "skipped": 5,
             "flaky": 15, "retried": 15, "executed": 264,
             "pass_rate": 90.53, "failure_rate": 9.47},
  "total_runs": 33,
  "total_runs_all_time": 37,
  "projects": [
    {"project_key": "checkout-service", "name": "checkout-service", "team": null,
     "runs_24h": 0, "last_run_id": null, "last_run_at": null,
     "last_status": "unknown", "pass_rate": null, "pass_rate_delta": null,
     "flaky_tests": 0, "live_runs": 0, "last_run": null}
  ],
  "trend": [
    {"bucket": "2026-08-25", "runs": 0, "pass_rate": null, "failure_rate": null,
     "duration_ms_p50": null, "duration_ms_p95": null, "total": 0, "failed": 0}
  ]
}
```

`trend` is one bucket per day for a window of days (15 entries for
`window_days=14`, inclusive of both ends) and one per clock step for a window
of two days or less; `bucket` is an ISO date for the first and an ISO datetime
in UTC (`2026-11-12T04:00:00Z`) for the second. `top_failing_tests` and
`flakiest_tests` are full `TestDetail` objects — identity, `latest` with its
attempts, `history`, `flake_rate`, `failure_rate`, `average_duration_ms`.

That last point is worth knowing before you poll this: the response embeds
complete test details, so it is not small. On the demo data set — 5 projects,
37 runs, 269 results — `?window_days=14` returned **94 KB**, and it is the
slowest read endpoint at roughly 76 requests/second single-client on a laptop.
It is cheap enough for a dashboard on a few-second timer, and it is not cheap
enough for a per-second poll from fifty tabs.

## `GET /api/v1/projects` and `GET /api/v1/facets`

```shell
$ curl -s "$BASE/api/v1/projects"
{"projects": [{"id": "b059d666-…", "workspace_id": "b037a4b3-…", "key": "identity-service",
               "name": "identity-service", "description": null, "default_team": null,
               "repository_url": null, "tags": [],
               "created_at": "2026-09-08T21:09:29.281422Z", "updated_at": "…"}, …]}

$ curl -s "$BASE/api/v1/facets"
{
  "projects": ["identity-service", "ledger-worker", "notification-gateway", "payments-api", "storefront-web"],
  "teams": ["growth", "payments", "platform"],
  "components": ["auth", "checkout", "delivery", "ledger", "web"],
  "test_types": ["api", "component", "e2e", "integration", "unit"],
  "environments": ["preview", "production", "staging"],
  "branches": ["feature/basket-rework", "main", "release/24.9"],
  "frameworks": ["JUnit 5", "Playwright", "go test", "pytest"],
  "languages": ["go", "java", "python", "typescript"],
  "tags": ["growth", "payments", "platform", "preview", "production", "staging"]
}
```

`facets` returns only values that exist in this workspace, which is what a
filter dropdown should offer. Note it includes `frameworks` and `languages`,
which are *not* filter parameters — they are there for display.

## `GET /api/v1/runs/{run_id}/artifacts` and `GET /api/v1/artifacts/{artifact_id}`

The first lists an artifact's metadata; the second streams the bytes.

```shell
$ curl -sD - -o shot.png "$BASE/api/v1/artifacts/24dedd68-0095-4778-8a8c-4ca4b18d574e"
HTTP/1.1 200 OK
content-disposition: attachment; filename="shot.png"
content-length: 26
x-content-type-options: nosniff
content-type: image/png
content-security-policy: default-src 'none'; script-src 'self'; …
```

Always `attachment`, always the stored content type, never a type sniffed from
the bytes. An artifact is attacker-supplied content served from Test Base's own
origin; rendering it inline would hand any publisher a stored XSS on the
dashboard's domain.

## `GET /api/v1/events/stream`

Server-Sent Events. One-way, so SSE rather than WebSockets: it gives automatic
browser reconnection, `Last-Event-ID` replay and passage through any HTTP proxy
without an upgrade handshake, none of which we would get for free otherwise.

```shell
$ curl -N -H 'Accept: text/event-stream' http://127.0.0.1:8123/api/v1/events/stream
```

Response headers, verified on the wire:

```
content-type: text/event-stream; charset=utf-8
cache-control: no-cache, no-transform
connection: keep-alive
x-accel-buffering: no
transfer-encoding: chunked
```

`x-accel-buffering: no` is already sent, because nginx buffers proxied responses
by default and would otherwise turn a live stream into a stream that arrives all
at once, at the end. It is not sufficient on its own — see
[Deployment § reverse proxy](deployment.md#reverse-proxy).

### Frame format

Four event names. The stream opens with a `retry:` directive and a `hello`:

```
retry: 15000

event: hello
id: 50
data: {"workspace_id":"b037a4b3-53f8-5326-a5d5-f5fad3c31052","replaying":false}

event: test-base
id: 51
data: {"event":{"specversion":"1.0","id":"741e773b-…","source":"urn:test-base:api","type":"run.queued","time":"2026-09-08T21:13:57.816990Z","datacontenttype":"application/json","subject":null,"schemaversion":1,"workspaceid":"b037a4b3-…","runid":"4ae82e39-…","sequence":1,"data":{"project_key":"storefront-web","name":"live demo","team":"growth",…}},"received_at":"2026-09-08T21:13:57.819891+00:00"}

: heartbeat
```

| `event:` | `data` | Meaning |
|---|---|---|
| `hello` | `{workspace_id, replaying}` | Sent once per connection. `replaying: true` means the frames that follow are a `Last-Event-ID` replay. |
| `test-base` | `{event, received_at}` | One applied domain event, in its CloudEvents envelope, exactly as stored. |
| `resync` | `{reason, …}` | Stop trusting the stream; refetch over REST. |
| *(comment)* | — | A bare `: heartbeat` line every `TEST_BASE_SSE_HEARTBEAT_SECONDS` (default 15). It is a comment, not an event, so it never moves the client's `Last-Event-ID`. |

**`id:` is a bus cursor, not the event's own id.** A replayed CloudEvent keeps
its identity, so using that as the resume token would make resumption ambiguous.
Resume from the `id:` line, not from `data.event.id`.

### `Last-Event-ID` and resync

The browser's `EventSource` sends `Last-Event-ID` automatically on reconnect. A
hand-written client sends the last `id:` it saw:

```shell
$ curl -N -H 'Last-Event-ID: 53' http://127.0.0.1:8123/api/v1/events/stream
retry: 15000

event: hello
id: 56
data: {"workspace_id":"b037a4b3-…","replaying":true}

event: test-base
id: 54
data: {"event":{…"type":"test.finished"…}}

event: test-base
id: 55
…
```

The server keeps a bounded ring buffer per workspace
(`TEST_BASE_SSE_REPLAY_BUFFER`, default 1000 events). If your cursor has fallen
out of it, you do not get a silent jump — you get a directive:

```shell
$ curl -N -H 'Last-Event-ID: 1' http://127.0.0.1:8124/api/v1/events/stream
retry: 15000

event: hello
id: 8
data: {"workspace_id":"b037a4b3-…","replaying":true}

event: resync
id: 8
data: {"reason":"cursor_expired","oldest_available":6}
```

(captured from a server started with `TEST_BASE_SSE_REPLAY_BUFFER=2`.)

**On `resync`, throw away your local state and refetch from REST.** A dashboard
that quietly skips 400 events is a dashboard confidently displaying stale
numbers, which is worse than a reload. The other `reason` is `slow_consumer`:
each subscriber has its own bounded queue, and a client that stops draining has
its backlog dropped and gets the same directive. Continuity for one tab is not
worth correctness for everyone else.

`TEST_BASE_SSE_MAX_CLIENTS` (default 200) caps concurrent subscribers.

### The multi-worker trap

The bus is in-process. Run more than one Uvicorn worker and each holds its own
bus and its own cursor sequence, so half the dashboards miss half the events and
a `Last-Event-ID` from one worker means nothing to another. `test-base serve`
therefore runs exactly one worker, and the fix when that ceiling bites is a
shared bus behind the `EventBus` protocol, not `--workers 4`. See
[Scaling](scaling.md#the-bus).


## `GET /api/v1/retention`

The retention policy, and whether *this caller* may act on it. The dashboard asks
this first so it can render an explanation instead of a form that would 403.

```shell
$ curl -s "$BASE/api/v1/retention" | jq
{
  "admin": true,
  "retention_days": null,
  "min_runs": 5,
  "grace_hours": 24.0,
  "units": {"h": 1, "d": 24, "w": 168, "m": 720, "y": 8760}
}
```

`units` is hours per unit, and it is the server's copy of the duration grammar —
`m` is 30 days and `y` is 365, not calendar arithmetic.

## `POST /api/v1/retention/preview`

Counts what a prune would remove. Writes nothing, and runs in a read-only
transaction so it does not queue in front of a publisher. **Admin scope.**

```shell
$ curl -sX POST "$BASE/api/v1/retention/preview" \
    -H 'content-type: application/json' \
    -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" \
    -d '{"older_than":"90d","keep_min":5}' | jq '{runs, rows, by_project, bytes_freed}'
{
  "runs": 47,
  "rows": 18402,
  "by_project": {"payments-api": 22, "storefront-web": 15, "ledger-worker": 10},
  "bytes_freed": 64381952
}
```

`older_than` takes `12h`, `90d`, `2w`, `6m`, `1y` or a bare number of days;
`before` takes an absolute timestamp instead. Exactly one of the two.

Failure modes: 403 without an admin token, 422 when the duration cannot be read
or neither cutoff was given.

## `POST /api/v1/retention/prune`

The same request, executed. **Irreversible**, and **admin scope**.

```shell
$ curl -sX POST "$BASE/api/v1/retention/prune" \
    -H 'content-type: application/json' \
    -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" \
    -d '{"older_than":"90d","keep_min":5,"confirm":true}' | jq '{runs, rows, blobs_unlinked}'
{"runs": 47, "rows": 18402, "blobs_unlinked": 24}
```

`confirm: true` is required and there is no default. An API that destroys a year
of history on a request somebody sent by accident is an API with one field
missing; the omission answers 422 and changes nothing.

The response shape is identical to the preview's, with `dry_run: false`. Deletion
happens in committed batches rather than one transaction — SQLite serializes
writers, and holding the write lock for a whole prune would stall every publisher
for its duration. An interrupted call is therefore not atomic and is safe to
repeat: the counts returned are what committed.

`vacuumed` is always `false` here. Reclaiming the file space rewrites the whole
database behind an exclusive lock, which is not something an HTTP request should
start — run `test-base prune --vacuum` on the host.

## `GET /api/v1/server`

What this server runs on — the Settings page's summary of the server, and the Help
page's "on this server" lines, are drawn from it.
**Read scope.**

```shell
$ curl -s "$BASE/api/v1/server" | jq
{
  "admin": true,
  "auth_enabled": false,
  "version": "0.1.1",
  "database": {
    "backend": "sqlite",
    "label": "SQLite",
    "server": "SQLite 3.46.1",
    "location": "/tmp/tb-docs/test-base.db"
  },
  "artifacts_dir": "/tmp/tb-docs/artifacts",
  "settings_file": null
}
```

Which kind of database, and whether publishing needs a token (`auth_enabled` — an
unauthenticated `POST` answers that with a 401 anyway), are in every response. Where it lives — `server`,
`location`, `artifacts_dir` and `settings_file` — is filled only for an
administrator (an admin token, or an unauthenticated loopback instance, the same
rule as [retention](#get-apiv1retention)) and is `null` for everyone else: a host
name, a database user and a home directory are a small map of the
infrastructure. On a server with tokens, the dashboard sees:

```shell
$ curl -s https://test-base.internal/api/v1/server | jq -c
{"admin":false,"auth_enabled":true,"version":"0.1.1","database":{"backend":"postgresql","label":"PostgreSQL","server":null,"location":null},"artifacts_dir":null,"settings_file":null}
```

`location` is the SQLite file, or the PostgreSQL URL with neither driver nor
password — `postgresql://test_base@db.internal:5432/test_base`, never the asterisks
of a masked one. `settings_file` is the file [`test-base init`](deployment.md#the-settings-file)
saved, when there is one.

**Nothing over HTTP changes the database**: every other method on this path
answers 405. Which database a Test Base writes to is decided where it runs —
`test-base init`, or `TEST_BASE_DATABASE_URL` — and takes effect on a restart. An
endpoint that could repoint it could send every result somewhere else, and on a
server with `PGPASSWORD` in its environment, the password with them.

## `GET /api/v1/me`

Who the server thinks is asking, and what it may do. Open to every caller,
including the anonymous one. The dashboard reads it once and shows a form only to
someone who can submit it.

```shell
$ curl -s "$BASE/api/v1/me" -H "Authorization: Bearer $TEST_BASE_TOKEN" | jq -c
{"id":"token:58818eae0daf","name":"ci-payments","via":"token","grants":[{"role":"publish","project":"payments-*"},{"role":"triage","project":"payments-*"}],"groups":[],"admin":false,"authenticated":true}
```

`via` says how the caller proved itself: `token` (the token store), `env` (a
token from the environment), `proxy` (a person a trusted proxy signed in),
`session` (a browser signed in with a token), `loopback` (anyone, on a loopback
server without tokens — an administrator), or `open` (nobody: `authenticated` is
false). Principal ids are `token:<id>`, `env:<salt>`, `env-admin:<salt>`,
`user:<login>`, `local` and `anonymous`.

## `POST /api/v1/session` and `DELETE /api/v1/session`

Sign a browser in with a token, and out again
([ADR-0006](adr/0006-access-identity-audit.md) D10). The answer to `POST` is the
principal, and a cookie the page cannot read:

```shell
$ curl -si -X POST "$BASE/api/v1/session" -H 'content-type: application/json' \
    -d "{\"token\": \"$TEST_BASE_ADMIN_TOKEN\"}" | grep -i set-cookie
set-cookie: test_base_session=Mz8Y_KQgjA3dnb-A_H0a19NktPxLDlM4T59EY5yQiTQ; expires=Fri, 20 Nov 2026 08:29:31 GMT; HttpOnly; Max-Age=43200; Path=/; SameSite=strict
```

The session acts as the token — its grants, its name in the audit log, with
`via: session` — for `TEST_BASE_SESSION_HOURS` (12), and ends at once when the
token is revoked or expires. The server keeps a SHA-256 of the cookie, never the
cookie, and never the token. `Secure` is added when the browser reached the
server over HTTPS (behind a trusted proxy, by `X-Forwarded-Proto`). 401 for a
token the server does not accept; 403 when a browser says the request came from
another site. `DELETE` ends this browser's session and clears the cookie; signing
out when not signed in is not an error. Both are recorded (`session.started`,
`session.ended`).

## `GET /api/v1/tokens`

Every token, for the **`admin`** role: the stored ones, revoked included, then the
ones in the environment, named by the salt of their hash. Nothing that can give a
token back is ever stored, so none is ever listed.

```shell
$ curl -s "$BASE/api/v1/tokens" -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" | jq -c '.tokens[]'
{"id":"58818eae0daf","name":"ci-payments","source":"stored","grants":[{"role":"publish","project":"payments-*"},{"role":"triage","project":"payments-*"}],"state":"active","created_at":"2026-11-19T20:29:31.415745Z","created_by":"env-admin:ed4c640c","expires_at":"2027-02-17T20:29:31.415707Z","revoked_at":null,"last_used_at":null}
{"id":"env-admin:ed4c640c","name":"env-admin:ed4c640c","source":"environment","grants":[{"role":"admin","project":"*"}],"state":"active","created_at":null,"created_by":null,"expires_at":null,"revoked_at":null,"last_used_at":"2026-11-19T20:29:31.455976Z"}
```

`state` is `active`, `expired` or `revoked`. A stored token's `last_used_at` is
written once a minute, not on every request, so it can trail by that much; an
environment token's is known only to the running process.

## `POST /api/v1/tokens`

Issue a stored token. **`admin` role.** The answer is the only place the token
ever appears.

```shell
$ curl -s -X POST "$BASE/api/v1/tokens" -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" \
    -H 'content-type: application/json' \
    -d '{"name": "ci-payments", "projects": ["payments-*"], "expires_in": "90d"}' | jq -c
{"token":"ths_58818eae0daf_onI0b9YetEpnAx5op0X0RVEp32AnF0frZCYNjd8J8Ey","info":{"id":"58818eae0daf","name":"ci-payments","source":"stored","grants":[{"role":"publish","project":"payments-*"},{"role":"triage","project":"payments-*"}],"state":"active","created_at":"2026-11-19T20:29:31.415745Z","created_by":"env-admin:ed4c640c","expires_at":"2027-02-17T20:29:31.415707Z","revoked_at":null,"last_used_at":null}}
```

| Field | |
|---|---|
| `name` | Required. Unique among tokens that are not revoked; a revoked token gives its name up. |
| `roles` | `read`, `publish`, `triage`, `maintain`. Empty means `publish` and `triage`. |
| `projects` | Project keys or prefixes ending in `*`. Empty means every project. Every role applies to every pattern. |
| `admin` | `true` for an administrator token, with no `roles` or `projects`. |
| `expires_in` | `12h`, `90d`, `2w`, `6m`, `1y` — the grammar of `prune --older-than`. Empty: never. |

409 when the name is taken; 422 for `publish` with `maintain`, an `admin` with
anything else, an unreadable pattern or duration. Issuing a token that is not an
admin token turns authentication on, if it was off.

## `DELETE /api/v1/tokens/{token}`

Revoke a stored token, by name or id. **`admin` role.** It is refused from the
next request — no restart — and every dashboard session it opened ends with it.
Revoking a revoked token answers it again, unchanged. 404 for an unknown token;
422 for an environment token, which only the environment can take away.

## `GET /api/v1/access`, `POST /api/v1/access` and `DELETE /api/v1/access`

Grants for people and groups, for the **`admin`** role
([ADR-0006](adr/0006-access-identity-audit.md) D10). A person is
`user:<login>` — as the proxy's `TEST_BASE_IDENTITY_HEADER` names them, lower-cased
— and a group `group:<name>`, as its `TEST_BASE_IDENTITY_GROUPS_HEADER` lists it.

```shell
$ curl -s -X POST "$BASE/api/v1/access" -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" \
    -H 'content-type: application/json' \
    -d '{"subject": "group:payments-qa", "role": "triage", "project": "payments-*"}' | jq -c
{"grants":[{"subject":"group:payments-qa","role":"triage","project":"payments-*","created_at":"2026-11-19T20:29:31.490302Z","created_by":"env-admin:ed4c640c"}]}
$ curl -s -X DELETE "$BASE/api/v1/access?subject=group:payments-qa&role=triage&project=payments-*" \
    -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN"
```

Every answer is the whole list. A token's grants are not here: they are fixed
when it is issued, and changing them is revoking it and issuing another.

## `GET /api/v1/audit`

The audit log, newest first, for the **`admin`** role
([ADR-0006](adr/0006-access-identity-audit.md) D4–D6). Every entry was written in
the same transaction as the change it records.

```shell
$ curl -s "$BASE/api/v1/audit?limit=2" -H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" | jq -c '.entries[], .next_cursor'
{"id":3,"at":"2026-11-19T20:29:31.448711Z","actor_id":"token:58818eae0daf","actor_name":"ci-payments","via":"token","action":"access.denied","project_key":"ledger-worker","target_type":null,"target_id":null,"changes":{"needed":"publish"},"request_id":"0863bd2d40304a41bcdda6501ea34102","client":"203.0.113.9","user_agent":"curl/8.7.1"}
{"id":2,"at":"2026-11-19T20:29:31.446270Z","actor_id":"token:58818eae0daf","actor_name":"ci-payments","via":"token","action":"run.opened","project_key":"payments-api","target_type":"run","target_id":"dc6a2fdd-662d-5100-b9a3-234646bbd669","changes":{"test_type":"other","run_key":"build-812"},"request_id":"8f14e45f-ceea-467a","client":"203.0.113.9","user_agent":"curl/8.7.1"}
2
```

| Query | |
|---|---|
| `since`, `until` | RFC 3339 instants: at or after, and before. |
| `actor` | A principal id (`token:…`, `env:…`, `user:…`) or a name. |
| `action` | Repeatable, or comma-separated. |
| `project`, `target_type`, `target_id` | `target_type` is `run`, `failure_group`, `gate`, `token`, `grant`, `retention` or `audit`. |
| `before` | The previous page's `next_cursor`. `null` on the last page. |
| `limit` | 1–500; 100 by default. |

The actions, and when each is written:

| Action | Written when |
|---|---|
| `run.opened` | `POST /runs` created a run, or a batch of events did. |
| `run.published` | A principal sent events or an artifact to a run for the first time. Later batches from the same principal are not recorded — the SDK sends one event per test. |
| `run.finished` | A finish, or a shard's finish, was applied. |
| `import.created` | An import wrote anything — over HTTP, or `test-base ingest` on the host. A replay is not recorded. |
| `failure.triaged` | A triage changed something: each field as `{"from", "to"}`. |
| `gate.set`, `gate.cleared` | A gate changed: the rules `before` and `after`. |
| `retention.started`, `retention.pruned` | A prune deleted its first batch (the policy), and finished (the totals). |
| `audit.pruned` | `test-base audit prune` deleted entries: the cutoff and the count. |
| `token.created`, `token.revoked` | The token store changed. |
| `access.granted`, `access.removed` | A grant for a person or group changed. |
| `session.started`, `session.ended` | A browser signed in or out. |
| `access.denied` | A known caller was refused with a 403 — at most once a minute per caller, role and project. Unknown tokens (401) are never recorded. |

Reads are never recorded. Strings in `changes` and the user agent pass through the
same redactor as test output. Pruning runs never deletes an entry; only
`test-base audit prune --older-than …` does, and it records itself.

## `GET /api/v1/runs/{run_id}/history`

Who opened, published to and finished one run: the audit entries whose target is
it, newest first. **Read scope** — whoever may read the run may read who wrote it.

```shell
$ curl -s "$BASE/api/v1/runs/$RUN/history" | jq -c '.entries[] | [.action, .actor_name, .via]'
["run.opened","ci-payments","token"]
```

`GET /api/v1/failures/{fingerprint}/history` and
`GET /api/v1/gates/{project_key}/history` answer the same for a failure group's
triage and a project's gate. These are where "published by", "marked fixed by"
and "last changed by" on the run, failure and gate panels come from: who did what
lives in the audit log, not on the results, so the wire contract — and every SDK
already reading it — is unchanged ([ADR-0006](adr/0006-access-identity-audit.md) D12).
