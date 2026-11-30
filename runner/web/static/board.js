// Board: "Queue again" for a job that came out of the queue.
(function () {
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
