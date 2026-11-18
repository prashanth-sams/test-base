"""The dashboard's store, run for real under node: which runs a detail page reads.

Analytics, Test Suites, Test Metrics, Test Steps, Screenshots, API Logs and Test
Coverage are drawn from the newest finished runs, read in full by one loader in
``30-store.js``. Those runs have to come from inside the window. The overview's
``recent_runs`` — the newest runs regardless of the window, by design — once
supplied them, and every window drew the same five: ``#/suites?window=1h`` read
runs five hours old.

These load ``00-util.js``, ``05-windows.js``, ``10-provider.js`` and
``30-store.js`` the way the page does, give the store a provider that answers
like the server, and look at what it asked for.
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

SCRIPTS = [
    web_root() / "assets/js/00-util.js",
    web_root() / "assets/js/05-windows.js",
    web_root() / "assets/js/10-provider.js",
    web_root() / "assets/js/30-store.js",
]

#: Just enough page for the scripts to load: the theme bootstrap writes one
#: attribute, and storage is there but empty.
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

const now = Date.now();
const HOUR = 3600 * 1000;
function run(id, startedHoursAgo, live) {
  return {
    id: id,
    started_at: new Date(now - startedHoursAgo * HOUR).toISOString(),
    finished_at: live ? null : new Date(now - startedHoursAgo * HOUR + 60000).toISOString(),
    is_live: !!live
  };
}
// One run still going, one that finished twenty minutes ago, and five that
// finished hours or days before that.
const RUNS = [
  run('live', 0.05, true),
  run('fresh', 0.33),
  run('3h', 3), run('5h', 5), run('8h', 8), run('2d', 48), run('9d', 216)
];

const calls = { listRuns: [], getRun: [] };
const scenario = JSON.parse(process.argv[3]);
const provider = {
  status: 'live',
  subscribe: function () { return function () {}; },
  getOverview: function (filters) {
    // As GET /overview answers: recent_runs are the newest runs of all, not
    // the window's. A browser-narrowed overview (a filter set) is `derived`
    // and has already fetched its runs inside the window.
    if (scenario.derived) {
      return Promise.resolve({ derived: true, recent_runs: [RUNS[1], RUNS[2]], total_runs: 2 });
    }
    return Promise.resolve({ recent_runs: RUNS.slice(), total_runs: 2 });
  },
  listRuns: function (filters) {
    calls.listRuns.push(filters);
    const since = Date.parse(filters.since);
    const until = filters.until ? Date.parse(filters.until) : Infinity;
    const runs = RUNS.filter(function (r) {
      const at = Date.parse(r.started_at);
      return at >= since && at <= until;
    });
    return Promise.resolve({ runs: runs.slice(0, filters.limit), total: runs.length });
  },
  getRun: function (id) {
    calls.getRun.push(id);
    return Promise.resolve({ run: { id: id }, tests: [] });
  }
};

const store = window.TestBase.store.create(provider);
store.applyRoute(scenario.hash);
setTimeout(function () {
  const since = calls.listRuns.length ? Date.parse(calls.listRuns[0].since) : null;
  process.stdout.write(JSON.stringify({
    read: calls.getRun,
    listRuns: calls.listRuns.length,
    sinceHoursAgo: since === null ? null : Math.round((now - since) / HOUR * 10) / 10,
    until: calls.listRuns.length ? calls.listRuns[0].until || null : null,
    summaries: (store.state.analytics && store.state.analytics.summaries || []).map(function (s) { return s.id; })
  }));
}, 200);
"""


def store_reads(tmp_path: Path, hash_: str, *, derived: bool = False) -> Any:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    result = subprocess.run(
        [
            str(NODE),
            str(harness),
            json.dumps([str(path) for path in SCRIPTS]),
            json.dumps({"hash": hash_, "derived": derived}),
        ],
        capture_output=True,
        encoding="utf-8",  # Node's, not the locale's: see test_dashboard_windows.run_js
        env={**os.environ, "TZ": "UTC"},
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    "route", ["suites", "analytics", "metrics", "steps", "screenshots", "logs", "coverage"]
)
def test_a_one_hour_window_reads_only_the_last_hours_runs(tmp_path: Path, route: str) -> None:
    reads = store_reads(tmp_path, f"#/{route}?window=1h")
    assert reads["read"] == ["fresh"], "the run still going is skipped; older runs are out"
    assert reads["listRuns"] == 1
    assert reads["sinceHoursAgo"] == 1.0
    assert reads["until"] is None, "a window that ends now has no upper bound"


def test_a_wider_window_reads_the_newest_five_inside_it(tmp_path: Path) -> None:
    assert store_reads(tmp_path, "#/suites?window=24h")["read"] == ["fresh", "3h", "5h", "8h"]
    assert store_reads(tmp_path, "#/suites?window=30d")["read"] == [
        "fresh",
        "3h",
        "5h",
        "8h",
        "2d",
    ]


def test_a_past_range_reads_the_runs_inside_it(tmp_path: Path) -> None:
    """A range that ends in the past has nothing in common with the newest runs
    of all — it is exactly the case `recent_runs` could never answer."""
    from datetime import UTC, datetime, timedelta

    end = datetime.now(UTC) - timedelta(hours=4)
    start = end - timedelta(hours=6)
    window = f"{start:%Y-%m-%dT%H:%MZ}..{end:%Y-%m-%dT%H:%MZ}"
    reads = store_reads(tmp_path, f"#/suites?window={window}")
    assert reads["read"] == ["5h", "8h"]
    assert reads["until"] is not None


def test_an_empty_window_reads_nothing_and_says_so(tmp_path: Path) -> None:
    """Thirty days ago, for a day: no run. The page's own empty state —
    "No finished run in this window" — is what it was written for."""
    window = "2026-01-01T00:00Z..2026-01-02T00:00Z"
    reads = store_reads(tmp_path, f"#/suites?window={window}")
    assert reads["read"] == []
    assert reads["summaries"] == []


def test_a_narrowed_overview_already_has_the_windows_runs(tmp_path: Path) -> None:
    """With a filter set, the provider narrows the overview from GET /runs with
    the window's bounds; its recent runs are already the right ones."""
    reads = store_reads(tmp_path, "#/suites?window=1h&team=payments", derived=True)
    assert reads["listRuns"] == 0
    assert reads["read"] == ["fresh", "3h"]
