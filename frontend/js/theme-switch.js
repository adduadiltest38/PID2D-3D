// Light / dark theme. A classic (non-module) script in <head>, so the saved choice applies before
// the first paint. The choice is kept per browser; storage may be blocked, then the page stays dark.
(function () {
  var KEY = "pid3d-theme";
  var root = document.documentElement;

  function saved() {
    try {
      return localStorage.getItem(KEY);
    } catch (e) {
      return null;
    }
  }

  function apply(theme) {
    if (theme === "light") root.setAttribute("data-theme", "light");
    else root.removeAttribute("data-theme");
  }

  apply(saved());

  document.addEventListener("DOMContentLoaded", function () {
    var button = document.getElementById("theme-toggle");
    if (!button) return;
    var sync = function () {
      button.setAttribute("aria-pressed", String(root.getAttribute("data-theme") === "light"));
    };
    sync();
    button.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "light" ? "dark" : "light";
      apply(next);
      document.dispatchEvent(new CustomEvent("themechange")); // canvases re-read their colours
      try {
        localStorage.setItem(KEY, next);
      } catch (e) {
        // not remembered; the switch still works for this page
      }
      sync();
    });
  });
})();
