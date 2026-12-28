/** Skills list filter bar; swap core lives in core/js/results-swap.js. */

const { swapResults } = window.createResultsSwap("skill-results", {
    errorMessage: gettext("Couldn’t update the skills list. Check your connection and try again."),
    onUrlChanged: () => window.dispatchEvent(new CustomEvent("skills:url-changed")),
});

document.addEventListener("htmx:afterSwap", ({ target }) => {
    if (target.id !== "skill-results") return;
    document.getElementById("skill-matches").textContent = target.querySelector("[data-matches]").textContent;
});

document.addEventListener("alpine:init", () => {
    const FIELDS = ["q", "status", "owner"];

    Alpine.data("skillFilters", () => ({
        open: null,
        q: "",
        status: "",
        owner: "",

        init() {
            this._readUrl();
            window.addEventListener("skills:url-changed", () => this._readUrl());
        },

        _readUrl() {
            const params = new URLSearchParams(window.location.search);
            for (const field of FIELDS) this[field] = params.get(field) || "";
            // The server ignores a choice it doesn't offer.
            for (const field of ["status", "owner"]) if (!this._item(field)) this[field] = "";
        },

        _apply() {
            const params = new URLSearchParams();
            for (const field of FIELDS) if (this[field]) params.set(field, this[field]);
            const query = params.toString();
            swapResults(window.location.pathname + (query ? "?" + query : ""));
            this.open = null;
        },

        ...window.filterDropdown,

        clearAll() {
            for (const field of FIELDS) this[field] = "";
            this._apply();
            this.$refs.search.focus();
        },
    }));
});
