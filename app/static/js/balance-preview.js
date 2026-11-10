/* Display-only preview; authorization, validation and final balance stay on the server. */
(() => {
  'use strict';
  const form = document.querySelector('[data-balance-adjustment]');
  if (!form) return;
  const field = form.querySelector('[name="days"]');
  const output = form.querySelector('[data-balance-preview]');
  const initial = output.textContent;
  let messages;
  try { messages = JSON.parse(form.dataset.previewMessages); } catch (_) { return; }
  const rules = new Intl.PluralRules(form.dataset.previewLocale, {maximumFractionDigits: 4});
  function scaled(value) {
    if (!/^-?\d+(?:\.\d{1,4})?$/.test(value)) return null;
    const negative = value.startsWith('-');
    const [whole, fraction = ''] = value.replace(/^-/, '').split('.');
    const number = BigInt(whole) * 10000n + BigInt(fraction.padEnd(4, '0'));
    return negative ? -number : number;
  }
  function formatted(value) {
    const negative = value < 0n;
    const absolute = negative ? -value : value;
    const fraction = String(absolute % 10000n).padStart(4, '0').replace(/0+$/, '');
    return (negative ? '-' : '') + String(absolute / 10000n) + (fraction ? '.' + fraction : '');
  }
  function update() {
    const before = scaled(form.dataset.currentBalance);
    const days = scaled(field.value);
    const direction = form.querySelector('[name="direction"]:checked');
    if (before === null || days === null || days <= 0n || !direction) {
      output.textContent = initial;
      return;
    }
    const result = formatted(before + (direction.value === 'deduct' ? -days : days));
    const category = rules.select(Math.abs(Number(result)));
    output.textContent = (messages[category] || messages.other).replace('%(days)s', result);
  }
  form.addEventListener('input', update);
  form.addEventListener('change', update);
  update();
})();
