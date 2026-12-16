/**
 * What the sidebar lists, from Needs you to the schedules: which schedules and job folds are open, how
 * far "Show more" reached, and swapping in fresh rows when runs start or finish, a merge request's state
 * changes or what needs the user does.
 *
 * The rows are server-rendered (`dashboard/_sidebar_lists.html`) into the persistent sidebar's
 * `[data-testid="sidebar-lists"]`, and the store copies them into the mobile sheet's as the page loads. On
 * `daiv:runs-changed` or `daiv:sidebar-changed` (nav-events.js) the store fetches that same
 * partial from the container's `data-url` and replaces each container's rows. Expand state
 * lives here rather than in the rows, so a swap cannot close a schedule or a fold; the focused
 * row, by `data-row-key`, and the scroll position are carried across it.
 *
 *     <button @click="$store.sidebarLists.toggle(7, false)" :aria-expanded="...isOpen(7, false)...">
 *     <ul x-show="$store.sidebarLists.isOpen(7, false)" x-cloak>
 *
 * A session's jobs fold the same way with `jobsOpen` and `toggleJobs`; `holdsViewed` opens a fold until
 * it is toggled on that page.
 *
 * A refresh that fails — an error status, a redirect to the sign-in page, a body that is not
 * the lists — keeps the rows already shown. One that lands keeps the focus and the scroll position,
 * unless the focused row would end up behind the pinned Needs you group. Schedule choices persist per
 * browser, job folds and the scroll position per tab, and "Show more" depth not at all. The server sets
 * each "Show more" depth and its cap; at the cap the row is a plain link to the sessions page.
 *
 * A refresh tints each row that is new or whose `data-row-state` changed (`nav-row--changed`), and,
 * where View Transitions exist and motion isn't reduced, glides the rows to their new places. Only
 * rows inside the scroller's box, and not under the pinned Needs you group, are named: a named row is
 * drawn above the page while it moves.
 * `data-gliding` on `<html>` drops the root from the transition, so the rest of the page stays live
 * under the rows, and the next fetch waits for the glide to finish rather than cutting it short.
 */
document.addEventListener("alpine:init", () => {
  const CHOICES_KEY = "daiv.sidebar.schedules";
  const JOBS_KEY = "daiv.sidebar.jobs";
  const SCROLL_KEY = "daiv.sidebar.scroll";
  const CONTAINERS = '[data-testid="sidebar-lists"]';
  const NEEDS_YOU = '[data-testid="nav-needs-you-group"]';
  const LISTS_MARKER = 'data-testid="nav-sessions-group"';
  const DEBOUNCE_MS = 400;
  const GLIDING = ".nav-row[data-row-key], .nav-schedule__toggle, .nav-group-heading";

  function rowStates() {
    const states = new Map();
    for (const row of document.querySelector(CONTAINERS)?.querySelectorAll("[data-row-key]") ?? []) {
      states.set(row.dataset.rowKey, row.dataset.rowState);
    }
    return states;
  }

  // The class goes when its time is up: left on a row in a closed fold, it would play each time the fold opens.
  function tintChanged(before) {
    const tinted = [];
    for (const container of document.querySelectorAll(CONTAINERS)) {
      for (const row of container.querySelectorAll("[data-row-key]")) {
        const state = row.dataset.rowState;
        if (state === undefined || before.get(row.dataset.rowKey) === state) continue;
        row.classList.add("nav-row--changed");
        tinted.push(row);
      }
    }
    setTimeout(() => tinted.forEach((row) => row.classList.remove("nav-row--changed")), window.cssTime("--motion-tint"));
  }

  function glideName(el) {
    const key = el.dataset.rowKey ?? `heading-${el.closest("section")?.dataset.testid}`;
    return `row-${key.replace(/[^\w-]/g, "_")}`;
  }

  // Where the pinned Needs you group stops covering the rows that scroll under it.
  function pinnedBottom(group) {
    const pinned = group && getComputedStyle(group).position === "sticky";
    return pinned ? group.getBoundingClientRect().bottom : -Infinity;
  }

  function isCovered(el) {
    const group = el.closest(CONTAINERS).querySelector(NEEDS_YOU);
    return !group?.contains(el) && el.getBoundingClientRect().top < pinnedBottom(group);
  }

  // The elements on screen in a shown copy of the lists, each named for the transition.
  function nameGliding() {
    const named = [];
    for (const container of document.querySelectorAll(CONTAINERS)) {
      if (!container.checkVisibility()) continue;
      const box = container.closest("[data-sidebar-scroll]")?.getBoundingClientRect();
      const group = container.querySelector(NEEDS_YOU);
      const covered = pinnedBottom(group);
      for (const el of container.querySelectorAll(GLIDING)) {
        const rect = el.getBoundingClientRect();
        if (box && (rect.bottom <= box.top || rect.top >= box.bottom)) continue;
        if (rect.top < covered && !group.contains(el)) continue;
        el.style.viewTransitionName = glideName(el);
        named.push(el);
      }
    }
    return named;
  }

  // `area` is a name because reading `window.localStorage` itself throws when storage is blocked.
  function readChoices(area, key) {
    try {
      const choices = JSON.parse(window[area].getItem(key));
      return choices && typeof choices === "object" ? choices : {};
    } catch {
      return {};
    }
  }

  function saveChoices(area, key, choices) {
    try {
      window[area].setItem(key, JSON.stringify(choices));
    } catch {
      // Blocked storage only means the next page load starts from the server's default.
    }
  }

  Alpine.store("sidebarLists", {
    limit: null,
    choices: readChoices("localStorage", CHOICES_KEY),
    jobs: readChoices("sessionStorage", JOBS_KEY),
    _toggledHere: {},
    _timer: null,
    _inFlight: false,
    _again: false,

    init() {
      const [rendered, ...copies] = document.querySelectorAll(CONTAINERS);
      copies.forEach((copy) => (copy.innerHTML = rendered.innerHTML));
      window.addEventListener("daiv:runs-changed", () => this.refresh());
      window.addEventListener("daiv:sidebar-changed", () => this.refresh());
    },

    isOpen(scheduleId, startsOpen) {
      const choice = this.choices[scheduleId];
      return typeof choice === "boolean" ? choice : startsOpen;
    },

    toggle(scheduleId, startsOpen) {
      this.choices = { ...this.choices, [scheduleId]: !this.isOpen(scheduleId, startsOpen) };
      saveChoices("localStorage", CHOICES_KEY, this.choices);
    },

    jobsOpen(threadId, holdsViewed) {
      if (holdsViewed && !this._toggledHere[threadId]) return true;
      return this.jobs[threadId] === true;
    },

    toggleJobs(threadId, holdsViewed, button) {
      this.jobs = { ...this.jobs, [threadId]: !this.jobsOpen(threadId, holdsViewed) };
      this._toggledHere = { ...this._toggledHere, [threadId]: true };
      saveChoices("sessionStorage", JOBS_KEY, this.jobs);
      // An open fold unpins the group (input.css), which would scroll this button out of view.
      if (button.closest(NEEDS_YOU)) Alpine.nextTick(() => button.scrollIntoView({ block: "nearest" }));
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
        const { url, viewing = "", section = "", viewingSchedule = "" } = container.dataset;
        const query = new URLSearchParams({ viewing, section, schedule: viewingSchedule });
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
      const wasCovered = focusedIn && isCovered(focused);
      const before = live ? rowStates() : null;
      const tops = new Map();
      const replace = () => {
        for (const container of document.querySelectorAll(CONTAINERS)) {
          const scroller = container.closest("[data-sidebar-scroll]");
          if (scroller) tops.set(scroller, scroller.scrollTop);
          container.innerHTML = html;
        }
        if (before) tintChanged(before);
      };
      const restore = () => {
        const rows = focusedIn ? [...focusedIn.querySelectorAll("[data-row-key]")] : [];
        const fresh = rows.find((row) => row.dataset.rowKey === focused.dataset.rowKey);
        fresh?.focus();
        tops.forEach((top, scroller) => (scroller.scrollTop = top));
        if (fresh && !wasCovered && isCovered(fresh)) fresh.scrollIntoView({ block: "nearest" });
      };

      if (!document.startViewTransition || window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        replace();
        // After Alpine has shown the open lists in the new rows, or the height is short and their rows take no focus.
        requestAnimationFrame(restore);
        return;
      }
      const root = document.documentElement;
      nameGliding();
      let named = [];
      root.dataset.gliding = "";
      const transition = document.startViewTransition(async () => {
        replace();
        // Alpine shows the open lists from microtasks; rendering is held, so no frame comes first.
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
