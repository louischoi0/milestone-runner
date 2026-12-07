// The board's Autopilot panel: the scoped project's goal and its autopilot's settings and state.
(function () {
  var form = document.getElementById('ap-form');
  if (!form) return;
  var goal = document.getElementById('ap-goal'), model = document.getElementById('ap-model'),
      every = document.getElementById('ap-every'), gate = document.getElementById('ap-gate'),
      go = document.getElementById('ap-go'), save = document.getElementById('ap-save'),
      msg = document.getElementById('ap-msg'), pill = document.getElementById('ap-state'),
      last = document.getElementById('ap-last'), note = document.getElementById('ap-note');
  var state = 'off', dirty = false;
  function say(t, err) { msg.textContent = t; msg.classList.toggle('err', !!err); }
  function call(method, body) {
    return fetch('/api/autopilot', {method: method, credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: body ? JSON.stringify(body) : undefined})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (b) {
        if (!r.ok) throw new Error(b.error || b.detail || ('HTTP ' + r.status)); return b; }); });
  }
  function pick(sel, v) {
    v = String(v);
    if (!Array.prototype.some.call(sel.options, function (o) { return o.value === v; })) {
      var o = document.createElement('option'); o.value = v; o.textContent = Math.round(Number(v) / 60) + ' min'; sel.appendChild(o);
    }
    sel.value = v;
  }
  function show(a) {
    state = a.state;
    pill.textContent = a.state === 'on' ? 'running' : (a.state === 'done' ? 'goal done' : 'off');
    pill.className = 'pill ' + (a.state === 'on' ? 'sched-running' : (a.state === 'done' ? 'q-done' : 'sched-idle'));
    last.textContent = a.last_tick ? 'last tick ' + a.last_tick + ' KST' : '';
    note.textContent = a.note ? (a.state === 'done' ? 'Stopped: ' : 'Last tick: ') + a.note : '';
    if (!dirty) { goal.value = a.goal; pick(model, a.model); pick(every, a.every); gate.checked = !!a.gate; }
    go.textContent = a.state === 'on' ? 'Stop' : 'Start';
    go.classList.toggle('primary', a.state !== 'on'); go.classList.toggle('danger', a.state === 'on');
    if (!a.assistant) { go.disabled = true; say('The assistant is not set up (RUNNER_ASSISTANT_TOKEN)', true); }
  }
  function settings() { return {goal: goal.value, model: model.value, every: Number(every.value), gate: gate.checked}; }
  [goal, model, every, gate].forEach(function (x) { x.addEventListener('input', function () { dirty = true; }); x.addEventListener('change', function () { dirty = true; }); });
  function send(body, done) {
    go.disabled = save.disabled = true; say('Saving…');
    call('POST', body).then(function (b) { dirty = false; show(b.autopilot); say(done); })
      .catch(function (e) { say(e.message, true); })
      .then(function () { go.disabled = save.disabled = false; });
  }
  save.addEventListener('click', function () { send(settings(), 'Saved'); });
  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    if (state === 'on') return send({state: 'off'}, 'Stopped');
    if (!goal.value.trim()) { say('Write the goal first', true); goal.focus(); return; }
    var b = settings(); b.state = 'on'; send(b, 'Started: the first tick runs now');
  });
  function load() { call('GET').then(show).catch(function (e) { say(e.message, true); }); }
  load();
  setInterval(function () { if (!document.hidden) load(); }, 15000);
})();
