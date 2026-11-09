"use strict";
(() => {
  const form = document.querySelector("[data-leave-decision]");
  if (!form) return;
  const checkbox = form.querySelector("[name=allow_negative]");
  const reason = form.querySelector("[data-negative-reason]");
  if (!checkbox || !reason) return;
  const update = () => {
    reason.hidden = !checkbox.checked;
    const input = reason.querySelector("input");
    if (input) input.setAttribute("aria-required", String(checkbox.checked));
  };
  checkbox.addEventListener("change", update);
  update();
})();
