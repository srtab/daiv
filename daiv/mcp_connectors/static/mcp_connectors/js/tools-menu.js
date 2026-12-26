/**
 * The composer's Tools menu (`_tools_menu.html`): its state and actions, shared by the chat and the schedule page.
 * Django renders the rows, plugins and MCP servers; this holds what is on, the filter and the counts. Each page merges it
 * into its own Alpine component with `mergeAlpine`, which keeps its getters live, and brings `sheet`, `toggleSheet()` and
 * `closeSheet()`.
 */
(() => {
  window.mergeAlpine = (target, ...sources) => {
    for (const source of sources) Object.defineProperties(target, Object.getOwnPropertyDescriptors(source));
    return target;
  };

  const MENU_GAP = 8;
  const MENU_MIN_HEIGHT = 240;

  const rowsOf = (catalog) => (Array.isArray(catalog) ? catalog : []);
  const defaultsOf = (catalog) => catalog.filter((row) => row.is_default).map((row) => row.name);
  const differs = (selected, defaults) =>
    selected.length !== defaults.length || defaults.some((name) => !selected.includes(name));
  // Something that can't load stays selected, so it returns once it is fixed, but it never counts as on.
  const countOn = (rows, selected) => rows.filter((row) => row.available && selected.includes(row.name)).length;
  // A plugin's server has its plugin's row above it, so the menu never counts it nor switches it off with the rest.
  const topLevel = (catalog) => catalog.filter((row) => !row.plugin);
  const keptWhenAllOff = (catalog, selected) =>
    selected.filter((name) => catalog.some((row) => row.name === name && (row.plugin || !row.available)));
  // Intersected with the whole catalog, not only what can load, so an outage doesn't drop a server for good.
  const initialSelection = (catalog, selected) =>
    Array.isArray(selected)
      ? catalog.filter((row) => selected.includes(row.name)).map((row) => row.name)
      : defaultsOf(catalog);
  // What can't load loads nothing whatever the switch says, so its row is inert.
  const toggled = (catalog, selected, name) => {
    if (!catalog.some((row) => row.name === name && row.available)) return null;
    return selected.includes(name) ? selected.filter((other) => other !== name) : [...selected, name];
  };
  // Every row the page lists, on or off: the server leaves alone one added since, which the page can't list.
  const switchesOf = (catalog, selected) =>
    Object.fromEntries(catalog.map(({ name }) => [name, selected.includes(name)]));

  // Each kind has a `catalog`, everything the user could load with `is_default` on the `active` ones, and `selected`,
  // the names that are on (`null` means the defaults). A plugin and a server may share a name, so they never mix.
  window.toolsMenu = ({ servers = {}, plugins = {} } = {}) => {
    const mcpCatalog = rowsOf(servers.catalog);
    const pluginCatalog = rowsOf(plugins.catalog);
    return {
      mcpCatalog,
      mcpSelected: initialSelection(mcpCatalog, servers.selected),
      pluginCatalog,
      pluginsSelected: initialSelection(pluginCatalog, plugins.selected),
      toolsQuery: "",
      _unfoldedPlugins: [],
      // Only a selection changed on this page is sent; an untouched one keeps tracking the defaults.
      _mcpTouched: false,
      _pluginsTouched: false,

      isMcpOn(name) {
        return this.mcpSelected.includes(name);
      },

      isPluginOn(name) {
        return this.pluginsSelected.includes(name);
      },

      toggleMcp(name) {
        const selected = toggled(this.mcpCatalog, this.mcpSelected, name);
        if (!selected) return;
        this.mcpSelected = selected;
        this._mcpTouched = true;
      },

      togglePlugin(name) {
        const selected = toggled(this.pluginCatalog, this.pluginsSelected, name);
        if (!selected) return;
        this.pluginsSelected = selected;
        this._pluginsTouched = true;
      },

      // A plugin that is off keeps its servers' switches, and shows them as they were once it is on again.
      showsPluginServers(name) {
        return this._unfoldedPlugins.includes(name) || this.isFoundByServer(name);
      },

      togglePluginServers(name) {
        const shown = this._unfoldedPlugins;
        this._unfoldedPlugins = shown.includes(name) ? shown.filter((other) => other !== name) : [...shown, name];
      },

      canTogglePluginServers(name) {
        return this.isPluginOn(name) && !this.isFoundByServer(name);
      },

      pluginServersLabel(name) {
        const isShown = this.isPluginOn(name) && this.showsPluginServers(name);
        const label = isShown ? gettext("Hide %(plugin)s’s MCP servers") : gettext("Show %(plugin)s’s MCP servers");
        return interpolate(label, { plugin: name }, true);
      },

      get mcpSwitches() {
        return switchesOf(this.mcpCatalog, this.mcpSelected);
      },

      get pluginSwitches() {
        return switchesOf(this.pluginCatalog, this.pluginsSelected);
      },

      /** The request's fields for the switches touched on this page. */
      toolsRequest() {
        return {
          ...(this._mcpTouched ? { mcp_servers: this.mcpSwitches } : {}),
          ...(this._pluginsTouched ? { plugins: this.pluginSwitches } : {}),
        };
      },

      // The deviation from the defaults the server stores as overrides; drives the trigger's dot.
      get toolsDirty() {
        return (
          differs(this.mcpSelected, defaultsOf(this.mcpCatalog)) ||
          differs(this.pluginsSelected, defaultsOf(this.pluginCatalog))
        );
      },

      // Keeps what can't load, which has no switch to turn it back on.
      switchAllToolsOff() {
        this.mcpSelected = keptWhenAllOff(this.mcpCatalog, this.mcpSelected);
        this.pluginsSelected = keptWhenAllOff(this.pluginCatalog, this.pluginsSelected);
        this._mcpTouched = this._pluginsTouched = true;
      },

      // Back to the `active` rows: an `on-demand` one is opt-in, so reset turns it back off.
      resetTools() {
        this.mcpSelected = defaultsOf(this.mcpCatalog);
        this.pluginsSelected = defaultsOf(this.pluginCatalog);
        this._mcpTouched = this._pluginsTouched = true;
      },

      get toolsOnCount() {
        return countOn(topLevel(this.mcpCatalog), this.mcpSelected) + countOn(this.pluginCatalog, this.pluginsSelected);
      },

      toolsTriggerLabel() {
        const count = this.toolsOnCount;
        const label = this.toolsDirty
          ? ngettext(
              "Tools, %(count)s on, changed from the defaults",
              "Tools, %(count)s on, changed from the defaults",
              count,
            )
          : ngettext("Tools, %(count)s on", "Tools, %(count)s on", count);
        return interpolateCounts(label, { count });
      },

      toolsGroupOnCount(isDefault) {
        const inGroup = (row) => row.is_default === isDefault;
        return (
          countOn(topLevel(this.mcpCatalog).filter(inGroup), this.mcpSelected) +
          countOn(this.pluginCatalog.filter(inGroup), this.pluginsSelected)
        );
      },

      toolsGroupCountLabel(isDefault, total) {
        const on = this.toolsGroupOnCount(isDefault);
        const label = npgettext("tools", "%(on)s of %(total)s on", "%(on)s of %(total)s on", on);
        return interpolateCounts(label, { on, total });
      },

      toolMatches(name) {
        return name.toLowerCase().includes(this.toolsQuery.trim().toLowerCase());
      },

      /** Whether the filter finds one of the plugin's servers, which then show unfolded. */
      isFoundByServer(name) {
        if (!this.toolsQuery.trim()) return false;
        return this.mcpCatalog.some((row) => row.plugin === name && this.toolMatches(row.label));
      },

      pluginMatches(name) {
        return this.toolMatches(name) || this.isFoundByServer(name);
      },

      pluginServerMatches(plugin, label) {
        return this.toolMatches(plugin) || this.toolMatches(label);
      },

      // The menu lists a server that can't load, but no plugin that loads nothing.
      toolsGroupMatches(isDefault) {
        const inGroup = (row) => row.is_default === isDefault;
        return (
          topLevel(this.mcpCatalog).some((row) => inGroup(row) && this.toolMatches(row.name)) ||
          this.pluginCatalog.some((row) => row.available && inGroup(row) && this.pluginMatches(row.name))
        );
      },

      // Not while filtering: it would switch off rows the filter hides.
      get toolsCanClear() {
        return this.toolsOnCount > 0 && !this.toolsQuery.trim();
      },

      toggleToolsMenu() {
        this.toggleSheet("tools");
        if (this.sheet !== "tools") return;
        this.toolsQuery = "";
        this._fitToolsMenu();
        this.$nextTick(() => {
          const { toolsFilter, toolsMenu } = this.$refs;
          // A touch keyboard would cover the list the person opened.
          const typesAtOnce = toolsFilter && window.matchMedia("(pointer: fine)").matches;
          (typesAtOnce ? toolsFilter : toolsMenu).focus();
          toolsMenu.scrollIntoView({ block: "nearest" });
        });
      },

      // The way out that hands focus back; a click outside keeps it where the person clicked.
      closeToolsMenu() {
        if (this.sheet !== "tools") return;
        this.closeSheet();
        this.$refs.toolsTrigger.focus();
      },

      // The popover grows upwards from a composer that sits mid-page on the schedule page.
      _fitToolsMenu() {
        const { toolsTrigger, toolsMenu } = this.$refs;
        const ceiling = toolsTrigger.closest("main").getBoundingClientRect().top;
        const composer = toolsTrigger.closest(".chat-composer").getBoundingClientRect().top;
        const room = Math.max(composer - ceiling - 2 * MENU_GAP, MENU_MIN_HEIGHT);
        toolsMenu.style.setProperty("--tools-menu-room", `${room}px`);
      },
    };
  };
})();
