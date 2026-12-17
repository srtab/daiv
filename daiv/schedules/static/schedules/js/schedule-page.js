/**
 * The schedule page: whether its form has unsaved edits, and the composer's MCP servers menu (`mcp-selection.js`)
 * merged in. `window.__scheduleFormDirty` mirrors `dirty` for the template gallery.
 *
 * Dirty compares the form's values with those it had when the user first touched the page, so a picker that
 * fills a hidden input counts as an edit, and undoing an edit clears it.
 */
(() => {
  // Picker searches and the required-repository guard: inputs of the page, not fields of the schedule.
  const TRANSIENT = new Set(["csrfmiddlewaretoken", "q", "exclude", "__repo_required_guard"]);

  document.addEventListener("alpine:init", () => {
    Alpine.data("schedulePage", ({ dirty = false, repos = [], catalog = [], selected = null } = {}) =>
      window.mergeAlpine(
        {
          dirty,
          // The model picker shows their default.
          repos,
          sheet: "",
          _baseline: undefined,

          init() {
            window.__scheduleFormDirty = this.dirty;
            this.$watch("dirty", (value) => {
              window.__scheduleFormDirty = value;
            });
            this._announceOpen = surfaceGroup.join(() => this.closeSheet());
            // A re-rendered rejected save holds edits the server never stored: it stays dirty.
            if (!this.dirty) this._trackEdits();
          },

          _trackEdits() {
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
            const fields = [...new FormData(this.$refs.form)].filter(([name]) => !TRANSIENT.has(name));
            return JSON.stringify(fields);
          },

          _checkDirty() {
            if (this._baseline === undefined) return;
            this.dirty = this._serialize() !== this._baseline;
          },

          toggleSheet(name) {
            if (this.sheet === name) {
              this.closeSheet();
              return;
            }
            this.sheet = name;
            this._announceOpen();
          },

          closeSheet() {
            this.sheet = "";
          },
        },
        window.mcpSelection({ catalog, selected }),
      ),
    );
  });
})();
