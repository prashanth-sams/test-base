"""The run page's quality gate, in the dashboard: loaded beside the run, never instead of it.

The store is run for real under node, as ``test_dashboard_store.py`` runs it,
with a provider that answers like the server — including like a server too old
to have gates, which answers the gate's URL with the framework's bare 404. The
page has to come up whatever the gate does; the gate is one card on it.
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
JS = web_root() / "assets/js"
SCRIPTS = [JS / "00-util.js", JS / "05-windows.js", JS / "10-provider.js", JS / "30-store.js"]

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
function failure(status, code) {
  const error = new Error('HTTP ' + status);
  error.status = status;
  error.code = code;
  return error;
}
const asked = [];
const provider = {
  status: 'live',
  subscribe: function () { return function () {}; },
  getRun: function (id) {
    asked.push('run');
    return Promise.resolve({ run: { id: id }, tests: [] });
  }
};
if (scenario.gate !== 'absent') {
  provider.getRunGate = function (id) {
    asked.push('gate');
    if (scenario.gate === 'old-server') { return Promise.reject(failure(404, null)); }
    if (scenario.gate === 'broken') { return Promise.reject(failure(500, 'storage_error')); }
    return Promise.resolve({ run_id: id, verdict: 'failed', conditions: [] });
  };
}
const store = window.TestBase.store.create(provider);
// Updates for the run page that carry the run: one, if the gate lands with it.
let updates = 0;
store.on(function (event) { if (event.section === 'run' && store.state.run) { updates += 1; } });
store.applyRoute('#/runs/abc');
setTimeout(function () {
  const error = store.state.runGateError;
  process.stdout.write(JSON.stringify({
    asked: asked,
    run: store.state.run && store.state.run.run.id,
    runError: store.state.errors.run ? String(store.state.errors.run) : null,
    gate: store.state.runGate,
    gateError: error ? { status: error.status, code: error.code } : null,
    updates: updates
  }));
}, 200);
"""


def load_run(tmp_path: Path, gate: str) -> dict[str, Any]:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    result = subprocess.run(
        [
            str(NODE),
            str(harness),
            json.dumps([str(p) for p in SCRIPTS]),
            json.dumps({"gate": gate}),
        ],
        capture_output=True,
        encoding="utf-8",
        env={**os.environ, "TZ": "UTC"},
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return dict(json.loads(result.stdout))


needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


@needs_node
def test_the_gate_is_loaded_with_the_run_and_drawn_once(tmp_path: Path) -> None:
    loaded = load_run(tmp_path, "ok")
    assert sorted(loaded["asked"]) == ["gate", "run"], "asked for together"
    assert loaded["run"] == "abc"
    assert loaded["gate"]["verdict"] == "failed"
    assert loaded["gateError"] is None
    assert loaded["updates"] == 1, "the page is not redrawn a second time for its gate card"


@needs_node
def test_a_server_without_gates_still_shows_the_run(tmp_path: Path) -> None:
    loaded = load_run(tmp_path, "old-server")
    assert loaded["run"] == "abc"
    assert loaded["runError"] is None
    assert loaded["gate"] is None
    assert loaded["gateError"] == {"status": 404, "code": None}, "the view hides the card on this"


@needs_node
def test_a_gate_that_fails_costs_its_card_not_the_page(tmp_path: Path) -> None:
    loaded = load_run(tmp_path, "broken")
    assert loaded["run"] == "abc"
    assert loaded["runError"] is None
    assert loaded["gateError"] == {"status": 500, "code": "storage_error"}


@needs_node
def test_a_provider_without_gates_is_fine(tmp_path: Path) -> None:
    loaded = load_run(tmp_path, "absent")
    assert loaded["asked"] == ["run"]
    assert loaded["run"] == "abc"


# ------------------------------------------------------- the code, as written


def source(name: str) -> str:
    return (JS / name).read_text(encoding="utf-8")


def test_the_gate_comes_from_the_server_through_the_provider() -> None:
    assert "'/gate'" in source("12-live-provider.js")
    assert "getRunGate(runId)" in source("10-provider.js"), "the interface lists it"
    view = source("60-view-run.js")
    assert "fetch" not in view
    assert "gateCard(state.runGate, state.runGateError)" in view


def test_an_old_server_hides_the_card_rather_than_showing_an_error() -> None:
    assert "error.status === 404 && !error.code" in source("60-view-run.js")


def test_the_help_page_explains_setting_and_checking_a_gate() -> None:
    help_page = source("75-view-help.js")
    assert "test-base gate set --project" in help_page
    assert "test-base gate check --project" in help_page
    assert "test-base token create --admin" in help_page
    assert "#/help/gates" in source("60-view-run.js"), "the run page links to it"
