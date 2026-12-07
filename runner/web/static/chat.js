// Board: the prompt box. Its tabs choose where a prompt goes:
//   Assistant  - the conversation with the assistant. It lives in main's store (it survives a reload);
//                "Clear" deletes all of it. A proposal of the assistant waits here for Confirm.
//   <milestone> - that milestone's working session (one tab per session open now). The prompt goes straight
//                to the session (/api/sessions/<key>/prompt): a session at work reads it between two tool
//                calls, or, with the tick, its running turn is interrupted first. The session's latest lines are shown from its run's stream.
(function () {
  var log = document.getElementById('chat-log'), form = document.getElementById('chat-form');
  if (!log || !form) return;
  var text = document.getElementById('chat-text'), model = document.getElementById('chat-model'),
      send = document.getElementById('chat-send'), clearBtn = document.getElementById('chat-clear'),
      msg = document.getElementById('chat-msg'), tabs = document.getElementById('chat-tabs'),
      bar = document.getElementById('chat-session'), slog = document.getElementById('session-log'),
      appr = document.getElementById('session-approvals'), cut = document.getElementById('chat-cut'),
      cutField = document.getElementById('chat-cut-field'), modelField = document.getElementById('chat-model-field'),
      autogate = document.getElementById('cs-autogate');
  var KST = new Intl.DateTimeFormat('en-GB', {timeZone: 'Asia/Seoul', hour12: false, month: '2-digit', day: '2-digit',
                                              hour: '2-digit', minute: '2-digit'});
  var KST_S = new Intl.DateTimeFormat('en-GB', {timeZone: 'Asia/Seoul', hour12: false, hour: '2-digit', minute: '2-digit',
                                                second: '2-digit'});
  var ASSISTANT = 'assistant', TAIL = 200;
  var ASK = 'Ask about the queues and the milestones, or ask for a change (it asks you to confirm)';
  var sig = '', busy = false, ready = true, timer = null;
  var target = ASSISTANT;             // the tab: the assistant, or a milestone's key
  var sessions = [], sessTimer = null, sessSig = '', apprSig = '';
  var es = null, esRun = null, esKey = null, tools = {}, lastSeq = -1;

  function store(k, v) { try { if (v == null || v === '') sessionStorage.removeItem(k); else sessionStorage.setItem(k, v); } catch (e) {} }
  function stored(k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } }
  function say(t, err) { msg.textContent = t || ''; msg.classList.toggle('err', !!err); }
  function when(iso) { var d = new Date(iso); return isNaN(d) ? '' : KST.format(d).replace(',', '') + ' KST'; }
  function clock(iso) { var d = new Date(iso); return isNaN(d) ? '' : KST_S.format(d); }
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
  function fail(e) { say(String((e && e.message) || e), true); }
  function markdown(t) {              // Markdown (md.js); plain text if md.js did not load
    var d = el('div', 'chat-text md');
    if (window.renderMarkdown) d.appendChild(window.renderMarkdown(t)); else { d.classList.remove('md'); d.textContent = t; }
    return d;
  }
  function current() { for (var i = 0; i < sessions.length; i++) if (sessions[i].mkey === target) return sessions[i]; return null; }

  // -- the assistant's conversation ---------------------------------------------------------------

  function action(m, a) {
    var box = el('div', 'chat-action chat-' + a.state);
    box.appendChild(el('b', null, a.label));
    if (a.reason) box.appendChild(el('span', 'muted small', ' — ' + a.reason));
    // What a session would be told is shown whole: Confirm sends exactly this, and the label holds 80 characters of it.
    if (a.args && typeof a.args.text === 'string' && a.args.text) box.appendChild(el('pre', 'chat-action-text', a.args.text));
    if (a.state === 'proposed') {
      var ok = el('button', 'small primary', 'Confirm'), no = el('button', 'small', 'Dismiss');
      ok.type = no.type = 'button';
      [[ok, 'confirm'], [no, 'dismiss']].forEach(function (p) {
        p[0].onclick = function () {
          ok.disabled = no.disabled = true;
          api('POST', '/api/chat/' + m.id + '/actions/' + a.n, {do: p[1]}).then(function (j) {
            if (p[1] === 'confirm' && j.action && j.action.state === 'done') location.reload();   // the cards show the change
            else load();
          }).catch(function (e) { ok.disabled = no.disabled = false; fail(e); });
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
    if (!d.messages.length && !d.assistant) log.appendChild(el('p', 'muted', 'The assistant is not set up (RUNNER_ASSISTANT_TOKEN).'));
    d.messages.forEach(function (m) {
      var box = el('div', 'chat-msg chat-' + m.role + (m.state === 'error' ? ' chat-error' : ''));
      var head = el('div', 'chat-head');
      head.appendChild(el('time', 'when', when(m.at)));
      head.appendChild(el('span', 'chat-who', m.role === 'user' ? 'You' : (m.role === 'autopilot' ? 'Autopilot' : 'Assistant') + (m.model ? ' · ' + m.model : '')));
      box.appendChild(head);
      var body = el('div', 'chat-body');
      if (m.role !== 'user' && (m.state === 'pending' || (m.state === 'working' && !m.text))) body.appendChild(el('div', 'muted', 'Working…'));
      else body.appendChild(markdown(m.text));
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
      enable();
      schedule();
    }).catch(function (e) { if (target === ASSISTANT) say('Could not load the conversation: ' + (e.message || e), true); schedule(); });
  }
  function schedule() { clearTimeout(timer); timer = setTimeout(load, busy ? 1200 : 8000); }

  // -- a working session's lines --------------------------------------------------------------------

  function line(cls, who, ts) {
    var box = el('div', 'chat-msg ' + cls), head = el('div', 'chat-head');
    head.appendChild(el('time', 'when', clock(ts)));
    head.appendChild(el('span', 'chat-who', who));
    box.appendChild(head);
    var body = el('div', 'chat-body'); box.appendChild(body);
    return {box: box, body: body};
  }
  function plain(t) { return el('div', 'chat-text', t); }
  function note(t, ts) {
    var d = el('div', 'chat-msg chat-note');
    if (ts) d.appendChild(el('time', 'when', clock(ts) + ' '));
    d.appendChild(document.createTextNode(t));
    return d;
  }

  function show(ev) {
    if (ev.seq <= lastSeq) return;
    lastSeq = ev.seq;
    // The runner's 4-minute heartbeat and a `NO CHANGE` answer are not shown; a PROGRESS answer is (as on the run page).
    if (ev.heartbeat && (ev.kind === 'operator' || !/PROGRESS\s*\[/.test(ev.text || ''))) return;
    var l, node = null;
    switch (ev.kind) {
      case 'operator':
        if (ev.first) {                       // the run's own prompt: long, folded
          l = line('chat-user', 'run prompt', ev.ts);
          var d = el('details', 'chat-first'); d.appendChild(el('summary', null, 'the prompt the run started with'));
          d.appendChild(plain(ev.text)); l.body.appendChild(d);
        } else {
          l = line('chat-user', ev.auto ? 'auto gate' : 'You', ev.ts);
          l.body.appendChild(plain(ev.text));
        }
        node = l.box; break;
      case 'text':
        if (!(ev.text || '').trim()) return;
        l = line('chat-assistant' + (ev.sub ? ' chat-sub' : ''), ev.sub ? 'subagent' : 'Session', ev.ts);
        l.body.appendChild(markdown(ev.text)); node = l.box; break;
      case 'tool':
        node = el('div', 'chat-msg chat-tool');
        node.appendChild(el('time', 'when', clock(ev.ts)));
        node.appendChild(document.createTextNode((ev.sub ? '· ' : '') + ev.name + ' ' + String(ev.what || '').slice(0, 160)));
        tools[ev.id] = node; break;
      case 'result':
        if (!ev.error) return;
        if (tools[ev.id]) tools[ev.id].classList.add('err');
        node = el('div', 'chat-msg chat-tool err', 'error: ' + String(ev.text || '').slice(0, 400)); break;
      case 'denied':
        l = line('chat-err', 'refused by policy', ev.ts);
        l.body.appendChild(plain(ev.ask + '\n' + ev.reason)); node = l.box; break;
      case 'approval':
        soon();
        node = note('waiting for you: ' + ev.tool + ' — ' + String(ev.ask || '').slice(0, 200), ev.ts); break;
      case 'auto-approved':
        node = note('approved by auto gate (' + ev.reason + '): ' + String(ev.ask || '').slice(0, 200), ev.ts); break;
      case 'approval-answer':
        soon();
        node = note((ev.allow ? 'allowed' : 'denied') + (ev.note ? ' — ' + ev.note : ''), ev.ts); break;
      case 'turn-end':
        node = note('turn ended · ' + (ev.reason || ev.subtype) + ' · ' + ev.turns + ' turns · $' + Number(ev.cost || 0).toFixed(2), ev.ts); break;
      case 'failure':
        l = line('chat-err', 'failure', ev.ts);
        l.body.appendChild(plain((ev.cause || '') + '\n' + (ev.detail || ''))); node = l.box; break;
      case 'error':
        l = line('chat-err', 'error', ev.ts); l.body.appendChild(plain(ev.text)); node = l.box; break;
      case 'warning':
        node = note('warning · ' + ev.text, ev.ts); break;
      case 'state':
        var s = current();
        if (s && s.run === esRun) { s.state = ev.state; s.outcome = ev.outcome; showTabs(); showBar(); }
        return;
      case 'system':
        if (ev.subtype !== 'init') return;
        node = note('session started · ' + (ev.model || ''), ev.ts); break;
      default: return;
    }
    var near = slog.scrollHeight - slog.scrollTop - slog.clientHeight < 80;
    slog.appendChild(node);
    while (slog.children.length > 600) slog.removeChild(slog.firstChild);
    if (near) slog.scrollTop = slog.scrollHeight;
  }

  function detach() { if (es) { es.close(); es = null; } }

  // The stream of the selected milestone's run. A handoff gives the milestone a new run: the log goes on under a line.
  function attach() {
    var s = target === ASSISTANT ? null : current();
    if (!s) { detach(); if (target !== esKey) { slog.textContent = ''; esKey = target; esRun = null; } return; }
    if (es && es.readyState !== 2 && esRun === s.run && esKey === target) return;    // 2: closed for good (a refused stream)
    detach();
    if (esKey === target && esRun !== null && esRun !== s.run) slog.appendChild(note('— run ' + s.run + ' took the work over —'));
    else if (!(esKey === target && esRun === s.run)) slog.textContent = '';
    if (!(esKey === target && esRun === s.run)) { tools = {}; lastSeq = -1; }
    esKey = target; esRun = s.run;
    if (!window.EventSource) { slog.appendChild(note('This browser has no EventSource: open the run page to read the session.')); return; }
    var mine = es = new EventSource('/runs/' + s.run + '/stream?tail=' + TAIL);
    es.onmessage = function (m) { if (es !== mine) return; try { show(JSON.parse(m.data)); } catch (e) { console.error(e); } };
    es.addEventListener('end', function () { mine.close(); if (es === mine) { es = null; soon(); } });
  }

  // -- the tabs and the selected session's bar ---------------------------------------------------------

  function showTabs() {
    tabs.textContent = '';
    var list = [{key: ASSISTANT, label: 'Assistant'}].concat(sessions.map(function (s) { return {key: s.mkey, label: s.mkey, s: s}; }));
    if (target !== ASSISTANT && !current()) list.push({key: target, label: target, gone: true});
    list.forEach(function (t) {
      var b = el('button', (t.key === target ? 'on' : '') + (t.gone ? ' gone' : ''));
      b.type = 'button'; b.setAttribute('role', 'tab'); b.setAttribute('aria-selected', t.key === target ? 'true' : 'false');
      b.dataset.target = t.key;
      b.appendChild(document.createTextNode(t.label));
      if (t.s) {
        b.title = t.s.mkey + ' — run ' + t.s.run + ' on queue ' + t.s.queue + ' (' + t.s.label + '), ' + t.s.state;
        b.appendChild(el('span', 'tab-state run-' + t.s.state, t.s.state));
        if (t.s.pending.length) b.appendChild(el('span', 'tab-wait', t.s.pending.length + ' to approve'));
      } else if (t.gone) b.title = 'No working session is open on ' + t.key + ' now';
      b.onclick = function () { select(t.key); };
      tabs.appendChild(b);
    });
  }

  function showBar() {
    var s = current();
    bar.hidden = target === ASSISTANT;
    if (target === ASSISTANT) return;
    var mk = document.getElementById('cs-mkey'), st = document.getElementById('cs-state'), run = document.getElementById('cs-run');
    mk.textContent = target; mk.href = '/m/' + encodeURIComponent(target);
    document.getElementById('cs-scope').textContent = s ? (s.sid === 'ALL' ? 'whole milestone' : s.sid) : '';
    st.hidden = !s; st.textContent = s ? s.state : ''; st.className = 'pill' + (s ? ' run-' + s.state : '');
    document.getElementById('cs-where').textContent = s
      ? 'queue ' + s.queue + ' — ' + s.label + (s.online ? '' : ' (worker offline)') + (s.model ? ' · ' + s.model : '')
      : 'No working session is open on ' + target + ' now.';
    run.hidden = !s; if (s) run.href = '/runs/' + s.run;
    document.querySelector('#chat-session .chat-session-act').hidden = !s;
    if (s && document.activeElement !== autogate) autogate.checked = !!s.auto_gate;
    document.getElementById('cs-outcome').textContent = s ? (s.finished ? 'finished: ' + s.finished + '. ' : '') + (s.outcome || '') : '';
    enable();
  }

  function showApprovals() {
    var s = target === ASSISTANT ? null : current(), list = s ? s.pending : [];
    var now = (s ? s.run : '') + ':' + list.map(function (a) { return a.id; }).join(',');
    appr.hidden = !list.length;
    if (now === apprSig) return;                // a note being typed is kept
    apprSig = now; appr.textContent = '';
    list.forEach(function (a) {
      var box = el('div', 'chat-approval');
      box.appendChild(el('div', 'muted small', 'Waiting for you · ' + a.tool + ' · ' + a.reason));
      box.appendChild(el('pre', null, a.ask));
      var n = el('input'); n.type = 'text'; n.maxLength = 1000; n.placeholder = 'Note (optional, sent to the session)';
      box.appendChild(n);
      var yes = el('button', 'small primary', 'Allow'), no = el('button', 'small danger', 'Deny');
      yes.type = no.type = 'button';
      [[yes, true], [no, false]].forEach(function (p) {
        p[0].onclick = function () {
          yes.disabled = no.disabled = true;
          api('POST', '/api/runs/' + s.run + '/approvals/' + a.id, {allow: p[1], note: n.value})
            .then(function () { box.remove(); soon(); }).catch(function (e) { yes.disabled = no.disabled = false; fail(e); });
        };
      });
      var row = el('div', 'chat-buttons'); row.appendChild(yes); row.appendChild(no); box.appendChild(row);
      appr.appendChild(box);
    });
  }

  function enable() {
    if (target === ASSISTANT) { send.disabled = busy || !ready; return; }
    var s = current();
    send.disabled = !s || !s.online;
  }

  function refresh() { showTabs(); showBar(); showApprovals(); attach(); }

  function loadSessions() {
    clearTimeout(sessTimer);
    return api('GET', '/api/sessions').then(function (d) {
      var s = JSON.stringify(d.sessions);
      sessions = d.sessions || [];
      if (s !== sessSig) { sessSig = s; refresh(); }
      else attach();                            // a stream that ended while its run goes on is opened again
    }).catch(function (e) { if (target !== ASSISTANT) say('Could not load the sessions: ' + (e.message || e), true); })
      .then(function () { sessTimer = setTimeout(loadSessions, 5000); });
  }
  function soon() { clearTimeout(sessTimer); sessTimer = setTimeout(loadSessions, 400); }

  function select(key) {
    store('chat-draft:' + target, text.value);
    target = key;
    store('chat-target', key === ASSISTANT ? null : key);
    var a = key === ASSISTANT;
    log.hidden = !a; slog.hidden = a; clearBtn.hidden = !a; modelField.hidden = !a; cutField.hidden = a;
    text.maxLength = a ? 2000 : 20000;
    text.placeholder = a ? ASK : 'Prompt to ' + key + "'s working session — it goes straight to the session";
    text.value = stored('chat-draft:' + key) || '';
    cut.checked = false; say('');
    apprSig = '';
    refresh();
    if (!a) slog.scrollTop = slog.scrollHeight;
  }

  // -- sending ---------------------------------------------------------------------------------------

  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var t = text.value.trim();
    if (!t) return;
    if (target === ASSISTANT) {
      if (busy || !ready) return;
      send.disabled = true; say('');
      store('chat-model', model.value);
      api('POST', '/api/chat', {text: t, model: model.value}).then(function () {
        text.value = ''; store('chat-draft:' + ASSISTANT, null);
        sig = ''; return load();
      }).catch(function (e) { fail(e); send.disabled = false; });
      return;
    }
    var key = target, s = current();
    if (!s) return;
    send.disabled = true; say('');
    api('POST', '/api/sessions/' + encodeURIComponent(key) + '/prompt', {text: t, interrupt: cut.checked}).then(function (j) {
      if (target === key) { text.value = ''; cut.checked = false; }
      store('chat-draft:' + key, null);
      say('Sent to ' + key + ' (run ' + j.run + ').');
      soon();
    }).catch(fail).then(enable);
  });
  text.addEventListener('input', function () { store('chat-draft:' + target, text.value); });
  text.addEventListener('keydown', function (ev) {     // Enter sends, Shift+Enter breaks the line; not while an IME composes (Korean)
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) { ev.preventDefault(); form.requestSubmit(); }
  });
  clearBtn.addEventListener('click', function () {
    clearBtn.disabled = true;
    api('DELETE', '/api/chat').then(function () { sig = ''; return load(); })
      .catch(fail).then(function () { clearBtn.disabled = false; });
  });
  document.getElementById('cs-interrupt').addEventListener('click', function () {
    var key = target;
    api('POST', '/api/sessions/' + encodeURIComponent(key) + '/interrupt').then(function (j) { say('Interrupted ' + key + ' (run ' + j.run + ').'); soon(); }).catch(fail);
  });
  document.getElementById('cs-stop').addEventListener('click', function () {
    var s = current();
    if (!s || !confirm('Stop run ' + s.run + ' on ' + s.mkey + '? The session can be resumed later.')) return;
    api('POST', '/api/runs/' + s.run + '/stop').then(function () { say('Run ' + s.run + ' is stopping.'); soon(); }).catch(fail);
  });
  autogate.addEventListener('change', function () {
    var s = current(), on = autogate.checked;
    if (!s) return;
    api('POST', '/api/runs/' + s.run + '/auto-gate', {on: on}).then(function () { s.auto_gate = on; soon(); })
      .catch(function (e) { autogate.checked = !on; fail(e); });
  });

  // -- start -------------------------------------------------------------------------------------------

  model.value = stored('chat-model') || model.value;
  var old = stored('chat-draft');                      // the draft's key before the tabs
  if (old) { store('chat-draft:' + ASSISTANT, old); store('chat-draft', null); }
  var asked = null;
  try { asked = new URLSearchParams(location.search).get('s'); } catch (e) {}
  var first = (asked || stored('chat-target') || ASSISTANT).trim();
  if (first !== ASSISTANT) first = first.toUpperCase();
  text.value = stored('chat-draft:' + ASSISTANT) || '';
  if (first !== ASSISTANT) select(first);
  load();
  loadSessions();
})();
