/**
 * The toast stack, `#messages` in base.html: the server's Django messages, and
 * `showToast(message, level)` for scripts, which clones `#toast-template` (`core/_toast.html`).
 *
 * An error stays until its close button is used. Any other level leaves after TTL_MS on its own
 * clock, held while the pointer is over it or focus is inside it. `--toast-ttl` drives the timer
 * bar, which CSS pauses on the same hover and focus.
 *
 * Screen readers skip text a live region holds at load, and often a region inserted with its text,
 * so each toast is read out by appending its message to base.html's regions, which are empty at load:
 * `#toast-alerts` (assertive) for an error, `#toast-status` (polite) otherwise. The server's toasts
 * are appended once the page has loaded.
 */
(function () {
  const TTL_MS = 5000;
  const STAYS = new Set(["error"]);

  function announce(toast) {
    const line = document.createElement("p");
    line.textContent = toast.querySelector(".toast__message").textContent;
    document.getElementById(STAYS.has(toast.dataset.level) ? "toast-alerts" : "toast-status").append(line);
    toast._toastLine = line;
  }

  function dismiss(toast) {
    if (toast.classList.contains("toast--leaving")) return;
    clearTimeout(toast._toastTimer);
    toast._toastLine?.remove();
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
    toast.querySelector(".toast__message").textContent = message;
    document.getElementById("messages").append(toast);
    arm(toast);
    announce(toast);
  };

  const server = [...document.querySelectorAll("#messages > [data-toast]")];
  server.forEach(arm);
  window.addEventListener("load", () => {
    server.splice(0).filter((toast) => !toast.classList.contains("toast--leaving")).forEach(announce);
  });
})();
