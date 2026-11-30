// Queue page: scheduler pause/resume and per-item actions.
(function () {
  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})}).then(function (r) {
        return r.json().then(function (j) { if (!r.ok) { alert(j.error || r.status); throw j; } return j; });
      });
  }
  var pause = document.getElementById('pause'), resume = document.getElementById('resume');
  if (pause) pause.onclick = function () { post('/api/scheduler', {paused: true}).then(function () { location.reload(); }); };
  if (resume) resume.onclick = function () { post('/api/scheduler', {paused: false}).then(function () { location.reload(); }); };
  var editing = false;   // the follow-the-scheduler reload waits while a form is open
  document.querySelectorAll('form.edit-form').forEach(function (f) {
    f.onsubmit = function (e) {
      e.preventDefault();
      post('/api/queue/' + f.dataset.id + '/edit', {
        model: f.model.value || null, billing: f.billing.value, note: f.note.value, auto_gate: f.auto_gate.checked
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
  // Follow the scheduler: reload when its state changes.
  var last = null;
  setInterval(function () {
    fetch('/api/queue', {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (j) {
      var sig = j.state + '|' + (j.current && j.current.id) + '|' + j.queued.length + '|' + j.history.length;
      if (last !== null && sig !== last && !editing) location.reload();
      last = sig;
    }).catch(function () {});
  }, 5000);
})();
