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
  const SETUP_EVENT = "daiv_setup";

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
  // floor in input.css covers the empty box, whose placeholder JS can't measure where it wraps.
  const NATIVE_FIELD_SIZING = CSS.supports("field-sizing", "content");

  const scrollBehavior = () => (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth");

  const uuid = () => crypto.randomUUID();

  const HTTP_ERROR_MESSAGES = {
    403: gettext("You don't have access to this conversation."),
    404: gettext("Conversation not found."),
    409: gettext("Another run is already in progress for this thread. Wait for it to finish, or try again."),
  };

  const CANT_CONTINUE = new Set([403, 404]);
  const STALE_THREAD = gettext("You can't answer this session now. Reload the page to see why.");
  const CONNECTION_LOST = gettext("Connection lost — please retry.");

  // The live marker reads as the reload's (sessions.transcript), whose msgids are core.constants' values.
  const RUN_ERRORS = {
    run_failed: gettext("Run failed. Check server logs for details."),
    run_interrupted: gettext("Run was interrupted before completing."),
    run_cancelled: gettext("Stopped by user."),
  };

  // Must match core.provider_failures.failure_message's text, so live and reloaded errors share one translation.
  const PROVIDER_ERRORS = {
    provider_out_of_credits: gettext(
      "%(provider)s is out of credits, so DAIV couldn't finish this run. An admin needs to top up the %(provider)s account.",
    ),
    provider_spend_limit_reached: gettext(
      "DAIV has reached the spending limit set on its %(provider)s key, so it couldn't finish this run. An admin needs to raise the limit or wait for it to reset.",
    ),
    provider_auth_failed: gettext(
      "%(provider)s rejected DAIV's API key, so DAIV couldn't finish this run. An admin needs to update the key in the provider settings.",
    ),
    provider_rate_limited: gettext("%(provider)s is rate-limiting DAIV right now. Try again in a few minutes."),
    provider_provider_unavailable: gettext("%(provider)s is having problems right now. Try again in a few minutes."),
  };

  const runErrorMessage = (evt) => {
    if (Object.hasOwn(RUN_ERRORS, evt.code)) return RUN_ERRORS[evt.code];
    if (Object.hasOwn(PROVIDER_ERRORS, evt.code) && evt.provider) {
      return interpolate(PROVIDER_ERRORS[evt.code], { provider: evt.provider }, true);
    }
    return evt.message || RUN_ERRORS.run_failed;
  };

  const formatHttpError = async (resp, messages = HTTP_ERROR_MESSAGES) => {
    const friendly = messages[resp.status];
    if (friendly) return friendly;
    try {
      const data = await resp.clone().json();
      if (typeof data?.detail === "string" && data.detail) return data.detail;
    } catch {
      /* fall through */
    }
    return interpolate(gettext("Request failed (status %(status)s). Please retry."), { status: resp.status }, true);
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

  // Every plugin this user could load; one with nothing that loads carries `available: false` and has no row.
  const loadPluginCatalog = () => {
    const rows = loadJSONScript("chat-plugins", []);
    return Array.isArray(rows) ? rows : [];
  };

  // The thread's stored overrides, already resolved against the live pool server-side.
  const loadSelection = (id) => {
    const stored = loadJSONScript(id, null);
    return Array.isArray(stored) ? stored.filter((n) => typeof n === "string") : null;
  };

  // Menu-while-token form of the backend bare-command parser (slash_commands/parser.py): a space
  // or newline closes the menu, while a plugin's "<plugin>:<name>" may hold any other character.
  const SLASH_TOKEN_RE = /^\s*\/([^\s@/\\]*)$/;

  // Shape-filtered like loadSelection: a row without a name would throw inside the
  // getters the menu, its $watch and its x-for all read, rather than degrade to no menu.
  const loadSlashCatalog = () => {
    const rows = loadJSONScript("chat-slash-commands", []);
    if (!Array.isArray(rows)) return [];
    return rows.filter((row) => row && typeof row.name === "string");
  };

  const FILE_OPS = {
    added: pgettext("file change", "added"),
    deleted: pgettext("file change", "deleted"),
    renamed: pgettext("file change", "renamed"),
    modified: pgettext("file change", "modified"),
  };

  const LABELS = {
    files: (n) => ngettext("%(count)s file", "%(count)s files", n),
    allDone: gettext("All steps done"),
    stopped: gettext("Stopped"),
    stoppedAt: gettext("Stopped at: %(step)s"),
    filesChanged: gettext("Files changed"),
    ariaContext: gettext("Context: %(percent)s of %(window)s used"),
    ariaContextNoWindow: (n) => ngettext("Context: %(count)s token used", "Context: %(count)s tokens used", n),
    headroomOk: gettext("Plenty of room"),
    headroomWarn: gettext("Getting full — consider a new session"),
    headroomDanger: gettext("Nearly full — start a new session"),
    headroomOver: gettext("Over the window — the next request may be rejected"),
    turns: (n) => ngettext("%(count)s turn", "%(count)s turns", n),
    unrecorded: (n) => ngettext("%(count)s turn with unrecorded usage", "%(count)s turns with unrecorded usage", n),
    cached: gettext("cached"),
    output: gettext("output"),
    waiting: gettext("Waiting in queue"),
    auto: gettext("Auto"),
    autoResolved: gettext("Auto · %(name)s"),
    chatOver: (n) =>
      ngettext(
        "A chat holds up to %(max)s repositories. Remove %(count)s to chat.",
        "A chat holds up to %(max)s repositories. Remove %(count)s to chat.",
        n,
      ),
    handoffOver: (n) =>
      ngettext(
        "A hand-off takes up to %(max)s repositories. Remove %(count)s to hand off.",
        "A hand-off takes up to %(max)s repositories. Remove %(count)s to hand off.",
        n,
      ),
    chatDuplicate: gettext("%(repo)s is listed twice. A chat holds each repository once."),
    autoPerRepo: gettext("Auto · per repository"),
    stoppedRun: pgettext("working line", "stopped"),
    errorRun: pgettext("working line", "error"),
    catchingUp: pgettext("working line", "catching up on the running session…"),
    idle: pgettext("working line", "idle"),
    justNow: gettext("just now"),
  };

  const fill = (template, values) => interpolate(template, values, true);

  const COMPACT_FORMAT = new Intl.NumberFormat(PAGE_LANG, { notation: "compact", maximumFractionDigits: 1 });
  const EXACT_FORMAT = new Intl.NumberFormat(PAGE_LANG);
  const PERCENT_FORMAT = new Intl.NumberFormat(PAGE_LANG, { style: "percent", maximumFractionDigits: 0 });
  const COST_FORMAT = new Intl.NumberFormat(PAGE_LANG, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const DATE_FORMAT = namedDateFormat("DATE_FORMAT");
  const DATETIME_FORMAT = namedDateFormat("DATETIME_FORMAT");
  const RELATIVE_FORMAT = new Intl.RelativeTimeFormat(PAGE_LANG, { numeric: "always" });
  const compactNumber = (n) => COMPACT_FORMAT.format(n);
  const exactNumber = (n) => EXACT_FORMAT.format(n);
  const countLabel = (label, n) => interpolateCounts(label(n), { count: n });
  const percent = (pct) => PERCENT_FORMAT.format(pct / 100);
  const formatCost = (raw) => {
    if (raw == null) return null;
    const n = Number(raw);
    if (!Number.isFinite(n)) return null;
    if (n > 0 && n < 0.01) return `<$${COST_FORMAT.format(0.01)}`;
    return `$${COST_FORMAT.format(n)}`;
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
  const unsent = new window.UnsentText(config.userId, config.thread?.thread_id || "new");
  const component = {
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
    readOnly: Boolean(config.readOnly),
    selectedSandboxEnvId: config.selectedSandboxEnvId || "",
    // The locked model and env labels, kept current by ``daiv:agent-changed`` / ``daiv:env-changed``: on a new chat
    // the server-rendered text is the empty-thread fallback, not what the user picked before the first turn.
    lockedAgentLabel: config.initialAgentLabel || "",
    lockedAgentLevel: config.initialAgentLevel || "",
    lockedEnvLabel: config.initialEnvLabel || LABELS.auto,
    // What the user picked in the model picker, forwarded on submit; empty while its default serves.
    _agentModel: "",
    _agentThinkingLevel: "",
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
    draftMessage: unsent.text,
    draftRepos: [],
    get draftRepoId() {
      return this.draftRepos[0]?.repo_id || "";
    },
    get draftRef() {
      return this.draftRepos[0]?.ref || "";
    },
    // A new chat's first turn was refused: the Workspace card shows again and the next send re-reads it.
    firstTurnRefused: false,
    _sessionStarted: false,
    // A new session's mode: "chat" runs one live session; "handoff" starts one background session per repository.
    workspaceMode: config.workspaceMode === "handoff" ? "handoff" : "chat",
    handingOff: false,
    handOffError: "",
    leaving: false,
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
    setupSpoken: "",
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
    // Which composer surface is open: "" | "tools" | "context" | "progress" (the drawer). One at a time.
    sheet: "",
    // "/" autocomplete: its rows are server-rendered into the page.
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
      if (this.draftRepoId !== previousMain && this.workspaceMode === "chat") this._resolveAutoEnv(this.draftRepoId);
    },

    get awaitsFirstTurn() {
      return !this.thread || this.firstTurnRefused;
    },

    // Whether Send hands the draft off: a new session in Hand off mode, or one whose first chat turn was refused.
    get sendsHandOff() {
      return this.awaitsFirstTurn && this.workspaceMode === "handoff";
    },

    // Sending empties the box while the page waits or leaves. Every condition is here, as `x-show` on the
    // slot hides a frame late.
    get offersStarterTasks() {
      if (this.draftMessage || this.handingOff || this.leaving) return false;
      return this.awaitsFirstTurn && this.turns.length === 0;
    },

    // Each repository gets the same message, so one merge request's number fits only one of them.
    get offersOneRepositoryTasks() {
      return !(this.sendsHandOff && this.draftRepos.length > 1);
    },

    get needsRepository() {
      return Boolean(this.draftMessage.trim()) && !this.draftRepoId;
    },

    addRepository() {
      window.dispatchEvent(new CustomEvent("daiv:open-repo-picker", {
        detail: { onClose: () => this.$nextTick(() => this._focusAfterRepoPicker()) },
      }));
    },

    _focusAfterRepoPicker() {
      // Another control took the focus, as when a click on it closed the picker.
      const focused = document.activeElement;
      if (focused && focused !== document.body && !focused.closest(".picker-popover")) return;
      const next = this.draftRepoId ? this.$refs.prompt : this.$refs.sendNeed?.querySelector("button");
      next?.focus();
    },

    get workspaceCap() {
      return this.workspaceMode === "chat" ? config.maxChatRepos : config.maxHandoffRepos;
    },

    // Why the current list can't go back to Chat, or "": switching never trims the list, the user does.
    get chatBlockedReason() {
      const extra = this.draftRepos.length - config.maxChatRepos;
      if (extra > 0) return interpolateCounts(LABELS.chatOver(extra), { max: config.maxChatRepos, count: extra });
      const seen = new Set();
      for (const { repo_id: repo } of this.draftRepos) {
        if (seen.has(repo)) return fill(LABELS.chatDuplicate, { repo });
        seen.add(repo);
      }
      return "";
    },

    // Why the current list can't be handed off, or "": a chat may hold more repositories than a hand-off takes.
    get handoffBlockedReason() {
      const extra = this.draftRepos.length - config.maxHandoffRepos;
      return extra > 0 ? interpolateCounts(LABELS.handoffOver(extra), { max: config.maxHandoffRepos, count: extra }) : "";
    },

    get otherModeBlockedReason() {
      return this.workspaceMode === "chat" ? this.handoffBlockedReason : this.chatBlockedReason;
    },

    // A hand-off resolves each repository's environment on its own, so one repository's label would mislead.
    get workspaceAutoEnvLabel() {
      return this.workspaceMode === "handoff" ? LABELS.autoPerRepo : this.autoEnvLabel;
    },

    setWorkspaceMode(mode) {
      if (mode === this.workspaceMode || this.otherModeBlockedReason) return;
      this.workspaceMode = mode;
      const chat = mode === "chat";
      if (chat) this._resolveAutoEnv(this.draftRepoId);
      window.dispatchEvent(new CustomEvent("daiv:workspace-limits", {
        detail: { maxRepos: this.workspaceCap, uniqueRepos: chat, showMain: chat },
      }));
    },

    async _resolveAutoEnv(repoId) {
      this.autoEnvLabel = this._autoEnvLabels.get(repoId) || "";
      if (!repoId || !config.envResolveUrl || this._autoEnvLabels.has(repoId)) return;
      try {
        const resp = await fetch(`${config.envResolveUrl}?repo=${encodeURIComponent(repoId)}`);
        if (!resp.ok) return;
        const data = await resp.json();
        const label = data?.name ? fill(LABELS.autoResolved, { name: data.name }) : "";
        this._autoEnvLabels.set(repoId, label);
        if (this.draftRepoId === repoId) this.autoEnvLabel = label;
      } catch {
        // Plain "Auto" stays; sending never waits on this.
      }
    },

    applyAgentSelection(detail) {
      this._agentModel = detail?.model || "";
      this._agentThinkingLevel = detail?.thinking_level || "";
      this.lockedAgentLabel = detail?.label || "";
      this.lockedAgentLevel = detail?.level || "";
    },

    // Whose default model the picker shows: a chat runs on its main repository's.
    get agentRepos() {
      return this.workspaceMode === "chat" ? this.draftRepos.slice(0, 1) : this.draftRepos;
    },

    get drawerDiffStats() {
      return config.diffInDetails ? null : this.diffStats;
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

    // ---------- "/" autocomplete --------------------------------------

    get slashToken() {
      const m = SLASH_TOKEN_RE.exec(this.draftMessage);
      return m ? m[1].toLowerCase() : null;
    },

    get slashRows() {
      return this.slashCatalog.filter((row) => !row.plugin || this.isPluginOn(row.plugin));
    },

    // Empty whenever the menu should be closed, so the list's `x-for` stops diffing rows
    // into a panel nobody can see and `slashMenuOpen` derives from this alone.
    get slashMatches() {
      if (this.slashDismissed || this.streaming || this.resuming) return [];
      const token = this.slashToken;
      if (token === null) return [];
      if (!token) return this.slashRows;
      const starts = [];
      const contains = [];
      for (const row of this.slashRows) {
        const name = row.name.toLowerCase();
        if (name.startsWith(token)) starts.push(row);
        else if (name.includes(token)) contains.push(row);
      }
      return [...starts, ...contains];
    },

    // A token that matches nothing hides the menu entirely: unlike the Tools filter's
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
        // Through the form, where the model picker can hold back a message no model would answer.
        // Not a key held since it picked a starter task or a command, which moved the focus here.
        if (!e.repeat && this.canSend()) e.target.form.requestSubmit();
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
      this.fillPrompt(`/${row.name} `);
    },

    fillPrompt(beforeCursor, afterCursor = "") {
      this.draftMessage = beforeCursor + afterCursor;
      const el = this.$refs.prompt;
      if (el) {
        // Now, not on the next tick: letters typed at once would miss the box.
        el.value = this.draftMessage;
        el.focus();
        el.setSelectionRange(beforeCursor.length, beforeCursor.length);
      }
      this.$nextTick(() => this.autosize());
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

    // A streamed call lacks what the server adds to it: a link to a skill's page, a delegate call's legs from the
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
          if (fresh.skill_url && !seg.skill_url) {
            seg.skill_url = fresh.skill_url;
            seg.skill_in = fresh.skill_in;
          }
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
        this.lockedEnvLabel = LABELS.auto;
      } else if (!detail?.name) {
        console.warn("daiv:env-changed: id %o has no matching env; falling back to Auto label", detail.id);
        this.lockedEnvLabel = LABELS.auto;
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

      this.$watch("draftMessage", () => unsent.keep(this.draftMessage));
      if (this.draftMessage) this.$nextTick(() => this.autosize());
      // Only a reload follows the message to its session: New session opened afresh is for another one.
      this._dropTaken().then((threadId) => {
        const reloaded = window.performance?.getEntriesByType("navigation")[0]?.type === "reload";
        if (threadId && !config.thread && reloaded) this._openSession(threadId);
      });

      // Seed + 60s ticker (the `now` field explains why reassignment re-renders labels).
      this.now = Date.now();
      this._nowTimer = setInterval(() => { this.now = Date.now(); }, 60000);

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
          record_id: config.activeRunRecordId,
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
    _followRun({ id, record_id, stoppable, started_at }) {
      this.waitingSince = "";
      this.queuedRunId = "";
      this.runStoppable = stoppable;
      this.sessionLive = true;
      this.resuming = true;
      this.runStartedAt = Date.parse(started_at || "") || Date.now();
      this._resumeRun(id, record_id);
    },

    // An attached stream owns this state while it runs.
    applySessionState(data) {
      // A first run pins the model it resolved once it is under way.
      if (data.agent_model) this.lockedAgentLabel = data.agent_model;
      if (data.agent_thinking_level) this.lockedAgentLevel = data.agent_thinking_level;
      if (this.streaming || this.resuming) return;
      if ("active" in data) this.sessionLive = Boolean(data.active);
      if ("merge_request" in data) {
        this._applyRepoState({ merge_request: data.merge_request, ref: data.thread_ref });
      }
      if ("diff_stats" in data) this.diffStats = normalizeDiffStats(data.diff_stats);
      const usage = normalizeContextUsage(data.context_usage);
      if (usage) this.contextUsage = usage;
      if ("waiting_since" in data) this.waitingSince = data.waiting_since || "";
    },

    async _resumeRun(runId, recordId) {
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

      this.turns.push({ id: uuid(), role: "assistant", run_id: recordId, segments: [], streaming: true });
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
          // Until its setup is over, a run sends custom events only.
          if (!turn.ready && evt.type !== AGUI.CUSTOM) turn.ready = true;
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
        stale: gettext("The run stopped responding — refresh to check its final state."),
        connection_lost: gettext("Lost connection to the server — refresh to continue."),
        error: gettext("The live stream failed — refresh to check the run's state."),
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

    get unready() {
      const block = this.runBlocks.findLast(({ event }) => !event);
      return !this.waiting && Boolean(block?.preparing || (block?.setup && block.setup.outcome !== "ready"));
    },

    get runStatus() {
      if (this.waiting) return { tone: "idle", label: LABELS.waiting };
      const last = this.turns[this.turns.length - 1];
      if (last?.role === "run_status") {
        return last.status === "aborted"
          ? { tone: "idle", label: LABELS.stoppedRun }
          : { tone: "error", label: LABELS.errorRun };
      }
      if (this.resuming && !this.streaming) {
        return { tone: "thinking", label: LABELS.catchingUp };
      }
      if (!this.streaming) return { tone: "idle", label: LABELS.idle };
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

      const running = todos.findIndex((t) => this.todoStatus(t) === "in_progress");
      const at = running >= 0 ? running : todos.findIndex((t) => this.todoStatus(t) !== "completed");
      const current = todos[at];
      let text = LABELS.filesChanged;
      if (current) text = stopped ? fill(LABELS.stoppedAt, { step: current.content }) : current.content;
      else if (stopped) text = LABELS.stopped;
      else if (todos.length) text = LABELS.allDone;

      return {
        tone: live ? "live" : stopped ? "warn" : "idle",
        step: todos.length ? `${current ? at + 1 : todos.length}/${todos.length}` : "",
        text,
        files: files.length ? countLabel(LABELS.files, files.length) : "",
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
          aria: countLabel(LABELS.ariaContextNoWindow, u.usedTokens),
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
        label: percent(pct),
        showValue: tone !== "",
        aria: fill(LABELS.ariaContext, {
          percent: percent(pct),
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
      if (m.ratio >= 1) return { tone: "danger", text: LABELS.headroomOver };
      if (m.tone === "danger") return { tone: "danger", text: LABELS.headroomDanger };
      if (m.tone === "warn") return { tone: "warn", text: LABELS.headroomWarn };
      return { tone: "ok", text: LABELS.headroomOk };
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
      return `${LABELS.cached} ${exactNumber(u.cachedTokens)} · ${LABELS.output} ${exactNumber(u.outputTokens)}`;
    },

    // ---------- Spend ---------------------------------------------------

    get spendSummary() {
      const s = this.spend;
      if (!s) return "";
      return [countLabel(LABELS.turns, s.turns), exactNumber(s.total_tokens || 0)].join(" · ");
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
      return n ? countLabel(LABELS.unrecorded, n) : "";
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

    // A followed run's block changes its own key once its turns come from the checkpoint.
    setupKey(block) {
      return `setup-${block.runId || block.key}`;
    },

    opensSetup(block) {
      return Boolean(block.setup?.steps.length) && (block.preparing || block.setup.outcome === "failed");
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
      return `${T.t("worked_for", { duration: T.duration(T.wholeSeconds(started, ended)) })} · ${steps}`;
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
      if (this.readOnly || this.archived || this.streaming || this.resuming) return false;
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
    relativeTime(iso) {
      if (!iso) return "";
      const then = new Date(iso).getTime();
      if (!Number.isFinite(then)) return "";
      const sec = Math.floor(Math.max(0, this.now - then) / 1000);
      if (sec < 60) return LABELS.justNow;
      const min = Math.floor(sec / 60);
      if (min < 60) return RELATIVE_FORMAT.format(-min, "minute");
      const hr = Math.floor(min / 60);
      if (hr < 24) return RELATIVE_FORMAT.format(-hr, "hour");
      const day = Math.floor(hr / 24);
      if (day < 30) return RELATIVE_FORMAT.format(-day, "day");
      return DATE_FORMAT.format(new Date(iso));
    },

    absoluteTime(iso) {
      if (!iso) return "";
      const d = new Date(iso);
      return Number.isFinite(d.getTime()) ? DATETIME_FORMAT.format(d) : "";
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

    fileOpTitle(file) {
      const op = (file.op || "modified").toLowerCase();
      const shown = Object.hasOwn(FILE_OPS, op) ? FILE_OPS[op] : file.op;
      return file.fromPath ? `${shown}: ${file.fromPath} → ${file.path}` : `${shown}: ${file.path}`;
    },

    todoStatus(todo) {
      const status = (todo.status || "pending").toLowerCase();
      return ["completed", "in_progress"].includes(status) ? status : "pending";
    },

    // ---------- User actions ------------------------------------------

    canSend(text = this.draftMessage) {
      if (!text.trim() || this.readOnly || this.archived || this.queueing || this.handingOff) return false;
      if (!this.awaitsFirstTurn) return true;
      return !!(this.draftRepoId && this.draftRef);
    },

    autosize() {
      const el = this.$refs.prompt;
      if (!el || NATIVE_FIELD_SIZING) return;
      el.style.height = "auto";
      el.style.height = el.scrollHeight + "px";
    },

    _updateUnsent(change) {
      unsent.keep(this.draftMessage);
      change();
      this.draftMessage = unsent.text;
      this.$nextTick(() => this.autosize());
    },

    // A message that may have reached the server before goes out under the same id.
    _sendFromBox(text) {
      const id = unsent.unsure.find((message) => message.text === text)?.id ?? uuid();
      this._updateUnsent(() => unsent.send({ id, threadId: this.thread.thread_id, text }));
      return id;
    },

    async _dropTaken() {
      const { unsure } = unsent;
      const found = await Promise.all(unsure.map((message) => this._findSent(message)));
      const taken = unsure.filter((_, index) => found[index]);
      for (const { id } of taken) this._updateUnsent(() => unsent.accepted(id));
      return taken.at(-1)?.threadId ?? "";
    },

    _openSession(threadId) {
      this.leaving = true;
      unsent.keep(this.draftMessage);
      unsent.moveTo(threadId);
      window.location.replace(`/dashboard/sessions/${threadId}/`);
    },

    async submit(text = null) {
      const fromBox = text === null;
      if (!this.canSend(text ?? this.draftMessage)) return;
      if (fromBox && unsent.unsure.length) {
        this.queueing = true;
        const threadId = await this._dropTaken();
        this.queueing = false;
        if (threadId && !config.thread) return this._openSession(threadId);
      }
      const message = text ?? this.draftMessage;
      if (!this.canSend(message)) return;
      if (this.streaming || this.resuming || this.waiting) return this._sendToNextRun(message, fromBox);

      if (this.sendsHandOff) return this._handOff(message);

      if (!this.thread) {
        // The session a first message that got no answer may still start.
        const threadId = unsent.unsure[0]?.threadId ?? uuid();
        this.thread = { thread_id: threadId, repo_id: this.draftRepoId, ref: this.draftRef };
      } else if (this.firstTurnRefused) {
        this.thread = { ...this.thread, repo_id: this.draftRepoId, ref: this.draftRef };
        this.firstTurnRefused = false;
      }

      const messageId = fromBox ? this._sendFromBox(message) : uuid();
      this.turns.push({
        id: messageId,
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
      const forwardedProps = this._pickedModel();

      const runId = uuid();

      this.streaming = true;
      this.runStoppable = true;
      this.runStartedAt = Date.now();
      this.setupSpoken = window.TranscriptLabels.t("setup_say_preparing");
      this._activeRun = { threadId: this.thread.thread_id, runId, own: true };

      let reason = "not_started";
      try {
        const handle = await this._deliver({ runId, messages: priorMessages, forwardedProps }, fromBox);
        if (!handle) this._detachTurn(assistantTurn);
        // The session page rejoins the run the server recorded, or lists the message it queued. The address changes only
        // now, so that a reload after a failure still finds New session.
        if (!config.thread && (handle || this._sessionStarted)) {
          reason = "handed-over";
          this._openSession(this.thread.thread_id);
          return;
        }
        if (!handle) {
          if (!config.thread) this.firstTurnRefused = true;
          return;
        }
        if (handle.queued) {
          reason = "queued";
          this._queueTurn(assistantTurn, handle.queued);
          return;
        }

        // The run now executes server-side detached from any connection; all
        // event consumption goes through the resumable relay stream.
        reason = await this._streamRun(this._activeRun, assistantTurn);
      } finally {
        if (reason !== "queued" && reason !== "handed-over") this._finishTurn(assistantTurn, reason);
      }
    },

    // The sessions list opens on the batch; until then the draft stays, so a refusal loses nothing.
    async _handOff(message) {
      this.handingOff = true;
      this.handOffError = "";
      const body = {
        prompt: message,
        repos: this.draftRepos,
        ...this._pickedModel(),
        ...this.toolsRequest(),
      };
      if (this.selectedSandboxEnvId) body.sandbox_environment_id = this.selectedSandboxEnvId;
      try {
        const resp = await fetch(config.batchEndpoint, {
          method: "POST",
          headers: { "Content-Type": "application/json", "Accept": "application/json", "X-CSRFToken": this.csrfToken },
          body: JSON.stringify(body),
          credentials: "include",
        });
        if (resp.ok) {
          const { batch_id: batchId } = await resp.json();
          if (this.draftMessage === message) this._updateUnsent(() => unsent.clear());
          window.location.assign(`${config.sessionsUrl}?batch=${encodeURIComponent(batchId)}`);
          return;
        }
        // The chat's own wording for a 404 or 409 is about a conversation; a hand-off has none.
        this.handOffError = await formatHttpError(resp, {});
      } catch (err) {
        console.error("chat: failed to hand off", err);
        this.handOffError = CONNECTION_LOST;
      }
      this.handingOff = false;
    },

    // Back to the page a hand-off left, as the browser kept it.
    onPageShow(event) {
      if (event.persisted) this.handingOff = false;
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

    _pickedModel() {
      const props = {};
      if (this._agentModel) props.agent_model = this._agentModel;
      if (this._agentThinkingLevel) props.agent_thinking_level = this._agentThinkingLevel;
      return props;
    },

    _postRun({ runId = uuid(), messages, forwardedProps }) {
      // Only what the user touched in the Tools menu: an absent key keeps the thread's stored overrides, while an
      // untouched selection would be re-diffed against a pool the admin may have changed.
      forwardedProps = { ...forwardedProps, ...this.toolsRequest() };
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

    // The server's answer, or ``undefined`` once the person is told why the message failed.
    async _deliver(run, fromBox) {
      const { handle, failure, unsure } = await this._postMessage(run);
      const { id } = run.messages.at(-1);
      if (fromBox) this._updateUnsent(() => (handle ? unsent.accepted(id) : unsent.refused(id, { unsure })));
      if (!handle) window.showToast?.(failure, "error");
      return handle;
    },

    // The server's answer, or the failure in words. Only a refusal says the server did not take the message: after a
    // lost connection or a gateway's error it is asked, and the failure is `unsure` when it has not, or can't say.
    async _postMessage(run) {
      let failure = CONNECTION_LOST;
      try {
        const resp = await this._postRun(run);
        if (resp.ok) return { handle: await resp.json().catch(() => ({})) };
        failure = config.thread && CANT_CONTINUE.has(resp.status) ? STALE_THREAD : await formatHttpError(resp);
        if (resp.status < 500) return { failure, unsure: false };
      } catch (err) {
        console.error("chat: failed to send a message", err);
      }
      const handle = await this._findSent({ id: run.messages.at(-1).id, threadId: this.thread.thread_id });
      return handle ? { handle } : { failure, unsure: true };
    },

    async _findSent({ id, threadId }) {
      try {
        const query = `thread_id=${encodeURIComponent(threadId)}&message_id=${encodeURIComponent(id)}`;
        const resp = await fetch(`${config.sentMessageEndpoint}?${query}`, { credentials: "include" });
        return resp.ok ? await resp.json() : null;
      } catch {
        return null;
      }
    },

    // While the session is busy a message waits for its next run, shown in Up next; the run on screen keeps its
    // stream. ``queue`` keeps it waiting even if that run ended before it arrived, so this page never misses a run.
    async _sendToNextRun(message, fromBox) {
      const id = fromBox ? this._sendFromBox(message) : uuid();
      this.queueing = true;
      const run = {
        messages: [{ id, role: "user", content: message }],
        // Behind a first message that fails, this one starts the session, which pins the model.
        forwardedProps: { queue: true, ...(config.thread ? {} : this._pickedModel()) },
      };
      const handle = await this._deliver(run, fromBox);
      this.queueing = false;
      if (!handle) return;
      if (handle.queued) this._announceQueued(handle.queued, message);
      if (config.thread) return;
      this._sessionStarted = true;
      if (this.firstTurnRefused) this._openSession(this.thread.thread_id);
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
      this._updateUnsent(() => unsent.takeBack({ id: uuid(), threadId: this.thread.thread_id, text }));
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
        // terminations → the grey "aborted" marker.
        if (evt.code === "run_withdrawn") {
          this._withdrawTurn(turn);
        } else if (evt.code === "run_cancelled") {
          this._pushRunStatus("aborted", runErrorMessage(evt), { silent: true });
        } else if (evt.code === "run_interrupted") {
          this._pushRunStatus("aborted", runErrorMessage(evt));
        } else if (!this._hasFailedPublish()) {
          this._pushRunStatus("failed", runErrorMessage(evt));
        }
      } else if (type === AGUI.CUSTOM && evt.name === "ref_fallback") {
        // The pinned branch was merged/deleted; the server fell back to the default branch
        // and re-pinned the session. Move the composer ref pill so the UI matches reality.
        const v = evt.value || {};
        if (v.using) this._applyRepoState({ ref: v.using });
        console.debug("chat: ref_fallback %o → %o", v.requested, v.using);
      } else if (type === AGUI.CUSTOM && evt.name === SETUP_EVENT) {
        this._applySetup(turn, evt.value);
      } else if (type === AGUI.CUSTOM && evt.name === "run_record") {
        if (this._activeRun && evt.value?.id) {
          this._activeRun.recordId = evt.value.id;
          if (this._activeRun.own) this.turns.findLast(({ role }) => role === "user").run_id = evt.value.id;
        }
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
        // Comes before or after the call's TOOL_CALL_RESULT; on replay may target a row rendered from the checkpoint.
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
            this._applyRepoState({ merge_request: mr, ref: mr?.working_branch });
          }
        }
      } else {
        // Cheap visibility for unrecognised AG-UI events so future upstream
        // additions don't vanish silently from the chat UI.
        console.debug("chat: unhandled AG-UI event", type);
      }
      this.scrollToBottom();
    },

    // A replay sends every list that led to the ended one; the page may already have that from the server. An ended
    // list only changes when the hooks of another plugin go off.
    _applySetup(turn, listing) {
      const shown = turn.setup?.outcome ? window.setupView(turn.setup) : this.runBlocks[this.runBlocks.length - 1]?.setup;
      const view = window.setupView(listing);
      if (shown?.outcome && !(view.outcome && view.hooksOff > shown.hooksOff)) return;
      turn.setup = listing;
      this.setupSpoken = view.spoken;
    },

    _applyRepoState(value) {
      // Replace `thread` wholesale so Alpine updates the composer pills. An absent key keeps its
      // value; a null `merge_request` clears the pill, and a blank `ref` is the default branch.
      if (this.thread) {
        const next = { ...this.thread, ref: value.ref ?? this.thread.ref };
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
  return window.mergeAlpine(
    component,
    window.toolsMenu({
      servers: { catalog: loadMcpCatalog(), selected: loadSelection("chat-mcp-selected") },
      plugins: { catalog: loadPluginCatalog(), selected: loadSelection("chat-plugins-selected") },
    }),
  );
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
