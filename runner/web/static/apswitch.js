// The header's autopilot switch, next to the project choice: on or off for the scoped project. Its goals and
// settings are on the Goals page. Other scripts send 'autopilot:changed' (detail: the autopilot) to keep it in step.
(function () {
  var box = document.getElementById('ap-switch');
  var sw = document.getElementById('ap-toggle');
  var label = document.getElementById('ap-switch-state');
  if (!box || !sw) return;
  var busy = false;

  function show(a) {
    if (!a) return;
    box.dataset.state = a.state;
    box.dataset.goal = a.goals_open ? '1' : '';
    sw.checked = a.state === 'on';
    var t = a.state === 'on' ? 'on' : (a.state === 'done' ? 'goals done' : 'off');
    if (!a.goals_open) t += ' · no goal';
    else if (a.goals_open > 1) t += ' · ' + a.goals_open + ' goals';
    label.textContent = t;
    label.title = a.note || '';
    if (!a.assistant) { sw.disabled = true; label.title = 'The assistant is not set up (RUNNER_ASSISTANT_TOKEN)'; }
  }
  function call(method, body) {
    return fetch('/api/autopilot', {method: method, credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: body ? JSON.stringify(body) : undefined})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (b) {
        if (!r.ok) throw new Error(b.error || b.detail || ('HTTP ' + r.status)); return b; }); });
  }
  sw.addEventListener('change', function () {
    var on = sw.checked;
    if (on && !box.dataset.goal) {
      sw.checked = false;
      location.href = '/goals#goal-add';
      return;
    }
    busy = true; sw.disabled = true; label.textContent = on ? 'starting…' : 'stopping…';
    call('POST', {state: on ? 'on' : 'off'})
      .then(function (b) { show(b.autopilot); document.dispatchEvent(new CustomEvent('autopilot:changed', {detail: b.autopilot})); })
      .catch(function (e) { sw.checked = !on; label.textContent = e.message; label.title = e.message; })
      .then(function () { busy = false; sw.disabled = false; });
  });
  document.addEventListener('autopilot:changed', function (ev) { if (!busy) show(ev.detail); });
  function load() { if (!busy && !document.hidden) call('GET').then(show).catch(function () {}); }
  setInterval(load, 15000);
})();
