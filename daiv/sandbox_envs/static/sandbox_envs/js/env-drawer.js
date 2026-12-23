/**
 * Alpine component: side drawer for creating or editing a sandbox environment.
 *
 * Event contract (all on window):
 *   open-env-drawer  {detail: {mode: 'create'|'edit', url: string}} → opens; lazy-loads the form via HTMX
 *   env-created / env-updated / env-deleted                         → closes without asking; the host page refreshes
 *
 * Every way the user closes it goes through requestClose(). Unsaved changes are the difference between the form now
 * and the form as it loaded, so a form the server sent back with errors still counts as changed.
 */
document.addEventListener("alpine:init", () => {
    const TYPED = "input:not([type='checkbox'], [type='radio'], [type='hidden'])";

    /** What the form holds, with the text typed in fields that are only submitted once added or named. */
    function formSnapshot(form) {
        const entries = [...new FormData(form)].filter(([name]) => name !== "csrfmiddlewaretoken");
        const unnamed = [...form.elements].filter((el) => !el.name && el.value && el.matches(TYPED));
        return JSON.stringify([entries, unnamed.map((el) => el.value)]);
    }

    Alpine.data("envDrawer", () => ({
        open: false,
        mode: "create",
        url: "",
        error: false,
        createTitle: gettext("New sandbox environment"),
        editTitle: gettext("Edit sandbox environment"),
        createSubtitle: gettext("Create an environment without leaving this page."),
        editSubtitle: gettext("Edit without leaving this page."),
        _loaded: null,
        _opener: null,

        openDrawer({mode = "create", url} = {}) {
            this._opener = document.activeElement;
            this.mode = mode;
            this.url = url || "";
            this.open = true;
            this.$nextTick(() => {
                window.drawerFocus.whenShown(this.$refs.panel);
                this.loadBody();
            });
        },

        loadBody() {
            this.error = false;
            this._loaded = null;
            this.$refs.body.replaceChildren(this.$refs.skeleton.content.cloneNode(true));
            if (!this.url) return;
            const body = this.$refs.body;
            htmx.ajax("GET", this.url, {source: body, target: body, swap: "innerHTML"}).catch(() => {});
        },

        onSettle(event) {
            const form = this._form();
            if (!this.open || !form) return;
            if (event.detail.requestConfig?.verb === "get") this._loaded = formSnapshot(form);
            const active = document.activeElement;
            if (active !== this.$refs.panel && this.$refs.panel.contains(active)) return;
            (form.querySelector("[aria-invalid='true']") ?? form.querySelector("input:not([type='hidden'])"))?.focus();
        },

        /** After a failed save the form is still there, so send it again rather than load a blank one over it. */
        retry() {
            const form = this._form();
            if (form) form.requestSubmit();
            else this.loadBody();
        },

        isDirty() {
            const form = this._form();
            return !!form && this._loaded !== null && formSnapshot(form) !== this._loaded;
        },

        onUnload(event) {
            if (this.isDirty()) event.preventDefault();
        },

        requestClose() {
            if (this.isDirty()) this.$refs.discardDialog.showModal();
            else this.close();
        },

        discard() {
            this.$refs.discardDialog.close();
            this.close();
        },

        close() {
            if (!this.open) return;
            this.open = false;
            this._loaded = null;
            if (this._opener?.isConnected) this._opener.focus({preventScroll: true});
            this._opener = null;
        },

        /** preventDefault keeps the browser from spending the same Escape on the dialog this opens. */
        onEscape(event) {
            if (!this.open || event.isComposing || this._covered()) return;
            event.preventDefault();
            this.requestClose();
        },

        onTab(event) {
            if (!this.open || document.querySelector("dialog:modal")) return;
            window.drawerFocus.trapTab(event, window.drawerFocus.topLayer(this.$root));
        },

        _covered() {
            return !!document.querySelector("dialog:modal")
                || window.drawerFocus.topLayer(this.$root) !== this.$refs.panel;
        },

        _form() {
            return this.$refs.body.querySelector("form");
        },

        get title() {
            return this.mode === "edit" ? this.editTitle : this.createTitle;
        },

        get subtitle() {
            return this.mode === "edit" ? this.editSubtitle : this.createSubtitle;
        },
    }));
});
