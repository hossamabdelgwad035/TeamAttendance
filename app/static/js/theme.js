/* Synchronous head script: set theme before styles and body paint. */
(() => {
  'use strict';
  const root = document.documentElement;
  let saved = null;
  try { saved = localStorage.getItem('teamattendance-theme'); } catch (_) {}
  const media = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  let explicit = saved === 'light' || saved === 'dark';
  root.dataset.bsTheme = explicit ? saved : (media && media.matches ? 'dark' : 'light');
  function updateButtons() {
    document.querySelectorAll('[data-theme-toggle]').forEach(button => {
      const dark = root.dataset.bsTheme === 'dark';
      button.setAttribute('aria-pressed', String(dark));
      const icon = button.querySelector('[data-theme-icon]');
      if (icon) icon.className = dark ? 'bi bi-sun' : 'bi bi-moon-stars';
    });
  }
  document.addEventListener('DOMContentLoaded', () => {
    updateButtons();
    document.querySelectorAll('[data-theme-toggle]').forEach(button => button.addEventListener('click', () => {
      root.dataset.bsTheme = root.dataset.bsTheme === 'dark' ? 'light' : 'dark';
      explicit = true;
      try { localStorage.setItem('teamattendance-theme', root.dataset.bsTheme); } catch (_) {}
      updateButtons();
    }));
  });
  if (media && media.addEventListener) media.addEventListener('change', event => {
    if (!explicit) { root.dataset.bsTheme = event.matches ? 'dark' : 'light'; updateButtons(); }
  });
})();
