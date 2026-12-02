// Board: resume a paused queue; "Queue again" for a job that came out of a queue.
(function () {
  // Queue cards: folded to one line. A click on the card (its head or its one line, not the
  // unfolded part) unfolds or folds it; a link, button or field inside it keeps its own
  // click, so a milestone letter still opens the milestone's page. The page reloads on a
  // new snapshot, so which cards are open is kept for the tab (sessionStorage).
  var KEY = 'board-open-queues', open = {};
  try { open = JSON.parse(sessionStorage.getItem(KEY) || '{}'); } catch (e) {}
  document.querySelectorAll('.sched-panel.foldable').forEach(function (card) {
    var q = card.dataset.queue, line = card.querySelector('.sched-line'), fold = card.querySelector('.sched-fold');
    var set = function (on) {
      fold.hidden = !on; line.setAttribute('aria-expanded', on ? 'true' : 'false'); card.classList.toggle('unfolded', on);
      open[q] = on; try { sessionStorage.setItem(KEY, JSON.stringify(open)); } catch (e) {}
    };
    if (open[q]) set(true);
    card.addEventListener('click', function (ev) {
      if (ev.target.closest('a, button, input, select, textarea, label') || fold.contains(ev.target)) return;
      var sel = window.getSelection && window.getSelection();
      if (sel && String(sel).length) return;                    // text being selected: not a click
      set(fold.hidden);
    });
    line.addEventListener('keydown', function (ev) {
      if ((ev.key === 'Enter' || ev.key === ' ') && ev.target === line) { ev.preventDefault(); set(fold.hidden); }
    });
  });
  // Two clicks, no dialog box: a browser that suppresses dialogs makes
  // window.confirm return false silently, and the button would do nothing.
  // One banner per paused queue; resuming one queue leaves the others as they are.
  document.querySelectorAll('.pause-banner').forEach(function (ban) {
    var rb = ban.querySelector('.sched-resume'), cb = ban.querySelector('.sched-cancel'),
        msg = ban.querySelector('.sched-msg'), armed = false;
    if (!rb) return;
    var n = Number(ban.dataset.queued || 0), next = ban.dataset.next, queue = Number(ban.dataset.queue || 0);
    var say = function (t, err) { msg.textContent = t; msg.hidden = !t; msg.classList.toggle('err', !!err); };
    var reset = function () { armed = false; rb.disabled = false; rb.textContent = 'Resume scheduler'; cb.hidden = true; };
    cb.onclick = function () { reset(); say(''); };
    rb.onclick = function () {
      if (!armed) {
        armed = true; rb.textContent = 'Confirm resume'; cb.hidden = false;
        say(n ? 'This starts ' + next + ' now' + (n > 1 ? ', then the other ' + (n - 1) + ' in order.' : '.')
              : 'Nothing is queued; the next job you add starts at once.');
        return;
      }
      rb.disabled = true; cb.hidden = true; rb.textContent = 'Resuming…'; say('');
      fetch('/api/scheduler', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({paused: false, queue: queue})}).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (j) {
          if (!r.ok) { reset(); say('Resume failed: ' + (j.error || ('HTTP ' + r.status)), true); return; }
          location.reload();
        });
      }).catch(function (e) { reset(); say('Resume failed: ' + e, true); });
    };
  });
  var left = document.getElementById('queue-left');
  if (!left) return;
  // "Queue again": delegated, so a job listed by a later "Show more" works too.
  left.addEventListener('click', function (ev) {
    var b = ev.target.closest('[data-act="requeue"]');
    if (!b) return;
    var id = b.closest('[data-id]').dataset.id;
    b.disabled = true;
    fetch('/api/queue/' + id + '/requeue', {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'}, body: '{}'}).then(function (r) {
      return r.json().then(function (j) { if (!r.ok) { alert(j.error || r.status); b.disabled = false; return; } location.reload(); });
    });
  });
  // "Out of the queue": 2 per group first; "Show more" loads pages of 5 in place, no navigation.
  var first = {};      // group -> its first two items, as the page was served
  function body(g) { return left.querySelector('.left-body[data-group="' + g + '"]'); }
  function more(g) { return left.querySelector('.left-more[data-group="' + g + '"]'); }
  function load(g, page) {
    var box = body(g);
    if (!(g in first)) first[g] = box.innerHTML;
    box.classList.add('loading');
    return fetch('/queue/left/' + g + '?page=' + page, {credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.text();
    }).then(function (html) {
      box.innerHTML = html; more(g).hidden = true;
    }).catch(function (e) {
      box.insertAdjacentHTML('beforeend', '<p class="muted err">Could not load: ' + String(e).replace(/</g, '&lt;') + '</p>');
    }).then(function () { box.classList.remove('loading'); });
  }
  left.addEventListener('click', function (ev) {
    var m = ev.target.closest('.left-more');
    if (m) { ev.preventDefault(); if (m.dataset.busy) return; m.dataset.busy = '1'; load(m.dataset.group, 1).then(function () { delete m.dataset.busy; }); return; }
    var pg = ev.target.closest('[data-pg]');
    if (!pg) return;
    var bar = pg.closest('.left-pager'), g = bar.dataset.group, n = Number(bar.dataset.page);
    if (pg.dataset.pg === 'less') { body(g).innerHTML = first[g]; more(g).hidden = false; return; }
    load(g, pg.dataset.pg === 'next' ? n + 1 : n - 1);
  });
})();
