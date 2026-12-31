"""The run executor: a trigger describes one agent run as a ``spec.RunSpec``; ``run.execute_run`` invokes the agent
and ``run.stream_run`` streams it, and either does the rest. The order inside a run, the same for both, and why each
step sits where it does:

1. ``lock.hold_session_lock`` claims the session's execution slot under the spec's ``LockPolicy`` (``execute_run``
   heartbeats it from a background task, a stream as it supervises its events, step 4), so a chat turn and a job on one
   session take turns instead of overlapping. A ``Held`` slot was claimed by the caller, which also releases it; the
   executor only heartbeats it. Any error here — a ``Wait`` that gives up (``lock.SessionLockTimeoutError``) or
   another failure inside the claim — reaches ``hooks.on_failure`` without the slot, which was never claimed, so the
   trigger can tell its user. A one-shot run (``thread_id=None``, evals) has no session and holds no slot.
   A session run's relay opens next (``run._live_relay``), so its page follows the setup of steps 2-4, which
   ``setup.RunSetup`` reports to ``hooks.on_setup`` as one list of steps. The list ends just before the agent is
   invoked, or with the error that cut it short, and is then kept as ``Run.setup``.
2. The sandbox spec is built from ``spec.sandbox_env_id`` (``None``: the GLOBAL default alone); an id that names
   no environment fails the run here, as a setup error, and the run's plugins are the global ones and those of
   ``spec.acting_user_id`` (``plugins.runs.RunPlugin``). ``set_runtime_ctx`` clones the repository at ``spec.ref``
   and opens the sandbox client; a multi-repository run with no ``spec.ref`` clones its main repository at
   ``Session.ref`` instead, read now that the slot is held, like its extra repositories at their rows' branches. The
   checkpointer opens, and a one-shot run checkpoints in memory under a fresh thread id instead. If the spec allows
   it (``fallback_ref_on_missing``) and the clone fell back to another ref than the one it asked for, the session's
   working branch is re-pinned to it at once, so the next turn doesn't ask for a branch that is gone; a failed
   re-pin is logged.
   ``hooks.on_context_ready`` then learns the ref the clone landed on; the agent runs bound to ``spec.run_id``
   (``bind_active_run``), which step 6 measures.
3. The run's agent settings are resolved once, from one site snapshot, the repository's ``.daiv.yml`` and
   ``spec.overrides()``, so a site-settings change applies from the next run. The model is recorded before the invoke,
   so a run that fails mid-way still shows what it ran with, on the ``Run`` alone: chat and CI fix runs read the
   session's model as a pinned override.
4. A sandbox run acquires its container (``automation.agent.workspace.session.acquire_sandbox``), reusing the warm one
   the thread's last checkpoint names when it can, so building the agent can read the repository's subagents from it.
   Only a fresh one downloads the LFS content the checkout deferred (``RuntimeCtx.adownload_deferred_lfs``) before its
   seed, and the agent is built with that download's reports;
   a builtin slash command that does not read the repository acquires none, as it never reaches the agent loop
   (``automation.agent.middlewares.slash_commands.skips_sandbox``). A warm container's main checkout is brought up to
   the remote branch, and that of an extra repository with no branch, which a merge took off its own
   (``sessions.auto_archive``), to the default one. The run's plugins are placed in the workspace next, as the agent is
   built from the placed ones (``automation.agent.workspace.plugin_roots``). The agent is then built over the
   run's workspace (that sandbox session, or else the worker's clone) with a ``sessions.artifacts.RunArtifactStore``, so
   ``publish_artifact`` files land on the bound run. A session thread whose checkpoint expired is first seeded from its
   archive (``sessions.archive.arestore_thread``), unless the run resets it (``/clear``: ``resets_thread``, beside
   ``skips_sandbox``); a context that fails to restore fails the run there, as a setup error. The agent is then invoked
   (a session run through ``sessions.live.publisher.ainvoke_live`` under its slot's holder id, so its page streams it;
   a one-shot run plainly), or handed to ``stream_run``'s stream factory, whose events are yielded as they come; its
   first tool call stamps the ``Run``'s ``agent_acted_at`` first (``acted.stamp_first_tool_call``), which tells the
   inbox the agent may have acted on the run's request (``sessions.inbox.complete``), and its first edit in one of the
   run's repositories sets ``edited_files`` (``edited.record_edits``). After an event, at most every
   ``run.STREAM_HEARTBEAT_INTERVAL_S``, and every ``run.STOP_POLL_INTERVAL_S`` while none comes, a stream heartbeats its
   slot and asks ``should_stop``: a slot a stale takeover reassigned raises ``lock.SessionLockLostError``, a stop
   request ``run.RunStoppedError``, and either one closes the stream (the trigger's generator), abandoning the graph run
   inside it. An invoke asks ``should_stop``, by
   default whether its ``Run`` was asked to stop, and whether its worker is shutting down (``core.worker_shutdown``,
   which also ends a ``Wait`` for the slot) once the slot is held, before step 2, and then every
   ``run.STOP_POLL_INTERVAL_S``: a stop request skips steps
   2-6, or cancels them in flight, which close as they do for a cancelled stream, and raises ``run.RunStoppedError``
   (``lock.WorkerShutdownError`` for the shutdown) for step 7, with no draft recovery; an invoke that ends while it
   asks keeps its outcome. If the agent or its stream raises (a lost slot or a stop request included) and the spec
   asks for it (``recover_draft``), a draft merge request is published from its checkpoint through that workspace,
   with the settings the run resolved, while the clone and sandbox are still open, and the checkpoint is read again
   for the failure hook. Setup errors skip this.
5. On success, still inside the context: the checkpoint is read once, the session's working branch is synced
   against the ref the clone landed on (``persist_ref``), a run that published claims its merge request for the
   session and has the branch's CI judged (``arm_watch``, ``sessions.inbox.ownership.Ownerships``), and the
   ``AgentResult`` is built. A failed checkpoint read yields ``None`` and logs an error, a failed ref sync or claim is
   logged; none of them fails a run the agent already finished.
6. A session run that reached the agent has its thread archived (``sessions.archive.aarchive_thread``) however it
   ended, unless it lost its slot: the holder that took over archives its own end. A run that resets its thread closes
   the context it cleared. A failed archive, or one slower than ``run.ARCHIVE_TIMEOUT_S``, is logged. The sandbox
   session, if the run has one, is then released — stopped for a session run, whose next turn can reuse it, and
   removed for a one-shot run or a new container the checkpoint never came to name — even when the agent or its
   stream raised, was stopped or lost its reader. A stream that lost its slot leaves the container running while the
   checkpoint still names it, since the holder that took over reuses it.
   A run with a ``Run`` row (``spec.run_id``) then records on it how long its
   clone took (empty when a warm container left it untaken) and how its container was acquired (``clone_seconds``,
   ``sandbox_acquisition``), even when a repeated stop
   cancelled the release; a failed write, or a missing row, is logged. Then the context and the checkpointer close.
7. ``hooks.on_success(outcome)``; or, for any ``Exception`` since the lock step,
   ``hooks.on_failure(exc, draft_published=..., snapshot=...)`` and then the error is re-raised.
8. The heartbeat is cancelled and a ``Wait`` claim released, even when an earlier step raised.

Callers import the submodule they need; this package has no façade.
"""
