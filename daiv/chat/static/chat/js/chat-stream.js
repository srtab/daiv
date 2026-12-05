(() => {
  const AGUI = {
    RUN_STARTED: "RUN_STARTED",
    RUN_FINISHED: "RUN_FINISHED",
    RUN_ERROR: "RUN_ERROR",
    TEXT_MESSAGE_START: "TEXT_MESSAGE_START",
    TEXT_MESSAGE_CONTENT: "TEXT_MESSAGE_CONTENT",
    TEXT_MESSAGE_END: "TEXT_MESSAGE_END",
    TEXT_MESSAGE_CHUNK: "TEXT_MESSAGE_CHUNK",
    TOOL_CALL_START: "TOOL_CALL_START",
    TOOL_CALL_ARGS: "TOOL_CALL_ARGS",
    TOOL_CALL_END: "TOOL_CALL_END",
    TOOL_CALL_RESULT: "TOOL_CALL_RESULT",
    REASONING_START: "REASONING_START",
    REASONING_MESSAGE_CONTENT: "REASONING_MESSAGE_CONTENT",
    REASONING_END: "REASONING_END",
    STATE_SNAPSHOT: "STATE_SNAPSHOT",
    CUSTOM: "CUSTOM",
  };

  // Normalize a raw GitState.merge_request snapshot (snake_case Pydantic dump)
  // into the shape the composer pill expects. Mirrors server-side
  // ``sessions.repo_state.mr_to_payload`` — keep both in sync.
  const normalizeStateMr = (raw) => {
    if (!raw || typeof raw !== "object") return null;
    return {
      id: raw.merge_request_id ?? null,
      url: raw.web_url ?? null,
      title: raw.title ?? null,
      draft: Boolean(raw.draft),
      source_branch: raw.source_branch ?? null,
      target_branch: raw.target_branch ?? null,
      working_branch: (raw.from_fork ? raw.target_branch : raw.source_branch) ?? null,
    };
  };

  const PUBLISH_RESULT_EVENT = "daiv_publish_result";
  const TOOL_MEDIA_EVENT = "daiv_tool_media";

  // Structured-response tools of the diff_to_metadata subagents: their lifecycle only names the
  // working line's phase; the raw JSON never surfaces as a tool card.
  const PUBLISH_PHASE_TOOLS = {
    PullRequestMetadata: "publish_creating",
    CommitMetadata: "publish_committing",
  };

  const publishEntry = (value, labels) => {
    const v = value || {};
    return {
      status: v.status,
      repository: v.repository ?? "",
      sibling: Boolean(v.sibling),
      merge_request_title: v.merge_request_title ?? "",
      merge_request_iid: v.merge_request_iid ?? null,
      merge_request_web_url: v.merge_request_web_url ?? "",
      lines_added: v.lines_added ?? null,
      lines_removed: v.lines_removed ?? null,
      error: v.error_kind ? labels.t(`publish_error_${v.error_kind}`) : "",
    };
  };

  // Reads a Django ``json_script`` payload. Returns `fallback` when the element is
  // absent or its content isn't valid JSON, so a missing block degrades rather than
  // taking the whole component down at init.
  const loadJSONScript = (id, fallback) => {
    const el = document.getElementById(id);
    if (!el) return fallback;
    try {
      return JSON.parse(el.textContent);
    } catch (err) {
      console.error("chat: failed to parse %s", id, err);
      return fallback;
    }
  };

  const loadInitialMergeRequest = () => {
    const v = loadJSONScript("chat-initial-merge-request", null);
    return v && typeof v === "object" ? v : null;
  };

  // ``{lines_added, lines_removed, files_changed}`` as the publisher measured it — never
  // summed client-side from edit tool calls, which double-counts repeat edits and scores
  // bash-driven changes as zero.
  const normalizeDiffStats = (raw) => {
    if (!raw || typeof raw !== "object") return null;
    const added = Number(raw.lines_added);
    const removed = Number(raw.lines_removed);
    if (!Number.isFinite(added) || !Number.isFinite(removed)) return null;
    return { added, removed };
  };

  const loadInitialDiffStats = () => normalizeDiffStats(loadJSONScript("chat-initial-diff-stats", null));

  // Tools whose args directly name a file the agent *modified*. Read-only tools
  // (read_file, grep, glob, ls) and search patterns don't qualify — they're
  // noise in the "files touched" rail. Bash-driven mutations (rm, mv, scripts,
  // find -delete, …) are folded in from the bash tool's `files_changed` result.
  const PATH_TOOLS = new Set(["write_file", "edit_file"]);

  // Where this is missing, `autosize()` polyfills growth and the `:placeholder-shown`
  // floor in input.css covers the empty box, whose wrapped placeholder JS can't measure.
  const NATIVE_FIELD_SIZING = CSS.supports("field-sizing", "content");

  const scrollBehavior = () => (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth");

  const uuid = () => crypto.randomUUID();

  const HTTP_ERROR_MESSAGES = {
    403: "You don't have access to this conversation.",
    404: "Conversation not found.",
    409: "Another run is already in progress for this thread. Wait for it to finish, or try again.",
  };

  const formatHttpError = async (resp) => {
    const friendly = HTTP_ERROR_MESSAGES[resp.status];
    if (friendly) return friendly;
    try {
      const data = await resp.clone().json();
      if (data?.detail) return data.detail;
    } catch {
      /* fall through */
    }
    return `Request failed (status ${resp.status}). Please retry.`;
  };

  const loadInitialTurns = () => loadJSONScript("chat-initial-turns", []);

  // Every MCP server this user could load, one row per server, `is_default` marking the
  // ``active`` ones. Rows the health check already knows are broken carry
  // `available: false`: they stay in the selection (so the thread keeps them once the
  // outage is fixed) but their switch is inert.
  const loadMcpCatalog = () => {
    const rows = loadJSONScript("chat-mcp-servers", []);
    return Array.isArray(rows) ? rows : [];
  };

  // The thread's stored overrides, already resolved against the live pool server-side.
  const loadMcpSelection = () => {
    const stored = loadJSONScript("chat-mcp-selected", null);
    return Array.isArray(stored) ? stored.filter((n) => typeof n === "string") : null;
  };

  // Menu-while-token form of the backend bare-command parser (slash_commands/parser.py):
  // a space or newline after the token breaks the match and closes the menu.
  const SLASH_TOKEN_RE = /^\s*\/([a-z0-9-]*)$/;

  // Shape-filtered like loadMcpSelection: a row without a name would throw inside the
  // getters the menu, its $watch and its x-for all read, rather than degrade to no menu.
  const loadSlashCatalog = () => {
    const rows = loadJSONScript("chat-slash-commands", []);
    if (!Array.isArray(rows)) return [];
    return rows.filter((row) => row && typeof row.name === "string");
  };

  // English fallbacks for the fragments the composer assembles counts from. The page
  // passes translated ones through ``chat({labels: …})``; these only apply if it doesn't.
  const DEFAULT_LABELS = {
    file: "file",
    files: "files",
    allDone: "All steps done",
    stopped: "Stopped",
    stoppedAt: "Stopped at: {step}",
    filesChanged: "Files changed",
    tool: "tool",
    tools: "tools",
    filteredTo: "filtered to",
    notSynced: "not synced yet",
    // Context meter + spend. BRACE placeholders only, and no literal "%" in a msgid —
    // the sign travels inside a placeholder value ({percent} arrives as "42%").
    ariaContext: "Context: {percent} of {window} used",
    ariaContextNoWindow: "Context: {count} tokens used",
    headroomOk: "Plenty of room",
    headroomWarn: "Getting full — consider a new session",
    headroomDanger: "Nearly full — start a new session",
    headroomOver: "Over the window — the next request may be rejected",
    turns: "{count} turns",
    unrecorded: "{count} turns with unrecorded usage",
    cached: "cached",
    output: "output",
    waiting: "Waiting in queue",
    autoResolved: "Auto · {name}",
  };

  const formatBraces = (template, values) => window.TranscriptLabels.fill(template, values);

  const PAGE_LANG = (typeof document !== "undefined" && document.documentElement?.lang) || undefined;
  const COMPACT_FORMAT = new Intl.NumberFormat(PAGE_LANG, { notation: "compact", maximumFractionDigits: 1 });
  const EXACT_FORMAT = new Intl.NumberFormat(PAGE_LANG);
  const compactNumber = (n) => COMPACT_FORMAT.format(n);
  const exactNumber = (n) => EXACT_FORMAT.format(n);
  const formatCost = (raw) => {
    if (raw == null) return null;
    const n = Number(raw);
    if (!Number.isFinite(n)) return null;
    if (n > 0 && n < 0.01) return "<$0.01";
    return "$" + n.toFixed(2);
  };

  // The last main-model call's usage, as ``context_usage_payload`` shaped it. Shape-filtered
  // like the json_script loaders: a malformed frame degrades to "meter unchanged".
  const normalizeContextUsage = (raw) => {
    if (!raw || typeof raw !== "object") return null;
    const used = Number(raw.used_tokens);
    if (!Number.isFinite(used) || used < 0) return null;
    const windowTokens = Number(raw.window_tokens);
    return {
      usedTokens: used,
      outputTokens: Number(raw.output_tokens) || 0,
      cachedTokens: Number(raw.cached_tokens) || 0,
      windowTokens: Number.isFinite(windowTokens) && windowTokens > 0 ? windowTokens : null,
    };
  };

  const loadInitialContextUsage = () => normalizeContextUsage(loadJSONScript("chat-context-usage", null));

  const normalizeSpend = (raw) => (raw && typeof raw === "object" && Number(raw.turns) > 0 ? raw : null);
  const loadInitialSpend = () => normalizeSpend(loadJSONScript("chat-session-spend", null));

  // The transcript getters below re-derive from `turns` on every read, and parsing the
  // JSON payloads off each segment is what made that expensive. Memoized per segment, on
  // the source string as well — `args` grows delta by delta while a call streams, and a
  // result lands whole later — so a payload is parsed once per value it ever holds.
  // `field` is bound here rather than passed per call: the segment and the string it holds
  // can then never be mis-paired at a call site.
  const memoizePayload = (field, parse) => {
    const cache = new WeakMap();
    return (seg) => {
      const src = seg[field];
      const hit = cache.get(seg);
      if (hit && hit.src === src) return hit.value;
      const value = parse(src);
      cache.set(seg, { src, value });
      return value;
    };
  };

  const pickPath = memoizePayload("args", (argsStr) => {
    try {
      const args = JSON.parse(argsStr);
      if (!args || typeof args !== "object") return null;
      return args.path ?? args.file_path ?? null;
    } catch {
      return null;
    }
  });

  const bashFilesChanged = memoizePayload(
    "result",
    (resultStr) => (window.parseBashSuccess ? window.parseBashSuccess(resultStr) : null)?.files_changed ?? [],
  );

  const argsArray = (key) =>
    memoizePayload("args", (argsStr) => {
      try {
        const args = JSON.parse(argsStr || "{}");
        return Array.isArray(args[key]) ? args[key] : [];
      } catch {
        return [];
      }
    });

  const parseTodos = argsArray("todos");

  const artifactPayload = memoizePayload("result", (result) => window.parseArtifactResult(result));

  const ASK_USER_QUESTION = "ask_user_question";
  // Mirrors automation.agent.questions.QUESTION_DELIVERED; a Python test pins the two together.
  const QUESTION_DELIVERED = "Question delivered to the user. This turn is over; their answer arrives as the next user message.";

  const parseQuestions = argsArray("questions");
  // Mirror automation.agent.questions.NO_PREFERENCE / SKIP_ANSWER; a Python test pins them together.
  const NO_PREFERENCE = "No preference";
  const SKIP_ANSWER = "Skip these questions — use your best judgment and state the assumptions you made.";
  const MULTI_ANSWER_SEP = ", ";
  const answerPrefix = (question) => `**${question.header}** — `;

  // Only consider write_todos calls from the current ask. Walking backwards and bailing at
  // the most recent user turn clears the rail on follow-up, so stale "all complete" lists
  // from a finished run don't linger.
  const findLatestTodos = (turns) => {
    for (let i = turns.length - 1; i >= 0; i--) {
      const turn = turns[i];
      if (turn.role === "run_status") continue;
      if (turn.role === "user") return [];
      const segments = turn.segments ?? [];
      for (let j = segments.length - 1; j >= 0; j--) {
        const s = segments[j];
        if (s.type === "tool_call" && s.name === "write_todos") return parseTodos(s);
      }
    }
    return [];
  };

  // One walk for three outputs. `files`: each file written, most-recent first ({ path, op, fromPath?, segmentId }).
  // `artifacts`: the last publish result per artifact id. `screenshots`: kept images shown to the user ({ url, segmentId }).
  const collectOutputs = (turns) => {
    const files = new Map();
    const artifacts = new Map();
    const screenshots = [];
    const record = (path, op, seg, extra = {}) => {
      if (!path) return;
      files.set(path, { path, op, segmentId: `tool-${seg.id}`, ...extra });
    };
    for (const t of turns) {
      if (t.role === "run_status") continue;
      for (const seg of t.segments ?? []) {
        if (seg.type !== "tool_call") continue;
        for (const url of window.shownMedia(seg).map(window.storedImageUrl).filter(Boolean)) {
          screenshots.push({ url, segmentId: `tool-${seg.id}` });
        }
        if (seg.name === "publish_artifact") {
          const payload = artifactPayload(seg);
          if (payload?.id) artifacts.set(payload.id, payload);
        } else if (PATH_TOOLS.has(seg.name)) {
          record(pickPath(seg), seg.name === "write_file" ? "added" : "modified", seg);
        } else if (seg.name === "bash") {
          for (const entry of bashFilesChanged(seg)) {
            record(entry.path, entry.op || "modified", seg,
              entry.from_path ? { fromPath: entry.from_path } : {});
          }
        }
      }
    }
    return { files: [...files.values()].reverse(), artifacts: [...artifacts.values()], screenshots };
  };

  // Whether a freshly derived list still says what the published one does, by the fields a
  // binding renders. Assigning an equal-but-new array would re-trigger every reader of it.
  const sameList = (a, b, fields) =>
    a.length === b.length && a.every((item, i) => fields.every((f) => item[f] === b[i][f]));

  const TODO_FIELDS = ["content", "status"];
  const FILE_FIELDS = ["path", "op", "fromPath", "segmentId"];
  const ARTIFACT_FIELDS = ["id", "status", "title", "filename", "kind", "size", "url", "download_url"];
  const SCREENSHOT_FIELDS = ["url", "segmentId"];

  const sameDrawer = (a, b) =>
    a === b ||
    (Boolean(a && b) &&
      ["tone", "step", "text", "files"].every((f) => a[f] === b[f]) &&
      a.diff?.added === b.diff?.added &&
      a.diff?.removed === b.diff?.removed);

  const chat = (config) => {
  // What the transcript effect last published. Write-side only — never read by a binding —
  // so it is not the getter cache this replaced: it exists to keep the effect from reading
  // its own output, which would subscribe it to what it writes.
  let publishedTodos = [];
  let publishedFiles = [];
  let publishedArtifacts = [];
  let publishedArtifactsById = new Map();
  let publishedScreenshots = [];
  let publishedBlocks = [];
  let publishedGroupKey = null;
  let publishedDrawer = null;
  return {
    endpoint: config.endpoint,
    streamEndpoint: config.streamEndpoint || "",
    cancelEndpoint: config.cancelEndpoint || "",
    spendEndpoint: config.spendEndpoint || "",
    csrfToken: config.csrfToken || "",
    // Hydrate the MR pill from the server-rendered checkpoint. We rebuild the
    // thread object so Alpine tracks `merge_request` as a reactive property
    // from the first render — assigning a *new* key onto an existing reactive
    // proxy after init doesn't always re-render templates.
    thread: config.thread ? { ...config.thread, merge_request: loadInitialMergeRequest() } : null,
    // Set by sessionPage, from its Archive and each turns fetch, through Alpine's merged scope; an archived session
    // takes no follow-ups.
    archived: Boolean(config.archived),
    selectedSandboxEnvId: config.selectedSandboxEnvId || "",
    // The locked model and env labels, kept current by ``daiv:agent-changed`` / ``daiv:env-changed``: on a new chat
    // the server-rendered text is the empty-thread fallback, not what the user picked before the first turn.
    lockedAgentLabel: config.initialAgentLabel || "",
    lockedEnvLabel: config.initialEnvLabel || "",
    // Current agent-picker selection, kept in sync via ``daiv:agent-changed``. Forwarded
    // to the server on submit; empty when the user hasn't touched the picker yet (the
    // first event fires only on actual change). Submit() then falls back to reading the
    // picker's hidden inputs so a no-touch submit still carries the seeded spec.
    _agentModel: "",
    _agentThinkingLevel: "",
    // Server-translated "Auto" so re-picking Auto after a real env reverts the
    // locked pill text correctly (the JS itself has no i18n surface).
    _envAutoLabel: config.envAutoLabel || "Auto",
    // The Workspace card's env field label while Auto is picked: the whole "Auto · name" text, or "".
    autoEnvLabel: "",
    _autoEnvLabels: new Map(),
    turns: loadInitialTurns(),
    // False through the first render, so the history a session opens with doesn't animate in.
    transcriptSettled: false,
    // Server-measured diff for the work published so far, refreshed by every
    // STATE_SNAPSHOT that carries it. Drives the progress drawer's ``+x −y``.
    diffStats: loadInitialDiffStats(),
    // Context meter + spend. Plain props replaced whole (never getters over `turns`);
    // the getters below derive everything a binding renders from these two objects.
    contextUsage: loadInitialContextUsage(),
    spend: loadInitialSpend(),
    draftMessage: "",
    draftRepos: [],
    get draftRepoId() {
      return this.draftRepos[0]?.repo_id || "";
    },
    get draftRef() {
      return this.draftRepos[0]?.ref || "";
    },
    // A new chat's first turn was refused: the Workspace card shows again and the next send re-reads it.
    firstTurnRefused: false,
    streaming: false,
    resuming: !!config.activeRunId,
    // Whether the session has a run in flight, streamed here or not; turns fetches and own runs keep it current.
    sessionLive: !!config.sessionLive,
    // The next run a message sent while the session was busy waits for.
    queuedRunId: "",
    queueing: false,
    waitingSince: config.waitingSince || "",
    runStoppable: config.liveRunStoppable ?? true,
    publishPhase: "",
    _phaseCalls: new Set(),
    _source: null,
    _activeRun: null,
    _replayDedup: null,
    _toolIndex: new Map(),
    _reasoningIndex: new Map(),
    // Emit time of the last relay frame, so a thought closed by the turn ending is stamped
    // on the same clock its start came from (client/server skew otherwise leaks).
    _lastFrameAt: 0,
    _scrollFrame: 0,
    _autoFollow: true,
    // The `run-<id>` element the URL's hash names, until it has rendered and been scrolled to.
    _pendingRunAnchor: "",
    _runAnchorWatch: null,
    _scrollListener: null,
    _deriveTranscript: null,
    _deriveDrawer: null,
    // Wall-clock origin of the run in progress, 0 when idle. Read by the loader's
    // `elapsed` clock; set where a run actually starts, never inferred.
    runStartedAt: 0,
    // Derived from `turns` by the one effect `init()` arms, never by the bindings that read
    // them: ~15 always-mounted bindings ask for these (the drawer's bar and its todo and file
    // lists), and a getter that walked the transcript per read cost 20 full passes per
    // streamed `args` delta — seconds of main thread over a long run. Plain props keep every reader subscribed (reading a reactive
    // prop subscribes) at O(1) a read; what must never come back is a value *cached inside
    // a getter*, which serves every reader after the first without touching `turns` and
    // leaves those bindings subscribed to nothing.
    latestTodos: [],
    filesTouched: [],
    // The drawer's bar, or ``null`` when it has nothing to show; derived by its own effect in `init()`.
    progressDrawer: null,
    latestArtifactsById: new Map(),
    shownScreenshots: [],
    runBlocks: [],
    currentGroupKey: null,
    // User-toggled open state by block/group/step key, kept outside `runBlocks` so a re-derive never resets it.
    openKeys: {},
    filesTouchedLimit: 20,
    // Reactive clock backing relative timestamps: a single interval bumps it
    // (init/destroy) so every `relativeTime()` label recomputes instead of freezing.
    now: 0,
    _nowTimer: null,
    _announceOpen: null,
    // Which composer surface is open: "" | "options" | "context" | "progress" (the drawer). One at a time.
    sheet: "",
    // Translated fragments the JS composes counts out of; the server owns the wording.
    _labels: { ...DEFAULT_LABELS, ...(config.labels || {}) },
    // Tools group. The catalog is every server this user could load; the selection is a
    // subset of the *available* ones. A never-touched thread carries no stored selection,
    // which means "all of them" — and keeps meaning that as servers are added later.
    mcpCatalog: loadMcpCatalog(),
    mcpSelected: [],
    mcpExpanded: false,
    mcpQuery: "",
    // Frozen row order for as long as the list stays open, so a row the user just toggled
    // never slides out from under their finger. Recomputed on each expand.
    mcpOrder: [],
    // Whether the user changed the selection in this page session. Only then does submit()
    // send one — otherwise an untouched thread keeps its NULL and picks up new servers.
    _mcpTouched: false,
    // "/" autocomplete: slash commands + global skills, server-rendered into the page.
    slashCatalog: loadSlashCatalog(),
    slashDismissed: false,
    slashIndex: 0,

    // ask_user_question draft state, one entry per tool-call segment id: the
    // user's in-progress selections and typed text before it is sent.
    questionDrafts: {},

    // The picker, nested in this root, dispatches `daiv:chat-repo-changed`; the root listens declaratively
    // (session_detail.html) so the assignment goes through Alpine's reactivity, which `init()` listeners miss.
    applyRepoSelection(repos) {
      const previousMain = this.draftRepoId;
      this.draftRepos = repos || [];
      if (this.draftRepoId !== previousMain) this._resolveAutoEnv(this.draftRepoId);
    },

    async _resolveAutoEnv(repoId) {
      this.autoEnvLabel = this._autoEnvLabels.get(repoId) || "";
      if (!repoId || !config.envResolveUrl || this._autoEnvLabels.has(repoId)) return;
      try {
        const resp = await fetch(`${config.envResolveUrl}?repo=${encodeURIComponent(repoId)}`);
        if (!resp.ok) return;
        const data = await resp.json();
        const label = data?.name ? formatBraces(this._labels.autoResolved, { name: data.name }) : "";
        this._autoEnvLabels.set(repoId, label);
        if (this.draftRepoId === repoId) this.autoEnvLabel = label;
      } catch {
        // Plain "Auto" stays; sending never waits on this.
      }
    },

    applyAgentSelection(detail) {
      // The agent picker is the single source of truth for the pill label and the spec
      // submit() forwards — we just stamp whatever it dispatched.
      this._agentModel = detail?.model || "";
      this._agentThinkingLevel = detail?.thinking_level || "";
      this.lockedAgentLabel = detail?.label || "";
    },

    get drawerDiffStats() {
      return config.diffInDetails ? null : this.diffStats;
    },

    // Effort word after the model name in the composer's label. Derived rather than a
    // second stored copy of ``_agentThinkingLevel``, which drifts the moment one of the
    // two assignments is missed; the seed covers the render before the picker dispatches.
    get lockedAgentThinking() {
      return this._agentThinkingLevel || config.initialAgentThinking || "";
    },

    // ---------- Composer sheets ---------------------------------------

    openSheet(name) {
      this.sheet = name;
      this._announceOpen();
    },

    closeSheet() {
      this.sheet = "";
    },

    toggleSheet(name) {
      if (this.sheet === name) this.closeSheet();
      else this.openSheet(name);
    },

    // ---------- Tools (MCP servers) -----------------------------------

    // One ordered list for every row the sheet draws — switchable first, then enabled,
    // then by name. Order is computed once per expand and held in ``mcpOrder`` so toggling
    // never reshuffles the list; search filters that order rather than replacing it.
    // Unavailable servers sort last and render inert, but stay listed: dropping them here
    // would drop them from the next selection this page posts, and keep them out of the
    // thread long after the outage was fixed.
    get mcpVisible() {
      const byName = new Map(this.mcpCatalog.map((s) => [s.name, s]));
      const ordered = this.mcpOrder.map((n) => byName.get(n)).filter(Boolean);
      const q = this.mcpQuery.trim().toLowerCase();
      return q ? ordered.filter((s) => s.name.toLowerCase().includes(q)) : ordered;
    },

    // Drives the badge dot on the options trigger. The env can't change mid-thread, so a
    // selection that deviates from the pool defaults is the only thing the dot can ever be
    // reporting — the same deviation the server stores as ``Session.mcp_overrides``.
    get mcpDirty() {
      const defaults = this._defaultMcpNames();
      return this.mcpSelected.length !== defaults.length
        || defaults.some((name) => !this.isMcpOn(name));
    },

    _defaultMcpNames() {
      return this.mcpCatalog.filter((s) => s.is_default).map((s) => s.name);
    },

    isMcpOn(name) {
      return this.mcpSelected.includes(name);
    },

    toggleMcp(name) {
      // A broken server (undecryptable headers, a missing env-var reference) loads zero
      // tools whatever the switch says, so its row is inert rather than silently useless.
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

    // Back to the pool defaults — the ``active`` servers, not every server in the list.
    // An ``on-demand`` server is loadable but opt-in, so reset turns it back off; the
    // server stores the resulting empty diff, which keeps tracking the admin's defaults.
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

    // "31 tools · filtered to 6" — the effect of MCPServer.tool_filter_mode, not a
    // second copy of the control.
    mcpToolsLabel(server) {
      if (!server.synced) return this._labels.notSynced;
      const base = `${server.tools} ${server.tools === 1 ? this._labels.tool : this._labels.tools}`;
      return server.filtered ? `${base} · ${this._labels.filteredTo} ${server.exposed}` : base;
    },

    // ---------- "/" autocomplete --------------------------------------

    get slashToken() {
      const m = SLASH_TOKEN_RE.exec(this.draftMessage);
      return m ? m[1].toLowerCase() : null;
    },

    // Empty whenever the menu should be closed, so the list's `x-for` stops diffing rows
    // into a panel nobody can see and `slashMenuOpen` derives from this alone.
    get slashMatches() {
      if (this.slashDismissed || this.streaming || this.resuming) return [];
      const token = this.slashToken;
      if (token === null) return [];
      if (!token) return this.slashCatalog;
      const starts = [];
      const contains = [];
      for (const row of this.slashCatalog) {
        const name = row.name.toLowerCase();
        if (name.startsWith(token)) starts.push(row);
        else if (name.includes(token)) contains.push(row);
      }
      return [...starts, ...contains];
    },

    // A token that matches nothing hides the menu entirely: unlike the MCP filter's
    // empty row inside a sheet the user opened, this menu is unsolicited.
    get slashMenuOpen() {
      return this.slashMatches.length > 0;
    },

    onPromptInput() {
      // Escape holds until the draft leaves the "/token" shape. Clearing it on the next
      // keystroke would re-arm the menu and hijack the Enter the user pressed it for.
      if (this.slashToken === null) this.slashDismissed = false;
      this.slashIndex = 0;
    },

    // One handler, since Alpine's key modifiers preventDefault unconditionally. A touch keyboard
    // has no Ctrl, so there Enter keeps its line break and the Send button sends.
    onPromptKeydown(e) {
      // Enter commits an IME candidate; stealing it would cancel the composition.
      if (e.isComposing || e.keyCode === 229) return;
      if (this.slashMenuOpen && this._onSlashMenuKeydown(e)) return;
      if (e.key !== "Enter" || e.shiftKey || e.altKey) return;
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        this._breakLine(e.target);
      } else if (!window.matchMedia?.("(pointer: coarse)").matches) {
        e.preventDefault();
        this.submit();
      }
    },

    _breakLine(prompt) {
      // ``insertText`` keeps the line break in the browser's undo history.
      if (!document.execCommand?.("insertText", false, "\n")) {
        prompt.setRangeText("\n", prompt.selectionStart, prompt.selectionEnd, "end");
      }
      this.draftMessage = prompt.value;
      this.autosize();
    },

    // Whether the open command menu took the key.
    _onSlashMenuKeydown(e) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        this.moveSlashHighlight(1);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        this.moveSlashHighlight(-1);
      } else if ((e.key === "Enter" && !e.metaKey && !e.ctrlKey && !e.shiftKey) || (e.key === "Tab" && !e.shiftKey)) {
        e.preventDefault();
        const row = this.slashMatches[this.slashIndex];
        if (row) this.selectSlashCommand(row);
      } else if (e.key === "Escape") {
        // The topmost surface consumes Escape — don't let the dock's window-level
        // closeSheet() listener also fire.
        e.stopPropagation();
        this.slashDismissed = true;
      } else {
        return false;
      }
      return true;
    },

    moveSlashHighlight(delta) {
      const count = this.slashMatches.length;
      if (!count) return;
      this.slashIndex = (this.slashIndex + delta + count) % count;
      this.$nextTick(() => {
        this.$refs.slashList?.querySelector(".env-popover__row--highlighted")
          ?.scrollIntoView({ block: "nearest" });
      });
    },

    // Whole-draft replacement is safe: the menu is only open while the entire draft is
    // the token. The trailing space breaks SLASH_TOKEN_RE, which closes the menu.
    selectSlashCommand(row) {
      this.draftMessage = `/${row.name} `;
      this.$nextTick(() => {
        this.autosize();
        const el = this.$refs.prompt;
        if (el) {
          el.focus();
          el.setSelectionRange(el.value.length, el.value.length);
        }
      });
    },

    applyPolledTurns(turns, waitingSince, active) {
      this.waitingSince = waitingSince || "";
      if (active !== undefined) this.sessionLive = Boolean(active);
      // While a stream is attached it owns ``turns``; swapping the array would detach
      // the streaming placeholder and hide live output.
      if (this.streaming || this.resuming) return;
      // Each fetch carries the WHOLE transcript and reassigning ``turns`` re-renders every turn, so an unchanged one is
      // skipped; both sides come from one server serializer, so their key order, and this compare, is stable.
      if (JSON.stringify(turns) === JSON.stringify(this.turns)) return;
      this.turns = turns;
      // Mirror the live-stream path (dispatch() scrolls after every event): follow
      // the tail once the new turns render. The no-force scrollToBottom() no-ops
      // when the user has scrolled up to read, so it only auto-follows at bottom.
      this.$nextTick(() => {
        if (!this.revealRunAnchor()) this.scrollToBottom();
      });
    },

    // A streamed call lacks what the server adds to it: a skill's Skills link, a delegate call's legs from the
    // database, which win over its tool result. The turns fetched after its run carry both.
    applyServerSegments(turns) {
      if (this.streaming || this.resuming || !Array.isArray(turns)) return;
      const served = new Map();
      for (const turn of turns) {
        for (const seg of turn?.segments ?? []) {
          if (seg?.skill_url || Array.isArray(seg?.legs)) served.set(seg.id, seg);
        }
      }
      if (!served.size) return;
      for (const turn of this.turns) {
        for (const seg of turn.segments ?? []) {
          const fresh = served.get(seg.id);
          if (!fresh) continue;
          if (fresh.skill_url && !seg.skill_url) seg.skill_url = fresh.skill_url;
          if (Array.isArray(fresh.legs) && JSON.stringify(fresh.legs) !== JSON.stringify(seg.legs)) seg.legs = fresh.legs;
        }
      }
    },

    applySandboxEnvSelection(detail) {
      this.selectedSandboxEnvId = detail?.id || "";
      // ``daiv:env-changed`` payload is {id, name, scope}; empty id = Auto pick. An id
      // with empty name means the picker couldn't resolve the id against its envs list
      // (env removed mid-session, or the picker was mounted with a stale id) — surface
      // it via warn so the staleness is debuggable rather than blanking the pill, and
      // visually treat it as Auto so the locked label never renders empty.
      if (!detail?.id) {
        this.lockedEnvLabel = this._envAutoLabel;
      } else if (!detail?.name) {
        console.warn("daiv:env-changed: id %o has no matching env; falling back to Auto label", detail.id);
        this.lockedEnvLabel = this._envAutoLabel;
      } else {
        this.lockedEnvLabel = detail.name;
      }
    },

    init() {
      this._announceOpen = surfaceGroup.join(() => this.closeSheet());

      // Its own surfaceGroup slot: an opening sheet dismisses the menu and vice versa.
      // $watch fires on transitions only, giving the closed→open-only announce.
      const announceSlashOpen = surfaceGroup.join(() => { this.slashDismissed = true; });
      this.$watch("slashMenuOpen", (open) => {
        if (open) announceSlashOpen();
      });

      // Seed + 60s ticker (the `now` field explains why reassignment re-renders labels).
      this.now = Date.now();
      this._nowTimer = setInterval(() => { this.now = Date.now(); }, 60000);

      // The server already resolved the thread's stored overrides against the live pool,
      // so this is the effective selection, not a raw list to re-interpret. It is still
      // intersected with the catalog — and with the whole pool rather than just the
      // servers that are healthy right now, since a broken one dropped here would be
      // dropped from the next selection this page posts and would stay out of the thread
      // long after the outage was fixed.
      const stored = loadMcpSelection();
      this.mcpSelected = stored
        ? this.mcpCatalog.filter((s) => stored.includes(s.name)).map((s) => s.name)
        : this._defaultMcpNames();
      this._freezeMcpOrder();

      // The one derivation of the transcript. It subscribes to everything `latestTodos`, `filesTouched`,
      // `latestArtifactsById` and `runBlocks` read — every segment's type, name and payload — so a pushed
      // turn, a streamed `args` delta and a landed result all re-derive with no bookkeeping at the
      // mutation sites. `Alpine.effect`, not `$watch`: `$watch` compares the expression's
      // value, and a mutation inside `turns` leaves its identity alone.
      const mcpRows = this.mcpCatalog;
      this._deriveTranscript = window.Alpine.effect(() => {
        const todos = findLatestTodos(this.turns);
        const { files, artifacts, screenshots } = collectOutputs(this.turns);
        if (!sameList(todos, publishedTodos, TODO_FIELDS)) this.latestTodos = publishedTodos = todos;
        if (!sameList(files, publishedFiles, FILE_FIELDS)) this.filesTouched = publishedFiles = files;
        if (!sameList(screenshots, publishedScreenshots, SCREENSHOT_FIELDS)) {
          this.shownScreenshots = publishedScreenshots = screenshots;
        }
        if (!sameList(artifacts, publishedArtifacts, ARTIFACT_FIELDS)) {
          publishedArtifacts = artifacts;
          publishedArtifactsById = new Map(artifacts.map((a) => [a.id, a]));
          this.latestArtifactsById = publishedArtifactsById;
        }
        try {
          publishedBlocks = window.buildRunBlocks(this.turns, {
            inFlight: this.streaming || this.resuming || this.sessionLive,
            latestArtifactsById: publishedArtifactsById,
            mcpRows,
            previous: publishedBlocks,
          });
        } catch (err) {
          console.error("chat: failed to derive the run blocks; keeping the last ones", err);
        }
        this.runBlocks = publishedBlocks;
        const live = publishedBlocks[publishedBlocks.length - 1];
        const last = live?.live ? live.items[live.items.length - 1] : null;
        const groupKey = last?.kind === "group" ? last.key : null;
        if (groupKey !== publishedGroupKey) this.currentGroupKey = publishedGroupKey = groupKey;
      });

      // Apart from the transcript effect: it also follows run state and `diffStats`.
      this._deriveDrawer = window.Alpine.effect(() => {
        const next = this._buildProgressDrawer();
        if (sameDrawer(next, publishedDrawer)) return;
        // Emptied by a follow-up ask, an open drawer would otherwise reopen on its own next turn.
        if (!next && this.sheet === "progress") this.sheet = "";
        this.progressDrawer = publishedDrawer = next;
      });

      // <main> is the actual scroll container — body is h-dvh, so the window
      // never scrolls; main holds overflow-y-auto and is the page surface.
      const scroller = document.querySelector("main");
      if (scroller) {
        const onScroll = () => {
          const distanceFromBottom =
            scroller.scrollHeight - (scroller.scrollTop + scroller.clientHeight);
          this._autoFollow = distanceFromBottom < 120;
        };
        scroller.addEventListener("scroll", onScroll, { passive: true });
        this._scrollListener = onScroll;
        this._scrollEl = scroller;
      }

      this.$watch("streaming", (on) => {
        if (!on && !this.resuming) this.runStartedAt = 0;
      });

      if (this.resuming && this.thread && config.activeRunId) {
        this._followRun({
          id: config.activeRunId,
          stoppable: this.runStoppable,
          started_at: config.activeRunStartedAt,
        });
      } else {
        this.resuming = false;
      }

      const hash = window.location.hash;
      if (/^#run-[\w-]+$/.test(hash)) {
        this._pendingRunAnchor = hash.slice(1);
        // Once the reader takes over the scroll, a run that renders later must not yank them to it.
        this._runAnchorWatch = new AbortController();
        const disarm = () => this._settleRunAnchor();
        for (const name of ["wheel", "touchstart", "keydown", "pointerdown"]) {
          document.addEventListener(name, disarm, { signal: this._runAnchorWatch.signal, passive: true });
        }
      }

      // Park the viewport on page load. $nextTick waits for Alpine to
      // materialize x-for'd turns into DOM; parkViewport() then settles the
      // height shifts that land after that first render.
      if (this.turns.length) {
        this.$nextTick(() => this.parkViewport());
      }
      this.$nextTick(() => (this.transcriptSettled = true));
    },

    destroy() {
      if (this._deriveTranscript) window.Alpine.release(this._deriveTranscript);
      if (this._deriveDrawer) window.Alpine.release(this._deriveDrawer);
      if (this._scrollListener && this._scrollEl) {
        this._scrollEl.removeEventListener("scroll", this._scrollListener);
      }
      if (this._nowTimer) clearInterval(this._nowTimer);
      if (this._source) this._source.close();
      this._settleRunAnchor();
    },

    // ---------- Run stream (EventSource against the relay) -------------

    followLiveRun(run) {
      if (this.streaming || this.resuming) return;
      this._followRun(run);
    },

    // Rejoin a run executing server-side with a full replay; the clock counts from the
    // server-reported start so a rejoined run doesn't restart at 0.
    _followRun({ id, stoppable, started_at }) {
      this.waitingSince = "";
      this.queuedRunId = "";
      this.runStoppable = stoppable;
      this.sessionLive = true;
      this.resuming = true;
      this.runStartedAt = Date.parse(started_at || "") || Date.now();
      this._resumeRun(id);
    },

    // An attached stream owns this state while it runs.
    applySessionState(data) {
      if (this.streaming || this.resuming) return;
      if ("active" in data) this.sessionLive = Boolean(data.active);
      if ("merge_request" in data) {
        this._applyRepoState({ merge_request: data.merge_request, ref: data.thread_ref || undefined });
      }
      if ("diff_stats" in data) this.diffStats = normalizeDiffStats(data.diff_stats);
      const usage = normalizeContextUsage(data.context_usage);
      if (usage) this.contextUsage = usage;
      if ("waiting_since" in data) this.waitingSince = data.waiting_since || "";
    },

    async _resumeRun(runId) {
      // LangChain message ids (turn.id) and tool_call ids from the hydrated
      // checkpoint are the same ids the AG-UI events carry — anything already
      // rendered server-side gets skipped during replay. Reasoning is the
      // exception; ``_dropReplayedThinking`` handles it positionally.
      const messages = new Set();
      const tools = new Set();
      for (const t of this.turns) {
        if (t.role === "run_status") continue;
        if (t.id) messages.add(t.id);
        for (const s of t.segments ?? []) {
          if (s.type === "tool_call" && s.id) tools.add(s.id);
        }
      }
      this._replayDedup = { messages, tools };

      this.turns.push({ id: uuid(), role: "assistant", segments: [], streaming: true });
      const turn = this.turns[this.turns.length - 1];
      this._toolIndex.clear();
      this._reasoningIndex.clear();
      this._activeRun = { threadId: this.thread.thread_id, runId, own: false };
      this.resuming = false;
      this.streaming = true;
      this.$nextTick(() => this.scrollToBottom({ force: true }));

      const reason = await this._streamRun(this._activeRun, turn);
      this._finishTurn(turn, reason);
    },

    _streamRun(run, turn) {
      const url =
        this.streamEndpoint +
        "?thread_id=" + encodeURIComponent(run.threadId) +
        "&run_id=" + encodeURIComponent(run.runId);
      return new Promise((resolve) => {
        const source = new EventSource(url);
        this._source = source;
        const finish = (reason) => {
          source.close();
          this._source = null;
          resolve(reason);
        };
        source.onmessage = (event) => {
          let evt;
          try {
            evt = JSON.parse(event.data);
          } catch (err) {
            console.error("chat: malformed SSE frame, skipping", err);
            return;
          }
          // Server-stamped emit time (``sessions.live.publisher.publish_event``): a rejoining browser
          // replays the whole run at once, so its own clock measures every thought as 0ms.
          const at = evt.timestamp || Date.now();
          this._lastFrameAt = at;
          if (this._isReplayDuplicate(evt)) {
            if (evt.type === AGUI.TOOL_CALL_RESULT) this._fillReplayedResult(evt);
            this._dropReplayedThinking(turn);
            return;
          }
          this.dispatch(evt, turn, at);
        };
        source.addEventListener("end", (event) => {
          let reason = "finished";
          try {
            reason = JSON.parse(event.data || "{}").reason || reason;
          } catch {
            /* keep default */
          }
          finish(reason);
        });
        source.onerror = () => {
          // EventSource auto-reconnects (re-sending Last-Event-ID) on transient
          // drops and on the server's duration-cap close; only a permanently
          // CLOSED source is fatal.
          if (source.readyState === EventSource.CLOSED) finish("connection_lost");
        };
      });
    },

    _isReplayDuplicate(evt) {
      const d = this._replayDedup;
      if (!d) return false;
      if (evt.messageId && d.messages.has(evt.messageId)) return true;
      if (evt.toolCallId && d.tools.has(evt.toolCallId)) return true;
      return false;
    },

    // A call rendered from the checkpoint before its ToolMessage landed has no result, and
    // this deduped event is the only place it arrives — so fill it in place.
    _fillReplayedResult(evt) {
      const seg = this._findToolSegment(evt.toolCallId);
      if (seg && seg.result == null) {
        seg.result = evt.content;
        seg.status = "done";
      }
    },

    _findToolSegment(id) {
      for (let i = this.turns.length - 1; i >= 0; i--) {
        const seg = this.turns[i].segments?.find((s) => s.type === "tool_call" && s.id === id);
        if (seg) return seg;
      }
      return null;
    },

    // Reasoning events key on a per-thought id (the provider's, else a fresh uuid), which is
    // in no checkpoint — so replayed thoughts are recognized by position, not by id.
    _dropReplayedThinking(turn) {
      if (this._reasoningIndex.size === 0) return;
      const kept = turn.segments.filter((s) => s.type !== "thinking");
      turn.segments = kept;
      this._reasoningIndex.clear();
      // ``_toolIndex`` holds positions into ``segments``; remap the survivors so a later
      // ARGS/RESULT delta cannot land on the card that shifted into a dropped slot.
      kept.forEach((seg, idx) => {
        if (this._toolIndex.has(seg.id)) this._toolIndex.set(seg.id, idx);
      });
    },

    _finishTurn(turn, reason) {
      const anchor = this.runBlocks[this.runBlocks.length - 1]?.anchor;
      if (anchor && !anchor.started_at && this.runStartedAt) {
        anchor.started_at = new Date(this.runStartedAt).toISOString();
      }
      if (!turn.received_at) turn.received_at = new Date().toISOString();
      this.sessionLive = false;
      turn.streaming = false;
      // A call still running when the run ends never returned, unless the run finished cleanly.
      // Checkpointed turns count too: they hold the calls the rejoin found unanswered.
      this.publishPhase = "";
      this._phaseCalls.clear();
      const hasMarker = this._hasRunStatusMarker();
      const unanswered = reason === "finished" && !hasMarker ? "done" : "error";
      for (const t of this.turns) {
        for (const s of t.segments || []) {
          if (s.type === "tool_call" && s.status === "running") s.status = unanswered;
        }
      }
      turn.segments.forEach((s) => {
        if (s.type === "thinking" && s.status === "running") {
          s.status = "done";
          s.endedAt = this._lastFrameAt || Date.now();
        }
      });
      // Terminal reasons that leave the turn in an error state ("finished" is
      // clean and absent here). "error" = the server hit a relay/backend fault
      // tailing the stream and sent an explicit error end frame rather than
      // dropping silently. Never clobber an in-band run_status already pushed.
      const REASON_ERRORS = {
        stale: "The run stopped responding — refresh to check its final state.",
        connection_lost: "Lost connection to the server — refresh to continue.",
        error: "The live stream failed — refresh to check the run's state.",
      };
      if (REASON_ERRORS[reason] && !hasMarker) {
        this._pushRunStatus("failed", REASON_ERRORS[reason]);
      }
      this.streaming = false;
      const run = this._activeRun;
      this._activeRun = null;
      this._replayDedup = null;
      this._lastFrameAt = 0;
      // Settled figures persist in finalize_chat_run strictly BEFORE the stream's end
      // sentinel, so refreshing here (never on RUN_FINISHED) reads this turn's totals.
      this._refreshSpend();
      this.scrollToBottom();
      this._announceRunEnded(run, reason);
    },

    _announceRunEnded(run, reason) {
      window.dispatchEvent(
        new CustomEvent("daiv:live-run-ended", { detail: { runId: run?.runId, reason, own: Boolean(run?.own) } }),
      );
    },

    // ---------- Derived getters (right rail) ---------------------------

    get waiting() {
      return !!this.waitingSince;
    },

    get runStatus() {
      if (this.waiting) return { tone: "idle", label: this._labels.waiting };
      const last = this.turns[this.turns.length - 1];
      if (last?.role === "run_status") {
        return last.status === "aborted"
          ? { tone: "idle", label: "stopped" }
          : { tone: "error", label: "error" };
      }
      if (this.resuming && !this.streaming) {
        return { tone: "thinking", label: "catching up on the running session…" };
      }
      if (!this.streaming) return { tone: "idle", label: "idle" };
      if (this.publishPhase) return { tone: "running", label: `${this.publishPhase}…` };
      const activity = this.runBlocks[this.runBlocks.length - 1]?.activity;
      if (activity) return { tone: "running", label: activity };
      return { tone: "thinking", label: window.TranscriptLabels.t("thinking") };
    },

    get showJumpToLatest() {
      return this.streaming && !this._autoFollow;
    },

    // ---------- Progress drawer ---------------------------------------

    // ``null`` when there is nothing to show: an empty drawer is worse than none. Line totals
    // wait for a finished run, since mid-turn or after a stop they describe unpublished work.
    _buildProgressDrawer() {
      const todos = this.latestTodos;
      const files = this.filesTouched;
      const live = this.streaming || this.resuming;
      const stopped = !live && this._lastRunAborted();
      const stats = !live && !stopped ? this.drawerDiffStats : null;
      const diff = stats && (stats.added || stats.removed) ? stats : null;
      if (!todos.length && !files.length && !diff) return null;

      const status = (t) => (t.status || "").toLowerCase();
      const running = todos.findIndex((t) => status(t) === "in_progress");
      const at = running >= 0 ? running : todos.findIndex((t) => status(t) !== "completed");
      const current = todos[at];
      let text = this._labels.filesChanged;
      if (current) text = stopped ? formatBraces(this._labels.stoppedAt, { step: current.content }) : current.content;
      else if (stopped) text = this._labels.stopped;
      else if (todos.length) text = this._labels.allDone;

      return {
        tone: live ? "live" : stopped ? "warn" : "idle",
        step: todos.length ? `${current ? at + 1 : todos.length}/${todos.length}` : "",
        text,
        files: files.length ? this._filesLabel(files.length) : "",
        diff,
      };
    },

    // ---------- Context meter ------------------------------------------

    get contextMeter() {
      const u = this.contextUsage;
      if (!u) return null;
      if (!u.windowTokens) {
        // A reading with no scale is not an error: show the number that IS known.
        return {
          hasWindow: false,
          tone: "",
          fill: 0,
          label: compactNumber(u.usedTokens),
          showValue: true,
          aria: formatBraces(this._labels.ariaContextNoWindow, { count: exactNumber(u.usedTokens) }),
        };
      }
      const ratio = u.usedTokens / u.windowTokens;
      // Floored label, raw-ratio thresholds: a rendered "75%" has already fired its state.
      const pct = Math.floor(ratio * 100);
      const tone = ratio >= 0.9 ? "danger" : ratio >= 0.75 ? "warn" : "";
      return {
        hasWindow: true,
        ratio,
        tone,
        fill: Math.min(pct, 100),
        label: `${pct}%`,
        showValue: tone !== "",
        aria: formatBraces(this._labels.ariaContext, {
          percent: `${pct}%`,
          window: compactNumber(u.windowTokens),
        }),
      };
    },

    // Derived from contextMeter so the escalation thresholds live once and the ring's
    // tone can never disagree with the sentence beside it.
    get contextHeadroom() {
      const m = this.contextMeter;
      if (!m) return null;
      // No window is not a state to narrate: the figure prints without a "/ limit" and the
      // track is hidden, which is the same absence a sentence would restate.
      if (!m.hasWindow) return null;
      if (m.ratio >= 1) return { tone: "danger", text: this._labels.headroomOver };
      if (m.tone === "danger") return { tone: "danger", text: this._labels.headroomDanger };
      if (m.tone === "warn") return { tone: "warn", text: this._labels.headroomWarn };
      return { tone: "ok", text: this._labels.headroomOk };
    },

    get contextFigure() {
      const u = this.contextUsage;
      if (!u) return "";
      if (!u.windowTokens) return exactNumber(u.usedTokens);
      return `${exactNumber(u.usedTokens)} / ${exactNumber(u.windowTokens)} · ${this.contextMeter.label}`;
    },

    get contextSubline() {
      const u = this.contextUsage;
      if (!u) return "";
      return `${this._labels.cached} ${exactNumber(u.cachedTokens)} · ${this._labels.output} ${exactNumber(u.outputTokens)}`;
    },

    // ---------- Spend ---------------------------------------------------

    get spendSummary() {
      const s = this.spend;
      if (!s) return "";
      return [formatBraces(this._labels.turns, { count: s.turns }), exactNumber(s.total_tokens || 0)].join(" · ");
    },

    get spendTotal() {
      const cost = formatCost(this.spend?.cost_usd);
      return cost ? cost + (this.spend.cost_is_floor ? "+" : "") : "";
    },

    get spendRows() {
      return Array.isArray(this.spend?.by_model) ? this.spend.by_model : [];
    },

    get spendUnrecordedLine() {
      const n = this.spend?.unrecorded_runs;
      return n ? formatBraces(this._labels.unrecorded, { count: n }) : "";
    },

    spendRowCost(row) {
      return formatCost(row.cost_usd) ?? "—";
    },

    exactTokens(n) {
      return exactNumber(Number(n) || 0);
    },

    async _refreshSpend() {
      if (!this.spendEndpoint || !this.thread) return;
      try {
        const resp = await fetch(
          this.spendEndpoint + "?thread_id=" + encodeURIComponent(this.thread.thread_id),
          { credentials: "include" },
        );
        if (resp.ok) {
          this.spend = normalizeSpend(await resp.json());
        } else {
          console.warn("chat: spend refresh rejected with status", resp.status);
        }
      } catch (err) {
        console.warn("chat: spend refresh failed", err);
      }
    },

    _filesLabel(n) {
      return `${n} ${n === 1 ? this._labels.file : this._labels.files}`;
    },

    _lastRunAborted() {
      const last = this.turns[this.turns.length - 1];
      return last?.role === "run_status" && last.status === "aborted";
    },

    // ---------- Rendering helpers used inline by x-html ---------------

    renderMarkdown(raw) {
      return window.renderMarkdown ? window.renderMarkdown(raw) : "";
    },

    // ---------- Run blocks ---------------------------------------------

    isOpen(key, autoOpen = false) {
      const open = this.openKeys[key];
      return typeof open === "boolean" ? open : autoOpen;
    },

    // A <details> fires `toggle` when `:open` applies an auto-open too; recording that would pin it open.
    setOpen(key, open, autoOpen = false) {
      if (open === this.isOpen(key, autoOpen)) return;
      this.openKeys[key] = open;
    },

    // A group draws its rows inside its fold, and a question card draws itself.
    stepRowsOf(item) {
      return item.row && !(item.kind === "question" && this.isQuestionCard(item.seg)) ? [item] : [];
    },

    workedForLabel(block) {
      const T = window.TranscriptLabels;
      const steps = T.tn("steps", block.stats.steps);
      const started = Date.parse(block.startedAt ?? "");
      const ended = Date.parse(block.endedAt ?? "");
      if (!Number.isFinite(started) || !Number.isFinite(ended) || ended < started) return steps;
      const seconds = Math.max(1, Math.round((ended - started) / 1000));
      return `${T.t("worked_for", { duration: T.duration(seconds) })} · ${steps}`;
    },

    // ---------- ask_user_question card ---------------------------------

    isQuestionCard(seg) {
      return seg.type === "tool_call" && seg.name === ASK_USER_QUESTION && seg.result === QUESTION_DELIVERED;
    },

    questionsOf(seg) {
      return parseQuestions(seg);
    },

    // Open with no run in flight until the owner replies; a run something else started (CI, a delegated batch, a
    // follow-up job, a mention) passes it by.
    isQuestionOpen(ti) {
      if (this.archived || this.streaming || this.resuming) return false;
      return !this._repliedAfter(ti);
    },

    _repliedAfter(ti) {
      let passing = false;
      for (let i = ti + 1; i < this.turns.length; i++) {
        const turn = this.turns[i];
        if (turn.role === "user") passing = this._startedByOthers(turn);
        if ((turn.role === "user" || turn.role === "assistant") && !passing) return true;
      }
      return false;
    },

    // A run's first turn that DAIV wrote, or that inbox events opened without the owner's own chat message.
    _startedByOthers(turn) {
      if (turn.author === "daiv") return true;
      return Array.isArray(turn.opening) && !turn.opening.some((bubble) => bubble.kind === "chat_message");
    },

    _questionDraft(seg) {
      if (!this.questionDrafts[seg.id]) this.questionDrafts[seg.id] = { selected: {}, text: {} };
      return this.questionDrafts[seg.id];
    },

    // Archiving closes a card without answering it, so it stays a card rather than an answered summary.
    isQuestionAnswered(item) {
      if (!this.isQuestionCard(item.seg)) return false;
      return this.streaming || this.resuming || this._repliedAfter(item.turnIndex);
    },

    answeredSummary(seg, ti) {
      return parseQuestions(seg)
        .map((question, qi) =>
          [question.header, this._answeredLabels(seg, qi, ti).join(MULTI_ANSWER_SEP)].filter(Boolean).join(" · "),
        )
        .join(" · ");
    },

    isOptionSelected(seg, qi, label, ti) {
      if (this.isQuestionOpen(ti)) return (this.questionDrafts[seg.id]?.selected[qi] || []).includes(label);
      return this._answeredLabels(seg, qi, ti).includes(label);
    },

    // Reads the choices back out of the reply `composeAnswer` wrote; a reply typed any other way names none.
    _answeredLabels(seg, qi, ti) {
      const question = parseQuestions(seg)[qi];
      if (!question) return [];
      let reply;
      for (let i = ti + 1; i < this.turns.length && !reply; i++) {
        const turn = this.turns[i];
        if (turn.role === "user" && !this._startedByOthers(turn)) reply = turn;
      }
      const text = reply?.segments.find((s) => s.type === "text")?.content || "";
      const prefix = answerPrefix(question);
      const line = text.split("\n")[qi];
      if (!line?.startsWith(prefix)) return [];
      const answer = line.slice(prefix.length);
      const labels = (question.options || []).map((o) => o.label);
      const picked = question.multi_select ? answer.split(MULTI_ANSWER_SEP) : [answer];
      return picked.every((label) => labels.includes(label)) ? picked : [];
    },

    toggleQuestionOption(seg, qi, label) {
      const question = parseQuestions(seg)[qi];
      if (!question) return;
      const draft = this._questionDraft(seg);
      const current = draft.selected[qi] || [];
      if (question.multi_select) {
        draft.selected[qi] = current.includes(label) ? current.filter((l) => l !== label) : [...current, label];
      } else {
        draft.selected[qi] = current.includes(label) ? [] : [label];
      }
    },

    // Clicking the checked radio fires no change event, so its click clears the pick.
    unpickQuestionOption(seg, qi, label) {
      const question = parseQuestions(seg)[qi];
      const draft = this.questionDrafts[seg.id];
      if (question && !question.multi_select && draft?.selected[qi]?.includes(label)) draft.selected[qi] = [];
    },

    questionText(seg, qi) {
      return this.questionDrafts[seg.id]?.text[qi] || "";
    },

    setQuestionText(seg, qi, value) {
      this._questionDraft(seg).text[qi] = value;
    },

    composeAnswer(seg) {
      const draft = this.questionDrafts[seg.id] || { selected: {}, text: {} };
      const questions = parseQuestions(seg);
      const answers = questions.map(
        (_, qi) => (draft.text[qi] || "").trim() || (draft.selected[qi] || []).join(MULTI_ANSWER_SEP),
      );
      if (!answers.some(Boolean)) return "";
      return questions.map((question, qi) => answerPrefix(question) + (answers[qi] || NO_PREFERENCE)).join("\n");
    },

    canAnswerQuestion(seg) {
      return !!this.composeAnswer(seg);
    },

    async answerQuestion(seg) {
      const answer = this.composeAnswer(seg);
      if (!answer || this.streaming || this.resuming) return;
      await this.submit(answer);
    },

    async skipQuestion() {
      if (this.streaming || this.resuming) return;
      await this.submit(SKIP_ANSWER);
    },

    // ---------- Per-turn action row (copy + timestamps) ---------------

    // The copy payload and the gate for whether the copy button renders: the raw
    // source the bubble rendered (markdown on assistant turns, plain text on user
    // ones), or null for a tool-only turn.
    finalTextSegment(turn) {
      for (let i = turn.segments.length - 1; i >= 0; i--) {
        if (turn.segments[i].type === "text") return turn.segments[i];
      }
      return null;
    },

    // On a user turn this copies the whole message, including the part the
    // "Show more" clamp is hiding.
    canCopyTurn(turn) {
      return turn.role !== "run_status" && !turn.streaming && Boolean(this.finalTextSegment(turn));
    },

    // Resolves true only once the write actually lands. The clipboard API is
    // absent in insecure contexts (plain-HTTP LAN) and writeText() can reject
    // (permission / unfocused doc) — the caller drives its confirmation off this
    // so the UI never claims a copy it didn't make.
    async copyFinalText(turn) {
      const seg = this.finalTextSegment(turn);
      if (!seg || !navigator.clipboard) return false;
      try {
        await navigator.clipboard.writeText(seg.content);
        return true;
      } catch (e) {
        console.warn("chat: clipboard write failed", e);
        return false;
      }
    },

    // Timestamps first: they short-circuit finalTextSegment's segment scan on historical turns.
    turnHasActions(turn) {
      if (turn.role === "run_status") return false;
      return !!turn.sent_at || !!turn.received_at || this.canCopyTurn(turn);
    },

    runHasActions(block) {
      return Boolean(block.copyTurn || block.lastTurn?.received_at);
    },

    // Reads `this.now` so the ticker's bumps recompute it; absolute date past a month.
    // Untranslated, matching the existing client-side elapsed timer.
    relativeTime(iso) {
      if (!iso) return "";
      const then = new Date(iso).getTime();
      if (!Number.isFinite(then)) return "";
      const sec = Math.floor(Math.max(0, this.now - then) / 1000);
      if (sec < 60) return "just now";
      const min = Math.floor(sec / 60);
      if (min < 60) return `${min} minute${min === 1 ? "" : "s"} ago`;
      const hr = Math.floor(min / 60);
      if (hr < 24) return `${hr} hour${hr === 1 ? "" : "s"} ago`;
      const day = Math.floor(hr / 24);
      if (day < 30) return `${day} day${day === 1 ? "" : "s"} ago`;
      return new Date(iso).toLocaleDateString();
    },

    absoluteTime(iso) {
      if (!iso) return "";
      const d = new Date(iso);
      return Number.isFinite(d.getTime()) ? d.toLocaleString() : "";
    },

    toolBodyHTML(seg) {
      if (!window.toolBodyHTML) return "";
      return window.toolBodyHTML(seg, {
        mcpRows: this.mcpCatalog,
        latestArtifactsById: this.latestArtifactsById,
        mergeRequestUrl: this.thread?.merge_request?.url ?? null,
      });
    },

    // Status-letter marks for the progress drawer's file rows. ``+``/``−``/``~``
    // would read as line counts in a list that also carries them.
    fileOpMark(op) {
      switch ((op || "modified").toLowerCase()) {
        case "added": return "A";
        case "deleted": return "D";
        case "renamed": return "R";
        default: return "M";
      }
    },

    todoIcon(status) {
      const s = (status || "pending").toLowerCase();
      if (s === "completed") return "✓";
      if (s === "in_progress") return "▸";
      return "·";
    },

    // ---------- User actions ------------------------------------------

    canSend(text = this.draftMessage) {
      if (!text.trim() || this.archived || this.queueing) return false;
      if (this.thread && !this.firstTurnRefused) return true;
      return !!(this.draftRepoId && this.draftRef);
    },

    autosize() {
      const el = this.$refs.prompt;
      if (!el || NATIVE_FIELD_SIZING) return;
      el.style.height = "auto";
      el.style.height = el.scrollHeight + "px";
    },

    async submit(text = null) {
      const message = text ?? this.draftMessage;
      if (!this.canSend(message)) return;
      if (this.streaming || this.resuming || this.waiting) return this._sendToNextRun(message, text === null);

      // Read the picker's selection before creating the thread: the live picker is
      // ``x-if``'d on ``!thread``, so assigning ``thread`` first schedules its removal
      // and the hidden-input fallback below would race Alpine's DOM flush.
      // ``_agentModel`` is normally already set (the picker dispatches on init); the
      // inputs cover a submit that beats that first dispatch.
      const agentModel = this._agentModel
        || this.$root?.querySelector?.('input[name="agent_model"]')?.value
        || "";
      const agentThinkingLevel = this._agentThinkingLevel
        || this.$root?.querySelector?.('input[name="agent_thinking_level"]')?.value
        || "";

      if (!this.thread) {
        const threadId = uuid();
        this.thread = { thread_id: threadId, repo_id: this.draftRepoId, ref: this.draftRef };
        history.replaceState(null, "", `/dashboard/sessions/${threadId}/`);
      } else if (this.firstTurnRefused) {
        this.thread = { ...this.thread, repo_id: this.draftRepoId, ref: this.draftRef };
        this.firstTurnRefused = false;
      }

      this.turns.push({
        id: uuid(),
        role: "user",
        segments: [{ type: "text", content: message }],
        // Optimistic stamp; a reload reconciles it to the server's Run.created_at and
        // relative granularity hides the difference. `received_at` is server-owned.
        sent_at: new Date().toISOString(),
      });
      this.turns.push({
        id: uuid(),
        role: "assistant",
        segments: [],
        streaming: true,
      });
      const assistantTurn = this.turns[this.turns.length - 1];
      this._toolIndex.clear();
      this._reasoningIndex.clear();
      this._autoFollow = true;
      this.$nextTick(() => this.scrollToBottom({ force: true }));

      const priorMessages = this._userMessages(this.turns.slice(0, -1));

      // The server pins these to ``Session.agent_model`` / ``agent_thinking_level`` on
      // first sight of the thread and rejects a divergent value afterwards.
      const forwardedProps = {};
      if (agentModel) forwardedProps.agent_model = agentModel;
      if (agentThinkingLevel) forwardedProps.agent_thinking_level = agentThinkingLevel;

      const runId = uuid();

      if (text === null) this.draftMessage = "";
      this.$nextTick(() => this.autosize());
      this.streaming = true;
      this.runStoppable = true;
      this.runStartedAt = Date.now();
      this._activeRun = { threadId: this.thread.thread_id, runId, own: true };

      let reason = "not_started";
      try {
        const resp = await this._postRun({ runId, messages: priorMessages, forwardedProps });

        if (!resp.ok) {
          this._pushRunStatus("failed", await formatHttpError(resp));
          if (!config.thread) this.firstTurnRefused = true;
          return;
        }
        // This page has no session top bar, details or Up next; the session page, already at this address, has them
        // and rejoins the run the server recorded or lists the message it queued.
        if (!config.thread) {
          reason = "handed-over";
          window.location.reload();
          return;
        }
        const handle = await resp.json().catch(() => ({}));
        if (handle?.queued) {
          reason = "queued";
          this._queueTurn(assistantTurn, handle.queued);
          return;
        }

        // The run now executes server-side detached from any connection; all
        // event consumption goes through the resumable relay stream.
        reason = await this._streamRun(this._activeRun, assistantTurn);
      } catch (err) {
        console.error("chat: failed to start run", err);
        this._pushRunStatus("failed", "Connection lost — please retry.");
      } finally {
        if (reason !== "queued" && reason !== "handed-over") this._finishTurn(assistantTurn, reason);
      }
    },

    // Only user turns: a streamed assistant turn's client-minted id slips past ag_ui_langgraph's id dedupe, so
    // echoing it would append a duplicate AIMessage to the checkpoint.
    _userMessages(turns) {
      return turns
        .filter((t) => t.role === "user")
        .map((t) => ({
          id: t.id,
          role: t.role,
          content: t.segments
            .filter((s) => s.type === "text")
            .map((s) => s.content)
            .join("\n\n"),
        }))
        .filter((m) => m.content);
    },

    _postRun({ runId = uuid(), messages, forwardedProps }) {
      // Only sent once the user has actually touched the Tools sheet: an absent key tells
      // the server to keep the thread's stored overrides. Sending an untouched selection
      // would be harmless but would re-diff it against a pool the admin may have changed.
      if (this._mcpTouched) forwardedProps = { ...forwardedProps, mcp_servers: [...this.mcpSelected] };
      // Every request of a page opened as a new chat carries the list, so a retry or a message queued
      // mid-flight can't be the one that creates a single-repo session; the server ignores it afterwards.
      if (!config.thread && this.draftRepos.length > 1) {
        forwardedProps = { ...forwardedProps, repos: this.draftRepos };
      }
      const body = {
        threadId: this.thread.thread_id,
        runId,
        state: {},
        messages,
        tools: [],
        context: [],
        forwardedProps,
      };
      // Forward the picker's selection so the API resolves the requested env per-request;
      // missing or empty falls through to the GLOBAL default on the server.
      const envHeaders = this.selectedSandboxEnvId ? { "X-Sandbox-Env": this.selectedSandboxEnvId } : {};
      return fetch(this.endpoint, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Accept": "application/json",
          "X-Repo-ID": this.thread.repo_id,
          "X-Ref": this.thread.ref,
          "X-CSRFToken": this.csrfToken,
          ...envHeaders,
        },
        body: JSON.stringify(body),
        credentials: "include",
      });
    },

    // While the session is busy a message waits for its next run, shown in Up next; the run on screen keeps its
    // stream. ``queue`` keeps it waiting even if that run ended before it arrived, so this page never misses a run.
    async _sendToNextRun(message, fromDraft) {
      if (fromDraft) {
        this.draftMessage = "";
        this.$nextTick(() => this.autosize());
      }
      this.queueing = true;
      let failure = "";
      try {
        const resp = await this._postRun({
          messages: [{ id: uuid(), role: "user", content: message }],
          forwardedProps: { queue: true },
        });
        if (resp.ok) {
          this._announceQueued((await resp.json()).queued, message);
        } else {
          failure = await formatHttpError(resp);
        }
      } catch (err) {
        console.error("chat: failed to queue a message", err);
        failure = "Connection lost — please retry.";
      } finally {
        this.queueing = false;
      }
      if (!failure) return;
      if (fromDraft && !this.draftMessage.trim()) this.draftMessage = message;
      window.showToast?.(failure, "error");
    },

    // What a remembered inbox event is, for its row in the timeline.
    inboxEventLabel(kind) {
      return window.TranscriptLabels.t(`inbox_${kind}`);
    },

    inboxEventKind(event) {
      const kind = this.inboxEventLabel(event.kind);
      return event.failure_label ? window.TranscriptLabels.t("inbox_not_handled", { kind }) : kind;
    },

    // The bubbles a run opens with: the requests it took, or, for a run DAIV started with no inbox event, what
    // its trigger received; ``null`` for a run that opens with its prompt.
    anchorBubbles(anchor) {
      if (anchor.opening) return anchor.opening;
      if (anchor.author !== "daiv") return null;
      const ci = anchor.origin === "pipeline_webhook";
      const kinds = { pipeline_webhook: "ci_failed", submodule_merge: "submodule_merged" };
      return [
        {
          id: `${anchor.id}-received`,
          kind: kinds[anchor.origin] ?? "delegation_finished",
          received: true,
          failed: ci,
          text: "",
          source_iid: null,
          created_at: anchor.sent_at,
        },
      ];
    },

    bubbleKindLabel(bubble) {
      const T = window.TranscriptLabels;
      if (bubble.kind === "chat_message") return T.t("bubble_chat");
      if (bubble.kind === "mention") return T.t("inbox_mention");
      if (bubble.kind === "leg_follow_up") return T.t("inbox_leg_follow_up");
      if (!["follow_up_job", "merge_request_job", "job"].includes(bubble.kind)) return "";
      return T.t({ api_job: "bubble_api_job", mcp_job: "bubble_mcp_job" }[bubble.trigger_type] ?? "bubble_job");
    },

    receivedSource(bubble) {
      const T = window.TranscriptLabels;
      if (bubble.kind === "submodule_merged") return T.t("inbox_submodule_merged");
      if (bubble.kind !== "ci_failed") return T.t("delegated_jobs");
      return bubble.source_iid ? T.t("received_ci", { iid: bubble.source_iid }) : T.t("received_ci_plain");
    },

    // Take ``assistantTurn`` and the user turn that opened it out of the conversation; returns that turn's text.
    _detachTurn(assistantTurn) {
      const at = this.turns.indexOf(assistantTurn);
      const sent = at > 0 && this.turns[at - 1].role === "user" ? at - 1 : at;
      const text = sent < at ? this.turns[sent].segments.map((segment) => segment.content ?? "").join("") : "";
      if (at >= 0) this.turns.splice(sent, at - sent + 1);
      return text;
    },

    // Stopped before DAIV answered: the server took the turn back, so its message returns to the composer of the
    // page whose Stop did it.
    _withdrawTurn(assistantTurn) {
      const text = this._detachTurn(assistantTurn);
      if (!text || !this._activeRun?.stopped) return;
      this.draftMessage = this.draftMessage.trim() ? `${text}\n\n${this.draftMessage}` : text;
      this.$nextTick(() => this.autosize());
    },

    // The session was busy, so the message waits for its next run (the ``daiv.queued`` answer). It leaves the
    // conversation for Up next until that run opens with it; ``followLiveRun`` tails the run once it starts.
    _queueTurn(assistantTurn, queued) {
      this._announceQueued(queued, this._detachTurn(assistantTurn));
      const run = this._activeRun;
      this.streaming = false;
      this.runStartedAt = null;
      this._activeRun = null;
      this.sessionLive = true;
      this.scrollToBottom();
      this._announceRunEnded(run, "queued");
    },

    // Up next shows a queued message.
    _announceQueued(queued, text) {
      this.queuedRunId = queued.run_id || "";
      window.dispatchEvent(
        new CustomEvent("daiv:up-next-provisional", {
          detail: { event_id: queued.event_id, run_id: this.queuedRunId, text },
        }),
      );
    },

    async stop() {
      // Disconnects no longer stop the run — cancellation is explicit. The
      // stream stays open so the server's RUN_ERROR(run_cancelled) event and
      // end frame settle the turn state.
      if (!this._activeRun || !this.cancelEndpoint) return;
      this._activeRun.stopped = true;
      try {
        const resp = await fetch(this.cancelEndpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-CSRFToken": this.csrfToken },
          body: JSON.stringify({
            thread_id: this._activeRun.threadId,
            run_id: this._activeRun.runId,
          }),
          credentials: "include",
        });
        // 409 = the run already left the in-flight slot (finishing/finished);
        // the still-open stream will settle the turn, so that's benign. Any
        // other non-OK status means the stop didn't take — warn rather than let
        // the button silently appear to do nothing.
        if (!resp.ok && resp.status !== 409) {
          console.warn("chat: cancel rejected with status", resp.status);
        }
      } catch (err) {
        console.warn("chat: cancel request failed", err);
      }
    },

    // A step renders only once its fold and group are open, so open them before looking for it.
    jumpToTool(segmentId) {
      this._openPathTo(segmentId.replace(/^tool-/, ""));
      this.$nextTick(() => {
        const el = document.getElementById(segmentId);
        if (!el) return;
        el.scrollIntoView({ behavior: scrollBehavior(), block: "center" });
        el.classList.remove("chat-tool__highlight");
        void el.offsetWidth; // restart animation
        el.classList.add("chat-tool__highlight");
      });
    },

    _openPathTo(segId) {
      for (const block of this.runBlocks) {
        for (const item of block.items) {
          const steps = item.kind === "group" ? item.steps : item.row ? [item] : [];
          const step = steps.find((s) => s.seg.id === segId);
          if (!step) continue;
          if (block.folded) this.setOpen(block.key, true);
          if (item.kind === "group") this.setOpen(item.key, true, item.key === this.currentGroupKey);
          this.setOpen(step.key, true);
          return;
        }
      }
    },

    dispatch(evt, turn, at) {
      const type = evt.type;

      if (type === AGUI.TEXT_MESSAGE_START) {
        this._appendTextSegment(turn, "");
      } else if (type === AGUI.TEXT_MESSAGE_CONTENT || type === AGUI.TEXT_MESSAGE_CHUNK) {
        const delta = evt.delta || evt.content || "";
        const last = turn.segments[turn.segments.length - 1];
        if (!last || last.type !== "text") {
          this._appendTextSegment(turn, delta);
        } else {
          last.content += delta;
        }
      } else if (type === AGUI.REASONING_START) {
        turn.segments.push({
          type: "thinking",
          id: evt.messageId,
          content: "",
          startedAt: at,
          endedAt: null,
          status: "running",
        });
        this._reasoningIndex.set(evt.messageId, turn.segments.length - 1);
      } else if (type === AGUI.REASONING_MESSAGE_CONTENT) {
        const idx = this._reasoningIndex.get(evt.messageId);
        const seg = idx != null ? turn.segments[idx] : null;
        if (seg) seg.content += evt.delta || "";
      } else if (type === AGUI.REASONING_END) {
        const idx = this._reasoningIndex.get(evt.messageId);
        const seg = idx != null ? turn.segments[idx] : null;
        if (seg) {
          seg.status = "done";
          seg.endedAt = at;
        }
      } else if (type === AGUI.TOOL_CALL_START) {
        // ag_ui_langgraph re-emits START/ARGS/END from OnToolEnd whenever its
        // `has_function_streaming` flag was reset to False by an inner tool
        // completion. Dedupe by tool_call_id and seal the existing segment so
        // the follow-up ARGS delta does not double-serialize the input. The
        // server-side filter already drops the late re-emit for `task` tools
        // (see ``chat.api.views._filter_subagent_events``); this guard keeps
        // any other tool that hits the same upstream path safe.
        const existingIdx = this._toolIndex.get(evt.toolCallId);
        if (existingIdx != null && turn.segments[existingIdx]) {
          turn.segments[existingIdx].sealed = true;
          return;
        }
        const phase = PUBLISH_PHASE_TOOLS[evt.toolCallName];
        if (phase) {
          if (!this._phaseCalls.has(evt.toolCallId)) {
            this._phaseCalls.add(evt.toolCallId);
            if (!this.publishPhase || phase === "publish_creating") {
              this.publishPhase = window.TranscriptLabels.t(phase);
            }
          }
          return;
        }
        turn.segments.push({
          type: "tool_call",
          id: evt.toolCallId,
          name: evt.toolCallName,
          args: "",
          result: null,
          status: "running",
        });
        this._toolIndex.set(evt.toolCallId, turn.segments.length - 1);
      } else if (type === AGUI.TOOL_CALL_ARGS) {
        if (this._phaseCalls.has(evt.toolCallId)) return;
        const idx = this._toolIndex.get(evt.toolCallId);
        const seg = idx != null ? turn.segments[idx] : null;
        if (!seg) {
          console.warn("chat: TOOL_CALL_ARGS for unknown tool_call_id", evt.toolCallId);
        } else if (seg.type === "tool_call" && !seg.sealed) {
          seg.args += evt.delta || "";
        }
      } else if (type === AGUI.TOOL_CALL_END) {
        // The phase outlasts its call: the metadata calls run in parallel, and commit, push and the
        // merge request follow them; the publish result or the turn's end clears it.
      } else if (type === AGUI.TOOL_CALL_RESULT) {
        if (this._phaseCalls.has(evt.toolCallId)) return;
        const idx = this._toolIndex.get(evt.toolCallId);
        const seg = idx != null ? turn.segments[idx] : null;
        if (!seg) {
          console.warn("chat: TOOL_CALL_RESULT for unknown tool_call_id", evt.toolCallId);
          return;
        }
        seg.result = evt.content;
        seg.status = "done";
      } else if (type === AGUI.RUN_ERROR) {
        turn.segments.forEach((s) => {
          if (s.type === "tool_call" && s.status === "running") {
            s.status = "error";
          }
        });
        // Cancel and interrupt (stale takeover / shutdown) are neutral, non-failure
        // terminations → the grey "aborted" marker. Messages mirror the server constants
        // (core.constants) so the live marker matches what reload renders.
        if (evt.code === "run_withdrawn") {
          this._withdrawTurn(turn);
        } else if (evt.code === "run_cancelled") {
          this._pushRunStatus("aborted", "Stopped by user.", { silent: true });
        } else if (evt.code === "run_interrupted") {
          this._pushRunStatus("aborted", evt.message || "Run was interrupted before completing.");
        } else if (!this._hasFailedPublish()) {
          this._pushRunStatus("failed", evt.message || "Run failed.");
        }
      } else if (type === AGUI.CUSTOM && evt.name === "ref_fallback") {
        // The pinned branch was merged/deleted; the server fell back to the default branch
        // and re-pinned the session. Move the composer ref pill so the UI matches reality.
        const v = evt.value || {};
        if (v.using) this._applyRepoState({ ref: v.using });
        console.debug("chat: ref_fallback %o → %o", v.requested, v.using);
      } else if (type === AGUI.CUSTOM && evt.name === "run_record") {
        if (this._activeRun && evt.value?.id) this._activeRun.recordId = evt.value.id;
      } else if (type === AGUI.CUSTOM && evt.name === "resolved_env") {
        // Server resolved Auto → real env for this run. Swap the locked pill text in
        // place when the user is still on Auto client-side; an explicit mid-flight
        // pick wins and we log the drop so client/server divergence stays debuggable.
        const v = evt.value || {};
        if (!this.selectedSandboxEnvId && v.id) {
          this.applySandboxEnvSelection({id: v.id, name: v.name || "", scope: v.scope || ""});
        } else if (this.selectedSandboxEnvId) {
          console.debug("chat: ignored resolved_env (user picked %o)", this.selectedSandboxEnvId, v);
        }
      } else if (type === AGUI.CUSTOM && evt.name === TOOL_MEDIA_EVENT) {
        // Follows the call's TOOL_CALL_RESULT, and on replay may target a row rendered from the checkpoint.
        const seg = this._findToolSegment(evt.value?.tool_call_id);
        if (seg) seg.media = evt.value.media || [];
      } else if (type === AGUI.CUSTOM && evt.name === PUBLISH_RESULT_EVENT) {
        this.publishPhase = "";
        const entry = publishEntry(evt.value, window.TranscriptLabels);
        if (entry.status === "failed" && !entry.sibling) entry.id = this._runStatusId();
        turn.publish = [...(turn.publish || []), entry];
      } else if (type === AGUI.CUSTOM && evt.name === "daiv_context_usage") {
        // Last main-model call's usage (ContextUsageMiddleware). Whole-payload replace.
        const usage = normalizeContextUsage(evt.value);
        if (usage) this.contextUsage = usage;
      } else if (type === AGUI.STATE_SNAPSHOT) {
        // Snapshots fire on every node exit and almost always carry an
        // unchanged merge_request. Dedupe on identity so we don't churn
        // Alpine reactivity per node.
        const snap = evt.snapshot || {};
        if ("diff_stats" in snap) {
          const stats = normalizeDiffStats(snap.diff_stats);
          if (stats && (this.diffStats?.added !== stats.added || this.diffStats?.removed !== stats.removed)) {
            this.diffStats = stats;
          }
        }
        if ("merge_request" in snap) {
          const raw = snap.merge_request;
          const key = raw ? `${raw.merge_request_id}:${raw.source_branch}:${raw.draft}` : "null";
          if (this._lastMrKey !== key) {
            this._lastMrKey = key;
            const mr = normalizeStateMr(raw);
            this._applyRepoState({ merge_request: mr, ref: mr ? mr.working_branch : undefined });
          }
        }
      } else {
        // Cheap visibility for unrecognised AG-UI events so future upstream
        // additions don't vanish silently from the chat UI.
        console.debug("chat: unhandled AG-UI event", type);
      }
      this.scrollToBottom();
    },

    _applyRepoState(value) {
      // Replace `thread` wholesale so Alpine reactivity propagates the new
      // `ref` and `merge_request` to the composer pills. `merge_request` is
      // applied only when the caller explicitly provided the key — an absent
      // key preserves the current pill, an explicit null clears it.
      if (this.thread) {
        const next = { ...this.thread, ref: value.ref || this.thread.ref };
        if ("merge_request" in value) next.merge_request = value.merge_request;
        this.thread = next;
      }
    },

    // Keyed by the Run row once the server names it, so the marker matches the one a reload renders.
    _runStatusId() {
      const run = this._activeRun;
      return `run-status-${run ? run.recordId || run.runId : uuid()}`;
    },

    _pushRunStatus(status, message, { silent = false } = {}) {
      const id = this._runStatusId();
      const existing = this.turns.find((t) => t.id === id);
      if (existing) {
        Object.assign(existing, { status, message, silent });
      } else {
        this.turns.push({ id, role: "run_status", status, message, silent });
      }
      this.scrollToBottom();
    },

    publishFailed(entry) {
      return entry.status === "failed" || entry.status === "not_published";
    },

    _hasFailedPublish() {
      if (!this._activeRun) return false;
      const id = this._runStatusId();
      return this.turns.some((t) => (t.publish || []).some((p) => p.id === id));
    },

    _hasRunStatusMarker() {
      if (!this._activeRun) return false;
      const id = this._runStatusId();
      return this.turns.some((t) => t.id === id) || this._hasFailedPublish();
    },

    _appendTextSegment(turn, content) {
      turn.segments.push({ type: "text", content });
      return turn.segments[turn.segments.length - 1];
    },

    // Where the viewport lands on page load. A live session belongs at the
    // bottom, so streamed output arrives in view. A finished one opens at the
    // *top of the last run's ending* instead: that final answer is what
    // the reader came for, and anchoring to the bottom buries its opening
    // lines above the fold whenever it is taller than the viewport.
    // A `#run-<id>` hash outranks both, once that run's turn has rendered.
    parkViewport() {
      if (config.sessionLive && !this._pendingRunAnchor) {
        this.scrollToBottom({ force: true });
        return;
      }
      // Two frames deep, because anything that changes height *above* the
      // target after we measure drags it back off the top edge. One rAF clears
      // the userClamp children, which queue their collapse on $nextTick; their
      // "Show more" toggles then reveal a frame later, growing each collapsed
      // bubble again. Chrome and Firefox would absorb that second shift with
      // scroll anchoring, but Safari has none — so settle it here instead of
      // depending on the browser to paper over it.
      requestAnimationFrame(() => requestAnimationFrame(() => {
        if (this.revealRunAnchor()) return;
        if (config.sessionLive) {
          this.scrollToBottom({ force: true });
          return;
        }
        const el = this._scrollEl;
        if (!el) return;
        const rendered = el.querySelectorAll("[data-run-ending]");
        const target = rendered[rendered.length - 1];
        if (!target) {
          // A run that failed before answering: the tail is still the most
          // useful place to be.
          el.scrollTo({ top: el.scrollHeight, behavior: "auto" });
          return;
        }
        // [data-run-ending]'s scroll-margin-top leaves room above it, and the browser clamps at the
        // end of the scroll range, so a short final answer still lands bottom-anchored.
        target.scrollIntoView({ block: "start", behavior: "auto" });
      }));
    },

    // A run the hash names may render only on a later turns fetch, so each fetch retries until it lands.
    revealRunAnchor() {
      if (!this._pendingRunAnchor) return false;
      const target = document.getElementById(this._pendingRunAnchor);
      if (!target) return false;
      this._settleRunAnchor();
      this._autoFollow = false;
      cancelAnimationFrame(this._scrollFrame);
      this._scrollFrame = 0;
      target.scrollIntoView({ block: "start", behavior: "auto" });
      return true;
    },

    _settleRunAnchor() {
      this._pendingRunAnchor = "";
      this._runAnchorWatch?.abort();
      this._runAnchorWatch = null;
    },

    runAnchorId(turn) {
      return turn.run_id ? `run-${turn.run_id}` : null;
    },

    scrollToBottom({ force = false } = {}) {
      if (!force && !this._autoFollow) return;
      if (this._scrollFrame) return;
      this._scrollFrame = requestAnimationFrame(() => {
        this._scrollFrame = 0;
        const el = this._scrollEl;
        if (!el) return;
        el.scrollTo({
          top: el.scrollHeight,
          behavior: force ? scrollBehavior() : "auto",
        });
        if (force) this._autoFollow = true;
      });
    },
  };
  };

  // Measured once: user text never changes and the keyed x-for keeps each node across a fetch's `turns` swap. Both the
  // line budget and the line height are read from CSS, so the overflow test cannot drift from .chat-text--clamped.
  const userClamp = (id) => ({
    id,
    collapsed: false,
    overflowing: false,
    init() {
      this.$nextTick(() => {
        const el = this.$el.querySelector(".chat-text");
        if (!el) return;
        const styles = getComputedStyle(el);
        // Guard against a falsy 0 slipping through `||`: a 0-line budget is
        // nonsensical but would read back as the fallback 7 while the CSS clamp
        // honours 0, diverging the two. Number.isFinite rejects NaN (unreadable
        // property) too.
        const parsedLines = parseInt(styles.getPropertyValue("--chat-user-clamp-lines"), 10);
        const maxLines = Number.isFinite(parsedLines) && parsedLines > 0 ? parsedLines : 7;
        const lineHeight = parseFloat(styles.lineHeight) || 26;
        // +1 absorbs sub-pixel rounding so a bubble exactly maxLines tall is
        // left alone rather than clamped.
        if (el.scrollHeight > lineHeight * maxLines + 1) {
          this.overflowing = true;
          this.collapsed = true;
        }
      });
    },
  });

  // Ticking "how long has this run been going" clock behind the working and waiting
  // line. `track()` takes an ISO string or epoch ms and 0 to stop; each tick
  // re-derives from the origin rather than incrementing, so interval
  // clamping in a background tab costs accuracy nothing. Origin and handle stay
  // closure-local: only `seconds` needs to be reactive.
  const elapsed = () => {
    let origin = 0;
    let timer = null;
    return {
      seconds: 0,
      get label() {
        return window.TranscriptLabels.duration(this.seconds);
      },
      track(next) {
        const parsed = typeof next === "string" ? Date.parse(next) : next;
        const at = Number.isFinite(parsed) ? parsed : 0;
        if (at === origin) return;
        origin = at;
        clearInterval(timer);
        timer = null;
        this.seconds = 0;
        if (!at) return;
        const tick = () => {
          this.seconds = Math.max(0, Math.floor((Date.now() - origin) / 1000));
        };
        tick();
        timer = setInterval(tick, 1000);
      },
      destroy() {
        clearInterval(timer);
      },
    };
  };

  document.addEventListener("alpine:init", () => {
    window.Alpine.data("chat", chat);
    window.Alpine.data("userClamp", userClamp);
    window.Alpine.data("elapsed", elapsed);
  });
})();
