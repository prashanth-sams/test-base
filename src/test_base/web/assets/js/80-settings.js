/* Test Base — the settings menu in the header.
 *
 * Two things about this menu are decisions rather than defaults.
 *
 * **It says who you are, not who you might be.** The first line is the
 * principal the server resolved for this page (GET /me, ADR-0006): a person
 * the proxy signed in, a token this browser signed in with, the local
 * administrator of a laptop, or nobody. There is no avatar and no profile —
 * Test Base keeps no accounts — and signing in or out is on the Settings page,
 * where there is room for a form; a dropdown closes the moment focus moves.
 *
 * **The display preference is not in here.** The dark-mode switch lives at the
 * foot of the navigation rail (`ui.themeSwitch`), where it is one click rather
 * than two and visible without opening anything. What is left in this menu is
 * the doorway to Settings (retention, and how this server is set up), Help, and
 * the About block — the things you go looking for rather than flip in passing.
 */
(function (window, document) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var ui = TestBase.ui;
  var el = util.el;

  function aboutRow(label, value) {
    if (!value) { return null; }
    return el('div', { className: 'menu__row' }, [
      el('span', { className: 'menu__row-key', text: label }),
      el('span', { className: 'menu__row-value', text: value })
    ]);
  }

  /* The About block answers "what am I looking at": which server, which
   * version of it, and which schema that version speaks. */
  function aboutRows(provider) {
    var meta = provider.meta || {};
    return [
      aboutRow('Source', 'Live server'),
      aboutRow('Version', meta.generator_version ? 'test-base ' + meta.generator_version : null),
      aboutRow('Schema', meta.schema_version ? 'v' + meta.schema_version : null),
      aboutRow('API', meta.apiBase || '/api/v1')
    ];
  }

  //: How a principal proved itself, said for a person (test_base.domain.access.AuthMethod).
  var VIA = {
    token: 'with a token',
    env: 'with a token from the server’s environment',
    proxy: 'by your sign-in proxy',
    session: 'in this browser, with a token',
    loopback: 'as this machine’s administrator',
    open: 'not signed in',
    cli: 'on the host'
  };

  function accountRows(me) {
    if (!me) { return []; }
    if (!me.authenticated) {
      return [aboutRow('You', 'Not signed in')];
    }
    return [
      aboutRow('You', me.name + (me.admin ? ' · administrator' : '')),
      aboutRow('Signed in', VIA[me.via] || me.via)
    ];
  }

  function create(ctx) {
    var provider = (ctx && ctx.provider) || {};
    var store = ctx && ctx.store;

    var account = el('div', { className: 'menu__about' });
    var about = el('div', { className: 'menu__about' });

    /* Rebuilt on every open rather than once at mount. The live provider learns
     * the server's version a round trip after boot (see `serverInfo`), so a
     * block built at mount time would be permanently missing the two rows that
     * make it worth having. */
    function fillAbout() {
      var me = store && store.state ? store.state.me : null;
      var rows = accountRows(me);
      util.replace(account, rows.length ? ui.menuSection('Account', rows.concat([
        item('#/settings', 'shield', me && me.via === 'session' ? 'Sign out\u2026'
          : (me && me.authenticated ? 'Signed in' : 'Sign in with a token\u2026'))
      ])) : []);
      util.replace(about, ui.menuSection('About', aboutRows(provider)));
    }

    var control = ui.menu({
      id: 'tb-settings-menu',
      icon: 'gear',
      label: 'Settings',
      title: 'Settings',
      onOpen: fillAbout
    });

    /* Retention lives on a page, not in here. A dropdown is the wrong shape for
     * something irreversible — it is small, it closes when focus moves, and a
     * dropdown is no place to put "delete 4,000 rows" one stray click from
     * anything else. This is the doorway; the preview and the confirmation are
     * on the page. */
    function item(href, icon, label) {
      return el('a', {
        className: 'menu__item',
        attrs: { role: 'menuitem', href: href },
        on: { click: function () { control.close(); } }
      }, [
        ui.icon(icon, 17),
        el('span', { className: 'menu__item-label', text: label })
      ]);
    }

    util.appendChild(control.panel, [
      account,
      ui.menuSection('Test Base', [
        item('#/settings', 'gear', 'Settings\u2026'),
        item('#/help', 'help', 'Help')
      ]),
      about
    ]);
    fillAbout();

    return {
      el: control.el,
      menu: control,
      destroy: control.destroy
    };
  }

  TestBase.settings = { create: create };
})(window, document);
