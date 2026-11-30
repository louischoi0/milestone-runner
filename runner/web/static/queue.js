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
  document.querySelectorAll('[data-act]').forEach(function (b) {
    b.onclick = function () {
      var id = b.closest('[data-id]').dataset.id, act = b.dataset.act, p;
      if (act === 'up' || act === 'down') p = post('/api/queue/' + id + '/move', {dir: act});
      else if (act === 'remove') { if (!confirm('Remove this item from the queue?')) return; p = post('/api/queue/' + id + '/remove'); }
      else if (act === 'requeue') p = post('/api/queue/' + id + '/requeue');
      p.then(function () { location.reload(); });
    };
  });
  // Follow the scheduler: reload when its state changes.
  var last = null;
  setInterval(function () {
    fetch('/api/queue', {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (j) {
      var sig = j.state + '|' + (j.current && j.current.id) + '|' + j.queued.length + '|' + j.history.length;
      if (last !== null && sig !== last) location.reload();
      last = sig;
    }).catch(function () {});
  }, 5000);
})();
