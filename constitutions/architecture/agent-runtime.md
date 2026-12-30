# Agent runtime

How a run reaches the agent, and what the agent's code may assume once it runs. Which app
code belongs to, and the `Workspace`, are [layering](layering.md)'s.

## Rules

1. **A run is queued in one place.** `run_job_task` is queued only by
   `sessions.queue.aenqueue_run`, which builds the task's arguments from the `Run` row; that
   module's docstring lists every path that calls it. A run carries a non-empty `thread_id`,
   its Session's key and its LangGraph checkpoint key: `sessions.services.asubmit_batch_runs`
   mints it or checks that it is a UUID, and the task refuses an empty one. _Prevents_: a
   `Run` column reaching the agent differently depending on who queued it, and a chat that
   cannot resume because its checkpoint has no key.
2. **Tools change state through a `Command`.** A tool cannot write `runtime.state`; it returns
   `Command(update={...}, messages=[ToolMessage(...)])`, and its tests unpack the result
   with `isinstance(result, Command)`. _Prevents_: a state change that is lost without an
   error.
3. **Messages are appended before `InlineToolDefinitionsMiddleware`.** It stays the last DAIV
   middleware that can append messages, in the main and the subagent stacks, so a middleware
   that adds a message to the model request sits before it. `ToolImageNoticeMiddleware` takes
   deepagents' unsupported-content slot by name, so it runs after it and only rewrites blocks.
   `automation/agent/deferred/inline.py` says why. _Prevents_: an Anthropic request with a
   system turn followed by a user turn, which langchain-anthropic raises on.
4. **Repository memory is rendered, never written.** `MemoryEntry` rows are the append-only
   truth. `RepositoryMemory.content` is a cache `memory/render.py` renders from them, never
   model output. The `memory_max_*` budgets are enforced by `prune_to_budget`, never by
   slicing the rendered text. _Prevents_: a memory document that disagrees with its entries,
   and a budget cut that drops part of an entry without superseding it.
5. **A session's prompt is written once.** `StablePromptMiddleware` keeps the system prompt and
   the tool descriptions the session's first model call sent, and every later call sends them
   again, until `/clear`, a change in which tools are bound or their parameters, or a run whose
   model has other built-in guidance (`profile.model_guidance`). What changed since reaches the
   agent as a message. A middleware whose prompt text can change during a session states each
   such fact in `prompt_facts`. A deferred tool is declared from the definition its
   `tool_search` result kept, not from the live tool; when the live parameters differ, a call is
   refused until the agent loads the tool again. The stored definition of a tool from another
   person's own MCP server is never declared. A kept prompt never names what the run may not
   see. When it, or a message about a change, holds a skill, a skill warning or a plugin's
   subagent the run lacks, or a tool of another person's own MCP server that the run lacks,
   bound or deferred, the prompt is written again and those messages are deleted. A run that
   acts for nobody counts as another person. The history file that compaction saves leaves those
   messages out; its summary call still reads them, so as not to miss the prompt cache. A
   middleware that names skills in the prompt lists them in `prompt_mentions`.
   _Prevents_: a resumed session paying again for a prompt the provider had cached, Claude
   losing the reasoning tied to the old prompt, an agent acting on a branch, date or
   instruction that is no longer true, an MCP server given arguments meant for an older version
   of its tool, and one person's plugins or MCP servers shown to the next person in the
   session.
6. **A tool never types its injected runtime with `RuntimeCtx`.** Every agent build makes
   pydantic build each tool's argument schema, and `ToolRuntime[RuntimeCtx]` has it walk the
   whole context for a parameter the model never sees. A function that becomes a tool takes a
   bare `ToolRuntime`, or `ToolRuntime[Any]` where `ty` rejects the bare form; the helpers it
   calls keep `ToolRuntime[RuntimeCtx]`, which pydantic never reads. _Prevents_: every run
   starting slower, and a chat turn's build holding up the web process's other requests and
   streams.
7. **A run's skills are resolved once, for the person it acts for.** The executor builds one
   `SkillCatalog` before the agent, and `RuntimeCtx.skills` carries it; nothing else in a run
   looks skills up. The workspace places exactly those that load in `/workspace/skills`, in
   place of whatever an earlier run of the session left there, and `SkillsMiddleware` lists the
   skills anew at every run, so neither holds another. Repository memory leaves skills out:
   `automation/agent/memory_marks.py` marks the messages that hold a skill's text and the
   replies of slash commands, and `memory/transcript.py` drops them. Code that puts skill text
   or names in a message marks it. _Prevents_: a replaced or deleted skill that an open session
   keeps following, a run whose list and files disagree, and one person's skill reaching
   another person's run, through the session or through the repository's memory.
8. **A plugin's hook text sits beside a message, never in it.** What a hook gives the agent is
   kept in the `additional_kwargs` of the message it belongs to, with the plugin's id. The
   hooks middleware adds it to the copy each model request sends, for the plugins of that run
   only. Nothing else shows or sends it, except the reply that says why a hook ended a run.
   `automation/agent/hooks/replies.py` writes that reply, and marks it and a blocked message so
   that no later agent, summary or memory reads them. Every agent stack carries the middleware,
   placed so that a hook sees the arguments that will run and the tool's own checks come after
   it. _Prevents_: one person's plugin steering the next person in the session, hook text in
   repository memory or on a page, a prompt written again for each message, a blocked secret
   that the next run reads, and a subagent's call that no hook checked.
