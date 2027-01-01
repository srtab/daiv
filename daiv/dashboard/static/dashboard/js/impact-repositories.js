/**
 * The table per repository on Impact: its headings and its Order menu fetch it sorted, and "show all" opens every row in
 * place. The address changes once the sorted table shows.
 */

const { swapResults } = window.createResultsSwap("impact-repository-table", {
    errorMessage: gettext("Couldn’t sort the repositories. Check your connection and try again."),
});

document.addEventListener("alpine:init", () => {
    Alpine.data("impactRepositories", () => ({
        showsAll: false,

        press(heading) {
            if (!heading.closest("[aria-sort]")) this._sort(heading.value);
        },

        // The menu names the order shown until the sorted table brings its own menu.
        pick(menu) {
            const picked = menu.value;
            menu.value = menu.dataset.shown;
            this._sort(picked);
        },

        _sort(order) {
            const params = new URLSearchParams(window.location.search);
            params.set("sort", order);
            swapResults(`${window.location.pathname}?${params}`);
        },
    }));
});
