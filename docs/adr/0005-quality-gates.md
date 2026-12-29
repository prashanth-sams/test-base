# ADR-0005 — Quality gates and pull request checks

- **Status**: Accepted
- **Date**: 2026-11-19
- **Deciders**: Test Base maintainers
- **Supersedes**: —
- **Amends**: —

## Context

Test Base says what happened in a run. Teams asked for the next question: *is it
good enough to merge?* — answered by rules they choose, and answered where the
change is reviewed, on the GitHub pull request or the GitLab merge request.

Every CI job already fails when its own tests fail. What Test Base can add is the
answer the job cannot work out alone: across every shard of a run, by each test's
last attempt so a retried flake is not a failure, against `main` so a pull request
is not blamed for what `main` already broke, and in terms of failure groups —
"nothing failed in a way never seen before". The README listed notifications as
out of scope; a pull request check is the one outbound message that turned out
to be wanted.

## Decisions

### D1 — One function decides, from stored results, every time it is asked

`test_base.domain.gates.evaluate_gate` turns a run and a set of rules into a
verdict, and it is the only code that does. The API calls it on every
`GET /runs/{id}/gate`; the dashboard and the CLI only show what it returned —
down to how "at least 95%" is written, which travels in the response, so three
renderers in two languages cannot format a threshold three ways.

The verdict is never stored. A verdict saved while a run was three shards in
would still say *pending* after the fourth arrived; one saved before a gate was
tightened would contradict it. Derived on read, it is always the answer for the
results and rules as they are now — the reason counts are folded from attempts
rather than trusted (ADR-0001 D2).

*Rejected*: evaluating in the client. Every client would need the comparison,
the failure groups and the metric definitions, and two of them would sooner or
later disagree about one run.

### D2 — Rules belong to the project, on the server, and changing them is admin

One gate per project, stored in `quality_gates` and set over the API
(`PUT /gates/{project}`) or with `test-base gate set`. A project without one is
judged by the default: nothing failed, and at least one test ran.

Changing a gate needs the admin scope (`require_gate_admin`). The publishing token
lives in every repository's CI settings; a token that can post a run must not be
able to lower the bar that run is judged by — the reasoning of ADR-0002 D8, which
keeps it from deleting runs. Reading a gate stays open to every reader, so a
failing check can always say what it checked.

*Rejected*: rules passed by each pipeline ("policy as code" in the CI file). Two
pipelines for one project would hold two different gates, and the run page could
not show the verdict a pull request saw. *Rejected*: the write scope, for the
reason above.

### D3 — The check is posted by the CI job, never by the server

`test-base gate check --github` (or `--gitlab`) asks the server for the verdict,
then posts it from the job that ran the tests, with the token that job already
holds: `GITHUB_TOKEN`, or a GitLab project token in a masked variable. The server
only ever answers a read.

*Rejected*: a server-side integration — a GitHub App, GitLab tokens configured on
the server, statuses posted when a run finishes. It needs long-lived credentials
for every repository the server hears from and a route to the internet, and
Test Base promises to work air-gapped. It is also the notification subsystem the
README keeps out of scope.

### D4 — On GitHub, a commit status rather than a check run

A status can be written by every kind of token, including `GITHUB_TOKEN`, and
branch protection requires one by name. A check run needs a GitHub App, and the
ones `GITHUB_TOKEN` creates are filed under whichever workflow GitHub picks. The
detail a check run would hold goes in the job summary and, with `--comment`, in
one pull request comment that is updated rather than repeated. On a
`pull_request` event the status goes on the pull request's head commit — the merge
commit `GITHUB_SHA` names never appears on the pull request.

### D5 — Pending is a verdict, and exit codes never overlap

A gate never passes a run that has not finished: the verdict is `pending`, and the
conditions are still shown so a reader can see where it is heading. `gate check`
answers at once unless given `--wait`.

The exit code is the gate wherever a status cannot be posted, so the codes are a
contract: 0 passed, 1 failed, 75 still running, 7 decided but not posted. Nothing
that stops a verdict being reached may exit 1, so the SDK's client errors are
translated into the taxonomy — a refused token exits 5, an unreachable server 75
(`UnavailableError`). `publish` gets the same translation, closing the gap the CLI
reference documented.

### D6 — Comparisons use finished baselines, and say when there is none

The comparing rules measure a run against the newest *finished* comparable run
that started before it. A baseline still in flight would make every test it has
not reached yet look fine. `baseline_branch` relaxes exactly one of the
comparison's keys — the branch — so a pull request is compared with `main` while
project, team, component, test type and environment still have to match.

With no baseline, a comparing condition is `skipped`: it does not fail the run,
and it is shown, because "no finished run on main to compare with" is also what a
typo in the branch looks like. The run page's own comparison is unchanged.

### D7 — An empty run fails

`min_tests` is 1 unless set to 0, and a gate with no rule at all is refused. A
report that lost every test has nothing failing in it, and is the green build
nobody wanted.

## Consequences

- A change to a gate re-judges every run under it, including old ones: a run page
  shows today's gate, which may differ from the verdict its pull request received.
  That is D1's choice, made knowingly.
- One gate per project. A project whose unit and end-to-end runs need different
  floors can set the rules both can meet, or split into two project keys. Gates
  scoped by test type or branch are the natural next step.
- The dashboard shows gates and does not edit them; the dashboard holds no
  token, and editing needs an admin one. `test-base gate set` and the API do.
- The run list does not show verdicts. Each verdict reads a run in full and its
  baseline, which is fine for one page and too much for fifty rows.
- Pull requests from forks cannot receive a status on GitHub — their token is
  read-only. The job's own exit code is the check there, and the job summary is
  still written.
- `checks` is a new package beside `sdk`: it imports `domain` and talks to GitHub
  and GitLab over HTTP. Only the CLI imports it.
