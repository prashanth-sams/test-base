/* Test Base — boot, routing and the chrome around the views.
 *
 * The one decision this file makes that the rest of the app must never make:
 * which provider is mounted. There is one — the live REST + SSE client — and it
 * is named here and nowhere else, so a view still cannot tell where its data
 * came from (ADR-0001 D1, narrowed by ADR-0003).
 *
 * Everything else here is chrome: the header's connection pill and last-updated
 * clock, the settings menu, and a router that mounts one view at a time and
 * lets it own its own DOM.
 */
(function (window, document) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var ui = TestBase.ui;
  var el = util.el;

  var VIEWS = {
    overview: function () { return TestBase.views.overview; },
    analytics: function () { return TestBase.views.analytics; },
    suites: function () { return TestBase.views.suites; },
    metrics: function () { return TestBase.views.metrics; },
    steps: function () { return TestBase.views.steps; },
    screenshots: function () { return TestBase.views.screenshots; },
    logs: function () { return TestBase.views.logs; },
    coverage: function () { return TestBase.views.coverage; },
    runs: function () { return TestBase.views.runs; },
    run: function () { return TestBase.views.run; },
    failures: function () { return TestBase.views.failures; },
    failure: function () { return TestBase.views.failure; },
    test: function () { return TestBase.views.test; },
    settings: function () { return TestBase.views.settings; },
    help: function () { return TestBase.views.help; }
  };

  var STATUS_TEXT = {
    connecting: 'Connecting',
    live: 'Live',
    reconnecting: 'Reconnecting',
    offline: 'Offline'
  };

  //: The status details' headline: the pill says the state, this says what it means.
  var STATUS_HEADLINE = {
    connecting: 'Connecting to live updates',
    live: 'Live updates are on',
    reconnecting: 'Reconnecting to live updates',
    offline: 'Live updates are offline'
  };

  //: What the status details say when the provider has nothing more specific.
  var STATUS_HELP = {
    connecting: 'Opening the live stream to the Test Base server.',
    live: 'Connected. Results land on this page as they arrive.',
    reconnecting: 'The live stream dropped. It reconnects by itself, and the page ' +
      'catches up on everything it missed when it does.',
    offline: 'The numbers on this page are the last ones that arrived. Check that ' +
      'the server is still running.'
  };

  function boot() {
    var provider = TestBase.LiveDataProvider.create();

    var store = TestBase.store.create(provider);
    var ctx = { store: store, provider: provider };

    var viewHost = document.getElementById('tb-view');
    var connSlot = document.getElementById('tb-conn-slot');
    var connPill = document.getElementById('tb-conn');
    var connLabel = document.getElementById('tb-conn-label');
    var connAnnounce = document.getElementById('tb-conn-announce');
    var updatedNode = document.getElementById('tb-updated');
    var settingsHost = document.getElementById('tb-settings');
    var appearanceHost = document.getElementById('tb-appearance');
    var brandMarkHost = document.getElementById('tb-brand-mark');
    var brandSub = document.getElementById('tb-brand-sub');
    var footerMeta = document.getElementById('tb-footer-meta');
    var activityHost = document.getElementById('tb-activity');
    var activityToggleHost = document.getElementById('tb-activity-toggle');
    var navLinks = document.querySelectorAll('[data-route]');

    /* The rail's icons, and the brand's mark above them, come from the
     * component kit rather than from inline SVG in index.html, so there is a
     * single copy of each path to fix. Each link's words go into a span of
     * their own beside the icon: the collapsed rail hides that span visually
     * and leaves it in place as the link's accessible name, and the same words
     * are the tooltip the icon shows instead. */
    if (brandMarkHost) { util.replace(brandMarkHost, ui.brandMark()); }
    for (var n = 0; n < navLinks.length; n++) {
      var navLink = navLinks[n];
      var iconName = navLink.getAttribute('data-icon');
      var words = el('span', { className: 'nav__text', text: navLink.textContent.trim() });
      navLink.setAttribute('data-tip', words.textContent);
      util.replace(navLink, [iconName ? ui.railIcon(iconName, 16) : null, words]);
    }

    var current = { name: null, view: null };

    /* ---------------------------------------------------------- settings */

    // Mounted after the provider is chosen, because the About block reports
    // what it is connected to.
    if (settingsHost) {
      util.replace(settingsHost, TestBase.settings.create(ctx).el);
    }

    // The theme is already resolved by the bootstrap in 00-util.js; this only
    // mounts the control that changes it.
    if (appearanceHost) {
      var themeSwitch = ui.themeSwitch().el;
      themeSwitch.setAttribute('data-tip', 'Dark mode');
      util.replace(appearanceHost, themeSwitch);
    }

    /* ------------------------------------------------------------- rail */

    railChrome();

    /* --------------------------------------------------------- activity */

    /* The panel on the right: what is running and what just ran, beside every
     * page. Mounted before the store starts, so the store already knows
     * whether the panel is on screen when it makes its first loads. */
    var activity = activityHost
      ? TestBase.activity.create(ctx, { panel: activityHost, toggle: activityToggleHost })
      : null;

    /* -------------------------------------------------------------- head */

    /* The connection pill. It sits in a slot as wide as its longest label —
     * every label is laid into the slot's one grid cell, hidden — so a status
     * change re-labels the pill and moves nothing else on the page. The
     * details, and the way to retry, open over the page in a popover; there
     * is no banner pushing the view down while the stream is away. */
    var conn = (function () {
      if (!connPill || !connSlot) { return null; }
      var labels = Object.keys(STATUS_TEXT);
      for (var k = 0; k < labels.length; k++) {
        connSlot.insertBefore(el('span', {
          className: 'conn conn-slot__sizer',
          attrs: { 'aria-hidden': 'true' }
        }, [
          el('span', { className: 'conn__dot' }),
          el('span', { text: STATUS_TEXT[labels[k]] })
        ]), connPill);
      }

      var headline = el('span');
      var head = el('div', { className: 'connpop__head' }, [
        el('span', { className: 'conn__dot', attrs: { 'aria-hidden': 'true' } }),
        headline
      ]);
      var text = el('p', { className: 'connpop__text' });
      var rows = el('dl', { className: 'connpop__rows' });
      var actions = el('div', { className: 'connpop__actions' });

      var pop = ui.popover({
        trigger: connPill,
        label: 'Live updates',
        className: 'connpop',
        align: 'end',
        body: [head, text, rows, actions],
        onOpen: function () { fill(store.state); }
      });
      connSlot.appendChild(pop.el);

      function row(term, value) {
        rows.appendChild(el('dt', { text: term }));
        rows.appendChild(el('dd', { text: value }));
      }

      /** The API's host, not its whole URL: the path is the same everywhere. */
      function hostOf(base) {
        try {
          return new URL(base, window.location.href).host || base;
        } catch (err) {
          return base;
        }
      }

      function fill(state) {
        var status = state.status || provider.status;
        head.setAttribute('data-status', status);
        headline.textContent = STATUS_HEADLINE[status] ||
          'Live updates: ' + (STATUS_TEXT[status] || util.titleCase(status));
        text.textContent = STATUS_HELP[status] || '';

        util.clear(rows);
        // What the provider knows about this particular drop — "the browser
        // reports no network", "no heartbeat" — under the general explanation
        // rather than instead of it.
        if (state.statusDetail && status !== 'live') { row('Reason', state.statusDetail); }
        var stamp = state.lastUpdated;
        row('Last update', stamp ? util.timeAgo(stamp) + ' \u00b7 ' + util.formatTime(stamp) : 'Not yet');
        var meta = provider.meta || {};
        if (meta.apiBase) { row('Server', hostOf(meta.apiBase)); }

        util.clear(actions);
        if (status === 'reconnecting' || status === 'offline') {
          actions.appendChild(el('button', {
            className: 'btn btn--sm',
            attrs: { type: 'button' },
            on: {
              click: function () {
                if (provider.reconnect) { provider.reconnect(); }
                store.reload();
              }
            }
          }, [ui.icon('refresh', 14), el('span', { text: 'Retry now' })]));
        }
      }

      return { pop: pop, fill: fill };
    })();

    var announced = store.state.status || provider.status;

    function syncStatus(state) {
      if (!connPill) { return; }
      var status = state.status || provider.status;
      var text = STATUS_TEXT[status] || util.titleCase(status);
      connPill.setAttribute('data-status', status);
      if (connLabel && connLabel.textContent !== text) { connLabel.textContent = text; }
      connPill.setAttribute('aria-label', 'Live updates: ' + text + '. Show details');
      connPill.setAttribute('title', 'Live updates: ' + text);
      // Said once per change, by a live region of its own: the pill is a
      // button now, and a button that announces itself on every repaint is
      // noise.
      if (connAnnounce && status !== announced) {
        announced = status;
        connAnnounce.textContent = 'Live updates: ' + text;
      }
      if (conn && conn.pop.isOpen()) { conn.fill(state); }
    }

    function syncUpdated(state) {
      if (!updatedNode) { return; }
      var stamp = state.lastUpdated ||
        (provider.meta && provider.meta.generated_at) || null;
      if (!stamp) {
        updatedNode.textContent = '';
        return;
      }
      updatedNode.textContent = 'Updated ' + util.timeAgo(stamp);
      updatedNode.setAttribute('title', util.formatDateTime(stamp));
      if (conn && conn.pop.isOpen()) { conn.fill(state); }
    }

    var navScroller = document.querySelector('.nav');

    /** The rail link a route lives under: a run or a test under Runs, one
     *  failure under Failures, everything else under its own name. */
    function railRouteOf(name) {
      return name === 'run' || name === 'test' ? 'runs' : name === 'failure' ? 'failures' : name;
    }

    function syncNav(state) {
      var name = railRouteOf(state.route.name);
      var active = null;
      for (var i = 0; i < navLinks.length; i++) {
        var link = navLinks[i];
        if (link.getAttribute('data-route') === name) {
          link.setAttribute('aria-current', 'page');
          active = link;
        } else {
          link.removeAttribute('aria-current');
        }
      }
      // On a phone the rail is a horizontal strip that scrolls, and nine routes
      // do not fit in it. Landing on a page whose own link is off the end of
      // that strip reads as "this page is not in the nav", so the strip is
      // moved rather than the reader being asked to go looking. `scrollLeft` is
      // set directly rather than using scrollIntoView, which would also scroll
      // the document and take the page heading off the top of the screen.
      if (active && navScroller && navScroller.scrollWidth > navScroller.clientWidth) {
        var margin = 16;
        var left = active.offsetLeft - margin;
        var right = active.offsetLeft + active.offsetWidth + margin;
        if (left < navScroller.scrollLeft) {
          navScroller.scrollLeft = Math.max(0, left);
        } else if (right > navScroller.scrollLeft + navScroller.clientWidth) {
          navScroller.scrollLeft = right - navScroller.clientWidth;
        }
      }
    }

    function syncMeta() {
      var meta = provider.meta || {};
      if (brandSub) {
        brandSub.textContent = 'Live';
        brandSub.title = brandSub.textContent;
      }
      if (footerMeta) {
        util.clear(footerMeta);
        var parts = [];
        if (meta.generator_version) { parts.push('test-base ' + meta.generator_version); }
        if (meta.schema_version) { parts.push('schema v' + meta.schema_version); }
        if (meta.apiBase) { parts.push('API ' + meta.apiBase); }
        footerMeta.textContent = parts.join(' · ');
      }
    }

    /* -------------------------------------------------------- page title */

    /* The header carries the page's title, led by the icon the page has in
     * the rail. Each view still builds its whole heading at the top of itself
     * — title, description, breadcrumbs, actions — and only the `<h1>` is
     * lifted out of it; the rest stays in the page, over the content it
     * describes. An observer rather than a hook in each view: the detail views
     * redraw their heading on every live update, and the observer sees each
     * redraw without any view knowing the header exists. Its callback is a
     * microtask, so it runs before the browser paints and a title is never
     * seen in the page first. */
    var titleSlot = document.getElementById('tb-page-title');
    var lifting = !!(titleSlot && window.MutationObserver);
    var lifted = { icon: null, title: null };

    //: What the header says while a detail page is still loading, or failed
    //: to: the kind of page it is. Every other route takes its rail label.
    var FALLBACK_TITLES = { run: 'Run', test: 'Test', failure: 'Failure', settings: 'Settings' };

    //: Settings is the one page with no link in the rail; it takes the gear
    //: its own entry point in the header menu wears.
    var FALLBACK_ICONS = { settings: 'gear' };

    function railLinkOf(name) {
      return document.querySelector('.nav__link[data-route="' + railRouteOf(name) + '"]');
    }

    function titleIcon(name) {
      var link = railLinkOf(name);
      var icon = (link && link.getAttribute('data-icon')) || FALLBACK_ICONS[name];
      if (!icon) { return null; }
      return el('span', { className: 'topbar__icon', attrs: { 'aria-hidden': 'true' } },
        ui.railIcon(icon, 20));
    }

    function fallbackTitle(name) {
      var label = FALLBACK_TITLES[name];
      if (!label) {
        var link = railLinkOf(name);
        var words = link && link.querySelector('.nav__text');
        label = words ? words.textContent : '';
      }
      return label ? el('h1', {}, el('span', { className: 'page-head__name', text: label })) : null;
    }

    /* The title's words go into a span of their own, so a long run or test
     * name can be cut short with an ellipsis while the status pill beside it
     * stays whole — a text node in a flex row cannot be truncated. */
    function prepareTitle(h1) {
      for (var node = h1.firstChild; node; node = node.nextSibling) {
        if (node.nodeType === 3 && node.nodeValue.trim()) {
          var name = el('span', { className: 'page-head__name', text: node.nodeValue });
          h1.replaceChild(name, node);
          node = name;
        }
      }
      return h1;
    }

    function drawTitle() {
      var wanted = [];
      if (lifted.icon) { wanted.push(lifted.icon); }
      if (lifted.title) { wanted.push(lifted.title); }
      var same = titleSlot.childNodes.length === wanted.length;
      for (var i = 0; same && i < wanted.length; i++) {
        same = titleSlot.childNodes[i] === wanted[i];
      }
      if (!same) { util.replace(titleSlot, wanted); }
    }

    function resetTitle(name) {
      if (!lifting) { return; }
      lifted.icon = titleIcon(name);
      lifted.title = fallbackTitle(name);
      drawTitle();
    }

    function liftTitle() {
      var h1 = viewHost.querySelector('.page-head h1');
      if (!h1) { return; }
      lifted.title = prepareTitle(h1);
      drawTitle();
    }

    if (lifting) {
      new window.MutationObserver(liftTitle).observe(viewHost, { childList: true, subtree: true });

      // A title cut short shows the whole of it on hover. Asked at hover time
      // rather than stamped on once: a detail page's title changes under it.
      titleSlot.addEventListener('mouseover', function (event) {
        var node = event.target;
        if (!node.classList || !node.classList.contains('page-head__name')) { return; }
        if (node.scrollWidth > node.clientWidth) {
          node.setAttribute('title', node.textContent.trim());
        } else {
          node.removeAttribute('title');
        }
      });
    }

    /* ------------------------------------------------------------ router */

    function mount(state) {
      var name = state.route.name;
      if (current.name === name && current.view) { return; }
      if (current.view && current.view.destroy) { current.view.destroy(); }
      var factory = VIEWS[name] || VIEWS.overview;
      var module = factory();
      current = { name: name, view: module.create(ctx) };
      // The old view's heading goes with it, before the new one can be lifted.
      resetTitle(name);
      util.replace(viewHost, current.view.el);
    }

    store.on(function (event) {
      var state = event.state;
      // The panel's own section goes to the panel and nowhere else. A view
      // told about it would redraw on every live event for data it does not
      // show — and most views redraw on any section they do not recognise.
      if (event.section === 'activity') {
        if (activity) { activity.update(state); }
        return;
      }
      if (event.section === 'route') {
        mount(state);
        syncNav(state);
        if (activity) { activity.syncRoute(state.route); }
      }
      if (!current.view) { mount(state); }
      if (event.section === 'status') { syncStatus(state); }
      syncUpdated(state);
      if (current.view) { current.view.update(state, event.section); }
    });

    window.addEventListener('hashchange', function () {
      store.applyRoute();
    });

    // The relative clock in the header has to move on its own; otherwise a page
    // left open all afternoon still claims it was updated "just now".
    window.setInterval(function () { syncUpdated(store.state); }, 30000);

    syncMeta();
    syncStatus(store.state);
    syncUpdated(store.state);
    store.start();
    // The provider learns the server's version a round trip after start, so
    // the footer is drawn twice: once with what we knew, once with what the
    // server said.
    if (provider.serverInfo && provider.serverInfo.then) {
      provider.serverInfo.then(syncMeta);
    }
    mount(store.state);
    syncNav(store.state);
    if (activity) { activity.syncRoute(store.state.route); }
    if (current.view) { current.view.update(store.state, 'route'); }
  }

  /* The rail's fold: the toggle in its head, Ctrl+B — Cmd+B on a Mac — as in
   * VS Code, and the tooltips that name each icon while the rail is collapsed.
   * None of it applies under 860px, where the rail is a bar across the top and
   * there is nothing to fold: CSS hides the toggle there, and the shortcut and
   * the tips check the same breakpoint. */
  var BAR_QUERY = '(max-width: 860px)';

  function railChrome() {
    var rail = document.getElementById('tb-rail');
    var head = document.getElementById('tb-rail-head');
    if (!rail || !head) { return; }

    var nav = window.navigator || {};
    var mac = /Mac|iPhone|iPad|iPod/.test(nav.platform || nav.userAgent || '');
    head.appendChild(ui.railToggle({
      controls: rail.id,
      shortcut: mac ? '⌘B' : 'Ctrl+B',
      keys: mac ? 'Meta+B' : 'Control+B'
    }).el);

    var barQuery = null;
    try {
      barQuery = window.matchMedia ? window.matchMedia(BAR_QUERY) : null;
    } catch (err) {
      barQuery = null;
    }
    function isBar() { return !!(barQuery && barQuery.matches); }

    // Not while typing: a filter box is the one place a reader might mean the
    // letter, and a rail that folds under the cursor mid-word is a bug report.
    document.addEventListener('keydown', function (event) {
      if (event.defaultPrevented || event.altKey || event.shiftKey) { return; }
      var held = mac ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey;
      if (!held || String(event.key).toLowerCase() !== 'b') { return; }
      if (isTyping(event.target) || isBar()) { return; }
      event.preventDefault();
      util.rail.toggle();
    });

    /* One tooltip for the whole rail, out to the right of the icon the way the
     * activity bar names its icons. It is mounted on <body> and positioned
     * `fixed` because the rail scrolls on a short screen, and anything inside
     * a scroller is clipped at its edge — here, 48px from the left. It is
     * aria-hidden: every name it shows is already the accessible name of the
     * control under it, so announcing it as well would say everything twice. */
    var tip = el('div', { className: 'railtip', attrs: { 'aria-hidden': 'true' } });
    tip.hidden = true;
    document.body.appendChild(tip);
    var anchor = null;

    function tipTarget(node) {
      while (node && node !== rail) {
        if (node.nodeType === 1 && node.hasAttribute('data-tip')) { return node; }
        node = node.parentNode;
      }
      return null;
    }

    function tipText(node) {
      var text = node.getAttribute('data-tip');
      if (node.getAttribute('role') === 'switch') {
        text += node.getAttribute('aria-checked') === 'true' ? ' · On' : ' · Off';
      }
      return text;
    }

    function hideTip() {
      anchor = null;
      tip.hidden = true;
    }

    function showTip(node) {
      var wanted = node && !isBar() &&
        (util.rail.collapsed() || node.getAttribute('data-tip-always') === 'true');
      if (!wanted) {
        hideTip();
        return;
      }
      anchor = node;
      tip.textContent = tipText(node);
      var box = node.getBoundingClientRect();
      tip.style.top = Math.round(box.top + box.height / 2) + 'px';
      tip.style.left = Math.round(box.right + 8) + 'px';
      tip.hidden = false;
    }

    rail.addEventListener('mouseover', function (event) {
      var node = tipTarget(event.target);
      if (node !== anchor) { showTip(node); }
    });
    rail.addEventListener('mouseleave', hideTip);
    rail.addEventListener('focusin', function (event) { showTip(tipTarget(event.target)); });
    rail.addEventListener('focusout', hideTip);
    rail.addEventListener('scroll', hideTip);
    window.addEventListener('resize', hideTip);
    // The toggle moves when the rail folds, so a tip left up would point at
    // where it used to be. The dark-mode tip re-reads its On / Off instead.
    util.rail.onChange(hideTip);
    util.theme.onChange(function () { if (anchor) { showTip(anchor); } });
  }

  function isTyping(node) {
    if (!node || node.nodeType !== 1) { return false; }
    if (node.isContentEditable) { return true; }
    var tag = node.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
  }

  function ready(fn) {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', fn);
    } else {
      fn();
    }
  }

  ready(function () {
    try {
      boot();
    } catch (err) {
      util.reportError('the dashboard failed to start', err);
      var host = document.getElementById('tb-view');
      if (host) {
        util.replace(host, TestBase.ui.errorState({
          title: 'The dashboard failed to start',
          error: { message: (err && err.message) || String(err), code: 'boot_failed' }
        }));
      }
    }
  });

  TestBase.app = { boot: boot };
})(window, document);
