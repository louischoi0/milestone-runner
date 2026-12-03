// Milestone page: the operator sets the work status (POST /api/milestones/<key>/status).
// A status that says the milestone is not to be worked on now - paused, or any closed one - also stops its
// run and takes it out of its queue; the form says so before the change, and asks once.
(function () {
  var f = document.getElementById('ms-status');
  if (!f) return;
  var sel = f.querySelector('select'), note = f.querySelector('input[name="note"]'), btn = f.querySelector('button'),
      say = document.getElementById('ms-status-effect'), d = f.dataset,
      leaves = (d.leaves || '').split(','), run = d.run, queued = +d.queued || 0, running = +d.running || 0;
  function effect(to) {
    if (leaves.indexOf(to) < 0) {
      return (run || queued || running) ? 'The queue is not changed: ' + (run ? 'run ' + run + ' goes on' : 'it stays queued') + '.' : '';
    }
    var out = [];
    if (run) out.push('stops run ' + run + ' (its session is kept and can be resumed)');
    if (running) out.push('ends its running queue item, and that queue goes on to its next item');
    if (queued) out.push('takes its queued item out of the queue');
    return out.length ? 'Setting ' + to + ' ' + out.join(', ') + '.' : '';
  }
  function refresh() {
    var to = sel.value;
    btn.disabled = to === d.current;
    say.textContent = to === d.current ? '' : effect(to);
  }
  sel.addEventListener('change', refresh);
  refresh();
  f.addEventListener('submit', function (e) {
    e.preventDefault();
    var to = sel.value, what = effect(to);
    if (to === d.current) return;
    if (leaves.indexOf(to) >= 0 && what && !confirm(d.key + ': ' + d.current + ' → ' + to + '\n\n' + what)) return;
    btn.disabled = true;
    fetch('/api/milestones/' + encodeURIComponent(d.key) + '/status', {
      method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
      body: JSON.stringify({status: to, note: note.value})
    }).then(function (r) { return r.json().then(function (j) { return {ok: r.ok, body: j || {}}; }); }).then(function (x) {
      if (!x.ok) { say.textContent = 'Not changed: ' + (x.body.detail || x.body.error || 'the request failed'); btn.disabled = false; return; }
      location.reload();
    }).catch(function () { say.textContent = 'Not changed: the request failed.'; btn.disabled = false; });
  });
})();
