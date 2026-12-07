// Milestone page: edit or dequeue this milestone's queued item.
(function () {
  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {})}).then(function (r) {
        return r.json().then(function (j) { if (!r.ok) { alert(j.error || j.detail || r.status); throw j; } return j; });
      });
  }
  var f = document.querySelector('form.edit-form[data-id]');
  if (!f) return;
  f.onsubmit = function (e) {
    e.preventDefault();
    post('/api/queue/' + f.dataset.id + '/edit', {
      model: f.model.value || null, billing: f.billing.value, note: f.note.value, auto_gate: f.auto_gate.checked,
      blocking: f.blocking.checked
    }).then(function () { location.reload(); });
  };
  var rm = f.querySelector('[data-act="remove"]');
  if (rm) rm.onclick = function () {
    if (!confirm('Dequeue this item? It leaves the queue; you can queue it again from here.')) return;
    post('/api/queue/' + f.dataset.id + '/remove').then(function () { location.reload(); });
  };
})();
