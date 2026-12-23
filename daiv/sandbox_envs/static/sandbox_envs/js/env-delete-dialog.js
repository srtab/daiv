/**
 * Alpine component: the dialog that asks before an environment is deleted.
 *
 * Event contract (all on window):
 *   confirm-env-delete {detail: {url: string}} → loads the question from `url`, then opens
 *   env-deleted                                → closes; focus moves to the page's `[data-env-create]` button,
 *                                                since the deleted row's own is gone
 */
document.addEventListener("alpine:init", () => {
    Alpine.data("envDeleteDialog", () => ({
        ask(url) {
            const content = this.$refs.content;
            htmx.ajax("GET", url, {source: content, target: content, swap: "innerHTML"}).catch(() => {});
        },

        onResponse({detail}) {
            const dialog = this.$refs.dialog;
            if (!detail.successful) {
                dialog.close();
                showToast(gettext("Something went wrong. Check the connection and try again."), "error");
            } else if (detail.requestConfig.verb === "get" && !dialog.open) {
                dialog.showModal();
            }
        },

        onDeleted() {
            this.$refs.dialog.close();
            this.$nextTick(() => document.querySelector("[data-env-create]")?.focus({preventScroll: true}));
        },
    }));
});
