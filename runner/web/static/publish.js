// Header icon: choose what origin holds that main lacks - dev, the milestone branches on dev only, the work
// branches not on dev - and have a Claude session on the server merge the ticked rows into origin/main and push.
// The hook below the list names a tag: main and the tag are then pushed together.
// The dialog first shows the rows (GET /api/publish/preview); nothing is pushed before Confirm.
// While it runs the log is shown live; a failure keeps the whole log on screen.
(function () {
  var btn = document.getElementById('publish-btn'), dlg = document.getElementById('publish-dlg');
  if (!btn || !dlg || !dlg.showModal) return;
  var body = document.getElementById('publish-body'), log = document.getElementById('publish-log'),
      go = document.getElementById('publish-go'), cancel = document.getElementById('publish-cancel'),
      note = document.getElementById('publish-note'), pick = document.getElementById('publish-pick'),
      hooks = document.getElementById('publish-hooks'), tag = document.getElementById('publish-tag'),
      tagMsg = document.getElementById('publish-tag-msg'), count = document.getElementById('publish-count'),
      github = dlg.getAttribute('data-github') || '',
      timer = null, seen = 0, running = false, rows = [], picked = {};
  var GROUPS = [['dev', 'dev 브랜치', 'dev 전체. 아래의 dev 반영분을 모두 담고 있습니다.'],
                ['landed', 'dev에만 반영된 브랜치', 'dev에 병합되었고 main에는 없는 마일스톤 브랜치 (병합된 시점의 커밋).'],
                ['work', '작업 브랜치로만 푸시된 마일스톤', 'origin에 wf-* 브랜치로만 있고 dev에 없는 커밋이 있습니다. dev의 게이트를 거치지 않은 작업입니다.'],
                ['other', '그 밖의 브랜치', 'dev에 없는 커밋이 있는 다른 브랜치.']];
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function show(lines) {
    body.textContent = '';
    lines.forEach(function (l) { body.appendChild(el('p', null, l)); });
  }
  function kst(iso) {
    var d = new Date(iso);
    if (isNaN(d)) return '';
    return d.toLocaleString('sv-SE', {timeZone: 'Asia/Seoul'}).slice(0, 16) + ' (KST)';
  }
  function json(r) { return r.json().then(function (b) { return {status: r.status, body: b || {}}; }); }
  function reset() { log.textContent = ''; log.hidden = true; seen = 0; }
  function choosing(on) { pick.hidden = !on || !rows.length; hooks.hidden = !on || !rows.length; note.hidden = !on; count.hidden = !on; }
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
      c.why.textContent = by ? '← ' + by.branch + '에 포함' : '';
      if (c.box.checked) n += 1;
      if (picked[c.id] && !by) merges += 1;
    });
    count.textContent = n ? '선택 ' + n + '개 · 병합 ' + merges + '번' + (tag.value.trim() ? ' · 태그 ' + tag.value.trim() : '') : '';
    go.disabled = running || !merges;
  }
  function row(c) {
    var r = el('label', 'pick-row'), box = el('input'), main = el('span', 'pick-main'), sub = el('span', 'pick-sub muted small');
    box.type = 'checkbox';
    box.addEventListener('change', function () { if (box.checked) picked[c.id] = true; else delete picked[c.id]; refresh(); });
    if (c.mkey) main.appendChild(el('span', 'mid', c.mkey));
    main.appendChild(el('span', 'pick-branch', c.branch));
    if (c.stage) main.appendChild(el('span', 'badge', c.stage + '까지'));
    if (c.milestone && c.milestone.status) main.appendChild(el('span', 'badge', c.milestone.status));
    var a = el('a', null); a.href = github + '/commit/' + c.sha; a.target = '_blank'; a.rel = 'noopener';
    a.appendChild(el('code', null, String(c.sha).slice(0, 9)));
    a.addEventListener('click', function (e) { e.stopPropagation(); });
    main.appendChild(a);
    main.appendChild(el('span', 'muted small', 'main에 없는 커밋 ' + c.ahead + '개' + (c.kind === 'dev' || c.kind === 'landed' ? '' : ' · dev에도 없는 커밋 ' + c.not_in_dev + '개')));
    if (c.conflict) main.appendChild(el('span', 'badge conflict', '충돌 예상'));
    c.why = el('span', 'pick-why muted small'); main.appendChild(c.why);
    sub.textContent = [c.milestone && c.milestone.title, c.subject, kst(c.date)].filter(Boolean).join(' · ');
    r.appendChild(box); var text = el('span', 'pick-text'); text.appendChild(main); text.appendChild(sub); r.appendChild(text);
    c.box = box; c.row = r;
    return r;
  }
  function list(cands) {
    rows = cands || []; picked = {}; pick.textContent = '';
    GROUPS.forEach(function (g) {
      var mine = rows.filter(function (c) { return c.kind === g[0]; });
      if (!mine.length) return;
      var box = el(g[0] === 'other' ? 'details' : 'section', 'pick-group');
      var head = el(g[0] === 'other' ? 'summary' : 'h3', null, g[1] + ' ');
      head.appendChild(el('span', 'count', String(mine.length)));
      box.appendChild(head); box.appendChild(el('p', 'muted small', g[2]));
      mine.forEach(function (c) { box.appendChild(row(c)); });
      pick.appendChild(box);
    });
    refresh();
  }
  function done(b) {
    var r = b.result || {}, parts = (r.merged || []).map(function (m) { return m.branch + ' ' + String(m.sha).slice(0, 9); });
    var lines = ['완료했습니다. origin/main' + (r.main ? ' (' + String(r.main).slice(0, 9) + ')' : '') + '에 병합되었습니다: ' + (parts.join(', ') || 'dev')];
    if (r.tag) lines.push('태그 ' + r.tag.name + '이 main과 함께 푸시되었습니다.');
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
      else if (b.state === 'failed') show(['실패했습니다: ' + (b.error || '알 수 없는 오류'), '전체 로그는 아래와 서버의 publish/last.log에 있습니다. 다시 하려면 창을 닫고 아이콘을 다시 누르십시오.']);
    }).catch(function () { timer = setTimeout(poll, 3000); });
  }
  function open() {
    reset(); go.textContent = 'Confirm'; go.disabled = true; rows = []; picked = {}; pick.textContent = '';
    choosing(false); show(['origin을 확인하는 중…']);
    fetch('/api/publish/preview', {credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      var b = x.body;
      if (x.status >= 400) return show([b.detail || ('확인하지 못했습니다 (' + x.status + ')')]);
      show(b.lines || []);
      if (b.state === 'running') { running = true; poll(); return; }
      tag.placeholder = '비워 두면 태그 없음' + (b.latest_tag ? ' (가장 최근: ' + b.latest_tag + ')' : '');
      list(b.can_publish ? b.candidates : []);
      choosing(true);
    }).catch(function () { show(['확인 요청이 실패했습니다.']); });
  }
  btn.addEventListener('click', function () {
    dlg.showModal();
    if (!running) open();
  });
  tag.addEventListener('input', refresh);
  cancel.addEventListener('click', function () { dlg.close(); });
  dlg.addEventListener('close', function () { if (!running) clearTimeout(timer); });
  go.addEventListener('click', function () {
    if (running || go.disabled) return;
    var inside = implied(), picks = rows.filter(function (c) { return picked[c.id] && !inside[c.id]; })
                                       .map(function (c) { return {id: c.id, sha: c.sha}; });
    if (!picks.length) return;
    var names = rows.filter(function (c) { return c.box.checked; }).map(function (c) { return c.branch; });
    running = true; go.disabled = true; reset(); choosing(false);
    show(['Claude 세션이 ' + names.join(', ') + '을(를) main에 병합하고 푸시하는 중입니다' + (tag.value.trim() ? ' (태그 ' + tag.value.trim() + ')' : '') + '. 이 창을 닫아도 계속 진행됩니다.']);
    fetch('/api/publish', {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json', 'Content-Type': 'application/json'},
                           body: JSON.stringify({picks: picks, tag: tag.value.trim(), message: tagMsg.value.trim()})}).then(json).then(function (x) {
      if (x.status >= 400 && x.status !== 409) {
        running = false; show([x.body.detail || ('시작하지 못했습니다 (' + x.status + ')')]); choosing(true); refresh(); return;
      }
      poll();
    }).catch(function () { running = false; show(['요청이 실패했습니다. 결과를 확인한 뒤 다시 시도하십시오.']); });
  });
})();
