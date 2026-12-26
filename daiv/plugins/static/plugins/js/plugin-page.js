(() => {
  document.addEventListener("alpine:init", () => {
    Alpine.data("pluginPage", ({ dirty = false } = {}) => ({
      ...window.unsavedEdits({ dirty }),
      _submitted: false,
      _isLeaving: false,

      init() {
        this.$refs.form.addEventListener("submit", () => (this._submitted = true));
        // A page restored from the back-forward cache after it saved predates that save.
        this._onPageShow = (event) => {
          this._isLeaving = false;
          if (event.persisted && this._submitted) this._reload();
        };
        this._onSubmit = () => (this._isLeaving = true);
        this._onBeforeUnload = (event) => {
          if (this.dirty && !this._isLeaving) event.preventDefault();
        };
        window.addEventListener("pageshow", this._onPageShow);
        window.addEventListener("submit", this._onSubmit);
        window.addEventListener("beforeunload", this._onBeforeUnload);
        this._trackEdits();
        if (dirty) this.$nextTick(() => this._firstError()?.focus());
      },

      destroy() {
        window.removeEventListener("pageshow", this._onPageShow);
        window.removeEventListener("submit", this._onSubmit);
        window.removeEventListener("beforeunload", this._onBeforeUnload);
      },

      _firstError() {
        return [...this.$refs.form.elements].find((control) => control.getAttribute("aria-invalid") === "true");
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
