/**
 * Whether a page's form holds edits the server hasn't stored, for the Alpine component of a page with a save bar.
 *
 * Dirty compares the form's values with those it had when the user first touched the page, so a picker that fills a
 * hidden input, or a row added, removed or reordered, counts as an edit, and undoing an edit clears it.
 *
 *     Alpine.data("somePage", ({ dirty = false } = {}) => ({
 *       ...window.unsavedEdits({ dirty }),
 *       init() { this._trackEdits(); },
 *     }));
 *
 * The form is the component's `x-ref="form"`. `ignored` names inputs of the page that aren't fields of what it saves;
 * `normalize(name, value)` makes values that mean the same compare equal.
 */
(() => {
  // An added formset row posts fields of its own, and removing it leaves the count raised.
  const isBookkeeping = (name) => name === "csrfmiddlewaretoken" || name.endsWith("-TOTAL_FORMS");

  window.unsavedEdits = ({ dirty = false, ignored = [], normalize = (name, value) => value } = {}) => ({
    dirty,
    _baseline: undefined,

    _trackEdits() {
      // A re-rendered rejected save holds edits the server never stored: it stays dirty.
      if (this.dirty) return;
      const begin = () => {
        if (this._baseline === undefined) this._baseline = this._serialize();
      };
      for (const type of ["pointerdown", "keydown", "focusin"]) {
        this.$el.addEventListener(type, begin, { capture: true });
      }
      // After Alpine has applied what the event changed to the inputs it binds.
      const check = () => setTimeout(() => this._checkDirty());
      for (const type of ["input", "change", "click", "keyup"]) this.$el.addEventListener(type, check);
    },

    _serialize() {
      const fields = [...new FormData(this.$refs.form)]
        .filter(([name]) => !isBookkeeping(name) && !ignored.includes(name))
        .map(([name, value]) => [name, normalize(name, value)]);
      return JSON.stringify(fields);
    },

    _checkDirty() {
      if (this._baseline === undefined) return;
      this.dirty = this._serialize() !== this._baseline;
    },
  });
})();
