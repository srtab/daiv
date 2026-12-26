(() => {
  document.addEventListener("alpine:init", () => {
    Alpine.data("pluginPage", () => ({
      ...window.unsavedEdits(),
      _submitted: false,

      init() {
        this.$refs.form.addEventListener("submit", () => (this._submitted = true));
        // A page restored from the back-forward cache after it saved predates that save.
        this._onPageShow = (event) => {
          if (event.persisted && this._submitted) window.location.replace(window.location.href);
        };
        window.addEventListener("pageshow", this._onPageShow);
        this._trackEdits();
      },

      destroy() {
        window.removeEventListener("pageshow", this._onPageShow);
      },

      discard() {
        const { form } = this.$refs;
        form.reset();
        this.dirty = false;
        [...form.elements].find((control) => control.checked)?.focus();
      },
    }));
  });
})();
