// Board: resume a paused queue; "Queue again" for a job that came out of a queue.
(function () {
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
  document.querySelectorAll('#queue-left [data-act="requeue"]').forEach(function (b) {
    b.onclick = function () {
      var id = b.closest('[data-id]').dataset.id;
      b.disabled = true;
      fetch('/api/queue/' + id + '/requeue', {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: '{}'}).then(function (r) {
        return r.json().then(function (j) { if (!r.ok) { alert(j.error || r.status); b.disabled = false; return; } location.reload(); });
      });
    };
  });
})();
