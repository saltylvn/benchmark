// Live refresh and small conveniences for the team workspace. Everything works without this file.
(function () {
  'use strict';
  var EVERY = 15000;
  var root = function () { return document.getElementById('ws-root'); };
  var stale = document.querySelector('.ws-stale');
  var dirty = false;
  var leaving = false;
  var checking = false;

  function dress() {
    document.querySelectorAll('time[datetime]').forEach(function (t) {
      var d = new Date(t.dateTime);
      if (!isNaN(d)) t.textContent = d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    });
    if (navigator.clipboard) document.querySelectorAll('[data-copy-button]').forEach(function (b) { b.hidden = false; });
  }

  // Never swap the page under someone who is typing, choosing, or has an editor open.
  function busy() {
    var a = document.activeElement;
    return dirty || !!document.querySelector('details.ws-edit[open]') || (a && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName));
  }

  function refresh() {
    return fetch(location.href, { credentials: 'same-origin' }).then(function (res) {
      if (!res.ok || res.redirected) { location.reload(); return; }
      return res.text().then(function (html) {
        var next = new DOMParser().parseFromString(html, 'text/html').getElementById('ws-root');
        if (!next || leaving) return;
        if (busy()) { stale.hidden = false; return; }
        var focus = document.activeElement && document.activeElement.getAttribute('href');
        root().replaceWith(document.adoptNode(next));
        stale.hidden = true;
        dress();
        if (focus) { var again = document.querySelector('a[href="' + CSS.escape(focus) + '"]'); if (again) again.focus({ preventScroll: true }); }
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

  document.addEventListener('input', function (e) { if (e.target.closest('[data-guard]')) dirty = true; });
  document.addEventListener('change', function (e) {
    if (e.target.matches('[data-autosubmit]')) e.target.form.requestSubmit();
  });
  document.addEventListener('submit', function (e) {
    if (leaving) { e.preventDefault(); return; } // a double tap sends once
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
  stale.querySelector('button').addEventListener('click', function () { location.reload(); });
  document.addEventListener('visibilitychange', check);
  setInterval(check, EVERY);
  dress();
})();
