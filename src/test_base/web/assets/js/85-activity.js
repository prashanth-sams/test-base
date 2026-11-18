/* Test Base — the activity panel: what is running, what just ran, and how the
 * last day has gone, beside every page.
 *
 * The overview answers "how is everything doing" once you are on it. This
 * answers "what is happening right now" from wherever you are — a run's page,
 * the failure list, Help — in three parts, in the order they go stale:
 *
 *  - Running: every run still in flight, with a bar that fills as its results
 *    arrive. It stacks the overview's status-bar classes in their order,
 *    in-progress last, so it reads as filling up from the left and a colour
 *    means here what it means everywhere else.
 *  - Recent runs: the newest finished runs, the one that finished last on top.
 *  - Last 24 hours: pass rate, runs and failed tests by the hour, as columns on
 *    the overview's own terms — pass rate on a fixed 0–100 scale with the
 *    day's rate dashed across it, and an hour with nothing in it a gap rather
 *    than a zero.
 *
 * Like the overview's status row it is built once and patched. It redraws on
 * every live event while anything runs, so its rows are keyed by run and
 * updated in place: a bar grows into its new width instead of blinking, and
 * the link under a keyboard user's focus is still there afterwards.
 *
 * Where it sits depends on the room. With width for a third column it is one,
 * shown unless the reader hid it — a choice remembered like the rail's fold
 * (`util.activity`, applied before first paint). Narrower, a third column would
 * squeeze the page, so the panel is a sheet over its right edge instead: opened
 * from the header, closed by Escape, a click outside it or following a link in
 * it. The remembered choice waits for a wider screen.
 *
 * Its data is the store's `activity` section, which loads only while the panel
 * is on screen — see `loadActivity` in 30-store.js for what that costs.
 */
(function (window, document) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var ui = TestBase.ui;
  var windows = TestBase.windows;
  var el = util.el;
  var setText = ui.setText;
  var setAttr = ui.setAttr;

  //: The width at which the panel is a column. app.css draws the same line,
  //: and below it the panel is a sheet.
  var COLUMN_QUERY = '(min-width: 1360px)';
  //: Rows each list shows; the runs page has the rest.
  var RUNNING_LIMIT = 8;
  var RECENT_LIMIT = 8;
  //: How often the "3 min ago"s move on their own.
  var CLOCK_MS = 30000;

  var BAR_CLASSES = ui.statusBarClasses;

  /* The day's three series, in the order they are asked about: is it passing,
   * how much ran, how much broke. `point` is one bucket's value, or null for a
   * bucket with nothing to say — no runs, or no test that executed. */
  var TRENDS = [
    {
      key: 'pass',
      label: 'Pass rate',
      total: function (day) { return util.formatPercent(day.counts.pass_rate, 1); },
      point: function (bucket) {
        return typeof bucket.pass_rate === 'number' ? bucket.pass_rate : null;
      },
      describe: function (value) { return util.formatPercent(value, 1) + ' pass rate'; },
      // A fixed scale, as on the overview's pass-rate columns: an hour at 90%
      // is a tenth shorter than one at 100%, whatever else the day did. Zero
      // is drawn — everything failing is the hour most worth seeing.
      percent: true
    },
    {
      key: 'runs',
      label: 'Runs',
      total: function (day) { return util.formatNumber(day.total_runs || 0); },
      point: function (bucket) { return bucket.runs || null; },
      describe: function (value) { return util.formatNumber(value) + ' ' + util.pluralize(value, 'run'); }
    },
    {
      key: 'failed',
      label: 'Failed or errored',
      tone: 'failed',
      total: function (day) {
        return util.formatNumber((day.counts.failed || 0) + (day.counts.error || 0));
      },
      point: function (bucket) { return bucket.runs ? (bucket.failed || 0) : null; },
      describe: function (value) { return util.formatNumber(value) + ' failed or errored'; }
    }
  ];

  /** Shows or hides a node, touching it only when that changes something. */
  function reveal(node, visible) {
    if (node.hidden === visible) { node.hidden = !visible; }
  }

  /* -------------------------------------------------------------- run rows */

  /** What a run is called: its name, or its project's key when it has none. */
  function runTitle(run) {
    return run.name || run.project_key || 'Run';
  }

  /** Where it ran — the line under its name. */
  function runContext(run) {
    var parts = [];
    if (run.branch) { parts.push(run.branch); }
    if (run.environment) { parts.push(run.environment); }
    if (run.test_type && run.test_type !== 'other') { parts.push(run.test_type); }
    return parts.join(' · ');
  }

  /** The row's hover text: everything the row has to abbreviate. */
  function runTip(run) {
    var where = [run.project_key, run.branch, run.environment].filter(Boolean).join(' · ');
    return [runTitle(run), where, ui.countsSentence(run.counts)].filter(Boolean).join('\n');
  }

  function finishedAt(run) {
    var date = util.toDate(run.finished_at || run.started_at);
    return date ? date.getTime() : null;
  }

  /**
   * A list whose rows are keyed by run and patched in place: rows that leave
   * are removed, rows that arrive are made, and only rows out of place are
   * moved — a moved node drops keyboard focus, and with a stable order none
   * moves at all.
   */
  function keyedList(list, make, patch) {
    var rows = Object.create(null);

    function update(runs) {
      var seen = Object.create(null);
      var i;
      for (i = 0; i < runs.length; i++) {
        var key = String(runs[i].id);
        if (!rows[key]) { rows[key] = make(); }
        patch(rows[key], runs[i]);
        seen[key] = true;
      }
      var keys = Object.keys(rows);
      for (i = 0; i < keys.length; i++) {
        if (seen[keys[i]]) { continue; }
        var stale = rows[keys[i]].node;
        if (stale.parentNode) { stale.parentNode.removeChild(stale); }
        delete rows[keys[i]];
      }
      var next = list.firstChild;
      for (i = 0; i < runs.length; i++) {
        var node = rows[String(runs[i].id)].node;
        if (node === next) {
          next = next.nextSibling;
        } else {
          list.insertBefore(node, next);
        }
      }
    }

    function each(fn) {
      var keys = Object.keys(rows);
      for (var i = 0; i < keys.length; i++) { fn(rows[keys[i]]); }
    }

    return { update: update, each: each };
  }

  /* The parts both kinds of row share: a status dot, the status in words for
   * a screen reader, the run's name as a link and when it happened. The link
   * stretches over the whole row in CSS, so the row is the click target while
   * the link's accessible name stays just the name. */
  function rowParts() {
    return {
      dot: el('span', { className: 'arun__dot', attrs: { 'aria-hidden': 'true' } }),
      state: el('span', { className: 'sr-only' }),
      name: el('a', { className: 'arun__name' }),
      time: el('span', { className: 'arun__time' }),
      meta: el('span', { className: 'arun__meta' }),
      run: null
    };
  }

  function patchName(row, run) {
    setText(row.name, runTitle(run));
    setAttr(row.name, 'href', util.buildHash(['runs', run.id]));
    setAttr(row.name, 'title', runTip(run));
    var context = runContext(run);
    setText(row.meta, context);
    reveal(row.meta, !!context);
  }

  function makeLiveRow() {
    var row = rowParts();
    row.bar = el('span', { className: 'arun__bar', attrs: { role: 'img' } });
    row.figure = el('span', { className: 'arun__figure' });
    row.segments = {};
    for (var i = 0; i < BAR_CLASSES.length; i++) {
      var segment = el('span', { className: 'arun__seg', dataset: { status: BAR_CLASSES[i].key } });
      segment.hidden = true;
      row.segments[BAR_CLASSES[i].key] = segment;
      row.bar.appendChild(segment);
    }
    row.node = el('li', { className: 'arun arun--live' }, [
      el('div', { className: 'arun__top' }, [row.dot, row.state, row.name, row.time]),
      row.meta,
      el('div', { className: 'arun__progress' }, [row.bar, row.figure])
    ]);
    return row;
  }

  function patchLive(row, run) {
    var queued = run.status === 'queued';
    row.run = run;
    setAttr(row.dot, 'data-status', queued ? 'queued' : 'running');
    setText(row.state, queued ? 'Queued: ' : 'Running: ');
    patchName(row, run);

    var tally = ui.statusBarTally(run.counts);
    for (var i = 0; i < BAR_CLASSES.length; i++) {
      var value = tally.values[BAR_CLASSES[i].key];
      var segment = row.segments[BAR_CLASSES[i].key];
      reveal(segment, !!value);
      // Each segment grows in proportion to its count: flexbox shares out the
      // width exactly, and flex-grow animates.
      segment.style.flexGrow = String(value);
    }
    row.bar.classList.toggle('arun__bar--empty', !tally.total);
    setAttr(row.bar, 'aria-label', ui.statusBarSentence(tally));

    // How far it has got. A summary does not carry how many tests a run will
    // have — a publisher's `expected_tests` stays in its metadata — so the
    // total is only what has reported. "6 / 6" mid-run would read as done; a
    // fraction is shown only while some of those tests are still going.
    var counts = run.counts;
    if (!counts.total) {
      setText(row.figure, queued ? 'Waiting' : 'Starting');
      setAttr(row.figure, 'title', null);
    } else if (counts.completed < counts.total) {
      setText(row.figure, util.formatNumber(counts.completed) + ' / ' + util.formatNumber(counts.total));
      setAttr(row.figure, 'title', util.formatNumber(counts.completed) + ' of ' +
        util.formatNumber(counts.total) + ' ' + util.pluralize(counts.total, 'test') + ' finished');
    } else {
      setText(row.figure, util.formatNumber(counts.completed) + ' reported');
      setAttr(row.figure, 'title', util.formatNumber(counts.completed) + ' ' +
        util.pluralize(counts.completed, 'result') + ' reported so far');
    }
    tickLive(row);
  }

  function tickLive(row) {
    setText(row.time, row.run.status === 'queued' ? 'queued' : util.timeAgo(row.run.started_at));
  }

  function makeRecentRow() {
    var row = rowParts();
    row.rate = el('span');
    row.duration = el('span');
    row.node = el('li', { className: 'arun' }, [
      el('div', { className: 'arun__top' }, [row.dot, row.state, row.name, row.time]),
      el('div', { className: 'arun__sub' }, [
        row.meta,
        el('span', { className: 'arun__stats' }, [
          el('span', { className: 'sr-only', text: 'Pass rate ' }),
          row.rate,
          row.duration
        ])
      ])
    ]);
    return row;
  }

  function patchRecent(row, run) {
    var status = run.status || 'unknown';
    row.run = run;
    setAttr(row.dot, 'data-status', status);
    setText(row.state, util.statusLabel(status) + ': ');
    patchName(row, run);
    setText(row.rate, util.formatPercent(run.counts.pass_rate, 1));
    setText(row.duration, typeof run.duration_ms === 'number'
      ? ' · ' + util.formatDuration(run.duration_ms)
      : '');
    tickRecent(row);
  }

  function tickRecent(row) {
    setText(row.time, util.timeAgo(row.run.finished_at || row.run.started_at));
  }

  /* ---------------------------------------------------------------- trends */

  function bucketTitle(trend, bucket, value, seconds) {
    var when = windows.bucketLabel(bucket.bucket, seconds);
    if (!bucket.runs) { return when + ' · no runs'; }
    var parts = [when];
    if (value !== null) { parts.push(trend.describe(value)); }
    if (trend.key !== 'runs') {
      parts.push(util.formatNumber(bucket.runs) + ' ' + util.pluralize(bucket.runs, 'run'));
    }
    return parts.join(' · ');
  }

  /** One series as a strip of columns, one per bucket, with its day's total. */
  function trendTile(trend, win) {
    var total = el('span', { className: 'atrend__total' });
    var columns = el('div', { className: 'atrend__cols' });
    var reference = el('span', { className: 'atrend__ref' });
    reference.hidden = true;
    var plot = el('div', { className: 'atrend__plot', attrs: { role: 'img' } }, [columns, reference]);
    var node = el('div', {
      className: 'atrend',
      dataset: trend.tone ? { tone: trend.tone } : null
    }, [
      el('div', { className: 'atrend__head' }, [
        el('span', { className: 'atrend__label', text: trend.label }),
        total
      ]),
      plot
    ]);

    function update(day) {
      var buckets = day.trend || [];
      var seconds = day.trend_bucket_seconds;
      var values = buckets.map(trend.point);
      var low = null;
      var high = null;
      var i;
      for (i = 0; i < values.length; i++) {
        if (values[i] === null) { continue; }
        low = low === null ? values[i] : Math.min(low, values[i]);
        high = high === null ? values[i] : Math.max(high, values[i]);
      }
      var top = trend.percent ? 100 : Math.max(1, high || 0);

      setText(total, trend.total(day));

      // One slot per bucket, reused from update to update so a column that
      // changes grows into its new height rather than being drawn anew. The
      // slot is the full height and carries the hover text: a column two
      // pixels tall is no target to aim a pointer at.
      while (columns.childNodes.length < buckets.length) {
        columns.appendChild(el('span', { className: 'atrend__slot' },
          el('span', { className: 'atrend__col' })));
      }
      while (columns.childNodes.length > buckets.length) {
        columns.removeChild(columns.lastChild);
      }
      for (i = 0; i < buckets.length; i++) {
        var slot = columns.childNodes[i];
        var value = values[i];
        var blank = value === null || (!trend.percent && value <= 0);
        slot.classList.toggle('atrend__slot--blank', blank);
        slot.firstChild.style.height = blank ? '' : ((value / top) * 100).toFixed(1) + '%';
        setAttr(slot, 'title', bucketTitle(trend, buckets[i], value, seconds));
      }

      var rate = trend.percent ? day.counts.pass_rate : null;
      var hasReference = typeof rate === 'number' && isFinite(rate);
      reveal(reference, hasReference);
      if (hasReference) { reference.style.bottom = Math.max(0, Math.min(100, rate)).toFixed(1) + '%'; }

      var words = windows.bucketWords(seconds);
      var sentence = trend.label + ' ' + words.per + ' ' + windows.during(win);
      if (high === null) {
        sentence += ': nothing to show.';
      } else if (trend.percent) {
        sentence += ': lowest ' + util.formatPercent(low, 1) + ', highest ' +
          util.formatPercent(high, 1) + ', ' + util.formatPercent(rate, 1) + ' overall.';
      } else {
        sentence += ': at most ' + trend.describe(high) + ' ' + words.per + '.';
      }
      setAttr(plot, 'aria-label', sentence);
    }

    return { el: node, update: update };
  }

  /* --------------------------------------------------------------- the panel */

  function section(id, label, link) {
    var count = el('span', { className: 'activity__count' });
    count.hidden = true;
    var body = el('div');
    var node = el('section', { className: 'activity__section', attrs: { 'aria-labelledby': id } }, [
      el('div', { className: 'activity__section-head' }, [
        // The space keeps the heading's name "Running 3", not "Running3";
        // as a flex container, the heading does not draw it.
        el('h3', { className: 'activity__label', attrs: { id: id } }, [
          el('span', { text: label }),
          document.createTextNode(' '),
          count
        ]),
        link ? el('a', { className: 'activity__more', attrs: { href: link.href }, text: link.text }) : null
      ]),
      body
    ]);
    return { el: node, count: count, body: body };
  }

  /**
   * Build the panel into `mounts.panel` (the shell's <aside>) and its toggle
   * into `mounts.toggle` (a slot in the header).
   *
   * Returns `{update(state), syncRoute(route), destroy()}`. `update` is for
   * the store's `activity` section only — 90-app.js routes that section here
   * and to no view.
   */
  function create(ctx, mounts) {
    var store = ctx.store;
    var panel = mounts.panel;
    var win = windows.parse(store.ACTIVITY_WINDOW);

    var columnQuery = null;
    try {
      columnQuery = window.matchMedia ? window.matchMedia(COLUMN_QUERY) : null;
    } catch (err) {
      columnQuery = null;
    }

    var sheetOpen = false;
    var shown = false;
    var currentRun = null;
    var clock = null;
    var toggleIcon = null;

    /* ------------------------------------------------------------ toggle */

    var toggle = el('button', {
      className: 'iconbtn activity-toggle',
      attrs: { type: 'button', 'aria-controls': panel.id },
      on: { click: toggleActivity }
    });
    if (mounts.toggle) { util.replace(mounts.toggle, toggle); }

    /* --------------------------------------------------------------- head */

    var head = el('div', { className: 'activity__head' }, [
      el('h2', { className: 'activity__title', text: 'Activity' }),
      el('button', {
        className: 'iconbtn activity__close',
        attrs: { type: 'button', 'aria-label': 'Hide activity', title: 'Hide activity' },
        on: { click: function () { hide(true); } }
      }, ui.icon('close', 16))
    ]);

    /* ------------------------------------------------------------ running */

    var running = section('tb-activity-running', 'Running', null);
    var runningList = el('ul', { className: 'activity__list', attrs: { role: 'list' } });
    var runningNone = el('p', { className: 'activity__note', text: 'Nothing is running right now.' });
    var runningMore = el('a', { className: 'activity__overflow', attrs: { href: '#/runs' } });
    util.appendChild(running.body, [runningList, runningNone, runningMore]);
    var liveRows = keyedList(runningList, makeLiveRow, patchLive);

    /* ------------------------------------------------------------- recent */

    var recent = section('tb-activity-recent', 'Recent runs', { href: '#/runs', text: 'All runs' });
    var recentList = el('ul', { className: 'activity__list', attrs: { role: 'list' } });
    var recentNone = el('p', {
      className: 'activity__note',
      text: 'No runs yet. One appears here the moment a publisher reports it.'
    });
    util.appendChild(recent.body, [recentList, recentNone]);
    var recentRows = keyedList(recentList, makeRecentRow, patchRecent);

    /* ---------------------------------------------------------------- day */

    var day = section('tb-activity-day', windows.title(win), {
      href: util.buildHash(['overview'], { window: store.ACTIVITY_WINDOW }),
      text: 'Overview'
    });
    var tiles = TRENDS.map(function (trend) { return trendTile(trend, win); });
    var tileList = el('div', { className: 'atrends' }, tiles.map(function (tile) { return tile.el; }));
    var axis = el('div', { className: 'atrend__axis', attrs: { 'aria-hidden': 'true' } }, [
      el('span', { text: win.kind === 'length' ? win.length.count + ' ago' : '' }),
      el('span', { text: 'now' })
    ]);
    var dayNone = el('p', {
      className: 'activity__note',
      text: 'Nothing ran ' + windows.during(win) + '.'
    });
    util.appendChild(day.body, [tileList, axis, dayNone]);

    /* --------------------------------------------------------------- body */

    var loading = el('div', { className: 'activity__loading' }, ui.skeleton('row', 5));
    var failureText = el('p', { className: 'activity__note' });
    var failure = el('div', { className: 'activity__failure' }, [
      failureText,
      el('button', {
        className: 'btn btn--sm',
        attrs: { type: 'button' },
        on: { click: function () { store.retryActivity(); } }
      }, [ui.icon('refresh', 14), el('span', { text: 'Try again' })])
    ]);
    failure.hidden = true;
    var content = el('div', {}, [running.el, recent.el, day.el]);
    content.hidden = true;

    // Focusable by script, so a sheet opened from the keyboard can take the
    // reader into it; not a tab stop of its own.
    panel.setAttribute('tabindex', '-1');
    util.replace(panel, [head, el('div', { className: 'activity__body' }, [loading, failure, content])]);

    /* ------------------------------------------------------------- render */

    function render(state) {
      var snapshot = state.activity;
      var error = state.errors.activity;
      reveal(loading, !snapshot && !error);
      reveal(failure, !snapshot && !!error);
      reveal(content, !!snapshot);
      if (!snapshot) {
        // A refresh that fails over data already drawn keeps the data: the
        // header's connection pill is what says the server went away.
        if (error) {
          setText(failureText, 'Activity did not load. ' + (error.message || ''));
        }
        return;
      }

      var live = snapshot.live_runs || [];
      liveRows.update(live.slice(0, RUNNING_LIMIT));
      reveal(runningList, live.length > 0);
      reveal(runningNone, live.length === 0);
      setText(running.count, live.length ? util.formatNumber(live.length) : '');
      reveal(running.count, live.length > 0);
      var overflow = live.length - RUNNING_LIMIT;
      reveal(runningMore, overflow > 0);
      if (overflow > 0) {
        setText(runningMore, 'and ' + util.formatNumber(overflow) + ' more running');
      }

      // The newest runs by start, finished ones only, with the one that
      // finished last on top: a long run that just ended is news.
      var finished = (snapshot.recent_runs || []).filter(function (run) { return !run.is_live; });
      finished = util.sortBy(finished, finishedAt, 'desc').slice(0, RECENT_LIMIT);
      recentRows.update(finished);
      reveal(recentList, finished.length > 0);
      reveal(recentNone, finished.length === 0);

      var ran = (snapshot.total_runs || 0) > 0;
      reveal(tileList, ran);
      reveal(axis, ran);
      reveal(dayNone, !ran);
      if (ran) {
        for (var i = 0; i < tiles.length; i++) { tiles[i].update(snapshot); }
      }

      markCurrent();
    }

    /* The run on screen, if it is in the panel, is marked as the page. */
    function markRow(row) {
      var current = currentRun !== null && String(row.run.id) === currentRun;
      row.node.classList.toggle('arun--current', current);
      setAttr(row.name, 'aria-current', current ? 'page' : null);
    }

    function markCurrent() {
      liveRows.each(markRow);
      recentRows.each(markRow);
    }

    function syncRoute(route) {
      currentRun = route && route.name === 'run' && route.params.runId
        ? String(route.params.runId)
        : null;
      markCurrent();
    }

    /* -------------------------------------------------------------- clock */

    function tick() {
      liveRows.each(tickLive);
      recentRows.each(tickRecent);
    }

    function startClock() {
      if (clock || document.hidden) { return; }
      clock = window.setInterval(tick, CLOCK_MS);
    }

    function stopClock() {
      if (!clock) { return; }
      window.clearInterval(clock);
      clock = null;
    }

    function onVisibility() {
      if (document.hidden) {
        stopClock();
      } else if (shown) {
        tick();
        startClock();
      }
    }

    /* --------------------------------------------------------- visibility */

    function isColumn() {
      return !columnQuery || columnQuery.matches;
    }

    function visible() {
      return isColumn() ? !util.activity.hidden() : sheetOpen;
    }

    function sync() {
      var next = visible();
      var label = next ? 'Hide activity' : 'Show activity';
      setAttr(toggle, 'aria-expanded', String(next));
      setAttr(toggle, 'aria-label', label);
      setAttr(toggle, 'title', label);
      var icon = next ? 'panelhide' : 'panelshow';
      if (icon !== toggleIcon) {
        util.replace(toggle, ui.icon(icon, 18));
        toggleIcon = icon;
      }
      if (next === shown) { return; }
      shown = next;
      store.setActivity(shown);
      if (shown) {
        render(store.state);
        startClock();
      } else {
        stopClock();
      }
    }

    function toggleActivity() {
      if (isColumn()) {
        // The preference's listeners include `sync`.
        util.activity.toggle();
      } else {
        setSheet(!sheetOpen, { focus: true });
      }
    }

    function hide(restoreFocus) {
      if (isColumn()) {
        util.activity.set(true);
      } else {
        setSheet(false);
      }
      // The button that was pressed has just gone with the panel.
      if (restoreFocus && toggle.parentNode) { toggle.focus(); }
    }

    function setSheet(open, options) {
      if (sheetOpen === open) { return; }
      sheetOpen = open;
      if (open) {
        panel.setAttribute('data-sheet', 'open');
        document.addEventListener('mousedown', onOutside);
        document.addEventListener('keydown', onKey);
      } else {
        panel.removeAttribute('data-sheet');
        document.removeEventListener('mousedown', onOutside);
        document.removeEventListener('keydown', onKey);
      }
      sync();
      if (open && options && options.focus) { panel.focus(); }
    }

    function onOutside(event) {
      if (panel.contains(event.target) || toggle.contains(event.target)) { return; }
      setSheet(false);
    }

    function onKey(event) {
      if (event.key !== 'Escape' || event.defaultPrevented) { return; }
      setSheet(false);
      if (toggle.parentNode) { toggle.focus(); }
    }

    // A link followed from the sheet should show its page, not the sheet.
    function onHash() {
      if (sheetOpen) { setSheet(false); }
    }

    // A sheet belongs to the narrow layout it was opened in; at the column
    // width, the remembered preference decides again.
    function onMode() {
      if (isColumn() && sheetOpen) {
        setSheet(false);
      } else {
        sync();
      }
    }

    var stopListening = util.activity.onChange(sync);
    window.addEventListener('hashchange', onHash);
    document.addEventListener('visibilitychange', onVisibility);
    if (columnQuery) {
      if (columnQuery.addEventListener) {
        columnQuery.addEventListener('change', onMode);
      } else if (columnQuery.addListener) {
        columnQuery.addListener(onMode);
      }
    }
    sync();

    return {
      update: function (state) {
        // Hidden, it is drawn when it is next shown, from the state as it is then.
        if (shown) { render(state); }
      },
      syncRoute: syncRoute,
      destroy: function () {
        stopClock();
        setSheet(false);
        stopListening();
        window.removeEventListener('hashchange', onHash);
        document.removeEventListener('visibilitychange', onVisibility);
        if (columnQuery) {
          if (columnQuery.removeEventListener) {
            columnQuery.removeEventListener('change', onMode);
          } else if (columnQuery.removeListener) {
            columnQuery.removeListener(onMode);
          }
        }
        store.setActivity(false);
      }
    };
  }

  TestBase.activity = { create: create, COLUMN_QUERY: COLUMN_QUERY };
})(window, document);
