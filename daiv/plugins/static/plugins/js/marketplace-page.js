/**
 * A marketplace's page: its search, whose swap core is core/js/results-swap.js, the refresh it follows, and the fetch
 * an entry's **Review** starts.
 */
(() => {
  const { followRefresh, followedFetch } = window.workerJob;

  const { swapResults } = window.createResultsSwap("marketplace-results", {
    errorMessage: gettext("Couldn’t update the plugin list. Check your connection and try again."),
    onUrlChanged: () => window.dispatchEvent(new CustomEvent("marketplace:url-changed")),
  });

  document.addEventListener("htmx:afterSwap", ({ target }) => {
    if (target.id !== "marketplace-results") return;
    const matches = target.querySelector("[data-matches]").textContent;
    document.getElementById("marketplace-matches").textContent = matches.trim();
    window.dispatchEvent(new CustomEvent("marketplace:swapped"));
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
        // A search typed just before a Review would take its row away.
        if (this.fetching) {
          this._readUrl();
          return;
        }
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

    const lostConnection = () => gettext("Couldn’t reach DAIV. Check your connection and select Review again.");

    // `refreshUrl` says how the refresh an admin asked for is going, on a page opened while it is. `refused` is the
    // install this page opened to refuse: its text, and its entry unless that has no row here.
    Alpine.data("marketplacePage", (refreshUrl = "", refused = null) => ({
      ...followedFetch(lostConnection()),
      checking: Boolean(refreshUrl),
      // The entry DAIV fetches, and the one it refused with `refusal`.
      fetchingEntry: "",
      refusedEntry: refused?.entry ?? "",
      refusal: refused?.text ?? "",
      _isGone: false,
      // Kept from `init`: called from a row, which has data of its own, `this.$root` is that row.
      _page: null,
      _onSwapped: null,
      _onSubmit: null,

      init() {
        this._page = this.$root;
        this._watchReturn();
        this._onSwapped = () => {
          if (this.fetching) this._abandon();
          this._dropRefusal();
        };
        window.addEventListener("marketplace:swapped", this._onSwapped);
        if (this.hasNotice) this.$nextTick(() => this._show(this.$refs.notice));
        else if (this.refusedEntry) this._showRefusal();
        this._onSubmit = ({ submitter }) => {
          if (submitter?.formMethod !== "dialog") this._isGone = true;
        };
        window.addEventListener("submit", this._onSubmit);
        if (refreshUrl) this._followRefresh();
      },

      destroy() {
        this._isGone = true;
        window.removeEventListener("submit", this._onSubmit);
        window.removeEventListener("marketplace:swapped", this._onSwapped);
        this._endFetch();
      },

      get hasNotice() {
        return Boolean(this.refusal) && !this.refusedEntry;
      },

      get progress() {
        return interpolate(gettext("Fetching… %(seconds)s s"), this, true);
      },

      async review(entry) {
        if (this.fetching) return;
        const { name, reviewUrl } = this._page.dataset;
        const csrfmiddlewaretoken = this._page.querySelector("[name=csrfmiddlewaretoken]").value;
        this._dropRefusal();
        this.fetchingEntry = entry;
        this.announcement = interpolate(gettext("Fetching %(source)s"), { source: entry }, true);
        this.$nextTick(() => this._inRow(entry, "[data-cancel]").focus());
        const body = new URLSearchParams({ csrfmiddlewaretoken, entry, name });
        await this._fetch(reviewUrl + window.location.search, body, () => {});
      },

      _refuse({ refusal = "" }) {
        this._unlock();
        this.refusal = refusal;
        this.refusedEntry = this.fetchingEntry;
        this._showRefusal();
      },

      _dropRefusal() {
        this.refusal = this.refusedEntry = "";
      },

      _showRefusal() {
        this.$nextTick(() => this._show(this._inRow(this.refusedEntry, "[data-refusal]")));
      },

      _show(element) {
        element.focus({ preventScroll: true });
        element.scrollIntoView({ block: "center" });
      },

      _focusStart() {
        const entry = this.fetchingEntry;
        this.$nextTick(() => this._inRow(entry, "[data-review]").focus());
      },

      _inRow(entry, selector) {
        const rows = [...this._page.querySelectorAll("[data-entry]")];
        return rows.find((row) => row.dataset.entry === entry)?.querySelector(selector);
      },

      // The search may have changed since the page rendered the form.
      keepSearch(form) {
        form.action = form.action.split("?")[0] + window.location.search;
      },

      async _followRefresh() {
        const outcome = await followRefresh(refreshUrl, () => this._isGone);
        if (outcome && !this._isGone && !this.fetching) {
          window.location.replace(outcome.url + window.location.search);
          return;
        }
        this.checking = false;
        // Loading the page again would drop the review an admin waits for.
        if (outcome && this.fetching) window.showToast(outcome.message, outcome.level);
      },
    }));
  });
})();
