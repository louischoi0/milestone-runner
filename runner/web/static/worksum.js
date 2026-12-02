// Work status: the English summary of the work order's stage log fills in while Claude writes it.
(function () {
  var box = document.getElementById('work-content');
  if (!box || box.getAttribute('data-pending') !== '1') return;
  var tries = 0;
  function tick() {
    if (++tries > 60) return;
    setTimeout(function () {
      fetch('/m/' + encodeURIComponent(box.getAttribute('data-key')) + '/work', {credentials: 'same-origin'})
        .then(function (r) { return r.ok ? r.text() : null; })
        .then(function (h) {
          if (h === null) return tick();
          box.innerHTML = h;
          if (/Summarising/.test(h)) tick();
        }).catch(tick);
    }, 4000);
  }
  tick();
})();
