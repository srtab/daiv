/**
 * Alpine component: side drawer for creating or editing a sandbox environment.
 *
 * Event contract (all on window):
 *   open-env-drawer  {detail: {mode: 'create'|'edit', url: string}} → opens; lazy-loads the form via HTMX
 *   env-created / env-updated / env-deleted                         → closes without asking; the host page refreshes
 *
 * Every way the user closes it goes through requestClose(). Unsaved changes are the difference between the form now
 * and the form as it loaded, so a form the server sent back with errors still counts as changed.
 *
 * While a save runs the form is inert and the drawer stays open, so nothing is typed that the save would drop and no
 * change is discarded that the server goes on to store.
 */
document.addEventListener("alpine:init", () => {
    const TYPED = "input:not([type='checkbox'], [type='radio'], [type='hidden'])";
    const FIRST_INPUT = "input:not([type='hidden'])";
    const shown = (el) => el.getClientRects().length > 0;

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
        saving: false,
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
            this.loadBody();
            this.$nextTick(() => window.drawerFocus.whenShown(this.$refs.panel));
        },

        loadBody() {
            // htmx would queue this load behind one still running, and show that one's form first.
            htmx.trigger(this.$refs.body, "htmx:abort");
            this.error = false;
            this._loaded = null;
            this.$refs.body.replaceChildren(this.$refs.skeleton.content.cloneNode(true));
            if (!this.url) return;
            const body = this.$refs.body;
            htmx.ajax("GET", this.url, {source: body, target: body, swap: "innerHTML"}).catch(() => {});
        },

        onBeforeRequest(event) {
            if (event.detail.requestConfig.verb === "get") return;
            this.saving = true;
            this.$refs.panel.focus({preventScroll: true});
        },

        onAfterRequest(event) {
            const wasSaving = this.saving;
            this.saving = false;
            if (!this.open) return;
            this.error = !event.detail.successful;
            if (!this.error || !wasSaving) return;
            this.$refs.body.parentElement.scrollTop = 0;
            window.drawerFocus.whenShown(this.$refs.retry);
        },

        onSettle(event) {
            const form = this._form();
            if (!this.open || !form) return;
            if (event.detail.requestConfig?.verb === "get") this._loaded = formSnapshot(form);
            const error = [...form.querySelectorAll(".field-error, .notice--fail")].find(shown);
            if (error) {
                error.scrollIntoView({block: "center"});
                this._controlFor(error, form)?.focus({preventScroll: true});
                return;
            }
            const active = document.activeElement;
            if (active !== this.$refs.panel && this.$refs.panel.contains(active)) return;
            form.querySelector(FIRST_INPUT)?.focus();
        },

        /** The control `error` describes, or the one to correct in the group it describes. */
        _controlFor(error, form) {
            const described = error.id && form.querySelector(`[aria-describedby~="${error.id}"]`);
            if (!described) return form.querySelector(FIRST_INPUT);
            if (!described.matches("fieldset, [role='radiogroup']")) return described;
            return described.querySelector("[aria-invalid='true']")
                ?? described.querySelector("input[type='radio']:checked")
                ?? described.querySelector(`${FIRST_INPUT}, button`);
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

        /** The second click of a double click on the row that opened the drawer lands on the backdrop. */
        onBackdropClick(event) {
            const loading = this._loaded === null && !this.error;
            if (event.detail > 1 || loading) return;
            this.requestClose();
        },

        requestClose() {
            if (this.saving) return;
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
