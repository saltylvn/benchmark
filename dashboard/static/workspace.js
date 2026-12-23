// Live refresh and small conveniences for the team workspace. Everything works without this file.
(function () {
  'use strict';
  var EVERY = 15000;
  var root = function () { return document.getElementById('ws-root'); };
  var stale = document.querySelector('.ws-stale');
  var unsaved = document.querySelector('.ws-unsaved');
  var dirty = null; // the form holding words nobody has saved yet
  var held = null;  // the submit waiting for an answer about those words
  var leaving = false;
  var checking = false;

  function dress() {
    document.querySelectorAll('time[datetime]').forEach(function (t) {
      var d = new Date(t.dateTime);
      if (!isNaN(d)) t.textContent = d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    });
    dirty = document.querySelector('form[data-dirty]');
    // A page shown in answer to a form keeps the form's address. Reloading that would send it again.
    if (location.pathname + location.search !== root().dataset.here && /\/work\/items\/[^/]+\/./.test(location.pathname)) history.replaceState(null, '', root().dataset.here);
    if (navigator.clipboard) document.querySelectorAll('[data-copy-button]').forEach(function (b) { b.hidden = false; });
  }

  // Never swap the page under someone who is typing, choosing, or has an editor open.
  function busy() {
    var a = document.activeElement;
    return !!dirty || !!document.querySelector('details.ws-edit[open]') || (a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
  }

  function itemShown(node) { var form = node.querySelector('.ws-detail .ws-thread form'); return form ? form.getAttribute('action').split('?')[0] : ''; }

  // Swap in the latest page but keep what is being typed. The old draft version goes along with an
  // edit, so a teammate's newer words are still never overwritten unseen.
  function keepTyping() {
    var forms = {};
    document.querySelectorAll('form[data-guard]').forEach(function (f) {
      var fields = {};
      f.querySelectorAll('textarea, input[name=subject], input[name=seen], select').forEach(function (x) { fields[x.name] = x.value; });
      forms[f.dataset.guard] = { action: f.getAttribute('action'), fields: fields, open: !!f.closest('details[open]') };
    });
    var was = dirty && dirty.dataset.guard;
    return function () {
      var f = was && document.querySelector('form[data-guard="' + was + '"]');
      if (!f || f.getAttribute('action') !== forms[was].action) return !was;
      Object.keys(forms[was].fields).forEach(function (name) { if (f.elements[name]) f.elements[name].value = forms[was].fields[name]; });
      if (forms[was].open) f.closest('details').open = true;
      dirty = f;
      return true;
    };
  }

  function refresh(asked) {
    return fetch(location.href, { credentials: 'same-origin' }).then(function (res) {
      if (!res.ok || res.redirected) { location.reload(); return; }
      return res.text().then(function (html) {
        var page = new DOMParser().parseFromString(html, 'text/html');
        var next = page.getElementById('ws-root');
        var title = page.title;
        if (!next || leaving) return;
        // Never put a different item under someone's finger: ask first.
        if (!asked && (busy() || itemShown(next) !== itemShown(root()))) { stale.hidden = false; return; }
        var restore = keepTyping();
        var typing = dirty && dirty.dataset.guard;
        if (typing && !next.querySelector('form[data-guard="' + typing + '"]')) {
          stale.querySelector('span').textContent = 'This item was finished by a teammate. Copy your words before you leave.';
          return;
        }
        var active = document.activeElement;
        var href = active && active.getAttribute('href');
        var id = active && active.id;
        root().replaceWith(document.adoptNode(next));
        stale.hidden = true;
        document.title = title;
        dress();
        restore();
        var again = (id && document.getElementById(id)) || (href && document.querySelector('a[href="' + CSS.escape(href) + '"]'));
        if (again) again.focus({ preventScroll: true });
      });
    });
  }

  function check() {
    if (document.hidden || leaving || checking) return;
    checking = true;
    fetch(root().dataset.poll, { credentials: 'same-origin' }).then(function (res) {
      if (res.status === 401) { location.reload(); return null; }
      return res.ok ? res.json() : null;
    }).then(function (body) {
      if (!body || body.version === root().dataset.version) return;
      if (busy()) { stale.hidden = false; return; }
      return refresh();
    }).catch(function () { /* offline: try again next time */ }).then(function () { checking = false; });
  }

  document.addEventListener('input', function (e) {
    var form = e.target.closest('[data-guard]');
    if (!form || e.target.tagName === 'SELECT') return;
    var typed = Array.prototype.some.call(form.querySelectorAll('textarea, input[name=subject]'), function (x) { return x.value !== x.defaultValue; });
    if (typed) dirty = form; else if (dirty === form) dirty = null;
  });
  document.addEventListener('change', function (e) {
    if (e.target.matches('[data-autosubmit]')) e.target.form.requestSubmit();
  });
  document.addEventListener('submit', function (e) {
    if (leaving) { e.preventDefault(); return; } // a double tap sends once
    if (dirty && dirty !== e.target && dirty.isConnected) {
      e.preventDefault();
      held = { form: e.target, button: e.submitter };
      document.getElementById('ws-unsaved-text').textContent = 'You typed ' + dirty.dataset.guard + ' that is not saved.';
      unsaved.hidden = false;
      unsaved.querySelector('[data-keep]').focus();
      return;
    }
    leaving = true;
    var b = e.submitter;
    if (b) setTimeout(function () { b.disabled = true; }, 0);
  });
  window.addEventListener('pageshow', function (e) { if (e.persisted) location.reload(); });
  window.addEventListener('beforeunload', function (e) { if (dirty && !leaving) e.preventDefault(); });
  document.addEventListener('click', function (e) {
    var copy = e.target.closest('[data-copy-button]');
    if (copy) navigator.clipboard.writeText(document.querySelector('[data-copy]').textContent).then(function () { copy.textContent = 'Copied'; }, function () { copy.textContent = 'Select the text to copy it'; });
  });
  stale.querySelector('button').addEventListener('click', function () { refresh(true); });
  unsaved.querySelector('[data-keep]').addEventListener('click', function () {
    unsaved.hidden = true;
    var details = dirty.closest('details');
    if (details) details.open = true;
    var field = dirty.querySelector('textarea');
    field.scrollIntoView({ block: 'center' });
    field.focus();
  });
  unsaved.querySelector('[data-drop]').addEventListener('click', function () {
    unsaved.hidden = true;
    dirty = null;
    held.form.requestSubmit(held.button);
  });
  unsaved.addEventListener('keydown', function (e) { if (e.key === 'Escape') unsaved.querySelector('[data-keep]').click(); });
  document.addEventListener('visibilitychange', check);
  setInterval(check, EVERY);
  dress();
  // Start keyboard and screen-reader users at the result of what they just did.
  var result = document.querySelector('.ws-flash[tabindex]');
  if (result) result.focus({ preventScroll: true });
})();
