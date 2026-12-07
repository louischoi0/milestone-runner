// The scoped project's autopilot: its state, and on the Goals page its settings (model, interval, auto gate).
// On the board it shows the state and the goal worked on now. On and off is the header's switch (apswitch.js).
(function () {
  var panel = document.getElementById('autopilot');
  if (!panel) return;
  var $ = function (id) { return document.getElementById(id); };
  var form = $('ap-form'), model = $('ap-model'), every = $('ap-every'), gate = $('ap-gate'),
      save = $('ap-save'), msg = $('ap-msg'), pill = $('ap-state'), last = $('ap-last'), note = $('ap-note'),
      goal = $('ap-goal-now');
  var dirty = false;
  function say(t, err) { if (!msg) return; msg.textContent = t; msg.classList.toggle('err', !!err); }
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
    var waiting = a.state === 'on' && !a.goals_open;
    pill.textContent = waiting ? 'on, no open goal' : (a.state === 'on' ? 'running' : (a.state === 'done' ? 'goals done' : 'off'));
    pill.className = 'pill ' + (a.state === 'on' && !waiting ? 'sched-running' : (a.state === 'done' ? 'q-done' : 'sched-idle'));
    last.textContent = a.last_tick ? 'last tick ' + a.last_tick + ' KST' : '';
    note.textContent = a.note ? (a.state === 'done' ? 'Stopped: ' : 'Last tick: ') + a.note : '';
    if (goal) goal.textContent = a.goal || 'No open goal.';
    if (form && !dirty) { pick(model, a.model); pick(every, a.every); gate.checked = !!a.gate; }
    if (form && !a.assistant) say('The assistant is not set up (RUNNER_ASSISTANT_TOKEN)', true);
  }
  if (form) {
    [model, every, gate].forEach(function (x) { x.addEventListener('change', function () { dirty = true; }); });
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      save.disabled = true; say('Saving…');
      call('POST', {model: model.value, every: Number(every.value), gate: gate.checked})
        .then(function (b) { dirty = false; show(b.autopilot); say('Saved'); })
        .catch(function (e) { say(e.message, true); })
        .then(function () { save.disabled = false; });
    });
  }
  document.addEventListener('autopilot:changed', function (ev) { if (ev.detail) show(ev.detail); });
  function load() { call('GET').then(show).catch(function (e) { say(e.message, true); }); }
  load();
  setInterval(function () { if (!document.hidden) load(); }, 15000);
})();
