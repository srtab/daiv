/**
 * Whether a page's form holds edits the server hasn't stored, for the Alpine component of a page with a save bar.
 *
 * Dirty compares the form's values with those it had when the user first touched the page, so a picker that fills a
 * hidden input, or a row added, removed or reordered, counts as an edit, and undoing an edit clears it. A control edited
 * before Alpine started is compared with what the server rendered instead.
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

  /** Whether `control` holds something else than the server rendered, as the browser's own form reset works it out. */
  const isEdited = (control) => {
    const form = document.createElement("form");
    const copy = control.cloneNode(true);
    // Firefox gives a detached control that has a `form` attribute no form at all.
    copy.removeAttribute("form");
    form.append(copy);
    form.reset();
    const [rendered] = form.elements;
    return control.value !== rendered.value || control.checked !== rendered.checked;
  };

  window.unsavedEdits = ({ dirty = false, ignored = [], normalize = (name, value) => value } = {}) => ({
    dirty,
    _baseline: undefined,
    _editedEarly: new Set(),

    _trackEdits() {
      // A page its viewer may only read has no form.
      if (!this.$refs.form) return;
      // A re-rendered rejected save holds edits the server never stored: it stays dirty.
      if (this.dirty) return;
      const early = this._editedControls().map((control) => [control, control.value, control.checked]);
      if (early.length) setTimeout(() => this._keepEarlyEdits(early));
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

    _editedControls() {
      return [...this.$refs.form.elements].filter(
        (control) => control.name && !isBookkeeping(control.name) && !ignored.includes(control.name) && isEdited(control),
      );
    },

    /** Alpine has written its own state over the controls it binds, so only the edits still there count. */
    _keepEarlyEdits(early) {
      const kept = early.filter(([control, value, checked]) => control.value === value && control.checked === checked);
      this._editedEarly = new Set(kept.map(([control]) => control.name));
      if (kept.length) this.dirty = true;
    },

    _serialize() {
      const fields = [...new FormData(this.$refs.form)]
        .filter(([name]) => !isBookkeeping(name) && !ignored.includes(name) && !this._editedEarly.has(name))
        .map(([name, value]) => [name, normalize(name, value)]);
      return JSON.stringify(fields);
    },

    _checkDirty() {
      if (this._baseline === undefined) return;
      this.dirty =
        this._serialize() !== this._baseline ||
        (this._editedEarly.size > 0 && this._editedControls().some(({ name }) => this._editedEarly.has(name)));
    },
  });
})();
