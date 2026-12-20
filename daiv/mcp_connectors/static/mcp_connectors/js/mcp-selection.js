/**
 * The composer's MCP servers menu (`_mcp_menu.html`): its state and actions, shared by the chat and the schedule page.
 * Django renders the rows; this holds what is on, the filter and the counts. Each page merges it into its own Alpine
 * component with `mergeAlpine`, which keeps its getters live, and brings `sheet`, `toggleSheet()` and `closeSheet()`.
 */
(() => {
  window.mergeAlpine = (target, ...sources) => {
    for (const source of sources) Object.defineProperties(target, Object.getOwnPropertyDescriptors(source));
    return target;
  };

  const MENU_GAP = 8;
  const MENU_MIN_HEIGHT = 240;

  // `catalog`: every server the user could load, `is_default` on the `active` ones. `selected: null` means the defaults.
  window.mcpSelection = ({ catalog = [], selected = null } = {}) => {
    const rows = Array.isArray(catalog) ? catalog : [];
    const state = {
      mcpCatalog: rows,
      mcpSelected: [],
      mcpQuery: "",
      // Only a selection changed on this page is sent; an untouched one keeps tracking the defaults.
      _mcpTouched: false,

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

      // Keeps a server that can't load, which has no switch to turn it back on.
      selectNoMcp() {
        const unavailable = this.mcpCatalog.filter((s) => !s.available).map((s) => s.name);
        this.mcpSelected = this.mcpSelected.filter((name) => unavailable.includes(name));
        this._mcpTouched = true;
      },

      // Back to the `active` servers: an `on-demand` one is opt-in, so reset turns it back off.
      resetMcp() {
        this.mcpSelected = this._defaultMcpNames();
        this._mcpTouched = true;
      },

      // A server that can't load stays selected, so it returns once it is fixed, but it never counts as on.
      _countMcpOn(servers) {
        return servers.filter((s) => s.available && this.isMcpOn(s.name)).length;
      },

      get mcpOnCount() {
        return this._countMcpOn(this.mcpCatalog);
      },

      mcpTriggerLabel() {
        const count = this.mcpOnCount;
        const label = this.mcpDirty
          ? ngettext(
              "MCP servers, %(count)s on, changed from the defaults",
              "MCP servers, %(count)s on, changed from the defaults",
              count,
            )
          : ngettext("MCP servers, %(count)s on", "MCP servers, %(count)s on", count);
        return interpolate(label, { count }, true);
      },

      mcpGroupOnCount(isDefault) {
        return this._countMcpOn(this.mcpCatalog.filter((s) => s.is_default === isDefault));
      },

      mcpGroupCountLabel(isDefault, total) {
        const on = this.mcpGroupOnCount(isDefault);
        const label = npgettext("MCP servers", "%(on)s of %(total)s on", "%(on)s of %(total)s on", on);
        return interpolate(label, { on, total }, true);
      },

      mcpMatches(name) {
        return name.toLowerCase().includes(this.mcpQuery.trim().toLowerCase());
      },

      mcpGroupMatches(isDefault) {
        return this.mcpCatalog.some((s) => s.is_default === isDefault && this.mcpMatches(s.name));
      },

      // Not while filtering: it would switch off servers the filter hides.
      get mcpCanClear() {
        return this.mcpOnCount > 0 && !this.mcpQuery.trim();
      },

      toggleMcpMenu() {
        this.toggleSheet("mcp");
        if (this.sheet !== "mcp") return;
        this.mcpQuery = "";
        this._fitMcpMenu();
        this.$nextTick(() => {
          const { mcpFilter, mcpMenu } = this.$refs;
          // A touch keyboard would cover the list the person opened.
          const typesAtOnce = mcpFilter && window.matchMedia("(pointer: fine)").matches;
          (typesAtOnce ? mcpFilter : mcpMenu).focus();
          mcpMenu.scrollIntoView({ block: "nearest" });
        });
      },

      // The way out that hands focus back; a click outside keeps it where the person clicked.
      closeMcpMenu() {
        if (this.sheet !== "mcp") return;
        this.closeSheet();
        this.$refs.mcpTrigger.focus();
      },

      // The popover grows upwards from a composer that sits mid-page on the schedule page.
      _fitMcpMenu() {
        const { mcpTrigger, mcpMenu } = this.$refs;
        const ceiling = mcpTrigger.closest("main").getBoundingClientRect().top;
        const composer = mcpTrigger.closest(".chat-composer").getBoundingClientRect().top;
        const room = Math.max(composer - ceiling - 2 * MENU_GAP, MENU_MIN_HEIGHT);
        mcpMenu.style.setProperty("--mcp-menu-room", `${room}px`);
      },
    };
    // Intersected with the whole catalog, not only healthy servers, so an outage doesn't drop a server for good.
    state.mcpSelected = Array.isArray(selected)
      ? rows.filter((s) => selected.includes(s.name)).map((s) => s.name)
      : state._defaultMcpNames();
    return state;
  };
})();
