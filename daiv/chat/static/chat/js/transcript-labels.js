(function () {
  const LABELS = {
    sum_read: (n) => ngettext("read %(count)s file", "read %(count)s files", n),
    sum_edit: (n) => ngettext("edited %(count)s file", "edited %(count)s files", n),
    sum_create: (n) => ngettext("created %(count)s file", "created %(count)s files", n),
    sum_run: (n) => ngettext("ran %(count)s command", "ran %(count)s commands", n),
    sum_search: (n) => ngettext("searched for %(count)s pattern", "searched for %(count)s patterns", n),
    sum_list: (n) => ngettext("listed %(count)s folder", "listed %(count)s folders", n),
    sum_subagent: (n) => ngettext("ran %(count)s subagent", "ran %(count)s subagents", n),
    sum_fetch: (n) => ngettext("fetched %(count)s page", "fetched %(count)s pages", n),
    sum_web: gettext("searched the web"),
    sum_skill: (n) => ngettext("used a skill", "used %(count)s skills", n),
    sum_tools: gettext("loaded tools"),
    sum_platform: (n) => ngettext("called %(name)s", "called %(name)s %(count)s times", n),
    sum_mcp: gettext("used %(name)s"),
    sum_artifact: (n) => ngettext("opened %(count)s artifact", "opened %(count)s artifacts", n),
    sum_browser: (n) => ngettext("used the browser", "used the browser %(count)s times", n),
    sum_jobs: (n) => ngettext("checked delegated jobs", "checked delegated jobs %(count)s times", n),
    sum_cancel_jobs: (n) => ngettext("cancelled delegated jobs", "cancelled delegated jobs %(count)s times", n),
    sum_other: (n) => ngettext("used %(count)s tool", "used %(count)s tools", n),
    live_sum_read: (n) => ngettext("reading %(count)s file", "reading %(count)s files", n),
    live_sum_edit: (n) => ngettext("editing %(count)s file", "editing %(count)s files", n),
    live_sum_create: (n) => ngettext("creating %(count)s file", "creating %(count)s files", n),
    live_sum_run: (n) => ngettext("running %(count)s command", "running %(count)s commands", n),
    live_sum_search: (n) => ngettext("searching for %(count)s pattern", "searching for %(count)s patterns", n),
    live_sum_list: (n) => ngettext("listing %(count)s folder", "listing %(count)s folders", n),
    live_sum_subagent: (n) => ngettext("running %(count)s subagent", "running %(count)s subagents", n),
    live_sum_fetch: (n) => ngettext("fetching %(count)s page", "fetching %(count)s pages", n),
    live_sum_web: gettext("searching the web"),
    live_sum_skill: (n) => ngettext("loading a skill", "loading %(count)s skills", n),
    live_sum_tools: gettext("loading tools"),
    live_sum_platform: gettext("calling %(name)s"),
    live_sum_mcp: gettext("using %(name)s"),
    live_sum_artifact: (n) => ngettext("opening %(count)s artifact", "opening %(count)s artifacts", n),
    live_sum_browser: gettext("using the browser"),
    live_sum_jobs: gettext("checking delegated jobs"),
    live_sum_cancel_jobs: gettext("cancelling delegated jobs"),
    live_sum_other: (n) => ngettext("using %(count)s tool", "using %(count)s tools", n),
    sum_parts: gettext("%(first)s · %(second)s"),
    failed: (n) => ngettext("(%(count)s failed)", "(%(count)s failed)", n),
    worked_for: gettext("Worked for %(duration)s"),
    steps: (n) => ngettext("%(count)s step", "%(count)s steps", n),
    row_read: gettext("Read %(name)s"),
    live_read: gettext("Reading %(name)s"),
    row_edit: gettext("Edited %(name)s"),
    live_edit: gettext("Editing %(name)s"),
    row_create: gettext("Created %(name)s"),
    live_create: gettext("Creating %(name)s"),
    row_run: gettext("Ran %(command)s"),
    live_run: gettext("Running %(command)s"),
    row_grep: gettext("Searched for \"%(pattern)s\""),
    live_grep: gettext("Searching for \"%(pattern)s\""),
    row_glob: gettext("Found files matching %(pattern)s"),
    live_glob: gettext("Finding files matching %(pattern)s"),
    row_ls: gettext("Listed %(name)s"),
    live_ls: gettext("Listing %(name)s"),
    row_subagent: gettext("Subagent · %(name)s"),
    row_skill: gettext("Used skill"),
    live_skill: gettext("Loading skill"),
    row_web: gettext("Searched the web"),
    live_web: gettext("Searching the web"),
    row_fetch: gettext("Fetched"),
    live_fetch: gettext("Fetching"),
    row_tools: gettext("Loaded tools"),
    live_tools: gettext("Loading tools"),
    row_browser_open: gettext("Opened %(url)s"),
    live_browser_open: gettext("Opening %(url)s"),
    row_browser_actions: (n) => ngettext("Ran %(count)s browser action", "Ran %(count)s browser actions", n),
    live_browser_actions: (n) =>
      ngettext("Running %(count)s browser action", "Running %(count)s browser actions", n),
    row_browser_script: gettext("Ran a browser script"),
    live_browser_script: gettext("Running a browser script"),
    row_browser_snapshot: gettext("Read the page"),
    live_browser_snapshot: gettext("Reading the page"),
    row_browser_screenshot: gettext("Took a screenshot"),
    live_browser_screenshot: gettext("Taking a screenshot"),
    row_artifact_open: gettext("Opened artifact"),
    live_artifact_open: gettext("Opening artifact"),
    row_published: gettext("Published"),
    live_published: gettext("Publishing"),
    row_delegate: gettext("Delegated jobs"),
    live_delegate: gettext("Delegating jobs"),
    row_check_jobs: gettext("Checked delegated jobs"),
    live_check_jobs: gettext("Checking delegated jobs"),
    delegated_count: (n) => ngettext("Delegated %(count)s job", "Delegated %(count)s jobs", n),
    row_cancel_jobs: gettext("Cancelled delegated jobs"),
    live_cancel_jobs: gettext("Cancelling delegated jobs"),
    row_question: gettext("Asked a question"),
    live_question: gettext("Asking a question"),
    row_mcp: gettext("%(server)s · %(tool)s"),
    thinking: gettext("Thinking…"),
    thought_for: gettext("Thought for %(duration)s"),
    thought: gettext("Thought"),
    detail_passed: gettext("passed"),
    detail_exit: gettext("exit %(code)s"),

    body_wrong: gettext("What went wrong"),
    body_changed: gettext("Changed"),
    body_input: gettext("Input"),
    body_context: gettext("Loaded into context"),
    body_raw: gettext("Raw"),
    body_args: gettext("Arguments"),
    body_result: gettext("Result"),
    body_media: gettext("Attached"),
    media_image: gettext("Image"),
    media_screenshot: gettext("Screenshot"),
    media_pdf: gettext("PDF"),
    media_audio: gettext("Audio"),
    media_video: gettext("Video"),
    media_file: gettext("File"),
    media_not_saved: gettext("Not saved"),
    media_too_large: gettext("Too large to keep"),
    media_run_limit: gettext("Not kept: the run reached its limit"),
    media_unsupported_type: gettext("Can't be shown"),
    media_failed: gettext("Couldn't be kept"),
    size_lines: (n) => ngettext("%(count)s line", "%(count)s lines", n),
    count_files: (n) => ngettext("%(count)s file", "%(count)s files", n),
    count_matches: (n) => ngettext("%(count)s match", "%(count)s matches", n),
    count_entries: (n) => ngettext("%(count)s entry", "%(count)s entries", n),
    count_results: (n) => ngettext("%(count)s result", "%(count)s results", n),
    size_kb: gettext("%(size)s KB"),
    offloaded: gettext("Too large to load whole: the model saw only a preview. The full result is in %(path)s."),
    unanswered: gettext("No result: the run ended before this call returned."),
    show_all: (n) => ngettext("Show all %(count)s lines", "Show all %(count)s lines", n),
    and_more: (n) => ngettext("and %(count)s more", "and %(count)s more", n),

    skill_whole: gettext("The whole skill, always: skills are never cut to a file."),
    open_in_skills: gettext("Open %(name)s in Skills ↗"),
    show_prompt: gettext("Show the whole prompt"),
    subagent_hidden: gettext("What the subagent did inside is not shown."),
    web_page: gettext("Page"),
    web_asked: gettext("Asked"),
    web_summary: gettext("a summary of the page"),
    redirected_to: gettext("Redirected to"),
    jump_to_error: gettext("Jump to first error"),
    log_earlier: (n) => ngettext("%(count)s earlier line not shown", "%(count)s earlier lines not shown", n),
    open_link: gettext("Open ↗"),
    saved_to_file: gettext("Saved to %(path)s as asked: the model saw only a preview."),

    read_only: gettext("read-only tool"),
    can_change: gettext("can change things"),
    size_tool_schemas: (n) => ngettext("%(count)s tool schema", "%(count)s tool schemas", n),
    artifact_new: gettext("new"),
    artifact_updated: gettext("updated"),
    artifact_download: gettext("Download"),
    jobs_goal: gettext("Goal"),
    jobs_repository: gettext("Repository"),
    jobs_branch: gettext("Branch"),
    jobs_job: gettext("Job"),
    jobs_status: gettext("Status"),
    jobs_session: gettext("Session"),
    jobs_open_session: gettext("Session →"),
    jobs_default_branch: gettext("default branch"),
    jobs_after_turn: gettext("starts after this turn"),
    jobs_started: (n) => ngettext("batch %(id)s · %(count)s started", "batch %(id)s · %(count)s started", n),
    jobs_none_started: gettext("No job started."),
    jobs_batch: gettext("batch %(id)s"),
    jobs_mr: gettext("merge request"),
    show_reply: gettext("Show the whole reply"),
    delegated_jobs: pgettext("delegated jobs card", "Delegated jobs"),
    delegated_failed: gettext("Couldn't delegate: %(error)s"),
    delegated_unfinished: gettext("The call didn't finish."),
    leg_queued: gettext("Queued"),
    leg_waits: gettext("Starts after this turn"),
    leg_running: gettext("Running"),
    leg_waiting_input: gettext("Waiting for an answer"),
    leg_stopping: gettext("Stopping"),
    leg_finished: gettext("Finished"),
    leg_failed: pgettext("delegated job state", "Failed"),
    leg_cancelled: gettext("Cancelled"),
    leg_lost: gettext("Lost"),
    leg_not_run_merged: gettext("Not run: merge request merged"),
    leg_not_run_closed: gettext("Not run: merge request closed"),
    leg_not_run_archived: gettext("Not run: session archived"),
    leg_follow_up: gettext("Leg follow-up"),
    details_merge_requests: (n) => ngettext("%(count)s MR", "%(count)s MRs", n),
    suggested_answer: gettext("Suggested answer"),
    publish_committing: gettext("Committing changes"),
    publish_creating: gettext("Creating merge request"),
    publish_files: (n) => ngettext("%(count)s file", "%(count)s files", n),
    publish_error_conflicts: gettext("Merge conflicts are left in the changed files"),
    publish_error_mr_pending: gettext("The merge request isn't created yet"),
    publish_error_push_rejected: gettext("The push was rejected"),
    publish_error_mr_failed: gettext("The merge request couldn't be created"),
    publish_error_unknown: gettext("Couldn't publish the changes"),
    inbox_chat_message: gettext("Chat message"),
    inbox_mention: gettext("Mention"),
    inbox_follow_up_job: gettext("Follow-up job"),
    inbox_delegation_finished: gettext("Delegated jobs finished"),
    inbox_ci_failed: gettext("CI failed"),
    inbox_ci_passed: gettext("CI passed"),
    inbox_ci_stopped: gettext("CI stopped"),
    inbox_branch_pushed: gettext("Branch pushed"),
    inbox_foreign_publish: gettext("Published by another session"),
    inbox_mr_merged: gettext("Merge request merged"),
    inbox_mr_closed: gettext("Merge request closed"),
    inbox_comment: gettext("Comment"),
    inbox_delegated_ci_outcome: gettext("Delegated session CI"),
    inbox_notice: gettext("Notice"),
    inbox_leg_follow_up: gettext("Leg follow-up"),
    inbox_merge_request_job: gettext("Merge request job"),
    inbox_submodule_merged: gettext("Submodule merged"),
    inbox_not_handled: gettext("%(kind)s not handled"),
    up_next: gettext("Up next"),
    up_next_info: gettext(
      "What happens next, in order. Updates under the next run are passed to it; they don't start a run on their own.",
    ),
    up_next_you: pgettext("who a queued run is for", "you"),
    up_next_next: gettext("Next run · as %(who)s"),
    up_next_next_anyone: gettext("Next run"),
    up_next_then: gettext("Then · as %(who)s"),
    up_next_then_anyone: gettext("Then"),
    up_next_after_live: gettext("starts when this one ends"),
    up_next_starting: gettext("starting"),
    up_next_after_yours: gettext("after your run"),
    up_next_after_theirs: gettext("after %(who)s's run"),
    up_next_told: gettext("The next run will be told:"),
    up_next_told_branch: gettext("The next run on %(branch)s will be told:"),
    bubble_chat: pgettext("kind of request", "Chat"),
    bubble_api_job: gettext("API job"),
    bubble_mcp_job: gettext("MCP job"),
    bubble_job: gettext("Job"),
    received: pgettext("a message DAIV received", "Received"),
    received_ci: gettext("CI · !%(iid)s"),
    received_ci_plain: gettext("CI"),
    show_request: gettext("Show request"),
    hide_request: gettext("Hide request"),
  };

  const loadPayload = () => {
    try {
      const el = document.getElementById("chat-transcript-labels");
      const parsed = el ? JSON.parse(el.textContent) : null;
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_) {
      return {};
    }
  };

  const payload = loadPayload();
  const icons = payload.icons && typeof payload.icons === "object" ? payload.icons : {};

  const showRaw = payload.show_raw === true;
  const sessionPath = typeof payload.session_path === "string" ? payload.session_path : "";
  const legStates = payload.leg_states && typeof payload.leg_states === "object" ? payload.leg_states : {};

  const fill = (template, values) =>
    template.replace(/\{(\w+)\}/g, (match, key) => (key in values ? String(values[key]) : match));

  const t = (key, vars) => {
    const value = LABELS[key];
    return typeof value === "string" ? interpolate(value, vars || {}, true) : key;
  };

  const COUNT_FORMAT = new Intl.NumberFormat(PAGE_LANG);

  const tn = (key, count, vars) => {
    const value = typeof LABELS[key] === "function" ? LABELS[key](count) : LABELS[key];
    const shown = typeof count === "number" ? COUNT_FORMAT.format(count) : count;
    return typeof value === "string" ? interpolate(value, { count: shown, ...vars }, true) : key;
  };

  const iconHTML = (name) => (Object.hasOwn(icons, name) ? icons[name] : "");

  const duration = (sec) => {
    if (sec < 60) return interpolate(pgettext("duration", "%(seconds)ss"), { seconds: sec }, true);
    const min = Math.floor(sec / 60);
    if (min < 60) {
      return interpolate(pgettext("duration", "%(minutes)sm %(seconds)ss"), { minutes: min, seconds: sec % 60 }, true);
    }
    const hours = Math.floor(min / 60);
    return interpolate(pgettext("duration", "%(hours)sh %(minutes)sm"), { hours, minutes: min % 60 }, true);
  };

  window.TranscriptLabels = { defaults: LABELS, fill, t, tn, iconHTML, duration, showRaw, sessionPath, legStates };
})();
