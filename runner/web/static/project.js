// The header's project choice. It is a setting of the whole runner (kept in the store), not of this tab:
// every page shows the chosen project from then on.
(function () {
  var pick = document.getElementById('project-pick');
  if (!pick) return;
  pick.addEventListener('change', function () {
    var key = pick.value;
    if (key === '+') { pick.value = pick.dataset.current; location.href = '/repos#new-project'; return; }
    pick.disabled = true;
    fetch('/api/projects/current', {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'Accept': 'application/json'}, body: JSON.stringify({key: key})})
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); })
      .then(function () {
        // A milestone, a run or an issue of the project just left is not in the one chosen: go to its list.
        var p = location.pathname;
        if (p.indexOf('/m/') === 0 || p.indexOf('/queue/left') === 0) location.href = '/';
        else if (p.indexOf('/runs/') === 0) location.href = '/runs';
        else if (p.indexOf('/issues/') === 0) location.href = '/issues';
        else location.href = p;
      })
      .catch(function () { pick.value = pick.dataset.current; pick.disabled = false; });
  });
})();
