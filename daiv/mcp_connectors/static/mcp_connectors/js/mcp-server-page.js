// Dirty compares the form with its values at the first touch, so a switch that rewrites the hidden filter
// inputs counts as an edit and undoing it clears it.
(function () {
  const ROW_LIMIT = 8;
  const TRANSIENT = new Set(["csrfmiddlewaretoken"]);

  function toolFilterFromSwitches({ names, on, keepNewOn }) {
    const onSet = new Set(on);
    const onNames = names.filter((name) => onSet.has(name));
    const offNames = names.filter((name) => !onSet.has(name));
    if (!keepNewOn) return { mode: "allow", items: onNames };
    if (!offNames.length) return { mode: "none", items: [] };
    return { mode: "block", items: offNames };
  }

  function switchesFromToolFilter({ mode, items, names }) {
    const stored = new Set(items);
    if (mode === "allow") return { on: names.filter((name) => stored.has(name)), keepNewOn: false };
    if (mode === "block") return { on: names.filter((name) => !stored.has(name)), keepNewOn: true };
    return { on: [...names], keepNewOn: true };
  }

  function mcpServerPage({
    testUrl = "",
    status = "active",
    transport = "http",
    toolNames = [],
    filterMode = "none",
    filterItems = [],
    dirty = false,
    mode = "edit",
  } = {}) {
    const switches = switchesFromToolFilter({ mode: filterMode, items: filterItems, names: toolNames });
    return {
      testUrl,
      status,
      transport,
      toolNames,
      dirty,
      mode,
      on: switches.on,
      keepNewOn: switches.keepNewOn,
      // The textarea fallback's mode control, shown when a filter is stored but no tools were discovered.
      fallbackMode: filterMode,
      toolQuery: "",
      toolView: "all",
      showAll: false,
      testState: "idle",
      testError: "",
      testElapsedMs: 0,
      _baseline: undefined,

      get filterMode() {
        return this._toolFilter().mode;
      },

      get filterItems() {
        return this._toolFilter().items;
      },

      get allOff() {
        return this.toolNames.length > 0 && this.on.length === 0;
      },

      get matchingNames() {
        const query = this.toolQuery.trim().toLowerCase();
        return this.toolNames.filter((name) => {
          if (query && !name.toLowerCase().includes(query)) return false;
          if (this.toolView === "on") return this.on.includes(name);
          if (this.toolView === "off") return !this.on.includes(name);
          return true;
        });
      },

      get matchCount() {
        return this.matchingNames.length;
      },

      shows(name) {
        const index = this.matchingNames.indexOf(name);
        return index !== -1 && (this.showAll || index < ROW_LIMIT);
      },

      _toolFilter() {
        return toolFilterFromSwitches({ names: this.toolNames, on: this.on, keepNewOn: this.keepNewOn });
      },

      init() {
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

      async test() {
        this.testState = "testing";
        this.testError = "";
        try {
          const resp = await fetch(this.testUrl, { method: "POST", body: new FormData(this.$refs.form) });
          const json = await resp.json();
          if (json.ok) {
            this.testState = "ok";
            this.testElapsedMs = json.elapsed_ms;
          } else {
            this.testState = "error";
            this.testError = json.error || "";
          }
        } catch (err) {
          this.testState = "error";
          this.testError = String(err);
        }
      },
    };
  }

  window.toolFilterFromSwitches = toolFilterFromSwitches;
  window.switchesFromToolFilter = switchesFromToolFilter;
  window.mcpServerPage = mcpServerPage;
})();
