# ADR-0006 — Project permissions, user identity and audit history

- **Status**: Accepted
- **Date**: 2026-11-19
- **Deciders**: Test Base maintainers
- **Supersedes**: —
- **Amends**: [ADR-0002 D8](0002-data-retention.md) and [ADR-0005 D2](0005-quality-gates.md)
  — "the admin scope" becomes the `admin` role, and changing a gate also opens
  to `maintain` on that project (D7).

## Context

Authentication in 0.1 is a bearer token checked against a list of hashes in the
environment. That answers "may this request write?" and nothing else:

- **No names.** A token is a hash. Nothing can say *which* token wrote a run,
  revoking one means editing the environment and restarting, and none of them
  expires.
- **No permissions.** Every write token can publish or triage any project. A
  token handed to one team's pipeline can post a green run for another team's
  project. The admin scope — retention and gates — is the only line drawn.
- **No people.** The dashboard never sends a credential. On a server other
  machines can reach it cannot triage (unless `TEST_BASE_OPEN_TRIAGE` is on) or do
  anything an administrator does, and the header menu says, correctly, that Test
  Base has no users.
- **No history.** `failure_groups.triaged_at` records when, never who.
  `quality_gates` has `updated_at`. `events.source` is whatever the publisher
  typed. [Security](../security.md) lists all of it as missing on purpose.

The README keeps SSO/SAML and multi-tenancy out of scope, and the server makes no
outbound calls. Whatever lands here has to respect both.

The work ships in four phases, in this order, because each needs the one before:

1. **Named tokens** — a "who" for pipelines (D1–D3).
2. **Audit history** — what each "who" did (D4–D6).
3. **Project permissions** — what each "who" may do (D7–D9).
4. **People in the dashboard** — a "who" for humans (D10–D11).

Phases 1 and 2 ship together: both only add things, and neither can lock anyone
out.

## Decisions

### D1 — Every request has a principal, and the server names it

Before a guard decides anything, the request is resolved to a **principal**: who
is calling and how they proved it. One field, `via`, says how:

| `via` | Who | Principal id |
|---|---|---|
| `token` | a token from the token store (D2) | `token:<id>` |
| `env` | a token from `TEST_BASE_API_TOKEN_HASHES` / `…_ADMIN_TOKEN_HASHES` (D3) | `env:<salt>` / `env-admin:<salt>` |
| `proxy` | a person the reverse proxy signed in (D10) | `user:<login>` |
| `session` | a person signed in with a personal token (D10) | the token's id |
| `loopback` | anyone, on a loopback server with no tokens | `local` |
| `open` | an unauthenticated caller where that is allowed | `anonymous` |
| `cli` | a command run on the host against the database | `cli:<os user>` |

The resolved principal is what the guards check, what the audit log records
(D4), and what `GET /api/v1/me` returns (D9).

*Why*: the current guards each re-derive "is this allowed" from headers. Naming
the caller once and passing the name down is what makes attribution possible at
all — and an audit entry that says `anonymous` or `local` is still an honest
entry.

### D2 — Tokens live in the database, carry a public id, and can be revoked live

`api_tokens` holds one row per issued token: id, name, PBKDF2 hash, who created
it, when, when it expires, when it was revoked, when it was last used. What a
token may do is stored as grants (D7).

A stored token is `ths_<id>_<secret>`: a 12-hex-character public id and a
43-character alphanumeric secret (256 bits). The server finds the row by id —
one indexed lookup — and runs PBKDF2 once per process per token. Today a token
the server has not seen before costs up to one PBKDF2 run per configured hash.
The fixed length keeps the two formats apart (60 characters against 47), and an
all-alphanumeric secret copies with a double-click.

The row is read on every authenticated request, so revoking a token or letting
it expire takes effect on the next request, without a restart. `last_used_at`
is recorded in memory and written once a minute by a background flush, so
authentication never queues behind a write.

`test-base token create --name ci-payments --expires 90d` stores a token;
`token list` and `token revoke` manage them; `POST/GET/DELETE /api/v1/tokens` do
the same with the `admin` role. `token create` without `--name` still prints a
hash for the environment, as it always has.

Any token that is not an admin token turns authentication on, wherever it is
stored — the rule environment tokens have always followed. The server decides
at startup, and again when it issues one through the API.

*Rejected*: looking tokens up by hash. A salted hash cannot be looked up; an
unsalted one makes a weak operator-chosen token cheap to crack from a stolen
database. *Rejected*: a short cache instead of a per-request read. It would make
"revoked" mean "revoked within N seconds", and a primary-key read is cheaper
than explaining that.

### D3 — Environment tokens keep working, with exactly today's powers

A write token from the environment holds `publish` and `triage` on every project;
an environment admin token holds `admin`. Both appear in `token list` as
`env:<first 8 hex of the salt>` (or `env-admin:…`) — stable for as long as the
hash is configured — and both are documented as not revocable from inside Test
Base.

*Why*: nobody's pipeline may break on upgrade. In particular an environment write
token does not gain `maintain`, which would let it change the gate its own runs
are judged by (ADR-0005 D2). The one power that does grow is the admin token's:
`admin` includes every role, so an admin token can now also publish and triage,
which it could not before. A credential that may delete a year of runs adding
one is no new risk, and an administrator who could not post a test run was a
surprise, not a safeguard.

### D4 — The audit log is append-only and written in the change's own transaction

`audit_log` gets one row per audited action:

- when it happened, server time;
- the principal's id and a copy of its name, so the entry still reads correctly
  after a token is revoked;
- `via` (D1);
- the action, the project and the target (`run`, `failure_group`, `gate`,
  `token`, `grant`, `retention`);
- what changed: before and after for triage and gates, totals for a prune;
- the request id, client address and user agent.

The row is added inside the same unit of work as the change it describes, so an
entry exists if and only if the change was saved. Strings in `changes` and the
user agent pass through the same redactor as test output. Nothing in Test Base
updates or deletes an entry except `test-base audit prune` (D6).

Every response carries `X-Request-ID`. It is taken from the proxy's request
header when the value is plausible, otherwise generated, so an entry can be
matched against the proxy's own log.

*Rejected*: writing the audit log after the fact, or to a file. Either can
disagree with the database — an entry for a change that rolled back, or a change
with no entry — and a log that is sometimes wrong is not evidence.

### D5 — What is audited, and what is not

Audited:

| Action | When |
|---|---|
| `run.opened` | `POST /runs` created a run |
| `run.published` | the **first** time a principal sends events or an artifact to a run |
| `run.finished` | a finish (or a shard's finish) was applied |
| `import.created` | an import wrote anything — over the API, or `test-base ingest` on the host |
| `failure.triaged` | a failure group's triage changed |
| `gate.set`, `gate.cleared` | a project's gate changed |
| `retention.started`, `retention.pruned` | a prune deleted its first batch; a prune finished |
| `audit.pruned` | old audit entries were deleted |
| `token.created`, `token.revoked` | the token store changed |
| `access.granted`, `access.removed` | a grant for a person or group changed (D10) |
| `session.started`, `session.ended` | a person signed in or out with a personal token (D10) |
| `access.denied` | an identified principal was refused with a 403 |

Not audited:

- **Every event batch.** The SDK's `finish_test` sends one event per test, so a
  row per batch would be a row per test. The first batch from each principal is
  recorded (`run.published`); a second token writing into someone else's run
  shows up the moment it does.
- **Reads.** A dashboard polls; a row per read would bury every write.
- **401s.** An unknown token is usually a scanner. Those go to the log, rate
  limited, never to the table. A 403 is an identified principal reaching past
  its grants, which is worth knowing (`access.denied`, at most once a minute per
  principal, action and project).

A prune writes `retention.started` with its first batch and `retention.pruned`
with the totals, so a prune that stops halfway still leaves a record.

### D6 — The audit log outlives retention, and is pruned only on purpose

`test-base prune` and `POST /retention/prune` never touch `audit_log`; deleting a
year of runs is exactly when the record of who did it matters. Entries are kept
until an operator runs `test-base audit prune --older-than 1y`, the same "a
command you schedule, never a daemon" stance as ADR-0002 D1, and that prune
writes its own `audit.pruned` entry in the same transaction as the delete.

Reading the log: `GET /api/v1/audit` (the `admin` role; filtered and
cursor-paged), `test-base audit list` and `test-base audit export` (JSON lines)
on the host, and an *Audit log* card in Settings, narrowed by period and by kind
of action — Settings has no window picker of its own to follow. Readers see the slice that concerns what they are looking at:
`GET /runs/{id}/history`, `GET /failures/{fingerprint}/history` and
`GET /gates/{project}/history` back "published by", "marked fixed by" and "last
changed by" on the run, failure and gate panels.

### D7 — Five roles, granted per project pattern; one function decides

| Role | Allows |
|---|---|
| `read` | reading results — only meaningful when reads require a token |
| `publish` | opening and finishing runs, posting events and artifacts, importing reports |
| `triage` | triaging failure groups |
| `maintain` | `triage`, plus setting and clearing the project's gate |
| `admin` | everything, on every project: retention, tokens, grants, the audit log |

`publish`, `triage` and `maintain` include `read`. A grant is
`(subject, role, project pattern)`, stored in `access_grants`. The subject is
`token:<id>`, `user:<login>` or `group:<name>`. The pattern is a project key, a
prefix glob (`payments-*`), or `*`. A token that may publish to `payments-*` can
create `payments-web` by publishing to it.

`test_base.domain.access.authorize(principal, action, project)` is the only code
that decides, the way `evaluate_gate` is the only code that decides a verdict
(ADR-0005 D1). It is pure, so every rule is a unit test.

Where it is asked:

- `POST /imports`, `POST /runs` — `publish` on the project in the request;
- `/runs/{id}/events`, `/runs/{id}/finish`, `/runs/{id}/artifacts` — `publish` on
  the run's project, and on any project a `run.queued` in the batch names;
- `PATCH /failures/{fingerprint}` — `triage` on the group's project;
- `PUT`, `DELETE /gates/{project}` — `maintain` on that project, so a team lead
  can own their gate without the global admin token;
- retention, tokens, grants and the audit log — `admin`.

A refusal is a 403 naming the role and project it needed, and an
`access.denied` entry.

### D8 — A token never holds both `publish` and `maintain`

Issuing a token with both is refused with a 422. `admin` tokens are the
exception, as they always have been, and are documented as never belonging in
CI.

*Why*: ADR-0005 D2 says the credential that publishes a project's results must
not be able to lower the bar they are judged by. With project roles, that rule
has to be an invariant of the grants rather than a property of two hard-coded
scopes.

### D9 — Writes are scoped now; reads stay as they are

With `TEST_BASE_REQUIRE_AUTH_FOR_READS` off (the default) reads stay open. With
it on, any authenticated principal still reads every project. Read scoping means
filtering every query, the facets and the live stream, and it is deferred until
it is asked for. The schema and `authorize` already carry `read`, so it lands as
a filter, not a migration.

`GET /api/v1/me` returns the principal and what it may do — its roles by project
pattern, and whether it is an admin — so the dashboard shows a form only to
someone who can submit it. The Settings page already follows that rule.

### D10 — People sign in through the proxy, or with a personal token exchanged for a session

Both, because deployments differ:

**Proxy identity.** `TEST_BASE_IDENTITY_HEADER=X-Forwarded-Email` — plus an
optional `TEST_BASE_IDENTITY_GROUPS_HEADER` — is honoured only on requests whose
immediate peer is in `TEST_BASE_TRUSTED_PROXIES`, and ignored on every other
request. oauth2-proxy, Authelia, Cloudflare Access or Tailscale Serve does the
sign-in. Test Base never speaks SSO or SAML, stores no passwords, and the
browser holds no Test Base credential for an XSS bug to steal. The client
address recorded in the audit log is taken from `X-Forwarded-For` under the same
trust rule, so `serve` now runs Uvicorn with its own proxy-header handling off.

**Personal-token sessions.** Where there is no such proxy, a person pastes a
token into the dashboard once. `POST /api/v1/session` checks it and answers with
an `HttpOnly`, `SameSite=Strict` cookie naming a server-side session — stored as
a SHA-256 of a random 256-bit id, expiring after `TEST_BASE_SESSION_HOURS`
(12 by default). The session acts with the token's grants and ends when the token
is revoked. This is also how an administrator uses Settings on a networked
server: sign in with the admin token.

Grants for people name `user:<login>` or `group:<name>` and are managed with
`test-base access grant|revoke|list` or `/api/v1/access`.
`TEST_BASE_DEFAULT_PERSON_ROLE` (none, `read` or `triage`) is a baseline for
everyone the proxy signs in, on every project, on top of their own grants — so
giving one person `maintain` somewhere never takes their baseline away.

Precedence when a request carries several credentials: an `Authorization` or
`X-API-Key` token, then the session cookie, then the proxy header.

*Rejected*: local accounts with passwords — a password store, resets, lockout
and second factors is a product of its own. *Rejected*: OIDC or SAML in the
server — out of scope, and a proxy does it better.

### D11 — An ambient credential needs a same-origin request

A session cookie and a proxy header are sent by the browser on its own. A write
authenticated by either must carry `Sec-Fetch-Site: same-origin`, or an
`Origin` that matches the request's own host, or it is refused with a 403.
`POST /imports` is a multipart upload — a "simple" request that skips the CORS
preflight — so without this check a hostile page could make a signed-in
person's browser publish results. Bearer tokens are not ambient and are not
checked.

### D12 — The wire contract does not move

`TestRun`, `RunDetail` and `FailureGroupSummary` reject unknown fields, and the
SDK validates responses with them. A `published_by` added to any of them would
break every 0.1 SDK that reads it from a newer server. So who-did-what lives in
the audit log and is served by new endpoints, with models in a new module
(`test_base.domain.access`). `SCHEMA_VERSION` stays 1.

## Schema change

| Migration | Adds |
|---|---|
| `0007_access_and_audit` | `api_tokens`, `access_grants` and `audit_log`, each with `workspace_id` (ADR-0001 D9) |
| `0008_sessions` | `sessions` (phase 4) |

No column is added to an existing table.

## Consequences

- `AuthorizationError` stops being a rarity: every guard can raise it.
- The audit log is the one table that grows without a retention default. It
  grows by a handful of rows per run and is small next to `attempts`; the
  deployment guide says how to schedule `audit prune`.
- Read scoping (D9), a hash-chained tamper-evident log, and rate limiting are
  left for later. Nothing here makes any of them harder.
- An operator who creates a stored token on a laptop that ran open has turned
  authentication on, as an environment token would have. `token create` says so.
- The header menu changes from "no users" to the signed-in principal, and the
  dashboard can sign in with a token where it previously could never send one.
