/**
 * The schedule page: whether its form has unsaved edits (`unsaved-edits.js`), and the composer's MCP servers menu
 * (`mcp-selection.js`) merged in. `window.__scheduleFormDirty` mirrors `dirty` for the template gallery.
 */
(() => {
  // Picker searches and the required-repository guard: inputs of the page, not fields of the schedule.
  const IGNORED = ["q", "exclude", "__repo_required_guard"];

  document.addEventListener("alpine:init", () => {
    Alpine.data("schedulePage", ({ dirty = false, repos = [], catalog = [], selected = null } = {}) =>
      window.mergeAlpine(
        {
          ...window.unsavedEdits({ dirty, ignored: IGNORED }),
          // The model picker shows their default.
          repos,
          sheet: "",

          init() {
            window.__scheduleFormDirty = this.dirty;
            this.$watch("dirty", (value) => {
              window.__scheduleFormDirty = value;
            });
            this._announceOpen = surfaceGroup.join(() => this.closeSheet());
            this._trackEdits();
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
