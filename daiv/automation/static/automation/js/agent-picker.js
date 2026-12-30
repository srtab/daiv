/**
 * The model picker (`_agent_picker.html`): its trigger, its menu and the two hidden inputs it fills.
 *
 * `AgentPicker.config` (automation/picker/context.py) is the first argument; the template adds `inChat` and
 * `closedEvent`. `spec` and `effort` are the person's own picks and stay empty while the default serves, so an
 * untouched picker submits nothing. `follow()` keeps the default in step with the page's repositories.
 *
 * It tells its page what it shows with `daiv:agent-changed` on `window` ({model, thinking_level, label, level}), once
 * at the start and on every change, and with `closedEvent`, bubbling, each time the menu closes.
 */
(() => {
  const SHORT_LIST = 4;
  const SMALL_CATALOG = 8;
  const MENU_GAP = 8;
  const MENU_MIN_HEIGHT = 240;

  // Shared by every picker on the page.
  let catalogRequest = null;
  const repositoryDefaults = new Map();

  const fetchJson = async (url) => {
    const response = await fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  };

  const loadCatalog = (url) => {
    catalogRequest ??= fetchJson(url).then(({ catalog }) => catalog).catch((err) => {
      catalogRequest = null;
      throw err;
    });
    return catalogRequest;
  };

  const loadRepositoryDefault = (url, repo) => {
    if (!repositoryDefaults.has(repo)) {
      const request = fetchJson(`${url}?repo=${encodeURIComponent(repo)}`).catch((err) => {
        repositoryDefaults.delete(repo);
        throw err;
      });
      repositoryDefaults.set(repo, request);
    }
    return repositoryDefaults.get(repo);
  };

  const fill = (text, values) => interpolate(text, values, true);
  const LABELS = {
    sources: {
      repository: gettext("Repository default"),
      site: gettext("Site default"),
      each: gettext("Each repository’s default"),
      account: gettext("Account default"),
      use: gettext("Use default"),
    },
    setInRepository: gettext("Set in %(repo)s’s .daiv.yml"),
    setByAdmin: gettext("Set by your admin"),
    pick: gettext("Pick a model"),
    perRepository: gettext("Per repository"),
    trigger: gettext("Model, %(name)s"),
    triggerWithLevel: gettext("Model, %(name)s, %(level)s effort"),
    searchLoading: gettext("Search models…"),
    recent: gettext("Recent"),
    defaultLevel: gettext("Default: %(level)s"),
    defaultLevelPerRepository: gettext("Default: per repository"),
    exact: gettext("Use “%(text)s” as an exact name"),
    exactOn: gettext("Use “%(text)s” on:"),
    noMatch: gettext("No model matches “%(text)s”."),
    noMatchExactOn: gettext("No model matches “%(text)s”. Use it as an exact name on:"),
    catalogFailed: gettext("Couldn’t load the models."),
    providerFailed: gettext("Couldn’t load %(provider)s’s models."),
    noneReported: gettext("No models reported"),
    unavailable: gettext("%(model)s on %(provider)s is no longer available. Pick another."),
    unavailableModel: gettext("%(model)s is no longer available. Pick another."),
    repositoryUnavailable: gettext("%(repo)s uses %(model)s on %(provider)s, which is not available. Pick another."),
    repositoryUnavailableModel: gettext("%(repo)s uses %(model)s, which is not available. Pick another."),
    pickFirst: gettext("Pick a model first. This site has no default."),
  };
  const normalize = (text) => text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const shortName = (spec) => spec.slice(spec.indexOf(":") + 1).split("/").pop();

  // A size ("27b") or a date ("20251001", "2025-10-01") is no version.
  const version = (name) => {
    const found = name.replace(/\d+(\.\d+)?[bmt]\b|\d{4,}(-\d\d)*/g, "").match(/\d+(?:[.-]\d+)*/)?.[0] || "0";
    return found.split(/[.-]/).map(Number).filter((part) => part < 1000);
  };

  const compareModels = (a, b) => {
    const left = version(a.name);
    const right = version(b.name);
    const byVersion = Array.from({ length: Math.max(left.length, right.length) }, (_, i) => (right[i] ?? -1) - (left[i] ?? -1));
    return a.org.localeCompare(b.org) || byVersion.find(Boolean) || a.name.length - b.name.length || a.name.localeCompare(b.name);
  };

  // Frozen, so Alpine doesn't wrap hundreds of rows in proxies.
  const modelRow = (slug, provider, id) => {
    const cut = id.lastIndexOf("/") + 1;
    return Object.freeze({
      spec: `${slug}:${id}`,
      provider,
      org: id.slice(0, cut),
      name: id.slice(cut),
      title: `${provider} · ${id}`,
      words: normalize(`${provider} ${slug} ${id}`),
    });
  };

  document.addEventListener("alpine:init", () => {
    Alpine.data("agentPicker", (config, { inChat = false, closedEvent = "" } = {}) => ({
      providers: config.providers,
      labels: LABELS,
      levels: config.levels,
      spec: config.model,
      effort: config.thinkingLevel,
      // The pick no run can use any more; another one, or the default, is fine.
      staleSpec: config.stale ? config.model : "",
      base: config.default,
      checking: false,
      repo: "",
      open: false,
      query: "",
      browse: false,
      exact: false,
      asked: false,
      active: -1,
      // One group of rows per provider, or null until the catalog arrives.
      catalog: null,
      loading: false,
      failed: false,
      _announceOpen: null,
      _gate: null,

      init() {
        this._announceOpen = surfaceGroup.join(() => this.close());
        if (config.required) {
          this._gate = new AbortController();
          this.$root.closest("form")?.addEventListener("submit", (event) => this.gateSubmit(event), {
            // Ahead of the page's own submit handler.
            capture: true,
            signal: this._gate.signal,
          });
        }
      },

      destroy() {
        this._gate?.abort();
      },

      get stale() {
        return Boolean(this.spec) && this.spec === this.staleSpec;
      },

      // ---------- The default ----------

      // `repos` are the page's repositories: one is asked for its own default, several can differ.
      async follow(repos) {
        const ids = [...new Set(repos.map(({ repo_id: id }) => id).filter(Boolean))];
        const repo = ids.length === 1 ? ids[0] : "";
        this.repo = repo;
        this.checking = Boolean(repo);
        if (!repo) {
          this.base = ids.length ? { source: "each", model: "", provider: "", thinking_level: "", usable: true } : config.default;
          return;
        }
        let found;
        try {
          found = await loadRepositoryDefault(config.defaultUrl, repo);
        } catch (err) {
          console.error("agent picker: couldn't read the default of", repo, err);
          found = { source: "repository", model: "", provider: "", thinking_level: "", usable: true };
        }
        if (this.repo !== repo) return;
        this.base = found;
        this.checking = false;
      },

      // A service account's own model and level each come ahead of the repository's.
      get default() {
        const { account } = config;
        if (!account) return this.base;
        return { ...(account.model ? account : this.base), thinking_level: account.thinking_level || this.base.thinking_level };
      },

      get defaultRow() {
        const { source, model, name, option } = this.default;
        if (!source) return null;
        const titles = { repository: model && fill(this.labels.setInRepository, { repo: this.repo }), site: this.labels.setByAdmin };
        return {
          key: "default",
          spec: "",
          name: option || this.labels.sources[source],
          title: titles[source] || "",
          aside: option ? "" : name || (model ? shortName(model) : ""),
          picked: !this.spec,
        };
      },

      get isOff() {
        return Boolean(config.off) && this.spec === config.off.spec;
      },

      // The rows ahead of any model: the default, and Off where the field can go without a model.
      get fixedRows() {
        const off = config.off && { ...config.off, key: "off", picked: this.isOff };
        return [this.defaultRow, off].filter(Boolean);
      },

      // ---------- The trigger ----------

      get name() {
        if (this.isOff) return config.off.name;
        if (this.spec) return shortName(this.spec);
        const { source, model, name, label } = this.default;
        if (label || name) return label || name;
        if (model) return shortName(model);
        if (source === "each") return this.labels.perRepository;
        return source === "repository" ? this.labels.sources.repository : this.labels.pick;
      },

      get level() {
        return this.effort || this.default.thinking_level;
      },

      levelName(level) {
        return this.levels.find(([value]) => value === level)?.[1] || "";
      },

      get triggerLabel() {
        const level = this.levelName(this.level);
        return fill(level ? this.labels.triggerWithLevel : this.labels.trigger, { name: this.name, level });
      },

      get isUnavailable() {
        return this.stale || (!this.spec && !this.default.usable);
      },

      get notice() {
        if (this.asked && this.needsPick) return this.labels.pickFirst;
        if (!this.isUnavailable) return "";
        const { labels } = this;
        const shown = this.spec ? { model: this.spec } : this.default;
        const provider = shown.provider || this._provider(shown.model);
        const [named, unnamed] = shown.source === "repository"
          ? [labels.repositoryUnavailable, labels.repositoryUnavailableModel]
          : [labels.unavailable, labels.unavailableModel];
        return fill(provider ? named : unnamed, { repo: this.repo, model: shortName(shown.model), provider });
      },

      // Not while the repository is being checked: the server has the last word then.
      get needsPick() {
        return !this.spec && !this.default.source && !this.checking;
      },

      gateSubmit(event) {
        if (!this.needsPick) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        this.asked = true;
        if (!this.open) this.show();
      },

      announce() {
        const detail = { model: this.spec, thinking_level: this.effort, label: this.name, level: this.levelName(this.level) };
        this.$nextTick(() => window.dispatchEvent(new CustomEvent("daiv:agent-changed", { detail })));
      },

      // ---------- The catalog ----------

      async load({ again = false } = {}) {
        if (this.loading || (this.catalog && !again)) return;
        if (again) catalogRequest = null;
        this.loading = true;
        this.failed = false;
        try {
          const catalog = await loadCatalog(config.catalogUrl);
          this.catalog = this.providers.map(({ slug, label }) => {
            const { models = [], error = null } = catalog[slug] || {};
            return Object.freeze({
              slug,
              label,
              failed: Boolean(error),
              rows: models.map((id) => modelRow(slug, label, id)).sort(compareModels),
            });
          });
        } catch (err) {
          this.failed = true;
          console.error("agent picker: couldn't load the models", err);
        }
        this.loading = false;
        if (this.open && (this.typed || this.showsAll)) this.settle();
      },

      get models() {
        return (this.catalog || []).flatMap(({ rows }) => rows);
      },

      _provider(spec) {
        const [slug, model] = spec.split(":", 2);
        if (model === undefined) return "";
        if (spec === config.model && config.modelProvider) return config.modelProvider;
        return this.providers.find((provider) => provider.slug === slug)?.label || slug;
      },

      _row(spec) {
        return modelRow(spec.slice(0, spec.indexOf(":")), this._provider(spec), spec.slice(spec.indexOf(":") + 1));
      },

      // ---------- The list ----------

      get typed() {
        return this.query.trim();
      },

      get recent() {
        const gone = this.stale ? this.spec : "";
        return config.recent.filter((spec) => spec !== gone && spec !== this.default.model).slice(0, SHORT_LIST);
      },

      get canShorten() {
        return this.recent.length > 0 && (!this.catalog || this.models.length > SMALL_CATALOG);
      },

      get showsAll() {
        return this.browse || !this.canShorten;
      },

      get shortRows() {
        const listed = !this.spec || this.isOff || this.stale || this.recent.includes(this.spec);
        const picked = listed ? [] : [this.spec];
        return [...picked, ...this.recent].map((spec) => this._row(spec));
      },

      get groups() {
        if (this.typed) return this._number(this._searchGroups());
        const { fixedRows } = this;
        if (!this.showsAll) {
          const rows = this.shortRows.map((row) => this._option(row, { aside: row.provider }));
          return this._number([{ key: ":short", rows: [...fixedRows, ...rows] }]);
        }
        const groups = fixedRows.length ? [{ key: ":default", rows: fixedRows }] : [];
        if (!this.catalog) return this._number([...groups, this._catalogGroup()]);
        return this._number([
          ...groups,
          ...this.catalog.map((provider) =>
            provider.failed
              ? this._failedGroup(provider)
              : {
                  key: provider.slug,
                  label: provider.label,
                  count: provider.rows.length || "",
                  note: provider.rows.length ? "" : this.labels.noneReported,
                  rows: provider.rows.map((row) => this._option(row)),
                },
          ),
        ]);
      },

      _option(row, { aside = "" } = {}) {
        const isDefault = !aside && this.default.source !== "use" && row.spec === this.default.model;
        return { ...row, key: row.spec, aside, isDefault, picked: row.spec === this.spec };
      },

      _number(groups) {
        let index = 0;
        return groups.map((group) => ({ ...group, rows: (group.rows || []).map((row) => ({ ...row, index: index++ })) }));
      },

      _catalogGroup() {
        return this.failed ? { key: ":catalog", warning: this.labels.catalogFailed } : { key: ":catalog", loading: true };
      },

      _failedGroup({ slug, label }) {
        const state = this.loading ? { loading: true } : { warning: fill(this.labels.providerFailed, { provider: label }) };
        return { key: slug, label, count: "", ...state };
      },

      _searchGroups() {
        const { typed, labels } = this;
        if (this.exact) return [this._exactGroup(labels.exactOn)];
        if (!this.catalog && !this.failed) return [this._catalogGroup()];

        const terms = typed.split(/\s+/).map(normalize).filter(Boolean);
        const phrase = terms.join("-");
        const matches = ({ words }) => terms.every((term) => words.includes(term));
        const recent = this.shortRows.filter(matches);
        const shown = new Set(recent.map(({ spec }) => spec));
        const results = [];
        if (recent.length) {
          const rows = recent.map((row) => this._option(row, { aside: row.provider }));
          results.push({ key: ":recent", label: labels.recent, count: "", results: true, rows });
        }
        for (const { slug, label, rows } of this.catalog || []) {
          const found = rows
            .filter((row) => matches(row) && !shown.has(row.spec))
            .sort((a, b) => b.words.includes(phrase) - a.words.includes(phrase));
          if (found.length) {
            results.push({ key: slug, label, count: found.length, results: true, rows: found.map((row) => this._option(row)) });
          }
        }
        const failures = this.catalog
          ? this.catalog.filter(({ failed }) => failed).map((provider) => ({ ...this._failedGroup(provider), key: `:failed-${provider.slug}` }))
          : [this._catalogGroup()];
        return [...results, ...this._exactNameGroups(results.length > 0), ...failures];
      },

      // Text no model is named exactly can still be one, on the provider the person types or picks.
      _exactNameGroups(found) {
        const { typed, labels } = this;
        const noMatch = fill(labels.noMatch, { text: typed });
        if (/\s/.test(typed)) return found ? [] : [{ key: ":none", note: noMatch }];
        if (this.models.some(({ spec, org, name }) => [name, org + name, spec].includes(typed))) return [];
        const named = this.providers.find(({ slug }) => typed.startsWith(`${slug}:`) && typed.length > slug.length + 1);
        const only = this.providers.length === 1 ? this.providers[0] : null;
        const spec = named ? typed : only && `${only.slug}:${typed}`;
        if (!found && !spec) return [this._exactGroup(labels.noMatchExactOn)];
        const row = { key: "exact", spec, name: fill(labels.exact, { text: typed }), quiet: true, asksProvider: !spec };
        return [{ key: ":exact", note: found ? "" : noMatch, rows: [row] }];
      },

      _exactGroup(note) {
        const rows = this.providers.map(({ slug, label }) => ({ key: slug, spec: `${slug}:${this.typed}`, name: label, title: `${slug}:${this.typed}` }));
        return { key: ":exact", note: fill(note, { text: this.typed }), rows };
      },

      get searchPlaceholder() {
        if (!this.catalog) return this.labels.searchLoading;
        const count = this.models.length;
        return interpolateCounts(ngettext("Search %(count)s model…", "Search %(count)s models…", count), { count });
      },

      // ---------- Moving and picking ----------

      get rows() {
        return this.groups.flatMap(({ rows }) => rows);
      },

      search() {
        this.exact = false;
        this.settle();
      },

      // The highlight goes to the first result, or to the picked row, which the full list also scrolls to.
      settle() {
        const { groups } = this;
        if (this.typed) this.active = groups[0]?.results ? 0 : -1;
        else this.active = groups.flatMap(({ rows }) => rows).findIndex(({ picked }) => picked);
        this.$nextTick(() => {
          const { list } = this.$refs;
          if (!list) return;
          const row = this.showsAll && !this.typed ? this._rowElement() : null;
          list.scrollTop = row ? row.offsetTop - (list.clientHeight - row.offsetHeight) / 2 : 0;
        });
      },

      _rowElement() {
        return this.$refs.list?.querySelector(`[data-index="${this.active}"]`);
      },

      move(step) {
        const { length } = this.rows;
        if (!length) return;
        const from = this.active < 0 && step < 0 ? 0 : this.active;
        this.active = (from + step + length) % length;
        this.$nextTick(() => this._rowElement()?.scrollIntoView({ block: "nearest" }));
      },

      pickActive() {
        const row = this.rows[this.active];
        if (row) this.pick(row);
      },

      pick(row) {
        if (row.asksProvider) {
          this.exact = true;
          this.settle();
          return;
        }
        this.setSelection(row.spec, this.effort);
        this.hide();
      },

      setSelection(spec, effort) {
        this.spec = spec;
        this.effort = effort;
      },

      jump(slug) {
        const { list } = this.$refs;
        list.scrollTop = list.querySelector(`[data-group="${CSS.escape(slug)}"]`).offsetTop;
      },

      toggleAll() {
        this.browse = !this.browse;
        this.settle();
      },

      // ---------- The thinking level ----------

      // In the chat the level that will run is the checked one; elsewhere only a picked one is.
      get checkedLevel() {
        return inChat ? this.level : this.effort;
      },

      get defaultLevelText() {
        const { source, thinking_level: level } = this.default;
        if (level) return fill(this.labels.defaultLevel, { level: this.levelName(level) });
        return source === "each" || config.levelVaries ? this.labels.defaultLevelPerRepository : "";
      },

      isLevelTabStop(level) {
        return level === (this.checkedLevel || this.levels[0][0]);
      },

      moveLevel(step, { currentTarget: group }) {
        const at = this.levels.findIndex(([level]) => level === this.checkedLevel);
        const next = at < 0 ? 0 : (at + step + this.levels.length) % this.levels.length;
        this.effort = this.levels[next][0];
        group.querySelectorAll("[role=radio]")[next]?.focus();
      },

      // ---------- Opening and closing ----------

      toggle() {
        if (this.open) this.hide();
        else this.show();
      },

      show() {
        this.query = "";
        this.browse = false;
        this.exact = false;
        this.open = true;
        this._announceOpen();
        this.load();
        this.settle();
        if (inChat) this._fit();
        this.$nextTick(() => {
          const { search, menu } = this.$refs;
          // A touch keyboard would cover the list the person opened.
          const typesAtOnce = search && window.matchMedia("(pointer: fine)").matches;
          (typesAtOnce ? search : menu).focus({ preventScroll: true });
          menu.scrollIntoView({ block: "nearest" });
        });
      },

      close() {
        if (!this.open) return;
        this.open = false;
        this.asked = false;
        if (closedEvent) this.$dispatch(closedEvent, { model: this.spec, thinking_level: this.effort });
      },

      // The way out that hands focus back; a click outside keeps it where the person clicked.
      hide() {
        if (!this.open) return;
        this.close();
        this.$refs.trigger.focus();
      },

      // In the chat the popover grows upwards, so only the room above the composer is free.
      _fit() {
        const { trigger, menu } = this.$refs;
        const ceiling = trigger.closest("main").getBoundingClientRect().top;
        const composer = trigger.closest(".chat-composer").getBoundingClientRect().top;
        menu.style.setProperty("--model-menu-room", `${Math.max(composer - ceiling - 2 * MENU_GAP, MENU_MIN_HEIGHT)}px`);
      },
    }));
  });
})();
