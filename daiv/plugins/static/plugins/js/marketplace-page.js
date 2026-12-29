/** A marketplace's page: its search, whose swap core is core/js/results-swap.js, and the refresh it follows. */
(() => {
  const { followRefresh } = window.workerJob;

  const { swapResults } = window.createResultsSwap("marketplace-results", {
    errorMessage: gettext("Couldn’t update the plugin list. Check your connection and try again."),
    onUrlChanged: () => window.dispatchEvent(new CustomEvent("marketplace:url-changed")),
  });

  document.addEventListener("htmx:afterSwap", ({ target }) => {
    if (target.id !== "marketplace-results") return;
    const matches = target.querySelector("[data-matches]").textContent;
    document.getElementById("marketplace-matches").textContent = matches.trim();
  });

  document.addEventListener("alpine:init", () => {
    const FIELDS = ["q", "category"];

    Alpine.data("marketplaceFilters", () => ({
      open: null,
      q: "",
      category: "",

      init() {
        this._readUrl();
        window.addEventListener("marketplace:url-changed", () => this._readUrl());
      },

      _readUrl() {
        const params = new URLSearchParams(window.location.search);
        for (const field of FIELDS) this[field] = params.get(field) || "";
        // The server ignores a category the marketplace doesn't have.
        if (!this._item("category")) this.category = "";
      },

      _apply() {
        const params = new URLSearchParams();
        for (const field of FIELDS) if (this[field]) params.set(field, this[field]);
        const query = params.toString();
        swapResults(window.location.pathname + (query ? `?${query}` : ""));
        this.open = null;
      },

      ...window.filterDropdown,

      clearAll() {
        for (const field of FIELDS) this[field] = "";
        this._apply();
        this.$refs.search.focus();
      },
    }));

    // `refreshUrl` says how the refresh an admin asked for is going, on a page opened while it is.
    Alpine.data("marketplacePage", (refreshUrl = "") => ({
      checking: Boolean(refreshUrl),
      _isGone: false,

      init() {
        this._onSubmit = ({ submitter }) => {
          if (submitter?.formMethod !== "dialog") this._isGone = true;
        };
        window.addEventListener("submit", this._onSubmit);
        if (refreshUrl) this._followRefresh();
      },

      destroy() {
        this._isGone = true;
        window.removeEventListener("submit", this._onSubmit);
      },

      // The search may have changed since the page rendered the form.
      keepSearch(form) {
        form.action = form.action.split("?")[0] + window.location.search;
      },

      async _followRefresh() {
        const outcome = await followRefresh(refreshUrl, () => this._isGone);
        if (outcome && !this._isGone) window.location.replace(outcome.url + window.location.search);
        else this.checking = false;
      },
    }));
  });
})();
