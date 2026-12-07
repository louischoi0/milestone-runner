// Header icon: choose what origin holds that main lacks - dev, the milestone branches on dev only, the work
// branches not on dev - and have a Claude session on the server merge the ticked rows into origin/main and push.
// An optional tag goes with main in one atomic push. The rows come from GET /api/publish/preview; nothing is
// pushed before Confirm. While it runs the log is shown live; a failure keeps the whole log on screen.
// The dialog carries no explanatory text: the tag field shows the latest tag as its placeholder, and the
// preview's lines are shown only when there is nothing to choose (the reason) or the preview failed.
(function () {
  var btn = document.getElementById('publish-btn'), dlg = document.getElementById('publish-dlg');
  if (!btn || !dlg || !dlg.showModal) return;
  var body = document.getElementById('publish-body'), log = document.getElementById('publish-log'),
      go = document.getElementById('publish-go'), cancel = document.getElementById('publish-cancel'),
      pick = document.getElementById('publish-pick'), hooks = document.getElementById('publish-hooks'),
      tag = document.getElementById('publish-tag'), tagMsg = document.getElementById('publish-tag-msg'),
      tagMsgRow = document.getElementById('publish-tag-msg-row'), count = document.getElementById('publish-count'),
      tagNext = document.getElementById('publish-tag-next'), latest = '',
      github = dlg.getAttribute('data-github') || '',
      timer = null, seen = 0, running = false, rows = [], picked = {};
  var GROUPS = [['dev', 'dev'], ['landed', 'Landed on dev'], ['work', 'Work branches'], ['other', 'Other']];
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function show(lines) {
    body.textContent = '';
    (lines || []).forEach(function (l) { body.appendChild(el('p', null, l)); });
    body.hidden = !body.childNodes.length;
  }
  function kst(iso) {
    var d = new Date(iso);
    return isNaN(d) ? '' : d.toLocaleString('sv-SE', {timeZone: 'Asia/Seoul'}).slice(0, 16);
  }
  // The latest tag with its patch number raised by one, keeping any prefix: v3.6.6 -> v3.6.7. '' if it is not x.y.z.
  function nextPatch(t) {
    var m = /^(.*?)(\d+)\.(\d+)\.(\d+)$/.exec(t || '');
    return m ? m[1] + m[2] + '.' + m[3] + '.' + (parseInt(m[4], 10) + 1) : '';
  }
  function json(r) { return r.json().then(function (b) { return {status: r.status, body: b || {}}; }); }
  function reset() { log.textContent = ''; log.hidden = true; seen = 0; }
  function choosing(on) { pick.hidden = hooks.hidden = !on || !rows.length; count.hidden = !on; }
  function implied() {
    var inside = {};
    rows.forEach(function (c) { if (picked[c.id]) (c.implies || []).forEach(function (i) { inside[i] = c; }); });
    return inside;
  }
  function refresh() {
    var inside = implied(), n = 0, merges = 0;
    rows.forEach(function (c) {
      var by = inside[c.id];
      c.box.checked = !!picked[c.id] || !!by;
      c.box.disabled = !!by || running;
      c.row.classList.toggle('implied', !!by);
      c.why.textContent = by ? '← ' + by.branch : '';
      if (c.box.checked) n += 1;
      if (picked[c.id] && !by) merges += 1;
    });
    tagMsgRow.hidden = !tag.value.trim();
    count.textContent = n ? n + ' selected' : '';
    go.disabled = running || !merges;
  }
  function row(c) {
    var r = el('label', 'pick-row'), box = el('input'), main = el('span', 'pick-main'), sub = el('span', 'pick-sub');
    box.type = 'checkbox';
    box.addEventListener('change', function () { if (box.checked) picked[c.id] = true; else delete picked[c.id]; refresh(); });
    if (c.mkey) main.appendChild(el('span', 'mid', c.mkey));
    main.appendChild(el('span', 'pick-branch', c.branch));
    if (c.stage) main.appendChild(el('span', 'badge', c.stage));
    if (c.conflict) main.appendChild(el('span', 'badge conflict', 'conflict'));
    c.why = el('span', 'pick-why'); main.appendChild(c.why);
    var right = el('span', 'pick-right');
    right.appendChild(el('span', 'pick-ahead', '+' + c.ahead));
    var a = el('a', 'pick-sha'); a.href = github + '/commit/' + c.sha; a.target = '_blank'; a.rel = 'noopener';
    a.textContent = String(c.sha).slice(0, 7);
    a.addEventListener('click', function (e) { e.stopPropagation(); });
    right.appendChild(a);
    sub.textContent = [c.milestone && c.milestone.title || c.subject, kst(c.date)].filter(Boolean).join(' · ');
    var text = el('span', 'pick-text'); text.appendChild(main); text.appendChild(sub);
    r.appendChild(box); r.appendChild(text); r.appendChild(right);
    c.box = box; c.row = r;
    return r;
  }
  function list(cands) {
    rows = cands || []; picked = {}; pick.textContent = '';
    GROUPS.forEach(function (g) {
      var mine = rows.filter(function (c) { return c.kind === g[0]; });
      if (!mine.length) return;
      var box = el(g[0] === 'other' ? 'details' : 'section', 'pick-group');
      var head = el(g[0] === 'other' ? 'summary' : 'h3', null, g[1]);
      head.appendChild(el('span', 'count', String(mine.length)));
      box.appendChild(head);
      mine.forEach(function (c) { box.appendChild(row(c)); });
      pick.appendChild(box);
    });
    refresh();
  }
  function done(b) {
    var r = b.result || {}, parts = (r.merged || []).map(function (m) { return m.branch; });
    var lines = ['Merged ' + (parts.join(', ') || 'dev') + ' into main' + (r.main ? ' ' + String(r.main).slice(0, 9) : '')];
    if (r.tag) lines.push('Tag ' + r.tag.name);
    show(lines);
  }
  function poll() {
    fetch('/api/publish/status?since=' + seen, {credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      var b = x.body;
      if (x.status >= 400) { timer = setTimeout(poll, 3000); return; }
      if (b.total < seen) { reset(); }
      if (b.lines && b.lines.length) {
        var stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
        log.hidden = false; log.textContent += (log.textContent ? '\n' : '') + b.lines.join('\n'); seen = b.total;
        if (stick) log.scrollTop = log.scrollHeight;
      }
      if (b.state === 'running') { timer = setTimeout(poll, 1500); return; }
      running = false; cancel.disabled = false; go.textContent = 'Confirm'; go.disabled = true;
      if (b.state === 'ok') done(b);
      else if (b.state === 'failed') show(['Failed: ' + (b.error || 'unknown error')]);
    }).catch(function () { timer = setTimeout(poll, 3000); });
  }
  function open() {
    reset(); go.textContent = 'Confirm'; go.disabled = true; rows = []; picked = {}; pick.textContent = '';
    tag.value = ''; tagMsg.value = ''; choosing(false); show(['Loading…']);
    fetch('/api/publish/preview', {credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      var b = x.body;
      if (x.status >= 400) return show([b.detail || ('HTTP ' + x.status)]);
      if (b.state === 'running') { show([]); running = true; poll(); return; }
      latest = b.latest_tag || '';
      tag.placeholder = latest;
      tag.value = nextPatch(latest);          // the default: the latest tag's z + 1; cleared, no tag is made
      tagNext.disabled = !nextPatch(latest);
      var cands = b.can_publish ? b.candidates : [];
      show(cands && cands.length ? [] : b.lines);
      list(cands);
      choosing(true);
    }).catch(function () { show(['Request failed']); });
  }
  btn.addEventListener('click', function () {
    dlg.showModal();
    if (!running) open();
  });
  tag.addEventListener('input', refresh);
  tagNext.addEventListener('click', function () {
    var n = nextPatch(latest);
    if (!n) return;
    tag.value = n; refresh(); tag.focus();
  });
  cancel.addEventListener('click', function () { dlg.close(); });
  dlg.addEventListener('close', function () { if (!running) clearTimeout(timer); });
  go.addEventListener('click', function () {
    if (running || go.disabled) return;
    var inside = implied(), picks = rows.filter(function (c) { return picked[c.id] && !inside[c.id]; })
                                       .map(function (c) { return {id: c.id, sha: c.sha}; });
    if (!picks.length) return;
    running = true; go.disabled = true; reset(); choosing(false); show([]);
    fetch('/api/publish', {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json', 'Content-Type': 'application/json'},
                           body: JSON.stringify({picks: picks, tag: tag.value.trim(), message: tagMsg.value.trim()})}).then(json).then(function (x) {
      if (x.status >= 400 && x.status !== 409) {
        running = false; show([x.body.detail || ('HTTP ' + x.status)]); choosing(true); refresh(); return;
      }
      poll();
    }).catch(function () { running = false; show(['Request failed']); });
  });
})();
