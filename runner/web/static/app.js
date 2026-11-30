// Reload the page when a new snapshot is indexed (SSE /events).
(function () {
  if (!window.EventSource) return;
  var es = new EventSource('/events');
  es.addEventListener('snapshot', function () { location.reload(); });
})();
