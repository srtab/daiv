/**
 * A submit the server is still answering. The first submit of a POST form marks the form `aria-busy`
 * and its button `aria-disabled`, a repeat submit is dropped, and after `--loading-delay` the button
 * shows a spinner (`[data-busy]` in input.css), so a fast response never flashes one.
 *
 * An HTMX request from a form or button carries the same marks until it ends. A page restored from
 * the back-forward cache is cleared. A form that handles its own submit (`preventDefault`), opens
 * elsewhere (`target`), or carries `data-no-busy` is left alone.
 */
(function () {
  const held = new Set();
  const requests = new Map();

  function hold(el, control) {
    const entry = { el, control };
    el.setAttribute("aria-busy", "true");
    if (control) {
      control.setAttribute("aria-disabled", "true");
      entry.timer = setTimeout(() => control.setAttribute("data-busy", ""), window.cssTime("--loading-delay"));
    }
    held.add(entry);
    return entry;
  }

  function release(entry) {
    clearTimeout(entry.timer);
    entry.el.removeAttribute("aria-busy");
    entry.control?.removeAttribute("aria-disabled");
    entry.control?.removeAttribute("data-busy");
    held.delete(entry);
  }

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.method !== "post" || form.hasAttribute("data-no-busy")) return;
    if (form.target && form.target !== "_self") return;
    if (form.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    hold(form, event.submitter);
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    const elt = event.detail.elt;
    if (!elt.matches("form, button") || requests.has(elt)) return;
    requests.set(elt, hold(elt, elt.matches("button") ? elt : event.detail.requestConfig?.triggeringEvent?.submitter));
  });

  document.addEventListener("htmx:afterRequest", (event) => {
    const entry = requests.get(event.detail.elt);
    if (!entry) return;
    requests.delete(event.detail.elt);
    release(entry);
  });

  window.addEventListener("pageshow", (event) => {
    if (event.persisted) [...held].forEach(release);
  });
})();
