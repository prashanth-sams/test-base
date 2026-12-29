/* Test Base — the store: one state object, one place that talks to the provider.
 *
 * Views never call `fetch`, never call the provider and never keep their own
 * copy of anything (ADR-0001 D1). They read `store.state` and re-render when
 * the store says a section changed — so a view is a pure function of state, and
 * the transport underneath it is somebody else's problem.
 *
 * The URL is the source of truth for filters. `#/runs?team=payments&page=2` is
 * not a side effect of the filter bar — it *is* the filter bar's state, which
 * is why a filtered view can be linked to, bookmarked and reloaded, and why the
 * back button does the obvious thing.
 *
 * Two details worth keeping:
 *
 *  - Every load carries a token. A slow overview request that lands after the
 *    user has already navigated to a run must not repaint the run page with
 *    stale data, and "the last response wins" is wrong when responses can
 *    overtake each other.
 *  - A live change notification is scoped. Events for run X do not reload the
 *    run page for Y; a `resync` reloads whatever is on screen, because after a
 *    resync we know nothing.
 */
(function (window) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var windows = TestBase.windows;

  //: Filter keys that survive navigation between views. `window` is a length
  //: (`6h`, `30d`) or a range (`FROM..TO`) — see 05-windows.js.
  var FILTER_KEYS = [
    'project', 'team', 'component', 'test_type', 'environment', 'branch',
    'status', 'q', 'window'
  ];
  var DEFAULT_WINDOW = windows.DEFAULT_KEY;
  var DEFAULT_PAGE_SIZE = 25;

  /* The overview's live timeline looks back over one of these. Each is about
   * sixty slots wide — `bin` is one slot, the time a bar stands for — and
   * `tick` is how far apart the clock labels sit. The span rides in the URL as
   * `span`, like a filter, so a timeline left on a wall screen survives a
   * reload; unlike a filter it narrows only the timeline. */
  var TIMELINE_SPANS = {
    '15m': { key: '15m', label: '15 minutes', ms: 15 * 60000, bin: 15000, tick: 3 * 60000 },
    '1h': { key: '1h', label: 'hour', ms: 3600000, bin: 60000, tick: 10 * 60000 },
    '6h': { key: '6h', label: '6 hours', ms: 6 * 3600000, bin: 5 * 60000, tick: 3600000 },
    '24h': { key: '24h', label: '24 hours', ms: 24 * 3600000, bin: 30 * 60000, tick: 3 * 3600000 }
  };
  var DEFAULT_TIMELINE_SPAN = '1h';
  //: The most runs one timeline load asks for — the API's own page ceiling.
  var TIMELINE_LIMIT = 500;

  /* The routes that read the same thing: the portfolio overview plus the most
   * recent finished runs, in full. Analytics asks that dataset why the suite
   * fails; suites, metrics, screenshots, logs and coverage ask it what ran,
   * what it cost and what it left behind. One loader, one cache, one loading
   * state — seven pages that would otherwise each fetch the same five runs.
   *
   * `steps` is in the list because it is honest about being empty: it says how
   * many runs it looked through before finding no step data, and that sentence
   * needs the same runs as everything else. */
  var DETAIL_ROUTES = {
    analytics: true,
    suites: true,
    metrics: true,
    steps: true,
    screenshots: true,
    logs: true,
    coverage: true
  };

  function create(provider) {
    var bus = util.emitter();
    var tokens = {
      overview: 0, runs: 0, run: 0, test: 0, analytics: 0, facets: 0, timeline: 0,
      failures: 0, failure: 0, activity: 0
    };

    var state = {
      providerKind: provider.kind,
      capabilities: provider.capabilities,
      status: provider.status,
      statusDetail: null,
      meta: provider.meta || null,
      route: { name: 'overview', params: {}, query: {} },
      filters: {},
      facets: null,
      overview: null,
      runs: null,
      run: null,
      // The run's quality-gate verdict, loaded with the run (see loadRun), and
      // the error when it did not load — a server too old to have gates says
      // so with a 404, and the run page simply has no gate card.
      runGate: null,
      runGateError: null,
      // Who opened, published to and finished the run, and who last changed
      // its project's gate — read from the audit log (ADR-0006 D6). Null when
      // the server is older than the log or the read failed: no line, no error.
      runHistory: null,
      gateHistory: null,
      failureHistory: null,
      // Who the server thinks is asking, and what it may do (GET /me,
      // ADR-0006 D9). Null until it answers, or against a server too old to.
      me: null,
      test: null,
      analytics: null,
      timeline: null,
      failures: null,
      failure: null,
      // The activity panel's last day (see loadActivity). Not a page's data:
      // it is beside every page, and no view reads it.
      activity: null,
      lastUpdated: null,
      loading: {
        overview: false, runs: false, run: false, test: false, analytics: false, timeline: false,
        failures: false, failure: false, activity: false
      },
      errors: {
        overview: null, runs: null, run: null, test: null, analytics: null, timeline: null,
        failures: null, failure: null, activity: null
      }
    };

    function emit(section) {
      bus.emit('update', { section: section, state: state });
    }

    function touch() {
      state.lastUpdated = new Date().toISOString();
    }

    /* ------------------------------------------------------------ routing */

    function filtersFromQuery(query) {
      var filters = {};
      for (var i = 0; i < FILTER_KEYS.length; i++) {
        var key = FILTER_KEYS[i];
        if (query[key] !== undefined && query[key] !== '') { filters[key] = query[key]; }
      }
      // Always set, and always one the API will take: a link from before
      // `window` existed (`window_days=7`) opens as `7d`, and a hand-edited
      // range the server would refuse opens as the default instead.
      filters.window = windows.fromQuery(query).value;
      return filters;
    }

    function parseRoute(hash) {
      var parsed = util.parseHash(hash);
      var segments = parsed.segments;
      var head = segments[0] || 'overview';
      if (head === 'runs' && segments[1]) {
        return { name: 'run', params: { runId: segments[1] }, query: parsed.query };
      }
      if (head === 'runs') {
        return { name: 'runs', params: {}, query: parsed.query };
      }
      if (head === 'tests' && segments[1]) {
        return { name: 'test', params: { testId: segments[1] }, query: parsed.query };
      }
      if (head === 'tests') {
        return { name: 'runs', params: {}, query: parsed.query };
      }
      if (head === 'failures' && segments[1]) {
        return { name: 'failure', params: { fingerprint: segments[1] }, query: parsed.query };
      }
      if (head === 'failures') {
        return { name: 'failures', params: {}, query: parsed.query };
      }
      if (DETAIL_ROUTES[head]) {
        return { name: head, params: {}, query: parsed.query };
      }
      if (head === 'settings') {
        return { name: 'settings', params: {}, query: parsed.query };
      }
      if (head === 'help') {
        return { name: 'help', params: { section: segments[1] || null }, query: parsed.query };
      }
      return { name: 'overview', params: {}, query: parsed.query };
    }

    function applyRoute(hash) {
      var route = parseRoute(hash);
      var previous = state.route;
      state.route = route;
      state.filters = filtersFromQuery(route.query);
      emit('route');

      var sameView = previous.name === route.name &&
        previous.params.runId === route.params.runId &&
        previous.params.testId === route.params.testId &&
        previous.params.fingerprint === route.params.fingerprint;

      if (route.name === 'overview') {
        loadOverview();
        loadTimeline();
      } else if (DETAIL_ROUTES[route.name]) {
        loadRunDetails();
      } else if (route.name === 'runs') {
        loadRuns();
      } else if (route.name === 'run') {
        loadRun(route.params.runId, { keepPrevious: sameView });
      } else if (route.name === 'test') {
        loadTest(route.params.testId, { keepPrevious: sameView });
      } else if (route.name === 'failures') {
        loadFailures();
      } else if (route.name === 'failure') {
        loadFailure(route.params.fingerprint, { keepPrevious: sameView });
      }
      return route;
    }

    /**
     * Build a hash for the current view with `patch` applied to its query.
     * A value of null removes the key — which is how "All teams" clears a
     * filter rather than adding `team=`.
     */
    function hashWith(patch, options) {
      var route = (options && options.route) || state.route;
      var query = {};
      var keys = Object.keys(route.query || {});
      var i;
      for (i = 0; i < keys.length; i++) { query[keys[i]] = route.query[keys[i]]; }
      var patchKeys = Object.keys(patch || {});
      for (i = 0; i < patchKeys.length; i++) {
        var value = patch[patchKeys[i]];
        if (value === null || value === undefined || value === '') {
          delete query[patchKeys[i]];
        } else {
          query[patchKeys[i]] = value;
        }
      }
      // `window` replaces the old key; a link that still carries it would
      // otherwise keep a second, contradicting window in the URL.
      if (patch && Object.prototype.hasOwnProperty.call(patch, 'window')) {
        delete query.window_days;
      }
      var segments;
      if (options && options.segments) {
        segments = options.segments;
      } else if (route.name === 'run') {
        segments = ['runs', route.params.runId];
      } else if (route.name === 'test') {
        segments = ['tests', route.params.testId];
      } else if (route.name === 'runs') {
        segments = ['runs'];
      } else if (route.name === 'failure') {
        segments = ['failures', route.params.fingerprint];
      } else if (route.name === 'failures') {
        segments = ['failures'];
      } else if (DETAIL_ROUTES[route.name]) {
        segments = [route.name];
      } else {
        segments = ['overview'];
      }
      return util.buildHash(segments, query);
    }

    /* -------------------------------------------------------------- loads */

    function begin(section) {
      tokens[section] += 1;
      state.loading[section] = true;
      state.errors[section] = null;
      emit(section);
      return tokens[section];
    }

    function settle(section, token, error) {
      if (token !== tokens[section]) { return false; }
      state.loading[section] = false;
      state.errors[section] = error || null;
      if (!error) { touch(); }
      emit(section);
      return true;
    }

    function loadFacets() {
      var token = ++tokens.facets;
      return provider.getFacets().then(function (facets) {
        if (token !== tokens.facets) { return; }
        state.facets = facets;
        emit('facets');
      }, function (error) {
        util.reportError('facets unavailable', error);
      });
    }

    function loadOverview() {
      var token = begin('overview');
      return provider.getOverview(state.filters).then(function (overview) {
        if (token !== tokens.overview) { return; }
        state.overview = overview;
        settle('overview', token, null);
      }, function (error) {
        settle('overview', token, error);
      });
    }

    function timelineSpan() {
      var key = state.route.query && state.route.query.span;
      return TIMELINE_SPANS[key] || TIMELINE_SPANS[DEFAULT_TIMELINE_SPAN];
    }

    /**
     * The runs the overview's live timeline draws: every run that started
     * inside its span, under the same facet filters as the rest of the page.
     *
     * Its own section rather than part of the overview, for two reasons. The
     * overview has to stay cheap enough to poll, and a day of runs is not.
     * And the timeline is redrawn without the rest of the page: a live event
     * moves its bars, and nothing else on the page should flicker for it.
     */
    function loadTimeline() {
      var token = begin('timeline');
      var span = timelineSpan();
      var filters = {};
      var keys = Object.keys(state.filters);
      for (var i = 0; i < keys.length; i++) { filters[keys[i]] = state.filters[keys[i]]; }
      // The span is the timeline's window; the page's `window` is not.
      delete filters.window;
      // One slot of slack at the far end, so the bar sliding off the left edge
      // is still drawn while it goes.
      filters.since = new Date(Date.now() - span.ms - span.bin).toISOString();
      filters.limit = TIMELINE_LIMIT;
      return provider.listRuns(filters).then(function (result) {
        if (token !== tokens.timeline) { return; }
        var runs = result.runs || [];
        state.timeline = {
          span: span.key,
          runs: runs,
          truncated: typeof result.total === 'number' && result.total > runs.length
        };
        settle('timeline', token, null);
      }, function (error) {
        settle('timeline', token, error);
      });
    }

    function loadRuns() {
      var token = begin('runs');
      var query = state.route.query || {};
      var limit = Math.max(1, Number(query.limit) || DEFAULT_PAGE_SIZE);
      var page = Math.max(1, Number(query.page) || 1);
      var filters = {};
      var keys = Object.keys(state.filters);
      for (var i = 0; i < keys.length; i++) { filters[keys[i]] = state.filters[keys[i]]; }
      // The run list is paged, not windowed: it is every run, newest first,
      // and the portfolio pages' `window` does not narrow it. Passing it
      // through would leave the URL claiming a narrowing this page never
      // shows, so it stays behind.
      delete filters.window;
      filters.limit = limit;
      filters.offset = (page - 1) * limit;
      filters.sort = query.sort || 'started_at';
      filters.dir = query.dir || 'desc';

      return provider.listRuns(filters).then(function (result) {
        if (token !== tokens.runs) { return; }
        state.runs = {
          runs: result.runs || [],
          total: result.total || 0,
          page: page,
          limit: limit,
          offset: filters.offset,
          exact: result.exact !== false,
          // 'all' when the provider ordered the whole result set, 'page' when it
          // could only order the rows it was handed. The view says which.
          sorted: result.sorted || 'all',
          sort: filters.sort,
          dir: filters.dir
        };
        settle('runs', token, null);
      }, function (error) {
        settle('runs', token, error);
      });
    }

    function loadRun(runId, options) {
      if (!runId) { return Promise.resolve(); }
      var token = begin('run');
      if (!options || !options.keepPrevious) {
        state.run = null;
        state.runGate = null;
        state.runGateError = null;
        state.runHistory = null;
        state.gateHistory = null;
      }
      // Asked for beside the run, never instead of it: a gate that cannot be
      // evaluated costs the page its gate card, not the run. Everything lands
      // in one update, so the page is drawn once rather than redrawn per card.
      var gate = provider.getRunGate
        ? provider.getRunGate(runId).then(function (verdict) {
          return history('gates', verdict && verdict.project_key).then(function (entries) {
            return { verdict: verdict, error: null, history: entries };
          });
        }, function (error) {
          return { verdict: null, error: error, history: null };
        })
        : Promise.resolve({ verdict: null, error: null, history: null });
      return Promise.all([provider.getRun(runId), gate, history('runs', runId)]).then(function (results) {
        if (token !== tokens.run) { return; }
        state.run = results[0];
        state.runGate = results[1].verdict;
        state.runGateError = results[1].error;
        state.gateHistory = results[1].history;
        state.runHistory = results[2];
        settle('run', token, null);
      }, function (error) {
        if (token === tokens.run) {
          state.run = null;
          state.runGate = null;
          state.runGateError = null;
          state.runHistory = null;
          state.gateHistory = null;
        }
        settle('run', token, error);
      });
    }

    /* ----------------------------------------------------------- access */

    //: Which roles each role includes — test_base.domain.access._IMPLIES.
    var IMPLIES = {
      read: ['read'],
      publish: ['publish', 'read'],
      triage: ['triage', 'read'],
      maintain: ['maintain', 'triage', 'read'],
      admin: ['read', 'publish', 'triage', 'maintain', 'admin']
    };

    /** test_base.domain.access.project_matches, verbatim. */
    function patternMatches(pattern, project) {
      if (pattern === '*') { return true; }
      if (project === null || project === undefined) { return false; }
      if (pattern.charAt(pattern.length - 1) === '*') {
        return project.indexOf(pattern.slice(0, -1)) === 0;
      }
      return project === pattern;
    }

    /**
     * Whether the caller may do something needing `role` on `project`:
     * test_base.domain.access.authorize, transcribed. Null while the server has
     * not said who is asking — a view then shows its form and lets the server
     * decide, as it did before /me existed.
     */
    function can(role, project) {
      if (!state.me) { return null; }
      var grants = state.me.grants || [];
      for (var i = 0; i < grants.length; i++) {
        var grant = grants[i];
        var includes = IMPLIES[grant.role] || [];
        if (includes.indexOf(role) === -1) { continue; }
        if (grant.role === 'admin' || project === undefined || project === null) { return true; }
        if (patternMatches(grant.project, project)) { return true; }
      }
      return false;
    }

    function loadMe() {
      if (!provider.getMe) { return Promise.resolve(null); }
      return provider.getMe().then(function (me) {
        state.me = me || null;
        emit('me');
        return state.me;
      }, function () {
        state.me = null;
        emit('me');
        return null;
      });
    }

    /* The audit entries about one run, failure group or gate, or null. Never
     * rejects: history is a line on a page, and a server too old to keep it, or
     * a read that fails, must cost the page that line and nothing else. */
    function history(kind, id) {
      if (!id || !provider.getHistory) { return Promise.resolve(null); }
      return provider.getHistory(kind, id).then(function (page) {
        return (page && page.entries) || [];
      }, function () { return null; });
    }

    function loadTest(testId, options) {
      if (!testId) { return Promise.resolve(); }
      var token = begin('test');
      if (!options || !options.keepPrevious) { state.test = null; }
      return provider.getTest(testId).then(function (detail) {
        if (token !== tokens.test) { return; }
        state.test = detail;
        settle('test', token, null);
      }, function (error) {
        if (token === tokens.test) { state.test = null; }
        settle('test', token, error);
      });
    }

    /* ----------------------------------------------------------- failures */

    //: Failure groups per page. Enough to see a week's distinct failures at
    //: once; a list longer than this is a backlog, and it pages.
    var FAILURE_PAGE_SIZE = 50;

    /**
     * The portfolio filters as the failures API takes them: the facets as they
     * are, and the window as the instants it stands for — the same bounds the
     * detail pages read their runs with, so a group's counts and the rest of
     * the dashboard describe the same runs.
     */
    function windowedFilters() {
      var filters = {};
      var keys = Object.keys(state.filters);
      for (var i = 0; i < keys.length; i++) { filters[keys[i]] = state.filters[keys[i]]; }
      var span = windows.bounds(windows.parse(state.filters.window));
      delete filters.window;
      filters.since = new Date(span.start).toISOString();
      if (span.fixedEnd) { filters.until = new Date(span.end).toISOString(); }
      return filters;
    }

    function loadFailures() {
      var token = begin('failures');
      var query = state.route.query || {};
      var page = Math.max(1, Number(query.page) || 1);
      var options = {
        triage: query.triage || null,
        q: query.search || null,
        sort: query.sort === 'occurrences' ? 'occurrences' : 'recent',
        limit: FAILURE_PAGE_SIZE,
        offset: (page - 1) * FAILURE_PAGE_SIZE
      };
      return provider.listFailures(windowedFilters(), options).then(function (result) {
        if (token !== tokens.failures) { return; }
        state.failures = {
          groups: result.groups || [],
          total: result.total || 0,
          page: page,
          limit: FAILURE_PAGE_SIZE,
          triage: options.triage,
          sort: options.sort,
          search: options.q
        };
        settle('failures', token, null);
      }, function (error) {
        settle('failures', token, error);
      });
    }

    function loadFailure(fingerprint, options) {
      if (!fingerprint) { return Promise.resolve(); }
      var token = begin('failure');
      if (!options || !options.keepPrevious) {
        state.failure = null;
        state.failureHistory = null;
      }
      var read = provider.getFailure(fingerprint, windowedFilters());
      return Promise.all([read, history('failures', fingerprint)]).then(function (results) {
        if (token !== tokens.failure) { return; }
        state.failure = results[0];
        state.failureHistory = results[1];
        settle('failure', token, null);
      }, function (error) {
        if (token === tokens.failure) {
          state.failure = null;
          state.failureHistory = null;
        }
        settle('failure', token, error);
      });
    }

    /**
     * Record a verdict, then read the group back rather than patching it in
     * place: whether it now counts as regressed depends on the window, and
     * only the server knows both.
     */
    function triageFailure(fingerprint, changes) {
      return provider.triageFailure(fingerprint, changes).then(function (group) {
        if (state.route.name === 'failure' && state.route.params.fingerprint === fingerprint) {
          loadFailure(fingerprint, { keepPrevious: true });
        }
        return group;
      });
    }

    //: How many finished runs the detail pages read in full. Five is the
    //: number at which "what keeps breaking" stops being one run's luck, and
    //: it is also the point past which a live server is being asked for real
    //: work to draw one page. The API answers them in parallel.
    var ANALYTICS_RUNS = 5;

    /**
     * The detail pages read the portfolio overview and the newest finished
     * runs that match the filters, in full.
     *
     * In full is the point: failure taxonomy, suite hotspots, ownership and the
     * slowest tests all need every attempt of every test, and no summary
     * carries those. Five runs rather than the window's worth of them, because
     * the questions this page answers are about what the suite is doing *now*
     * and the cost of asking is one payload per run.
     *
     * Live runs are skipped deliberately: half a run's failures classified as
     * if they were all of them is a wrong answer, not a partial one.
     */
    function analyticsRunsFrom(candidates) {
      var chosen = [];
      for (var i = 0; i < candidates.length && chosen.length < ANALYTICS_RUNS; i++) {
        if (candidates[i].is_live || !candidates[i].finished_at) { continue; }
        chosen.push(candidates[i]);
      }
      return chosen;
    }

    /**
     * Finished runs do not change. Their details are immutable once the run has
     * ended, which is what makes them safe to keep — and what turns a live
     * update on this page from five requests into none. A resync empties it,
     * because after a resync we know nothing, including whether those runs
     * still exist.
     */
    var analyticsCache = {};
    var ANALYTICS_CACHE_MAX = 20;

    function cacheRun(detail) {
      var keys = Object.keys(analyticsCache);
      if (keys.length >= ANALYTICS_CACHE_MAX) { delete analyticsCache[keys[0]]; }
      analyticsCache[String(detail.run.id)] = detail;
      return detail;
    }

    //: How many of the window's newest runs to look through for five finished
    //: ones — the same twenty the overview's `recent_runs` carries.
    var WINDOW_CANDIDATES = 20;

    /**
     * The newest runs inside the window, to choose the detail pages' runs from.
     *
     * Not the overview's `recent_runs`: those are the newest runs *regardless*
     * of the window — right for the overview's own "recent runs", which should
     * not go blank on a quiet afternoon, and wrong here, where a one-hour
     * window drew its suites from runs five hours old and every window drew
     * the same five. An overview the browser narrowed (any filter set) already
     * fetched its runs inside the window; otherwise they are asked for here,
     * by start time, as every other window in the dashboard is.
     */
    function runsInWindow(overview) {
      if (overview && overview.derived) {
        return Promise.resolve(overview.recent_runs || []);
      }
      var span = windows.bounds(windows.parse(state.filters.window));
      var filters = { limit: WINDOW_CANDIDATES, since: new Date(span.start).toISOString() };
      if (span.fixedEnd) { filters.until = new Date(span.end).toISOString(); }
      return provider.listRuns(filters).then(function (page) { return (page && page.runs) || []; });
    }

    function loadRunDetails() {
      // The analytics section owns the loading state for the whole page: the
      // overview it fetches is a dependency of this view, not a second view
      // loading beside it, and two spinners for one page is one too many.
      var token = begin('analytics');
      return provider.getOverview(state.filters).then(function (overview) {
        if (token !== tokens.analytics) { return null; }
        state.overview = overview;
        emit('overview');
        return runsInWindow(overview);
      }).then(function (candidates) {
        if (candidates === null || token !== tokens.analytics) { return null; }
        var summaries = analyticsRunsFrom(candidates);
        if (!summaries.length) {
          state.analytics = { summaries: [], runs: [], partial: false };
          settle('analytics', token, null);
          return null;
        }
        // One run that will not load must not cost the reader the other four,
        // so every fetch resolves — to the detail, or to null — and the page
        // says how many it is drawing.
        return Promise.all(summaries.map(function (summary) {
          var cached = analyticsCache[String(summary.id)];
          if (cached) { return Promise.resolve(cached); }
          return provider.getRun(summary.id).then(cacheRun, function (error) {
            util.reportError('run ' + summary.id + ' did not load for analytics', error);
            return null;
          });
        })).then(function (details) {
          if (token !== tokens.analytics) { return null; }
          var loaded = details.filter(Boolean);
          state.analytics = {
            summaries: summaries,
            runs: loaded,
            partial: loaded.length !== summaries.length
          };
          settle('analytics', token, loaded.length ? null : {
            message: 'None of the recent runs could be loaded.',
            code: 'analytics_unavailable'
          });
          return null;
        });
      }, function (error) {
        settle('analytics', token, error);
        return null;
      });
    }

    /* ----------------------------------------------------------- activity */

    /* The activity panel — what is running, what just ran, how the last day
     * has gone — sits beside every page, so it reads its own data rather than
     * borrowing a page's: a page's window and filters are the reader's
     * question about that page, and the panel answering it too would make the
     * panel change every time a filter did.
     *
     * It is one overview of the last 24 hours. That endpoint already carries
     * the live runs, the newest runs and an hourly trend, it is built to be
     * asked for on every live change, and the server computes it once per
     * change however many dashboards ask (test_base.service.coalesce). And it
     * is asked for only while the panel is on screen: a reader who hid it
     * costs the server nothing for it. */
    var ACTIVITY_WINDOW = '24h';
    var activityOn = false;
    var started = false;

    function loadActivity() {
      var token = ++tokens.activity;
      state.loading.activity = true;
      return provider.getOverview({ window: ACTIVITY_WINDOW }).then(function (overview) {
        if (token !== tokens.activity) { return; }
        state.activity = overview;
        state.loading.activity = false;
        state.errors.activity = null;
        // No `touch()`: "Updated" in the header is about the page, and the
        // panel refreshing beside a page that did not is not the page updating.
        emit('activity');
      }, function (error) {
        if (token !== tokens.activity) { return; }
        state.loading.activity = false;
        state.errors.activity = error;
        emit('activity');
      });
    }

    /** The panel says whether it is on screen; while it is not, nothing loads. */
    function setActivity(on) {
      var next = !!on;
      if (next === activityOn) { return; }
      activityOn = next;
      // Shown again after a while out of sight: what it last drew is stale.
      if (activityOn && started) { refresh('activity'); }
    }

    function reloadCurrent() {
      var route = state.route;
      if (route.name === 'overview') { return Promise.all([loadOverview(), loadTimeline()]); }
      if (DETAIL_ROUTES[route.name]) { return loadRunDetails(); }
      if (route.name === 'runs') { return loadRuns(); }
      if (route.name === 'run') { return loadRun(route.params.runId, { keepPrevious: true }); }
      if (route.name === 'test') { return loadTest(route.params.testId, { keepPrevious: true }); }
      if (route.name === 'failures') { return loadFailures(); }
      if (route.name === 'failure') {
        return loadFailure(route.params.fingerprint, { keepPrevious: true });
      }
      return Promise.resolve();
    }

    /* ------------------------------------------------------- live updates */

    /* A live change reloads what is on screen — one request per section at a
     * time. While results stream in, changes arrive every second or two, and a
     * load is not guaranteed to finish in that time: firing a fresh one per
     * change piled requests up faster than they completed, until the browser's
     * queue and the server's workers were both full and the page reported a
     * 20-second timeout. Now a change that lands mid-load queues exactly one
     * more load, read from the page as it is when that load starts. */
    var inFlight = {};
    var queued = {};

    var LIVE_LOADERS = {
      overview: function () { return loadOverview(); },
      timeline: function () { return loadTimeline(); },
      analytics: function () { return loadRunDetails(); },
      runs: function () { return loadRuns(); },
      run: function () { return loadRun(state.route.params.runId, { keepPrevious: true }); },
      test: function () { return loadTest(state.route.params.testId, { keepPrevious: true }); },
      failures: function () { return loadFailures(); },
      failure: function () {
        return loadFailure(state.route.params.fingerprint, { keepPrevious: true });
      },
      activity: function () { return loadActivity(); }
    };

    /** The sections a live change reloads on this route. */
    function liveSections(route) {
      var sections = [];
      if (route.name === 'overview') {
        sections = ['overview', 'timeline'];
      } else if (DETAIL_ROUTES[route.name]) {
        sections = ['analytics'];
      } else if (route.name === 'runs' || route.name === 'run' || route.name === 'test' ||
          route.name === 'failures' || route.name === 'failure') {
        sections = [route.name];
      }
      // Beside every route, for as long as it is on screen.
      if (activityOn) { sections.push('activity'); }
      return sections;
    }

    function refresh(section) {
      if (inFlight[section]) {
        queued[section] = true;
        return;
      }
      inFlight[section] = true;
      var done = function () {
        inFlight[section] = false;
        if (!queued[section]) { return; }
        queued[section] = false;
        // Only if the page still shows it: a change that arrived while the
        // overview loaded means nothing to a reader who has since opened a run.
        if (liveSections(state.route).indexOf(section) >= 0) { refresh(section); }
      };
      var pending = null;
      try {
        pending = LIVE_LOADERS[section]();
      } catch (err) {
        util.reportError('live reload of ' + section + ' failed', err);
      }
      Promise.resolve(pending).then(done, done);
    }

    function onProviderMessage(message) {
      if (message.type === 'status') {
        state.status = message.status || provider.status;
        state.statusDetail = message.detail || null;
        emit('status');
        return;
      }
      if (message.type !== 'change') { return; }
      var route = state.route;
      var resync = message.reason === 'resync';
      if (route.name === 'overview') {
        refresh('overview');
        // The timeline is the part of this page a live event is *for*: a run
        // that just started is a new bar, a result that just landed a taller one.
        refresh('timeline');
      } else if (DETAIL_ROUTES[route.name]) {
        // Cheap to repeat: the overview is one request and the finished runs it
        // names are already cached, so a live update costs a run payload only
        // when a run this page has never drawn appears.
        if (resync) { analyticsCache = {}; }
        refresh('analytics');
      } else if (route.name === 'runs') {
        refresh('runs');
      } else if (route.name === 'run') {
        var touched = (message.runIds || []).indexOf(String(route.params.runId)) >= 0;
        if (touched || resync) { refresh('run'); }
      } else if (route.name === 'test') {
        refresh('test');
      } else if (route.name === 'failures' || route.name === 'failure') {
        // A new result may be a new occurrence — or a new group.
        refresh(route.name);
      }
      // Whatever the page: a run that starts, moves or finishes is exactly
      // what the activity panel is there to show.
      if (activityOn) { refresh('activity'); }
      if (resync) { loadFacets(); }
    }

    var store = {
      state: state,
      FILTER_KEYS: FILTER_KEYS,
      DEFAULT_WINDOW: DEFAULT_WINDOW,
      DEFAULT_PAGE_SIZE: DEFAULT_PAGE_SIZE,
      TIMELINE_SPANS: TIMELINE_SPANS,
      DEFAULT_TIMELINE_SPAN: DEFAULT_TIMELINE_SPAN,
      ACTIVITY_WINDOW: ACTIVITY_WINDOW,
      timelineSpan: timelineSpan,
      on: function (fn) { return bus.on('update', fn); },
      applyRoute: applyRoute,
      parseRoute: parseRoute,
      hashWith: hashWith,
      loadFacets: loadFacets,
      triageFailure: triageFailure,
      can: can,
      reloadMe: loadMe,
      setActivity: setActivity,
      retryActivity: function () { refresh('activity'); },
      reload: reloadCurrent,
      retry: reloadCurrent,
      provider: provider,
      start: function () {
        provider.subscribe(onProviderMessage);
        if (provider.start) { provider.start(); }
        state.status = provider.status;
        started = true;
        loadFacets();
        loadMe();
        applyRoute();
        if (activityOn) { refresh('activity'); }
      }
    };

    return store;
  }

  TestBase.store = {
    create: create,
    FILTER_KEYS: FILTER_KEYS,
    DETAIL_ROUTES: DETAIL_ROUTES,
    TIMELINE_SPANS: TIMELINE_SPANS
  };
})(window);
