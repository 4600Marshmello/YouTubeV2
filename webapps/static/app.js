/* Minimal behaviour: stop double submits of the order form. Everything else works without JavaScript. */
(function () {
  "use strict";
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!form || !form.classList || !form.classList.contains("buy")) return;
    if (form.dataset.sent === "1") { event.preventDefault(); return; }
    form.dataset.sent = "1";
    var button = form.querySelector("button[type=submit]");
    if (button) { button.disabled = true; button.textContent = "Sending..."; }
  });
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;               /* back button: let the buttons work again */
    document.querySelectorAll("form.buy").forEach(function (form) {
      form.dataset.sent = "0";
      var button = form.querySelector("button[type=submit]");
      if (button) { button.disabled = false; }
    });
  });
})();
