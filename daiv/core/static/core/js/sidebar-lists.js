/**
 * The sidebar's session and schedule lists: which schedules are expanded, how far "Show more"
 * reached, and swapping in fresh rows when runs start or finish or a merge request's state
 * changes.
 *
 * The rows are server-rendered (`dashboard/_sidebar_lists.html`) into every
 * `[data-testid="sidebar-lists"]` — the persistent sidebar and the mobile sheet. On
 * `daiv:runs-changed` or `daiv:sidebar-changed` (nav-events.js) the store fetches that same
 * partial from the container's `data-url` and replaces each container's rows. Expand state
 * lives here rather than in the rows, so a swap cannot close a schedule; the focused row and
 * the scroll position are carried across it by `data-row-key`.
 *
 *     <button @click="$store.sidebarLists.toggle(7, false)" :aria-expanded="...isOpen(7, false)...">
 *     <ul x-show="$store.sidebarLists.isOpen(7, false)" x-cloak>
 *
 * A refresh that fails — an error status, a redirect to the sign-in page, a body that is not
 * the lists — keeps the rows already shown. Expand choices persist per browser, the scroll
 * position per tab, and "Show more" depth not at all. The server sets each "Show more" depth
 * and its cap; at the cap the row is a plain link to the sessions page.
 *
 * A refresh tints each row that is new or whose `data-row-state` changed (`nav-row--changed`), and,
 * where View Transitions exist and motion isn't reduced, glides the rows to their new places. Only
 * rows inside the scroller's box are named: a named row is drawn above the page while it moves.
 * `data-gliding` on `<html>` drops the root from the transition, so the rest of the page stays live
 * under the rows, and the next fetch waits for the glide to finish rather than cutting it short.
 */
document.addEventListener("alpine:init", () => {
  const CHOICES_KEY = "daiv.sidebar.schedules";
  const SCROLL_KEY = "daiv.sidebar.scroll";
  const CONTAINERS = '[data-testid="sidebar-lists"]';
  const LISTS_MARKER = 'data-testid="nav-sessions-group"';
  const DEBOUNCE_MS = 400;
  const GLIDING = ".nav-row[data-row-key], .nav-group-heading";

  function rowStates() {
    const states = new Map();
    for (const row of document.querySelector(CONTAINERS)?.querySelectorAll("[data-row-key]") ?? []) {
      states.set(row.dataset.rowKey, row.dataset.rowState);
    }
    return states;
  }

  function tintChanged(before) {
    for (const container of document.querySelectorAll(CONTAINERS)) {
      for (const row of container.querySelectorAll("[data-row-key]")) {
        const state = row.dataset.rowState;
        if (state !== undefined && before.get(row.dataset.rowKey) !== state) row.classList.add("nav-row--changed");
      }
    }
  }

  function glideName(el) {
    const key = el.dataset.rowKey ?? `heading-${el.closest("section")?.dataset.testid}`;
    return `row-${key.replace(/[^\w-]/g, "_")}`;
  }

  // The elements on screen in a shown copy of the lists, each named for the transition.
  function nameGliding() {
    const named = [];
    for (const container of document.querySelectorAll(CONTAINERS)) {
      if (!container.checkVisibility()) continue;
      const box = container.closest("[data-sidebar-scroll]")?.getBoundingClientRect();
      for (const el of container.querySelectorAll(GLIDING)) {
        const rect = el.getBoundingClientRect();
        if (box && (rect.bottom <= box.top || rect.top >= box.bottom)) continue;
        el.style.viewTransitionName = glideName(el);
        named.push(el);
      }
    }
    return named;
  }

  function readChoices() {
    try {
      const choices = JSON.parse(localStorage.getItem(CHOICES_KEY));
      return choices && typeof choices === "object" ? choices : {};
    } catch {
      return {};
    }
  }

  Alpine.store("sidebarLists", {
    limit: null,
    choices: readChoices(),
    _timer: null,
    _inFlight: false,
    _again: false,

    init() {
      window.addEventListener("daiv:runs-changed", () => this.refresh());
      window.addEventListener("daiv:sidebar-changed", () => this.refresh());
    },

    isOpen(scheduleId, startsOpen) {
      const choice = this.choices[scheduleId];
      return typeof choice === "boolean" ? choice : startsOpen;
    },

    toggle(scheduleId, startsOpen) {
      this.choices = { ...this.choices, [scheduleId]: !this.isOpen(scheduleId, startsOpen) };
      try {
        localStorage.setItem(CHOICES_KEY, JSON.stringify(this.choices));
      } catch {
        // Blocked storage only means the next page load starts from the server's default.
      }
    },

    more(limit) {
      this.limit = limit;
      this._fetch();
    },

    refresh() {
      clearTimeout(this._timer);
      this._timer = setTimeout(() => this._fetch({ live: true }), DEBOUNCE_MS);
    },

    restoreScroll(scroller) {
      try {
        const top = Number(sessionStorage.getItem(SCROLL_KEY));
        if (top > 0) scroller.scrollTop = top;
      } catch {
        // Blocked storage: the lists open at the top.
      }
    },

    saveScroll(scroller) {
      try {
        sessionStorage.setItem(SCROLL_KEY, String(scroller.scrollTop));
      } catch {
        // Blocked storage: the next page opens the lists at the top.
      }
    },

    async _fetch({ live = false } = {}) {
      if (this._inFlight) {
        this._again = this._again || { live };
        if (live) this._again.live = true;
        return;
      }
      const container = document.querySelector(CONTAINERS);
      if (!container) return;
      this._inFlight = true;
      try {
        const { url, viewing = "", section = "" } = container.dataset;
        const query = new URLSearchParams({ viewing, section });
        if (this.limit) query.set("limit", String(this.limit));
        const response = await fetch(`${url}?${query}`, { credentials: "same-origin" });
        if (!response.ok || response.redirected) return;
        const html = await response.text();
        if (html.includes(LISTS_MARKER)) await this._swap(html, live);
      } catch {
        // Offline or aborted: the rows already shown stay until the next refresh.
      } finally {
        this._inFlight = false;
        if (this._again) {
          const again = this._again;
          this._again = false;
          this._fetch(again);
        }
      }
    },

    _swap(html, live = false) {
      const focused = document.activeElement?.closest?.("[data-row-key]");
      const focusedIn = focused?.closest(CONTAINERS);
      const before = live ? rowStates() : null;
      const tops = new Map();
      const replace = () => {
        for (const container of document.querySelectorAll(CONTAINERS)) {
          const scroller = container.closest("[data-sidebar-scroll]");
          if (scroller) tops.set(scroller, scroller.scrollTop);
          container.innerHTML = html;
          if (container === focusedIn) {
            const key = focused.dataset.rowKey;
            [...container.querySelectorAll("[data-row-key]")].find((row) => row.dataset.rowKey === key)?.focus();
          }
        }
        if (before) tintChanged(before);
      };
      const restore = () => tops.forEach((top, scroller) => (scroller.scrollTop = top));

      if (!document.startViewTransition || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        replace();
        // After Alpine has shown the expanded schedules in the new rows, or the height is short.
        requestAnimationFrame(restore);
        return;
      }
      const root = document.documentElement;
      nameGliding();
      let named = [];
      root.dataset.gliding = "";
      const transition = document.startViewTransition(async () => {
        replace();
        // Alpine shows the expanded schedules from microtasks; rendering is held, so no frame comes first.
        await new Promise((resolve) => setTimeout(resolve));
        restore();
        named = nameGliding();
      });
      const settle = () => {
        delete root.dataset.gliding;
        named.forEach((el) => (el.style.viewTransitionName = ""));
      };
      transition.ready.catch(() => {});
      return transition.finished.then(settle, settle);
    },
  });
});
