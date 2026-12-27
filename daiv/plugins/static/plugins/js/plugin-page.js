(() => {
  const { LostConnection, follow } = window.workerJob;

  document.addEventListener("alpine:init", () => {
    // `refreshUrl` says how the refresh the owner asked for is going, on a page opened while it is.
    Alpine.data("pluginPage", ({ dirty = false, refreshUrl = "" } = {}) => ({
      ...window.unsavedEdits({ dirty }),
      checking: Boolean(refreshUrl),
      // Whether the held update's form, which has its own submit, holds values the server hasn't stored.
      heldEdited: false,
      _isGone: false,
      _submitted: false,
      _isLeaving: false,

      init() {
        const { form, held } = this.$refs;
        for (const saved of [form, held]) saved?.addEventListener("submit", () => (this._submitted = true));
        held?.addEventListener("input", () => (this.heldEdited = true));
        if (held?.querySelector("[aria-invalid=true]")) this.heldEdited = true;
        // A page restored from the back-forward cache after it saved predates that save.
        this._onPageShow = (event) => {
          this._isLeaving = false;
          if (event.persisted && this._submitted) this._reload();
        };
        // Saving the page's own form drops what the held update's form holds, so the browser asks first.
        this._onSubmit = (event) => (this._isLeaving = event.target !== form || !this.heldEdited);
        this._onBeforeUnload = (event) => {
          if ((this.dirty || this.heldEdited) && !this._isLeaving) event.preventDefault();
        };
        window.addEventListener("pageshow", this._onPageShow);
        window.addEventListener("submit", this._onSubmit);
        window.addEventListener("beforeunload", this._onBeforeUnload);
        this._trackEdits();
        if (dirty) this.$nextTick(() => this._firstError()?.focus());
        if (refreshUrl) this._followRefresh();
      },

      destroy() {
        this._isGone = true;
        window.removeEventListener("pageshow", this._onPageShow);
        window.removeEventListener("submit", this._onSubmit);
        window.removeEventListener("beforeunload", this._onBeforeUnload);
      },

      _firstError() {
        return [...this.$refs.form.elements].find((control) => control.getAttribute("aria-invalid") === "true");
      },

      async _followRefresh() {
        let outcome;
        try {
          outcome = await follow(refreshUrl, () => this._isGone);
        } catch (err) {
          if (!(err instanceof LostConnection)) throw err;
          this.checking = false;
          window.showToast(gettext("Couldn’t reach DAIV. Refresh again."), "error");
          return;
        }
        if (!outcome || this._isLeaving) return;
        this.checking = false;
        if (this.dirty || this.heldEdited) {
          window.showToast(outcome.message, outcome.level);
        } else {
          this._isLeaving = true;
          window.location.replace(outcome.url);
        }
      },

      // Without the fragment: going to the same address with one only scrolls.
      _reload() {
        this._isLeaving = true;
        window.location.replace(window.location.pathname + window.location.search);
      },

      discard() {
        // A refused save came back with its edits rendered in, so a reset would keep them.
        if (dirty) {
          this._reload();
          return;
        }
        const { form } = this.$refs;
        form.reset();
        this.dirty = false;
        [...form.elements].find((control) => control.checked)?.focus();
      },
    }));
  });
})();
