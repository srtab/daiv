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

  function linesOf(text) {
    return text
      .split("\n")
      .map((line) => line.trim())
      .filter(Boolean);
  }

  function sortedUniqueLines(text) {
    return [...new Set(linesOf(text))].sort().join("\n");
  }

  function switchesFromToolFilter({ mode, items, names }) {
    const stored = new Set(items);
    if (mode === "allow") return { on: names.filter((name) => stored.has(name)), keepNewOn: false };
    if (mode === "block") return { on: names.filter((name) => !stored.has(name)), keepNewOn: true };
    return { on: [...names], keepNewOn: true };
  }

  function mcpServerPage({
    testUrl = "",
    nameCheckUrl = "",
    scope = "user",
    owner = null,
    name = "",
    status = "active",
    transport = "http",
    toolNames = [],
    offeredNames = toolNames,
    filterMode = "none",
    filterItems = [],
    toolsFromTest = false,
    dirty = false,
    mode = "edit",
  } = {}) {
    const switches = switchesFromToolFilter({ mode: filterMode, items: filterItems, names: toolNames });
    let rows = null;
    return {
      testUrl,
      nameCheckUrl,
      scope,
      owner,
      name,
      status,
      transport,
      toolNames,
      offeredNames,
      toolsFromTest,
      dirty,
      mode,
      _savedStatus: status,
      on: switches.on,
      keepNewOn: switches.keepNewOn,
      // The filter while no rows are listed; the textarea fallback, shown when a filter is stored but no tools
      // were discovered, binds them.
      fallbackMode: filterMode,
      fallbackItems: filterItems.join("\n"),
      toolQuery: "",
      toolView: "all",
      showAll: false,
      testState: "idle",
      testError: "",
      testElapsedMs: 0,
      tools: [],
      iconHtml: "",
      nameState: "idle",
      nameError: "",
      _nameSeq: 0,
      _baseline: undefined,
      _submitted: false,

      get filterMode() {
        return this._toolFilter().mode;
      },

      get filterItems() {
        return this._toolFilter().items;
      },

      // Mirrors MCPServerForm.clean: leaving every offered tool off is refused even with a no-longer-offered one on.
      get allOff() {
        if (!this.toolNames.length) return false;
        if (!this.keepNewOn && !this.on.length) return true;
        return this.offeredNames.length > 0 && this.offeredNames.every((name) => !this.on.includes(name));
      },

      get offeredOnCount() {
        return this.offeredNames.filter((name) => this.on.includes(name)).length;
      },

      get toolsOnLabel() {
        const on = this.offeredOnCount;
        const total = this.offeredNames.length;
        const label = npgettext("MCP tools", "%(on)s of %(total)s on", "%(on)s of %(total)s on", on);
        return interpolateCounts(label, { on, total });
      },

      get toolsFoundLabel() {
        const count = this.toolNames.length;
        return interpolateCounts(ngettext("%(count)s tool found", "%(count)s tools found", count), { count });
      },

      get switchedOffLabel() {
        const count = this.toolNames.length - this.on.length;
        return interpolateCounts(ngettext("%(count)s switched off", "%(count)s switched off", count), { count });
      },

      get testSummary() {
        const elapsed = interpolate(gettext("%(ms)s ms"), { ms: this.testElapsedMs }, true);
        return `${this.toolsFoundLabel} · ${elapsed}`;
      },

      // Every row's x-show asks, so the rows are worked out once per change to what they depend on.
      _rows() {
        const key = [this.toolNames, this.on, this.on.length, this.toolQuery, this.toolView, this.showAll];
        if (rows && key.every((part, index) => part === rows.key[index])) return rows;
        const onSet = new Set(this.on);
        const query = this.toolQuery.trim().toLowerCase();
        const matching = this.toolNames.filter((name) => {
          if (query && !name.toLowerCase().includes(query)) return false;
          if (this.toolView === "on") return onSet.has(name);
          if (this.toolView === "off") return !onSet.has(name);
          return true;
        });
        rows = { key, matching, shown: new Set(this.showAll ? matching : matching.slice(0, ROW_LIMIT)) };
        return rows;
      },

      get matchCount() {
        return this._rows().matching.length;
      },

      shows(name) {
        return this._rows().shown.has(name);
      },

      _toolFilter() {
        if (!this.toolNames.length) {
          const items = this.fallbackMode === "none" ? [] : linesOf(this.fallbackItems);
          return { mode: this.fallbackMode, items };
        }
        return toolFilterFromSwitches({ names: this.toolNames, on: this.on, keepNewOn: this.keepNewOn });
      },

      init() {
        if (this.mode === "create") {
          this.$watch("scope", () => this.checkName());
          if (this.name.trim()) this.checkName();
          return;
        }
        // A page restored from the back-forward cache after it submitted predates that save. The forms' own
        // `@submit` guards run first, so a submit they stopped isn't counted.
        this.$el.addEventListener("submit", (event) => {
          if (!event.defaultPrevented) this._submitted = true;
        });
        window.addEventListener("pageshow", (event) => {
          if (event.persisted && this._submitted) window.location.replace(window.location.href);
        });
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

      // Reordered or repeated filter lines name the same tools, so they aren't an edit.
      _serialize() {
        const fields = [...new FormData(this.$refs.form)]
          .filter(([name]) => !TRANSIENT.has(name))
          .map(([name, value]) => [name, name === "tool_filter_items" ? sortedUniqueLines(value) : value]);
        return JSON.stringify(fields);
      },

      _checkDirty() {
        if (this._baseline === undefined) return;
        this.dirty = this._serialize() !== this._baseline;
      },

      discard() {
        this.status = this._savedStatus;
        this.$nextTick(() => {
          this._checkDirty();
          this.$refs.form.querySelector('input[name="status"]:checked')?.focus();
        });
      },

      // The service account a personal server belongs to: its probe borrows that account's stored headers, its name
      // is checked among that account's servers.
      _query(params) {
        const query = new URLSearchParams(params);
        if (this.owner !== null && this.scope === "user") query.set("owner", this.owner);
        return query;
      },

      async test() {
        this.testState = "testing";
        this.testError = "";
        try {
          const query = this._query({ scope: this.scope });
          const resp = await fetch(`${this.testUrl}?${query}`, { method: "POST", body: new FormData(this.$refs.form) });
          const json = await resp.json();
          if (json.ok) {
            this.testState = "ok";
            this.testElapsedMs = json.elapsed_ms;
            if (this.toolsFromTest) this._showTestedTools(json);
          } else {
            this.testState = "error";
            this.testError = json.error || "";
          }
        } catch (err) {
          this.testState = "error";
          this.testError = gettext("Couldn't run the test — check your connection and try again.");
        }
      },

      // Like build_tool_choices: a name the kept filter holds but the test didn't return stays as a gone row.
      _showTestedTools({ tools = [], icon_html: iconHtml = "" }) {
        const seen = new Set();
        const unique = tools.filter((tool) => tool.name && !seen.has(tool.name) && seen.add(tool.name));
        const offered = unique.map((tool) => tool.name);
        const kept = this._toolFilter();
        const gone = kept.items.filter((name) => !seen.has(name) && seen.add(name));
        const names = [...offered, ...gone];
        const switches = switchesFromToolFilter({ mode: kept.mode, items: kept.items, names });
        this.tools = [...unique, ...gone.map((name) => ({ name, description: "", read_only: null, available: false }))];
        this.toolNames = names;
        this.offeredNames = offered;
        this.on = switches.on;
        this.keepNewOn = switches.keepNewOn;
        this.fallbackMode = kept.mode;
        this.fallbackItems = kept.items.join("\n");
        this.iconHtml = iconHtml;
        this.$nextTick(() => this._checkDirty());
      },

      async checkName() {
        const seq = ++this._nameSeq;
        const name = this.name.trim();
        this.nameError = "";
        if (!name) {
          this.nameState = "idle";
          return;
        }
        this.nameState = "checking";
        try {
          const query = this._query({ name, scope: this.scope });
          const json = await (await fetch(`${this.nameCheckUrl}?${query}`)).json();
          if (seq !== this._nameSeq) return;
          this.nameState = json.ok ? "ok" : "error";
          this.nameError = json.error || "";
        } catch {
          if (seq === this._nameSeq) this.nameState = "idle";
        }
      },
    };
  }

  window.toolFilterFromSwitches = toolFilterFromSwitches;
  window.switchesFromToolFilter = switchesFromToolFilter;
  window.mcpServerPage = mcpServerPage;
})();
