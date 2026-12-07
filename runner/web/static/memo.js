// Milestone page: the operator's memo (POST /api/milestones/<key>/memo), replaced whole; '' clears it.
// Shown as plain text. The pencil turns it into an input and becomes a check: the check (or Ctrl/Cmd+Enter)
// saves, Esc puts the saved text back.
(function () {
  var f = document.getElementById('memo-form');
  if (!f) return;
  var view = document.getElementById('memo-view'), text = document.getElementById('memo-text'),
      edit = document.getElementById('memo-edit'), save = document.getElementById('memo-save'),
      say = document.getElementById('memo-say'), at = document.getElementById('memo-at'),
      saved = text.value, busy = false;
  function kst(iso) {
    var d = new Date(iso);
    return isNaN(d) ? '' : d.toLocaleString('sv-SE', {timeZone: 'Asia/Seoul'}).slice(0, 16) + ' KST';
  }
  function editing(on) {
    f.hidden = !on; edit.hidden = on; save.hidden = !on;
    view.textContent = saved; view.hidden = on || !saved;
    say.textContent = '';
    if (on) { text.value = saved; text.focus(); text.setSelectionRange(text.value.length, text.value.length); }
  }
  function store() {
    if (busy) return;
    if (text.value.trim() === saved.trim()) { editing(false); return; }
    busy = save.disabled = true;
    fetch('/api/milestones/' + encodeURIComponent(f.dataset.key) + '/memo', {
      method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
      body: JSON.stringify({text: text.value})
    }).then(function (r) { return r.json().then(function (j) { return {ok: r.ok, body: j || {}}; }); }).then(function (x) {
      busy = save.disabled = false;
      if (!x.ok) { say.textContent = 'Not saved: ' + (x.body.detail || 'the request failed'); return; }
      saved = x.body.text;
      at.textContent = saved ? kst(x.body.updated_at) : '';
      editing(false);
    }).catch(function () { busy = save.disabled = false; say.textContent = 'Not saved: the request failed'; });
  }
  edit.addEventListener('click', function () { editing(true); });
  save.addEventListener('click', store);
  text.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); store(); }
    else if (e.key === 'Escape') { e.preventDefault(); editing(false); }
  });
  f.addEventListener('submit', function (e) { e.preventDefault(); store(); });
})();
