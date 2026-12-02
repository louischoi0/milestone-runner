// Board: the assistant's input box. The conversation lives in main's store (it survives a reload);
// "Clear" deletes all of it. A proposal of the assistant waits here for Confirm.
(function () {
  var log = document.getElementById('chat-log'), form = document.getElementById('chat-form');
  if (!log || !form) return;
  var text = document.getElementById('chat-text'), model = document.getElementById('chat-model'),
      send = document.getElementById('chat-send'), clearBtn = document.getElementById('chat-clear'),
      msg = document.getElementById('chat-msg');
  var KST = new Intl.DateTimeFormat('en-GB', {timeZone: 'Asia/Seoul', hour12: false, month: '2-digit', day: '2-digit',
                                              hour: '2-digit', minute: '2-digit'});
  var sig = '', busy = false, ready = true, timer = null;
  try { text.value = sessionStorage.getItem('chat-draft') || ''; model.value = sessionStorage.getItem('chat-model') || model.value; } catch (e) {}

  function say(t, err) { msg.textContent = t || ''; msg.classList.toggle('err', !!err); }
  function when(iso) { var d = new Date(iso); return isNaN(d) ? '' : KST.format(d).replace(',', '') + ' KST'; }
  function el(tag, cls, t) { var e = document.createElement(tag); if (cls) e.className = cls; if (t != null) e.textContent = t; return e; }
  function api(method, url, body) {
    return fetch(url, {method: method, credentials: 'same-origin', headers: {'Content-Type': 'application/json'},
                       body: body ? JSON.stringify(body) : undefined}).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
        return j;
      });
    });
  }

  function action(m, a) {
    var box = el('div', 'chat-action chat-' + a.state);
    box.appendChild(el('b', null, a.label));
    if (a.reason) box.appendChild(el('span', 'muted small', ' — ' + a.reason));
    if (a.state === 'proposed') {
      var ok = el('button', 'small primary', 'Confirm'), no = el('button', 'small', 'Dismiss');
      ok.type = no.type = 'button';
      [[ok, 'confirm'], [no, 'dismiss']].forEach(function (p) {
        p[0].onclick = function () {
          ok.disabled = no.disabled = true;
          api('POST', '/api/chat/' + m.id + '/actions/' + a.n, {do: p[1]}).then(function (j) {
            if (p[1] === 'confirm' && j.action && j.action.state === 'done') location.reload();   // the cards show the change
            else load();
          }).catch(function (e) { ok.disabled = no.disabled = false; say(String(e.message || e), true); });
        };
      });
      var row = el('div', 'chat-buttons'); row.appendChild(ok); row.appendChild(no); box.appendChild(row);
    } else {
      box.appendChild(el('div', 'muted small', a.state + (a.result ? ': ' + a.result : '')));
    }
    return box;
  }

  function render(d) {
    var near = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
    log.textContent = '';
    if (!d.messages.length) log.appendChild(el('p', 'muted', d.assistant ? 'No messages yet.' : 'The assistant is not set up (RUNNER_ASSISTANT_TOKEN).'));
    d.messages.forEach(function (m) {
      var box = el('div', 'chat-msg chat-' + m.role + (m.state === 'error' ? ' chat-error' : ''));
      var head = el('div', 'chat-head');
      head.appendChild(el('time', 'when', when(m.at)));
      head.appendChild(el('span', 'chat-who', m.role === 'user' ? 'You' : 'Assistant' + (m.model ? ' · ' + m.model : '')));
      box.appendChild(head);
      var body = el('div', 'chat-body');
      if (m.role === 'assistant' && (m.state === 'pending' || (m.state === 'working' && !m.text))) body.appendChild(el('div', 'muted', 'Working…'));
      else body.appendChild(el('div', 'chat-text', m.text));
      if (m.state === 'working' && m.text) body.appendChild(el('div', 'muted small', 'still working…'));
      (m.actions || []).forEach(function (a) { body.appendChild(action(m, a)); });
      box.appendChild(body);
      log.appendChild(box);
    });
    if (near) log.scrollTop = log.scrollHeight;
  }

  function load() {
    return api('GET', '/api/chat').then(function (d) {
      busy = !!d.busy; ready = !!d.assistant;
      var s = JSON.stringify(d.messages);
      if (s !== sig) { sig = s; render(d); }
      send.disabled = busy || !ready;
      schedule();
    }).catch(function (e) { say('Could not load the conversation: ' + (e.message || e), true); schedule(); });
  }
  function schedule() { clearTimeout(timer); timer = setTimeout(load, busy ? 1200 : 8000); }

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var t = text.value.trim();
    if (!t || busy || !ready) return;
    send.disabled = true; say('');
    try { sessionStorage.setItem('chat-model', model.value); } catch (e) {}
    api('POST', '/api/chat', {text: t, model: model.value}).then(function () {
      text.value = ''; try { sessionStorage.removeItem('chat-draft'); } catch (e) {}
      sig = ''; return load();
    }).catch(function (e) { say(String(e.message || e), true); send.disabled = false; });
  });
  text.addEventListener('input', function () { try { sessionStorage.setItem('chat-draft', text.value); } catch (e) {} });
  text.addEventListener('keydown', function (ev) {     // Enter sends, Shift+Enter breaks the line; not while an IME composes (Korean)
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) { ev.preventDefault(); form.requestSubmit(); }
  });
  clearBtn.addEventListener('click', function () {
    clearBtn.disabled = true;
    api('DELETE', '/api/chat').then(function () { sig = ''; return load(); })
      .catch(function (e) { say(String(e.message || e), true); }).then(function () { clearBtn.disabled = false; });
  });
  load();
})();
