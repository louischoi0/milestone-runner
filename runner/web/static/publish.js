// Header icon: merge the latest dev into origin/main and push. It opens a dialog that
// shows what would happen (GET /api/publish/preview); nothing is pushed before Confirm.
(function () {
  var btn = document.getElementById('publish-btn'), dlg = document.getElementById('publish-dlg');
  if (!btn || !dlg || !dlg.showModal) return;
  var body = document.getElementById('publish-body'), go = document.getElementById('publish-go'),
      cancel = document.getElementById('publish-cancel'), busy = false;
  function show(lines, ok) {
    body.textContent = '';
    lines.forEach(function (l) { var p = document.createElement('p'); p.textContent = l; body.appendChild(p); });
    go.disabled = !ok;
  }
  function json(r) { return r.json().then(function (b) { return {status: r.status, body: b || {}}; }); }
  btn.addEventListener('click', function () {
    show(['확인 중…'], false); go.textContent = 'Confirm'; dlg.showModal();
    fetch('/api/publish/preview', {credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      var b = x.body;
      if (x.status >= 400) return show([b.detail || ('확인하지 못했습니다 (' + x.status + ')')], false);
      show(b.lines || [], !!b.can_publish);
    }).catch(function () { show(['확인 요청이 실패했습니다.'], false); });
  });
  cancel.addEventListener('click', function () { if (!busy) dlg.close(); });
  go.addEventListener('click', function () {
    if (busy || go.disabled) return;
    busy = true; go.disabled = true; cancel.disabled = true; show(['병합하고 푸시하는 중…'], false);
    fetch('/api/publish', {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json'}}).then(json).then(function (x) {
      var b = x.body;
      show(x.status >= 400 ? [b.detail || ('실패했습니다 (' + x.status + ')')] : (b.lines || ['완료했습니다.']), false);
    }).catch(function () { show(['요청이 실패했습니다. 결과를 확인한 뒤 다시 시도하십시오.'], false); })
      .then(function () { busy = false; cancel.disabled = false; go.textContent = 'Confirm'; });
  });
})();
