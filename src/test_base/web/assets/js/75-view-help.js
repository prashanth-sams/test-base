/* Test Base — the help page.
 *
 * How things are set up lives here; the settings themselves live on the
 * Settings page. Instructions on a settings page crowd out the one control on
 * it that matters, and settings in a help page get read and not found — so
 * each page links to the other instead of repeating it.
 *
 * Six sections, each reachable directly at #/help/<id>, so a Settings row, an
 * error message or a colleague can point at the paragraph that answers it:
 *
 *   database         SQLite or PostgreSQL, and switching between them
 *   postgres         a PostgreSQL in Docker, for trying it on one machine
 *   tokens           publishing tokens, step by step, per platform
 *   gates            quality gates: setting one, and checking pull requests
 *   retention        clearing old data: Settings, the terminal, a schedule
 *   troubleshooting  the messages people actually meet, and what fixes each
 *
 * Every command has a Copy button. The page reads one thing from the server —
 * GET /server, through the provider like every view — to say which of the
 * instructions apply here ("this server uses SQLite"); without it, the page is
 * the same minus those lines.
 */
(function (window, document) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var ui = TestBase.ui;
  var el = util.el;

  var SECTIONS = [
    { id: 'database', title: 'Database', icon: 'database' },
    { id: 'postgres', title: 'PostgreSQL in Docker', icon: 'layers' },
    { id: 'tokens', title: 'Publishing tokens', icon: 'shield' },
    { id: 'gates', title: 'Quality gates', icon: 'check' },
    { id: 'retention', title: 'Retention', icon: 'archive' },
    { id: 'troubleshooting', title: 'Troubleshooting', icon: 'bug' }
  ];

  /* A PostgreSQL to try Test Base against, on this machine. The port is bound to
   * 127.0.0.1 because the image makes POSTGRES_USER a superuser, and a password
   * printed on this page must not be reachable from the network; the named
   * volume keeps the results when the container is removed and run again. */
  var DOCKER_POSTGRES = 'docker run -d --name test-base-postgres ' +
    '-e POSTGRES_USER=test_base -e POSTGRES_PASSWORD=test_base -e POSTGRES_DB=test_base ' +
    '-p 127.0.0.1:5432:5432 -v test-base-postgres:/var/lib/postgresql/data postgres:17-alpine';

  /* Where `test-base init` keeps its settings (test_base.config.default_config_file),
   * how to open that file, and how each platform's shell keeps a variable for
   * every new terminal. */
  var PLATFORMS = {
    macos: {
      file: '~/Library/Application Support/test-base/config.env',
      label: 'macOS',
      edit: 'open -e ~/Library/Application\\ Support/test-base/config.env',
      save: "echo 'export TEST_BASE_TOKEN=ths_…' >> ~/.zshrc\nsource ~/.zshrc"
    },
    linux: {
      file: '~/.config/test-base/config.env',
      label: 'Linux',
      edit: 'nano ~/.config/test-base/config.env',
      save: "echo 'export TEST_BASE_TOKEN=ths_…' >> ~/.bashrc\nsource ~/.bashrc"
    },
    windows: {
      file: '%APPDATA%\\test-base\\config.env',
      label: 'Windows',
      edit: 'notepad $env:APPDATA\\test-base\\config.env',
      save: 'setx TEST_BASE_TOKEN "ths_…"\n$env:TEST_BASE_TOKEN = "ths_…"'
    }
  };

  /* The reader's own platform, to open the token steps on. A guess from the
   * user agent, so it only chooses which tab is open first. */
  function guessPlatform() {
    var agent = (window.navigator && window.navigator.userAgent) || '';
    if (/Windows/i.test(agent)) { return 'windows'; }
    if (/Mac OS|Macintosh|iPhone|iPad/i.test(agent)) { return 'macos'; }
    return 'linux';
  }

  /* ------------------------------------------------------------- pieces */

  function code(text) {
    return el('code', { text: text });
  }

  function strong(text) {
    return el('strong', { text: text });
  }

  function para(children, className) {
    return el('p', { className: className || null }, children);
  }

  function subhead(text) {
    return el('h3', { className: 'helpsub', text: text });
  }

  /* A command that wraps only where a person would break it: after a space or
   * a "/" — and, inside a long piece, after "=" or ":". Browsers also break
   * after a hyphen, and "test-base-" over "postgres" reads as two words to
   * anyone retyping it. Each piece is an unbreakable span, joined by <wbr> —
   * which copies as nothing. */
  function commandPre(text) {
    var block = el('pre', { className: 'pre pre--wrap pre--command codeblock__pre' });
    var pieces = [];
    (text.match(/[^ /]*[ /]|[^ /]+$/g) || [text]).forEach(function (piece) {
      if (piece.length <= 24) { pieces.push(piece); return; }
      pieces.push.apply(pieces, piece.match(/[^=:]*[=:]|[^=:]+$/g) || [piece]);
    });
    for (var i = 0; i < pieces.length; i++) {
      if (i) { block.appendChild(document.createElement('wbr')); }
      block.appendChild(el('span', { text: pieces[i] }));
    }
    return block;
  }

  /* The Clipboard API where the page is a secure context (localhost is); a
   * hidden textarea and execCommand where it is not, as on a team server
   * reached over plain HTTP. Either way a promise, so the button can say what
   * happened. */
  function writeClipboard(text) {
    if (window.navigator.clipboard && window.isSecureContext) {
      return window.navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var area = el('textarea', {
        className: 'sr-only',
        attrs: { readonly: true, 'aria-hidden': 'true', tabindex: '-1' }
      });
      area.value = text;
      document.body.appendChild(area);
      area.select();
      var copied = false;
      try { copied = document.execCommand('copy'); } catch (error) { copied = false; }
      document.body.removeChild(area);
      if (copied) { resolve(); } else { reject(new Error('the browser refused to copy')); }
    });
  }

  function selectContents(node) {
    var selection = window.getSelection && window.getSelection();
    if (!selection) { return; }
    var range = document.createRange();
    range.selectNodeContents(node);
    selection.removeAllRanges();
    selection.addRange(range);
  }

  /* A command to copy. When copying is refused the text is selected instead,
   * so the reader's own Ctrl+C still works. */
  function codeBlock(text, what) {
    var pre = commandPre(text);
    var label = el('span', { text: 'Copy', attrs: { 'aria-live': 'polite' } });
    var glyph = ui.icon('copy', 14);
    var reset = null;
    var button = el('button', {
      className: 'codeblock__copy',
      attrs: { type: 'button', title: 'Copy ' + (what || 'this command') },
      on: {
        click: function () {
          writeClipboard(text).then(function () {
            say('Copied', 'check');
          }, function () {
            selectContents(pre);
            say('Press Ctrl+C', 'copy');
          });
        }
      }
    }, [glyph, label]);

    /* The word for a screen and a screen reader; the check for a phone, where
     * the word is hidden to keep the button small. */
    function say(message, icon) {
      label.textContent = message;
      var next = ui.icon(icon, 14);
      button.replaceChild(next, glyph);
      glyph = next;
      window.clearTimeout(reset);
      reset = window.setTimeout(function () {
        label.textContent = 'Copy';
        var back = ui.icon('copy', 14);
        button.replaceChild(back, glyph);
        glyph = back;
      }, 1800);
    }

    return el('div', { className: 'codeblock' }, [pre, button]);
  }

  /* Numbered steps, joined by a line: a title, then what to do. */
  function steps(items) {
    return el('ol', { className: 'helpsteps' }, items.map(function (item) {
      return el('li', { className: 'helpsteps__item' }, [
        el('div', { className: 'helpsteps__title', text: item.title }),
        el('div', { className: 'helpsteps__body' }, item.body)
      ]);
    }));
  }

  function callout(tone, icon, children) {
    return el('div', { className: 'callout callout--' + tone }, [
      el('span', { className: 'callout__icon' }, ui.icon(icon, 16)),
      el('div', { className: 'callout__body' }, children)
    ]);
  }

  /* "On this server: …" — which of the instructions around it apply here.
   * Filled once the server has answered; empty and hidden until then. */
  function nowLine() {
    return el('p', { className: 'helpnow', attrs: { hidden: true } });
  }

  function fillNow(node, children) {
    util.clear(node);
    util.appendChild(node, [el('span', { className: 'helpnow__dot' }), el('span', {}, children)]);
    node.hidden = false;
  }

  function section(spec, body) {
    return el('section', {
      className: 'card helpsection',
      attrs: { id: 'help-' + spec.id, 'aria-labelledby': 'help-' + spec.id + '-title' }
    }, [
      el('div', { className: 'card__head' }, [
        el('div', { className: 'row row--tight' }, [
          el('span', { className: 'card__icon' }, ui.icon(spec.icon, 18)),
          el('h2', { className: 'card__title', attrs: { id: 'help-' + spec.id + '-title' }, text: spec.title })
        ])
      ]),
      el('div', { className: 'card__body helpsection__body' }, body)
    ]);
  }

  /* ------------------------------------------------------------ the view */

  function create(ctx) {
    var provider = ctx.provider;
    var platform = guessPlatform();
    var now = { database: nowLine(), tokens: nowLine(), gates: nowLine(), retention: nowLine() };
    var links = {};
    var sections = {};

    var root = el('div', {});
    root.appendChild(el('div', { className: 'page-head' }, [
      el('div', { className: 'page-head__titles' }, [
        el('h1', { text: 'Help' }),
        el('p', {
          className: 'page-head__sub',
          text: 'Setting up the database, publishing results, and keeping old data in check.'
        })
      ]),
      el('div', { className: 'page-head__actions' }, [
        ui.link('#/settings', 'Settings', 'btn btn--sm')
      ])
    ]));

    var nav = el('nav', { className: 'helpnav', attrs: { 'aria-label': 'Help topics' } }, [
      el('ul', { className: 'helpnav__list' }, SECTIONS.map(function (spec) {
        links[spec.id] = el('a', { className: 'helpnav__link', attrs: { href: '#/help/' + spec.id } }, [
          ui.icon(spec.icon, 16),
          el('span', { text: spec.title })
        ]);
        return el('li', {}, links[spec.id]);
      }))
    ]);

    var content = el('div', { className: 'helpcontent' }, [
      sections.database = section(SECTIONS[0], databaseBody()),
      sections.postgres = section(SECTIONS[1], postgresBody()),
      sections.tokens = section(SECTIONS[2], tokensBody()),
      sections.gates = section(SECTIONS[3], gatesBody()),
      sections.retention = section(SECTIONS[4], retentionBody()),
      sections.troubleshooting = section(SECTIONS[5], troubleshootingBody())
    ]);
    root.appendChild(el('div', { className: 'help' }, [nav, content]));

    /* ---------------------------------------------------- the sections */

    function databaseBody() {
      return [
        para(['Results are kept in ', strong('SQLite'), ' by default — one file on this ',
          'machine, nothing to install. ', strong('PostgreSQL'), ' suits a shared server: ',
          'managed backups, replication, other tools reading the data. The API, the command ',
          'line and this dashboard work the same on both.'], 'helplead'),
        now.database,
        subhead('Switch to PostgreSQL'),
        steps([
          { title: 'Have a server', body: [
            para(['Any PostgreSQL, with a database its user owns:']),
            codeBlock("CREATE ROLE test_base LOGIN PASSWORD '…';\nCREATE DATABASE test_base OWNER test_base;", 'the SQL'),
            para(['None yet? ', ui.link('#/help/postgres', 'Start one in Docker'), '.'])
          ] },
          { title: 'Install the driver', body: [codeBlock('pip install "test-base[postgres]"')] },
          { title: 'Run the setup', body: [
            codeBlock('test-base init'),
            para(['Choose ', code('2'), ' for PostgreSQL. It checks that the server answers, ',
              'creates the tables, and can keep the password in ', code('~/.pgpass'), '.'])
          ] },
          { title: 'Restart the server', body: [
            codeBlock('test-base serve'),
            para(['A running server reads the database setting when it starts.'])
          ] }
        ]),
        callout('info', 'layers', [
          para(['Nothing is copied between databases: the new one starts empty, and ',
            code('init'), ' names the one whose runs stay behind. To switch back, run it again.'])
        ]),
        para(['Prefer an environment variable? Set ',
          code('TEST_BASE_DATABASE_URL=postgresql://user@host:5432/dbname'),
          ' wherever Test Base runs, instead of running ', code('init'), '.'], 'helpnote'),
        para(['Settings shows the database but never changes it: a control that repoints ',
          'the database is one that can send every result somewhere else, so the choice is ',
          'made where the server runs.'], 'helpnote')
      ];
    }

    function postgresBody() {
      return [
        para(['To try PostgreSQL on this machine, Docker runs one in a line.'], 'helplead'),
        steps([
          { title: 'Start PostgreSQL', body: [codeBlock(DOCKER_POSTGRES)] },
          { title: 'Wait until it is ready', body: [
            codeBlock('docker exec test-base-postgres pg_isready -U test_base'),
            para(['It says “accepting connections” when it is — a few seconds on the first start.'])
          ] },
          { title: 'Point Test Base at it', body: [
            codeBlock('test-base init'),
            para(['Choose ', code('2'), ', press Enter for the host, port, database and user, ',
              'and type the password ', code('test_base'), '. Say yes to keeping it in ',
              code('~/.pgpass'), '.'])
          ] },
          { title: 'Restart the server', body: [codeBlock('test-base serve')] }
        ]),
        callout('warn', 'shield', [
          para(['The port is published on ', code('127.0.0.1'), ' only: the image makes ',
            code('test_base'), ' a superuser, and ', code('-p 5432:5432'), ' would offer it to ',
            'your whole network. Anywhere but your own machine, choose a real password.'])
        ]),
        para(['The named volume keeps the results if the container is removed. After a reboot, ',
          code('docker start test-base-postgres'), ' brings it back.'], 'helpnote')
      ];
    }

    function tokensBody() {
      var platformSteps = el('div', {});
      var pick = ui.segmented({
        label: 'Your system',
        bare: true,
        options: Object.keys(PLATFORMS).map(function (key) {
          return { value: key, label: PLATFORMS[key].label };
        }),
        value: platform,
        onChange: function (value) {
          platform = value;
          pick.sync(value);
          util.replace(platformSteps, tokenSteps(PLATFORMS[value]));
        }
      });
      util.replace(platformSteps, tokenSteps(PLATFORMS[platform]));
      return [
        para(['A token decides who may publish. Without one, anything that can reach the server ',
          'can post results — fine on 127.0.0.1. With one, publishing needs it; reading the ',
          'dashboard never does.'], 'helplead'),
        now.tokens,
        el('div', { className: 'helpplatform' }, [
          el('span', { className: 'helpplatform__label', text: 'Your system' }),
          pick.el
        ]),
        platformSteps,
        callout('info', 'shield', [
          para(['The hash stays on the server; the token — ', code('ths_…'), ' — goes to whoever ',
            'publishes. To rotate, repeat these steps and replace the old line rather than adding ',
            'a second.'])
        ]),
        el('h3', { className: 'helpsub', text: 'Tokens you can name, limit and revoke' }),
        para(['Give a token a name and Test Base keeps it in its database instead — run this ',
          'where the server runs. It can be limited to some projects and roles, can expire, ',
          'shows when it was last used, and stops working the moment it is revoked, with no ',
          'restart:']),
        codeBlock("test-base token create --name ci-payments --project 'payments-*' --expires 90d"),
        codeBlock('test-base token list'),
        codeBlock('test-base token revoke ci-payments'),
        para(['Every token, and who issued and revoked each one, is also under Settings for an ',
          'administrator.'], 'helpnote'),
        el('h3', { className: 'helpsub', text: 'Who did what' }),
        para(['The audit log records who opened, published to and finished each run, every ',
          'import, every triage and gate change, every prune and every token issued or revoked — ',
          'in the same transaction as the change. Runs, failures and gates show their own ',
          'history; the whole log is in Settings, or on the host:']),
        codeBlock('test-base audit list --since 7d'),
        para(['Pruning runs never touches it. It is kept until you prune it yourself:'],
          'helpnote'),
        codeBlock('test-base audit prune --older-than 1y'),
        para(['While a token is set, Settings can no longer clear old data — ',
          ui.link('#/help/retention', 'see Retention'), '.'], 'helpnote')
      ];
    }

    function tokenSteps(p) {
      return steps([
        { title: 'Create a token', body: [
          codeBlock('test-base init'),
          para(['Answer yes to “Create a token for CI”. It prints the token once — copy it — and ',
            'saves only its hash, in ', code(p.file), '.']),
          el('details', { className: 'disclosure helpmore' }, [
            el('summary', { className: 'disclosure__summary' }, [
              el('span', { className: 'disclosure__chevron' }, ui.icon('chevron', 16)),
              el('span', { text: 'Or by hand' })
            ]),
            el('div', { className: 'disclosure__body' }, [
              codeBlock('test-base token create'),
              para(['Put the hash it prints in the settings file, single quotes included — create ',
                'the file if it is not there yet:']),
              codeBlock("TEST_BASE_API_TOKEN_HASHES='pbkdf2_sha256$…'", 'the line'),
              codeBlock(p.edit, 'the command that opens the file')
            ])
          ])
        ] },
        { title: 'Restart the server', body: [
          para(['Press ', el('kbd', { text: 'Ctrl+C' }), ' where it runs, then start it again — it ',
            'reads the settings file when it starts:']),
          codeBlock('test-base serve')
        ] },
        { title: 'Give the token to whoever publishes', body: [
          para(['In CI, as a secret named ', code('TEST_BASE_TOKEN'), '. On your own machine, for ',
            'every new terminal:']),
          codeBlock(p.save)
        ] },
        { title: 'Publish', body: [
          codeBlock('test-base publish results.xml --url http://127.0.0.1:8000 --project my-project ' +
            '--token-env TEST_BASE_TOKEN')
        ] }
      ]);
    }

    function retentionBody() {
      return [
        para(['Nothing is deleted on its own. Old runs go when someone clears them — from ',
          ui.link('#/settings', 'Settings'), ', or with ', code('test-base prune'),
          ' on the host — on SQLite and PostgreSQL alike.'], 'helplead'),
        now.retention,
        subhead('From Settings'),
        para(['Choose a cutoff, press Preview, check exactly what would go, then delete. It works ',
          'on a local server with no publishing token. With a token set, deleting needs an ',
          'administrator token, and the page has no way to send one.']),
        subhead('From the terminal'),
        el('div', { className: 'helppair' }, [
          para(['See what would go:']),
          codeBlock('test-base prune --older-than 90d --dry-run'),
          para(['Then delete it:']),
          codeBlock('test-base prune --older-than 90d')
        ]),
        subhead('On a schedule'),
        para(['Set a default cutoff in the settings file — ', code("TEST_BASE_RETENTION_DAYS='90'"),
          ' — and run the prune from cron, launchd or Task Scheduler. Each project keeps its ',
          'newest runs (', code('TEST_BASE_RETENTION_MIN_RUNS'), ', 5) whatever their age.']),
        codeBlock('0 3 * * * test-base prune --yes', 'the cron line'),
        subhead('Over the API'),
        para(['Scripts can prune with an administrator token — a separate list from publishing ',
          'tokens, so a token that lives in CI can never delete:']),
        codeBlock('test-base token create --admin'),
        para(['Put its hash in ', code('TEST_BASE_ADMIN_TOKEN_HASHES'), ', restart, then:']),
        codeBlock('curl -X POST http://127.0.0.1:8000/api/v1/retention/prune ' +
          '-H "Authorization: Bearer $TEST_BASE_ADMIN_TOKEN" -H "content-type: application/json" ' +
          '-d \'{"older_than":"90d","confirm":true}\''),
        subhead('Disk space'),
        para(['SQLite keeps its file the same size after a prune; ', code('test-base prune --vacuum'),
          ' gives the space back. PostgreSQL reuses it as autovacuum runs.'])
      ];
    }

    /* What a gate is, how a project gets one, and the one step that puts its
     * verdict on a pull request. The rules are listed with the flag that sets
     * each, because the flag is what a person types. */
    function gatesBody() {
      var rules = [
        ['--min-tests 1', 'At least this many tests ran — skipped ones did not. On unless set to 0, ',
          'so a report that lost every test cannot pass.'],
        ['--max-failures 0', 'At most this many tests failed, by their last attempt: a test that ',
          'passed on a retry did not fail.'],
        ['--min-pass-rate 95', 'The pass rate is at least this percentage.'],
        ['--max-flaky 0', 'At most this many tests both failed and passed within the run.'],
        ['--max-newly-failing 0', 'At most this many tests fail that did not fail in the run it is ',
          'compared with. Add --baseline-branch main to compare a pull request with main.'],
        ['--max-pass-rate-drop 2', 'The pass rate fell by at most this many points against that run.'],
        ['--max-new-failure-groups 0', 'At most this many failures never seen in any earlier run.'],
        ['--max-regressions 0', 'At most this many failures someone marked fixed came back.']
      ];
      return [
        para(['A quality gate says whether a run is good enough — ', strong('passed'), ', ',
          strong('failed'), ', or ', strong('pending'), ' while it is still going — by rules ',
          'each project chooses. The verdict is on every run’s page, and a pipeline can ',
          'put it on the pull request it tested.'], 'helplead'),
        now.gates,
        subhead('Set a project’s gate'),
        steps([
          { title: 'Have a token that may change it', body: [
            para(['An administrator token, or one with the maintain role on the project — a ',
              'role no publishing token can hold, so the token in CI cannot lower the bar its ',
              'own results are judged by. A local server without tokens needs none.']),
            codeBlock('test-base token create --name pay-lead --role maintain --project payments-api')
          ] },
          { title: 'Choose the rules', body: [
            codeBlock('test-base gate set --project payments-api --min-pass-rate 95 ' +
              '--max-newly-failing 0 --baseline-branch main'),
            para(['A project without a gate of its own is judged by the default: no test ',
              'failed, and at least one ran.'])
          ] }
        ]),
        subhead('Check a pull request'),
        para(['Once the tests have published, one step asks for the verdict and exits with it — ',
          code('0'), ' passed, ', code('1'), ' failed, ', code('75'), ' still running — so in ',
          'any CI the step itself is the gate:']),
        codeBlock('test-base gate check --project payments-api --run-key "$GITHUB_RUN_ID" --github',
          'the GitHub step'),
        para([code('--github'), ' also posts a commit status named ', code('test-base/<project>'),
          ', which branch protection can require, and ', code('--gitlab'), ' does the same on ',
          'GitLab. ', code('--comment'), ' keeps one comment on the pull request up to date.']),
        subhead('The rules'),
        el('div', { className: 'helpfaq' }, rules.map(function (rule) {
          return el('div', { className: 'helpfaq__item' }, [
            el('div', { className: 'helpfaq__q' }, [ui.icon('check', 16), code(rule[0])]),
            el('div', { className: 'helpfaq__a' }, [para(rule.slice(1))])
          ]);
        }))
      ];
    }

    function troubleshootingBody() {
      var items = [
        {
          message: 'cannot reach the PostgreSQL database … Connection refused',
          answer: [para(['Nothing is accepting connections there yet. Is PostgreSQL running? In ',
            'Docker it takes a few seconds: ', code('docker logs test-base-postgres'),
            ' says when it is ready. For ', code('localhost'), ', ', code('127.0.0.1'),
            ' skips IPv6.'])]
        },
        {
          message: 'fe_sendauth: no password supplied',
          answer: [para(['The server wants a password: type it at the Password prompt of ',
            code('test-base init'), ', and let it keep the password in ', code('~/.pgpass'), '.'])]
        },
        {
          message: 'password authentication failed for user …',
          answer: [para(['The password is wrong for that user — or that user does not exist on ',
            'the server.'])]
        },
        {
          message: '… cannot create tables in schema public',
          answer: [
            para(['Since PostgreSQL 15 the user must own the database. As a superuser:']),
            codeBlock('ALTER DATABASE test_base OWNER TO test_base;', 'the SQL')
          ]
        },
        {
          message: 'Settings says this page cannot delete data',
          answer: [para(['A publishing token is set. Use ', code('test-base prune'), ' instead — ',
            ui.link('#/help/retention', 'see Retention'), '.'])]
        },
        {
          message: 'init set up the wrong database',
          answer: [para(['Run ', code('test-base init'), ' again. It replaces the database, data ',
            'directory and tokens it saved, and keeps every other line of the settings file.'])]
        }
      ];
      return [
        el('div', { className: 'helpfaq' }, items.map(function (item) {
          return el('div', { className: 'helpfaq__item' }, [
            el('div', { className: 'helpfaq__q' }, [ui.icon('alert', 16), el('span', { text: item.message })]),
            el('div', { className: 'helpfaq__a' }, item.answer)
          ]);
        }))
      ];
    }

    /* ------------------------------------------------- this server */

    function describe(server) {
      var db = server.database || {};
      var engine = db.server || db.label || db.backend || 'an unknown database';
      fillNow(now.database, db.location
        ? ['This server uses ', strong(engine), ', at ', code(db.location), '.']
        : ['This server uses ', strong(engine), '.']);
      fillNow(now.tokens, server.auth_enabled
        ? ['On this server, publishing ', strong('needs a token'), '.']
        : ['On this server, publishing is ', strong('open'), ' — no token is set.']);
      fillNow(now.gates, server.admin
        ? ['On this server, changing a gate ', strong('needs no token'), ' — it is a local server ',
          'without tokens.']
        : ['On this server, changing a gate ', strong('needs the maintain role'),
          ' on the project, or an administrator token.']);
      fillNow(now.retention, server.admin
        ? ['On this server, ', ui.link('#/settings', 'Settings'), ' ', strong('can'), ' clear data.']
        : ['On this server, Settings ', strong('cannot'), ' clear data — ',
          server.auth_enabled ? 'a publishing token is set.' : 'other machines can reach it.']);
    }

    if (provider.getServer) {
      provider.getServer().then(function (server) {
        if (server) { describe(server); }
      })['catch'](function () { /* the page reads the same without these lines */ });
    }

    /* ------------------------------------------------------ routing */

    /* #/help/<id> opens at that section; the link for it is marked current.
     * The scroll is the page's own: the hash names a route, not an element,
     * so the browser would not do it. */
    function show(id) {
      for (var key in links) {
        if (Object.prototype.hasOwnProperty.call(links, key)) {
          if (key === id) {
            links[key].setAttribute('aria-current', 'true');
          } else {
            links[key].removeAttribute('aria-current');
          }
        }
      }
      if (id && sections[id] && sections[id].scrollIntoView) {
        sections[id].scrollIntoView({ block: 'start' });
      }
    }

    return {
      el: root,
      update: function (state, changed) {
        if (changed === 'route' && state && state.route && state.route.name === 'help') {
          show(state.route.params && state.route.params.section);
        }
      },
      destroy: function () { /* no listeners of its own */ }
    };
  }

  TestBase.views = TestBase.views || {};
  TestBase.views.help = { create: create };
})(window, document);
