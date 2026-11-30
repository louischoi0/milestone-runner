// Board: resume a paused scheduler; "Queue again" for a job that came out of the queue.
(function () {
  var rb = document.getElementById('sched-resume');
  if (rb) rb.onclick = function () {
    var ban = document.getElementById('pause-banner');
    var n = Number(ban.dataset.queued || 0), next = ban.dataset.next;
    var msg = n ? 'Resume the scheduler? It starts ' + next + ' now' + (n > 1 ? ', then the other ' + (n - 1) + ' in order.' : '.')
                : 'Resume the scheduler? Nothing is queued; the next job you add starts at once.';
    if (!confirm(msg)) return;
    rb.disabled = true; rb.textContent = 'Resuming…';
    fetch('/api/scheduler', {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({paused: false})}).then(function (r) {
      return r.json().then(function (j) {
        if (!r.ok) { alert(j.error || r.status); rb.disabled = false; rb.textContent = 'Resume scheduler'; return; }
        location.reload();
      });
    });
  };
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
