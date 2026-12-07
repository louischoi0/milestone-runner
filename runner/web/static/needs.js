// Milestone page, "Needs you": the session's last report as Markdown, Queue again, Dismiss.
(function () {
  var box = document.getElementById('needs-you');
  if (!box) return;
  var rep = document.getElementById('needs-report'), msg = document.getElementById('needs-msg');
  if (rep && window.renderMarkdown) {
    var text = rep.textContent;
    rep.textContent = '';
    rep.appendChild(window.renderMarkdown(text));
  }
  function say(t, err) { if (msg) { msg.textContent = t; msg.classList.toggle('err', !!err); } }
  function post(url) {
    return fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json'}, body: '{}'})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.error || j.detail || ('HTTP ' + r.status));
        return j;
      }); });
  }
  var rq = document.getElementById('needs-requeue'), cl = document.getElementById('needs-clear');
  if (rq) rq.onclick = function () {
    rq.disabled = true;
    post('/api/queue/' + box.dataset.item + '/requeue').then(function () { location.reload(); })
      .catch(function (e) { rq.disabled = false; say('Not queued: ' + e.message, true); });
  };
  if (cl) cl.onclick = function () {
    cl.disabled = true;
    post('/api/attention/' + encodeURIComponent(box.dataset.key) + '/clear').then(function () { location.reload(); })
      .catch(function (e) { cl.disabled = false; say('Not dismissed: ' + e.message, true); });
  };
})();
