// Live view of one run (W3): the session's messages as they arrive, tool
// calls folded with their results, the last error on top, approvals and
// controls. Talks to /runs/<id>/stream (SSE) and /api/runs/<id>/*.
(function () {
  var root = document.getElementById('run');
  if (!root) return;
  var id = root.dataset.run;
  var log = document.getElementById('log');
  var follow = document.getElementById('follow');
  var showThinking = document.getElementById('show-thinking');
  var tools = {};
  var lastSeq = -1;
  var issues = 0;

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  }
  function scroll() { if (follow.checked) window.scrollTo(0, document.body.scrollHeight); }
  var KST_FMT = new Intl.DateTimeFormat('en-GB', {timeZone: 'Asia/Seoul', hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit'});
  function kstTime(ts) { var d = new Date(ts); return isNaN(d) ? (ts || '').slice(11, 19) : KST_FMT.format(d); }   // an event's time, in KST
  function time(ev) { return el('span', 'ts', kstTime(ev.ts || '')); }

  function issue(kind, text) {
    issues += 1;
    document.getElementById('issue-count').textContent = issues;
    var li = el('li');
    li.appendChild(el('span', 'badge t-' + kind, kind));
    li.appendChild(document.createTextNode(' ' + String(text).slice(0, 400)));
    document.getElementById('issues').prepend(li);
  }
  function lastError(text) {
    var b = document.getElementById('lasterror');
    b.hidden = false;
    b.textContent = 'Last error: ' + String(text).slice(0, 600);
  }
  function setState(ev) {
    var s = document.getElementById('state');
    s.textContent = ev.state;
    s.className = 'pill run-' + ev.state;
    if (ev.cost !== null && ev.cost !== undefined) document.getElementById('cost').textContent = '$' + Number(ev.cost).toFixed(4);
    if (ev.turns !== null && ev.turns !== undefined) document.getElementById('turns').textContent = ev.turns;
    document.getElementById('outcome').textContent = ev.outcome || '';
    var ended = ['stopped', 'failed', 'lost'].indexOf(ev.state) >= 0;
    document.getElementById('controls').hidden = ended;
    if (ended) document.getElementById('resume-panel').hidden = false;
  }

  function stageMark(sid, what) {
    var box = document.getElementById('stages-live');
    if (!box) return;
    box.hidden = false;
    var li = document.getElementById('stg-' + sid);
    if (!li) { li = el('li'); li.id = 'stg-' + sid; box.querySelector('ol').appendChild(li); }
    li.textContent = '';
    li.appendChild(el('b', null, sid + ' '));
    li.appendChild(el('span', 'pill ' + (what === 'landed' ? 'ok' : what === 'stopped' ? 'st-open' : 'run-running'), what));
    if (what === 'stopped') issue('stage', sid + ' stopped');
  }

  function approval(ev) {
    var sec = document.getElementById('approvals');
    var list = document.getElementById('approval-list');
    sec.hidden = false;
    var li = el('li', 'approval');
    li.id = 'approval-' + ev.id;
    li.appendChild(el('div', 'muted', ev.tool + ' · ' + ev.reason));
    li.appendChild(el('pre', 'cmd', ev.ask));
    var note = el('input');
    note.placeholder = 'Note (optional, sent to the session)';
    li.appendChild(note);
    var yes = el('button', 'primary', 'Allow');
    var no = el('button', 'danger', 'Deny');
    function answer(allow) {
      post('/api/runs/' + id + '/approvals/' + ev.id, {allow: allow, note: note.value}).then(function () { li.remove(); if (!list.children.length) sec.hidden = true; });
    }
    yes.onclick = function () { answer(true); };
    no.onclick = function () { answer(false); };
    var row = el('div', 'buttons'); row.appendChild(yes); row.appendChild(no); li.appendChild(row);
    list.appendChild(li);
  }

  function render(ev) {
    if (ev.seq <= lastSeq) return;
    lastSeq = ev.seq;
    // The runner's 4-minute heartbeat and a `NO CHANGE` answer are not shown; a PROGRESS answer is.
    if (ev.heartbeat && (ev.kind === 'operator' || !/PROGRESS\s*\[/.test(ev.text || ''))) return;
    var li;
    switch (ev.kind) {
      case 'operator':
        li = el('li', 'ev operator'); li.appendChild(time(ev));
        li.appendChild(el('div', 'who', ev.first ? 'run prompt' : ev.auto ? 'auto gate' : 'operator'));
        if (/^\(auto gate (ON|OFF)\)$/.test(ev.text || '')) {
          var on = ev.text.indexOf('ON') >= 0;
          document.getElementById('autogate-badge').hidden = !on;
          var cb = document.getElementById('autogate'); if (cb) cb.checked = on;
        }
        li.appendChild(el('pre', 'body', ev.text)); break;
      case 'text':
        // A milestone id: two letters, or <CATEGORY>-<LL>-<NNN> (runner/parser.py MID).
        var mm = /STAGE\s+((?:[A-Z]{2,5}-[A-Z]{2}-\d{3}|[A-Z]{2})-S[0-9a-z-]+)\s+(started|landed|stopped)/g, hit;
        var fin = /MILESTONE\s+(?:[A-Z]{2,5}-[A-Z]{2}-\d{3}|[A-Z]{2})\s+(closed|stopped)/.exec(ev.text || '');
        if (fin) { document.getElementById('outcome').textContent = 'milestone ' + fin[1]; if (fin[1] === 'stopped') issue('milestone', ev.text.slice(0, 300)); }
        while ((hit = mm.exec(ev.text || '')) !== null) stageMark(hit[1], hit[2]);
        li = el('li', 'ev text' + (ev.sub ? ' sub' : '')); li.appendChild(time(ev));
        li.appendChild(el('pre', 'body', ev.text)); break;
      case 'thinking':
        li = el('li', 'ev thinking'); li.hidden = !showThinking.checked; li.appendChild(time(ev));
        li.appendChild(el('pre', 'body', ev.text)); break;
      case 'tool':
        li = el('li', 'ev tool' + (ev.sub ? ' sub' : ''));
        var d = el('details');
        var sm = el('summary'); sm.appendChild(time(ev));
        sm.appendChild(el('b', 'tname', ev.name)); sm.appendChild(el('code', 'what', ' ' + (ev.what || '').slice(0, 200)));
        var st = el('span', 'pill tstate', 'running'); sm.appendChild(st);
        d.appendChild(sm);
        d.appendChild(el('pre', 'body input', JSON.stringify(ev.input, null, 2)));
        li.appendChild(d); tools[ev.id] = {details: d, state: st}; break;
      case 'result':
        var t = tools[ev.id];
        if (t) {
          t.state.textContent = ev.error ? 'error' : 'done';
          t.state.className = 'pill tstate ' + (ev.error ? 'st-open' : 'ok');
          t.details.appendChild(el('pre', 'body out' + (ev.error ? ' err' : ''), ev.text + (ev.truncated ? '\n… (truncated)' : '')));
          if (ev.error) { t.details.open = true; issue('tool', ev.text); lastError(ev.text); }
          return;
        }
        li = el('li', 'ev result'); li.appendChild(el('pre', 'body', ev.text)); break;
      case 'denied':
        issue('denied', ev.ask + ' — ' + ev.reason);
        li = el('li', 'ev denied'); li.appendChild(time(ev));
        li.appendChild(el('div', 'who', 'refused by policy')); li.appendChild(el('pre', 'body', ev.ask + '\n' + ev.reason)); break;
      case 'approval':
        approval(ev);
        li = el('li', 'ev approval'); li.appendChild(time(ev));
        li.appendChild(el('div', 'who', 'waiting for approval')); li.appendChild(el('pre', 'body', ev.ask)); break;
      case 'auto-approved':
        li = el('li', 'ev approval'); li.appendChild(time(ev));
        li.appendChild(el('div', 'who', 'approved by auto gate · ' + ev.reason)); li.appendChild(el('pre', 'body', ev.ask)); break;
      case 'approval-answer':
        var a = document.getElementById('approval-' + ev.id); if (a) a.remove();
        if (!ev.allow) issue('denied', 'operator denied approval ' + ev.id + (ev.note ? ': ' + ev.note : ''));
        li = el('li', 'ev meta', (ev.allow ? 'allowed' : 'denied') + (ev.note ? ' — ' + ev.note : '')); break;
      case 'turn-end':
        li = el('li', 'ev turn'); li.appendChild(time(ev));
        li.appendChild(el('div', 'who', 'turn ended · ' + (ev.reason || ev.subtype) + ' · ' + ev.turns + ' turns · $' + (ev.cost || 0).toFixed(4)));
        if (ev.is_error) { issue('turn', ev.subtype); lastError(ev.subtype); }
        if (ev.denials) issue('denied', ev.denials + ' tool call(s) denied this turn');
        break;
      case 'failure':
        (function () {
          var f = document.getElementById('failure');
          if (!f) return;
          f.hidden = false;
          document.getElementById('failure-cause').textContent = ev.cause || '';
          document.getElementById('failure-detail').textContent = ev.detail || '';
          document.getElementById('failure-code').textContent = ev.exit_code == null ? '—' : ev.exit_code;
          document.getElementById('failure-error').textContent = ev.error || '—';
          document.getElementById('failure-stderr').textContent = (ev.stderr && ev.stderr.length) ? ev.stderr.join('\n') : '(nothing captured)';
        })();
        issue('failure', (ev.cause || '') + ': ' + (ev.detail || ''));
        li = el('li', 'ev error'); li.appendChild(time(ev)); li.appendChild(el('pre', 'body', (ev.cause || '') + '\n' + (ev.detail || ''))); break;
      case 'error':
        issue('error', ev.text); lastError(ev.text);
        li = el('li', 'ev error'); li.appendChild(time(ev)); li.appendChild(el('pre', 'body', ev.text)); break;
      case 'warning':
        issue('warning', ev.text);
        li = el('li', 'ev meta', 'warning · ' + ev.text); break;
      case 'state':
        setState(ev); return;
      case 'system':
        if (ev.subtype === 'init') {
          if (ev.model) { var md = document.getElementById('model'); if (md) md.firstChild.textContent = ev.model + ' '; }
          li = el('li', 'ev meta', 'session started · ' + (ev.model || '') + ' · ' + (ev.cwd || ''));
        } else { return; }
        break;
      default: return;
    }
    log.appendChild(li);
    scroll();
  }

  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().then(function (j) { if (!r.ok) { alert(j.error || r.status); throw j; } return j; }); });
  }

  var es;
  function connect() {
    es = new EventSource('/runs/' + id + '/stream?after=' + lastSeq);
    es.onmessage = function (m) { try { render(JSON.parse(m.data)); } catch (e) { console.error(e); } };
    es.addEventListener('end', function () { es.close(); });
  }
  connect();

  showThinking.onchange = function () {
    log.querySelectorAll('.thinking').forEach(function (x) { x.hidden = !showThinking.checked; });
  };
  var form = document.getElementById('prompt-form');
  var box = document.getElementById('prompt');
  form.onsubmit = function (e) {
    e.preventDefault();
    var text = box.value.trim(); if (!text) return;
    post('/api/runs/' + id + '/prompt', {text: text}).then(function () { box.value = ''; });
  };
  box.onkeydown = function (e) { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) form.requestSubmit(); };
  document.getElementById('interrupt').onclick = function () { post('/api/runs/' + id + '/interrupt'); };
  document.getElementById('stop').onclick = function () {
    if (confirm('Stop this run? The session can be resumed later.')) post('/api/runs/' + id + '/stop');
  };
  var ag = document.getElementById('autogate');
  if (ag) ag.onchange = function () {
    post('/api/runs/' + id + '/auto-gate', {on: ag.checked}).catch(function () { ag.checked = !ag.checked; });
  };
  var rf = document.getElementById('resume-form');
  if (rf) {
    var rt = document.getElementById('resume-text'), rm = document.getElementById('resume-model');
    var rsum = document.getElementById('resume-summary');
    var PRESETS = {
      'continue': 'Continue where you stopped: say in one line where you are (the stage, the last step done, what is left), then go on.',
      'status': 'Do not change anything yet. Report where you are: the stage, the last step done, what is left, and any question for the operator. Then end the turn.',
      'gate': 'Re-run the gate that failed or did not run (the review or the full suite), fix what it finds, and continue.',
      'answer': "Operator's answer: "
    };
    var agBox = document.getElementById('resume-autogate');
    function ag() { return agBox.checked; }
    function summary() {
      var opt = rm.options[rm.selectedIndex];
      var model = opt ? opt.textContent.split(' — ').pop() : 'default';
      rsum.textContent = 'Starts a new run · model ' + model + ' · auto gate ' + (ag() ? 'on' : 'off');
    }
    rf.querySelectorAll('[data-preset]').forEach(function (b) {
      b.onclick = function () {
        rt.value = PRESETS[b.dataset.preset];
        rt.focus(); rt.setSelectionRange(rt.value.length, rt.value.length);
      };
    });
    rm.onchange = summary;
    agBox.onchange = summary;
    summary();
    rt.onkeydown = function (e) { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) rf.requestSubmit(); };
    rf.onsubmit = function (e) {
      e.preventDefault();
      var btn = document.getElementById('resume-btn');
      btn.disabled = true; btn.textContent = 'Starting…';
      post('/api/runs/' + id + '/resume', {text: rt.value, auto_gate: ag(), model: rm.value})
        .then(function (j) { location.href = '/runs/' + j.run; })
        .catch(function () { btn.disabled = false; btn.textContent = 'Resume run'; });
    };
    var cp = document.getElementById('resume-copy');
    if (cp) cp.onclick = function () {
      var t = document.getElementById('resume-cmd').textContent;
      (navigator.clipboard ? navigator.clipboard.writeText(t) : Promise.reject()).then(function () {
        cp.textContent = 'Copied'; setTimeout(function () { cp.textContent = 'Copy'; }, 1500);
      }, function () { window.prompt('Copy the command:', t); });
    };
  }
})();
