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
