/**
 * A submit the server is still answering. The first submit of a POST form marks the form `aria-busy`
 * and its button `aria-disabled`, a repeat submit is dropped, and after `--loading-delay` the button
 * shows a spinner (`[data-busy]` in input.css), so a fast response never flashes one.
 *
 * A native submit that never leaves the page (stopped, a 204, a download) fires no event, so its hold
 * lapses after HOLD_MS; a page restored from the back-forward cache is cleared at once. A form that
 * handles its own submit (`preventDefault`), opens elsewhere (`target`), or carries `data-no-busy` is
 * left alone, and so is a button whose `formmethod` posts nothing, such as a dialog's Cancel.
 *
 * An HTMX request from a form or button carries the same marks until its XHR ends, even when its swap
 * replaced the element, and a repeat of a non-GET request is dropped meanwhile.
 */
(function () {
  const HOLD_MS = 10000;
  const held = new Set();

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
    if (!held.delete(entry)) return;
    clearTimeout(entry.timer);
    clearTimeout(entry.lapse);
    entry.el.removeAttribute("aria-busy");
    entry.control?.removeAttribute("aria-disabled");
    entry.control?.removeAttribute("data-busy");
  }

  const busy = (el) => el.getAttribute("aria-busy") === "true";

  document.addEventListener("submit", (event) => {
    const form = event.target;
    const method = event.submitter?.formMethod || form.method;
    if (event.defaultPrevented || method !== "post" || form.hasAttribute("data-no-busy")) return;
    if (form.target && form.target !== "_self") return;
    if (busy(form)) {
      event.preventDefault();
      return;
    }
    const entry = hold(form, event.submitter);
    entry.lapse = setTimeout(() => release(entry), HOLD_MS);
  });

  document.addEventListener("htmx:confirm", (event) => {
    const { elt, verb } = event.detail;
    if (verb !== "get" && elt.matches("form, button") && busy(elt)) event.preventDefault();
  });

  document.addEventListener("htmx:beforeRequest", (event) => {
    const { elt, xhr, requestConfig } = event.detail;
    if (event.defaultPrevented || !elt.matches("form, button") || busy(elt)) return;
    const entry = hold(elt, elt.matches("button") ? elt : requestConfig?.triggeringEvent?.submitter);
    xhr.addEventListener("loadend", () => release(entry), { once: true });
  });

  window.addEventListener("pageshow", (event) => {
    if (event.persisted) [...held].forEach(release);
  });
})();
