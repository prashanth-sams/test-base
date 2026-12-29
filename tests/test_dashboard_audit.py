"""The dashboard's audit history, run for real under node (ADR-0006 D6).

Two things are pinned. What an entry *says* — the sentence after the actor's
name on the run, failure and Settings pages — is written once in
``44-audit.js`` and read back here for every action. And the store reads a run's
history beside the run, so the page is drawn once; against a server older than
the audit log (no ``getHistory``) the run still loads and the history is null.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from test_base.api.app import web_root

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

JS = web_root() / "assets/js"

HARNESS = r"""
global.window = global;
global.document = {
  documentElement: { setAttribute: function () {}, getAttribute: function () { return 'light'; } }
};
window.localStorage = { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} };
window.location = { hash: '' };
const fs = require('fs');
const vm = require('vm');
for (const file of JSON.parse(process.argv[2])) {
  vm.runInThisContext(fs.readFileSync(file, 'utf8'), { filename: file });
}
const scenario = JSON.parse(process.argv[3]);
const audit = window.TestBase.audit;

if (scenario.kind === 'can') {
  const store = window.TestBase.store.create({ status: 'live', subscribe: function () { return function () {}; } });
  const before = store.can('triage', 'pay-api');
  store.state.me = scenario.me;
  process.stdout.write(JSON.stringify({
    before: before,
    answers: scenario.questions.map(function (q) { return store.can(q[0], q[1]); })
  }));
} else if (scenario.kind === 'describe') {
  process.stdout.write(JSON.stringify({
    said: scenario.entries.map(audit.describe),
    publishers: audit.publishers(scenario.entries),
    latestGate: (audit.latest(scenario.entries, ['gate.set', 'gate.cleared']) || {}).id || null
  }));
} else {
  const asked = [];
  const provider = {
    status: 'live',
    subscribe: function () { return function () {}; },
    getOverview: function () { return Promise.resolve({ recent_runs: [] }); },
    getFacets: function () { return Promise.resolve({}); },
    getRun: function (id) {
      return Promise.resolve({ run: { id: id, project_key: 'pay' }, tests: [] });
    },
    getRunGate: function (id) {
      return Promise.resolve({ run_id: id, project_key: 'pay', verdict: 'passed', conditions: [] });
    }
  };
  if (scenario.withHistory) {
    provider.getHistory = function (kind, id) {
      asked.push(kind + ':' + id);
      if (kind === 'gates') { return Promise.reject(new Error('gate history failed')); }
      return Promise.resolve({ entries: [{ id: 1, action: 'run.opened', actor_id: 'token:a',
        actor_name: 'ci', via: 'token', at: new Date().toISOString(), changes: {} }] });
    };
  }
  const store = window.TestBase.store.create(provider);
  store.applyRoute('#/runs/run-1');
  setTimeout(function () {
    process.stdout.write(JSON.stringify({
      asked: asked.sort(),
      run: store.state.run && store.state.run.run.id,
      runHistory: store.state.runHistory,
      gateHistory: store.state.gateHistory
    }));
  }, 200);
}
"""


def run_js(tmp_path: Path, scripts: list[str], scenario: dict[str, Any]) -> Any:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    result = subprocess.run(
        [
            str(NODE),
            str(harness),
            json.dumps([str(JS / name) for name in scripts]),
            json.dumps(scenario),
        ],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "TZ": "UTC"},
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def entry(action: str, changes: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": extra.pop("id", 1),
        "action": action,
        "actor_id": extra.pop("actor_id", "token:a"),
        "actor_name": extra.pop("actor_name", "ci"),
        "via": "token",
        "at": "2026-11-19T10:00:00+00:00",
        "changes": changes or {},
        **extra,
    }


def test_every_entry_reads_as_a_sentence(tmp_path: Path) -> None:
    entries = [
        entry("run.opened"),
        entry("run.published"),
        entry("run.finished", {"status": "failed", "shard": "2/4"}),
        entry("import.created", {"files": ["unit.xml", "it.xml"]}),
        entry(
            "failure.triaged",
            {
                "status": {"from": "untriaged", "to": "fixed"},
                "owner": {"from": None, "to": "alice"},
            },
        ),
        entry("gate.set", {"before": None, "after": {"min_pass_rate": 95}}),
        entry("gate.set", {"before": {"min_pass_rate": 95}, "after": {"min_pass_rate": 90}}),
        entry("gate.cleared", {"before": {"min_pass_rate": 90}, "after": None}),
        entry("retention.pruned", {"runs": 12}),
        entry("audit.pruned", {"deleted": 1}),
        entry("token.created", {"name": "ci-pay"}),
        entry("token.revoked", {"name": "ci-pay"}),
        entry("access.denied", {"needed": "admin", "method": "POST", "path": "/api/v1/tokens"}),
        entry("something.new"),
    ]
    said = run_js(
        tmp_path,
        ["00-util.js", "44-audit.js"],
        {"kind": "describe", "entries": entries},
    )["said"]
    assert said == [
        "opened the run",
        "sent results",
        "finished it (failed) — shard 2/4",
        "imported unit.xml, it.xml",
        "marked it fixed, set the owner to alice",
        "set a gate",
        "changed the gate: min pass rate 95 → 90",
        "removed the gate; the default applies",
        "pruned 12 runs",
        "pruned 1 audit entry",
        "issued the token ci-pay",
        "revoked the token ci-pay",
        "was refused: needs admin for POST /api/v1/tokens",
        "something.new",
    ]


def test_published_by_names_each_writer_once_oldest_first(tmp_path: Path) -> None:
    newest_first = [
        entry("run.finished", id=4, actor_id="token:b", actor_name="ci-b"),
        entry("run.published", id=3, actor_id="token:b", actor_name="ci-b"),
        entry("import.created", id=2, actor_id="token:a", actor_name="ci-a"),
        entry("run.opened", id=1, actor_id="token:a", actor_name="ci-a"),
    ]
    answer = run_js(
        tmp_path, ["00-util.js", "44-audit.js"], {"kind": "describe", "entries": newest_first}
    )
    assert answer["publishers"] == ["ci-a", "ci-b"]
    assert answer["latestGate"] is None


@pytest.mark.parametrize("with_history", [True, False])
def test_the_store_reads_a_runs_history_beside_the_run(tmp_path: Path, with_history: bool) -> None:
    scripts = ["00-util.js", "05-windows.js", "10-provider.js", "30-store.js"]
    answer = run_js(tmp_path, scripts, {"kind": "store", "withHistory": with_history})
    assert answer["run"] == "run-1", "history never costs the page its run"
    if with_history:
        assert answer["asked"] == ["gates:pay", "runs:run-1"]
        assert [e["action"] for e in answer["runHistory"]] == ["run.opened"]
        assert answer["gateHistory"] is None, "a failed read is no line, not an error"
    else:
        assert answer["runHistory"] is None
        assert answer["gateHistory"] is None


def test_the_dashboard_asks_the_same_question_authorize_answers(tmp_path: Path) -> None:
    """``store.can`` is test_base.domain.access.authorize transcribed; the same
    grants must give the same answers, or a form would lie about its button."""
    from test_base.domain.access import AuthMethod, Grant, Principal, Role, authorize

    grants = [
        Grant(role=Role.PUBLISH, project="pay-*"),
        Grant(role=Role.MAINTAIN, project="ledger"),
    ]
    questions = [
        ("publish", "pay-api"),
        ("publish", "pay"),
        ("triage", "ledger"),
        ("read", "ledger"),
        ("maintain", "pay-api"),
        ("publish", None),
        ("admin", None),
    ]
    scripts = ["00-util.js", "05-windows.js", "10-provider.js", "30-store.js"]
    answer = run_js(
        tmp_path,
        scripts,
        {
            "kind": "can",
            "me": {"grants": [g.model_dump(mode="json") for g in grants]},
            "questions": questions,
        },
    )
    assert answer["before"] is None, "unknown until the server says"
    principal = Principal("token:x", "x", AuthMethod.TOKEN, tuple(grants))
    expected = [authorize(principal, Role(role), project) for role, project in questions]
    assert answer["answers"] == expected
