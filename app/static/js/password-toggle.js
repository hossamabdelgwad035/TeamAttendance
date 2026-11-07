/* Presentation only: never read, store or transmit password values. */
(() => {
  const config = document.querySelector('script[data-password-toggle]');
  if (!config || !config.dataset.showLabel || !config.dataset.hideLabel) return;
  const resetters = [];

  for (const input of document.querySelectorAll('input[type="password"]')) {
    if (input.closest('.password-field')) continue;
    const wrapper = document.createElement('div');
    wrapper.className = 'password-field';
    input.before(wrapper);
    wrapper.append(input);
    input.classList.add('password-toggle-input');

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'password-toggle';
    button.disabled = input.disabled;
    if (input.id) button.setAttribute('aria-controls', input.id);
    const icon = document.createElement('i');
    icon.setAttribute('aria-hidden', 'true');
    button.append(icon);
    wrapper.append(button);

    function setVisible(visible) {
      input.type = visible ? 'text' : 'password';
      button.setAttribute('aria-label', visible ? config.dataset.hideLabel : config.dataset.showLabel);
      button.setAttribute('aria-pressed', String(visible));
      icon.className = visible ? 'bi bi-eye-slash' : 'bi bi-eye';
    }
    button.addEventListener('click', () => setVisible(input.type === 'password'));
    resetters.push(() => setVisible(false));
    setVisible(false);
  }

  function hideAll() {
    for (const reset of resetters) reset();
  }
  document.addEventListener('submit', hideAll, true);
  // Also cover native form.submit(), which bypasses the submit event.
  document.addEventListener('formdata', hideAll, true);
  window.addEventListener('pagehide', hideAll);
  window.addEventListener('pageshow', hideAll);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) hideAll();
  });
})();
