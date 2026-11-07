/* One foreground geolocation request per action; no continuous tracking. */
(function (root) {
  "use strict";
  function createGPSController(options) {
    const t = message => (options.messages && options.messages[message]) || "";
    let busy = false;
    let lastAction = null;
    async function start(action) {
      if (busy || !["check_in", "check_out"].includes(action)) return false;
      lastAction = action;
      if (options.secureContext === false) {
        options.show(t("insecure"), true);
        return false;
      }
      if (!options.geolocation) {
        options.show(t("unsupported"), true);
        return false;
      }
      busy = true;
      options.setBusy(true);
      options.show(t("getting"), false);
      try {
        const position = await new Promise((resolve, reject) => options.geolocation.getCurrentPosition(
          resolve, reject, { enableHighAccuracy: true, maximumAge: 0, timeout: 15000 }
        ));
        const coords = position.coords;
        if (![coords.latitude, coords.longitude, coords.accuracy, position.timestamp].every(Number.isFinite)
            || coords.accuracy < 0) throw { code: 2 };
        await options.post({
          action, latitude: String(coords.latitude), longitude: String(coords.longitude),
          reported_accuracy_m: String(coords.accuracy),
          location_captured_at: new Date(position.timestamp).toISOString(), gps_success: "1"
        });
        options.show(t("success"), false);
        return true;
      } catch (error) {
        const messages = {
          1: t("denied"),
          2: t("unavailable"),
          3: t("timeout")
        };
        options.show((error && error.safeMessage) || messages[error && error.code] || t("failed"), true);
        return false;
      } finally {
        busy = false;
        options.setBusy(false);
      }
    }
    return { start, retry: () => lastAction ? start(lastAction) : Promise.resolve(false) };
  }
  if (typeof module !== "undefined" && module.exports) module.exports = { createGPSController };
  if (root && root.document) root.document.addEventListener("DOMContentLoaded", function () {
    const panel = root.document.getElementById("attendance-gps");
    if (!panel || panel.dataset.phone !== "1") return;
    const buttons = Array.from(panel.querySelectorAll("[data-attendance-action]"));
    const message = root.document.getElementById("gps-message");
    const retry = root.document.getElementById("gps-retry");
    const messages = {};
    for (const key of ["unsupported", "getting", "success", "denied", "unavailable", "timeout", "failed", "recordFailed", "insecure"]) {
      messages[key] = panel.dataset["message" + key[0].toUpperCase() + key.slice(1)];
    }
    const controller = createGPSController({
      messages,
      secureContext: root.isSecureContext === true,
      geolocation: root.isSecureContext ? root.navigator.geolocation : null,
      setBusy: value => { buttons.forEach(button => { button.disabled = value; }); retry.disabled = value; },
      show: (text, failed) => { message.textContent = text; retry.hidden = !failed; },
      post: async payload => {
        const body = new URLSearchParams({ ...payload, nonce: panel.dataset.nonce,
          csrf_token: panel.querySelector('[name="csrf_token"]').value });
        const response = await root.fetch(panel.dataset.endpoint, {
          method: "POST", body, credentials: "same-origin"
        });
        const result = await response.json();
        if (!response.ok) throw { safeMessage: result.error || messages.recordFailed };
        root.location.assign(result.redirect);
      }
    });
    buttons.forEach(button => button.addEventListener("click", () => controller.start(button.dataset.attendanceAction)));
    retry.addEventListener("click", controller.retry);
  });
})(typeof window !== "undefined" ? window : null);
