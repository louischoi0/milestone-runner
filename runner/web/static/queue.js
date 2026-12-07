// Queue page: per-queue scheduler pause/resume and per-item actions.
(function () {
  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})}).then(function (r) {
        return r.json().then(function (j) { if (!r.ok) { alert(j.error || r.status); throw j; } return j; });
      });
  }
  // Pause or resume one queue; the other queues are not touched.
  document.querySelectorAll('[data-sched]').forEach(function (b) {
    b.onclick = function () {
      var queue = Number(b.closest('[data-queue]').dataset.queue || 0);
      post('/api/scheduler', {paused: b.dataset.sched === 'pause', queue: queue}).then(function () { location.reload(); });
    };
  });
  var editing = false;   // the follow-the-scheduler reload waits while a form is open
  document.querySelectorAll('form.edit-form').forEach(function (f) {
    f.onsubmit = function (e) {
      e.preventDefault();
      post('/api/queue/' + f.dataset.id + '/edit', {
        model: f.model.value || null, billing: f.billing.value, note: f.note.value, auto_gate: f.auto_gate.checked,
        blocking: f.blocking.checked
      }).then(function () { editing = false; location.reload(); });
    };
  });
  document.querySelectorAll('[data-act]').forEach(function (b) {
    b.onclick = function () {
      var li = b.closest('li[data-id]'), id = li.dataset.id, act = b.dataset.act, p;
      if (act === 'edit' || act === 'edit-cancel') {
        var f = li.querySelector('form.edit-form');
        f.hidden = act === 'edit-cancel';
        editing = !f.hidden;
        return;
      }
      if (act === 'up' || act === 'down') p = post('/api/queue/' + id + '/move', {dir: act});
      else if (act === 'remove') { if (!confirm('Dequeue this item? It leaves the queue; you can queue it again from History.')) return; p = post('/api/queue/' + id + '/remove'); }
      else if (act === 'requeue') p = post('/api/queue/' + id + '/requeue');
      p.then(function () { location.reload(); });
    };
  });
  // Follow the schedulers: reload when a queue's state changes.
  var last = null;
  setInterval(function () {
    fetch('/api/queue', {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (j) {
      var sig = (j.queues || [j]).map(function (q) {
        return q.state + '|' + q.online + '|' + (q.current && q.current.id) + '|' + (q.current && q.current.run_id) +
               '|' + q.queued.length + '|' + q.history.length;
      }).join(';');
      if (last !== null && sig !== last && !editing) location.reload();
      last = sig;
    }).catch(function () {});
  }, 5000);
})();
