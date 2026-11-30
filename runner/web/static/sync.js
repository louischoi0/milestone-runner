// Header sync icon: look for newly registered milestones on origin/<branch> and
// add them. Add-only: nothing already indexed is refreshed or changed.
(function () {
  var btn = document.getElementById('sync-btn'), msg = document.getElementById('sync-msg');
  if (!btn) return;
  var timer = null;
  function say(text, err) {
    msg.textContent = text; msg.classList.toggle('err', !!err);
    clearTimeout(timer); timer = setTimeout(function () { msg.textContent = ''; }, 6000);
  }
  btn.addEventListener('click', function () {
    if (btn.disabled) return;
    btn.disabled = true; btn.classList.add('busy');
    fetch('/api/sync/new', {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.json().then(function (b) { return {status: r.status, body: b}; }); })
      .then(function (x) {
        var b = x.body || {};
        var c = document.getElementById('sync-commit');
        if (c && b.commit && x.status < 400 && !b.error) { c.firstChild.textContent = String(b.commit).slice(0, 9); c.href = c.href.replace(/[0-9a-f]{40}$/, b.commit); }
        if (x.status === 429) say('Synced a moment ago; try again shortly', true);
        else if (x.status >= 400) say(b.detail || b.error || ('Sync failed (' + x.status + ')'), true);
        else if (b.error) say('Sync failed: ' + b.error, true);
        else if (b.added && b.added.length) { say('Added ' + b.added.join(', ') + '; reloading'); setTimeout(function () { location.reload(); }, 800); }
        else say('No new milestones');
      })
      .catch(function () { say('Sync request failed', true); })
      .then(function () { btn.disabled = false; btn.classList.remove('busy'); });
  });
})();
