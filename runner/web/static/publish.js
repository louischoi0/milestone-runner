// Header icon: merge the latest dev into origin/main and push, by a Claude session on the server.
// The dialog first shows what would happen (GET /api/publish/preview); nothing is pushed before Confirm.
// While it runs the log is shown live; a failure keeps the whole log on screen.
(function () {
  var btn = document.getElementById('publish-btn'), dlg = document.getElementById('publish-dlg');
  if (!btn || !dlg || !dlg.showModal) return;
  var body = document.getElementById('publish-body'), log = document.getElementById('publish-log'),
      go = document.getElementById('publish-go'), cancel = document.getElementById('publish-cancel'),
      note = document.getElementById('publish-note'), timer = null, seen = 0, running = false;
  function show(lines, ok) {
    body.textContent = '';
    lines.forEach(function (l) { var p = document.createElement('p'); p.textContent = l; body.appendChild(p); });
    go.disabled = !ok;
  }
  function json(r) { return r.json().then(function (b) { return {status: r.status, body: b || {}}; }); }
  function reset() { log.textContent = ''; log.hidden = true; seen = 0; }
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
      running = false; cancel.disabled = false; go.textContent = 'Confirm';
      if (b.state === 'ok') show(['완료했습니다. origin/main에 dev가 병합되었습니다.' + (b.result ? ' (main ' + String(b.result.main).slice(0, 9) + ')' : '')], false);
      else if (b.state === 'failed') { show(['실패했습니다: ' + (b.error || '알 수 없는 오류'), '전체 로그는 아래와 서버의 publish/last.log에 있습니다.'], false); go.textContent = 'Retry'; go.disabled = false; }
    }).catch(function () { timer = setTimeout(poll, 3000); });
  }
  btn.addEventListener('click', function () {
    if (running) { dlg.showModal(); return; }
    reset(); go.textContent = 'Confirm'; note.hidden = false; show(['확인 중…'], false); dlg.showModal();
    fetch('/api/publish/preview', {credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      var b = x.body;
      if (x.status >= 400) return show([b.detail || ('확인하지 못했습니다 (' + x.status + ')')], false);
      show(b.lines || [], !!b.can_publish);
      if (b.state === 'running') { running = true; note.hidden = true; poll(); }
    }).catch(function () { show(['확인 요청이 실패했습니다.'], false); });
  });
  cancel.addEventListener('click', function () { dlg.close(); });
  dlg.addEventListener('close', function () { if (!running) clearTimeout(timer); });
  go.addEventListener('click', function () {
    if (running || go.disabled) return;
    running = true; go.disabled = true; cancel.disabled = true; note.hidden = true; reset();
    show(['Claude 세션이 dev를 main에 병합하고 푸시하는 중입니다. 이 창을 닫아도 계속 진행됩니다.'], false);
    cancel.disabled = false;
    fetch('/api/publish', {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      if (x.status >= 400 && x.status !== 409) { running = false; show([x.body.detail || ('시작하지 못했습니다 (' + x.status + ')')], false); return; }
      poll();
    }).catch(function () { running = false; show(['요청이 실패했습니다. 결과를 확인한 뒤 다시 시도하십시오.'], false); });
  });
})();
