// The Goals page: the scoped project's goals in the autopilot's order (add, edit, move, close, reopen, remove).
(function () {
  var root = document.getElementById('goals');
  if (!root) return;
  var msg = document.getElementById('goals-msg');

  function post(path, body) {
    return fetch(path, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (b) {
        if (!r.ok) throw new Error(b.error || b.detail || ('failed (' + r.status + ')')); return b; }); });
  }
  function say(el, text, err) { if (!el) return; el.textContent = text; el.classList.toggle('err', !!err); }
  function reload() { location.reload(); }
  function act(btn, path, body, confirmText) {
    if (confirmText && !window.confirm(confirmText)) return;
    btn.disabled = true; say(msg, 'Working…');
    post(path, body).then(reload).catch(function (e) { btn.disabled = false; say(msg, e.message, true); });
  }

  var add = document.getElementById('goal-add-form');
  if (add) add.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var btn = add.querySelector('button[type=submit]'), note = document.getElementById('goal-add-msg');
    btn.disabled = true; say(note, 'Adding…');
    post('/api/goals', {text: add.elements.text.value, first: add.elements.first.checked})
      .then(reload).catch(function (e) { btn.disabled = false; say(note, e.message, true); });
  });

  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest('button');
    var li = btn && btn.closest('li.goal');
    if (!li) return;
    var id = li.dataset.id, idx = Number(li.dataset.index || 0);
    if (btn.classList.contains('goal-up')) act(btn, '/api/goals/' + id + '/move', {to: idx - 1});
    else if (btn.classList.contains('goal-down')) act(btn, '/api/goals/' + id + '/move', {to: idx + 1});
    else if (btn.classList.contains('goal-state')) act(btn, '/api/goals/' + id, {state: btn.dataset.to});
    else if (btn.classList.contains('goal-remove')) act(btn, '/api/goals/' + id + '/remove', {}, 'Delete this goal?');
    else if (btn.classList.contains('goal-edit') || btn.classList.contains('goal-cancel')) {
      var form = li.querySelector('.goal-edit-form'), text = li.querySelector('.goal-text');
      var open = form.hidden;
      form.hidden = !open; text.hidden = open;
      if (open) form.elements.text.focus();
    }
  });

  Array.prototype.forEach.call(document.querySelectorAll('.goal-edit-form'), function (form) {
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var li = form.closest('li.goal'), btn = form.querySelector('button[type=submit]');
      var note = form.querySelector('.goal-form-msg');
      btn.disabled = true; say(note, 'Saving…');
      post('/api/goals/' + li.dataset.id, {text: form.elements.text.value})
        .then(reload).catch(function (e) { btn.disabled = false; say(note, e.message, true); });
    });
  });

  if (location.hash === '#goal-add' && add) add.elements.text.focus();
})();
