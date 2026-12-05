// Runs synchronously in <head> to apply the theme before first paint (no flash).
(function () {
  try {
    var stored = localStorage.getItem("codeon-theme");
    var dark = stored ? stored === "dark" : window.matchMedia("(prefers-color-scheme: dark)").matches;
    document.documentElement.classList.toggle("dark", dark);
  } catch (e) {
    /* storage unavailable: fall back to light */
  }
})();
