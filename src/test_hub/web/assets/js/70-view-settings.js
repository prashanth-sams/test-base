/* Test Hub — the settings view, and the only destructive control in the UI.
 *
 * Retention lives on a page rather than inside the header menu on purpose. A
 * dropdown is the wrong shape for something irreversible: it is small, it closes
 * when focus moves, and it puts a "delete 4,000 rows" button one stray click
 * from a theme switch. A page has room for the thing that actually makes this
 * safe — a preview of exactly what would go, read from the server, before
 * anything is deleted.
 *
 * The flow is deliberately two-step and cannot be collapsed into one:
 *
 *   1. Choose a cutoff and press Preview. Nothing is written; the server counts.
 *   2. The counts appear, and only then does the delete button exist at all.
 *
 * Changing the cutoff throws the preview away, so the button a reader presses
 * is always describing the numbers they are looking at.
 *
 * When the server says `admin: false` this view renders an explanation instead
 * of a form. That is not politeness — the endpoints are behind a separate token
 * (ADR-0002 D8), and a form that 403s on submit is worse than no form.
 *
 * Above all that sits the Database card: which database this server writes to,
 * and how to change it. It is read-only, and there is no endpoint that would
 * make it otherwise — the choice is made where the server runs, by `test-hub
 * init` or TEST_HUB_DATABASE_URL, because a control that repoints the database
 * is a control that can send every result somewhere else.
 */
(function (window, document) {
  'use strict';

  var TestHub = window.TestHub = window.TestHub || {};
  var util = TestHub.util;
  var ui = TestHub.ui;
  var el = util.el;

  /* Hours per unit, mirroring `test_hub.service.retention.UNIT_HOURS`. The
   * server sends its own table in GET /retention and that is what is used; this
   * is only the fallback for a server too old to send one. */
  var UNITS = [
    { value: 'h', label: 'hours' },
    { value: 'd', label: 'days' },
    { value: 'w', label: 'weeks' },
    { value: 'm', label: 'months' },
    { value: 'y', label: 'years' }
  ];

  /* Where `test-hub init` keeps its settings (test_hub.config.default_config_file)
   * and how each platform's shell keeps a variable for every new terminal. */
  var TOKEN_OS = {
    macos: {
      file: '~/Library/Application Support/test-hub/config.env',
      save: "echo 'export TEST_HUB_TOKEN=ths_…' >> ~/.zshrc\nsource ~/.zshrc"
    },
    linux: {
      file: '~/.config/test-hub/config.env',
      save: "echo 'export TEST_HUB_TOKEN=ths_…' >> ~/.bashrc\nsource ~/.bashrc"
    },
    windows: {
      file: '%APPDATA%\\test-hub\\config.env',
      save: 'setx TEST_HUB_TOKEN "ths_…"        # every new terminal\n' +
        '$env:TEST_HUB_TOKEN = "ths_…"   # this one'
    }
  };

  /* A PostgreSQL to try Test Hub against, on this machine. The port is bound to
   * 127.0.0.1 because the image makes POSTGRES_USER a superuser, and a password
   * printed on this page must not be reachable from the network; the named
   * volume keeps the results when the container is removed and run again. */
  var DOCKER_POSTGRES = 'docker run -d --name test-hub-postgres ' +
    '-e POSTGRES_USER=test_hub -e POSTGRES_PASSWORD=test_hub -e POSTGRES_DB=test_hub ' +
    '-p 127.0.0.1:5432:5432 -v test-hub-postgres:/var/lib/postgresql/data postgres:17-alpine';

  /* The reader's own platform, to open the token steps on. A guess from the
   * user agent, so it only chooses which tab is open first. */
  function guessOs() {
    var agent = (window.navigator && window.navigator.userAgent) || '';
    if (/Windows/i.test(agent)) { return 'windows'; }
    if (/Mac OS|Macintosh|iPhone|iPad/i.test(agent)) { return 'macos'; }
    return 'linux';
  }

  function create(ctx) {
    var provider = ctx.provider;
    var root = el('div', {});
    var body = el('div', { className: 'stack' });
    var settings = null;
    var server = null;
    var tokenOs = guessOs();
    var preview = null;
    var busy = false;
    var previewSlot = el('div', {});
    var previewButton = null;

    var form = {
      amount: 90,
      unit: 'd',
      keepMin: null,
      includeUnfinished: false,
      byImportDate: false
    };

    root.appendChild(el('div', { className: 'page-head' }, [
      el('div', { className: 'page-head__titles' }, [
        el('h1', { text: 'Settings' }),
        el('p', {
          className: 'page-head__sub',
          text: 'Where results are stored, who may publish them, and how long they are kept.'
        })
      ]),
      el('div', { className: 'page-head__actions' }, [
        ui.link('#/overview', 'Back to overview', 'btn btn--sm')
      ])
    ]));
    root.appendChild(body);

    /* ------------------------------------------------------------ render */

    /* A change to the form, or a request in flight, redraws only what depends on
     * it — the preview below the form and the Preview button. Redrawing the whole
     * page replaced the field being typed in, so "30" came out as "3": focus
     * went with the old input after the first keystroke. */
    function refreshPreview() {
      util.clear(previewSlot);
      var predicted = previewCard();
      if (predicted) { previewSlot.appendChild(predicted); }
      if (previewButton) {
        previewButton.disabled = busy || form.amount === '' || Number(form.amount) <= 0;
        previewButton.textContent = busy ? 'Checking…' : 'Preview';
      }
    }

    function setBusy(next) {
      busy = next;
      refreshPreview();
    }

    function invalidatePreview() {
      preview = null;
      refreshPreview();
    }

    function cutoffLabel() {
      var unit = null;
      for (var i = 0; i < UNITS.length; i++) {
        if (UNITS[i].value === form.unit) { unit = UNITS[i]; }
      }
      var label = unit ? unit.label : 'days';
      return form.amount + ' ' + (form.amount === 1 ? label.replace(/s$/, '') : label);
    }

    function requestBody(extra) {
      var body = {
        older_than: String(form.amount) + form.unit,
        include_unfinished: form.includeUnfinished,
        by_import_date: form.byImportDate
      };
      if (form.keepMin !== null && form.keepMin !== '') {
        body.keep_min = Number(form.keepMin);
      }
      if (extra) {
        for (var key in extra) {
          if (Object.prototype.hasOwnProperty.call(extra, key)) { body[key] = extra[key]; }
        }
      }
      return body;
    }

    function numberField(id, label, value, onChange, hint) {
      var input = el('input', {
        className: 'input',
        attrs: { id: id, type: 'number', min: '0', step: '1', value: String(value), inputmode: 'numeric' },
        on: {
          input: function (event) { onChange(event.target.value); }
        }
      });
      return el('div', { className: 'field' }, [
        el('label', { className: 'field__label', attrs: { for: id }, text: label }),
        input,
        hint ? el('div', { className: 'field__hint', text: hint }) : null
      ]);
    }

    function checkboxField(id, label, checked, onChange, hint) {
      var input = el('input', {
        attrs: { id: id, type: 'checkbox' },
        on: { change: function (event) { onChange(event.target.checked); } }
      });
      input.checked = !!checked;
      return el('div', { className: 'field field--check' }, [
        el('label', { className: 'check', attrs: { for: id } }, [
          input,
          el('span', { text: label })
        ]),
        hint ? el('div', { className: 'field__hint', text: hint }) : null
      ]);
    }

    function unitSelect() {
      var select = el('select', {
        className: 'select',
        attrs: { id: 'th-retention-unit', 'aria-label': 'Unit' },
        on: {
          change: function (event) {
            form.unit = event.target.value;
            invalidatePreview();
          }
        }
      });
      for (var i = 0; i < UNITS.length; i++) {
        var option = el('option', { attrs: { value: UNITS[i].value }, text: UNITS[i].label });
        if (UNITS[i].value === form.unit) { option.selected = true; }
        select.appendChild(option);
      }
      return el('div', { className: 'field' }, [
        el('label', { className: 'field__label', attrs: { for: 'th-retention-unit' }, text: 'Unit' }),
        select
      ]);
    }

    function code(text) {
      return el('code', { text: text });
    }

    function mono(text) {
      return el('span', { className: 'mono', text: text });
    }

    /* Where results are stored. The kind of database is shown to everyone; where
     * it lives only to administrators, because a host name, a database user and
     * a home directory are a small map of the infrastructure — the server sends
     * null for those fields to anyone else. */
    function databaseCard() {
      var db = server.database || {};
      var rows = [
        ['Engine', db.server || db.label || db.backend || 'unknown'],
        ['Location', db.location ? mono(db.location)
          : el('span', { className: 'muted' }, [code('test-hub db check'), ' on the host prints it'])],
        server.artifacts_dir ? ['Artifacts', mono(server.artifacts_dir)] : null,
        server.settings_file ? ['Saved settings', mono(server.settings_file)] : null
      ];
      return ui.card({
        title: 'Database',
        hint: 'Set on the server, not from here',
        body: [
          ui.kv(rows),
          el('div', { className: 'stack--sm' }, [
            el('p', { className: 'muted' }, [
              'To switch, run ', code('test-hub init'), ' on the host — or set ',
              code('TEST_HUB_DATABASE_URL'), ' — then restart ', code('test-hub serve'),
              '. The new database starts empty: nothing is copied across.'
            ]),
            el('p', {
              className: 'muted',
              text: 'There is no switch on this page, on purpose: a control that repoints ' +
                'the database is one that can send every result somewhere else.'
            }),
            dockerHint(db.backend)
          ])
        ]
      });
    }

    /* A long command that wraps only where a person would break it: after a
     * space or a "/". Browsers also break after a hyphen, and "test-hub-" over
     * "postgres" reads as two words to anyone retyping it. Each piece is an
     * unbreakable span, joined by <wbr> — which copies as nothing, so the
     * clipboard gets the command exactly. */
    function commandBlock(text) {
      var block = el('pre', { className: 'pre pre--wrap pre--command' });
      var pieces = text.match(/[^ /]*[ /]|[^ /]+$/g) || [text];
      for (var i = 0; i < pieces.length; i++) {
        if (i) { block.appendChild(document.createElement('wbr')); }
        block.appendChild(el('span', { text: pieces[i] }));
      }
      return block;
    }

    /* Where a PostgreSQL server comes from when there is none yet: Docker, on
     * this machine. Open on a SQLite server, where it is the next step; folded
     * on a PostgreSQL one, where it is only a reminder. Native <details>, so
     * the browser keeps the open state and the page keeps none. */
    function dockerHint(backend) {
      return el('details', { className: 'disclosure', attrs: { open: backend !== 'postgresql' } }, [
        el('summary', { className: 'disclosure__summary' }, [
          el('span', { className: 'disclosure__chevron' }, ui.icon('chevron', 16)),
          el('span', { text: 'No PostgreSQL server yet? Run one in Docker' })
        ]),
        el('div', { className: 'disclosure__body' }, [
          commandBlock(DOCKER_POSTGRES),
          el('p', {}, [
            'It is ready when ', code('docker exec test-hub-postgres pg_isready -U test_hub'),
            ' says “accepting connections”. Then run ', code('test-hub init'),
            ', choose PostgreSQL, press Enter for the host, port, database and user, type the ',
            'password ', code('test_hub'), ', and restart ', code('test-hub serve'), '.'
          ]),
          el('p', { className: 'muted' }, [
            'For trying it on this machine: the port is published on 127.0.0.1 only, and the ',
            'named volume keeps the results if the container is removed. After a reboot, ',
            code('docker start test-hub-postgres'), '. Anywhere else, choose a real password.'
          ])
        ])
      ]);
    }

    /* How a CI token is set up. Instructions, not a control: creating one is a
     * step on the server (only its hash is stored there) and the token itself
     * belongs to whoever publishes — neither passes through this page. The
     * steps that differ by platform sit behind a switch, starting on the
     * reader's own; its choice survives the page re-rendering for the form. */
    function tokensCard() {
      var os = TOKEN_OS[tokenOs] ? tokenOs : 'linux';
      var file = el('span', { className: 'mono' });
      var save = el('pre', { className: 'pre pre--wrap' });
      var pick = ui.segmented({
        label: 'Your system',
        bare: true,
        options: [
          { value: 'macos', label: 'macOS' },
          { value: 'linux', label: 'Linux' },
          { value: 'windows', label: 'Windows' }
        ],
        value: os,
        onChange: function (value) { show(value); }
      });

      function show(value) {
        tokenOs = value;
        file.textContent = TOKEN_OS[value].file;
        save.textContent = TOKEN_OS[value].save;
        pick.sync(value);
      }
      show(os);

      return ui.card({
        title: 'Publishing tokens',
        hint: 'Set on the server, not from here',
        body: [
          ui.kv([
            ['Authentication', server.auth_enabled
              ? 'on — publishing needs a token'
              : 'off — anything that can reach this server can publish']
          ]),
          el('ol', { className: 'howto' }, [
            el('li', {}, [
              'On the server, run ', code('test-hub init'), ' and answer yes to ',
              '“Create a token for CI”: it prints the token once and saves only its hash. ',
              'Or run ', code('test-hub token create'), ' and add the hash to the settings ',
              'file yourself, single quotes included: ',
              code("TEST_HUB_API_TOKEN_HASHES='pbkdf2_sha256$…'"), '.'
            ]),
            el('li', {}, ['Restart ', code('test-hub serve'), ': it reads the settings file when it starts.']),
            el('li', {}, [
              'Where tests publish from, set ', code('TEST_HUB_TOKEN'),
              ' to the token — the ', code('ths_…'), ' value, never the hash.'
            ])
          ]),
          el('div', { className: 'stack--sm' }, [
            el('div', { className: 'stack--sm howto__os' }, [
              pick.el,
              ui.kv([['Settings file', file]]),
              save
            ]),
            el('p', { className: 'muted' }, [
              'To rotate a token, do the same again and replace the old line rather than ',
              'adding a second. While a token is set, this page can still be read, but ',
              'clearing old data moves to ', code('test-hub prune'), ' on the host.'
            ])
          ])
        ]
      });
    }

    function policyCard() {
      var rows = [
        ['Configured default', settings.retention_days
          ? settings.retention_days + ' days'
          : 'none — this server deletes nothing on its own'],
        ['Runs kept per project', String(settings.min_runs)],
        ['New artifacts protected for', settings.grace_hours + ' hours']
      ];
      return ui.card({
        title: 'Policy',
        hint: 'Set on the server, not from here',
        body: [
          ui.kv(rows),
          el('p', { className: 'muted' }, [
            'Nothing is deleted automatically. Retention runs when somebody runs it — ',
            'here, or with ', code('test-hub prune'), ' on the host. The default cutoff is ',
            code('TEST_HUB_RETENTION_DAYS'), ', set in the settings file like any other setting.'
          ])
        ]
      });
    }

    function formCard() {
      return ui.card({
        title: 'Clear old data',
        hint: 'Runs, their tests and attempts, and any artifacts nothing else uses',
        body: [
          el('div', { className: 'formgrid' }, [
            numberField('th-retention-amount', 'Delete runs older than', form.amount, function (value) {
              form.amount = value === '' ? '' : Number(value);
              invalidatePreview();
            }),
            unitSelect(),
            numberField(
              'th-retention-keep', 'Always keep per project',
              form.keepMin === null ? settings.min_runs : form.keepMin,
              function (value) { form.keepMin = value; invalidatePreview(); },
              'Newest runs kept whatever their age'
            )
          ]),
          checkboxField('th-retention-unfinished', 'Include queued and running runs',
            form.includeUnfinished,
            function (value) { form.includeUnfinished = value; invalidatePreview(); },
            'Off by default: one of these may be a suite that is still going'),
          checkboxField('th-retention-imported', 'Use the date it was imported',
            form.byImportDate,
            function (value) { form.byImportDate = value; invalidatePreview(); },
            'Instead of the date the run happened'),
          el('div', { className: 'formactions' }, [
            previewButton = el('button', {
              className: 'btn btn--primary',
              attrs: { type: 'button', disabled: busy || form.amount === '' || Number(form.amount) <= 0 },
              text: busy ? 'Checking…' : 'Preview',
              on: { click: doPreview }
            }),
            el('span', { className: 'muted', text: 'Nothing is deleted until you confirm.' })
          ])
        ]
      });
    }

    function previewCard() {
      if (preview === null) { return null; }
      if (!preview.runs) {
        return ui.card({
          title: 'Preview',
          body: ui.emptyState({
            title: 'Nothing to delete',
            hint: 'No run is older than ' + cutoffLabel() + ', once the per-project floor is applied.'
          })
        });
      }

      var deleted = preview.deleted || {};
      var rows = [
        ['Runs', util.formatNumber(preview.runs)],
        ['Suites', util.formatNumber(deleted.suites || 0)],
        ['Tests', util.formatNumber(deleted.test_cases || 0)],
        ['Attempts', util.formatNumber(deleted.attempts || 0)],
        ['Events', util.formatNumber(deleted.events || 0)],
        ['Artifact rows', util.formatNumber(deleted.artifacts || 0)]
      ];
      if (preview.blobs_unlinked) {
        rows.push(['Artifact files', util.formatNumber(preview.blobs_unlinked) +
          ' (' + util.formatBytes(preview.bytes_freed) + ')']);
      }

      var notes = [];
      if (preview.oldest && preview.newest) {
        notes.push('Spanning ' + util.formatDate(preview.oldest) + ' to ' +
          util.formatDate(preview.newest) + '.');
      }
      if (preview.protected) {
        notes.push(preview.protected + ' run(s) are held back by the per-project floor.');
      }
      if (preview.skipped_live) {
        notes.push(preview.skipped_live + ' run(s) past the cutoff are still queued or ' +
          'running and will be left alone.');
      }
      if (preview.blobs_retained) {
        notes.push(preview.blobs_retained + ' artifact file(s) stay: another run still ' +
          'uses them, or they are too new to collect.');
      }

      var projects = [];
      var byProject = preview.by_project || {};
      for (var key in byProject) {
        if (Object.prototype.hasOwnProperty.call(byProject, key)) {
          projects.push({ project: key, runs: byProject[key] });
        }
      }
      projects.sort(function (a, b) { return b.runs - a.runs; });

      return ui.card({
        title: 'This would be deleted',
        hint: 'Runs older than ' + cutoffLabel(),
        body: [
          ui.banner({
            tone: 'warn',
            icon: 'alert',
            title: util.formatNumber(preview.runs) + ' run(s), ' +
              util.formatNumber(preview.rows) + ' rows in total',
            text: 'This cannot be undone. Export the window first if you want a copy.'
          }),
          ui.kv(rows),
          projects.length ? ui.table({
            columns: [
              { key: 'project', label: 'Project' },
              { key: 'runs', label: 'Runs', align: 'right' }
            ],
            rows: projects
          }) : null,
          notes.length ? el('ul', { className: 'notes' }, notes.map(function (note) {
            return el('li', { text: note });
          })) : null,
          el('div', { className: 'formactions' }, [
            el('button', {
              className: 'btn btn--danger',
              attrs: { type: 'button', disabled: busy },
              text: busy ? 'Deleting…' : 'Delete ' + util.formatNumber(preview.runs) + ' run(s)',
              on: { click: doPrune }
            }),
            el('button', {
              className: 'btn btn--sm',
              attrs: { type: 'button', disabled: busy },
              text: 'Cancel',
              on: { click: invalidatePreview }
            })
          ])
        ]
      });
    }

    function resultCard(result) {
      var postgres = server && server.database && server.database.backend === 'postgresql';
      var note = postgres
        ? 'PostgreSQL reuses the freed space as autovacuum reaches it; ' +
          '`test-hub prune --vacuum` on the host does that at once.'
        : 'The database file has not shrunk — SQLite reuses the freed pages. ' +
          'Run `test-hub prune --vacuum` on the host to return them to the filesystem.';
      return ui.card({
        title: 'Done',
        body: [
          ui.banner({
            icon: 'check',
            title: 'Deleted ' + util.formatNumber(result.runs) + ' run(s), ' +
              util.formatNumber(result.rows) + ' rows',
            text: result.blobs_unlinked
              ? 'Freed ' + util.formatBytes(result.bytes_freed) + ' of artifacts. ' + note
              : note
          })
        ]
      });
    }

    /* Why this page cannot clear data, and what can. Deleting needs the admin
     * scope (ADR-0002 D8), and this page never sends a token — so the cause is
     * named exactly: a token being set, or a server other machines can reach.
     * Never the database: retention is the same on SQLite and PostgreSQL. */
    function unavailableCard() {
      var tokens = !!(server && server.auth_enabled);
      return ui.card({
        title: 'Retention',
        hint: 'Clearing old data',
        body: el('div', { className: 'stack--sm' }, [
          el('p', {}, tokens
            ? ['A publishing token is set, so authentication is on — and deleting then needs ',
               'an administrator token, which this page has no way to send. It is the token, ',
               'not the database: retention works the same on SQLite and PostgreSQL.']
            : ['This server can be reached from other machines, so deleting needs an ',
               'administrator token — which this page has no way to send.']),
          el('p', {}, ['On the host, ', code('test-hub prune'), ' does the same — preview first:']),
          el('pre', {
            className: 'pre pre--wrap',
            text: 'test-hub prune --older-than 90d --dry-run\ntest-hub prune --older-than 90d'
          }),
          el('p', { className: 'muted' }, tokens
            ? ['To clear data from this page again, remove the token: run ',
               code('test-hub init'), ' and answer no to keeping it, then restart ',
               code('test-hub serve'), '. Scripts can prune over the API with an administrator ',
               'token (', code('test-hub token create --admin'), ').']
            : ['Scripts can prune over the API with an administrator token (',
               code('test-hub token create --admin'), ').'])
        ])
      });
    }

    function render() {
      util.clear(body);
      if (settings === null) {
        body.appendChild(ui.loadingBlock('Loading settings', 'text', 3));
        return;
      }
      if (settings.lastResult) {
        body.appendChild(resultCard(settings.lastResult));
      }
      if (server) {
        body.appendChild(databaseCard());
        body.appendChild(tokensCard());
      }
      if (!settings.admin) {
        body.appendChild(unavailableCard());
        return;
      }
      body.appendChild(policyCard());
      body.appendChild(formCard());
      body.appendChild(previewSlot);
      refreshPreview();
    }

    function fail(error) {
      util.clear(body);
      body.appendChild(ui.errorState({
        title: 'That did not work',
        error: error,
        onRetry: function () { load(); }
      }));
    }

    /* ------------------------------------------------------------ actions */

    function doPreview() {
      setBusy(true);
      provider.previewPrune(requestBody()).then(function (result) {
        preview = result;
        busy = false;
        refreshPreview();
      })['catch'](function (error) {
        busy = false;
        fail(error);
      });
    }

    function doPrune() {
      if (!preview || !preview.runs) { return; }
      setBusy(true);
      provider.runPrune(requestBody({ confirm: true })).then(function (result) {
        settings.lastResult = result;
        preview = null;
        busy = false;
        render();
        // The overview and run list are now wrong by exactly what was deleted.
        ctx.store.reload();
      })['catch'](function (error) {
        busy = false;
        fail(error);
      });
    }

    function load() {
      util.clear(body);
      body.appendChild(ui.loadingBlock('Loading settings', 'text', 3));
      var retention = provider.getRetention
        ? provider.getRetention()
        : Promise.resolve({ admin: false });
      // The Database card is information, not a control: a server too old to
      // answer, or one that fails to, leaves the retention controls as they were.
      var serverInfo = provider.getServer
        ? provider.getServer()['catch'](function () { return null; })
        : Promise.resolve(null);
      // Both, then one render — so the page does not jump when the second lands.
      Promise.all([retention, serverInfo]).then(function (results) {
        settings = results[0] || { admin: false };
        server = results[1];
        if (settings.retention_days) {
          form.amount = settings.retention_days;
          form.unit = 'd';
        }
        render();
      })['catch'](function (error) {
        fail(error);
      });
    }

    load();

    return {
      el: root,
      update: function () { /* nothing here follows the live stream */ },
      destroy: function () { /* no listeners of its own */ }
    };
  }

  TestHub.views = TestHub.views || {};
  TestHub.views.settings = { create: create };
})(window, document);
