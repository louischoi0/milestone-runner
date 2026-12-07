// The alert on every page: the milestones that ask for the operator now. The page is served with the list;
// this keeps it current (a poll every 10 s), shows the count in the tab's title, and says so once in the
// tab when a new one arrives while the page is open. Built from DOM nodes only (textContent).
(function () {
  var box = document.getElementById('attn'), list = document.getElementById('attn-list'),
      head = document.getElementById('attn-head');
  if (!box || !list) return;
  var title = document.title, known = null;
  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function sig(rows) { return rows.map(function (a) { return (a.project || '') + '|' + a.mkey + '|' + a.kind + '|' + (a.at || '') + '|' + a.reason; }).join('\n'); }
  var here = box.dataset.project || '';
  function draw(rows) {
    var n = rows.length;
    box.hidden = !n;
    document.title = (n ? '(' + n + ') ' : '') + title;
    head.textContent = n + ' milestone' + (n === 1 ? '' : 's') + ' need' + (n === 1 ? 's' : '') + ' you';
    list.textContent = '';
    rows.forEach(function (a) {
      var li = el('li'), key = el('a', 'mid', a.mkey), stopped = a.kind === 'stopped';
      li.dataset.key = a.mkey; li.dataset.kind = a.kind; li.dataset.project = a.project || '';
      key.href = '/m/' + encodeURIComponent(a.mkey) + '#needs-you';
      if (a.project && here && a.project !== here) li.appendChild(el('span', 'badge src', a.project_name || a.project));
      li.appendChild(key);
      li.appendChild(el('span', 'pill ' + (stopped ? 'q-failed' : 'st-open'), stopped ? 'stopped, asks for you' : 'session waiting'));
      if (a.at_kst) li.appendChild(el('time', 'tag-at', a.at_kst + ' KST'));
      li.appendChild(el('span', 'attn-why', String(a.reason || '').slice(0, 220)));
      if (!stopped) {
        var go = el('a', '', 'Answer \u2192');
        go.href = '/?s=' + encodeURIComponent(a.mkey) + '#chat';
        li.appendChild(go);
      }
      list.appendChild(li);
    });
  }
  function keys(rows) { var k = {}; rows.forEach(function (a) { k[(a.project || '') + '|' + a.mkey + '|' + a.kind] = 1; }); return k; }
  // An alert of another project: switch the header's project first, then follow the link.
  list.addEventListener('click', function (ev) {
    var a = ev.target.closest ? ev.target.closest('a') : null, li = a && a.closest('li');
    if (!a || !li || !li.dataset.project || !here || li.dataset.project === here) return;
    ev.preventDefault();
    fetch('/api/projects/current', {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
      body: JSON.stringify({key: li.dataset.project})}).then(function (r) { if (r.ok) location.href = a.href; });
  });
  var first = Array.prototype.map.call(list.querySelectorAll('li[data-key]'), function (li) {
    return {mkey: li.dataset.key, kind: li.dataset.kind, project: li.dataset.project};
  });
  known = keys(first);
  if (first.length) document.title = '(' + first.length + ') ' + title;
  var last = null;
  function poll() {
    fetch('/api/attention', {credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.json();
    }).then(function (j) {
      var rows = j.attention || [], s = sig(rows);
      if (s === last) return;
      last = s;
      var now = keys(rows), fresh = Object.keys(now).some(function (k) { return !known[k]; });
      known = now;
      draw(rows);
      if (fresh) { box.classList.remove('attn-new'); void box.offsetWidth; box.classList.add('attn-new'); }
    }).catch(function () {});
  }
  setInterval(poll, 10000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
})();
