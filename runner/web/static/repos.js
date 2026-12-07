// The Repos page: a project's repositories and their skills.
(function () {
  var root = document.getElementById('repos');
  if (!root) return;
  var msg = document.getElementById('repos-msg');

  function post(path, body) {
    return fetch(path, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: JSON.stringify(body || {})})
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (b) { return {ok: r.ok, status: r.status, body: b}; }); });
  }
  function why(x) { return (x.body && (x.body.error || x.body.detail)) || ('failed (' + x.status + ')'); }
  function say(el, text, err) { if (!el) return; el.textContent = text; el.classList.toggle('err', !!err); }
  function reload() { location.reload(); }
  function fields(form) {
    var out = {};
    Array.prototype.forEach.call(form.elements, function (e) { if (e.name) out[e.name] = e.value; });
    return out;
  }
  function submit(form, path, note, done) {
    form.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var btn = form.querySelector('button[type=submit]');
      btn.disabled = true; say(note, 'Working…');
      post(typeof path === 'function' ? path() : path, fields(form)).then(function (x) {
        btn.disabled = false;
        if (!x.ok) return say(note, why(x), true);
        (done || reload)(x.body);
      }).catch(function () { btn.disabled = false; say(note, 'The request failed', true); });
    });
  }

  Array.prototype.forEach.call(root.querySelectorAll('.repo'), function (repo) {
    var id = repo.dataset.id;
    var scan = repo.querySelector('.repo-scan');
    scan.addEventListener('click', function () {
      scan.disabled = true; say(msg, 'Reading the skills of ' + repo.querySelector('.repo-name').textContent + '…');
      post('/api/repos/' + id + '/scan').then(function (x) {
        scan.disabled = false;
        var s = (x.body && x.body.scan) || {};
        if (!x.ok && !s.error) return say(msg, why(x), true);
        if (s.error) return say(msg, 'Read failed: ' + s.error, true);
        reload();
      }).catch(function () { scan.disabled = false; say(msg, 'The request failed', true); });
    });
    var rm = repo.querySelector('.repo-remove');
    if (rm) rm.addEventListener('click', function () {
      if (!confirm('Take ' + repo.querySelector('.repo-name').textContent + ' out of this project? Skills added here for it are deleted. The repository itself is not touched.')) return;
      post('/api/repos/' + id + '/remove').then(function (x) { x.ok ? reload() : say(msg, why(x), true); });
    });
    var dir = repo.querySelector('.repo-dir');
    dir.addEventListener('submit', function (ev) {
      ev.preventDefault();
      post('/api/repos/' + id, {local_dir: dir.elements.local_dir.value}).then(function (x) { x.ok ? reload() : say(msg, why(x), true); });
    });
    submit(repo.querySelector('.skill-add .skill-form'), '/api/repos/' + id + '/skills', repo.querySelector('.skill-form-msg'));

    Array.prototype.forEach.call(repo.querySelectorAll('.skill'), function (li) {
      var sid = li.dataset.id, body = li.querySelector('.skill-body'), view = li.querySelector('.skill-view');
      li.querySelector('.skill-on').addEventListener('change', function (ev) {
        post('/api/skills/' + sid, {enabled: ev.target.checked}).then(function (x) {
          if (!x.ok) { ev.target.checked = !ev.target.checked; return say(msg, why(x), true); }
          li.classList.toggle('off', !ev.target.checked);
        });
      });
      function load() {
        return fetch('/api/skills/' + sid, {credentials: 'same-origin', headers: {'Accept': 'application/json'}})
          .then(function (r) { if (!r.ok) throw new Error(String(r.status)); return r.json(); });
      }
      view.addEventListener('click', function () {
        if (!body.hidden) { body.hidden = true; view.setAttribute('aria-expanded', 'false'); view.textContent = 'View'; return; }
        load().then(function (k) {
          body.textContent = '';
          var path = document.createElement('p'); path.className = 'muted small';
          path.textContent = k.source === 'repo' ? k.path : 'added on this page';
          var text = document.createElement('div'); text.className = 'skill-text';
          if (!k.readable) text.textContent = 'The skill\'s file cannot be read now.';
          else if (window.renderMarkdown) text.appendChild(window.renderMarkdown(k.body)); else text.textContent = k.body;
          body.appendChild(path); body.appendChild(text);
          body.hidden = false; view.setAttribute('aria-expanded', 'true'); view.textContent = 'Hide';
        }).catch(function () { say(msg, 'The skill could not be read', true); });
      });
      var edit = li.querySelector('.skill-edit');
      if (edit) edit.addEventListener('click', function () {
        load().then(function (k) {
          body.textContent = '';
          var f = document.createElement('form'); f.className = 'skill-form';
          var d = document.createElement('input'); d.type = 'text'; d.maxLength = 900; d.value = k.description; d.setAttribute('aria-label', 'Description');
          var t = document.createElement('textarea'); t.rows = 10; t.maxLength = Number(root.dataset.skillMax) || 40000; t.value = k.body; t.setAttribute('aria-label', 'Text');
          var end = document.createElement('div'); end.className = 'form-end';
          var note = document.createElement('span'); note.className = 'muted small';
          var save = document.createElement('button'); save.type = 'submit'; save.className = 'primary'; save.textContent = 'Save';
          end.appendChild(note); end.appendChild(save); f.appendChild(d); f.appendChild(t); f.appendChild(end);
          f.addEventListener('submit', function (ev) {
            ev.preventDefault(); save.disabled = true;
            post('/api/skills/' + sid, {description: d.value, body: t.value}).then(function (x) {
              save.disabled = false; x.ok ? reload() : say(note, why(x), true);
            });
          });
          body.appendChild(f); body.hidden = false;
        }).catch(function () { say(msg, 'The skill could not be read', true); });
      });
      var del = li.querySelector('.skill-remove');
      if (del) del.addEventListener('click', function () {
        if (!confirm('Delete the skill ' + li.querySelector('.skill-name').textContent + '?')) return;
        post('/api/skills/' + sid + '/remove').then(function (x) { x.ok ? reload() : say(msg, why(x), true); });
      });
    });
  });

  var add = document.getElementById('repo-add-form');
  if (add) submit(add, '/api/repos', document.getElementById('repo-add-msg'));
  var proj = document.getElementById('project-form');
  if (proj) submit(proj, '/api/projects', document.getElementById('project-msg'), function () { location.href = '/repos'; });
  if (location.hash === '#new-project') { var np = document.getElementById('new-project'); if (np) np.open = true; }
})();
