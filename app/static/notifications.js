/* Same-origin authenticated WebSocket; persisted history remains the source of truth. */
(() => {
  const link = document.querySelector('[data-notifications]');
  if (!link) return;
  const badge = link.querySelector('[data-unread]');
  let socket, stopped = false, timer;
  const show = value => {
    if (!Number.isSafeInteger(value) || value < 0) return;
    badge.textContent = value > 0 ? String(value) : '';
    badge.hidden = value === 0;
  };
  async function refreshCount() {
    try {
      const response = await fetch(link.dataset.count, {credentials:'same-origin', cache:'no-store'});
      if (response.ok && !response.redirected) show((await response.json()).unread);
    } catch (_) {}
  }
  async function markListedRead() {
    for (const form of document.querySelectorAll('[data-mark-notification-read]')) {
      try {
        const response = await fetch(form.action, {method:'POST', body:new FormData(form), credentials:'same-origin', cache:'no-store'});
        if (!response.ok || new URL(response.url).pathname !== new URL(link.href).pathname) continue;
        const item = form.closest('[data-notification-item]');
        item.classList.remove('border-primary', 'bg-primary-subtle');
        item.querySelector('[data-read-state]').textContent = form.dataset.readLabel;
        form.remove();
      } catch (_) { /* Keep the manual read button when the request fails. */ }
    }
    await refreshCount();
  }
  async function connect() {
    if (stopped) return;
    let token;
    try {
      const response = await fetch(link.dataset.token, {credentials:'same-origin', cache:'no-store'});
      if (!response.ok || response.redirected) { badge.hidden = true; stopped = true; return; }
      token = (await response.json()).csrf_token;
      if (typeof token !== 'string' || stopped) return;
    } catch (_) { if (!stopped) timer = setTimeout(connect, 5000); return; }
    const address = new URL(link.dataset.socket, location.href);
    address.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    socket = new WebSocket(address);
    socket.onopen = () => socket.send(JSON.stringify({csrf_token: token}));
    socket.onmessage = event => { try { show(JSON.parse(event.data).unread); } catch (_) {} };
    socket.onclose = () => { if (!stopped) timer = setTimeout(connect, 5000); };
    socket.onerror = () => { badge.hidden = true; socket.close(); };
  }
  function stop() { stopped = true; clearTimeout(timer); if (socket) socket.close(); }
  document.addEventListener('submit', event => { if (new URL(event.target.action).pathname === '/auth/logout') stop(); });
  window.addEventListener('pagehide', stop);
  window.addEventListener('pageshow', event => { if (event.persisted) { stopped = false; connect(); } });
  refreshCount();
  markListedRead();
  connect();
})();
