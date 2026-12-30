# Ubiquitous language

One word per concept, in code, docs and conversation. A synonym in a name is a second concept
as far as the next reader is concerned.

<!-- prettier-ignore -->
| Term | Meaning | Not |
| --- | --- | --- |
| Session | One conversation with the agent; its primary key `thread_id` is also the LangGraph checkpoint key | thread, chat, activity |
| Run | One agent execution inside a Session. The Jobs API and MCP tools call it a job, and their `job_id` is the Run's id | activity, execution |
| Review entry | DAIV's mark on one commit for a code review: a commit status on GitLab, a check run on GitHub (`ReviewEntry` row; sent as a `ReviewCheck`) | review status, check |
| Origin | What started a Session (`SessionOrigin`, `Session.origin`) | source |
| Trigger type | What started one Run (`Run.trigger_type`); a Session started by a webhook can hold chat Runs | origin |
| Workspace | What a run's agent works in: its files, its git and, on a sandbox run, its shell (`DiskWorkspace`, `SandboxWorkspace`) | backend |
| Sandbox environment | A reusable runtime: base image, CPU and memory, egress policy and encrypted secrets, scoped to repositories (`SandboxEnvironment`) | sandbox config |
| Sandbox session | One running sandbox a run acquires and releases | container |
| Egress policy | A sandbox environment's allow-list of outbound network access; without one the sandbox is network-isolated | network flag |
| Package registries | The public registries a sandbox environment allows with one switch, for downloads only (`PackageRegistries`) | package managers, registry preset |
| Browser | The headless browser DAIV starts for a run, beside its sandbox session, and drives with the browser tools (`SandboxBrowser`) | Browserbase, the user's browser |
| Browser profile | What a session's browser keeps from one run to the next: its cookies, site storage and open tab addresses | browser state, session cookies |
| Provider | A configured LLM provider (`Provider` row) that model specs resolve against | vendor, backend |
| Model spec | A `provider:model` string naming one model on one provider | — |
| Skill | A packaged set of instructions the agent loads (`SKILL.md`): built-in, uploaded in the dashboard (`Skill`), mounted on the server by an operator, or from a repository's `.agents/skills/` | — |
| Shared skill | A skill every run may load: built-in, mounted, or uploaded by an admin for everyone (`SkillScope.GLOBAL`) | — |
| Personal skill | A skill a person uploaded for themselves (`SkillScope.USER`), which only the runs that act for them load | private skill |
| Plugin | A package of skills, commands and other parts in Claude Code's plugin format that a person installs from a git repository or an https archive (`Plugin`); an install runs one immutable version at a time (`PluginVersion`), its active one | extension, add-on |
| Hook | A command a plugin declares for `SessionStart`, `UserPromptSubmit`, `PreToolUse` or `PostToolUse`, which DAIV runs in the run's sandbox; it adds context, blocks a message or a tool call, or gives feedback on a call | trigger, callback |
| Marketplace | A git repository whose `marketplace.json` lists Claude Code plugins, added by an admin so the admins can browse them (`Marketplace`). What it lists is its listing, one entry per plugin | catalog, registry, store |
| Personal plugin, global plugin | A plugin one person installed for themselves, which only the runs that act for them can load; and one an admin installed for everyone, owned by the admins as one group, which every run can load (`PluginScope`) | user plugin; admin plugin, shared plugin |
| Status (of a skill, a plugin or an MCP server) | When it loads: Active, in every run; On-demand, only where a session or schedule switches it on, which a skill can't be; Disabled, never (`LoadStatus`). A session or schedule stores only the switches that deviate from it | state, enabled flag |
| Refresh (of a plugin or a marketplace) | A check of its source for a commit DAIV does not have yet, on a schedule or when its owner, or for a marketplace an admin, asks | sync, poll |
| Held update | A plugin's version that waits for its owner's approval or for an option's value, while the active one keeps running (`Plugin.held_version`) | pending update, blocked update |
| Shadowed | Said of a personal plugin or MCP server that does not load because a global one has its name, of a personal skill that does not load because a shared one has its name, and of a built-in skill that an uploaded or mounted one of its name replaces | overridden, hidden |
| Subagent | A specialised agent the main agent delegates to: built-in, from a plugin (`<plugin>:<name>`), or from `.agents/subagents/` | worker |
| Detector | A `/code-review` subagent (`cr-*`) that checks one concern | reviewer |
| Middleware | A layer of the agent stack that provides tools or shapes the model request (`automation/agent/middlewares/`) | — |
| Deferred tool | A tool the model loads on demand through `tool_search`; tools in `ALWAYS_LOADED_TOOLS` are not deferred | lazy tool |
| Repository memory | What DAIV remembers about a repository (`MemoryEntry`, `RepositoryMemory`) | notes |
| Consolidation | Folding a repository's pending memory observations into its entries (`consolidate_memory_task`); *dreaming* is its feature name, used to introduce it | summarization |
| Bot label | An issue or merge/pull request label that hands work to DAIV: `daiv`, `daiv-max`, `daiv-auto` | tag |
| Bot user | DAIV's own account on the git platform, whose token DAIV clones, comments and publishes with | service account, DAIV's user, DAIV's account |
| Service account | A non-human DAIV account an admin creates for an integration: it signs in through no flow, owns the runs its API keys submit, and reaches only the repositories on its list | service user, integration user, bot |
| Rocket.Chat account | The Rocket.Chat account DAIV posts notifications as, whose `_id` and personal access token the Rocket Chat settings hold | bot user |
| Schedule | A saved job that submits runs on a cron schedule, or once | cron job |
| Inbox event | Something that happened which concerns a Session: a CI result, a mention, a queued chat message, a follow-up job, a leg follow-up, a delegated batch finishing (`InboxEvent`). It wakes the agent or is only remembered | message, notification |
| Needs you | What is waiting on a person now, derived from their sessions and schedules: a question, a failure, a paused session or a finding of a job they started (`notifications.needs_you.NeedsYou`). Home, the sidebar's **Needs you** group and the notifications page show it | inbox, to-do |
| Owning session | The Session that most recently published a merge request, among the sessions of the person who first published it (`MergeRequestOwnership`) | MR thread |
| Next run | A QUEUED Run that waking events join while their Session is busy: one per branch and requester | queued job |
| Coordinator | The session whose run delegated work with `delegate_jobs`, and which is resumed when its batch finishes | parent job, orchestrator |
| Leg | One piece of delegated work: a session whose `parent` is the coordinator, publishing to a branch and merge request of its own | sub-job, child |
| Batch | The new legs and leg follow-ups one `delegate_jobs` call sent, sharing a `batch_id`; the coordinator is resumed once when all have ended | — |
| Leg follow-up | A coordinator's request to continue a leg it delegated earlier, in the leg's session and on its branch (`leg_follow_up` inbox event) | follow-up job, follow-up |
| Spend record | One model's spend through one provider, for one Run or one background task call: tokens by kind, cost and cache figures, with its person, repository and trigger type or task (`SpendRecord`) | usage row, cost entry |
| Run spend | The spend of every model call inside one Run, fallbacks, subagents and models tools call included; written as each call finishes | run cost |
| Background spend | The spend of model calls DAIV makes outside a Run for a Session or repository: titles, run classification, memory extraction and consolidation (`SpendTask`) | overhead |
| Prompt cache hit rate | Cache-read tokens over all input tokens, over records whose provider reported cache use; weighted by tokens, not calls | cache ratio |
| Cache saving | The estimated cost cache reads avoided: cache-read tokens times the gap between the model's list input and cache-read prices | cache discount |
| Account language | The language a person chose on **Preferences** (`User.language`); empty follows the instance default | locale, user language |
| Instance default | The language of readers without an account language and of signed-out pages (`SiteConfiguration.language`, `DAIV_LANGUAGE`) | site language, default locale |
| Reader's language | The language DAIV writes a page or message in for one reader: their account language, else the instance default, else English (`reader_language`). Never the language the agent replies in | locale, request language |
