/**
 * The composer's Tools group (MCP servers): its state and actions, shared by the chat and the schedule page.
 * Each page merges it into its own Alpine component with `mergeAlpine`, which keeps its getters live.
 */
(() => {
  const DEFAULT_LABELS = { tool: "tool", tools: "tools", filteredTo: "filtered to", notSynced: "not synced yet" };

  window.mergeAlpine = (target, ...sources) => {
    for (const source of sources) Object.defineProperties(target, Object.getOwnPropertyDescriptors(source));
    return target;
  };

  // `catalog`: every server the user could load, `is_default` on the `active` ones. `selected: null` means the defaults.
  window.mcpSelection = ({ catalog = [], selected = null, labels = {} } = {}) => {
    const rows = Array.isArray(catalog) ? catalog : [];
    const state = {
      mcpCatalog: rows,
      mcpSelected: [],
      mcpExpanded: false,
      mcpQuery: "",
      // Frozen while the list is open, so a row the user just toggled never slides out from under them.
      mcpOrder: [],
      // Only a selection changed on this page is sent; an untouched one keeps tracking the defaults.
      _mcpTouched: false,
      _mcpLabels: { ...DEFAULT_LABELS, ...labels },

      // Unavailable servers sort last and render inert, but stay listed: dropping them would drop them from the
      // next selection this page posts.
      get mcpVisible() {
        const byName = new Map(this.mcpCatalog.map((s) => [s.name, s]));
        const ordered = this.mcpOrder.map((n) => byName.get(n)).filter(Boolean);
        const q = this.mcpQuery.trim().toLowerCase();
        return q ? ordered.filter((s) => s.name.toLowerCase().includes(q)) : ordered;
      },

      // The deviation from the pool defaults the server stores as `mcp_overrides`; drives the trigger's dot.
      get mcpDirty() {
        const defaults = this._defaultMcpNames();
        return this.mcpSelected.length !== defaults.length || defaults.some((name) => !this.isMcpOn(name));
      },

      _defaultMcpNames() {
        return this.mcpCatalog.filter((s) => s.is_default).map((s) => s.name);
      },

      isMcpOn(name) {
        return this.mcpSelected.includes(name);
      },

      toggleMcp(name) {
        // A broken server loads zero tools whatever the switch says, so its row is inert.
        if (!this.mcpCatalog.some((s) => s.name === name && s.available)) return;
        this.mcpSelected = this.isMcpOn(name)
          ? this.mcpSelected.filter((n) => n !== name)
          : [...this.mcpSelected, name];
        this._mcpTouched = true;
      },

      selectNoMcp() {
        this.mcpSelected = [];
        this._mcpTouched = true;
      },

      // Back to the `active` servers: an `on-demand` one is opt-in, so reset turns it back off.
      resetMcp() {
        this.mcpSelected = this._defaultMcpNames();
        this._mcpTouched = true;
      },

      toggleMcpList() {
        this.mcpExpanded = !this.mcpExpanded;
        if (this.mcpExpanded) this._freezeMcpOrder();
      },

      _freezeMcpOrder() {
        this.mcpOrder = [...this.mcpCatalog]
          .sort((a, b) => {
            const availDelta = Number(b.available) - Number(a.available);
            const onDelta = Number(this.isMcpOn(b.name)) - Number(this.isMcpOn(a.name));
            return availDelta || onDelta || a.name.localeCompare(b.name);
          })
          .map((s) => s.name);
      },

      // "31 tools · filtered to 6": the effect of MCPServer.tool_filter_mode, not a second copy of the control.
      mcpToolsLabel(server) {
        const labels = this._mcpLabels;
        if (!server.synced) return labels.notSynced;
        const base = `${server.tools} ${server.tools === 1 ? labels.tool : labels.tools}`;
        return server.filtered ? `${base} · ${labels.filteredTo} ${server.exposed}` : base;
      },
    };
    // Intersected with the whole catalog, not only healthy servers, so an outage doesn't drop a server for good.
    state.mcpSelected = Array.isArray(selected)
      ? rows.filter((s) => selected.includes(s.name)).map((s) => s.name)
      : state._defaultMcpNames();
    state._freezeMcpOrder();
    return state;
  };
})();
