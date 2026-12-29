/* Test Base — audit entries, said in words (ADR-0006 D6).
 *
 * The audit log answers "who did this" for the run page ("published by"), the
 * failure page ("marked fixed by") and the Settings page's log. All three read
 * the same entries, so the sentence an entry becomes is written once, here:
 * `describe` turns one entry into the words after the actor's name, and `list`
 * draws a short history of them.
 *
 * Every string comes from the server and is rendered as text, never as markup —
 * an actor's name is whatever a token was called, and a triage note is whatever
 * somebody typed.
 */
(function (window, document) {
  'use strict';

  var TestBase = window.TestBase = window.TestBase || {};
  var util = TestBase.util;
  var el = util.el;

  //: The entries that say a principal wrote results into a run.
  var PUBLISHING = { 'run.opened': true, 'run.published': true, 'import.created': true };

  function plain(value) {
    if (value === null || value === undefined || value === '') { return util.DASH; }
    if (Array.isArray(value)) { return value.map(plain).join(', '); }
    if (typeof value === 'object') { return JSON.stringify(value); }
    return String(value);
  }

  /* `min_pass_rate` reads as "min pass rate". */
  function humanKey(key) {
    return String(key).replace(/_/g, ' ');
  }

  function triageWords(changes) {
    var words = [];
    var status = changes.status;
    if (status) { words.push('marked it ' + plain(status.to)); }
    var owner = changes.owner;
    if (owner) { words.push(owner.to ? 'set the owner to ' + owner.to : 'cleared the owner'); }
    var issue = changes.issue_url;
    if (issue) { words.push(issue.to ? 'linked an issue' : 'removed the issue link'); }
    var note = changes.note;
    if (note) { words.push(note.to ? 'edited the note' : 'cleared the note'); }
    return words.length ? words.join(', ') : 'triaged it';
  }

  /* Only the rules that moved, in the order they sort — a gate has a dozen
   * rules and a change usually touches one. */
  function gateWords(changes) {
    var before = changes.before || {};
    var after = changes.after || {};
    if (!changes.before) { return 'set a gate'; }
    var keys = Object.keys(before).concat(Object.keys(after)).sort();
    var moved = [];
    for (var i = 0; i < keys.length; i++) {
      var key = keys[i];
      if (i > 0 && keys[i - 1] === key) { continue; }
      if (plain(before[key]) !== plain(after[key])) {
        moved.push(humanKey(key) + ' ' + plain(before[key]) + ' → ' + plain(after[key]));
      }
    }
    return moved.length ? 'changed the gate: ' + moved.join('; ') : 'saved the gate unchanged';
  }

  /** The words after the actor's name: "marked it fixed", "opened the run". */
  function describe(entry) {
    var changes = entry.changes || {};
    switch (entry.action) {
      case 'run.opened': return 'opened the run';
      case 'run.published': return 'sent results';
      case 'run.finished':
        return 'finished it' + (changes.status ? ' (' + changes.status + ')' : '') +
          (changes.shard ? ' — shard ' + changes.shard : '');
      case 'import.created':
        return 'imported ' + (plain(changes.files) || 'a report') +
          (changes.shard ? ' — shard ' + changes.shard : '');
      case 'failure.triaged': return triageWords(changes);
      case 'gate.set': return gateWords(changes);
      case 'gate.cleared': return 'removed the gate; the default applies';
      case 'retention.started': return 'started a prune of runs before ' + util.formatDate(changes.cutoff);
      case 'retention.pruned':
        return 'pruned ' + util.formatNumber(changes.runs || 0) + ' ' +
          util.pluralize(changes.runs || 0, 'run');
      case 'audit.pruned':
        return 'pruned ' + util.formatNumber(changes.deleted || 0) + ' audit ' +
          util.pluralize(changes.deleted || 0, 'entry', 'entries');
      case 'token.created': return 'issued the token ' + plain(changes.name);
      case 'token.revoked': return 'revoked the token ' + plain(changes.name);
      case 'access.granted': return 'granted ' + plain(changes.role) + ' to ' + plain(changes.subject);
      case 'access.removed': return 'removed ' + plain(changes.role) + ' from ' + plain(changes.subject);
      case 'access.denied':
        return 'was refused: needs ' + plain(changes.needed) +
          (changes.path ? ' for ' + changes.method + ' ' + changes.path : '');
      case 'session.started': return 'signed in';
      case 'session.ended': return 'signed out';
      default: return entry.action;
    }
  }

  /** The distinct names that wrote results into a run, oldest first. */
  function publishers(entries) {
    var seen = {};
    var names = [];
    var ordered = (entries || []).slice().reverse();
    for (var i = 0; i < ordered.length; i++) {
      var entry = ordered[i];
      if (!PUBLISHING[entry.action] || seen[entry.actor_id]) { continue; }
      seen[entry.actor_id] = true;
      names.push(entry.actor_name);
    }
    return names;
  }

  /** The newest entry with one of `actions`, or null. */
  function latest(entries, actions) {
    for (var i = 0; i < (entries || []).length; i++) {
      if (actions.indexOf(entries[i].action) !== -1) { return entries[i]; }
    }
    return null;
  }

  function when(stamp) {
    return el('span', {
      className: 'audit__when nowrap',
      attrs: { title: util.formatDateTime(stamp) },
      text: util.timeAgo(stamp)
    });
  }

  /** "alice marked it fixed · 3h ago", one line per entry, newest first. */
  function list(entries, options) {
    var opts = options || {};
    var shown = (entries || []).slice(0, opts.limit || 20);
    return el('ul', { className: 'audit' }, shown.map(function (entry) {
      return el('li', { className: 'audit__item' }, [
        el('span', { className: 'audit__who', attrs: { title: entry.actor_id + ' (' + entry.via + ')' },
          text: entry.actor_name }),
        el('span', { className: 'audit__what', text: describe(entry) }),
        when(entry.at)
      ]);
    }));
  }

  TestBase.audit = {
    describe: describe,
    publishers: publishers,
    latest: latest,
    list: list,
    when: when
  };
})(window, document);
