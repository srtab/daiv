/**
 * The file viewer (`core/_file_viewer.html`): opens a file of the tree, or one its Markdown links to, in place.
 *
 * The page's own address with `?file=<path>` answers a request with `HX-Request` with the open file alone. Files already
 * opened are kept, so they stay readable while DAIV can't be reached; one that couldn't be opened is asked for again.
 * Tree buttons and Markdown links name their file in `data-file`; a link to a heading opens the part it is in.
 */
document.addEventListener("alpine:init", () => {
  const isPlain = (event) => event.button === 0 && !(event.metaKey || event.ctrlKey || event.shiftKey || event.altKey);

  Alpine.data("fileViewer", () => ({
    listed: false,
    _opened: new Map(),
    _path: "",

    init() {
      const pane = this._pane();
      this._path = pane.dataset.path;
      this._keep(this._path, pane);
      this._reveal(window.location.hash);
    },

    _keep(path, pane) {
      if (!pane.querySelector("[role=status]")) this._opened.set(path, pane);
    },

    _pane() {
      return this.$root.querySelector("#open-file");
    },

    onClick(event) {
      const target = event.target.closest("[data-file], [data-open-all], #open-file a[href^='#']");
      if (!target) return;
      if ("openAll" in target.dataset) {
        this._toggleParts();
      } else if (isPlain(event)) {
        event.preventDefault();
        this._follow(target);
      }
    },

    async _follow(target) {
      const isLink = target.tagName === "A";
      const url = new URL(isLink ? target.href : target.dataset.url, window.location.href);
      if (url.href !== window.location.href) window.history.pushState(null, "", url);
      if ("file" in target.dataset) await this._show(target.dataset.file, url);
      if (isLink) {
        if ("file" in target.dataset && !url.hash) this._pane().focus({ preventScroll: true });
        this._reveal(url.hash);
      }
    },

    async onPopState() {
      const url = new URL(window.location.href);
      await this._show(url.searchParams.get("file") || this.$root.dataset.main, url);
      this._reveal(url.hash);
    },

    async _show(path, url) {
      if (this.listed) {
        this.listed = false;
        this.$refs.picker.focus({ preventScroll: true });
      }
      if (path === this._path && this._opened.has(path)) return;
      this._path = path;
      for (const button of this.$root.querySelectorAll("button[data-file]")) {
        if (button.dataset.file !== path) {
          button.removeAttribute("aria-current");
          continue;
        }
        button.setAttribute("aria-current", "true");
        const folder = button.closest("details");
        if (folder) folder.open = true;
      }
      if (this.$refs.current) this.$refs.current.textContent = path;
      this._pane().setAttribute("aria-busy", "true");
      const pane = this._opened.get(path) ?? (await this._fetch(url));
      if (pane) this._keep(path, pane);
      if (this._path !== path) return;
      const shown = this._pane();
      const isScrolledPast = shown.getBoundingClientRect().top < 0;
      const next = pane ?? this._failed(path);
      shown.removeAttribute("aria-busy");
      shown.replaceWith(next);
      if (isScrolledPast) next.scrollIntoView();
    },

    async _fetch(url) {
      const answer = await window.fetchHtml(url.pathname + url.search, { headers: { "HX-Request": "true" } });
      return answer?.getElementById("open-file");
    },

    _failed(path) {
      const pane = this.$refs.failed.content.firstElementChild.cloneNode(true);
      pane.querySelector("h3").textContent = path;
      return pane;
    },

    _reveal(hash) {
      const target = [...this._pane().querySelectorAll("[id]")].find(({ id }) => `#${encodeURIComponent(id)}` === hash || `#${id}` === hash);
      if (!target) return;
      const part = target.closest("details");
      if (part) part.open = true;
      target.scrollIntoView();
    },

    _parts() {
      return [...this._pane().querySelectorAll("details")];
    },

    _toggleParts() {
      const parts = this._parts();
      const areOpen = parts.every((part) => part.open);
      for (const part of parts) part.open = !areOpen;
      this.syncOpenAll();
    },

    syncOpenAll() {
      const button = this._pane().querySelector("[data-open-all]");
      if (!button) return;
      button.textContent = this._parts().every((part) => part.open) ? gettext("Close all") : gettext("Open all");
    },
  }));
});
