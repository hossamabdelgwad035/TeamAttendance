/* Passive read-only refresh; authenticated server endpoint keeps the original idle deadline. */
(() => {
  const region = document.querySelector('[data-dashboard-live]');
  if (!region) return;
  const warning = document.querySelector('[data-dashboard-error]');
  let timer, controller, stopped = false, running = false;
  function schedule() {
    clearTimeout(timer);
    if (!stopped && !document.hidden) timer = setTimeout(refresh, 60000);
  }
  async function refresh() {
    if (stopped || document.hidden || running) return;
    running = true;
    controller = new AbortController();
    try {
      const response = await fetch(region.dataset.dashboardLive, {
        credentials: 'same-origin', cache: 'no-store', signal: controller.signal,
        headers: {'Accept': 'application/json'}
      });
      if (response.redirected || response.status === 401 || response.status === 403) {
        stopped = true;
        warning.hidden = false;
        return;
      }
      if (!response.ok || !(response.headers.get('content-type') || '').includes('application/json')) throw new Error();
      const data = await response.json();
      if (typeof data.html !== 'string') throw new Error();
      if (!document.hidden && !stopped) {
        // Only the same-origin, authorized, autoescaped Jinja partial is accepted here.
        region.innerHTML = data.html;
        warning.hidden = true;
      }
    } catch (error) {
      if (error.name !== 'AbortError') warning.hidden = false;
    } finally {
      running = false;
      controller = null;
      schedule();
    }
  }
  document.addEventListener('visibilitychange', () => {
    clearTimeout(timer);
    if (document.hidden) { if (controller) controller.abort(); }
    else schedule();
  });
  window.addEventListener('pagehide', () => { stopped = true; clearTimeout(timer); if (controller) controller.abort(); });
  window.addEventListener('pageshow', () => { stopped = false; schedule(); });
  schedule();
})();
