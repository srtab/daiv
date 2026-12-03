/**
 * The toast stack, `#messages` in base.html: the server's Django messages, and
 * `showToast(message, level)` for scripts, which clones `#toast-template` (`core/_toast.html`).
 *
 * An error stays until its close button is used. Any other level leaves after TTL_MS on its own
 * clock, held while the pointer is over it or focus is inside it. `--toast-ttl` drives the timer
 * bar, which CSS pauses on the same hover and focus.
 */
(function () {
  const TTL_MS = 5000;
  const STAYS = new Set(["error"]);

  function dismiss(toast) {
    if (toast.classList.contains("toast--leaving")) return;
    clearTimeout(toast._toastTimer);
    toast.classList.add("toast--leaving");
    setTimeout(() => toast.remove(), window.cssTime("--motion-fast"));
  }

  function arm(toast) {
    toast.querySelector("[data-toast-close]")?.addEventListener("click", () => dismiss(toast));
    if (STAYS.has(toast.dataset.level)) {
      toast.querySelector(".toast__timer")?.remove();
      return;
    }
    toast.style.setProperty("--toast-ttl", `${TTL_MS}ms`);
    const holds = new Set();
    let remaining = TTL_MS;
    let startedAt = 0;
    const run = () => {
      startedAt = Date.now();
      toast._toastTimer = setTimeout(() => dismiss(toast), remaining);
    };
    const hold = (reason) => {
      if (!holds.size) {
        clearTimeout(toast._toastTimer);
        remaining -= Date.now() - startedAt;
      }
      holds.add(reason);
    };
    const release = (reason) => {
      if (holds.delete(reason) && !holds.size) run();
    };
    toast.addEventListener("mouseenter", () => hold("pointer"));
    toast.addEventListener("mouseleave", () => release("pointer"));
    toast.addEventListener("focusin", () => hold("focus"));
    toast.addEventListener("focusout", (event) => {
      if (!toast.contains(event.relatedTarget)) release("focus");
    });
    run();
  }

  window.showToast = function (message, level = "") {
    const toast = document.getElementById("toast-template").content.firstElementChild.cloneNode(true);
    toast.dataset.level = level;
    if (level) toast.classList.add(`toast--${level}`);
    toast.setAttribute("role", STAYS.has(level) ? "alert" : "status");
    toast.querySelector(".toast__message").textContent = message;
    document.getElementById("messages").append(toast);
    arm(toast);
  };

  document.querySelectorAll("#messages > [data-toast]").forEach(arm);
})();
