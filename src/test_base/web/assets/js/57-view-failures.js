/* Test Base — failures: every distinct way the tests failed, and what was decided.
 *
 * Analytics groups the last five runs' failures by exception type, to answer
 * "what is breaking right now". This page answers the questions after that one:
 * which of these failures have we seen before, which is new, who is on it, and
 * did the thing we fixed last week come back?
 *
 * A failure group is one failure in one project — the same exception and
 * message, with run-to-run noise (timings, ids, timestamps) scrubbed out — and
 * it is kept: it outlives the runs it came from, remembers when it was first
 * seen, and carries its triage. The counts beside it are read from the runs in
 * the window, like every other page's, so narrowing the window narrows them.
 *
 * Two views live here, because they are one feature: the list (#/failures) and
 * one group with its triage form (#/failures/<fingerprint>). The triage form is
 * the only place in the dashboard that edits something people own rather than
 * something CI reported, and it never touches a result: an ignored failure
 * still fails its test and its run.
 */
(function (window, document) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var ui = TestBase.ui;
  var windows = TestBase.windows;
  var el = util.el;

  TestBase.views = TestBase.views || {};

  var FIELDS = ui.portfolioFields();

  var TRIAGE_FILTERS = [
    { value: '', label: 'All' },
    { value: 'untriaged', label: 'Untriaged' },
    { value: 'investigating', label: 'Investigating' },
    { value: 'known', label: 'Known' },
    { value: 'regressed', label: 'Regressed' },
    { value: 'fixed', label: 'Fixed' },
    { value: 'ignored', label: 'Ignored' }
  ];

  var SORTS = [
    { value: 'recent', label: 'Most recent' },
    { value: 'occurrences', label: 'Most failures' }
  ];

  var STATUS_CHOICES = [
    { value: 'untriaged', label: 'Untriaged' },
    { value: 'investigating', label: 'Investigating' },
    { value: 'known', label: 'Known issue' },
    { value: 'fixed', label: 'Fixed' },
    { value: 'ignored', label: 'Ignored' }
  ];

  /** "in the last 30 days" — the tail of a sentence about the window. */
  function during(state) {
    return windows.during(windows.parse(state.filters.window));
  }

  /** "Last 30 days" — the window as a card title. */
  function windowTitle(state) {
    return windows.title(windows.parse(state.filters.window));
  }

  function when(stamp) {
    if (!stamp) { return el('span', { className: 'subtle', text: util.DASH }); }
    return el('span', {
      className: 'nowrap', attrs: { title: util.formatDateTime(stamp) }, text: util.timeAgo(stamp)
    });
  }

  function issueLink(triage) {
    if (!triage || !triage.issue_url) { return null; }
    return ui.externalLink(triage.issue_url, shortIssue(triage.issue_url));
  }

  /** `https://tracker/browse/PAY-12` reads better as `PAY-12`, when it ends in one. */
  function shortIssue(url) {
    var tail = String(url).replace(/[/?#]+$/, '').split(/[/?#=]/).pop();
    return tail && tail.length <= 24 ? tail : 'Issue';
  }

  /* ================================================================ list */

  function createList(ctx) {
    var store = ctx.store;

    var panel = ui.filterPanel({
      label: 'Portfolio filters',
      fields: FIELDS,
      values: store.state.filters,
      onChange: function (key, value) {
        var patch = {};
        patch[key] = value;
        patch.page = null;
        util.navigate(store.hashWith(patch));
      },
      onReset: function () {
        util.navigate(util.buildHash(['failures'], {}));
      }
    });

    var triageControl = ui.segmented({
      label: 'Triage',
      options: TRIAGE_FILTERS,
      value: '',
      onChange: function (value) { util.navigate(store.hashWith({ triage: value, page: null })); }
    });
    var sortControl = ui.segmented({
      label: 'Order',
      options: SORTS,
      value: 'recent',
      onChange: function (value) {
        util.navigate(store.hashWith({ sort: value === 'recent' ? null : value, page: null }));
      }
    });
    var search = ui.searchField({
      id: 'failure-search', key: 'search', label: 'Search failures',
      placeholder: 'Message, owner or issue…', inline: true,
      onChange: function (key, value) {
        var patch = {};
        patch[key] = value;
        patch.page = null;
        util.navigate(store.hashWith(patch));
      }
    });

    var subtitle = el('p', { className: 'page-head__sub', text: '' });
    var content = el('div', { className: 'stack' });
    var root = el('div', {}, [
      el('div', { className: 'page-head' }, [
        el('div', { className: 'page-head__titles' }, [el('h1', { text: 'Failures' }), subtitle])
      ]),
      panel.el,
      el('div', { className: 'section' }, [
        el('div', { className: 'failures__bar' }, [triageControl.el, sortControl.el, search]),
        content
      ])
    ]);

    function render(state) {
      var query = state.route.query || {};
      triageControl.sync(query.triage || '');
      sortControl.sync(query.sort === 'occurrences' ? 'occurrences' : 'recent');
      var input = search.querySelector('input');
      if (input && document.activeElement !== input) { input.value = query.search || ''; }

      if (state.errors.failures) {
        util.replace(content, ui.card({
          title: 'Failures',
          body: ui.errorState({
            title: 'The failures did not load',
            error: state.errors.failures,
            onRetry: function () { store.retry(); }
          })
        }));
        return;
      }
      var page = state.failures;
      if (!page) {
        util.replace(content, ui.card({ title: 'Failures', body: ui.loadingBlock('Loading failures', 'row', 6) }));
        return;
      }

      var occurrences = page.groups.reduce(function (sum, group) { return sum + group.occurrences; }, 0);
      subtitle.textContent = 'Every distinct way the tests failed ' + during(state) +
        ', grouped by what they failed with — ' + util.formatNumber(page.total) + ' ' +
        util.pluralize(page.total, 'group') +
        (page.groups.length ? ', ' + util.formatNumber(occurrences) + ' ' +
          util.pluralize(occurrences, 'failure') + ' on this page' : '') + '.';

      if (!page.groups.length) {
        var filtered = page.triage || page.search;
        util.replace(content, ui.card({
          title: 'Failures',
          body: ui.emptyState({
            icon: filtered ? 'filter' : 'check',
            title: filtered ? 'No failure group matches' : 'Nothing failed in this window',
            hint: filtered
              ? 'Clear the search or pick another triage filter.'
              : 'When a test fails, its failure is grouped here — and stays, with its triage, ' +
                'after the run is gone.'
          })
        }));
        return;
      }

      util.replace(content, ui.card({
        title: 'Failure groups',
        hint: util.formatNumber(page.total) + ' ' + util.pluralize(page.total, 'group'),
        flush: true,
        body: [
          ui.table({
            caption: 'Failure groups',
            columns: [
              {
                key: 'triage', label: 'Triage',
                render: function (row) {
                  // Who is on it, and the ticket, under the verdict: one
                  // column, so the counts keep their room.
                  var triage = row.triage || {};
                  var meta = [];
                  if (triage.owner) { meta.push(el('span', { className: 'truncate', text: triage.owner })); }
                  var link = issueLink(triage);
                  if (link) { meta.push(link); }
                  return el('div', { className: 'failures__triage' }, [
                    ui.triagePill(row),
                    meta.length ? el('div', { className: 'cell-sub row row--tight' }, meta) : null
                  ]);
                }
              },
              {
                key: 'title', label: 'Failure',
                render: function (row) {
                  // Bounded, with an ellipsis: a long message would otherwise
                  // push the counts off the right edge. The full text is the
                  // link's title and the group page's heading.
                  var link = ui.link(util.buildHash(['failures', row.fingerprint], carry(state)), row.title);
                  link.setAttribute('title', row.title);
                  return el('div', { className: 'failures__cell' }, [
                    el('div', { className: 'cell-main truncate' }, link),
                    // A failure whose message names nothing is grouped by
                    // where it failed — say where, or two rows read the same.
                    el('div', { className: 'cell-sub truncate', text: row.project_key +
                      (row.location ? ' · ' + row.location : '') })
                  ]);
                }
              },
              {
                key: 'occurrences', label: 'Failures', align: 'right',
                render: function (row) { return el('span', { className: 'num', text: util.formatNumber(row.occurrences) }); }
              },
              {
                key: 'tests', label: 'Tests', align: 'right',
                render: function (row) { return el('span', { className: 'num', text: util.formatNumber(row.tests) }); }
              },
              {
                key: 'runs', label: 'Runs', align: 'right',
                render: function (row) { return el('span', { className: 'num', text: util.formatNumber(row.runs) }); }
              },
              {
                key: 'last_seen_at', label: 'Last seen',
                render: function (row) { return when(row.last_seen_at); }
              },
              {
                key: 'first_seen_at', label: 'First seen',
                render: function (row) { return when(row.first_seen_at); }
              }
            ],
            rows: page.groups,
            onRowClick: function (row) {
              util.navigate(util.buildHash(['failures', row.fingerprint], carry(state)));
            }
          }),
          ui.pager({
            page: page.page, limit: page.limit, total: page.total,
            exact: true, shown: page.groups.length,
            onPage: function (next) { util.navigate(store.hashWith({ page: next > 1 ? next : null })); }
          })
        ]
      }));
    }

    return {
      el: root,
      update: function (state, section) {
        panel.sync(state.filters, state.facets || {});
        if (section === 'facets' || section === 'status') { return; }
        render(state);
      },
      destroy: function () {}
    };
  }

  /** The portfolio filters a link should keep: a group opened from a filtered list
   * shows the same window's numbers. */
  function carry(state) {
    var out = {};
    var keys = Object.keys(state.filters || {});
    for (var i = 0; i < keys.length; i++) {
      if (keys[i] === 'status' || keys[i] === 'q') { continue; }
      out[keys[i]] = state.filters[keys[i]];
    }
    return out;
  }

  /* ============================================================== detail */

  function createDetail(ctx) {
    var store = ctx.store;
    var local = { fingerprint: null, dirty: false, saving: false };

    var content = el('div', { className: 'stack' });
    var root = el('div', {}, [content]);

    /* The triage form is built once and kept, so a live update re-rendering
     * the page never throws away what someone was halfway through typing. */
    var statusSelect = el('select', {
      className: 'select', attrs: { id: 'triage-status', 'aria-label': 'Triage status' }
    }, STATUS_CHOICES.map(function (choice) {
      return el('option', { attrs: { value: choice.value }, text: choice.label });
    }));
    var ownerInput = el('input', {
      className: 'input',
      attrs: { id: 'triage-owner', type: 'text', maxlength: '120', autocomplete: 'off', placeholder: 'Who is on it' }
    });
    var issueInput = el('input', {
      className: 'input',
      attrs: { id: 'triage-issue', type: 'url', maxlength: '2048', autocomplete: 'off', placeholder: 'https://…' }
    });
    var noteInput = el('textarea', {
      className: 'input triage__note',
      attrs: { id: 'triage-note', rows: '3', maxlength: '4000', placeholder: 'What is known so far' }
    });
    var saveButton = el('button', {
      className: 'btn btn--primary btn--sm', attrs: { type: 'submit' }, text: 'Save triage'
    });
    var formStatus = el('p', {
      className: 'triage__status subtle', attrs: { role: 'status', 'aria-live': 'polite' }
    });
    var lastTriaged = el('p', { className: 'triage__meta subtle' });
    //: Why the form is read-only, when the server says this caller may not
    //: triage this project (GET /me) — said before typing, not after saving.
    var readOnlyNote = el('p', { className: 'triage__status subtle', attrs: { hidden: 'hidden' } });

    function field(id, label, control) {
      return el('div', { className: 'field' }, [
        el('label', { className: 'field__label', attrs: { for: id }, text: label }),
        control
      ]);
    }

    var form = el('form', { className: 'triage', attrs: { novalidate: 'novalidate' } }, [
      el('div', { className: 'triage__row' }, [
        field('triage-status', 'Status', statusSelect),
        field('triage-owner', 'Owner', ownerInput)
      ]),
      field('triage-issue', 'Issue', issueInput),
      field('triage-note', 'Note', noteInput),
      el('div', { className: 'triage__actions' }, [saveButton, formStatus]),
      readOnlyNote,
      lastTriaged
    ]);

    /* A form that 403s on submit is worse than no form (70-view-settings.js):
     * with the server's word that this caller may not triage the project, the
     * fields are read-only and the reason is on the page. Unknown — an old
     * server, or /me not answered yet — leaves the form as it always was. */
    function syncAccess(group) {
      var allowed = store.can('triage', group.project_key);
      var locked = allowed === false;
      [statusSelect, ownerInput, issueInput, noteInput, saveButton].forEach(function (control) {
        control.disabled = locked;
      });
      readOnlyNote.hidden = !locked;
      readOnlyNote.textContent = locked
        ? 'Read-only: triaging ' + group.project_key + ' needs the triage role on it. ' +
          'Sign in with a token that has it, or ask an administrator for one.'
        : '';
    }

    [statusSelect, ownerInput, issueInput, noteInput].forEach(function (control) {
      control.addEventListener('input', function () { local.dirty = true; formStatus.textContent = ''; });
      control.addEventListener('change', function () { local.dirty = true; formStatus.textContent = ''; });
    });

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      if (local.saving || !local.fingerprint) { return; }
      var issue = issueInput.value.trim();
      if (issue && !/^https?:\/\//i.test(issue)) {
        formStatus.textContent = 'The issue link has to start with http:// or https://.';
        issueInput.focus();
        return;
      }
      local.saving = true;
      saveButton.disabled = true;
      formStatus.textContent = 'Saving…';
      store.triageFailure(local.fingerprint, {
        status: statusSelect.value,
        owner: ownerInput.value.trim(),
        issue_url: issue,
        note: noteInput.value.trim()
      }).then(function () {
        local.dirty = false;
        formStatus.textContent = 'Saved.';
      }, function (error) {
        formStatus.textContent = triageError(error);
      }).then(function () {
        local.saving = false;
        saveButton.disabled = false;
      });
    });

    function triageError(error) {
      var status = error && (error.status || error.statusCode);
      if (status === 401 || status === 403) {
        return 'This server needs a token to change triage. An operator can allow triage from ' +
          'the dashboard with TEST_BASE_OPEN_TRIAGE=true, or use PATCH /api/v1/failures with a ' +
          'write token.';
      }
      return 'Not saved: ' + ((error && error.message) || 'the server did not accept it') + '.';
    }

    function syncForm(group) {
      var changedGroup = local.fingerprint !== group.fingerprint;
      if (changedGroup) {
        local.fingerprint = group.fingerprint;
        local.dirty = false;
        formStatus.textContent = '';
      }
      if (local.dirty || local.saving) { return; }
      var triage = group.triage || {};
      statusSelect.value = triage.status || 'untriaged';
      ownerInput.value = triage.owner || '';
      issueInput.value = triage.issue_url || '';
      noteInput.value = triage.note || '';
      var parts = [];
      parts.push(triage.triaged_at ? 'Triaged ' + util.timeAgo(triage.triaged_at) + '.'
        : 'Nobody has triaged this yet.');
      if (triage.status === 'fixed' && triage.resolved_at) {
        parts.push('Marked fixed ' + util.formatDateTime(triage.resolved_at) +
          ': a failure after that shows as a regression.');
      }
      lastTriaged.textContent = parts.join(' ');
    }

    function crumbs(title) {
      return el('div', { className: 'crumbs' }, [
        ui.link(store.hashWith({}, { segments: ['failures'] }), 'Failures'),
        el('span', { className: 'crumbs__sep', text: '/' }),
        el('span', { className: 'truncate', text: title || 'Failure' })
      ]);
    }

    function render(state) {
      if (state.errors.failure) {
        util.replace(content, [
          crumbs(null),
          ui.card({
            title: 'Failure',
            body: ui.errorState({
              title: 'That failure group did not load',
              error: state.errors.failure,
              onRetry: function () { store.retry(); }
            })
          })
        ]);
        return;
      }
      var detail = state.failure;
      if (!detail) {
        util.replace(content, [
          crumbs(null),
          ui.card({ title: 'Failure', body: ui.loadingBlock('Loading failure', 'row', 5) })
        ]);
        return;
      }
      var group = detail.group;
      syncForm(group);
      syncAccess(group);

      var nodes = [
        crumbs(group.title),
        el('div', { className: 'page-head' }, [
          el('div', { className: 'page-head__titles' }, [
            el('h1', {}, [document.createTextNode(group.title), ui.triagePill(group)]),
            el('div', { className: 'page-head__sub' }, [
              el('span', { className: 'tag', text: group.project_key }),
              group.exception_type ? el('span', { className: 'mono', text: group.exception_type }) : null,
              group.location ? el('span', { className: 'mono', text: group.location }) : null,
              el('span', { className: 'subtle mono', text: group.fingerprint })
            ])
          ])
        ]),
        el('div', { className: 'grid grid--sidebar' }, [
          ui.card({ title: 'Triage', icon: 'check', body: form }),
          ui.card({
            title: windowTitle(state),
            body: ui.metaGrid([
              ['Failures', text(util.formatNumber(group.occurrences))],
              ['Tests', text(util.formatNumber(group.tests))],
              ['Runs', text(util.formatNumber(group.runs))],
              ['Last seen', when(group.last_seen_at)],
              ['First seen', group.first_seen_run_id
                ? ui.link(util.buildHash(['runs', group.first_seen_run_id]),
                  util.formatDateTime(group.first_seen_at))
                : when(group.first_seen_at)],
              ['Signature', el('span', { className: 'mono', text: group.signature })]
            ])
          })
        ])
      ];
      var history = historyCard(state.failureHistory);
      if (history) { nodes.push(history); }
      if (detail.latest) { nodes.push(latestCard(detail.latest)); }
      nodes.push(testsCard(detail.tests || []));
      nodes.push(occurrencesCard(detail.occurrences || []));
      util.replace(content, nodes);
    }

    function text(value) {
      return el('span', { text: value === null || value === undefined || value === '' ? util.DASH : String(value) });
    }

    /* Who triaged it, and how — from the audit log (ADR-0006 D6). Nothing at
     * all until somebody has: an empty "History" card is noise on every new
     * failure, and a server too old to keep the log sends null. */
    function historyCard(entries) {
      if (!entries || !entries.length) { return null; }
      return ui.card({
        title: 'Triage history',
        hint: util.formatNumber(entries.length) + ' ' + util.pluralize(entries.length, 'change'),
        body: TestBase.audit.list(entries)
      });
    }

    function latestCard(failure) {
      return ui.card({
        title: 'Latest failure',
        icon: 'bug',
        body: el('div', { className: 'stack--sm' }, [
          failure.type ? el('div', { className: 'pre__label mono', text: failure.type }) : null,
          failure.message ? el('pre', { className: 'pre pre--wrap pre--fail', text: failure.message }) : null,
          failure.stack_trace ? el('pre', { className: 'pre', text: failure.stack_trace }) : null
        ])
      });
    }

    function testsCard(tests) {
      if (!tests.length) {
        return ui.card({
          title: 'Tests that failed this way',
          body: ui.emptyState({
            title: 'None in this window',
            hint: 'Widen the window to see where it failed before.'
          })
        });
      }
      return ui.card({
        title: 'Tests that failed this way',
        hint: util.formatNumber(tests.length) + ' ' + util.pluralize(tests.length, 'test'),
        flush: true,
        body: ui.table({
          caption: 'Tests that failed this way',
          columns: [
            {
              key: 'name', label: 'Test',
              render: function (row) {
                return el('div', {}, [
                  el('div', { className: 'cell-main' }, ui.link(util.buildHash(['tests', row.test_id]), row.name)),
                  row.suite_path ? el('div', { className: 'cell-sub truncate mono', text: row.suite_path }) : null
                ]);
              }
            },
            {
              key: 'occurrences', label: 'Failures', align: 'right',
              render: function (row) { return el('span', { className: 'num', text: util.formatNumber(row.occurrences) }); }
            },
            {
              key: 'last_seen_at', label: 'Last failed',
              render: function (row) {
                return row.last_run_id
                  ? ui.link(util.buildHash(['runs', row.last_run_id]), util.timeAgo(row.last_seen_at))
                  : when(row.last_seen_at);
              }
            }
          ],
          rows: tests,
          onRowClick: function (row) { util.navigate(util.buildHash(['tests', row.test_id])); }
        })
      });
    }

    function occurrencesCard(occurrences) {
      if (!occurrences.length) { return null; }
      return ui.card({
        title: 'Recent occurrences',
        hint: 'The newest ' + util.formatNumber(occurrences.length),
        flush: true,
        body: ui.table({
          caption: 'Recent occurrences',
          columns: [
            {
              key: 'started_at', label: 'When',
              render: function (row) { return when(row.started_at); }
            },
            {
              key: 'run', label: 'Run',
              render: function (row) {
                return el('div', {}, [
                  el('div', { className: 'cell-main' },
                    ui.link(util.buildHash(['runs', row.run_id]), row.run_name || util.shortId(row.run_id))),
                  el('div', { className: 'cell-sub truncate',
                    text: [row.project_key, row.branch, row.environment].filter(Boolean).join(' · ') })
                ]);
              }
            },
            {
              key: 'test', label: 'Test',
              render: function (row) {
                return el('div', {}, [
                  el('div', { className: 'cell-main' }, ui.link(util.buildHash(['tests', row.test_id]), row.test_name)),
                  row.message ? el('div', { className: 'cell-sub truncate', text: row.message }) : null
                ]);
              }
            },
            {
              key: 'attempt_number', label: 'Attempt', align: 'right',
              render: function (row) { return String(row.attempt_number); }
            }
          ],
          rows: occurrences,
          onRowClick: function (row) { util.navigate(util.buildHash(['runs', row.run_id])); }
        })
      });
    }

    return {
      el: root,
      update: function (state, section) {
        if (section === 'facets' || section === 'status') { return; }
        render(state);
      },
      destroy: function () {}
    };
  }

  TestBase.views.failures = { create: createList };
  TestBase.views.failure = { create: createDetail };
})(window, document);
